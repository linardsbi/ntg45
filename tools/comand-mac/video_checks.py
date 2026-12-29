"""The Video AUX test signal under AVUnit and under HMI Manager, offline, silent and without a
window.

`check_video(resources)` runs it; `python3 -EsB video_checks.py ISO` after `run` has built the
native library. It reads `shown`, the frame with the signal, against `frame`, the guest's own.
"""

import struct
import sys
from contextlib import closing
from datetime import datetime
from time import perf_counter

import hmi_process as hp
from av import AUDIO, AVUnit
from av_sources import DVD, INTERFACE, RADIO, TV, VIDEO_AUX, VIDEO_AUX_PAIRS
from hmi_process_checks import AUDIO_TAB, SYSTEM_TAB, VIDEO_TAB, opened, presses, switch
from menu import line_status
from process_checks import check, check_program
from resources import Resources
from scanout import W
from tuner import STATE
from unit import KEYS

START = datetime(2026, 6, 13, 8, 53)
SYSTEM_ROOT, SYSTEM_PAGE = 0x09000B00, 0x09000100
BLACK = int.from_bytes(b"\0\0\0\xff", sys.byteorder)
FULL = 800 * 480
ROW = 4 * W
KEY = {name[0]: code for name, code in KEYS.items()}
# Monitor functions: channel, input, aspect and one of the picture levels.
CHANNEL, INPUT, ASPECT, COLOUR = 2, 33, 23, 29


def sensor(unit, what, count):
    """`shown` differs from the guest's frame in `count` pixels, all of which it left black."""
    frame, shown = unit.frame, unit.shown
    if not count:
        check(shown is frame, f"{what}: no signal")
        return shown
    took = [a for a, b in zip(memoryview(frame).cast("I"), memoryview(shown).cast("I")) if a != b]
    check(len(took) == count, f"{what}: {len(took)} pixels of signal, not {count}")
    check(set(took) == {BLACK}, f"{what}: the signal covers only what the guest left black")
    check(unit.frame is frame == unit.display.scan.fb.raw, f"{what}: the frame stays")
    return shown


def outside(unit, top, bottom):
    """The signal stays in rows `top` to `bottom`."""
    frame, shown = unit.frame, unit.shown
    check(shown[: top * ROW] == frame[: top * ROW], "nothing above the video area")
    check(shown[bottom * ROW :] == frame[bottom * ROW :], "nothing below the video area")


class Held(AVUnit):
    """Keeps the device's report of the Video AUX source back while `hold` is set."""

    hold, held = False, None

    def _sub_cpu(self, code, data):
        if self.hold and code == STATE and tuple(data[:2]) in VIDEO_AUX_PAIRS.values():
            self.held = code, data
        else:
            super()._sub_cpu(code, data)

    def go(self, keys, ms=750):
        for key in keys:
            self.key(KEY[key])
        for _ in range(ms // 250):
            self.tick(250)


def unit(resources, interface):
    status = line_status()
    if not interface:
        del status[INTERFACE]
    return Held(resources.image, resources, line_status=status, now=START)


def enter(u):
    """FM, Video, its source list, then AUX."""
    u.go("urre")
    u.go("ue", 250)
    u.go("dde")


def picture_controls(u):
    """Brightness, contrast and colour each preview one step, which the signal follows."""
    row = 240 * W + 550
    for axis, (function, level) in enumerate(((18, 66), (25, 57), (29, 60))):
        u.go("de" if axis else "e", 250)
        sensor(u, f"slider {axis}", 102807)
        before = u.shown[4 * row : 4 * row + 3]
        u.go("u", 0)
        check(u.monitor.settings[function] == struct.pack("<3I", level, 1, 7), "preview sent")
        sensor(u, f"preview {function}", 102807)
        check(u.shown[4 * row : 4 * row + 3] != before, f"setting {function} changes the signal")
        u.go("e", 0)


def monitor_evidence(u):
    """A missing or foreign monitor setting takes the signal away, whenever it arrives."""
    settings = u.monitor.settings
    for function, value in ((CHANNEL, (5,)), (INPUT, (1, 1)), (ASPECT, (3, 1, 7)), (COLOUR, ())):
        saved = settings[function]
        settings[function] = struct.pack(f"<{len(value)}I", *value)
        sensor(u, f"monitor function {function} {value}", 0)
        settings[function] = saved
        sensor(u, f"monitor function {function} restored", FULL)


def interface_journey(u):
    home = u.frame
    check(u.shown_frequency == 1055, "FM 105.5")
    sensor(u, "FM", 0)
    u.go("urre")
    check(u.source == DVD, "DVD")
    sensor(u, "empty DVD", 0)
    u.go("ue", 250)
    u.hold = True
    u.go("dde")
    check(u.held and u.source == VIDEO_AUX and u.video == DVD, "AUX asked for, not reported")
    sensor(u, "AUX before the device reports it", 0)
    u.hold = False
    u._events.append(u.held)
    u.go("")
    check(u.video == VIDEO_AUX, "AUX reported")
    shown = sensor(u, "AUX", FULL)
    check(shown[:ROW] * 480 == shown, "flat bars")
    check(len({shown[i : i + 4] for i in range(0, ROW, ROW // 8)}) == 8, "eight bars")
    u.aux.signal = False
    sensor(u, "unplugged", 0)
    u.aux.signal = True
    sensor(u, "plugged in", FULL)
    u.aux.layer = False
    sensor(u, "input layer hidden", 0)
    u.aux.layer = True
    sensor(u, "input layer restored", FULL)
    monitor_evidence(u)
    u.go("e")
    sensor(u, "guest bars", 236000)
    outside(u, 121, 416)
    u.go("e", 250)
    sensor(u, "picture menu", 134077)
    picture_controls(u)
    u.go("dde")  # 4:3 in the options
    sensor(u, "4:3 options", 104430)
    u.go("ue")  # back to the wide row: the window stays narrow until confirmed
    sensor(u, "wide aperture, narrow window", 108855)
    u.go("de")
    sensor(u, "4:3 again", 104430)
    u.go("b", 250)
    sensor(u, "4:3 controls", 179950)
    u.go("ue")
    shown = sensor(u, "4:3 full", 292800)
    check(all(shown[at : at + 380] == u.frame[at : at + 380] for at in range(0, len(shown), ROW)),
          "4:3 leaves the pillars")  # fmt: skip
    u.go("e")
    for down, mode in ((3, 2), (5, 4)):
        u.go("e" + down * "d" + "e")
        check(u.monitor.settings[ASPECT] == struct.pack("<3I", mode, 1, 7), "aspect sent")
        sensor(u, f"aspect {mode}", 134077)
        u.go("b", 250)
    u.go("re", 500)
    sensor(u, "input volume", 167707)
    u.go("bre")
    check(u.source == VIDEO_AUX and u.sound_page, "Sound over AUX")
    sensor(u, "Sound", 0)
    u.go("b")
    sensor(u, "Sound closed", 236000)
    u.go("uue", 500)
    sensor(u, "source list", 160332)
    u.go("e")
    check(u.source == TV, "TV")
    sensor(u, "TV unavailable", 0)
    u.go("ue", 250)
    u.go("dde")
    sensor(u, "AUX again", FULL)
    u.go("e")
    u.go("uulle")
    check(u.source == RADIO and u.video == VIDEO_AUX and u.frame == home, "FM unchanged")
    sensor(u, "FM", 0)
    u.go("urre")
    sensor(u, "AUX from FM", FULL)
    u.go("e")
    u.go("uure", 500)
    check(u.target == SYSTEM_PAGE, "System asked for")
    sensor(u, "AUX leaving", 236000)
    stale = u.frame
    u.show(SYSTEM_ROOT)
    u.go("")
    check(u.frame is stale, "the hidden unit does not draw")
    sensor(u, "System in front", 0)
    u.show(AUDIO)
    u.go("")
    sensor(u, "return before a new aperture", 0)


def direct_journey(u):
    home = u.frame
    enter(u)
    check(u.selection.pair == (0x41, 0), "direct input")
    sensor(u, "direct AUX", FULL)
    u.go("e")
    sensor(u, "direct guest bars", 236000)
    u.go("uulle")
    check(u.frame == home, "FM unchanged")
    sensor(u, "direct FM", 0)


def session_journey(resources):
    """HMI Manager shows and hides AVUnit itself."""
    with opened(resources, hp.System, hp.Audio, hp.Book) as (session, log):
        audio = session.audio
        sensor(audio, "Session FM", 0)
        switch(session, log, VIDEO_TAB, DVD)
        presses(session, "UE")
        presses(session, "DDE")
        session.tick(*[250] * 4)
        check(audio.source == VIDEO_AUX, "AUX under HMI Manager")
        signal = sensor(audio, "Session AUX", FULL)
        check(dict(session.frames)[audio.EXE] is signal, "Session shows the monitor picture")
        presses(session, "E")
        session.tick(250, 250)
        sensor(audio, "Session guest bars", 236000)
        presses(session, "RE")
        session.tick(250, 250)
        sensor(audio, "Session input volume", 167707)
        presses(session, "BRE")
        session.tick(*[250] * 3)
        check(audio.sound_page, "Sound under HMI Manager")
        sensor(audio, "Session Sound", 0)
        presses(session, "B")
        session.tick(*[250] * 3)
        sensor(audio, "Session Sound closed", 236000)
        switch(session, log, SYSTEM_TAB)
        check(not audio.in_front, "System in front")
        sensor(audio, "Session System in front", 0)
        check(audio.EXE not in dict(session.frames), "no Video AUX behind System")
        switch(session, log, VIDEO_TAB)
        check(audio.source == VIDEO_AUX and audio.in_front, "AUX is back")
        sensor(audio, "Session return before a new aperture", 0)
        session.tick(*[250] * 4)
        sensor(audio, "Session return", FULL)
        switch(session, log, AUDIO_TAB, RADIO)
        sensor(audio, "Session radio", 0)


def check_video(resources):
    for interface, journey in ((True, interface_journey), (False, direct_journey)):
        started = perf_counter()
        with closing(unit(resources, interface)) as u:
            check_program(u.process)
            journey(u)
            check_program(u.process)
        print(f"video: {journey.__name__} in {perf_counter() - started:.1f} s")
    started = perf_counter()
    session_journey(resources)
    print(f"video: session_journey in {perf_counter() - started:.1f} s")


if __name__ == "__main__":
    from ce import load

    started = perf_counter()
    check_video(Resources(load(sys.argv[1]), language="en"))
    print(f"Video AUX checks passed in {perf_counter() - started:.1f} s")
