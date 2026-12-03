#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""
External SPI NOR recovery and safe flashing wrapper (via flashrom) for
Nokia G-010S-P (Lantiq Falcon PEB98035, 16 MiB SPI flash).

Supports CH341A, Raspberry Pi SPI (linux_spi), FT2232H, and any flashrom
programmer with:
  - strict 256 KiB mtd0 BootROM TLV & entry-point validation
  - U-Boot mtd1 identity extraction & --expected-mac / --expected-serial guards
  - mandatory pre-flash 16 MiB backup (unless --skip-backup)
  - layout-isolated mtd0 writing (0x000000..0x03FFFF) so mtd1 calibration stays untouched
  - independent post-flash readback SHA-256/CRC32 verification
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path

FLASH_SIZE = 16 * 1024 * 1024
MTD0_SIZE = 256 * 1024
MTD1_OFFSET = 0x40000
MTD1_SIZE = 512 * 1024
ENV_SIZE = 0x10000

TAG_REGCFG = 0xFFDD0022
TAG_DATA = 0xFFAA0055
TAG_EXEC = 0xFF880077

WIRING_GUIDE = """
=== Nokia G-010S-P External SPI Flash Hardware Checklist (CRITICAL) ===
1. VOLTAGE: Strictly 3.3 V ONLY!
   - Most cheap black CH341A USB programmers drive 5.0 V on VCC/MOSI/SCK/CS#
     unless modified (3.3 V regulator pin lift / trace cut) or fitted with a
     1.8V/3.3V adapter. Feeding 5 V into S25FL128/S25FL129 or the G-010S-P PCB
     can permanently damage the flash chip or Falcon SoC! Measure VCC/CS#/CLK
     at <= 3.3 V before connecting the flash.
2. WSON-8 / SOIC-8 16 MiB SPI NOR Pinout (standard JEDEC 8-pin):
   - Pin 1 (dot): CS#   -> Programmer CS#
   - Pin 2:       SO    -> Programmer MISO (DO)
   - Pin 3:       WP#   -> Pull high to 3.3 V (or programmer WP#)
   - Pin 4:       GND   -> Programmer GND (also center thermal pad on WSON-8!)
   - Pin 5:       SI    -> Programmer MOSI (DI)
   - Pin 6:       SCK   -> Programmer CLK
   - Pin 7:       HOLD# -> Pull high to 3.3 V (or programmer HOLD#)
   - Pin 8:       VCC   -> 3.3 V ONLY
3. IN-CIRCUIT vs DESOLDERED:
   - The Falcon SoC (PEB98035) shares the SPI bus and can draw current through
     ESD clamp diodes if powered in-circuit, causing read/verify failures.
   - Best reliability: flash off-board in a WSON-8 6x5 / 8x6 socket or breakout
     PCB, then solder back cleanly with flux and inspect pins for bridges.
4. EXAMPLE COMMANDS:
   - Check programmer & chip ID:
       python tools/spi_flash_recover.py --mode probe --programmer ch341a_spi
   - Backup current 16 MiB flash first:
       python tools/spi_flash_recover.py --mode backup --programmer ch341a_spi
   - Flash ONLY fixed mtd0 (preserves factory mtd1 goi_config on chip):
       python tools/spi_flash_recover.py --mode mtd0 --programmer ch341a_spi \\
           --image build_environment/uboot_re/mtd0_v2026.10_coldboot.bin \\
           --expected-mac 00:06:B5:XX:XX:02 --expected-serial SROTBCXXXXXX
   - Restore stock mtd0:
       python tools/spi_flash_recover.py --mode mtd0 --programmer ch341a_spi \\
           --image backup_module2/mtd0_uboot.bin \\
           --expected-mac 00:06:B5:XX:XX:02 --expected-serial SROTBCXXXXXX
   - Raspberry Pi SPI example:
       --programmer linux_spi:dev=/dev/spidev0.0,spispeed=8000
"""


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def crc32_hex(data: bytes) -> str:
    return f"0x{zlib.crc32(data) & 0xFFFFFFFF:08x}"


def parse_bootrom_tlv(mtd0: bytes) -> dict:
    if len(mtd0) != MTD0_SIZE:
        raise ValueError(f"Expected {MTD0_SIZE} bytes for mtd0, got {len(mtd0)}")

    off = 0
    regcfgs = []
    data_blocks = []
    entry = None

    while off + 8 <= MTD0_SIZE:
        tag = struct.unpack(">I", mtd0[off : off + 4])[0]
        length = struct.unpack("<I", mtd0[off + 4 : off + 8])[0]
        if tag == 0xFFFFFFFF:
            break
        if off + 8 + length > MTD0_SIZE:
            raise ValueError(f"Truncated BootROM TLV at 0x{off:06x}: tag=0x{tag:08x} len={length}")
        payload = mtd0[off + 8 : off + 8 + length]

        if tag == TAG_REGCFG:
            if length < 8:
                raise ValueError(f"Invalid REGCFG len={length} at 0x{off:06x}")
            reg, val = struct.unpack("<II", payload[:8])
            regcfgs.append((reg, val))
        elif tag == TAG_DATA:
            if length < 4:
                raise ValueError(f"Invalid DATA len={length} at 0x{off:06x}")
            dest = struct.unpack("<I", payload[:4])[0]
            data_blocks.append((dest, len(payload) - 4))
        elif tag == TAG_EXEC:
            if length < 4:
                raise ValueError(f"Invalid EXEC len={length} at 0x{off:06x}")
            entry = struct.unpack("<I", payload[:4])[0]
            break
        else:
            raise ValueError(f"Unknown BootROM TLV tag 0x{tag:08x} at 0x{off:06x}")

        off += 8 + length

    if not data_blocks or entry is None:
        raise ValueError("Missing required BootROM DATA or EXEC TLV tag in mtd0 image")

    return {
        "regcfgs": regcfgs,
        "data_blocks": data_blocks,
        "entry": entry,
        "tlv_end": off + 12,
    }


def parse_env_slot(slot: bytes) -> dict:
    if len(slot) < ENV_SIZE:
        return {"valid": False, "vars": {}}

    data_region = slot[5:ENV_SIZE] if len(slot) == ENV_SIZE else slot[4:ENV_SIZE]
    # Check both standard 4-byte CRC (no flags) and 5-byte redundant CRC+flags header
    crc_calc_5 = zlib.crc32(slot[5:ENV_SIZE]) & 0xFFFFFFFF
    crc_calc_4 = zlib.crc32(slot[4:ENV_SIZE]) & 0xFFFFFFFF
    stored_be, stored_le = struct.unpack(">I", slot[:4])[0], struct.unpack("<I", slot[:4])[0]

    valid = stored_be in (crc_calc_5, crc_calc_4) or stored_le in (crc_calc_5, crc_calc_4)
    start_off = 5 if (stored_be == crc_calc_5 or stored_le == crc_calc_5) else 4

    raw_vars = slot[start_off:ENV_SIZE]
    end_idx = raw_vars.find(b"\x00\x00")
    if end_idx != -1:
        raw_vars = raw_vars[:end_idx]

    env_map: dict[str, str] = {}
    for entry in raw_vars.split(b"\x00"):
        if b"=" in entry:
            k, v = entry.split(b"=", 1)
            env_map[k.decode("ascii", errors="replace")] = v.decode("ascii", errors="replace")

    return {"valid": valid, "vars": env_map}


def inspect_mtd1_identity(mtd1: bytes) -> dict:
    primary = parse_env_slot(mtd1[0:ENV_SIZE])
    redundant = parse_env_slot(mtd1[0x40000 : 0x40000 + ENV_SIZE]) if len(mtd1) >= 0x50000 else {"valid": False, "vars": {}}
    chosen = primary if primary["valid"] else (redundant if redundant["valid"] else primary)
    v = chosen["vars"]
    return {
        "primary_valid": primary["valid"],
        "redundant_valid": redundant["valid"],
        "ethaddr": v.get("ethaddr", ""),
        "nSerial": v.get("nSerial", ""),
        "goi_config_len": len(v.get("goi_config", "")),
        "all_ff": all(b == 0xFF for b in mtd1[:ENV_SIZE]),
    }


def check_identity_guards(ident: dict, expected_mac: str | None, expected_serial: str | None) -> None:
    if ident["all_ff"]:
        raise RuntimeError("mtd1 primary env slot is blank (all 0xFF)! Refusing to treat this as valid factory mtd1.")
    if expected_mac and ident["ethaddr"].lower() != expected_mac.lower():
        raise RuntimeError(
            f"Identity mismatch: expected ethaddr={expected_mac}, found ethaddr={ident['ethaddr']!r}!"
        )
    if expected_serial and ident["nSerial"] != expected_serial:
        raise RuntimeError(
            f"Identity mismatch: expected nSerial={expected_serial}, found nSerial={ident['nSerial']!r}!"
        )


def build_flashrom_base_cmd(flashrom_bin: str, programmer: str, chip: str | None) -> list[str]:
    cmd = [flashrom_bin, "-p", programmer]
    if chip:
        cmd.extend(["-c", chip])
    return cmd


def run_cmd(cmd: list[str], dry_run: bool) -> None:
    printable = " ".join(cmd)
    print(f"[CMD] {printable}")
    if dry_run:
        return
    res = subprocess.run(cmd, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"flashrom failed with exit code {res.returncode}: {printable}")


def read_full_flash(
    flashrom_bin: str, programmer: str, chip: str | None, out_path: Path, dry_run: bool
) -> bytes | None:
    cmd = build_flashrom_base_cmd(flashrom_bin, programmer, chip) + ["-r", str(out_path)]
    run_cmd(cmd, dry_run)
    if dry_run:
        return None
    data = out_path.read_bytes()
    if len(data) != FLASH_SIZE:
        raise RuntimeError(f"Backup size mismatch: expected {FLASH_SIZE} B, got {len(data)} B in {out_path}")
    return data


def print_mtd0_summary(label: str, mtd0: bytes, info: dict) -> None:
    print(f"[+] {label}: {len(mtd0)} B, crc32={crc32_hex(mtd0)}, sha256={sha256_hex(mtd0)}")
    blocks_str = ", ".join(f"(0x{d:08x}, {l} B)" for d, l in info["data_blocks"])
    print(
        f"    BootROM TLV: REGCFG={len(info['regcfgs'])}, DATA=[{blocks_str}], "
        f"EXEC=0x{info['entry']:08x}"
    )


def print_mtd1_summary(label: str, ident: dict) -> None:
    print(
        f"[+] {label}: ethaddr={ident['ethaddr'] or '<missing>'}, "
        f"nSerial={ident['nSerial'] or '<missing>'}, "
        f"goi_config={ident['goi_config_len']} chars, "
        f"crc_ok=(primary:{ident['primary_valid']}, redundant:{ident['redundant_valid']})"
    )


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Safe flashrom recovery & isolated mtd0 flasher for Nokia G-010S-P"
    )
    ap.add_argument("--wiring", action="store_true", help="Print 3.3V SPI wiring & hardware checklist and exit")
    ap.add_argument("--mode", choices=["probe", "backup", "mtd0", "full"], help="Operation mode")
    ap.add_argument("--programmer", help="flashrom programmer string (e.g. ch341a_spi, linux_spi:dev=/dev/spidev0.0,spispeed=8000)")
    ap.add_argument("--chip", help="Optional flashrom -c chip name (e.g. S25FL128S......0)")
    ap.add_argument("--image", type=Path, help="Input binary for mtd0 (262144 B) or full (16777216 B) mode")
    ap.add_argument("--backup-dir", type=Path, default=Path("spi_recovery_backups"), help="Directory for automatic backups")
    ap.add_argument("--expected-mac", help="Require matching ethaddr in mtd1 before flashing")
    ap.add_argument("--expected-serial", help="Require matching nSerial in mtd1 before flashing")
    ap.add_argument("--skip-backup", action="store_true", help="Skip mandatory pre-flash 16 MiB chip backup (NOT recommended)")
    ap.add_argument("--dry-run", action="store_true", help="Validate images and print flashrom commands without executing")
    args = ap.parse_args()

    if args.wiring:
        print(WIRING_GUIDE.strip())
        return 0

    if not args.mode:
        ap.error("--mode is required unless --wiring is specified")
    if not args.programmer:
        ap.error("--programmer is required for hardware operations")

    flashrom_bin = shutil.which("flashrom") or "flashrom"
    if not args.dry_run and shutil.which("flashrom") is None:
        print("ERROR: 'flashrom' executable not found on PATH. Install flashrom (or run on Linux/RPi with flashrom).", file=sys.stderr)
        return 2

    if args.mode == "probe":
        run_cmd(build_flashrom_base_cmd(flashrom_bin, args.programmer, args.chip), args.dry_run)
        return 0

    ts = time.strftime("%Y%m%d_%H%M%S")
    if not args.dry_run:
        args.backup_dir.mkdir(parents=True, exist_ok=True)

    if args.mode == "backup":
        out_path = args.backup_dir / f"g010sp_pre_recovery_{ts}.bin"
        data = read_full_flash(flashrom_bin, args.programmer, args.chip, out_path, args.dry_run)
        if data is not None:
            print(f"[+] Backup saved: {out_path} ({len(data)} B, crc32={crc32_hex(data)}, sha256={sha256_hex(data)})")
            try:
                tlv = parse_bootrom_tlv(data[:MTD0_SIZE])
                print_mtd0_summary("Chip mtd0", data[:MTD0_SIZE], tlv)
            except Exception as e:
                print(f"[!] Chip mtd0 TLV warning: {e}")
            ident = inspect_mtd1_identity(data[MTD1_OFFSET : MTD1_OFFSET + MTD1_SIZE])
            print_mtd1_summary("Chip mtd1", ident)
        return 0

    if not args.image:
        ap.error(f"--image is required for --mode {args.mode}")
    if not args.image.is_file():
        print(f"ERROR: Image not found: {args.image}", file=sys.stderr)
        return 2

    img_bytes = args.image.read_bytes()

    if args.mode == "mtd0":
        tlv = parse_bootrom_tlv(img_bytes)
        print_mtd0_summary(f"Input mtd0 ({args.image})", img_bytes, tlv)

        pre_data = None
        if not args.skip_backup:
            pre_path = args.backup_dir / f"g010sp_preflash_{ts}.bin"
            pre_data = read_full_flash(flashrom_bin, args.programmer, args.chip, pre_path, args.dry_run)
            if pre_data is not None:
                ident = inspect_mtd1_identity(pre_data[MTD1_OFFSET : MTD1_OFFSET + MTD1_SIZE])
                print_mtd1_summary("Pre-flash chip mtd1", ident)
                check_identity_guards(ident, args.expected_mac, args.expected_serial)
        elif args.expected_mac or args.expected_serial:
            print("ERROR: Cannot verify --expected-mac / --expected-serial when --skip-backup is set.", file=sys.stderr)
            return 2

        with tempfile.TemporaryDirectory(prefix="g010sp_spi_") as td:
            td_path = Path(td)
            layout_path = td_path / "g010sp_mtd0.layout"
            layout_path.write_text("00000000:0003ffff mtd0\n00040000:00ffffff rest\n", encoding="ascii")

            padded_path = td_path / "g010sp_16M_staged.bin"
            if not args.dry_run:
                tail = pre_data[MTD0_SIZE:] if pre_data is not None else (b"\xff" * (FLASH_SIZE - MTD0_SIZE))
                padded_path.write_bytes(img_bytes + tail)

            write_cmd = build_flashrom_base_cmd(flashrom_bin, args.programmer, args.chip) + [
                "-l", str(layout_path),
                "-i", "mtd0",
                "-N",
                "-w", str(padded_path),
            ]
            run_cmd(write_cmd, args.dry_run)

            post_path = args.backup_dir / f"g010sp_postverify_{ts}.bin"
            post_data = read_full_flash(flashrom_bin, args.programmer, args.chip, post_path, args.dry_run)
            if post_data is not None:
                if post_data[:MTD0_SIZE] != img_bytes:
                    raise RuntimeError(
                        f"POST-FLASH VERIFY FAILED for mtd0! Readback sha256={sha256_hex(post_data[:MTD0_SIZE])}, "
                        f"expected {sha256_hex(img_bytes)}"
                    )
                if pre_data is not None and post_data[MTD1_OFFSET : MTD1_OFFSET + MTD1_SIZE] != pre_data[MTD1_OFFSET : MTD1_OFFSET + MTD1_SIZE]:
                    raise RuntimeError("POST-FLASH VERIFY FAILED: mtd1 changed unexpectedly!")
                print(f"[+] POST-FLASH VERIFIED: mtd0 sha256={sha256_hex(post_data[:MTD0_SIZE])}, mtd1 untouched!")
        return 0

    if args.mode == "full":
        if len(img_bytes) != FLASH_SIZE:
            raise ValueError(f"Expected {FLASH_SIZE} B for --mode full, got {len(img_bytes)} B")
        tlv = parse_bootrom_tlv(img_bytes[:MTD0_SIZE])
        print_mtd0_summary(f"Input full[mtd0] ({args.image})", img_bytes[:MTD0_SIZE], tlv)
        ident = inspect_mtd1_identity(img_bytes[MTD1_OFFSET : MTD1_OFFSET + MTD1_SIZE])
        print_mtd1_summary(f"Input full[mtd1] ({args.image})", ident)
        check_identity_guards(ident, args.expected_mac, args.expected_serial)

        if not args.skip_backup:
            pre_path = args.backup_dir / f"g010sp_preflash_{ts}.bin"
            pre_data = read_full_flash(flashrom_bin, args.programmer, args.chip, pre_path, args.dry_run)
            if pre_data is not None:
                pre_ident = inspect_mtd1_identity(pre_data[MTD1_OFFSET : MTD1_OFFSET + MTD1_SIZE])
                print_mtd1_summary("Pre-flash chip mtd1", pre_ident)

        write_cmd = build_flashrom_base_cmd(flashrom_bin, args.programmer, args.chip) + ["-w", str(args.image)]
        run_cmd(write_cmd, args.dry_run)

        post_path = args.backup_dir / f"g010sp_postverify_{ts}.bin"
        post_data = read_full_flash(flashrom_bin, args.programmer, args.chip, post_path, args.dry_run)
        if post_data is not None:
            if post_data != img_bytes:
                raise RuntimeError(
                    f"POST-FLASH VERIFY FAILED for full 16 MiB! Readback sha256={sha256_hex(post_data)}, "
                    f"expected {sha256_hex(img_bytes)}"
                )
            print(f"[+] POST-FLASH VERIFIED: full 16 MiB sha256={sha256_hex(post_data)}")
        return 0

    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
