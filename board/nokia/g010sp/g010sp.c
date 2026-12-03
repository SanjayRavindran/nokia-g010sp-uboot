// SPDX-License-Identifier: GPL-2.0+

#include <config.h>
#include <init.h>
#include <stdio.h>
#include <asm/global_data.h>

DECLARE_GLOBAL_DATA_PTR;

int checkboard(void)
{
#ifdef CONFIG_CMD_SAVEENV
	puts("Board: Nokia G-010S-P SFP ONT\n");
#else
	puts("Board: Nokia G-010S-P SFP ONT (RAM chainload test, flash untouched)\n");
#endif
	return 0;
}

int board_late_init(void)
{
	gd->bd->bi_boot_params = CFG_SYS_SDRAM_BASE + 0x100;
	return 0;
}
