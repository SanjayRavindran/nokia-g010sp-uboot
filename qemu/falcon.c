/*
 * Lantiq Falcon (PEB98035) SoC emulation for Nokia G-010S-P U-Boot verification
 * Copyright (c) 2026 Contributors
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#include "qemu/osdep.h"
#include "qapi/error.h"
#include "exec/address-spaces.h"
#include "hw/boards.h"
#include "hw/loader.h"
#include "hw/clock.h"
#include "hw/mips/mips.h"
#include "hw/qdev-properties.h"
#include "hw/sysbus.h"
#include "chardev/char-fe.h"
#include "qemu/error-report.h"
#include "sysemu/block-backend.h"
#include "block/block-common.h"
#include "sysemu/blockdev.h"
#include "sysemu/reset.h"
#include "sysemu/runstate.h"
#include "sysemu/sysemu.h"
#include "cpu.h"

#define FALCON_RAM_SIZE   (64 * MiB)
#define FALCON_SRAM_SIZE  (256 * KiB)
#define FALCON_FLASH_SIZE (16 * MiB)

typedef struct FalconState {
    MIPSCPU *cpu;
    uint8_t *sram_ptr;
    uint8_t *flash_buf;
    BlockBackend *flash_blk;
    uint64_t boot_vector;

    /* ASC0 UART */
    CharBackend chr;
    uint8_t rx_fifo[64];
    int rx_head;
    int rx_tail;
    int rx_count;
    uint32_t asc_regs[0x40];

    /* EBU-SF SPI NOR */
    uint32_t ebu_regs[0x40];
    uint32_t sfaddr;
    uint32_t sfdata;
    bool cs_active;
    bool wren;
    uint8_t cmd_opc;
    uint32_t cmd_addr;
    uint32_t cmd_pos;

    /* DDR Controller, DCDC Core/DDR & Status */
    uint32_t ddr_ctrl[0x800];
    uint32_t dcdc_core[0x40];
    uint32_t dcdc_ddr[0x40];
    uint32_t status_regs[0x20];

    /* Clocks & Status */
    uint32_t sys1_clks;
    uint32_t sys1_acts;
    uint32_t sys1_infrac;
    uint32_t sys1_ebucc;
    uint32_t sys_gpe_clks;
    uint32_t sys_gpe_acts;
    uint32_t sys_eth_clks;
    uint32_t sys_eth_acts;
    uint32_t sys_eth_ext[0x40];

    /* Stub register arrays */
    uint32_t io1_stub[0x1000];
    uint32_t gpe_stub[0x40000];
    uint32_t ssb_ctrl[0x40];
} FalconState;

static void G_NORETURN falcon_bus_fault(FalconState *s, const char *op,
                                          uint32_t paddr, const char *reason)
{
    uint32_t pc = s && s->cpu ? (uint32_t)s->cpu->env.active_tc.PC : 0;
    error_report("FALCON BUS FAULT: %s 0x%08x (PC=0x%08x): %s",
                 op, paddr, pc, reason);
    cpu_abort(CPU(s->cpu), "FALCON BUS FAULT at 0x%08x (%s)", paddr, reason);
}

static void falcon_flash_sync(FalconState *s, uint32_t off, uint32_t len)
{
    if (s->flash_blk && off + len <= FALCON_FLASH_SIZE) {
        blk_pwrite(s->flash_blk, off, len, s->flash_buf + off, 0);
    }
}

static bool falcon_parse_bootrom_tlv(FalconState *s)
{
    uint32_t off = 0;
    bool got_exec = false;

    while (off + 12 <= 0x40000) {
        uint32_t tag = ldl_be_p(s->flash_buf + off);
        uint32_t len = ldl_le_p(s->flash_buf + off + 4);

        if (tag == 0xFFDD0022U) {
            /* REGCFG */
            if (len > 0x1000 || off + 8 + len > 0x40000) {
                break;
            }
            if (len >= 8) {
                uint32_t reg = ldl_le_p(s->flash_buf + off + 8);
                uint32_t val = ldl_le_p(s->flash_buf + off + 12);
                if (reg == 0xB8000084U) {
                    s->ebu_regs[0x84 >> 2] = val;
                }
            }
            off += 8 + len;
        } else if (tag == 0xFFAA0055U) {
            /* DATA */
            uint32_t dest, plen;
            if (len < 4 || off + 8 + len > 0x40000) {
                break;
            }
            dest = ldl_le_p(s->flash_buf + off + 8);
            plen = len - 4;
            if ((dest & 0x1FFFFFFFU) >= 0x1F200000U &&
                (dest & 0x1FFFFFFFU) + plen <= 0x1F200000U + FALCON_SRAM_SIZE) {
                uint32_t sram_off = (dest & 0x1FFFFFFFU) - 0x1F200000U;
                memcpy(s->sram_ptr + sram_off, s->flash_buf + off + 12, plen);
            }
            off += 8 + len;
        } else if (tag == 0xFF880077U) {
            /* EXEC */
            if (len < 4 || off + 12 > 0x40000) {
                break;
            }
            s->boot_vector = (uint64_t)(int64_t)(int32_t)ldl_le_p(s->flash_buf + off + 8);
            got_exec = true;
            break;
        } else {
            break;
        }
    }
    return got_exec;
}

static void falcon_reset(void *opaque)
{
    FalconState *s = opaque;
    if (s->flash_blk) {
        blk_flush(s->flash_blk);
    }
    CPUMIPSState *env = &s->cpu->env;
    const char *banner = "\r\nROM: V1.1.4\r\nROM: CFG 0x00000006\r\nROM: SFLASH-4\r\n";

    cpu_reset(CPU(s->cpu));

    memset(s->ddr_ctrl, 0, sizeof(s->ddr_ctrl));
    s->ddr_ctrl[0x1240 >> 2] = 0x204200c8U;
    /* At POR / SFLASH-4 cold boot: only base SYS1 domains (EBU/ASC0/SRAM/STATUS) are active;
     * DCDC_CORE (0x100), DCDC_DDR (0x200), DDR (0x20), GPE PLL (0x02000000), SYS_GPE, SYS_ETH are OFF. */
    s->sys1_clks = 0x80001010U;
    s->sys1_acts = 0x80001010U;
    s->sys1_infrac = 0x00006600U;
    s->sys1_ebucc = 0x00000000U;
    s->sys_gpe_clks = 0;
    s->sys_gpe_acts = 0;
    s->sys_eth_clks = 0;
    s->sys_eth_acts = 0;
    s->ssb_ctrl[0x08 >> 2] = 0x00210000U;

    memset(s->dcdc_core, 0, sizeof(s->dcdc_core));
    s->dcdc_core[0x64 >> 2] = 0xa0;
    s->dcdc_core[0x68 >> 2] = 0x07;
    memset(s->dcdc_ddr, 0, sizeof(s->dcdc_ddr));
    memset(s->status_regs, 0, sizeof(s->status_regs));
    s->status_regs[0x0c >> 2] = 0x201b8083U;
    s->status_regs[0x10 >> 2] = 0x9828f816U;
    s->status_regs[0x38 >> 2] = 0x8da7e180U;
    s->status_regs[0x3c >> 2] = 0x200a580fU;
    s->status_regs[0x40 >> 2] = 0x00400000U;
    s->status_regs[0x44 >> 2] = 0xd2d000a0U;

    s->rx_head = s->rx_tail = s->rx_count = 0;
    s->cs_active = false;
    s->wren = false;

    if (falcon_parse_bootrom_tlv(s)) {
        env->active_tc.PC = s->boot_vector;
    } else {
        error_report("falcon: invalid BootROM TLV in first 256 KB of flash");
        env->active_tc.PC = (target_long)(int32_t)0xBF201000U;
    }

    qemu_chr_fe_write_all(&s->chr, (const uint8_t *)banner, strlen(banner));
}

/* ASC0 UART (0x1E100C00) */
static int asc0_can_receive(void *opaque)
{
    FalconState *s = opaque;
    return sizeof(s->rx_fifo) - s->rx_count;
}

static void asc0_receive(void *opaque, const uint8_t *buf, int size)
{
    FalconState *s = opaque;
    for (int i = 0; i < size && s->rx_count < (int)sizeof(s->rx_fifo); i++) {
        s->rx_fifo[s->rx_tail] = buf[i];
        s->rx_tail = (s->rx_tail + 1) % (int)sizeof(s->rx_fifo);
        s->rx_count++;
    }
}

static uint64_t asc0_read(void *opaque, hwaddr addr, unsigned size)
{
    FalconState *s = opaque;

    if (addr == 0x27 || addr == 0x24) {
        uint8_t c = 0;
        if (s->rx_count > 0) {
            c = s->rx_fifo[s->rx_head];
            s->rx_head = (s->rx_head + 1) % (int)sizeof(s->rx_fifo);
            s->rx_count--;
        }
        return c;
    }
    if (addr == 0x48) {
        return 0x3f000000U | (uint32_t)(s->rx_count & 0x3f);
    }
    if (addr == 0x10) {
        return 0x00000001U;
    }
    if ((addr >> 2) < ARRAY_SIZE(s->asc_regs)) {
        return s->asc_regs[addr >> 2];
    }
    return 0;
}

static void asc0_write(void *opaque, hwaddr addr, uint64_t val, unsigned size)
{
    FalconState *s = opaque;

    if (addr == 0x23 || addr == 0x20) {
        uint8_t c = (uint8_t)(val & 0xff);
        qemu_chr_fe_write_all(&s->chr, &c, 1);
        return;
    }
    if ((addr >> 2) < ARRAY_SIZE(s->asc_regs)) {
        s->asc_regs[addr >> 2] = (uint32_t)val;
    }
}

static const MemoryRegionOps asc0_ops = {
    .read = asc0_read,
    .write = asc0_write,
    .endianness = DEVICE_BIG_ENDIAN,
    .valid = { .min_access_size = 1, .max_access_size = 4 },
    .impl = { .min_access_size = 1, .max_access_size = 4 },
};

/* EBU-SF SPI NOR Controller (0x18000000) */
static uint64_t ebu_read(void *opaque, hwaddr addr, unsigned size)
{
    FalconState *s = opaque;
    if (addr == 0x88) {
        return 0; /* not busy, no error */
    }
    if (addr == 0x90) {
        return s->sfaddr;
    }
    if (addr == 0x94) {
        return s->sfdata;
    }
    if ((addr >> 2) < ARRAY_SIZE(s->ebu_regs)) {
        return s->ebu_regs[addr >> 2];
    }
    return 0;
}

static void ebu_write(void *opaque, hwaddr addr, uint64_t val, unsigned size)
{
    FalconState *s = opaque;
    uint32_t w = (uint32_t)val;
    static const uint8_t rdid_id[6] = { 0x01, 0x20, 0x18, 0x4d, 0x01, 0x80 };

    if (addr == 0x88) {
        return;
    }
    if (addr == 0x90) {
        s->sfaddr = w;
        return;
    }
    if (addr == 0x94) {
        s->sfdata = w;
        return;
    }
    if (addr == 0x8c) {
        uint8_t opc = w & 0xff;
        bool dir_write = (w & 0x100) != 0;
        uint32_t dlen = (w >> 9) & 0x7;
        bool keep_cs = (w & 0x8000) != 0;

        if (!s->cs_active) {
            s->cs_active = true;
            s->cmd_opc = opc;
            s->cmd_addr = s->sfaddr & 0x00ffffffU;
            s->cmd_pos = 0;

            if (opc == 0x06) {
                s->wren = true;
            } else if (opc == 0x04) {
                s->wren = false;
            } else if (opc == 0xd8 && s->wren) {
                uint32_t sec = s->cmd_addr & ~0xffffU;
                memset(s->flash_buf + sec, 0xff, 0x10000);
                falcon_flash_sync(s, sec, 0x10000);
                s->wren = false;
            } else if (opc == 0x20 && s->wren) {
                uint32_t sec = s->cmd_addr & ~0xfffU;
                memset(s->flash_buf + sec, 0xff, 0x1000);
                falcon_flash_sync(s, sec, 0x1000);
                s->wren = false;
            }
        }

        if (dlen > 0 && dlen <= 4) {
            if (dir_write) {
                if (s->cmd_opc == 0x02 && s->wren) {
                    uint32_t start = (s->cmd_addr + s->cmd_pos) & 0x00ffffffU;
                    uint32_t tmp = s->sfdata;
                    for (uint32_t i = 0; i < dlen; i++) {
                        s->flash_buf[(start + i) & 0x00ffffffU] = (uint8_t)(tmp & 0xff);
                        tmp >>= 8;
                    }
                }
                s->cmd_pos += dlen;
            } else {
                uint32_t out = 0;
                for (uint32_t i = 0; i < dlen; i++) {
                    uint8_t b = 0xff;
                    if (s->cmd_opc == 0x9f) {
                        uint32_t idx = s->cmd_pos + i;
                        b = idx < sizeof(rdid_id) ? rdid_id[idx] : 0x00;
                    } else if (s->cmd_opc == 0x05) {
                        b = s->wren ? 0x02 : 0x00;
                    } else if (s->cmd_opc == 0x03 || s->cmd_opc == 0x0b) {
                        uint32_t foff = (s->cmd_addr + s->cmd_pos + i) & 0x00ffffffU;
                        b = s->flash_buf[foff];
                    } else if (s->cmd_opc == 0x35) {
                        b = 0x00;
                    }
                    out |= ((uint32_t)b) << (8 * i);
                }
                s->sfdata = out;
                s->cmd_pos += dlen;
            }
        }

        if (!keep_cs) {
            if (s->cmd_opc == 0x02) {
                if (s->wren && s->cmd_pos > 0) {
                    uint32_t base = s->cmd_addr & 0x00ffffffU;
                    uint32_t len = MIN(s->cmd_pos, 256U);
                    if (base + len <= FALCON_FLASH_SIZE) {
                        falcon_flash_sync(s, base, len);
                    }
                }
                s->wren = false;
            }
            s->cs_active = false;
        }
        return;
    }

    if ((addr >> 2) < ARRAY_SIZE(s->ebu_regs)) {
        s->ebu_regs[addr >> 2] = w;
    }
}

static const MemoryRegionOps ebu_ops = {
    .read = ebu_read,
    .write = ebu_write,
    .endianness = DEVICE_BIG_ENDIAN,
    .valid = { .min_access_size = 1, .max_access_size = 4 },
    .impl = { .min_access_size = 1, .max_access_size = 4 },
};

/* SYS1 (0x1EF00000) */
static uint64_t sys1_read(void *opaque, hwaddr addr, unsigned size)
{
    FalconState *s = opaque;
    switch (addr) {
    case 0x00: return s->sys1_clks;
    case 0x20: return s->sys1_acts;
    case 0x40: return 0x00000000; /* 400 MHz */
    case 0x60: return 0x00000004; /* SW reset cause */
    case 0x80: return 0xffff0103U;
    case 0xa0: return 0x00000006; /* Bootmode 0x06 SFLASH-4 */
    case 0xbc: return s->sys1_infrac;
    case 0xc4: return s->sys1_ebucc;
    case 0xd0: return 0; /* RBT_STAT */
    default:   return 0;
    }
}

static void sys1_write(void *opaque, hwaddr addr, uint64_t val, unsigned size)
{
    FalconState *s = opaque;
    uint32_t w = (uint32_t)val;
    switch (addr) {
    case 0x04: s->sys1_clks |= w; break;
    case 0x08: s->sys1_clks &= ~w; break;
    case 0x24: s->sys1_acts |= w; break;
    case 0x28: s->sys1_acts &= ~w; break;
    case 0x2c: s->sys1_acts |= w; break;
    case 0xbc: s->sys1_infrac = w; break;
    case 0xc4: s->sys1_ebucc = w; break;
    case 0xc8:
        if (w & 1) {
            qemu_system_reset_request(SHUTDOWN_CAUSE_GUEST_RESET);
        }
        break;
    case 0xd8: /* RBT_CLR */
        break;
    default:
        break;
    }
}

static const MemoryRegionOps sys1_ops = {
    .read = sys1_read,
    .write = sys1_write,
    .endianness = DEVICE_BIG_ENDIAN,
    .valid = { .min_access_size = 1, .max_access_size = 4 },
    .impl = { .min_access_size = 1, .max_access_size = 4 },
};

/* DDR Controller (0x1F700000..0x1F701FFF) */
static uint64_t ddr_ctrl_read(void *opaque, hwaddr addr, unsigned size)
{
    FalconState *s = opaque;
    if ((addr >> 2) < ARRAY_SIZE(s->ddr_ctrl)) {
        return s->ddr_ctrl[addr >> 2];
    }
    return 0;
}

static void ddr_ctrl_write(void *opaque, hwaddr addr, uint64_t val, unsigned size)
{
    FalconState *s = opaque;
    uint32_t w = (uint32_t)val;
    if ((addr >> 2) < ARRAY_SIZE(s->ddr_ctrl)) {
        if (addr == 0x1240) {
            w = (w & 0xffffU) | 0x20420000U;
        }
        s->ddr_ctrl[addr >> 2] = w;
        if (addr == 0x1070 && (w & 0x01010100U) == 0x01010100U) {
            s->ddr_ctrl[0x1160 >> 2] |= 0x04000000U;
            s->ddr_ctrl[0x1160 >> 2] |= 0x67000800U;
            s->ddr_ctrl[0x12f0 >> 2] = 0x99;
            s->ddr_ctrl[0x1300 >> 2] = 0x93;
        }
    }
}

static const MemoryRegionOps ddr_ctrl_ops = {
    .read = ddr_ctrl_read,
    .write = ddr_ctrl_write,
    .endianness = DEVICE_BIG_ENDIAN,
    .valid = { .min_access_size = 1, .max_access_size = 4 },
    .impl = { .min_access_size = 1, .max_access_size = 4 },
};

/* DCDC_DDR (0x1E804000) */
static uint64_t dcdc_ddr_read(void *opaque, hwaddr addr, unsigned size)
{
    FalconState *s = opaque;
    if (!(s->sys1_acts & 0x00000200U)) {
        falcon_bus_fault(s, "read", 0x1e804000U + (uint32_t)addr,
                         "DCDC_DDR accessed while SYS1_ACTS bit 9 (0x200) is inactive");
    }
    if (addr == 0x58) {
        return 0x50; /* Mid-window ADC value so stock DCDC loop converges cleanly */
    }
    if ((addr >> 2) < ARRAY_SIZE(s->dcdc_ddr)) {
        return s->dcdc_ddr[addr >> 2];
    }
    return 0;
}

static void dcdc_ddr_write(void *opaque, hwaddr addr, uint64_t val, unsigned size)
{
    FalconState *s = opaque;
    if (!(s->sys1_acts & 0x00000200U)) {
        falcon_bus_fault(s, "write", 0x1e804000U + (uint32_t)addr,
                         "DCDC_DDR accessed while SYS1_ACTS bit 9 (0x200) is inactive");
    }
    if ((addr >> 2) < ARRAY_SIZE(s->dcdc_ddr)) {
        s->dcdc_ddr[addr >> 2] = (uint32_t)val;
    }
}

static const MemoryRegionOps dcdc_ddr_ops = {
    .read = dcdc_ddr_read,
    .write = dcdc_ddr_write,
    .endianness = DEVICE_BIG_ENDIAN,
    .valid = { .min_access_size = 1, .max_access_size = 4 },
    .impl = { .min_access_size = 1, .max_access_size = 4 },
};

/* DCDC_CORE (0x1E803000) */
static uint64_t dcdc_core_read(void *opaque, hwaddr addr, unsigned size)
{
    FalconState *s = opaque;
    if (!(s->sys1_acts & 0x00000100U)) {
        falcon_bus_fault(s, "read", 0x1e803000U + (uint32_t)addr,
                         "DCDC_CORE accessed while SYS1_ACTS bit 8 (0x100) is inactive");
    }
    if (addr == 0x58) {
        return 0x50;
    }
    if ((addr >> 2) < ARRAY_SIZE(s->dcdc_core)) {
        return s->dcdc_core[addr >> 2];
    }
    return 0;
}

static void dcdc_core_write(void *opaque, hwaddr addr, uint64_t val, unsigned size)
{
    FalconState *s = opaque;
    if (!(s->sys1_acts & 0x00000100U)) {
        falcon_bus_fault(s, "write", 0x1e803000U + (uint32_t)addr,
                         "DCDC_CORE accessed while SYS1_ACTS bit 8 (0x100) is inactive");
    }
    if ((addr >> 2) < ARRAY_SIZE(s->dcdc_core)) {
        s->dcdc_core[addr >> 2] = (uint32_t)val;
    }
}

static const MemoryRegionOps dcdc_core_ops = {
    .read = dcdc_core_read,
    .write = dcdc_core_write,
    .endianness = DEVICE_BIG_ENDIAN,
    .valid = { .min_access_size = 1, .max_access_size = 4 },
    .impl = { .min_access_size = 1, .max_access_size = 4 },
};

/* STATUS (0x1E802000) */
static uint64_t status_read(void *opaque, hwaddr addr, unsigned size)
{
    FalconState *s = opaque;
    if ((addr >> 2) < ARRAY_SIZE(s->status_regs)) {
        return s->status_regs[addr >> 2];
    }
    return 0;
}

static void status_write(void *opaque, hwaddr addr, uint64_t val, unsigned size)
{
    FalconState *s = opaque;
    if ((addr >> 2) < ARRAY_SIZE(s->status_regs) && addr != 0x0c) {
        s->status_regs[addr >> 2] = (uint32_t)val;
    }
}

static const MemoryRegionOps status_ops = {
    .read = status_read,
    .write = status_write,
    .endianness = DEVICE_BIG_ENDIAN,
    .valid = { .min_access_size = 1, .max_access_size = 4 },
    .impl = { .min_access_size = 1, .max_access_size = 4 },
};

/* Generic 1E800000..1E803FFF stub (GPIO/pinmux/DCDC core) */
static uint64_t io1_read(void *opaque, hwaddr addr, unsigned size)
{
    FalconState *s = opaque;
    if ((addr >> 2) < ARRAY_SIZE(s->io1_stub)) {
        return s->io1_stub[addr >> 2];
    }
    return 0;
}

static void io1_write(void *opaque, hwaddr addr, uint64_t val, unsigned size)
{
    FalconState *s = opaque;
    if ((addr >> 2) < ARRAY_SIZE(s->io1_stub)) {
        s->io1_stub[addr >> 2] = (uint32_t)val;
    }
}

static const MemoryRegionOps io1_ops = {
    .read = io1_read,
    .write = io1_write,
    .endianness = DEVICE_BIG_ENDIAN,
    .valid = { .min_access_size = 1, .max_access_size = 4 },
    .impl = { .min_access_size = 1, .max_access_size = 4 },
};

/* SYS_GPE (0x1D700000) */
static uint64_t sys_gpe_read(void *opaque, hwaddr addr, unsigned size)
{
    FalconState *s = opaque;
    if (!(s->sys1_infrac & 0x02000000U)) {
        falcon_bus_fault(s, "read", 0x1d700000U + (uint32_t)addr,
                         "SYS_GPE accessed while GPE PLL (SYS1+0xbc bit 25) is OFF");
    }
    if (addr == 0x00) return s->sys_gpe_clks;
    if (addr == 0x20) return s->sys_gpe_acts;
    return 0;
}

static void sys_gpe_write(void *opaque, hwaddr addr, uint64_t val, unsigned size)
{
    FalconState *s = opaque;
    uint32_t w = (uint32_t)val;
    if (!(s->sys1_infrac & 0x02000000U)) {
        falcon_bus_fault(s, "write", 0x1d700000U + (uint32_t)addr,
                         "SYS_GPE accessed while GPE PLL (SYS1+0xbc bit 25) is OFF");
    }
    if (addr == 0x04) s->sys_gpe_clks |= w;
    else if (addr == 0x08) s->sys_gpe_clks &= ~w;
    else if (addr == 0x24 || addr == 0x2c) s->sys_gpe_acts |= w;
    else if (addr == 0x28) s->sys_gpe_acts &= ~w;
}

static const MemoryRegionOps sys_gpe_ops = {
    .read = sys_gpe_read,
    .write = sys_gpe_write,
    .endianness = DEVICE_BIG_ENDIAN,
    .valid = { .min_access_size = 1, .max_access_size = 4 },
    .impl = { .min_access_size = 1, .max_access_size = 4 },
};

/* SYS_ETH (0x1DB00000) */
static uint64_t sys_eth_read(void *opaque, hwaddr addr, unsigned size)
{
    FalconState *s = opaque;
    if (addr == 0x00) return s->sys_eth_clks;
    if (addr == 0x20) return s->sys_eth_acts;
    if ((addr >> 2) < ARRAY_SIZE(s->sys_eth_ext)) {
        return s->sys_eth_ext[addr >> 2];
    }
    return 0;
}

static void sys_eth_write(void *opaque, hwaddr addr, uint64_t val, unsigned size)
{
    FalconState *s = opaque;
    uint32_t w = (uint32_t)val;
    if (addr == 0x04) s->sys_eth_clks |= w;
    else if (addr == 0x08) s->sys_eth_clks &= ~w;
    else if (addr == 0x24 || addr == 0x2c) s->sys_eth_acts |= w;
    else if (addr == 0x28) s->sys_eth_acts &= ~w;
    else if ((addr >> 2) < ARRAY_SIZE(s->sys_eth_ext)) s->sys_eth_ext[addr >> 2] = w;
}

static const MemoryRegionOps sys_eth_ops = {
    .read = sys_eth_read,
    .write = sys_eth_write,
    .endianness = DEVICE_BIG_ENDIAN,
    .valid = { .min_access_size = 1, .max_access_size = 4 },
    .impl = { .min_access_size = 1, .max_access_size = 4 },
};

static void falcon_check_gpe_domain(FalconState *s, const char *op, hwaddr addr)
{
    uint32_t paddr = 0x1d400000U + (uint32_t)addr;
    if (addr < 0x200000U) {
        if (!(s->sys1_infrac & 0x02000000U)) {
            falcon_bus_fault(s, op, paddr, "GPE/EIM accessed while GPE PLL is OFF");
        }
        if ((s->sys_gpe_acts & 0x3101U) != 0x3101U) {
            falcon_bus_fault(s, op, paddr,
                             "GPE/EIM accessed while SYS_GPE_ACTS (0x3101) is inactive");
        }
    } else if (addr >= 0x400000U && addr < 0x408000U) {
        if (!(s->sys_eth_acts & 0x0080U)) {
            falcon_bus_fault(s, op, paddr,
                             "SGMII_MAC/MDIO accessed while SYS_ETH_ACTS bit 7 (0x80) is inactive");
        }
    } else if (addr >= 0x408000U) {
        if (!(s->sys_eth_acts & 0x0400U)) {
            falcon_bus_fault(s, op, paddr,
                             "SERDES accessed while SYS_ETH_ACTS bit 10 (0x400) is inactive");
        }
    } else {
        falcon_bus_fault(s, op, paddr, "Unmapped/unclocked GPE address");
    }
}

/* GPE/EIM/FSQM/IQM/SERDES stub (0x1D400000..0x1D80FFFF) */
static uint64_t gpe_read(void *opaque, hwaddr addr, unsigned size)
{
    FalconState *s = opaque;
    falcon_check_gpe_domain(s, "read", addr);
    if (addr == 0x408824) return 0x9;
    if (addr == 0x408828) return 0x41;
    if (addr == 0x40882c) return 0x1;
    if (addr == 0x40880c) return 0x1;
    if (addr == 0x160004) return 0x7fff; /* no free LSA if polled in stub */
    if ((addr >> 2) < ARRAY_SIZE(s->gpe_stub)) {
        return s->gpe_stub[addr >> 2];
    }
    return 0;
}

static void gpe_write(void *opaque, hwaddr addr, uint64_t val, unsigned size)
{
    FalconState *s = opaque;
    falcon_check_gpe_domain(s, "write", addr);
    if ((addr >> 2) < ARRAY_SIZE(s->gpe_stub)) {
        s->gpe_stub[addr >> 2] = (uint32_t)val;
    }
}

static const MemoryRegionOps gpe_ops = {
    .read = gpe_read,
    .write = gpe_write,
    .endianness = DEVICE_BIG_ENDIAN,
    .valid = { .min_access_size = 1, .max_access_size = 4 },
    .impl = { .min_access_size = 1, .max_access_size = 4 },
};

/* SSB_CTRL (0x1F080000) */
static uint64_t ssb_read(void *opaque, hwaddr addr, unsigned size)
{
    FalconState *s = opaque;
    if ((addr >> 2) < ARRAY_SIZE(s->ssb_ctrl)) {
        return s->ssb_ctrl[addr >> 2];
    }
    return 0;
}

static void ssb_write(void *opaque, hwaddr addr, uint64_t val, unsigned size)
{
    FalconState *s = opaque;
    if ((addr >> 2) < ARRAY_SIZE(s->ssb_ctrl)) {
        s->ssb_ctrl[addr >> 2] = (uint32_t)val;
    }
}

static const MemoryRegionOps ssb_ops = {
    .read = ssb_read,
    .write = ssb_write,
    .endianness = DEVICE_BIG_ENDIAN,
    .valid = { .min_access_size = 1, .max_access_size = 4 },
    .impl = { .min_access_size = 1, .max_access_size = 4 },
};

/* Strict Falcon MMIO catch-all (0x1D000000..0x1EFFFFFF) */
static uint64_t falcon_mmio_stub_read(void *opaque, hwaddr addr, unsigned size)
{
    FalconState *s = opaque;
    uint32_t paddr = 0x1d000000U + (uint32_t)addr;
    if ((paddr >= 0x1db01000U && paddr <= 0x1db02fffU) ||
        (paddr >= 0x1d810000U && paddr <= 0x1d8101ffU)) {
        if (!(s->sys_eth_acts & 0x330000U)) {
            falcon_bus_fault(s, "read", paddr, "GPIO0/2 or PADCTRL0/2 accessed while SYS_ETH_ACTS 0x330000 is inactive");
        }
        return 0;
    }
    if (paddr < 0x1e000000U) {
        falcon_bus_fault(s, "read", paddr, "Unmapped 0x1Dxxxxxx GPE/ETH MMIO access");
    }
    if (!((paddr >= 0x1e100000U && paddr <= 0x1e100fffU) ||
          (paddr >= 0x1e800000U && paddr <= 0x1e801fffU))) {
        error_report("FALCON WARN: unmapped MMIO read 0x%08x (PC=0x%08x)",
                     paddr, (uint32_t)s->cpu->env.active_tc.PC);
    }
    return 0;
}

static void falcon_mmio_stub_write(void *opaque, hwaddr addr, uint64_t val,
                                   unsigned size)
{
    FalconState *s = opaque;
    uint32_t paddr = 0x1d000000U + (uint32_t)addr;
    if ((paddr >= 0x1db01000U && paddr <= 0x1db02fffU) ||
        (paddr >= 0x1d810000U && paddr <= 0x1d8101ffU)) {
        if (!(s->sys_eth_acts & 0x330000U)) {
            falcon_bus_fault(s, "write", paddr, "GPIO0/2 or PADCTRL0/2 accessed while SYS_ETH_ACTS 0x330000 is inactive");
        }
        return;
    }
    if (paddr < 0x1e000000U) {
        falcon_bus_fault(s, "write", paddr, "Unmapped 0x1Dxxxxxx GPE/ETH MMIO access");
    }
    if (!((paddr >= 0x1e100000U && paddr <= 0x1e100fffU) ||
          (paddr >= 0x1e800000U && paddr <= 0x1e801fffU))) {
        error_report("FALCON WARN: unmapped MMIO write 0x%08x=0x%08x (PC=0x%08x)",
                     paddr, (uint32_t)val, (uint32_t)s->cpu->env.active_tc.PC);
    }
}

static const MemoryRegionOps falcon_mmio_stub_ops = {
    .read = falcon_mmio_stub_read,
    .write = falcon_mmio_stub_write,
    .endianness = DEVICE_BIG_ENDIAN,
    .valid = { .min_access_size = 1, .max_access_size = 4 },
    .impl = { .min_access_size = 1, .max_access_size = 4 },
};

static void mips_falcon_init(MachineState *machine)
{
    FalconState *s = g_new0(FalconState, 1);
    MemoryRegion *sysmem = get_system_memory();
    MemoryRegion *ram_alias = g_new(MemoryRegion, 1);
    MemoryRegion *sram = g_new(MemoryRegion, 1);
    MemoryRegion *asc0_mr = g_new(MemoryRegion, 1);
    MemoryRegion *ebu_mr = g_new(MemoryRegion, 1);
    MemoryRegion *sys1_mr = g_new(MemoryRegion, 1);
    MemoryRegion *ddr_mr = g_new(MemoryRegion, 1);
    MemoryRegion *dcdc_mr = g_new(MemoryRegion, 1);
    MemoryRegion *dcdc_core_mr = g_new(MemoryRegion, 1);
    MemoryRegion *status_mr = g_new(MemoryRegion, 1);
    MemoryRegion *io1_mr = g_new(MemoryRegion, 1);
    MemoryRegion *sys_gpe_mr = g_new(MemoryRegion, 1);
    MemoryRegion *sys_eth_mr = g_new(MemoryRegion, 1);
    MemoryRegion *gpe_mr = g_new(MemoryRegion, 1);
    MemoryRegion *ssb_mr = g_new(MemoryRegion, 1);
    MemoryRegion *mmio_stub_mr = g_new(MemoryRegion, 1);
    Clock *cpuclk;
    DriveInfo *dinfo;

    cpuclk = clock_new(OBJECT(machine), "cpu-refclk");
    clock_set_hz(cpuclk, 400000000);

    s->cpu = mips_cpu_create_with_clock(machine->cpu_type, cpuclk, TARGET_BIG_ENDIAN);
    cpu_mips_irq_init_cpu(s->cpu);
    cpu_mips_clock_init(s->cpu);

    /* 64 MiB DDR2 + 64 MiB alias so get_ram_size() probes exact 64 MiB */
    memory_region_add_subregion(sysmem, 0x00000000, machine->ram);
    memory_region_init_alias(ram_alias, NULL, "falcon.ram_alias",
                             machine->ram, 0, FALCON_RAM_SIZE);
    memory_region_add_subregion(sysmem, FALCON_RAM_SIZE, ram_alias);

    /* 256 KiB Internal SRAM (0x1F200000 -> KSEG1 0xBF200000) */
    memory_region_init_ram(sram, NULL, "falcon.sram", FALCON_SRAM_SIZE, &error_fatal);
    s->sram_ptr = memory_region_get_ram_ptr(sram);
    memory_region_add_subregion(sysmem, 0x1f200000, sram);

    /* 16 MiB SPI NOR backing store via -drive if=mtd */
    s->flash_buf = g_malloc(FALCON_FLASH_SIZE);
    memset(s->flash_buf, 0xff, FALCON_FLASH_SIZE);
    dinfo = drive_get(IF_MTD, 0, 0);
    if (dinfo) {
        uint64_t perm;
        s->flash_blk = blk_by_legacy_dinfo(dinfo);
        if (blk_attach_dev(s->flash_blk, DEVICE(s->cpu)) < 0) {
            error_report("falcon: failed attaching MTD drive");
            exit(1);
        }
        perm = BLK_PERM_CONSISTENT_READ |
               (blk_supports_write_perm(s->flash_blk) ? BLK_PERM_WRITE : 0);
        blk_set_perm(s->flash_blk, perm, BLK_PERM_ALL, &error_fatal);
        if (blk_pread(s->flash_blk, 0, FALCON_FLASH_SIZE, s->flash_buf, 0) < 0) {
            error_report("falcon: failed reading MTD drive");
            exit(1);
        }
    } else if (machine->firmware) {
        if (load_image_size(machine->firmware, s->flash_buf, FALCON_FLASH_SIZE) < 0) {
            error_report("falcon: failed loading firmware %s", machine->firmware);
            exit(1);
        }
    }

    /* MMIO Peripherals */
    if (serial_hd(0)) {
        qemu_chr_fe_init(&s->chr, serial_hd(0), &error_fatal);
        qemu_chr_fe_set_handlers(&s->chr, asc0_can_receive, asc0_receive,
                                 NULL, NULL, s, NULL, true);
    }
    memory_region_init_io(mmio_stub_mr, NULL, &falcon_mmio_stub_ops, s,
                          "falcon.mmio_stub", 0x02000000);
    memory_region_add_subregion_overlap(sysmem, 0x1d000000, mmio_stub_mr, 0);

    memory_region_init_io(asc0_mr, NULL, &asc0_ops, s, "falcon.asc0", 0x100);
    memory_region_add_subregion_overlap(sysmem, 0x1e100c00, asc0_mr, 1);

    memory_region_init_io(ebu_mr, NULL, &ebu_ops, s, "falcon.ebu_sf", 0x100);
    memory_region_add_subregion(sysmem, 0x18000000, ebu_mr);

    memory_region_init_io(sys1_mr, NULL, &sys1_ops, s, "falcon.sys1", 0x100);
    memory_region_add_subregion_overlap(sysmem, 0x1ef00000, sys1_mr, 1);

    memory_region_init_io(ddr_mr, NULL, &ddr_ctrl_ops, s, "falcon.ddr_ctrl", 0x2000);
    memory_region_add_subregion(sysmem, 0x1f700000, ddr_mr);

    /* 0x1E800000..0x1E803FFF stub base; STATUS (0x1E802000) & DCDC_DDR (0x1E804000) higher prio */
    memory_region_init_io(io1_mr, NULL, &io1_ops, s, "falcon.io1", 0x4000);
    memory_region_add_subregion_overlap(sysmem, 0x1e800000, io1_mr, 1);
    memory_region_init_io(status_mr, NULL, &status_ops, s, "falcon.status", 0x100);
    memory_region_add_subregion_overlap(sysmem, 0x1e802000, status_mr, 2);
    memory_region_init_io(dcdc_core_mr, NULL, &dcdc_core_ops, s, "falcon.dcdc_core", 0x100);
    memory_region_add_subregion_overlap(sysmem, 0x1e803000, dcdc_core_mr, 2);
    memory_region_init_io(dcdc_mr, NULL, &dcdc_ddr_ops, s, "falcon.dcdc_ddr", 0x100);
    memory_region_add_subregion_overlap(sysmem, 0x1e804000, dcdc_mr, 2);

    /* GPE/EIM/SERDES base; SYS_GPE (0x1D700000) and SYS_ETH (0x1DB00000) higher prio */
    memory_region_init_io(gpe_mr, NULL, &gpe_ops, s, "falcon.gpe_stub", 0x410000);
    memory_region_add_subregion_overlap(sysmem, 0x1d400000, gpe_mr, 1);
    memory_region_init_io(sys_gpe_mr, NULL, &sys_gpe_ops, s, "falcon.sys_gpe", 0x100);
    memory_region_add_subregion_overlap(sysmem, 0x1d700000, sys_gpe_mr, 2);
    memory_region_init_io(sys_eth_mr, NULL, &sys_eth_ops, s, "falcon.sys_eth", 0x100);
    memory_region_add_subregion_overlap(sysmem, 0x1db00000, sys_eth_mr, 2);

    memory_region_init_io(ssb_mr, NULL, &ssb_ops, s, "falcon.ssb_ctrl", 0x100);
    memory_region_add_subregion(sysmem, 0x1f080000, ssb_mr);

    qemu_register_reset(falcon_reset, s);
}

static void mips_falcon_machine_init(MachineClass *mc)
{
    mc->desc = "Lantiq Falcon (PEB98035) / Nokia G-010S-P SFP ONT";
    mc->init = mips_falcon_init;
    mc->default_cpu_type = MIPS_CPU_TYPE_NAME("34Kf");
    mc->default_ram_id = "falcon.ddr2";
    mc->default_ram_size = FALCON_RAM_SIZE;
}

DEFINE_MACHINE("lantiq-falcon", mips_falcon_machine_init)
