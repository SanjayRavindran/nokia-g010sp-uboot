#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""
Extract essential stock partitions, BootROM XMODEM recovery payload, Ghidra ELF,
U-Boot environment variables, goi_config optical calibration tables, and Linux
kernel / SquashFS components from a Nokia G-010S-P 16 MiB SPI NOR backup.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import zlib
from pathlib import Path

FLASH_SIZE = 16 * 1024 * 1024
MTD0_OFF, MTD0_SIZE = 0x000000, 0x040000
MTD1_OFF, MTD1_SIZE = 0x040000, 0x080000
MTD2_OFF, MTD2_SIZE = 0x0C0000, 0x740000
MTD5_OFF, MTD5_SIZE = 0x800000, 0x800000
ENV_SIZE = 0x10000

TAG_REGCFG = 0xFFDD0022
TAG_DATA = 0xFFAA0055
TAG_EXEC = 0xFF880077
UIMAGE_MAGIC = 0x27051956

SENSITIVE_ENV_KEYS = {"ethaddr", "nSerial", "gSerial", "goi_config", "omci_version"}
KEY_ENV_SUMMARY = [
    "ethaddr",
    "nSerial",
    "gSerial",
    "committed_image",
    "image0_is_valid",
    "image1_is_valid",
    "bootcmd",
    "baudrate",
    "ipaddr",
    "serverip",
    "gatewayip",
    "ram_addr",
    "max_kernel_size",
    "sgmii_mode",
    "omci_version",
]


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def crc32_hex(data: bytes) -> str:
    return f"0x{zlib.crc32(data) & 0xFFFFFFFF:08x}"


def parse_bootrom_tlvs(mtd0: bytes) -> dict:
    pos = 0
    blocks = []
    payload = b""
    load_addr = None
    entry_addr = None
    tlv_end = None

    while pos + 8 <= len(mtd0):
        tag = struct.unpack_from(">I", mtd0, pos)[0]
        if tag == 0xFFFFFFFF:
            break
        length = struct.unpack_from("<I", mtd0, pos + 4)[0]
        body_start = pos + 8
        body_end = body_start + length
        if body_end > len(mtd0):
            raise ValueError(f"TLV at 0x{pos:06x} overruns mtd0 (len=0x{length:x})")
        body = mtd0[body_start:body_end]

        if tag == TAG_REGCFG:
            pairs = []
            for i in range(0, len(body), 8):
                addr, val = struct.unpack_from("<II", body, i)
                pairs.append({"addr": f"0x{addr:08x}", "val": f"0x{val:08x}"})
            blocks.append({"type": "REGCFG", "offset": f"0x{pos:06x}", "length": length, "pairs": pairs})
        elif tag == TAG_DATA:
            dest = struct.unpack_from("<I", body, 0)[0]
            payload = body[4:]
            load_addr = dest
            blocks.append(
                {
                    "type": "DATA",
                    "offset": f"0x{pos:06x}",
                    "length": length,
                    "dest": f"0x{dest:08x}",
                    "payload_bytes": len(payload),
                }
            )
        elif tag == TAG_EXEC:
            entry_addr = struct.unpack_from("<I", body, 0)[0]
            tlv_end = body_end
            blocks.append(
                {
                    "type": "EXEC",
                    "offset": f"0x{pos:06x}",
                    "length": length,
                    "entry": f"0x{entry_addr:08x}",
                }
            )
            break
        else:
            raise ValueError(f"Unknown TLV tag 0x{tag:08x} at 0x{pos:06x}")
        pos = body_end

    if load_addr is None or entry_addr is None or tlv_end is None:
        raise ValueError("Missing required BootROM DATA or EXEC tag in mtd0")

    return {
        "blocks": blocks,
        "tlv_end": tlv_end,
        "load_addr": load_addr,
        "entry_addr": entry_addr,
        "payload": payload,
    }


def build_elf32_mips_be(payload: bytes, load_addr: int, entry_addr: int) -> bytes:
    """Wrap raw MIPS32r2 BE payload in an ELF32 MSB executable with e_flags=0x70000001."""
    p_offset = 0x1000
    shstrtab = b"\x00.text\x00.shstrtab\x00"
    shstrtab_off = p_offset + len(payload)
    pad_after_str = (4 - ((shstrtab_off + len(shstrtab)) % 4)) % 4
    e_shoff = shstrtab_off + len(shstrtab) + pad_after_str

    e_ident = b"\x7fELF" + bytes([1, 2, 1, 0, 0]) + b"\x00" * 7
    ehdr = struct.pack(
        ">16sHHIIIIIHHHHHH",
        e_ident,
        2,
        8,
        1,
        entry_addr,
        52,
        e_shoff,
        0x70000001,
        52,
        32,
        1,
        40,
        3,
        2,
    )
    phdr = struct.pack(
        ">IIIIIIII",
        1,
        p_offset,
        load_addr,
        load_addr,
        len(payload),
        0x40000,
        7,
        0x1000,
    )
    sh_null = struct.pack(">10I", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    sh_text = struct.pack(">10I", 1, 1, 7, load_addr, p_offset, len(payload), 0, 0, 4, 0)
    sh_str = struct.pack(">10I", 7, 3, 0, 0, shstrtab_off, len(shstrtab), 0, 0, 1, 0)

    elf = bytearray(ehdr + phdr)
    elf.extend(b"\x00" * (p_offset - len(elf)))
    elf.extend(payload)
    elf.extend(shstrtab)
    elf.extend(b"\x00" * pad_after_str)
    elf.extend(sh_null + sh_text + sh_str)
    return bytes(elf)


def parse_env_slot(slot: bytes) -> dict:
    if len(slot) < ENV_SIZE:
        return {"valid": False, "flags": None, "vars": {}, "lines": []}
    crc5 = zlib.crc32(slot[5:ENV_SIZE]) & 0xFFFFFFFF
    crc4 = zlib.crc32(slot[4:ENV_SIZE]) & 0xFFFFFFFF
    s_be, s_le = struct.unpack_from(">I", slot, 0)[0], struct.unpack_from("<I", slot, 0)[0]
    valid = s_be in (crc5, crc4) or s_le in (crc5, crc4)
    hdr = 5 if (s_be == crc5 or s_le == crc5) else 4
    flags = slot[4] if hdr == 5 else None
    raw_vars = slot[hdr:ENV_SIZE]
    end = raw_vars.find(b"\x00\x00")
    if end != -1:
        raw_vars = raw_vars[: end + 1]
    lines = [item.decode("ascii", errors="replace") for item in raw_vars.split(b"\x00") if item]
    vars_dict: dict[str, str] = {}
    for line in lines:
        if "=" in line:
            k, v = line.split("=", 1)
            vars_dict[k] = v
    return {"valid": valid, "flags": flags, "vars": vars_dict, "lines": lines}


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
    return gz_bytes, extracted


def extract_bank_components(bank_bytes: bytes, bank_label: str, out_dir: Path, unpack_rootfs: bool) -> dict:
    info: dict = {"size": len(bank_bytes), "crc32": crc32_hex(bank_bytes)}
    if len(bank_bytes) < 64 or struct.unpack_from(">I", bank_bytes, 0)[0] != UIMAGE_MAGIC:
        info["status"] = "no_uimage_header"
        return info

    magic, hcrc, ts, img_size, load, ep, dcrc, os_, arch, img_type, comp = struct.unpack_from(
        ">IIIIIIIBBBB", bank_bytes, 0
    )
    name = bank_bytes[32:64].split(b"\x00", 1)[0].decode("ascii", errors="replace")
    total_uimage = 64 + img_size
    uimage_blob = bank_bytes[:total_uimage]
    uimage_path = out_dir / f"{bank_label}_kernel.uImage"
    uimage_path.write_bytes(uimage_blob)

    info["uimage"] = {
        "name": name,
        "type": img_type,
        "comp": comp,
        "load": f"0x{load:08x}",
        "ep": f"0x{ep:08x}",
        "size": total_uimage,
        "sha256": sha256_hex(uimage_blob),
        "file": uimage_path.name,
    }

    # If single-file kernel uImage (type=2), SquashFS usually follows immediately at 64 + img_size
    sqfs_off = -1
    if total_uimage + 96 <= len(bank_bytes) and bank_bytes[total_uimage : total_uimage + 4] in (b"hsqs", b"sqsh"):
        sqfs_off = total_uimage
    else:
        for sig in (b"hsqs", b"sqsh"):
            idx = bank_bytes.find(sig, 64)
            if idx != -1:
                sqfs_off = idx
                break

    if sqfs_off != -1 and sqfs_off + 48 <= len(bank_bytes):
        # SquashFS v4 bytes_used is a uint64 LE at offset 40, padded to 4 KiB blocks in image
        bytes_used = struct.unpack_from("<Q", bank_bytes, sqfs_off + 40)[0]
        if 96 <= bytes_used <= (len(bank_bytes) - sqfs_off):
            aligned_size = ((bytes_used + 4095) // 4096) * 4096
            end_off = min(len(bank_bytes), sqfs_off + aligned_size)
            sqfs_blob = bank_bytes[sqfs_off:end_off]
            sqfs_path = out_dir / f"{bank_label}_rootfs.sqfs"
            sqfs_path.write_bytes(sqfs_blob)
            info["squashfs"] = {
                "offset": f"0x{sqfs_off:06x}",
                "bytes_used": bytes_used,
                "extracted_bytes": len(sqfs_blob),
                "sha256": sha256_hex(sqfs_blob),
                "file": sqfs_path.name,
            }
            if unpack_rootfs:
                unsquashfs = shutil.which("unsquashfs")
                if unsquashfs:
                    unpack_dir = out_dir / f"{bank_label}_rootfs_unpacked"
                    if unpack_dir.exists():
                        shutil.rmtree(unpack_dir)
                    res = subprocess.run([unsquashfs, "-no-progress", "-d", str(unpack_dir), str(sqfs_path)])
                    if res.returncode == 2:
                        print(
                            f"[WARN] unsquashfs returned 2 for {sqfs_path.name} "
                            "(likely skipped special device nodes as non-root); continuing.",
                            file=sys.stderr,
                        )
                    elif res.returncode != 0:
                        raise subprocess.CalledProcessError(res.returncode, res.args)
                    info["squashfs"]["unpacked_dir"] = unpack_dir.name
                else:
                    info["squashfs"]["unpack_warning"] = "unsquashfs not found in PATH"

    jffs_off = bank_bytes.find(b"\x19\x85", max(0, sqfs_off if sqfs_off != -1 else 0))
    if jffs_off != -1:
        info["jffs2_first_marker"] = f"0x{jffs_off:06x}"

    return info


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Extract stock partitions, BootROM XMODEM payload, ELF, goi_config, and OS images."
    )
    ap.add_argument("--full-flash", help="Path to 16 MiB (16,777,216 B) full SPI flash backup")
    ap.add_argument("--mtd0", help="Path to standalone 256 KiB mtd0_uboot.bin")
    ap.add_argument("--mtd1", help="Path to standalone 512 KiB mtd1_uboot_env.bin")
    ap.add_argument("--mtd2", help="Path to standalone Bank 0 (mtd2_linux_image0.bin)")
    ap.add_argument("--mtd5", help="Path to standalone Bank 1 (mtd5_image1.bin)")
    ap.add_argument("--out-dir", required=True, help="Output directory for extracted artifacts")
    ap.add_argument(
        "--unpack-rootfs",
        action="store_true",
        help="Attempt to run 'unsquashfs' on extracted SquashFS images if installed",
    )
    ap.add_argument(
        "--redact-report",
        action="store_true",
        help="Redact MACs, GPON serials, and goi_config sizes in EXTRACTION_REPORT.md",
    )
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    cal_dir = out_dir / "calibration"
    optic_dir = cal_dir / "optic"
    optic_dir.mkdir(parents=True, exist_ok=True)

    if args.full_flash:
        full = Path(args.full_flash).read_bytes()
        if len(full) != FLASH_SIZE:
            raise ValueError(f"--full-flash must be {FLASH_SIZE} bytes, got {len(full)}")
        mtd0 = Path(args.mtd0).read_bytes() if args.mtd0 else full[MTD0_OFF : MTD0_OFF + MTD0_SIZE]
        mtd1 = Path(args.mtd1).read_bytes() if args.mtd1 else full[MTD1_OFF : MTD1_OFF + MTD1_SIZE]
        mtd2 = Path(args.mtd2).read_bytes() if args.mtd2 else full[MTD2_OFF : MTD2_OFF + MTD2_SIZE]
        mtd5 = Path(args.mtd5).read_bytes() if args.mtd5 else full[MTD5_OFF : MTD5_OFF + MTD5_SIZE]
    else:
        mtd0 = Path(args.mtd0).read_bytes() if args.mtd0 else None
        mtd1 = Path(args.mtd1).read_bytes() if args.mtd1 else None
        mtd2 = Path(args.mtd2).read_bytes() if args.mtd2 else None
        mtd5 = Path(args.mtd5).read_bytes() if args.mtd5 else None

    if mtd0 is None and mtd1 is None and mtd2 is None and mtd5 is None:
        ap.error("Provide --full-flash or at least one --mtd0 / --mtd1 / --mtd2 / --mtd5 input.")

    manifest: dict = {}

    if mtd0 is not None:
        (out_dir / "mtd0_uboot.bin").write_bytes(mtd0)
        tlv = parse_bootrom_tlvs(mtd0)
        xmodem_blob = mtd0[: tlv["tlv_end"]]
        (out_dir / "stock_bootrom_xmodem.bin").write_bytes(xmodem_blob)
        (out_dir / "stock_uboot_raw.bin").write_bytes(tlv["payload"])
        elf_bytes = build_elf32_mips_be(tlv["payload"], tlv["load_addr"], tlv["entry_addr"])
        (out_dir / "stock_uboot_bf201000.elf").write_bytes(elf_bytes)
        tlv_json = {
            "tlv_end": f"0x{tlv['tlv_end']:06x}",
            "xmodem_bytes": len(xmodem_blob),
            "xmodem_blocks": (len(xmodem_blob) + 127) // 128,
            "load_addr": f"0x{tlv['load_addr']:08x}",
            "entry_addr": f"0x{tlv['entry_addr']:08x}",
            "xmodem_sha256": sha256_hex(xmodem_blob),
            "raw_payload_bytes": len(tlv["payload"]),
            "elf_sha256": sha256_hex(elf_bytes),
            "blocks": tlv["blocks"],
        }
        (out_dir / "bootrom_tlvs.json").write_text(json.dumps(tlv_json, indent=2) + "\n", encoding="utf-8")
        manifest["mtd0"] = tlv_json

    if mtd1 is not None:
        (out_dir / "mtd1_uboot_env.bin").write_bytes(mtd1)
        env0 = parse_env_slot(mtd1[: MTD1_SIZE // 2])
        env1 = parse_env_slot(mtd1[MTD1_SIZE // 2 :])
        (out_dir / "env_primary.txt").write_text("\n".join(env0["lines"]) + "\n", encoding="utf-8")
        (out_dir / "env_redundant.txt").write_text("\n".join(env1["lines"]) + "\n", encoding="utf-8")

        active = env0 if env0["valid"] else env1
        summary_vars = {k: active["vars"][k] for k in KEY_ENV_SUMMARY if k in active["vars"]}
        id_json = {
            "primary_valid": env0["valid"],
            "primary_flags": env0["flags"],
            "redundant_valid": env1["valid"],
            "redundant_flags": env1["flags"],
            "var_count": len(active["vars"]),
            "key_vars": summary_vars,
        }
        (out_dir / "identity_and_gpon.json").write_text(json.dumps(id_json, indent=2) + "\n", encoding="utf-8")

        cal_files = []
        goi_val = env0["vars"].get("goi_config") or env1["vars"].get("goi_config")
        if goi_val:
            (cal_dir / "goi_config.b64").write_text(goi_val + "\n", encoding="utf-8")
            gz_bytes, members = decode_goi_config(goi_val)
            (cal_dir / "goi_config.tar.gz").write_bytes(gz_bytes)
            for fname, content in members.items():
                (optic_dir / fname).write_bytes(content)
                cal_files.append({"name": fname, "bytes": len(content), "sha256": sha256_hex(content)})

        manifest["mtd1"] = {
            "primary_valid": env0["valid"],
            "redundant_valid": env1["valid"],
            "var_count": len(active["vars"]),
            "key_vars": (
                {k: ("<REDACTED>" if k in SENSITIVE_ENV_KEYS else v) for k, v in summary_vars.items()}
                if args.redact_report
                else summary_vars
            ),
            "calibration_files": cal_files,
        }

    if mtd2 is not None:
        (out_dir / "mtd2_linux_image0.bin").write_bytes(mtd2)
        manifest["bank0"] = extract_bank_components(mtd2, "bank0", out_dir, args.unpack_rootfs)

    if mtd5 is not None:
        (out_dir / "mtd5_image1.bin").write_bytes(mtd5)
        manifest["bank1"] = extract_bank_components(mtd5, "bank1", out_dir, args.unpack_rootfs)

    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    # Render concise Markdown extraction report
    lines = ["# Stock Partition Extraction Report\n"]
    if "mtd0" in manifest:
        m0 = manifest["mtd0"]
        lines.append("## `mtd0` (BootROM TLV + Stock U-Boot)")
        lines.append(f"- **XMODEM-CRC Recovery Payload (`stock_bootrom_xmodem.bin`):** `{m0['xmodem_bytes']}` B (`tlv_end={m0['tlv_end']}`, `{m0['xmodem_blocks']}` blocks, `sha256={m0['xmodem_sha256']}`)")
        lines.append(f"- **Raw Payload (`stock_uboot_raw.bin`):** `{m0['raw_payload_bytes']}` B @ `{m0['load_addr']}`")
        lines.append(f"- **Ghidra ELF (`stock_uboot_bf201000.elf`):** `sha256={m0['elf_sha256']}`\n")
    if "mtd1" in manifest:
        m1 = manifest["mtd1"]
        lines.append("## `mtd1` (Environment & `goi_config` Optical Calibration)")
        lines.append(f"- **Slots:** primary valid=`{m1['primary_valid']}`, redundant valid=`{m1['redundant_valid']}`, vars=`{m1['var_count']}`")
        lines.append(f"- **Calibration files extracted (`calibration/optic/`):** `{len(m1['calibration_files'])}` files ({', '.join(c['name'] for c in m1['calibration_files'])})")
        for k, v in m1["key_vars"].items():
            lines.append(f"  - `{k}={v}`")
        lines.append("")
    for bank_key in ("bank0", "bank1"):
        if bank_key in manifest:
            b = manifest[bank_key]
            lines.append(f"## `{bank_key}`")
            if "uimage" in b:
                u = b["uimage"]
                lines.append(f"- **Kernel (`{u['file']}`):** `{u['name']}` (`{u['size']}` B, `load={u['load']}`, `ep={u['ep']}`, `sha256={u['sha256']}`)")
            if "squashfs" in b:
                s = b["squashfs"]
                lines.append(f"- **RootFS (`{s['file']}`):** offset `{s['offset']}`, `{s['extracted_bytes']}` B (`bytes_used={s['bytes_used']}`, `sha256={s['sha256']}`)")
            if "jffs2_first_marker" in b:
                lines.append(f"- **JFFS2 overlay marker:** `{b['jffs2_first_marker']}`")
            lines.append("")

    (out_dir / "EXTRACTION_REPORT.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"[+] Stock extraction complete in {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
