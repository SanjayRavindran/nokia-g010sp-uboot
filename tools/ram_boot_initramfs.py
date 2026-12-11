#!/usr/bin/env python3
"""
Safe RAM-only OpenWrt initramfs boot & read-only verification helper for
Nokia G-010S-P running U-Boot v2026.10 over UART (115200 8N1).

NEVER writes to SPI NOR flash: refuses any flash-modifying U-Boot or Linux
commands, loads the initramfs uImage into DRAM via YMODEM-1K ('loady'),
checks U-Boot relocation headroom via 'bdinfo', boots via 'bootm', runs
read-only inspection commands, and reboots back into untouched flash firmware.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import struct
import sys
import time
from pathlib import Path

try:
    import serial
except ImportError as exc:  # pragma: no cover
    raise SystemExit("pyserial is required (pip install pyserial)") from exc


DEFAULT_CMDS = [
    "uname -a; cat /etc/openwrt_release",
    "cat /proc/cmdline; cat /proc/cpuinfo",
    "cat /proc/mtd",
    "cat /proc/iomem",
    "cat /sys/kernel/debug/gpio",
    "ls -la /dev/mtd* /dev/i2c* 2>&1; lsmod",
    "md5sum /dev/mtd0ro",
    "dmesg | grep -iE 'linux version|machine|memory|reserved|vpe|spi|nor|s25fl|mtd|gpio|i2c|pinctrl|asc|falcon|error|fail|warn'",
]

FORBIDDEN_PATTERNS = [
    r"\bsf\s+erase\b",
    r"\bsf\s+write\b",
    r"\bsaveenv\b",
    r"(?:^|[;|&])\s*mtd\s+",
    r"\bflashcp\b",
    r"\bsysupgrade\b",
    r"\bdd\b.*\bof=/dev/mtd",
]

UBOOT_PROMPT_RE = re.compile(r"(?:FALCON-2026|FALCON)\s*=>\s*$", re.M)
LINUX_PROMPT_RE = re.compile(r"(?:root@[^\r\n:#]+:[^\r\n#]*#|/ # )\s*$", re.M)


def check_safe_command(cmd: str) -> None:
    """Abort immediately if a command matches any flash-modifying pattern."""
    normalized = " ".join(cmd.split())
    for pat in FORBIDDEN_PATTERNS:
        if re.search(pat, normalized, re.IGNORECASE):
            raise ValueError(f"REFUSED unsafe flash-modifying command: {cmd!r}")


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

    def write_guarded_cmd(self, cmd: str) -> None:
        check_safe_command(cmd)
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

    def run_uboot_cmd(self, cmd: str, timeout: float = 10.0) -> str:
        self.drain(0.1)
        self.write_guarded_cmd(cmd)
        ok, out = self.read_until_regex(UBOOT_PROMPT_RE, timeout)
        if not ok:
            raise RuntimeError(f"Timeout waiting for U-Boot prompt after {cmd!r}:\n{out}")
        return out

    def send_ymodem_1k(self, filename: str, payload: bytes) -> None:
        total = len(payload)
        n_blocks = (total + 1023) // 1024
        print(
            f"[*] YMODEM-1K: uploading {filename} ({total} bytes, {n_blocks} blocks)...",
            file=sys.stderr,
            flush=True,
        )

        # Wait for initial 'C' from U-Boot loady
        dl = time.time() + 15.0
        got_c = False
        while time.time() < dl:
            b = self.read_byte(0.5)
            if b == 0x43:
                got_c = True
                break
        if not got_c:
            raise RuntimeError("YMODEM did not receive initial 'C' from loady")

        # Block 0 metadata packet (128-byte SOH with filename + decimal byte length)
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

        # Wait for second 'C' before data blocks
        dl = time.time() + 10.0
        got_c2 = False
        while time.time() < dl:
            b = self.read_byte(0.5)
            if b == 0x43:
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
                        raise RuntimeError(f"YMODEM cancelled by target at block {blk_no}/{n_blocks}")
                if acked:
                    break
            if not acked:
                raise RuntimeError(f"YMODEM failed after retries at block {blk_no}/{n_blocks}")
            if blk_no % 256 == 0 or blk_no == n_blocks:
                sent_kib = min(blk_no * 1024, total) / 1024.0
                elapsed = time.time() - t0
                rate = (min(blk_no * 1024, total) / elapsed) if elapsed > 0 else 0.0
                print(
                    f"    YMODEM {sent_kib:.0f}/{total/1024.0:.0f} KiB "
                    f"(block {blk_no}/{n_blocks}, {rate:.0f} B/s, {elapsed:.1f}s)",
                    file=sys.stderr,
                    flush=True,
                )

        # Finish with EOT -> ACK, then Wait for 'C' -> empty block 0
        for _ in range(5):
            self.write(b"\x04")
            b = self.read_byte(3.0)
            if b == 0x06:
                break
            if b == 0x15:
                continue

        dl = time.time() + 5.0
        while time.time() < dl:
            b = self.read_byte(0.5)
            if b == 0x43:
                break
        empty_hdr = b"\x00" * 128
        end_pkt = bytes([0x01, 0x00, 0xFF]) + empty_hdr + struct.pack(">H", crc16_xmodem(empty_hdr))
        for _ in range(3):
            self.write(end_pkt)
            if self.read_byte(2.0) == 0x06:
                break
        print("[+] YMODEM-1K transfer finished.", file=sys.stderr, flush=True)


def catch_uboot_prompt(uart: UartSession) -> None:
    print("[*] Probing serial console state...", file=sys.stderr, flush=True)
    uart.drain(0.2)
    uart.write(b"\r")
    time.sleep(0.5)
    probe = uart.drain(0.5).decode("latin1", errors="replace")

    if UBOOT_PROMPT_RE.search(probe):
        print("[+] Already at U-Boot prompt.", file=sys.stderr, flush=True)
        return

    if LINUX_PROMPT_RE.search(probe) or "Please press Enter" in probe or "OpenWrt" in probe:
        print("[*] Detected Linux console; issuing 'reboot' to catch U-Boot...", file=sys.stderr, flush=True)
        if "Please press Enter" in probe:
            uart.write(b"\r")
            time.sleep(0.4)
        uart.write_guarded_cmd("reboot")
    else:
        print("[*] Console silent/unknown; watching for U-Boot or Linux prompt...", file=sys.stderr, flush=True)
        uart.write(b"\r\r")
        time.sleep(0.5)
        probe2 = uart.drain(0.6).decode("latin1", errors="replace")
        if UBOOT_PROMPT_RE.search(probe2):
            print("[+] Reached U-Boot prompt.", file=sys.stderr, flush=True)
            return
        if LINUX_PROMPT_RE.search(probe2):
            print("[*] Detected Linux shell; issuing 'reboot'...", file=sys.stderr, flush=True)
            uart.write_guarded_cmd("reboot")
        else:
            raise RuntimeError(
                f"Could not detect U-Boot or Linux shell on serial port. Saw:\n{probe + probe2}"
            )

    # Watch for U-Boot banner / autoboot countdown and interrupt it
    start_idx = len(uart.log)
    dl = time.time() + 35.0
    caught = False
    while time.time() < dl:
        uart.read_chunk()
        txt = uart.log[start_idx:].decode("latin1", errors="replace")
        if UBOOT_PROMPT_RE.search(txt):
            caught = True
            break
        if "Hit any key to stop autoboot" in txt or "U-Boot 2026" in txt:
            uart.write(b"\r \x03")
            time.sleep(0.05)
        else:
            time.sleep(0.03)
    if not caught:
        txt = uart.log[start_idx:].decode("latin1", errors="replace")
        raise RuntimeError(f"Failed to catch U-Boot prompt after reboot:\n{txt[-1500:]}")
    uart.drain(0.2)
    print("[+] Caught U-Boot FALCON-2026 prompt!", file=sys.stderr, flush=True)


def verify_dram_headroom(bdinfo_txt: str, loadaddr: int, image_size: int) -> None:
    m = re.search(r"relocaddr\s*=\s*0x([0-9a-fA-F]+)", bdinfo_txt)
    if m:
        reloc = int(m.group(1), 16)
        end_addr = loadaddr + image_size
        print(
            f"[*] DRAM headroom check: image [0x{loadaddr:08x}..0x{end_addr:08x}], "
            f"U-Boot relocaddr=0x{reloc:08x}",
            file=sys.stderr,
            flush=True,
        )
        if end_addr >= reloc:
            raise RuntimeError(
                f"Load range 0x{loadaddr:08x}..0x{end_addr:08x} overlaps U-Boot relocaddr 0x{reloc:08x}!"
            )
    else:
        print("[WARN] Could not parse relocaddr from bdinfo; check bdinfo output manually.", file=sys.stderr)


def main() -> int:
    ap = argparse.ArgumentParser(description="Safe RAM-only OpenWrt initramfs boot helper via U-Boot UART.")
    ap.add_argument("--port", default="/dev/ttyUSB0", help="Serial port device (default: /dev/ttyUSB0)")
    ap.add_argument("--baud", type=int, default=115200, help="Baud rate (default: 115200)")
    ap.add_argument("--image", required=True, help="Path to initramfs-kernel.bin uImage")
    ap.add_argument("--loadaddr", default="0x82000000", help="DRAM load address (default: 0x82000000)")
    ap.add_argument("--log", required=True, help="Path to save full raw UART session log")
    ap.add_argument(
        "--cmds",
        help="Optional comma-separated read-only Linux verification commands (overrides defaults)",
    )
    ap.add_argument(
        "--skip-upload",
        action="store_true",
        help="Skip YMODEM upload and run 'iminfo' + 'bootm' against an image already in DRAM",
    )
    ap.add_argument(
        "--cmd-timeout",
        type=float,
        default=30.0,
        help="Per-command timeout in seconds for Linux verification commands (default: 30.0)",
    )
    args = ap.parse_args()

    image_path = Path(args.image)
    if not image_path.is_file():
        raise FileNotFoundError(f"Image not found: {image_path}")
    payload = image_path.read_bytes()
    img_sha256 = hashlib.sha256(payload).hexdigest()
    loadaddr_int = int(args.loadaddr, 0)
    loadaddr_str = f"0x{loadaddr_int:08x}"

    cmds = [c.strip() for c in args.cmds.split(",") if c.strip()] if args.cmds else list(DEFAULT_CMDS)
    for c in cmds:
        check_safe_command(c)

    print(
        f"[*] Image: {image_path.name} ({len(payload)} B, sha256={img_sha256}), loadaddr={loadaddr_str}",
        file=sys.stderr,
        flush=True,
    )

    uart = UartSession(args.port, args.baud, Path(args.log))
    try:
        catch_uboot_prompt(uart)

        print("[*] Running bdinfo and printenv...", file=sys.stderr, flush=True)
        bdinfo_out = uart.run_uboot_cmd("bdinfo", timeout=10.0)
        print("=== bdinfo ===\n" + bdinfo_out.strip(), flush=True)
        verify_dram_headroom(bdinfo_out, loadaddr_int, len(payload))

        printenv_out = uart.run_uboot_cmd("printenv", timeout=10.0)
        print("=== printenv ===\n" + printenv_out.strip(), flush=True)

        if args.skip_upload:
            print(f"[*] Skipping YMODEM upload; verifying DRAM image via iminfo {loadaddr_str}...", file=sys.stderr, flush=True)
            iminfo_out = uart.run_uboot_cmd(f"iminfo {loadaddr_str}", timeout=10.0)
            print("=== iminfo result ===\n" + iminfo_out.strip(), flush=True)
            if "Verifying Checksum ... OK" not in iminfo_out:
                raise RuntimeError("DRAM image CRC32 verification failed in iminfo")
        else:
            # Start YMODEM-1K loady into DRAM only (ZERO flash writes)
            uart.drain(0.1)
            uart.write_guarded_cmd(f"loady {loadaddr_str}")
            uart.send_ymodem_1k(image_path.name, payload)

            ok, loady_tail = uart.read_until_regex(UBOOT_PROMPT_RE, timeout=15.0)
            print("=== loady result ===\n" + loady_tail.strip(), flush=True)
            if not ok:
                raise RuntimeError("Did not return to U-Boot prompt after YMODEM-1K upload")
            size_match = re.search(r"##\s*Total Size\s*=\s*0x[0-9a-fA-F]+\s*=\s*(\d+)\s*Bytes", loady_tail)
            if not size_match:
                raise RuntimeError("Missing '## Total Size =' summary after loady")
            got_bytes = int(size_match.group(1))
            if got_bytes != len(payload):
                raise RuntimeError(f"loady byte count mismatch: got {got_bytes}, expected {len(payload)}")

        print(f"[*] Booting kernel from RAM: bootm {loadaddr_str} ...", file=sys.stderr, flush=True)
        uart.write_guarded_cmd(f"bootm {loadaddr_str}")

        # Watch boot output up to 60 seconds for init completion / console prompt
        boot_start = len(uart.log)
        dl = time.time() + 60.0
        boot_done = False
        sent_enter = False
        while time.time() < dl:
            uart.read_chunk()
            txt = uart.log[boot_start:].decode("latin1", errors="replace")
            if ("Please press Enter to activate this console." in txt or "procd: - init complete -" in txt) and not sent_enter:
                time.sleep(1.5)
                uart.write(b"\r")
                sent_enter = True
            if sent_enter and LINUX_PROMPT_RE.search(txt):
                boot_done = True
                break
            if LINUX_PROMPT_RE.search(txt) and "Linux version" in txt:
                boot_done = True
                break
            time.sleep(0.05)

        boot_txt = uart.log[boot_start:].decode("latin1", errors="replace")
        print("=== RAM BOOT LOG ===\n" + boot_txt, flush=True)
        if not boot_done:
            # One extra enter attempt before failing
            uart.write(b"\r")
            ok_shell, extra = uart.read_until_regex(LINUX_PROMPT_RE, timeout=5.0)
            if not ok_shell:
                raise RuntimeError("Kernel did not reach OpenWrt Linux shell within 65 seconds")
            print(extra, flush=True)

        print("[+] OpenWrt Linux shell reached! Running read-only checks...", file=sys.stderr, flush=True)
        for idx, cmd in enumerate(cmds):
            marker = f"__CMD_DONE_{idx}__"
            pre = uart.drain(0.1).decode("latin1", errors="replace").strip()
            if pre:
                print(f"\n=== ASYNC CONSOLE BEFORE [{idx}] ===\n{pre}", flush=True)
            wrapped = f"{cmd}; printf '__CMD_%s_%d__\\n' DONE {idx}"
            uart.write_guarded_cmd(wrapped)
            ok_cmd, cmd_out = uart.read_until_regex(
                re.compile(re.escape(marker)),
                timeout=args.cmd_timeout,
            )
            post = uart.drain(0.2).decode("latin1", errors="replace").strip()
            combined = cmd_out.strip()
            if post:
                combined = f"{combined}\n{post}".strip()
            print(f"\n=== VERIFY [{idx}] {cmd} ===\n{combined}", flush=True)
            if not ok_cmd:
                tail_log = uart.log[-1500:].decode("latin1", errors="replace")
                print(
                    f"[WARN] Command {idx} did not print completion marker within {args.cmd_timeout:.1f}s timeout.",
                    file=sys.stderr,
                    flush=True,
                )
                print(f"=== UART TAIL AFTER TIMEOUT [{idx}] ===\n{tail_log}", flush=True)

        print("\n[*] Rebooting back to untouched flash firmware...", file=sys.stderr, flush=True)
        reboot_start = len(uart.log)
        uart.write_guarded_cmd("reboot")
        ok_reboot, stock_txt = uart.read_until_regex(
            re.compile(r"Linux version 3\.10\.49|OpenWrt 14\.07|procd: - init complete -|Please press Enter"),
            timeout=50.0,
        )
        print("=== STOCK COLD-REBOOT VERIFICATION ===\n" + stock_txt[-2500:], flush=True)
        if not ok_reboot:
            raise RuntimeError("Module did not complete cold reboot back to stock firmware within 50s")
        print("[+] Cleanly returned to untouched stock firmware on flash!", file=sys.stderr, flush=True)
        return 0
    finally:
        uart.close()


if __name__ == "__main__":
    raise SystemExit(main())
