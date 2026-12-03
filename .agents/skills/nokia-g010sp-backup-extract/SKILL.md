---
name: nokia-g010sp-backup-extract
description: Full 16 MiB SPI NOR flash backup over SSH/flashrom, offline backup integrity verification, and extraction of critical stock partition artifacts (goi_config optical calibration CSVs, BootROM V1.1.4 XMODEM recovery payload, Ghidra ELF, kernels, SquashFS) for Nokia G-010S-P SFP ONT modules.
---

# Nokia G-010S-P Full NOR Backup & Stock Partition Extraction

Use this skill before modifying any flash partition on a Nokia G-010S-P (`PEB98035` / `S25FL128S`), or whenever you need to extract factory calibration, BootROM recovery payloads, or stock firmware components from a `16 MiB` backup.

## 1. Backup Method Selection

| Stick State | Recommended Tool & Command | Notes |
|---|---|---|
| Live OpenWrt shell reachable via SSH | [`tools/backup_nor_flash.py`](../../../tools/backup_nor_flash.py) | Dynamically reads `/proc/mtd`, checks on-ONT `md5sum`, assembles exact `16,777,216`-B `full_flash_16MB.bin`, decodes `goi_config`. |
| Bricked / no SSH (external 3.3 V SPI programmer) | [`tools/spi_flash_recover.py`](../../../tools/spi_flash_recover.py) (`--mode backup`) | Strictly `<= 3.3 V` on `25xx` socket; prefer Raspberry Pi `linux_spi`. |
| Live U-Boot prompt only (no Linux/SSH) | U-Boot `sf probe 0` + `sf read` -> `tftpput` / serial capture | Always dump `mtd0` (`0x0..0x40000`) and `mtd1` (`0x40000..0xC0000`) at minimum before any erase. |

## 2. Full 16 MiB SPI NOR Backup Workflow

1. **Dry-run preview:**
   ```bash
   python3 tools/backup_nor_flash.py --dry-run --host 192.168.1.10 --out-dir ./my_stick_backup
   ```
2. **Run live SSH backup** (uses stdlib `ssh` with legacy `ssh-rsa` enabled by default for OpenWrt `14.07_ltq` Dropbear; add `--jump-host user@gateway` if behind a management host):
   ```bash
   python3 tools/backup_nor_flash.py --host 192.168.1.10 --out-dir ./my_stick_backup
   ```
3. **Verify backup offline BEFORE writing flash:**
   ```bash
   python3 tools/backup_nor_flash.py --verify-existing ./my_stick_backup
   ```
   Confirm **all four checks pass**:
   - `full_flash_16MB.bin` == `16,777,216` bytes and equals `mtd0 + mtd1 + mtd2 + mtd5`.
   - `mtd0` parses valid `REGCFG` + `DATA` + `EXEC` BootROM TLVs.
   - `mtd1` primary/redundant CRC32 passes and `goi_config` base64 + gzip + tar unpacks cleanly.
   - All entries in `SHA256SUMS.txt` verify.

## 3. Extracting Critical Stock Partition Artifacts

Use [`tools/extract_stock_artifacts.py`](../../../tools/extract_stock_artifacts.py) on either `--full-flash full_flash_16MB.bin` or individual `--mtd0` / `--mtd1` / `--mtd2` / `--mtd5` files:
```bash
python3 tools/extract_stock_artifacts.py \
    --full-flash ./my_stick_backup/full_flash_16MB.bin \
    --out-dir ./extracted_artifacts
```
Add `--unpack-rootfs` (requires `unsquashfs`) to also unpack `/lib/firmware/*` and startup scripts (`/etc/init.d/recover_goi.sh`, `/lib/falcon.sh`), or `--redact-report` before sharing logs publicly.

### Extracted Output Map
| Artifact | Source | Use Case |
|---|---|---|
| `stock_bootrom_xmodem.bin` (`~202,544` B) | `mtd0[:tlv_end]` | Pass directly as `--stock-mtd0` to [`tools/uart_bootrom_recover.py`](../../../tools/uart_bootrom_recover.py) for zero-solder BootROM `V1.1.4` recovery! |
| `stock_uboot_raw.bin` & `stock_uboot_bf201000.elf` | `mtd0` `DATA` TLV | Ghidra / [`nokia-g010sp-uboot-re`](../nokia-g010sp-uboot-re/SKILL.md) static RE (`e_flags=0x70000001`). |
| `env_primary.txt`, `env_redundant.txt`, `identity_and_gpon.json` | `mtd1` | Permanent record of `ethaddr`, `nSerial`, `bootcmd`, and slot CRC32/flags. |
| `calibration/optic/*.csv` (`laser_ref`, `vapd_bd`, `rssi1490_corr`, `text_corr`) | `mtd1` `goi_config` | Silicon-specific optical laser/APD calibration backup (never cross-flash between sticks). |
| `bank0_kernel.uImage`, `bank0_rootfs.sqfs`, `bank1_*` | `mtd2` & `mtd5` | Stock Linux kernels and SquashFS filesystems (preserving VPE/GPON binaries and init scripts). |

## 4. Related Guides & Skills
- Full guide: [`docs/BACKUP_AND_EXTRACTION_GUIDE.md`](../../../docs/BACKUP_AND_EXTRACTION_GUIDE.md)
- Unbrick runbook: [`nokia-g010sp-bootrom-recovery`](../nokia-g010sp-bootrom-recovery/SKILL.md)
- Hardware & single-partition ops: [`nokia-g010sp-hardware-ops`](../nokia-g010sp-hardware-ops/SKILL.md)
