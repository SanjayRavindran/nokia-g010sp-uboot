# Tightened Cold-Boot QEMU Falcon Machine Model (`qemu/falcon.c`)

[`falcon.c`](falcon.c) is a custom QEMU machine model (`-M lantiq-falcon`, MIPS32r2 BE) for the **Lantiq Falcon PEB98035** SoC, specifically tightened to emulate **cold Power-On Reset (POR) clock, PLL, and power-domain gating** before flashing `mtd0` builds to real SFP hardware.

## Why Tightened QEMU Verification Caught Real Hardware Hangs

Permissive emulators leave peripherals writable even when clocks or PLLs are still turned off at cold reset. On real `PEB98035` silicon, reading or writing an unclocked peripheral causes a synchronous bus/data hang.

`falcon.c` initializes registers to verified cold-POR reset state (`SYS1_ACTS=0x80001010`, `SYS1_INFRAC=0x00006600` with GPE PLL bit 25 OFF, `SYS_GPE_ACTS=0`, `SYS_ETH_ACTS=0`) and triggers an immediate `cpu_abort()` (`FALCON BUS FAULT`) if firmware touches any peripheral before enabling its clocks:

| Peripheral / Domain | Required Clock / PLL Gate Enforced | Bug Caught During Development |
|---|---|---|
| `DCDC_CORE` (`0x100`) / `DCDC_DDR` (`0x200`) | Active bits in `SYS1` before regulator programming | — |
| `SYS_GPE` | `SYS1+0xbc` bit 25 (`GPE PLL`) enabled first | Unclocked `SYS1` vs `SYS_GPE` base confusion (`0xbd7000c4` vs `0xbef000c4` in `falcon_spi.c`) |
| `EIM` / `GPE` MDIO/MAC | GPE PLL active + `SYS_GPE_ACTS & 0x3101` | Early `falcon_eth_write_hwaddr()` before `falcon_eth_start()` |
| `SGMII_MAC` & `SERDES` | `SYS_ETH_ACTS & 0x80` (`SGMII_MAC`) and `0x400` (`SERDES`) | Missing `0x80` bit in `sys_eth_activate(0x400)` -> fixed to `0x480` |
| `PADCTRL0/2` & `GPIO0/2` | `SYS_ETH_ACTS & 0x330000` | Unclocked pad/GPIO register access |
| `0x1Dxxxxxx` unmapped regions | Only implemented GPE sub-blocks are mapped | Wild register offset writes |

## Building & Running Against Upstream QEMU

1. Obtain QEMU 9.x/10.x source, copy [`falcon.c`](falcon.c) to `hw/mips/falcon.c`, and register `hw/mips/falcon.c` in `hw/mips/meson.build` under `CONFIG_FALCON` (or `ss.add(when: 'CONFIG_MIPS', if_true: files('falcon.c'))` in `hw/mips/meson.build`).
2. Configure and build `mips-softmmu`:
   ```bash
   ./configure --target-list=mips-softmmu
   ninja -C build qemu-system-mips
   ```
3. Build a 16 MiB SPI flash test image (`mtd0` at `0x000000..0x03FFFF`, optional redacted `mtd1` env at `0x040000..0x0BFFFF`, `0xFF`-padded to `16,777,216` bytes) and boot it cold:
   ```bash
   qemu-system-mips -M lantiq-falcon -nographic -serial mon:stdio \
       -drive if=mtd,format=raw,file=/tmp/falcon_test_16mb.bin
   ```
4. Verify zero `FALCON BUS FAULT` aborts across:
   - Cold POR BootROM TLV load -> `Falcon SPL v2026.10 (cold-boot)` -> `DDR2: 64 MiB OK`
   - `Loading Environment from SPIFlash... OK`
   - `sf probe 0` -> `SF: Detected s25fl128s ...`
   - `ping <gateway>` (triggers SGMII + GPE clock/MAC path)
   - `saveenv` -> `reset` (verifies persistent env across cold reboot)
