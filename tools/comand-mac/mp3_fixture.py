"""Synthetic MP3 test signals shared by the VM and offline audio tests."""


def _spectral_line(line):
    if line < 0:
        return ""
    q, remainder = divmod(line, 4)
    return "1111" * q + f"{15 - (8 >> remainder):04b}0"


def tone(rate, line, stereo=False, *, gain=210, right_line=None):
    """Select one spectral line per channel. A negative line is silence.

    Stereo duplicates the left channel unless right_line selects a second
    line. Gain is the Layer III global_gain field (four steps double amplitude).
    """
    header, size = {
        8000: (0xFFE348C0, 288),
        11025: (0xFFE340C0, 208),
        12000: (0xFFE344C0, 192),
        16000: (0xFFF348C0, 144),
        22050: (0xFFF340C0, 104),
        24000: (0xFFF344C0, 96),
        32000: (0xFFFB58C0, 288),
        44100: (0xFFFB90C0, 417),
        48000: (0xFFFB54C0, 192),
    }[rate]
    data = [_spectral_line(line)]
    if stereo or right_line is not None:
        header &= ~0xC0
        data.append(data[0] if right_line is None else _spectral_line(right_line))

    # Zero reservoir, private bits and scale factors. MPEG-1 has two
    # granules in channel order. MPEG-2 and 2.5 have one and longer side info per channel.
    if rate < 32000:
        prefix, zeros = 8 + len(data), 33
    else:
        prefix, zeros = 16 + 2 * len(data), 29
        data *= 2
    info = "".join(f"{len(d):012b}{0:09b}{gain:08b}" + "0" * zeros + "1" for d in data)
    bits = f"{header:032b}" + "0" * prefix + info + "".join(data)
    if not 0 <= gain <= 255 or len(bits) > size * 8:
        raise ValueError("Invalid gain or spectral lines too long for this MP3 frame")
    frame = int(bits.ljust(size * 8, "0"), 2).to_bytes(size, "big")
    return frame * 36


def check_pcm(pcm, rate, left, right, gain, *, frame_size=1152, unity_gain=210):
    """Check Q31 stereo at the DSP's output clock, independently of any Mac decoder."""
    frequencies = (left * rate / frame_size, right * rate / frame_size)
    # The firmware's rate-conversion biquads have -0.5 dB passband gain.
    # At the native output rate the decoder bypasses that filter.
    trim = 1 if rate == 44100 else 10 ** (-0.5 / 20)
    check_tones(pcm, frequencies, trim * 2 ** ((gain - unity_gain) / 4))


def check_tones(pcm, frequencies, target, *, window_size=4608):
    from math import cos, pi, sin

    values = memoryview(pcm).cast("i")
    if len(values) < 2 * window_size or len(values) % 2:
        raise ValueError(f"Short stereo capture ({len(pcm)} bytes)")
    for channel, frequency in enumerate(frequencies):
        samples = values[channel::2]
        if frequency < 0:
            if any(samples):
                raise ValueError(f"Expected a silent channel {channel}, got peak {max(map(abs, samples))}")
            continue

        # Fit cosine and sine together. They are not orthogonal over a
        # fractional number of cycles, especially at the lowest test rates.
        window = samples[-window_size:]
        step = 2 * pi * frequency / 44100
        xx = xy = yy = vx = vy = energy = 0
        for i, value in enumerate(window):
            x, y = cos(i * step), sin(i * step)
            xx += x * x
            xy += x * y
            yy += y * y
            vx += value * x
            vy += value * y
            energy += value * value
        det = xx * yy - xy * xy
        a = (vx * yy - vy * xy) / det
        b = (vy * xx - vx * xy) / det
        purity = (a * vx + b * vy) / energy if energy else 0
        amplitude = (a * a + b * b) ** 0.5 / (1 << 31)
        if purity < 0.995 or abs(amplitude - target) > 0.01 * target:
            raise ValueError(
                f"Channel {channel} at {frequency:g} Hz has amplitude {amplitude:.5f} "
                f"(expected {target:g}), energy fraction {purity:.3f}"
            )
