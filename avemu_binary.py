"""Binary emulation engine: byte frames in, byte frames out.

The text emulator splits a stream on a terminator and matches decoded lines. A
binary protocol has neither: a frame ends where its template ends (or where its
length byte says), and 0x00, 0x0A and 0x0D are ordinary data. This engine frames
the stream on bytes, matches commands with :mod:`pyavcontrol.binary`, and builds
replies as bytes. Device state lives in the shared ``EmulatorClient``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from pyavcontrol import EmulatorClient, binary
from pyavcontrol.commands import CommandBuilder
from pyavcontrol.schema import ProtocolDefinition

LOG = logging.getLogger('avemu.binary')

# largest packet read before the stream is declared garbage; a real frame is tens of bytes
MAX_FRAME_BYTES = 1024


@dataclass(frozen=True)
class Exchange:
    """One frame taken off the wire and the device's reply to it."""

    frame: bytes
    command: str | None  # group.action, None when no catalog command matches
    args: dict[str, Any]
    reply: bytes


def is_binary(protocol: ProtocolDefinition) -> bool:
    return protocol.protocol.encoding == 'binary'


def to_hex(data: bytes) -> str:
    return data.hex(' ').upper()


class BinaryEngine:
    """Frames a byte stream, applies each command to device state, builds the reply."""

    def __init__(self, emulator: EmulatorClient, protocol: ProtocolDefinition) -> None:
        self._emulator = emulator
        self._protocol = protocol
        self._builder = CommandBuilder(protocol)
        self._envelope = binary.envelope_for(protocol)
        self._frames: list[binary.FrameTemplate] = []
        for _group, _action, command in self._builder._iter_commands():
            if command.command:
                try:
                    self._frames.append(binary.compile_frame(command.command))
                except binary.FrameError as e:
                    LOG.warning('command frame skipped: template=%r, error=%s', command.command, e)

    # -- framing ---------------------------------------------------------

    def feed(self, buffer: bytes) -> tuple[list[Exchange], bytes]:
        """Consume every whole frame in ``buffer``; return the exchanges and the unread rest."""
        exchanges: list[Exchange] = []
        while buffer:
            kind, size = self._next_frame(buffer)
            if kind == 'partial':
                break
            if kind == 'junk':
                LOG.debug('dropping byte outside any frame: byte=%02X', buffer[0])
                buffer = buffer[1:]
                continue
            assert size is not None
            exchanges.append(self.handle(buffer[:size]))
            buffer = buffer[size:]
        if len(buffer) > MAX_FRAME_BYTES:
            LOG.warning('discarding oversized partial frame: bytes=%d', len(buffer))
            buffer = b''
        return exchanges, buffer

    def _next_frame(self, buffer: bytes) -> tuple[str, int | None]:
        """``('frame', size)``, ``('partial', None)`` or ``('junk', None)`` for the buffer start."""
        envelope = self._envelope
        if envelope is not None and envelope.length_prefix:
            size = buffer[0]
            if size < 2:
                return 'junk', None
            return ('frame', size) if len(buffer) >= size else ('partial', None)

        extra = 1 if envelope is not None and envelope.checksum else 0
        best: tuple[int, int] | None = None  # (fixed bytes, size)
        partial = False
        for frame in self._frames:
            status, size = frame.prefix_status(buffer)
            if status == 'partial':
                partial = True
            elif status == 'complete' and size is not None and (
                best is None or frame.literal_size > best[0]
            ):
                best = (frame.literal_size, size + extra)
        if best is not None and len(buffer) >= best[1]:
            return 'frame', best[1]
        if best is not None or partial:
            return 'partial', None
        return 'junk', None

    # -- one frame -------------------------------------------------------

    def handle(self, frame: bytes) -> Exchange:
        """Apply one whole frame to the device and build its reply (empty when it is silent)."""
        match = self._builder.match_command(frame)
        if match is None:
            LOG.warning('unrecognized frame: frame=%s', to_hex(frame))
            return Exchange(frame, None, {}, b'')

        name = f'{match.group}.{match.action}'
        try:
            self._apply(match.group, match.action, match.args)
        except (ValueError, KeyError) as e:
            # the device would refuse it; binary protocols rarely define an error frame
            LOG.warning('command rejected: command=%s, error=%s', name, e)
            return Exchange(frame, name, match.args, b'')
        reply = self._reply(match.group, match.action, match.args)
        return Exchange(frame, name, match.args, reply)

    def _command(self, group: str, action: str) -> Any:
        return self._emulator._get_command_definition(group, action)

    def _state_key(self, name: str, args: dict[str, Any]) -> str | None:
        """State variable for a field: ``zone2_volume`` for zone 2, else ``volume``."""
        state = self._emulator.state
        zone = args.get('zone')
        if isinstance(zone, int) and zone >= 2 and state.has(f'zone{zone}_{name}'):
            return f'zone{zone}_{name}'
        return name if state.has(name) else None

    def _apply(self, group: str, action: str, args: dict[str, Any]) -> None:
        command = self._command(group, action)
        if command is None:
            return
        declared = command.state_change or command.state_delta or command.state_toggle
        if declared:
            self._emulator._apply_state_changes(group, action, args)
            return
        if action in ('on', 'off', 'toggle'):
            # power.on / mute.off: the action says what happens to the variable named like the group
            key = self._state_key(group, args)
            if key is not None:
                current = self._emulator.state.get(key)
                value = (not current) if action == 'toggle' else action == 'on'
                self._emulator.state.set(key, value if isinstance(current, bool) else int(value))
                return
        # most binary catalogs do not declare state_change; a setter whose argument shares
        # a name with a state variable (volume.set {volume}) stores it
        for name, value in args.items():
            key = self._state_key(name, args)
            if key is None or name == 'zone':
                continue
            is_flag = isinstance(self._emulator.state.get(key), bool)
            self._emulator.state.set(key, bool(value) if is_flag else value)

    def _field(self, group: str, action: str, name: str, args: dict[str, Any]) -> Any:
        """Wire value for a reply field: the request's own argument, else the state."""
        if name in args:
            return args[name]
        key = self._state_key(name, args) or (group if self._emulator.state.has(group) else None)
        if key is None:
            return 0
        raw = self._emulator.state.get(key)
        encoded = self._emulator._response_parser._encode_value(raw, group, action, name)
        return int(encoded) if str(encoded).lstrip('-').isdigit() else encoded

    def _reply(self, group: str, action: str, args: dict[str, Any]) -> bytes:
        command = self._command(group, action)
        response = getattr(command, 'response', None)
        pattern = getattr(response, 'pattern', None)
        if not pattern:
            return b''
        try:
            if '(?P<' in pattern:
                # a regex reply (some catalogs write text replies for binary devices)
                names = _group_names(pattern)
                values = {n: self._field(group, action, n, args) for n in names}
                body = self._emulator._response_parser.generate(group, action, {**args, **values})
                return body or b''
            frame = binary.compile_frame(pattern)
            kinds = frame.kinds
            values = {n: self._field(group, action, n, args) for n in frame.required}
            for name, value in values.items():
                if kinds[name] != 'raw' and not _is_number(value):
                    values[name] = 0  # the state has nothing numeric for this field
            body = frame.build(values)
            return self._envelope.wrap(body) if self._envelope else body
        except (binary.FrameError, ValueError, KeyError) as e:
            LOG.warning('reply not built: command=%s.%s, error=%s', group, action, e)
            return b''


def _is_number(value: Any) -> bool:
    if isinstance(value, bool | int):
        return True
    try:
        int(str(value), 0)
    except ValueError:
        return False
    return True


def _group_names(pattern: str) -> list[str]:
    import re

    return re.findall(r'\(\?P<(\w+)>', pattern)
