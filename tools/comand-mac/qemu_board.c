/*
 * SPDX-License-Identifier: GPL-2.0-or-later
 * Offline HU45 boot study. Let QEMU's SH7785 own the CPU and MMU state.
 * Model the subset of board devices used for startup and panel interaction.
 * The 50 MHz input, PHY timing and NOR part are experimental.
 */
#include "qemu/osdep.h"
#include "da810.h"
#include <math.h>
#include "qemu/error-report.h"
#include "qemu/units.h"
#include "system/block-backend-global-state.h"
#include "hw/core/boards.h"
#include "hw/core/cpu.h"
#include "hw/timer/tmu012.h"
#include "qapi/error.h"
#include "hw/core/sysbus.h"
#include "hw/core/qdev-properties.h"
#include "hw/sh4/sh.h"
#include "system/address-spaces.h"

#include "qemu/timer.h"
#include "target/sh4/cpu.h"
#include "exec/cputlb.h"
#include "qemu/log.h"
#include "hw/sh4/sh_intc.h"
#include "accel/tcg/cpu-ops.h"
#include "hw/block/flash.h"
#include "system/blockdev.h"
#include "system/reset.h"
#include "system/block-backend-io.h"
#include "hw/ide/mmio.h"
#include "hw/sd/sdhci.h"
#include "hw/sd/sd.h"
#include "hw/core/irq.h"
#include "chardev/char-fe.h"

typedef struct {
    SuperHCPU *cpu;
    MemoryRegion regs, a7, arrays;
    uint32_t ccr;
} CeCore;

static uint64_t ce_cpu_read(void *opaque, hwaddr off, unsigned size)
{
    CeCore *s = opaque;
    CPUSH4State *env = &s->cpu->env;
    switch (off) {
    case 0x00: return env->pteh;
    case 0x04: return env->ptel;
    case 0x08: return env->ttb;
    case 0x0c: return env->tea;
    case 0x10: return env->mmucr;
    case 0x1c: return s->ccr;
    case 0x20: return env->tra;
    case 0x24: return env->expevt;
    case 0x28: return env->intevt;
    case 0x30: return SUPERH_CPU_GET_CLASS(s->cpu)->pvr;
    case 0x34: return env->ptea;
    case 0x40: return SUPERH_CPU_GET_CLASS(s->cpu)->cvr;
    case 0x44: return SUPERH_CPU_GET_CLASS(s->cpu)->prr;
    default:
        qemu_log_mask(LOG_UNIMP, "ce-core: unknown read +0x%" HWADDR_PRIx "\n", off);
        return 0;
    }
}

static void ce_cpu_write(void *opaque, hwaddr off, uint64_t val, unsigned size)
{
    CeCore *s = opaque;
    CPUSH4State *env = &s->cpu->env;
    switch (off) {
    case 0x00:
        if ((env->pteh ^ val) & 0xff) {
            tlb_flush(CPU(s->cpu));
        }
        env->pteh = val;
        return;
    case 0x04: env->ptel = val; return;
    case 0x08: env->ttb = val; return;
    case 0x0c: env->tea = val; return;
    case 0x10:
        if (val & MMUCR_TI) {
            cpu_sh4_invalidate_tlb(env);
        } else if ((env->mmucr ^ val) & (MMUCR_AT | MMUCR_SV)) {
            tlb_flush(CPU(s->cpu));
        }
        env->mmucr = val & ~MMUCR_TI;
        return;
    case 0x1c: s->ccr = val; return; /* No cache timing or contents. */
    case 0x20: env->tra = val & 0x7ff; return;
    case 0x24: env->expevt = val & 0x7ff; return;
    case 0x28: env->intevt = val & 0x7ff; return;
    case 0x34: env->ptea = val & 0x0f; return;
    default:
        qemu_log_mask(LOG_UNIMP, "ce-core: unknown write +0x%" HWADDR_PRIx "\n", off);
    }
}

/* Match QEMU's MMCT layout. I-cache and O-cache arrays are no-ops. */
static uint64_t ce_array_read(void *opaque, hwaddr off, unsigned size)
{
    CPUSH4State *env = opaque;
    switch (off >> 24) {
    case 2: return cpu_sh4_read_mmaped_itlb_addr(env, off);
    case 3: return cpu_sh4_read_mmaped_itlb_data(env, off);
    case 6: return cpu_sh4_read_mmaped_utlb_addr(env, off);
    case 7: return cpu_sh4_read_mmaped_utlb_data(env, off);
    default: return 0;
    }
}

static void ce_array_write(void *opaque, hwaddr off, uint64_t val, unsigned size)
{
    CPUSH4State *env = opaque;
    switch (off >> 24) {
    case 2: cpu_sh4_write_mmaped_itlb_addr(env, off, val); break;
    case 3: cpu_sh4_write_mmaped_itlb_data(env, off, val); break;
    case 6: cpu_sh4_write_mmaped_utlb_addr(env, off, val); break;
    case 7: cpu_sh4_write_mmaped_utlb_data(env, off, val); break;
    }
}

static void ce_core_init(MachineState *m)
{
    static const MemoryRegionOps regs = {
        .read = ce_cpu_read, .write = ce_cpu_write,
        .endianness = DEVICE_NATIVE_ENDIAN,
        .valid = { .min_access_size = 4, .max_access_size = 4 },
    };
    static const MemoryRegionOps arrays = {
        .read = ce_array_read, .write = ce_array_write,
        .endianness = DEVICE_NATIVE_ENDIAN,
        .valid = { .min_access_size = 4, .max_access_size = 4 },
    };
    CeCore *s = g_new0(CeCore, 1);
    MemoryRegion *mem = get_system_memory();

    s->cpu = SUPERH_CPU(first_cpu);
    memory_region_init_io(&s->regs, OBJECT(m), &regs, s, "ce-core", 0x48);
    memory_region_add_subregion(mem, 0xff000000, &s->regs);
    memory_region_init_alias(&s->a7, OBJECT(m), "ce-core-a7", &s->regs, 0, 0x48);
    memory_region_add_subregion(mem, 0x1f000000, &s->a7);
    memory_region_init_io(&s->arrays, OBJECT(m), &arrays, &s->cpu->env,
                          "ce-tlb-cache", 0x08000000);
    memory_region_add_subregion(mem, 0xf0000000, &s->arrays);
}

/*
 * MAIN assumes the loader has already started the PHY clock. The supplied loader
 * itself waits for both high status bits and then programs the control words.
 * Model only those 32-bit registers addressed by the firmware. CLK_ACTIVE and
 * PLL_LOCK names are inferred from related Renesas controllers.
 */
typedef struct {
    MemoryRegion phy, pll2;
    MemoryRegion host;
    uint32_t ctrl[13];
    uint32_t host_ctrl[3];
    int64_t start_ns;
} ClockTrial;

#define HOST_ACTIVE 0x80000000u
#define PLL_LOCK 0x40000000u
#define LOCK_DELAY_NS 20000

static uint64_t phy_read(void *opaque, hwaddr off, unsigned size)
{
    ClockTrial *t = opaque;
    if (off == 8) {
        int64_t now = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
        if (t->start_ns < 0) {
            t->start_ns = now;
        }
        if (now - t->start_ns >= LOCK_DELAY_NS) {
            return HOST_ACTIVE | PLL_LOCK;
        }
        return HOST_ACTIVE;
    }
    return t->ctrl[off / 4];
}

static void phy_write(void *opaque, hwaddr off, uint64_t value, unsigned size)
{
    ClockTrial *t = opaque;
    if (off != 8) {
        t->ctrl[off / 4] = value;
    }
}

static uint64_t host_read(void *opaque, hwaddr off, unsigned size)
{
    ClockTrial *t = opaque;
    return t->host_ctrl[off / 4];
}

static void host_write(void *opaque, hwaddr off, uint64_t value, unsigned size)
{
    ClockTrial *t = opaque;
    t->host_ctrl[off / 4] = value;
}

/* Model PLL2 as already running. gps.dll checks for eleven consecutive
 * locked samples and sirftrk.dll checks the same bit before tracker setup. */
static uint64_t pll2_read(void *opaque, hwaddr off, unsigned size)
{
    return 1;
}

static const MemoryRegionOps phy_ops = {
    .read = phy_read, .write = phy_write, .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 }
};
static const MemoryRegionOps host_ops = {
    .read = host_read, .write = host_write, .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 }
};

static void ce_clock_devices(MachineState *m)
{
    static const MemoryRegionOps pll2_ops = {
        .read = pll2_read, .endianness = DEVICE_LITTLE_ENDIAN,
        .valid = { .min_access_size = 4, .max_access_size = 4 }
    };
    ClockTrial *t = g_new0(ClockTrial, 1);
    memory_region_init_io(&t->pll2, OBJECT(m), &pll2_ops, t, "hu45-pll2", 4);
    memory_region_add_subregion(get_system_memory(), 0xffc8006c, &t->pll2);
    t->start_ns = -1;
    memory_region_init_io(&t->phy, OBJECT(m), &phy_ops, t,
                          "hu45-phy", sizeof(t->ctrl));
    memory_region_init_io(&t->host, OBJECT(m), &host_ops, t,
                          "hu45-host-setup", sizeof(t->host_ctrl));
    memory_region_add_subregion(get_system_memory(), 0xffe78000, &t->phy);
    memory_region_add_subregion(get_system_memory(), 0xffe70094, &t->host);
}

static void ce_nor_init(bool reset)
{
    DriveInfo *di = drive_get(IF_PFLASH, 0, 0);
    if (reset) {
        /* V3.13 +0x2cb0 and +0x28528 both describe eight bottom
         * sectors and 63 large sectors. JEDEC IDs remain estimates. */
        if (!di || blk_getlength(blk_by_legacy_dinfo(di)) != 4 * MiB) {
            error_report("hu45-reset requires a 4 MiB raw pflash drive");
            exit(1);
        }
        DeviceState *dev = qdev_new(TYPE_PFLASH_CFI02);
        qdev_prop_set_drive(dev, "drive", blk_by_legacy_dinfo(di));
        qdev_prop_set_string(dev, "name", "hu45.nor");
        qdev_prop_set_uint32(dev, "num-blocks0", 8);
        qdev_prop_set_uint32(dev, "sector-length0", 8 * KiB);
        qdev_prop_set_uint32(dev, "num-blocks1", 63);
        qdev_prop_set_uint32(dev, "sector-length1", 64 * KiB);
        qdev_prop_set_uint8(dev, "width", 2);
        qdev_prop_set_uint8(dev, "mappings", 1);
        qdev_prop_set_uint16(dev, "id0", 1);
        qdev_prop_set_uint16(dev, "id1", 0x227e);
        qdev_prop_set_uint16(dev, "id2", 0x2220);
        qdev_prop_set_uint16(dev, "id3", 0x2200);
        qdev_prop_set_uint16(dev, "unlock-addr0", 0x555);
        qdev_prop_set_uint16(dev, "unlock-addr1", 0x2aa);
        sysbus_realize_and_unref(SYS_BUS_DEVICE(dev), &error_fatal);
        sysbus_mmio_map(SYS_BUS_DEVICE(dev), 0, 0);
        return;
    }
    /* 16-bit cycles and 64 KiB spacing observed. Capacity and IDs are
     * QEMU's R2D example, pending identification of the real part. */
    PFlashCFI02 *nor = pflash_cfi02_register(
        0, "ce.nor", 16 * MiB, di ? blk_by_legacy_dinfo(di) : NULL, 64 * KiB, 1, 2,
        0x0001, 0x227e, 0x2220, 0x2200, 0x555, 0x2aa, 0);
    if (!di) {
        MemoryRegion *mr = sysbus_mmio_get_region(SYS_BUS_DEVICE(nor), 0);
        memset(memory_region_get_ram_ptr(mr), 0xff, memory_region_size(mr));
    }
}

static TCGTBCPUState (*ce_original_tb_state)(CPUState *cs);

static TCGTBCPUState ce_aligned_tb_state(CPUState *cs)
{
    TCGTBCPUState state = ce_original_tb_state(cs);
    if (unlikely(state.pc & 1)) {
        superh_cpu_do_unaligned_access(cs, state.pc, MMU_INST_FETCH,
                                        cs->cc->tcg_ops->mmu_index(cs, true), 0);
    }
    return state;
}

/*
 * QEMU 11.2 hw/intc/sh_intc.c masks only IMASK 15. CE installs priority
 * 1 in its software dispatch table for the timer, then sets SR.IMASK
 * to 1 in its ISR before acknowledging the underflow. Without this gate
 * a level-triggered signal can recursively interrupt its own handler.
 * Conservatively serialize the other sources at the same priority.
 * Per-source priority and interrupt nesting are not modelled.
 */
static bool ce_interrupt(CPUState *cs, int request)
{
    if (((cpu_env(cs)->sr >> 4) & 0xf) >= 1) {
        return false;
    }
    return superh_cpu_exec_interrupt(cs, request);
}

/*
 * In sys.dll, direction bits select either the output latch
 * (+8) or input pins (+12). Pin 119 is sampled twice before a deliberate
 * exception. Its physical purpose and normal idle level are unverified.
 */
typedef struct {
    MemoryRegion regs;
    uint32_t direction, output, inputs;
    qemu_irq dsp_reset, config;
} CeGpio;

static uint64_t ce_gpio_read(void *opaque, hwaddr off, unsigned size)
{
    CeGpio *s = opaque;
    switch (off) {
    case 0: return s->direction;
    case 4: return s->output;
    case 8: return (s->inputs & ~s->direction) | (s->output & s->direction);
    default: g_assert_not_reached();
    }
}

static void ce_gpio_write(void *opaque, hwaddr off, uint64_t val, unsigned size)
{
    CeGpio *s = opaque;
    if (off == 0) {
        s->direction = val;
    } else if (off == 4) {
        if (s->dsp_reset && ((s->output ^ val) & (1u << 16))) {
            qemu_set_irq(s->dsp_reset, (val >> 16) & 1);
        }
        if (s->config && ((s->output ^ val) & (1u << 25))) {
            qemu_set_irq(s->config, (val >> 25) & 1);
        }
        s->output = val;
    }
}

static CeGpio *ce_gpio_init(MachineState *m, unsigned bank, uint32_t inputs, qemu_irq dsp_reset)
{
    static const MemoryRegionOps ops = {
        .read = ce_gpio_read, .write = ce_gpio_write,
        .endianness = DEVICE_NATIVE_ENDIAN,
        .valid = { .min_access_size = 4, .max_access_size = 4 },
    };
    CeGpio *s = g_new0(CeGpio, 1);
    s->inputs = inputs;
    s->dsp_reset = dsp_reset;
    static const char *names[] = { "ce-gpio0", "ce-gpio1", "ce-gpio2", "ce-gpio3" };
    memory_region_init_io(&s->regs, OBJECT(m), &ops, s, names[bank], 12);
    memory_region_add_subregion(get_system_memory(), 0xffc40004 + bank * 4096, &s->regs);
    return s;
}

/* Model the KALE configuration handshake. BLD checks
 * the KALE_V05 header and sum, pulses GPIO 89, waits for 26 and clocks
 * the payload before checking 27. The slot interrupt is latched until
 * the loader acknowledges it at +0x714. */
typedef struct {
    MemoryRegion regs;
    CeGpio *pins;
    unsigned received;
    bool card, inserted;
} CeKale;

static void kale_enable(void *opaque, int n, int level)
{
    CeKale *k = opaque;
    k->pins->inputs = level ? 1u << 26 : 0;
    k->received = 0;
    k->inserted = false;
}

static uint64_t kale_read(void *opaque, hwaddr off, unsigned size)
{
    CeKale *k = opaque;
    return off == 0x710 && k->inserted;
}

static void kale_write(void *opaque, hwaddr off, uint64_t val, unsigned size)
{
    CeKale *k = opaque;
    if (off == 0 && size == 1 && (k->pins->inputs & (1u << 26)) &&
        ++k->received == 480148) {
        k->pins->inputs |= 1u << 27;
        k->inserted = k->card;
    } else if (off == 0x714 && (val & 1)) {
        k->inserted = false;
    }
}

static void ce_power_on(void *opaque)
{
    cpu_reset(CPU(opaque));
}

static void ce_boot_devices(MachineState *m)
{
    static const MemoryRegionOps ops = {
        .read = kale_read, .write = kale_write, .endianness = DEVICE_NATIVE_ENDIAN,
    };
    CeKale *k = g_new0(CeKale, 1);
    /* V3.13's interrupt and startup stacks descend from 0xe5010000
     * and 0xe5012000. Model only the observed SRAM window. */
    MemoryRegion *sram = g_new0(MemoryRegion, 1);
    memory_region_init_ram(sram, NULL, "hu45-sram", 72 * KiB, &error_fatal);
    memory_region_add_subregion(get_system_memory(), 0xe5000000, sram);
    k->card = drive_get(IF_SD, 0, 0) != NULL;
    k->pins = ce_gpio_init(m, 0, 0, NULL);
    /* Assume an inactive loading switch (pin 90 high). */
    CeGpio *gpio = ce_gpio_init(m, 2, 1u << 26, NULL);
    gpio->config = qemu_allocate_irq(kale_enable, k, 0);
    memory_region_init_io(&k->regs, OBJECT(m), &ops, k, "hu45-kale", 0x720);
    memory_region_add_subregion(get_system_memory(), 0x1a000000, &k->regs);
    qemu_register_reset(ce_power_on, first_cpu);
}

/* MBX words and primitive boundaries share the display socket. Hold the
 * CPU until the host has written the scene back into graphics RAM. */
#define MBX_CAP (1u << 20)
typedef struct {
    MemoryRegion regs, p4;
    uint32_t words[0x1000 / 4];
    CharFrontend *panel;
    GArray *data, *commits;
    qemu_irq irq;
    bool masked, closed;
} CeMbx;

/* MAIN registers INTEVT 0x7a0 at 0x9370b3fe. The handler at
 * 0x9370d124 masks this line and clears the low half of the MBX
 * enable register before returning SYSINTR 26. */
#define MBX_MASK 0x2000

static void mbx_level(CeMbx *gpu)
{
    qemu_set_irq(gpu->irq, !gpu->masked &&
                 (gpu->words[0x12c / 4] & gpu->words[0x130 / 4]));
}

static void mbx_port(CeMbx *gpu, hwaddr off, uint32_t value)
{
    if (!gpu->panel || !qemu_chr_fe_backend_connected(gpu->panel)) {
        return;
    }
    GArray *data = gpu->data, *commits = gpu->commits;
    if (data->len + commits->len >= MBX_CAP ||
        (off == 0xc00000 && value > 1)) {
        error_report("Invalid HU45 MBX port stream");
        exit(1);
    }
    if (off == 0xc00000) {
        uint32_t boundary = cpu_to_le32(2 * data->len + value);
        g_array_append_val(commits, boundary);
        return;
    }
    uint32_t word = cpu_to_le32(value);
    g_array_append_val(data, word);
    if (value != 0xf0000000 || !commits->len ||
        le32_to_cpu(g_array_index(commits, uint32_t, commits->len - 1))
            != 2 * (data->len - 1) + 1) {
        return;
    }
    gpu->closed = true;
    /* MBX.dll polls for end of geometry before selecting a surface. */
    gpu->words[0x12c / 4] |= 0x10;
    mbx_level(gpu);
}

static void mbx_submit(CeMbx *gpu)
{
    /* Navi sends the primitives before programming the destination. */
    if (!gpu->closed || !(gpu->words[0x680 / 4] & 1) ||
        (gpu->words[0x130 / 4] & 0x44) != 0x44) {
        return;
    }
    gpu->closed = false;
    GArray *data = gpu->data, *commits = gpu->commits;
    uint32_t header[] = { UINT32_MAX, cpu_to_le32(data->len), cpu_to_le32(commits->len) };
    uint8_t ack;
    if (qemu_chr_fe_write_all(gpu->panel, (uint8_t *)header, sizeof(header)) == sizeof(header)
        && qemu_chr_fe_write_all(gpu->panel, (uint8_t *)gpu->words, 0x684) == 0x684
        && qemu_chr_fe_write_all(gpu->panel, (uint8_t *)data->data, data->len * 4) == data->len * 4
        && qemu_chr_fe_write_all(gpu->panel, (uint8_t *)commits->data, commits->len * 4) == commits->len * 4
        && qemu_chr_fe_read_all(gpu->panel, &ack, 1) == 1 && ack == '+') {
        gpu->words[0x12c / 4] |= 0x44;
        mbx_level(gpu);
    }
    gpu->words[0x680 / 4] = 0;
    g_array_set_size(data, 0);
    g_array_set_size(commits, 0);
}

static bool mbx_accepts(void *opaque, hwaddr off, unsigned size,
                        bool write, MemTxAttrs attrs)
{
    return size == 4 || (write && size == 2 && off == 0x130);
}

static uint64_t mbx_read(void *opaque, hwaddr off, unsigned size)
{
    CeMbx *gpu = opaque;
    return off < sizeof(gpu->words) ? gpu->words[off / 4] : 0;
}

static void mbx_write(void *opaque, hwaddr off, uint64_t value, unsigned size)
{
    CeMbx *gpu = opaque;
    if (off >= sizeof(gpu->words)) {
        if (off == 0x800000 || off == 0xc00000) {
            mbx_port(gpu, off, value);
        }
        return;
    }
    uint32_t *status = &gpu->words[0x12c / 4];
    if (size == 2) {
        value |= gpu->words[off / 4] & 0xffff0000;
    }
    gpu->words[off / 4] = value;
    if (off == 0x134) {
        *status &= ~value;
    } else if (off == 0x130) {
        mbx_submit(gpu);
    } else if (value == 1) {
        switch (off) {
        case 0x814: case 0x818: case 0x81c: *status |= 0x100; break;
        case 0x838: *status |= 0x40; break;
        }
    }
    mbx_level(gpu);
}

static CeMbx *ce_graphics(MachineState *m, CharFrontend *panel, qemu_irq irq)
{
    static const MemoryRegionOps ops = {
        .read = mbx_read, .write = mbx_write,
        .endianness = DEVICE_NATIVE_ENDIAN,
        .valid.accepts = mbx_accepts,
    };
    CeMbx *gpu = g_new0(CeMbx, 1);
    gpu->irq = irq;
    gpu->masked = true;
    gpu->panel = panel;
    gpu->data = g_array_new(false, false, 4);
    gpu->commits = g_array_new(false, false, 4);
    memory_region_init_io(&gpu->regs, OBJECT(m), &ops, gpu, "ce-mbx", 0xc00004);
    memory_region_add_subregion(get_system_memory(), 0x1d000000, &gpu->regs);
    memory_region_init_alias(&gpu->p4, OBJECT(m), "ce-mbx-p4", &gpu->regs, 0,
                             sizeof(gpu->words));
    memory_region_add_subregion(get_system_memory(), 0xfd000000, &gpu->p4);
    return gpu;
}

typedef struct {
    MemoryRegion regs;
    qemu_irq irq;
    bool masked, high;
} CeMask;

static void ce_level(void *opaque, int n, int level)
{
    CeMask *s = opaque;
    s->high = level;
    qemu_set_irq(s->irq, !s->masked && s->high);
}

static uint64_t ce_mask_read(void *opaque, hwaddr off, unsigned size)
{
    CeMask *s = opaque;
    return (s[0].masked ? 0x20000000 : 0) | (s[1].masked ? 0x10000000 : 0);
}

static void ce_mask_write(void *opaque, hwaddr off, uint64_t val, unsigned size)
{
    CeMask *s = opaque;
    for (unsigned i = 0; i < 2; i++) {
        if ((off == 4 || off == 0x24) && (val & (0x20000000u >> i))) {
            s[i].masked = off == 4;
            ce_level(&s[i], 0, s[i].high);
        }
    }
}

static CeMask *ce_mask_init(MachineState *m, qemu_irq sd, qemu_irq hpi)
{
    static const MemoryRegionOps ops = {
        .read = ce_mask_read, .write = ce_mask_write,
        .endianness = DEVICE_NATIVE_ENDIAN,
    };
    CeMask *s = g_new0(CeMask, 2);
    s[0].irq = sd;
    s[1].irq = hpi;
    s[0].masked = s[1].masked = true;
    memory_region_init_io(&s->regs, OBJECT(m), &ops, s, "ce-mask", 0x40);
    memory_region_add_subregion(get_system_memory(), 0xff802040, &s->regs);
    return s;
}

static void ce_card(MachineState *m, qemu_irq irq)
{
    DriveInfo *di = drive_get(IF_SD, 0, 0);
    if (!di) {
        return;
    }
    DeviceState *dev = qdev_new(TYPE_SYSBUS_SDHCI);
    SysBusDevice *bus = SYS_BUS_DEVICE(dev);
    qdev_prop_set_uint64(dev, "capareg", 0x0120328a);
    sysbus_realize_and_unref(bus, &error_fatal);
    MemoryRegion *host = sysbus_mmio_get_region(bus, 0);
    /* The CE host driver uses both windows for the same slot. */
    for (int i = 0; i < 2; i++) {
        MemoryRegion *mr = g_new0(MemoryRegion, 1);
        memory_region_init_alias(mr, OBJECT(m), "hu45-sd", host, 0, 0x100);
        memory_region_add_subregion(get_system_memory(), 0x1a000800 + i * 0x200, mr);
    }
    sysbus_connect_irq(bus, 0, irq);
    DeviceState *card = qdev_new(TYPE_SD_CARD);
    qdev_prop_set_drive(card, "drive", blk_by_legacy_dinfo(di));
    qdev_realize_and_unref(card, qdev_get_child_bus(dev, "sd-bus"), &error_fatal);
}

/* hpi.dll maps 0xb8000000 and transfers DSP words low half first.
 * The DSP and CE driver share the same mailbox words. */
typedef struct {
    MemoryRegion regs, request;
    qemu_irq irq;
    uint32_t hint;
    uint64_t nonzero_words;
    CharFrontend *panel;
    uint32_t pcm[3 + 2 * 576];
    unsigned pairs;
    bool held, started;
    QEMUTimer *tick;
    Da810 dsp;
    Da810Cache cache;
    Da810Idle idle;
    int64_t tick_ns;
    uint32_t *pages[1 << 20];
} CeHpi;

static uint32_t dsp_read(void *opaque, uint32_t addr)
{
    CeHpi *s = opaque;
    uint32_t *page = s->pages[addr >> 12];
    return page ? page[(addr & 4095) >> 2] : 0;
}

/* McASP0 AXR7 carries decoder left and right on successive TDM slots.
 * Send copied stereo samples on the private panel channel. Unlike a
 * framebuffer reference, a PCM packet needs no shared-memory fence. */
static void dsp_sample(void *opaque, unsigned ch, unsigned n, unsigned slot, uint32_t value)
{
    CeHpi *s = opaque;
    if (ch != 1) {
        return;
    }
    if (value) {
        s->nonzero_words++;
    }
    if (n != 7 || slot > 1 || !s->panel) {
        return;
    }
    s->pcm[3 + 2 * s->pairs + slot] = cpu_to_le32(value);
    if (slot && ++s->pairs == (ARRAY_SIZE(s->pcm) - 3) / 2) {
        if (qemu_chr_fe_backend_connected(s->panel)) {
            s->pcm[0] = cpu_to_le32(0xfffffffe);
            s->pcm[1] = cpu_to_le32(s->pairs);
            s->pcm[2] = cpu_to_le32(44100);
            qemu_chr_fe_write_all(s->panel, (uint8_t *)s->pcm, sizeof(s->pcm));
        }
        s->pairs = 0;
    }
}

static void dsp_write(void *opaque, uint32_t addr, uint32_t value)
{
    CeHpi *s = opaque;
    uint32_t **page = &s->pages[addr >> 12];
    if (!*page) {
        *page = g_new0(uint32_t, 1024);
    }
    (*page)[(addr & 4095) >> 2] = value;
    if (addr == DA810_HPIC) {
        s->hint = value & DA810_HINT ? 1u << 28 : 0;
        qemu_set_irq(s->irq, !!s->hint);
    }
}

static void dsp_mailbox(void *opaque, uint32_t value)
{
    CeHpi *s = opaque;
    if ((value & 0x8000) && s->started && qemu_log_separate()) {
        uint32_t dec = da810_master_read(&s->dsp, 0x11800480);
        uint32_t pos = (dec & 0xffff0000) | (da810_master_read(&s->dsp, 0x11800484) & 65535);
        qemu_log("DA810 cycles=%" PRIu64 " returns=%u common=%04x dec1=%04x position=%u "
                 "frames=%u nonzero=%" PRIu64 "\n",
                 s->dsp.cycles, s->dsp.returns, da810_master_read(&s->dsp, 0x11800400) & 65535,
                 dec & 65535, (dec & 65535) == 0x8036 ? pos : 0, s->dsp.frames[1], s->nonzero_words);
    }
}

/* Advance to virtual time on each bus access as well as on independent
 * timer ticks. No command handler can run ahead of the SH-4, and the
 * boot program keeps polling for the second image while CE transfers it. */
static void dsp_sync(CeHpi *s)
{
    if (s->held || (!s->started && s->dsp.pc)) {
        return;
    }
    int64_t now = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
    if (now <= s->tick_ns) {
        return;
    }
    Da810 *d = &s->dsp;
    da810_advance_ns(d, now - s->tick_ns);
    s->tick_ns = now;
    if (!s->started) {
        /* Only the UHPI can observe time during the ROM download.
         * Its posted writes use the reset/bypass clock until DSPINT. */
        d->cycles = d->clock_limit;
        da810_hpi_progress(d);
        return;
    }
    while ((int64_t)d->cycles < d->clock_limit) {
        if (!da810_idle(d, &s->idle, d->clock_limit) &&
            (!s->pages[da810_cpu_address(d->pc) >> 12] || !da810_step(d))) {
            warn_report("DA810 execution stopped at %08x after %" PRIu64 " cycles", d->pc, d->cycles);
            s->started = false;
            return;
        }
    }
}

static void dsp_tick(void *opaque)
{
    CeHpi *s = opaque;
    dsp_sync(s);
    if (s->started) {
        /* Bound unsolicited HINT latency to a tenth of a CE tick. */
        timer_mod(s->tick, s->tick_ns + 100000);
    }
}

static void dsp_reset(CeHpi *s)
{
    timer_del(s->tick);
    s->started = false;
    s->nonzero_words = s->pairs = 0;
    memset(&s->idle, 0, sizeof(s->idle));
    da810_boot_reset(&s->dsp);
    s->tick_ns = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
}

/* dsp1.dll 0xc0b4b296 pulses GPIO 48 high for 10 ms before each
 * first-stage download. Its output table maps this to GPIO1 bit 16. */
static void dsp_reset_line(void *opaque, int n, int level)
{
    CeHpi *s = opaque;
    if (level) {
        dsp_reset(s);
    } else if (s->held) {
        s->tick_ns = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
    }
    s->held = level;
}

static uint64_t hpi_read(void *opaque, hwaddr off, unsigned size)
{
    CeHpi *s = opaque;
    dsp_sync(s);
    return s->held ? 0 : da810_host_read(&s->dsp, off);
}

static void hpi_write(void *opaque, hwaddr off, uint64_t value, unsigned size)
{
    CeHpi *s = opaque;
    dsp_sync(s);
    if (s->held || !da810_host_write(&s->dsp, off, value)) {
        return;
    }
    if (!s->started) {
        /* Model the missing ROM handoff. After its entry check dsp1.dll
         * issues 0x0f510004. hpi.dll 0xc0b328ac raises HPIC.DSPINT.
         * The downloaded bootstrap itself handles the second entry. */
        s->dsp.pc = dsp_read(s, DA810_BOOTADDR);
        s->started = true;
        s->tick_ns = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
        timer_mod(s->tick, s->tick_ns + 100000);
    } else {
        /* Normal mailbox interrupts take about 1,800 core clocks
         * (6.25 µs). Check for the reply before the periodic tick. */
        timer_mod_anticipate_ns(s->tick, s->tick_ns + 8000);
    }
}

/* dsp1.dll polls the inverted input for pin 163 at 0xc0b4bdb0.
 * At 0xc0b4baa0 it acknowledges HINT by writing a zero to bit 28. */
static uint64_t hpi_request_read(void *opaque, hwaddr off, unsigned size)
{
    CeHpi *s = opaque;
    dsp_sync(s);
    return s->hint;
}

static void hpi_request_write(void *opaque, hwaddr off, uint64_t value, unsigned size)
{
    CeHpi *s = opaque;
    dsp_sync(s);
    s->hint &= value;
    qemu_set_irq(s->irq, !!s->hint);
}

static void ce_hpi(MachineState *m, qemu_irq irq, CharFrontend *panel)
{
    static const MemoryRegionOps ops = {
        .read = hpi_read, .write = hpi_write, .endianness = DEVICE_NATIVE_ENDIAN,
        .valid = { .min_access_size = 2, .max_access_size = 2 },
    };
    static const MemoryRegionOps request = {
        .read = hpi_request_read, .write = hpi_request_write,
        .endianness = DEVICE_NATIVE_ENDIAN,
        .valid = { .min_access_size = 4, .max_access_size = 4 },
    };
    CeHpi *s = g_new0(CeHpi, 1);
    s->panel = panel;
    s->irq = irq;
    s->tick = timer_new_ns(QEMU_CLOCK_VIRTUAL, dsp_tick, s);
    s->dsp = (Da810){ .bus = s, .read = dsp_read, .write = dsp_write, .tx = dsp_sample,
                      .cache = &s->cache, .mailbox = dsp_mailbox };
    dsp_reset(s);
    ce_gpio_init(m, 1, 0, qemu_allocate_irq(dsp_reset_line, s, 0));
    memory_region_init_io(&s->request, OBJECT(m), &request, s, "hu45-hint", 4);
    memory_region_add_subregion(get_system_memory(), 0xff802024, &s->request);
    memory_region_init_io(&s->regs, OBJECT(m), &ops, s, "hu45-hpi", 16);
    memory_region_add_subregion(get_system_memory(), 0x18000000, &s->regs);
}

/* CE maps display buffers, resources and application workspaces above the
 * 29-bit direct area. Keep them separate from the SD port and MMU registers. */
static void ce_ram(MachineState *m)
{
    MemoryRegion *low = g_new0(MemoryRegion, 1);
    memory_region_init_alias(low, OBJECT(m), "hu45-main", m->ram, 0, 256 * MiB);
    memory_region_add_subregion(get_system_memory(), 0x08000000, low);
    if (m->ram_size > 256 * MiB) {
        MemoryRegion *high = g_new0(MemoryRegion, 1);
        memory_region_init_alias(high, OBJECT(m), "hu45-extended", m->ram,
                                 256 * MiB, m->ram_size - 256 * MiB);
        memory_region_add_subregion(get_system_memory(), 0x58000000, high);
    }
}

/* SH serial port at 0xffe47000. The guest owns the ISR, the two circular
 * buffers and the Windows CE SUB stream driver. Only port transfers and
 * the other end of the wire live here. Timing and the fitted FM source
 * are assumptions. No physical transport is connected. */
enum { SUB_STX = 2, SUB_ETX = 3, SUB_ENQ = 5, SUB_ACK = 6, SUB_NAK = 21 };
enum { SUB_IDLE, SUB_RECEIVING, SUB_REQUEST, SUB_REPLY };
typedef struct {
    MemoryRegion regs, ipc;
    qemu_irq irq;
    QEMUTimer *clock, *event;
    uint16_t port[16];
    uint8_t tx[257], rx[257];
    unsigned tn, rn, i;
    unsigned phase, used;
    CharFrontend wire;
    uint8_t packet[257];
    uint8_t mailbox[0x1000];
} SubSerial;

static uint8_t sub_sum(uint8_t *frame)
{
    uint8_t sum = 0;
    for (int i = 1; i <= frame[1]; i++) {
        sum += frame[i];
    }
    return sum;
}

/* IPC_Write uses the second half of a 16-bit dual-port RAM. A negative
 * length ends a message. The write of 1 notifies the other processor.
 * Only the controller's range and position cross the local SUB link. */
static uint64_t ipc_read(void *opaque, hwaddr off, unsigned size)
{
    SubSerial *s = opaque;
    return lduw_le_p(s->mailbox + off);
}

static void ipc_write(void *opaque, hwaddr off, uint64_t value, unsigned size)
{
    SubSerial *s = opaque;
    uint8_t *length = s->mailbox + 0x80c, *message = s->mailbox + 0x920;
    if (off) {
        stw_le_p(s->mailbox + off, value);
    } else if (value == 1) {
        if (ldsw_le_p(length) == -9 && message[0] == 1 && message[1] == 1 &&
            qemu_chr_fe_backend_connected(&s->wire)) {
            uint8_t frame[13] = { SUB_STX, 11 };
            memcpy(frame + 2, message, 9);
            frame[11] = SUB_ETX;
            frame[12] = sub_sum(frame);
            qemu_chr_fe_write_all(&s->wire, frame, sizeof(frame));
        }
        stw_le_p(length, 0);
    }
}

static void sub_poll(void *opaque)
{
    SubSerial *s = opaque;
    uint16_t control = s->port[2];
    s->port[4] |= 0x60; /* TEND | TDFE */
    if (s->i < s->rn) {
        s->port[4] |= 2; /* RDF */
    }
    qemu_set_irq(s->irq, ((control & 0x40) && (s->port[4] & 2)) ||
                         ((control & 0x80) && (s->port[4] & 0x20)));
}

static void sub_schedule(SubSerial *s, unsigned ms)
{
    timer_mod(s->event, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + ms * 1000000LL);
}

static void sub_byte(SubSerial *s, uint8_t value)
{
    s->rx[0] = value;
    s->rn = 1;
    s->i = 0;
}

static void sub_event(void *opaque)
{
    SubSerial *s = opaque;
    if (s->phase != SUB_IDLE || s->i < s->rn) {
        sub_schedule(s, 10);
        return;
    }
    s->phase = SUB_REQUEST;
    sub_byte(s, SUB_ENQ);
    sub_poll(s);
}

/* Keep a single incoming wire frame until MAIN acknowledges it. The
 * character backend applies backpressure to the next packet, including
 * controller releases. A frame can arrive across several socket reads. */
static int sub_room(void *opaque)
{
    SubSerial *s = opaque;
    return s->used < 2 ? 2 - s->used : 2 + s->packet[1] - s->used;
}

static void sub_receive(void *opaque, const uint8_t *buf, int size)
{
    SubSerial *s = opaque;
    memcpy(s->packet + s->used, buf, size);
    s->used += size;
    if (!sub_room(s)) {
        unsigned command = s->packet[2] << 8 | s->packet[3];
        /* Approximate report spacing on the subprocessor link. */
        sub_schedule(s, command == 0x0181 ? 75 : command == 0x8585 ? 90 : 30);
    }
}

static void sub_send(SubSerial *s, uint8_t v)
{
    if (s->tn || v == SUB_STX) {
        s->tx[s->tn++] = v;
        if (s->tn < 2 || s->tn < s->tx[1] + 2) {
            return;
        }
        unsigned n = s->tx[1];
        s->tn = 0;
        s->phase = SUB_IDLE;
        if (n < 5 || s->tx[n] != SUB_ETX || s->tx[n + 1] != sub_sum(s->tx)) {
            sub_byte(s, SUB_NAK);
            return;
        }
        if (qemu_chr_fe_backend_connected(&s->wire)) {
            qemu_chr_fe_write_all(&s->wire, s->tx, n + 2);
        }
        sub_byte(s, SUB_ACK);
    } else if (v == SUB_ENQ) {
        if (s->phase == SUB_REQUEST) {
            sub_schedule(s, 10);
        }
        s->phase = SUB_RECEIVING;
        sub_byte(s, SUB_ACK);
    } else if (v == SUB_ACK && s->phase == SUB_REQUEST) {
        memcpy(s->rx, s->packet, s->used);
        s->i = 0;
        s->rn = s->used;
        s->phase = SUB_REPLY;
    } else if (v == SUB_ACK && s->phase == SUB_REPLY) {
        s->phase = SUB_IDLE;
        s->used = 0;
        qemu_chr_fe_accept_input(&s->wire);
    } else if (v == SUB_NAK) {
        if (s->used && !sub_room(s)) {
            sub_schedule(s, 10);
        }
        s->phase = SUB_IDLE;
    }
}

static uint64_t sub_read(void *opaque, hwaddr off, unsigned size)
{
    SubSerial *s = opaque;
    if (off == 0x14) {
        return s->i < s->rn ? s->rx[s->i++] : 0;
    }
    return s->port[off / 4];
}

static void sub_write(void *opaque, hwaddr off, uint64_t v, unsigned size)
{
    SubSerial *s = opaque;
    if (off == 0x0c) {
        sub_send(s, v);
    } else if (off == 0x10) {
        s->port[4] &= v;
    } else {
        s->port[off / 4] = v;
    }
    qemu_set_irq(s->irq, 0);
    timer_mod(s->clock, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + 100000);
}

static void sub_init(MachineState *m, qemu_irq irq)
{
    static const MemoryRegionOps ipc_ops = {
        .read = ipc_read, .write = ipc_write,
        .endianness = DEVICE_LITTLE_ENDIAN,
        .impl.min_access_size = 2,
        .impl.max_access_size = 2,
    };
    static const MemoryRegionOps ops = {
        .read = sub_read, .write = sub_write,
        .endianness = DEVICE_NATIVE_ENDIAN,
    };
    SubSerial *s = g_new0(SubSerial, 1);
    Chardev *wire = qemu_chr_find("hu45-sub");
    s->irq = irq;
    s->event = timer_new_ns(QEMU_CLOCK_VIRTUAL, sub_event, s);
    s->clock = timer_new_ns(QEMU_CLOCK_VIRTUAL, sub_poll, s);
    if (wire) {
        qemu_chr_fe_init(&s->wire, wire, &error_fatal);
        qemu_chr_fe_set_handlers(&s->wire, sub_room, sub_receive,
                                 NULL, NULL, s, NULL, true);
    }
    memory_region_init_io(&s->regs, OBJECT(m), &ops, s, "hu45-sub", 0x40);
    memory_region_add_subregion(get_system_memory(), 0xffe47000, &s->regs);
    memory_region_init_io(&s->ipc, OBJECT(m), &ipc_ops, s, "hu45-ipc", sizeof(s->mailbox));
    memory_region_add_subregion(get_system_memory(), 0x18400000, &s->ipc);
}

/* Channel zero moves 32-byte blocks between the SD data FIFO and MAIN.
 * Complete synchronously. The CE DMA driver handles the completion IRQ. */
#define SD_FIFO 0x1a000820
typedef struct {
    MemoryRegion regs;
    qemu_irq irq;
    uint32_t values[0x420 / 4];
} CeDma;

static uint64_t dma_read(void *opaque, hwaddr off, unsigned size)
{
    CeDma *s = opaque;
    return s->values[off / 4];
}

static void dma_write(void *opaque, hwaddr off, uint64_t val, unsigned size)
{
    CeDma *s = opaque;
    uint32_t *r = s->values;
    if (off == 0x414) {
        r[0x410 / 4] &= ~val;
    } else {
        r[off / 4] = val;
    }
    if (off == 0x2c && (val & 1)) {
        bool read = r[0] == SD_FIFO;
        uint32_t mem = read ? r[1] : r[0];
        /* BLD uses up to 16 MiB per command at 0x80013672. */
        if ((read || r[1] == SD_FIFO) && r[2] && r[2] <= 0x80000 &&
            mem >= 0x08000000 && mem <= 0x18000000 - 32 * r[2]) {
            for (unsigned i = 0; i < r[2] * 8; i++, mem += 4) {
                uint32_t v = address_space_ldl_le(&address_space_memory,
                    read ? SD_FIFO : mem, MEMTXATTRS_UNSPECIFIED, NULL);
                address_space_stl_le(&address_space_memory, read ? mem : SD_FIFO,
                                     v, MEMTXATTRS_UNSPECIFIED, NULL);
            }
            r[2] = 0;
            r[0x410 / 4] |= 1;
        }
    }
    qemu_set_irq(s->irq, r[0x410 / 4] & r[0x418 / 4] & 1);
}

static void ce_dma(MachineState *m, qemu_irq irq)
{
    static const MemoryRegionOps ops = {
        .read = dma_read, .write = dma_write,
        .endianness = DEVICE_NATIVE_ENDIAN,
    };
    CeDma *s = g_new0(CeDma, 1);
    s->irq = irq;
    memory_region_init_io(&s->regs, OBJECT(m), &ops, s, "ce-dma", sizeof(s->values));
    memory_region_add_subregion(get_system_memory(), 0xff801000, &s->regs);
}

/* wavedev2.dll sends navigation prompts to SSI0 through DMA channel 5.
 * The driver fills two banks and services SYSINTR 28 to refill each one.
 * MAIN 0x9370d0b4 acknowledges the channel before waking that thread.
 * The panel receives the interleaved little-endian s16 DMA pairs. */
#define SSI_MASK 0x80000
#define SSI_DMA_BIT (1u << 5)
typedef struct {
    MemoryRegion dma, serial, clock;
    CeMask mask;
    CharFrontend *panel;
    QEMUTimer *tick;
    uint32_t regs[0x818 / 4], mode, source;
    unsigned bank;
} CeSsi;

static unsigned ssi_rate(CeSsi *s)
{
    /* wavedev2 0xc0893008 selects 8.4672 or 12.288 MHz, then CKDV.
     * The SSI0 bus transfers one LR pair per 64 serial clocks. */
    static const unsigned divisor[] = { 1, 2, 4, 8, 16, 6, 12, 0 };
    unsigned div = divisor[(s->mode >> 4) & 7];
    unsigned hz = (s->source & 0x7000) == 0x1000 ? 8467200 : 12288000;
    return div ? hz / (64 * div) : 0;
}

static void ssi_arm(CeSsi *s)
{
    uint32_t *r = s->regs, *d = r + 0x140 / 4 + 3 * s->bank;
    unsigned rate = ssi_rate(s);
    bool pending = r[0x80c / 4] & SSI_DMA_BIT;
    ce_level(&s->mask, 0, pending && (r[0x814 / 4] & SSI_DMA_BIT));
    if (!(s->mode & 1) || !(r[0x16c / 4] & 1) || pending ||
        !rate || d[1] != 0xffe00008 || !d[2] || d[2] > 1024 ||
        d[0] < 0x08000000 || d[0] > 0x18000000 - 4 * d[2]) {
        timer_del(s->tick);
    } else if (!timer_pending(s->tick)) {
        timer_mod(s->tick, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) +
                  (int64_t)d[2] * NANOSECONDS_PER_SECOND / rate);
    }
}

static void ssi_send(CeSsi *s, uint32_t *packet, unsigned pairs)
{
    if (!s->panel || ssi_rate(s) != 22050 || !qemu_chr_fe_backend_connected(s->panel)) {
        return;
    }
    packet[0] = cpu_to_le32(0xfffffffd);
    packet[1] = cpu_to_le32(pairs);
    packet[2] = cpu_to_le32(22050);
    qemu_chr_fe_write_all(s->panel, (uint8_t *)packet, (3 + pairs) * sizeof(*packet));
}

static void ssi_tick(void *opaque)
{
    CeSsi *s = opaque;
    uint32_t *d = s->regs + 0x140 / 4 + 3 * s->bank;
    uint32_t packet[3 + 1024], *pairs = packet + 3;
    if (address_space_read(&address_space_memory, d[0], MEMTXATTRS_UNSPECIFIED,
                           pairs, 4 * d[2]) != MEMTX_OK) {
        return;
    }
    if (qemu_log_separate()) {
        unsigned nonzero = 0, unequal = 0;
        for (unsigned i = 0; i < d[2]; i++) {
            nonzero += pairs[i] != 0;
            unequal += (pairs[i] >> 16) != (pairs[i] & 0xffff);
        }
        qemu_log("SSI0 bank=%u rate=%u pairs=%u nonzero=%u unequal=%u\n",
                 s->bank, ssi_rate(s), d[2], nonzero, unequal);
    }
    ssi_send(s, packet, d[2]);
    s->bank ^= 1;
    s->regs[0x80c / 4] |= SSI_DMA_BIT;
    ssi_arm(s);
}

static uint64_t ssi_dma_read(void *opaque, hwaddr off, unsigned size)
{
    CeSsi *s = opaque;
    return s->regs[off / 4];
}

static void ssi_dma_write(void *opaque, hwaddr off, uint64_t val, unsigned size)
{
    CeSsi *s = opaque;
    if (off == 0x810) {
        s->regs[0x80c / 4] &= ~val;
    } else if (off == 0x170) {
        s->regs[0x16c / 4] &= ~val;
        if (val & 1) {
            uint32_t end[3];
            ssi_send(s, end, 0);
            if (qemu_log_separate()) {
                qemu_log("SSI0 stopped\n");
            }
        }
    } else {
        s->regs[off / 4] = val;
        if (off == 0x16c) {
            s->bank = 0;
        }
    }
    ssi_arm(s);
}

static uint64_t ssi_read(void *opaque, hwaddr off, unsigned size)
{
    CeSsi *s = opaque;
    if (off == 0) {
        return s->mode;
    }
    return off == 4 && !(s->mode & 1) ? 0x02000001 : 0; /* idle */
}

static void ssi_write(void *opaque, hwaddr off, uint64_t val, unsigned size)
{
    CeSsi *s = opaque;
    if (!off) {
        s->mode = val;
        ssi_arm(s);
    }
}

static uint64_t ssi_clock_read(void *opaque, hwaddr off, unsigned size)
{
    return ((CeSsi *)opaque)->source;
}

static void ssi_clock_write(void *opaque, hwaddr off, uint64_t val, unsigned size)
{
    ((CeSsi *)opaque)->source = val;
}

static CeSsi *ce_ssi(MachineState *m, qemu_irq irq)
{
    static const MemoryRegionOps dma = {
        .read = ssi_dma_read, .write = ssi_dma_write, .endianness = DEVICE_NATIVE_ENDIAN,
    };
    static const MemoryRegionOps serial = {
        .read = ssi_read, .write = ssi_write, .endianness = DEVICE_NATIVE_ENDIAN,
    };
    static const MemoryRegionOps clock = {
        .read = ssi_clock_read, .write = ssi_clock_write, .endianness = DEVICE_NATIVE_ENDIAN,
    };
    CeSsi *s = g_new0(CeSsi, 1);
    s->mask.irq = irq;
    s->mask.masked = true;
    s->tick = timer_new_ns(QEMU_CLOCK_VIRTUAL, ssi_tick, s);
    memory_region_init_io(&s->dma, OBJECT(m), &dma, s, "hu45-audio-dma", sizeof(s->regs));
    memory_region_add_subregion(get_system_memory(), 0xffc08000, &s->dma);
    memory_region_init_io(&s->serial, OBJECT(m), &serial, s, "hu45-ssi0", 0x24);
    memory_region_add_subregion(get_system_memory(), 0xffe00000, &s->serial);
    memory_region_init_io(&s->clock, OBJECT(m), &clock, s, "hu45-ssi-clock", 4);
    memory_region_add_subregion(get_system_memory(), 0xffc8007c, &s->clock);
    return s;
}

/*
 * The MAIN ATA driver uses one 32-bit bus cycle per task-file register
 * and per 16-bit PIO word. QEMU handles the ATA protocol, including
 * IDENTIFY. The SH controller handles 28-bit READ and WRITE DMA.
 */
#define ATA_MASK 0x20
enum { ATA_READ_DMA = 0xc8, ATA_WRITE_DMA = 0xca };
typedef struct {
    MemoryRegion regs;
    MemoryRegion *task, *control;
    uint32_t data[64];
    bool masked, pending;
    uint8_t dma_command, dma_status;
    BlockBackend *blk;
    qemu_irq irq;
} CeAta;

static void ata_level(CeAta *s)
{
    if (s->irq) {
        qemu_set_irq(s->irq, !s->masked && s->pending);
    }
}

/* k.ata_hdd at 0xc06f5482 writes a physical address and byte count,
 * tagging the last address with bit zero. CE uses 4 KiB pages and
 * separate buffers for the first and last partial cache lines. */
static bool ata_transfer(CeAta *s)
{
    uint32_t *r = s->data;
    bool read = s->dma_command == ATA_READ_DMA;
    unsigned size = (r[2] ? r[2] : 256) * 512;
    unsigned done = 0;
    uint32_t lba = r[3] | (r[4] << 8) | (r[5] << 16) | ((r[6] & 15) << 24);
    uint32_t p = r[0x98 / 4];
    int64_t offset = (int64_t)lba * 512;

    /* Gather a complete command (at most 128 KiB) before writing any
     * sectors. A malformed tail must leave the entire disk unchanged. */
    g_autofree uint8_t *bytes = g_malloc(size);
    if (offset + size > blk_getlength(s->blk) ||
        (read && blk_pread(s->blk, offset, size, bytes, 0) < 0)) {
        return false;
    }
    for (int i = 0; i < 64; i++, p += 8) {
        if (p < 0x08000000 || p > 0x17fffff8 || (p & 3)) {
            return false;
        }
        uint32_t mem = address_space_ldl_le(&address_space_memory, p,
                                            MEMTXATTRS_UNSPECIFIED, NULL);
        uint32_t n = address_space_ldl_le(&address_space_memory, p + 4,
                                          MEMTXATTRS_UNSPECIFIED, NULL);
        bool end = mem & 1;
        mem &= ~1u;
        if (!n || n > size - done || n > 4096 ||
            mem < 0x08000000 || mem > 0x18000000 - n ||
            address_space_rw(&address_space_memory, mem, MEMTXATTRS_UNSPECIFIED,
                             bytes + done, n, read) != MEMTX_OK) {
            return false;
        }
        done += n;
        if (end) {
            return done == size &&
                   (read || blk_pwrite(s->blk, offset, size, bytes, 0) == 0);
        }
    }
    return false;
}

static uint64_t ata_read(void *opaque, hwaddr off, unsigned size)
{
    CeAta *s = opaque;
    uint64_t val = 0;
    if (off < 0x20 || off == 0x38) {
        memory_region_dispatch_read(off == 0x38 ? s->control : s->task,
                                    off == 0x38 ? 0 : off, &val,
                                    MO_LEUL, MEMTXATTRS_UNSPECIFIED);
        /* DMA commands finish here without passing through the PIO task file.
         * The preceding command's ERR bit no longer describes this transfer. */
        if (s->dma_status && (off == 0x1c || off == 0x38)) {
            return s->dma_status;
        }
        return val;
    }
    return s->data[off / 4];
}

static void ata_write(void *opaque, hwaddr off, uint64_t val, unsigned size)
{
    CeAta *s = opaque;
    if (off >= 8 && off <= 0x18) {
        s->data[off / 4] = (uint8_t)val;
    } else if (off == 0x84) {
        s->pending = false;
        ata_level(s);
    } else if (off == 0x80 && (val & 1)) {
        /* k.ata_hdd at 0xc06f55ce sets bit 2 only for reads. */
        uint8_t command = (val & 4) ? ATA_READ_DMA : ATA_WRITE_DMA;
        bool ok = s->dma_command == command && ata_transfer(s);
        s->dma_status = ok ? 0x50 : 0x51;
        s->dma_command = 0;
        s->data[0x84 / 4] = ok ? 0x10 : 0x14;
        s->pending = true;
        ata_level(s);
    } else if (off == 0x1c || (off == 0x38 && (val & 4))) {
        s->dma_status = 0;
        s->dma_command = 0;
        if (off == 0x1c && (val == ATA_READ_DMA || val == ATA_WRITE_DMA)) {
            s->dma_command = val;
            return; /* DMA start comes through the controller at +0x80. */
        }
    }
    if (off < 0x20 || off == 0x38) {
        memory_region_dispatch_write(off == 0x38 ? s->control : s->task,
                                     off == 0x38 ? 0 : off, val,
                                     MO_LEUL, MEMTXATTRS_UNSPECIFIED);
    } else {
        s->data[off / 4] = val;
    }
}

static void ata_irq(void *opaque, int n, int level)
{
    CeAta *s = opaque;
    if (level) {
        s->data[0x84 / 4] |= 0x10;
        s->pending = true;
        ata_level(s);
    }
}

static CeAta *ce_ata(MachineState *m, qemu_irq irq)
{
    static const MemoryRegionOps ops = {
        .read = ata_read, .write = ata_write,
        .endianness = DEVICE_NATIVE_ENDIAN,
        .valid = { .min_access_size = 4, .max_access_size = 4 },
    };
    DriveInfo *drive = drive_get(IF_IDE, 0, 0);
    CeAta *s = g_new0(CeAta, 1);
    if (!drive) {
        return s;
    }
    s->irq = irq;
    s->masked = true;
    s->blk = blk_by_legacy_dinfo(drive);
    DeviceState *dev = qdev_new("mmio-ide");
    SysBusDevice *bus = SYS_BUS_DEVICE(dev);
    sysbus_connect_irq(bus, 0, qemu_allocate_irq(ata_irq, s, 0));
    qdev_prop_set_uint32(dev, "shift", 2);
    sysbus_realize_and_unref(bus, &error_fatal);
    mmio_ide_init_drives(dev, drive, NULL);
    s->task = sysbus_mmio_get_region(bus, 0);
    s->control = sysbus_mmio_get_region(bus, 1);
    memory_region_init_io(&s->regs, OBJECT(m), &ops, s, "hu45-ata", sizeof(s->data));
    memory_region_add_subregion(get_system_memory(), 0xffc60100, &s->regs);
    return s;
}

/*
 * ECE DTD programs the drawing and display units through separate windows.
 * Its SYSINTR 24 and 25 handlers mask INTEVT 0x780 and 0x3e0 respectively.
 * Implement only command completion and vertical blank timing. Durations
 * are estimates. Scanout observes lists separately, without completing calls.
 */
typedef struct {
    MemoryRegion regs;
    qemu_irq irq;
    QEMUTimer *timer;
    uint32_t mask, status, enable;
    uint32_t data[0x1000 / 4];
    bool masked;
    CeAta *ata;
    CeMask *usb, *voice;
    CeMbx *gpu;
    CharFrontend *panel;
} CeDisplay;

#define DG_MASK 0x1000
#define DU_MASK 0x0001
#define DU_BLANK 0x0800

/* UINT32_MAX identifies an MBX scene with word and commit counts.
 * Other observer packets carry DG list, destination and pitch. A zero list
 * identifies a DU flip with priority and layer 1's back-buffer address.
 * Hold the drawing unit until scanout has read the DMA list out of shared
 * RAM. Completion and blank interrupts still follow virtual time. */
static void ce_scanout(CeDisplay *s, uint32_t list, uint32_t addr, uint32_t pitch)
{
    if (!s->panel || !qemu_chr_fe_backend_connected(s->panel)) {
        return;
    }
    uint32_t words[] = { cpu_to_le32(list), cpu_to_le32(addr), cpu_to_le32(pitch) };
    if (qemu_chr_fe_write_all(s->panel, (uint8_t *)words, sizeof(words)) == sizeof(words)
        && list) {
        uint8_t ack;
        qemu_chr_fe_read_all(s->panel, &ack, 1);
    }
}

static void ce_display_level(CeDisplay *s)
{
    qemu_set_irq(s->irq, !s->masked && (s->status & s->enable));
}

static void ce_display_event(void *opaque)
{
    CeDisplay *s = opaque;
    if (s->mask == DG_MASK) {
        s->data[0] &= ~1u;
        s->status |= 1;
    } else {
        s->status |= DU_BLANK;
        timer_mod(s->timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + NANOSECONDS_PER_SECOND / 60);
    }
    ce_display_level(s);
}

static uint64_t ce_display_read(void *opaque, hwaddr off, unsigned size)
{
    CeDisplay *s = opaque;
    if (off == (s->mask == DG_MASK ? 4 : 8)) {
        return s->status;
    }
    return s->data[off / 4];
}

static void ce_display_write(void *opaque, hwaddr off, uint64_t val, unsigned size)
{
    CeDisplay *s = opaque;
    bool dg = s->mask == DG_MASK;
    s->data[off / 4] = val;
    if (off == (dg ? 8 : 12)) {
        s->status &= ~val;
    } else if (off == (dg ? 12 : 16)) {
        s->enable = val;
        if (!dg) {
            if (val & DU_BLANK) {
                timer_mod(s->timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + NANOSECONDS_PER_SECOND / 60);
            } else {
                timer_del(s->timer);
            }
        }
    } else if (!dg && off == 0x200 && (val & 0x80)) {
        ce_scanout(s, 0, s->data[0x18 / 4], s->data[0x224 / 4]);
    } else if (dg && off == 0 && (val & 1)) {
        if (s->data[0x48 / 4]) {
            ce_scanout(s, s->data[0x48 / 4], s->data[0x50 / 4], s->data[0x5c / 4]);
        }
        timer_mod(s->timer, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + 100000);
    }
    ce_display_level(s);
}

/* MAIN registers event 28 at 0x9370b484. Its shared USB handler at
 * 0x9370cf50 selects SYSINTR 45 for EHCI and 44 for OHCI. Only the
 * high-speed port is populated, so the OHCI bit stays clear. */
#define USB_MASK 0x100

static uint64_t ce_usb_status(void *opaque, hwaddr off, unsigned size)
{
    CeMask *s = opaque;
    return s->high ? 2 : 0;
}

static CeMask *ce_usb(MachineState *m, qemu_irq irq)
{
    static const MemoryRegionOps ops = {
        .read = ce_usb_status, .endianness = DEVICE_NATIVE_ENDIAN,
        .valid = { .min_access_size = 4, .max_access_size = 4 },
    };
    if (!blk_by_name("stick")) {
        return NULL;
    }
    CeMask *s = g_new0(CeMask, 1);
    s->irq = irq;
    s->masked = true;
    memory_region_init_io(&s->regs, OBJECT(m), &ops, s, "hu45-usb-status", 4);
    memory_region_add_subregion(get_system_memory(), 0xff804058, &s->regs);
    sysbus_create_simple("platform-ehci-usb", 0x1fe70000,
                         qemu_allocate_irq(ce_level, s, 0));
    return s;
}

static uint64_t ce_display_mask_read(void *opaque, hwaddr off, unsigned size)
{
    CeDisplay *s = opaque;
    return (s->usb && s->usb->masked ? USB_MASK : 0) |
           (s->voice->masked ? SSI_MASK : 0) |
           (s->gpu->masked ? MBX_MASK : 0) |
           (s->ata->masked ? ATA_MASK : 0) |
           (s[0].masked ? DG_MASK : 0) | (s[1].masked ? DU_MASK : 0);
}

static void ce_display_mask_write(void *opaque, hwaddr off, uint64_t val, unsigned size)
{
    CeDisplay *s = opaque;
    if (val & MBX_MASK) {
        s->gpu->masked = off == 0;
        mbx_level(s->gpu);
    }
    if (s->usb && (val & USB_MASK)) {
        s->usb->masked = off == 0;
        ce_level(s->usb, 0, s->usb->high);
    }
    if (val & SSI_MASK) {
        s->voice->masked = off == 0;
        ce_level(s->voice, 0, s->voice->high);
    }
    if (val & ATA_MASK) {
        s->ata->masked = off == 0;
        ata_level(s->ata);
    }
    for (int i = 0; i < 2; i++) {
        if (val & s[i].mask) {
            s[i].masked = off == 0;
            ce_display_level(&s[i]);
        }
    }
}

static CharFrontend *ce_panel_init(MachineState *m, qemu_irq dg, qemu_irq du,
                          qemu_irq mbx, CeAta *ata, CeMask *usb, CeMask *voice)
{
    static const MemoryRegionOps ops = {
        .read = ce_display_read, .write = ce_display_write,
        .endianness = DEVICE_NATIVE_ENDIAN,
        .valid = { .min_access_size = 4, .max_access_size = 4 },
    };
    static const MemoryRegionOps mask_ops = {
        .read = ce_display_mask_read, .write = ce_display_mask_write,
        .endianness = DEVICE_NATIVE_ENDIAN,
        .valid = { .min_access_size = 4, .max_access_size = 4 },
    };
    CeDisplay *s = g_new0(CeDisplay, 2);
    s->ata = ata;
    s->usb = usb;
    s->voice = voice;
    Chardev *chr = qemu_chr_find("hu45-panel");
    if (chr) {
        s[0].panel = s[1].panel = g_new0(CharFrontend, 1);
        qemu_chr_fe_init(s->panel, chr, &error_fatal);
    }
    s->gpu = ce_graphics(m, s->panel, mbx);
    MemoryRegion *mask = g_new0(MemoryRegion, 1);
    for (int i = 0; i < 2; i++) {
        s[i].irq = i ? du : dg;
        s[i].mask = i ? DU_MASK : DG_MASK;
        s[i].masked = true;
        s[i].timer = timer_new_ns(QEMU_CLOCK_VIRTUAL, ce_display_event, &s[i]);
        memory_region_init_io(&s[i].regs, OBJECT(m), &ops, &s[i],
                              i ? "hu45-du" : "hu45-dg", sizeof(s[i].data));
        memory_region_add_subregion(get_system_memory(), i ? 0x1ff80000 : 0x1fe80000, &s[i].regs);
    }
    memory_region_init_io(mask, OBJECT(m), &mask_ops, s, "hu45-display-mask", 8);
    memory_region_add_subregion(get_system_memory(), 0xff804040, mask);
    return s->panel;
}

/* MAIN installs 0x9370cc58 in slot 36. It samples wheel pulses and
 * the gyro every 20 ms. SRD1: gets SYSINTR 34 after five records.
 * Model a stationary car. MAIN left-shifts raw counts by four. */
typedef struct {
    MemoryRegion regs;
    qemu_irq irq;
    QEMUTimer *timer;
    uint32_t control;
    bool pending;
} CeMotion;

static void motion_tick(void *opaque)
{
    CeMotion *s = opaque;
    s->pending = true;
    qemu_set_irq(s->irq, 1);
    timer_mod(s->timer, qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) + 20);
}

static uint64_t motion_read(void *opaque, hwaddr off, unsigned size)
{
    CeMotion *s = opaque;
    switch (off) {
    case 0: return s->control;
    case 4: return s->pending ? 0x1000 : 0;
    case 0x18: case 0x1c: return 0x800;
    case 0x48: case 0x4c: return 0x2000;
    default: return 0;
    }
}

static void motion_write(void *opaque, hwaddr off, uint64_t val, unsigned size)
{
    CeMotion *s = opaque;
    if (off == 0) {
        s->control = val;
        if (val & 1) {
            timer_mod(s->timer, qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) + 20);
            return;
        }
        timer_del(s->timer);
    } else if (off != 4 || !(val & 0x8000)) {
        return;
    }
    s->pending = false;
    qemu_set_irq(s->irq, 0);
}

static void ce_motion_init(MachineState *m, qemu_irq irq)
{
    static const MemoryRegionOps ops = {
        .read = motion_read, .write = motion_write,
        .endianness = DEVICE_NATIVE_ENDIAN,
        .valid = { .min_access_size = 4, .max_access_size = 4 },
    };
    CeMotion *s = g_new0(CeMotion, 1);
    s->irq = irq;
    s->timer = timer_new_ms(QEMU_CLOCK_VIRTUAL, motion_tick, s);
    memory_region_init_io(&s->regs, OBJECT(m), &ops, s, "hu45-motion", 0x80);
    memory_region_add_subregion(get_system_memory(), 0xffc58000, &s->regs);
}

/* SiRF tracker startup. Default to an empty sky. The SH driver
 * resets the part, checks revision 0x20, then clocks four 0xff bytes to
 * identify the front end. The subsequent two-byte 08 00 status transfer
 * must return 0x0d first for this revision (sirftrk.dll 0xc0779dc2).
 * A mismatch sets bit 7 in message 35 and triggers GPS recovery. */
typedef struct {
    MemoryRegion regs;
    uint16_t config, enable;
    uint32_t shift, reply;
    unsigned count, left;
    qemu_irq irq;
    QEMUTimer *timer;
    bool pending, acquire;
    double latitude, longitude;
    unsigned tick;
} CeTracker;

/* CE dispatches event 0xd60 to the handler at 0x9370d20c. Status
 * bit 6 requests SYSINTR 22 and write-one bit 1 acknowledges it.
 * At 0xc0776e9a the worker advances by 100 ms per event. */
#define TRACKER_PERIOD_MS 100
#define TRACKER_TICK 0x40

static uint32_t tracker_word(uint32_t data, unsigned prev)
{
    /* GPS LNAV parity includes the preceding word's D29 and D30. */
    static const uint32_t parity[6] = {0xbb1f3480, 0x5d8f9a40, 0xaec7cd00,
                                      0x5763e680, 0x6bb1f340, 0x8b7a89c0};
    uint32_t bits = data << 6 | prev << 30;
    uint32_t result = bits ^ ((prev & 1) ? 0x3fffffc0 : 0);
    for (unsigned i = 0; i < 6; i++) {
        result |= (__builtin_popcount(bits & parity[i]) & 1) << (5 - i);
    }
    return result;
}

/* GPS LNAV test constellation. Each channel follows a circular orbit
 * with a different epoch anomaly and node. No almanac, clock drift or
 * atmospheric corrections. The receiver is stationary on WGS84. */
#define GPS_RADIUS 26560000.0
#define GPS_EPOCH 162000
#define GPS_INCLINATION (55 * M_PI / 180)
#define GPS_EARTH_RATE 7.2921151467e-5
#define GPS_NODE_RATE (-22000)

/* Start two subframes before the reference epoch to allow initial
 * synchronization. At 0xc07784c8 the guest consumes five bits per tick. */
static unsigned tracker_bits(unsigned tick, double anomaly, double node)
{
    unsigned t = tick % 60;
    unsigned tow = (GPS_EPOCH / 6 - 2 + tick / 60) % 100800;
    unsigned sf = tow % 5 + 1;
    uint32_t data[10] = {0x8b0000, (((tow + 1) % 100800) << 7) | (sf << 2)};
    uint32_t root = llround(sqrt(GPS_RADIUS) * (1 << 19));
    uint32_t m = llround(anomaly / M_PI * 0x1p31);
    uint32_t omega = llround(node / M_PI * 0x1p31);
    uint32_t inc = llround(GPS_INCLINATION / M_PI * 0x1p31);

    switch (sf) {
    case 1:
        data[2] = ((2451 % 1024) << 14) | (1 << 12);
        data[7] = (1 << 16) | (GPS_EPOCH / 16);
        break;
    case 2:
        data[2] = 1 << 16;
        data[3] = m >> 24;
        data[4] = m & 0xffffff;
        data[7] = root >> 24;
        data[8] = root & 0xffffff;
        data[9] = (GPS_EPOCH / 16) << 8;
        break;
    case 3:
        data[2] = omega >> 24;
        data[3] = omega & 0xffffff;
        data[4] = inc >> 24;
        data[5] = inc & 0xffffff;
        data[8] = GPS_NODE_RATE & 0xffffff;
        data[9] = 1 << 16;
        break;
    default:
        data[2] = (1 << 22) | (63 << 16);
        break;
    }
    uint32_t word = 0;
    for (unsigned j = 0; j <= t / 6; j++) {
        unsigned prev = word & 3;
        /* Words 2 and 10 end in zero D29 and D30. */
        for (unsigned i = 0; i < 4; i++) {
            word = tracker_word(data[j] | i, prev);
            if ((j != 1 && j != 9) || !(word & 3)) {
                break;
            }
        }
    }
    return (word >> (25 - 5 * (t % 6))) & 31;
}

static double tracker_flight_ms(const CeTracker *s, double anomaly,
                                double node, double t)
{
    const double r = GPS_RADIUS;
    const double e2 = 0.00669437999014;
    double sin_lat = sin(s->latitude);
    double n = 6378137.0 / sqrt(1 - e2 * sin_lat * sin_lat);
    double xy = n * cos(s->latitude), z = n * (1 - e2) * sin_lat;
    double angle = anomaly + t * sqrt(3.986005e14 / (r * r * r));
    double lon = node + t * (GPS_NODE_RATE * M_PI / 0x1p43)
                 - GPS_EARTH_RATE * (GPS_EPOCH + t + 0.075) - s->longitude;
    double dot = cos(lon) * cos(angle) - sin(lon) * sin(angle) * cos(GPS_INCLINATION);
    double projection = xy * dot + z * sin(angle) * sin(GPS_INCLINATION);
    return sqrt(r * r + xy * xy + z * z - 2 * r * projection) / 299792.458;
}

/* The guest's nominal clock error at 0xc07c89f8 is 1/16368. Keep the
 * derivative and both phase accumulators on that same timebase. */
static unsigned tracker_sample(const CeTracker *s, unsigned channel, unsigned reg)
{
    unsigned tick = s->tick;
    /* Spread the 12 orbits across the receiver's local sky at the epoch. */
    double anomaly = ((int)(channel % 4) * 30 - 45) * M_PI / 180;
    anomaly += 1.15 * s->latitude;
    double span = 38 * M_PI / 180 + fabs(s->latitude) * 0.5;
    double node = ((int)(channel / 4) - 1) * span
                  - atan2(sin(anomaly) * cos(GPS_INCLINATION), cos(anomaly))
                  + GPS_EPOCH * GPS_EARTH_RATE + s->longitude;
    double t = tick * 0.1 - 12;
    double flight = tracker_flight_ms(s, anomaly, node, t);
    double drift = 1000.0 / 16368;
    double delay = 87 - flight - drift * t;
    unsigned count = (delay - floor(delay)) * 1023 * 65536;
    double rate = tracker_flight_ms(s, anomaly, node, t - 0.5)
                  - tracker_flight_ms(s, anomaly, node, t + 0.5) - drift;
    double delta = tracker_flight_ms(s, anomaly, node, 0) - flight - drift * t;
    uint32_t doppler = llround(rate * 1575420 * 1024 * 1024 / 1023);
    uint32_t carrier = llround(delta * 1575420 * 8192 * 1024 / 1023);
    switch (reg) {
    case 0x68: return ((20 - (int)floor(delay) % 20) % 20) << 11 | tracker_bits(tick, anomaly, node);
    case 0x6a: case 0x6c: return 5000;
    case 0x6e: return 0x800;
    case 0x70: return carrier & 0xffff;
    case 0x72: return carrier >> 16;
    case 0x74: return doppler & 0xffff;
    case 0x76: return doppler >> 16;
    case 0x78: return count & 0xffff;
    case 0x7a: return (count >> 16) << 6 | 0x1d;
    default: return 0;
    }
}

static void tracker_tick(void *opaque)
{
    CeTracker *s = opaque;
    s->tick++;
    s->pending = true;
    qemu_set_irq(s->irq, 1);
    timer_mod(s->timer, qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) + TRACKER_PERIOD_MS);
}

static uint64_t tracker_read(void *opaque, hwaddr off, unsigned size)
{
    CeTracker *s = opaque;
    /* The 12 channel bases at 0xc0771d60 skip page 0x8f. */
    unsigned page = off >> 8;
    if (s->acquire && page >= 0x85 && page <= 0x91 && page != 0x8f) {
        unsigned channel = page >= 0x90 ? page - 0x90 : page - 0x85 + 2;
        return tracker_sample(s, channel, off & 0xff);
    }
    switch (off) {
    case 0x2000: return 0x20;
    case 0x4008: {
        if (!s->left) {
            return 0;
        }
        return (s->reply >> (8 * --s->left)) & 0xff;
    }
    case 0x400c: return s->config;
    case 0x4010: return s->left != 0;
    case 0xa004: return s->enable;
    case 0xa010: return s->pending ? TRACKER_TICK : 0;
    default: return 0;
    }
}

static void tracker_write(void *opaque, hwaddr off, uint64_t val, unsigned size)
{
    CeTracker *s = opaque;
    switch (off) {
    case 0:
    case 0xa004:
        if (off == 0) {
            s->tick = 0;
            s->shift = 0;
            s->count = 0;
            s->left = 0;
            s->config = 0;
            val = 0;
        }
        s->enable = val;
        if (val & TRACKER_TICK) {
            timer_mod(s->timer, qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) + TRACKER_PERIOD_MS);
        } else {
            timer_del(s->timer);
            s->pending = false;
            qemu_set_irq(s->irq, 0);
        }
        break;
    case 0xa038:
        if (val & 2) {
            s->pending = false;
            qemu_set_irq(s->irq, 0);
        }
        break;
    case 0x4000:
    case 0x4004:
        s->shift = (s->shift << 8) | (val & 0xff);
        s->count++;
        if (off == 0x4004) {
            if (s->count == 4 && s->shift == UINT32_MAX) {
                s->reply = 0x06105000;
                s->left = 4;
            } else if (s->count == 2 && s->shift == 0x0800) {
                s->reply = 0x0d00;
                s->left = 2;
            } else {
                s->reply = 0;
                s->left = 1;
            }
            s->shift = 0;
            s->count = 0;
        }
        break;
    case 0x400c:
        s->config = val;
        break;
    }
}

static void ce_tracker_init(MachineState *m, qemu_irq irq)
{
    static const MemoryRegionOps ops = {
        .read = tracker_read, .write = tracker_write, .endianness = DEVICE_LITTLE_ENDIAN,
        .valid = { .min_access_size = 2, .max_access_size = 2 },
    };
    CeTracker *s = g_new0(CeTracker, 1);
    const char *position = g_getenv("HU45_GPS_POSITION");
    if (g_strcmp0(g_getenv("HU45_TEST_ACQUIRE"), "1") == 0) {
        s->acquire = true;
        s->longitude = 20 * M_PI / 180;
    } else if (position) {
        char *end;
        double lat = g_ascii_strtod(position, &end);
        if (end != position && *end == ',' && fabs(lat) <= 90) {
            const char *second = end + 1;
            double lon = g_ascii_strtod(second, &end);
            if (end != second && !*end && fabs(lon) <= 180) {
                s->latitude = lat * M_PI / 180;
                s->longitude = lon * M_PI / 180;
                s->acquire = true;
            }
        }
    }
    s->irq = irq;
    s->timer = timer_new_ms(QEMU_CLOCK_VIRTUAL, tracker_tick, s);
    memory_region_init_io(&s->regs, OBJECT(m), &ops, s, "hu45-tracker", 0xa040);
    memory_region_add_subregion(get_system_memory(), 0xffd00000, &s->regs);
}

static void ce_board_init(MachineState *m, uint32_t inputs, bool reset)
{
    enum { CE_TMU0 = 1, CE_SD, CE_SUB, CE_DMA, CE_DG, CE_DU, CE_ATA, CE_GPS, CE_USB, CE_MBX, CE_HPI,
           CE_MOTION, CE_SSI, CE_NR_IRQS };
    struct intc_vect vectors[] = {
        INTC_VECT(CE_TMU0, 0x400), INTC_VECT(CE_SD, 0x2c0),
        /* CE installs 0x9370cc1c in slot 8 and returns SYSINTR 36. */
        INTC_VECT(CE_HPI, 0x300),
        INTC_VECT(CE_SUB, 0x9a0), INTC_VECT(CE_DMA, 0x9e0),
        INTC_VECT(CE_DG, 0x780), INTC_VECT(CE_DU, 0x3e0), INTC_VECT(CE_ATA, 0x5e0),
        INTC_VECT(CE_GPS, 0xd60), INTC_VECT(CE_USB, 0x580), INTC_VECT(CE_MBX, 0x7a0),
        INTC_VECT(CE_MOTION, 0x680), INTC_VECT(CE_SSI, 0xc00),
    };
    struct intc_desc *intc = g_new0(struct intc_desc, 1);
    TCGCPUOps *ops = g_new(TCGCPUOps, 1);
    DeviceState *serial;

    cpu_create(m->cpu_type);
    ce_ram(m);
    ce_clock_devices(m);
    ce_nor_init(reset);
    if (reset) {
        ce_boot_devices(m);
    }
    ce_core_init(m);
    ce_gpio_init(m, 3, inputs, NULL);

    *ops = *first_cpu->cc->tcg_ops;
    ce_original_tb_state = ops->get_tb_cpu_state;
    ops->get_tb_cpu_state = ce_aligned_tb_state;
    ops->cpu_exec_interrupt = ce_interrupt;
    CPU_GET_CLASS(first_cpu)->tcg_ops = ops;
    sh_intc_init(get_system_memory(), intc, CE_NR_IRQS, NULL, 0, NULL, 0);
    sh_intc_register_sources(intc, _INTC_ARRAY(vectors), NULL, 0);
    cpu_env(first_cpu)->intc_handle = intc;

    sub_init(m, intc->irqs[CE_SUB]);
    ce_motion_init(m, intc->irqs[CE_MOTION]);
    ce_tracker_init(m, intc->irqs[CE_GPS]);
    ce_dma(m, intc->irqs[CE_DMA]);
    CeSsi *voice = ce_ssi(m, intc->irqs[CE_SSI]);
    CharFrontend *panel = ce_panel_init(m, intc->irqs[CE_DG], intc->irqs[CE_DU], intc->irqs[CE_MBX],
                  ce_ata(m, intc->irqs[CE_ATA]), ce_usb(m, intc->irqs[CE_USB]),
                  &voice->mask);
    voice->panel = panel;
    CeMask *mask = ce_mask_init(m, intc->irqs[CE_SD], intc->irqs[CE_HPI]);
    ce_hpi(m, qemu_allocate_irq(ce_level, &mask[1], 0), panel);
    ce_card(m, qemu_allocate_irq(ce_level, mask, 0));
    /* MAIN programs TCOR0=12498, prescaler /4 and advances CE time by
     * one millisecond per interrupt, implying a clock near 50 MHz. */
    tmu012_init(get_system_memory(), 0x1fd80000,
                TMU012_FEAT_TOCR | TMU012_FEAT_3CHAN | TMU012_FEAT_EXTCLK,
                50000000, intc->irqs[CE_TMU0], NULL, NULL, NULL);
    serial = qdev_new(TYPE_SH_SERIAL);
    serial->id = g_strdup("ce-scif");
    qdev_prop_set_uint8(serial, "features", SH_SERIAL_FEAT_SCIF);
    sysbus_realize_and_unref(SYS_BUS_DEVICE(serial), &error_fatal);
    sysbus_mmio_map(SYS_BUS_DEVICE(serial), 0, 0xffe42000);
}

static void ce_board(MachineState *m)
{
    ce_board_init(m, 1u << (119 - 96), false);
}

static void ce_low(MachineState *m)
{
    ce_board_init(m, 0, false);
}

static void ce_board_class(MachineClass *mc)
{
    mc->desc = "HU45 MAIN startup experiment";
    mc->init = ce_board;
    mc->max_cpus = 1;
    mc->default_ram_size = 256 * MiB;
    mc->default_ram_id = "ce.ram";
    mc->no_serial = mc->no_parallel = mc->no_floppy = mc->no_cdrom = 1;
}
DEFINE_MACHINE("hu45", ce_board_class)

static void ce_low_class(MachineClass *mc)
{
    ce_board_class(mc);
    mc->desc = "HU45 startup control with GPIO 119 low";
    mc->init = ce_low;
}
DEFINE_MACHINE("hu45-low", ce_low_class)

static void ce_reset_board(MachineState *m)
{
    ce_board_init(m, 1u << (119 - 96), true);
}

static void ce_reset_class(MachineClass *mc)
{
    ce_board_class(mc);
    mc->desc = "HU45 SH-4A reset from external NOR";
    mc->init = ce_reset_board;
}
DEFINE_MACHINE("hu45-reset", ce_reset_class)
