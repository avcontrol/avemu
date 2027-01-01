#!/usr/bin/env python3
"""TCP-based test emulator for A/V equipment RS232 control.

Uses pyavcontrol protocol definitions to emulate device responses
without requiring physical hardware.
"""

import argparse
import copy
import json
import logging
import os
import re
import socket
import struct
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from difflib import get_close_matches
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import RLock
from typing import Any
from urllib.parse import parse_qs, urlparse

import coloredlogs

from pyavcontrol import EmulatorClient, ProtocolLibrary
from pyavcontrol.schema import Command, CommandGroup, ProtocolDefinition

from avemu_binary import BinaryEngine, Exchange, is_binary, to_hex
import avemu_denon

LOG = logging.getLogger(__name__)

DEFAULT_PORT = 4999
MAX_LOG_DISPLAY = 15

# ============================================================================
# ERROR DETECTION
# ============================================================================

ERROR_PATTERNS = [
    r'^ERROR',
    r'^!E\(',
    r'ERR',
    r'INVALID',
    r'UNKNOWN',
    r'^NAK',
]


def is_error_response(response: str) -> bool:
    """Check if response indicates an error."""
    if not response:
        return False
    response_upper = response.upper()
    return any(re.search(pattern, response_upper) for pattern in ERROR_PATTERNS)


# ============================================================================
# COMMAND LOG ENTRY
# ============================================================================

@dataclass
class CommandLogEntry:
    """A logged command with metadata."""
    timestamp: datetime
    client_id: str
    command: str
    response: str
    is_error: bool
    # control API fields: seq is the rx sequence number, tx_seq the reply's
    # (0 when there was no reply); kind is 'command', 'connect', 'disconnect',
    # 'refused' or 'dropped'. connection events reuse command/response for the
    # detail text.
    seq: int = 0
    tx_seq: int = 0
    kind: str = 'command'
    command_name: str | None = None
    args: dict[str, Any] | None = None


# ============================================================================
# THREAD-SAFE STATE
# ============================================================================

_state_lock = RLock()
_emulator_lock = RLock()
_clients: list['Server'] = []
# sized so a BDD scenario never loses entries before the test reads them
COMMAND_LOG_MAXLEN = 5000
_command_log: deque[CommandLogEntry] = deque(maxlen=COMMAND_LOG_MAXLEN)
_stats = {'commands': 0, 'connections': 0, 'errors': 0}
# control API bookkeeping, all guarded by _state_lock
_event_seq = 0  # monotonic across resets so pollers using ?since= never go backwards
_evicted_through = 0  # highest seq dropped because the deque was full
_faults: dict[str, dict[str, Any]] = {}

# how long an unterminated partial command waits for more bytes before it is
# processed as-is (preserves the old behaviour for clients that omit the terminator)
PARTIAL_COMMAND_FLUSH_SECONDS = 0.25
CLIENT_IDLE_TIMEOUT_SECONDS = 300.0

# ============================================================================
# TUI STATE
# ============================================================================

@dataclass
class TUIState:
    """State for TUI panels and navigation."""
    info_panel_visible: bool = False
    detail_popup_visible: bool = False
    help_panel_visible: bool = False
    license_panel_visible: bool = False
    search_active: bool = False
    search_query: str = ''
    scroll_offset: int = 0
    selected_log_idx: int = -1  # -1 = no selection, 0+ = selected row from bottom
    selected_cmd_idx: int = 0
    license_scroll_offset: int = 0


# emulator limitations text (shown with ? key)
LIMITATIONS_TEXT = """
AVEmu is a protocol testing tool, not a perfect hardware emulator.

PURPOSE:
  • Test that commands send valid protocol data
  • Verify response parsing works correctly
  • Develop integrations without physical hardware

LIMITATIONS:
  • State tracking is best-effort only
  • Setting volume=20, then querying may not return 20
  • Not all protocol commands affect emulated state
  • Complex device behaviors are not simulated
  • Timing and delays differ from real hardware

USE FOR:
  ✓ Protocol send/receive validation
  ✓ Integration development and testing
  ✓ CI/CD automated testing

DO NOT USE FOR:
  ✗ Validating exact device behavior
  ✗ Testing timing-sensitive operations
  ✗ Verifying state machine correctness
"""


_tui_state = TUIState()


# ============================================================================
# UTILITY FUNCTIONS
# ============================================================================

def format_data_into_columns(data: list[str]) -> str:
    """Format data into terminal-width columns for display."""
    if not data:
        return ''

    try:
        terminal_width = os.get_terminal_size()[0]
    except OSError:
        terminal_width = 80

    entries_per_row = max(1, terminal_width // 30)
    lines = []
    row = []

    for entry in data:
        row.append(f'{entry:<30}')
        if len(row) >= entries_per_row:
            lines.append(''.join(row))
            row = []

    if row:
        lines.append(''.join(row))

    return '\n'.join(lines)


def normalize_protocol_id(model_arg: str) -> str:
    """Convert underscore format to slash format for ProtocolLibrary."""
    return model_arg.replace('_', '/')


def host_ip4_addresses() -> list[str]:
    """Get list of non-localhost IPv4 addresses for this host."""
    ip_list = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            if info[0] is socket.AF_INET and info[1] is socket.SOCK_STREAM:
                ip = info[4][0]
                if ip != '127.0.0.1':
                    ip_list.append(ip)
    except socket.gaierror:
        pass
    return ip_list


# ============================================================================
# PROTOCOL INFO EXTRACTION
# ============================================================================

def _extract_single_command(name: str, cmd_def: Command) -> dict:
    """Extract display info from a single Command definition."""
    cmd_info = {
        'name': name,
        'description': cmd_def.description or '',
        'category': '',
        'command_syntax': cmd_def.command or '',
        'args': {},
        'state_changes': {},
        'response_pattern': '',
        'response_template': '',
    }

    # args are name -> type reference strings in 2.0
    if cmd_def.args:
        for arg_name, arg_type_ref in cmd_def.args.items():
            cmd_info['args'][arg_name] = {'type': arg_type_ref}

    # state changes
    if cmd_def.state_change:
        cmd_info['state_changes'] = dict(cmd_def.state_change)

    # response info
    if cmd_def.response:
        if cmd_def.response.template:
            cmd_info['response_template'] = cmd_def.response.template
        if cmd_def.response.pattern:
            cmd_info['response_pattern'] = cmd_def.response.pattern

    return cmd_info


def extract_command_info(protocol: ProtocolDefinition) -> list[dict]:
    """Extract command information from protocol definition."""
    commands = []

    if not protocol.commands:
        return commands

    for name, cmd_or_group in protocol.commands.items():
        if isinstance(cmd_or_group, CommandGroup):
            for action_name, cmd_def in cmd_or_group.actions.items():
                commands.append(
                    _extract_single_command(f'{name}.{action_name}', cmd_def)
                )
        else:
            commands.append(_extract_single_command(name, cmd_or_group))

    # sort by name for consistent display
    commands.sort(key=lambda x: x['name'])
    return commands


def get_all_command_syntaxes(protocol: ProtocolDefinition) -> list[str]:
    """Get all valid command syntaxes from protocol for suggestions."""
    syntaxes = []
    commands = extract_command_info(protocol)
    for cmd in commands:
        syntaxes.append(cmd['name'])
        if cmd.get('command_syntax'):
            syntaxes.append(cmd['command_syntax'])
    return syntaxes


def find_similar_commands(cmd: str, protocol: ProtocolDefinition) -> list[str]:
    """Find similar valid commands for suggestions."""
    all_cmds = get_all_command_syntaxes(protocol)
    # extract base command name (before any parameters)
    base_cmd = re.sub(r'[(\d]+.*', '', cmd).strip()
    matches = get_close_matches(base_cmd, all_cmds, n=3, cutoff=0.4)
    return matches


# ============================================================================
# SERVER CLASS
# ============================================================================

def _tui_commands() -> list[CommandLogEntry]:
    """Command entries only; the TUI has no use for connection events."""
    with _state_lock:
        return [entry for entry in _command_log if entry.kind == 'command']


def _append_log_entry(entry: CommandLogEntry, with_reply: bool = False) -> None:
    """Assign sequence numbers and append. Caller must hold _state_lock."""
    global _event_seq, _evicted_through
    if len(_command_log) == _command_log.maxlen:
        oldest = _command_log[0]
        _evicted_through = max(_evicted_through, oldest.tx_seq or oldest.seq)
    _event_seq += 1
    entry.seq = _event_seq
    if with_reply:
        _event_seq += 1
        entry.tx_seq = _event_seq
    _command_log.append(entry)


def _log_event(client_id: str, kind: str, detail: str = '') -> None:
    """Record a connect, disconnect or refused event for the control API."""
    with _state_lock:
        _append_log_entry(
            CommandLogEntry(
                timestamp=datetime.now(),
                client_id=client_id,
                command=detail,
                response='',
                is_error=False,
                kind=kind,
            )
        )


def _build_terminator(protocol: ProtocolDefinition) -> re.Pattern[bytes]:
    """Regex splitting a byte stream into commands on the protocol terminator.

    CR, LF and CRLF are always accepted too, so a client that ends lines with
    CRLF works against a CR-terminated protocol.
    """
    encoding = protocol.protocol.encoding or 'ascii'
    alternatives = [b'\r\n', b'\r', b'\n']
    if protocol.protocol.command_eol:
        alternatives.append(re.escape(protocol.protocol.command_eol.encode(encoding)))
    alternatives.sort(key=len, reverse=True)
    return re.compile(b'|'.join(alternatives))


def _resolve_command(
    emulator: EmulatorClient, raw: bytes
) -> tuple[str | None, dict[str, Any] | None]:
    """Semantic command name and args for the log; (None, None) when unknown."""
    try:
        # private pyavcontrol helper: the only way to resolve the command without
        # executing it
        match = emulator._identify_command(raw)
    except Exception:
        return None, None
    if match is None:
        return None, None
    group, action, params = match
    name = group if action == 'default' else f'{group}.{action}'
    return name, json.loads(json.dumps(params, default=str))


# The synthetic McIntosh MR89 (mcintosh/mr89.yaml) keeps both bands in one `frequency`: FM in tenths
# of a MHz, AM in kHz. Its tune and seek replies echo `#FREQ={frequency}`, but how far a step moves
# differs by band, which the protocol file cannot say, so the twin moves the frequency here first.
SYNTHETIC_TUNER = 'mcintosh/mr89'
TUNER_BANDS = {
    # band: (lowest, highest, one tune step), all in the wire's units
    'FM': (875, 1080, 1),
    'AM': (530, 1710, 10),
}
# stations a seek can find: invented for the twin, never part of the protocol file
TUNER_STATIONS = {
    'FM': (885, 911, 955, 1001, 1043, 1079),
    'AM': (570, 880, 1070, 1500),
}


def _tune_synthetic_tuner(protocol: ProtocolDefinition, emulator: EmulatorClient, command: str | None) -> None:
    """Move the MR89's frequency for #TUN+/- (one step) and #SEEK+/- (the next station), clamped to the band."""
    if command not in ('tune_up', 'tune_down', 'seek_up', 'seek_down'):
        return
    if protocol.device is None or protocol.device.id != SYNTHETIC_TUNER:
        return
    state = emulator.state
    band = str(state.get('band') or 'FM')
    low, high, step = TUNER_BANDS.get(band, TUNER_BANDS['FM'])
    current = int(state.get('frequency'))
    if command.startswith('tune'):
        target = current + (step if command == 'tune_up' else -step)
    else:
        stations = TUNER_STATIONS.get(band, ())
        ahead = [f for f in stations if f > current] if command == 'seek_up' else [f for f in stations if f < current]
        # past the last station a seek wraps round the band, as a tuner's seek does
        target = (min(ahead) if command == 'seek_up' else max(ahead)) if ahead else (stations[0] if command == 'seek_up' else stations[-1]) if stations else current
    state.set('frequency', max(low, min(high, target)))


def _snapshot_emulator(emulator: EmulatorClient) -> tuple[Any, Any, int]:
    """Exact copy of mutable emulator state (private attrs: DeviceState has no restore)."""
    state = emulator.state
    return (
        copy.deepcopy(state._global_vars),
        copy.deepcopy(state._zones),
        emulator.feedback_level,
    )


def _restore_emulator(emulator: EmulatorClient, snapshot: tuple[Any, Any, int]) -> None:
    state = emulator.state
    state._global_vars, state._zones, emulator._feedback_level = copy.deepcopy(snapshot)
    emulator.drain_notifications()


class Server(threading.Thread):
    """Handle a single client connection to the emulator."""

    def __init__(
        self,
        sock: socket.socket,
        address: tuple[str, int],
        emulator: EmulatorClient,
        protocol: ProtocolDefinition,
    ) -> None:
        threading.Thread.__init__(self, daemon=True)
        self._socket = sock
        self._address = address
        self._emulator = emulator
        self._protocol = protocol
        self._client_id = f'{address[0]}:{address[1]}'
        # a binary device is framed by its templates, not split on a terminator
        self._binary = BinaryEngine(emulator, protocol) if is_binary(protocol) else None
        encoding = protocol.protocol.encoding or 'ascii'
        self._terminator = None if self._binary else _build_terminator(protocol)
        self._command_eol = (
            b'' if self._binary else (protocol.protocol.command_eol or '\r').encode(encoding)
        )
        self._denon_family = avemu_denon.applies_to(protocol)
        self._send_lock = threading.Lock()
        self._closed = False  # set by reset; guarded by _emulator_lock
        self._quiet = False  # reset-initiated close is not logged as a disconnect
        self._register_client()

    def _register_client(self) -> None:
        with _state_lock:
            LOG.info('client connected: addr=%s', self._client_id)
            _clients.append(self)
            _stats['connections'] += 1
            _log_event(self._client_id, 'connect')

    def _deregister_client(self) -> None:
        with _state_lock:
            LOG.info('client disconnected: addr=%s', self._client_id)
            if self in _clients:
                _clients.remove(self)
                if not self._quiet:
                    _log_event(self._client_id, 'disconnect')

    def mark_dropped(self) -> None:
        """Stop serving this client and silence its disconnect log; caller holds _emulator_lock.

        Commands already waiting on the lock see _closed and do nothing, so a dropped
        client can never change state after the drop. Only flags are touched here.
        """
        self._closed = True
        self._quiet = True

    def hang_up(self) -> None:
        """Wake the handler thread by shutting the socket down; call with no locks held.

        shutdown() makes a blocked recv() return at once. The handler thread closes its
        own socket on the way out: closing it from here races with the thread polling
        it, which can leave the thread (and anyone joining it) stuck until a timeout.
        """
        try:
            self._socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def send(self, data: bytes) -> None:
        """Send bytes to the client; serialized so replies and pushes never interleave."""
        with self._send_lock:
            self._socket.sendall(data)

    def _log_command(
        self,
        command: str,
        response: str,
        command_name: str | None = None,
        args: dict[str, Any] | None = None,
    ) -> None:
        with _state_lock:
            is_err = is_error_response(response)
            entry = CommandLogEntry(
                timestamp=datetime.now(),
                client_id=self._client_id,
                command=command,
                response=response,
                is_error=is_err,
                command_name=command_name,
                args=args,
            )
            _append_log_entry(entry, with_reply=bool(response))
            _stats['commands'] += 1
            if is_err:
                _stats['errors'] += 1

    def _handle_command(self, raw: bytes) -> None:
        """Process one terminator-delimited command and send the reply."""
        cmd_str = raw.decode('ascii', errors='replace').strip()
        LOG.debug('received: client=%s, cmd=%s', self._client_id, repr(cmd_str))

        faults = active_faults()
        if 'slow-replies' in faults:
            time.sleep(faults['slow-replies']['delayMs'] / 1000.0)

        with _emulator_lock:
            if self._closed:
                return
            if 'goes-silent' in faults:
                # a hung device: bytes arrive, nothing is processed, nothing is sent
                self._log_command(cmd_str, '')
                return

            payload = raw.strip() + self._command_eol
            command_name, args = _resolve_command(self._emulator, payload)
            snapshot = None
            if 'acknowledges-but-does-not-act' in faults:
                snapshot = _snapshot_emulator(self._emulator)
            _tune_synthetic_tuner(self._protocol, self._emulator, command_name)
            response = avemu_denon.handle(self._emulator, self._protocol, cmd_str) if self._denon_family else None
            if response is None:
                response = self._emulator.process_command(payload)
            if snapshot is not None:
                # the reply above was built as if the command worked; undo the effect
                _restore_emulator(self._emulator, snapshot)

            response_str = response.decode('ascii', errors='replace').strip() if response else ''
            self._log_command(cmd_str, response_str, command_name, args)

        if response:
            LOG.debug('sending: client=%s, response=%s', self._client_id, repr(response_str))
            self.send(response)

    def _handle_binary(self, data: bytes) -> bytes:
        """Frame ``data`` into whole commands, answer each; returns the unread rest."""
        assert self._binary is not None
        faults = active_faults()
        if 'slow-replies' in faults:
            time.sleep(faults['slow-replies']['delayMs'] / 1000.0)

        replies: list[bytes] = []
        with _emulator_lock:
            if self._closed:
                return b''
            if 'goes-silent' in faults:
                # a hung device: bytes arrive, nothing is processed, nothing is sent
                self._log_command(to_hex(data), '')
                return b''
            snapshot = None
            if 'acknowledges-but-does-not-act' in faults:
                snapshot = _snapshot_emulator(self._emulator)
            exchanges, rest = self._binary.feed(data)
            if snapshot is not None:
                # the replies were built as if the commands worked; undo their effect
                _restore_emulator(self._emulator, snapshot)
            for exchange in exchanges:
                replies.append(self._log_exchange(exchange, faults))
        for reply in replies:
            if reply:
                LOG.debug('sending: client=%s, response=%s', self._client_id, to_hex(reply))
                self.send(reply)
        return rest

    def _log_exchange(self, exchange: Exchange, faults: dict[str, Any]) -> bytes:
        self._log_command(
            to_hex(exchange.frame),
            to_hex(exchange.reply),
            exchange.command,
            exchange.args or None,
        )
        return exchange.reply

    def run(self) -> None:
        try:
            buffer = b''
            while not self._closed:
                # an unterminated partial command only waits briefly for more bytes
                self._socket.settimeout(
                    PARTIAL_COMMAND_FLUSH_SECONDS if buffer else CLIENT_IDLE_TIMEOUT_SECONDS
                )
                try:
                    data = self._socket.recv(1024)
                except socket.timeout:
                    if not buffer:
                        raise
                    if self._binary:
                        LOG.debug('dropping unfinished frame: bytes=%s', to_hex(buffer))
                        buffer = b''
                        continue
                    commands, buffer = [buffer], b''
                else:
                    if not data:
                        break
                    if self._binary:
                        buffer = self._handle_binary(buffer + data)
                        continue
                    parts = self._terminator.split(buffer + data)
                    buffer = parts.pop()  # b'' when the stream ended on a terminator
                    commands = [part for part in parts if part.strip()]

                for raw in commands:
                    self._handle_command(raw)

        except socket.timeout:
            LOG.debug('client timeout: addr=%s', self._client_id)
        except ConnectionResetError:
            LOG.debug('client reset: addr=%s', self._client_id)
        except BrokenPipeError:
            LOG.debug('client pipe broken: addr=%s', self._client_id)
        except OSError as e:
            if not self._closed:
                LOG.error('connection error: addr=%s, err=%s', self._client_id, e)
        except Exception as e:
            LOG.error('connection error: addr=%s, err=%s', self._client_id, e)
        finally:
            try:
                self._socket.close()
            except Exception:
                pass
            self._deregister_client()


def _connection_limit(protocol: ProtocolDefinition) -> int | None:
    """The device's own simultaneous-connection limit (connection.ip.max_connections)."""
    ip = protocol.connection.ip if protocol.connection else None
    return ip.max_connections if ip else None


def _displace_old_controllers(limit: int) -> None:
    """Drop the oldest controllers so one more connection fits within `limit`.

    A device with max_connections 1 does not refuse the newcomer: it drops the
    controller that was already connected (the MX160 behaviour its protocol notes).
    """
    with _emulator_lock:
        with _state_lock:
            victims = _clients[: max(0, len(_clients) - limit + 1)]
            for victim in victims:
                victim.mark_dropped()
                _log_event(victim._client_id, 'dropped', 'max-connections')
    for victim in victims:
        victim.hang_up()
    if victims:
        LOG.info('displaced old controllers: dropped=%d, limit=%d', len(victims), limit)


def accept_client(
    sock: socket.socket,
    address: tuple[str, int],
    emulator: EmulatorClient,
    protocol: ProtocolDefinition,
) -> None:
    """Start serving a new connection unless a fault says to refuse it."""
    client_id = f'{address[0]}:{address[1]}'
    limit = _connection_limit(protocol)
    if limit is not None:
        with _state_lock:
            displace = not any(
                f in _faults
                for f in ('refuses-connections', 'goes-offline', 'allows-one-controller')
            )
        if displace:
            _displace_old_controllers(limit)
    with _state_lock:
        if 'refuses-connections' in _faults:
            refusal = 'refuses-connections'
        elif 'goes-offline' in _faults:
            refusal = 'goes-offline'
        elif 'allows-one-controller' in _faults and _clients:
            refusal = 'allows-one-controller'
        else:
            refusal = None
        if refusal:
            _log_event(client_id, 'refused', refusal)

    if refusal:
        LOG.info('connection refused: addr=%s, fault=%s', client_id, refusal)
        try:
            # linger 0 closes with RST so the client sees a hard failure, not a clean EOF
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
        except OSError:
            pass
        sock.close()
        return

    Server(sock, address, emulator, protocol).start()


# ============================================================================
# CONTROL API (test-control HTTP surface for BDD suites)
# ============================================================================

FAULT_NAMES = (
    'refuses-connections',
    'goes-offline',
    'goes-silent',
    'acknowledges-but-does-not-act',
    'allows-one-controller',
    'slow-replies',
)
MAX_SLOW_REPLY_MS = 60_000
MAX_CONTROL_BODY_BYTES = 64 * 1024
LOOPBACK_HOSTS = ('127.0.0.1', 'localhost', '::1')


class ControlError(Exception):
    """A control API request that must be answered with an HTTP error."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def active_faults() -> dict[str, dict[str, Any]]:
    with _state_lock:
        return copy.deepcopy(_faults)


def _to_raw_state_key(key: str) -> str:
    """Normalized key (input, zone2_input) back to the protocol's name (source, ...)."""
    if key == 'input':
        return 'source'
    if key.startswith('zone') and key.endswith('_input'):
        return key[: -len('input')] + 'source'
    return key


def normalize_state(raw: dict[str, Any]) -> dict[str, Any]:
    """Rename the protocol's `source` to the `input` the app and BDD steps use.

    Everything else keeps the protocol's own key (power, volume, mute, ...);
    per-zone devices use zoneN_<key>. Nested `zones` (if a protocol has it) pass through.
    """
    if 'input' in raw:
        return dict(raw)
    normalized: dict[str, Any] = {}
    for key, value in raw.items():
        if key == 'source':
            normalized['input'] = value
        elif key.startswith('zone') and key.endswith('_source'):
            normalized[key[: -len('source')] + 'input'] = value
        else:
            normalized[key] = value
    return normalized


def reset_twin(emulator: EmulatorClient) -> None:
    """Model defaults, empty log, no faults, every client disconnected."""
    with _emulator_lock:
        with _state_lock:
            clients = list(_clients)
            for client in clients:
                client.mark_dropped()
            _clients.clear()
            emulator.reset_state()
            _command_log.clear()
            _faults.clear()
            _stats.update(commands=0, connections=0, errors=0)
    # outside the locks, and without joining: handler threads exit on their own once woken
    for client in clients:
        client.hang_up()
    LOG.info('control reset: dropped_clients=%d', len(clients))


def set_fault(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    name = body.get('name')
    if name not in FAULT_NAMES:
        raise ControlError(400, f'unknown fault {name!r}; valid: {", ".join(FAULT_NAMES)}')
    params: dict[str, Any] = {}
    if name == 'slow-replies':
        delay_ms = body.get('delayMs')
        if isinstance(delay_ms, bool) or not isinstance(delay_ms, int):
            raise ControlError(400, 'slow-replies requires integer delayMs')
        if not 0 <= delay_ms <= MAX_SLOW_REPLY_MS:
            raise ControlError(400, f'delayMs must be 0..{MAX_SLOW_REPLY_MS}')
        params['delayMs'] = delay_ms
    victims: list[Server] = []
    with _emulator_lock:
        with _state_lock:
            _faults[name] = params
            if name == 'goes-offline':
                # hang up every live socket; state and the command log stay untouched
                victims = list(_clients)
                for victim in victims:
                    victim.mark_dropped()
                    _log_event(victim._client_id, 'dropped', 'goes-offline')
    for victim in victims:
        victim.hang_up()
    LOG.info('control fault set: name=%s, params=%s', name, params)
    return active_faults()


def clear_faults() -> None:
    with _state_lock:
        _faults.clear()
    LOG.info('control faults cleared')


def apply_front_panel(
    emulator: EmulatorClient, protocol: ProtocolDefinition, patch: Any
) -> dict[str, Any]:
    """Change state as if on the device itself, pushing an unsolicited update if defined."""
    if not isinstance(patch, dict) or not patch:
        raise ControlError(400, 'patch must be a non-empty object')

    with _emulator_lock:
        state = emulator.state
        raw_patch = {_to_raw_state_key(key): value for key, value in patch.items()}
        unknown = [key for key in raw_patch if not state.has(key)]
        if unknown:
            valid = sorted(normalize_state(state.to_dict()))
            raise ControlError(400, f'unknown state keys {unknown}; valid: {valid}')

        before = state.to_dict()
        snapshot = _snapshot_emulator(emulator)
        emulator.drain_notifications()  # drop anything left from earlier commands
        try:
            for key, value in raw_patch.items():
                state.set(key, value)
        except (KeyError, ValueError, TypeError) as e:
            _restore_emulator(emulator, snapshot)
            raise ControlError(400, f'invalid patch value: {e}') from e

        # private pyavcontrol helper: builds the protocol's own unsolicited messages
        emulator._generate_notifications(before)
        messages = emulator.drain_notifications()
        changed = state.diff(before)
        after = normalize_state(state.to_dict())

        with _state_lock:
            targets = list(_clients)
        delivered = 0
        for message in messages:
            text = message.decode('ascii', errors='replace').strip()
            for client in targets:
                try:
                    client.send(message)
                except OSError:
                    continue
                delivered += 1
                with _state_lock:
                    _append_log_entry(
                        CommandLogEntry(
                            timestamp=datetime.now(),
                            client_id=client._client_id,
                            command='front-panel',
                            response=text,
                            is_error=False,
                            kind='unsolicited',
                        )
                    )

    if not changed:
        status = 'no-change'
    elif messages and targets:
        status = 'pushed'
    elif messages:
        status = 'no-clients-connected'
    elif _protocol_defines_update(protocol, changed):
        status = 'not-pushed-feedback-level-off'
    else:
        status = 'not-pushed-protocol-defines-no-unsolicited-update'
    LOG.info('control front-panel: keys=%s, push=%s, delivered=%d', sorted(raw_patch), status, delivered)
    return {
        'applied': {key: after.get(key) for key in (normalize_state(raw_patch))},
        'state': after,
        'push': {
            'status': status,
            'messages': [m.decode('ascii', errors='replace').strip() for m in messages],
            'delivered': delivered,
        },
    }


def _protocol_defines_update(protocol: ProtocolDefinition, changed: dict[str, Any]) -> bool:
    for response in (protocol.responses or {}).values():
        updates = getattr(response, 'updates', None) or {}
        if any(key in updates for key in changed):
            return True
    return False


def log_view(since: int) -> dict[str, Any]:
    """Log entries after `since` expanded to rx/tx/connect/disconnect/refused events."""
    entries: list[dict[str, Any]] = []
    with _state_lock:
        for entry in _command_log:
            stamp = entry.timestamp.astimezone().isoformat(timespec='milliseconds')
            base = {'ts': stamp, 'client': entry.client_id}
            if entry.kind == 'command':
                if entry.seq > since:
                    rx: dict[str, Any] = {**base, 'seq': entry.seq, 'kind': 'rx', 'data': entry.command}
                    if entry.command_name:
                        rx['command'] = entry.command_name
                        rx['args'] = entry.args or {}
                    entries.append(rx)
                if entry.tx_seq and entry.tx_seq > since:
                    entries.append(
                        {**base, 'seq': entry.tx_seq, 'kind': 'tx', 'data': entry.response}
                    )
            elif entry.seq > since:
                kind = 'tx' if entry.kind == 'unsolicited' else entry.kind
                item = {**base, 'seq': entry.seq, 'kind': kind, 'data': entry.response or entry.command}
                if entry.kind == 'unsolicited':
                    item['unsolicited'] = True
                entries.append(item)
        return {
            'entries': entries,
            'next': _event_seq,
            'truncated': since < _evicted_through,
        }


def make_control_handler(
    emulator: EmulatorClient,
    protocol: ProtocolDefinition,
    model: str,
    tcp_port: int,
) -> type[BaseHTTPRequestHandler]:
    class ControlHandler(BaseHTTPRequestHandler):
        server_version = 'avemu-control'

        def log_message(self, format: str, *args: Any) -> None:
            LOG.debug('control http: client=%s, request=%s', self.client_address[0], format % args)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode()
            try:
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                # the caller gave up (its HTTP timeout) before the answer was ready
                LOG.info('control client disconnected before reply: path=%s, status=%d', self.path, status)

        def _read_body(self) -> dict[str, Any]:
            length = int(self.headers.get('Content-Length') or 0)
            if length > MAX_CONTROL_BODY_BYTES:
                raise ControlError(413, 'request body too large')
            if length == 0:
                return {}
            try:
                body = json.loads(self.rfile.read(length))
            except ValueError as e:
                raise ControlError(400, f'invalid JSON body: {e}') from e
            if not isinstance(body, dict):
                raise ControlError(400, 'JSON body must be an object')
            return body

        def _dispatch(self, method: str) -> None:
            url = urlparse(self.path)
            try:
                route = (method, url.path.rstrip('/') or '/')
                if route == ('GET', '/health'):
                    with _state_lock:
                        clients = len(_clients)
                    self._send_json(200, {'model': model, 'port': tcp_port, 'clients': clients})
                elif route == ('GET', '/state'):
                    with _emulator_lock:
                        state = normalize_state(emulator.state.to_dict())
                    self._send_json(200, {'model': model, 'state': state})
                elif route == ('GET', '/log'):
                    raw_since = parse_qs(url.query).get('since', ['0'])[0]
                    if not raw_since.isdigit():
                        raise ControlError(400, 'since must be a non-negative integer')
                    self._send_json(200, log_view(int(raw_since)))
                elif route == ('POST', '/reset'):
                    reset_twin(emulator)
                    self._send_json(200, {'ok': True, 'next': log_view(0)['next']})
                elif route == ('POST', '/front-panel'):
                    patch = self._read_body().get('patch')
                    self._send_json(200, apply_front_panel(emulator, protocol, patch))
                elif route == ('POST', '/faults'):
                    self._send_json(200, {'faults': set_fault(self._read_body())})
                elif route == ('DELETE', '/faults'):
                    clear_faults()
                    self._send_json(200, {'faults': {}})
                else:
                    raise ControlError(404, f'no route for {method} {url.path}')
            except ControlError as e:
                self._send_json(e.status, {'error': e.message})
            except Exception as e:
                LOG.error('control request failed: path=%s, err=%s', self.path, e, exc_info=e)
                self._send_json(500, {'error': 'internal error'})

        def do_GET(self) -> None:
            self._dispatch('GET')

        def do_POST(self) -> None:
            self._dispatch('POST')

        def do_DELETE(self) -> None:
            self._dispatch('DELETE')

    return ControlHandler


def start_control_server(
    host: str,
    port: int,
    emulator: EmulatorClient,
    protocol: ProtocolDefinition,
    model: str,
    tcp_port: int,
) -> ThreadingHTTPServer:
    """Serve the control API on a daemon thread; raises OSError if the bind fails."""
    if host not in LOOPBACK_HOSTS:
        LOG.warning('control api is unauthenticated and bound beyond loopback: host=%s', host)
    httpd = ThreadingHTTPServer((host, port), make_control_handler(emulator, protocol, model, tcp_port))
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True, name='avemu-control').start()
    LOG.info('control api listening: host=%s, port=%d', host, httpd.server_address[1])
    return httpd


def get_default_port(protocol: ProtocolDefinition) -> int | None:
    """Extract default IP port from protocol connection settings."""
    if protocol.connection and protocol.connection.ip:
        return protocol.connection.ip.port
    return None


def can_emulate(protocol: ProtocolDefinition) -> bool:
    """Text protocols and byte-framed binary ones; authenticated sessions are not emulated."""
    return not protocol.protocol.requires_auth and (
        is_binary(protocol) or protocol.is_simple_protocol()
    )


def list_supported_protocols(library: ProtocolLibrary) -> None:
    """Display all supported protocols in formatted columns.

    Shows text and binary protocols; authenticated ones are left out.
    """
    all_protocols = library.list_protocols()

    # authenticated protocols need session management that avemu does not emulate
    protocols = []
    excluded_count = 0
    for p in all_protocols:
        try:
            proto = library.load(p)
            if can_emulate(proto):
                protocols.append(p)
            else:
                excluded_count += 1
        except Exception:
            # Skip protocols that fail to load
            excluded_count += 1

    display_list = set()
    for p in protocols:
        display_list.add(p)
        display_list.add(p.replace('/', '_'))

    print('\nModels supported by avemu:\n')
    print(format_data_into_columns(sorted(display_list)))
    print('\nUse either format: mcintosh/mx160 or mcintosh_mx160')
    if excluded_count > 0:
        print(f'({excluded_count} authenticated protocols excluded)\n')
    else:
        print()


# ============================================================================
# KEYBOARD INPUT
# ============================================================================

def get_key_nonblocking(fd: int, timeout: float = 0.05) -> str | None:
    """Non-blocking key read from terminal."""
    import select
    readable, _, _ = select.select([fd], [], [], timeout)
    if readable:
        ch = os.read(fd, 3).decode('utf-8', errors='ignore')
        return ch
    return None


def handle_key(key: str | None, protocol: ProtocolDefinition) -> bool:
    """Handle keyboard input. Returns True if should quit."""
    global _tui_state

    if not key:
        return False

    # ctrl+c
    if key == '\x03':
        return True

    # escape
    if key == '\x1b' or key.startswith('\x1b'):
        # check for arrow keys
        if key == '\x1b[A':  # up arrow
            handle_navigation('up')
            return False
        elif key == '\x1b[B':  # down arrow
            handle_navigation('down')
            return False
        elif key == '\x1b':  # just escape
            if _tui_state.help_panel_visible:
                _tui_state.help_panel_visible = False
            elif _tui_state.license_panel_visible:
                _tui_state.license_panel_visible = False
            elif _tui_state.detail_popup_visible:
                _tui_state.detail_popup_visible = False
            elif _tui_state.search_active:
                _tui_state.search_active = False
                _tui_state.search_query = ''
            elif _tui_state.info_panel_visible:
                _tui_state.info_panel_visible = False
            else:
                _tui_state.selected_log_idx = -1
            return False

    # help/limitations panel toggle (?)
    if key == '?':
        _tui_state.help_panel_visible = not _tui_state.help_panel_visible
        return False

    # license panel toggle (L)
    if key in ('L', 'l') and not _tui_state.search_active:
        _tui_state.license_panel_visible = not _tui_state.license_panel_visible
        _tui_state.license_scroll_offset = 0
        return False

    # info panel toggle
    if key == 'i':
        if _tui_state.detail_popup_visible:
            _tui_state.detail_popup_visible = False
        else:
            _tui_state.info_panel_visible = not _tui_state.info_panel_visible
            _tui_state.scroll_offset = 0
            _tui_state.selected_cmd_idx = 0
        return False

    # search in info panel
    if key == '/' and _tui_state.info_panel_visible:
        _tui_state.search_active = True
        _tui_state.search_query = ''
        return False

    # navigation keys (also scroll license panel)
    if key in ('j', 'k'):
        if _tui_state.license_panel_visible:
            if key == 'j':
                _tui_state.license_scroll_offset += 1
            else:
                _tui_state.license_scroll_offset = max(0, _tui_state.license_scroll_offset - 1)
        else:
            handle_navigation('down' if key == 'j' else 'up')
        return False

    # enter - show detail
    if key == '\r' or key == '\n':
        if _tui_state.info_panel_visible:
            _tui_state.detail_popup_visible = True
        elif _tui_state.selected_log_idx >= 0:
            _tui_state.detail_popup_visible = True
        return False

    # search input (when search is active)
    if _tui_state.search_active:
        if key == '\x7f':  # backspace
            _tui_state.search_query = _tui_state.search_query[:-1]
        elif len(key) == 1 and key.isprintable():
            _tui_state.search_query += key
        return False

    return False


def handle_navigation(direction: str) -> None:
    """Handle up/down navigation."""
    global _tui_state

    if _tui_state.info_panel_visible:
        if direction == 'up':
            _tui_state.selected_cmd_idx = max(0, _tui_state.selected_cmd_idx - 1)
            if _tui_state.selected_cmd_idx < _tui_state.scroll_offset:
                _tui_state.scroll_offset = _tui_state.selected_cmd_idx
        else:
            _tui_state.selected_cmd_idx += 1
            # scroll if needed (handled in render)
    else:
        # navigate command log
        with _state_lock:
            max_idx = len(_tui_commands()) - 1

        if direction == 'up':
            if _tui_state.selected_log_idx < max_idx:
                _tui_state.selected_log_idx += 1
        else:
            _tui_state.selected_log_idx = max(-1, _tui_state.selected_log_idx - 1)


# ============================================================================
# TUI RENDERING
# ============================================================================

def run_with_rich_tui(
    server_socket: socket.socket,
    emulator: EmulatorClient,
    protocol: ProtocolDefinition,
    port: int,
) -> None:
    """Run server with beautiful Rich TUI."""
    import select
    import termios
    import tty

    from rich.console import Console, Group
    from rich.layout import Layout
    from rich.live import Live
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text

    console = Console()
    server_socket.setblocking(False)

    # extract protocol commands once
    protocol_commands = extract_command_info(protocol)

    def make_layout() -> Layout:
        layout = Layout()
        layout.split_column(
            Layout(name='header', size=3),
            Layout(name='main', ratio=1),
            Layout(name='footer', size=3),
        )
        layout['main'].split_row(
            Layout(name='left', ratio=1),
            Layout(name='right', ratio=2),
        )
        layout['left'].split_column(
            Layout(name='clients', ratio=1),
            Layout(name='state', ratio=2),
        )
        return layout

    def render_header() -> Panel:
        device_name = 'Unknown'
        if protocol.device:
            device_name = f'{protocol.device.manufacturer} {protocol.device.model}'

        ips = host_ip4_addresses()
        ip_str = f' ({", ".join(ips)})' if ips else ''

        header_text = Text()
        header_text.append('AVEmu', style='bold magenta')
        header_text.append(f' - {device_name}', style='cyan')
        header_text.append('  •  ', style='dim')
        header_text.append(f'port {port}', style='green')
        header_text.append(ip_str, style='dim')
        header_text.append('  ', style='dim')
        header_text.append('[i]', style='bold yellow')
        header_text.append(' Info', style='dim')

        return Panel(header_text, style='blue')

    def render_clients() -> Panel:
        with _state_lock:
            client_list = [c._client_id for c in _clients[:10]]
            count = len(_clients)

        if client_list:
            client_text = Text()
            for client in client_list:
                ip, cport = client.rsplit(':', 1)
                client_text.append('● ', style='green')
                client_text.append(f'{cport}', style='bold white')
                client_text.append(f' ({ip})\n', style='dim')
            if count > 10:
                client_text.append(f'... and {count - 10} more', style='dim')
        else:
            client_text = Text('No clients connected', style='dim italic')

        return Panel(
            client_text,
            title=f'[bold]Clients[/bold] ({count})',
            border_style='blue',
        )

    def render_state() -> Panel:
        try:
            state_dict = emulator.state.to_dict() if hasattr(emulator.state, 'to_dict') else {}
        except Exception:
            state_dict = {}

        if state_dict:
            table = Table(show_header=False, box=None, padding=(0, 1))
            table.add_column('Key', style='cyan')
            table.add_column('Value', style='white')
            for key, value in list(state_dict.items())[:12]:
                value_style = 'green' if value else 'red' if value is False else 'white'
                table.add_row(key, str(value), style=value_style)
            content = table
        else:
            content = Text('No state tracked', style='dim italic')

        return Panel(content, title='[bold]Device State[/bold]', border_style='green')

    def render_commands() -> Panel:
        with _state_lock:
            recent = _tui_commands()[-MAX_LOG_DISPLAY:]

        table = Table(show_header=True, box=None, padding=(0, 1))
        table.add_column('Time', style='dim', width=10)
        table.add_column('Client', style='cyan', width=8)
        table.add_column('Command', style='yellow', width=25)
        table.add_column('→', style='dim', width=1)
        table.add_column('Response', width=25)

        if recent:
            for idx, entry in enumerate(recent):
                time_str = entry.timestamp.strftime('%H:%M:%S')
                cmd_display = entry.command[:23] + '..' if len(entry.command) > 25 else entry.command
                resp_display = entry.response[:23] + '..' if len(entry.response) > 25 else entry.response
                client_port = entry.client_id.rsplit(':', 1)[1]

                # calculate selection index (from bottom)
                from_bottom = len(recent) - 1 - idx
                is_selected = from_bottom == _tui_state.selected_log_idx

                # styling
                if entry.is_error:
                    resp_text = Text(resp_display, style='bold red')
                    row_style = 'on dark_red' if is_selected else None
                else:
                    resp_text = Text(resp_display, style='green')
                    row_style = 'on blue' if is_selected else None

                # selection indicator
                if is_selected:
                    time_str = '▶ ' + time_str[2:]

                table.add_row(time_str, client_port, cmd_display, '→', resp_text, style=row_style)
        else:
            table.add_row('', '', Text('Waiting for commands...', style='dim italic'), '', '')

        nav_hint = ' [↑↓] Navigate  [Enter] Details' if _tui_state.selected_log_idx >= 0 else ' [↑↓] Select'
        return Panel(table, title=f'[bold]Command Log[/bold]{nav_hint}', border_style='yellow')

    def render_footer() -> Panel:
        with _state_lock:
            cmd_count = _stats['commands']
            conn_count = _stats['connections']
            error_count = _stats['errors']

        footer = Text()
        footer.append('Cmds: ', style='dim')
        footer.append(f'{cmd_count}', style='cyan bold')
        footer.append(' Err: ', style='dim')
        footer.append(f'{error_count}', style='red bold' if error_count > 0 else 'dim')
        footer.append(' Conn: ', style='dim')
        footer.append(f'{conn_count}', style='cyan bold')
        footer.append('  ', style='dim')
        footer.append('[i]', style='bold yellow')
        footer.append(' Protocol ', style='dim')
        footer.append('[?]', style='bold yellow')
        footer.append(' Help ', style='dim')
        footer.append('[L]', style='bold yellow')
        footer.append(' License ', style='dim')
        footer.append('[q]', style='bold red')
        footer.append(' Quit', style='dim')

        return Panel(footer, style='dim')

    def render_info_panel() -> Panel:
        """Render the protocol information panel."""
        content_parts = []

        # header
        device_name = 'Unknown'
        if protocol.device:
            device_name = f'{protocol.device.manufacturer} {protocol.device.model}'

        header = Text()
        header.append(f'Protocol: {device_name}', style='bold cyan')
        header.append('                                        ', style='dim')
        header.append('[i/ESC]', style='bold yellow')
        header.append(' Close', style='dim')
        content_parts.append(header)
        content_parts.append(Text(''))

        # search bar
        search_bar = Text()
        if _tui_state.search_active:
            search_bar.append('Search: [', style='dim')
            search_bar.append(_tui_state.search_query or '_', style='bold white on blue')
            search_bar.append(']', style='dim')
        else:
            search_bar.append('[/]', style='bold yellow')
            search_bar.append(' Search', style='dim')
        search_bar.append('    ', style='dim')
        search_bar.append('[j/k ↑↓]', style='bold yellow')
        search_bar.append(' Navigate', style='dim')
        search_bar.append('    ', style='dim')
        search_bar.append('[Enter]', style='bold yellow')
        search_bar.append(' Details', style='dim')
        content_parts.append(search_bar)
        content_parts.append(Text('─' * 70, style='dim'))

        # filter commands by search
        filtered_cmds = protocol_commands
        if _tui_state.search_query:
            query = _tui_state.search_query.lower()
            filtered_cmds = [
                c for c in protocol_commands
                if query in c['name'].lower() or query in c.get('description', '').lower()
            ]

        # render commands
        visible_count = 12
        start_idx = _tui_state.scroll_offset

        # ensure selection is visible
        if _tui_state.selected_cmd_idx >= start_idx + visible_count:
            _tui_state.scroll_offset = _tui_state.selected_cmd_idx - visible_count + 1
            start_idx = _tui_state.scroll_offset

        # clamp selected index
        if filtered_cmds:
            _tui_state.selected_cmd_idx = min(_tui_state.selected_cmd_idx, len(filtered_cmds) - 1)

        for idx, cmd in enumerate(filtered_cmds[start_idx:start_idx + visible_count]):
            actual_idx = start_idx + idx
            is_selected = actual_idx == _tui_state.selected_cmd_idx

            cmd_text = Text()

            # selection indicator
            if is_selected:
                cmd_text.append('▶ ', style='bold yellow')
            else:
                cmd_text.append('  ', style='dim')

            # command syntax (the actual command to send) - primary info
            syntax = cmd.get('command_syntax', '')
            cmd_text.append(f'{syntax:<20}', style='yellow bold' if is_selected else 'yellow')

            # description
            desc = cmd.get('description', '')[:45]
            cmd_text.append(f' {desc}', style='white' if is_selected else 'dim')

            content_parts.append(cmd_text)

            # show details if selected
            if is_selected:
                # response pattern
                if cmd.get('response_template') or cmd.get('response_pattern'):
                    resp_text = Text()
                    resp_text.append('      Response: ', style='dim')
                    resp_text.append(cmd.get('response_template') or cmd.get('response_pattern', ''), style='green')
                    content_parts.append(resp_text)

                # state changes - formatted nicely
                if cmd.get('state_changes'):
                    for key, value in cmd['state_changes'].items():
                        state_text = Text()
                        state_text.append('      Sets: ', style='dim')
                        state_text.append(f'{key}', style='cyan')
                        state_text.append(' = ', style='dim')
                        state_text.append(str(value), style='magenta')
                        content_parts.append(state_text)

        # scroll indicator
        if len(filtered_cmds) > visible_count:
            scroll_text = Text()
            scroll_text.append(f'\n  Showing {start_idx + 1}-{min(start_idx + visible_count, len(filtered_cmds))} of {len(filtered_cmds)}', style='dim')
            content_parts.append(scroll_text)

        return Panel(
            Group(*content_parts),
            title='[bold magenta]Protocol Information[/bold magenta]',
            border_style='magenta',
        )

    def wrap_long_text(label: str, value: str, style: str, max_width: int = 60) -> list[Text]:
        """Wrap long text with proper indentation for continuation lines."""
        lines = []
        label_width = len(label)
        indent = ' ' * label_width

        if len(value) <= max_width:
            t = Text()
            t.append(label, style='dim')
            t.append(value, style=style)
            lines.append(t)
        else:
            # first line with label
            first_chunk = value[:max_width]
            t = Text()
            t.append(label, style='dim')
            t.append(first_chunk, style=style)
            lines.append(t)

            # continuation lines with indent and visual marker
            remaining = value[max_width:]
            while remaining:
                chunk = remaining[:max_width]
                remaining = remaining[max_width:]
                cont = Text()
                cont.append(indent, style='dim')
                cont.append('↳ ', style='dim')
                cont.append(chunk, style=style)
                lines.append(cont)

        return lines

    def render_detail_popup() -> Panel:
        """Render detail popup for selected command or log entry."""
        content_parts = []

        if _tui_state.info_panel_visible:
            # show command detail
            if protocol_commands and _tui_state.selected_cmd_idx < len(protocol_commands):
                cmd = protocol_commands[_tui_state.selected_cmd_idx]

                header = Text()
                header.append(f'{cmd["name"]}', style='bold cyan')
                header.append(' - Command Details', style='dim')
                content_parts.append(header)
                content_parts.append(Text('─' * 60, style='dim'))

                if cmd.get('description'):
                    content_parts.append(Text(f'Description: {cmd["description"]}', style='white'))
                    content_parts.append(Text(''))

                # command syntax
                content_parts.append(Text('Syntax:', style='bold'))
                if cmd.get('command_syntax'):
                    syntax_text = Text()
                    syntax_text.append('  Send: ', style='dim')
                    syntax_text.append(cmd['command_syntax'], style='yellow bold')
                    content_parts.append(syntax_text)

                # arguments
                if cmd.get('args'):
                    content_parts.append(Text(''))
                    content_parts.append(Text('Arguments:', style='bold'))
                    for arg_name, arg_info in cmd['args'].items():
                        arg_text = Text()
                        arg_text.append(f'  {arg_name}', style='magenta bold')
                        if 'min' in arg_info and 'max' in arg_info:
                            arg_text.append(f'  Range: {arg_info["min"]} - {arg_info["max"]}', style='dim')
                        if arg_info.get('type'):
                            arg_text.append(f'  Type: {arg_info["type"]}', style='dim')
                        if 'default' in arg_info:
                            arg_text.append(f'  Default: {arg_info["default"]}', style='green')
                        content_parts.append(arg_text)

                # state changes
                if cmd.get('state_changes'):
                    content_parts.append(Text(''))
                    content_parts.append(Text('State Changes:', style='bold'))
                    for key, value in cmd['state_changes'].items():
                        state_text = Text()
                        state_text.append(f'  {key}', style='cyan')
                        state_text.append(' → ', style='dim')
                        state_text.append(str(value), style='green' if value else 'red')
                        content_parts.append(state_text)

                # response
                if cmd.get('response_pattern') or cmd.get('response_template'):
                    content_parts.append(Text(''))
                    content_parts.append(Text('Response:', style='bold'))
                    if cmd.get('response_template'):
                        resp_text = Text()
                        resp_text.append('  Template: ', style='dim')
                        resp_text.append(cmd['response_template'], style='green')
                        content_parts.append(resp_text)
                    if cmd.get('response_pattern'):
                        resp_text = Text()
                        resp_text.append('  Pattern: ', style='dim')
                        resp_text.append(cmd['response_pattern'], style='green dim')
                        content_parts.append(resp_text)
        else:
            # show command log detail
            with _state_lock:
                recent = _tui_commands()

            if _tui_state.selected_log_idx >= 0 and _tui_state.selected_log_idx < len(recent):
                entry = recent[-(1 + _tui_state.selected_log_idx)]

                header = Text()
                header.append('Command Detail', style='bold cyan')
                header.append('                    ', style='dim')
                header.append('[ESC]', style='bold yellow')
                header.append(' Close', style='dim')
                content_parts.append(header)
                content_parts.append(Text('─' * 50, style='dim'))

                content_parts.append(Text(f'Time:     {entry.timestamp.strftime("%H:%M:%S")}', style='dim'))

                ip, cport = entry.client_id.rsplit(':', 1)
                content_parts.append(Text(f'Client:   {cport} ({ip})', style='cyan'))

                # wrap long command
                for line in wrap_long_text('Command:  ', entry.command, 'yellow'):
                    content_parts.append(line)

                # wrap long response with appropriate style
                resp_style = 'bold red' if entry.is_error else 'green'
                for line in wrap_long_text('Response: ', entry.response, resp_style):
                    content_parts.append(line)

                content_parts.append(Text(''))
                if entry.is_error:
                    content_parts.append(Text('Status:   ❌ ERROR', style='bold red'))

                    # suggest similar commands
                    similar = find_similar_commands(entry.command, protocol)
                    if similar:
                        content_parts.append(Text(''))
                        content_parts.append(Text('Similar valid commands:', style='bold'))
                        for s in similar[:3]:
                            content_parts.append(Text(f'  • {s}', style='green'))
                else:
                    content_parts.append(Text('Status:   ✓ OK', style='bold green'))

        content_parts.append(Text(''))
        content_parts.append(Text('[ESC] Close', style='dim'))

        return Panel(
            Group(*content_parts),
            title='[bold]Details[/bold]',
            border_style='cyan',
        )

    def render_help_panel() -> Panel:
        """Render the emulator limitations/help panel."""
        content_parts = []

        header = Text()
        header.append('Emulator Limitations', style='bold yellow')
        header.append('                           ', style='dim')
        header.append('[?/ESC]', style='bold yellow')
        header.append(' Close', style='dim')
        content_parts.append(header)
        content_parts.append(Text('─' * 60, style='dim'))

        for line in LIMITATIONS_TEXT.strip().split('\n'):
            line_text = Text()
            if line.startswith('PURPOSE:') or line.startswith('LIMITATIONS:') or line.startswith('USE FOR:') or line.startswith('DO NOT USE FOR:'):
                line_text.append(line, style='bold cyan')
            elif line.strip().startswith('✓'):
                line_text.append(line, style='green')
            elif line.strip().startswith('✗'):
                line_text.append(line, style='red')
            elif line.strip().startswith('•'):
                line_text.append(line, style='white')
            else:
                line_text.append(line, style='dim' if not line.strip() else 'white')
            content_parts.append(line_text)

        content_parts.append(Text(''))
        content_parts.append(Text('[L] View License', style='dim'))

        return Panel(
            Group(*content_parts),
            title='[bold yellow]Help[/bold yellow]',
            border_style='yellow',
        )

    def render_license_panel() -> Panel:
        """Render the license panel with scrolling."""
        content_parts = []

        header = Text()
        header.append('License', style='bold magenta')
        header.append('                              ', style='dim')
        header.append('[L/ESC]', style='bold yellow')
        header.append(' Close  ', style='dim')
        header.append('[j/k]', style='bold yellow')
        header.append(' Scroll', style='dim')
        content_parts.append(header)
        content_parts.append(Text('─' * 70, style='dim'))

        # load license from file
        license_text = ''
        try:
            from pathlib import Path
            license_path = Path(__file__).parent / 'LICENSE'
            if license_path.exists():
                license_text = license_path.read_text()
            else:
                license_text = 'LICENSE file not found.'
        except Exception:
            license_text = 'Could not load LICENSE file.'

        lines = license_text.split('\n')
        visible_lines = 18
        start = _tui_state.license_scroll_offset
        end = min(start + visible_lines, len(lines))

        for line in lines[start:end]:
            line_text = Text()
            if line.startswith('Business Source License') or line.startswith('Parameters') or line.startswith('Terms') or line.startswith('Disclaimer'):
                line_text.append(line, style='bold cyan')
            elif line.startswith('-'):
                line_text.append(line, style='dim')
            elif line.strip().startswith('✅') or line.strip().startswith('- ✅'):
                line_text.append(line, style='green')
            elif line.strip().startswith('💼') or line.strip().startswith('- 💼'):
                line_text.append(line, style='yellow')
            else:
                line_text.append(line, style='white')
            content_parts.append(line_text)

        # scroll indicator
        if len(lines) > visible_lines:
            scroll_text = Text()
            scroll_text.append(f'\nLine {start + 1}-{end} of {len(lines)}', style='dim')
            if end < len(lines):
                scroll_text.append(' [j] More ↓', style='dim')
            if start > 0:
                scroll_text.append(' [k] Back ↑', style='dim')
            content_parts.append(scroll_text)

        return Panel(
            Group(*content_parts),
            title='[bold magenta]License[/bold magenta]',
            border_style='magenta',
        )

    def generate_display() -> Layout | Panel:
        # help panel takes precedence
        if _tui_state.help_panel_visible:
            return render_help_panel()

        # license panel
        if _tui_state.license_panel_visible:
            return render_license_panel()

        # detail popup takes precedence
        if _tui_state.detail_popup_visible:
            return render_detail_popup()

        # info panel is full screen
        if _tui_state.info_panel_visible:
            return render_info_panel()

        # normal layout
        layout = make_layout()
        layout['header'].update(render_header())
        layout['clients'].update(render_clients())
        layout['state'].update(render_state())
        layout['right'].update(render_commands())
        layout['footer'].update(render_footer())
        return layout

    stdin_fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(stdin_fd)

    try:
        tty.setcbreak(stdin_fd)

        with Live(generate_display(), console=console, refresh_per_second=4, screen=True) as live:
            while True:
                # handle keyboard input
                key = get_key_nonblocking(stdin_fd, 0.05)
                if handle_key(key, protocol):
                    break

                # handle connections
                try:
                    readable, _, _ = select.select([server_socket], [], [], 0.05)
                    if readable:
                        sock, address = server_socket.accept()
                        accept_client(sock, address, emulator, protocol)
                except BlockingIOError:
                    pass

                live.update(generate_display())

    except KeyboardInterrupt:
        pass
    finally:
        termios.tcsetattr(stdin_fd, termios.TCSADRAIN, old_settings)

    console.print('\n[yellow]Shutting down...[/yellow]')


def run_demo_traffic(port: int) -> None:
    """Generate demo traffic in a background thread."""
    import time as _time

    def _send_demo_commands():
        _time.sleep(2.0)  # wait for server to start
        demo_commands = [
            '!ON', '!PLAY', '!BADCMD', '!STATE?',
            '!VOL(999)', '!PAUSE', '!STOP', '!OFF'
        ]
        for cmd in demo_commands:
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.settimeout(2.0)
                sock.connect(('localhost', port))
                sock.send((cmd + '\r\n').encode())
                try:
                    sock.recv(1024)
                except socket.timeout:
                    pass
                _time.sleep(0.8)
                sock.close()
                _time.sleep(0.2)
            except Exception:
                _time.sleep(0.5)

    demo_thread = threading.Thread(target=_send_demo_commands, daemon=True)
    demo_thread.start()


def run_simple(
    server_socket: socket.socket,
    emulator: EmulatorClient,
    protocol: ProtocolDefinition,
) -> None:
    """Run server without TUI."""
    try:
        while True:
            sock, address = server_socket.accept()
            accept_client(sock, address, emulator, protocol)
    except KeyboardInterrupt:
        LOG.info('shutting down')


def main() -> None:
    parser = argparse.ArgumentParser(
        description='avemu - Test server that emulates A/V device protocols',
        usage='avemu [model] [options]',
    )
    parser.add_argument(
        'model',
        nargs='?',
        help='device model (e.g. mcintosh/mx160 or mcintosh_mx160)',
    )
    parser.add_argument(
        '--port',
        help=f"port to listen on (default: device's default or {DEFAULT_PORT})",
        type=int,
        default=DEFAULT_PORT,
    )
    parser.add_argument(
        '--supported',
        help='list supported models',
        action='store_true',
    )
    parser.add_argument(
        '--host',
        help='listener host (default=0.0.0.0)',
        default='0.0.0.0',
    )
    parser.add_argument(
        '-d', '--debug',
        action='store_true',
        help='verbose logging',
    )
    parser.add_argument(
        '--no-tui',
        action='store_true',
        help='disable TUI (TUI is enabled by default in terminals)',
    )
    parser.add_argument(
        '-q', '--quiet',
        action='store_true',
        help='minimal output',
    )
    parser.add_argument(
        '--demo',
        action='store_true',
        help='auto-generate demo traffic (for recordings)',
    )
    parser.add_argument(
        '--control-port',
        type=int,
        default=None,
        help='serve the test-control HTTP API on this port (disabled by default)',
    )
    parser.add_argument(
        '--control-host',
        default='127.0.0.1',
        help='control API bind address (default=127.0.0.1; unauthenticated, keep it local)',
    )
    args = parser.parse_args()

    # configure logging
    if args.quiet:
        coloredlogs.install(level='WARNING')
    elif args.debug:
        coloredlogs.install(level='DEBUG')
    else:
        coloredlogs.install(level='INFO')

    library = ProtocolLibrary()

    if args.supported:
        list_supported_protocols(library)
        return

    if not args.model:
        parser.error('--model is required unless using --supported')

    protocol_id = normalize_protocol_id(args.model)

    try:
        protocol = library.load(protocol_id)
    except Exception as e:
        LOG.error("failed to load protocol '%s': err=%s", args.model, e)
        print(f"\nError: Could not find model '{args.model}'")
        print('Use --supported to list available models\n')
        sys.exit(1)

    LOG.info(
        'loaded protocol: manufacturer=%s, model=%s',
        protocol.device.manufacturer if protocol.device else 'unknown',
        protocol.device.model if protocol.device else 'unknown',
    )

    if not can_emulate(protocol):
        print(f'Warning: {args.model} uses an authenticated protocol.')
        print('Session handling is not emulated, so control may not work correctly.')

    if avemu_denon.applies_to(protocol):
        avemu_denon.prepare_protocol(protocol)

    emulator = EmulatorClient(protocol)

    port = args.port
    if port == DEFAULT_PORT:
        if device_port := get_default_port(protocol):
            port = device_port
            LOG.info('using device default port: port=%d', port)

    all_ips = ''
    if args.host == '0.0.0.0':
        ips = host_ip4_addresses()
        if ips:
            all_ips = f" (also on {','.join(ips)})"

    LOG.info('emulating %s on socket://%s:%d/%s', args.model, args.host, port, all_ips)

    server_socket = None
    try:
        server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server_socket.bind((args.host, port))
        server_socket.listen(5)

        if args.control_port is not None:
            try:
                start_control_server(
                    args.control_host, args.control_port, emulator, protocol, protocol_id, port
                )
            except OSError as e:
                LOG.error(
                    'failed to bind control api: host=%s, port=%d, err=%s',
                    args.control_host, args.control_port, e,
                )
                sys.exit(1)

        # start demo traffic generator if requested
        if args.demo:
            run_demo_traffic(port)

        use_tui = not args.no_tui and not args.quiet and sys.stdout.isatty()
        if use_tui:
            if sys.platform == 'win32':
                LOG.warning('TUI not supported on Windows, using simple mode')
                run_simple(server_socket, emulator, protocol)
            else:
                run_with_rich_tui(server_socket, emulator, protocol, port)
        else:
            run_simple(server_socket, emulator, protocol)

    except OSError as e:
        LOG.error('failed to bind: host=%s, port=%d, err=%s', args.host, port, e)
        sys.exit(1)
    finally:
        if server_socket:
            try:
                server_socket.close()
            except Exception:
                pass


if __name__ == '__main__':
    main()
