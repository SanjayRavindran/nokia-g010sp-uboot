---
name: nokia-g010sp-bootrom-recovery
description: Zero-solder Lantiq Falcon BootROM V1.1.4 UART XMODEM-CRC unbricking (Pin 4+5 tweezer trick -> ROM: Boot? -> 7 -> loady), external S25FL128S WSON-8 flashrom fallback, and pre-flash tightened QEMU cold-boot verification for Nokia G-010S-P SFP ONT modules.
---

# Nokia G-010S-P BootROM & SPI Flash Recovery

Use this skill when a **Nokia G-010S-P** (`PEB98035` / `S25FL128S` `16 MiB` WSON-8 `WNG008`) has a dead or hung `mtd0` bootloader, fails cold boot before `FALCON =>`, or needs emergency recovery via Falcon BootROM `V1.1.4` UART or external SPI `flashrom`.

## 1. Recovery Decision Tree

| Symptom / Target State | Tier & Tool | Notes |
|---|---|---|
| U-Boot `FALCON =>` / `FALCON-2026 =>` still responsive | **Standard:** `loady 0x81400000` or `tftpboot` + guarded `sf erase/write` | Or run `tools/uboot_manager.py` / `tools/serial_recovery_ymodem.py` for OS banks. |
| `mtd0` hung/corrupt before `FALCON =>` (UART still prints BootROM or goes silent until Pin 4+5 short) | **Tier 1 (Preferred, Zero-Solder):** Pin 4+5 Tweezer -> `ROM: Boot? (0-9A-F<CR>)` -> [`tools/uart_bootrom_recover.py`](../../../tools/uart_bootrom_recover.py) | Proven on live Module #2; bypasses in-circuit SPI contention without soldering. |
| BootROM UART silent / dead flash / crystal unresponsive | **Tier 2 (Hardware Fallback):** [`tools/spi_flash_recover.py`](../../../tools/spi_flash_recover.py) (`flashrom`) | Follow [`SPI_BODGE_WIRE_RECOVERY_AND_UBOOT_AUDIT.md`](../../../docs/SPI_BODGE_WIRE_RECOVERY_AND_UBOOT_AUDIT.md). |

## 2. Non-Negotiable Recovery Guardrails

1. **Identity Check First:** Verify target module before touching flash — **Module #1** (`ethaddr=00:06:B5:XX:XX:01`) vs **Module #2** (`ethaddr=00:06:B5:XX:XX:02`, `nSerial=SROTBCXXXXXX`).
2. **Never Erase/Cross-Flash `mtd1` (`0x040000..0x0BFFFF`):** `mtd1` stores unique factory optical calibration (`goi_config`). Never run `run reset_uboot_env` (`sf erase 40000 80000`).
3. **Never Run Stock `;`-Chained Macros Over Unreliable Links:** Stock `update_image0` and `save_uboot` execute `sf erase` unconditionally even if `tftpboot` fails.
4. **Never Issue `reset` Until Flash Readback Passes:** After `sf write 0x81400000 0 40000`, run `sf read` + `crc32`, `cmp.b` (`Total of 262144 bytes were the same` or `byte(s)`), AND re-check `mtd1[0..64K]` CRC32 while still at the live U-Boot prompt.
5. **External SPI Electrical Limit:** Use the **`25xx` socket ONLY** (never `24xx`) and verify **`<= 3.3 V` on ALL pins** (`VCC`, `MOSI`, `SCK`, `CS#`).

## 3. Tier 1: Zero-Solder BootROM `V1.1.4` UART Recovery

Shorting `S25FL128S` **Pin 4 (`VSS/GND`, bottom-right)** + **Pin 5 (`SI/MOSI`, top-right)** prevents BootROM `V1.1.4` from reading SPI flash (`ROM: CFG 0x00000006` / `ROM: SFLASH-4` x9) and forces `ROM: Boot? (0-9A-F<CR>)`. `VCC` (Pin 8) is diagonally opposite on top-left; bare metal tweezers work safely (an optional `100 Ω–330 Ω` resistor works too).

```text
                [ 20-pin Gold SFP Edge Connector ]
                 (Pin 15/16=+3.3V, Pin 10/14=GND, Pin 2=TX, Pin 7=RX)
                                |
          Pin 8        Pin 7        Pin 6        Pin 5
         (VCC 3.3V)  (HOLD#/IO3)    (SCK)       (SI/MOSI) <---+
          [===]        [===]        [===]        [===]        | TWEEZER
        +----------------------------------------------+      | SHORT
        |   ^  S P A N S I O N   (WSON-8 6 x 8 mm)     |      | (~2s at
        |  (o) Pin 1 Dot                               |      | power-on)
        +----------------------------------------------+      |
          [===]        [===]        [===]        [===]        |
          Pin 1        Pin 2        Pin 3        Pin 4        |
          (CS#)      (SO/MISO)    (WP#/IO2)     (VSS=GND) <---+
```

### Step-by-Step Execution (`<uart-host>:/dev/ttyUSB0`, `115200 8N1`)

1. **Validate payloads offline first (`--dry-run`, safe on Windows or `.49`):**
   ```bash
   python3 tools/uart_bootrom_recover.py --dry-run \
       --stock-mtd0 backup_module2/mtd0_uboot.bin \
       --new-mtd0 build_environment/uboot_re/mtd0_v2026.10_coldboot.bin \
       --expected-mac 00:06:B5:XX:XX:02 --expected-serial SROTBCXXXXXX
   ```
2. **Start live UART monitor on `.49`:**
   ```bash
   sudo stty -F /dev/ttyUSB0 115200 cs8 -cstopb -parenb -ixon -ixoff -crtscts raw -echo && sudo cat /dev/ttyUSB0
   ```
3. **Trigger BootROM prompt:** Bridge **Pin 4 + Pin 5**, apply `3.3 V` for ~2 s until **`ROM: Boot? (0-9A-F<CR>)`** appears, **RELEASE tweezers immediately**, then `Ctrl+C` the `cat` monitor.
4. **Execute recovery:**
   - **Boot to RAM `FALCON =>` only (diagnostic/manual mode):**
     ```bash
     sudo python3 ~/tools/uart_bootrom_recover.py \
         --port /dev/ttyUSB0 \
         --stock-mtd0 ~/backup_module2/mtd0_uboot.bin \
         --boot-only --kill-holders \
         --expected-mac 00:06:B5:XX:XX:02 --expected-serial SROTBCXXXXXX
     ```
   - **Full guarded `mtd0` recovery + dual cold-boot verify:**
     ```bash
     sudo python3 ~/tools/uart_bootrom_recover.py \
         --port /dev/ttyUSB0 \
         --stock-mtd0 ~/backup_module2/mtd0_uboot.bin \
         --new-mtd0 ~/build_environment/uboot_re/mtd0_v2026.10_coldboot.bin \
         --expected-mac 00:06:B5:XX:XX:02 --expected-serial SROTBCXXXXXX \
         --kill-holders --log-out /tmp/uart_recovery.log
     ```

### Field Gotchas
- **`sf probe 0` fails at `FALCON =>`:** Tweezers were still touching Pin 4+5 (or SPI clock/data pins). Lift completely once `ROM: Boot?` appears.
- **Port busy (`cat`/`screen` still open):** Pass `--kill-holders` (runs `fuser -k /dev/ttyUSB0`).
- **OpenWrt `14.07_ltq` BusyBox has no `sha256sum`:** Always verify flashed `mtd0` inside U-Boot using `sf read` + `crc32` + `cmp.b` (which the script runs automatically in Phase B and Phase C1).

## 4. Tier 2: External SPI `flashrom` Fallback

If BootROM UART fails, use [`tools/spi_flash_recover.py`](../../../tools/spi_flash_recover.py) and [`SPI_BODGE_WIRE_RECOVERY_AND_UBOOT_AUDIT.md`](../../../docs/SPI_BODGE_WIRE_RECOVERY_AND_UBOOT_AUDIT.md):
```bash
python3 tools/spi_flash_recover.py --wiring
sudo python3 tools/spi_flash_recover.py --mode probe --programmer linux_spi:dev=/dev/spidev0.0,spispeed=2000
sudo python3 tools/spi_flash_recover.py --mode backup --programmer linux_spi:dev=/dev/spidev0.0,spispeed=2000
sudo python3 tools/spi_flash_recover.py --mode mtd0 \
    --programmer linux_spi:dev=/dev/spidev0.0,spispeed=2000 \
    --image build_environment/uboot_re/mtd0_v2026.10_coldboot.bin \
    --expected-mac 00:06:B5:XX:XX:02 --expected-serial SROTBCXXXXXX
```
- **In-circuit `id1 0x00, id2 0x00`:** Caused by `PEB98035` bus contention or programmer `3.3 V` LDO sag — switch to Raspberry Pi `linux_spi` with external `3.3 V` (`>= 500 mA`), or use Tier 1 UART BootROM instead.
- **Black CH341A warning:** Unmodified black CH341A dongles output `5.0 V` on SPI I/O pins; never attach without a confirmed `3.3 V` hardware mod.

## 5. Mandatory Pre-Flash Gate (Tightened QEMU on `<build-host>`)

Before flashing any newly built or modified `mtd0` image to real hardware:
1. Run it under the tightened clock/PLL-gating emulator `qemu-system-mips -M lantiq-falcon` on `<build-host>` (cold POR state: `SYS1_ACTS=0x80001010`, GPE PLL off, `SYS_GPE_ACTS=0`, `SYS_ETH_ACTS=0`).
2. Confirm **zero** `FALCON BUS FAULT` aborts across SPL -> DDR2 init -> `sf probe 0` -> env load -> `ping` (SGMII active) -> `saveenv` -> `reset`.

## 6. Verified Artifacts & Reference Logs

| Artifact | Size | CRC32 | SHA-256 / Notes |
|---|---:|---|---|
| `backup/mtd0_uboot.bin` & `backup_module2/mtd0_uboot.bin` | `262,144` B | `0xe31e1143` | `01e9bd915148c8f4ad80f7dffc63b5c4421e9f26da37cc123b20b87433c2e193` (BootROM TLV `[:0x031730]` = `202,544` B / `1,583` XMODEM blocks) |
| `mtd0_v2026.10_coldboot.bin` *(GitHub Release asset / `./scripts/build_uboot.sh` output)* | `262,144` B | `0xa14a9c9c` | `eab13ca29cd1d40704abe49365181350678186c01d41604e38fe7b1d2094c27b` (Fixed mainline `U-Boot v2026.10`) |
| `backup/mtd1_uboot_env.bin` | `524,288` B | `0xe2eab248` | Module #1 (`00:06:B5:XX:XX:01`) factory `goi_config` |
| `backup_module2/mtd1_uboot_env.bin` | `524,288` B | `0xb2c37f05` | Module #2 (`SROTBCXXXXXX` / `00:06:B5:XX:XX:02`); live `mtd1[0..64K]` CRC32=`ca64bba4` |

- Full recovery walkthrough: [`RECOVERY_AND_UNBRICK_GUIDE.md`](../../../docs/RECOVERY_AND_UNBRICK_GUIDE.md)
- SPI wiring & U-Boot safety audit: [`SPI_BODGE_WIRE_RECOVERY_AND_UBOOT_AUDIT.md`](../../../docs/SPI_BODGE_WIRE_RECOVERY_AND_UBOOT_AUDIT.md)
- Live Module #2 UART BootROM recovery & dual cold-boot transcript: [`mtd0_v2026_uart_recovery_coldboot_log.txt`](../../../docs/logs/mtd0_v2026_uart_recovery_coldboot_log.txt)
