"""Binary emulation: byte frames in, byte frames out, for protocols with `encoding: binary`.

Real catalog protocols are used throughout (Arcam AVR20, Mark Levinson No5101, JVC DLA-NZ7), and the
TCP tests start a real avemu process. Bytes are written as hex so a 0x00, 0x0A or 0x80 in a frame
is visible in the assertion.
"""

from __future__ import annotations

import select
import socket
import time
from collections.abc import Iterator
from typing import Any

import pytest
from pyavcontrol import EmulatorClient, ProtocolLibrary, binary
from pyavcontrol.commands import CommandBuilder
from pyavcontrol.responses import ResponseParser
from pyavcontrol.schema import ProtocolDefinition

from avemu_binary import BinaryEngine
from tests.test_control_api import Twin, spawn_twin


def hx(text: str) -> bytes:
    return bytes.fromhex(text.replace(' ', ''))


@pytest.fixture(scope='module')
def library() -> ProtocolLibrary:
    return ProtocolLibrary()


def make_engine(library: ProtocolLibrary, model: str) -> BinaryEngine:
    protocol = library.load(model)
    return BinaryEngine(EmulatorClient(protocol), protocol)


def ask(engine: BinaryEngine, frame: bytes) -> bytes:
    """Reply to one whole frame."""
    exchanges, rest = engine.feed(frame)
    assert rest == b''
    assert len(exchanges) == 1
    return exchanges[0].reply


class TestArcamAvr20:
    def test_volume_query_answers_with_the_default_volume_byte(self, library: ProtocolLibrary) -> None:
        engine = make_engine(library, 'arcam/avr20')
        # AVR20 boots at volume 30 = 0x1E
        assert ask(engine, hx('21 01 0D 01 F0 0D')) == hx('21 01 0D 00 01 1E 0D')

    def test_set_then_query_round_trips_the_byte(self, library: ProtocolLibrary) -> None:
        engine = make_engine(library, 'arcam/avr20')
        ask(engine, hx('21 01 0D 01 32 0D'))
        assert ask(engine, hx('21 01 0D 01 F0 0D')) == hx('21 01 0D 00 01 32 0D')

    def test_zone_two_keeps_its_own_volume(self, library: ProtocolLibrary) -> None:
        engine = make_engine(library, 'arcam/avr20')
        ask(engine, hx('21 02 0D 01 07 0D'))
        assert ask(engine, hx('21 02 0D 01 F0 0D')) == hx('21 02 0D 00 01 07 0D')
        assert ask(engine, hx('21 01 0D 01 F0 0D')) == hx('21 01 0D 00 01 1E 0D')

    def test_a_zero_byte_inside_the_frame_is_data_not_a_terminator(self, library: ProtocolLibrary) -> None:
        engine = make_engine(library, 'arcam/avr20')
        ask(engine, hx('21 01 0D 01 00 0D'))
        assert ask(engine, hx('21 01 0D 01 F0 0D')) == hx('21 01 0D 00 01 00 0D')

    def test_a_frame_dribbled_in_one_byte_at_a_time_is_answered_once(self, library: ProtocolLibrary) -> None:
        engine = make_engine(library, 'arcam/avr20')
        frame = hx('21 01 0D 01 F0 0D')
        buffer = b''
        replies: list[bytes] = []
        for byte in frame:
            exchanges, buffer = engine.feed(buffer + bytes([byte]))
            replies += [e.reply for e in exchanges]
        assert replies == [hx('21 01 0D 00 01 1E 0D')]
        assert buffer == b''

    def test_two_frames_in_one_read_get_two_replies_in_order(self, library: ProtocolLibrary) -> None:
        engine = make_engine(library, 'arcam/avr20')
        exchanges, rest = engine.feed(hx('21 01 0D 01 F0 0D') + hx('21 01 00 01 F0 0D'))
        assert [e.reply for e in exchanges] == [
            hx('21 01 0D 00 01 1E 0D'),
            hx('21 01 00 00 01 00 0D'),
        ]
        assert rest == b''

    def test_bytes_outside_any_frame_are_skipped_to_the_next_frame(self, library: ProtocolLibrary) -> None:
        engine = make_engine(library, 'arcam/avr20')
        exchanges, rest = engine.feed(hx('FF 00 99') + hx('21 01 0D 01 F0 0D'))
        assert [e.reply for e in exchanges] == [hx('21 01 0D 00 01 1E 0D')]
        assert rest == b''

    def test_an_unfinished_frame_is_kept_for_the_next_read(self, library: ProtocolLibrary) -> None:
        engine = make_engine(library, 'arcam/avr20')
        exchanges, rest = engine.feed(hx('21 01 0D'))
        assert exchanges == []
        assert rest == hx('21 01 0D')

    def test_a_command_with_no_documented_reply_is_silent(self, library: ProtocolLibrary) -> None:
        engine = make_engine(library, 'arcam/avr20')
        assert ask(engine, hx('21 01 08 02 10 10 0D')) == b''  # volume up via RC5


class TestMarkLevinsonNo5101:
    def test_power_query_replies_with_the_documented_frame(self, library: ProtocolLibrary) -> None:
        engine = make_engine(library, 'mark-levinson/no5101')
        assert ask(engine, hx('21 01 00 01 F0 0D')) == hx('21 01 00 00 01 00 0D')

    def test_power_on_is_echoed_and_the_next_query_says_on(self, library: ProtocolLibrary) -> None:
        engine = make_engine(library, 'mark-levinson/no5101')
        assert ask(engine, hx('21 01 08 02 14 7B 0D')) == hx('21 01 08 00 02 14 7B 0D')
        assert ask(engine, hx('21 01 00 01 F0 0D')) == hx('21 01 00 00 01 01 0D')


class TestJvcProjector:
    # JVC: 0x21 0x89 0x01 header, ASCII body, 0x0A terminator; the header byte 0x89 is above 0x7F
    def test_the_header_and_newline_frame_is_recognized(self, library: ProtocolLibrary) -> None:
        engine = make_engine(library, 'jvc/dla-nz7')
        exchanges, rest = engine.feed(hx('21 89 01') + b'PW?' + hx('0A'))
        assert [e.command for e in exchanges] == ['power.get']
        assert exchanges[0].reply.startswith(b'PW')
        assert rest == b''

    def test_the_command_frame_is_not_split_on_the_newline_inside_a_partial_read(
        self, library: ProtocolLibrary
    ) -> None:
        engine = make_engine(library, 'jvc/dla-nz7')
        exchanges, rest = engine.feed(hx('21 89 01') + b'PW?')
        assert exchanges == []
        assert rest == hx('21 89 01') + b'PW?'


class TestLengthAndChecksum:
    @pytest.fixture
    def protocol(self) -> ProtocolDefinition:
        return ProtocolDefinition.model_validate(
            {
                'schema_version': '2.0',
                'device': {
                    'id': 'test/packet',
                    'manufacturer': 'Test',
                    'model': 'Packet',
                    'family': 'test-family',
                    'tested': False,
                },
                'connection': {
                    'rs232': {'baudrate': 9600, 'bytesize': 8, 'parity': 'N', 'stopbits': 1, 'timeout': 2.0}
                },
                'protocol': {
                    'encoding': 'binary',
                    'command_eol': None,
                    'response_eol': None,
                    'checksum': True,
                    'checksum_algorithm': 'sum_and_mask_ff',
                },
                'framing': {'length_byte_position': 0},
                'types': {'byte': {'type': 'int', 'min': 0, 'max': 255}},
                'state': {'device': {'level': {'type': 'int', 'default': 7, 'min': 0, 'max': 255}}},
                'commands': {
                    'level': {
                        'actions': {
                            'get': {
                                'command': '01 00 20',
                                'response': {
                                    'pattern': '01 00 21 {level:02X}',
                                    'fields': {'level': 'byte'},
                                },
                            },
                            'set': {
                                'command': '01 00 22 {level:02X}',
                                'args': {'level': 'byte'},
                                'state_change': {'level': '{level}'},
                            },
                        }
                    }
                },
            }
        )

    def test_query_goes_out_as_length_body_checksum(self, protocol: ProtocolDefinition) -> None:
        # N = 5 (length byte, 3 body bytes, checksum); checksum = 05 + 01 + 00 + 20 = 0x26
        assert CommandBuilder(protocol).build('level', 'get') == bytes([0x05, 0x01, 0x00, 0x20, 0x26])

    def test_good_packet_gets_a_packet_with_length_and_checksum(self, protocol: ProtocolDefinition) -> None:
        engine = BinaryEngine(EmulatorClient(protocol), protocol)
        reply = ask(engine, bytes([0x05, 0x01, 0x00, 0x20, 0x26]))
        # N = 6; checksum = 06 + 01 + 00 + 21 + 07 = 0x2F; the level boots at 7
        assert reply == bytes([0x06, 0x01, 0x00, 0x21, 0x07, 0x2F])

    def test_set_is_applied_and_read_back(self, protocol: ProtocolDefinition) -> None:
        engine = BinaryEngine(EmulatorClient(protocol), protocol)
        builder = CommandBuilder(protocol)
        ask(engine, builder.build('level', 'set', level=0xA5))
        # checksum = 06 + 01 + 00 + 21 + A5 = 0xCD
        assert ask(engine, builder.build('level', 'get')) == bytes([0x06, 0x01, 0x00, 0x21, 0xA5, 0xCD])

    def test_corrupt_checksum_is_not_acted_on(self, protocol: ProtocolDefinition) -> None:
        emulator = EmulatorClient(protocol)
        engine = BinaryEngine(emulator, protocol)
        good = CommandBuilder(protocol).build('level', 'set', level=0x55)
        bad = good[:-1] + bytes([good[-1] ^ 0xFF])
        exchanges, _ = engine.feed(bad)
        assert all(e.reply == b'' for e in exchanges)
        assert emulator.state.get('level') == 7


class TestCatalogSweep:
    """Every binary protocol in the catalog: each command with a reply gets one the catalog can parse."""

    def test_replies_parse_for_arcam_and_mark_levinson(self, library: ProtocolLibrary) -> None:
        for model in ('arcam/avr20', 'arcam/av40', 'arcam/sa30', 'mark-levinson/no5101'):
            failures = replies_that_do_not_parse(library, model)
            assert failures == [], f'{model}: {failures[:3]}'

    def test_most_replies_across_all_binary_protocols_parse(self, library: ProtocolLibrary) -> None:
        parsed = unparsed = 0
        for model in library.list_protocols():
            protocol = library.load(model)
            if protocol.protocol.encoding != 'binary':
                continue
            bad = replies_that_do_not_parse(library, model)
            total = replies_checked(library, model)
            parsed += total - len(bad)
            unparsed += len(bad)
        assert parsed >= 1500
        assert unparsed / (parsed + unparsed) < 0.1


def _commands_with_reply(protocol: ProtocolDefinition) -> Iterator[tuple[str, str, Any]]:
    for group, action, command in CommandBuilder(protocol)._iter_commands():
        if command.command and command.response and command.response.pattern:
            yield group, action, command


def _sample_args(protocol: ProtocolDefinition, command: Any) -> dict[str, Any]:
    args: dict[str, Any] = {}
    for name in binary.compile_frame(command.command).required:
        type_def = protocol.types.get(command.args.get(name, ''))
        if type_def is not None and type_def.labels:
            args[name] = min(type_def.labels)
        elif type_def is not None and type_def.min is not None:
            args[name] = type_def.min
        else:
            args[name] = 1
    return args


def replies_checked(library: ProtocolLibrary, model: str) -> int:
    return sum(1 for _ in _commands_with_reply(library.load(model)))


def replies_that_do_not_parse(library: ProtocolLibrary, model: str) -> list[str]:
    protocol = library.load(model)
    engine = BinaryEngine(EmulatorClient(protocol), protocol)
    builder = CommandBuilder(protocol)
    parser = ResponseParser(protocol)
    bad: list[str] = []
    for group, action, command in _commands_with_reply(protocol):
        try:
            frame = builder.build(group, action, **_sample_args(protocol, command))
        except ValueError as e:
            bad.append(f'{group}.{action}: cannot build ({e})')
            continue
        exchange = engine.handle(frame)
        if not exchange.reply or parser.parse(group, action, exchange.reply) is None:
            bad.append(f'{group}.{action}: reply={exchange.reply!r}')
    return bad


# -- over a real socket -----------------------------------------------------------------------------


def exchange(client: socket.socket, data: bytes, quiet: float = 0.3) -> bytes:
    """Send bytes, collect everything the twin sends until it goes quiet (b'' = silence)."""
    client.sendall(data)
    received = b''
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        ready, _, _ = select.select([client], [], [], quiet)
        if not ready:
            break
        chunk = client.recv(1024)
        if not chunk:
            break
        received += chunk
    return received


@pytest.fixture
def arcam() -> Iterator[Twin]:
    yield from spawn_twin('arcam/avr20')


@pytest.fixture
def levinson() -> Iterator[Twin]:
    yield from spawn_twin('mark-levinson/no5101')


@pytest.fixture
def jvc() -> Iterator[Twin]:
    yield from spawn_twin('jvc/dla-nz7')


class TestOverTcp:
    def test_arcam_volume_round_trip_with_the_exact_bytes(self, arcam: Twin) -> None:
        with arcam.connect() as client:
            assert exchange(client, hx('21 01 0D 01 F0 0D')) == hx('21 01 0D 00 01 1E 0D')
            assert exchange(client, hx('21 01 0D 01 32 0D')) == b''
            assert exchange(client, hx('21 01 0D 01 F0 0D')) == hx('21 01 0D 00 01 32 0D')
        assert arcam.state()['volume'] == 0x32

    def test_arcam_frame_split_across_two_tcp_writes(self, arcam: Twin) -> None:
        with arcam.connect() as client:
            client.sendall(hx('21 01 0D'))
            time.sleep(0.1)
            assert exchange(client, hx('01 F0 0D')) == hx('21 01 0D 00 01 1E 0D')

    def test_arcam_junk_between_frames_does_not_wedge_the_stream(self, arcam: Twin) -> None:
        with arcam.connect() as client:
            assert exchange(client, hx('00 FF 00') + hx('21 01 0D 01 F0 0D')) == hx('21 01 0D 00 01 1E 0D')
            assert exchange(client, hx('21 01 0D 01 F0 0D')) == hx('21 01 0D 00 01 1E 0D')

    def test_levinson_replies_with_the_documented_frames(self, levinson: Twin) -> None:
        with levinson.connect() as client:
            assert exchange(client, hx('21 01 00 01 F0 0D')) == hx('21 01 00 00 01 00 0D')
            assert exchange(client, hx('21 01 08 02 14 7B 0D')) == hx('21 01 08 00 02 14 7B 0D')
            assert exchange(client, hx('21 01 00 01 F0 0D')) == hx('21 01 00 00 01 01 0D')

    def test_jvc_power_query_with_a_high_header_byte_and_newline(self, jvc: Twin) -> None:
        with jvc.connect() as client:
            reply = exchange(client, hx('21 89 01') + b'PW?' + hx('0A'))
        assert reply.startswith(b'PW')

    def test_log_shows_the_frames_as_hex(self, arcam: Twin) -> None:
        with arcam.connect() as client:
            exchange(client, hx('21 01 0D 01 F0 0D'))
        entries = arcam.wait_for_log(1)
        assert entries[0]['data'] == '21 01 0D 01 F0 0D'
        tx = arcam.wait_for_log(1, kind='tx')
        assert tx[0]['data'] == '21 01 0D 00 01 1E 0D'

    def test_goes_silent_fault_swallows_binary_frames(self, arcam: Twin) -> None:
        arcam.post('/faults', {'name': 'goes-silent'})
        with arcam.connect() as client:
            assert exchange(client, hx('21 01 0D 01 F0 0D')) == b''


class TestListing:
    def test_binary_protocols_are_emulatable_and_authenticated_ones_are_not(
        self, library: ProtocolLibrary
    ) -> None:
        from avemu import can_emulate

        protocol = library.load('arcam/avr20')
        assert can_emulate(protocol)
        locked = protocol.model_copy(
            update={'protocol': protocol.protocol.model_copy(update={'requires_auth': True})}
        )
        assert not can_emulate(locked)
