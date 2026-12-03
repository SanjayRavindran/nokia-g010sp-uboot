# Building U-Boot (`v2026.10`) for Nokia G-010S-P

> [!WARNING]
> **Always back up your module's 16 MiB SPI flash and verify any newly compiled `mtd0` binary in tightened QEMU ([`qemu/README.md`](qemu/README.md)) before flashing live hardware.** Never flash unverified `mtd0` builds to a stick you cannot recover via BootROM UART or external `3.3 V` SPI.

---

## 1. Prerequisites (Ubuntu / Debian)

Install standard U-Boot build dependencies plus a MIPS ELF/Linux GCC cross-compiler:

```bash
sudo apt-get update
sudo apt-get install -y \
    build-essential bison flex libssl-dev bc \
    device-tree-compiler u-boot-tools xz-utils python3 git \
    gcc-mips-linux-gnu
```

### Toolchain Compatibility Note
The Lantiq Falcon `PEB98035` is **MIPS32r2 Big-Endian (`-EB`)**. Both of the following work cleanly because the U-Boot config and [`arch/mips/mach-falcon/spl_loader/Makefile`](uboot/src/arch/mips/mach-falcon/spl_loader/Makefile) explicitly pass `-EB`:
- Standard Debian/Ubuntu `mips-linux-gnu-` (`gcc-mips-linux-gnu`)
- OpenWrt MIPS toolchains (`mips-openwrt-linux-` or `mipsel-openwrt-linux-` with `STAGING_DIR` exported in the environment)

---

## 2. One-Command Automated Build (`scripts/build_uboot.sh`)

[`scripts/build_uboot.sh`](scripts/build_uboot.sh) reproduces the exact 256 KiB cold-boot `mtd0` image, RAM-loadable `u-boot.bin`, and 14 KiB SRAM SPL from either a local checkout or a fresh upstream U-Boot clone + [`uboot/0001-falcon-nokia-g010sp-v2026.10.patch`](uboot/0001-falcon-nokia-g010sp-v2026.10.patch):

```bash
# Option A: Let the script clone U-Boot base commit 55084065, apply the port patch, and build
./scripts/build_uboot.sh --out-dir build

# Option B: Build from an already-checked-out u-boot-v2026.10-falcon branch directory
./scripts/build_uboot.sh --source-dir /path/to/u-boot-v2026.10-falcon --out-dir build

# Option C: Specify a custom toolchain prefix explicitly
./scripts/build_uboot.sh --cross-compile mips-linux-gnu- --out-dir build
```

*(Using an OpenWrt toolchain? Export `STAGING_DIR=/path/to/staging_dir` and pass `--cross-compile /path/to/toolchain/bin/mipsel-openwrt-linux-`.)*

### Output Artifacts (`build/`)
- `build/mtd0_v2026.10_coldboot.bin`: **262,144-byte (`0x40000`)** ready-to-flash BootROM TLV image (`REGCFG` + `DATA` SPL `0xBF201000` + `EXEC` + `0xFF` padding + LZMA `uImage` at offset `0x008000`).
- `build/falcon_spl.bin`: Raw `~14 KiB` cold-boot SRAM SPL linked at `0xBF201000`.
- `build/u-boot-full.lzma.uImage`: LZMA-compressed U-Boot legacy `uImage` (`load=0x81000000`, `ep=0x81000000`, name `"U-Boot_v2026.10"`).
- `build/u-boot-v2026.10-nokia-g010sp-ram.bin`: Raw uncompressed `u-boot.bin` for RAM chainloading (`loady 0x81000000` -> `go 0x81000000`).
- `build/SHA256SUMS.txt`: SHA-256 checksums for all build outputs.

---

## 3. Manual Build Step-by-Step

If you prefer building directly inside the `u-boot-v2026.10-falcon` branch (or applying [`0001-falcon-nokia-g010sp-v2026.10.patch`](uboot/0001-falcon-nokia-g010sp-v2026.10.patch) on top of upstream commit `5508406582f6f7120dce0c4b3059819a41788db2`):

```bash
git clone https://github.com/u-boot/u-boot.git u-boot-src
cd u-boot-src
git checkout -b u-boot-v2026.10-falcon 5508406582f6f7120dce0c4b3059819a41788db2
git am /path/to/nokia-g010sp-uboot/uboot/0001-falcon-nokia-g010sp-v2026.10.patch

export CROSS_COMPILE=mips-linux-gnu-
make nokia_g010sp_defconfig
make -j"$(nproc)"

# Compress U-Boot payload with LZMA and wrap as legacy uImage at 0x81000000
lzma -k -z -f -9 u-boot.bin
mkimage -A mips -O u-boot -T standalone -C lzma \
    -a 0x81000000 -e 0x81000000 -n "U-Boot_v2026.10" \
    -d u-boot.bin.lzma u-boot-full.lzma.uImage

# Build the cold-boot SRAM SPL (0xBF201000)
make -C arch/mips/mach-falcon/spl_loader clean all CROSS_COMPILE="$CROSS_COMPILE"

# Assemble 256 KiB BootROM TLV mtd0 image
python3 /path/to/nokia-g010sp-uboot/tools/build_falcon_mtd0.py \
    --spl arch/mips/mach-falcon/spl_loader/falcon_spl.bin \
    --uimage u-boot-full.lzma.uImage \
    --out ../build/mtd0_v2026.10_coldboot.bin
```

For a **read-only RAM-testable build** (disables `saveenv` to prevent accidental `mtd1` writes during experimentation), configure with `make nokia_g010sp_ram_defconfig` instead of `nokia_g010sp_defconfig`.

---

## 4. Pre-Flash Tightened QEMU Verification

Before writing any self-built `mtd0_v2026.10_coldboot.bin` to a physical SFP stick:
1. Build QEMU with [`qemu/falcon.c`](qemu/falcon.c) (see [`qemu/README.md`](qemu/README.md)).
2. Boot your `mtd0_v2026.10_coldboot.bin` concatenated with a 16 MiB SPI image (filled with a dummy/redacted `mtd1` env) under `qemu-system-mips -M lantiq-falcon`.
3. Verify **zero** `FALCON BUS FAULT` aborts across cold boot, `Loading Environment from SPIFlash... OK`, `sf probe 0`, `ping` (verifies `SYS_ETH` SGMII + GPE clocking), `saveenv`, and `reset`.

Recorded verification results across clean patch builds (`nokia_g010sp_defconfig` and `nokia_g010sp_ram_defconfig`), tightened QEMU, and live hardware are published in [`docs/TEST_RESULTS.md`](docs/TEST_RESULTS.md).
