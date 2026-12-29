/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Run last, on the same MMIO bus and PLL as the firmware. */
static bool da810_timer_checks(void)
{
    Da810 d = { .read = read_word, .write = write_word, .audio_next = UINT64_MAX };
    da810_reset_mux(&d);
    /* Route HPI directly to INT4 and the event group to INT5. Masking
     * only affects the combiner. A second edge with IFR set is dropped. */
    da810_store(&d, DA810_INTC + 0x104, 0x07060122);
    da810_store(&d, DA810_INTC + 0x84, 4);
    da810_event(&d, 34);
    if (d.control[2] != 16 || da810_data_read(&d, DA810_INTC + 4) != 4 ||
        da810_data_read(&d, DA810_INTC + 0xa4)) {
        return false;
    }
    da810_store(&d, DA810_INTC + 0x84, 0);
    da810_event(&d, 34);
    if (d.control[2] != 48 || da810_data_read(&d, DA810_INTC + 0x180) != 0x22040001 ||
        da810_data_read(&d, DA810_INTC + 12) != 1) {
        return false;
    }
    da810_store(&d, DA810_INTC + 0x184, 1);
    da810_store(&d, DA810_INTC + 0x44, 4);
    da810_control_write(&d, 4, 50);
    da810_control_write(&d, 5, 0x83ff);
    da810_control_write(&d, 3, 16);
    da810_control_commit(&d, 1);
    if (da810_control_read(&d, 5, 0) != 0x8080 || da810_data_read(&d, DA810_INTC + 4) ||
        da810_data_read(&d, DA810_INTC + 0x180)) {
        return false;
    }
    da810_control_commit(&d, 2);
    da810_control_write(&d, 1, 1);
    da810_dint(&d);
    if (da810_control_read(&d, 5, 0) != 0x80a0 || (d.control[1] & 1)) {
        return false;
    }
    da810_rint(&d);
    da810_interrupts(&d);
    if (d.cycles != 9 || d.pc != 0x80a0 || d.control[2] || d.control[27] != 1 || d.control[26] != 0x200) {
        return false;
    }

    d.cycles = d.timer_epoch = 0;
    /* The firmware PLL yields 12 core cycles per timer tick. PRD12 is
     * inclusive. Its value is protected until the timer stops. */
    da810_store(&d, DA810_TIMER + 0x24, 5);
    da810_store(&d, DA810_TIMER + 0x18, 5);
    da810_store(&d, DA810_TIMER + 0x20, 0x90);
    da810_store(&d, DA810_TIMER + 0x18, 1);
    d.cycles = 59;
    if (d.timer_next != 60 || da810_data_read(&d, DA810_TIMER + 0x10) != 4 || d.control[2]) {
        return false;
    }
    d.cycles++;
    da810_interrupts(&d);
    if (d.timer_next != 132 || da810_data_read(&d, DA810_TIMER + 0x20) != 0x91 ||
        da810_data_read(&d, DA810_TIMER + 0x3c) != 5 || da810_data_read(&d, DA810_INTC) != 16) {
        return false;
    }
    d.cycles = 84;
    da810_store(&d, DA810_TIMER + 0x20, 0);
    d.cycles = 120;
    if (d.timer_next != UINT64_MAX || da810_data_read(&d, DA810_TIMER + 0x10) != 1) {
        return false;
    }
    /* PLUS mode. A compare precedes the reload and another compare
     * follows it. The upper half counts once per two input ticks. */
    da810_store(&d, DA810_TIMER + 0x24, 0x117);
    da810_store(&d, DA810_TIMER + 0x1c, 2);
    da810_store(&d, DA810_TIMER + 0x34, 3);
    da810_store(&d, DA810_TIMER + 0x60, 2);
    da810_store(&d, DA810_TIMER + 0x44, 0x10000);
    da810_store(&d, DA810_TIMER + 0x20, 0x4000c0);
    d.cycles = 168;
    da810_interrupts(&d);
    if (d.timer_next != 204 || da810_data_read(&d, DA810_INTC + 8) != 0x4001 ||
        da810_data_read(&d, DA810_TIMER + 0x44) != 0x30002) {
        return false;
    }
    da810_store(&d, DA810_TIMER + 0x44, 0x30002);
    d.cycles = 204;
    da810_interrupts(&d);
    if (d.timer_next != 216 || da810_data_read(&d, DA810_TIMER + 0x18) != 3 ||
        da810_data_read(&d, DA810_TIMER + 0x44) != 0x10000) {
        return false;
    }

    /* TSCL starts once. TSCH holds the previous snapshot across wrap. */
    da810_control_write(&d, 10, 0);
    d.cycles += (1ull << 32);
    if (da810_control_read(&d, 10, 0) != UINT32_MAX) {
        return false;
    }
    d.cycles += 2;
    da810_control_write(&d, 10, 0);
    return !da810_control_read(&d, 11, 0) && da810_control_read(&d, 10, 0) == 1 &&
           da810_control_read(&d, 11, 0) == 1;
}
