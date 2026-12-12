// SPDX-License-Identifier: GPL-2.0+

#include <config.h>
#include <init.h>
#include <env.h>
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

/*
 * Defaults are applied at run time only when a variable is missing from the
 * stored environment, so sticks that already carry a saved env (stock layout
 * migration, older U-Boot) get the same behaviour without re-writing mtd1.
 *
 * Boot-failure policy (CONFIG_BOOTCOUNT_ENV): while "upgrade_available" is 1
 * U-Boot increments "bootcount" on every start. Linux resets it to 0 once it
 * is healthy. When bootcount > bootlimit (3) U-Boot runs altbootcmd, which is
 * "run rescue": bring up the network with static IPs and TFTP-boot an
 * initramfs image from ${serverip}; if that fails stay at the U-Boot prompt.
 * Firmware that never arms "upgrade_available" is never rescued, so older
 * images are unaffected.
 */
static void env_default(const char *name, const char *val)
{
	if (!env_get(name))
		env_set(name, val);
}

int board_late_init(void)
{
	gd->bd->bi_boot_params = CFG_SYS_SDRAM_BASE + 0x100;

	env_default("ipaddr", "192.168.1.10");
	env_default("netmask", "255.255.255.0");
	env_default("serverip", "192.168.1.100");
	env_default("netretry", "once");
	env_default("rescue_file",
		    "openwrt-lantiq-falcon-nokia_g-010s-p-initramfs-kernel.bin");
	env_default("bootlimit", "3");
	env_default("rescue",
		    "echo TFTP rescue: ip ${ipaddr} server ${serverip} file ${rescue_file}; "
		    "if tftpboot ${loadaddr} ${rescue_file}; then "
		    "setenv bootcount 0 && saveenv && bootm ${loadaddr}; "
		    "else echo TFTP rescue failed - staying in U-Boot; "
		    "echo fix network or server then run rescue, or run bootreset to retry the flash boot; fi");
	env_default("bootreset", "setenv bootcount 0 && saveenv");
	env_default("altbootcmd", "run rescue");
	return 0;
}
