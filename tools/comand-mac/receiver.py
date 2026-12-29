"""Play radio, DSP output and navigation speech through the Mac amplifier."""

import ctypes as c

from machine import NATIVE


def load_audio():
    lib = c.CDLL(str(NATIVE.with_name("audio.dylib")))
    lib.audio_play.argtypes = [c.c_char_p]
    lib.audio_pcm.argtypes = [c.c_char_p, c.c_size_t, c.c_int, c.c_int]
    lib.audio_pcm.restype = None
    lib.audio_voice.argtypes = [c.c_char_p, c.c_size_t, c.c_float]
    lib.audio_voice.restype = None
    lib.audio_settings.argtypes = [c.c_int] * 5
    lib.audio_state.argtypes = []
    lib.audio_stop.argtypes = []
    lib.audio_drain.argtypes = []
    lib.audio_play.restype = lib.audio_settings.restype = None
    lib.audio_stop.restype = lib.audio_drain.restype = None
    return lib


class Receiver:
    def __init__(self, driver):
        self.driver = driver
        self.station = None
        self.levels = None
        self.playing = False
        self.attempts = 0
        self.due = None

    def stop(self):
        if self.playing:
            self.driver.audio_stop()
            self.playing = False

    def close(self):
        self.stop()
        self.voice(b"")
        self.driver.audio_drain()

    def voice(self, samples, program_gain=1.0):
        self.driver.audio_voice(samples, len(samples), program_gain)

    def pcm(self, samples, *, ssi=False):
        # CE keeps filling DMA banks with silence while the device is idle.
        if ssi and not any(samples):
            return
        self.driver.audio_pcm(samples, len(samples), not self.playing, ssi)
        self.playing = True

    def _settings(self, levels, muted):
        # Speech can play even with no radio station selected.
        if self.levels != (*levels, muted):
            self.levels = (*levels, muted)
            self.driver.audio_settings(*self.levels)

    def sync_usb(self, levels, muted):
        if self.station:
            self.stop()
            self.station = None
        self._settings(levels, muted)
        state = self.driver.audio_state() if self.playing else 0
        if state == 3:
            return "USB  ·  Unavailable"
        if muted:
            return "USB  ·  Muted"
        return "USB  ·  DSP" if state == 2 else "USB"

    def sync(self, station, levels, muted, now):
        # Stop the old station at once. Settle the dial before opening another
        # connection, so a fast spin past five stations only opens one stream.
        if self.station != station:
            self.stop()
            self.station = station
            self.attempts = 0
            self.due = now if self.due is None else now + 0.3
        self._settings(levels, muted)
        if not station:
            return ""
        city, feed = station
        if not self.playing and now >= self.due:
            self.driver.audio_play(f"https://wxradio.org/{feed}".encode("ascii"))
            self.playing = True
        state = self.driver.audio_state() if self.playing else 0
        if state == 3:
            self.stop()
            self.due = now + 2**self.attempts if self.attempts < 5 else float("inf")
            self.attempts += 1
        elif state == 2:
            self.attempts = 0
        title = f"FM  ·  {city}"
        if not self.playing and self.attempts:
            return title + "  ·  Unavailable"
        if muted:
            return title + "  ·  Muted"
        return title if state == 2 else title + "  ·  Connecting…"
