// SPDX-License-Identifier: GPL-2.0+
/*
 * Lantiq Falcon GPE/FSQM/IQM/EGP/EIM/SGMII Ethernet driver
 * Based on reverse engineering of stock Falcon PEB98035 U-Boot (mtd0).
 */

#include <dm.h>
#include <env.h>
#include <errno.h>
#include <net.h>
#include <asm/io.h>
#include <linux/delay.h>

#define FALCON_STATUS_CHIPID	0xbe80200c
#define FALCON_STATUS_CONFIG	0xbe802040

#define SYS_GPE_BASE		0xbd700000
#define SYS_GPE_CLKEN		(SYS_GPE_BASE + 0x04)
#define SYS_GPE_ACTS		(SYS_GPE_BASE + 0x20)
#define SYS_GPE_ACT		(SYS_GPE_BASE + 0x24)
#define SYS_GPE_REBOOT		(SYS_GPE_BASE + 0x2c)

#define SYS_ETH_BASE		0xbdb00000
#define SYS_ETH_CLKS		(SYS_ETH_BASE + 0x00)
#define SYS_ETH_CLKEN		(SYS_ETH_BASE + 0x04)
#define SYS_ETH_CLKCLR		(SYS_ETH_BASE + 0x08)
#define SYS_ETH_ACTS		(SYS_ETH_BASE + 0x20)
#define SYS_ETH_ACT		(SYS_ETH_BASE + 0x24)
#define SYS_ETH_REBOOT		(SYS_ETH_BASE + 0x2c)
#define SYS_ETH_EXTPHY		(SYS_ETH_BASE + 0xb8)
#define SYS_ETH_GMUXC		(SYS_ETH_BASE + 0xbc)
#define SYS_ETH_DATAPATH	(SYS_ETH_BASE + 0xc4)

#define SYS1_GPE_PLL		0xbef000bc
#define SSB_CTRL		0xbf080008
#define SSB_PKT_BASE		0xbf200000

#define GPE_ARB_BASE		0xbd400100
#define IQM_BASE		0xbd410000
#define EGP_BASE		0xbd440000
#define EIM_BASE		0xbd460000
#define FSQM_BASE		0xbd500000
#define FSQM_FREE_HEAD		0xbd560004
#define FSQM_FREE_BASE		0xbd560000
#define FSQM_RC_BASE		0xbd580000
#define FSQM_LLT_BASE		0xbd5c0000

#define SGMII_MAC_BASE		0xbd800000
#define SERDES_BASE		0xbd808800

struct falcon_eth_priv {
	bool gpe_init;
	bool serdes_init;
	bool sgmii_init;
	bool link_up;
	int last_speed;
	bool last_full;
	u8 rx_buf[2048] __aligned(4);
	u8 tx_buf[2048] __aligned(4);
};

static inline void reg_w32(u32 addr, u32 val)
{
	writel(val, (void __iomem *)(ulong)addr);
}

static inline u32 reg_r32(u32 addr)
{
	return readl((void __iomem *)(ulong)addr);
}

static inline void reg_rmw(u32 addr, u32 clr, u32 set)
{
	u32 v = reg_r32(addr);
	v = (v & ~clr) | set;
	reg_w32(addr, v);
}

static void sys_eth_activate(u32 mask)
{
	reg_w32(SYS_ETH_CLKEN, mask);
	reg_w32(SYS_ETH_ACT, mask);
	while ((reg_r32(SYS_ETH_ACTS) & mask) != mask)
		;
}

static void sys_eth_reboot(u32 mask)
{
	u32 active = mask & reg_r32(SYS_ETH_ACTS);

	if (mask & ~active)
		sys_eth_activate(mask);
	reg_w32(SYS_ETH_REBOOT, active);
	while ((reg_r32(SYS_ETH_ACTS) & mask) != mask)
		;
}

static void sys_eth_clk_enable(u32 mask)
{
	reg_w32(SYS_ETH_CLKEN, mask);
	while ((reg_r32(SYS_ETH_CLKS) & mask) != mask)
		;
}

static void sys_eth_clk_disable(u32 mask)
{
	reg_w32(SYS_ETH_CLKCLR, mask);
	while ((reg_r32(SYS_ETH_CLKS) & mask) != 0)
		;
}

static void sys_gpe_hw_activate(u32 mask)
{
	u32 u;

	if ((reg_r32(SYS1_GPE_PLL) & 0x2000000) == 0) {
		u32 v = (reg_r32(FALCON_STATUS_CONFIG) & 0xfff) >> 10;
		if (v == 0)
			v = 1;
		reg_w32(SYS1_GPE_PLL,
			(v << 26) | (reg_r32(SYS1_GPE_PLL) & 0xf1ffffff) | 0x2000000);
	}

	u = mask & reg_r32(SYS_GPE_ACTS);
	if (mask & ~u) {
		reg_w32(SYS_GPE_CLKEN, mask);
		reg_w32(SYS_GPE_ACT, mask);
		while ((reg_r32(SYS_GPE_ACTS) & mask) != mask)
			;
	}
	reg_w32(SYS_GPE_REBOOT, u);
	while ((reg_r32(SYS_GPE_ACTS) & mask) != mask)
		;
}

static u32 fsqm_alloc_lsa(void)
{
	u32 lsa = reg_r32(FSQM_FREE_HEAD) & 0x7fff;

	if (lsa != 0x7fff)
		reg_w32(FSQM_RC_BASE + lsa * 4, 1);

	return lsa;
}

static void fsqm_free_chain(u32 head, u32 tail, u32 segs)
{
	if (head != 0x7fff && tail != 0x7fff && segs != 0)
		reg_w32(FSQM_FREE_BASE + segs * 4, ((tail & 0x7fff) << 16) | (head & 0x7fff));
}

static void falcon_gpe_init_once(void)
{
	u32 u1, u2, head, tail, lsa;
	u32 chip_ver = reg_r32(FALCON_STATUS_CHIPID) >> 28;
	int q;

	sys_eth_reboot(1);
	sys_gpe_hw_activate(0x3101);

	/* GPE ARB */
	reg_w32(GPE_ARB_BASE + 0x00, 0xd);
	reg_w32(GPE_ARB_BASE + 0x04, 0x03020100);
	reg_w32(GPE_ARB_BASE + 0x08, 0x07060504);
	reg_w32(GPE_ARB_BASE + 0x0c, 0x0b0a0908);
	reg_w32(GPE_ARB_BASE + 0x10, 0x0000000c);

	/* FSQM */
	u1 = 0x4c00 - ((reg_r32(SSB_CTRL) >> 6) & 0x1e00);
	u2 = (u1 < 0x4801) ? u1 : 0x4800;
	head = u2 - 0xc00;
	tail = u2 - 1;

	reg_w32(FSQM_BASE + 0x00, 0);
	if (chip_ver == 1) {
		reg_w32(FSQM_BASE + 0x04, 0x1011110);
		reg_w32(FSQM_BASE + 0x28, 0);
		reg_w32(0xbd540000, 0);
	}
	reg_w32(FSQM_BASE + 0x10, 0);
	reg_w32(FSQM_BASE + 0x14, 0);
	reg_w32(FSQM_BASE + 0x18, 0);
	reg_w32(FSQM_BASE + 0x30, 0);
	reg_w32(FSQM_BASE + 0x70, 0);
	reg_w32(FSQM_BASE + 0xb0, 0);
	reg_w32(FSQM_BASE + 0xf0, 0);
	reg_w32(FSQM_BASE + 0x130, 0);
	reg_w32(FSQM_FREE_BASE, 0);

	for (lsa = head; lsa < tail; lsa++) {
		reg_w32(FSQM_LLT_BASE + lsa * 4, lsa + 1);
		reg_w32(FSQM_RC_BASE + lsa * 4, 1);
	}
	reg_w32(FSQM_LLT_BASE + tail * 4, 0x7fff);
	reg_w32(FSQM_RC_BASE + tail * 4, 1);

	reg_w32(FSQM_BASE + 0x24, (tail << 16) | head);
	reg_w32(FSQM_BASE + 0x2c, 0xbfe);
	if (chip_ver == 2)
		reg_w32(FSQM_BASE + 0x180, (tail << 16) | head);
	if (chip_ver == 1) {
		reg_w32(FSQM_BASE + 0x20, 0x7fff7fff);
		reg_w32(FSQM_BASE + 0x28, 0);
	}
	reg_rmw(FSQM_BASE + 0x00, 0, 1);

	/* IQM */
	reg_w32(IQM_BASE + 0x00, 0);
	reg_w32(IQM_BASE + 0x10, 0);
	reg_w32(IQM_BASE + 0x14, 0);
	reg_w32(IQM_BASE + 0x18, 0x8000);
	for (q = 0; q < 9; q++) {
		u32 qbase = IQM_BASE + 0x20 + q * 0x20;
		bool disable = (q == 4 || q == 5 || q == 8);

		reg_w32(qbase + 0x00, 0x2000000);
		reg_w32(qbase + 0x04, (disable ? 0 : 0x80000000) | 0x2000000);
		reg_w32(qbase + 0x08, 0);
		reg_w32(qbase + 0x0c, 0);
		reg_w32(qbase + 0x14, 0);
	}
	reg_w32(IQM_BASE + 0x140, 0xc00);
	reg_w32(IQM_BASE + 0x160, 0);
	reg_w32(IQM_BASE + 0x168, 0);
	reg_w32(IQM_BASE + 0x16c, 0);
	reg_w32(IQM_BASE + 0x164, 0x1200);
	reg_w32(IQM_BASE + 0x170, 0x24);
	reg_w32(IQM_BASE + 0x178, 0x76543210);
	reg_w32(IQM_BASE + 0x17c, 0x65432108);
	reg_w32(IQM_BASE + 0x180, 0x54321087);
	reg_w32(IQM_BASE + 0x184, 0x43210876);
	reg_w32(IQM_BASE + 0x188, 0x32108765);
	reg_w32(IQM_BASE + 0x210, 0);
	reg_rmw(IQM_BASE + 0x00, 7, 5);

	/* EGP TX */
	reg_rmw(EGP_BASE + 0x00, 3, 2);
	reg_w32(EGP_BASE + 0x14, 0x6d);
	reg_w32(EGP_BASE + 0x04, 0);
	reg_w32(EGP_BASE + 0x18, 1);
	for (q = 0x1c; q <= 0x40; q += 4)
		reg_w32(EGP_BASE + q, 0);

	/* EIM MAC */
	reg_w32(EIM_BASE + 0x00, 0);
	reg_w32(EIM_BASE + 0x04, 0x308);
	reg_w32(EIM_BASE + 0x20, 0);
	reg_w32(EIM_BASE + 0x24, 0);
	reg_w32(EIM_BASE + 0x30, 0x7ff);
	reg_w32(EIM_BASE + 0x50, 0);
	reg_w32(EIM_BASE + 0x54, 0);
	reg_w32(EIM_BASE + 0x58, 0);
	reg_w32(EIM_BASE + 0x5c, 0);
	reg_w32(EIM_BASE + 0x80, 0);
	for (q = 0x90; q <= 0xb0; q += 4)
		reg_w32(EIM_BASE + q, 0);
	reg_w32(EIM_BASE + 0x100, 0);
	reg_w32(EIM_BASE + 0x104, 0);
	reg_w32(EIM_BASE + 0x108, 0);

	reg_rmw(EIM_BASE + 0x00, 0, 0x300);
	reg_rmw(EGP_BASE + 0x00, 0, 1);
	reg_rmw(EIM_BASE + 0x00, 0, 1);
}

static void falcon_sgmii_mac_cfg(int speed_code, int duplex_mode)
{
	u32 val = 0x180;
	u32 chip_ver = reg_r32(FALCON_STATUS_CHIPID) >> 28;

	if (speed_code == 1)
		val = 0x181;
	else if (speed_code == 2)
		val = 0x182;

	if (duplex_mode == 1)
		val |= 0x4;
	else if (duplex_mode == 2)
		val |= 0xc;

	reg_w32(SGMII_MAC_BASE + ((chip_ver == 1) ? 0x2c : 0x34), val);
	reg_w32(SGMII_MAC_BASE + 0x4c, 0);
}

static int falcon_eth_write_hwaddr(struct udevice *dev)
{
	struct falcon_eth_priv *priv = dev_get_priv(dev);
	struct eth_pdata *pdata = dev_get_plat(dev);
	const u8 *mac = pdata->enetaddr;

	if (!priv->gpe_init)
		return 0; /* Defer EIM MAC write until falcon_eth_start() enables GPE PLL & SYS_GPE */

	reg_w32(EIM_BASE + 0x20,
		((u32)mac[0] << 24) | ((u32)mac[1] << 16) |
		((u32)mac[2] << 8) | (u32)mac[3]);
	reg_w32(EIM_BASE + 0x24,
		((u32)mac[4] << 24) | ((u32)mac[5] << 16));
	return 0;
}

static int falcon_eth_start(struct udevice *dev)
{
	struct falcon_eth_priv *priv = dev_get_priv(dev);
	int i, speed;
	u32 lp, spd_bits;
	bool full_duplex;

	if (!priv->gpe_init) {
		falcon_gpe_init_once();
		priv->gpe_init = true;
	}

	falcon_eth_write_hwaddr(dev);

	if (priv->link_up && (reg_r32(SERDES_BASE + 0x24) & 9) == 9) {
		reg_rmw(IQM_BASE + 0x20, 0, 0x80000000);
		printf("SGMII: Link Speed is %d Mbps - %s duplex connection\n",
		       priv->last_speed, priv->last_full ? "FULL" : "HALF");
		return 0;
	}

	sys_eth_activate(0x480); /* 0x80 = SGMII_MAC/MDIO, 0x400 = SERDES */
	falcon_sgmii_mac_cfg(0, 1);

	if (!priv->serdes_init) {
		reg_w32(0xbd808c34, 0);
		reg_rmw(0xbd808c38, 0x2ff, 0x200);
		reg_rmw(0xbd808c3c, 0x72, 0);
		reg_rmw(0xbd808c5c, 0x3f, 0x2e);
		reg_rmw(0xbd808c54, 0, 0x4000);
		reg_rmw(0xbd808c50, 0x3800, 0);
		reg_w32(0xbd808c2c, 0x65b);
		reg_rmw(0xbd808ca4, 0xff02, 0x8f02);
		mdelay(1);
		reg_rmw(0xbd808ca4, 0x0002, 0);
		reg_rmw(0xbd808cac, 0x0377, 0x104);
		reg_rmw(0xbd808cb0, 0xffff, 4);
		reg_rmw(0xbd808c84, 1, 0);
		reg_rmw(0xbd808c64, 0x6a, 0x40);
		reg_rmw(0xbd808c6c, 0xffff, 0x1fff);
		reg_rmw(0xbd808c70, 0xff00, 0x800);
		reg_rmw(0xbd808c74, 0x7ff0, 0x410);
		reg_rmw(SERDES_BASE + 0x3c, 7, 2);
		reg_rmw(SERDES_BASE + 0x48, 7, 2);
		reg_rmw(SERDES_BASE + 0x14, 3, 2);
		priv->serdes_init = true;
	}

	for (i = 200; i > 0; i--) {
		if (reg_r32(SERDES_BASE + 0x24) & 8)
			break;
		mdelay(10);
	}
	if (i == 0) {
		printf("Error: SGMII TBI not in sync!\n");
		return -ETIMEDOUT;
	}

	reg_w32(SYS_ETH_GMUXC, 0x00003214);

	if (!priv->sgmii_init) {
		reg_rmw(SERDES_BASE + 0x14, 0x10, 0);
		reg_rmw(SERDES_BASE + 0x18, 0x01, 0);
		reg_rmw(SYS_ETH_DATAPATH, 3, 2);
		reg_w32(SERDES_BASE + 0x00, 0);
		reg_w32(SERDES_BASE + 0x04, 1);
		reg_w32(SERDES_BASE + 0x10, 0x25);
		reg_rmw(SERDES_BASE + 0x10, 0, 8);
		mdelay(1);
		reg_rmw(SERDES_BASE + 0x10, 8, 0);
		mdelay(10);
		priv->sgmii_init = true;
	}

	if ((reg_r32(SERDES_BASE + 0x24) & 1) == 0) {
		for (i = 50; i > 0; i--) {
			if (reg_r32(SERDES_BASE + 0x2c) & 1)
				break;
			mdelay(100);
		}
		if (i == 0 || (reg_r32(SERDES_BASE + 0x0c) & 1) == 0) {
			printf("SGMII: no valid SGMII-ANEG received!\n");
			return -ETIMEDOUT;
		}
	}

	lp = reg_r32(SERDES_BASE + 0x28);
	switch (lp & 0x60) {
	case 0x40:
		speed = 1000;
		spd_bits = 0x20000;
		break;
	case 0x20:
		speed = 100;
		spd_bits = 0x10000;
		break;
	case 0x00:
		speed = 10;
		spd_bits = 0;
		break;
	default:
		printf("SGMII: invalid link speed 0x%x\n", lp);
		return -EINVAL;
	}
	full_duplex = (lp & 1) != 0;

	sys_eth_clk_disable(1);
	reg_rmw(SYS_ETH_EXTPHY, 0x70000, spd_bits);
	sys_eth_clk_enable(1);

	falcon_sgmii_mac_cfg((speed == 1000) ? 2 : 0, full_duplex ? 1 : 2);
	mdelay(150);
	reg_rmw(IQM_BASE + 0x20, 0, 0x80000000);
	priv->link_up = true;
	priv->last_speed = speed;
	priv->last_full = full_duplex;
	printf("SGMII: Link Speed is %d Mbps - %s duplex connection\n",
	       speed, full_duplex ? "FULL" : "HALF");
	return 0;
}

static int falcon_eth_send(struct udevice *dev, void *packet, int length)
{
	struct falcon_eth_priv *priv = dev_get_priv(dev);
	const u8 *src = packet;
	u32 head, cur, rem, ssb_off;

	if (length <= 0 || length > 2048)
		return -EINVAL;

	/* Pad short frames to minimum Ethernet length while keeping original untouched */
	if (length < 60) {
		memcpy(priv->tx_buf, packet, length);
		memset(priv->tx_buf + length, 0, 60 - length);
		src = priv->tx_buf;
		length = 60;
	}

	head = fsqm_alloc_lsa();
	if (head == 0x7fff)
		return -ENOMEM;

	ssb_off = reg_r32(SSB_CTRL) & 0x78000;
	cur = head;
	rem = (u32)length;

	while (1) {
		u32 chunk = (rem > 0x40) ? 0x40 : rem;
		u32 seg_base = SSB_PKT_BASE + cur * 0x40 + ssb_off;
		u32 i;

		for (i = 0; i < chunk; i += 4) {
			u32 w = ((u32)src[0] << 24) | ((u32)src[1] << 16) |
				((u32)src[2] << 8) | (u32)src[3];
			reg_w32(seg_base + i, w);
			src += 4;
		}
		rem -= chunk;
		if (rem == 0) {
			u32 head_len = (length > 0x40) ? 0x40 : (u32)length;
			u32 tail_len = (u32)length - head_len;

			reg_w32(EGP_BASE + 0x0c, head);
			reg_w32(EGP_BASE + 0x10,
				(tail_len & 0xffff) | (head_len << 24));
			reg_w32(EGP_BASE + 0x08, 1);
			return 0;
		}

		u32 next = fsqm_alloc_lsa();
		if (next == 0x7fff) {
			fsqm_free_chain(head, cur, ((u32)length >> 6) + 1);
			return -ENOMEM;
		}
		reg_w32(FSQM_LLT_BASE + cur * 4, next);
		cur = next;
	}
}

static int falcon_eth_recv(struct udevice *dev, int flags, uchar **packetp)
{
	struct falcon_eth_priv *priv = dev_get_priv(dev);
	u32 dcmd, len, lsa_word, head, tail, segs, err, ssb_off, rem, cur;
	u8 *dst = priv->rx_buf;
	int i;

	if ((reg_r32(IQM_BASE + 0x28) & 0x7fff) == 0)
		return -EAGAIN;

	/* Trigger IQM dequeue on queue 0 */
	reg_rmw(IQM_BASE + 0x210, 0x1000f, 0x10000);
	for (i = 0; i < 3000; i++) {
		if ((reg_r32(IQM_BASE + 0x210) & 0x10000) == 0)
			break;
	}
	if (i == 3000)
		return -ETIMEDOUT;

	dcmd = reg_r32(IQM_BASE + 0x208);
	len = dcmd & 0xffff;
	segs = (len >> 6) + 1;
	lsa_word = reg_r32(IQM_BASE + 0x20c);
	head = lsa_word & 0x7fff;
	tail = (lsa_word >> 16) & 0x7fff;
	err = reg_r32(IQM_BASE + 0x204) & 0x7000;

	if (err || len == 0 || len > sizeof(priv->rx_buf) || head == 0x7fff || tail == 0x7fff) {
		fsqm_free_chain(head, tail, segs);
		return -EAGAIN;
	}

	ssb_off = reg_r32(SSB_CTRL) & 0x78000;
	cur = head;
	rem = len;
	while (rem > 0) {
		u32 chunk = (rem > 0x40) ? 0x40 : rem;
		u32 seg_base = SSB_PKT_BASE + cur * 0x40 + ssb_off;
		u32 off;

		for (off = 0; off < chunk; off += 4) {
			u32 w = reg_r32(seg_base + off);
			*dst++ = (u8)(w >> 24);
			*dst++ = (u8)(w >> 16);
			*dst++ = (u8)(w >> 8);
			*dst++ = (u8)w;
		}
		rem -= chunk;
		if (rem == 0)
			break;
		cur = reg_r32(FSQM_LLT_BASE + cur * 4) & 0xffff;
	}

	fsqm_free_chain(head, tail, segs);
	*packetp = priv->rx_buf;
	return (int)len;
}

static void falcon_eth_stop(struct udevice *dev)
{
	struct falcon_eth_priv *priv = dev_get_priv(dev);

	if (priv->gpe_init)
		reg_rmw(IQM_BASE + 0x20, 0x80000000, 0);
}

static const struct eth_ops falcon_eth_ops = {
	.start = falcon_eth_start,
	.send = falcon_eth_send,
	.recv = falcon_eth_recv,
	.stop = falcon_eth_stop,
	.write_hwaddr = falcon_eth_write_hwaddr,
};

static const struct udevice_id falcon_eth_ids[] = {
	{ .compatible = "lantiq,falcon-eth" },
	{ }
};

U_BOOT_DRIVER(falcon_eth) = {
	.name = "falcon_eth",
	.id = UCLASS_ETH,
	.of_match = falcon_eth_ids,
	.ops = &falcon_eth_ops,
	.priv_auto = sizeof(struct falcon_eth_priv),
	.plat_auto = sizeof(struct eth_pdata),
};
