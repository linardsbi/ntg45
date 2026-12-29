"""The simulated amplifier behind AVUnit's Sound commands.

No guest access. The Sound settings change only for writes from the unit.
`report` is the status the real amplifier would return, laid out as AVUnit's decoders read it.
"""

from machine import GuestError

# Sub CPU commands as (command, data size). The action command is the tuner's too.
QUERY, ACTION = (0x9102, 0), (0x9402, 7)
STATUS, LOGIC7 = 0x9182, 0x26
TREBLE, BASS, BALANCE, FADER = 0x2B, 0x2A, 0x25, 0x24
AXES = (TREBLE, BASS, BALANCE, FADER)  # order of `levels` and of the Mac receiver
LIMIT = 10
LOWER, RAISE = 3, 4  # one step of balance or fader


class Amplifier:
    def __init__(self, levels=(0, 0, 0, 0), *, logic7=None):
        if len(levels) != len(AXES) or any(not -LIMIT <= n <= LIMIT for n in levels):
            raise ValueError("amplifier levels")
        if logic7 not in (None, 0, 1, 2):
            raise ValueError("amplifier Logic 7 mode")
        # DlAudio 0x3d700 initializes local program and navigation attenuation.
        self.attenuation = 30
        self.levels = tuple(levels)
        self.logic7 = logic7  # None when the option is absent, else Off, On or Tailgate.

    def report(self, boost=False):
        """The status event: the settings as signed five-bit fields, fader first. The input
        volume of the source in use is the top bit beside treble."""
        # AVAudioDataDisp at 0x2db30 reads type zero at byte 3 and SoundSetManager at
        # 0x141804 reorders the fields.
        fields = bytearray(n & 31 for n in reversed(self.levels))
        # V850 DlAudio 0x807bc sets balance bit 5, surround in treble bits 5:6.
        fields[1] |= 0x20
        fields[3] |= (self.logic7 or 0) << 5 | boost << 7
        return STATUS, bytes((0, 0, 0, 0, 86 - self.attenuation)) + fields

    def change(self, data, pair):
        """Apply one write for the active source. DlAudio 0x45168 reports every change."""
        if len(data) != ACTION[1] or data[:3] != bytes((*pair, 0)) or any(data[5:]):
            raise GuestError(f"amplifier: action {data.hex()}")
        operation, value = data[3], data[4]
        if operation == LOGIC7:
            if self.logic7 is None or value > 2:
                raise GuestError(f"amplifier: unsupported Logic 7 mode {value}")
            self.logic7 = value
            return
        if operation not in AXES:
            raise GuestError(f"amplifier: unserved operation {operation:#x}")
        axis = AXES.index(operation)
        tone = operation in (TREBLE, BASS)
        levels = list(self.levels)
        if tone:
            if value > 2 * LIMIT:
                raise GuestError(f"amplifier: tone value {value} outside range")
            levels[axis] = value - LIMIT
        else:
            if value not in (LOWER, RAISE):
                raise GuestError(f"amplifier: unknown direction {value}")
            step = 1 if value == RAISE else -1
            levels[axis] = min(LIMIT, max(-LIMIT, levels[axis] + step))
        self.levels = tuple(levels)
