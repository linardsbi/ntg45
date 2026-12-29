/* SPDX-License-Identifier: GPL-2.0-or-later */
/* CE playback commands and HPI replies shared with the signal checks. */
typedef struct {
    const uint8_t *input;
    uint32_t length, port;
    unsigned decoder, first, requests, bytes;
    bool ended;
} Da810Track;

static bool track_start(Da810 *d, Da810Track *t, unsigned decoder)
{
    static uint8_t data[3][256 * 1024];
    uint8_t *input = data[output_lane];
    *t = (Da810Track){ .port = DEC1 + output_lane * 64, .decoder = decoder,
                      .length = encoded_bytes, .input = encoded_bytes ? encoded : input };
    if (!encoded_bytes &&
        (fread(&t->length, sizeof t->length, 1, stdin) != 1 || t->length > sizeof data[0] ||
         fread(input, t->length, 1, stdin) != 1)) {
        return false;
    }
    if (!command(d, t->port, 0x13, 0x8013)) {
        return false;
    }
    t->first = (transmitted + 5) / 6;
    da810_master_write(d, t->port + 4, decoder);
    return command(d, t->port, 2, 0x8002);
}

static bool track_hint(Da810 *d, Da810Track *t)
{
    hint = false;
    da810_hpic(d, 5);
    uint32_t data = t->port + 32, cmd = da810_master_read(d, data);
    if (cmd == 0x31 && t->requests && t->bytes == t->length) {
        da810_master_write(d, data, cmd | 0x8000);
        t->ended = true;
        return true;
    }
    uint32_t address = (cmd & 0xffff0000) | (da810_master_read(d, data + 4) & 65535);
    unsigned size = da810_master_read(d, data + 8) & 65535;
    if ((cmd & 65535) != 0x11 || address != 0xc03e7000 + (3 * output_lane + t->requests % 3) * 0x10080 ||
        !request_size(t->decoder, t->requests, size) || (t->requests && t->bytes == t->length)) {
        fprintf(stderr, "Unexpected buffer %u, %08x at %08x, size %u, %u bytes left\n",
                t->requests, cmd, address, size, t->length - t->bytes);
        return false;
    }
    if (size > t->length - t->bytes) {
        size = t->length - t->bytes;
    }
    host_word(d, 8, address);
    for (unsigned i = 0; i < size; i += 4) {
        uint32_t word = 0;
        memcpy(&word, t->input + t->bytes + i, size - i < 4 ? size - i : 4);
        host_word(d, 4, word);
    }
    t->requests++;
    t->bytes += size;
    da810_master_write(d, data, cmd | 0x8000);
    da810_master_write(d, t->port, 0x12);
    da810_master_write(d, t->port + 4, size);
    /* DSP3 DspIstExePlayDataReq puts EOF in parameter 14, not 3. */
    da810_master_write(d, t->port + 28, t->bytes == t->length ? 2 : 0);
    return da810_hpic(d, 3);
}

static bool decoder_request(Da810 *d, Da810Track *tracks)
{
    for (output_lane = 0; output_lane < 3; output_lane++) {
        if ((da810_master_read(d, tracks[output_lane].port + 32) & 65535) == 0x11) {
            return track_hint(d, &tracks[output_lane]);
        }
    }
    return false;
}

static bool track_run(Da810 *d, Da810Track *t, uint64_t limit)
{
    static Da810Idle idle;
    memset(&idle, 0, sizeof idle);
    while (d->cycles < limit) {
        if (hint) {
            if (!t || !track_hint(d, t)) {
                return false;
            }
            if (t->ended) {
                break;
            }
        }
        if (!da810_idle(d, &idle, limit) && !da810_step(d)) {
            return false;
        }
    }
    return transmitted / 6 <= TRACK_PAIRS;
}

static bool track_output(unsigned pairs)
{
    unsigned end = transmitted / 6;
    return end <= TRACK_PAIRS && end >= pairs && fwrite(&pairs, sizeof pairs, 1, stdout) == 1 &&
           fwrite(samples[output_lane] + end - pairs, sizeof samples[0][0], pairs, stdout) == pairs;
}

static bool track_quiet(Da810 *d, unsigned cycles)
{
    unsigned from = transmitted / 6;
    if (!track_run(d, NULL, d->cycles + cycles) || hint || transmitted / 6 < from + 4608) {
        return false;
    }
    for (unsigned i = transmitted / 6 - 4608; i < transmitted / 6; i++) {
        for (unsigned lane = 0; lane < 3; lane++) {
            if (samples[lane][i][0] || samples[lane][i][1]) {
                fprintf(stderr, "Audio still active at pair %u on AXR%u\n", i, lane + 7);
                return false;
            }
        }
    }
    return true;
}

static bool track_end(Da810 *d, Da810Track *t)
{
    return track_run(d, t, d->cycles + 160000000) && t->ended &&
           command(d, DEC1, 0x36, 0x8036) && da810_master_read(d, DEC1 + 4) == t->length;
}

static bool da810_transport_checks(Da810 *d)
{
    Da810Track t;
    /* A truncated frame is consumed silently. Immediately follow a normal
     * end notification with a new Play, while old output is still draining. */
    if (!track_start(d, &t, MP3) || !track_end(d, &t) || !track_quiet(d, 34000000) ||
        !track_start(d, &t, MP3) || !track_end(d, &t) || !track_output(4608) ||
        !track_start(d, &t, MP3) || !track_run(d, &t, d->cycles + 96000000) ||
        t.ended || !track_output(4608)) {
        return false;
    }
    /* Pause retains unread input. Resume without preparing a new track. */
    if (!command(d, DEC1, 0x10003, 0x8003) || !track_quiet(d, 78000000) ||
        !command(d, DEC1, 0x36, 0x8036) || !da810_master_read(d, DEC1 + 4) ||
        da810_master_read(d, DEC1 + 4) >= t.length) {
        return false;
    }
    da810_master_write(d, DEC1 + 4, MP3);
    return command(d, DEC1, 0x10002, 0x8002) && track_end(d, &t) &&
           track_output(4608) && track_quiet(d, 75000000);
}
