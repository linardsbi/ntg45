"""Generate synthetic AAC-LC ADTS frames directly, without a host codec."""


def _pack(bits):
    size = (len(bits) + 7) // 8
    return int(bits.ljust(size * 8, "0"), 2).to_bytes(size, "big")


def tone(rate, line, stereo=False, *, gain=182, right_line=None):
    """Repeat one long AAC frame. Each line is rate/1024 Hz, negative is silence.

    The first eight scalefactor bands have constant width at each rate below.
    A single unit coefficient at index 2*line-1 gives a sinusoid after overlap
    and addition. Its peak is 2**((gain-200)/4) relative to full scale.
    """
    index = (48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000).index(rate) + 3
    quads = 24 if rate == 8000 else 16 if rate <= 16000 else 8
    lines = [line]
    if stereo or right_line is not None:
        lines.append(line if right_line is None else right_line)
    if not 0 <= gain <= 255 or any(x == 0 or x > 2 * quads for x in lines):
        raise ValueError("Invalid AAC gain or line outside the first eight bands")

    # Sine window, eight bands, no prediction. Share ICS info for a channel
    # pair and disable mid/side coding so the two channels remain independent.
    ics = "0000" + f"{8:06b}" + "0"
    bits = "00100001" + ics + "00" if len(lines) == 2 else "0000000"
    for channel in lines:
        bits += f"{gain:08b}" + (ics if len(lines) == 1 else "")
        # Codebook 1 for the whole section, zero scale-factor deltas and
        # no pulse data, temporal noise shaping or gain control.
        bits += "0001" + f"{8:05b}" + "0" * 8 + "000"
        spectral = ["0"] * quads
        if channel > 0:
            spectral[(channel - 1) // 2] = "10011" if channel & 1 else "10100"
        bits += "".join(spectral)
    payload = _pack(bits + "111")
    # ADTS, MPEG-4 AAC LC, no CRC, one raw data block, variable bitrate.
    header = _pack(
        "1" * 12 + "0001" + "01" + f"{index:04b}0{len(lines):03b}"
        + "0000" + f"{len(payload) + 7:013b}" + "1" * 11 + "00"
    )
    return (header + payload) * 128
