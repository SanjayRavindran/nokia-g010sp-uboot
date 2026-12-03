// SPDX-License-Identifier: GPL-2.0+

#include <command.h>
#include <stdio.h>
#include <asm/io.h>

#define FALCON_STATUS_BASE	0xbe802000
#define FALCON_STATUS_CHIPID	0xbe80200c
#define FALCON_STATUS_CHIPTYPE	0xbe802038
#define FALCON_STATUS_CONFIG	0xbe802040
#define FALCON_SYS1_CPU0CC	0xbef00040

#define FALCON_DDR_CTRL_BASE	0xbf701000

static int do_chipinfo(struct cmd_tbl *cmdtp, int flag, int argc,
		       char *const argv[])
{
	u32 status0 = readl((void __iomem *)FALCON_STATUS_BASE);
	u32 chipid = readl((void __iomem *)FALCON_STATUS_CHIPID);
	u32 chiptype = readl((void __iomem *)FALCON_STATUS_CHIPTYPE);
	u32 cfg = readl((void __iomem *)FALCON_STATUS_CONFIG);
	u32 cpu_mhz = (readl((void __iomem *)FALCON_SYS1_CPU0CC) & 1) ? 200 : 400;
	u32 ver = (chipid >> 28) & 0xf;
	char subtype = 'A' + ((cfg >> 24) & 0xf);
	u32 rev = ((cfg >> 22) & 0x3) + 1;

	printf("Chip:      FALCON (%c%u%u)\n", subtype, ver, rev);
	printf("CHIPID:    0x%08x\n", chipid);
	printf("CHIPTYPE:  0x%08x\n", chiptype);
	printf("CONFIG:    0x%08x\n", cfg);
	printf("STATUS0:   0x%08x\n", status0);
	printf("CPU Clock: %u MHz\n", cpu_mhz);
	return 0;
}

static int do_ddrstatus(struct cmd_tbl *cmdtp, int flag, int argc,
			char *const argv[])
{
	u32 stat = readl((void __iomem *)(FALCON_DDR_CTRL_BASE + 0x160));
	u32 slice0 = readl((void __iomem *)(FALCON_DDR_CTRL_BASE + 0x2f0));
	u32 slice1 = readl((void __iomem *)(FALCON_DDR_CTRL_BASE + 0x300));
	u32 active = readl((void __iomem *)(FALCON_DDR_CTRL_BASE + 0x140));
	u32 c1 = readl((void __iomem *)(FALCON_DDR_CTRL_BASE + 0x200)) & 0xffff;
	u32 c3 = readl((void __iomem *)(FALCON_DDR_CTRL_BASE + 0x210)) & 0xffff;
	u32 c4 = readl((void __iomem *)(FALCON_DDR_CTRL_BASE + 0x1f0)) & 0xffff;

	printf("DDR status (0xbf701160): 0x%08x\n", stat);
	printf("Slice 0: DLL %s (0x%08x)\n",
	       (slice0 & 1) ? "locked" : "unlocked", slice0);
	printf("Slice 1: DLL %s (0x%08x)\n",
	       (slice1 & 1) ? "locked" : "unlocked", slice1);
	printf("Port active mask: 0x%02x (P1=%u, P3=%u, P4=%u)\n",
	       active & 0x1f, c1, c3, c4);
	return 0;
}

U_BOOT_CMD(
	chipinfo, 1, 1, do_chipinfo,
	"print Lantiq Falcon chip identification and clock info",
	""
);

U_BOOT_CMD(
	ddrstatus, 1, 1, do_ddrstatus,
	"print Lantiq Falcon DDR controller DLL and port status",
	""
);
