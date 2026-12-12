# Nokia G-010S-P Mainline U-Boot (`v2026.10`) & Recovery Suite

> [!IMPORTANT]
> **Flashing the unified 4-partition layout (U-Boot + OpenWrt 25.12.6)? Read [`docs/FLASHING_GUIDE.md`](docs/FLASHING_GUIDE.md) first.** **Back up the full 16 MiB flash and your unique `goi_config` calibration / MAC / serials BEFORE anything else.** These exist only on your stick and cannot be regenerated. Release `v2026.10-g010sp-r2` (4-partition) replaces the stock layout; `v2026.10-g010sp-r1` keeps the stock layout.

> [!CAUTION]
> ## ⚠️ Bricking & Hardware Damage Disclaimer
>
> **READ THIS BEFORE FLASHING ANYTHING TO YOUR MODULE.**
>
> 1. **Bootloader Flashing Can Brick Your Stick:** Writing a malformed or untested bootloader to `mtd0` (`0x000000..0x03FFFF`) will prevent the Nokia G-010S-P from booting. You assume **100% of the risk** for any hardware damage, bricking, or loss of optical link. This software and documentation are provided **"AS IS" without warranty of any kind** under the [GNU General Public License v2.0](LICENSE) (Sections 11 and 12).
> 2. **Protect Factory Optical Calibration (`mtd1` / `goi_config`):** Every Nokia G-010S-P contains module-specific laser bias, modulation, APD breakdown voltage, and RSSI calibration tables stored inside the U-Boot environment variable `goi_config` in `mtd1` (`0x040000..0x0BFFFF`).
>    - **NEVER** erase, overwrite, or cross-flash `mtd1` from another stick.
>    - **NEVER** run `run reset_uboot_env` (`sf erase 40000 80000` destroys factory `goi_config`).
>    - **NEVER** run stock `;`-chained TFTP macros (`run update_image0`, `run save_uboot`) over unreliable links (semicolon chaining runs `sf erase` unconditionally even if `tftpboot` fails).
> 3. **Mandatory Full Backup Before Any Write:** Dump all `16 MiB` of SPI flash (`mtd0..mtd5`) and record `ethaddr`, `nSerial`, and `goi_config` before touching `mtd0`.
> 4. **3.3 V Hardware Limit Only:** The `S25FL128S` SPI flash and `PEB98035` SoC are strictly `2.7 V – 3.6 V` (`3.3 V` nominal). Unmodified black CH341A programmers output **`5.0 V`** on I/O lines and can permanently destroy the chip — verify `<= 3.3 V` on every pin with a multimeter before connecting external SPI hardware.

> [!NOTE]
> ## 🤖 AI / LLM-Assisted Development Disclaimer
>
> **Large Language Models (LLMs / AI coding and reverse-engineering assistants)** were used extensively to help reverse-engineer Ghidra decompilation output, draft the U-Boot `v2026.10` drivers and SRAM SPL, build the tightened QEMU cold-boot clock-gating model, author Python backup/extraction/recovery tools, and write documentation and agent skills.
>
> All critical behaviors and release binaries were **empirically tested under human supervision** in tightened QEMU (`-M lantiq-falcon`) and on live Nokia G-010S-P silicon (see [`docs/TEST_RESULTS.md`](docs/TEST_RESULTS.md)). However, AI-assisted embedded firmware can contain subtle edge cases — **independently inspect code and verify checksums before flashing any hardware.**

---

## Overview

This repository publishes an open-source **Mainline U-Boot (`v2026.10`)** port, a custom **14 KiB cold-boot SRAM SPL**, **zero-solder Lantiq Falcon BootROM `V1.1.4` UART unbricking tools**, a **tightened cold-boot QEMU machine model**, **agent skill runbooks**, and hardware reverse-engineering documentation for the **Nokia / Alcatel-Lucent G-010S-P** GPON SFP ONT (`Lantiq Falcon PEB98035` A22, `400 MHz` MIPS32r2 BE).

Unlike chainloaded-only builds, this release **cold-boots directly from POR SPI flash (`mtd0`)** on real G-010S-P silicon, preserves stock `mtd1` redundant environment (`0x40000` / `0x80000`) and factory `goi_config` calibration untouched, and hands-free boots stock/OpenWrt firmware.

### Hardware Specifications

| Subsystem | Specification |
|---|---|
| **SoC** | Lantiq / Intel Falcon `PEB98035` (`A22`, `CHIPID 0x201b8083`, `400 MHz` MIPS 34Kc BE) |
| **Memory** | `64 MiB` DDR2 (`0x80000000..0x83FFFFFF`) |
| **SPI NOR Flash** | `16 MiB` Spansion `S25FL128S` (`WNG008` `6 × 8 mm` WSON-8 package) |
| **UART Console** | `ASC0` (`115200 8N1`, 3.3 V TTL via SFP Edge `Pin 2` TX / `Pin 7` RX / `Pin 10,14` GND) |
| **Network PHY / SerDes** | Lantiq GPE / EIM / SGMII SerDes (`1000Base-X` auto-detect / `2500Base-X`) |
| **Partition Layout (Stock Dual-Bank)** | `mtd0` `256 KiB` (`uboot`), `mtd1` `512 KiB` (`uboot_env`), `mtd2` `7424 KiB` (`linux`), `mtd5` `8192 KiB` (`image1`) |

---

## Cold-Boot Architecture & Root-Caused Hardware Fixes

Stock Nokia U-Boot (`2011.12`) is packed inside a **Lantiq Falcon BootROM `V1.1.4` TLV stream** loaded into internal SRAM (`0xBF201000`). To replace it cleanly with mainline U-Boot `v2026.10`:

1. **`falcon_spl.bin` (`~14.2 KiB` at `0xBF201000` via BootROM TLVs):** Performs cold POR `SYS1`/eFuse/DCDC (`DCDC_CORE` + `DCDC_DDR` 1.8 V) and DDR2 DLL slice calibration (matching stock Ghidra init sequences), reads the LZMA `uImage` at flash `0x008000`, verifies CRC32, decompresses mainline `u-boot.bin` to `0x81000000`, and jumps.
2. **Mainline U-Boot `v2026.10` (`FALCON-2026 =>`):** Full Driver Model (`DM`) support for `serial_lantiq_asc`, `falcon_spi`, and `falcon_eth`, stock-compatible redundant `mtd1` SPI environment, `chipinfo` & `ddrstatus` commands, and FIT/LZMA/GZIP `bootm` support.
3. **Three Cold-Boot Silicon Bugs Fixed (`u-boot-v2026.10-falcon`):**
   - `drivers/spi/falcon_spi.c`: Fixed `FALCON_SYS1_EBUCC` base address from `0xbd7000c4` (unclocked `SYS_GPE`) to **`0xbef000c4`** (`SYS1`), fixing the `Loading Environment from SPIFlash...` hang.
   - `drivers/net/falcon_eth.c`: Deferred `falcon_eth_write_hwaddr()` until `priv->gpe_init` is active in `falcon_eth_start()` so early MAC setup never touches unclocked EIM registers.
   - `drivers/net/falcon_eth.c`: Updated `sys_eth_activate()` mask from `0x400` to **`0x480`** so both `SGMII_MAC/MDIO` (`0x80`) and `SERDES` (`0x400`) are clocked on cold boot.

Both cold boot to `FALCON-2026 =>` (`dm tree` 5/5 drivers probed, `DDR2: 64 MiB OK`, `crc32=0xa14a9c9c`, `mtd1` `goi_config` intact) and hands-free OpenWrt kernel autoboot were verified on live G-010S-P hardware ([cold-boot log](docs/logs/mtd0_v2026_uart_recovery_coldboot_log.txt)) and under tightened clock/PLL-gating QEMU ([QEMU log](docs/logs/qemu_synthetic_full_test_log.txt)). See [`docs/TEST_RESULTS.md`](docs/TEST_RESULTS.md) for the complete 4-suite verification matrix.

---

## Repository Contents

| Path / Branch | Contents |
|---|---|
| `branch: main` (this tree) | Build scripts, U-Boot port patch & isolated source tree, backup/extraction/recovery tools, QEMU model, agent skills, test results, and hardware docs. |
| `branch: u-boot-v2026.10-falcon` | Full GPLv2+ U-Boot `v2026.10` Git tree (based on commit `55084065`) with the Nokia G-010S-P port committed cleanly. |
| [`BUILD.md`](BUILD.md) & [`scripts/build_uboot.sh`](scripts/build_uboot.sh) | Reproducible Ubuntu/Debian build recipe producing `mtd0_v2026.10_coldboot.bin`, RAM binary, and SPL. |
| [`uboot/`](uboot) | Git patch [`0001-falcon-nokia-g010sp-v2026.10.patch`](uboot/0001-falcon-nokia-g010sp-v2026.10.patch) and browsable copy of added Falcon/Nokia source files under [`uboot/src/`](uboot/src). |
| [`tools/`](tools) | [`backup_nor_flash.py`](tools/backup_nor_flash.py) (full 16 MiB SSH NOR backup & offline verifier), [`extract_stock_artifacts.py`](tools/extract_stock_artifacts.py) (`goi_config` CSVs, BootROM XMODEM payload, Ghidra ELF, kernels, SquashFS), [`uart_bootrom_recover.py`](tools/uart_bootrom_recover.py) (BootROM `V1.1.4` Pin 4+5 XMODEM-CRC + `loady`), [`spi_flash_recover.py`](tools/spi_flash_recover.py) (`flashrom` wrapper), [`build_falcon_mtd0.py`](tools/build_falcon_mtd0.py), and [`parse_falcon_uboot.py`](tools/parse_falcon_uboot.py). |
| [`qemu/`](qemu) | Tightened cold-boot POR clock/PLL-gating QEMU machine model ([`falcon.c`](qemu/falcon.c) and [`qemu/README.md`](qemu/README.md)). |
| [`.agents/skills/`](.agents/skills) | Agent skill runbooks: [`nokia-g010sp-backup-extract`](.agents/skills/nokia-g010sp-backup-extract/SKILL.md), [`nokia-g010sp-bootrom-recovery`](.agents/skills/nokia-g010sp-bootrom-recovery/SKILL.md), [`nokia-g010sp-hardware-ops`](.agents/skills/nokia-g010sp-hardware-ops/SKILL.md), and [`nokia-g010sp-uboot-re`](.agents/skills/nokia-g010sp-uboot-re/SKILL.md). |
| [`docs/`](docs) | [`TEST_RESULTS.md`](docs/TEST_RESULTS.md), [`BACKUP_AND_EXTRACTION_GUIDE.md`](docs/BACKUP_AND_EXTRACTION_GUIDE.md), [`RECOVERY_AND_UNBRICK_GUIDE.md`](docs/RECOVERY_AND_UNBRICK_GUIDE.md), [`SPI_BODGE_WIRE_RECOVERY_AND_UBOOT_AUDIT.md`](docs/SPI_BODGE_WIRE_RECOVERY_AND_UBOOT_AUDIT.md), [`UBOOT_ANALYSIS_AND_SINGLE_PARTITION_REPORT.md`](docs/UBOOT_ANALYSIS_AND_SINGLE_PARTITION_REPORT.md), [`HARDWARE_AND_ISP_NOTES.md`](docs/HARDWARE_AND_ISP_NOTES.md), and sanitized logs in [`docs/logs/`](docs/logs). |

---

## Step 0: Full 16 MiB NOR Backup & Stock Artifact Extraction

Before modifying your module, capture a complete `16,777,216`-byte SPI NOR dump and extract your stock BootROM recovery payload (`stock_bootrom_xmodem.bin`) and `goi_config` optical calibration CSVs (see [`docs/BACKUP_AND_EXTRACTION_GUIDE.md`](docs/BACKUP_AND_EXTRACTION_GUIDE.md)):

```bash
# 1. Full 16 MiB backup over live OpenWrt SSH (checks on-ONT md5sum & decodes goi_config)
python3 tools/backup_nor_flash.py --host 192.168.1.10 --out-dir ./my_stick_backup
python3 tools/backup_nor_flash.py --verify-existing ./my_stick_backup

# 2. Extract critical stock artifacts (BootROM XMODEM TLV payload, Ghidra ELF, calibration CSVs, kernels, SquashFS)
python3 tools/extract_stock_artifacts.py \
    --full-flash ./my_stick_backup/full_flash_16MB.bin \
    --out-dir ./extracted_artifacts
```

---

## Flashing & Zero-Solder Recovery Summary

1. **Test in Tightened QEMU First (Mandatory for Custom Builds):** See [`qemu/README.md`](qemu/README.md).
2. **Test in RAM First via Stock U-Boot (`FALCON =>`):**
   ```text
   loady 0x81000000          # upload u-boot-v2026.10-nokia-g010sp-ram.bin
   go 0x81000000
   ```
3. **Flash `mtd0` ONLY (`0x000000..0x03FFFF`) and Verify BEFORE `reset`:**
   ```text
   sf probe 0
   sf read 0x81700000 0x40000 0x10000
   crc32 0x81700000 0x10000            # record mtd1[0..64K] CRC32 before writing!
   loady 0x81400000                    # upload mtd0_v2026.10_coldboot.bin (262,144 B)
   crc32 0x81400000 0x40000            # must match expected release CRC32
   sf erase 0 40000
   sf write 0x81400000 0 40000
   sf read 0x81500000 0 40000
   crc32 0x81500000 0x40000            # must match mtd0 CRC32
   cmp.b 0x81400000 0x81500000 40000   # must report 262144 bytes were the same
   sf read 0x81780000 0x40000 0x10000
   crc32 0x81780000 0x10000            # MUST match pre-flash mtd1 CRC32!
   reset
   ```
4. **If `mtd0` Is Bricked / Hangs Before `FALCON =>` (Zero-Solder Recovery):**
   - Bridge `S25FL128S` **Pin 4 (`GND`, bottom-right) + Pin 5 (`SI/MOSI`, top-right)** with metal tweezers at 3.3 V power-on for ~2 s until UART prints `ROM: Boot? (0-9A-F<CR>)`.
   - **Release tweezers immediately**, then run [`tools/uart_bootrom_recover.py`](tools/uart_bootrom_recover.py) (requires your own backed-up stock `mtd0_uboot.bin` TLV payload to boot stock U-Boot in RAM over XMODEM-CRC, then flashes via `loady`).
   - Full instructions: [`docs/RECOVERY_AND_UNBRICK_GUIDE.md`](docs/RECOVERY_AND_UNBRICK_GUIDE.md).

---

## License & GPLv2+ Source Compliance

This project is distributed under the **GNU General Public License v2.0 or later (`GPL-2.0-or-later`)** — see [`LICENSE`](LICENSE) — matching upstream Das U-Boot (`COPYING`) and QEMU (`qemu/falcon.c`).

- Complete corresponding source code for all release binaries is published directly on the [`u-boot-v2026.10-falcon`](https://github.com/SanjayRavindran/nokia-g010sp-uboot/tree/u-boot-v2026.10-falcon) branch **and** as a self-contained source tarball (`u-boot-v2026.10-nokia-g010sp-complete-source.tar.xz`) attached to each GitHub Release.
- Stock vendor firmware dumps, proprietary datasheets, and module calibration backups are intentionally excluded.

---

## Boot guard and TFTP rescue (4-partition build)

`nokia_g010sp_4part_defconfig` counts failed boots in the U-Boot environment (`CONFIG_BOOTCOUNT_ENV`). After **3 boots that never reach a healthy OpenWrt** (the `gpon-bootguard` job clears the counter), U-Boot runs `rescue`: static IP (default `192.168.1.10`), TFTP server `192.168.1.100`, file `openwrt-lantiq-falcon-nokia_g-010s-p-initramfs-kernel.bin`, booted from RAM. If TFTP fails it stays at the U-Boot prompt and writes no flash. Firmware that does not arm the guard is never counted. Details, variables and operating commands: [`docs/BOOT_GUARD_TFTP_RESCUE.md`](docs/BOOT_GUARD_TFTP_RESCUE.md) and the skill in [`.agents/skills/nokia-g010sp-uboot-tftp-rescue`](.agents/skills/nokia-g010sp-uboot-tftp-rescue/SKILL.md).

> [!WARNING]
> This variant changes `mtd0`. It has been built and its rescue command tested in the U-Boot sandbox, but it has **not** been cold-boot tested in QEMU or on hardware. Do not flash it without UART access and a verified backup.
