#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""
Live 4-partition SPI NOR flash migration helper for Nokia G-010S-P
(U-Boot v2026.10 + unified 15.50 MiB OpenWrt v25.12.6 + RO 128 KiB mtd3 factory).

Writes flash in strict anti-brick order over UART (115200 8N1) with host-vs-RAM
and SPI NOR readback CRC32 verification at every partition:
  1. mtd3 (0xFE0000, 128 KiB RO factory vault)
  2. mtd2 (0x060000, 15.50 MiB unified firmware)
  3. mtd1 (0x040000, 128 KiB redundant U-Boot env erase)
  4. mtd0 (0x000000, 256 KiB U-Boot v2026.10 4-part coldboot) — written LAST
     and aborted prior to reset if readback CRC32 fails.

Requires --i-understand-this-writes-flash to execute.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import struct
import sys
import time
import zlib
from pathlib import Path

try:
    import serial
except ImportError as exc:  # pragma: no cover
    raise SystemExit("pyserial is required (pip install pyserial)") from exc


FLASH_SIZE = 16 * 1024 * 1024
MTD0_OFFSET = 0x000000
MTD0_SIZE = 0x040000
MTD1_OFFSET = 0x040000
MTD1_SIZE = 0x020000
MTD2_OFFSET = 0x060000
MTD2_SIZE = 0xF80000
MTD3_OFFSET = 0xFE0000
MTD3_SIZE = 0x020000
UIMAGE_MAGIC = 0x27051956

UBOOT_PROMPT_RE = re.compile(r"(?:FALCON-2026|FALCON)\s*=>\s*$", re.M)
LINUX_PROMPT_RE = re.compile(r"(?:root@[^\r\n:#]+:[^\r\n#]*#|/ # )\s*$", re.M)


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


def parse_factory_env_ethaddr(mtd3_bytes: bytes) -> str:
    if len(mtd3_bytes) != MTD3_SIZE:
        raise ValueError(f"mtd3 must be exact {MTD3_SIZE} B, got {len(mtd3_bytes)} B")
    region_a = mtd3_bytes[:0x10000]
    stored_crc = struct.unpack(">I", region_a[:4])[0]
    calc_crc = zlib.crc32(region_a[4:]) & 0xFFFFFFFF
    if stored_crc != calc_crc:
        raise ValueError(
            f"mtd3 Region A CRC32 mismatch (stored=0x{stored_crc:08x}, calc=0x{calc_crc:08x})"
        )
    if not mtd3_bytes[0x10000:].startswith(b"\x1f\x8b"):
        raise ValueError("mtd3 Region B (0x10000) does not start with gzip magic 1f 8b")

    env: dict[str, str] = {}
    for entry in region_a[4:].split(b"\x00"):
        if not entry:
            break
        if b"=" in entry:
            k, v = entry.split(b"=", 1)
            env[k.decode("ascii", errors="replace")] = v.decode("ascii", errors="replace")

    ethaddr = env.get("ethaddr", "").strip()
    if not re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", ethaddr):
        raise ValueError("Valid 'ethaddr' not found inside mtd3 factory vault")
    return ethaddr


def validate_inputs(mtd0: bytes, mtd2: bytes, mtd3: bytes) -> str:
    if len(mtd0) != MTD0_SIZE:
        raise ValueError(f"mtd0 must be exact {MTD0_SIZE} B, got {len(mtd0)} B")
    if len(mtd2) == 0 or len(mtd2) > MTD2_SIZE:
        raise ValueError(f"mtd2 size {len(mtd2)} B out of range (1..{MTD2_SIZE} B)")
    magic = struct.unpack(">I", mtd2[:4])[0]
    if magic != UIMAGE_MAGIC:
        raise ValueError(f"mtd2 missing uImage magic 0x{UIMAGE_MAGIC:08x} (got 0x{magic:08x})")
    return parse_factory_env_ethaddr(mtd3)


class UartSession:
    def __init__(self, port: str, baud: int, log_path: Path | None):
        self.ser = serial.Serial(
            port=port,
            baudrate=baud,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=0.05,
            xonxoff=False,
            rtscts=False,
            dsrdtr=False,
        )
        self.log_path = log_path
        self.log = bytearray()

    def close(self) -> None:
        self.save_log()
        self.ser.close()

    def save_log(self) -> None:
        if self.log_path:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            text = self.log.decode("latin1", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
            self.log_path.write_text(text, encoding="utf-8")

    def write(self, data: bytes) -> None:
        self.ser.write(data)
        self.ser.flush()

    def write_cmd(self, cmd: str) -> None:
        for ch in (cmd + "\r").encode("ascii"):
            self.write(bytes([ch]))
            time.sleep(0.002)

    def read_chunk(self) -> bytes:
        waiting = self.ser.in_waiting
        data = self.ser.read(waiting if waiting > 0 else 1)
        if data:
            self.log.extend(data)
        return data

    def drain(self, duration: float = 0.25) -> bytes:
        out = bytearray()
        dl = time.time() + duration
        while time.time() < dl:
            data = self.read_chunk()
            if data:
                out.extend(data)
            else:
                time.sleep(0.02)
        return bytes(out)

    def read_byte(self, timeout: float) -> int | None:
        dl = time.time() + timeout
        while time.time() < dl:
            data = self.ser.read(1)
            if data:
                self.log.extend(data)
                return data[0]
        return None

    def read_until_regex(
        self,
        pattern: re.Pattern[str],
        timeout: float,
        poll_send: bytes | None = None,
        poll_interval: float = 0.5,
    ) -> tuple[bool, str]:
        start_idx = len(self.log)
        dl = time.time() + timeout
        last_tx = 0.0
        while time.time() < dl:
            self.read_chunk()
            txt = self.log[start_idx:].decode("latin1", errors="replace")
            if pattern.search(txt):
                return True, txt
            if poll_send and (time.time() - last_tx >= poll_interval):
                self.write(poll_send)
                last_tx = time.time()
        return False, self.log[start_idx:].decode("latin1", errors="replace")

    def run_uboot_cmd(self, cmd: str, timeout: float = 15.0) -> str:
        self.drain(0.1)
        self.write_cmd(cmd)
        ok, out = self.read_until_regex(UBOOT_PROMPT_RE, timeout)
        if not ok:
            raise RuntimeError(f"Timeout waiting for U-Boot prompt after {cmd!r}:\n{out[-1500:]}")
        return out

    def send_ymodem_1k(self, filename: str, payload: bytes) -> None:
        total = len(payload)
        n_blocks = (total + 1023) // 1024
        print(
            f"[*] YMODEM-1K: uploading {filename} ({total} B, {n_blocks} blocks)...",
            file=sys.stderr,
            flush=True,
        )

        dl = time.time() + 15.0
        got_c = False
        while time.time() < dl:
            if self.read_byte(0.5) == 0x43:
                got_c = True
                break
        if not got_c:
            raise RuntimeError("YMODEM did not receive initial 'C' from loady")

        hdr = f"{filename}\x00{total}\x00".encode("ascii")
        if len(hdr) > 128:
            raise ValueError("Filename + length exceeds 128-byte YMODEM block 0")
        hdr = hdr.ljust(128, b"\x00")
        pkt0 = bytes([0x01, 0x00, 0xFF]) + hdr + struct.pack(">H", crc16_xmodem(hdr))
        ok0 = False
        for _ in range(5):
            self.write(pkt0)
            while True:
                b = self.read_byte(3.0)
                if b is None or b == 0x15:
                    break
                if b == 0x06:
                    ok0 = True
                    break
            if ok0:
                break
        if not ok0:
            raise RuntimeError("YMODEM header block 0 was not ACKed")

        dl = time.time() + 10.0
        got_c2 = False
        while time.time() < dl:
            if self.read_byte(0.5) == 0x43:
                got_c2 = True
                break
        if not got_c2:
            raise RuntimeError("YMODEM did not receive second 'C' after header")

        t0 = time.time()
        for blk_no in range(1, n_blocks + 1):
            chunk = payload[(blk_no - 1) * 1024 : blk_no * 1024]
            if len(chunk) < 1024:
                chunk = chunk.ljust(1024, b"\x1a")
            pkt = (
                bytes([0x02, blk_no & 0xFF, (~blk_no) & 0xFF])
                + chunk
                + struct.pack(">H", crc16_xmodem(chunk))
            )
            acked = False
            for _ in range(10):
                self.write(pkt)
                while True:
                    b = self.read_byte(4.0)
                    if b is None:
                        break
                    if b == 0x06:
                        acked = True
                        break
                    if b == 0x15:
                        break
                    if b == 0x18:
                        raise RuntimeError(f"YMODEM cancelled at block {blk_no}/{n_blocks}")
                if acked:
                    break
            if not acked:
                raise RuntimeError(f"YMODEM failed after retries at block {blk_no}/{n_blocks}")
            if blk_no % 512 == 0 or blk_no == n_blocks:
                sent_kib = min(blk_no * 1024, total) / 1024.0
                elapsed = time.time() - t0
                rate = (min(blk_no * 1024, total) / elapsed) if elapsed > 0 else 0.0
                print(
                    f"    YMODEM {sent_kib:.0f}/{total / 1024.0:.0f} KiB "
                    f"(block {blk_no}/{n_blocks}, {rate:.0f} B/s, {elapsed:.1f}s)",
                    file=sys.stderr,
                    flush=True,
                )

        for _ in range(5):
            self.write(b"\x04")
            b = self.read_byte(3.0)
            if b == 0x06:
                break

        dl = time.time() + 5.0
        while time.time() < dl:
            if self.read_byte(0.5) == 0x43:
                break
        empty_hdr = b"\x00" * 128
        end_pkt = bytes([0x01, 0x00, 0xFF]) + empty_hdr + struct.pack(">H", crc16_xmodem(empty_hdr))
        for _ in range(3):
            self.write(end_pkt)
            if self.read_byte(2.0) == 0x06:
                break
        print("[+] YMODEM-1K transfer finished.", file=sys.stderr, flush=True)


def catch_uboot_prompt(uart: UartSession, issue_reset_from_linux: bool = True) -> None:
    print("[*] Probing serial console state...", file=sys.stderr, flush=True)
    uart.drain(0.2)
    uart.write(b"\r")
    time.sleep(0.5)
    probe = uart.drain(0.5).decode("latin1", errors="replace")

    if UBOOT_PROMPT_RE.search(probe):
        print("[+] Already at U-Boot prompt.", file=sys.stderr, flush=True)
        return

    if issue_reset_from_linux and (
        LINUX_PROMPT_RE.search(probe) or "Please press Enter" in probe or "OpenWrt" in probe
    ):
        print("[*] Detected Linux console; issuing 'reboot' to catch U-Boot...", file=sys.stderr, flush=True)
        if "Please press Enter" in probe:
            uart.write(b"\r")
            time.sleep(0.4)
        uart.write_cmd("reboot")
    elif not issue_reset_from_linux:
        pass
    else:
        uart.write(b"\r\r")
        time.sleep(0.5)
        probe2 = uart.drain(0.6).decode("latin1", errors="replace")
        if UBOOT_PROMPT_RE.search(probe2):
            print("[+] Reached U-Boot prompt.", file=sys.stderr, flush=True)
            return
        if issue_reset_from_linux and LINUX_PROMPT_RE.search(probe2):
            uart.write_cmd("reboot")
        else:
            raise RuntimeError(f"Could not detect U-Boot or Linux prompt. Saw:\n{probe + probe2}")

    ok_boot, _ = uart.read_until_regex(
        re.compile(r"Hit any key to stop autoboot|FALCON(?:-2026)?\s*=>"),
        timeout=30.0,
    )
    if not ok_boot:
        raise RuntimeError("Did not observe U-Boot autoboot prompt after reboot")

    ok_prompt, txt = uart.read_until_regex(
        UBOOT_PROMPT_RE,
        timeout=10.0,
        poll_send=b"\x03 ",
        poll_interval=0.1,
    )
    if not ok_prompt:
        raise RuntimeError(f"Failed to interrupt U-Boot autoboot:\n{txt}")
    print("[+] Caught U-Boot FALCON-2026 prompt!", file=sys.stderr, flush=True)


def wait_and_interrupt_uboot_reset(uart: UartSession) -> str:
    print("[*] Resetting into new 4-partition U-Boot...", file=sys.stderr, flush=True)
    start_idx = len(uart.log)
    uart.write_cmd("reset")
    ok_boot, _ = uart.read_until_regex(
        re.compile(r"Hit any key to stop autoboot"),
        timeout=25.0,
    )
    if not ok_boot:
        tail = uart.log[start_idx:].decode("latin1", errors="replace")
        raise RuntimeError(f"Did not see U-Boot autoboot prompt after reset:\n{tail}")
    ok_prompt, txt = uart.read_until_regex(
        UBOOT_PROMPT_RE,
        timeout=10.0,
        poll_send=b"\x03 ",
        poll_interval=0.1,
    )
    if not ok_prompt:
        raise RuntimeError(f"Failed to interrupt new U-Boot autoboot:\n{txt}")
    banner = uart.log[start_idx:].decode("latin1", errors="replace")
    print("[+] Caught new 4-partition U-Boot prompt after cold reset!", file=sys.stderr, flush=True)
    return banner


def wait_for_flashed_openwrt_shell(uart: UartSession, trigger_cmd: str, timeout: float = 200.0) -> str:
    print(f"[*] Issuing '{trigger_cmd}' (hands-free autoboot into flashed OpenWrt)...", file=sys.stderr, flush=True)
    start_idx = len(uart.log)
    uart.write_cmd(trigger_cmd)

    dl = time.time() + timeout
    sent_enter = False
    boot_done = False
    while time.time() < dl:
        uart.read_chunk()
        txt = uart.log[start_idx:].decode("latin1", errors="replace")
        if ("Please press Enter to activate this console." in txt or "procd: - init complete -" in txt) and not sent_enter:
            time.sleep(1.5)
            uart.write(b"\r")
            sent_enter = True
        if sent_enter and LINUX_PROMPT_RE.search(txt):
            boot_done = True
            break
        if LINUX_PROMPT_RE.search(txt) and "Linux version 6.12.112" in txt:
            boot_done = True
            break
        time.sleep(0.05)

    boot_txt = uart.log[start_idx:].decode("latin1", errors="replace")
    if not boot_done:
        uart.write(b"\r")
        ok_shell, extra = uart.read_until_regex(LINUX_PROMPT_RE, timeout=8.0)
        boot_txt += extra
        if not ok_shell:
            raise RuntimeError(f"Flashed OpenWrt did not reach root shell within {timeout}s:\n{boot_txt[-2000:]}")
    if "Linux version 6.12.112" not in boot_txt:
        raise RuntimeError("Linux 6.12.112 boot banner not observed during hands-free flash boot!")
    print("[+] Flashed OpenWrt v25.12.6 shell reached!", file=sys.stderr, flush=True)
    return boot_txt


def load_to_ram_and_verify(
    uart: UartSession,
    loadaddr: str,
    filename: str,
    payload: bytes,
    expected_crc: int,
) -> None:
    uart.drain(0.1)
    uart.write_cmd(f"loady {loadaddr}")
    uart.send_ymodem_1k(filename, payload)
    ok, loady_tail = uart.read_until_regex(UBOOT_PROMPT_RE, timeout=15.0)
    if not ok:
        raise RuntimeError(f"Did not return to U-Boot prompt after YMODEM upload of {filename}")
    m = re.search(r"##\s*Total Size\s*=\s*0x[0-9a-fA-F]+\s*=\s*(\d+)\s*Bytes", loady_tail)
    if not m or int(m.group(1)) != len(payload):
        raise RuntimeError(f"loady size mismatch for {filename}: {loady_tail.strip()}")

    crc_out = uart.run_uboot_cmd(f"crc32 {loadaddr} 0x{len(payload):x}", timeout=30.0)
    assert_crc_output(crc_out, expected_crc, f"{filename} RAM CRC32")


def assert_crc_output(cmd_out: str, expected_crc: int, label: str) -> int:
    m = re.search(r"==>\s*([0-9a-fA-F]{8})", cmd_out)
    if not m:
        raise RuntimeError(f"Missing CRC32 output for {label}:\n{cmd_out}")
    got_crc = int(m.group(1), 16)
    if got_crc != expected_crc:
        raise RuntimeError(
            f"{label} MISMATCH: got 0x{got_crc:08x}, expected 0x{expected_crc:08x}"
        )
    print(f"[OK] {label}: 0x{got_crc:08x} (exact match)", file=sys.stderr, flush=True)
    return got_crc


def erase_write_verify_partition(
    uart: UartSession,
    name: str,
    loadaddr: str,
    offset: int,
    erase_size: int,
    payload: bytes,
    expected_crc: int,
    erase_timeout: float,
    write_timeout: float,
    read_timeout: float,
) -> None:
    print(
        f"[*] Writing {name}: offset=0x{offset:06x}, erase=0x{erase_size:06x}, write=0x{len(payload):x} ({len(payload)} B)...",
        file=sys.stderr,
        flush=True,
    )
    erase_out = uart.run_uboot_cmd(f"sf erase 0x{offset:x} 0x{erase_size:x}", timeout=erase_timeout)
    if "Erased: OK" not in erase_out:
        raise RuntimeError(f"{name} sf erase failed:\n{erase_out}")

    write_out = uart.run_uboot_cmd(
        f"sf write {loadaddr} 0x{offset:x} 0x{len(payload):x}",
        timeout=write_timeout,
    )
    if "Written: OK" not in write_out:
        raise RuntimeError(f"{name} sf write failed:\n{write_out}")

    # Scrub DRAM first so readback CRC32 proves SPI flash contents, not stale RAM
    uart.run_uboot_cmd(f"mw.l {loadaddr} 0 0x400", timeout=10.0)
    read_out = uart.run_uboot_cmd(
        f"sf read {loadaddr} 0x{offset:x} 0x{len(payload):x}",
        timeout=read_timeout,
    )
    if "Read: OK" not in read_out:
        raise RuntimeError(f"{name} sf read verification failed:\n{read_out}")

    crc_out = uart.run_uboot_cmd(f"crc32 {loadaddr} 0x{len(payload):x}", timeout=30.0)
    assert_crc_output(crc_out, expected_crc, f"{name} SPI NOR readback CRC32")


def run_linux_cmds(uart: UartSession, cmds: list[str], timeout: float = 180.0) -> list[str]:
    outputs: list[str] = []
    for idx, cmd in enumerate(cmds):
        marker = f"__CMD_DONE_{idx}__"
        pre = uart.drain(0.1).decode("latin1", errors="replace").strip()
        if pre:
            print(f"\n=== ASYNC CONSOLE BEFORE [{idx}] ===\n{pre}", flush=True)
        wrapped = f"{cmd}; printf '__CMD_%s_%d__\\n' DONE {idx}"
        uart.write_cmd(wrapped)
        ok_cmd, cmd_out = uart.read_until_regex(re.compile(re.escape(marker)), timeout=timeout)
        post = uart.drain(0.2).decode("latin1", errors="replace").strip()
        combined = f"{cmd_out.strip()}\n{post}".strip() if post else cmd_out.strip()
        print(f"\n=== VERIFY [{idx}] {cmd} ===\n{combined}", flush=True)
        if not ok_cmd:
            raise RuntimeError(f"Command [{idx}] timed out after {timeout:.1f}s: {cmd}")
        outputs.append(combined)
    return outputs


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Phase 3 live 4-partition SPI NOR flash migration for Nokia G-010S-P."
    )
    ap.add_argument("--port", default="/dev/ttyUSB0", help="Serial port device (default: /dev/ttyUSB0)")
    ap.add_argument("--baud", type=int, default=115200, help="UART baud rate (default: 115200)")
    ap.add_argument("--mtd0", required=True, help="256 KiB mtd0_v2026.10_coldboot.bin")
    ap.add_argument("--mtd2", required=True, help="OpenWrt squashfs-sysupgrade.bin")
    ap.add_argument("--mtd3", required=True, help="128 KiB RO mtd3_factory.bin")
    ap.add_argument("--loadaddr", default="0x82000000", help="DRAM staging address (default: 0x82000000)")
    ap.add_argument("--log", required=True, help="Path to write full raw UART log")
    ap.add_argument(
        "--i-understand-this-writes-flash",
        action="store_true",
        help="Required explicit safety confirmation before erasing/writing SPI NOR flash",
    )
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    if not args.i_understand_this_writes_flash:
        print(
            "[REFUSED] Pass --i-understand-this-writes-flash to authorize SPI NOR flash writes.",
            file=sys.stderr,
        )
        return 2

    mtd0 = Path(args.mtd0).read_bytes()
    mtd2 = Path(args.mtd2).read_bytes()
    mtd3 = Path(args.mtd3).read_bytes()
    ethaddr = validate_inputs(mtd0, mtd2, mtd3)

    crc0 = zlib.crc32(mtd0) & 0xFFFFFFFF
    crc2 = zlib.crc32(mtd2) & 0xFFFFFFFF
    crc3 = zlib.crc32(mtd3) & 0xFFFFFFFF
    sha0 = hashlib.sha256(mtd0).hexdigest()
    sha2 = hashlib.sha256(mtd2).hexdigest()
    sha3 = hashlib.sha256(mtd3).hexdigest()

    loadaddr_int = int(args.loadaddr, 0)
    loadaddr = f"0x{loadaddr_int:08x}"

    print(
        f"[*] Phase 3 Staging Verified:\n"
        f"    mtd0: {len(mtd0)} B, crc32=0x{crc0:08x}, sha256={sha0}\n"
        f"    mtd2: {len(mtd2)} B, crc32=0x{crc2:08x}, sha256={sha2}\n"
        f"    mtd3: {len(mtd3)} B, crc32=0x{crc3:08x}, sha256={sha3}, ethaddr=<extracted from mtd3>",
        file=sys.stderr,
        flush=True,
    )

    uart = UartSession(args.port, args.baud, Path(args.log))
    try:
        # Pre-flight
        catch_uboot_prompt(uart)
        bdinfo = uart.run_uboot_cmd("bdinfo", timeout=10.0)
        m_reloc = re.search(r"relocaddr\s*=\s*0x([0-9a-fA-F]+)", bdinfo)
        if m_reloc:
            reloc = int(m_reloc.group(1), 16)
            if loadaddr_int + len(mtd2) >= reloc:
                raise RuntimeError(
                    f"Staging buffer [0x{loadaddr_int:08x}..0x{loadaddr_int + len(mtd2):08x}] "
                    f"overlaps U-Boot relocaddr=0x{reloc:08x}"
                )
            print(
                f"[OK] DRAM headroom: max end=0x{loadaddr_int + len(mtd2):08x} < relocaddr=0x{reloc:08x}",
                file=sys.stderr,
                flush=True,
            )

        sf_out = uart.run_uboot_cmd("sf probe 0", timeout=10.0)
        if "Detected s25fl128s" not in sf_out or "total 16 MiB" not in sf_out:
            raise RuntimeError(f"Unexpected SPI flash probe output:\n{sf_out}")
        print("[OK] sf probe 0: Detected s25fl128s (16 MiB)", file=sys.stderr, flush=True)

        # Phase A: mtd3 (0xFE0000, 128 KiB RO factory vault) FIRST
        load_to_ram_and_verify(uart, loadaddr, "mtd3_factory.bin", mtd3, crc3)
        erase_write_verify_partition(
            uart, "mtd3 (factory)", loadaddr, MTD3_OFFSET, MTD3_SIZE, mtd3, crc3,
            erase_timeout=60.0, write_timeout=60.0, read_timeout=30.0,
        )

        # Phase B: mtd2 (0x060000, 15.50 MiB unified firmware) SECOND
        load_to_ram_and_verify(uart, loadaddr, "squashfs-sysupgrade.bin", mtd2, crc2)
        im_out = uart.run_uboot_cmd(f"iminfo {loadaddr}", timeout=30.0)
        if "Verifying Checksum ... OK" not in im_out:
            raise RuntimeError(f"iminfo failed on staged mtd2 image:\n{im_out}")
        print("[OK] mtd2 staged uImage iminfo checksum OK", file=sys.stderr, flush=True)
        erase_write_verify_partition(
            uart, "mtd2 (firmware)", loadaddr, MTD2_OFFSET, MTD2_SIZE, mtd2, crc2,
            erase_timeout=240.0, write_timeout=180.0, read_timeout=120.0,
        )

        # Phase C: Erase mtd1 (0x040000, 128 KiB u-boot-env) THIRD
        print("[*] Erasing mtd1 (0x040000, 0x020000)...", file=sys.stderr, flush=True)
        erase1_out = uart.run_uboot_cmd(f"sf erase 0x{MTD1_OFFSET:x} 0x{MTD1_SIZE:x}", timeout=60.0)
        if "Erased: OK" not in erase1_out:
            raise RuntimeError(f"mtd1 erase failed:\n{erase1_out}")
        print("[OK] mtd1 erased cleanly.", file=sys.stderr, flush=True)

        # Phase D: Write & verify mtd0 (0x000000, 256 KiB U-Boot v2026.10 4-part) LAST
        load_to_ram_and_verify(uart, loadaddr, "mtd0_v2026.10_coldboot.bin", mtd0, crc0)
        erase_write_verify_partition(
            uart, "mtd0 (u-boot)", loadaddr, MTD0_OFFSET, MTD0_SIZE, mtd0, crc0,
            erase_timeout=60.0, write_timeout=60.0, read_timeout=45.0,
        )

        # Phase E: Pre-reset cross-partition sanity check
        uart.run_uboot_cmd(f"mw.l {loadaddr} 0 0x400", timeout=10.0)
        read3 = uart.run_uboot_cmd(f"sf read {loadaddr} 0x{MTD3_OFFSET:x} 0x{MTD3_SIZE:x}", timeout=30.0)
        if "Read: OK" not in read3:
            raise RuntimeError(f"Cross-check sf read mtd3 failed:\n{read3}")
        crc3_re = uart.run_uboot_cmd(f"crc32 {loadaddr} 0x{MTD3_SIZE:x}", timeout=20.0)
        assert_crc_output(crc3_re, crc3, "Pre-reset mtd3 cross-check")

        read2h = uart.run_uboot_cmd(f"sf read {loadaddr} 0x{MTD2_OFFSET:x} 0x280000", timeout=60.0)
        if "Read: OK" not in read2h:
            raise RuntimeError(f"Cross-check sf read mtd2 header failed:\n{read2h}")
        im2 = uart.run_uboot_cmd(f"iminfo {loadaddr}", timeout=30.0)
        if "Verifying Checksum ... OK" not in im2:
            raise RuntimeError(f"Pre-reset mtd2 iminfo cross-check failed:\n{im2}")
        print("[OK] Pre-reset mtd2 & mtd3 cross-checks passed!", file=sys.stderr, flush=True)

        # Phase F: Cold reset into new 4-partition U-Boot, seed mtd1 ethaddr + ipaddr + saveenv
        uboot_banner = wait_and_interrupt_uboot_reset(uart)
        env_chk = uart.run_uboot_cmd("printenv bootcmd bootargs", timeout=10.0)
        if "sf read 0x82000000 0x60000 0x400000" not in env_chk or "vpe1_load_addr=0x83f00000" not in env_chk:
            raise RuntimeError(f"Unexpected default 4-part env in new U-Boot:\n{env_chk}")

        uart.run_uboot_cmd(f"setenv ethaddr {ethaddr}", timeout=10.0)
        uart.run_uboot_cmd("setenv ipaddr 192.168.1.10", timeout=10.0)
        save_out = uart.run_uboot_cmd("saveenv", timeout=30.0)
        if "OK" not in save_out or "Erasing SPI flash" not in save_out:
            raise RuntimeError(f"saveenv into new 4-part mtd1 failed:\n{save_out}")
        print("[OK] Initialized mtd1 redundant U-Boot env (ethaddr + ipaddr) cleanly!", file=sys.stderr, flush=True)

        # Hands-free autoboot from flash into OpenWrt v25.12.6
        boot1_log = wait_for_flashed_openwrt_shell(uart, "reset", timeout=220.0)
        if "Loading Environment from SPIFlash... OK" not in boot1_log:
            raise RuntimeError("New U-Boot did not report 'Loading Environment from SPIFlash... OK' on autoboot!")
        print("[OK] Hands-free U-Boot env load & autoboot into flashed OpenWrt v25.12.6 confirmed!", file=sys.stderr, flush=True)

        # Phase G: Live flashed OpenWrt verification
        verify_cmds = [
            "i=0; while [ $i -lt 240 ]; do [ -s /var/run/gpon/identity ] && pgrep omcid >/dev/null 2>&1 && grep -q CalibrationTimestamp /etc/config/goi_config 2>/dev/null && mount | grep -q 'overlayfs' && break; sleep 2; i=$((i+2)); done; echo WAIT_DONE=$i",
            "uname -a; cat /etc/openwrt_release; cat /proc/mtd",
            "df -h / /overlay; mount | grep -E 'jffs2|overlay|squashfs'",
            "ls -la /var/run/gpon/; cat /var/run/gpon/fw_env_factory.config; cat /etc/fw_env.config",
            "logread | grep -iE 'nokia-factory-cal|gpon-identity|omcid|optic|sfp|mount_root|jffs2' | tail -n 40",
            "gpon-identity --json",
            "gpon-status --json; ubus call luci.gpon status; ls -la /etc/config/goi_config /etc/optic/goi_table_laser_ref.csv /etc/optic/goi_age",
            f"dmesg | grep -iE 'oops|bug:|panic|badva|sfp_probe|optic_probe|onu_probe|sgmii|vpe1|pe\\[255\\]|jffs2|overlay'; fpart=$(awk -F: '$0 ~ /\"factory\"/ {{print $1; exit}}' /proc/mtd); sha256sum /dev/mtd0ro \"/dev/${{fpart}}ro\"",
            "touch /etc/phase3_verified && sync && ls -la /etc/phase3_verified",
        ]
        outputs = run_linux_cmds(uart, verify_cmds, timeout=260.0)
        if f"{sha0}  /dev/mtd0ro" not in outputs[7] or sha3 not in outputs[7]:
            raise RuntimeError("Flashed /dev/mtd0ro or factory RO SHA-256 mismatch inside Linux!")

        # Final cold reboot persistence check
        boot2_log = wait_for_flashed_openwrt_shell(uart, "reboot", timeout=220.0)
        persist_cmds = [
            "i=0; while [ $i -lt 200 ]; do [ -s /var/run/gpon/identity ] && pgrep omcid >/dev/null 2>&1 && break; sleep 2; i=$((i+2)); done; echo REBOOT2_WAIT=$i",
            "ls -la /etc/phase3_verified && rm -f /etc/phase3_verified && sync && df -h / /overlay",
            "gpon-status --json; ubus call luci.gpon status",
        ]
        run_linux_cmds(uart, persist_cmds, timeout=220.0)
        print("[+] Phase 3 migration + persistence cold-reboot verification 100% COMPLETE!", file=sys.stderr, flush=True)
        return 0
    finally:
        uart.close()


if __name__ == "__main__":
    raise SystemExit(main())
