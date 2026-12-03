# Nokia G-010S-P In-Circuit SPI Bodge-Wire Recovery & U-Boot Address/Flash-Safety Audit

**Target Module:** Module #2 (`nSerial=SROTBCXXXXXX`, `ethaddr=00:06:B5:XX:XX:02`)  
**SoC:** Lantiq / Intel Falcon `PEB98035` (`A22`, `CHIPID 0x201b8083`, `400 MHz` MIPS 34Kf/Kc BE)  
**Flash IC:** Spansion / Cypress **`S25FL128S`** (`16 MiB` SPI NOR, **`WNG008` 8-contact WSON `6 × 8 mm`**, `1.27 mm` pitch)  
**Reference Datasheets:** [`datasheet/CYPR_S_A0011122469_1-2541373.pdf`](`datasheet/CYPR_S_A0011122469_1-2541373.pdf` *(proprietary datasheet excluded from repo)*) (Rev. \*Q, pp. 8, 39–40, 140), [`datasheet/S25FL128S.pdf`](`datasheet/S25FL128S.pdf` *(proprietary datasheet excluded from repo)*) (Rev. 05, p. 48), and [`hack-gpon.org/ont-nokia-g-010s-p/`](https://hack-gpon.org/ont-nokia-g-010s-p/).

---

## 1. Verified Artifact Checksums (Before Touching Hardware)

| Artifact | Size | CRC32 | SHA-256 | Purpose |
|---|---:|---|---|---|
| `mtd0_v2026.10_coldboot.bin` *(GitHub Release asset / `./scripts/build_uboot.sh` output)* | `262,144` B | `0xa14a9c9c` | `eab13ca29cd1d40704abe49365181350678186c01d41604e38fe7b1d2094c27b` | **Fixed mainline `U-Boot v2026.10`** (`SPL` `14,224` B + `uImage` `121,890` B). Verified in tightened QEMU ([log](docs/logs/qemu_strict_v2026_pass_log.txt)). |
| `backup_module2/mtd0_uboot.bin`*) | `262,144` B | `0xe31e1143` | `01e9bd915148c8f4ad80f7dffc63b5c4421e9f26da37cc123b20b87433c2e193` | Original stock `mtd0` backup for Module #2. |
| `backup_module2/mtd1_uboot_env.bin`*) | `524,288` B | `0xb2c37f05` | `08f33626898d9a413a33aaf67de6c27eb195c6248206bd8a777eb2c73c6712af` | Factory `uboot_env` + unique optical `goi_config` (`SROTBCXXXXXX` / `00:06:B5:XX:XX:02`). Untouched on flash. |
| `backup_module2/full_flash_16MB.bin`*) | `16,777,216` B | `0x7f580f04` | `b0043f9b59869083a902c991c9b80dfa6c577851aef1ad4a19c415746274f188` | Full 16 MiB pre-flash dump of Module #2. |

> [!IMPORTANT]
> Module #2's factory `mtd1` (`goi_config`), kernel (`mtd2`), and rootfs/overlay (`mtd3..5`) were **never modified** when `mtd0` hung — `mtd1[0..64K]` verified unchanged at `crc32 = 0xca64bba4`. Flash **only `mtd0` (`0x000000..0x03FFFF`)** using [`tools/spi_flash_recover.py`](../tools/spi_flash_recover.py) so `mtd1..5` remain untouched.

---

## 2. In-Circuit Bodge-Wire SPI Pinout (`S25FL128S` WSON-8 `WNG008`)

### 2.1 PCB Orientation & Exposed Pad Map
Hold the opened Nokia G-010S-P PCB **top-side up** (side containing the large black `SPANSION FL128S...` package and the small 8-pin `24LC02B` marked `2P4 626 SA` directly below it), with the **20-pin gold SFP edge fingers at the TOP** and the **fiber SC cage at the BOTTOM**:

```text
                [ 20-pin Gold SFP Edge Connector ]
                 (Pin 15/16 = +3.3V, Pin 10/14 = GND)
                                |
          Pin 8        Pin 7        Pin 6        Pin 5
         (VCC 3.3V)  (HOLD#/IO3)    (SCK)       (SI/IO0 = MOSI)
          [===]        [===]        [===]        [===]
        +----------------------------------------------+
        |                                              |
        |   ^  S P A N S I O N                         |
        |   |  F L 1 2 8 S ...     (6 x 8 mm WSON-8)   |
        |                                              |
        |  (o) Pin 1 Dot                               |
        +----------------------------------------------+
          [===]        [===]        [===]        [===]
          Pin 1        Pin 2        Pin 3        Pin 4
          (CS#)      (SO/IO1=MISO) (WP#/IO2)     (VSS = GND)

                 [ Small 8-pin 24LC02B EEPROM ]
                 [   (marked "2P4 626 SA")    ]
                                |
                       [ Fiber SC/APC End ]
```

* **`WNG008` Soldering Note:** Exposed metal side fillets run along the top and bottom `6 mm` edges (`1.27 mm` pitch). Pre-tin a short length of `30–36 AWG` enameled/Kynar wire (`< 10 cm`) with flux and tack onto the side fillets; tape wires down to the PCB for strain relief before moving the board.
* **Internal Pull-Ups (Datasheet p. 8 & p. 39 Note 42):** `RESET#` and `VIO` are bonded internally to `VCC` in `WNG008`, and `WP#` (Pin 3) and `HOLD#` (Pin 7) have internal pull-ups to `VCC` — so you only need **6 wires** (`Pin 1 CS#`, `Pin 2 SO/MISO`, `Pin 4 GND`, `Pin 5 SI/MOSI`, `Pin 6 SCK`, `Pin 8 VCC`). Only tie Pin 3 or Pin 7 to `3.3 V` if a multimeter reads `< 2.5 V` on them while powered.

### 2.2 Wire-by-Wire Mapping Table

| WSON-8 Pin (on PCB) | Signal | CH341A (`25xx` Socket) | Raspberry Pi (`linux_spi`, 40-pin Header) | Safer Alternative PCB Tap & Notes |
|---|---|---|---|---|
| **Pin 1** *(Bottom-Left, at dot)* | `CS#` | Pin 1 (`CS#`) | Pin 24 (`GPIO8 / SPI0_CE0`) | Solder fine wire to WSON side fillet |
| **Pin 2** *(Bottom, 2nd from left)* | `SO / IO1` (`MISO`) | Pin 2 (`MISO / DO`) | Pin 21 (`GPIO9 / SPI0_MISO`) | Solder fine wire to WSON side fillet |
| **Pin 3** *(Bottom, 3rd from left)* | `WP# / IO2` | *(Leave open unless `< 2.5 V`)* | *(Leave open unless `< 2.5 V`)* | Internal pull-up to `VCC`; tie to `3.3 V` only if pulled low on-board |
| **Pin 4** *(Bottom-Right)* | `VSS` (`GND`) | Pin 4 (`GND`) | Pin 6 / 9 / 25 (`GND`) | **Easier tap:** SFP Edge **Pin 10 or Pin 14** (or shield) — verify `< 1 Ω` to Pin 4 |
| **Pin 5** *(Top-Right)* | `SI / IO0` (`MOSI`) | Pin 5 (`MOSI / DI`) | Pin 19 (`GPIO10 / SPI0_MOSI`) | Solder fine wire to WSON side fillet |
| **Pin 6** *(Top, 2nd from right)* | `SCK` (`CLK`) | Pin 6 (`CLK`) | Pin 23 (`GPIO11 / SPI0_SCLK`) | Solder fine wire to WSON side fillet |
| **Pin 7** *(Top, 3rd from right)* | `HOLD# / IO3` | *(Leave open unless `< 2.5 V`)* | *(Leave open unless `< 2.5 V`)* | Internal pull-up to `VCC`; tie to `3.3 V` only if pulled low on-board |
| **Pin 8** *(Top-Left)* | `VCC` (`+3.3 V`) | Pin 8 (`3.3 V`) | Pin 1 / 17 (`3.3 V`) | **Easier tap:** SFP Edge **Pin 15/16** or decoupling cap beside Pin 8 — verify `< 1 Ω` to Pin 8 |

> [!CAUTION]
> **Strictly `2.7 V – 3.6 V` I/O & Core Voltage!** Unmodified black CH341A programmers output `5.0 V` on `VCC`/`MOSI`/`CLK`/`CS#`, which exceeds `S25FL128S` and `PEB98035` absolute maximum ratings. Measure programmer lines with a multimeter before connecting, or use native `3.3 V` Raspberry Pi GPIO (`linux_spi`). Also never connect UART wires (SFP Pin 2 / Pin 7) while SPI flashing.

### 2.3 Pre-Power & In-Circuit Contention Troubleshooting
1. **Unpowered Continuity Checks:** Confirm `< 1 Ω` between Pin 4 and GND, `< 1 Ω` between Pin 8 and your `3.3 V` tap, and **no shorts** between adjacent pins (`1-2`, `2-3`, `3-4`, `5-6`, `6-7`, `7-8`, or `VCC-GND`).
2. **Slow Probe First:**
   ```bash
   # Raspberry Pi (recommended 3.3V programmer)
   sudo flashrom -p linux_spi:dev=/dev/spidev0.0,spispeed=1000
   # Or 3.3V-verified CH341A
   sudo flashrom -p ch341a_spi
   ```
3. **If `flashrom` Sees `0x00`/`0xFF` or No Chip In-Circuit:**
   * **Power brownout:** Powering the module in-circuit also wakes the Falcon SoC (`~200–350 mA` peak), which can droop a tiny programmer LDO below `2.7 V`. Feed clean `3.3 V` (>= `500 mA`) to SFP Pins 15/16 + GND (common GND with programmer, programmer `VCC` disconnected) and measure voltage right at Pin 8.
   * **SoC SPI bus contention:** The `PEB98035` SoC tries to boot `mtd0` upon power-up and drives `SCK`/`CS#`. If slow `spispeed=1000` still fails, locate the `25.000 MHz` 4-pad gold crystal near the bottom screw hole; probe its pads to identify `GND` vs clock pins and hold the passive crystal input pad to `GND` via a `100 Ω` resistor *before* applying `3.3 V` to hold the SoC in clockless reset while keeping SPI pins high-Z.

### 2.4 Isolated Recovery Flash Command
Once `flashrom` detects `"S25FL128S......0" (16384 kB, SPI)`, flash **only `mtd0` (`0x000000..0x03FFFF`)** using [`tools/spi_flash_recover.py`](../tools/spi_flash_recover.py) (takes a mandatory 16 MiB backup first, verifies `ethaddr=00:06:B5:XX:XX:02` and `nSerial=SROTBCXXXXXX` in `mtd1`, flashes via layout `-i mtd0`, and reads back all 16 MiB to confirm both `mtd0` and `mtd1`):
```bash
sudo python3 tools/spi_flash_recover.py --mode mtd0 \
    --programmer linux_spi:dev=/dev/spidev0.0,spispeed=2000 \
    --image build_environment/uboot_re/mtd0_v2026.10_coldboot.bin \
    --expected-mac 00:06:B5:XX:XX:02 --expected-serial SROTBCXXXXXX
```
*(Or swap `--image backup_module2/mtd0_uboot.bin` if you prefer restoring stock `2011.12` first.)*

---

## 3. Complete Address Audit: Stock U-Boot vs. Mainline `U-Boot v2026.10`

### 3.1 Physical vs. `KSEG1` MMIO Register Map
Every custom file in `uboot/src` (`arch/mips/mach-falcon/`, `drivers/spi/falcon_spi.c`, `drivers/net/falcon_eth.c`, `drivers/serial/serial_lantiq_asc.c`, `arch/mips/dts/falcon-nokia-g010sp.dts`) was audited line-by-line against Ghidra decompilation of stock `mtd0` (`backup_module2/mtd0_uboot.bin`) and live register dumps ([`falcon_m4_live_regs.txt`](docs/logs/falcon_m4_live_regs.txt)):

| Peripheral Block | Physical / DTS Base | `KSEG1` Virtual Base | Stock `mtd0` Usage (Ghidra) | Mainline `v2026.10` (`SPL` & `BL2`) | Status |
|---|---|---|---|---|---|
| **EBU / EBU-SF SPI** | `0x18000000` | `0xB8000000..0xB8000098` | `REGCFG *(0xb8000084)=0xff000204`, `SFCON`=`+0x80`, `SFSTAT`=`+0x88`, `SFCMD`=`+0x8c`, `SFADDR`=`+0x90`, `SFDATA`=`+0x94`, `SFIO`=`+0x98` (`0xc`), `BUSRCON0`/`BUSWCON0` (`0xf0000000`) | Identical in `spl_main.c` and DTS `spi@18000000` / `falcon_spi.c` | **1:1 Exact** |
| **`SYS1` Clock/Reset/EBUCC** | `0x1EF00000` | `0xBEF00000..0xBEF000D8` | `CLKS` `+0x00`, `CLKEN` `+0x04`, `CLKCLR` `+0x08`, `ACTS` `+0x20`, `ACT` `+0x24`, `DEACT` `+0x28`, `REBOOT` `+0x2c`, `CPU0CC` `+0x40`, `GPE_PLL` `+0xbc`, **`EBUCC` `+0xc4` (`0xbef000c4`)**, `RBT` `+0xc8`, `RBT_STAT` `+0xd0`, `RBT_CLR` `+0xd8` | `spl_main.c`, `cpu.c`, `cmd_falcon.c`, `reset.c`, `falcon_eth.c` (`SYS1_GPE_PLL`), and **fixed `falcon_spi.c` (`FALCON_SYS1_EBUCC 0xbef000c4`)** | **1:1 Exact (Fixed)** |
| **`SYS_GPE` Power Domain** | `0x1D700000` | `0xBD700000..0xBD70002C` | `FUN_bf2035b8`: calls `SYS1_GPE_PLL` (`0xbef000bc` |= `0x2000000`) first, then `0xbd700004/20/24` (`0x3101`) | `falcon_eth.c` (`sys_gpe_hw_activate(0x3101)` inside `falcon_gpe_init_once()`) | **1:1 Exact** |
| **`SYS_ETH` Power Domain** | `0x1DB00000` | `0xBDB00000..0xBDB000C4` | `FUN_bf2034e4`: `CLKS` `+0x00`, `CLKEN` `+0x04`, `CLKCLR` `+0x08`, `ACTS` `+0x20`, `ACT` `+0x24`, `REBOOT` `+0x2c`, `EXTPHY` `+0xb8`, `GMUXC` `+0xbc` (`0x3214`), `DATAPATH` `+0xc4`; `0x80` (`SGMII_MAC`), `0x400` (`SERDES`) | `falcon_eth.c` activates `0x480` (`0x80 | 0x400`) + `0x1` (`falcon_gpe_init_once`) before `SGMII_MAC`/`SERDES` access; `falcon_eth_write_hwaddr` deferred until `priv->gpe_init` | **1:1 Exact (Fixed)** |
| **GPE / FSQM / IQM / EGP / EIM** | `0x1D400000..0x1D5FFFFF` | `0xBD400100..0xBD5C0000` | Initialized after `SYS_GPE (0x3101)` | `falcon_eth.c` (`GPE_ARB 0xbd400100`, `IQM 0xbd410000`, `EGP 0xbd440000`, `EIM 0xbd460000`, `FSQM 0xbd500000..0xbd5c0000`) | **1:1 Exact** |
| **SGMII MAC & SERDES** | `0x1D800000..0x1D808FFF` | `0xBD800000..0xBD808FFF` | `SGMII_MAC` `0xbd80002c/34/4c`, `SERDES` `0xbd808800..0xbd808cb0` | `falcon_eth.c` writes exact offsets after `sys_eth_activate(0x480)` | **1:1 Exact** |
| **ASC0 UART** | `0x1E100C00` | `0xBE100C00..0xBE100C80` | `CLC` `0x100`, `CON` `R` bit 15, `TXFCON`/`RXFCON`, `FDV`/`BG`, `ABCON 0x10300`, `WHBSTATE` | Identical in `serial_lantiq_asc.c` + `spl_main.c` (`DEBUG_UART_BASE=0xbe100c00`, `100 MHz`) | **1:1 Exact** |
| **`STATUS` & eFuse** | `0x1E802000` | `0xBE802000..0xBE802044` | `CHIPID` `+0x0c`, `CHIPCONF` `+0x10`, `FUSE0` `+0x38`, `FUSE1` `+0x3c`, `CONFIG` `+0x40`, `FUSE3` `+0x44` | Identical in `spl_main.c`, `cpu.c`, `cmd_falcon.c`, `falcon_eth.c` | **1:1 Exact** |
| **`DCDC_CORE` & `DCDC_DDR`** | `0x1E803000`, `0x1E804000` | `0xBE803000`, `0xBE804000` | Activated via `SYS1_ACT` (`0x100` / `0x200`) before access; ADC `0x58` poll | Identical in `spl_main.c`; safely falls back to `-1` when external PMIC supplies board rails | **1:1 Exact** |
| **SSB Control & Pkt Buffer** | `0x1F080000`, `0x1F200000` | `0xBF080008`, `0xBF200000` | `SSB_CTRL 0xbf080008`, `256 KiB` internal SRAM `0xBF200000..0xBF23FFFF` | `SPL` linked at `0xBF201000`, stack `0xBF23F000`. Note: `SPL` completes before `BL2` starts, so `SSB_PKT_BASE` is unused during `SPL`, and `eth` reclaims SSB cleanly inside `BL2` (`0x81000000`) | **No overlap** |
| **DDR2 Controller & PHY** | `0x1F700000..0x1F701FFF` | `0xBF700418`, `0xBF701000..0xBF7013D0` | Full `0x000..0x3d0` register table + `0xbf700418 &= ~0x10000` + `0x0b0 = 0x02000401` (`64 MiB`) | Identical in `spl_main.c` (`ddr2_cold_init`); verified on live silicon in Pre-Flight 2 (`Slice 0=0x97`, `Slice 1=0x8f`) | **1:1 Exact** |

### 3.2 SDRAM Memory Map (`64 MiB`: Physical `0x00000000..0x03FFFFFF`, `KSEG0` `0x80000000..0x83FFFFFF`)

| Range (`KSEG0`) | Owner / Role | Notes |
|---|---|---|
| `0x80000000 .. 0x80FF0000` | Early init stack (`0x80FF0000` downward), Linux `vmlinux` decompression destination (`0x80001000+`), `bi_boot_params` (`0x80000100`) | `CONFIG_CUSTOM_SYS_INIT_SP_ADDR=0x80ff0000` |
| `0x80F00000` *(Stock `ram_addr`)* | Stock `mtd1` default `${ram_addr}=80F00000` | **SAFE with BL2 `v2026.10`!** BL2 starts at `0x81000000` and relocates to `0x83FA0000` (`LMB` reserves `0x82E8F000..0x83FFFFFF`), leaving `0x80F00000..0x82E8EFFF` (`~31.5 MiB` free for `tftpboot`/`loady`/`bootm`!). |
| `0x81000000 .. 0x810500D0` | `BL2` `u-boot-full.bin` (`327,917` B) pre-relocation load/entry | `SPL` decompresses LZMA `uImage` here, flushes D$/I$, and jumps to `0x81000000`; immediately free once relocated to `0x83FA0000`. |
| `0x81400000` *(v2026 `loadaddr`)* | `CONFIG_SYS_LOAD_ADDR=0x81400000` (`default` `loady`/`tftpboot` address if omitted) | `26.5 MiB` below LMB ceiling (`0x82E8F000`). Safe for kernels, `uImage`, and `sysupgrade` images up to `~15.25 MiB` (`0x81400000 + 0xF40000 = 0x82340000 < 0x82E8F000`). |
| `0x81800000` & `0x81C00000` | `SPL`-only `SCRATCH_COMP_ADDR` & `LZMA_HEAP_ADDR` | Used only inside `SPL` before jumping to `0x81000000`. |
| `0x82E8F000 .. 0x83FFFFFF` | Relocated `U-Boot 2026.10` (`relocaddr=0x83fa0000`), FDT (`0x83e8fba0`), `1 MiB` heap (`0x100000`), stack, LMB reserved (`17.4 MiB` total) | Protected by `CONFIG_LMB=y`; `tftpboot`/`loady` refuse to overwrite reserved U-Boot memory (note: older `bootm` / `vpe1` uses `0x83f00000` inside Linux once U-Boot exits). |

### 3.3 SPI Flash Layout (`16 MiB` = `0x00000000..0x00FFFFFF`, `64 KiB` erase sectors on `s25fl128s`)

| Region | Flash Offset | Size | Stock `U-Boot 2011.12` | Mainline `U-Boot v2026.10` | Match |
|---|---:|---:|---|---|---|
| `mtd0` (`uboot` RO) | `0x000000` | `256 KiB` (`0x40000`) | BootROM TLV (`0x000000` `REGCFG`, `DATA -> 0xBF201000`, `EXEC -> 0xBF201000`) | BootROM TLV (`0x000000` -> `SPL` `14,224` B) + LZMA `uImage` at `0x008000` (`121,890` B) | **Identical `256 KiB` boundary** |
| `mtd1` (`uboot_env`) | `0x040000` | `512 KiB` (`0x80000`) | Primary `0x040000` (`64 KiB` / `256 KiB` sect), Redundant `0x080000` (`64 KiB`) | `ENV_OFFSET=0x40000`, `ENV_OFFSET_REDUND=0x80000`, `ENV_SIZE=0x10000`, `ENV_SECT_SIZE=0x40000` | **1:1 Byte-Compatible** |
| `mtd2..4` (`image0`) | `0x0C0000` | `7,424 KiB` (`0x740000`) | `kernel0_offs=0xC0000` | Reads same `mtd1` env (`boot_image0` -> `0xC0000`) | **Identical** |
| `mtd5` (`image1`) | `0x800000` | `8,192 KiB` (`0x800000`) | `kernel1_offs=0x800000` | Reads same `mtd1` env (until you repartition to `15616k`) | **Identical** |

---

## 4. Flash Safety Audit: Using `tftpboot` or UART (`loady` / `loadx` / `loadb` / `loads`)

**Direct Answer:** Neither `tftpboot` nor UART serial loaders (`loady`, `loadx`, `loadb`, `loads`) ever write to SPI flash on their own — they **only write to SDRAM** (protected by `CONFIG_LMB=y` below `0x82E8F000`). **However, three secondary behaviors CAN cause flash trouble if overlooked:**

### 4.1 SAFE: RAM-Only Downloads (`tftpboot`, `loady`, `ping`)
* **`tftpboot <addr> <file>` (`0x81400000` or `${ram_addr}`=`0x80F00000`):** Writes only to SDRAM. `falcon_spi` is untouched.
* **UART `loady` / `loadx` / `loadb` / `loads` (`CONFIG_CMD_LOADB=y`, `CONFIG_CMD_LOADS=y`, timeout `90 s`):** Enabled in `u-boot.cfg`, tested cleanly over `ASC0` (`0xbe100c00`, `115200 8N1`), writes only to SDRAM.
* **`CONFIG_SPI_FLASH_UNLOCK_ALL=y`:** In `drivers/mtd/spi/spi-nor-ids.c` line 463, `s25fl128s` does **not** carry `SPI_NOR_HAS_LOCK` (nor is it Atmel/Intel/SST), so `spi_nor_init()` does **not** issue spurious `WRSR` Status Register writes on every boot!
* **Important Warning About Chained `setenv` / `loady` Line Length:** Both `U-Boot 2026.10` (`CONFIG_SYS_CBSIZE=2048`, `CONFIG_SYS_PBSIZE=2073`) and stock `mtd1` support long `goi_config` (`1,090` B) without truncating. Still, never run `saveenv` after setting temporary test variables (`setenv ipaddr 192.168.1.222`) unless you intend to persist them.

### 4.2 HAZARDS IN EXISTING `mtd1` SCRIPTS (When Combining TFTP/UART With `sf` Writes)
Stock `mtd1` contains legacy environment macros (`printenv` from `backup_module2/mtd1_uboot_env.bin`*)) with **real flash-brick hazards** if invoked blindly:

1. **HAZARD #1 — `;` Instead of `&&` in `mtd1` Update Macros:**
   Look verbatim at stock `mtd1`:
   ```text
   update_image0=tftp ${ram_addr} ${tftppath}${image_name}-squashfs.image;sf probe 0;sf erase ${kernel0_offs} +${filesize};sf write ${ram_addr} ${kernel0_offs} ${filesize}
   update_uboot=run load_uboot && run save_uboot
   save_uboot=sf probe 0;sf erase 0 40000;sf write ${ram_addr} 0 ${filesize}
   reset_uboot_env=sf probe 0;sf erase 40000 80000
   ```
   * **Why `update_image0` / `save_uboot` are dangerous:** Because they use `;` instead of `&&`, if **`tftp` or `loady` fails**, `${filesize}` still holds the **previous transfer's size** (or empty!), so `sf erase ... +${filesize}; sf write ...` will **erase flash and write stale RAM garbage**!!
   * **Why `load_uboot` / `update_uboot` is dangerous:** `load_uboot` expects `u-boot.img` and `save_uboot` writes raw `${ram_addr}` (`0x80F00000`) to `0x0` (`mtd0`). If `${filesize}` is not an exact BootROM TLV `mtd0` binary (`262,144` B), **`run update_uboot` bricks `mtd0`!**
   * **Why `reset_uboot_env` is catastrophic:** `sf erase 40000 80000` wipes **all of `mtd1` (`0x40000..0xBFFFF`)**, permanently destroying **`goi_config` laser calibration**, `ethaddr`, and `nSerial`! **NEVER run `reset_uboot_env`.**
2. **HAZARD #2 — `saveenv` Sector Alignment (`env/sf.c`):**
   * Verified in `uboot/src/env/sf.c`: `CONFIG_ENV_OFFSET=0x40000`, `CONFIG_ENV_OFFSET_REDUND=0x80000`, `CONFIG_ENV_SIZE=0x10000`, `CONFIG_ENV_SECT_SIZE=0x40000`, and `s25fl128s` physical erase size is `64 KiB` (`0x10000`).
   * Because `sect_size (0x40000) > env_size (0x10000)`, `env_sf_save()` reads `192 KiB` (`saved_buffer` at `0x50000..0x7FFFF` or `0x90000..0xBFFFF`), erases the `256 KiB` logical block (`4 × 64 KiB`), writes the new `64 KiB` slot + `goi_config`, writes back the `192 KiB` tail, and marks the previous slot obsolete (`0x00`).
   * **If power is lost mid-`saveenv`:** The redundant slot protects `mtd1`, **unless** power is lost before any valid backup exists. Verified safe and 1:1 compatible with `fw_printenv`/`fw_setenv` in QEMU (`qemu_strict_v2026_pass_log.txt`). Still, **never interrupt power while `Saving Environment to SPIFlash...` is printing.**
3. **HAZARD #3 — UART/TFTP Recovery Rules Going Forward:**
   Always run commands with explicit `&&`, verify `crc32` and `${filesize}` before touching `sf erase`, and use explicit hex lengths:
   ```text
   # Safe TFTP / UART flash pattern (never use stock semicolon update_* macros!)
   tftpboot 0x81400000 <file> && crc32 0x81400000 ${filesize}
   # OR over UART YMODEM:
   loady 0x81400000 115200 && crc32 0x81400000 ${filesize}
   ```
   And before `sf erase` / `sf write` on `mtd0`:
   * Verify `crc32` matches the expected build (`a14a9c9c` for fixed `mtd0_v2026.10_coldboot.bin`),
   * Verify `${filesize}` equals `40000` (`262144`),
   * Only then run `sf probe 0 && sf erase 0 40000 && sf write 0x81400000 0 40000 && sf read 0x81500000 0 40000 && cmp.b 0x81400000 0x81500000 40000`.
   * **Do NOT issue `reset` if `cmp.b` or `crc32` fails** — snapshot `mtd0` to `0x81600000` first (`sf read 0x81600000 0 40000`) so you can immediately roll back while U-Boot is still live in RAM!

---

## 5. Post-Recovery Sanity & Verification Checklist

After you finish bodge-wire flashing (`mtd0_v2026.10_coldboot.bin` or stock `backup_module2/mtd0_uboot.bin`), remove the SPI wires cleanly, inspect for solder bridges under magnification, and run this verification in UART (`115200 8N1`):

1. **Cold Boot Banner & `mtd1` Preservation:**
   * Confirm UART prints:
     * `ROM: V1.1.4` -> `ROM: CFG 0x00000006` -> `ROM: SFLASH-4`
     * `Falcon SPL v2026.10 (cold-boot)` -> `DDR2: 64 MiB OK` -> `SPL: Jumping to 0x81000000`
     * `U-Boot 2026.10-dirty ...` -> `Loading Environment from SPIFlash... SF: Detected s25fl128s ... OK`
     * `Net:   eth0: ethernet@1d400000`
2. **At `FALCON-2026 => ` Prompt (Read-Only Sanity Checks):**
   ```text
   version
   bdinfo
   dm tree
   chipinfo
   ddrstatus
   sf probe 0
   sf read 0x81400000 0x0 0x40000
   crc32 0x81400000 0x40000
   printenv ethaddr nSerial committed_image bootcmd max_kernel_size
   printenv goi_config
   ```
   * Expected values on Module #2: `crc32 = a14a9c9c`, `ethaddr=00:06:B5:XX:XX:02`, `nSerial=SROTBCXXXXXX`, `goi_config` ending in `====@`.
3. **Cold-Boot SGMII & TFTP Sanity (RAM-only, no `saveenv`):**
   ```text
   setenv ipaddr 192.168.1.222
   setenv serverip 192.168.1.100
   ping 192.168.1.100
   ```
   * Expect `SGMII: Link Speed is 1000 Mbps - FULL duplex connection` and `host 192.168.1.100 is alive`.
4. **Hands-Free Cold Autoboot Into OpenWrt:**
   * Run `reset` without pressing a key -> verify `bootcmd=run boot_image0` loads Linux `3.10.49` cleanly, `cat /proc/mtd` shows all 6 partitions, `dd if=/dev/mtd0ro bs=262144 count=1 2>/dev/null | sha256sum` matches `eab13ca29cd1d40704abe49365181350678186c01d41604e38fe7b1d2094c27b`, and `fw_printenv goi_config | wc -c` prints `1091` (`1090` chars + newline).
