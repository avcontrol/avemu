"""Twin fidelity tests: real avemu subprocess, real TCP bytes, assertions on reply bytes and GET /state.

Each test pins one behavior of the documented device (MX160 Serial Control Manual, OPPO BDP-83
RS-232 Control Protocol v1.0, Xantech MRC88 Installation Instructions) so that a drifting twin
fails here instead of letting a Conductor BDD scenario pass or fail for the wrong reason.
"""

from __future__ import annotations

import select
import socket
import threading
import time
from collections.abc import Iterator

import pytest

from tests.test_control_api import Twin, spawn_twin

EXCHANGE_QUIET_SECONDS = 0.3


def exchange(client: socket.socket, command: bytes) -> bytes:
    """Send a command and collect everything the twin sends until it goes quiet (b'' = silence)."""
    client.sendall(command)
    received = b''
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        ready, _, _ = select.select([client], [], [], EXCHANGE_QUIET_SECONDS)
        if not ready:
            break
        chunk = client.recv(1024)
        if not chunk:
            break
        received += chunk
    return received


class Session:
    """One TCP connection that appends the model's command terminator."""

    def __init__(self, twin: Twin, eol: bytes) -> None:
        self.client = twin.connect()
        self.eol = eol

    def ask(self, command: str) -> bytes:
        return exchange(self.client, command.encode() + self.eol)

    def close(self) -> None:
        self.client.close()


@pytest.fixture
def mx160() -> Iterator[Twin]:
    yield from spawn_twin('mcintosh/mx160')


@pytest.fixture
def bdp83() -> Iterator[Twin]:
    yield from spawn_twin('oppo/bdp83')


@pytest.fixture
def mrc88() -> Iterator[Twin]:
    yield from spawn_twin('xantech/mrc88')


@pytest.fixture
def mr89() -> Iterator[Twin]:
    yield from spawn_twin('mcintosh/mr89')


def session(twin: Twin, eol: bytes = b'\r') -> Iterator[Session]:
    conn = Session(twin, eol)
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def mx(mx160: Twin) -> Iterator[Session]:
    yield from session(mx160)


@pytest.fixture
def oppo(bdp83: Twin) -> Iterator[Session]:
    yield from session(bdp83)


@pytest.fixture
def xantech(mrc88: Twin) -> Iterator[Session]:
    yield from session(mrc88, b'+')


@pytest.fixture
def tuner(mr89: Twin) -> Iterator[Session]:
    yield from session(mr89)


# ============================================================================
# McIntosh MX160
# ============================================================================


class TestMx160Replies:
    def test_power_query_uses_the_documented_reply_and_tracks_power(self, mx: Session, mx160: Twin) -> None:
        assert mx.ask('!POWER?') == b'!POWER(0)\r'
        mx.ask('!PON')
        assert mx.ask('!POWER?') == b'!POWER(1)\r'
        assert mx160.state()['power'] is True

    def test_mute_query_uses_the_documented_reply_and_tracks_mute(self, mx: Session, mx160: Twin) -> None:
        assert mx.ask('!MUTE?') == b'!MUTE(0)\r'
        assert mx.ask('!MUTEON') == b'!MUTE(1)\r'
        assert mx.ask('!MUTE?') == b'!MUTE(1)\r'
        assert mx160.state()['mute'] is True
        assert mx.ask('!MUTE') == b'!MUTE(0)\r'  # toggle
        assert mx160.state()['mute'] is False

    def test_source_reply_carries_the_source_name(self, mx: Session, mx160: Twin) -> None:
        assert mx.ask('!SRC(3)') == b'!SRC(3) "HDMI 4"\r'
        assert mx.ask('!SRC?') == b'!SRC(3) "HDMI 4"\r'
        assert mx160.state()['input'] == 3

    def test_source_info_answers_for_the_requested_source_not_the_current_one(self, mx: Session) -> None:
        mx.ask('!SRC(3)')
        assert mx.ask('!SRC(7)?') == b'!SRC(7) "HDMI 8"\r'

    def test_device_name_is_the_model(self, mx: Session) -> None:
        assert mx.ask('!DEVICE?') == b'!DEVICE(MX160)\r'

    def test_interface_is_ip_over_tcp(self, mx: Session) -> None:
        assert mx.ask('!INTERFACE?') == b'!INTERFACE(IP)\r'

    def test_volume_steps_by_one_and_by_amount(self, mx: Session, mx160: Twin) -> None:
        assert mx.ask('!VOL+') == b'!VOL(31)\r'
        assert mx.ask('!VOL-(5)') == b'!VOL(26)\r'
        assert mx.ask('!VOL+(10)') == b'!VOL(36)\r'
        assert mx160.state()['volume'] == 36

    def test_display_brightness_plus_raises_brightness_so_lowers_the_level(self, mx: Session, mx160: Twin) -> None:
        # 0 = 100%, 3 = 25% (manual): "-" reduces brightness, "+" increases it
        assert mx.ask('!DIM-') == b'!DIM(1)\r'
        assert mx.ask('!DIM-') == b'!DIM(2)\r'
        assert mx.ask('!DIM+') == b'!DIM(1)\r'
        assert mx160.state()['dim_level'] == 1

    def test_verbosity_accepts_only_the_documented_range(self, mx: Session, mx160: Twin) -> None:
        assert mx.ask('!VERB(2)') == b'!VERB(2)\r'
        assert mx.ask('!VERB(0)') == b'!VERB(0)\r'
        assert mx.ask('!VERB(3)') == b''
        assert mx160.state()['verbosity'] == 0

    def test_button_presses_get_no_invented_ok(self, mx: Session) -> None:
        assert mx.ask('!MENU') == b''

    def test_commands_outside_the_manual_are_ignored(self, mx: Session, mx160: Twin) -> None:
        assert mx.ask('!BASS(5)') == b''
        assert mx.ask('!LOUDON') == b''
        assert mx160.state()['trim_bass'] == 0


class TestMx160ZoneTwoIsIndependent:
    def test_zone2_power_does_not_touch_main_power(self, mx: Session, mx160: Twin) -> None:
        mx.ask('!POWERONZONE2')
        state = mx160.state()
        assert state['zone2_power'] is True and state['power'] is False
        assert mx.ask('!POWERZONE2?') == b'!POWER(1)\r'
        assert mx.ask('!POWER?') == b'!POWER(0)\r'
        mx.ask('!POWEROFFZONE2')
        assert mx160.state()['zone2_power'] is False

    def test_main_zone_power_commands_track_main_power(self, mx: Session, mx160: Twin) -> None:
        mx.ask('!POWERONMAIN')
        assert mx160.state()['power'] is True and mx160.state()['zone2_power'] is False
        mx.ask('!POWEROFFMAIN')
        assert mx160.state()['power'] is False

    def test_zone2_volume_is_its_own_value(self, mx: Session, mx160: Twin) -> None:
        assert mx.ask('!ZVOL(40)') == b'!ZVOL(40)\r'
        assert mx.ask('!ZVOL?') == b'!ZVOL(40)\r'
        assert mx.ask('!VOL?') == b'!VOL(30)\r'
        assert mx.ask('!ZVOL+') == b'!ZVOL(41)\r'
        assert mx.ask('!ZVOL-(5)') == b'!ZVOL(36)\r'
        state = mx160.state()
        assert state['zone2_volume'] == 36 and state['volume'] == 30

    def test_zone2_mute_and_source(self, mx: Session, mx160: Twin) -> None:
        assert mx.ask('!ZMUTEON') == b'!ZMUTE(1)\r'
        assert mx.ask('!ZMUTE?') == b'!ZMUTE(1)\r'
        assert mx.ask('!ZSRC(2)') == b'!ZSRC(2) "HDMI 3"\r'
        assert mx.ask('!ZSRC?') == b'!ZSRC(2) "HDMI 3"\r'
        state = mx160.state()
        assert state['zone2_mute'] is True and state['mute'] is False
        assert state['zone2_input'] == 2 and state['input'] == 0

    def test_zone2_toggles(self, mx: Session, mx160: Twin) -> None:
        mx.ask('!ZPTOGGLE')
        assert mx160.state()['zone2_power'] is True
        mx.ask('!ZMUTE')
        assert mx160.state()['zone2_mute'] is True


class TestMx160OutOfRange:
    def test_volume_above_99_gets_an_error_reply_and_changes_nothing(self, mx: Session, mx160: Twin) -> None:
        assert mx.ask('!VOL(120)') == b'!E(VOL)\r'
        assert mx160.state()['volume'] == 30
        # the connection survives the bad value
        assert mx.ask('!VOL?') == b'!VOL(30)\r'

    def test_zone2_volume_above_99_gets_an_error_reply(self, mx: Session, mx160: Twin) -> None:
        assert mx.ask('!ZVOL(100)') == b'!E(ZVOL)\r'
        assert mx160.state()['zone2_volume'] == 30

    def test_unknown_source_gets_an_error_reply(self, mx: Session, mx160: Twin) -> None:
        assert mx.ask('!SRC(40)') == b'!E(SRC)\r'
        assert mx160.state()['input'] == 0


class TestMx160SingleConnection:
    def test_new_controller_drops_the_old_one(self, mx160: Twin) -> None:
        first = Session(mx160, b'\r')
        try:
            assert first.ask('!VOL(55)') == b'!VOL(55)\r'
            second = Session(mx160, b'\r')
            try:
                assert second.ask('!VOL?') == b'!VOL(55)\r'  # state survives, the new controller is served
                # the old controller was hung up on: nothing more is delivered to it
                try:
                    old_reply = exchange(first.client, b'!VOL?\r')
                except OSError:
                    old_reply = b''
                assert old_reply == b''
            finally:
                second.close()
        finally:
            first.close()
        events = [(e['kind'], e['data']) for e in mx160.get('/log')['entries'] if e['kind'] in ('dropped', 'refused')]
        assert events == [('dropped', 'max-connections')]

    def test_allows_one_controller_fault_still_refuses_the_newcomer(self, mx160: Twin) -> None:
        mx160.post('/faults', {'name': 'allows-one-controller'})
        first = Session(mx160, b'\r')
        try:
            assert first.ask('!VOL(55)') == b'!VOL(55)\r'
            second = Session(mx160, b'\r')
            try:
                try:
                    refused = exchange(second.client, b'!VOL?\r')
                except OSError:
                    refused = b''
                assert refused == b''
            finally:
                second.close()
            assert first.ask('!VOL?') == b'!VOL(55)\r'  # the original controller keeps its connection
        finally:
            first.close()
        kinds = [e['kind'] for e in mx160.get('/log')['entries']]
        assert 'refused' in kinds and 'dropped' not in kinds


# ============================================================================
# OPPO BDP-83
# ============================================================================


class TestBdp83Replies:
    def test_power_query_says_on_or_off(self, oppo: Session, bdp83: Twin) -> None:
        assert oppo.ask('#QPW') == b'@OK OFF\r'
        assert oppo.ask('#PON') == b'@OK ON\r'
        assert oppo.ask('#QPW') == b'@OK ON\r'
        assert bdp83.state()['power'] is True
        assert oppo.ask('#POF') == b'@OK OFF\r'
        assert oppo.ask('#QPW') == b'@OK OFF\r'

    def test_power_toggle_flips_power(self, oppo: Session, bdp83: Twin) -> None:
        assert oppo.ask('#POW') == b'@OK ON\r'
        assert bdp83.state()['power'] is True
        assert oppo.ask('#QPW') == b'@OK ON\r'
        assert oppo.ask('#POW') == b'@OK OFF\r'
        assert bdp83.state()['power'] is False

    def test_volume_query_returns_the_level_and_steps_track_it(self, oppo: Session, bdp83: Twin) -> None:
        assert oppo.ask('#QVL') == b'@OK 100\r'
        assert oppo.ask('#SVL 75') == b'@OK 75\r'
        assert oppo.ask('#VDN') == b'@OK 74\r'
        assert oppo.ask('#VUP') == b'@OK 75\r'
        assert oppo.ask('#QVL') == b'@OK 75\r'
        assert bdp83.state()['volume'] == 75

    def test_volume_out_of_range_is_refused_with_er(self, oppo: Session, bdp83: Twin) -> None:
        assert oppo.ask('#SVL 500') == b'@ER INVALID\r'
        assert bdp83.state()['volume'] == 100

    def test_mute_toggles_and_says_which_way(self, oppo: Session, bdp83: Twin) -> None:
        assert oppo.ask('#MUT') == b'@OK MUTE\r'
        assert bdp83.state()['mute'] is True
        assert oppo.ask('#MUT') == b'@OK UNMUTE\r'
        assert bdp83.state()['mute'] is False

    def test_transport_replies_follow_the_manual_example(self, oppo: Session, bdp83: Twin) -> None:
        assert oppo.ask('#PLA') == b'@OK PLAY\r'
        assert oppo.ask('#QPL') == b'@OK PLAY\r'
        assert bdp83.state()['playback_state'] == 'PLAY'
        assert oppo.ask('#STP') == b'@OK STOP\r'
        assert bdp83.state()['playback_state'] == 'STOP'

    def test_commands_without_a_special_response_get_a_bare_ok(self, oppo: Session) -> None:
        assert oppo.ask('#NUP') == b'@OK\r'
        assert oppo.ask('#SEL') == b'@OK\r'

    def test_queries_reply_ok_value_without_echoing_the_command(self, oppo: Session) -> None:
        assert oppo.ask('#QTK') == b'@OK 0/0\r'
        assert oppo.ask('#QVR') == b'@OK BDP83-14-0306\r'

    def test_commands_the_bdp83_manual_does_not_list_are_not_answered(self, oppo: Session) -> None:
        assert oppo.ask('#SFW') == b''
        assert oppo.ask('#GTC 3') == b''


# ============================================================================
# Xantech MRC88
# ============================================================================


class TestMrc88Replies:
    def test_valid_set_is_acknowledged_with_a_bare_ok(self, xantech: Session) -> None:
        # manual, RS232 CONTROL: "!7PR1+" -> "OK" (shown without the "+" queries end with)
        assert xantech.ask('!1PR1') == b'OK'

    def test_unrecognizable_string_gets_error(self, xantech: Session) -> None:
        assert xantech.ask('junk') == b'ERROR'

    def test_query_echoes_the_query_with_its_value(self, xantech: Session) -> None:
        xantech.ask('!4VO38')
        assert xantech.ask('?4VO') == b'?4VO38+'
        assert xantech.ask('?5SS') == b'?5SS1+'

    def test_zone_status_reports_bass_treble_balance_defaults(self, xantech: Session) -> None:
        assert xantech.ask('?1ZD') == b'#1ZS PR0 SS1 VO0 MU0 TR7 BS7 BA32 LS0 PS0+'

    def test_zone_status_follows_the_zone_state(self, xantech: Session, mrc88: Twin) -> None:
        for command in ('!2PR1', '!2SS3', '!2VO20', '!2MU1', '!2TR10', '!2BS04', '!2BA40'):
            assert xantech.ask(command) == b'OK'
        assert xantech.ask('?2ZD') == b'#2ZS PR1 SS3 VO20 MU1 TR10 BS4 BA40 LS0 PS0+'
        state = mrc88.state()
        assert state['zone2_bass'] == 4 and state['zone2_treble'] == 10 and state['zone2_balance'] == 40
        assert state['zone1_bass'] == 7  # other zones untouched


class TestMrc88Ranges:
    def test_volume_range_is_0_to_38(self, xantech: Session, mrc88: Twin) -> None:
        assert xantech.ask('!1VO38') == b'OK'
        assert xantech.ask('!1VO39') == b'ERROR'
        assert xantech.ask('!1VO99') == b'ERROR'
        assert mrc88.state()['zone1_volume'] == 38

    def test_source_range_is_1_to_8(self, xantech: Session, mrc88: Twin) -> None:
        assert xantech.ask('!1SS8') == b'OK'
        assert xantech.ask('!1SS9') == b'ERROR'
        assert xantech.ask('!1SS0') == b'ERROR'
        assert mrc88.state()['zone1_input'] == 8

    def test_bass_treble_balance_ranges(self, xantech: Session) -> None:
        assert xantech.ask('!1BS15') == b'ERROR'
        assert xantech.ask('!1TR15') == b'ERROR'
        assert xantech.ask('!1BA64') == b'ERROR'
        assert xantech.ask('!1BA63') == b'OK'

    def test_unknown_zone_gets_error_instead_of_dropping_the_connection(self, xantech: Session) -> None:
        assert xantech.ask('!9PR1') == b'ERROR'
        assert xantech.ask('?9ZD') == b'ERROR'
        assert xantech.ask('?9VO') == b'ERROR'
        assert xantech.ask('?1PR') == b'?1PR0+'  # the connection is still serving


class TestMrc88StateTracking:
    def test_toggles(self, xantech: Session, mrc88: Twin) -> None:
        xantech.ask('!3PT')
        xantech.ask('!3MT')
        state = mrc88.state()
        assert state['zone3_power'] is True and state['zone3_mute'] is True
        assert xantech.ask('?3PR') == b'?3PR1+'
        xantech.ask('!3PT')
        assert mrc88.state()['zone3_power'] is False

    def test_volume_bass_treble_balance_steps(self, xantech: Session, mrc88: Twin) -> None:
        for command in ('!1VI', '!1VI', '!1VD', '!1BI', '!1BD', '!1BD', '!1TI', '!1BL', '!1BL', '!1BR'):
            assert xantech.ask(command) == b'OK'
        state = mrc88.state()
        assert state['zone1_volume'] == 1
        assert state['zone1_bass'] == 6
        assert state['zone1_treble'] == 8
        assert state['zone1_balance'] == 31

    def test_all_zones_off(self, xantech: Session, mrc88: Twin) -> None:
        xantech.ask('!1PR1')
        xantech.ask('!8PR1')
        assert xantech.ask('!AO') == b'OK'
        state = mrc88.state()
        assert state['zone1_power'] is False and state['zone8_power'] is False


class TestDefaultPorts:
    def test_network_unit_has_a_default_port_and_serial_unit_has_none(self) -> None:
        import avemu
        from pyavcontrol import ProtocolLibrary

        library = ProtocolLibrary()
        # the MR89 has a network port in its manual; the MRC88 is RS-232 only, so fixture scripts
        # pass its emulator port explicitly instead of the protocol inventing one
        assert avemu.get_default_port(library.load('mcintosh/mr89')) == 5006
        assert avemu.get_default_port(library.load('xantech/mrc88')) is None


# ============================================================================
# McIntosh MR89 (synthetic tuner)
# ============================================================================


class TestMr89:
    def test_power_is_tracked(self, tuner: Session, mr89: Twin) -> None:
        assert tuner.ask('#PON?') == b'#PON=0\r'
        assert tuner.ask('#PON') == b'#PON=1\r'
        assert tuner.ask('#PON?') == b'#PON=1\r'
        assert mr89.state()['power'] is True
        assert tuner.ask('#POFF') == b'#PON=0\r'
        assert tuner.ask('#PON?') == b'#PON=0\r'
        assert mr89.state()['power'] is False

    def test_band_frequency_and_preset_are_tracked(self, tuner: Session, mr89: Twin) -> None:
        assert tuner.ask('#BAND=AM') == b'#BAND=AM\r'
        assert tuner.ask('#BAND?') == b'#BAND=AM\r'
        assert tuner.ask('#FREQ=900') == b'#FREQ=900\r'
        assert tuner.ask('#FREQ?') == b'#FREQ=900\r'
        assert tuner.ask('#PRE=3') == b'#PRE=3\r'
        assert tuner.ask('#PRE?') == b'#PRE=3\r'
        state = mr89.state()
        assert (state['band'], state['frequency'], state['preset']) == ('AM', 900, 3)

    def test_tune_steps_one_channel_on_the_band(self, tuner: Session, mr89: Twin) -> None:
        # FM is in tenths of a MHz (0.1 MHz a step), AM in kHz (10 kHz a step): a tuner that only echoed
        # the frequency let an app's tune buttons look as if they worked
        assert tuner.ask('#FREQ=1043') == b'#FREQ=1043\r'
        assert tuner.ask('#TUN+') == b'#FREQ=1044\r'
        assert tuner.ask('#TUN-') == b'#FREQ=1043\r'
        assert tuner.ask('#BAND=AM') == b'#BAND=AM\r'
        assert tuner.ask('#FREQ=1050') == b'#FREQ=1050\r'
        assert tuner.ask('#TUN+') == b'#FREQ=1060\r'
        assert tuner.ask('#TUN-') == b'#FREQ=1050\r'
        assert mr89.state()['frequency'] == 1050

    def test_tune_stops_at_the_ends_of_the_band(self, tuner: Session, mr89: Twin) -> None:
        assert tuner.ask('#FREQ=1080') == b'#FREQ=1080\r'
        assert tuner.ask('#TUN+') == b'#FREQ=1080\r'
        assert tuner.ask('#FREQ=875') == b'#FREQ=875\r'
        assert tuner.ask('#TUN-') == b'#FREQ=875\r'

    def test_seek_finds_the_next_station_either_way(self, tuner: Session, mr89: Twin) -> None:
        assert tuner.ask('#FREQ=885') == b'#FREQ=885\r'
        up = int(tuner.ask('#SEEK+')[6:-1])
        assert up > 885 and mr89.state()['frequency'] == up
        assert int(tuner.ask('#SEEK-')[6:-1]) == 885
        assert mr89.state()['band'] == 'FM'

    def test_out_of_range_frequency_and_preset_are_refused(self, tuner: Session, mr89: Twin) -> None:
        assert tuner.ask('#FREQ=5000') == b'ERROR\r'
        assert tuner.ask('#PRE=21') == b'ERROR\r'
        state = mr89.state()
        assert state['frequency'] == 1015 and state['preset'] == 0


# ============================================================================
# POST /reset under load
# ============================================================================


class TestResetUnderLoad:
    """The app holds several connections and polls; reset must not wait behind them."""

    CLIENTS = 8
    ROUNDS = 4
    RESET_BUDGET_SECONDS = 0.5

    @staticmethod
    def _hammer(twin: Twin, started: list[threading.Event], stop: threading.Event, index: int) -> None:
        try:
            client = twin.connect()
        except OSError:
            started[index].set()
            return
        started[index].set()
        client.settimeout(0.5)
        try:
            while not stop.is_set():
                if index % 2:
                    # an idle controller: connected and silent, so its handler sits in recv
                    if not client.recv(1024):
                        break
                    continue
                client.sendall(b'#SVL 50\r')
                client.recv(1024)
        except (OSError, TimeoutError):
            pass  # dropped by reset: that is the point
        finally:
            client.close()

    def test_reset_is_fast_and_clean_with_busy_clients(self, bdp83: Twin) -> None:
        for round_number in range(self.ROUNDS):
            stop = threading.Event()
            started = [threading.Event() for _ in range(self.CLIENTS)]
            threads = [
                threading.Thread(target=self._hammer, args=(bdp83, started, stop, i), daemon=True)
                for i in range(self.CLIENTS)
            ]
            for thread in threads:
                thread.start()
            assert all(flag.wait(2) for flag in started)
            time.sleep(0.2)  # let every client get commands through
            assert bdp83.state()['volume'] == 50, f'round {round_number}: load never reached the twin'

            begun = time.monotonic()
            status, payload = bdp83.request('POST', '/reset')
            elapsed = time.monotonic() - begun
            stop.set()

            assert status == 200 and payload['ok'] is True
            assert elapsed < self.RESET_BUDGET_SECONDS, f'round {round_number}: reset took {elapsed:.2f}s'
            assert bdp83.state()['volume'] == 100  # default, and no dropped client can change it again
            for thread in threads:
                thread.join(timeout=3)

            fresh = Session(bdp83, b'\r')  # the twin still accepts new clients
            try:
                assert fresh.ask('#QVL') == b'@OK 100\r'
            finally:
                fresh.close()


class TestControlApiSurvivesHangUps:
    def test_caller_that_disconnects_before_the_reply_does_not_break_the_api(self, mx160: Twin) -> None:
        for _ in range(20):
            raw = socket.create_connection(('127.0.0.1', mx160.control_port), timeout=2)
            raw.sendall(b'POST /reset HTTP/1.1\r\nHost: x\r\nContent-Length: 0\r\n\r\n')
            raw.close()  # gone before the answer is written
        assert mx160.get('/health')['model'] == 'mcintosh/mx160'
