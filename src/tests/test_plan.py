"""变更计划: 把"加管理员/开SSH/加驱动"编译成文件级变更清单.

ChangePlan 字段:
  dirs_mkdir     新建目录 (镜像内绝对路径)
  files_put      覆盖/新建文件 {path: bytes}
  files_append   追加文件 {path: bytes}
  symlinks       符号链接 {path: target}
  chmod          权限 {path: 0o...}
  modules_dep    modules.dep 追加行 [str]
  modules_alias  modules.alias 追加行 [str]
  ko_payloads    新模块 [(镜像内相对路径, 本地文件路径)]
  warnings       给人看的提示 [str]
  skipped        跳过的动作及原因 [str]
"""
import re
import time
import unittest

from imgtool.crypt import sha512_crypt
from imgtool.inspect import SystemInfo, parse_passwd
from imgtool.plan import (build_account_plan, build_cloud_init_disable_plan,
                          build_ssh_plan, ChangePlan)

OSR_DEBIAN = 'ID=debian\nPRETTY_NAME="Debian GNU/Linux 12"\n'
PASSWD_DEBIAN = "root:x:0:0:root:/root:/bin/bash\nnobody:x:65534:65534:nobody:/nonexistent:/usr/sbin/nologin\n"
SHADOW_DEBIAN = "root:*:19000:0:99999:7:::\nnobody:*:19000:0:99999:7:::\n"
GROUP_DEBIAN = "root:x:0:\nsudo:x:27:\nnogroup:x:65534:\n"
PASSWD_OPENWRT = "root:x:0:0:root:/root:/bin/ash\n"
SHADOW_OPENWRT = "root:$1$xyz$abc:0:0:999999:7:::\n"


def debian_info(**kw):
    info = SystemInfo(distro_id="debian", init="systemd", ssh_server="openssh",
                      sshd_unit="ssh.service", has_sudo=True, sudo_group="sudo",
                      shell="/bin/bash", next_uid=1000, has_useradd=True)
    for k, v in kw.items():
        setattr(info, k, v)
    return info


class TestAccountPlan(unittest.TestCase):
    def test_new_user_creates_passwd_shadow_group(self):
        plan = build_account_plan(debian_info(), username="admin", password="S3cret!",
                                  files={"/etc/passwd": PASSWD_DEBIAN.encode(),
                                         "/etc/shadow": SHADOW_DEBIAN.encode(),
                                         "/etc/group": GROUP_DEBIAN.encode()})
        # passwd 行
        pw = plan.files_append["/etc/passwd"].decode()
        self.assertIn("admin:x:1000:1000:", pw)
        self.assertTrue(pw.endswith("\n"))
        # shadow 行: $6$ 哈希 + 合理天数
        sh = plan.files_append["/etc/shadow"].decode()
        line = [l for l in sh.strip().splitlines() if l.startswith("admin:")][0]
        fields = line.split(":")
        self.assertEqual(len(fields), 9)
        self.assertTrue(fields[1].startswith("$6$"), fields[1])
        days = int(fields[2])
        self.assertGreater(days, 20000)          # 2024 年后
        self.assertLess(days, 40000)
        # 哈希与明文对拍
        salt = fields[1].split("$")[2]
        self.assertEqual(fields[1], sha512_crypt("S3cret!", salt=salt, rounds=5000))
        # group
        gr = plan.files_append["/etc/group"].decode()
        self.assertIn("admin:x:1000:", gr)
        # 加入 sudo 组
        self.assertIn("sudo:x:27:admin", gr)

    def test_existing_group_members_appended_not_duplicated(self):
        group = "root:x:0:\nsudo:x:27:alice\n"
        plan = build_account_plan(debian_info(), username="admin", password="pw123456",
                                  files={"/etc/passwd": PASSWD_DEBIAN.encode(),
                                         "/etc/shadow": SHADOW_DEBIAN.encode(),
                                         "/etc/group": group.encode()})
        gr = plan.files_append["/etc/group"].decode()
        self.assertIn("sudo:x:27:alice,admin", gr)

    def test_sudoers_d_created_with_0440(self):
        plan = build_account_plan(debian_info(), username="admin", password="pw123456",
                                  files={"/etc/passwd": PASSWD_DEBIAN.encode(),
                                         "/etc/shadow": SHADOW_DEBIAN.encode(),
                                         "/etc/group": GROUP_DEBIAN.encode()})
        self.assertIn("/etc/sudoers.d/90-admin", plan.files_put)
        content = plan.files_put["/etc/sudoers.d/90-admin"].decode()
        self.assertIn("admin ALL=(ALL) NOPASSWD:ALL", content)
        self.assertEqual(plan.chmod["/etc/sudoers.d/90-admin"], 0o440)
        # home 目录
        self.assertIn("/home/admin", plan.dirs_mkdir)

    def test_no_sudo_no_sudoers_file(self):
        info = debian_info(has_sudo=False, sudo_group="", distro_id="openwrt")
        plan = build_account_plan(info, username="admin", password="pw123456",
                                  files={"/etc/passwd": PASSWD_OPENWRT.encode(),
                                         "/etc/shadow": SHADOW_OPENWRT.encode(),
                                         "/etc/group": b"root:x:0:\n"})
        self.assertFalse(any("/sudoers" in p for p in plan.files_put))
        # 无 sudo 时给出提示
        self.assertTrue(any("sudo" in w for w in plan.warnings))

    def test_openwrt_root_password_mode(self):
        info = debian_info(distro_id="openwrt", init="procd", has_sudo=False)
        plan = build_account_plan(info, username="", password="rootpw123",
                                  set_root_password=True,
                                  files={"/etc/shadow": SHADOW_OPENWRT.encode(),
                                         "/etc/passwd": PASSWD_OPENWRT.encode()})
        # root 行被替换, 不是追加
        sh = plan.files_put["/etc/shadow"].decode()
        root_line = [l for l in sh.strip().splitlines() if l.startswith("root:")][0]
        self.assertTrue(root_line.split(":")[1].startswith("$6$"))
        self.assertNotIn("admin:", sh)

    def test_duplicate_username_resets_password(self):
        """镜像已有同名用户 → 不再报错, 改为重置该用户密码 (用户/UID 保持原状)."""
        pw = PASSWD_DEBIAN + "admin:x:1000:1000::/home/admin:/bin/bash\n"
        sh = SHADOW_DEBIAN + "admin:$6$old$oldsalt$oldhash:19000:0:99999:7:::\n"
        plan = build_account_plan(debian_info(), username="admin", password="pw123456",
                                  files={"/etc/passwd": pw.encode(),
                                         "/etc/shadow": sh.encode(),
                                         "/etc/group": GROUP_DEBIAN.encode()})
        # 不新建用户 (passwd 不追加), 只改 shadow
        self.assertNotIn("/etc/passwd", plan.files_append)
        shadow_out = plan.files_put["/etc/shadow"].decode()
        self.assertIn("admin:$6$", shadow_out)          # 新哈希已写入
        self.assertNotIn("oldsalt", shadow_out)         # 旧哈希被替换
        self.assertTrue(any("已存在" in w for w in plan.warnings))
        self.assertIn("/etc/sudoers.d/90-imgtool-admin", plan.files_put)

    def test_uid_collision_picks_next(self):
        # next_uid 传 1000 但 passwd 里已占 (模拟信息未刷新)
        pw = PASSWD_DEBIAN + "alice:x:1000:1000::/home/alice:/bin/bash\n"
        plan = build_account_plan(debian_info(next_uid=1001), username="admin",
                                  password="pw123456",
                                  files={"/etc/passwd": pw.encode(),
                                         "/etc/shadow": SHADOW_DEBIAN.encode(),
                                         "/etc/group": GROUP_DEBIAN.encode()})
        self.assertIn("admin:x:1001:1001:", plan.files_append["/etc/passwd"].decode())

    def test_username_validation(self):
        # "root" 是已存在用户 → 现在走「重置密码」分支而非报错, 故不在非法名单
        for bad in ("", "a b", "-x", "x" * 33, "用户"):
            with self.assertRaises(ValueError):
                build_account_plan(debian_info(), username=bad, password="pw123456",
                                   files={"/etc/passwd": PASSWD_DEBIAN.encode(),
                                          "/etc/shadow": SHADOW_DEBIAN.encode(),
                                          "/etc/group": GROUP_DEBIAN.encode()})

    def test_weak_password_rejected(self):
        with self.assertRaises(ValueError):
            build_account_plan(debian_info(), username="admin", password="123",
                               files={"/etc/passwd": PASSWD_DEBIAN.encode(),
                                      "/etc/shadow": SHADOW_DEBIAN.encode(),
                                      "/etc/group": GROUP_DEBIAN.encode()})


class TestSSHPlan(unittest.TestCase):
    def test_systemd_enable_creates_wants_symlink(self):
        plan = build_ssh_plan(debian_info(), ssh_enabled=False,
                              ssh_unit="/lib/systemd/system/ssh.service")
        target = "/etc/systemd/system/multi-user.target.wants/ssh.service"
        self.assertEqual(plan.symlinks[target], "/lib/systemd/system/ssh.service")

    def test_already_enabled_skipped(self):
        plan = build_ssh_plan(debian_info(), ssh_enabled=True,
                              ssh_unit="/lib/systemd/system/ssh.service")
        self.assertEqual(plan.symlinks, {})
        self.assertTrue(any("已启用" in s for s in plan.skipped))

    def test_no_ssh_server_warns(self):
        plan = build_ssh_plan(debian_info(ssh_server=""), ssh_enabled=False, ssh_unit="")
        self.assertEqual(plan.symlinks, {})
        self.assertTrue(any("SSH" in w for w in plan.warnings))

    def test_password_auth_dropin(self):
        # sshd_config 含 PasswordAuthentication no → 放 drop-in 覆盖 (OpenSSH >=7.3 支持 sshd_config.d)
        # 文件名必须是 00- 前缀: sshd 是"第一个值生效"(与 systemd 相反),
        # 基础镜像常自带 10-lan.conf —— 用 90- 会被它静默盖掉。
        plan = build_ssh_plan(debian_info(), ssh_enabled=False,
                              ssh_unit="/lib/systemd/system/ssh.service",
                              ensure_password_auth=True,
                              sshd_config=b"PasswordAuthentication no\n")
        p = "/etc/ssh/sshd_config.d/00-imgtool.conf"
        self.assertIn(p, plan.files_put)
        self.assertIn(b"PasswordAuthentication yes", plan.files_put[p])
        self.assertEqual(plan.chmod[p], 0o644)

    def test_dropbear_openwrt_nothing_to_do(self):
        info = debian_info(distro_id="openwrt", init="procd", ssh_server="dropbear")
        plan = build_ssh_plan(info, ssh_enabled=True, ssh_unit="")
        self.assertEqual(plan.symlinks, {})
        self.assertTrue(any("dropbear" in s or "已启用" in s for s in plan.skipped))


class TestCloudInitDisable(unittest.TestCase):
    """禁用 cloud-init: 防止首启被云初始化改掉静态 IP / 主机名."""

    def test_systemd_masks_and_marks(self):
        info = debian_info(cloud_init=True)
        plan = build_cloud_init_disable_plan(info)
        # 官方禁用标记
        self.assertIn("/etc/cloud/cloud-init.disabled", plan.files_put)
        # 关掉网络/主机名管理
        cfgp = "/etc/cloud/cloud.cfg.d/99-imgtool-disable.cfg"
        self.assertIn(cfgp, plan.files_put)
        cfg = plan.files_put[cfgp].decode()
        self.assertIn("network: {config: disabled}", cfg)
        self.assertIn("preserve_hostname: true", cfg)
        # systemd: 单元 mask 成 /dev/null
        for unit in ("cloud-init.service", "cloud-init-local.service",
                     "cloud-config.service", "cloud-final.service"):
            self.assertEqual(plan.symlinks[f"/etc/systemd/system/{unit}"], "/dev/null")
        self.assertTrue(any("cloud-init" in w for w in plan.warnings))

    def test_openrc_removes_links(self):
        info = debian_info(init="openrc", cloud_init=True)
        plan = build_cloud_init_disable_plan(info)
        self.assertTrue(any("cloud-init" in p for p in plan.files_rm))

    def test_absent_cloudinit_is_noop(self):
        info = debian_info(cloud_init=False)
        plan = build_cloud_init_disable_plan(info)
        self.assertEqual(plan.files_put, {})
        self.assertEqual(plan.symlinks, {})
        self.assertTrue(plan.skipped)


if __name__ == "__main__":
    unittest.main()
