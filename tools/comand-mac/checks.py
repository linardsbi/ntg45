"""Integration checks with the local ISO, independent of Cocoa window activation."""

from audio_checks import check_audio
from av_checks import check_av
from av_window_checks import check_window
from hmi_window_checks import check_hmi_window
from navigation_checks import check_navigation
from package_checks import check_package
from painter_checks import check_painter
from process_checks import check_process


def check(test, what):
    if not test:
        raise RuntimeError(f"COMAND check failed: {what}")


def check_dialogs(resources):
    check_painter(resources)
    check_process(resources)
    check_av(resources)
    check_audio(resources)
    check_window(resources)
    check_hmi_window(resources)
    check_navigation(resources)
    check_package(resources)


def capture_system(view, shot):
    """Exercise the disc's System program through Cocoa keyboard and mouse events."""
    system = view.dialogs.system
    extended = system.extended

    def screen(name, dialog, *keys):
        shot(name, *keys)
        check(system.active == dialog, f"{name} opened {system.active}, expected {dialog}")

    def wait_for_notice(visible):
        for _ in range(40):
            if system.notices.active == visible:
                return
            system.tick(100)
            view.screen()
        raise RuntimeError("System notice did not change")

    def message(index):
        return system.notice == view.resources.text("hmi", index)

    screen("settings", 1, 35, (84, 442))
    screen("display", 3, 1)
    screen("brightness", 8, 1, 17, 17, 17)
    check(system.level == 7, "rotary brightness")
    slider = 420 if view.resources.language == 4 else 705
    screen("display-night", 3, (slider, 65), 1, 17, 17, 1)
    check(system.night, "slider click and night option")
    screen("clock-night", 0, 35)
    shot("fm-night", 32, source=2001)
    check(view.night and view.dialogs.station, "FM follows the display setting")
    screen("set-time-night", 9, 35, (470, 445), 1, 16)
    screen("display-automatic", 3, 2, 35, (88, 445), 1, 17, 17, 17, 1)
    check(not system.night, "automatic display")
    if extended:
        screen("reader-speed", 15, 2, 17, 1, 17)
        screen("voice-help", 5, 1, 17, 1, 1)
    screen("rear-camera", 6, 2, 17, 1, 1)
    screen("languages", 2, 2, 17, 1)
    screen("language-scroll", 2, *([17] * 10))
    check(system.focus == 10, "scrolled language menu")
    screen("favourites", 19, 2, 17, 1, 17, 17)
    if extended:
        shot("favourite-to-save", *([17] * 5), 1)
        check(system.assignment == 12, "assign Energy Flow before export")
        screen("bluetooth-wait", 1, 35, (88, 445), *([17] * 6), 1)
        check(system.notices.active, "Bluetooth is waiting for its peers")
        wait_for_notice(False)
        shot("bluetooth-toggle")
        check(not system.bluetooth, "Bluetooth handler")
        shot("bluetooth-disabled", 32, source=2001)  # AVUnit takes no Bluetooth switch
        screen("data-transfer", 21, 35, (88, 445), *([17] * 7), 1, 17, 1)
        screen("data-categories", 22, 1, 17, 1, *([17] * 5), 1)
        shot("data-export", *([16] * 6), 1)
        wait_for_notice(True)
        shot("data-exported")
        check(message(1032), "export result")
        shot("data-return", 1)
        shot("favourite-changed", 35, (88, 445), *([17] * 5), 1, 1)
        check(system.assignment == 1, "change the favourite before import")
        screen("data-import", 22, 35, (88, 445), *([17] * 7), 1, 1, 1, *([17] * 6), 1)
        shot("data-importing", *([16] * 6), 1)
        wait_for_notice(True)
        shot("data-imported")
        check(message(1029), "import result")
        wait_for_notice(False)
        previous, system = system, view.dialogs.system
        check(not previous.process.ptr and system.assignment == 12, "restart with saved favourite")
        check(not system.bluetooth, "restored Bluetooth setting")
        screen("favourite-restored", 19, (88, 445), *([17] * 5), 1, *([17] * 7))
        screen("favourite-from-import", 25, 35, 33, 5)
    screen("time", 4, 35, (470, 445))
    screen("set-time", 9, 1, 16)
    screen("time-format", 11, 1, 17, 1)
    screen("time-zone", 12, 2, 17, 1)
    screen("time-zone-scroll", 12, *([17] * 8))
    check(system.focus == 8, "scrolled country list")
    shot("display-off", 35, (730, 445))
    check(system.sleeping, "display sleeping")
    shot("display-awake", 1)
    check(not system.sleeping and not view.dialogs.panel, "input wakes without activation")
    shot("clock-full", (398, 268))
    check(system.fullscreen, "full screen by click")
    screen("consumption", 24, (36, 445))
    check(system.fullscreen, "full chart")
    if extended:
        screen("energy-flow", 25, 18)
        shot("energy-controls", 2)
    else:
        shot("consumption-controls", 2)
    check(not system.fullscreen, "restore command bars")
    screen("clock-return", 0, (36, 268) if extended else (764, 268))
    shot("reset-question", (88, 445), *([17] * (8 if extended else 4)), 1)
    check(message(1000) and system.panel.cursor == 1, "reset dialog")
    shot("reset-confirm", 18, 1)
    check(message(1001), "confirm reset")
    x, y, w, h, *_ = view.panel_targets[-1]
    shot("reset-cancel", (x + w // 2, y + h // 2))
    check(not system.notice and not system.restart, "keep system preferences")
    # Assign consumption, switch to Telephone, then press F.
    fav = 5 if extended else 3
    shot("favourite-assigned", 35, (88, 443), *([17] * fav), 1, *([17] * (8 if extended else 7)), 1)
    check(system.assignment == 13, "assign Consumption")
    screen("favourite-recalled", 24, 33, 5)
    check(view.menu.active == 5000 and system.fullscreen, "Favourite from Telephone")
    shot("system-exit", 2, (460, 92))
    check(
        view.menu.active == view.dialogs.av.base == 4000,
        "change tab from the System application line",
    )
    shot("video-after-system", 32)
