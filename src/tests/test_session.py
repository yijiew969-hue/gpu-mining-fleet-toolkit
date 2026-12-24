"""Session 编排层测试 (真实镜像, 只读阶段)"""
import os
import unittest

from imgtool.session import Session, SessionError

SRC = "D:/imgtool-test/openwrt-ext4.img"
have = os.path.exists(SRC)


@unittest.skipUnless(have, "需要镜像夹具")
class TestSession(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = Session()
        cls.s.open(SRC)

    @classmethod
    def tearDownClass(cls):
        cls.s.close()

    def test_open_populates_info_and_drivers(self):
        self.assertEqual(self.s.info.distro_id, "openwrt")
        self.assertTrue(self.s.drivers.wired)
        self.assertEqual(self.s.kernel, "6.6.73")

    def test_catalog_annotates(self):
        entries = self.s.catalog()
        self.assertTrue(entries)
        # e1000e 在 OpenWrt 镜像里
        e = next(x for x in entries if x.id == "e1000e")
        self.assertTrue(e.in_image)

    def test_plan_account_accumulates(self):
        s = Session()
        s.open(SRC)
        files = {p: s.loaded.ext4.read_file(p)
                 for p in ("/etc/passwd", "/etc/shadow", "/etc/group")}
        from imgtool.plan import build_account_plan
        # 直接用底层接口避免污染主 session 计划
        p = build_account_plan(s.info, username="carol", password="Pass123!",
                               files=files)
        self.assertIn("/etc/passwd", p.files_append)
        s.close()

    def test_apply_without_plan_raises(self):
        s = Session()
        s.open(SRC)
        with self.assertRaises(SessionError):
            s.apply()
        s.close()

    def test_ops_before_open_raises(self):
        s = Session()
        with self.assertRaises(SessionError):
            s.plan_ssh()
        with self.assertRaises(SessionError):
            s.apply()


if __name__ == "__main__":
    unittest.main()
