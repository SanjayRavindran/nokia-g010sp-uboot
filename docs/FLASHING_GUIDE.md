# Nokia G-010S-P: Fool-Proof Backup and Flashing Guide (Stock -> U-Boot v2026.10 + OpenWrt 25.12.6)

> [!CAUTION]
> **READ THE WHOLE GUIDE BEFORE TOUCHING THE STICK.** This procedure permanently replaces the stock bootloader, the stock
> firmware banks and the stock environment. **Your stick's factory data (MAC address, serial numbers and the optical
> laser/APD calibration `goi_config`) exists in exactly ONE place on this planet: your stick's own flash.** No download,
> release, or other stick can give it back. If you do not have a verified backup, you do not have a way back.
> Provided "AS IS", without warranty. You assume all risk.

---

## 0. The Golden Rules

1. **BACK UP FIRST. VERIFY THE BACKUP. COPY THE BACKUP TO A SECOND PLACE.** Then, and only then, continue.
2. **Every stick is unique.** Its `goi_config` calibration (laser bias/modulation, APD breakdown voltage, RSSI correction), `ethaddr`
   (MAC), `nSerial`/`gSerial` and `sfp_a0_low_128` EEPROM image belong to that one stick's optics. **Never flash or copy
   one stick's calibration to another stick.** Name each backup after the stick label/MAC so they cannot be mixed up.
3. **No fiber attached during any flashing or bench work.** Keep the laser locked out (`tx_lockout=1`, the default) until
   you have verified calibration (Section 8).
4. **Never use `;` to chain U-Boot flash commands** (always `&&`) and never run stock macros `update_image0`,
   `save_uboot`, `reset_uboot_env`. They erase flash even when the download failed.
5. **Never write flash from a stick that has not been through the dry runs (Section 6).**
6. **3.3 V only.** Do not connect a 5 V UART or an unmodified 5 V CH341A to the stick.
7. If **anything** prints an unexpected result, **STOP, do not power-cycle blindly**, and keep the UART log. The tools abort on
   mismatches by design. Do not "fix" it by skipping checks.

---

## 1. What Happens to the Stock Layout

Stock sticks use a dual-bank layout. This project uses a unified 4-partition layout. **The conversion is destructive
for everything except what you back up and copy into the new read-only `factory` partition.**

```text
STOCK (before)                                   OPENWRT 4-PARTITION (after)
0x000000 +-----------------------+              0x000000 +----------------------------+
         | mtd0 uboot   256 KiB  |  --replaced->         | mtd0 u-boot        256 KiB | U-Boot v2026.10 + SPL (RO)
0x040000 +-----------------------+              0x040000 +----------------------------+
         | mtd1 uboot_env 512 KiB|  --erased--->         | mtd1 u-boot-env    128 KiB | new redundant env (MAC only)
         |  (ethaddr, serials,   |              0x060000 +----------------------------+
         |   goi_config!)        |                       |                            |
0x0C0000 +-----------------------+  \                    | mtd2 firmware 15.50 MiB    | OpenWrt kernel+rootfs+overlay
         | mtd2 linux (bank 0)   |   > overwritten       |                            |
         |   7424 KiB            |  /                    |                            |
0x800000 +-----------------------+  /                    |                            |
         | mtd5 image1 (bank 1)  |   > overwritten       |                            |
         |   8192 KiB            |  /           0xFE0000 +----------------------------+
0xFFFFFF +-----------------------+                       | mtd3 factory      128 KiB  | NEW, READ-ONLY: your MAC, serials,
                                                         |                            | EEPROM image + goi_config calibration
                                                0xFFFFFF +----------------------------+
```

| Stock item | What happens | How you keep it |
|---|---|---|
| Stock U-Boot `2011.12` (`mtd0`) | **Replaced** by mainline U-Boot v2026.10 + cold-boot SPL | Your full backup (`mtd0_uboot.bin`) |
| Stock environment `mtd1` incl. **`goi_config`**, `ethaddr`, `nSerial`, `sfp_a0_low_128` | **Erased/overwritten** (range `0x040000..0x0BFFFF` is reused) | Copied into the new `mtd3 factory` image *before* flashing, and kept in your backup |
| Stock Linux banks (`mtd2` kernel+rootfs, `mtd5` second bank) | **Overwritten** by one OpenWrt image. No more dual-bank/failover | Your full backup (restorable with a programmer) |
| Stock web UI / `omcid` / `ocal` binaries | **Gone** (replaced by open-source `omcid-libre`, `gpon-cal`, LuCI) | Your full backup |
| Factory MAC, serials, calibration | **Preserved** read-only in `mtd3` at `0xFE0000` (Linux `/dev/mtd6ro` on the live system) | `tools/build_factory_partition.py` + your backup |

Going back to stock later is possible **only** from your own backup (Section 10).

---

## 2. What You Need

| Item | Notes |
|---|---|
| Nokia G-010S-P in an SFP cage/media converter that powers it | Note the **MAC/serial sticker** on the stick |
| 3.3 V USB-UART adapter (`115200 8N1`) | SFP edge Pin 2 TX / Pin 7 RX / Pins 10,14 GND (see `docs/HARDWARE_AND_ISP_NOTES.md`). **Never 5 V.** |
| Linux/WSL/macOS host with `python3`, `pyserial` (`pip install pyserial`) | Windows works too |
| Two storage locations for backups | e.g. your PC **and** a USB stick/cloud-encrypted copy |
| Your own OpenWrt image `openwrt-lantiq-falcon-nokia_g-010s-p-squashfs-sysupgrade.bin` | Built from the OpenWrt repo. **Not distributed** (contains proprietary Lantiq microcode extracted from your own stick) |
| The `mtd0_v2026.10_4part_coldboot.bin` from the U-Boot release | Verify its SHA-256 against `SHA256SUMS.txt` |
| A way to power-cycle the stick quickly | Needed during UART interaction |

Optional but strongly recommended: a 3.3 V SOIC-8/WSON-8 SPI programmer clip as the ultimate last-resort recovery.

---

## 3. STEP 1: BACK UP EVERYTHING (Do Not Skip)

> [!IMPORTANT]
> A backup is only a backup after it has been **verified** and **copied to a second location**.

Stick still on stock firmware and reachable over SSH/telnet (typical stock IP `192.168.1.10` or as printed on the sticker):

```bash
python3 tools/backup_nor_flash.py --dry-run --host 192.168.1.10 --out-dir ./backup_<STICK_MAC>
python3 tools/backup_nor_flash.py --host 192.168.1.10 --out-dir ./backup_<STICK_MAC>
python3 tools/backup_nor_flash.py --verify-existing ./backup_<STICK_MAC>
```

The verify step must report **all four checks passing** (16,777,216-byte image, `mtd0` BootROM TLV valid,
`mtd1` env CRCs + `goi_config` unpacks, every `SHA256SUMS.txt` entry OK). If any fails, repeat the backup. **Do not proceed.**

Take the dump **twice** (two separate runs) and compare hashes. They must be identical:

```bash
sha256sum backup_<STICK_MAC>/full_flash_16MB.bin backup_<STICK_MAC>_run2/full_flash_16MB.bin
```

Extract the critical artifacts (calibration CSVs, env, BootROM recovery payload):

```bash
python3 tools/extract_stock_artifacts.py --full-flash ./backup_<STICK_MAC>/full_flash_16MB.bin --out-dir ./artifacts_<STICK_MAC>
```

Confirm these now exist and are non-empty:

- `artifacts_<STICK_MAC>/stock_bootrom_xmodem.bin` (your zero-solder unbrick payload)
- `artifacts_<STICK_MAC>/env_primary.txt` (shows your `ethaddr`, `nSerial`)
- `artifacts_<STICK_MAC>/calibration/optic/*.csv` (`laser_ref`, `vapd_bd`, `rssi1490_corr`, `text_corr`)

**Backup checklist (tick every box):**

- [ ] `full_flash_16MB.bin` is exactly 16,777,216 bytes
- [ ] Backup verified with `--verify-existing` (all four checks OK)
- [ ] Second dump has an identical SHA-256
- [ ] `calibration/optic/*.csv` and `env_primary.txt` extracted and readable
- [ ] Copied to a second, separate storage location
- [ ] Folder named with the stick's MAC/serial; written on the stick or a label so backups cannot be mixed up
- [ ] Never uploaded anywhere public (it contains your MAC, serials and calibration)

> If the stick is already bricked or SSH is unavailable, use an external 3.3 V SPI programmer
> (`tools/spi_flash_recover.py --mode backup`) or capture `mtd0`/`mtd1` from the U-Boot prompt first
> (see `docs/BACKUP_AND_EXTRACTION_GUIDE.md`). At minimum dump `0x000000..0x0BFFFF`.

---

## 4. STEP 2: Build and Verify Your Unique `mtd3` Factory Image

This takes **your** backup and builds the read-only partition that preserves your identity and calibration:

```bash
python3 tools/build_factory_partition.py --input ./backup_<STICK_MAC>/full_flash_16MB.bin --out ./mtd3_factory_<STICK_MAC>.bin
python3 tools/build_factory_partition.py --verify ./mtd3_factory_<STICK_MAC>.bin
```

Required result: exactly 131,072 bytes, CRC OK, `ethaddr` + `nSerial` + `goi_config` all present (without
`--allow-partial`). To compare against the sticker run the verify command again with `--show-values` (it hides the MAC/serial by default; never paste that output publicly). **If the tool complains about a missing key, STOP**: your backup is incomplete or damaged.
Make a backup copy of `mtd3_factory_<STICK_MAC>.bin` alongside your backups.

> [!WARNING]
> Never use another stick's `mtd3` image. The migration tool will program whatever you give it, so the optics
> calibration must be from **this** stick. Compare the MAC (`--show-values`) with the sticker.

---

## 5. STEP 3: Get the Files and Verify Checksums

1. `mtd0_v2026.10_4part_coldboot.bin` (U-Boot release `v2026.10-g010sp-r2`) and `SHA256SUMS.txt`:
   ```bash
   sha256sum -c SHA256SUMS.txt        # must print OK for the mtd0 file
   ```
2. Your own `openwrt-lantiq-falcon-nokia_g-010s-p-squashfs-sysupgrade.bin` (build per `docs/BUILD_AND_FLASH.md`).
   It must be **smaller than 16,252,928 bytes** (15,872 KiB). Typical size is about 6 MB. Note its SHA-256.
3. Optionally the `...-initramfs-kernel.bin` from the same build (for the RAM-only dry run).

---

## 6. STEP 4: Dry Runs (ZERO Flash Writes)

Wire the UART (TX/RX crossed, common GND, **3.3 V**) and open a terminal at `115200 8N1` (close it before running the
Python tools). Power the stick. Within the autoboot delay press a key to reach the U-Boot prompt.

### 6a. Boot the new U-Boot from RAM only

At the stock prompt (`FALCON =>`):

```text
loady 0x81000000
```

Send `u-boot-v2026.10-nokia-g010sp-ram.bin` (from release `v2026.10-g010sp-r1`; YMODEM) from your terminal program, then:

```text
go 0x81000000
```

You must now see the `FALCON-2026 =>` prompt. Nothing was written to flash. A power cycle returns the stick to stock.

### 6b. Boot your OpenWrt image from RAM only

```bash
python3 tools/ram_boot_initramfs.py --port /dev/ttyUSB0 --image ./openwrt-...-initramfs-kernel.bin --log ./ramboot_<STICK_MAC>.log
```

Expected: OpenWrt boots to a shell, no kernel panic. (This path writes nothing to SPI flash.)

**Go / No-Go:** If 6a or 6b failed, **do not flash**. Fix the cause (wiring, image, checksum) first.

---

## 7. STEP 5: The Flash (4-Partition Migration)

Final checks, out loud:

- [ ] Backups verified and stored in two places (Section 3)
- [ ] `mtd3_factory_<STICK_MAC>.bin` built **from this stick** and verified; MAC matches the sticker (Section 4)
- [ ] SHA-256 of `mtd0` and your OpenWrt image checked (Section 5)
- [ ] Dry runs 6a and 6b succeeded
- [ ] **No fiber attached**
- [ ] Stable power, UART at 3.3 V, laptop on mains power
- [ ] You will **not** unplug the stick until the tool prints `100% COMPLETE`

Stop any serial terminal, power the stick to the U-Boot prompt (stock `FALCON =>` or RAM-booted `FALCON-2026 =>`), keep
it at the prompt and run:

```bash
python3 tools/migrate_4part_flash.py \
  --port /dev/ttyUSB0 \
  --mtd0 ./mtd0_v2026.10_4part_coldboot.bin \
  --mtd2 ./openwrt-lantiq-falcon-nokia_g-010s-p-squashfs-sysupgrade.bin \
  --mtd3 ./mtd3_factory_<STICK_MAC>.bin \
  --log  ./migrate_<STICK_MAC>.log \
  --i-understand-this-writes-flash
```

What the tool does (and why it is brick-resistant):

| Order | Action | Verification |
|---|---|---|
| 1 | Checks the inputs: `mtd3` CRC + valid `ethaddr`, `mtd2` is a uImage, `mtd0` is 256 KiB | Aborts before touching the stick |
| 2 | `sf probe 0` must detect an `s25fl128s` 16 MiB chip | Aborts if different hardware |
| 3 | Writes **`mtd3` factory** (`0xFE0000`) first | RAM CRC32 and SPI read-back CRC32 |
| 4 | Writes **`mtd2` firmware** (`0x060000`) | `iminfo` checksum + read-back CRC32 |
| 5 | Erases `mtd1` (`0x040000`, 128 KiB) | `Erased: OK` |
| 6 | Writes **`mtd0` U-Boot LAST** (`0x000000`) | Read-back CRC32; aborts before reset if wrong |
| 7 | Cross-checks `mtd3` and `mtd2` once more, resets, seeds `ethaddr` from `mtd3`, `saveenv` | Autoboot into OpenWrt |
| 8 | Verifies the live system and a second cold reboot | Prints `Phase 3 migration + persistence ... COMPLETE` |

Because the bootloader is written **last**, an interrupted run before step 6 leaves the old, working bootloader in
place. If power is lost during step 6, use the zero-solder recovery in `docs/RECOVERY_AND_UNBRICK_GUIDE.md`
(that is why `stock_bootrom_xmodem.bin` from your backup matters).

Do not interrupt it. The whole run takes several minutes. Keep the `--log` file.

---

## 8. STEP 6: First Boot Checks (Before Fiber)

Log in over serial or SSH as `root` and **set a root password immediately** with `passwd`.

```sh
cat /proc/mtd                           # u-boot, u-boot-env, firmware (split into kernel/rootfs/rootfs_data) and a 128 KiB 'factory' (0x20000)
cat /etc/openwrt_release                # 25.12.6
gpon-identity --json                    # MAC/serial must match your sticker and your backup
ls -la /etc/optic/                      # goi_table_*.csv present
md5sum /etc/optic/goi_table_laser_ref.csv   # must equal the value in YOUR backup calibration folder
uci get gpon_optic.main.tx_lockout      # must be 1 (laser locked out) with no fiber
```

Compare the calibration CSV checksums with the ones in `artifacts_<STICK_MAC>/calibration/optic/`. **They must match.**
If they do not match, **do not connect fiber.** Re-check the backup and `mtd3` image.

Only when everything matches and you are ready to connect to the ISP/fiber, follow `docs/GPON_OPERATIONS.md`
(set `gpon_optic.main.tx_lockout='0'` deliberately).

---

## 9. Updating Later (sysupgrade, No UART Needed)

Once converted, future OpenWrt images are installed with `sysupgrade`. `mtd0`, `mtd1` and `mtd3 factory` are not touched.

```sh
sha256sum /tmp/sysupgrade.bin           # compare with the host
sysupgrade -T /tmp/sysupgrade.bin       # must exit 0
sysupgrade /tmp/sysupgrade.bin          # do NOT pass -n unless you have UART access
```

Wait about two minutes. Keep a UART available if you can.

---

## 10. If Something Goes Wrong (Recovery)

| Situation | Action |
|---|---|
| New image does not boot, U-Boot prompt still works | Reflash `mtd2` from U-Boot with `loady`/`tftpboot` and `sf write` using `&&` chaining ("Scenario B/C/D" in `docs/RECOVERY_AND_UNBRICK_GUIDE.md`) |
| Nothing on UART after `mtd0` write | Zero-solder BootROM recovery: bridge `S25FL128S` Pin 4 + Pin 5 at power-on until `ROM: Boot?` appears, release, then `tools/uart_bootrom_recover.py` with **your** `stock_bootrom_xmodem.bin` ("Scenario D2") |
| Flash is corrupt and UART is dead | External 3.3 V SPI programmer clip on the `S25FL128S` and `tools/spi_flash_recover.py` |
| You want stock back | Write your **own** `full_flash_16MB.bin` back with a programmer or via U-Boot, then verify the hash. This is the reason for Section 3 |
| Factory partition lost/damaged | Rebuild from your backup with `tools/build_factory_partition.py` and rewrite the 128 KiB at `0xFE0000` |

Always make a fresh full dump of whatever state the stick is in before attempting a recovery write.

---

## 11. FAQ

- **Can I skip the backup if I "just want to try it"?** No. The calibration is irreplaceable; without it the optics cannot be
  reproduced. A stick without a backup can end up with a working radio link but wrong laser power (ISP alarms) or no link at all.
- **Can I use someone else's backup or calibration?** No. Calibration is per-stick; using another's can overdrive the laser or APD.
- **Is the OpenWrt image downloadable?** No. It embeds proprietary Lantiq microcode that must not be redistributed. Build it from
  source with microcode extracted from **your own** backup (`scripts/extract-pe-firmware.sh`).
- **Does the already-converted stick (running this U-Boot) need the migration?** No. Use `sysupgrade` (Section 9).
