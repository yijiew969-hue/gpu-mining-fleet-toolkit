"""回归测试: drop-in 覆盖冲突 (工具曾经"只写文件、不管已有文件"导致的静默失效).

真实事故 (3070-10 查不到开机失败原因):
  1. journald  —— 工具只改 /etc/systemd/journald.conf, 而基础镜像自带
     journald.conf.d/volatile.conf (Storage=volatile), 按字母序**排在后面**
     → 覆盖 persistent → 日志照样每次重启全丢。
  2. grub      —— pci=realloc=on 只由首启脚本加, 而**第一次开机**正是需要它
     的时候 (8 卡枚举不出 MMIO) → 死循环。必须烘焙进镜像 grub.cfg。
  3. sshd      —— 用 90-imgtool.conf, 而 sshd 是"**第一个**值生效"(与 systemd
     相反), 基础镜像的 10-lan.conf 排在前面 → 我们的设置被静默盖掉。
  4. 通用对账  —— audit_dropin_order 必须能提前发现这类覆盖。
"""
import unittest

from imgtool.diskopt import build_wear_plan
from imgtool.gpu import MULTIGPU_KPARAM, _bake_grub_params
from imgtool.plan import ChangePlan, audit_dropin_order, build_ssh_plan


def _info(**kw):
    from imgtool.inspect import SystemInfo
    return SystemInfo(**kw)


# --------------------------------------------------------------- 1. journald
class TestJournaldDropin(unittest.TestCase):
    VOLATILE = b"[Journal]\nStorage=volatile\nRuntimeMaxUse=32M\n"

    def _plan(self, files):
        return build_wear_plan(_info(distro_id="debian", init="systemd"),
                               files=files)

    def test_volatile_dropin_is_neutralised(self):
        """已有 drop-in 里的 volatile 必须被改成 persistent, 否则覆盖主配置。"""
        files = {
            "/etc/systemd/journald.conf": b"[Journal]\n#Storage=auto\n",
            "/etc/systemd/journald.conf.d/volatile.conf": self.VOLATILE,
        }
        plan = self._plan(files)
        fixed = plan.files_put["/etc/systemd/journald.conf.d/volatile.conf"]
        self.assertNotIn(b"Storage=volatile", fixed)
        self.assertIn(b"Storage=persistent", fixed)

    def test_zz_dropin_always_written(self):
        """无论基础镜像有没有 drop-in, 都要放一个字母序最后的兜底。"""
        plan = self._plan({"/etc/systemd/journald.conf": b"[Journal]\n"})
        p = "/etc/systemd/journald.conf.d/zz-imgtool-persist.conf"
        self.assertIn(p, plan.files_put)
        self.assertIn(b"Storage=persistent", plan.files_put[p])

    def test_zz_sorts_last(self):
        """兜底文件名必须排在任何常见 drop-in 之后 (字母序)。"""
        for other in ("volatile.conf", "90-persist.conf", "syslog.conf",
                      "00-imgtool.conf"):
            self.assertGreater("zz-imgtool-persist.conf", other)

    def test_main_conf_still_set(self):
        plan = self._plan({"/etc/systemd/journald.conf": b"[Journal]\n#Storage=auto\n"})
        self.assertIn(b"Storage=persistent",
                      plan.files_put["/etc/systemd/journald.conf"])


# ------------------------------------------------------------------- 2. grub
class TestBakeGrub(unittest.TestCase):
    DEFAULT = b'GRUB_CMDLINE_LINUX_DEFAULT=""\nGRUB_TIMEOUT=5\n'
    # 真实 grub.cfg 是 "linux<TAB>/boot/vmlinuz..." —— 制表符, 不是空格!
    GRUB_CFG = (b"menuentry 'Debian' {\n"
                b"\tlinux\t/boot/vmlinuz-6.12 root=UUID=abc ro quiet\n"
                b"\tinitrd\t/boot/initrd.img\n"
                b"}\n")

    def test_default_grub_gets_params(self):
        plan = ChangePlan()
        _bake_grub_params(plan, self.DEFAULT, None)
        out = plan.files_put["/etc/default/grub"].decode()
        self.assertIn("pci=realloc=on", out)
        self.assertIn('GRUB_CMDLINE_LINUX_DEFAULT="' + MULTIGPU_KPARAM + '"', out)

    def test_grub_cfg_tab_separator(self):
        """关键: linux 行是制表符分隔 —— startswith("linux ") 会漏掉。"""
        plan = ChangePlan()
        _bake_grub_params(plan, None, self.GRUB_CFG)
        out = plan.files_put["/boot/grub/grub.cfg"].decode()
        self.assertIn("pci=realloc=on", out)
        # 追加在 root= 那一行, initrd 行不动
        self.assertNotIn("initrd\t/boot/initrd.img pci=", out)

    def test_idempotent(self):
        plan = ChangePlan()
        _bake_grub_params(plan, None, self.GRUB_CFG)
        once = plan.files_put["/boot/grub/grub.cfg"]
        plan2 = ChangePlan()
        _bake_grub_params(plan2, None, once)
        self.assertNotIn("/boot/grub/grub.cfg", plan2.files_put)  # 不再重复追加

    def test_existing_params_not_duplicated(self):
        plan = ChangePlan()
        _bake_grub_params(plan, b'GRUB_CMDLINE_LINUX_DEFAULT="pci=realloc=on"\n', None)
        self.assertNotIn("/etc/default/grub", plan.files_put)


# ------------------------------------------------------------------- 3. sshd
class TestSshdDropin(unittest.TestCase):
    CONF = b"Include /etc/ssh/sshd_config.d/*.conf\nPort 22\n"

    def _plan(self, conf):
        return build_ssh_plan(_info(ssh_server="openssh", init="systemd"),
                              ssh_enabled=True,
                              ssh_unit="/lib/systemd/system/ssh.service",
                              ensure_password_auth=True, sshd_config=conf)

    def test_uses_00_prefix_not_90(self):
        """sshd 是"第一个值生效" —— 必须用 00- 前缀排在基础镜像的 10- 前面。"""
        plan = self._plan(self.CONF)
        self.assertIn("/etc/ssh/sshd_config.d/00-imgtool.conf", plan.files_put)
        self.assertNotIn("/etc/ssh/sshd_config.d/90-imgtool.conf", plan.files_put)

    def test_00_sorts_before_base_image_10(self):
        self.assertLess("00-imgtool.conf", "10-lan.conf")

    def test_comments_pre_include_passwordauth(self):
        """主配置在 Include **之前**写的 PasswordAuthentication 会赢过 drop-in,
        必须注释掉。"""
        conf = b"PasswordAuthentication no\nInclude /etc/ssh/sshd_config.d/*.conf\n"
        plan = self._plan(conf)
        out = plan.files_put["/etc/ssh/sshd_config"].decode()
        self.assertIn("# imgtool:", out)
        self.assertNotIn("\nPasswordAuthentication no", out)

    def test_no_touch_when_already_yes(self):
        plan = self._plan(b"PasswordAuthentication yes\n" + self.CONF)
        self.assertNotIn("/etc/ssh/sshd_config.d/00-imgtool.conf", plan.files_put)


# --------------------------------------------------------- 4. 通用对账
class _Vol:
    """最小 ext4 桩: 只有 listdir。"""

    def __init__(self, dirs):
        self.dirs = dirs

    def listdir(self, p):
        if p not in self.dirs:
            raise FileNotFoundError(p)
        return self.dirs[p]


class TestAuditDropinOrder(unittest.TestCase):
    def test_detects_systemd_last_wins_conflict(self):
        plan = ChangePlan()
        plan.files_put["/etc/systemd/journald.conf.d/90-persist.conf"] = b"x"
        vol = _Vol({"/etc/systemd/journald.conf.d": ["volatile.conf"]})
        warns = audit_dropin_order(plan, vol)
        self.assertTrue(any("volatile.conf" in w for w in warns), warns)

    def test_detects_sshd_first_wins_conflict(self):
        """sshd 相反: 靠前者生效 → 10- 会盖掉 90-。"""
        plan = ChangePlan()
        plan.files_put["/etc/ssh/sshd_config.d/90-imgtool.conf"] = b"x"
        vol = _Vol({"/etc/ssh/sshd_config.d": ["10-lan.conf"]})
        warns = audit_dropin_order(plan, vol)
        self.assertTrue(any("10-lan.conf" in w for w in warns), warns)

    def test_00_prefix_has_no_conflict(self):
        plan = ChangePlan()
        plan.files_put["/etc/ssh/sshd_config.d/00-imgtool.conf"] = b"x"
        vol = _Vol({"/etc/ssh/sshd_config.d": ["10-lan.conf"]})
        self.assertEqual(audit_dropin_order(plan, vol), [])

    def test_missing_dir_is_not_an_error(self):
        plan = ChangePlan()
        plan.files_put["/etc/netplan/60-imgtool-static.yaml"] = b"x"
        self.assertEqual(audit_dropin_order(plan, _Vol({})), [])


if __name__ == "__main__":
    unittest.main()
