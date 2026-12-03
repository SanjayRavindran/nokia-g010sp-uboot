#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Package Lantiq Falcon cold-boot SPL + LZMA U-Boot uImage into 256 KB BootROM TLV mtd0."""

import argparse
import os
import struct
import zlib

MTD0_SIZE = 262144
UIMAGE_OFFSET = 0x008000

TAG_REGCFG = b"\xff\xdd\x00\x22"
TAG_DATA = b"\xff\xaa\x00\x55"
TAG_EXEC = b"\xff\x88\x00\x77"


def build_mtd0(spl_bytes: bytes, uimage_bytes: bytes, entry_addr: int = 0xBF201000) -> bytes:
    if len(spl_bytes) % 4 != 0:
        spl_bytes += b"\x00" * (4 - (len(spl_bytes) % 4))

    regcfg = TAG_REGCFG + struct.pack("<III", 8, 0xB8000084, 0xFF000204)
    data_rec = TAG_DATA + struct.pack("<II", 4 + len(spl_bytes), entry_addr) + spl_bytes
    exec_rec = TAG_EXEC + struct.pack("<II", 4, entry_addr)
    tlv_blob = regcfg + data_rec + exec_rec

    if len(tlv_blob) > UIMAGE_OFFSET:
        raise ValueError(f"TLV+SPL ({len(tlv_blob)} B) exceeds UIMAGE_OFFSET (0x{UIMAGE_OFFSET:x})")
    if UIMAGE_OFFSET + len(uimage_bytes) > MTD0_SIZE:
        raise ValueError(
            f"Combined mtd0 ({UIMAGE_OFFSET + len(uimage_bytes)} B) exceeds {MTD0_SIZE} B"
        )

    out = bytearray(b"\xff" * MTD0_SIZE)
    out[0 : len(tlv_blob)] = tlv_blob
    out[UIMAGE_OFFSET : UIMAGE_OFFSET + len(uimage_bytes)] = uimage_bytes
    return bytes(out)


def main() -> None:
    p = argparse.ArgumentParser(description="Build BootROM TLV 256KB mtd0 for Lantiq Falcon")
    p.add_argument("--spl", required=True, help="Path to falcon_spl.bin (0xBF201000)")
    p.add_argument("--uimage", required=True, help="Path to LZMA u-boot uImage")
    p.add_argument("--out", required=True, help="Output 262144-byte mtd0 binary")
    p.add_argument("--entry", default="0xBF201000", help="SRAM load/exec address")
    args = p.parse_args()

    with open(args.spl, "rb") as f:
        spl = f.read()
    with open(args.uimage, "rb") as f:
        uimg = f.read()

    entry = int(args.entry, 0)
    mtd0 = build_mtd0(spl, uimg, entry)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "wb") as f:
        f.write(mtd0)

    crc = zlib.crc32(mtd0) & 0xFFFFFFFF
    used = UIMAGE_OFFSET + len(uimg)
    print(
        f"Built {args.out}: {len(mtd0)} B (used {used} B, free {MTD0_SIZE - used} B), "
        f"SPL={len(spl)} B, uImage={len(uimg)} B, crc32=0x{crc:08x}"
    )


if __name__ == "__main__":
    main()
