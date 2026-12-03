// SPDX-License-Identifier: GPL-2.0+

#include <dm.h>
#include <errno.h>
#include <serial.h>
#include <asm/io.h>
#include <linux/bitops.h>

#define ASC_CLC			0x00
#define ASC_PISEL		0x04
#define ASC_CON			0x10
#define ASC_WHBSTATE		0x18
#define ASC_TBUF_BYTE		0x23
#define ASC_RBUF_BYTE		0x27
#define ASC_RXFCON		0x40
#define ASC_TXFCON		0x44
#define ASC_FSTAT		0x48
#define ASC_BG			0x50
#define ASC_FDV			0x58
#define ASC_ABCON		0x80

#define ASC_CON_FDE		BIT(9)
#define ASC_CON_R		BIT(15)
#define ASC_FSTAT_RXFF_MASK	0x0000003f
#define ASC_FSTAT_TXFREE_MASK	0x3f000000
#define ASC_FSTAT_TXFF_MASK	0x00003f00
#define ASC_CLK_HZ		100000000U

struct lantiq_asc_priv {
	void __iomem *regs;
};

static void lantiq_asc_calc_baud(u32 clk, u32 baud, u32 *out_fdv, u32 *out_bg)
{
	u32 fp = clk >> 4;
	u32 target = baud << 9;
	u32 num, best_err;
	u32 best_fdv = 512, best_q = 1;
	u32 fdv;

	if (fp >= 0x800000U)
		fp = clk >> 13;

	num = fp << 9;
	best_err = baud << 9;

	for (fdv = 512; fdv > 0; fdv--) {
		u32 q = num / target;
		u32 calc, err;

		if (q != 0) {
			calc = num / q;
			err = (calc > target) ? (calc - target) : (target - calc);
			if (err == 0) {
				best_fdv = fdv;
				best_q = q;
				break;
			}
			if (err < best_err) {
				best_err = err;
				best_fdv = fdv;
				best_q = q;
			}
		}
		num -= fp;
	}

	*out_fdv = (best_fdv == 512) ? 0 : best_fdv;
	*out_bg = (best_q > 0) ? (best_q - 1) : 0;
}

static void lantiq_asc_hw_init(void __iomem *regs, u32 baudrate)
{
	u32 fdv = 0, bg = 0;

	/* Preserve UART config when BootROM/SPL/Stage-1 already initialized ASC0 */
	if (readl(regs + ASC_CON) & ASC_CON_R)
		return;

	clrbits_32(regs + ASC_CLC, BIT(1));
	clrsetbits_32(regs + ASC_CLC, 0xffffff00U, 0x100U);
	writel(0, regs + ASC_CON);
	writel(0, regs + ASC_PISEL);

	clrsetbits_32(regs + ASC_TXFCON, 0x3f00U, 0x101U);
	setbits_32(regs + ASC_RXFCON, BIT(0));

	lantiq_asc_calc_baud(ASC_CLK_HZ, baudrate ? baudrate : 115200U, &fdv, &bg);
	clrbits_32(regs + ASC_CON, ASC_CON_R);
	setbits_32(regs + ASC_CON, ASC_CON_FDE);
	writel(fdv, regs + ASC_FDV);
	writel(bg, regs + ASC_BG);
	setbits_32(regs + ASC_CON, ASC_CON_R);

	writel(0x10300U, regs + ASC_ABCON);
	setbits_32(regs + ASC_WHBSTATE, 0x001a0002U);
}

static int lantiq_asc_setbrg(struct udevice *dev, int baudrate)
{
	struct lantiq_asc_priv *priv = dev_get_priv(dev);

	lantiq_asc_hw_init(priv->regs, (u32)baudrate);
	return 0;
}

static int lantiq_asc_putc(struct udevice *dev, const char c)
{
	struct lantiq_asc_priv *priv = dev_get_priv(dev);

	if ((readl(priv->regs + ASC_FSTAT) & ASC_FSTAT_TXFREE_MASK) == 0)
		return -EAGAIN;

	writeb((u8)c, priv->regs + ASC_TBUF_BYTE);
	return 0;
}

static int lantiq_asc_getc(struct udevice *dev)
{
	struct lantiq_asc_priv *priv = dev_get_priv(dev);

	if ((readl(priv->regs + ASC_FSTAT) & ASC_FSTAT_RXFF_MASK) == 0)
		return -EAGAIN;

	return readb(priv->regs + ASC_RBUF_BYTE);
}

static int lantiq_asc_pending(struct udevice *dev, bool input)
{
	struct lantiq_asc_priv *priv = dev_get_priv(dev);
	u32 fstat = readl(priv->regs + ASC_FSTAT);

	if (input)
		return (fstat & ASC_FSTAT_RXFF_MASK) ? 1 : 0;
	else
		return (fstat & ASC_FSTAT_TXFF_MASK) ? 1 : 0;
}

static int lantiq_asc_probe(struct udevice *dev)
{
	struct lantiq_asc_priv *priv = dev_get_priv(dev);
	fdt_addr_t addr = dev_read_addr(dev);

	if (addr == FDT_ADDR_T_NONE)
		return -EINVAL;

	priv->regs = map_physmem(addr, 0x100, MAP_NOCACHE);
	lantiq_asc_hw_init(priv->regs, 115200U);
	return 0;
}

static const struct dm_serial_ops lantiq_asc_ops = {
	.putc = lantiq_asc_putc,
	.pending = lantiq_asc_pending,
	.getc = lantiq_asc_getc,
	.setbrg = lantiq_asc_setbrg,
};

static const struct udevice_id lantiq_asc_ids[] = {
	{ .compatible = "lantiq,asc" },
	{ }
};

U_BOOT_DRIVER(serial_lantiq_asc) = {
	.name		= "serial_lantiq_asc",
	.id		= UCLASS_SERIAL,
	.of_match	= lantiq_asc_ids,
	.priv_auto	= sizeof(struct lantiq_asc_priv),
	.probe		= lantiq_asc_probe,
	.ops		= &lantiq_asc_ops,
};

#ifdef CONFIG_DEBUG_UART_LANTIQ_ASC
#include <debug_uart.h>

static inline void _debug_uart_init(void)
{
	lantiq_asc_hw_init((void __iomem *)CONFIG_VAL(DEBUG_UART_BASE),
			   CONFIG_BAUDRATE);
}

static inline void _debug_uart_putc(int c)
{
	void __iomem *regs = (void __iomem *)CONFIG_VAL(DEBUG_UART_BASE);

	while ((readl(regs + ASC_FSTAT) & ASC_FSTAT_TXFREE_MASK) == 0)
		;
	writeb((u8)c, regs + ASC_TBUF_BYTE);
}

DEBUG_UART_FUNCS
#endif
