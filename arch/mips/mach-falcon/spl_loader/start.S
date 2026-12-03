/* SPDX-License-Identifier: GPL-2.0+ */
	.section .text.entry, "ax"
	.globl _start
	.set noreorder

_start:
	/* Match stock _start (0xbf201490): clear WatchLo/Hi, Cause, update Status */
	mtc0	$zero, $18		/* CP0_WatchLo */
	mtc0	$zero, $19		/* CP0_WatchHi */
	mtc0	$zero, $13		/* CP0_Cause */
	mfc0	$t0, $12		/* CP0_Status */
	lui	$t1, 0x1000		/* keep CU0=1 */
	ori	$t1, $t1, 0x1f
	or	$t0, $t0, $t1
	xori	$t0, $t0, 0x1f		/* clear KSU/ERL/EXL/IE, preserve BEV */
	mtc0	$t0, $12
	ehb

	/* Match stock MIPS 34Kc Config7 ($16, 7) bit 2 */
	mfc0	$t0, $16, 7
	ori	$t0, $t0, 4
	mtc0	$t0, $16, 7
	ehb

	/* Reset Count and Compare */
	mtc0	$zero, $9
	mtc0	$zero, $11
	ehb

	/* Enable write-back KSEG0 cache (Config.K0 = 3) */
	mfc0	$t0, $16
	li	$t1, ~7
	and	$t0, $t0, $t1
	ori	$t0, $t0, 3
	mtc0	$t0, $16
	ehb

	/* Zero ALL I-cache and D-cache tag registers before Index Store Tag */
	mtc0	$zero, $28, 0		/* ITagLo */
	mtc0	$zero, $29, 0		/* ITagHi */
	mtc0	$zero, $28, 2		/* DTagLo */
	mtc0	$zero, $29, 2		/* DTagHi */
	ehb

	li	$t0, 0x80000000
	li	$t1, 0x80008000
1:
	cache	0x08, 0($t0)		/* Index_Store_Tag_I (32 KB) */
	cache	0x09, 0($t0)		/* Index_Store_Tag_D (32 KB) */
	addiu	$t0, $t0, 32
	bne	$t0, $t1, 1b
	nop
	sync
	ehb

	/* Clear BSS in SRAM */
	la	$t0, __bss_start
	la	$t1, __bss_end
2:
	beq	$t0, $t1, 3f
	nop
	sw	$zero, 0($t0)
	addiu	$t0, $t0, 4
	b	2b
	nop
3:
	/* Stack near top of 256 KB internal SRAM */
	li	$sp, 0xbf23f000
	jal	spl_main
	nop

halt:
	b	halt
	nop
