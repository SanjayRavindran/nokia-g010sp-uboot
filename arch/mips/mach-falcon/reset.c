// SPDX-License-Identifier: GPL-2.0+

#include <asm/io.h>
#include <asm/reboot.h>

#define FALCON_SYS1_RBT	0xbef000c8

void _machine_restart(void)
{
	writel(1, (void __iomem *)FALCON_SYS1_RBT);
	while (1)
		;
}
