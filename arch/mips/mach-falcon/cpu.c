// SPDX-License-Identifier: GPL-2.0+

#include <init.h>
#include <stdio.h>
#include <asm/io.h>

#define FALCON_STATUS_CHIPID	0xbe80200c
#define FALCON_STATUS_CONFIG	0xbe802040
#define FALCON_SYS1_CPU0CC	0xbef00040

int print_cpuinfo(void)
{
	u32 chipid = readl((void __iomem *)FALCON_STATUS_CHIPID);
	u32 cfg = readl((void __iomem *)FALCON_STATUS_CONFIG);
	u32 cpu_mhz = (readl((void __iomem *)FALCON_SYS1_CPU0CC) & 1) ? 200 : 400;
	u32 ver = (chipid >> 28) & 0xf;
	char subtype = 'A' + ((cfg >> 24) & 0xf);
	u32 rev = ((cfg >> 22) & 0x3) + 1;

	printf("SoC:   Lantiq Falcon %c%u%u (CHIPID 0x%08x, CPU %u MHz)\n",
	       subtype, ver, rev, chipid, cpu_mhz);
	return 0;
}
