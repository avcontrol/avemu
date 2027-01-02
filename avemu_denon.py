"""Denon and Marantz receiver behavior the generic engine cannot express.

The ASCII receiver families (denon/_receiver.yaml, marantz/_receiver.yaml) define command_families
that the engine's loaded commands do not carry through: setters change no state, the Z2? query is
shared between zone 2 power and volume, bools print as 0/1 (PW? -> PW0, not PWSTANDBY), setters
answer OK instead of echoing, MS? prints a placeholder, and the volume state is a whole number. This
module answers the documented PW, ZM, MU, SI, MS?, MV and Z2 families itself and leaves every other
command to the engine. Invalid commands are ignored (framing.invalid_commands: ignored), so they get no reply.
"""

from __future__ import annotations

import re
from typing import Any

from pyavcontrol import EmulatorClient
from pyavcontrol.schema import ProtocolDefinition

FAMILIES = ('denon-avr', 'marantz-avr')

MAX_LEVEL = 98  # volume_level range 0-98

# MV{nn} whole step, MV{nnn} half step (MV505 = 50.5)
MAIN_VOLUME = re.compile(r'MV(?P<whole>\d{2})(?P<half>5?)')
# MVUP / Z2UP amount 1, MVDOWN / Z2DOWN amount -1 (the document's delta forms)
STEPS = {'MVUP': 1, 'MVDOWN': -1, 'Z2UP': 1, 'Z2DOWN': -1}
ZONE2_VOLUME = re.compile(r'Z2(?P<level>\d{2})')

# command prefix -> (state variable, reply prefix, words for True/False), per the PW, ZM and MU families
SWITCHES = {
    'PW': ('power', 'PW', ('ON', 'STANDBY')),
    'ZM': ('main_zone', 'ZM', ('ON', 'OFF')),
    'MU': ('mute', 'MU', ('ON', 'OFF')),
}


def applies_to(protocol: ProtocolDefinition) -> bool:
    return protocol.device is not None and protocol.device.family in FAMILIES


def prepare_protocol(protocol: ProtocolDefinition) -> None:
    """Hold the main volume in half steps: the engine's int state would round 34.5 to 34."""
    volume = protocol.state.device['volume']
    volume.type = 'float'
    volume.min = 0
    volume.max = MAX_LEVEL


def encode_main_volume(level: float) -> str:
    """34.5 -> MV345, 50 -> MV50, 5 -> MV05."""
    whole = int(level)
    return f'MV{whole:02d}5' if level != whole else f'MV{whole:02d}'


def handle(emulator: EmulatorClient, protocol: ProtocolDefinition, command: str) -> bytes | None:
    """Reply to one command (without its terminator), or None to leave it to the engine."""
    if command.startswith('MV') and not command.startswith('MVMAX'):
        return _main_volume(emulator, protocol, command)
    if command.startswith('Z2'):
        return _zone2(emulator, protocol, command)
    if command[:2] in SWITCHES:
        return _switch(emulator, protocol, command)
    if command == 'MS?':
        return _reply(protocol, 'MS' + emulator.state.get('surround_mode'))
    if command.startswith('SI'):
        return _source(emulator, protocol, command)
    return None


def _reply(protocol: ProtocolDefinition, text: str) -> bytes:
    return (text + protocol.protocol.response_eol).encode(protocol.protocol.encoding)


def _main_volume(emulator: EmulatorClient, protocol: ProtocolDefinition, command: str) -> bytes:
    if command == 'MV?':
        return _reply(protocol, encode_main_volume(emulator.state.get('volume')))
    if command in STEPS:
        level = emulator.state.get('volume') + STEPS[command]
        if not 0 <= level <= MAX_LEVEL:
            return b''
        emulator.state.set('volume', level)
        return _reply(protocol, encode_main_volume(level))
    match = MAIN_VOLUME.fullmatch(command)
    if match is None:
        return b''
    level = int(match['whole']) + (0.5 if match['half'] else 0)
    if level > MAX_LEVEL:
        return b''
    emulator.state.set('volume', level)
    return _reply(protocol, encode_main_volume(level))


def _switch(emulator: EmulatorClient, protocol: ProtocolDefinition, command: str) -> bytes | None:
    variable, prefix, (on, off) = SWITCHES[command[:2]]
    if variable == 'main_zone' and variable not in protocol.state.device:
        variable = 'main_zone_power'  # marantz/_receiver.yaml names the ZM state main_zone_power
    if command == prefix + '?':
        return _reply(protocol, prefix + (on if emulator.state.get(variable) else off))
    if command in (prefix + on, prefix + off):
        emulator.state.set(variable, command == prefix + on)
        return _reply(protocol, command)
    return None


def _source(emulator: EmulatorClient, protocol: ProtocolDefinition, command: str) -> bytes | None:
    if command == 'SI?':
        return None
    # SI{source} echoes the source; invalid commands are ignored
    if command[2:] not in _source_names(protocol):
        return b''
    emulator.state.set('source', command[2:])
    return _reply(protocol, command)


def _on_off(protocol: ProtocolDefinition, prefix: str, on: bool) -> bytes:
    return _reply(protocol, prefix + ('ON' if on else 'OFF'))


def _zone2(emulator: EmulatorClient, protocol: ProtocolDefinition, command: str) -> bytes | None:
    state = emulator.state
    match command:
        case 'Z2?':
            return _on_off(protocol, 'Z2', state.get('zone2_power'))
        case 'Z2ON' | 'Z2OFF':
            state.set('zone2_power', command == 'Z2ON')
            return _reply(protocol, command)
        case 'Z2MV?':
            return _reply(protocol, f'Z2MV{state.get("zone2_volume"):02d}')
        case 'Z2UP' | 'Z2DOWN':
            level = state.get('zone2_volume') + STEPS[command]
            if not 0 <= level <= MAX_LEVEL:
                return b''
            state.set('zone2_volume', level)
            return _reply(protocol, f'Z2{level:02d}')
        case 'Z2MU?':
            return _on_off(protocol, 'Z2MU', state.get('zone2_mute'))
        case 'Z2MUON' | 'Z2MUOFF':
            state.set('zone2_mute', command == 'Z2MUON')
            return _reply(protocol, command)
    if command.startswith(('Z2CS', 'Z2CV', 'Z2HPF', 'Z2PS', 'Z2MU', 'Z2MV')):
        return None

    volume = ZONE2_VOLUME.fullmatch(command)
    if volume is not None:
        level = int(volume['level'])
        if level > MAX_LEVEL:
            return b''
        state.set('zone2_volume', level)
        return _reply(protocol, command)

    # Z2{source} selects the source and combines power on
    if command[2:] in _source_names(protocol):
        state.set('zone2_source', command[2:])
        state.set('zone2_power', True)
        return _reply(protocol, command)
    return b''


def _source_names(protocol: ProtocolDefinition) -> set[str]:
    entries: Any = protocol.enumerations['sources'].default_entries
    return {entry.name for entry in entries}
