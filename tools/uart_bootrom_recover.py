#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""
Zero-solder Lantiq Falcon BootROM V1.1.4 UART recovery & mtd0 flasher for
Nokia G-010S-P (PEB98035 / Spansion S25FL128S 16 MiB WSON-8).

Phases:
  A: Detect BootROM V1.1.4 prompt/XMODEM ('7\\r' -> 'ROM: XMODEM'), upload
     trimmed stock BootROM TLV payload via XMODEM-CRC (128-B SOH), interrupt
     autoboot (' \\x03') to reach live 'FALCON => ', verify ethaddr/nSerial,
     run 'sf probe 0', and snapshot pre-flash mtd1[0..64K] CRC32.
  B: (unless --boot-only) Upload target 256 KiB mtd0 image via UART YMODEM-1K
     ('loady 0x81400000'), verify RAM CRC32 before touching SPI flash, erase
     and write ONLY mtd0 (0x000000..0x03FFFF), and verify mtd0 CRC32, cmp.b
     readback, and mtd1[0..64K] CRC32 invariance BEFORE issuing reset.
  C1/C2: (unless --boot-only or --no-reset) Cold reset into interactive U-Boot
     diagnostics and (unless --skip-openwrt-check) second cold reset hands-free
     into OpenWrt verification.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import select
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path

MTD0_SIZE = 256 * 1024  # 262,144 bytes (0x000000..0x03FFFF)
TAG_REGCFG = 0xFFDD0022
TAG_DATA = 0xFFAA0055
TAG_EXEC = 0xFF880077


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def crc32_hex(data: bytes) -> str:
    return f"{zlib.crc32(data) & 0xFFFFFFFF:08x}"


def crc16_xmodem(data: bytes) -> int:
    crc = 0
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def sanitize_ascii(raw: bytes) -> bytes:
    return bytes(c for c in raw if (0x20 <= c < 0x7F) or c in (9, 10, 13))


def parse_falcon_tlv(raw: bytes) -> dict:
    """Parse Lantiq Falcon BootROM TLV stream from an mtd0 image."""
    if len(raw) > MTD0_SIZE:
        raise ValueError(f"Expected <= {MTD0_SIZE} bytes for BootROM/mtd0 image, got {len(raw)}")
    if len(raw) < 16:
        raise ValueError(f"Image too small ({len(raw)} bytes) to hold BootROM TLVs")

    off = 0
    regcfgs: list[tuple[int, int]] = []
    data_blocks: list[tuple[int, int]] = []
    entry: int | None = None
    tlv_end: int | None = None

    while off + 8 <= len(raw):
        tag = struct.unpack_from(">I", raw, off)[0]
        if tag == 0xFFFFFFFF:
            break
        length = struct.unpack_from("<I", raw, off + 4)[0]
        if off + 8 + length > len(raw):
            raise ValueError(
                f"Truncated BootROM TLV at 0x{off:06x}: tag=0x{tag:08x} len={length}"
            )
        payload = raw[off + 8 : off + 8 + length]

        if tag == TAG_REGCFG:
            if length < 8 or length % 8 != 0:
                raise ValueError(f"Invalid REGCFG len={length} at 0x{off:06x}")
            for i in range(0, length, 8):
                reg, val = struct.unpack_from("<II", payload, i)
                regcfgs.append((reg, val))
        elif tag == TAG_DATA:
            if length < 4:
                raise ValueError(f"Invalid DATA len={length} at 0x{off:06x}")
            dest = struct.unpack_from("<I", payload, 0)[0]
            data_blocks.append((dest, length - 4))
        elif tag == TAG_EXEC:
            if length < 4:
                raise ValueError(f"Invalid EXEC len={length} at 0x{off:06x}")
            entry = struct.unpack_from("<I", payload, 0)[0]
            tlv_end = off + 8 + length
            break
        else:
            raise ValueError(f"Unknown BootROM TLV tag 0x{tag:08x} at 0x{off:06x}")

        off += 8 + length

    if not data_blocks or entry is None or tlv_end is None:
        raise ValueError("Missing required BootROM DATA or EXEC TLV tag in image")

    return {
        "regcfgs": regcfgs,
        "data_blocks": data_blocks,
        "entry": entry,
        "tlv_end": tlv_end,
    }


def kill_tty_holders(dev: str) -> None:
    subprocess.run(["fuser", "-k", dev], capture_output=True)
    time.sleep(0.3)


def open_tty(dev: str) -> int:
    import termios
    import tty

    fd = os.open(dev, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    tty.setraw(fd, termios.TCSANOW)
    attrs = termios.tcgetattr(fd)
    attrs[0] &= ~(termios.IXON | termios.IXOFF | termios.IXANY | termios.ICRNL | termios.INLCR)
    attrs[1] &= ~termios.OPOST
    attrs[2] = (
        (attrs[2] & ~(termios.CSIZE | termios.PARENB | termios.CRTSCTS))
        | termios.CS8
        | termios.CREAD
        | termios.CLOCAL
    )
    attrs[3] &= ~(termios.ICANON | termios.ECHO | termios.ECHOE | termios.ISIG)
    attrs[4] = termios.B115200
    attrs[5] = termios.B115200
    attrs[6][termios.VMIN] = 0
    attrs[6][termios.VTIME] = 1
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    return fd


class SerialSession:
    def __init__(self, fd: int):
        self.fd = fd
        self.log = bytearray()

    def write(self, data: bytes) -> None:
        mv = memoryview(data)
        off = 0
        while off < len(mv):
            try:
                n = os.write(self.fd, mv[off:])
                off += n
            except BlockingIOError:
                select.select([], [self.fd], [], 0.1)

    def read_byte(self, timeout: float) -> int | None:
        dl = time.time() + timeout
        while time.time() < dl:
            rem = max(0.01, dl - time.time())
            r, _, _ = select.select([self.fd], [], [], min(rem, 0.1))
            if r:
                try:
                    c = os.read(self.fd, 1)
                    if c:
                        return c[0]
                except BlockingIOError:
                    pass
        return None

    def drain(self, timeout: float = 0.25) -> bytes:
        out = bytearray()
        dl = time.time() + timeout
        while time.time() < dl:
            r, _, _ = select.select([self.fd], [], [], 0.05)
            if r:
                try:
                    c = os.read(self.fd, 4096)
                    if c:
                        out.extend(c)
                except BlockingIOError:
                    pass
        if out:
            self.log.extend(out)
        return bytes(out)

    def send_cmd(self, cmd: str, wait_pat: str, timeout: float = 10.0) -> str:
        for ch in (cmd + "\r").encode("ascii"):
            self.write(bytes([ch]))
            time.sleep(0.002)
        return self.read_until(wait_pat, timeout)

    def send_raw_line(self, cmd: str) -> None:
        for ch in (cmd + "\r").encode("ascii"):
            self.write(bytes([ch]))
            time.sleep(0.002)

    def read_until(
        self,
        pat: str,
        timeout: float,
        send_on: str | None = None,
        send_bytes: bytes = b"",
    ) -> str:
        dl = time.time() + timeout
        start_idx = len(self.log)
        last_tx = 0.0
        while time.time() < dl:
            r, _, _ = select.select([self.fd], [], [], 0.05)
            if r:
                try:
                    c = os.read(self.fd, 4096)
                    if c:
                        self.log.extend(c)
                except BlockingIOError:
                    pass
            txt = self.log[start_idx:].decode("latin1", errors="replace")
            if send_on and send_on in txt and (time.time() - last_tx > 0.25):
                self.write(send_bytes)
                last_tx = time.time()
            if re.search(pat, txt, re.M):
                return txt
        return self.log[start_idx:].decode("latin1", errors="replace")


def send_xmodem_crc(ser: SerialSession, payload: bytes) -> None:
    blk_size = 128
    n_blocks = (len(payload) + blk_size - 1) // blk_size
    padded = payload.ljust(n_blocks * blk_size, b"\x1a")
    print(
        f"[*] XMODEM-CRC: sending {len(payload)} B ({n_blocks} blocks)...",
        file=sys.stderr,
        flush=True,
    )

    # Flush any queued 'C' handshake characters already in RX buffer
    ser.drain(0.15)
    for blk_no in range(1, n_blocks + 1):
        chunk = padded[(blk_no - 1) * blk_size : blk_no * blk_size]
        crc = crc16_xmodem(chunk)
        pkt = bytes([0x01, blk_no & 0xFF, (~blk_no) & 0xFF]) + chunk + struct.pack(">H", crc)
        acked = False
        for _ in range(10):
            ser.write(pkt)
            while True:
                b = ser.read_byte(3.0)
                if b is None:
                    break
                if b == 0x06:  # ACK
                    acked = True
                    break
                if b == 0x15:  # NAK
                    break
                if b == 0x18:  # CAN
                    raise RuntimeError(f"XMODEM cancelled by target at block {blk_no}")
                # Ignore stale 'C' bytes racing with block 1
                if b == 0x43 and blk_no == 1:
                    continue
            if acked:
                break
        if not acked:
            raise RuntimeError(f"XMODEM failed at block {blk_no}/{n_blocks}")
        if blk_no % 250 == 0 or blk_no == n_blocks:
            print(f"    XMODEM block {blk_no}/{n_blocks}", file=sys.stderr, flush=True)

    for _ in range(5):
        ser.write(b"\x04")  # EOT
        b = ser.read_byte(3.0)
        if b == 0x06:
            break
    print("[+] XMODEM-CRC upload complete!", file=sys.stderr, flush=True)


def send_ymodem_1k(ser: SerialSession, filename: str, payload: bytes) -> None:
    if len(payload) != MTD0_SIZE:
        raise ValueError(f"YMODEM target image must be {MTD0_SIZE} bytes, got {len(payload)}")
    n_blocks = (len(payload) + 1023) // 1024
    print(
        f"[*] YMODEM-1K: starting upload of {filename} ({len(payload)} B, {n_blocks} blocks)...",
        file=sys.stderr,
        flush=True,
    )

    dl = time.time() + 10.0
    got_c = False
    while time.time() < dl:
        if ser.read_byte(0.5) == 0x43:
            got_c = True
            break
    if not got_c:
        raise RuntimeError("YMODEM did not receive initial 'C' from loady")

    # Block 0 metadata packet (SOH 128 B)
    hdr = f"{filename}\x00{len(payload)}\x00".encode("ascii").ljust(128, b"\x00")
    pkt0 = bytes([0x01, 0x00, 0xFF]) + hdr + struct.pack(">H", crc16_xmodem(hdr))
    ok0 = False
    for _ in range(5):
        ser.write(pkt0)
        if ser.read_byte(3.0) == 0x06:
            ok0 = True
            break
    if not ok0:
        raise RuntimeError("YMODEM header block 0 not ACKed")

    dl = time.time() + 5.0
    got_c2 = False
    while time.time() < dl:
        if ser.read_byte(0.5) == 0x43:
            got_c2 = True
            break
    if not got_c2:
        raise RuntimeError("YMODEM did not receive second 'C' after header")

    for blk_no in range(1, n_blocks + 1):
        chunk = payload[(blk_no - 1) * 1024 : blk_no * 1024]
        pkt = bytes([0x02, blk_no & 0xFF, (~blk_no) & 0xFF]) + chunk + struct.pack(">H", crc16_xmodem(chunk))
        acked = False
        for _ in range(10):
            ser.write(pkt)
            while True:
                b = ser.read_byte(3.0)
                if b is None:
                    break
                if b == 0x06:
                    acked = True
                    break
                if b == 0x15:
                    break
                if b == 0x18:
                    raise RuntimeError(f"YMODEM cancelled at block {blk_no}")
            if acked:
                break
        if not acked:
            raise RuntimeError(f"YMODEM failed at block {blk_no}/{n_blocks}")
        if blk_no % 64 == 0 or blk_no == n_blocks:
            print(f"    YMODEM block {blk_no}/{n_blocks}", file=sys.stderr, flush=True)

    for _ in range(5):
        ser.write(b"\x04")
        if ser.read_byte(3.0) == 0x06:
            break
    dl = time.time() + 5.0
    while time.time() < dl:
        if ser.read_byte(0.5) == 0x43:
            break
    empty_hdr = b"\x00" * 128
    end_pkt = bytes([0x01, 0x00, 0xFF]) + empty_hdr + struct.pack(">H", crc16_xmodem(empty_hdr))
    ser.write(end_pkt)
    ser.read_byte(2.0)
    print("[+] YMODEM-1K upload complete!", file=sys.stderr, flush=True)


def validate_inputs(args: argparse.Namespace) -> dict:
    stock_path = Path(args.stock_mtd0)
    if not stock_path.is_file():
        raise FileNotFoundError(f"--stock-mtd0 file not found: {stock_path}")
    stock_raw = stock_path.read_bytes()
    stock_tlv_info = parse_falcon_tlv(stock_raw)
    stock_tlv = stock_raw[: stock_tlv_info["tlv_end"]]
    xmodem_blocks = (len(stock_tlv) + 127) // 128

    result: dict = {
        "stock_path": stock_path,
        "stock_tlv": stock_tlv,
        "stock_tlv_info": stock_tlv_info,
        "xmodem_blocks": xmodem_blocks,
        "new_mtd0": None,
        "new_tlv_info": None,
        "new_crc32": None,
        "new_sha256": None,
    }

    if not args.boot_only and args.new_mtd0:
        new_path = Path(args.new_mtd0)
        if not new_path.is_file():
            raise FileNotFoundError(f"--new-mtd0 file not found: {new_path}")
        new_raw = new_path.read_bytes()
        if len(new_raw) != MTD0_SIZE:
            raise ValueError(
                f"--new-mtd0 must be exactly {MTD0_SIZE} bytes (0x40000), got {len(new_raw)}"
            )
        new_tlv_info = parse_falcon_tlv(new_raw)
        actual_crc32 = crc32_hex(new_raw)
        actual_sha256 = sha256_hex(new_raw)

        if args.expected_crc32 and actual_crc32 != args.expected_crc32.lower().removeprefix("0x"):
            raise ValueError(
                f"--new-mtd0 CRC32 mismatch: got {actual_crc32}, expected {args.expected_crc32}"
            )
        if args.expected_sha256 and actual_sha256 != args.expected_sha256.lower():
            raise ValueError(
                f"--new-mtd0 SHA-256 mismatch: got {actual_sha256}, expected {args.expected_sha256}"
            )

        result.update(
            {
                "new_path": new_path,
                "new_mtd0": new_raw,
                "new_tlv_info": new_tlv_info,
                "new_crc32": actual_crc32,
                "new_sha256": actual_sha256,
            }
        )

    return result


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Zero-solder Lantiq Falcon BootROM V1.1.4 UART recovery & guarded mtd0 flasher."
    )
    p.add_argument("--port", default="/dev/ttyUSB0", help="Serial device path (default: /dev/ttyUSB0)")
    p.add_argument(
        "--stock-mtd0",
        required=True,
        help="Path to verified stock mtd0_uboot.bin for BootROM XMODEM-CRC Phase A",
    )
    p.add_argument(
        "--new-mtd0",
        help="Path to 262,144-B target mtd0 binary to flash via loady 0x81400000 in Phase B",
    )
    p.add_argument(
        "--boot-only",
        action="store_true",
        help="Stop cleanly at live FALCON => after identity, sf probe 0, and mtd1 CRC32 checks",
    )
    p.add_argument("--expected-mac", help="Require ethaddr substring in U-Boot printenv before erase")
    p.add_argument("--expected-serial", help="Require nSerial substring in U-Boot printenv before erase")
    p.add_argument("--expected-crc32", help="Require 8-hex CRC32 match on --new-mtd0 before loady")
    p.add_argument("--expected-sha256", help="Require 64-hex SHA-256 match on --new-mtd0 before loady")
    p.add_argument(
        "--kill-holders",
        action="store_true",
        help="Run 'fuser -k <port>' to release stale serial processes before opening TTY",
    )
    p.add_argument(
        "--no-reset",
        action="store_true",
        help="After flashing & verifying mtd0+mtd1, leave target at FALCON => without resetting",
    )
    p.add_argument(
        "--skip-openwrt-check",
        action="store_true",
        help="Stop after Phase C1 cold-boot U-Boot prompt check without Phase C2 OpenWrt boot check",
    )
    p.add_argument(
        "--log-out",
        default="uart_bootrom_recovery.log",
        help="Path for sanitized ASCII UART transcript (default: uart_bootrom_recovery.log)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate TLV headers & checksums and print recovery plan without opening serial port",
    )
    return p


def print_dry_run_summary(args: argparse.Namespace, validated: dict) -> None:
    s_info = validated["stock_tlv_info"]
    s_tlv = validated["stock_tlv"]
    print("=== DRY-RUN VALIDATION PASSED ===")
    print(f"Serial Port    : {args.port}")
    print(f"Stock mtd0     : {validated['stock_path']}")
    print(
        f"BootROM TLV    : tlv_end=0x{s_info['tlv_end']:06x} ({len(s_tlv)} B, "
        f"{validated['xmodem_blocks']} XMODEM-CRC blocks), entry=0x{s_info['entry']:08x}, "
        f"REGCFG={len(s_info['regcfgs'])}, DATA={len(s_info['data_blocks'])}"
    )
    if args.boot_only or not validated["new_mtd0"]:
        print("Mode           : BOOT-ONLY (Phase A -> live FALCON => -> identity/sf probe/mtd1 CRC32)")
    else:
        n_info = validated["new_tlv_info"]
        print(f"Mode           : FULL RECOVERY (Phase A XMODEM -> Phase B loady + flash mtd0 -> Verify)")
        print(f"Target mtd0    : {validated['new_path']} ({len(validated['new_mtd0'])} B)")
        print(
            f"Target TLV     : tlv_end=0x{n_info['tlv_end']:06x}, entry=0x{n_info['entry']:08x}, "
            f"crc32={validated['new_crc32']}, sha256={validated['new_sha256']}"
        )
        print(
            f"Post-flash     : reset={'no' if args.no_reset else 'Phase C1 U-Boot'}, "
            f"openwrt_check={'no' if (args.no_reset or args.skip_openwrt_check) else 'Phase C2'}"
        )
    if args.expected_mac or args.expected_serial:
        print(f"Identity Guard : ethaddr={args.expected_mac or '*'} nSerial={args.expected_serial or '*'}")
    print(f"Log Output     : {args.log_out} (not written in --dry-run)")


def run_recovery(args: argparse.Namespace, validated: dict) -> int:
    if os.name != "posix":
        raise RuntimeError(
            "Live serial recovery requires a POSIX host (termios/tty, e.g., Ubuntu on .49). "
            "Use --dry-run on Windows."
        )

    stock_tlv = validated["stock_tlv"]
    new_mtd0 = validated["new_mtd0"]
    new_crc32 = validated["new_crc32"]

    if args.kill_holders:
        kill_tty_holders(args.port)

    fd = open_tty(args.port)
    ser: SerialSession | None = None
    try:
        ser = SerialSession(fd)

        # Phase A: Detect BootROM state & send stock TLV via XMODEM-CRC
        print("[*] Phase A: Inspecting current BootROM / UART state...", file=sys.stderr, flush=True)
        rx0 = ser.drain(1.5)
        print(f"    Initial passive RX ({len(rx0)} B): {rx0[:120]!r}", file=sys.stderr, flush=True)

        already_falcon = False
        in_xmodem = False
        if b"C" in rx0 and b"FALCON" not in rx0:
            in_xmodem = True
        else:
            ser.write(b"\r")
            probe = ser.read_until(r"(FALCON => |FALCON-2026 => |ROM: Boot\?|ROM: XMODEM)", 1.5)
            print(f"    After CR: {probe!r}", file=sys.stderr, flush=True)
            if "FALCON => " in probe:
                already_falcon = True
            else:
                ser.write(b"7\r")
                wait_x = ser.read_until(r"(ROM: XMODEM|C{1,}|FALCON => )", 4.0)
                print(f"    After '7\\r': {wait_x!r}", file=sys.stderr, flush=True)
                if "FALCON => " in wait_x:
                    already_falcon = True
                elif "ROM: XMODEM" in wait_x or "C" in wait_x:
                    in_xmodem = True

        if not already_falcon and not in_xmodem:
            raise RuntimeError(
                "Target did NOT enter ROM: XMODEM or FALCON => ! "
                "Check UART wiring, release tweezers after 'ROM: Boot?', and power-cycle with Pin 4+5 shorted ~2s."
            )

        if in_xmodem:
            send_xmodem_crc(ser, stock_tlv)
            out_uboot = ser.read_until(r"FALCON => $", 20.0, "Press SPACE to delay", b" \x03")
            if "FALCON => " not in out_uboot:
                raise RuntimeError(f"Stock XMODEM payload failed to reach FALCON => :\n{out_uboot[-600:]}")
            print("[+] Reached stock FALCON => prompt via BootROM XMODEM!", file=sys.stderr, flush=True)

        # Verify module identity, SPI flash access, and pre-flash mtd1 CRC32
        out_id = ser.send_cmd("printenv ethaddr nSerial committed_image", r"FALCON => $", 5.0)
        if args.expected_mac and args.expected_mac not in out_id:
            raise RuntimeError(f"Expected ethaddr {args.expected_mac} missing:\n{out_id}")
        if args.expected_serial and args.expected_serial not in out_id:
            raise RuntimeError(f"Expected nSerial {args.expected_serial} missing:\n{out_id}")

        out_sf = ser.send_cmd("sf probe 0", r"FALCON => $", 5.0)
        if "SF: Detected" not in out_sf:
            raise RuntimeError(f"sf probe 0 failed (are tweezers still touching Pin 4+5?):\n{out_sf}")

        ser.send_cmd("sf read 0x81700000 0x40000 0x10000", r"FALCON => $", 8.0)
        out_mtd1_pre = ser.send_cmd("crc32 0x81700000 0x10000", r"FALCON => $", 8.0)
        m_pre = re.search(r"CRC32 for 81700000 \.\.\. 8170ffff ==> ([0-9a-fA-F]{8})", out_mtd1_pre)
        if not m_pre:
            raise RuntimeError(f"Failed to parse mtd1 pre-flash CRC32:\n{out_mtd1_pre}")
        mtd1_pre_crc = m_pre.group(1).lower()
        print(
            f"[+] Stock FALCON => verified (mtd1[0..64K]={mtd1_pre_crc}).",
            file=sys.stderr,
            flush=True,
        )

        if args.boot_only or new_mtd0 is None:
            print("[+] --boot-only complete: target left at live FALCON => prompt.", file=sys.stderr, flush=True)
            return 0

        # Phase B: UART YMODEM upload of target mtd0
        ser.send_raw_line("loady 0x81400000")
        out_rdy = ser.read_until(r"Ready for binary", 5.0)
        if "Ready for binary" not in out_rdy:
            raise RuntimeError(f"loady did not start cleanly:\n{out_rdy}")

        send_ymodem_1k(ser, validated["new_path"].name, new_mtd0)
        out_done = ser.read_until(r"FALCON => $", 8.0)
        if "FALCON => " not in out_done:
            raise RuntimeError(f"Did not return to FALCON => after YMODEM:\n{out_done}")

        out_ram_crc = ser.send_cmd("crc32 0x81400000 0x40000", r"FALCON => $", 8.0)
        if new_crc32 not in out_ram_crc.lower():
            raise RuntimeError(
                f"RAM CRC32 mismatch after loady! Expected {new_crc32}, got:\n{out_ram_crc}"
            )
        print(f"[+] RAM staged CRC32={new_crc32} verified!", file=sys.stderr, flush=True)

        # Flash ONLY mtd0 (0x000000..0x03FFFF), verify mtd0 + mtd1 BEFORE reset
        out_er = ser.send_cmd("sf erase 0 40000", r"FALCON => $", 15.0)
        out_wr = ser.send_cmd("sf write 0x81400000 0 40000", r"FALCON => $", 25.0)
        ser.send_cmd("sf read 0x81500000 0 40000", r"FALCON => $", 10.0)
        out_rb = ser.send_cmd("crc32 0x81500000 0x40000", r"FALCON => $", 8.0)
        out_cmp = ser.send_cmd("cmp.b 0x81400000 0x81500000 40000", r"FALCON => $", 8.0)
        ser.send_cmd("sf read 0x81780000 0x40000 0x10000", r"FALCON => $", 8.0)
        out_mtd1_post = ser.send_cmd("crc32 0x81780000 0x10000", r"FALCON => $", 8.0)
        m_post = re.search(r"CRC32 for 81780000 \.\.\. 8178ffff ==> ([0-9a-fA-F]{8})", out_mtd1_post)
        mtd1_post_crc = m_post.group(1).lower() if m_post else "MISSING"

        if not (
            "FALCON => " in out_er
            and "FALCON => " in out_wr
            and new_crc32 in out_rb.lower()
            and (
                "Total of 262144 bytes were the same" in out_cmp
                or "Total of 262144 byte(s) were the same" in out_cmp
            )
            and mtd1_post_crc == mtd1_pre_crc
        ):
            raise RuntimeError(
                "FLASH VERIFY FAILED BEFORE RESET (target still live at FALCON => ):\n"
                f"rb={out_rb}\ncmp={out_cmp}\nmtd1_pre={mtd1_pre_crc} mtd1_post={mtd1_post_crc}"
            )
        print(
            f"[+] Flash verified: mtd0={new_crc32}, cmp.b=262144B identical, mtd1={mtd1_post_crc}",
            file=sys.stderr,
            flush=True,
        )

        if args.no_reset:
            print("[+] --no-reset set: leaving target at FALCON => after verified flash.", file=sys.stderr, flush=True)
            return 0

        # Phase C1: Cold reset into U-Boot interactive prompt
        print("[*] Phase C1: Cold resetting to verify U-Boot prompt...", file=sys.stderr, flush=True)
        ser.send_raw_line("reset")
        dl = time.time() + 25.0
        cold_buf = []
        sent_abort = False
        while time.time() < dl:
            chunk = ser.drain(0.25)
            if chunk:
                txt = chunk.decode("latin1", errors="replace")
                cold_buf.append(txt)
                joined = "".join(cold_buf)
                if not sent_abort and "Hit any key to stop autoboot" in joined:
                    ser.write(b" ")
                    sent_abort = True
                elif not sent_abort and "Press SPACE to delay" in joined:
                    ser.write(b" \x03")
                    sent_abort = True
                if re.search(r"(FALCON-2026 => |FALCON => )$", joined, re.M):
                    break
        out_cold = "".join(cold_buf)
        m_prompt = re.search(r"(FALCON-2026 => |FALCON => )$", out_cold, re.M)
        if not m_prompt:
            raise RuntimeError(f"Cold boot did not reach U-Boot prompt:\n{out_cold[-800:]}")
        prompt_str = m_prompt.group(1)
        prompt_re = re.escape(prompt_str) + r"$"
        print(f"[+] Cold boot reached {prompt_str.strip()} cleanly!", file=sys.stderr, flush=True)

        for cmd, to in [
            ("version", 4.0),
            ("bdinfo", 4.0),
            ("dm tree", 4.0),
            ("chipinfo", 4.0),
            ("ddrstatus", 4.0),
            ("sf probe 0", 5.0),
            ("sf read 0x81400000 0x0 0x40000", 8.0),
            ("crc32 0x81400000 0x40000", 8.0),
            ("printenv ethaddr nSerial committed_image bootcmd max_kernel_size", 5.0),
            ("printenv goi_config", 6.0),
        ]:
            ser.send_cmd(cmd, prompt_re, to)

        if args.skip_openwrt_check:
            print("[+] --skip-openwrt-check complete after Phase C1.", file=sys.stderr, flush=True)
            return 0

        # Phase C2: Hands-free cold autoboot into OpenWrt
        print("[*] Phase C2: Second cold reset -> hands-free OpenWrt check...", file=sys.stderr, flush=True)
        ser.send_raw_line("reset")
        out_linux = ser.read_until(
            r"(Please press Enter to activate this console|root@Alcatel-Lucent:/#|root@OpenWrt:/#)",
            60.0,
        )
        if not any(
            marker in out_linux
            for marker in ("Please press Enter", "root@Alcatel-Lucent:/#", "root@OpenWrt:/#")
        ):
            raise RuntimeError(f"Hands-free OpenWrt boot timed out:\n{out_linux[-1000:]}")
        time.sleep(5.0)
        ser.write(b"\n")
        ser.read_until(r"root@[^:]+:/#", 5.0)
        for cmd, to in [
            ("uname -a", 4.0),
            ("cat /proc/mtd", 4.0),
            ("fw_printenv ethaddr nSerial committed_image bootcmd", 5.0),
            ("fw_printenv goi_config | wc -c", 5.0),
        ]:
            ser.send_cmd(cmd, r"root@[^:]+:/#", to)
        print("[+] COMPLETE: BootROM recovery + mtd0 verify + dual cold boot passed!", file=sys.stderr, flush=True)
        return 0
    finally:
        if ser is not None and args.log_out:
            Path(args.log_out).write_bytes(sanitize_ascii(ser.log))
        os.close(fd)


def main() -> int:
    parser = build_arg_parser()
    args = parser.parse_args()
    try:
        validated = validate_inputs(args)
        if args.dry_run:
            print_dry_run_summary(args, validated)
            return 0
        if not args.boot_only and not args.new_mtd0:
            parser.error("Provide --new-mtd0 <file> or pass --boot-only.")
        return run_recovery(args, validated)
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
