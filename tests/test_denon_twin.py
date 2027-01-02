"""Denon and Marantz twin: replies and state follow denon/_receiver.yaml command_families.

Real avemu subprocess, real TCP bytes, assertions on reply bytes and GET /state. Each test pins a
behavior the document defines (MV half steps, Z2 zone-2 families) that the generic engine did not
honor: it answered OK and changed nothing, rounded 34.5 to 34 and answered Z2? with Z21.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tests.test_control_api import Twin, spawn_twin
from tests.test_twin_fidelity import Session, session

RECEIVERS = ['denon/avr-x3800h', 'marantz/sr8015']


@pytest.fixture(params=RECEIVERS)
def receiver(request: pytest.FixtureRequest) -> Iterator[Twin]:
    yield from spawn_twin(request.param)


@pytest.fixture
def ask(receiver: Twin) -> Iterator[Session]:
    yield from session(receiver)


class TestMainVolume:
    @pytest.mark.parametrize(
        ('command', 'reply', 'level'),
        [
            (b'MV50', b'MV50\r', 50),
            (b'MV345', b'MV345\r', 34.5),  # three digits = half step (MV505 = 50.5)
            (b'MV005', b'MV005\r', 0.5),
            (b'MV05', b'MV05\r', 5),  # two digits stay zero padded
            (b'MV00', b'MV00\r', 0),
            (b'MV98', b'MV98\r', 98),
        ],
    )
    def test_set_is_echoed_in_the_documented_encoding_and_held_exactly(
        self, ask: Session, receiver: Twin, command: bytes, reply: bytes, level: float
    ) -> None:
        assert ask.ask(command.decode()) == reply
        assert receiver.state()['volume'] == level
        assert ask.ask('MV?') == reply

    @pytest.mark.parametrize('command', ['MV99', 'MV985', 'MV346', 'MV5', 'MVABC'])
    def test_values_outside_the_documented_range_are_ignored(
        self, ask: Session, receiver: Twin, command: str
    ) -> None:
        assert ask.ask('MV40') == b'MV40\r'
        assert ask.ask(command) == b''
        assert receiver.state()['volume'] == 40

    def test_front_panel_half_step_is_not_rounded(self, ask: Session, receiver: Twin) -> None:
        receiver.post('/front-panel', {'patch': {'volume': 34.5}})
        assert receiver.state()['volume'] == 34.5
        assert ask.ask('MV?') == b'MV345\r'

    def test_reset_restores_the_default_volume(self, ask: Session, receiver: Twin) -> None:
        receiver.post('/front-panel', {'patch': {'volume': 34.5}})
        receiver.post('/reset')
        assert receiver.state()['volume'] == 30


class TestVolumeSteps:
    """The document's delta forms: MVUP -> MV51 from MV50, Z2UP -> Z251 from Z250 (amount 1)."""

    def test_main_up_and_down_move_one_step_and_reply_the_new_level(self, ask: Session, receiver: Twin) -> None:
        assert ask.ask('MV50') == b'MV50\r'
        assert ask.ask('MVUP') == b'MV51\r'
        assert ask.ask('MVDOWN') == b'MV50\r'
        assert ask.ask('MVDOWN') == b'MV49\r'
        assert receiver.state()['volume'] == 49

    def test_main_step_keeps_a_half_step_offset(self, ask: Session, receiver: Twin) -> None:
        assert ask.ask('MV345') == b'MV345\r'
        assert ask.ask('MVUP') == b'MV355\r'
        assert receiver.state()['volume'] == 35.5

    def test_zone_2_up_and_down_move_one_step_and_reply_the_new_level(self, ask: Session, receiver: Twin) -> None:
        assert ask.ask('Z250') == b'Z250\r'
        assert ask.ask('Z2UP') == b'Z251\r'
        assert ask.ask('Z2DOWN') == b'Z250\r'
        assert receiver.state()['zone2_volume'] == 50
        assert receiver.state()['volume'] == 30

    @pytest.mark.parametrize(('start', 'command'), [('98', 'UP'), ('00', 'DOWN')])
    def test_steps_past_the_ends_of_the_range_are_ignored(
        self, ask: Session, receiver: Twin, start: str, command: str
    ) -> None:
        assert ask.ask(f'Z2{start}') == f'Z2{start}\r'.encode()
        assert ask.ask(f'Z2{command}') == b''
        assert ask.ask(f'MV{start}') == f'MV{start}\r'.encode()
        assert ask.ask(f'MV{command}') == b''
        assert receiver.state()['zone2_volume'] == int(start)
        assert receiver.state()['volume'] == int(start)


class TestZone2:
    def test_power_query_says_on_or_off(self, ask: Session, receiver: Twin) -> None:
        assert ask.ask('Z2?') == b'Z2OFF\r'
        assert ask.ask('Z2ON') == b'Z2ON\r'
        assert receiver.state()['zone2_power'] is True
        assert ask.ask('Z2?') == b'Z2ON\r'
        assert ask.ask('Z2OFF') == b'Z2OFF\r'
        assert ask.ask('Z2?') == b'Z2OFF\r'

    def test_source_selects_zone_2_and_powers_it_on_without_touching_the_main_zone(
        self, ask: Session, receiver: Twin
    ) -> None:
        main = {key: receiver.state()[key] for key in ('volume', 'input', 'power')}
        assert ask.ask('Z2CD') == b'Z2CD\r'
        state = receiver.state()
        assert state['zone2_input'] == 'CD'
        assert state['zone2_power'] is True
        assert {key: state[key] for key in main} == main

    def test_source_outside_the_documented_list_is_ignored(self, ask: Session, receiver: Twin) -> None:
        assert ask.ask('Z2NOPE') == b''
        assert receiver.state()['zone2_input'] == ''
        assert receiver.state()['zone2_power'] is False

    def test_volume_is_two_digits_and_its_own_value(self, ask: Session, receiver: Twin) -> None:
        assert ask.ask('Z264') == b'Z264\r'
        assert ask.ask('Z2MV?') == b'Z2MV64\r'
        state = receiver.state()
        assert state['zone2_volume'] == 64
        assert state['volume'] == 30

    @pytest.mark.parametrize('command', ['Z299', 'Z2345', 'Z25'])
    def test_volume_outside_whole_steps_0_to_98_is_ignored(self, ask: Session, receiver: Twin, command: str) -> None:
        assert ask.ask('Z240') == b'Z240\r'
        assert ask.ask(command) == b''
        assert receiver.state()['zone2_volume'] == 40

    def test_mute_replies_on_or_off(self, ask: Session, receiver: Twin) -> None:
        assert ask.ask('Z2MU?') == b'Z2MUOFF\r'
        assert ask.ask('Z2MUON') == b'Z2MUON\r'
        assert receiver.state()['zone2_mute'] is True
        assert ask.ask('Z2MU?') == b'Z2MUON\r'
        assert ask.ask('Z2MUOFF') == b'Z2MUOFF\r'
        assert receiver.state()['zone2_mute'] is False


class TestMainZoneReplies:
    """PW, ZM and MU reply with the document's words (PWON | PWSTANDBY, ZMON | ZMOFF, MUON | MUOFF).

    The engine printed the bool state (PW?  -> PW0) and answered setters OK, so a client waiting for
    PWSTANDBY or PWON never saw its reply and waited out its whole window on every poll.
    """

    def test_power_query_says_on_or_standby(self, ask: Session, receiver: Twin) -> None:
        assert ask.ask('PW?') == b'PWSTANDBY\r'
        assert ask.ask('PWON') == b'PWON\r'
        assert receiver.state()['power'] is True
        assert ask.ask('PW?') == b'PWON\r'
        assert ask.ask('PWSTANDBY') == b'PWSTANDBY\r'
        assert receiver.state()['power'] is False
        assert ask.ask('PW?') == b'PWSTANDBY\r'

    def test_power_set_from_the_front_panel_is_reported(self, ask: Session, receiver: Twin) -> None:
        receiver.post('/front-panel', {'patch': {'power': True}})
        assert ask.ask('PW?') == b'PWON\r'

    def test_mute_query_says_on_or_off(self, ask: Session, receiver: Twin) -> None:
        assert ask.ask('MU?') == b'MUOFF\r'
        assert ask.ask('MUON') == b'MUON\r'
        assert receiver.state()['mute'] is True
        assert ask.ask('MU?') == b'MUON\r'
        assert ask.ask('MUOFF') == b'MUOFF\r'
        assert receiver.state()['mute'] is False
        assert ask.ask('MU?') == b'MUOFF\r'

    def test_main_zone_query_says_on_or_off(self, ask: Session) -> None:
        assert ask.ask('ZMOFF') == b'ZMOFF\r'
        assert ask.ask('ZM?') == b'ZMOFF\r'
        assert ask.ask('ZMON') == b'ZMON\r'
        assert ask.ask('ZM?') == b'ZMON\r'


class TestSourceAndSurroundReplies:
    """SI{source} echoes (SIBD -> SIBD) and MS? names the mode (MS? -> MSMOVIE), as documented."""

    def test_source_set_is_echoed_and_held(self, ask: Session, receiver: Twin) -> None:
        assert ask.ask('SITV') == b'SITV\r'
        assert receiver.state()['input'] == 'TV'
        assert ask.ask('SI?') == b'SITV\r'

    def test_source_outside_the_documented_list_is_ignored(self, ask: Session, receiver: Twin) -> None:
        assert ask.ask('SINOPE') == b''
        assert receiver.state()['input'] == 'BD'

    def test_surround_query_names_the_mode(self, ask: Session, receiver: Twin) -> None:
        assert ask.ask('MS?') == b'MSMOVIE\r'
        receiver.post('/front-panel', {'patch': {'surround_mode': 'STEREO'}})
        assert ask.ask('MS?') == b'MSSTEREO\r'
