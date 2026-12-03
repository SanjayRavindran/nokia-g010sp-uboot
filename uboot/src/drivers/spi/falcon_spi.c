// SPDX-License-Identifier: GPL-2.0+
/*
 * Lantiq Falcon EBU Serial Flash (EBU-SF) SPI controller driver
 * Based on Linux drivers/spi/spi-falcon.c register definitions.
 */

#include <dm.h>
#include <dm/device_compat.h>
#include <errno.h>
#include <spi.h>
#include <spi-mem.h>
#include <asm/io.h>
#include <linux/bitops.h>

#define FALCON_SYS1_EBUCC		0xbef000c4
#define EBUCC_EBUDIV_SELF100		BIT(0)

#define EBU_BUSRCON0			0x10
#define EBU_BUSWCON0			0x18
#define EBU_SFCON			0x80
#define EBU_SFTIME			0x84
#define EBU_SFSTAT			0x88
#define EBU_SFCMD			0x8c
#define EBU_SFADDR			0x90
#define EBU_SFDATA			0x94
#define EBU_SFIO			0x98

#define BUSRCON0_AGEN_SERIAL_FLASH	0xf0000000
#define BUSRCON0_PORTW_8_BIT_MUX	0x00000000
#define BUSWCON0_AGEN_SERIAL_FLASH	0xf0000000

#define SFCON_DEV_SIZE_A23_0		0x03000000
#define SFCON_DEV_SIZE_MASK		0x0f000000

#define SFTIME_SCK_PER_OFFSET		0
#define SFTIME_SCK_PER_MASK		0x0000000f
#define SFTIME_SCKR_POS_OFFSET		8
#define SFTIME_SCKR_POS_MASK		0x00000f00
#define SFTIME_SCKF_POS_MASK		0x0000f000

#define SFSTAT_CMD_PEND			0x00400000
#define SFSTAT_CMD_ERR			0x20000000

#define SFCMD_OPC_MASK			0x000000ff
#define SFCMD_DIR_WRITE			0x00000100
#define SFCMD_DLEN_OFFSET		9
#define SFCMD_KEEP_CS			0x00008000
#define SFCMD_DUMLEN_OFFSET		16
#define SFCMD_DUMLEN_MASK		0x000f0000
#define SFCMD_ALEN_OFFSET		20
#define SFCMD_ALEN_MASK			0x00700000
#define SFCMD_CS_OFFSET			24
#define SFCMD_CS_MASK			0x07000000

#define SFIO_UNUSED_WD_DEFAULT		0x0000000c

#define CLOCK_100M			100000000U
#define CLOCK_50M			50000000U

struct falcon_spi_priv {
	void __iomem *regs;
};

static int falcon_spi_wait_ready(struct falcon_spi_priv *priv)
{
	u32 stat;
	int timeout = 100000;

	do {
		stat = readl(priv->regs + EBU_SFSTAT);
		if (stat & SFSTAT_CMD_ERR) {
			writel(SFSTAT_CMD_ERR, priv->regs + EBU_SFSTAT);
			return -EIO;
		}
		if (!(stat & SFSTAT_CMD_PEND))
			return 0;
	} while (--timeout > 0);

	return -ETIMEDOUT;
}

static void falcon_spi_hw_init(struct falcon_spi_priv *priv, uint speed)
{
	unsigned int div = 2;

	if (!speed)
		speed = 25000000U;

	if (speed >= CLOCK_100M) {
		setbits_32((void __iomem *)FALCON_SYS1_EBUCC,
			   EBUCC_EBUDIV_SELF100);
		div = 1;
	} else {
		clrbits_32((void __iomem *)FALCON_SYS1_EBUCC,
			   EBUCC_EBUDIV_SELF100);
		for (div = 1; div < 7; div++) {
			if (CLOCK_50M / div <= speed)
				break;
		}
	}

	clrsetbits_32(priv->regs + EBU_SFTIME,
		      SFTIME_SCKF_POS_MASK | SFTIME_SCKR_POS_MASK |
		      SFTIME_SCK_PER_MASK,
		      (div << SFTIME_SCKR_POS_OFFSET) |
		      (div << (SFTIME_SCK_PER_OFFSET + 1)));

	writel(SFIO_UNUSED_WD_DEFAULT, priv->regs + EBU_SFIO);
	writel(BUSRCON0_AGEN_SERIAL_FLASH | BUSRCON0_PORTW_8_BIT_MUX,
	       priv->regs + EBU_BUSRCON0);
	writel(BUSWCON0_AGEN_SERIAL_FLASH, priv->regs + EBU_BUSWCON0);
	clrsetbits_32(priv->regs + EBU_SFCON, SFCON_DEV_SIZE_MASK,
		      SFCON_DEV_SIZE_A23_0);
}

static bool falcon_spi_supports_op(struct spi_slave *slave,
				   const struct spi_mem_op *op)
{
	if (op->cmd.buswidth > 1)
		return false;
	if (op->addr.nbytes && op->addr.buswidth > 1)
		return false;
	if (op->dummy.nbytes && op->dummy.buswidth > 1)
		return false;
	if (op->data.nbytes && op->data.buswidth > 1)
		return false;
	if (op->addr.nbytes > 3 || op->dummy.nbytes > 15)
		return false;

	return spi_mem_default_supports_op(slave, op);
}

static int falcon_spi_exec_op(struct spi_slave *slave,
			      const struct spi_mem_op *op)
{
	struct udevice *bus = dev_get_parent(slave->dev);
	struct falcon_spi_priv *priv = dev_get_priv(bus);
	struct dm_spi_slave_plat *plat = dev_get_parent_plat(slave->dev);
	u32 cs = plat->cs[0];
	u32 sfcmd;
	unsigned int rem = op->data.nbytes;
	int ret;

	sfcmd = ((cs << SFCMD_CS_OFFSET) & SFCMD_CS_MASK) |
		(op->cmd.opcode & SFCMD_OPC_MASK);

	if (op->addr.nbytes) {
		writel((u32)op->addr.val, priv->regs + EBU_SFADDR);
		sfcmd |= ((u32)op->addr.nbytes << SFCMD_ALEN_OFFSET) &
			 SFCMD_ALEN_MASK;
	}

	if (op->dummy.nbytes) {
		sfcmd |= ((u32)op->dummy.nbytes << SFCMD_DUMLEN_OFFSET) &
			 SFCMD_DUMLEN_MASK;
	}

	if (rem == 0) {
		writel(sfcmd, priv->regs + EBU_SFCMD);
		return falcon_spi_wait_ready(priv);
	}

	if (op->data.dir == SPI_MEM_DATA_IN) {
		u8 *rx = op->data.buf.in;

		while (rem > 0) {
			u32 len = rem > 4 ? 4 : rem;
			u32 cmd = sfcmd | (len << SFCMD_DLEN_OFFSET);
			u32 val, i;

			if (rem > len)
				cmd |= SFCMD_KEEP_CS;

			writel(cmd, priv->regs + EBU_SFCMD);
			sfcmd &= ~(SFCMD_ALEN_MASK | SFCMD_DUMLEN_MASK);

			ret = falcon_spi_wait_ready(priv);
			if (ret)
				return ret;

			val = readl(priv->regs + EBU_SFDATA);
			for (i = 0; i < len; i++) {
				*rx++ = (u8)(val & 0xff);
				val >>= 8;
			}
			rem -= len;
		}
		return 0;
	}

	if (op->data.dir == SPI_MEM_DATA_OUT) {
		const u8 *tx = op->data.buf.out;

		sfcmd |= SFCMD_DIR_WRITE;
		while (rem > 0) {
			u32 len = rem > 4 ? 4 : rem;
			u32 val = 0, i;
			u32 cmd = sfcmd | (len << SFCMD_DLEN_OFFSET);

			for (i = 0; i < len; i++)
				val |= ((u32)(*tx++)) << (8 * i);

			if (rem > len)
				cmd |= SFCMD_KEEP_CS;

			writel(val, priv->regs + EBU_SFDATA);
			writel(cmd, priv->regs + EBU_SFCMD);
			sfcmd &= ~(SFCMD_ALEN_MASK | SFCMD_DUMLEN_MASK);

			ret = falcon_spi_wait_ready(priv);
			if (ret)
				return ret;

			rem -= len;
		}
		return 0;
	}

	return -EOPNOTSUPP;
}

static int falcon_spi_set_speed(struct udevice *bus, uint speed)
{
	struct falcon_spi_priv *priv = dev_get_priv(bus);

	falcon_spi_hw_init(priv, speed);
	return 0;
}

static int falcon_spi_set_mode(struct udevice *bus, uint mode)
{
	return 0;
}

static int falcon_spi_probe(struct udevice *bus)
{
	struct falcon_spi_priv *priv = dev_get_priv(bus);
	fdt_addr_t addr = dev_read_addr(bus);

	if (addr == FDT_ADDR_T_NONE)
		return -EINVAL;

	priv->regs = map_physmem(addr, 0x100, MAP_NOCACHE);
	falcon_spi_hw_init(priv, 25000000U);
	return 0;
}

static const struct spi_controller_mem_ops falcon_spi_mem_ops = {
	.supports_op = falcon_spi_supports_op,
	.exec_op = falcon_spi_exec_op,
};

static const struct dm_spi_ops falcon_spi_ops = {
	.mem_ops = &falcon_spi_mem_ops,
	.set_speed = falcon_spi_set_speed,
	.set_mode = falcon_spi_set_mode,
};

static const struct udevice_id falcon_spi_ids[] = {
	{ .compatible = "lantiq,sflash-falcon" },
	{ }
};

U_BOOT_DRIVER(falcon_spi) = {
	.name = "falcon_spi",
	.id = UCLASS_SPI,
	.of_match = falcon_spi_ids,
	.ops = &falcon_spi_ops,
	.priv_auto = sizeof(struct falcon_spi_priv),
	.probe = falcon_spi_probe,
};
