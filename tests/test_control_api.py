"""Control API tests: real avemu subprocess, real TCP client, assertions over HTTP."""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

AVEMU = Path(__file__).resolve().parent.parent / 'avemu.py'
MODEL = 'mcintosh/mx160'

POWER_ON = b'!PON\r'
VOLUME_SET_55 = b'!VOL(55)\r'  # non-default: mx160 boots at 30
INPUT_SELECT_3 = b'!SRC(3)\r'  # non-default: mx160 boots on source 0
RAISE_FEEDBACK = b'!VERB(2)\r'  # turns on unsolicited updates


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


class Twin:
    """Handle on a running avemu: its TCP port and its control API."""

    def __init__(self, tcp_port: int, control_port: int) -> None:
        self.tcp_port = tcp_port
        self.control_port = control_port

    def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            f'http://127.0.0.1:{self.control_port}{path}', data=data, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def get(self, path: str) -> Any:
        status, payload = self.request('GET', path)
        assert status == 200, payload
        return payload

    def post(self, path: str, body: dict[str, Any] | None = None) -> Any:
        status, payload = self.request('POST', path, body)
        assert status == 200, payload
        return payload

    def delete(self, path: str) -> Any:
        status, payload = self.request('DELETE', path)
        assert status == 200, payload
        return payload

    def state(self) -> dict[str, Any]:
        return self.get('/state')['state']

    def connect(self) -> socket.socket:
        client = socket.create_connection(('127.0.0.1', self.tcp_port), timeout=2)
        return client

    def wait_for_log(self, count: int, kind: str = 'rx') -> list[dict[str, Any]]:
        """Poll until at least `count` entries of `kind` exist (server logs after replying)."""
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            entries = [e for e in self.get('/log')['entries'] if e['kind'] == kind]
            if len(entries) >= count:
                return entries
            time.sleep(0.02)
        raise AssertionError(f'expected {count} {kind} entries, log={self.get("/log")}')


def spawn_twin(model: str = MODEL) -> Iterator[Twin]:
    tcp_port, control_port = free_port(), free_port()
    proc = subprocess.Popen(
        [sys.executable, str(AVEMU), model, '--port', str(tcp_port),
         '--control-port', str(control_port), '--no-tui'],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    twin = Twin(tcp_port, control_port)
    try:
        deadline = time.monotonic() + 15
        while True:
            try:
                twin.get('/health')
                break
            except (urllib.error.URLError, ConnectionError, AssertionError):
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError('avemu did not become healthy')
                time.sleep(0.1)
        yield twin
    finally:
        proc.terminate()
        proc.wait(timeout=5)


@pytest.fixture
def twin() -> Iterator[Twin]:
    yield from spawn_twin()


def send(client: socket.socket, command: bytes) -> bytes:
    client.sendall(command)
    return client.recv(1024)


def recv_or_none(client: socket.socket, timeout: float = 0.6) -> bytes | None:
    """None means nothing arrived; b'' means the peer closed; OSError means reset."""
    client.settimeout(timeout)
    try:
        return client.recv(1024)
    except socket.timeout:
        return None


def hard_close_outcome(client: socket.socket, command: bytes) -> bytes | None:
    """b'' when the server hung up (clean EOF or RST), None when it stayed open and silent."""
    try:
        client.sendall(command)
        return recv_or_none(client, 1.0)
    except (ConnectionResetError, BrokenPipeError):
        return b''


def run_three_commands(client: socket.socket) -> list[bytes]:
    return [send(client, c) for c in (POWER_ON, VOLUME_SET_55, INPUT_SELECT_3)]


DEFAULT_STATE_SUBSET = {'power': False, 'volume': 30, 'mute': False, 'input': 0}
ACTED_STATE_SUBSET = {'power': True, 'volume': 55, 'input': 3}


class TestHealthAndState:
    def test_health(self, twin: Twin) -> None:
        health = twin.get('/health')
        assert health == {'model': MODEL, 'port': twin.tcp_port, 'clients': 0}

    def test_health_counts_clients(self, twin: Twin) -> None:
        with twin.connect() as client:
            send(client, POWER_ON)
            assert twin.get('/health')['clients'] == 1

    def test_state_defaults_use_normalized_keys(self, twin: Twin) -> None:
        payload = twin.get('/state')
        assert payload['model'] == MODEL
        assert DEFAULT_STATE_SUBSET.items() <= payload['state'].items()
        assert 'source' not in payload['state']

    def test_protocol_commands_change_state(self, twin: Twin) -> None:
        with twin.connect() as client:
            run_three_commands(client)
        assert ACTED_STATE_SUBSET.items() <= twin.state().items()

    def test_unknown_route_is_404(self, twin: Twin) -> None:
        status, payload = twin.request('GET', '/nope')
        assert status == 404 and 'error' in payload


class TestLog:
    def test_rx_tx_with_semantic_command_and_args(self, twin: Twin) -> None:
        with twin.connect() as client:
            replies = run_three_commands(client)
        rx = twin.wait_for_log(3)
        assert [e['command'] for e in rx] == ['power_on', 'volume_set', 'source_set']
        assert rx[1]['args'] == {'level': 55}
        assert rx[2]['args'] == {'id': 3}
        tx = twin.wait_for_log(3, kind='tx')
        assert [e['data'] for e in tx] == [r.decode().strip() for r in replies]

    def test_unknown_command_is_logged_without_semantic_name(self, twin: Twin) -> None:
        with twin.connect() as client:
            recv_or_none(client, 0.1)
            client.sendall(b'!NOT-A-COMMAND\r')
            recv_or_none(client, 0.3)
        rx = twin.wait_for_log(1)
        assert rx[0]['data'] == '!NOT-A-COMMAND'
        assert 'command' not in rx[0]

    def test_seq_is_monotonic_and_since_filters(self, twin: Twin) -> None:
        with twin.connect() as client:
            send(client, POWER_ON)
            first = twin.get('/log')
            send(client, VOLUME_SET_55)
        twin.wait_for_log(2)
        seqs = [e['seq'] for e in twin.get('/log')['entries']]
        assert seqs == sorted(set(seqs))
        later = twin.get(f'/log?since={first["next"]}')
        assert later['entries']
        assert all(e['seq'] > first['next'] for e in later['entries'])
        assert later['truncated'] is False

    def test_connect_and_disconnect_events(self, twin: Twin) -> None:
        client = twin.connect()
        send(client, POWER_ON)
        client.close()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            kinds = [e['kind'] for e in twin.get('/log')['entries']]
            if 'disconnect' in kinds:
                break
            time.sleep(0.02)
        assert kinds[0] == 'connect' and kinds[-1] == 'disconnect'

    def test_bad_since_is_400(self, twin: Twin) -> None:
        status, _ = twin.request('GET', '/log?since=abc')
        assert status == 400


class TestFraming:
    def test_pipelined_commands_in_one_send_are_each_executed(self, twin: Twin) -> None:
        with twin.connect() as client:
            client.sendall(POWER_ON + VOLUME_SET_55 + INPUT_SELECT_3)
            time.sleep(0.3)
        assert ACTED_STATE_SUBSET.items() <= twin.state().items()
        assert [e['command'] for e in twin.wait_for_log(3)] == [
            'power_on', 'volume_set', 'source_set'
        ]

    def test_command_split_across_sends_is_reassembled(self, twin: Twin) -> None:
        with twin.connect() as client:
            client.sendall(b'!VOL(')
            time.sleep(0.05)
            client.sendall(b'55)\r')
            time.sleep(0.2)
        assert twin.state()['volume'] == 55

    def test_unterminated_command_still_runs(self, twin: Twin) -> None:
        with twin.connect() as client:
            client.sendall(b'!VOL(55)')
            time.sleep(0.6)
        assert twin.state()['volume'] == 55

    def test_crlf_line_endings_do_not_create_phantom_commands(self, twin: Twin) -> None:
        with twin.connect() as client:
            client.sendall(b'!PON\r\n!VOL(55)\r\n')
            time.sleep(0.3)
        assert len(twin.wait_for_log(2)) == 2
        assert twin.state()['volume'] == 55


class TestReset:
    def test_reset_restores_defaults_empties_log_clears_faults_drops_clients(
        self, twin: Twin
    ) -> None:
        client = twin.connect()
        run_three_commands(client)
        twin.post('/faults', {'name': 'slow-replies', 'delayMs': 10})
        twin.wait_for_log(3)

        before = twin.get('/log')['next']
        twin.post('/reset')

        assert DEFAULT_STATE_SUBSET.items() <= twin.state().items()
        log = twin.get('/log')
        assert log['entries'] == []
        assert log['next'] >= before  # sequence never goes backwards
        assert twin.get('/health')['clients'] == 0
        assert recv_or_none(client, 1.0) == b''  # server closed our connection
        client.close()
        status, _ = twin.request('DELETE', '/faults')
        assert status == 200
        with twin.connect() as fresh:  # faults gone, device usable again
            assert send(fresh, VOLUME_SET_55)
        assert twin.get('/log')['entries'][0]['kind'] == 'connect'


class TestFrontPanel:
    def test_patch_changes_state_and_reports_when_no_push_is_possible(self, twin: Twin) -> None:
        result = twin.post('/front-panel', {'patch': {'volume': 77, 'input': 4, 'power': True}})
        assert result['applied'] == {'volume': 77, 'input': 4, 'power': True}
        assert {'volume': 77, 'input': 4, 'power': True}.items() <= twin.state().items()
        # mx160 boots with feedback off, so the protocol sends nothing unsolicited yet
        assert result['push']['status'] == 'not-pushed-feedback-level-off'

    def test_patch_pushes_unsolicited_update_to_connected_client(self, twin: Twin) -> None:
        with twin.connect() as client:
            send(client, RAISE_FEEDBACK)
            result = twin.post('/front-panel', {'patch': {'volume': 77}})
            pushed = recv_or_none(client, 2.0)
        assert result['push']['status'] == 'pushed'
        assert pushed is not None and b'77' in pushed
        assert result['push']['messages']
        assert any(e.get('unsolicited') for e in twin.get('/log')['entries'])

    def test_unknown_key_is_rejected_and_names_valid_keys(self, twin: Twin) -> None:
        status, payload = twin.request('POST', '/front-panel', {'patch': {'bogus': 1}})
        assert status == 400 and 'volume' in payload['error']

    def test_bad_value_changes_nothing(self, twin: Twin) -> None:
        status, _ = twin.request(
            'POST', '/front-panel', {'patch': {'power': True, 'volume': 'loud'}}
        )
        assert status == 400
        assert twin.state()['power'] is False

    def test_empty_patch_is_400(self, twin: Twin) -> None:
        status, _ = twin.request('POST', '/front-panel', {'patch': {}})
        assert status == 400


class TestFaults:
    def test_unknown_fault_is_400(self, twin: Twin) -> None:
        status, payload = twin.request('POST', '/faults', {'name': 'explodes'})
        assert status == 400 and 'refuses-connections' in payload['error']

    @pytest.mark.parametrize('body', [{'name': 'slow-replies'}, {'name': 'slow-replies', 'delayMs': -1}])
    def test_slow_replies_needs_valid_delay(self, twin: Twin, body: dict[str, Any]) -> None:
        status, _ = twin.request('POST', '/faults', body)
        assert status == 400

    def test_refuses_connections(self, twin: Twin) -> None:
        twin.post('/faults', {'name': 'refuses-connections'})
        client = twin.connect()
        outcome = hard_close_outcome(client, POWER_ON)
        client.close()
        assert outcome == b''  # hard failure, never a reply
        assert twin.state()['power'] is False
        refused = [e for e in twin.get('/log')['entries'] if e['kind'] == 'refused']
        assert len(refused) == 1 and refused[0]['data'] == 'refuses-connections'

        twin.delete('/faults')
        with twin.connect() as recovered:
            assert send(recovered, POWER_ON)
        assert twin.state()['power'] is True

    def test_goes_offline_closes_live_sockets_and_refuses_reconnects(self, twin: Twin) -> None:
        with twin.connect() as live:
            assert send(live, VOLUME_SET_55)
            twin.wait_for_log(1)
            state_before = twin.state()
            log_before = [e for e in twin.get('/log')['entries'] if e['kind'] in ('rx', 'tx')]

            twin.post('/faults', {'name': 'goes-offline'})

            # the already-open socket is hung up (EOF or reset), never left open and silent
            assert hard_close_outcome(live, POWER_ON) == b''

        # state and command log survive the outage
        assert twin.state() == state_before
        log_after = [e for e in twin.get('/log')['entries'] if e['kind'] in ('rx', 'tx')]
        assert log_after == log_before

        # reconnects are refused while the outage lasts
        again = twin.connect()
        assert hard_close_outcome(again, POWER_ON) == b''
        again.close()
        assert twin.state() == state_before
        refused = [e for e in twin.get('/log')['entries'] if e['kind'] == 'refused']
        assert [e['data'] for e in refused] == ['goes-offline']

        # clearing faults brings the device back with its state intact
        twin.delete('/faults')
        with twin.connect() as recovered:
            assert send(recovered, POWER_ON)
        assert twin.state()['volume'] == 55 and twin.state()['power'] is True

    def test_goes_silent_accepts_but_never_replies_or_acts(self, twin: Twin) -> None:
        twin.post('/faults', {'name': 'goes-silent'})
        with twin.connect() as client:
            client.sendall(VOLUME_SET_55)
            assert recv_or_none(client, 0.8) is None
            assert twin.get('/health')['clients'] == 1  # connection stays open
        assert twin.state()['volume'] == 30
        assert len(twin.wait_for_log(1)) == 1
        assert [e for e in twin.get('/log')['entries'] if e['kind'] == 'tx'] == []

    def test_acknowledges_but_does_not_act_replies_like_success_leaves_state(
        self, twin: Twin
    ) -> None:
        with twin.connect() as honest:
            honest_replies = run_three_commands(honest)
        twin.post('/reset')

        twin.post('/faults', {'name': 'acknowledges-but-does-not-act'})
        with twin.connect() as client:
            replies = run_three_commands(client)

        assert replies == honest_replies  # byte-identical to a real success
        assert DEFAULT_STATE_SUBSET.items() <= twin.state().items()  # nothing happened
        assert [e['command'] for e in twin.wait_for_log(3)] == [
            'power_on', 'volume_set', 'source_set'
        ]

    def test_control_without_the_fault_the_same_commands_do_act(self, twin: Twin) -> None:
        """Red-first control: the assertion above only passes because the fault works."""
        with twin.connect() as client:
            run_three_commands(client)
        assert ACTED_STATE_SUBSET.items() <= twin.state().items()
        assert not DEFAULT_STATE_SUBSET.items() <= twin.state().items()

    def test_acknowledged_commands_resume_acting_after_fault_cleared(self, twin: Twin) -> None:
        twin.post('/faults', {'name': 'acknowledges-but-does-not-act'})
        with twin.connect() as client:
            send(client, VOLUME_SET_55)
            assert twin.state()['volume'] == 30
            twin.delete('/faults')
            send(client, VOLUME_SET_55)
        assert twin.state()['volume'] == 55

    def test_allows_one_controller_refuses_the_second(self, twin: Twin) -> None:
        twin.post('/faults', {'name': 'allows-one-controller'})
        with twin.connect() as first:
            assert send(first, POWER_ON)
            second = twin.connect()
            outcome = hard_close_outcome(second, VOLUME_SET_55)
            second.close()
            assert outcome == b''
            assert send(first, INPUT_SELECT_3)  # first controller is unaffected
        state = twin.state()
        assert state['volume'] == 30 and state['input'] == 3
        refused = [e for e in twin.get('/log')['entries'] if e['kind'] == 'refused']
        assert [e['data'] for e in refused] == ['allows-one-controller']

    def test_slow_replies_delay_the_reply(self, twin: Twin) -> None:
        twin.post('/faults', {'name': 'slow-replies', 'delayMs': 700})
        with twin.connect() as client:
            started = time.monotonic()
            reply = send(client, VOLUME_SET_55)
            elapsed = time.monotonic() - started
        assert reply and elapsed >= 0.65
        assert twin.state()['volume'] == 55

    def test_delete_clears_every_fault(self, twin: Twin) -> None:
        twin.post('/faults', {'name': 'goes-silent'})
        twin.post('/faults', {'name': 'refuses-connections'})
        assert twin.delete('/faults') == {'faults': {}}
        with twin.connect() as client:
            assert send(client, POWER_ON)
