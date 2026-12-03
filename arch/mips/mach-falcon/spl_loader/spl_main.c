// SPDX-License-Identifier: GPL-2.0+
/*
 * Lantiq Falcon Cold-Boot SPL (runs from internal SRAM at 0xBF201000).
 * 1:1 synced with stock U-Boot 2011.12 cold-boot init:
 *   board_early_init_f (SYS1, eFuse latch/fixup, DCDC_CORE) ->
 *   initdram (DCDC_DDR 1.8V, DDR2 controller & DLL lock, 64 MiB geometry) ->
 *   EBU-SF SPI read of LZMA uImage at 0x008000 -> CRC32 check -> LZMA -> jump 0x81000000.
 */

#include <linux/types.h>
#include <linux/stddef.h>
#include "LzmaDec.h"

#define REG32(addr) (*(volatile u32 *)(addr))
#define REG8(addr)  (*(volatile u8 *)(addr))

/* Early ASC0 UART */
#define ASC_TBUF_BYTE		0xbe100c23
#define ASC_FSTAT		0xbe100c48
#define ASC_FSTAT_TXFREE_MASK	0x3f000000

/* Status & Fuse Registers */
#define STATUS_BASE		0xbe802000
#define STATUS_CHIPID		0xbe80200c
#define STATUS_CHIPCONF		0xbe802010
#define STATUS_FUSE0		0xbe802038
#define STATUS_FUSE1		0xbe80203c
#define STATUS_CONFIG		0xbe802040
#define STATUS_FUSE3		0xbe802044

/* SYS1 Clock & Activation Control */
#define SYS1_CLKS		0xbef00000
#define SYS1_CLKEN		0xbef00004
#define SYS1_CLKCLR		0xbef00008
#define SYS1_ACTS		0xbef00020
#define SYS1_ACT		0xbef00024
#define SYS1_DEACT		0xbef00028
#define SYS1_REBOOT		0xbef0002c
#define SYS1_RBT_STAT		0xbef000d0
#define SYS1_RBT_CLR		0xbef000d8

/* DCDC Converters & DDR2 Controller */
#define DCDC_CORE_BASE		0xbe803000
#define DCDC_DDR_BASE		0xbe804000
#define DDR_CTRL_BASE		0xbf701000

/* EBU Serial Flash */
#define EBU_BUSRCON0		0xb8000010
#define EBU_BUSWCON0		0xb8000018
#define EBU_SFCON		0xb8000080
#define EBU_SFSTAT		0xb8000088
#define EBU_SFCMD		0xb800008c
#define EBU_SFADDR		0xb8000090
#define EBU_SFDATA		0xb8000094
#define EBU_SFIO		0xb8000098

#define SFCMD_READ		0x00300003U
#define SFCMD_KEEP_CS		0x00008000U
#define SFCMD_DLEN_SHIFT	9
#define SFSTAT_CMD_PEND		0x00400000U
#define SFSTAT_CMD_ERR		0x20000000U

#define UIMAGE_SPI_OFF		0x008000U
#define UIMAGE_MAGIC		0x27051956U
#define SCRATCH_COMP_ADDR	0x81800000U
#define LZMA_HEAP_ADDR		0x81c00000U

struct uimage_hdr {
	u32 ih_magic;
	u32 ih_hcrc;
	u32 ih_time;
	u32 ih_size;
	u32 ih_load;
	u32 ih_ep;
	u32 ih_dcrc;
	u8  ih_os;
	u8  ih_arch;
	u8  ih_type;
	u8  ih_comp;
	u8  ih_name[32];
};

void *memcpy(void *dst, const void *src, size_t n)
{
	u8 *d = dst;
	const u8 *s = src;
	while (n--)
		*d++ = *s++;
	return dst;
}

void *memset(void *dst, int c, size_t n)
{
	u8 *d = dst;
	while (n--)
		*d++ = (u8)c;
	return dst;
}

void schedule(void)
{
}

static void spl_putc(char c)
{
	while ((REG32(ASC_FSTAT) & ASC_FSTAT_TXFREE_MASK) == 0)
		;
	REG8(ASC_TBUF_BYTE) = (u8)c;
}

static void spl_puts(const char *s)
{
	while (*s) {
		if (*s == '\n')
			spl_putc('\r');
		spl_putc(*s++);
	}
}

static void spl_puthex(u32 v)
{
	static const char hex[] = "0123456789abcdef";
	int i;
	for (i = 28; i >= 0; i -= 4)
		spl_putc(hex[(v >> i) & 0xf]);
}

static u32 read_cp0_count(void)
{
	u32 val;
	__asm__ __volatile__("mfc0 %0, $9" : "=r"(val));
	return val;
}

static void spl_udelay(u32 us)
{
	u32 start = read_cp0_count();
	u32 ticks = us * 200U;
	u32 guard = 0;

	while ((u32)(read_cp0_count() - start) < ticks) {
		if (++guard > 20000000U)
			break;
	}
}

static int sys1_is_activated(u32 mask)
{
	if ((REG32(SYS1_CLKS) & mask) != mask)
		return 0;
	return (REG32(SYS1_ACTS) & mask) == mask;
}

static void sys1_activate(u32 mask)
{
	REG32(SYS1_CLKEN) = mask;
	REG32(SYS1_ACT) = mask;
	while ((REG32(SYS1_ACTS) & mask) != mask)
		;
}

static void sys1_deactivate(u32 mask)
{
	REG32(SYS1_CLKCLR) = mask;
	REG32(SYS1_DEACT) = mask;
	while ((REG32(SYS1_ACTS) & mask) != 0)
		;
}

static void sys1_clk_disable(u32 mask)
{
	REG32(SYS1_CLKCLR) = mask;
	while ((REG32(SYS1_CLKS) & mask) != 0)
		;
}

static void sys1_reboot(u32 mask)
{
	u32 active = mask & REG32(SYS1_ACTS);
	if (mask & ~active)
		sys1_activate(mask);
	REG32(SYS1_REBOOT) = active;
	while ((REG32(SYS1_ACTS) & mask) != mask)
		;
}

static u32 dcdc_wait_stable(u32 base)
{
	u32 max_d = REG32(base + 0x64) & 0xffU;
	u32 min_d = REG32(base + 0x68) & 0xffU;
	u8 hist[5] = { 0, 0, 0, 0, 0 };
	u32 outer, i;
	u32 avg5 = 0, min_v = 255, max_v = 0;

	if ((int)(max_d - min_d) < 40)
		return 0;

	for (outer = 0; outer < 20; outer++) {
		u32 sum100 = 0;
		u32 sum5 = 0;

		for (i = 0; i < 100; i++) {
			sum100 += REG32(base + 0x58) & 0xffU;
			spl_udelay(9);
		}
		for (i = 4; i > 0; i--)
			hist[i] = hist[i - 1];
		hist[0] = (u8)(sum100 / 100U);

		max_v = 0;
		min_v = 255;
		for (i = 0; i < 5; i++) {
			u32 v = hist[i];
			if (v > max_v)
				max_v = v;
			if (v < min_v)
				min_v = v;
			sum5 += v;
		}
		avg5 = sum5 / 5U;
		if ((max_v - avg5) < 3U && (avg5 - min_v) < 3U)
			break;
	}

	if (max_v < min_d + 5U || (int)(max_d - 5U) < (int)min_v)
		return 0;

	return avg5;
}

static void dcdc_core_set_voltage(u32 mv)
{
	u32 fuse3 = REG32(STATUS_FUSE3);
	s32 trim = (s8)(((fuse3 >> 11) & 0x1fU) << 3);
	u32 nominal = ((mv << 9) - 3000U) / 4000U;
	s32 reg_val = (trim / 8) + (s32)nominal;

	REG32(DCDC_CORE_BASE + 0x2c) = (u32)reg_val & 0xffU;
}

static void dcdc_core_disable(void)
{
	sys1_activate(0x100);
	REG32(DCDC_CORE_BASE + 0x48) = 0x78;
	REG32(DCDC_CORE_BASE + 0x40) = 0x78;
	sys1_clk_disable(0x100);
}

static int dcdc_core_init(u32 mv)
{
	u32 duty;

	if (!sys1_is_activated(0x100)) {
		sys1_activate(0x100);
		duty = dcdc_wait_stable(DCDC_CORE_BASE) & 0xffU;
		if (duty == 0) {
			dcdc_core_disable();
			return -1;
		}
		REG32(DCDC_CORE_BASE + 0x64) = (duty + 10U) & 0xffU;
		REG32(DCDC_CORE_BASE + 0x68) = (duty - 10U) & 0xffU;
		REG32(DCDC_CORE_BASE + 0x24) = duty;
		REG32(DCDC_CORE_BASE + 0x44) |= 0x30U;
		REG32(DCDC_CORE_BASE + 0x00) = 2;
		REG32(DCDC_CORE_BASE + 0x04) = 0x56;
		REG32(DCDC_CORE_BASE + 0x08) = 0xfb;
		REG32(DCDC_CORE_BASE + 0x0c) = 0x41;
		REG32(DCDC_CORE_BASE + 0x10) = 2;
		REG32(DCDC_CORE_BASE + 0x14) = 0x6c;
		(void)REG32(DCDC_CORE_BASE + 0x78);
		REG32(DCDC_CORE_BASE + 0x44) &= ~0x30U;
		spl_udelay(1000);
	} else {
		duty = dcdc_wait_stable(DCDC_CORE_BASE) & 0xffU;
		if (duty == 0) {
			dcdc_core_disable();
			return -1;
		}
	}

	if ((REG32(STATUS_CHIPID) >> 28) == 1 &&
	    (REG32(STATUS_CONFIG) & 0x03c00000U) == 0)
		REG32(DCDC_CORE_BASE + 0x18) |= 0x40U;

	REG32(DCDC_CORE_BASE + 0x20) = 0xf9;
	REG32(DCDC_CORE_BASE + 0x8c) = 0;
	spl_udelay(1000);

	REG32(DCDC_CORE_BASE + 0x64) = (duty + 40U) & 0xffU;
	REG32(DCDC_CORE_BASE + 0x68) = (duty - 30U) & 0xffU;
	REG32(DCDC_CORE_BASE + 0x6c) = (duty + 30U) & 0xffU;
	REG32(DCDC_CORE_BASE + 0x70) = (duty - 20U) & 0xffU;
	spl_udelay(1000);

	dcdc_core_set_voltage(mv);
	spl_udelay(1000);
	return 0;
}

static void board_early_init_spl(void)
{
	u32 f0, f1, f3, cfg, cconf, fmt, chip_ver;

	sys1_activate(0x80001010U);

	/* Stock fuse latch & sanitization (0xbf202e68..0xbf202f6c) */
	REG32(STATUS_FUSE0) &= 0x7fffffffU;
	f0 = REG32(STATUS_FUSE0) | 0x80000000U;
	f3 = REG32(STATUS_FUSE3);
	f1 = REG32(STATUS_FUSE1);
	cfg = REG32(STATUS_CONFIG);
	cconf = REG32(STATUS_CHIPCONF);
	fmt = f1 >> 29;

	if ((f0 & 0x000000ffU) == 0)
		f0 |= 0x00000080U;
	if ((f0 & 0x00003f00U) == 0)
		f0 |= 0x00002000U;
	if ((f0 & 0x000fc000U) == 0)
		f0 |= 0x00080000U;
	if ((f0 & 0x03f00000U) == 0)
		f0 |= 0x02000000U;
	if ((f3 & 0x000fffffU) == 0)
		f3 |= 0x00000020U;

	if (fmt == 0) {
		f0 = (f0 & 0xc3ffffffU) | 0x04000000U;
		f1 = 0x20044888U;
	} else if (fmt == 1) {
		s8 trim = (s8)(((f3 >> 11) & 0x1fU) << 3);
		if (trim < -7)
			f3 &= 0x000007ffU;
	}

	REG32(STATUS_FUSE0) = f0;
	REG32(STATUS_FUSE3) = f3;
	REG32(STATUS_FUSE1) = f1;
	REG32(STATUS_CONFIG) = cfg;
	REG32(STATUS_CHIPCONF) = cconf;

	chip_ver = REG32(STATUS_CHIPID) >> 28;
	dcdc_core_init(chip_ver == 1 ? 1050U : 1000U);

	REG32(SYS1_RBT_CLR) = REG32(SYS1_RBT_STAT);
}

static int dcdc_ddr_init(u32 mv)
{
	sys1_activate(0x200);
	REG32(DCDC_DDR_BASE + 0x48) = 0x78;
	REG32(DCDC_DDR_BASE + 0x4c) = 0x00;

	REG32(DCDC_DDR_BASE + 0x00) = 1;
	REG32(DCDC_DDR_BASE + 0x04) = 0x81;
	REG32(DCDC_DDR_BASE + 0x08) = 0xfc;
	REG32(DCDC_DDR_BASE + 0x0c) = 0xea;
	REG32(DCDC_DDR_BASE + 0x10) = 1;
	REG32(DCDC_DDR_BASE + 0x14) = 0x98;
	REG32(DCDC_DDR_BASE + 0x18) |= 0x40;
	REG32(DCDC_DDR_BASE + 0x1c) = 1;
	REG32(DCDC_DDR_BASE + 0x20) = 0xf9;
	REG32(DCDC_DDR_BASE + 0x24) = 0;
	REG32(DCDC_DDR_BASE + 0x28) = 0x10;
	REG32(DCDC_DDR_BASE + 0x2c) = (((mv / 10U) * 0x5000U + 0x1ee240U) / 32000U) & 0xff;
	REG32(DCDC_DDR_BASE + 0x30) = 0x8c;
	REG32(DCDC_DDR_BASE + 0x34) = 0x62;
	REG32(DCDC_DDR_BASE + 0x38) = 0x12;
	REG32(DCDC_DDR_BASE + 0x3c) = 0x77;
	REG32(DCDC_DDR_BASE + 0x58) = 0;
	REG32(DCDC_DDR_BASE + 0x5c) = 0x47;
	REG32(DCDC_DDR_BASE + 0x60) = 1;
	REG32(DCDC_DDR_BASE + 0x64) = 0xa0;
	REG32(DCDC_DDR_BASE + 0x68) = 7;
	REG32(DCDC_DDR_BASE + 0x6c) = 0x7e;
	REG32(DCDC_DDR_BASE + 0x70) = 0xac;
	REG32(DCDC_DDR_BASE + 0x74) = 0x40;
	REG32(DCDC_DDR_BASE + 0x7c) = 0x0f;
	REG32(DCDC_DDR_BASE + 0x84) = 0x51;
	REG32(DCDC_DDR_BASE + 0x88) = 0x80;
	REG32(DCDC_DDR_BASE + 0x8c) = 0;
	REG32(DCDC_DDR_BASE + 0x48) = 7;
	REG32(DCDC_DDR_BASE + 0x4c) = 3;

	if ((dcdc_wait_stable(DCDC_DDR_BASE) & 0xffU) == 0) {
		sys1_deactivate(0x200);
		return -1;
	}
	return 0;
}

static int ddr2_cold_init(void)
{
	if ((REG32(DDR_CTRL_BASE + 0x160) & 0x04000000) &&
	    (REG32(DDR_CTRL_BASE + 0x2f0) & 1) &&
	    (REG32(DDR_CTRL_BASE + 0x300) & 1)) {
		spl_puts("DDR2: already active\n");
		return 0;
	}

	dcdc_ddr_init(0x708);
	spl_udelay(100000);
	sys1_reboot(0x20);

	if ((REG32(DDR_CTRL_BASE + 0x240) >> 16) != 0x2042) {
		spl_puts("DDR2: bad ctrl id\n");
		return -1;
	}

	REG32(DDR_CTRL_BASE + 0x070) = 0x00000000;
	REG32(DDR_CTRL_BASE + 0x000) = 0x00000101;
	REG32(DDR_CTRL_BASE + 0x010) = 0x01000100;
	REG32(DDR_CTRL_BASE + 0x020) = 0x01010000;
	REG32(DDR_CTRL_BASE + 0x030) = 0x00000100;
	REG32(DDR_CTRL_BASE + 0x040) = 0x01000000;
	REG32(DDR_CTRL_BASE + 0x050) = 0x01000100;
	REG32(DDR_CTRL_BASE + 0x060) = 0x01000100;
	REG32(DDR_CTRL_BASE + 0x070) = 0x01010000;
	REG32(DDR_CTRL_BASE + 0x080) = 0x01000101;
	REG32(DDR_CTRL_BASE + 0x090) = 0x00000002;
	REG32(DDR_CTRL_BASE + 0x0a0) = 0x02000000;
	REG32(DDR_CTRL_BASE + 0x0b0) = 0x00000400;
	REG32(DDR_CTRL_BASE + 0x0c0) = 0x00030000;
	REG32(DDR_CTRL_BASE + 0x0d0) = 0x00000202;
	REG32(DDR_CTRL_BASE + 0x0e0) = 0x07080a0f;
	REG32(DDR_CTRL_BASE + 0x0f0) = 0x0002040f;
	REG32(DDR_CTRL_BASE + 0x100) = 0x00040000;
	REG32(DDR_CTRL_BASE + 0x110) = 0x00040102;
	REG32(DDR_CTRL_BASE + 0x120) = 0x03020002;
	REG32(DDR_CTRL_BASE + 0x130) = 0x16030302;
	REG32(DDR_CTRL_BASE + 0x140) = 0x07000712;
	REG32(DDR_CTRL_BASE + 0x150) = 0x040c020a;
	REG32(DDR_CTRL_BASE + 0x160) = 0x0000003f;
	REG32(DDR_CTRL_BASE + 0x170) = 0x09030000;
	REG32(DDR_CTRL_BASE + 0x180) = 0x00401503;
	REG32(DDR_CTRL_BASE + 0x190) = 0x00000040;
	REG32(DDR_CTRL_BASE + 0x1a0) = 0x00000000;
	REG32(DDR_CTRL_BASE + 0x1b0) = 0x06420000;
	REG32(DDR_CTRL_BASE + 0x1c0) = 0x00000642;
	REG32(DDR_CTRL_BASE + 0x1e0) = 0x00000618;
	REG32(DDR_CTRL_BASE + 0x1f0) = 0x01000100;
	REG32(DDR_CTRL_BASE + 0x200) = 0x00000064;
	REG32(DDR_CTRL_BASE + 0x210) = 0x00500100;
	REG32(DDR_CTRL_BASE + 0x220) = 0x000200c8;
	REG32(DDR_CTRL_BASE + 0x230) = 0x001c36a6;
	REG32(DDR_CTRL_BASE + 0x240) = 0x000000c8;
	REG32(DDR_CTRL_BASE + 0x250) = 0x00009c40;
	REG32(DDR_CTRL_BASE + 0x260) = 0x00000000;
	REG32(DDR_CTRL_BASE + 0x270) = 0x001a1c20;
	REG32(DDR_CTRL_BASE + 0x280) = 0x001a1c20;
	REG32(DDR_CTRL_BASE + 0x290) = 0x001a1c20;
	REG32(DDR_CTRL_BASE + 0x2a0) = 0x001a1c20;
	REG32(DDR_CTRL_BASE + 0x2b0) = 0x00555f04;
	REG32(DDR_CTRL_BASE + 0x2c0) = 0x00555f04;
	REG32(DDR_CTRL_BASE + 0x2d0) = 0x00555f04;
	REG32(DDR_CTRL_BASE + 0x2e0) = 0x00555f04;
	REG32(DDR_CTRL_BASE + 0x340) = 0x00001133;
	REG32(DDR_CTRL_BASE + 0x350) = 0xf3014b27;
	REG32(DDR_CTRL_BASE + 0x360) = 0xf3014b27;
	REG32(DDR_CTRL_BASE + 0x370) = 0xf3014b27;
	REG32(DDR_CTRL_BASE + 0x380) = 0xf3014b27;
	REG32(DDR_CTRL_BASE + 0x390) = 0x07800301;
	REG32(DDR_CTRL_BASE + 0x3a0) = 0x07800301;
	REG32(DDR_CTRL_BASE + 0x3b0) = 0x07800301;
	REG32(DDR_CTRL_BASE + 0x3c0) = 0x07800301;
	REG32(DDR_CTRL_BASE + 0x3d0) = 0x00000004;

	/* Trigger DDR2 initialization (set START bit 8) */
	REG32(DDR_CTRL_BASE + 0x070) |= 0x00000100U;

	while ((REG32(DDR_CTRL_BASE + 0x160) & 0x04000000) == 0)
		spl_udelay(100);
	while ((REG32(DDR_CTRL_BASE + 0x2f0) & REG32(DDR_CTRL_BASE + 0x300) & 1) == 0)
		spl_udelay(1);

	spl_udelay(1);
	REG32(0xbf700418) &= ~0x00010000U;

	/* Configure standard 64 MiB geometry (13 rows, 10 cols -> 0x02000401) */
	REG32(DDR_CTRL_BASE + 0x030) = (REG32(DDR_CTRL_BASE + 0x030) & ~1U);
	REG32(DDR_CTRL_BASE + 0x0b0) = (REG32(DDR_CTRL_BASE + 0x0b0) & 0xf8fffff8U) | 0x02000401U;

	REG32(0xa0000000) = 0x12345678U;
	REG32(0xa2000000) = 0x87654321U;
	if (REG32(0xa0000000) != 0x12345678U || REG32(0xa2000000) != 0x87654321U) {
		spl_puts("DDR2: verify failed\n");
		return -1;
	}

	spl_puts("DDR2: 64 MiB OK\n");
	return 0;
}

static void ebu_wait_ready(void)
{
	u32 stat;
	do {
		stat = REG32(EBU_SFSTAT);
		if (stat & SFSTAT_CMD_ERR)
			REG32(EBU_SFSTAT) = SFSTAT_CMD_ERR;
	} while (stat & SFSTAT_CMD_PEND);
}

static void ebu_sf_read(u32 flash_off, u8 *dst, u32 len)
{
	u32 cmd = SFCMD_READ;
	u32 rem = len;

	REG32(EBU_SFIO) = 0x0000000c;
	REG32(EBU_BUSRCON0) = 0xf0000000;
	REG32(EBU_BUSWCON0) = 0xf0000000;
	REG32(EBU_SFCON) = (REG32(EBU_SFCON) & ~0x0f000000U) | 0x03000000U;
	REG32(EBU_SFADDR) = flash_off & 0x00ffffffU;

	while (rem > 0) {
		u32 chunk = rem > 4 ? 4 : rem;
		u32 cur_cmd = cmd | (chunk << SFCMD_DLEN_SHIFT);
		u32 val, i;

		if (rem > chunk)
			cur_cmd |= SFCMD_KEEP_CS;

		REG32(EBU_SFCMD) = cur_cmd;
		cmd &= ~0x007f0000U; /* clear alen/dumlen after first word */
		ebu_wait_ready();

		val = REG32(EBU_SFDATA);
		for (i = 0; i < chunk; i++) {
			*dst++ = (u8)(val & 0xff);
			val >>= 8;
		}
		rem -= chunk;
	}
}

static u32 crc32_ieee(const u8 *buf, u32 len)
{
	u32 crc = 0xffffffffU;
	u32 i, bit;

	for (i = 0; i < len; i++) {
		crc ^= buf[i];
		for (bit = 0; bit < 8; bit++) {
			if (crc & 1)
				crc = (crc >> 1) ^ 0xedb88320U;
			else
				crc >>= 1;
		}
	}
	return crc ^ 0xffffffffU;
}

static u32 lzma_heap_ptr = LZMA_HEAP_ADDR;

static void *spl_sz_alloc(ISzAllocPtr p, size_t size)
{
	void *res = (void *)(unsigned long)lzma_heap_ptr;
	(void)p;
	lzma_heap_ptr = (lzma_heap_ptr + (u32)size + 15U) & ~15U;
	return res;
}

static void spl_sz_free(ISzAllocPtr p, void *addr)
{
	(void)p;
	(void)addr;
}

static void flush_dcache_inv_icache(u32 start, u32 len)
{
	u32 addr;
	u32 end = (start + len + 31U) & ~31U;

	for (addr = start & ~31U; addr < end; addr += 32U) {
		__asm__ __volatile__("cache 0x15, 0(%0)" :: "r"(addr));
		__asm__ __volatile__("cache 0x10, 0(%0)" :: "r"(addr));
	}
	__asm__ __volatile__("sync; ehb");
}

void spl_main(void)
{
	struct uimage_hdr hdr;
	const u8 *in;
	SizeT src_len, dst_len;
	ELzmaStatus status;
	ISzAlloc alloc;
	u32 calc_crc;
	int res;

	board_early_init_spl();

	spl_puts("\nFalcon SPL v2026.10 (cold-boot)\n");

	if (ddr2_cold_init() != 0)
		return;

	ebu_sf_read(UIMAGE_SPI_OFF, (u8 *)&hdr, sizeof(hdr));
	if (hdr.ih_magic != UIMAGE_MAGIC) {
		spl_puts("SPL: bad magic 0x");
		spl_puthex(hdr.ih_magic);
		spl_putc('\n');
		return;
	}

	in = (const u8 *)SCRATCH_COMP_ADDR;
	ebu_sf_read(UIMAGE_SPI_OFF + sizeof(hdr), (u8 *)in, hdr.ih_size);

	calc_crc = crc32_ieee(in, hdr.ih_size);
	if (calc_crc != hdr.ih_dcrc) {
		spl_puts("SPL: CRC mismatch 0x");
		spl_puthex(calc_crc);
		spl_putc('\n');
		return;
	}

	/* Standard LZMA alone header: 5-byte props + 8-byte LE outSize */
	src_len = hdr.ih_size - 13U;
	dst_len = (u32)in[5] | ((u32)in[6] << 8) | ((u32)in[7] << 16) | ((u32)in[8] << 24);
	alloc.Alloc = spl_sz_alloc;
	alloc.Free = spl_sz_free;

	res = LzmaDecode((Byte *)(unsigned long)hdr.ih_load, &dst_len,
			 in + 13, &src_len, in, 5,
			 LZMA_FINISH_END, &status, &alloc);
	if (res != SZ_OK) {
		spl_puts("SPL: LZMA err ");
		spl_puthex((u32)res);
		spl_putc('\n');
		return;
	}

	flush_dcache_inv_icache(hdr.ih_load, (u32)dst_len);
	spl_puts("SPL: Jumping to 0x");
	spl_puthex(hdr.ih_ep);
	spl_putc('\n');

	((void (*)(void))(unsigned long)hdr.ih_ep)();
}
