"""Generate a small, unprotected ASF stream with independent WMA v2 test tones."""

from struct import Struct, pack
from uuid import UUID

import mp3_fixture


RATE = 44100
BITRATE = 128000
BLOCK = 2048
GAIN = 120


def _frame():
    # One long block, no mid/side, both channels coded, flat exponents in
    # all 25 bands. Each channel has one positive unit coefficient then EOB.
    bits = "011" + f"{GAIN - 1:07b}" + "0" * (2 * 25)
    for run in ("10111", "110001"):  # 5 and 9 zeros, giving lines 3 and 5
        bits += run + "1" + "011110"
    size = BITRATE * BLOCK // (8 * RATE)
    return int(bits.ljust(8 * size, "0"), 2).to_bytes(size, "big")


def _object(guid, payload):
    return UUID(guid).bytes_le + pack("<Q", len(payload) + 24) + payload


def tone():
    """Package 48 WMA frames in fixed-size, multi-payload ASF packets."""
    frame = _frame()
    size = len(frame)
    packet_size, packets, per_packet, preroll = 3200, 12, 4, 3100
    file_id = bytes(16)

    # WAVEFORMATEX and WMA v2 options. Enable Huffman exponents only.
    fmt = pack("<HHIIHHHIHI", 0x161, 2, RATE, BITRATE // 8, size, 16, 10, 0, 1, 0)
    spread = pack("<BHHHB", 1, size, size, 1, 0)
    stream = _object(
        "b7dc0791-a9b7-11cf-8ee6-00c00c205365",
        UUID("f8699e40-5b4d-11cf-a8fd-00805f5c442b").bytes_le  # Audio media
        + UUID("bfc3cd50-618f-11cf-8bb2-00aa00b4e220").bytes_le  # Audio spread
        + pack("<QIIHI", 0, len(fmt), len(spread), 1, 0) + fmt + spread,
    )

    def timestamp(index):
        return index * BLOCK * 1000 // RATE

    data = bytearray(file_id + pack("<QBB", packets, 1, 1))
    packet = Struct("<B2xBBBIHB")
    payload = Struct("<BBIBIIH")
    padding = packet_size - packet.size - per_packet * (payload.size + size)
    for first in range(0, packets * per_packet, per_packet):
        start = timestamp(first)
        duration = timestamp(first + per_packet - 1) - start
        data += packet.pack(0x82, 9, 0x5D, padding, start, duration, 0x80 | per_packet)
        for index in range(first, first + per_packet):
            stamp = preroll + timestamp(index)
            data += payload.pack(1, index + 1, 0, 8, size, stamp, size) + frame
        data += bytes(padding)
    body = _object("75b22636-668e-11cf-a6d9-00aa0062ce6c", data)

    # File and stream properties are the only children of the ASF header.
    length = 30 + 104 + len(stream) + len(body)
    duration = packets * per_packet * BLOCK * 10_000_000 // RATE
    props = _object(
        "8cabdca1-a947-11cf-8ee4-00c00c205365",
        file_id + pack("<6Q4I", length, 0, packets, duration + preroll * 10000, duration,
                       preroll, 2, packet_size, packet_size, BITRATE),
    )
    return _object("75b22630-668e-11cf-a6d9-00aa0062ce6c", pack("<IBB", 2, 1, 2) + props + stream) + body


def check_pcm(pcm):
    """Check both frequencies and the WMA inverse-transform normalization."""
    peak = 10 ** (GAIN / 20) / (BLOCK / 2) / 32768
    mp3_fixture.check_tones(pcm, (3 * RATE / BLOCK, 5 * RATE / BLOCK), peak)
