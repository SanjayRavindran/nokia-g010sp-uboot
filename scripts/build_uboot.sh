#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-or-later
# Reproducible build script for Nokia G-010S-P Mainline U-Boot v2026.10 + Cold-Boot SPL.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

UBOOT_UPSTREAM_URL="https://github.com/u-boot/u-boot.git"
UBOOT_BASE_COMMIT="5508406582f6f7120dce0c4b3059819a41788db2"
PATCH_FILE="${REPO_ROOT}/uboot/0001-falcon-nokia-g010sp-v2026.10.patch"

SOURCE_DIR=""
OUT_DIR="${REPO_ROOT}/build"
CROSS_PREFIX="${CROSS_COMPILE:-}"
DEFCONFIG="nokia_g010sp_defconfig"
CLEAN_BUILD=0

usage() {
    cat <<EOF
Usage: $0 [options]

Options:
  --source-dir <dir>      Use an existing U-Boot source directory (skips git clone/patch).
  --cross-compile <pref>  Toolchain prefix (default: \$CROSS_COMPILE or auto-detected mips-linux-gnu-).
  --out-dir <dir>         Output directory for built artifacts (default: ./build).
  --defconfig <name>      U-Boot defconfig (default: nokia_g010sp_defconfig; alternative: nokia_g010sp_ram_defconfig).
  --clean                 Run distclean / clean before building.
  -h, --help              Show this help message.
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --source-dir) SOURCE_DIR="$2"; shift 2 ;;
        --cross-compile) CROSS_PREFIX="$2"; shift 2 ;;
        --out-dir) OUT_DIR="$2"; shift 2 ;;
        --defconfig) DEFCONFIG="$2"; shift 2 ;;
        --clean) CLEAN_BUILD=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
done

if [[ -z "${CROSS_PREFIX}" ]]; then
    for cand in mips-linux-gnu- mips-openwrt-linux- mipsel-openwrt-linux-; do
        if command -v "${cand}gcc" >/dev/null 2>&1; then
            CROSS_PREFIX="${cand}"
            break
        fi
    done
fi

if [[ -z "${CROSS_PREFIX}" ]] || ! command -v "${CROSS_PREFIX}gcc" >/dev/null 2>&1; then
    echo "[ERROR] MIPS cross-compiler not found. Install gcc-mips-linux-gnu or pass --cross-compile <prefix>." >&2
    exit 1
fi

for cmd in make lzma mkimage python3; do
    if ! command -v "${cmd}" >/dev/null 2>&1; then
        echo "[ERROR] Required build tool '${cmd}' is missing." >&2
        exit 1
    fi
done

if [[ -z "${SOURCE_DIR}" ]]; then
    SOURCE_DIR="${REPO_ROOT}/u-boot-src"
    if [[ ! -d "${SOURCE_DIR}/.git" ]]; then
        echo "[*] Cloning upstream U-Boot at base commit ${UBOOT_BASE_COMMIT}..."
        git clone --filter=blob:none "${UBOOT_UPSTREAM_URL}" "${SOURCE_DIR}"
        git -C "${SOURCE_DIR}" checkout -b u-boot-v2026.10-falcon "${UBOOT_BASE_COMMIT}"
        echo "[*] Applying ${PATCH_FILE}..."
        git -C "${SOURCE_DIR}" am "${PATCH_FILE}"
    fi
fi

SOURCE_DIR="$(cd "${SOURCE_DIR}" && pwd)"
mkdir -p "${OUT_DIR}"
OUT_DIR="$(cd "${OUT_DIR}" && pwd)"

echo "[*] Building Nokia G-010S-P U-Boot"
echo "    SOURCE_DIR    : ${SOURCE_DIR}"
echo "    OUT_DIR       : ${OUT_DIR}"
echo "    CROSS_COMPILE : ${CROSS_PREFIX}"
echo "    DEFCONFIG     : ${DEFCONFIG}"

pushd "${SOURCE_DIR}" >/dev/null

if [[ "${CLEAN_BUILD}" -eq 1 ]]; then
    make distclean
    make -C arch/mips/mach-falcon/spl_loader clean
fi

export CROSS_COMPILE="${CROSS_PREFIX}"
make "${DEFCONFIG}"
make -j"$(nproc)"

echo "[*] Compressing u-boot.bin with LZMA and packaging legacy uImage..."
lzma -k -z -f -9 u-boot.bin
mkimage -A mips -O u-boot -T standalone -C lzma \
    -a 0x81000000 -e 0x81000000 -n "U-Boot_v2026.10" \
    -d u-boot.bin.lzma u-boot-full.lzma.uImage

echo "[*] Building cold-boot SRAM SPL (0xBF201000)..."
make -C arch/mips/mach-falcon/spl_loader clean all CROSS_COMPILE="${CROSS_PREFIX}"

echo "[*] Packaging 256 KiB BootROM TLV mtd0 image..."
python3 "${REPO_ROOT}/tools/build_falcon_mtd0.py" \
    --spl arch/mips/mach-falcon/spl_loader/falcon_spl.bin \
    --uimage u-boot-full.lzma.uImage \
    --out "${OUT_DIR}/mtd0_v2026.10_coldboot.bin"

cp -f arch/mips/mach-falcon/spl_loader/falcon_spl.bin "${OUT_DIR}/falcon_spl.bin"
cp -f u-boot-full.lzma.uImage "${OUT_DIR}/u-boot-full.lzma.uImage"
cp -f u-boot.bin "${OUT_DIR}/u-boot-v2026.10-nokia-g010sp-ram.bin"

popd >/dev/null

pushd "${OUT_DIR}" >/dev/null
sha256sum mtd0_v2026.10_coldboot.bin u-boot-v2026.10-nokia-g010sp-ram.bin falcon_spl.bin u-boot-full.lzma.uImage > SHA256SUMS.txt
echo "[+] Build complete. Outputs in ${OUT_DIR}:"
cat SHA256SUMS.txt
popd >/dev/null
