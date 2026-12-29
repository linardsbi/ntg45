"""The original CarConditioner.exe: what its host and peers know about it.

`unit.py` runs it and plays its surroundings. The addresses below read the program, never
change it.
"""

import struct
from datetime import datetime, timedelta

import menu
from ipi import NOTIFY, REQUEST, START_SCREEN
from machine import GuestError
from notices import Notices
from peers import SECTOR, Backup
from settings_peer import SettingsPeer
from unit import CHANGE_SCREEN, SYSTEM_PARAMETERS, Program

# Guest objects, identified by their vtable.
HANDLER_VTABLE, MANAGER_VTABLE, KEYS_VTABLE = 0xA7B14, 0xB3134, 0xBD3FC
CLOCK = 69  # slot of the program's IPI client
BACKUP_BLOCK = 0x98888  # the four bytes naming the program's backup area
# Commands the program sends to HMI Manager: set the clock, and switch the display off.
SET_CLOCK, DISPLAY_OFF = (REQUEST, 0x23000001), (NOTIFY, 0xC0)
SAVE_TIME, TIME_REPLY, AWAITING_CLOCK = (NOTIFY, 0x133), 0x134, 0x10000
# Events of the sub CPU: its ready state, and the date and time.
SUB_CPU_READY, SUB_CPU_TIME = 0x8585, 0xB382
# The two status queries have no data. The clock format is one byte (12 or 24 h).
SUB_CPU_EQUIPMENT = (0xA901, 0xA902)
SUB_CPU_FORMAT, SUB_CPU_BRIGHTNESS = 0xB304, 0xA104
CLOCK_INTERVAL = 10000  # ms. With no signal for 20 seconds the unit disables Time.
TIME_VALID = 3  # last byte of the time event; with other values the program ignores it
ROOT_SCREEN, CONSUMPTION_SCREEN, ENERGY_SCREEN = 0x09000B00, 0x09000040, 0x09000041
INSTRUMENTS = {ROOT_SCREEN: 0, CONSUMPTION_SCREEN: 24, ENERGY_SCREEN: 25}
TABS, FOOTER, BODY = 0, 3, 9  # focus areas on an instrument screen
# Fifteen minutes of simulated fuel and charge readings. The unit derives both axes.
HISTORY = tuple(
    zip(
        (50, 74, 128, 86, 47, 105, 99, 54, 68, 0, 45, 98, 134, 97, 82),
        (10, 30, 0, 45, 15, 55, 24, 0, 12, 73, 28, 17, 7, 37, 50),
    )
)


PARKED = (0, 0, 0, 0, 0, 0, 134, 0, 0)  # energy state (0xa981): parked, 67% charge


def equipment(process, language, brightness, extended, base=None):
    """The system parameter set and extension object of the simulated equipment, as two new
    blocks of `process`, which needs ipi.dll: for a program's parameter message, or for HMI
    Manager's public client. `extended` adds the reader, the hybrid drive, SD and USB.

    `base` is a profile body whose other options stay on: 256 parameter bytes, a flag word and
    256 bytes of the extension object. Its consumption unit does not: these show l/100 km."""
    p = process
    parameters, extra = p.alloc(256), p.alloc(260)
    p.call(p.modules["ipi.dll"].exports[317], extra)
    if base:
        p.put(parameters, base[:256])
        p.put(extra + 4, base[260:])
        p.put(extra + 0x3C, b"\0")  # not miles per gallon
    p.put(parameters + 3, bytes((language,)))
    p.put(parameters + 8, bytes((brightness,)))
    p.put(parameters + 31, b"\x01\x01")
    # Enable country and time zones, camera, favourites and 15-minute history.
    for offset in (0x15, 0x21, 0x24, 0x38, 0x3B, 0x41):
        p.put(extra + offset, b"\x01")
    if extended:  # reader, hybrid drive, SD and USB
        for offset in (0x16, 0x1F, 0x3F, 0x44):
            p.put(extra + offset, b"\x01")
    p.put(extra + 0x36, bytes((3 if extended else 4,)))
    p.put(extra + 0x92, bytes((language,)))  # 1 English, 4 German
    return parameters, extra


def consumption(samples):
    """Two big-endian samples per 11-byte record of the instrument's 0xa982 event."""
    data = bytearray(178)
    data[1] = len(samples)
    for i, (fuel, charge) in enumerate(samples):
        struct.pack_into(">HB", data, 3 + 11 * (i // 2) + 4 * (i % 2), fuel, charge)
    return data


class CarConditioner(Program):
    EXE = "carconditioner.exe"
    PATH = "\\Windows\\CarConditioner.exe"
    SERVER = "NMSG_WAIT_ipi_CarCon_server"
    IPI = ("ipi_carconditioner.dll", 1)

    def __init__(
        self,
        image,
        resources,
        display=None,
        now=None,
        language=1,
        brightness=10,
        line_status=None,
        sector=bytes(SECTOR),
        notices=None,
    ):
        """Use the same application list and optional equipment as the other tabs.

        `sector` is the backup area the unit starts with. `notices` is the window's `Presenter`,
        which the caller closes."""
        now = now or datetime.now()
        if line_status is None:
            line_status = menu.line_status()
        self.extended = 2016 in line_status
        self.local_time = None
        self._profile = now, language, brightness
        self.resources, self.notices = resources, None
        self._presenter = notices
        self.sector = bytearray(sector)
        super().__init__(image, resources, display, now, line_status)

    # --- peers ---

    def _backup(self):
        p = self.process
        Backup(p, self.sector, p.read(BACKUP_BLOCK, 4))

    def _peers(self):
        self.peer.handlers.update(
            {
                (START_SCREEN, None): self._start_screen,
                SET_CLOCK: self._set_clock,
                DISPLAY_OFF: self._display_off,
                SAVE_TIME: self._save_time,
            }
        )
        self.settings = SettingsPeer(self)
        handlers = self.sub_cpu_requests.handlers
        for command in SUB_CPU_EQUIPMENT:
            handlers[command, 0] = lambda _: bytes(8)
        handlers[SUB_CPU_FORMAT, 1] = self._format
        handlers[SUB_CPU_BRIGHTNESS, 1] = self._brightness_preview
        self.notices = Notices(self, self.resources, self._presenter)

    @staticmethod
    def _format(data):
        if data[0] not in (1, 2):
            raise GuestError(f"unknown clock format {data[0]}")
        return bytes(8)

    @staticmethod
    def _brightness_preview(data):
        if data[0] > 11:
            raise GuestError(f"unserved brightness preview {data[0]}")
        return bytes(8)

    def _set_clock(self, message):
        if len(message.payload) != 7:  # the same command also arrives bare, meaning unknown
            return False
        year, month, day, hour, minute, second = message.payload[:6]
        time = datetime(2000 + year, month, day, hour, minute, second)
        self.process.clock = time, self.process.now
        return True

    def _start_screen(self, _):
        # The program itself chooses the instrument and asks HMI Manager to display it.
        if self.target in INSTRUMENTS:
            self.resume(self.target)

    def resume(self, route=ROOT_SCREEN):
        self.peer.target = None
        self.send(CHANGE_SCREEN, 1, route, 4, 0, 0, 0, 0)

    def _display_off(self, _):
        self.sleeping = True
        return True

    # --- boot ---

    def _objects(self):
        p = self.process
        self._expect(self.handler, HANDLER_VTABLE, "main handler")
        self.ui = p.u32(self.handler + 276)
        self.keys = p.u32(self.ui + 8)
        self.manager = p.u32(self.ui + 64)
        self._expect(self.keys, KEYS_VTABLE, "key manager")
        self._expect(self.manager, MANAGER_VTABLE, "screen manager")

    def _start(self):
        now, language, brightness = self._profile
        p = self.process
        self.time_buf = p.alloc(20)
        self._expect(self.manager + 296, 2, "boot stage")

        # A peer supplies the system parameter set, then opens the root screen.
        parameters, extra = equipment(p, language, brightness, self.extended)
        self.settings.initial(parameters, extra)
        self.send(SYSTEM_PARAMETERS, parameters, extra)
        self._expect(self.manager + 296, 6, "parameter stage")
        self.command(149, struct.pack("<6I", *(1,) * 6))
        self._expect(self.manager + 296, 15, "screen stage")
        self.command(0x103, arg=3)  # ignition on: no warning
        self.send(CHANGE_SCREEN, 1, ROOT_SCREEN, 0, 0, 0, 0, 0)
        self._settle()
        if self.active != 0 or not self.submissions:
            raise GuestError("the root screen did not appear")
        self._sub_cpu(SUB_CPU_READY, (0, 3))
        self.update_time(now)
        if self.extended:
            self.report_readiness()
        self._sub_cpu(0xA982, consumption(HISTORY))
        if self.extended:
            self._sub_cpu(0xA981, PARKED)
        self._settle(tick=True)

    def report_readiness(self):
        """The device notices without which the Language and Import/export rows are greyed."""
        self.command(0x14E)  # language ready
        self.command(0x153)  # removable storage ready
        for medium in (0x10000, 0x20000):  # SD and USB
            self.command(0x10B, struct.pack("<I", 1), arg=1, b=medium)

    @property
    def idle(self):
        p = self.process
        return (
            not self.pending & 0x901
            and not p.u32(self.manager + 312)
            and self.ready in p.main.waits
            and self._handled()
        )

    def close(self):
        if self.notices:
            self.notices.close()
        super().close()

    def tick(self, elapsed_ms, now=None):
        super().tick(elapsed_ms, now)
        self.notices.tick(elapsed_ms)

    def keys_to_row(self, keys):
        """Click one row. Send every detent but paint only the final selection."""
        for i, code in enumerate(keys):
            if code in (16, 17) and i + 1 < len(keys):
                self._press(code)
            else:
                self.key(code)

    def key(self, code):
        if self.notices.key(code):
            return
        super().key(code)
        # Some confirmations need a timer before the program accepts another key.
        # Leave interactive questions to the user.
        p = self.process
        started = p.now
        for _ in range(160):
            if self.notices.active or self.idle:
                return
            wake = p.next_deadline()
            if wake is None or wake - started > 5000:
                break
            self.tick(max(0, wake - p.now))
        raise GuestError("System did not finish handling the key")

    # --- the clock ---

    def _service(self):
        if self.local_time is None or self.process.now - self._reported_at < CLOCK_INTERVAL:
            return False
        base, at = self.process.clock
        self._report_time(base + timedelta(milliseconds=self.process.now - at))
        return True

    def _save_time(self, message):
        # The manual editor sends the *local* date and time. The program itself
        # applies the time zone, including after the first save.
        data = message.payload
        if len(data) != 21 or data[13] != 1:
            raise GuestError("unexpected manual clock request")
        value = datetime(*struct.unpack_from("<H5B", data, 14))
        self.command(TIME_REPLY, b"\x02")  # accepted, waiting for the clock
        self._report_time(value)
        return False  # the reply is a command, not a generic acknowledgement

    def _report_time(self, time):
        p = self.process
        data = (time.year - 2000, time.month, time.day, time.hour, time.minute, time.second)
        self._sub_cpu(SUB_CPU_TIME, (*data, TIME_VALID))
        p.run(until=lambda: not self.pending & AWAITING_CLOCK and self._handled())
        self._rest(True)
        self._reported_at = p.now
        last, self.local_time = self.local_time, time
        if last and last.replace(second=0, microsecond=0) == time.replace(second=0, microsecond=0):
            return
        clock = struct.pack(
            "<BBBBHBB12x", time.hour, time.minute, 0, 0, time.year, time.month, time.day
        )
        p.put(self.time_buf, clock)
        self.send(CLOCK, self.time_buf)

    def update_time(self, time):
        """Report local time. If needed the guest asks HMI Manager to set the CE clock."""
        self._report_time(time)
        self._settle(tick=True)

    # --- read-only state ---

    @property
    def pending(self):
        return self.process.u32(self.manager + 316)

    def dialog(self, index):
        return self.process.u32(self.manager + 124 + 4 * index)

    @property
    def active(self):
        """Index of the dialog in front, -1 before the root screen."""
        value = self.process.u32(self.manager + 264)
        return value - (1 << 32) if value >> 31 else value

    @property
    def focus(self):
        value = self.process.u32(self.dialog(self.active) + 176)
        return value - (1 << 32) if value >> 31 else value

    @property
    def area(self):
        return self.process.u16(self.manager + 288)

    @property
    def fullscreen(self):
        return bool(self.process.read(self.manager + 0x8B0, 1)[0])

    @property
    def transitioning(self):
        return bool(self.process.read(self.manager + 0x84C, 1)[0])

    @property
    def bluetooth(self):
        return not self.process.read(self.manager + 1259, 1)[0]

    @property
    def twelve_hour(self):
        return not self.process.read(self.manager + 1024, 1)[0]

    @property
    def level(self):
        if self.active == 8:  # brightness preview
            return self.process.u32(self.dialog(8) + 184)
        return self.process.u16(self.manager + 1000)

    @property
    def night(self):
        return self.process.read(self.manager + 998, 1)[0] == 2

    @property
    def assignment(self):
        return self.process.u32(self.manager + 2152)

    @property
    def state(self):
        settings = self.process.read(self.manager + 995, 6)
        return {"language": settings[0], "design": settings[3], "brightness": settings[5]}
