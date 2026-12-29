/*
 * SPDX-License-Identifier: GPL-2.0-or-later
 * QEMU 11.2.0 test CPU for a single already-loaded CE process.
 * Include the original CPU definition with three process-specific hooks.
 * Never use this model for the board or kernel.
 */
#include "qemu/osdep.h"
#include "cpu.h"
#include "exec/cputlb.h"
#include "exec/page-protection.h"
#include "exec/target_page.h"
#include "gdbstub/helpers.h"
#include "exec/icount.h"

static bool process_fill(CPUState *cs, vaddr addr, int size, MMUAccessType access,
                         int idx, bool probe, uintptr_t ra)
{
    /* Keep P0's full process addresses. With AT off SH-4 aliases the
     * stack at 0x20000000 and DLLs at 0x40000000 onto low memory. */
    if (addr < 0x80000000) {
        vaddr page = addr & TARGET_PAGE_MASK;
        tlb_set_page(cs, page, page, PAGE_READ | PAGE_WRITE | PAGE_EXEC,
                     idx, TARGET_PAGE_SIZE);
        return true;
    }
    return superh_cpu_tlb_fill(cs, addr, size, access, idx, probe, ra);
}

/* No kernel context switches. Use the duplicate/banked register slots
 * for XF so the external scheduler can save both floating point banks.
 * Return the fault PC and icount in the VBR, SSR and SPC slots. */
static int other_bank(CPUSH4State *env, int n)
{
    return n - 43 + ((env->fpscr & FPSCR_FR) ? 0 : 16);
}

static int process_read(CPUState *cs, GByteArray *buf, int n)
{
    CPUSH4State *env = cpu_env(cs);
    if (n == 19) {
        return gdb_get_reg32(buf, env->spc);
    }
    if (n == 41 || n == 42) {
        return gdb_get_reg32(buf, icount_get_raw() >> ((n - 41) * 32));
    }
    if (n >= 43 && n < 59) {
        return gdb_get_reg32(buf, env->fregs[other_bank(env, n)]);
    }
    return superh_cpu_gdb_read_register(cs, buf, n);
}

static int process_write(CPUState *cs, uint8_t *buf, int n)
{
    CPUSH4State *env = cpu_env(cs);
    if (n >= 43 && n < 59) {
        env->fregs[other_bank(env, n)] = ldl_p(buf);
        return 4;
    }
    return superh_cpu_gdb_write_register(cs, buf, n);
}

#define superh_cpu_tlb_fill process_fill
#define superh_cpu_gdb_read_register process_read
#define superh_cpu_gdb_write_register process_write
#include "cpu.c"
