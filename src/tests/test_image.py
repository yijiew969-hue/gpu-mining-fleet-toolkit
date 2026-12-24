"""镜像加载层测试: 解压 / 格式嗅探 / rootfs 分区定位"""
import os
import unittest

from imgtool.image import UnsupportedImageError, open_image, sniff_format

GZ = "D:/imgtool-test/openwrt-ext4.img.gz"
IMG = "D:/imgtool-test/openwrt-ext4.img"

have = os.path.exists(GZ) or os.path.exists(IMG)


@unittest.skipUnless(have, "需要 D:/imgtool-test 夹具")
class TestOpenImage(unittest.TestCase):
    def test_sniff_gz(self):
        if os.path.exists(GZ):
            self.assertEqual(sniff_format(GZ), "compressed:gz")

    def test_sniff_raw_img_is_disk(self):
        if os.path.exists(IMG):
            self.assertEqual(sniff_format(IMG), "disk")

    def test_open_gz_decompresses_and_finds_rootfs(self):
        src = GZ if os.path.exists(GZ) else IMG
        li = open_image(src)
        try:
            self.assertIsNotNone(li.rootfs)
            self.assertGreater(li.rootfs.start_lba, 0)
            # 真正读到发行版信息
            data = li.ext4.read_file("/etc/os-release")
            self.assertIn(b"OpenWrt", data)
        finally:
            li.close()

    def test_rootfs_is_largest_ext4(self):
        src = GZ if os.path.exists(GZ) else IMG
        li = open_image(src)
        try:
            # GPT 分区1 (104MB ext4) 应胜过分区0 (16MB vfat)
            self.assertEqual(li.rootfs.index, 1)
        finally:
            li.close()


class TestSniffSynthetic(unittest.TestCase):
    def _mk(self, data: bytes, name="synth.bin") -> str:
        import tempfile
        d = tempfile.mkdtemp()
        p = os.path.join(d, name)
        with open(p, "wb") as f:
            f.write(data)
        return p

    def test_iso_magic(self):
        buf = bytearray(40000)
        buf[32769:32774] = b"CD001"
        p = self._mk(bytes(buf), "a.iso")
        self.assertEqual(sniff_format(p), "iso")

    def test_squashfs_magic(self):
        p = self._mk(b"hsqs" + b"\x00" * 100)
        self.assertEqual(sniff_format(p), "squashfs")

    def test_open_iso_raises_with_guidance(self):
        buf = bytearray(40000)
        buf[32769:32774] = b"CD001"
        p = self._mk(bytes(buf), "b.iso")
        with self.assertRaises(UnsupportedImageError) as ctx:
            open_image(p)
        self.assertIn("ISO", str(ctx.exception))

    def test_gzip_roundtrip(self):
        import gzip as gzmod
        raw = bytearray(4096)
        raw[510:512] = b"\x55\xaa"      # MBR 签名
        # 一个空 MBR → 分区为空 → 应报"无法识别"
        d = tempfile.mkdtemp() if False else __import__("tempfile").mkdtemp()
        p = os.path.join(d, "c.img.gz")
        with gzmod.open(p, "wb") as f:
            f.write(bytes(raw))
        with self.assertRaises(UnsupportedImageError):
            open_image(p)

    def test_decompress_reuses_existing_output(self):
        import gzip as gzmod
        import tempfile
        d = tempfile.mkdtemp()
        p = os.path.join(d, "d.img.gz")
        with gzmod.open(p, "wb") as f:
            f.write(b"\x00" * 100)
        from imgtool.image import decompress
        out1 = decompress(p)
        mtime1 = os.path.getmtime(out1)
        out2 = decompress(p)
        self.assertEqual(out1, out2)
        self.assertEqual(os.path.getmtime(out2), mtime1)


class TestProgressAdapter(unittest.TestCase):
    """解压进度回调兼容: GUI 传 progress(msg) (1 参), 解压循环用
    progress(done,total) (2 参) —— 不兼容会导致"打开压缩镜像直接崩"。"""

    def test_one_arg_callback(self):
        from imgtool.image import _adapt_progress
        got = []
        cb = _adapt_progress(lambda m: got.append(m))
        cb(3, 10)                      # 2 参调用 → 适配成百分比字符串
        cb(5, 0)                       # 总长为 0 不能除零
        cb("仅消息")                    # 1 参调用原样透传
        self.assertEqual(got[0], "解压/转换 30%")
        self.assertEqual(got[1], "解压/转换 0%")
        self.assertEqual(got[2], "仅消息")

    def test_two_arg_callback(self):
        from imgtool.image import _adapt_progress
        got = []
        _adapt_progress(lambda dn, t: got.append((dn, t)))(4, 8)
        self.assertEqual(got, [(4, 8)])

    def test_none_is_none(self):
        from imgtool.image import _adapt_progress
        self.assertIsNone(_adapt_progress(None))


if __name__ == "__main__":
    unittest.main()
