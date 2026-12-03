#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""
Parse Lantiq Falcon BootROM TLV container (mtd0_uboot.bin) and U-Boot
environment (mtd1_uboot_env.bin), extract the raw MIPS32r2 BE U-Boot image,
dump the compiled-in __u_boot_cmd command table, and wrap the payload in a
minimal ELF32 MSB image mapped at 0xbf201000 for Ghidra/@rea analysis.
"""

import argparse
import os
import struct
import zlib

BASE_ADDR = 0xBF201000
TAG_REGCFG = b"\xff\xdd\x00\x22"
TAG_DATA = b"\xff\xaa\x00\x55"
TAG_EXEC = b"\xff\x88\x00\x77"


def parse_bootrom_tlvs(data: bytes):
    """Parse Lantiq Falcon BootROM TLV blocks from mtd0_uboot.bin."""
    pos = 0
    blocks = []
    raw_payload = None
    load_addr = None
    entry_addr = None

    while pos + 8 <= len(data):
        tag = data[pos : pos + 4]
        if tag == b"\xff\xff\xff\xff":
            break
        length = struct.unpack_from("<I", data, pos + 4)[0]
        body_start = pos + 8
        body_end = body_start + length
        if body_end > len(data):
            raise ValueError(f"TLV at 0x{pos:06x} overruns file (len=0x{length:x})")
        body = data[body_start:body_end]

        if tag == TAG_REGCFG:
            pairs = []
            for i in range(0, len(body), 8):
                addr, val = struct.unpack_from("<II", body, i)
                pairs.append((addr, val))
            blocks.append(("REGCFG", pos, length, pairs))
        elif tag == TAG_DATA:
            dest = struct.unpack_from("<I", body, 0)[0]
            payload = body[4:]
            load_addr = dest
            raw_payload = payload
            blocks.append(("DATA", pos, length, (dest, len(payload))))
        elif tag == TAG_EXEC:
            entry = struct.unpack_from("<I", body, 0)[0]
            entry_addr = entry
            blocks.append(("EXEC", pos, length, entry))
        else:
            raise ValueError(f"Unknown TLV tag {tag.hex()} at 0x{pos:06x}")

        pos = body_end

    trailing = data[pos:]
    all_ff = all(b == 0xFF for b in trailing)
    return {
        "blocks": blocks,
        "end_offset": pos,
        "trailing_len": len(trailing),
        "trailing_all_ff": all_ff,
        "load_addr": load_addr,
        "entry_addr": entry_addr,
        "payload": raw_payload,
    }


def read_cstr(buf: bytes, vaddr: int, base: int = BASE_ADDR, max_len: int = 256):
    off = vaddr - base
    if off < 0 or off >= len(buf):
        return None
    end = buf.find(b"\x00", off, min(len(buf), off + max_len))
    if end == -1:
        return None
    raw = buf[off:end]
    try:
        s = raw.decode("ascii")
    except UnicodeDecodeError:
        return None
    if not all(32 <= ord(c) < 127 or c in "\n\r\t" for c in s):
        return None
    return s


def scan_uboot_cmds(payload: bytes, base: int = BASE_ADDR):
    """Scan for struct cmd_tbl_s arrays in the raw U-Boot binary."""
    end_addr = base + len(payload)

    def in_range(a):
        return base <= a < end_addr

    # Try 28-byte (help + complete), 24-byte (with help), and 20-byte (without help) layouts
    for stride, has_help, has_complete in ((28, True, True), (24, True, False), (20, False, False)):
        candidates = []
        for off in range(0, len(payload) - stride + 1, 4):
            nwords = stride // 4
            words = struct.unpack_from(f">{nwords}I", payload, off)
            name_ptr, maxargs, rep, cmd_ptr, usage_ptr = words[:5]
            help_ptr = words[5] if has_help else 0
            comp_ptr = words[6] if has_complete else 0
            if not (in_range(name_ptr) and in_range(cmd_ptr)):
                continue
            if not (1 <= maxargs <= 64 and rep in (0, 1)):
                continue
            if usage_ptr != 0 and not in_range(usage_ptr):
                continue
            if has_help and help_ptr != 0 and not in_range(help_ptr):
                continue
            if has_complete and comp_ptr != 0 and not in_range(comp_ptr):
                continue
            name = read_cstr(payload, name_ptr, base, 32)
            if not name or not (1 <= len(name) <= 24):
                continue
            if not all(c.isalnum() or c in "_-.?+" for c in name):
                continue
            usage = read_cstr(payload, usage_ptr, base, 256) if usage_ptr else ""
            if usage_ptr and usage is None:
                continue
            candidates.append(
                (off, base + off, name, maxargs, rep, cmd_ptr, usage_ptr, help_ptr, usage)
            )

        # Find contiguous runs of >= 10 entries at this stride
        if len(candidates) >= 10:
            # Group by consecutive offsets
            by_off = {c[0]: c for c in candidates}
            visited = set()
            runs = []
            for c in candidates:
                if c[0] in visited:
                    continue
                cur = c[0]
                while cur - stride in by_off:
                    cur -= stride
                run = []
                while cur in by_off:
                    visited.add(cur)
                    run.append(by_off[cur])
                    cur += stride
                if len(run) >= 10:
                    runs.append(run)
            if runs:
                runs.sort(key=len, reverse=True)
                return stride, has_help, runs[0]
    return None, None, []


def inspect_tail_records(payload: bytes):
    """Inspect trailing metadata/relocation entries near the end of payload."""
    # Look backwards for 0xBF2x addresses or structured blocks in the last 512 bytes
    tail_start = max(0, len(payload) - 256)
    lines = []
    for off in range(tail_start, len(payload), 16):
        chunk = payload[off : off + 16]
        words = [
            struct.unpack_from(">I", chunk, i)[0]
            for i in range(0, len(chunk) - (len(chunk) % 4), 4)
        ]
        lines.append(
            f"  file+0x{off+0x1c:06x} (vaddr 0x{BASE_ADDR+off:08x}): "
            + " ".join(f"{w:08x}" for w in words)
        )
    return lines


def parse_uboot_env(env_bytes: bytes):
    """Identify U-Boot env layout, CRC32 validity, sizes, and goi_config metrics."""
    results = []
    half = len(env_bytes) // 2
    for idx, base_off in enumerate((0, half)):
        slot_name = "primary" if idx == 0 else "redundant"
        slot = env_bytes[base_off : base_off + half]
        # Check CRC32 over candidate env sizes with 5-byte (crc+flags) and 4-byte (crc) headers
        matched = None
        for hdr_len in (5, 4):
            for endian in ("<I", ">I"):
                stored_crc = struct.unpack_from(endian, slot, 0)[0]
                for env_size in (0x10000, 0x20000, 0x40000):
                    if env_size > len(slot):
                        continue
                    calc = zlib.crc32(slot[hdr_len:env_size]) & 0xFFFFFFFF
                    if calc == stored_crc:
                        matched = (hdr_len, endian, env_size, stored_crc)
                        break
                if matched:
                    break
            if matched:
                break

        flags = slot[4] if (matched and matched[0] == 5) else None
        hdr = matched[0] if matched else 5
        data_end = slot.find(b"\x00\x00", hdr)
        raw_vars = slot[hdr : data_end + 1] if data_end != -1 else b""
        vars_list = [v.decode("ascii", errors="replace") for v in raw_vars.split(b"\x00") if v]
        goi_len = next((len(v) for v in vars_list if v.startswith("goi_config=")), 0)
        results.append(
            {
                "slot": slot_name,
                "offset": base_off,
                "matched": matched,
                "flags": flags,
                "used_bytes": len(raw_vars) + hdr,
                "var_count": len(vars_list),
                "goi_config_bytes": goi_len,
            }
        )
    return results


def build_elf32_mips_be(payload: bytes, load_addr: int, entry_addr: int) -> bytes:
    """Wrap raw MIPS32r2 BE binary into a minimal valid ELF32 MSB executable."""
    p_offset = 0x1000
    shstrtab = b"\x00.text\x00.shstrtab\x00"
    shstrtab_off = p_offset + len(payload)
    # Align section header table to 4 bytes
    pad_after_str = (4 - ((shstrtab_off + len(shstrtab)) % 4)) % 4
    e_shoff = shstrtab_off + len(shstrtab) + pad_after_str

    # ELF32 Header (52 bytes)
    e_ident = (
        b"\x7fELF"
        + bytes([1, 2, 1, 0, 0])  # EI_CLASS=32, EI_DATA=BE, EI_VERSION=1, OSABI=0
        + b"\x00" * 7
    )
    ehdr = struct.pack(
        ">16sHHIIIIIHHHHHH",
        e_ident,
        2,              # ET_EXEC
        8,              # EM_MIPS
        1,              # EV_CURRENT
        entry_addr,     # e_entry
        52,             # e_phoff
        e_shoff,        # e_shoff
        0x70000001,     # e_flags: EF_MIPS_ARCH_32R2 | EF_MIPS_NOREORDER (recordless legacy O32 admission)
        52,             # e_ehsize
        32,             # e_phentsize
        1,              # e_phnum
        40,             # e_shentsize
        3,              # e_shnum
        2,              # e_shstrndx
    )

    # Program Header (32 bytes): PT_LOAD mapping payload at 0xbf201000 (memsz 256 KB)
    phdr = struct.pack(
        ">IIIIIIII",
        1,              # PT_LOAD
        p_offset,       # p_offset
        load_addr,      # p_vaddr
        load_addr,      # p_paddr
        len(payload),   # p_filesz
        0x40000,        # p_memsz (full 256 KB SRAM window)
        7,              # PF_R | PF_W | PF_X
        0x1000,         # p_align
    )

    # Section Headers (3 * 40 bytes)
    sh_null = struct.pack(">10I", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    sh_text = struct.pack(
        ">10I",
        1,              # sh_name: ".text"
        1,              # SHT_PROGBITS
        7,              # SHF_WRITE | SHF_ALLOC | SHF_EXECINSTR
        load_addr,      # sh_addr
        p_offset,       # sh_offset
        len(payload),   # sh_size
        0, 0, 4, 0,
    )
    sh_str = struct.pack(
        ">10I",
        7,              # sh_name: ".shstrtab"
        3,              # SHT_STRTAB
        0,              # sh_flags
        0,              # sh_addr
        shstrtab_off,   # sh_offset
        len(shstrtab),  # sh_size
        0, 0, 1, 0,
    )

    elf = bytearray(ehdr + phdr)
    elf.extend(b"\x00" * (p_offset - len(elf)))
    elf.extend(payload)
    elf.extend(shstrtab)
    elf.extend(b"\x00" * pad_after_str)
    elf.extend(sh_null + sh_text + sh_str)
    return bytes(elf)


def main():
    ap = argparse.ArgumentParser(description="Parse Falcon U-Boot and build ELF32 wrapper")
    ap.add_argument("--uboot", default=r"backup\mtd0_uboot.bin", help="Path to mtd0_uboot.bin")
    ap.add_argument("--env", default=r"backup\mtd1_uboot_env.bin", help="Path to mtd1_uboot_env.bin")
    ap.add_argument("--out-dir", default=r"build_environment\uboot_re", help="Output directory")
    args = ap.parse_args()

    with open(args.uboot, "rb") as f:
        uboot_data = f.read()

    parsed = parse_bootrom_tlvs(uboot_data)
    payload = parsed["payload"]
    print(f"=== Lantiq Falcon BootROM TLV Container ({args.uboot}, {len(uboot_data)} bytes) ===")
    for kind, off, length, info in parsed["blocks"]:
        if kind == "REGCFG":
            pairs_str = ", ".join(f"*(0x{a:08x}) = 0x{v:08x}" for a, v in info)
            print(f"  [0x{off:06x}] REGCFG (len=0x{length:x}): {pairs_str}")
        elif kind == "DATA":
            dest, plen = info
            print(f"  [0x{off:06x}] DATA   (len=0x{length:x}): dest=0x{dest:08x}, payload={plen} bytes (0x{plen:x})")
        elif kind == "EXEC":
            print(f"  [0x{off:06x}] EXEC   (len=0x{length:x}): entry=0x{info:08x}")
    print(f"  [0x{parsed['end_offset']:06x}] PAD    : {parsed['trailing_len']} bytes (all 0xFF: {parsed['trailing_all_ff']})")

    os.makedirs(args.out_dir, exist_ok=True)
    raw_path = os.path.join(args.out_dir, "uboot_raw.bin")
    elf_path = os.path.join(args.out_dir, "uboot_falcon_bf201000.elf")

    with open(raw_path, "wb") as f:
        f.write(payload)
    elf_bytes = build_elf32_mips_be(payload, parsed["load_addr"], parsed["entry_addr"])
    with open(elf_path, "wb") as f:
        f.write(elf_bytes)

    print(f"\nWrote raw payload: {raw_path} ({len(payload)} bytes)")
    print(f"Wrote ELF32 BE  : {elf_path} ({len(elf_bytes)} bytes)")

    stride, has_help, cmds = scan_uboot_cmds(payload, parsed["load_addr"])
    print(f"\n=== U-Boot Command Table (__u_boot_cmd) ===")
    if cmds:
        print(f"  Detected stride={stride} bytes (longhelp={has_help}), count={len(cmds)}")
        print(f"  Table range: 0x{cmds[0][1]:08x} .. 0x{cmds[-1][1] + stride:08x}")
        for _, vaddr, name, maxargs, rep, cmd_ptr, _, _, usage in cmds:
            short_usage = usage.replace("\n", " ")[:60] if usage else ""
            print(f"    0x{vaddr:08x}: {name:<14s} fn=0x{cmd_ptr:08x} args={maxargs:<2d} rep={rep}  {short_usage}")
    else:
        print("  No contiguous cmd_tbl_s table detected.")

    print("\n=== Tail of U-Boot Payload (last 256 bytes) ===")
    for line in inspect_tail_records(payload):
        print(line)

    if args.env and os.path.exists(args.env):
        with open(args.env, "rb") as f:
            env_data = f.read()
        print(f"\n=== U-Boot Environment ({args.env}, {len(env_data)} bytes) ===")
        for res in parse_uboot_env(env_data):
            print(
                f"  Slot {res['slot']:<9s} @ 0x{res['offset']:06x}: "
                f"match={res['matched']} flags={res['flags']} "
                f"used={res['used_bytes']} B vars={res['var_count']} "
                f"goi_config={res['goi_config_bytes']} B"
            )


if __name__ == "__main__":
    main()
