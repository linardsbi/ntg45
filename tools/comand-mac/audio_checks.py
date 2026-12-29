"""Measure the live decoder, stereo gains and equalizer without opening a stream or speakers."""

import ctypes as c
from math import log10, sqrt
from time import perf_counter
from unittest.mock import Mock

from av import DIGIT
from av_checks import open_unit
from av_hit import hit, send
from mp3_fixture import tone
from process_checks import check_program
from receiver import Receiver, load_audio


def check_audio(resources):
    unit = open_unit(resources, display=False)
    try:
        start = perf_counter()
        _measure(unit)
        check_program(unit.process)
        print(f"Passed original AVUnit controls and receiver in {perf_counter() - start:.3f}s")
    finally:
        unit.close()


def _measure(unit):
    lib = load_audio()
    render = lib.audio_render_offline
    render.argtypes = [c.c_char_p, c.c_size_t, c.POINTER(c.c_float), c.c_int]
    out = (c.c_float * 96000)()
    assert lib.audio_state() == 0 and render(b"no audio", 8, out, 48000) <= 0

    # Pass settings through the same receiver as the window. Only the
    # offline render path is live. Opening a stream and playing it are mocked.
    driver = Mock()
    driver.audio_settings.side_effect = lib.audio_settings
    driver.audio_state.return_value = 2
    receiver = Receiver(driver)

    def sync(t=0, muted=False):
        return receiver.sync(unit.station, unit.levels, muted, t)

    def click(x, y, delay=0):
        keys = hit(unit, x, y)
        assert keys, (unit.sound_page, x, y)
        send(unit, keys)
        if delay:
            unit.tick(delay)

    def levels(samples, muted=False):
        sync(muted=muted)
        driver.audio_settings.assert_called_with(*unit.levels, muted)
        n = render(samples, len(samples), out, 48000)
        # 36 packets, minus the partial first packet and decoder latency.
        assert 38200 < n < 45700, (len(samples), n)
        return tuple(
            sqrt(sum(x * x for x in out[2048 + i : n * 2 : 2]) / (n - 1024)) for i in (0, 1)
        )

    assert "Atlanta" in sync()
    driver.audio_settings.assert_called_once_with(0, 0, 0, 0, False)
    for rate in (22050, 44100, 48000):
        l, r = levels(tone(rate, 2)[37:])
        assert l > 0.01 and abs(l - r) < 0.0001, (rate, l, r)

    changes = []
    click(710, 444)  # Sound
    for x, line in ((70, 160), (214, 2)):
        audio = tone(44100, line)
        click(x, 228)
        # Each click is a burst of rotary inputs. Let AVUnit commit the
        # delayed tone write before measuring the amplifier's response.
        click(x, 340, 750)
        low = levels(audio)[0]
        click(x, 60, 750)
        high = levels(audio)[0]
        change = 20 * log10(high / low)
        assert 15 < change < 21, (x, low, high)
        changes.append(change)
        click(x, 200, 750)
        click(x, 376)

    stereo = tone(44100, 2, True)
    level = levels(stereo)[0]
    assert level > 0.01
    click(546, 255)  # Balance/fader
    for x, y, left, right in (
        (-10, 0, 1, 0),
        (10, 0, 0, 1),
        (0, -10, 0, 0),
        (0, 10, 1, 1),
        (0, -5, 0.5, 0.5),
    ):
        click(542 + 6 * x, 258 - 6 * y)
        l, r = levels(stereo)
        assert abs(l / level - left) < 0.001 and abs(r / level - right) < 0.001, (x, y, l, r)
    assert levels(stereo, True) == (0, 0)
    assert "Muted" in sync(0.1, True)
    click(542, 258)
    click(535, 445)
    click(60, 445, 750)
    assert unit.sound_page is None and unit.levels == (0, 0, 0, 0)

    unit.key(DIGIT + 1)
    assert "Monterey" in sync(0.2)
    driver.audio_stop.assert_called_once()
    unit.key(DIGIT + 3)
    sync(0.3)
    driver.audio_play.assert_called_once()  # a quick turn skips the intervening stream
    driver.audio_state.return_value = 3
    assert "Unavailable" in sync(0.7)
    sync(1)
    assert driver.audio_play.call_count == 2  # back off before retrying
    driver.audio_state.return_value = 2
    assert "Atlanta" in sync(1.8) and driver.audio_play.call_count == 3
    click(560, 445)  # Band
    send(unit, (17, 1))
    unit.tick(750)
    assert not sync(2) and not receiver.playing  # no broadcast on MW
    receiver.close()
    assert lib.audio_state() == 0
    print(
        f"Passed 22.05/44.1/48 kHz, stereo balance, front fader and mute, "
        f"treble {changes[0]:.1f} dB and bass {changes[1]:.1f} dB"
    )
