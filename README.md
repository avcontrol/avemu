# AVEmu - Emulator for A/V Equipment RS232 Control Testing

[![MIT license](http://img.shields.io/badge/license-MIT-brightgreen.svg)](http://opensource.org/licenses/MIT)
![beta_badge](https://img.shields.io/badge/maturity-Beta-yellow.png)
[![Donate](https://img.shields.io/badge/Donate-PayPal-green.svg)](https://www.paypal.com/cgi-bin/webscr?cmd=_donations&business=WREP29UDAMB6G)
[![Buy Me A Coffee](https://img.shields.io/badge/buy%20me%20a%20coffee-donate-yellow.svg)](https://buymeacoffee.com/DYks67r)

## Overview

AVEmu exposes a TCP port that emulates responses to commands for A/V equipment using
[pyavcontrol](https://github.com/rsnodgrass/pyavcontrol) protocol definitions. This enables
testing client libraries and Home Assistant integrations without requiring physical hardware.

![avemu demo](demo/avemu-demo.gif)

Key features:

- **Protocol-accurate responses** - Uses pyavcontrol YAML definitions for exact response formats
- **Best-effort state tracking** - Maintains device state between commands (see limitations below)
- **Multiple formats** - Supports both slash (`mcintosh/mx160`) and underscore (`mcintosh_mx160`) model IDs
- **Auto port detection** - Uses device's default IP port when available
- **Interactive TUI** - Rich terminal interface with protocol browser, help (`?`), and license (`L`) views

## How It Works

```mermaid
flowchart LR
    subgraph Client ["Test Client"]
        A[Your App / HA Integration]
    end

    subgraph Emulator ["avemu"]
        B[TCP Server<br/>port 84/4999]
        C[EmulatorClient]
        D[Device State<br/>power, volume, etc.]
    end

    subgraph Protocol ["pyavcontrol"]
        E[Protocol YAML<br/>mcintosh/mx160.yaml]
    end

    A -->|"!POWER?"| B
    B --> C
    C <--> D
    C <--> E
    B -->|"!POWER(ON)"| A

    style B fill:#4a9eff,color:#fff
    style C fill:#28a745,color:#fff
    style D fill:#ffc107,color:#000
    style E fill:#6f42c1,color:#fff
```

**Flow:**
1. Client connects to AVEmu's TCP server
2. Commands are parsed by `EmulatorClient` using protocol YAML definitions
3. Device state is updated and tracked between commands
4. Protocol-accurate responses are generated and returned

## Installation

```bash
pip install avemu
```

Or for development:

```bash
git clone https://github.com/rsnodgrass/avemu.git
cd avemu
pip install -e .
```

## Usage

### List Supported Models

```bash
avemu --supported
```

### Start Emulator

```bash
# just specify the model - TUI launches automatically
avemu mcintosh/mx160

# underscore format also works
avemu mcintosh_mx160

# specify custom port
avemu lyngdorf/cd2 --port 5000

# debug logging
avemu mcintosh/mx160 --debug

# disable TUI for headless / CI use
avemu mcintosh/mx160 --no-tui
```

### Connect to Emulator

```bash
# using netcat
nc localhost 84

# send commands
!POWER?
!POWER(1)
!VOL?
```

## Test-Control API

Start with `--control-port` to make the emulator a digital twin a test suite can reset, steer, break and inspect. Tests assert what the device is now doing (`/state`), not what a UI shows.

```bash
avemu mcintosh/mx160 --port 5001 --control-port 6001 --no-tui
```

- **Bind address:** `127.0.0.1` by default. Pass `--control-host <lan-ip>` for a physical phone. The API is unauthenticated, so keep it on a trusted network.
- **Format:** JSON over HTTP. Errors are `{ "error": "..." }` with status 400, 404 or 413.
- **Disabled** unless `--control-port` is given.

| Endpoint | Purpose |
|---|---|
| `GET /health` | `{ model, port, clients }` |
| `GET /state` | `{ model, state }` with normalized keys |
| `GET /log?since=<seq>` | `{ entries, next, truncated }` |
| `POST /reset` | defaults, empty log, no faults, all clients dropped |
| `POST /front-panel` | `{ patch }`: change state as if on the device |
| `POST /faults` | `{ name, ...params }`: inject a fault |
| `DELETE /faults` | clear every fault |

```bash
curl -s localhost:6001/health
# {"model": "mcintosh/mx160", "port": 5001, "clients": 0}

curl -s localhost:6001/state
# {"model": "mcintosh/mx160", "state": {"power": false, "volume": 30, "mute": false, "input": 0, ...}}

curl -s -X POST localhost:6001/reset
```

### State keys

`source` is exposed as `input`. Everything else keeps the protocol's own name. Multi-zone devices use `zoneN_<key>`.

| Model | Keys |
|---|---|
| `mcintosh/mx160` | `power volume mute input loudness dim_level trim_bass trim_treble trim_center trim_lfe trim_surround_left trim_surround_right trim_height verbosity zone2_power zone2_volume zone2_mute zone2_input dim roomperfect_focus roomperfect_voicing lipsync audio_mode audio_type trim_surround max_volume volume_offset` |
| `oppo/bdp83` | `power playback_state tray_status volume mute disc_type track chapter total_tracks total_chapters time_elapsed time_remaining repeat_mode` |
| `xantech/mrc88` | `zone1..8_power`, `zone1..8_input`, `zone1..8_volume`, `zone1..8_mute` (no top-level `power`) |
| `mcintosh/ma7900` | `power volume mute input` |
| `mcintosh/mr89` | `power band frequency preset signal_strength stereo rds_station rds_program_type` |

### Command log

Every entry has a `seq` that only goes up, even across `/reset`. Poll with `since=<next>` from the previous response. `truncated` is true if the 5000-entry buffer dropped entries you had not read.

```bash
curl -s 'localhost:6001/log?since=0'
# {"entries": [
#   {"seq": 1, "ts": "...", "client": "127.0.0.1:50211", "kind": "connect", "data": ""},
#   {"seq": 2, "ts": "...", "client": "127.0.0.1:50211", "kind": "rx", "data": "!VOL(55)",
#    "command": "volume_set", "args": {"level": 55}},
#   {"seq": 3, "ts": "...", "client": "127.0.0.1:50211", "kind": "tx", "data": "!VOL(55)"}
# ], "next": 3, "truncated": false}
```

- **Kinds:** `rx`, `tx`, `connect`, `disconnect`, `refused` (`data` names the fault), `dropped` (an older controller displaced by a new one on a device with `max_connections`; `data` is `max-connections`).
- **`command` and `args`:** the protocol's command name and parsed arguments, present on `rx` when the command is recognized.
- **Pushes:** an unsolicited front-panel update appears as a `tx` entry with `"unsolicited": true`.

### Front panel

Applies the patch atomically (a bad key or value changes nothing) and, when the protocol defines an unsolicited update for the change, sends it to every connected client.

```bash
curl -s -X POST localhost:6001/front-panel -d '{"patch": {"volume": 77, "input": 4}}'
# {"applied": {...}, "state": {...},
#  "push": {"status": "pushed", "messages": ["!VOL(77)", ...], "delivered": 1}}
```

`push.status` is one of `pushed`, `no-change`, `no-clients-connected`, `not-pushed-feedback-level-off` (the protocol has an update but the device feedback level is 0; the MX160 boots that way, send `!VERB(2)` to enable) or `not-pushed-protocol-defines-no-unsolicited-update`.

### Faults

```bash
curl -s -X POST localhost:6001/faults -d '{"name": "slow-replies", "delayMs": 1500}'
curl -s -X DELETE localhost:6001/faults
```

| Fault | What the twin does |
|---|---|
| `refuses-connections` | closes every new connection immediately with a reset (existing connections are untouched) |
| `goes-offline` | closes every live connection and resets every new one until faults are cleared; state and command log are kept |
| `goes-silent` | accepts and reads, but processes nothing and never replies; state unchanged |
| `acknowledges-but-does-not-act` | replies exactly as a success would, then discards the state change |
| `allows-one-controller` | refuses a new connection while another client is connected |
| `slow-replies` | waits `delayMs` (0..60000, required) before processing each command |

Faults combine until `DELETE /faults` or `POST /reset`.

### Framing

Commands are split on the protocol's `command_eol` (CR, LF and CRLF are always accepted), so several pipelined commands in one TCP segment each run. A command split across segments is reassembled. An unterminated command is processed after 250 ms.

### Binary protocols

Protocols with `encoding: binary` (Arcam, Mark Levinson, JVC, Lexicon and about 100 more) are served by a separate byte-level engine, `avemu_binary.py`. There is no terminator to split on: a frame ends where its template ends (or where the protocol's length byte says), so `0x00`, `0x0A` and `0x0D` inside a frame are plain data.

- **Matching:** commands are matched on bytes against the catalog's frame templates. A frame split across TCP segments is reassembled; bytes that fit no frame are skipped to resync.
- **Length and checksum:** when the protocol declares `checksum` / `checksum_algorithm` and `framing.length_byte_position: 0`, packets are validated on the way in and built the same way on the way out. A packet with a bad checksum is ignored.
- **Replies:** built as bytes from the catalog's reply frame and the device state. A command with no reply frame in the catalog gets no reply.
- **State:** `state_change` is honored when the catalog declares it. Without it, a setter whose argument is named like a state variable (`volume.set {volume}`) stores it, and `on` / `off` / `toggle` set the variable named like the command group.
- **Log:** `/log` shows frames as hex, for example `21 01 0D 01 F0 0D`.

## Example Session

```console
$ avemu mcintosh/mx160
# TUI launches - shows device state, command log, and protocol info

# In another terminal:
$ nc localhost 84
!POWER?
!POWER(0)
!POWER(1)
!POWER OK
!VOL?
!VOL(50)
```

## Docker

```bash
# build with default model
docker build -t avemu .

# build with specific model
docker build --build-arg DEVICE_MODEL=lyngdorf/cd2 -t avemu .

# run
docker run -p 4999:4999 avemu
```

## Supported Devices

See [pyavcontrol SUPPORTED.md](https://github.com/rsnodgrass/pyavcontrol/blob/main/SUPPORTED.md)
for the complete list. Devices are defined in YAML format - contributions welcome.

| Manufacturer | Models              |
|--------------|---------------------|
| McIntosh     | MX-160, MX-180      |
| Lyngdorf     | TDAI-3400, CD-2     |
| Xantech      | MRAUDIO8x8, MX88    |
| Trinnov      | Altitude32          |
| HDFury       | VRROOM              |
| ...and more  |                     |

## Limitations

> **Important:** AVEmu is a protocol testing tool, not a perfect hardware emulator.

AVEmu validates that commands send valid protocol data and that responses can be parsed correctly. However, state tracking is **best-effort only** and may not match real hardware behavior.

### What AVEmu is for

- **Protocol send/receive validation** - Verify your integration sends correctly formatted commands
- **Response parsing testing** - Ensure your code handles valid response formats
- **Integration development** - Build and test without physical hardware
- **CI/CD automated testing** - Include protocol tests in your test suite

### What AVEmu is NOT for

- **Exact device behavior validation** - Real devices have nuances AVEmu doesn't emulate
- **State machine correctness** - Setting `volume=20` then querying may not return `20`
- **Timing-sensitive operations** - AVEmu responds immediately without realistic delays
- **Complex device logic** - Features like input auto-switching, protection circuits, etc.

### TUI Keyboard Shortcuts

| Key | Action |
|-----|--------|
| `i` | Protocol information panel |
| `?` | Help / limitations |
| `L` | View license |
| `j/k` or `↑/↓` | Navigate |
| `/` | Search (in info panel) |
| `Enter` | Show details |
| `ESC` | Close panel |
| `q` | Quit |

## Support

If you find this tool useful, please consider contributing:

[![Donate](https://img.shields.io/badge/Donate-PayPal-green.svg)](https://www.paypal.com/cgi-bin/webscr?cmd=_donations&business=WREP29UDAMB6G)
[![Buy Me A Coffee](https://img.shields.io/badge/buy%20me%20a%20coffee-donate-yellow.svg)](https://buymeacoffee.com/DYks67r)

## License

AVEmu is released under the Business Source License (BSL).

- ✅ Free for home, hobby, and non-commercial use
- ✅ Free for Home Assistant users who are not charging for services
- 💼 Paid license required if you use AVEmu commercially

If you make money using AVEmu, we ask that you [support the project by
purchasing a commercial license](https://av-control.lemonsqueezy.com/).

## See Also

- [pyavcontrol](https://github.com/rsnodgrass/pyavcontrol) - Protocol definitions library
- [ha-avcontrol-transport](https://github.com/rsnodgrass/ha-avcontrol-transport) - Home Assistant integration
