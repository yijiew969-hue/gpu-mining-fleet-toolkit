"""tar.xz/.tar.gz 解压支持: 取最大成员为镜像 (Debian cloud 镜像分发格式)."""
import io
import os
import tarfile
import tempfile
import unittest

from imgtool.image import decompress, sniff_format


class TestTarExtract(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="tar-x-")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def _make_tar(self, name, members):
        path = os.path.join(self.dir, name)
        mode = "w:xz" if name.endswith(".xz") else "w:gz"
        with tarfile.open(path, mode) as tf:
            for mname, size in members:
                data = b"\x00" * size
                ti = tarfile.TarInfo(mname)
                ti.size = size
                tf.addfile(ti, io.BytesIO(data))
        return path

    def test_tar_xz_largest_member(self):
        p = self._make_tar("debian-12-generic-amd64.tar.xz",
                           [("metadata.json", 100), ("disk.raw", 4096)])
        self.assertEqual(sniff_format(p), "compressed:xz")
        out = decompress(p)
        self.assertTrue(out.endswith(".img"))
        self.assertEqual(os.path.getsize(out), 4096)

    def test_tar_gz_reuse(self):
        p = self._make_tar("mini.tar.gz", [("d.img", 2048)])
        out1 = decompress(p)
        out2 = decompress(p)
        self.assertEqual(out1, out2)
        self.assertTrue(os.path.exists(out1))


if __name__ == "__main__":
    unittest.main()
