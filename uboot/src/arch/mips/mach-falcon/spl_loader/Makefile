# SPDX-License-Identifier: GPL-2.0-or-later

CROSS_COMPILE ?= mips-linux-gnu-
CROSS         := $(CROSS_COMPILE)

CC      := $(CROSS)gcc
LD      := $(CROSS)ld
OBJCOPY := $(CROSS)objcopy
SIZE    := $(CROSS)size

TOP     := ../../../..
CFLAGS  := -EB -march=mips32r2 -mabi=32 -fno-pic -mno-abicalls -G 0 \
           -Os -ffreestanding -fno-stack-protector -nostdlib \
           -Wall -Werror -D__UBOOT__ -DCONFIG_LZMA \
           -I$(TOP)/lib/lzma -I$(TOP)/include -I$(TOP)/arch/mips/include \
           -include $(TOP)/include/linux/kconfig.h -include $(TOP)/include/linux/types.h

AFLAGS  := -EB -march=mips32r2 -mabi=32 -fno-pic -mno-abicalls -G 0

all: falcon_spl.bin

start.o: start.S
	$(CC) $(AFLAGS) -c -o $@ $<

spl_main.o: spl_main.c
	$(CC) $(CFLAGS) -c -o $@ $<

LzmaDec.o: $(TOP)/lib/lzma/LzmaDec.c
	$(CC) $(CFLAGS) -c -o $@ $<

falcon_spl.elf: start.o spl_main.o LzmaDec.o spl.lds
	$(LD) -m elf32btsmip -T spl.lds -o $@ start.o spl_main.o LzmaDec.o
	$(SIZE) $@

falcon_spl.bin: falcon_spl.elf
	$(OBJCOPY) -O binary $< $@
	@ls -la $@

clean:
	rm -f *.o falcon_spl.elf falcon_spl.bin
