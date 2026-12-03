# Nokia G-010S-P U-Boot (`v2026.10`) Verification & Test Results

> [!NOTE]
> ## 🤖 AI / LLM-Assisted Development Disclaimer
>
> Large Language Models (LLMs / AI coding and reverse-engineering assistants) were used extensively during this project to assist with Ghidra decompilation synthesis, U-Boot `v2026.10` driver & SRAM SPL authoring, tightened QEMU SoC clock-gating modeling, Python backup/extraction/recovery tooling, documentation, and agent skill runbooks.
>
> All critical behaviors reported below were **empirically executed and verified under human supervision** in tightened QEMU and on live Nokia G-010S-P hardware. Nevertheless, LLM-assisted embedded firmware carries real hardware risk: **you must independently review source diffs, checksums, and commands before writing to flash**, back up your full `16 MiB` SPI NOR chip first, and assume full responsibility for any bricking or hardware damage.

---

## Executive Summary Matrix

| Suite | Target & Scope | Environment | Status | Evidence / Key Observations |
|---|---|---|---|---|
| **Suite 1A** | `tools/backup_nor_flash.py` (`--help`, `--dry-run`, `--verify-existing`) | Python 3 (Windows host) | **PASS** | Validated exact `16,777,216` B dump, `mtd0` TLV (`tlv_end=0x031730`), `mtd1` CRC32 (`0xb2c37f05`), `goi_config` decode (`3` files), and `20` `SHA256SUMS.txt` entries. |
| **Suite 1B** | `tools/extract_stock_artifacts.py` + `uart_bootrom_recover.py --dry-run` + `spi_flash_recover.py --dry-run` + `parse_falcon_uboot.py` | Python 3 (Windows host) | **PASS** | Split `16 MiB` backup into `stock_bootrom_xmodem.bin` (`202,544` B, `1,583` XMODEM blocks), Ghidra ELF (`206,740` B), `mtd1` env (`74` vars), `goi_config` CSVs, `bank0`/`bank1` `uImage`+`sqfs`, and redacted report. |
| **Suite 2A** | Reproducible build from upstream `55084065` + `0001-falcon-nokia-g010sp-v2026.10.patch` (`nokia_g010sp_defconfig`) | Ubuntu build host (`gcc 14.4.0`) | **PASS** | Clean build via `scripts/build_uboot.sh --clean`; produced `mtd0` (`262,144` B), `falcon_spl.bin` (`14,224` B, `crc32=0x7296525a`, `sha256=5375ea1d...`), `uImage` (`121,907` B payload). |
| **Suite 2B** | Reproducible build (`nokia_g010sp_ram_defconfig`) | Ubuntu build host (`gcc 14.4.0`) | **PASS** | Clean build via `scripts/build_uboot.sh --clean`; confirmed `CONFIG_CMD_SAVEENV` disabled in `.config`, `262,144` B image (`crc32=0x349c8fd0`). |
| **Suite 3A** | Negative regression test on pre-fix `mtd0` | Tightened QEMU (`-M lantiq-falcon`) | **PASS (Fault Caught)** | Old broken `mtd0` triggered immediate `FALCON BUS FAULT: read 0x1d7000c4 ... SYS_GPE accessed while GPE PLL (SYS1+0xbc bit 25) is OFF`. |
| **Suite 3B** | Release `mtd0_v2026.10_coldboot.bin` (`crc32=0xa14a9c9c`) + synthetic redundant `mtd1` (`00:06:B5:AA:BB:CC`) | Tightened QEMU (`-M lantiq-falcon`) | **PASS** | Cold POR -> SPL -> DDR2 `64 MiB OK` -> `Loading Environment from SPIFlash... OK` -> `dm tree` (5/5) -> `sf read` `crc32=a14a9c9c` -> `ping` (`SGMII 1000 Mbps FULL`) -> `saveenv` -> `reset` -> `qemu_test_ok=1` persisted. |
| **Suite 3C** | Patch-rebuilt `mtd0` (from Suite 2A) + synthetic redundant `mtd1` | Tightened QEMU (`-M lantiq-falcon`) | **PASS** | Passed identical full matrix (cold boot, SPL, SPI env, SGMII `ping`, `saveenv`, cold `reset` persistence) with zero `FALCON BUS FAULT`s. |
| **Suite 4** | Live Nokia G-010S-P Silicon (`PEB98035` A22 / `S25FL128S`) | Real SFP hardware (`115200 8N1` UART) | **PASS** | Zero-solder BootROM `V1.1.4` Pin 4+5 recovery (`1,583` XMODEM-CRC blocks) -> `loady` `mtd0` -> `cmp.b` `262144 bytes` identical -> dual cold boot to `FALCON-2026 =>` & OpenWrt `3.10.49` -> live `md5sum /dev/mtd0ro` = `cc8f62707fbbe9a8dcf28063d064628c` (`goi_config` `1091` B intact). |

---

## Detailed Test Evidence

### Suite 1 — Host Tooling, Full-NOR Verification & Stock Artifact Extraction
- **`tools/backup_nor_flash.py --verify-existing`:**
  - Verified a full `16,777,216`-byte (`16 MiB`) raw NOR backup (`mtd0 + mtd1 + mtd2 + mtd5 == full_flash_16MB.bin`), `mtd0` BootROM TLV (`tlv_end=0x031730`, `entry=0xbf201000`), `mtd1` dual-slot CRC32 (`primary=True, redundant=True`, `crc32=0xb2c37f05`), `goi_config` base64+gzip+tar unpacking (`3` files), and all `20` entries in `SHA256SUMS.txt`.
- **`tools/extract_stock_artifacts.py --full-flash ... --redact-report`:**
  - Extracted `stock_bootrom_xmodem.bin` (`202,544` B, `1,583` XMODEM-CRC blocks, `tlv_end=0x031730`), `stock_uboot_raw.bin` (`202,504` B @ `0xbf201000`), Ghidra-compatible ELF32 BE (`stock_uboot_bf201000.elf`), primary/redundant env (`74` vars), decoded `goi_config` calibration tables, and extracted stock dual-bank kernels (`bank0_kernel.uImage` `1,212,297` B, `bank1_kernel.uImage` `1,211,877` B) and SquashFS images (`bank0_rootfs.sqfs` `3,002,368` B, `bank1_rootfs.sqfs` `2,908,160` B).
  - Fed extracted `stock_bootrom_xmodem.bin` directly into `tools/uart_bootrom_recover.py --dry-run` against release `mtd0_v2026.10_coldboot.bin` (`exit 0`).
- **`tools/spi_flash_recover.py --dry-run` & `tools/parse_falcon_uboot.py`:**
  - Verified `256 KiB` TLV validation, isolated `-i mtd0` `flashrom` command construction, and `__u_boot_cmd` scanning (`59` commands, 28-byte stride at `0xbf22eabc..0xbf22f130`).

### Suite 2 — Clean Patch Application & Dual-Defconfig Reproducible Builds
Starting from clean upstream U-Boot commit `5508406582f6f7120dce0c4b3059819a41788db2` + `git am uboot/0001-falcon-nokia-g010sp-v2026.10.patch`, `scripts/build_uboot.sh` was executed with `--clean` for both defconfigs:
- **Production (`nokia_g010sp_defconfig`):**
  - `mtd0_v2026.10_coldboot.bin`: `262,144` B (`sha256=559677eeb8bf1454f20a577d0017e1926935791a84e7c19d8ceee2ccd55148c`)
  - `falcon_spl.bin`: `14,224` B (`sha256=5375ea1d9bd5425ca4e22dc961ad8a813cbc25fc2e9f41cbe5a55cd3a7ccf8cb`, deterministic match to release SPL)
- **RAM-Only (`nokia_g010sp_ram_defconfig`):**
  - Verified `CONFIG_CMD_SAVEENV` unset in `.config` (prevents accidental `mtd1` flash writes during RAM chainload tests).
  - `mtd0_v2026.10_coldboot.bin`: `262,144` B (`sha256=9f3f6f00d15ed924613edf849e2f7866e80e0f532ec1b7b87f26e0ba5dd9f5b7`, `crc32=0x349c8fd0`)

### Suite 3 — Tightened Clock/PLL-Gating QEMU Verification (`-M lantiq-falcon`)
Both the **Release binary (`mtd0_v2026.10_coldboot.bin`, `crc32=0xa14a9c9c`)** and the **Patch-rebuilt production binary (Suite 2A)** passed all checks against a synthetic `16 MiB` SPI image with big-endian redundant `mtd1` env (`mkenvimage -b -r -s 0x10000 -p 0xff`, placeholder MAC `00:06:B5:AA:BB:CC`):
- Cold POR -> `ROM: V1.1.4` -> `Falcon SPL v2026.10 (cold-boot)` -> `DDR2: 64 MiB OK` -> `SPL: Jumping to 0x81000000`
- `Loading Environment from SPIFlash... OK`
- `dm tree`: 5/5 devices probed (`serial_lantiq_asc`, `falcon_spi`, `jedec_spi_nor`, `falcon_eth`)
- `sf probe 0` + `sf read 0x81400000 0x0 0x40000` + `crc32` (`a14a9c9c` on release asset)
- `ping 192.168.1.100`: `SGMII: Link Speed is 1000 Mbps - FULL duplex connection` (verifies `SYS_GPE`, GPE PLL, EIM, `SGMII_MAC`, and `SERDES` clock gates active with zero `FALCON BUS FAULT`s)
- `setenv qemu_test_ok 1` -> `saveenv` -> `reset` -> cold reboot -> `printenv qemu_test_ok` returned `qemu_test_ok=1`!

Full sanitized QEMU log: [`logs/qemu_synthetic_full_test_log.txt`](logs/qemu_synthetic_full_test_log.txt) (and [`logs/qemu_strict_v2026_pass_log.txt`](logs/qemu_strict_v2026_pass_log.txt)).

### Suite 4 — Live Nokia G-010S-P Silicon Hardware Verification
- **Zero-Solder Recovery & Cold Boot (`mtd0` Only):**
  - Triggered `ROM: Boot? (0-9A-F<CR>)` via Pin 4 (`GND`) + Pin 5 (`SI/MOSI`) short, released tweezers, uploaded `202,544` B (`1,583` XMODEM-CRC blocks) via `tools/uart_bootrom_recover.py` to live `FALCON =>`, staged release `mtd0_v2026.10_coldboot.bin` (`262,144` B, `crc32=0xa14a9c9c`) via `loady 0x81400000`, flashed `0x000000..0x03FFFF`, and verified `cmp.b` (`Total of 262144 bytes were the same`) plus identical `mtd1[0..64K]` CRC32 before `reset`.
- **Dual Cold Reset + Live Read-Only Runtime Verification:**
  - Cold Reset #1 booted `Falcon SPL v2026.10 (cold-boot)` -> `FALCON-2026 =>` (`dm tree` 5/5, `ddrstatus` Slice 0/1 DLL locked `0x99`/`0x93`, `crc32=a14a9c9c`).
  - Cold Reset #2 hands-free autobooted stock OpenWrt `14.07_ltq` (`Linux 3.10.49`), VPE1 firmware loaded cleanly (`VPE loader: VPE1 running successfully`).
  - Live non-destructive read-only hardware check over `115200 8N1` UART confirmed:
    - `md5sum /dev/mtd0ro` = **`cc8f62707fbbe9a8dcf28063d064628c`** (exact match to release `mtd0_v2026.10_coldboot.bin` MD5 `cc8f62707fbbe9a8dcf28063d064628c`)
    - `/proc/mtd` intact (`mtd0..mtd5`)
    - `committed_image=0` and `fw_printenv goi_config | wc -c` = `1091` bytes intact.

Sanitized hardware transcript: [`logs/mtd0_v2026_uart_recovery_coldboot_log.txt`](logs/mtd0_v2026_uart_recovery_coldboot_log.txt).
