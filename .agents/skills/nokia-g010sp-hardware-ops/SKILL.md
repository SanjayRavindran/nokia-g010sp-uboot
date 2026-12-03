---
name: nokia-g010sp-hardware-ops
description: Safe UART (115200 8N1) and network/TFTP/YMODEM hardware operations, backup rules, RAM test-booting, and single-partition OpenWrt migration procedures for Nokia G-010S-P SFP ONT modules.
---

# Nokia G-010S-P Hardware Bring-Up, Safety & Flashing Runbook

Use this skill whenever interacting with a physical Nokia G-010S-P over UART (`COMx`, `115200 8N1`) or Ethernet/TFTP (`lct0` / media converter).

## 1. Non-Negotiable Hardware Safety Rules
1. **NEVER cross-flash `mtd1` (`uboot_env`) or overwrite `goi_config`:** Each SFP stick holds unique factory laser bias, modulation, and APD breakdown calibration in `goi_config`. Always verify Module #1 (`00:06:B5:XX:XX:01`) vs Module #2 (`00:06:B5:XX:XX:02`) before touching flash.
2. **Keep `mtd1` at `0x040000..0x0C0000` (512 KB):** Stock U-Boot (`env_relocate_spec` at `0xbf2106d0`) hardcodes primary env at `0x40000` and redundant env at `0x80000` (64 KB env inside 256 KB sectors).
3. **ALWAYS RAM-test & QEMU-verify before flashing:**
   - Test new kernels/images via `tftp 0x81000000 <initramfs-uImage>` (or `loady 0x81000000`) + `bootm 0x81000000`.
   - Test custom/chainloaded U-Boot builds linked for RAM (`0x81000000`) via `tftp 0x81000000 u-boot.bin` + `go 0x81000000`.
   - **NEVER** write `mtd0` (`0x000000..0x03FFFF`) without first passing the tightened cold-boot clock/PLL QEMU test on `<build-host>` (`qemu-system-mips -M lantiq-falcon`) AND having a verified 16 MiB backup plus BootROM recovery tooling ([`nokia-g010sp-bootrom-recovery`](../nokia-g010sp-bootrom-recovery/SKILL.md)) ready.
4. **Image Format Constraints on Stock U-Boot:**
   - Stock `bootm` ONLY supports legacy `uImage` (`0x27051956`, MIPS, Linux) with **`LZMA` (`comp=3`)** or uncompressed (`comp=0`). It rejects `gzip`, `bzip2`, `lzo`, and FIT (`FDT`) images.
   - Stock `do_bootm_linux` passes no DTB pointer, so modern Linux 6.x kernels must enable `CONFIG_MIPS_RAW_APPENDED_DTB=y` (`append-dtb | lzma | uImage lzma`).
   - Stock U-Boot has **no `httpd`** despite `boot_image_err` mentioning it; use UART `loady` or `tftpboot`.
5. **SGMII & Link Timing:** Standard 1 Gbps media converters require `sgmii_mode` unset (Mode 15 auto-detect) rather than `sgmii_mode=5` (2.5 Gbps). Linux `lct0` can take ~65–70 s to bring link up after boot.
6. **Dangerous Stock Environment Macros:** **NEVER** run `run reset_uboot_env` (`sf erase 40000 80000` wipes `goi_config`), and **NEVER** run stock `;`-chained `update_image0` / `save_uboot` over unreliable TFTP (semicolon chaining executes `sf erase` unconditionally even when `tftpboot` fails).

## 2. Initial Hardware Verification Sequence (Run First on Live UART)
On the USB-TTL UART adapter (`CH340 1a86:7523` or `FTDI FT232R` at `<uart-host>:/dev/ttyUSB0`, `115200 8N1`), stock U-Boot prints `Press SPACE to delay and Ctrl-C to abort autoboot in 5 seconds`. Send `SPACE` (`0x20`) + `Ctrl-C` (`0x03`) — not just `Enter` — to interrupt autoboot cleanly and reach `FALCON =>`, then run read-only diagnostics and save the output:
```text
version
chipinfo
bdinfo
ddrstatus
sf probe 0
printenv
help
```
Verify:
- `ethaddr` matches the target module (`00:06:B5:XX:XX:01` or `00:06:B5:XX:XX:02`).
- `goi_config` is intact before any `setenv` / `saveenv`.
- `sf probe 0` detects the 16 MB SPI NOR flash cleanly (live Module #2 reports `S25FL129P_64K`).
- If stock `192.168.1.10` conflicts on the LAN, override IP **in RAM only** (`ifconfig lct0 192.168.1.222 netmask 255.255.255.0 up` in Linux, or `setenv ipaddr 192.168.1.222` without `saveenv` in U-Boot) rather than writing flash.

## 3. Single-Partition Migration (Reclaiming `image1` -> 15,616 KB `firmware`)
Before flashing a single-partition OpenWrt image into `0x0C0000..0x1000000`:
1. **Verify kernel boots from RAM** with the single-partition `mtdparts`:
   ```text
   setenv bootargs "rootfstype=squashfs,jffs2 console=ttyLTQ0,115200 ethaddr=${ethaddr} machtype=${machtype} mem=63M vpe1_load_addr=0x83f00000 vpe1_mem=1M mtdparts=sflash:256k(uboot)ro,512k(uboot_env),15616k(firmware)"
   tftp 0x81000000 openwrt-initramfs-uImage
   bootm 0x81000000
   ```
2. **Update U-Boot environment** (raises `max_kernel_size` above stock 1.5 MB and moves `ram_addr` to `0x81000000`):
   ```text
   setenv ram_addr 81000000
   setenv max_kernel_size 400000
   setenv committed_image 0
   setenv image0_is_valid 1
   setenv image1_is_valid 0
   setenv addmtdparts0 'setenv mtdparts mtdparts=sflash:256k(uboot)ro,512k(uboot_env),15616k(firmware)'
   setenv bootcmd 'run boot_image0'
   setenv update_openwrt 'run update_image0 && setenv committed_image 0 && setenv image0_is_valid 1 && saveenv'
   saveenv
   ```
   *(Ensure `uImage` kernel size is strictly `< 0x400000` or adjust `max_kernel_size` accordingly, and match `firmware` vs `linux` partition naming across `mtdparts`, DTS, and OpenWrt `CONFIG_MTD_SPLIT_FIRMWARE_NAME`.)*
3. **Warning on OpenWrt 6.x Drivers:** Upstream OpenWrt `lantiq/falcon` does not ship Falcon GPE/SGMII Ethernet or GPON (`mod_onu`/`mod_optic`/`omcid`) drivers out-of-the-box; verify Ethernet/GPON driver integration in your OpenWrt build before relying on network access from Linux.

## 4. Recovery & Backup Reference
- **Full 16 MiB NOR backup & artifact extraction:** See [`nokia-g010sp-backup-extract`](../nokia-g010sp-backup-extract/SKILL.md), `backup_nor_flash.py`, and [`extract_stock_artifacts.py`](../../../tools/extract_stock_artifacts.py).
- **Zero-solder BootROM UART unbrick & SPI recovery runbook:** See [`nokia-g010sp-bootrom-recovery`](../nokia-g010sp-bootrom-recovery/SKILL.md), [`RECOVERY_AND_UNBRICK_GUIDE.md`](../../../docs/RECOVERY_AND_UNBRICK_GUIDE.md), and [`SPI_BODGE_WIRE_RECOVERY_AND_UBOOT_AUDIT.md`](../../../docs/SPI_BODGE_WIRE_RECOVERY_AND_UBOOT_AUDIT.md).
- **Recovery tools in [`tools/`](../../../tools):** [`uart_bootrom_recover.py`](../../../tools/uart_bootrom_recover.py) (BootROM `V1.1.4` Pin 4+5 XMODEM-CRC + `loady`), [`spi_flash_recover.py`](../../../tools/spi_flash_recover.py) (`flashrom` WSON-8 guard), `backup_nor_flash.py`, [`extract_stock_artifacts.py`](../../../tools/extract_stock_artifacts.py), `tools/uboot_manager.py`, `tools/serial_recovery_ymodem.py`, `tools/emergency_factory_restore.py`, and `tools/safe_flash_guard.py` *(dual-bank `image1` only — do NOT use after reclaiming `image1`)*.
- Full 16 MiB SPI recovery backups: `backup/full_flash_16MB.bin` / `backup_module2/full_flash_16MB.bin`.
