#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""
Build and verify the 128 KiB read-only mtd3 ("factory") partition for the
Nokia G-010S-P unified 4-partition OpenWrt v25.12.6 flash layout.

Layout of mtd3_factory.bin (131,072 bytes / 0x20000):
  - 0x00000..0x0FFFF (64 KiB): Non-redundant CRC32-signed U-Boot env vault
    containing only immutable unit identity & hardware configuration keys
    (compatible with `fw_printenv -c /var/run/gpon/fw_env_factory.config`).
  - 0x10000..0x1FFFF (64 KiB): Raw gzipped optical calibration tarball
    decoded from stock `goi_config`, padded with 0x00 bytes (so BusyBox/GNU
    `dd | tar -xzf -` in S45nokia-factory-cal succeeds cleanly with rc=0).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import os
import re
import struct
import sys
import tarfile
import zlib
from pathlib import Path

FLASH_SIZE = 16 * 1024 * 1024
ENV_BLOCK_SIZE = 0x10000
FACTORY_SIZE = 0x20000

FACTORY_KEY_WHITELIST = (
    "ethaddr",
    "nSerial",
    "gSerial",
    "omci_version",
    "sfp_a0_low_128",
    "sfp_a2_info",
    "goi_config",
    "nDyingGaspEnable",
    "olt_type",
    "mib_file",
    "target",
    "tx_fault_pin",
    "asc0",
    "machtype",
)

SENSITIVE_KEYS = {
    "ethaddr",
    "nSerial",
    "gSerial",
    "omci_version",
    "sfp_a0_low_128",
    "sfp_a2_info",
    "goi_config",
}


def parse_env_payload(payload: bytes) -> dict[str, str]:
    env: dict[str, str] = {}
    for entry in payload.split(b"\x00"):
        if not entry:
            break
        if b"=" not in entry:
            continue
        k_bytes, v_bytes = entry.split(b"=", 1)
        key = k_bytes.decode("ascii", errors="replace")
        val = v_bytes.decode("ascii", errors="replace")
        env[key] = val
    return env


def try_decode_env_block(blk: bytes, offset: int) -> dict | None:
    if len(blk) != ENV_BLOCK_SIZE:
        return None
    stored_crc = struct.unpack(">I", blk[:4])[0]
    std_crc = zlib.crc32(blk[4:]) & 0xFFFFFFFF
    red_crc = zlib.crc32(blk[5:]) & 0xFFFFFFFF

    if stored_crc == red_crc:
        return {
            "offset": offset,
            "format": "redundant",
            "flag": blk[4],
            "crc": stored_crc,
            "env": parse_env_payload(blk[5:]),
        }
    if stored_crc == std_crc:
        return {
            "offset": offset,
            "format": "standard",
            "flag": None,
            "crc": stored_crc,
            "env": parse_env_payload(blk[4:]),
        }
    return None


def pick_best_env(candidates: list[dict]) -> dict:
    if len(candidates) == 1:
        return candidates[0]
    a, b = candidates[0], candidates[1]
    fa, fb = a["flag"], b["flag"]
    if fa is None or fb is None:
        return a if len(a["env"]) >= len(b["env"]) else b
    if fa == 0xFF and fb == 0x00:
        return b
    if fb == 0xFF and fa == 0x00:
        return a
    return a if fa >= fb else b


def detect_candidate_offsets(blob_len: int, override_offset: int | None) -> list[int]:
    if override_offset is not None:
        return [override_offset]
    if blob_len == FLASH_SIZE:
        return [0x40000, 0x80000]
    if blob_len >= 0x80000:
        return [0x00000, 0x40000]
    if blob_len >= ENV_BLOCK_SIZE:
        return [0x00000]
    raise ValueError(
        f"Input size {blob_len} B is smaller than one {ENV_BLOCK_SIZE}-byte U-Boot env block."
    )


def decode_goi_config_tarball(raw_goi: str) -> tuple[bytes, dict[str, bytes]]:
    lines = [line for line in raw_goi.replace("@", "\n").splitlines() if line.strip()]
    b64_lines: list[str] = []
    for line in lines:
        if line.startswith("begin-base64 "):
            continue
        if line == "====":
            break
        b64_lines.append(line)
    if not b64_lines:
        raise ValueError("goi_config value does not contain base64 payload lines.")

    gz_bytes = base64.b64decode("".join(b64_lines), validate=True)
    if not gz_bytes.startswith(b"\x1f\x8b"):
        raise ValueError("Decoded goi_config payload is not gzip data (missing 1f 8b magic).")
    if len(gz_bytes) > ENV_BLOCK_SIZE:
        raise ValueError(
            f"Decoded goi_config gzip size ({len(gz_bytes)} B) exceeds {ENV_BLOCK_SIZE} B Region B budget."
        )

    members = inspect_calibration_tarball(gz_bytes)
    return gz_bytes, members


def inspect_calibration_tarball(gz_bytes: bytes) -> dict[str, bytes]:
    members: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(gz_bytes), mode="r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            name = member.name.lstrip("./")
            extracted = tf.extractfile(member)
            if extracted is None:
                continue
            members[name] = extracted.read()

    if "etc/config/goi_config" not in members:
        raise ValueError("Calibration tarball missing 'etc/config/goi_config'.")
    goi_text = members["etc/config/goi_config"].decode("utf-8", errors="replace")
    if "CalibrationTimestamp" not in goi_text:
        raise ValueError("'etc/config/goi_config' missing 'CalibrationTimestamp'.")
    if "etc/optic/goi_table_laser_ref.csv" not in members:
        raise ValueError("Calibration tarball missing 'etc/optic/goi_table_laser_ref.csv'.")
    return members


def build_std_env_region(factory_env: dict[str, str]) -> bytes:
    payload_parts = [f"{k}={factory_env[k]}".encode("ascii") + b"\x00" for k in sorted(factory_env)]
    payload = b"".join(payload_parts) + b"\x00"
    max_payload = ENV_BLOCK_SIZE - 4
    if len(payload) > max_payload:
        raise ValueError(
            f"Serialized factory env ({len(payload)} B) exceeds {max_payload} B Region A limit."
        )
    padded_payload = payload + b"\x00" * (max_payload - len(payload))
    crc = zlib.crc32(padded_payload) & 0xFFFFFFFF
    return struct.pack(">I", crc) + padded_payload


def validate_required_keys(env: dict[str, str], allow_partial: bool) -> None:
    if allow_partial:
        return
    missing = []
    if not env.get("ethaddr"):
        missing.append("ethaddr")
    if not (env.get("nSerial") or env.get("gSerial")):
        missing.append("nSerial/gSerial")
    if not env.get("goi_config"):
        missing.append("goi_config")
    if missing:
        raise ValueError(f"Missing required factory key(s): {', '.join(missing)}")


def format_env_summary(env: dict[str, str], show_values: bool) -> str:
    items = []
    for k in sorted(env):
        v = env[k]
        if show_values or k not in SENSITIVE_KEYS:
            items.append(f"{k}={v!r}")
        else:
            items.append(f"{k}=<redacted {len(v)}B>")
    return ", ".join(items)


def build_factory_image(args: argparse.Namespace) -> int:
    in_path = Path(args.input)
    out_path = Path(args.out)
    raw = in_path.read_bytes()

    override_off = int(args.env_offset, 0) if args.env_offset else None
    offsets = detect_candidate_offsets(len(raw), override_off)

    valid_blocks = []
    for off in offsets:
        if off + ENV_BLOCK_SIZE > len(raw):
            continue
        decoded = try_decode_env_block(raw[off : off + ENV_BLOCK_SIZE], off)
        if decoded is not None:
            valid_blocks.append(decoded)

    if not valid_blocks:
        raise ValueError(
            f"No valid CRC32 U-Boot environment found in {in_path} at offsets {[hex(o) for o in offsets]}."
        )

    best = pick_best_env(valid_blocks)
    src_env = best["env"]
    factory_env = {k: src_env[k] for k in FACTORY_KEY_WHITELIST if k in src_env and src_env[k] != ""}
    validate_required_keys(factory_env, args.allow_partial)

    region_a = build_std_env_region(factory_env)

    if "goi_config" in factory_env:
        gz_bytes, members = decode_goi_config_tarball(factory_env["goi_config"])
        # Pad with 0x00 (not 0xFF): dd bs=4096 skip=16 count=16 | tar -xzf - fails rc=2 on 0xFF trailing bytes.
        region_b = gz_bytes + b"\x00" * (ENV_BLOCK_SIZE - len(gz_bytes))
    else:
        members = {}
        region_b = b"\xFF" * ENV_BLOCK_SIZE

    factory_image = region_a + region_b
    assert len(factory_image) == FACTORY_SIZE

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(factory_image)

    sha = hashlib.sha256(factory_image).hexdigest()
    print(
        f"[+] Selected source env block @ 0x{best['offset']:x} "
        f"({best['format']}, flag={best['flag']}, crc=0x{best['crc']:08x})"
    )
    print(f"[+] Copied {len(factory_env)} whitelist keys: {format_env_summary(factory_env, args.show_values)}")
    if members:
        print(
            f"[+] Verified goi_config gzip tarball ({len(gz_bytes)} B -> padded to 64 KiB with 0x00): "
            + ", ".join(f"{name} ({len(body)} B)" for name, body in sorted(members.items()))
        )
    print(f"[+] Wrote {out_path} ({len(factory_image)} B, sha256={sha})")
    return 0


def verify_factory_image(args: argparse.Namespace) -> int:
    path = Path(args.verify)
    data = path.read_bytes()
    if len(data) != FACTORY_SIZE:
        raise ValueError(f"Expected {FACTORY_SIZE} B mtd3 factory image, got {len(data)} B.")

    region_a = data[:ENV_BLOCK_SIZE]
    decoded = try_decode_env_block(region_a, 0x0)
    if decoded is None or decoded["format"] != "standard":
        raise ValueError("Region A (0x00000..0x0FFFF) failed standard big-endian CRC32 verification.")

    env = decoded["env"]
    validate_required_keys(env, args.allow_partial)

    region_b = data[ENV_BLOCK_SIZE:]
    members: dict[str, bytes] = {}
    if "goi_config" in env:
        if not region_b.startswith(b"\x1f\x8b"):
            raise ValueError("Region B (0x10000..0x1FFFF) does not begin with gzip magic 1f 8b.")
        members = inspect_calibration_tarball(region_b)

    sha = hashlib.sha256(data).hexdigest()
    print(f"[OK] Image size   : {len(data)} B (128 KiB), sha256={sha}")
    print(f"[OK] Region A CRC : 0x{decoded['crc']:08x} (standard big-endian U-Boot env)")
    print(f"[OK] Factory keys : {format_env_summary(env, args.show_values)}")
    if members:
        print(
            "[OK] Region B cal : "
            + ", ".join(f"{name} ({len(body)} B)" for name, body in sorted(members.items()))
        )
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Build or verify 128 KiB RO mtd3 ('factory') image from Nokia G-010S-P stock backup."
    )
    p.add_argument("--input", help="Stock 16 MiB NOR backup or mtd1 U-Boot env dump.")
    p.add_argument("--out", help="Output 128 KiB mtd3_factory.bin path.")
    p.add_argument("--verify", help="Verify an existing 128 KiB mtd3_factory.bin image.")
    p.add_argument("--env-offset", help="Optional explicit hex/decimal offset of stock env block.")
    p.add_argument(
        "--allow-partial",
        action="store_true",
        help="Allow building/verifying without full ethaddr + nSerial + goi_config set.",
    )
    p.add_argument(
        "--show-values",
        action="store_true",
        help="Print unredacted sensitive factory values (MAC/serial/calibration) in stdout summary.",
    )
    args = p.parse_args(argv)
    if args.verify:
        return args
    if not (args.input and args.out):
        p.error("Either --verify <path> OR both --input <path> and --out <path> are required.")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.verify:
            return verify_factory_image(args)
        return build_factory_image(args)
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
