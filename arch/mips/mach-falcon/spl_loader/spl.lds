/* SPDX-License-Identifier: GPL-2.0+ */
OUTPUT_FORMAT("elf32-tradbigmips", "elf32-tradbigmips", "elf32-tradlittlemips")
OUTPUT_ARCH(mips)
ENTRY(_start)

SECTIONS
{
	. = 0xbf201000;

	.text : {
		*(.text.entry)
		*(.text*)
	}

	. = ALIGN(4);
	.rodata : {
		*(.rodata*)
	}

	. = ALIGN(4);
	.data : {
		*(.data*)
	}

	. = ALIGN(4);
	__bss_start = .;
	.bss (NOLOAD) : {
		*(.bss*)
		*(COMMON)
		. = ALIGN(4);
	}
	__bss_end = .;

	/DISCARD/ : {
		*(.reginfo)
		*(.MIPS.abiflags)
		*(.pdr)
		*(.comment)
	}
}
