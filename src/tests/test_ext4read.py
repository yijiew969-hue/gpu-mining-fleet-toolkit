"""ext4 只读解析器: 对拍真实 OpenWrt 分区镜像 (oracle = 7z 提取的参考文件)"""
import hashlib
import io
import os
import unittest

from imgtool.ext4read import Ext4Volume

HERE = os.path.dirname(os.path.abspath(__file__))
PART = "D:/imgtool-test/1.img"                     # 7z 抽出的 ext4 rootfs 分区
REF = "D:/imgtool-test/oracle"                     # 7z 提取的参考目录
KO = "D:/imgtool-test/ko/lib/modules/6.6.73/bnx2.ko"

have_fixture = os.path.exists(PART)


@unittest.skipUnless(have_fixture, "需要 D:/imgtool-test/1.img 测试夹具")
class TestExt4Read(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.vol = Ext4Volume(PART)

    def test_read_os_release(self):
        data = self.vol.read_file("/etc/os-release")
        # /etc/os-release 是符号链接 → 指向 /usr/lib/os-release
        ref_path = os.path.join(REF, "usr", "lib", "os-release")
        if os.path.exists(ref_path):
            with open(ref_path, "rb") as f:
                self.assertEqual(data, f.read())
        self.assertIn(b"OpenWrt", data)

    def test_list_root(self):
        names = self.vol.listdir("/")
        for expect in ("etc", "lib", "bin", "usr"):
            self.assertIn(expect, names)

    def test_listdir_modules(self):
        names = self.vol.listdir("/lib/modules")
        self.assertEqual(names, ["6.6.73"])

    def test_read_binary_file_matches_7z(self):
        data = self.vol.read_file("/lib/modules/6.6.73/bnx2.ko")
        with open(KO, "rb") as f:
            ref = f.read()
        self.assertEqual(len(data), len(ref))
        self.assertEqual(hashlib.sha256(data).hexdigest(),
                         hashlib.sha256(ref).hexdigest())

    def test_path_is_dir(self):
        self.assertTrue(self.vol.isdir("/etc"))
        self.assertFalse(self.vol.isdir("/etc/os-release"))

    def test_missing_file_raises(self):
        with self.assertRaises(FileNotFoundError):
            self.vol.read_file("/etc/definitely-not-here")

    def test_missing_dir_raises(self):
        with self.assertRaises(FileNotFoundError):
            self.vol.listdir("/no-such-dir")

    def test_read_whole_disk_image_with_partition_offset(self):
        """整盘镜像 + 分区偏移直接读 (GPT 分区1: LBA 33280)"""
        whole = "D:/imgtool-test/openwrt-ext4.img"
        if not os.path.exists(whole):
            self.skipTest("无整盘镜像")
        vol = Ext4Volume(whole, offset=33280 * 512)
        data = vol.read_file("/etc/os-release")
        self.assertIn(b"OpenWrt", data)
        self.assertEqual(vol.listdir("/lib/modules"), ["6.6.73"])


class TestExt4ReadSynthetic(unittest.TestCase):
    """不依赖外部夹具的边界用例: 用最小假 superblock 结构验证错误处理"""
    def test_not_ext4_raises(self):
        from imgtool.ext4read import Ext4Volume, CorruptImageError
        bogus = io.BytesIO(b"\x00" * 4096)
        with self.assertRaises(CorruptImageError):
            Ext4Volume(bogus)


if __name__ == "__main__":
    unittest.main()
