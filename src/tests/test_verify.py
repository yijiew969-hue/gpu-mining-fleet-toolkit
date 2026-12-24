"""写回前校验: debugfs 可能静默失败 (rc=0 但没写成), 必须读回比对后才允许写回."""
import os
import subprocess
import tempfile
import unittest

from imgtool.apply import execute, verify_slice
from imgtool.plan import ChangePlan

TOOLS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools")
have_tools = os.path.exists(os.path.join(TOOLS, "mke2fs.exe"))


def _mk_image(path: str, size_mb: int = 2):
    subprocess.run(
        [os.path.join(TOOLS, "mke2fs.exe"), "-q", "-t", "ext4", "-F",
         "-O", "metadata_csum,64bit,extent,dir_index", path, f"{size_mb}M"],
        check=True, capture_output=True, cwd=TOOLS)


@unittest.skipUnless(have_tools, "需要 tools/mke2fs")
class TestVerifySlice(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="imgtool-vf-")
        self.img = os.path.join(self.dir, "t.img")
        _mk_image(self.img)

    def _size(self):
        return os.path.getsize(self.img)

    def test_applied_plan_verifies_clean(self):
        plan = ChangePlan()
        plan.dirs_mkdir = ["/etc/demo"]
        plan.files_put["/etc/demo/hello.txt"] = b"hello world\n"
        plan.chmod["/etc/demo/hello.txt"] = 0o640
        res = execute(self.img, 0, self._size(), plan, TOOLS,
                      os.path.join(self.dir, "work"))
        self.assertTrue(res.ok, res.warnings)
        self.assertEqual(res.ck_final, 0)
        # 写回后直接校验: 应零失败
        from imgtool.image import open_image
        li = open_image(self.img)
        try:
            fails = verify_slice(plan, li.ext4)
        finally:
            li.close()
        self.assertEqual(fails, [])

    def test_unapplied_put_reports_missing(self):
        plan = ChangePlan()
        plan.files_put["/etc/not-written.txt"] = b"x\n"
        from imgtool.image import open_image
        li = open_image(self.img)
        try:
            fails = verify_slice(plan, li.ext4)
        finally:
            li.close()
        self.assertTrue(fails)
        self.assertTrue(any("缺失" in f for f in fails), fails)

    def test_wrong_content_reported(self):
        plan = ChangePlan()
        plan.files_put["/etc/a.txt"] = b"expected\n"
        # 先写入不同内容
        p2 = ChangePlan()
        p2.files_put["/etc/a.txt"] = b"other\n"
        r = execute(self.img, 0, self._size(), p2, TOOLS, os.path.join(self.dir, "w2"))
        self.assertTrue(r.ok, r.warnings)
        from imgtool.image import open_image
        li = open_image(self.img)
        try:
            fails = verify_slice(plan, li.ext4)   # plan 期望 expected, 实际 other
        finally:
            li.close()
        self.assertTrue(any("内容" in f or "不符" in f for f in fails), fails)

    def test_append_presence_checked(self):
        # 写入原文件
        p0 = ChangePlan()
        p0.files_put["/etc/g.txt"] = b"root:x:0:\n"
        execute(self.img, 0, self._size(), p0, TOOLS, os.path.join(self.dir, "w0"))
        # 追加计划: apply 后应通过
        p1 = ChangePlan()
        p1.files_append["/etc/g.txt"] = b"admin:x:1000:\n"
        from imgtool.image import open_image
        li = open_image(self.img)
        try:
            fails0 = verify_slice(p1, li.ext4)   # 未 apply → 应报缺失
        finally:
            li.close()
        self.assertTrue(fails0)
        r = execute(self.img, 0, self._size(), p1, TOOLS, os.path.join(self.dir, "w1"))
        self.assertTrue(r.ok, r.warnings)
        li = open_image(self.img)
        try:
            fails = verify_slice(p1, li.ext4)
        finally:
            li.close()
        self.assertEqual(fails, [])

    def test_symlink_and_dir_checked(self):
        plan = ChangePlan()
        plan.dirs_mkdir = ["/opt/x"]
        plan.symlinks["/opt/x/link"] = "/somewhere/target"
        r = execute(self.img, 0, self._size(), plan, TOOLS, os.path.join(self.dir, "w3"))
        self.assertTrue(r.ok, r.warnings)
        from imgtool.image import open_image
        li = open_image(self.img)
        try:
            fails = verify_slice(plan, li.ext4)
        finally:
            li.close()
        self.assertEqual(fails, [])
        # 未创建的链接应被抓出
        p2 = ChangePlan()
        p2.symlinks["/opt/x/missing-link"] = "/t"
        li = open_image(self.img)
        try:
            fails2 = verify_slice(p2, li.ext4)
        finally:
            li.close()
        self.assertTrue(any("链接" in f for f in fails2), fails2)

    def test_ko_payload_checked(self):
        ko_local = os.path.join(self.dir, "fake.ko")
        with open(ko_local, "wb") as f:
            f.write(b"\x7fELF fake ko content" * 10)
        plan = ChangePlan()
        plan.dirs_mkdir = ["/lib/modules/9.9.9"]
        plan.ko_payloads = [("lib/modules/9.9.9/fake.ko", ko_local)]
        r = execute(self.img, 0, self._size(), plan, TOOLS, os.path.join(self.dir, "w4"))
        self.assertTrue(r.ok, r.warnings)
        from imgtool.image import open_image
        li = open_image(self.img)
        try:
            fails = verify_slice(plan, li.ext4)
        finally:
            li.close()
        self.assertEqual(fails, [])


if __name__ == "__main__":
    unittest.main()
