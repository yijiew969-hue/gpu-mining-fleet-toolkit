"""驱动目录测试"""
import unittest

from imgtool.catalog import CATALOG, annotate_in_image, catalog_by_kind, find_entry
from imgtool.drivers import DriverReport


class TestCatalog(unittest.TestCase):
    def test_kinds_valid(self):
        for e in CATALOG:
            self.assertIn(e.kind, ("wired", "wireless"), e.id)
            self.assertTrue(e.name and e.chips, e.id)

    def test_unique_ids(self):
        ids = [e.id for e in CATALOG]
        self.assertEqual(len(ids), len(set(ids)))

    def test_by_kind(self):
        self.assertTrue(catalog_by_kind("wired"))
        self.assertTrue(catalog_by_kind("wireless"))
        self.assertEqual(len(catalog_by_kind("wired")) + len(catalog_by_kind("wireless")),
                         len(CATALOG))

    def test_find_entry(self):
        self.assertEqual(find_entry("iwlwifi").kind, "wireless")
        self.assertIsNone(find_entry("nope"))

    def test_annotate_in_image(self):
        rep = DriverReport(wired=["e1000e.ko", "r8169.ko"], wireless=[],
                           builtin=["e1000e.ko"])
        entries = [find_entry("e1000e"), find_entry("iwlwifi"), find_entry("rtl8168")]
        annotate_in_image(entries, rep)
        self.assertTrue(entries[0].in_image)
        self.assertTrue(entries[0].is_builtin)
        self.assertFalse(entries[1].in_image)
        # r8169 模块在 (rtl8168 条目的 module=r8169)
        self.assertTrue(entries[2].in_image)


if __name__ == "__main__":
    unittest.main()
