"""首启自动扩容 + U盘寿命优化 (diskopt).

RED: 先写测试再实现 imgtool/diskopt.py
- 扩容脚本: dash 真实执行解析函数 + 无 /proc/mounts 时优雅退出
- build_expand_plan: systemd/procd/sysv/openrc 四种启用方式
- build_wear_plan: fstab 编辑 + journald volatile + apt 定时器屏蔽 + OpenWrt remount
"""
import os
import shutil
import subprocess
import unittest

from imgtool.diskopt import (EXPAND_SCRIPT, build_expand_plan,
                             build_wear_plan, fstab_wear_edits)
from imgtool.inspect import SystemInfo

import tempfile


def _write_script() -> str:
    """写入临时目录并返回目录 (sh 用相对路径 source, 避免 MSYS 路径转换问题)."""
    d = tempfile.mkdtemp(prefix="imgtool-sh-")
    path = os.path.join(d, "imgtool-expand.sh")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(EXPAND_SCRIPT)
    return d


def _sh(script: str, *args, cwd=None):
    """经 stdin 执行 (MSYS 会破坏 -c argv 中的引号, stdin 不受影响).

    stdin 代码里的 $1..$N 对应 args; $0 = sh.
    """
    sh = shutil.which("dash") or shutil.which("sh")
    if not sh:
        raise unittest.SkipTest("无 sh/dash")
    return subprocess.run([sh, "-s", *args], input=script,
                          capture_output=True, text=True, timeout=30, cwd=cwd)


def _info(**kw):
    base = dict(distro_id="debian", init="systemd")
    base.update(kw)
    return SystemInfo(**base)


class TestExpandScript(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = _write_script()
        cls.script = "./imgtool-expand.sh"

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def _parse(self, dev: str):
        return _sh('IMGTOOL_EXPAND_LIB=1 . "$1"; parse_rootdev "$2"',
                   self.script, dev, cwd=self.dir)

    def test_parse_common_names(self):
        for dev, want in (("sda2", "sda 2"), ("vda1", "vda 1"),
                          ("xvda3", "xvda 3"), ("mmcblk0p2", "mmcblk0 2"),
                          ("nvme0n1p3", "nvme0n1 3"), ("loop0p2", "loop0 2"),
                          ("hda10", "hda 10")):
            r = self._parse(dev)
            self.assertEqual(r.returncode, 0, f"{dev}: {r.stderr}")
            self.assertEqual(r.stdout.strip(), want, dev)

    def test_parse_rejects_bad(self):
        for dev in ("sda", "abc", "", "sdaX", "/dev/"):
            r = self._parse(dev)
            self.assertNotEqual(r.returncode, 0, f"{dev} 应解析失败")

    def test_main_graceful_without_procfs(self):
        # Windows 无 /proc/mounts → main 优雅退出 0 (不影响启动的承诺)
        r = _sh('"$1"', self.script, cwd=self.dir)
        self.assertEqual(r.returncode, 0, r.stderr)


class TestExpandPlan(unittest.TestCase):
    def test_systemd_unit_and_script(self):
        plan = build_expand_plan(_info(init="systemd"))
        script = "/usr/sbin/imgtool-expand"
        self.assertIn(script, plan.files_put)
        body = plan.files_put[script].decode()
        for kw in ("growpart", "sfdisk", "parted", "resize2fs",
                   "/proc/mounts", "parse_rootdev", "exit 0"):
            self.assertIn(kw, body)
        self.assertEqual(plan.chmod.get(script), 0o755)
        unit = "/etc/systemd/system/imgtool-expand.service"
        self.assertIn(unit, plan.files_put)
        ubody = plan.files_put[unit].decode()
        self.assertIn("[Install]", ubody)
        self.assertIn("WantedBy=multi-user.target", ubody)
        self.assertIn("ExecStart=/usr/sbin/imgtool-expand", ubody)
        self.assertEqual(plan.symlinks.get(
            "/etc/systemd/system/multi-user.target.wants/imgtool-expand.service"),
            unit)

    def test_procd_init_and_rcd(self):
        plan = build_expand_plan(
            _info(distro_id="openwrt", init="procd"))
        init = "/etc/init.d/imgtool-expand"
        self.assertIn(init, plan.files_put)
        body = plan.files_put[init].decode()
        self.assertIn("/etc/rc.common", body)
        self.assertIn("START=99", body)
        self.assertEqual(plan.chmod.get(init), 0o755)
        self.assertEqual(plan.symlinks.get("/etc/rc.d/S99imgtool-expand"),
                         "../init.d/imgtool-expand")

    def test_sysv_lsb_and_rc2d(self):
        plan = build_expand_plan(_info(init="sysv"))
        init = "/etc/init.d/imgtool-expand"
        self.assertIn(init, plan.files_put)
        self.assertIn("BEGIN INIT INFO", plan.files_put[init].decode())
        self.assertEqual(plan.symlinks.get("/etc/rc2.d/S99imgtool-expand"),
                         "../init.d/imgtool-expand")

    def test_openrc_runlevel(self):
        plan = build_expand_plan(_info(init="openrc", distro_id="alpine"))
        init = "/etc/init.d/imgtool-expand"
        self.assertIn(init, plan.files_put)
        self.assertIn("openrc-run", plan.files_put[init].decode())
        self.assertEqual(plan.symlinks.get("/etc/runlevels/default/imgtool-expand"),
                         init)

    def test_unknown_init_warns(self):
        plan = build_expand_plan(_info(init="unknown"))
        self.assertIn("/usr/sbin/imgtool-expand", plan.files_put)
        self.assertTrue(any("init" in w for w in plan.warnings), plan.warnings)

    def test_openwrt_tools_warning(self):
        plan = build_expand_plan(_info(distro_id="openwrt", init="procd"))
        self.assertTrue(any("工具" in w for w in plan.warnings), plan.warnings)


class TestFstabEdits(unittest.TestCase):
    ROOT = ("/dev/sda1 / ext4 defaults,relatime 0 1\n"
            "UUID=swap none swap sw 0 0\n")

    def test_noatime_and_swap_off(self):
        out, notes = fstab_wear_edits(self.ROOT)
        root_line = [l for l in out.splitlines() if l.split()[1:2] == ["/"]][0]
        self.assertIn("noatime", root_line)
        swap_line = [l for l in out.splitlines() if "swap" in l][0]
        self.assertTrue(swap_line.lstrip().startswith("#"), swap_line)
        self.assertTrue(any("noatime" in n for n in notes))

    def test_tmpfs_lines_added(self):
        """/tmp 挂 tmpfs (1G, 够驱动解包); /var/log 刻意保持落盘。

        原实现给 /var/log 也挂 32M tmpfs —— 日志进内存, 断电后查不到死机原因,
        与"可诊断"目标冲突, 已改为不挂。
        """
        out, notes = fstab_wear_edits(self.ROOT)
        self.assertIn("tmpfs /tmp ", out)
        self.assertIn("size=1024M", out)
        self.assertNotIn("tmpfs /var/log ", out)
        self.assertTrue(any("/var/log" in n for n in notes))

    def test_existing_small_tmp_is_upgraded(self):
        """已有 /tmp tmpfs 但太小 → 提到 1024M (不能"放着坏的不改")."""
        text = self.ROOT + "tmpfs /tmp tmpfs defaults,size=64M 0 0\n"
        out, notes = fstab_wear_edits(text)
        self.assertIn("size=1024M", out)
        self.assertNotIn("size=64M", out)
        self.assertTrue(any("提到 1024M" in n for n in notes))

    def test_existing_var_log_tmpfs_removed(self):
        """已有 /var/log tmpfs → 注释掉 (日志必须落盘)."""
        text = self.ROOT + "tmpfs /var/log tmpfs defaults,size=32M 0 0\n"
        out, notes = fstab_wear_edits(text)
        self.assertNotIn("\ntmpfs /var/log ", "\n" + out)
        self.assertTrue(any("取消 /var/log tmpfs" in n for n in notes))

    def test_tmpfs_not_duplicated(self):
        text = self.ROOT + "tmpfs /tmp tmpfs defaults,size=16M 0 0\n"
        out, notes = fstab_wear_edits(text)
        self.assertEqual(out.count(" /tmp "), 1)
        self.assertTrue(any("/tmp" in n for n in notes))

    def test_existing_noatime_noted(self):
        """已有 noatime → 记说明; 但过小的 /tmp 和 /var/log tmpfs 会被修正。"""
        text = ("/dev/sda1 / ext4 defaults,noatime 0 1\n"
                "tmpfs /tmp tmpfs defaults,size=16M 0 0\n"
                "tmpfs /var/log tmpfs defaults,size=8M 0 0\n")
        out, notes = fstab_wear_edits(text)
        self.assertTrue(any("noatime" in n for n in notes))
        # noatime 本身不再重复添加
        self.assertEqual(out.count("noatime"), 1)
        # 过小的 /tmp 被提到 1G; /var/log tmpfs 被取消 (日志需落盘)
        self.assertIn("size=1024M", out)
        self.assertNotIn("\ntmpfs /var/log ", "\n" + out)

    def test_swap_only_commented_once(self):
        out, _ = fstab_wear_edits(self.ROOT)
        self.assertNotIn("\n# # ", "\n" + out)


class TestWearPlanSystemd(unittest.TestCase):
    """journald 走向: 由 Storage=volatile 改为 persisted+capped。

    volatile 会把内核日志只放内存 —— 矿机断电/死机后"上次为什么挂"就查不到,
    与崩溃取证目标冲突。改为持久化 + 96MB 上限 (U盘写入可接受)。
    """

    def test_journald_persistent_replaces(self):
        plan = build_wear_plan(_info(), files={
            "/etc/systemd/journald.conf": b"[Journal]\n#Storage=auto\n"})
        out = plan.files_put["/etc/systemd/journald.conf"].decode()
        self.assertIn("Storage=persistent", out)
        self.assertIn("SystemMaxUse=96M", out)
        self.assertNotIn("Storage=volatile", out)
        self.assertNotIn("#Storage=auto", out)

    def test_journald_appends_when_missing(self):
        plan = build_wear_plan(_info(), files={
            "/etc/systemd/journald.conf": b"[Journal]\n#RateLimitBurst=10000\n"})
        out = plan.files_put["/etc/systemd/journald.conf"].decode()
        self.assertIn("Storage=persistent", out)
        self.assertIn("SystemMaxUse=96M", out)
        self.assertIn("RateLimitBurst", out)

    def test_apt_timer_masks(self):
        files = {"/lib/systemd/system/apt-daily.timer": b"[Timer]\n",
                 "/lib/systemd/system/apt-daily-upgrade.timer": b"[Timer]\n"}
        plan = build_wear_plan(_info(), files=files)
        self.assertEqual(plan.symlinks.get("/etc/systemd/system/apt-daily.timer"),
                         "/dev/null")
        self.assertEqual(plan.symlinks.get(
            "/etc/systemd/system/apt-daily-upgrade.timer"), "/dev/null")

    def test_no_apt_units_no_masks(self):
        plan = build_wear_plan(_info(), files={})
        masks = [k for k, v in plan.symlinks.items() if v == "/dev/null"]
        self.assertEqual(masks, [])

    def test_fstab_included(self):
        plan = build_wear_plan(_info(), files={
            "/etc/fstab": b"/dev/sda1 / ext4 defaults 0 1\n"})
        out = plan.files_put["/etc/fstab"].decode()
        self.assertIn("noatime", out)

    def test_missing_fstab_warned(self):
        plan = build_wear_plan(_info(), files={})
        self.assertTrue(any("fstab" in w for w in plan.warnings), plan.warnings)


class TestWearPlanOpenWrt(unittest.TestCase):
    def test_uci_defaults_remount(self):
        plan = build_wear_plan(
            _info(distro_id="openwrt", init="procd"), files={})
        path = "/etc/uci-defaults/99-imgtool-wear"
        self.assertIn(path, plan.files_put)
        body = plan.files_put[path].decode()
        self.assertIn("mount -o remount,noatime /", body)
        self.assertIn("/overlay", body)
        self.assertTrue(body.rstrip().endswith("exit 0"))
        self.assertEqual(plan.chmod.get(path), 0o755)
        # logd 内存日志的说明
        self.assertTrue(any("logd" in n or "内存" in n for n in plan.skipped),
                        plan.skipped)

    def test_openwrt_skips_fstab_edits(self):
        # OpenWrt 挂载由 block-mount/UCI 管理, 不动 /etc/fstab (防 mount -a 双挂载)
        plan = build_wear_plan(
            _info(distro_id="openwrt", init="procd"),
            files={"/etc/fstab": b"/dev/sda1 / ext4 defaults 0 1\n"})
        self.assertNotIn("/etc/fstab", plan.files_put)
        self.assertTrue(any("fstab" in n for n in plan.skipped), plan.skipped)

    def test_no_fstab_warning_on_openwrt(self):
        plan = build_wear_plan(
            _info(distro_id="openwrt", init="procd"), files={})
        self.assertFalse(any("fstab" in w for w in plan.warnings), plan.warnings)


class TestPercentScript(unittest.TestCase):
    """扩容百分比: read_pct 配置解析 + grow_sizes 目标计算 (dash 实测)."""

    @classmethod
    def setUpClass(cls):
        cls.dir = _write_script()
        cls.script = "./imgtool-expand.sh"

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def _run(self, code: str):
        # 加库模式守卫: 否则 source 时 main 会直接 exit
        return _sh("IMGTOOL_EXPAND_LIB=1 " + code, self.script, cwd=self.dir)

    def _pct(self, content: str | None) -> str:
        path = os.path.join(self.dir, "imgtool-expand.conf")
        if content is None:
            if os.path.exists(path):
                os.remove(path)
        else:
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(content)
        r = self._run('. "$1"; read_pct ./imgtool-expand.conf')
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_read_pct_defaults_100(self):
        self.assertEqual(self._pct(None), "100")

    def test_read_pct_valid(self):
        self.assertEqual(self._pct("PERCENT=50\n"), "50")
        self.assertEqual(self._pct("PERCENT=100\n# x\n"), "100")
        self.assertEqual(self._pct("other=1\nPERCENT=1\n"), "1")

    def test_read_pct_invalid_falls_back(self):
        for bad in ("PERCENT=0\n", "PERCENT=300\n", "PERCENT=abc\n",
                    "PERCENT=-5\n", "=\n"):
            self.assertEqual(self._pct(bad), "100", bad)

    def test_grow_sizes_full(self):
        r = self._run('. "$1"; grow_sizes 100000 1000 5000 100')
        self.assertEqual(r.returncode, 0, r.stderr)
        gap, ts, te = r.stdout.split()
        self.assertEqual(int(gap), 100000 - 1000 - 5000)
        self.assertEqual(int(ts), 5000 + int(gap))      # 100% = 用尽剩余
        self.assertEqual(int(te), 1000 + int(ts) - 1)

    def test_grow_sizes_half(self):
        r = self._run('. "$1"; grow_sizes 100000 1000 5000 50')
        gap, ts, te = r.stdout.split()
        self.assertEqual(int(ts), 5000 + int(gap) // 2)

    def test_grow_sizes_gap_too_small(self):
        r = self._run('. "$1"; grow_sizes 6000 1000 4900 50')
        self.assertEqual(r.stdout.strip(), "0 0 0")

    def test_grow_sizes_min_one_sector(self):
        # gap 很小但 >=2048, 1% 可能算出 0 扇区 → 至少扩 1
        r = self._run('. "$1"; grow_sizes 204800 1000 100000 1')
        gap, ts, te = r.stdout.split()
        self.assertGreater(int(ts), 100000)


class TestExpandPlanPercent(unittest.TestCase):
    def test_conf_written_when_not_100(self):
        plan = build_expand_plan(_info(init="systemd"), percent=50)
        conf = "/etc/imgtool-expand.conf"
        self.assertIn(conf, plan.files_put)
        self.assertEqual(plan.files_put[conf].decode(), "PERCENT=50\n")

    def test_no_conf_at_100(self):
        plan = build_expand_plan(_info(init="systemd"), percent=100)
        self.assertNotIn("/etc/imgtool-expand.conf", plan.files_put)

    def test_script_contains_percent_logic(self):
        plan = build_expand_plan(_info(init="systemd"), percent=30)
        body = plan.files_put["/usr/sbin/imgtool-expand"].decode()
        self.assertIn("read_pct", body)
        self.assertIn("grow_sizes", body)
        self.assertIn("imgtool-expand.done", body)

    def test_invalid_percent_rejected(self):
        for bad in (0, <IP>, -1, "50"):
            with self.assertRaises(ValueError, msg=str(bad)):
                build_expand_plan(_info(init="systemd"), percent=bad)


class TestExpandEndToEndMarkers(unittest.TestCase):
    """脚本内容质量: 优雅降级与幂等关键词."""

    def test_script_quality_markers(self):
        for kw in ("IMGTOOL_EXPAND_LIB", "imgtool-expand.log", "skip",
                   "已到盘尾", "growpart"):
            self.assertIn(kw, EXPAND_SCRIPT)


if __name__ == "__main__":
    unittest.main()
