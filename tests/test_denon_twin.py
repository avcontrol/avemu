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


@pytest.fixture
def denon_twin() -> Iterator[Twin]:
    yield from spawn_twin('denon/avr-x3800h')


@pytest.fixture
def denon(denon_twin: Twin) -> Iterator[Session]:
    yield from session(denon_twin)


@pytest.fixture
def marantz_twin() -> Iterator[Twin]:
    yield from spawn_twin('marantz/sr8015')


@pytest.fixture
def marantz(marantz_twin: Twin) -> Iterator[Session]:
    yield from session(marantz_twin)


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
    def test_power_set_is_echoed_and_held(self, ask: Session, receiver: Twin) -> None:
        assert ask.ask('Z2ON') == b'Z2ON\r'
        assert receiver.state()['zone2_power'] is True
        assert ask.ask('Z2OFF') == b'Z2OFF\r'
        assert receiver.state()['zone2_power'] is False

    def test_denon_power_query_says_on_or_off(self, denon: Session) -> None:
        assert denon.ask('Z2?') == b'Z2OFF\r'
        assert denon.ask('Z2ON') == b'Z2ON\r'
        assert denon.ask('Z2?') == b'Z2ON\r'
        assert denon.ask('Z2OFF') == b'Z2OFF\r'
        assert denon.ask('Z2?') == b'Z2OFF\r'

    def test_marantz_status_query_answers_power_source_and_volume_lines(self, marantz: Session) -> None:
        # Marantz FY21 row 669: Z2? -> Z2ON<CR> Z2DVD<CR> Z240<CR>
        assert marantz.ask('Z2CD') == b'Z2CD\r'
        assert marantz.ask('Z264') == b'Z264\r'
        assert marantz.ask('Z2?') == b'Z2ON\rZ2CD\rZ264\r'
        assert marantz.ask('Z2OFF') == b'Z2OFF\r'
        assert marantz.ask('Z2?') == b'Z2OFF\rZ2CD\rZ264\r'

    def test_marantz_status_query_skips_the_source_line_until_a_source_is_chosen(self, marantz: Session) -> None:
        # the twin boots with no zone 2 source; a bare "Z2" line would be no documented reply
        assert marantz.ask('Z2?') == b'Z2OFF\rZ230\r'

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


class TestToneDelayAndSleepReplies:
    """PS tone and delay levels and SLP reply in the documented form, with a space and a held value.

    Denon Ver.06 p.14/p.17 and Marantz FY21 rows 388-395, 519-522: PSBAS 50, PSTRE 50, PSDEL 000,
    PSDELAY 200; setters echo. The engine printed a placeholder zero with no space (PSBAS0) and
    answered setters OK without holding the value.
    """

    @pytest.mark.parametrize(('prefix', 'value'), [('PSBAS', '52'), ('PSTRE', '47')])
    def test_tone_query_set_and_held(self, ask: Session, prefix: str, value: str) -> None:
        assert ask.ask(f'{prefix} ?') == f'{prefix} 50\r'.encode()
        assert ask.ask(f'{prefix} {value}') == f'{prefix} {value}\r'.encode()
        assert ask.ask(f'{prefix} ?') == f'{prefix} {value}\r'.encode()

    @pytest.mark.parametrize('command', ['PSBAS 43', 'PSBAS 57', 'PSBAS 5', 'PSBAS 500'])
    def test_tone_outside_44_to_56_is_ignored(self, ask: Session, command: str) -> None:
        assert ask.ask(command) == b''
        assert ask.ask('PSBAS ?') == b'PSBAS 50\r'

    def test_denon_delay_query_set_and_held(self, denon: Session, denon_twin: Twin) -> None:
        assert denon.ask('PSDEL ?') == b'PSDEL 000\r'
        assert denon.ask('PSDEL 050') == b'PSDEL 050\r'
        assert denon.ask('PSDEL ?') == b'PSDEL 050\r'
        assert denon_twin.state()['audio_delay'] == 50
        assert denon.ask('PSDEL 301') == b''  # operable 0 to 300
        assert denon.ask('PSDEL ?') == b'PSDEL 050\r'

    def test_denon_lfe_query_set_and_held(self, denon: Session) -> None:
        assert denon.ask('PSLFE ?') == b'PSLFE 00\r'
        assert denon.ask('PSLFE 10') == b'PSLFE 10\r'
        assert denon.ask('PSLFE ?') == b'PSLFE 10\r'
        assert denon.ask('PSLFE 11') == b''  # 00 to 10

    def test_marantz_delay_query_set_and_held(self, marantz: Session) -> None:
        assert marantz.ask('PSDELAY ?') == b'PSDELAY 200\r'
        assert marantz.ask('PSDELAY 120') == b'PSDELAY 120\r'
        assert marantz.ask('PSDELAY ?') == b'PSDELAY 120\r'
        assert marantz.ask('PSDELAY 501') == b''  # operable 0 to 500
        assert marantz.ask('PSDELAY ?') == b'PSDELAY 120\r'

    def test_sleep_query_set_and_off(self, ask: Session) -> None:
        assert ask.ask('SLP?') == b'SLPOFF\r'
        assert ask.ask('SLP030') == b'SLP030\r'
        assert ask.ask('SLP?') == b'SLP030\r'
        assert ask.ask('SLP121') == b''  # 001 to 120
        assert ask.ask('SLPOFF') == b'SLPOFF\r'
        assert ask.ask('SLP?') == b'SLPOFF\r'

    def test_marantz_audio_input_mode_query_set_and_held(self, marantz: Session, marantz_twin: Twin) -> None:
        assert marantz.ask('SD?') == b'SDAUTO\r'
        assert marantz.ask('SDHDMI') == b'SDHDMI\r'
        assert marantz.ask('SD?') == b'SDHDMI\r'
        assert marantz_twin.state()['audio_input_mode'] == 'HDMI'
