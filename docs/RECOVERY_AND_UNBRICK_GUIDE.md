# Nokia G-010S-P: Disaster Recovery & Unbrick Guide

This document defines the multi-tiered recovery architecture and the custom tooling suite built to guarantee that the **Nokia G-010S-P** (Lantiq Falcon PEB98035 SoC) can be restored under any firmware failure or boot failure scenario.

---

## 1. Multi-Tier Recovery Architecture

```mermaid
graph TD
    TestFW["Test Firmware (FS.com / OpenWrt)"] --> Flash["Flash into Bank 1 ONLY<br>(safe_flash_guard.py)"]
    Flash --> Watchdog{"Watchdog Test Boot<br>(75s Timeout)"}
    
    Watchdog -->|"Boot Successful"| Done["New OS Active<br>Bank 0 Intact"]
    Watchdog -->|"Crash / Timeout"| L1["Level 1: Automated U-Boot Rollback<br>to Bank 0 (Stock Nokia)"]
    
    L1 -->|"Manual Intervention"| L2["Level 2: Interactive U-Boot Shell<br>(uboot_manager.py)"]
    L2 -->|"Network Pipeline"| L3["Level 3: TFTP Image Restore<br>(Ubuntu TFTP Server)"]
    L2 -->|"Zero-Network Scenario"| L4["Level 4: Serial YMODEM Flash<br>(serial_recovery_ymodem.py)"]
    
    DeadBoot["Corrupted / Hung mtd0 Bootloader"] --> L45["Level 4.5: Zero-Solder BootROM V1.1.4 UART Recovery<br>(Pin 4+5 Tweezer -> XMODEM-CRC -> loady)"]
    L45 -->|"BootROM / UART Unresponsive"| L5["Level 5: External Hardware SPI<br>(S25FL128S WSON-8 + spi_flash_recover.py)"]
```

---

## 2. Tooling Suite Manifest

The following custom tools exist in `tools/`:

| Tool | Purpose | Interfaces Used | Invocation |
|---|---|---|---|
| `backup_nor_flash.py` | **Full 16 MiB NOR Backup & Verifier:** Captures all MTD partitions + on-ONT MD5 verification + `goi_config` decode via SSH, and provides `--verify-existing` offline checks. | SSH (`192.168.1.10`) or offline | `python3 tools/backup_nor_flash.py --host ... --out-dir ...` |
| [`extract_stock_artifacts.py`](../tools/extract_stock_artifacts.py) | **Stock Partition Extractor:** Splits `16 MiB` dumps into BootROM XMODEM TLV payload (`stock_bootrom_xmodem.bin`), Ghidra ELF, `mtd1` env, `goi_config` CSVs, kernels, and SquashFS. | Offline binary image | `python3 tools/extract_stock_artifacts.py --full-flash ... --out-dir ...` |
| [`uart_bootrom_recover.py`](../tools/uart_bootrom_recover.py) | **Zero-Solder BootROM Unbricker:** Automates Falcon BootROM `V1.1.4` `7\r` -> XMODEM-CRC (`202,544` B stock TLV) to `FALCON => `, YMODEM-1K `loady` `mtd0` flash, pre-reset `crc32`/`cmp.b`/`mtd1` invariance check, and dual cold-boot verify. | `192.168.1.100:/dev/ttyUSB0` (115200 8N1) | `python3 tools/uart_bootrom_recover.py --stock-mtd0 ... --new-mtd0 ...` |
| [`spi_flash_recover.py`](../tools/spi_flash_recover.py) | **External SPI `flashrom` Guard:** Wraps `flashrom` for `S25FL128S` WSON-8 (`25xx`, `<= 3.3 V`) with `--wiring`, TLV check, `mtd1` identity guard, layout-isolated `mtd0` flashing, and SHA-256 readback. | `ch341a_spi` or Raspberry Pi `linux_spi` | `sudo python3 tools/spi_flash_recover.py --mode mtd0 ...` |
| `tools/safe_flash_guard.py` | **Guarded Flasher (Dual-Bank Legacy):** Enforces Bank 1-only writes, verifies MIPS/uImage headers, runs 75s watchdog boot, and automatically rolls back if boot fails. *(Do NOT use after reclaiming `image1`.)* | UART + TFTP | `python tools/safe_flash_guard.py <fw_image.bin>` |
| `tools/uboot_manager.py` | **U-Boot Controller:** Intercepts bootloader (`FALCON =>`), manages bank switching, queries flash, and performs RAM-only test boots without flashing. | UART | `python tools/uboot_manager.py [intercept\|bank0\|bank1\|boot]` |
| `tools/serial_recovery_ymodem.py` | **Zero-Network Serial Flasher (OS Bank):** Uses U-Boot `loady` over UART to stream firmware into RAM and flash OS banks without Ethernet. | UART only | `python tools/serial_recovery_ymodem.py <fw_path> [bank]` |
| `tools/emergency_factory_restore.py` | **Factory Reset Helper:** Restores original stock images and factory calibration/MAC/env to dual-bank factory state. | UART + TFTP | `python tools/emergency_factory_restore.py` |

> [!CAUTION]
> **Critical Flash-Safety Rules:**
> 1. **NEVER cross-flash `mtd1` (`0x040000..0x0BFFFF`)** or run `run reset_uboot_env` (`sf erase 40000 80000` wipes unique optical laser calibration `goi_config`). Always verify Module #1 (`00:06:B5:XX:XX:01`) vs Module #2 (`00:06:B5:XX:XX:02`, `nSerial=SROTBCXXXXXX`).
> 2. **NEVER run stock `;`-chained macros (`run update_image0`, `run save_uboot`) over untrusted links** — semicolon chaining executes `sf erase` unconditionally even if `tftpboot` fails!
> 3. **Before flashing any modified `mtd0` to hardware**, verify cold boot + SPI + SGMII `ping` + `saveenv` + `reset` under the tightened clock/PLL-gating QEMU emulator on `<build-host>` (`qemu-system-mips -M lantiq-falcon`).

---

## 3. Recovery Scenarios & Execution Procedures

### Scenario A: New Firmware Crashes or Kernel Panics
* **Symptom:** The stick loops, panics, or hangs during boot after flashing.
* **Automated Action:** `tools/safe_flash_guard.py` detects the panic or timeout within 75 seconds, intercepts U-Boot on `/dev/ttyUSB0`, and runs:
  ```text
  setenv committed_image 0
  setenv image0_is_valid 1
  saveenv
  boot
  ```
  The device reboots back into the untouched, factory Nokia Bank 0 firmware.

### Scenario B: Manual Rollback from U-Boot Console
* **Symptom:** You are at the `FALCON =>` prompt on `/dev/ttyUSB0` and wish to return to Bank 0 immediately.
* **Procedure:** Run from Windows:
  ```powershell
  python tools/uboot_manager.py bank0
  ```
  Or manually in terminal:
  ```text
  FALCON => setenv committed_image 0
  FALCON => saveenv
  FALCON => boot
  ```

### Scenario C: Network Recovery via TFTP from Ubuntu
* **Symptom:** Both flash banks need to be restored over the network.
* **Prerequisites:** `/srv/tftp/` on Ubuntu is pre-staged with:
  - `openwrt-lantiq-falcon-SFP-squashfs.image` (verified Bank 0 stock)
  - `mtd0_uboot.bin`, `mtd1_uboot_env.bin`, `mtd2_linux_image0.bin`, `mtd5_image1.bin`
* **Procedure:** From `FALCON =>` prompt:
  ```text
  setenv ipaddr 192.168.1.10
  setenv serverip 192.168.1.100
  run update_image0
  setenv committed_image 0
  saveenv
  boot
  ```

### Scenario D: Zero-Network Serial Recovery via YMODEM
* **Symptom:** Ethernet connection to the media converter is unavailable or down.
* **Procedure:**
  1. Catch U-Boot prompt: `python tools/uboot_manager.py intercept`
  2. Stream image over `/dev/ttyUSB0`:
     ```powershell
     python tools/serial_recovery_ymodem.py backup/mtd2_linux_image0.bin 0
     ```
  3. U-Boot receives the binary via `loady 0x80F00000`, erases `0xC0000`, writes the binary, and prompts for boot.

### Scenario D2: Hard-Bricked `mtd0` Zero-Solder UART BootROM Recovery (`ROM: V1.1.4`)
* **Symptom:** Module hangs during cold U-Boot startup before `FALCON =>` (or `mtd0` BootROM TLV/SPL is corrupt/erased), and in-circuit SPI pogo probing fails (`id1 0x00, id2 0x00`).
* **Why This Works (Zero Soldering):** Holding `S25FL128S` **Pin 4 (`VSS/GND`, bottom-right)** and **Pin 5 (`SI/MOSI`, top-right)** together during power-up grounds the flash data input without touching `VCC` (Pin 8 is diagonally opposite on the top-left). BootROM `V1.1.4` fails its `ROM: SFLASH-4` probe ~9 times (`ROM: CFG 0x00000006`) and drops straight into the interactive BootROM prompt `ROM: Boot? (0-9A-F<CR>)`, where option `7` starts **XMODEM-CRC** UART RAM loading. Fine metal tweezers work cleanly (a `100 Ω–330 Ω` series resistor is optional).

```text
                [ 20-pin Gold SFP Edge Connector ]
                 (Pin 15/16 = +3.3V, Pin 10/14 = GND, Pin 2 = TX, Pin 7 = RX)
                                |
          Pin 8        Pin 7        Pin 6        Pin 5
         (VCC 3.3V)  (HOLD#/IO3)    (SCK)       (SI/MOSI) <---+
          [===]        [===]        [===]        [===]        |  TWEEZER
        +----------------------------------------------+      |  SHORT
        |                                              |      |  (~2s at
        |   ^  S P A N S I O N   (WSON-8 6 x 8 mm)     |      |  power-on,
        |   |  F L 1 2 8 S ...                         |      |  RELEASE
        |  (o) Pin 1 Dot                               |      |  at Boot?!)
        +----------------------------------------------+      |
          [===]        [===]        [===]        [===]        |
          Pin 1        Pin 2        Pin 3        Pin 4        |
          (CS#)      (SO/MISO)    (WP#/IO2)     (VSS=GND) <---+
```

* **Hardware Wiring:** Standard 3.3 V USB-TTL UART (e.g., CH340 `1a86:7523` or FT232R on `<uart-host>:/dev/ttyUSB0`, `115200 8N1`): SFP `Pin 2` (TX -> adapter RX), `Pin 7` (RX <- adapter TX), `Pin 10/14` (GND), external clean `3.3 V` (`>= 500 mA`) on `Pin 15/16`.
* **Procedure:**
  1. **Dry-run verify recovery artifacts first** (does not touch `/dev/ttyUSB0`):
     ```bash
     python3 tools/uart_bootrom_recover.py --dry-run \
         --stock-mtd0 backup_module2/mtd0_uboot.bin \
         --new-mtd0 build_environment/uboot_re/mtd0_v2026.10_coldboot.bin \
         --expected-mac 00:06:B5:XX:XX:02 --expected-serial SROTBCXXXXXX
     ```
  2. **Monitor live UART on `.49`** (raw `115200 8N1`, Ctrl+C to stop once ready):
     ```bash
     sudo stty -F /dev/ttyUSB0 115200 cs8 -cstopb -parenb -ixon -ixoff -crtscts raw -echo && sudo cat /dev/ttyUSB0
     ```
  3. **Enter BootROM prompt:**
     - With power OFF, bridge `S25FL128S` **Pin 4 + Pin 5** with metal tweezers.
     - Apply `3.3 V` power for ~2 s until UART prints `ROM: CFG 0x00000006` / `ROM: SFLASH-4` (~9x) followed by **`ROM: Boot? (0-9A-F<CR>)`**.
     - **RELEASE TWEEZERS IMMEDIATELY** (otherwise `sf probe 0` in U-Boot will fail once loaded), then `Ctrl+C` the `cat` monitor.
  4. **Run automated BootROM XMODEM -> `loady` -> guarded `mtd0` flash & dual cold-boot verify:**
     ```bash
     sudo python3 ~/tools/uart_bootrom_recover.py \
         --port /dev/ttyUSB0 \
         --stock-mtd0 ~/backup_module2/mtd0_uboot.bin \
         --new-mtd0 ~/build_environment/uboot_re/mtd0_v2026.10_coldboot.bin \
         --expected-mac 00:06:B5:XX:XX:02 \
         --expected-serial SROTBCXXXXXX \
         --kill-holders \
         --log-out /tmp/uart_recovery.log
     ```
     *(To recover to an interactive RAM `FALCON =>` prompt without flashing `mtd0` yet, pass `--boot-only`.)*
* **Verified Live Proof (Module #2):** Executed end-to-end on live `SROTBCXXXXXX` (`00:06:B5:XX:XX:02`): `7\r` -> `ROM: XMODEM` -> `202,544` B (`1,583` XMODEM-CRC blocks) -> `FALCON =>` -> `loady 0x81400000` (`mtd0_v2026.10_coldboot.bin`, `crc32=0xa14a9c9c`) -> `sf erase 0 40000` + `sf write` + `cmp.b` (`Total of 262144 bytes were the same`) + `mtd1[0..64K]=ca64bba4` unchanged -> dual cold boot through `FALCON-2026 =>` and hands-free OpenWrt `14.07_ltq`. Transcript: [`build_environment/uboot_re/mtd0_v2026_uart_recovery_coldboot_log.txt`](logs/mtd0_v2026_uart_recovery_coldboot_log.txt).

### Scenario E: Complete / Unresponsive Flash Recovery (External Hardware SPI Programmer)
* **Symptom:** Both OS banks and BootROM UART XMODEM fail (dead crystal/UART, damaged BootROM TX/RX path, or replacement flash IC).
* **Target IC:** Spansion **`S25FL128S`** `16 MiB` SPI NOR (`WNG008` **WSON-8 `6 × 8 mm`** package, NOT a SOIC-8 clip — use fine `30–36 AWG` bodge wires or hot-air desolder into a WSON-8 `6 × 8 mm` breakout/socket).
* **Critical Electrical Guards (See [`SPI_BODGE_WIRE_RECOVERY_AND_UBOOT_AUDIT.md`](SPI_BODGE_WIRE_RECOVERY_AND_UBOOT_AUDIT.md)):**
  - Use the **`25xx` SPI socket ONLY** (never `24xx`).
  - **Strictly `<= 3.3 V` on ALL pins (`VCC`, `MOSI`, `SCK`, `CS#`)!** Unmodified black CH341A programmers output `5.0 V` on I/O lines; prefer Raspberry Pi `linux_spi` (native `3.3 V`) or a voltage-modded `3.3 V` CH341A.
  - Note that in-circuit pogo probing (`id1 0x00, id2 0x00`) often fails due to `PEB98035` bus contention or LDO sag; always prefer **Scenario D2** before soldering SPI wires.
* **Procedure:**
  ```bash
  # Check wiring guide, probe flash, take mandatory 16 MiB backup, and flash ONLY mtd0 (preserves mtd1 goi_config):
  python3 tools/spi_flash_recover.py --wiring
  sudo python3 tools/spi_flash_recover.py --mode probe --programmer linux_spi:dev=/dev/spidev0.0,spispeed=2000
  sudo python3 tools/spi_flash_recover.py --mode mtd0 \
      --programmer linux_spi:dev=/dev/spidev0.0,spispeed=2000 \
      --image build_environment/uboot_re/mtd0_v2026.10_coldboot.bin \
      --expected-mac 00:06:B5:XX:XX:02 --expected-serial SROTBCXXXXXX
  ```
  Only use `--mode full` with `backup/full_flash_16MB.bin` (Module #1) or `backup_module2/full_flash_16MB.bin` (Module #2) if an entire blank chip or `mtd1..5` must be restored for that exact physical module.

