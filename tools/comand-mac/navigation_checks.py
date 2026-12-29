"""Navigation journeys through Navi_DLL's dialogs and the original Navi.exe Compass."""

import os
import sys
from contextlib import redirect_stdout
from datetime import datetime
from io import BytesIO, StringIO
from subprocess import check_output
from types import SimpleNamespace
from unittest.mock import patch

import navigation
from ce import Image, read_iso
from location import HELPER, Location, Position
from machine import GuestError
from navigation import Navigation
from process_checks import check_program
from resources import Resources

NOW = datetime(2013, 6, 26, 8, 53)
NO_FIX = 0xFFFF


def shown(ui, night=False):
    """What the window draws for the Compass."""
    frame = ui.navi_frame(night, NOW)
    assert frame and not ui.navi_error, ui.navi_error
    return frame


def dial(frame):
    """The guest's 3D surface. The instruments beside it move as the receiver reports."""
    return b"".join(frame[4 * (800 * y + 168) : 4 * (800 * y + 600)] for y in range(90, 330))


def orange(frame, x, y):
    offset = 4 * (800 * y + x)
    return frame[offset] > 220 and frame[offset + 2] < 100


def check_navigation(resources):
    check_location(resources)
    ui = Navigation(resources)
    try:
        assert [x.enabled for x in ui.footer()] == [True, False, True, True]
        ui.dispatch(0)
        assert ui.command == 0x0800000F and ui.panel.style == "guide"
        assert [x.enabled for x in ui.footer()] == [True, False, False, False, False]
        ui.pick(0)
        assert ui.command == 1 and not ui.panel
        ui.dispatch(1)
        assert not ui.panel
        ui.dispatch(2)
        assert ui.panel.rows[5].label == resources.text("navi", 327)
        assert ui.panel.cursor == 5
        ui.move(-1)
        ui.pick(ui.panel.cursor)
        assert ui.notice == 0x865 and ui.panel.title == resources.text("hmi", 665)
        assert ui.panel.rows[0].label == resources.text("hmi", 47)
        ui.back()
        assert ui.panel.cursor == 1
        ui.move(1)
        ui.pick(ui.panel.cursor)
        assert ui.fullscreen and ui.footer()[0].label == resources.text("navi", 90)
        assert not ui.navi  # nothing boots until the window draws it
        check_compass(ui)
        ui.body(2)
        assert not ui.fullscreen and not ui.panel
        check_compass_hidden(ui)

        ui.dispatch(3)
        assert ui.panel.cursor == 4 and ui.panel.rows[4].label == resources.text("navi", 201)
        ui.pick(ui.panel.cursor)
        assert ui.notice == 0x865 and ui.panel.title == resources.text("hmi", 665)
        ui.pick(0)
        assert not ui.notice and ui.panel.cursor == 4
        ui.move(1)
        assert ui.panel.cursor == 9
        ui.pick(ui.panel.cursor)
        assert [row.label for row in ui.panel.rows] == [
            "40°",
            "42'",
            '11"',
            "N",
            "074°",
            "00'",
            '10"',
            "W",
        ]
        ui.focus(5)
        ui.rotate(1)
        assert [row.label for row in ui.panel.rows[4:]] == ["074°", "01'", '10"', "W"]
        ui.focus(7)
        ui.rotate(-1)
        assert ui.panel.rows[7].label == "E"
        ui.pick(ui.panel.cursor)
        assert ui.notice == 0x801 and ui.panel.title == resources.text("hmi", 569)
        ui.pick(0)
        ui.pick(ui.panel.cursor)
        assert ui.notice == 0x801
        ui.back()
        assert ui.editing and not ui.u16(ui.telop + 0xDF1C)
        ui.back()
        assert ui.panel.cursor == 9
        ui.home()

        ui.body(1)
        assert ui.stack[-1] == ui.u32(ui.main + 0x3348) == ui.u32(ui.main + 0x3258)
        ui.pick(3)
        assert ui.notice == 0x865
        ui.pick(0)
        assert ui.panel.cursor == 3 and not ui.notice
        ui.pick(1)
        ui.pick(1)
        ui.pick(4)
        ui.home()
        ui.body(1)
        ui.pick(1)
        assert ui.panel.rows[1].marked and ui.panel.rows[4].marked
        ui.back()
        ui.pick(2)
        # Check that close and reopen retains the choices in guest storage.
        for option, value in ((0, 1), (1, 2), (2, 2), (6, 1)):
            ui.pick(option)
            ui.pick(value)
            ui.pick(option)
            assert ui.panel.rows[value].marked
            ui.back()
        ui.pick(3)
        ui.back()
        ui.pick(2)
        assert ui.panel.rows[3].marked
        ui.home()
        print(f"Passed navigation preferences and GPS entry, {ui.steps:,} guest instructions")
        unit = ui.navi
    finally:
        ui.close()
    assert not unit.process.ptr and not ui.navi, "closing the window closes Navi"


def check_compass(ui):
    """The guest's own dial follows the window's course and the night switch."""
    day = dial(shown(ui))
    assert ui.navi.heading == ui.heading == 900
    check_program(ui.navi.process)
    # With east at the top the orange north tip must lie to the left.
    for point, where in zip("ESWN", ((330, 182), (399, 208), (470, 182), (399, 165))):
        assert ui.translate(ui.strings[92]) == point
        for night in (True, False):
            frame = shown(ui, night)
            assert orange(frame, *where) and ui.navi.heading == ui.heading
        for _ in range(6):
            ui.body(19)
        shown(ui)
    assert ui.heading == 900 and dial(shown(ui)) == day
    live = len(ui.navi.process.live)
    for _ in range(3):  # repeated switches, turns and ticks leave nothing behind
        shown(ui, True)
        shown(ui)
        ui.body(18)
        shown(ui)
        ui.body(19)
        shown(ui)
        ui.navi.tick(500, NOW)
    assert len(ui.navi.process.live) == live, "the guest heap grows"
    with patch.object(navigation, "monotonic", side_effect=[10.0, 10.3, 70.0]):
        ui.advance(NOW)  # starts the clock
        steps = ui.navi.process.now
        ui.advance(NOW)
        assert ui.navi.process.now - steps == 300
        ui.advance(NOW)  # after a long sleep the missed time is not replayed
        assert ui.navi.process.now - steps == 800
    # The disc's instrument is in front: Navi's time stands.
    ui.instrument = True
    assert not ui.advance(NOW)
    ui.instrument = False


def check_compass_hidden(ui):
    """Back stops guest time. Re-entry keeps the program, and a failed one boots again."""
    unit = ui.navi
    before = unit.process.steps, unit.process.now
    assert not unit.visible and not ui.advance(NOW)
    assert (unit.process.steps, unit.process.now) == before, "hidden: the guest stands"

    def reopen():
        ui.dispatch(2)
        ui.pick(5)
        assert ui.fullscreen

    reopen()
    night = dial(shown(ui, True))
    assert ui.navi is unit and unit.visible and night != dial(shown(ui))
    fault = patch.object(unit, "tick", side_effect=GuestError("check"))
    with fault, redirect_stdout(StringIO()):  # the fault report under test
        assert ui.advance(NOW)
    assert ui.navi_error == "check" and not ui.navi and not unit.process.ptr
    assert not ui.navi_frame(False, NOW) and not ui.navi  # no retry loop
    ui.body(2)
    assert not ui.fullscreen
    reopen()
    shown(ui)  # a new program after the failed one
    ui.body(2)
    print("Passed the guest Compass day and night, hidden, re-entered, failed and reopened")


def check_receiver(ui, satellites):
    """The guest's dial and dimming follow the course and fix the window holds."""
    shown(ui)
    ui.navi.tick(1500, NOW)
    shown(ui)
    assert ui.navi.heading == ui.heading, (ui.navi.heading, ui.heading)
    assert ui.navi.panel[2] == satellites, ui.navi.panel


def check_location(resources):
    # Inject only the host pipe. Decode complete and partial records, update
    # the real guest and verify the resulting labels rather than host math alone.
    ui = Navigation(resources, host_location=True)
    gps = Location()
    sample = check_output([HELPER, "--test"], input=b"", timeout=3)
    reader, writer = os.pipe()
    helper = SimpleNamespace(stdin=BytesIO(), stdout=os.fdopen(reader, "rb", 0), poll=lambda: 0)
    try:
        ui.dispatch(2)
        ui.pick(5)
        with patch("location.Popen", return_value=helper) as start:
            assert not gps.sync(None, 100) and not start.called
            assert not gps.sync(ui, 100) and ui.heading == 0 and ui.direction == "Manual"
            ui.body(18)
            assert ui.heading == 3450
            os.write(writer, b"waiting\nfix 55 2 0 1 4 1 5 1\n" + sample[:19])
            assert not gps.sync(ui, 100)
            os.write(writer, sample[19:])
            assert gps.sync(ui, 100)
            assert ui.position == Position(544500000, -120600000, None, None, 0, None, 100)
            assert [ui.translate(ui.strings[i]) for i in (99, 100, 102, 103, 104, 106, 107)] == [
                "33",
                "30",
                "S",
                "151",
                "15",
                "E",
                "",
            ]
            os.write(writer, b"fix 101 -33.5 151.25001 4 32 1 -1 -1\n")
            assert gps.sync(ui, 101) and ui.heading == 3450  # inside the error radius
            os.write(writer, b"heading 101 -1 4.2 2\n")
            assert gps.sync(ui, 101) and ui.heading == 42 and ui.direction == "Magnetic heading"
            os.write(writer, b"heading 101.5 357.1 4.2 1\n")
            assert gps.sync(ui, 101.5) and ui.heading == 3571 and ui.direction == "True heading"
            assert gps.status == ui.direction
            check_receiver(ui, 1)
            os.write(writer, b"heading 101.6 357 4.3 -1\n")
            assert gps.sync(ui, 101.6) and ui.direction == "Manual"
            os.write(writer, b"fix 102 -33.5 151.2502 4 1050 1 -1 -1\n")
            assert gps.sync(ui, 102) and ui.heading == 900
            assert ui.translate(ui.strings[92]) == "E" and "1000" in ui.strings[96]
            ui.body(18)
            assert ui.heading == 900
            os.write(writer, b"fix 103 1 -3 4 -12 3 359.98 7\nfix 102 2 0 1 4 1 5 1\n")
            expected = Position(-10800000, 3600000, 0, -12, 7, 0, 103)
            assert gps.sync(ui, 103) and ui.position == expected
            os.write(writer, b"fix 104 1 -3 4 -12 3 123 0\nfix 105 nan 4 1 1 1 1 1\n")
            assert gps.sync(ui, 105) and ui.direction == "Last course"
            ui.body(19)
            assert not gps.sync(ui, 106) and ui.heading == 150 and ui.direction == "Manual"
            check_receiver(ui, 1)
            assert gps.sync(ui, 135) and ui.position is None
            check_receiver(ui, NO_FIX)
            os.write(writer, b"fix 136 0 179.9999 2 0 1 -1 -1\nfix 137 0 -179.9999 2 0 1 -1 -1\n")
            assert gps.sync(ui, 137) and ui.heading == 900
            check_receiver(ui, 1)
            # Moving fixes start a drive by themselves, once the guest has its first altitude.
            os.write(writer, b"fix 137.5 0 -179.999 2 7 1 90 10\n")
            assert gps.sync(ui, 137.5) and ui.position.speed == 10 and ui.position.course == 900
            shown(ui)
            ui.navi.tick(12_000, NOW)  # after losses the altitude takes longer than at boot
            os.write(writer, b"fix 138 0 -179.99895 2 7 1 90 10\n")
            assert gps.sync(ui, 138) and not ui.navi.drive.active
            shown(ui)
            assert ui.navi.drive.active and ui.navi.heading == 900
            ui.navi.tick(200, NOW)
            # The pipe can deliver a loss and two new fixes together. The display sees
            # only the last position, but the drive must not interpolate across the loss.
            os.write(
                writer,
                b"unavailable\nfix 138.5 0 -179.99890 2 7 1 -1 -1\n"
                b"fix 139.5 0 -179.99880 2 7 1 -1 -1\n",
            )
            assert gps.sync(ui, 139.5) and ui.position.estimated
            shown(ui)
            assert not ui.navi.drive.active, "motion continued across signal loss"
            os.write(writer, b"fix 140.5 0 -179.99870 2 7 1 -1 -1\n")
            assert gps.sync(ui, 140.5)
            shown(ui)
            assert ui.navi.drive.active, "motion after a new pair"
            os.write(writer, b"denied\nheading 138 227 221 1\nfix 138 0 0 1 4 1 5 1\n")
            assert gps.sync(ui, 141) and ui.position is None
            assert gps.status == "Location denied" and not gps.process and start.call_count == 1
            check_receiver(ui, NO_FIX)
            assert not ui.navi.drive.active
            ui.body(19)
            assert ui.heading == 1050 and ui.direction == "Manual"
            ui.body(2)
            gps.sync(None, 142)
            assert helper.stdin.closed and helper.stdout.closed and not gps.status
    finally:
        gps.close()
        os.close(writer)
        helper.stdout.close()
        ui.close()
    print("Passed host position, direction of travel, altitude, drift, timeout and permission loss")


def capture_navigation(view, shot):
    shot("guide", 31, (77, 444))
    shot("position", (77, 444), (439, 444))
    ui = view.dialogs.foreground
    shot("personal-poi-unavailable", 16, 1)
    assert ui.notice == 0x865
    shot("compass", 2, 17, 1)
    assert ui.fullscreen

    def navi_shown(heading):
        assert view.drawn["navi.exe"] is ui.navi.frame and not ui.navi_error
        assert ui.navi.heading == ui.heading == heading

    def elapse(ms=1500):
        view.screen()  # gives the guest the window's position, as the run loop does
        ui.navi.tick(ms, view.dialogs.now())
        view.screen()

    if ui.dial.graphical:
        assert view.drawn["compass.exe"] is ui.dial.frame and not ui.navi
        shot("instrument-turn", (660, 240))
        assert ui.dial.heading == ui.heading == 900 + ui.dial.step
        shot("instrument-return", (160, 240), 10)
        assert not ui.instrument
    navi_shown(900)
    elapse(6000)  # the guest shows a first altitude about 5 s after its fix
    shot("compass-settled")
    assert ui.navi.panel[1:3] == (ui.position.altitude, 1)
    shot("compass-north", *([18] * (900 // ui.dial.step)))
    navi_shown(0)
    shot("destination", (102, 441), (710, 446))
    shot("destination-personal-pois", 1)
    assert ui.notice == 0x865
    shot("coordinates", 2, 17, 1)
    shot("coordinates-entry", 35, 32, (432, 327), 30, 31, 33, 7)
    assert ui.panel.rows[0].label == "52°" and ui.panel.rows[4].label == "013°"
    assert ui.panel.rows[5].label == "01'"
    shot("coordinates-result", 1)
    assert ui.notice
    shot("navigation-settings", 2, 2, 2, (59, 85))
    shot("route-settings", 1, 17, 1, 17, 17, 17, 1)
    assert ui.panel.rows[1].marked and ui.panel.rows[4].marked
    shot("map-settings", 2, 17, 1)
    shot("map-orientation", 1, 17, 1, 1)
    assert ui.panel.rows[1].marked
    shot("map-compass", 2, *([17] * 6), 1, 17, 1, 1)
    assert ui.panel.rows[1].marked
    shot("navigation-return", 2, 2, 2)
    assert not ui.panel

    # Exercise the actual window before Core Location supplies anything.
    # No location helper runs during capture. Only the device fixture changes.
    ui.host_location = True
    shot("compass-waiting", (438, 444), 1)
    assert ui.fullscreen and ui.position is None and ui.direction == "Manual"
    elapse()
    navi_shown(0)
    assert ui.navi.panel[2] == NO_FIX
    shot("compass-manual", (522, 231), 19, 7)
    navi_shown(ui.dial.step * 3)
    ui.update_position(Position(-444240, 185407200, 3124, 25), 3124, "Demo course")
    elapse()
    shot("compass-moving", 18)
    navi_shown(3124)
    assert ui.navi.panel[2] == 1
    if ui.dial.graphical:
        shot("instrument-course", 10)
        assert ui.dial.heading == 3124 and view.drawn["compass.exe"] is ui.dial.frame
        ui.update_position(Position(-444240, 185407200, 1870, 25), 1870, "Demo course")
        shot("instrument-moving", 19)
        assert ui.dial.heading == ui.heading == 1870
        shot("instrument-navi", 10)
        navi_shown(1870)
    ui.update_position(None, None, "Waiting for location")
    elapse()
    shot("compass-lost")
    assert ui.navi.panel[2] == NO_FIX
    shot("compass-return", 2)
    assert not ui.fullscreen

    # The System monitor's night option, then the same Compass again.
    system = view.dialogs.system
    shot("night-display", 35, (84, 442), 1)
    shot("night-option", 17, 17, 1)
    assert system.night
    shot("compass-night", 31, (438, 444), 1)
    assert ui.fullscreen and view.night
    navi_shown(ui.heading)
    elapse()
    shot("compass-night-turn", 19)
    navi_shown(ui.heading)
    shot("compass-night-return", 2)
    assert not ui.fullscreen


if __name__ == "__main__":
    loaded = Resources(Image(read_iso(sys.argv[1]), sys.argv[1]))
    loaded.load_navigation()
    check_navigation(loaded)
