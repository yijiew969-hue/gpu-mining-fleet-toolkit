"""网卡驱动扫描: 分类 (有线/无线/其他) + 清单生成.

覆盖两种布局:
- Debian/Ubuntu 分层: /lib/modules/<kver>/kernel/drivers/net/{ethernet,usb,wireless}/...
- OpenWrt 扁平:      /lib/modules/<kver>/*.ko (裸文件名) + modules.builtin (裸名或路径)
"""
import os
import unittest

from imgtool.drivers import classify, scan_drivers

have = os.path.exists("D:/imgtool-test/1.img")


class TestClassify(unittest.TestCase):
    """纯函数: (name, path) -> wired / wireless / other"""

    def test_path_ethernet_is_wired(self):
        self.assertEqual(classify("igb", "kernel/drivers/net/ethernet/intel/igb/igb.ko"), "wired")

    def test_path_usb_net_is_wired(self):
        self.assertEqual(classify("r8152", "kernel/drivers/net/usb/r8152.ko"), "wired")

    def test_path_wireless_is_wireless(self):
        self.assertEqual(classify("ath9k_htc", "kernel/drivers/net/wireless/ath/ath9k_htc.ko"), "wireless")

    def test_known_wired_names_flat(self):
        for n in ("e1000", "e1000e", "igb", "igc", "ixgbe", "r8169", "r8168", "tg3",
                  "bnx2", "forcedeth", "virtio_net", "vmxnet3", "ena", "amd-xgbe",
                  "stmmac", "dwmac-generic", "realtek", "hv_netvsc"):
            self.assertEqual(classify(n, ""), "wired", n)

    def test_known_wireless_names_flat(self):
        for n in ("iwlwifi", "ath9k", "ath9k_htc", "ath10k_pci", "ath11k_pci", "mt76",
                  "rt2800usb", "rtl8192cu", "rtl8192eu", "rtl8188eu", "brcmfmac",
                  "rtw88_8822ce", "rtw89_8852ae"):
            self.assertEqual(classify(n, ""), "wireless", n)

    def test_other_names(self):
        for n in ("nf_conntrack", "ext4", "i915", "crc-ccitt", "fat", "button-hotplug"):
            self.assertEqual(classify(n, ""), "other", n)

    def test_builtin_path_classification(self):
        self.assertEqual(classify("virtio_net", "kernel/drivers/net/virtio_net.ko"), "wired")
        # builtin 里非网卡的 net 相关 (桥/协议) 不算
        self.assertEqual(classify("bridge", "kernel/bridge/bridge.ko"), "other")


@unittest.skipUnless(have, "需要 OpenWrt 测试夹具")
class TestScanOpenWrt(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from imgtool.ext4read import Ext4Volume
        cls.vol = Ext4Volume("D:/imgtool-test/1.img")
        cls.report = scan_drivers(cls.vol)

    def test_single_kernel_version(self):
        self.assertEqual(self.report.kernels, ["6.6.73"])

    def test_wired_modules_found(self):
        wired = set(self.report.wired)
        for n in ("e1000.ko", "e1000e.ko", "igb.ko", "r8169.ko", "tg3.ko", "bnx2.ko"):
            self.assertIn(n, wired, n)

    def test_builtin_net_drivers_found(self):
        # virtio_net 是 builtin (在 modules.builtin 里)
        self.assertIn("virtio_net.ko", self.report.wired)
        self.assertIn("virtio_net.ko", self.report.builtin)

    def test_wireless_empty_on_this_image(self):
        # OpenWrt x86 通用镜像不含无线驱动
        self.assertEqual(self.report.wireless, [])

    def test_others_not_in_net_lists(self):
        for n in ("ext4.ko", "i915.ko", "nf_conntrack.ko"):
            self.assertNotIn(n, self.report.wired)
            self.assertNotIn(n, self.report.wireless)


class TestScanSynthetic(unittest.TestCase):
    """不依赖夹具: 用假卷验证 Debian 分层布局 + modules.alias 解析"""

    class FakeVol:
        """模拟 Ext4Volume 的最小接口"""
        def __init__(self, tree: dict):
            self.tree = tree

        def exists(self, path):
            return path in self.tree or any(k.startswith(path.rstrip("/") + "/") for k in self.tree)

        def isdir(self, path):
            return any(k.startswith(path.rstrip("/") + "/") for k in self.tree)

        def listdir(self, path):
            prefix = path.rstrip("/") + "/"
            out = set()
            for k in self.tree:
                if k.startswith(prefix):
                    out.add(k[len(prefix):].split("/")[0])
            return sorted(out)

        def read_file(self, path):
            return self.tree[path]

    def test_debian_style_tree(self):
        vol = self.FakeVol({
            "/lib/modules/6.1.0-28-amd64/kernel/drivers/net/ethernet/intel/igb/igb.ko": b"x",
            "/lib/modules/6.1.0-28-amd64/kernel/drivers/net/ethernet/realtek/r8169.ko": b"x",
            "/lib/modules/6.1.0-28-amd64/kernel/drivers/net/wireless/intel/iwlwifi/iwlwifi.ko": b"x",
            "/lib/modules/6.1.0-28-amd64/kernel/drivers/net/usb/r8152.ko": b"x",
            "/lib/modules/6.1.0-28-amd64/modules.builtin": b"kernel/drivers/net/virtio_net.ko\n",
            "/lib/modules/6.1.0-28-amd64/modules.alias": (
                b"alias pci:v00008086d00001537* igb\n"
                b"alias pci:v000010ECd00008168* r8169\n"
                b"alias pci:v00008086d00002723* iwlwifi\n"
            ),
        })
        from imgtool.drivers import scan_drivers
        rep = scan_drivers(vol)
        self.assertEqual(rep.kernels, ["6.1.0-28-amd64"])
        self.assertIn("igb.ko", rep.wired)
        self.assertIn("r8169.ko", rep.wired)
        self.assertIn("r8152.ko", rep.wired)
        self.assertIn("iwlwifi.ko", rep.wireless)
        self.assertIn("virtio_net.ko", rep.wired)   # builtin
        # alias: 支持的硬件数
        self.assertGreaterEqual(rep.alias_count("igb.ko"), 1)


if __name__ == "__main__":
    unittest.main()
