"""Protocol health checks — validates every loadable protocol works with avemu.

Catches systemic issues like:
- Commands parsed as wrong type (Command vs CommandGroup)
- Empty command dictionaries (bad inheritance chain)
- Response generation returning raw regex patterns
- Bool/type encoding producing Python literals in wire responses
- Command matching failures for the protocol's own commands
- Unsupported encodings preventing emulation
"""

from __future__ import annotations

import codecs
import re

import pytest

from pyavcontrol import EmulatorClient, ProtocolLibrary
from pyavcontrol.schema import Command, CommandGroup, ProtocolDefinition


@pytest.fixture(scope='module')
def library() -> ProtocolLibrary:
    return ProtocolLibrary()


def _loadable_protocols(library: ProtocolLibrary) -> list[str]:
    """Return protocol IDs that load without schema errors."""
    loadable = []
    for pid in sorted(library.list_protocols()):
        try:
            library.load(pid)
            loadable.append(pid)
        except Exception:
            pass
    return loadable


def _wire_template(template: str) -> str:
    """A parameterless template as sent: literal braces are written doubled."""
    return template.replace('{{', '{').replace('}}', '}')


def _encoding_supported(encoding: str) -> bool:
    """Check if Python's codec system supports this encoding."""
    try:
        codecs.lookup(encoding)
        return True
    except LookupError:
        return False


def _emulatable_protocols(library: ProtocolLibrary, loadable_ids: list[str]) -> list[str]:
    """Return protocols that have commands and a supported encoding."""
    result = []
    for pid in loadable_ids:
        proto = library.load(pid)
        if not proto.commands:
            continue
        if not _encoding_supported(proto.protocol.encoding):
            continue
        result.append(pid)
    return result


@pytest.fixture(scope='module')
def loadable_ids(library: ProtocolLibrary) -> list[str]:
    return _loadable_protocols(library)


@pytest.fixture(scope='module')
def emulatable_ids(library: ProtocolLibrary, loadable_ids: list[str]) -> list[str]:
    return _emulatable_protocols(library, loadable_ids)


# ---------------------------------------------------------------------------
# Health checks
# ---------------------------------------------------------------------------


class TestProtocolsLoad:
    """Every registered protocol should load without schema errors."""

    def test_all_load(self, library: ProtocolLibrary) -> None:
        failures: list[str] = []
        for pid in sorted(library.list_protocols()):
            try:
                library.load(pid)
            except Exception as exc:
                failures.append(f'{pid}: {type(exc).__name__}: {exc}')
        if failures:
            pytest.fail(
                f'{len(failures)} protocols fail to load:\n'
                + '\n'.join(f'  - {f}' for f in failures)
            )


# spec-grade protocols whose command list has not been transcribed from the manual yet
# (stub `commands:` sections). Each needs the manual; remove an entry once it is modeled.
KNOWN_UNMODELED = {
    'classe/sigma-ssp-mkii',
    'classe/ssp300',
}


class TestProtocolCommandsExist:
    """A protocol that claims a documented control interface must model commands.

    The catalog also lists devices honestly as unspecified: abstract bases, devices with
    no control interface, and `tested_against: none` entries (a serial port exists but no
    command set has been documented). Inventing commands for those would be worse than an
    empty list, so they are exempt. Command families count as modeled commands.
    """

    def test_has_commands(self, library: ProtocolLibrary, loadable_ids: list[str]) -> None:
        missing: list[str] = []
        for pid in loadable_ids:
            proto = library.load(pid)
            if proto.commands or proto.device.abstract or pid in KNOWN_UNMODELED:
                continue
            raw = library._resolve_with_inheritance(pid, [])
            if (raw.get('verification') or {}).get('tested_against', 'none') == 'none':
                continue
            if raw.get('command_families'):
                continue
            conn = raw.get('connection') or {}
            if not (conn.get('rs232') or conn.get('ip')):
                continue
            missing.append(pid)
        if missing:
            pytest.fail(
                f'{len(missing)} documented protocols have zero commands:\n'
                + '\n'.join(f'  - {p}' for p in missing)
            )

    def test_known_unmodeled_entries_are_still_unmodeled(self, library: ProtocolLibrary) -> None:
        """Fail when a stub gets modeled, so the exemption list does not rot."""
        modeled = [pid for pid in sorted(KNOWN_UNMODELED) if library.load(pid).commands]
        assert not modeled, f'now modeled, remove from KNOWN_UNMODELED: {modeled}'


class TestSupportedEncoding:
    """Track protocols that need a non-text emulation engine.

    Some protocols use encodings that Python's codec system doesn't
    recognize because they aren't text-based:

    - ``binary``: Raw binary framing (Arcam, Lexicon MC, Parasound HALO,
      Primare, Crown HiQnet, Marantz BD, JVC). Structured byte packets with
      headers, checksums, and fixed-length fields. avemu serves these with
      its byte-level engine (``avemu_binary.py``, tested in
      ``test_binary_engine.py``); the text sweeps below skip them.

    - ``json``: HTTP/WebSocket APIs (Monoprice Monolith HTP-1).
      JSON payloads over HTTP, not serial byte streams.

    ``json`` and the rest are excluded from emulation (`_emulatable_protocols`).
    This test only rejects encodings that are neither a
    Python codec nor one of the known non-text kinds.
    """

    # encodings that need a non-text engine; anything else unrecognized is a typo
    NON_TEXT_ENCODINGS = {'binary', 'json', 'xml', 'none'}

    def test_encodings_supported(self, library: ProtocolLibrary, loadable_ids: list[str]) -> None:
        unknown: list[str] = []
        for pid in loadable_ids:
            proto = library.load(pid)
            encoding = proto.protocol.encoding
            if not _encoding_supported(encoding) and encoding not in self.NON_TEXT_ENCODINGS:
                unknown.append(f'{pid}: encoding={encoding!r}')
        if unknown:
            pytest.fail(
                f'{len(unknown)} protocols have an unrecognized encoding:\n'
                + '\n'.join(f'  - {u}' for u in unknown)
            )


class TestNoEmptyCommandGroups:
    """Flat commands should parse as Command, not CommandGroup with empty actions.

    If a flat command is parsed as CommandGroup, it means the schema
    validator couldn't validate it as Command (e.g., string response field).
    """

    def test_no_empty_groups(self, library: ProtocolLibrary, loadable_ids: list[str]) -> None:
        broken: list[str] = []
        for pid in loadable_ids:
            proto = library.load(pid)
            for name, cmd in proto.commands.items():
                if isinstance(cmd, CommandGroup) and not cmd.commands:
                    broken.append(f'{pid}: {name}')
        if broken:
            pytest.fail(
                f'{len(broken)} commands parsed as empty CommandGroup:\n'
                + '\n'.join(f'  - {b}' for b in broken)
            )


class TestCommandMatchRoundtrip:
    """Commands built from their own templates should match back.

    For each command, format the template with dummy values and verify
    match_command() can identify it.
    """

    def test_own_commands_match(
        self, library: ProtocolLibrary, emulatable_ids: list[str]
    ) -> None:
        failures: list[str] = []
        for pid in emulatable_ids:
            proto = library.load(pid)
            emu = EmulatorClient(proto)
            cb = emu._command_builder
            eol = proto.protocol.command_eol or '\r'

            for group, action, command in cb._iter_commands():
                # skip commands with params we can't auto-fill
                if command.args:
                    continue
                if not command.command:
                    # parse-only status lines, HTTP and type/code commands have no
                    # serial frame to send, so there is nothing to match back
                    continue
                raw = (_wire_template(command.command) + eol).encode(proto.protocol.encoding)
                match = cb.match_command(raw)
                if match is None:
                    failures.append(f'{pid}: {group}.{action} ({command.command!r})')

        if failures:
            pytest.fail(
                f'{len(failures)} commands fail to match their own template:\n'
                + '\n'.join(f'  - {f}' for f in failures)
            )


class TestNoRawRegexInResponses:
    """Response generation should never contain raw regex patterns.

    Sends each parameterless command and checks the response for
    (?P< patterns, which indicate failed template substitution.
    """

    def test_no_regex_in_responses(
        self, library: ProtocolLibrary, emulatable_ids: list[str]
    ) -> None:
        failures: list[str] = []
        errors: list[str] = []
        for pid in emulatable_ids:
            proto = library.load(pid)
            try:
                emu = EmulatorClient(proto)
            except Exception as exc:
                errors.append(f'{pid}: EmulatorClient init: {exc}')
                continue
            cb = emu._command_builder
            eol = proto.protocol.command_eol or '\r'

            for group, action, command in cb._iter_commands():
                if command.args:
                    continue
                raw = (_wire_template(command.command) + eol).encode(proto.protocol.encoding)
                try:
                    response = emu.process_command(raw)
                except Exception as exc:
                    errors.append(f'{pid}: {group}.{action}: {type(exc).__name__}: {exc}')
                    continue
                decoded = response.decode(proto.protocol.encoding, errors='replace')
                if '(?P<' in decoded:
                    failures.append(f'{pid}: {group}.{action} -> {decoded.strip()!r}')

        all_issues = failures + [f'ERROR {e}' for e in errors]
        if all_issues:
            pytest.fail(
                f'{len(failures)} responses contain raw regex patterns'
                + (f' ({len(errors)} protocol errors)' if errors else '')
                + ':\n'
                + '\n'.join(f'  - {i}' for i in all_issues)
            )


class TestNoPythonLiteralsInResponses:
    """Response generation should never contain Python bool/None literals.

    Checks for literal 'True', 'False', 'None' in responses which
    indicate missing type encoding.
    """

    _BAD_LITERALS = re.compile(r'\b(True|False|None)\b')

    def test_no_python_literals(
        self, library: ProtocolLibrary, emulatable_ids: list[str]
    ) -> None:
        failures: list[str] = []
        errors: list[str] = []
        for pid in emulatable_ids:
            proto = library.load(pid)
            try:
                emu = EmulatorClient(proto)
            except Exception as exc:
                errors.append(f'{pid}: EmulatorClient init: {exc}')
                continue
            cb = emu._command_builder
            eol = proto.protocol.command_eol or '\r'

            for group, action, command in cb._iter_commands():
                if command.args:
                    continue
                raw = (_wire_template(command.command) + eol).encode(proto.protocol.encoding)
                try:
                    response = emu.process_command(raw)
                except Exception as exc:
                    errors.append(f'{pid}: {group}.{action}: {type(exc).__name__}: {exc}')
                    continue
                decoded = response.decode(proto.protocol.encoding, errors='replace')
                match = self._BAD_LITERALS.search(decoded)
                if match:
                    failures.append(
                        f'{pid}: {group}.{action} -> {decoded.strip()!r} '
                        f'(contains {match.group()!r})'
                    )

        all_issues = failures + [f'ERROR {e}' for e in errors]
        if all_issues:
            pytest.fail(
                f'{len(failures)} responses contain Python literals'
                + (f' ({len(errors)} protocol errors)' if errors else '')
                + ':\n'
                + '\n'.join(f'  - {i}' for i in all_issues)
            )
