---
name: nokia-g010sp-uboot-re
description: Reverse engineer Nokia G-010S-P (Lantiq Falcon PEB98035) U-Boot, BootROM TLV containers, and MIPS32r2 BE firmware blobs using @rea MCP on <build-host>. Use when inspecting mtd0_uboot.bin, mtd1_uboot_env.bin, uImage headers, or Falcon SoC registers.
---

# Nokia G-010S-P U-Boot & Binary Reverse Engineering (@rea on <build-host>)

Use this skill whenever analyzing `mtd0_uboot.bin`, `mtd1_uboot_env.bin`, or MIPS32r2 Big-Endian binaries from the Nokia G-010S-P via `@rea` (`<build-host>`).

## 1. Critical `@rea` MIPS ELF Admission Rule
`@rea`'s `open_binary` `raw-binary` mode does **not** include `mips` in its `architecture` enum, and Ghidra's MIPS lane rejects ELF32 headers that declare `EF_MIPS_ABI_O32` (`0x1000` in `e_flags`) without a `.MIPS.abiflags` section.

To open raw MIPS32r2 BE Falcon dumps in Ghidra via `@rea`:
1. Wrap the extracted payload in an ELF32 MSB (`ET_EXEC = 2`, `EM_MIPS = 8`) with **recordless legacy O32** `e_flags = 0x70000001` (`EF_MIPS_ARCH_32R2 | EF_MIPS_NOREORDER`, no `0x1000` ABI flag).
2. Map `PT_LOAD` and `.text` to the exact SRAM/RAM link base (for stock U-Boot: `0xBF201000`, entry `0xBF201000`).
3. Use [`tools/parse_falcon_uboot.py`](../../../tools/parse_falcon_uboot.py) to automate TLV parsing, ELF creation, `__u_boot_cmd` scanning, and `mtd1` CRC32/env inspection:
   ```powershell
   python tools/parse_falcon_uboot.py --uboot backup\mtd0_uboot.bin --env backup\mtd1_uboot_env.bin --out-dir build_environment\uboot_re
   ```

## 2. Staging & Opening in `@rea` (`<build-host>`)
1. Copy the generated ELF to the remote REA workspace:
   ```powershell
   scp -q build_environment\uboot_re\uboot_falcon_bf201000.elf <build-host>:~/rea-projects/nokia-g010s-p/
   ```
2. Call `rea:open_binary`:
   - `path`: `~/rea-projects/nokia-g010s-p/uboot_falcon_bf201000.elf`
   - `provider_id`: `"ghidra"`
3. Note `@rea` MCP parameter names:
   - `procedure_pseudo_code` / `procedure_assembly` require `"procedure"` (not `"address"`).
   - `xrefs` / `resolve_containing_procedure` / `read_bytes` require `"address"`.
   - Call `rea:close_binary` when finishing an investigation.

## 3. BootROM TLV & U-Boot Reference Map
- **TLV Layout (`mtd0_uboot.bin`, 262,144 B):**
  - `0x000000`: `ff dd 00 22` (`REGCFG`, len 8 LE) -> `*(0xB8000084) = 0xFF000204`
  - `0x000010`: `ff aa 00 55` (`DATA`, len `0x3170C` LE) -> `dest=0xBF201000`, `202,504` B payload (`0x1C..0x31723`)
  - `0x031724`: `ff 88 00 77` (`EXEC`, len 4 LE) -> `entry=0xBF201000`
- **Key Verified Ghidra Addresses (`uboot_falcon_bf201000.elf`):**
  - `0xbf201000` / `0xbf201490`: Reset entry & CP0/cache/stack init
  - `0xbf202014` / `0xbf201a64` / `0xbf201870` / `0xbf201600`: `initdram`, DDR2 controller (`0xBE804000`, `0xBF701000`), DQS slice calibration
  - `0xbf2045b8` / `0xbf20464c`: `board_init_f` and relocation + `board_init_r`
  - `0xbf2033e0` / `0xbf2034e4` / `0xbf2035b8`: `SYS1` (`0xBD700000`), `SYS_ETH` (`0xBDB00000`), `SYS_GPE` (`0xBEF00000`)
  - `0xbf20368c` / `0xbf2037e4` / `0xbf2183d0` / `0xbf20c808`: EBU-SF SPI NOR (`0xB8000084..98`), `spi_flash_probe`, `do_sf`
  - `0xbf2106d0` / `0xbf2103ec`: `env_relocate_spec` / `saveenv` (hardcoded `0x40000` / `0x80000`, 64 KB env in 256 KB sectors)
  - `0xbf205c04` / `0xbf205530` / `0xbf205318` / `0xbf204ab0`: `do_bootm`, `bootm_start`, `bootm_load_os` (LZMA/none only), `do_bootm_linux`
  - `0xbf22eabc..0xbf22f130`: `__u_boot_cmd` table (59 commands, 28-byte stride)

See [`UBOOT_ANALYSIS_AND_SINGLE_PARTITION_REPORT.md`](../../../docs/UBOOT_ANALYSIS_AND_SINGLE_PARTITION_REPORT.md) for complete findings.
