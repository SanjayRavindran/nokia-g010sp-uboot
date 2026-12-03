# Nokia G-010S-P Hardware Architecture & ISP Integration Reference

This guide summarizes the hardware interfaces, SPI flash layout, optical calibration architecture (`goi_config`), SGMII link setup, and GPON fiber compatibility notes for the **Nokia / Alcatel-Lucent G-010S-P** SFP ONT stick.

---

## 1. SoC & 16 MiB SPI NOR Flash Layout

* **SoC:** Lantiq / Intel Falcon `PEB98035` (`A22`, `400 MHz` MIPS32r2 Big-Endian, 34Kc)
* **RAM:** `64 MiB` DDR2 (`0x80000000..0x83FFFFFF`)
* **SPI NOR Flash:** `16 MiB` Spansion `S25FL128S` (`WNG008` `6 × 8 mm` WSON-8 package)

### Stock Dual-Bank Partition Map
```text
0x000000 ┌───────────────────────────────────────────┐ 0x000000 (0 KiB)
         │  mtd0: uboot (256 KiB)                    │  BootROM TLV + U-Boot
0x040000 ├───────────────────────────────────────────┤ 0x040000 (256 KiB)
         │  mtd1: uboot_env (512 KiB)                │  Primary:   0x040000
         │  Contains unique goi_config calibration   │  Redundant: 0x080000
0x0C0000 ├───────────────────────────────────────────┤ 0x0C0000 (768 KiB)
         │  BANK 0: mtd2 linux / image0 (7,424 KiB)  │  Kernel + SquashFS
0x4B0000 ├ - - - - - - - - - - - - - - - - - - - - - ┤
         │  mtd4 rootfs_data (JFFS2 Overlay)         │
0x800000 ├───────────────────────────────────────────┤ 0x800000 (8 MiB)
         │  BANK 1: mtd5 image1 (8,192 KiB)          │  Backup / Dual-Boot Bank
0x1000000└───────────────────────────────────────────┘ 0x1000000 (16 MiB)
```

---

## 2. Unique Optical Calibration (`goi_config`)

Each G-010S-P stick has individually factory-calibrated laser diode bias/modulation curves and Avalanche Photodiode (APD) breakdown tables stored in `mtd1` under the U-Boot environment variable `goi_config` (base64 + gzip tar archive).

On boot, stock firmware unpacks `goi_config` into `/etc/optic/`:
```sh
fw_printenv goi_config | sed -e '1d' -e '$d' | tr -d '\r\n@' | base64 -d | tar -xz -C /etc/optic/
```
Extracted tables include `goi_table_laser_ref.csv`, `goi_table_vapd_bd.csv`, `goi_table_rssi1490_corr.csv`, and `goi_table_text_corr.csv`. **Never cross-flash `mtd1` between different modules or run `reset_uboot_env`.**

---

## 3. SFP UART Edge Pinout (`115200 8N1`, `3.3 V` TTL)

Connect a `3.3 V` USB-UART adapter (`CH340`, `FT232R`, `CP2102`):

| SFP Edge Pin | SFP Signal | USB-UART Connection | Notes |
|---|---|---|---|
| **Pin 2** | `TX_FAULT` / `ASC0_TX` | Adapter **RXD** | Serial data out from module |
| **Pin 7** | `MOD-DEF0` / `ASC0_RX` | Adapter **TXD** | Serial data in to module |
| **Pin 10 / 14** | `VeeR` / `VeeT` | Adapter **GND** | Common ground |
| **Pin 15 / 16** | `VccR` / `VccT` | External `+3.3 V` (`>= 500 mA`) | Bench power or SFP cage power |

> **Stock Autoboot Interruption:** Stock Nokia U-Boot prints `Press SPACE to delay and Ctrl-C to abort autoboot in 5 seconds` — send **`SPACE` (`0x20`) + `Ctrl-C` (`0x03`)**, not just `Enter`.

---

## 4. SGMII Link Mode & Timing

* **Mode 5 (`sgmii_mode=5`):** Forces `2.5 Gbps` SGMII. Standard `1 Gbps` media converters and switches will show **no link** when `sgmii_mode=5` is set.
* **Mode 15 (`TBI_AUTODETECT`, default when `sgmii_mode` is unset):** Auto-negotiates standard `1000Base-X` / `1 Gbps` full duplex cleanly.
* **Settling Time:** In stock Lantiq OpenWrt `14.07_ltq`, `lct0` takes ~65–70 seconds after kernel boot to initialize GPE/SGMII and bring link UP.

---

## 5. OpenWrt Overlay & Fiber Optics Safety

* **JFFS2 `/overlay` Shadowing:** When reflashing rootfs/OS banks on stock dual-bank OpenWrt, stale files in `/overlay/` (`rootfs_data`) override newly flashed `/rom/` files unless `/overlay/*` or `rootfs_data` is cleared.
* **SC/APC (Green, $8^\circ$) vs SC/UPC (Blue, $0^\circ$):** The Nokia G-010S-P has a **blue `SC/UPC` ($0^\circ$ flat)** optical receptacle. Never plug a **green `SC/APC` ($8^\circ$ angled)** ISP drop cable directly into it — use an **SC/APC-to-SC/UPC hybrid patch cord or hybrid coupler**.
* **APD Overload Limit:** Do not exceed **`-8.0 dBm`** RX optical power (`-14 dBm` to `-24 dBm` nominal operating range, `-28 dBm` sensitivity floor).
