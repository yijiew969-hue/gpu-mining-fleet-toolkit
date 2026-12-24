"""apply: 把 ChangePlan 编译成 debugfs 脚本并执行 + e2fsck 验证.

两段式设计:
  build_debugfs_script(plan, host_tmp_dir) -> (script_text, local_files)
      纯函数: 把文件变更翻译成 debugfs 命令序列 (可单测)
  execute(image_path, rootfs_offset, script, ...) -> ApplyResult
      执行 debugfs -w, 再 e2fsck -fn 验证, 需要真实工具
"""
import unittest

from imgtool.plan import ChangePlan
from imgtool.apply import build_debugfs_script


def _plan_basic() -> ChangePlan:
    p = ChangePlan()
    p.dirs_mkdir = ["/home/admin"]
    p.files_put["/etc/sudoers.d/90-admin"] = b"admin ALL=(ALL) NOPASSWD:ALL\n"
    p.chmod["/etc/sudoers.d/90-admin"] = 0o440
    p.files_append["/etc/passwd"] = b"\nadmin:x:1000:1000:admin:/home/admin:/bin/bash\n"
    p.symlinks["/etc/systemd/system/multi-user.target.wants/ssh.service"] = \
        "/lib/systemd/system/ssh.service"
    return p


BASIC_EXISTING = {"/etc/passwd": b"root:x:0:0:root:/root:/bin/bash\n"}


class TestBuildScript(unittest.TestCase):
    def test_script_contains_all_ops(self):
        script, local = build_debugfs_script(_plan_basic(), host_tmp="C:/tmp/imgtool",
                                             existing=BASIC_EXISTING)
        # mkdir
        self.assertIn("mkdir /home/admin", script)
        # 文件写入 (host 临时文件 + cd 到父目录 + 相对名)
        self.assertIn("write ", script)
        self.assertIn("cd /etc/sudoers.d", script)
        self.assertIn("write C:/tmp/imgtool\\etc__sudoers.d__90-admin 90-admin", script)
        # 权限 (相对名 + 含类型位的八进制 mode, 实证格式)
        self.assertIn("set_inode_field 90-admin mode 0100440", script)
        # append: cd 到父目录 + 先 rm 再 write (实证: write 目标名不能含 /)
        self.assertIn("cd /etc", script)
        self.assertIn("rm passwd", script)
        self.assertIn("write ", script)
        # symlink
        self.assertIn("/etc/systemd/system/multi-user.target.wants/ssh.service", script)

    def test_local_files_created_mapping(self):
        script, local = build_debugfs_script(_plan_basic(), host_tmp="C:/tmp/imgtool",
                                             existing=BASIC_EXISTING)
        # local: 镜像内路径 -> 宿主机文件路径
        self.assertIn("/etc/sudoers.d/90-admin", local)
        self.assertTrue(local["/etc/sudoers.d/90-admin"].startswith("C:/tmp/imgtool"))
        self.assertTrue(local["/etc/passwd"].endswith(".passwd") or
                        "passwd" in local["/etc/passwd"])

    def test_append_reads_existing_provided_content(self):
        p = ChangePlan()
        p.files_append["/etc/group"] = b"admin:x:1000:\n"
        script, local = build_debugfs_script(
            p, host_tmp="C:/t", existing={"/etc/group": b"root:x:0:\n"})
        # 写回内容 = 原内容 + 追加
        self.assertIn("/etc/group", local)

    def test_symlink_command_order(self):
        p = ChangePlan()
        p.symlinks["/a/b/link"] = "/x/y/target"
        script, _ = build_debugfs_script(p, host_tmp="C:/t")
        line = [l for l in script.splitlines() if "/a/b/link" in l][0]
        # 两种已验证语法之一: symlink <target> <link> 或 mode-hack
        self.assertTrue(line.strip().startswith("symlink")
                        or "write" in line or "set_inode_field" in line, line)

    def test_ko_payload_write(self):
        p = ChangePlan()
        p.ko_payloads = [("lib/modules/6.6.73/bnx2.ko", "C:/ko/bnx2.ko")]
        script, local = build_debugfs_script(p, host_tmp="C:/t")
        self.assertIn("cd /lib/modules/6.6.73", script)
        self.assertIn("write C:/ko/bnx2.ko bnx2.ko", script)
        self.assertEqual(local["/lib/modules/6.6.73/bnx2.ko"], "C:/ko/bnx2.ko")

    def test_modules_dep_append(self):
        p = ChangePlan()
        p.files_append["/lib/modules/6.6.73/modules.dep"] = b"bnx2.ko: \n"
        script, local = build_debugfs_script(
            p, host_tmp="C:/t",
            existing={"/lib/modules/6.6.73/modules.dep": b"old.ko: \n"})
        self.assertIn("cd /lib/modules/6.6.73", script)
        self.assertIn("rm modules.dep", script)

    def test_missing_existing_for_append_raises(self):
        p = ChangePlan()
        p.files_append["/etc/passwd"] = b"x"
        with self.assertRaises(ValueError):
            build_debugfs_script(p, host_tmp="C:/t", existing=None)

    def test_modules_meta_merged_into_append_when_dep_exists(self):
        """plan.modules_dep/alias 应在执行前并入 files_append (或 files_put 若不存在)"""
        from imgtool.apply import attach_modules_meta
        p = ChangePlan()
        p.modules_dep = ["bnx2.ko: ", "amd-xgbe.ko: stmmac.ko"]
        p.modules_alias = ["alias pci:v000010EC* r8169"]
        attach_modules_meta(p, kver="6.6.73",
                            existing={"/lib/modules/6.6.73/modules.dep": b"old.ko: \n",
                                      "/lib/modules/6.6.73/modules.alias": b"alias x y\n"})
        dep = p.files_append["/lib/modules/6.6.73/modules.dep"]
        self.assertEqual(dep, b"bnx2.ko: \namd-xgbe.ko: stmmac.ko\n")
        al = p.files_append["/lib/modules/6.6.73/modules.alias"]
        self.assertEqual(al, b"alias pci:v000010EC* r8169\n")

    def test_modules_meta_created_when_missing(self):
        from imgtool.apply import attach_modules_meta
        p = ChangePlan()
        p.modules_dep = ["new.ko: "]
        attach_modules_meta(p, kver="6.6.73", existing={})
        self.assertIn("/lib/modules/6.6.73/modules.dep", p.files_put)
        self.assertNotIn("/lib/modules/6.6.73/modules.dep", p.files_append)
        self.assertEqual(p.files_put["/lib/modules/6.6.73/modules.dep"], b"new.ko: \n")

    def test_modules_meta_noop_when_empty(self):
        from imgtool.apply import attach_modules_meta
        p = ChangePlan()
        attach_modules_meta(p, kver="6.6.73", existing={})
        self.assertEqual(p.files_put, {})
        self.assertEqual(p.files_append, {})

    def test_paths_with_spaces_are_quoted(self):
        """Windows 路径/镜像内名含空格时须双引号 (实测 debugfs 全命令支持引号)"""
        import os, tempfile
        p = ChangePlan()
        p.dirs_mkdir = ["/dir with space"]
        p.files_put["/etc/odd name.conf"] = b"x\n"
        p.symlinks["/etc/link name"] = "/target/path x"
        p.ko_payloads = [("lib/modules/1.0/mod name.ko", "C:/ko dir/mod name.ko")]
        with tempfile.TemporaryDirectory() as ht:
            script, local = build_debugfs_script(
                p, host_tmp=ht,
                existing_dirs={"/etc"})
        self.assertIn('mkdir "/dir with space"', script)
        self.assertIn("cd /etc", script)            # 无空格不加引号 (保持可读)
        self.assertIn('"odd name.conf"', script)
        self.assertIn('symlink "/etc/link name" "/target/path x"', script)
        self.assertIn('"mod name.ko"', script)
        # 无空格路径不受影响 (保持可读)
        p2 = ChangePlan()
        p2.files_put["/etc/plain.conf"] = b"y\n"
        with tempfile.TemporaryDirectory() as ht:
            script2, _ = build_debugfs_script(p2, host_tmp=ht)
        self.assertIn("write ", script2)
        self.assertNotIn('"plain.conf"', script2)

    def test_no_double_slash_in_paths(self):
        script, _ = build_debugfs_script(_plan_basic(), host_tmp="C:/t",
                                         existing=BASIC_EXISTING)
        self.assertNotIn("//etc", script)
        # mkdir 父链: /etc 与 /etc/sudoers.d 都要有
        self.assertIn("mkdir /etc/sudoers.d", script)


if __name__ == "__main__":
    unittest.main()
