// SPDX-License-Identifier: GPL-2.0+

#include <init.h>
#include <asm/global_data.h>
#include <linux/sizes.h>

DECLARE_GLOBAL_DATA_PTR;

int dram_init(void)
{
	/* Stock U-Boot already initialized 64 MiB DDR2; avoid probing over 0x81000000 */
	gd->ram_size = SZ_64M;
	return 0;
}
