/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Play three independent streams while DSP2 records a fourth. */
static bool da810_multi_checks(Da810 *d)
{
    static const unsigned codec[] = { MP3, AAC, WMA };
    Da810Track t[3];
    for (output_lane = 0; output_lane < 3; output_lane++) {
        if (!track_start(d, &t[output_lane], codec[output_lane])) {
            return false;
        }
    }

    /* HINT is shared. Check the three mailboxes for the requesting lane. */
    static Da810Idle idle;
    memset(&idle, 0, sizeof idle);
    uint64_t limit = d->cycles + 56000000;
    while (d->cycles < limit) {
        if (hint && !decoder_request(d, t)) {
            return false;
        }
        if (!da810_idle(d, &idle, limit) && !da810_step(d)) {
            return false;
        }
    }

    /* Keep the streams playing through a four-block recording.
     * Check the same output interval on all three pairs of channels. */
    unsigned first = transmitted / 6;
    if (!da810_record_checks(d, t) || transmitted / 6 < first + 2304) {
        return false;
    }
    for (output_lane = 0; output_lane < 3; output_lane++) {
        if (t[output_lane].requests < 3 || !track_output(4608)) {
            return false;
        }
    }
    for (unsigned i = 0; i < 3; i++) {
        if (!command(d, t[i].port, 3, 0x8003)) {
            return false;
        }
    }
    output_lane = 0;
    return track_quiet(d, 75000000);
}
