"""挖矿部署: miners/ 扫描 + start.sh/看门狗/开机自启生成.

RED: 先写测试.
- scan_mining_dir: ELF 识别 (跳过 .so/lib), 已知矿工类型
- build_mining_plan: start.sh 变量模板 (钱包/矿池/$(hostname) 矿工名),
  看门狗循环脚本, systemd network-online 依赖, 未知模板告警
- 校验: 矿池/钱包必填无空格; GPU 未勾选驱动告警
"""
import os
import shutil
import tempfile
import unittest

from imgtool.inspect import SystemInfo
from imgtool.diskopt import autostart_at_boot
from imgtool.mining import (build_mining_plan, scan_mining_dir,
                            start_script_body)


def _info(**kw):
    base = dict(distro_id="debian", init="systemd")
    base.update(kw)
    return SystemInfo(**base)


def _elf(head: bytes = b"") -> bytes:
    # ELF 头: magic + e_type=2(ET_EXEC) + e_machine=0x3E(x86_64) @16/@18
    b = bytearray(64)
    b[0:4] = b"\x7fELF"
    b[16:18] = (2).to_bytes(2, "little")
    b[18:20] = (0x3E).to_bytes(2, "little")
    return bytes(b) + head


class TestScan(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="imgtool-miners-")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_subdir_known_miners(self):
        d = os.path.join(self.dir, "t-rex")
        os.makedirs(d)
        with open(os.path.join(d, "t-rex"), "wb") as f:
            f.write(_elf(b"miner"))
        with open(os.path.join(d, "libcuda.so.1"), "wb") as f:
            f.write(_elf())          # .so 不算矿工
        bins = scan_mining_dir(self.dir)
        self.assertEqual(len(bins), 1)
        b = bins[0]
        self.assertEqual(b.name, "t-rex")
        self.assertEqual(b.kind, "trex")
        self.assertEqual(b.subdir, "t-rex")

    def test_flat_and_unknown(self):
        with open(os.path.join(self.dir, "mysteryminer"), "wb") as f:
            f.write(_elf())
        # 非 ELF 不列
        with open(os.path.join(self.dir, "readme.txt"), "w") as f:
            f.write("hi")
        bins = scan_mining_dir(self.dir)
        self.assertEqual(len(bins), 1)
        self.assertEqual(bins[0].kind, "unknown")
        self.assertEqual(bins[0].subdir, "")

    def test_missing_folder(self):
        self.assertEqual(scan_mining_dir(os.path.join(self.dir, "nope")), [])


class TestStartScript(unittest.TestCase):
    def test_trex_body(self):
        body = start_script_body(
            pool="stratum+tcp://rvn.2miners.com:6060", wallet="WALLET123",
            algo="kawpow", worker="", template="trex",
            destdir="/opt/miner/t-rex", binname="t-rex")
        self.assertIn("POOL='stratum+tcp://rvn.2miners.com:6060'", body)
        self.assertIn("WALLET='WALLET123'", body)
        self.assertIn('WORKER="$(hostname)"', body)     # 默认用设备名
        self.assertIn("$WALLET.$WORKER", body)
        self.assertIn('ALGO=\'kawpow\'', body)
        self.assertIn('cd "/opt/miner/t-rex"', body)
        self.assertIn('exec ./t-rex', body)
        self.assertIn('-a "$ALGO"', body)
        self.assertIn('-o "$POOL"', body)
        self.assertIn('-u "$MUSER"', body)

    def test_fixed_worker(self):
        body = start_script_body(
            pool="p:1", wallet="W", algo="a", worker="rig-01",
            template="trex", destdir="/opt/miner/x", binname="x")
        self.assertIn("WORKER='rig-01'", body)
        self.assertNotIn('WORKER="$(hostname)"', body)

    def test_all_known_templates(self):
        for kind, marker in (("trex", "-a"), ("lolminer", "--algo"),
                             ("nbminer", "-o"), ("gminer", "-a"),
                             ("xmrig", "-o")):
            body = start_script_body(pool="p:1", wallet="W", algo="a",
                                     worker="", template=kind,
                                     destdir="/d", binname="m")
            self.assertIn(marker, body, kind)
            self.assertIn("exec ./m", body, kind)

    def test_unknown_template_warns_in_body(self):
        body = start_script_body(pool="p:1", wallet="W", algo="a",
                                 worker="", template="unknown",
                                 destdir="/d", binname="m")
        self.assertIn("请编辑本文件", body)


class TestMiningPlan(unittest.TestCase):
    FILES = {"/opt/miner/t-rex/t-rex": _elf(b"bin")}

    def _plan(self, **kw):
        args = dict(
            miner_files=dict(self.FILES), bin_dest="/opt/miner/t-rex/t-rex",
            destdir="/opt/miner/t-rex", pool="stratum+tcp://rvn.2miners.com:6060",
            wallet="WALLET123", algo="kawpow", worker="", template="trex",
            watchdog=True, has_gpu=True)
        args.update(kw)
        return build_mining_plan(_info(), **args)

    def test_files_start_watchdog(self):
        plan = self._plan()
        self.assertEqual(plan.files_put["/opt/miner/t-rex/t-rex"],
                         self.FILES["/opt/miner/t-rex/t-rex"])
        start = plan.files_put["/opt/miner/t-rex/start.sh"].decode()
        self.assertIn("stratum+tcp", start)
        # systemd 镜像 → 完整版看门狗 (实机布局 /usr/local/sbin, 2026-12 矿队同款)
        wd = plan.files_put["/usr/local/sbin/imgtool-miner-watchdog"].decode()
        self.assertIn("while true; do", wd)
        # START 默认值必须被替换成本次部署的实际 start.sh 路径
        self.assertIn("START=${MINER_START:-/opt/miner/t-rex/start.sh}", wd)
        self.assertEqual(plan.chmod.get("/opt/miner/t-rex/start.sh"), 0o755)
        self.assertEqual(plan.chmod.get(
            "/usr/local/sbin/imgtool-miner-watchdog"), 0o755)

    def test_non_systemd_minimal_watchdog(self):
        # 非 systemd (OpenWrt/procd, 无 bash/journalctl) → 最小版循环, /usr/sbin
        plan = build_mining_plan(
            _info(distro_id="openwrt", init="procd"),
            miner_files=dict(self.FILES), bin_dest="/opt/miner/t-rex/t-rex",
            destdir="/opt/miner/t-rex", pool="p:1", wallet="W",
            algo="a", worker="", template="trex", watchdog=True,
            has_gpu=True)
        wd = plan.files_put["/usr/sbin/imgtool-miner-watchdog"].decode()
        self.assertIn("while :; do", wd)
        self.assertIn("sleep 15", wd)
        self.assertIn("/opt/miner/t-rex/start.sh", wd)
        self.assertNotIn("/usr/local/sbin/imgtool-miner-watchdog",
                         plan.files_put)

    def test_systemd_unit_network_online(self):
        plan = self._plan()
        unit = plan.files_put["/etc/systemd/system/imgtool-minerd.service"]
        body = unit.decode()
        self.assertIn("network-online.target", body)
        self.assertIn("/usr/local/sbin/imgtool-miner-watchdog", body)  # 看门狗在跑
        self.assertIn("WantedBy=multi-user.target", body)
        self.assertEqual(plan.symlinks.get(
            "/etc/systemd/system/multi-user.target.wants/imgtool-minerd.service"),
            "/etc/systemd/system/imgtool-minerd.service")

    def test_no_watchdog_runs_start_directly(self):
        plan = self._plan(watchdog=False)
        self.assertNotIn("/usr/sbin/imgtool-miner-watchdog", plan.files_put)
        body = plan.files_put["/etc/systemd/system/imgtool-minerd.service"].decode()
        self.assertIn("/opt/miner/t-rex/start.sh", body)
        self.assertNotIn("imgtool-miner-watchdog", body)

    def test_procd_activation(self):
        plan = self._plan(info=_info(distro_id="openwrt", init="procd")) \
            if False else None
        plan = build_mining_plan(
            _info(distro_id="openwrt", init="procd"),
            miner_files=dict(self.FILES), bin_dest="/opt/miner/t-rex/t-rex",
            destdir="/opt/miner/t-rex", pool="p:1", wallet="W",
            algo="a", worker="", template="trex", watchdog=True,
            has_gpu=True)
        self.assertIn("/etc/init.d/imgtool-minerd", plan.files_put)
        self.assertEqual(plan.symlinks.get("/etc/rc.d/S99imgtool-minerd"),
                         "../init.d/imgtool-minerd")

    def test_validation(self):
        with self.assertRaises(ValueError):
            self._plan(pool="")
        with self.assertRaises(ValueError):
            self._plan(wallet="")
        with self.assertRaises(ValueError):
            self._plan(pool="stratum tcp 123")     # 空格
        with self.assertRaises(ValueError):
            self._plan(wallet="abc def")

    def test_warnings(self):
        plan = self._plan(template="unknown")
        self.assertTrue(any("模板" in w for w in plan.warnings), plan.warnings)
        plan = self._plan(has_gpu=False)
        self.assertTrue(any("NVIDIA" in w for w in plan.warnings),
                        plan.warnings)
        plan = self._plan(pool="rvn.2miners.com:6060")
        self.assertTrue(any("stratum" in w for w in plan.warnings),
                        plan.warnings)


class TestAutostartAfter(unittest.TestCase):
    def test_unit_after_network_online(self):
        from imgtool.plan import ChangePlan
        plan = ChangePlan()
        autostart_at_boot(plan, _info(), script_path="/usr/sbin/x",
                          name="t1", unit_after="network-online.target",
                          unit_wants="network-online.target")
        body = plan.files_put["/etc/systemd/system/t1.service"].decode()
        self.assertIn("After=network-online.target", body)
        self.assertIn("Wants=network-online.target", body)

    def test_default_after_unchanged(self):
        from imgtool.plan import ChangePlan
        plan = ChangePlan()
        autostart_at_boot(plan, _info(), script_path="/usr/sbin/x",
                          name="t2")
        body = plan.files_put["/etc/systemd/system/t2.service"].decode()
        self.assertIn("After=local-fs.target", body)
        self.assertNotIn("Wants=network-online", body)


if __name__ == "__main__":
    unittest.main()
