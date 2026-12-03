# Nokia G-010S-P Full SPI NOR Backup & Stock Partition Extraction Guide

> [!CAUTION]
> **NEVER modify or flash your Nokia G-010S-P before creating and verifying a complete 16 MiB SPI NOR backup.** Each stick carries unique, factory-measured optical calibration curves (`goi_config`) inside `mtd1` (`0x040000..0x0BFFFF`). Loss or cross-flashing of `mtd1` can permanently degrade or damage the optical laser/APD front-end.

---

## 1. Backing Up the Entire 16 MiB SPI NOR Flash (`S25FL128S`)

### Method A (Recommended): Live OpenWrt SSH Backup via `tools/backup_nor_flash.py`

If the stick boots to OpenWrt/Linux and is reachable over SSH, [`tools/backup_nor_flash.py`](../tools/backup_nor_flash.py) uses standard `ssh` (no third-party Python packages needed, with legacy `ssh-rsa` enabled by default for OpenWrt `14.07_ltq` Dropbear) to:
1. Capture system diagnostics (`fw_printenv`, `/proc/mtd`, `/proc/cmdline`, `uci show`, `/opt/lantiq/bin/onu`, SFP I2C `A0h`/`A2h` EEPROMs).
2. Decode and extract `goi_config` into `calibration/optic/*` plus live `/etc/optic/*`.
3. Archive `/overlay` into `overlay_backup.tar.gz`.
4. Compute on-ONT `md5sum /dev/mtdXro` for every partition in `/proc/mtd`, stream raw bytes over SSH, and assert `host_md5 == ont_md5`.
5. Concatenate contiguous flash banks (`mtd0 + mtd1 + mtd2 + mtd5` on dual-bank, or `mtd0 + mtd1 + mtd2` on single-partition) into an exact **`16,777,216`-byte (`16 MiB`) `full_flash_16MB.bin`**.
6. Validate `mtd0` BootROM TLVs, `mtd1` primary/redundant CRC32, and write `SHA256SUMS.txt`, `MD5SUMS.txt`, and `BACKUP_SUMMARY.json`.

```bash
# 1. Dry-run preview
python3 tools/backup_nor_flash.py --dry-run --host 192.168.1.10 --out-dir ./my_stick_backup

# 2. Direct SSH backup (add --jump-host user@gateway if reaching the ONT via a router/Linux host)
python3 tools/backup_nor_flash.py --host 192.168.1.10 --out-dir ./my_stick_backup

# 3. Verify the completed backup offline
python3 tools/backup_nor_flash.py --verify-existing ./my_stick_backup
```

Expected `--verify-existing` output checks:
- `Full 16 MiB`: `16777216 B` matching `mtd0 + mtd1 + mtd2 + mtd5`.
- `mtd0 TLV`: Valid `REGCFG` + `DATA` + `EXEC` stream.
- `mtd1 Env`: Primary and/or redundant slot CRC32 valid.
- `goi_config`: Base64 + gzip + tar decodes cleanly into optical calibration files.
- `SHA256SUMS.txt`: Every listed file verified.

### Method B: External 3.3 V Hardware SPI Programmer (`flashrom`)

If the stick cannot boot Linux or U-Boot, dump the entire `S25FL128S` chip (`16,777,216` B) directly using [`tools/spi_flash_recover.py`](../tools/spi_flash_recover.py) (strictly **`<= 3.3 V`** on a **`25xx` socket ONLY**, prefer Raspberry Pi `linux_spi`):
```bash
sudo python3 tools/spi_flash_recover.py --mode backup \
    --programmer linux_spi:dev=/dev/spidev0.0,spispeed=2000 \
    --backup-dir ./my_spi_backups
```

### Method C: U-Boot Console Emergency Dump (`FALCON =>`)

If only the `FALCON =>` serial prompt is available (for example after BootROM `V1.1.4` XMODEM boot), read critical partitions into RAM first before touching flash:
```text
sf probe 0
sf read 0x81400000 0x0 0x40000        # mtd0 (256 KiB)
sf read 0x81500000 0x40000 0x80000    # mtd1 (512 KiB, contains goi_config!)
```

---

## 2. Extracting Important Artifacts From Stock Partitions

[`tools/extract_stock_artifacts.py`](../tools/extract_stock_artifacts.py) extracts every critical engineering, recovery, and calibration component from either `--full-flash full_flash_16MB.bin` or individual `--mtd0` / `--mtd1` / `--mtd2` / `--mtd5` binaries:

```bash
python3 tools/extract_stock_artifacts.py \
    --full-flash ./my_stick_backup/full_flash_16MB.bin \
    --out-dir ./extracted_artifacts
```

Optional flags:
- `--unpack-rootfs`: If `unsquashfs` is installed, unpacks `bank0_rootfs.sqfs` and `bank1_rootfs.sqfs` (giving easy access to `/lib/firmware/*` such as VPE firmware, `/etc/init.d/recover_goi.sh`, and `/lib/falcon.sh`).
- `--redact-report`: Redacts `ethaddr`, `nSerial`, `gSerial`, `omci_version`, and `goi_config` in `EXTRACTION_REPORT.md` so the summary can be shared publicly without leaking stick identity or optical calibration.

### Extracted Artifact Reference

| Output File | Origin Partition | Purpose |
|---|---|---|
| `stock_bootrom_xmodem.bin` (`~202,544` B) | `mtd0` (`[:tlv_end]`) | Ready for zero-solder BootROM `V1.1.4` recovery via `tools/uart_bootrom_recover.py --stock-mtd0 extracted_artifacts/stock_bootrom_xmodem.bin` |
| `stock_uboot_raw.bin` (`~202,504` B) | `mtd0` (`DATA` TLV) | Raw MIPS32r2 BE U-Boot payload linked at `0xBF201000` |
| `stock_uboot_bf201000.elf` | `mtd0` (`DATA` TLV) | Ghidra-ready ELF32 MSB executable (`e_flags=0x70000001` recordless O32) |
| `bootrom_tlvs.json` | `mtd0` | Decoded `REGCFG`, `DATA`, and `EXEC` TLV offsets, sizes, and entry addresses |
| `env_primary.txt`, `env_redundant.txt`, `identity_and_gpon.json` | `mtd1` | Human-readable primary/redundant U-Boot variables + CRC32 slot status |
| `calibration/goi_config.b64`, `goi_config.tar.gz`, `calibration/optic/*.csv` | `mtd1` (`goi_config`) | Factory laser bias/modulation, APD voltage, and RSSI optical calibration archive |
| `bank0_kernel.uImage`, `bank1_kernel.uImage` | `mtd2` / `mtd5` | Extracted legacy MIPS Linux LZMA `uImage` kernels (`0x80002000`) |
| `bank0_rootfs.sqfs`, `bank1_rootfs.sqfs` | `mtd2` / `mtd5` | Exact byte-trimmed SquashFS v4 root filesystems |
| `manifest.json`, `EXTRACTION_REPORT.md` | All | Machine- and human-readable inventory with SHA-256 and CRC32 checksums |
