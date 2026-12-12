---
name: nokia-g010sp-uboot-tftp-rescue
description: Configure, test and use the Nokia G-010S-P U-Boot v2026.10 (4-partition) 3-strike boot guard with automatic static-IP TFTP rescue, plus the OpenWrt gpon-bootguard job that clears the counter. Use when changing rescue IPs/file, arming or disarming the guard, recovering a stick that keeps failing to boot, or building/flashing this U-Boot variant.
---

# Boot guard + TFTP rescue (U-Boot `nokia_g010sp_4part_defconfig`)

## 1. Behaviour

| Item | Value |
|---|---|
| Counter | `bootcount` in the U-Boot env (`mtd1`), incremented at every U-Boot start **only while `upgrade_available=1`** (`CONFIG_BOOTCOUNT_ENV`) |
| Limit | `bootlimit=3` -> the 4th start with a non-cleared counter runs `altbootcmd` |
| `altbootcmd` | `run rescue` |
| `rescue` | static IP, `tftpboot ${loadaddr} ${rescue_file}` from `${serverip}`; on success `setenv bootcount 0 && saveenv && bootm`; on failure it stays at the U-Boot prompt (no flash is written) |
| Defaults (applied at run time only if the variable is missing) | `ipaddr=192.168.1.10`, `netmask=255.255.255.0`, `serverip=192.168.1.100`, `netretry=once`, `rescue_file=openwrt-lantiq-falcon-nokia_g-010s-p-initramfs-kernel.bin`, `bootlimit=3` |
| Reset helper | `bootreset` = `setenv bootcount 0 && saveenv` |
| Healthy boot | OpenWrt package `gpon-bootguard` (S99): after 45 s with `lct0` + `ubus` present it sets `bootcount=0`, `bootlimit` (if unset) and `upgrade_available=1` (arms the guard). It ignores PON/fibre state, so an OLT outage never triggers rescue |

Older firmware never sets `upgrade_available`, so it is never counted or rescued. The guard becomes active on the first healthy boot of firmware that contains `gpon-bootguard`.

## 2. Set your own network (private values, do not commit them)

From Linux on the stick (safe, only touches `u-boot-env`):
```sh
fw_setenv ipaddr <stick-ip>
fw_setenv serverip <tftp-server-ip>
fw_setenv rescue_file <initramfs-file-on-the-tftp-server>
fw_printenv ipaddr serverip rescue_file bootlimit bootcount upgrade_available
```
From the U-Boot prompt: `setenv ipaddr ...; setenv serverip ...; saveenv`.

## 3. TFTP server

Serve the OpenWrt `...-initramfs-kernel.bin` (uImage) from any TFTP server reachable at `serverip` (for example the upstream router's TFTP service or `dnsmasq --enable-tftp`). The stick uses a static IP; DHCP is not needed.

## 4. Operating

| Goal | Command |
|---|---|
| Show state | `fw_printenv bootcount bootlimit upgrade_available` (Linux) or `printenv bootcount bootlimit` (U-Boot) |
| Disarm the guard (maintenance) | `fw_setenv upgrade_available 0` |
| Re-arm | `fw_setenv upgrade_available 1; fw_setenv bootcount 0` |
| Force a rescue test | `fw_setenv upgrade_available 1; fw_setenv bootcount 4` then `reboot` (needs a TFTP server, or accept the stop at the U-Boot prompt) |
| After a rescue/repair | boot the initramfs, `sysupgrade` a good image (or fix flash), then `bootreset` at U-Boot or let `gpon-bootguard` clear the counter on the next healthy boot |
| Leave rescue without TFTP | at the U-Boot prompt: `bootreset` then `reset` (starts counting again) |

Caveat: three resets within the first ~45 s of Linux (for example power flapping) also count as failures.

## 5. Build and flash safety

- Source: `board/nokia/g010sp/g010sp.c` (`board_late_init`) + `configs/nokia_g010sp_4part_defconfig` (`CONFIG_BOOTCOUNT_LIMIT/ENV/BOOTLIMIT/ALTBOOTCMD`). Build with `scripts/build_uboot.sh --defconfig nokia_g010sp_4part_defconfig`.
- This changes `mtd0`. Follow [`nokia-g010sp-hardware-ops`](../nokia-g010sp-hardware-ops/SKILL.md): full verified backup first, tightened QEMU cold-boot test, RAM test via `loady`/`go`, flash `mtd0` only, and keep [`nokia-g010sp-bootrom-recovery`](../nokia-g010sp-bootrom-recovery/SKILL.md) ready. Do not flash this to a unit without UART access.
- The stock-layout defconfig (`nokia_g010sp_defconfig`) is unchanged and has no boot guard.
