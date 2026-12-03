#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""
Full 16 MiB SPI NOR flash backup, goi_config calibration extractor, and offline
backup integrity verifier for Nokia G-010S-P SFP ONT modules (PEB98035 / S25FL128S).

Supports:
  1. Live SSH backup over LAN/management jump host (stdlib subprocess ssh only;
     no paramiko dependency and no hardcoded IPs/credentials).
  2. Offline --verify-existing check against any existing backup directory to
     validate 16,777,216-byte image integrity, mtd0 BootROM TLVs, mtd1 CRC32 +
     goi_config decodeability, and SHA256SUMS.txt manifests.
  3. --dry-run inspection of the planned remote commands.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import re
import struct
import subprocess
import sys
import tarfile
import zlib
from pathlib import Path

FLASH_SIZE = 16 * 1024 * 1024  # 16,777,216 bytes
MTD0_SIZE = 256 * 1024         # 262,144 bytes
MTD1_OFFSET = 0x40000
MTD1_SIZE = 512 * 1024         # 524,288 bytes
ENV_SIZE = 0x10000             # 65,536 bytes

TAG_REGCFG = 0xFFDD0022
TAG_DATA = 0xFFAA0055
TAG_EXEC = 0xFF880077

DIAG_COMMANDS = [
    ("uboot_env.txt", "fw_printenv"),
    ("proc_mtd.txt", "cat /proc/mtd"),
    ("proc_cmdline.txt", "cat /proc/cmdline"),
    ("proc_cpuinfo.txt", "cat /proc/cpuinfo"),
    ("proc_partitions.txt", "cat /proc/partitions"),
    ("ifconfig.txt", "ifconfig -a"),
    ("uci_network.txt", "uci show network 2>/dev/null || true"),
    ("uci_gpon.txt", "uci show gpon 2>/dev/null || true"),
    ("sfp_eeprom_config.txt", "cat /etc/config/sfp_eeprom 2>/dev/null || true"),
    ("onu_gtcsng.txt", "/opt/lantiq/bin/onu gtcsng 2>/dev/null || true"),
    ("onu_ploamsg.txt", "/opt/lantiq/bin/onu ploamsg 2>/dev/null || true"),
    ("onu_lanpsg.txt", "/opt/lantiq/bin/onu lanpsg 0 2>/dev/null || true"),
    ("sfp_eeprom_a0_hex.txt", "/opt/lantiq/bin/sfp_i2c -d0 -n256 2>/dev/null || true"),
    ("sfp_eeprom_a2_hex.txt", "/opt/lantiq/bin/sfp_i2c -d1 -n256 2>/dev/null || true"),
]

OPTIC_FILES = [
    "goi_table_laser_ref.csv",
    "goi_table_vapd_bd.csv",
    "goi_table_laser_ref_base.csv",
    "goi_table_rssi1490_corr.csv",
    "goi_table_text_corr.csv",
    "goi_age",
    "goi_config",
]

PART_FILENAME_MAP = {
    "uboot": "mtd0_uboot.bin",
    "uboot_env": "mtd1_uboot_env.bin",
    "linux": "mtd2_linux_image0.bin",
    "image0": "mtd2_linux_image0.bin",
    "rootfs": "mtd3_rootfs.bin",
    "rootfs_data": "mtd4_rootfs_data.bin",
    "image1": "mtd5_image1.bin",
    "firmware": "mtd2_firmware.bin",
}


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def md5_hex(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def crc32_hex(data: bytes) -> str:
    return f"0x{zlib.crc32(data) & 0xFFFFFFFF:08x}"


def validate_mtd0_tlv(mtd0: bytes) -> dict:
    if len(mtd0) < 16 or len(mtd0) > MTD0_SIZE:
        raise ValueError(f"Unexpected mtd0 size: {len(mtd0)} bytes")
    off = 0
    regcfgs = 0
    data_blocks = 0
    entry = None
    tlv_end = None
    while off + 8 <= len(mtd0):
        tag = struct.unpack_from(">I", mtd0, off)[0]
        if tag == 0xFFFFFFFF:
            break
        length = struct.unpack_from("<I", mtd0, off + 4)[0]
        if off + 8 + length > len(mtd0):
            raise ValueError(f"Truncated BootROM TLV at 0x{off:06x}")
        payload = mtd0[off + 8 : off + 8 + length]
        if tag == TAG_REGCFG:
            regcfgs += 1
        elif tag == TAG_DATA:
            data_blocks += 1
        elif tag == TAG_EXEC:
            entry = struct.unpack_from("<I", payload, 0)[0]
            tlv_end = off + 8 + length
            break
        else:
            raise ValueError(f"Unknown BootROM TLV tag 0x{tag:08x} at 0x{off:06x}")
        off += 8 + length
    if not data_blocks or entry is None or tlv_end is None:
        raise ValueError("Missing DATA/EXEC BootROM TLV tags in mtd0")
    return {"regcfgs": regcfgs, "data_blocks": data_blocks, "entry": entry, "tlv_end": tlv_end}


def parse_env_slot(slot: bytes) -> dict:
    if len(slot) < ENV_SIZE:
        return {"valid": False, "flags": None, "vars": {}}
    crc5 = zlib.crc32(slot[5:ENV_SIZE]) & 0xFFFFFFFF
    crc4 = zlib.crc32(slot[4:ENV_SIZE]) & 0xFFFFFFFF
    s_be, s_le = struct.unpack_from(">I", slot, 0)[0], struct.unpack_from("<I", slot, 0)[0]
    valid = s_be in (crc5, crc4) or s_le in (crc5, crc4)
    hdr = 5 if (s_be in (crc5,) or s_le in (crc5,)) else 4
    flags = slot[4] if hdr == 5 else None
    raw_vars = slot[hdr:ENV_SIZE]
    end = raw_vars.find(b"\x00\x00")
    if end != -1:
        raw_vars = raw_vars[: end + 1]
    vars_dict: dict[str, str] = {}
    for item in raw_vars.split(b"\x00"):
        if b"=" in item:
            k, v = item.split(b"=", 1)
            vars_dict[k.decode("ascii", errors="replace")] = v.decode("ascii", errors="replace")
    return {"valid": valid, "flags": flags, "vars": vars_dict}


def decode_goi_config(goi_val: str) -> tuple[bytes, dict[str, bytes]]:
    clean = goi_val.strip()
    clean = re.sub(r"^begin-base64\s+\d+\s+[^@\s]+@?", "", clean)
    clean = clean.replace("====@", "").replace("====", "").replace("@", "")
    clean = re.sub(r"\s+", "", clean)
    gz_bytes = base64.b64decode(clean)
    extracted: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(gz_bytes), mode="r:gz") as tf:
        for member in tf.getmembers():
            if member.isfile():
                fobj = tf.extractfile(member)
                if fobj is not None:
                    extracted[os.path.basename(member.name)] = fobj.read()
    if not extracted:
        raise ValueError("goi_config tar archive decoded empty")
    return gz_bytes, extracted


def parse_proc_mtd(text: str) -> list[dict]:
    parts = []
    for line in text.splitlines():
        m = re.match(r'^(mtd\d+):\s+([0-9a-fA-F]+)\s+([0-9a-fA-F]+)\s+"([^"]+)"', line.strip())
        if m:
            dev, size_hex, erase_hex, name = m.groups()
            parts.append(
                {
                    "dev": dev,
                    "ro_dev": f"{dev}ro",
                    "size": int(size_hex, 16),
                    "erasesize": int(erase_hex, 16),
                    "name": name,
                    "filename": PART_FILENAME_MAP.get(name, f"{dev}_{name}.bin"),
                }
            )
    return parts


def build_ssh_base(args: argparse.Namespace) -> list[str]:
    cmd = ["ssh"]
    if args.ssh_key:
        cmd.extend(["-i", args.ssh_key])
    if args.jump_host:
        cmd.extend(["-J", args.jump_host])
    if int(args.port) != 22:
        cmd.extend(["-p", str(args.port)])
    cmd.extend(["-o", "StrictHostKeyChecking=accept-new"])
    if not args.no_legacy_ssh:
        # Stock OpenWrt 14.07_ltq Dropbear often requires ssh-rsa enabled in OpenSSH 9+
        cmd.extend(["-o", "HostKeyAlgorithms=+ssh-rsa", "-o", "PubkeyAcceptedAlgorithms=+ssh-rsa"])
    cmd.append(f"{args.user}@{args.host}")
    return cmd


def run_ont_ssh(ssh_base: list[str], remote_cmd: str, binary: bool = False) -> bytes | str:
    wrapped = f"export PATH=/bin:/sbin:/usr/bin:/usr/sbin:/opt/lantiq/bin:$PATH; {remote_cmd}"
    res = subprocess.run(ssh_base + [wrapped], capture_output=True)
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="replace")
        raise RuntimeError(f"SSH command failed ({res.returncode}): {remote_cmd}\n{err}")
    if binary:
        return res.stdout
    return res.stdout.decode("utf-8", errors="replace").strip()


def run_live_backup(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir)
    cal_dir = out_dir / "calibration"
    optic_dir = cal_dir / "optic"
    ssh_base = build_ssh_base(args)

    if args.dry_run:
        print("=== DRY-RUN: FULL 16 MiB SPI NOR SSH BACKUP PLAN ===")
        print(f"SSH Target  : {' '.join(ssh_base)}")
        print(f"Output Dir  : {out_dir}")
        print("Step 1      : Dump env, /proc/mtd, UCI, ONU status, SFP A0h/A2h EEPROM")
        print("Step 2      : Extract & decode goi_config + /etc/optic/*")
        print("Step 3      : Tar & stream /overlay")
        print("Step 4      : Parse /proc/mtd, md5sum each /dev/mtdXro, stream & verify MD5")
        print("Step 5      : Assemble & verify exact 16,777,216 B full_flash_16MB.bin")
        print("Step 6      : Validate mtd0 TLV + mtd1 CRC32 + write SHA256SUMS/MD5SUMS")
        return 0

    out_dir.mkdir(parents=True, exist_ok=True)
    optic_dir.mkdir(parents=True, exist_ok=True)

    print(f"[1/6] Dumping system metadata & EEPROM tables from {args.user}@{args.host}...")
    for fname, cmd in DIAG_COMMANDS:
        txt = run_ont_ssh(ssh_base, cmd, binary=False)
        (out_dir / fname).write_text(txt + "\n", encoding="utf-8")
        print(f"  Saved {fname} ({len(txt)} chars)")

    proc_mtd_text = (out_dir / "proc_mtd.txt").read_text(encoding="utf-8")
    parts = parse_proc_mtd(proc_mtd_text)
    if not parts:
        raise RuntimeError(f"Could not parse /proc/mtd output:\n{proc_mtd_text}")

    print("[2/6] Extracting factory goi_config optical calibration...")
    goi_line = run_ont_ssh(ssh_base, "fw_printenv goi_config 2>/dev/null || true", binary=False)
    decoded_cal_files: list[str] = []
    if "goi_config=" in goi_line:
        goi_val = goi_line.split("goi_config=", 1)[1].strip()
        (cal_dir / "goi_config.b64").write_text(goi_val + "\n", encoding="utf-8")
        gz_bytes, members = decode_goi_config(goi_val)
        (cal_dir / "goi_config.tar.gz").write_bytes(gz_bytes)
        for mname, mbytes in members.items():
            (optic_dir / mname).write_bytes(mbytes)
            decoded_cal_files.append(mname)
        print(f"  Decoded {len(decoded_cal_files)} optical calibration files from goi_config")
    else:
        print("  [WARN] fw_printenv goi_config not found; checking /etc/optic/ directly")

    fs_optic_dir = cal_dir / "fs_optic"
    fs_optic_dir.mkdir(exist_ok=True)
    for of in OPTIC_FILES:
        raw_of = run_ont_ssh(
            ssh_base,
            f"cat /etc/optic/{of} 2>/dev/null || cat /overlay/etc/optic/{of} 2>/dev/null || true",
            binary=True,
        )
        if raw_of:
            (fs_optic_dir / of).write_bytes(raw_of)

    print("[3/6] Streaming /overlay archive...")
    overlay_tar = run_ont_ssh(ssh_base, "tar -czf - /overlay 2>/dev/null || true", binary=True)
    if overlay_tar:
        (out_dir / "overlay_backup.tar.gz").write_bytes(overlay_tar)
        print(f"  Saved overlay_backup.tar.gz ({len(overlay_tar)} bytes)")

    print("[4/6] Dumping all MTD partitions & verifying on-ONT MD5...")
    part_records = []
    downloaded_by_name: dict[str, Path] = {}
    for p in parts:
        ro = p["ro_dev"]
        md5_out = run_ont_ssh(ssh_base, f"md5sum /dev/{ro}", binary=False)
        m = re.search(r"([0-9a-fA-F]{32})\s+/dev/", md5_out)
        if not m:
            raise RuntimeError(f"Failed to compute on-ONT md5sum for /dev/{ro}: {md5_out}")
        ont_md5 = m.group(1).lower()

        blob = run_ont_ssh(ssh_base, f"cat /dev/{ro}", binary=True)
        host_md5 = md5_hex(blob)
        if host_md5 != ont_md5:
            raise RuntimeError(
                f"MD5 mismatch on /dev/{ro}! ONT={ont_md5}, Host={host_md5}"
            )
        if len(blob) != p["size"]:
            raise RuntimeError(
                f"Size mismatch on /dev/{ro}: expected {p['size']} B, got {len(blob)} B"
            )
        dst = out_dir / p["filename"]
        dst.write_bytes(blob)
        downloaded_by_name[p["name"]] = dst
        part_records.append(
            {
                "dev": p["dev"],
                "name": p["name"],
                "filename": p["filename"],
                "size": len(blob),
                "md5": host_md5,
                "sha256": sha256_hex(blob),
                "crc32": crc32_hex(blob),
            }
        )
        print(f"  Verified {p['filename']} ({len(blob)} B, md5={host_md5})")

    print("[5/6] Assembling full 16,777,216-byte NOR image...")
    if {"uboot", "uboot_env", "linux", "image1"} <= downloaded_by_name.keys():
        full_order = ["uboot", "uboot_env", "linux", "image1"]
    elif {"uboot", "uboot_env", "image0", "image1"} <= downloaded_by_name.keys():
        full_order = ["uboot", "uboot_env", "image0", "image1"]
    elif {"uboot", "uboot_env", "firmware"} <= downloaded_by_name.keys():
        full_order = ["uboot", "uboot_env", "firmware"]
    else:
        raise RuntimeError(f"Cannot determine contiguous 16 MiB layout from MTDs: {list(downloaded_by_name)}")

    full_bytes = b"".join(downloaded_by_name[k].read_bytes() for k in full_order)
    if len(full_bytes) != FLASH_SIZE:
        raise RuntimeError(f"Assembled flash size {len(full_bytes)} != {FLASH_SIZE}")
    full_path = out_dir / "full_flash_16MB.bin"
    full_path.write_bytes(full_bytes)
    print(f"  Wrote full_flash_16MB.bin ({len(full_bytes)} B, sha256={sha256_hex(full_bytes)})")

    print("[6/6] Running structural checks & writing SHA256SUMS.txt / MD5SUMS.txt...")
    tlv_info = validate_mtd0_tlv(downloaded_by_name["uboot"].read_bytes())
    mtd1_bytes = downloaded_by_name["uboot_env"].read_bytes()
    env0 = parse_env_slot(mtd1_bytes[: MTD1_SIZE // 2])
    env1 = parse_env_slot(mtd1_bytes[MTD1_SIZE // 2 :])

    summary = {
        "flash_size": len(full_bytes),
        "full_flash_sha256": sha256_hex(full_bytes),
        "full_flash_crc32": crc32_hex(full_bytes),
        "mtd0_tlv": tlv_info,
        "mtd1_env0_valid": env0["valid"],
        "mtd1_env1_valid": env1["valid"],
        "ethaddr": env0["vars"].get("ethaddr") or env1["vars"].get("ethaddr"),
        "nSerial": env0["vars"].get("nSerial") or env1["vars"].get("nSerial"),
        "committed_image": env0["vars"].get("committed_image"),
        "goi_config_decoded_files": sorted(decoded_cal_files),
        "partitions": part_records,
    }
    (out_dir / "BACKUP_SUMMARY.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    sha_lines = []
    md5_lines = []
    for p in sorted(out_dir.rglob("*")):
        if not p.is_file() or p.name in ("SHA256SUMS.txt", "MD5SUMS.txt"):
            continue
        rel = p.relative_to(out_dir).as_posix()
        data = p.read_bytes()
        sha_lines.append(f"{sha256_hex(data)}  {rel}")
        md5_lines.append(f"{md5_hex(data)}  {rel}")
    (out_dir / "SHA256SUMS.txt").write_text("\n".join(sha_lines) + "\n", encoding="utf-8")
    (out_dir / "MD5SUMS.txt").write_text("\n".join(md5_lines) + "\n", encoding="utf-8")

    print(
        f"[+] BACKUP COMPLETE: {full_path} | mtd0 TLV tlv_end=0x{tlv_info['tlv_end']:06x} | "
        f"env_valid=({env0['valid']},{env1['valid']})"
    )
    return 0


def verify_existing_backup(backup_dir: Path) -> int:
    if not backup_dir.is_dir():
        raise FileNotFoundError(f"Backup directory not found: {backup_dir}")

    full_path = None
    for cand in ("full_flash_16MB.bin", "full_flash_16mb.bin"):
        if (backup_dir / cand).is_file():
            full_path = backup_dir / cand
            break
    if full_path is None:
        raise FileNotFoundError(f"No full_flash_16MB.bin found in {backup_dir}")

    full_bytes = full_path.read_bytes()
    if len(full_bytes) != FLASH_SIZE:
        raise ValueError(f"{full_path} size is {len(full_bytes)} B, expected {FLASH_SIZE} B")

    # Verify individual partitions if present
    mtd0 = (backup_dir / "mtd0_uboot.bin").read_bytes() if (backup_dir / "mtd0_uboot.bin").is_file() else full_bytes[:MTD0_SIZE]
    mtd1 = (
        (backup_dir / "mtd1_uboot_env.bin").read_bytes()
        if (backup_dir / "mtd1_uboot_env.bin").is_file()
        else full_bytes[MTD1_OFFSET : MTD1_OFFSET + MTD1_SIZE]
    )

    if (backup_dir / "mtd0_uboot.bin").is_file() and mtd0 != full_bytes[:MTD0_SIZE]:
        raise ValueError("mtd0_uboot.bin does not match bytes 0x000000..0x03FFFF of full_flash_16MB.bin")
    if (backup_dir / "mtd1_uboot_env.bin").is_file() and mtd1 != full_bytes[MTD1_OFFSET : MTD1_OFFSET + MTD1_SIZE]:
        raise ValueError("mtd1_uboot_env.bin does not match bytes 0x040000..0x0BFFFF of full_flash_16MB.bin")

    if (backup_dir / "mtd2_linux_image0.bin").is_file() and (backup_dir / "mtd5_image1.bin").is_file():
        mtd2 = (backup_dir / "mtd2_linux_image0.bin").read_bytes()
        mtd5 = (backup_dir / "mtd5_image1.bin").read_bytes()
        if mtd0 + mtd1 + mtd2 + mtd5 != full_bytes:
            raise ValueError("Concatenation (mtd0 + mtd1 + mtd2 + mtd5) does not match full_flash_16MB.bin")

    tlv = validate_mtd0_tlv(mtd0)
    env0 = parse_env_slot(mtd1[: MTD1_SIZE // 2])
    env1 = parse_env_slot(mtd1[MTD1_SIZE // 2 :])
    if not (env0["valid"] or env1["valid"]):
        raise ValueError("Both primary and redundant mtd1 env slots failed CRC32 validation!")

    goi_val = env0["vars"].get("goi_config") or env1["vars"].get("goi_config")
    if not goi_val:
        raise ValueError("goi_config missing from valid mtd1 env slot!")
    _, members = decode_goi_config(goi_val)

    # Check SHA256SUMS.txt if present
    sha_manifest = backup_dir / "SHA256SUMS.txt"
    checked_manifest = 0
    if sha_manifest.is_file():
        for line in sha_manifest.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split(None, 1)
            if len(parts) != 2:
                continue
            exp_sha, fname = parts[0].lower(), parts[1].lstrip("*")
            target = backup_dir / fname
            if target.is_file():
                act_sha = sha256_hex(target.read_bytes())
                if act_sha != exp_sha:
                    raise ValueError(f"SHA256SUMS mismatch on {fname}: {act_sha} != {exp_sha}")
                checked_manifest += 1

    print("=== BACKUP VERIFICATION PASSED ===")
    print(f"Directory      : {backup_dir}")
    print(f"Full 16 MiB    : {full_path.name} ({len(full_bytes)} B, crc32={crc32_hex(full_bytes)}, sha256={sha256_hex(full_bytes)})")
    print(f"mtd0 TLV       : OK (tlv_end=0x{tlv['tlv_end']:06x}, entry=0x{tlv['entry']:08x}, crc32={crc32_hex(mtd0)})")
    print(f"mtd1 Env       : OK (primary={env0['valid']}, redundant={env1['valid']}, crc32={crc32_hex(mtd1)})")
    print(f"goi_config     : OK ({len(members)} optic files: {', '.join(sorted(members))})")
    print(f"SHA256SUMS.txt : Verified {checked_manifest} listed files")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Full 16 MiB SPI NOR flash backup and verifier for Nokia G-010S-P SFP ONT."
    )
    p.add_argument("--verify-existing", help="Offline verify an existing backup directory and exit")
    p.add_argument("--host", default="192.168.1.10", help="Target ONT IP/hostname (default: 192.168.1.10)")
    p.add_argument("--user", default="root", help="SSH username on ONT (default: root)")
    p.add_argument("--port", default=22, type=int, help="SSH port on ONT (default: 22)")
    p.add_argument("--jump-host", help="Optional SSH jump host (-J user@host)")
    p.add_argument("--ssh-key", help="Optional SSH private key path (-i)")
    p.add_argument(
        "--no-legacy-ssh",
        action="store_true",
        help="Disable legacy ssh-rsa HostKeyAlgorithms/PubkeyAcceptedAlgorithms flags",
    )
    p.add_argument("--out-dir", help="Destination directory for full backup")
    p.add_argument("--dry-run", action="store_true", help="Print SSH backup plan without connecting")
    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        if args.verify_existing:
            return verify_existing_backup(Path(args.verify_existing))
        if not args.out_dir:
            parser.error("--out-dir is required unless --verify-existing is used.")
        return run_live_backup(args)
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
