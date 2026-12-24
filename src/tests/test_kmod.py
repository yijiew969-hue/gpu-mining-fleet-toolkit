"""kmod 元数据: ELF .modinfo 解析 + depmod-lite (modules.dep/alias 增量生成)."""
import os
import unittest

from imgtool.kmod import ModuleInfo, read_modinfo, build_dep_entries, build_alias_entries

KO_DIR = "D:/imgtool-test/ko/lib/modules/6.6.73"
have = os.path.exists(f"{KO_DIR}/bnx2.ko")


@unittest.skipUnless(have, "需要真实 .ko 夹具")
class TestReadModinfo(unittest.TestCase):
    def test_bnx2(self):
        info = read_modinfo(f"{KO_DIR}/bnx2.ko")
        self.assertIsInstance(info, ModuleInfo)
        self.assertEqual(info.name, "bnx2")
        self.assertTrue(info.vermagic.startswith("6.6.73"))
        self.assertEqual(info.license, "GPL")

    def test_amd_xgbe_underscore_name(self):
        # 文件名与模块名不同: amd-xgbe.ko -> name=amd_xgbe
        info = read_modinfo(f"{KO_DIR}/amd-xgbe.ko")
        self.assertEqual(info.name, "amd_xgbe")

    def test_alias_fields_parsed(self):
        # 注: OpenWrt 构建的 .ko 可能不含 alias 条目 (alias 通常在主线内核 .modinfo 里);
        # 有 alias 则解析, 无则跳过 —— alias 注入逻辑由 build_alias_entries 单测覆盖
        for fn in ("e1000e", "r8169", "igb"):
            p = f"D:/imgtool-test/ko2/lib/modules/6.6.73/{fn}.ko"
            if not os.path.exists(p):
                continue
            info = read_modinfo(p)
            if not info.aliases:
                self.skipTest(f"{fn}: 该镜像 .ko 不含 alias 条目")
            self.assertTrue(any(a.startswith(("pci:", "of:N", "virtio:", "serio:",
                                              "sdio:", "usb:", "pnp:", "acpi:"))
                                for a in info.aliases), info.aliases[:3])
            return
        self.skipTest("ko2 夹具不存在")

    def test_unknown_file_raises(self):
        with self.assertRaises((ValueError, FileNotFoundError)):
            read_modinfo(f"{KO_DIR}/not-exist.ko")

    def test_not_elf_raises(self):
        import tempfile
        p = tempfile.NamedTemporaryFile(suffix=".ko", delete=False)
        p.write(b"this is not an elf file at all" * 10)
        p.close()
        try:
            with self.assertRaises(ValueError):
                read_modinfo(p.name)
        finally:
            os.unlink(p.name)


class TestDepmodLite(unittest.TestCase):
    """modules.dep 增量条目: '路径: 依赖路径...' (依赖可为空)"""

    def test_single_module_no_deps(self):
        info = ModuleInfo(name="r8169", vermagic="6.6.73 SMP mod_unload ",
                          license="GPL", depends=[], aliases=[])
        lines = build_dep_entries("kernel/drivers/net/realtek/r8169.ko", [info],
                                  path_by_name={"r8169": "kernel/drivers/net/realtek/r8169.ko"})
        self.assertEqual(lines, ["kernel/drivers/net/realtek/r8169.ko: "])

    def test_module_with_known_dep_resolves_path(self):
        a = ModuleInfo(name="ath9k_hw", vermagic="6.6", license="GPL",
                       depends=["ath9k_common"], aliases=[])
        ath9k_common = ModuleInfo(name="ath9k_common", vermagic="6.6", license="GPL",
                                  depends=["mac80211"], aliases=[])
        mac80211 = ModuleInfo(name="mac80211", vermagic="6.6", license="GPL",
                              depends=[], aliases=[])
        all_infos = [a, ath9k_common, mac80211]
        paths = {"ath9k_hw": "kernel/drivers/net/wireless/ath/ath9k_hw.ko",
                 "ath9k_common": "kernel/drivers/net/wireless/ath/ath9k_common.ko",
                 "mac80211": "kernel/net/mac80211/mac80211.ko"}
        lines = build_dep_entries(paths["ath9k_hw"], [a], path_by_name=paths, all_infos=all_infos)
        self.assertEqual(lines, [
            "kernel/drivers/net/wireless/ath/ath9k_hw.ko: kernel/drivers/net/wireless/ath/ath9k_common.ko"
        ])

    def test_unknown_dep_ignored(self):
        a = ModuleInfo(name="foo", vermagic="6.6", license="GPL",
                       depends=["not_in_tree"], aliases=[])
        lines = build_dep_entries("kernel/foo.ko", [a], path_by_name={"foo": "kernel/foo.ko"},
                                  all_infos=[a])
        self.assertEqual(lines, ["kernel/foo.ko: "])

    def test_alias_entries(self):
        a = ModuleInfo(name="r8169", vermagic="6.6", license="GPL", depends=[],
                       aliases=["pci:v000010ECd00008168*", "of:N*T*Crealtek,rtl8169*"])
        lines = build_alias_entries(a, "r8169")
        self.assertEqual(lines, [
            "alias pci:v000010ECd00008168* r8169",
            "alias of:N*T*Crealtek,rtl8169* r8169",
        ])


if __name__ == "__main__":
    unittest.main()
