"""Windows 收集端 (lan-monitor/minermon.py) 与矿机代理的协议集成测试.

覆盖: 状态注册/日志落盘/指令队列/离线判定 + 真 HTTP 服务 + 真 agent --once
全链路 (代理 → HTTP → 收集端 → 指令回传 → 代理写覆盖文件).
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO, "lan-monitor"))

import minermon  # noqa: E402

AGENT = os.path.join(REPO, "src", "imgtool", "agent.py")


def run_agent(env_extra, timeout=30):
    env = dict(os.environ)
    env.update(env_extra)
    return subprocess.run([sys.executable, AGENT, "--once"],
                          capture_output=True, text=True,
                          timeout=timeout, env=env)


class TestMinerCore(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="minermon-core-")
        self.core = minermon.MinerCore(self.dir)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _report(self, **kw):
        base = {"name": "rig01", "ip": "192.168.2.11",
                "gpus": [{"index": 0, "name": "RTX 3070 Mobile", "temp": 62,
                          "core_mhz": 1395, "mem_mhz": 8501, "fan": 71,
                          "power": 110.5, "util": 99,
                          "bus_id": "0000:01:00.0", "slot": "1"}],
                "hashrate_hs": 4.5e7, "hashrate_str": "45.0 MH/s",
                "log": "start\naccepted 45.3 MH/s\n"}
        base.update(kw)
        return base

    def test_register_and_inventory(self):
        self.core.handle_report(self._report(), "10.0.0.9")
        rows = self.core.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "rig01")
        self.assertEqual(rows[0]["gpus"], 1)
        self.assertTrue(rows[0]["online"])
        gpu = self.core.gpu_rows("192.168.2.11")[0]
        self.assertEqual(gpu["bus_id"], "0000:01:00.0")
        self.assertEqual(gpu["slot"], "1")
        self.assertEqual(gpu["core_mhz"], 1395)

    def test_log_persisted_and_tailed(self):
        self.core.handle_report(self._report(log="a\nb\n"), "10.0.0.9")
        path = self.core.log_path("192.168.2.11")
        self.assertTrue(os.path.isfile(path))
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "a\nb\n")
        self.core.handle_report(self._report(log="c\n"), "10.0.0.9")
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "a\nb\nc\n")
        self.assertIn("c", self.core.tail("192.168.2.11"))

    def test_oc_command_roundtrip(self):
        self.core.handle_report(self._report(), "10.0.0.9")
        self.core.queue_oc("192.168.2.11", "1200", "8500", "130")
        resp = self.core.handle_report(self._report(), "10.0.0.9")
        cmd = resp["commands"][0]
        self.assertEqual(cmd["type"], "oc")
        self.assertEqual((cmd["core"], cmd["mem"], cmd["power"]),
                         ("1200", "8500", "130"))
        # 单卡覆盖/模式字段必须一并下发 (否则单卡超频发不出去)
        for k in ("gpu_core", "gpu_mem", "gpu_power",
                  "core_mode", "mem_mode", "power_mode"):
            self.assertIn(k, cmd)
        # 新语义: 状态包发一次并保留, 第二次重投后删除 (防响应丢失)
        resp2 = self.core.handle_report(self._report(), "10.0.0.9")
        self.assertEqual(len(resp2["commands"]), 1, "应重投一次")
        resp3 = self.core.handle_report(self._report(), "10.0.0.9")
        self.assertEqual(resp3["commands"], [])     # 之后不再下发

    def test_oc_validation(self):
        self.core.handle_report(self._report(), "10.0.0.9")
        with self.assertRaises(ValueError):
            self.core.queue_oc("192.168.2.11", "abc", "", "")
        with self.assertRaises(ValueError):
            self.core.queue_oc("192.168.2.11", "", "", "")   # 全空
        with self.assertRaises(ValueError):
            self.core.queue_oc("1.2.3.4", "1200", "", "")    # 未知矿机

    def test_offline_detection(self):
        self.core.handle_report(self._report(), "10.0.0.9")
        future = self.core.miners["192.168.2.11"]["last_seen"] + 999
        self.core.miners["192.168.2.11"]["last_seen"] -= 999
        rows = self.core.rows()
        self.assertFalse(rows[0]["online"])
        self.assertGreater(rows[0]["age"], 60)
        self.assertIsNotNone(future)


class TestServerAndAgent(unittest.TestCase):
    """真 HTTP 服务 + 真代理 --once 全链路."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix="minermon-it-")
        cls.core = minermon.MinerCore(os.path.join(cls.dir, "logs"))
        cls.srv = minermon.start_server(cls.core, host="127.0.0.1", port=0)
        cls.port = cls.srv.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def test_full_loop(self):
        # 矿工日志样本 (含算力行)
        mlog = os.path.join(self.dir, "miner.log").replace("\\", "/")
        with open(mlog, "w", encoding="utf-8", newline="\n") as f:
            f.write("pool connected\nworker accepted 45.3 MH/s\n")
        oc_conf = os.path.join(self.dir, "oc.conf").replace("\\", "/")
        env = {
            "IMGTOOL_AGENT_SERVER": "http://127.0.0.1:%d" % self.port,
            "IMGTOOL_MINER_LOG": mlog,
            "IMGTOOL_OC_CONF": oc_conf,
        }
        # 第一轮: 注册 + 算力/日志上报
        # 满载时 agent 的 HTTP POST 可能超时 (收集端线程被饿死) → 重试几轮
        mine = []
        for _ in range(5):
            r = run_agent(env)
            self.assertEqual(r.returncode, 0, r.stderr)
            rows = self.core.rows()
            mine = [x for x in rows if x["name"] == socket.gethostname()]
            if mine:
                break
            time.sleep(0.5)
        self.assertEqual(len(mine), 1, rows)
        mkey = mine[0]["key"]
        self.assertIn("45.3 MH/s", mine[0]["hashrate"])
        path = self.core.log_path(mkey)
        self.assertTrue(os.path.isfile(path), path)
        with open(path, encoding="utf-8") as f:
            self.assertIn("accepted 45.3 MH/s", f.read())
        # 第二轮: 按真实 key 下发超频 → 代理回传时消费并写覆盖文件
        self.core.queue_oc(mkey, "777", "9000", "120")
        # 满载时 agent 的 HTTP POST 可能超时 (收集端线程被饿死) → 重试几轮,
        # 但断言不变: 指令必须被消费, 且覆盖文件必须写对。
        r2 = None
        for _ in range(5):
            r2 = run_agent(env)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            if self.core.pending.get(mkey) in (None, []):
                break
            time.sleep(0.5)
        self.assertIn(self.core.pending.get(mkey), (None, []),
                      "重试 5 轮仍未消费指令\nstderr=%r" % (r2.stderr,))
        with open(oc_conf, encoding="utf-8") as f:
            body = f.read()
        self.assertIn("CORE=777", body)
        self.assertIn("MEM=9000", body)
        self.assertIn("POWER=120", body)

    def test_http_get_info(self):
        with urllib.request.urlopen(
                "http://127.0.0.1:%d/" % self.port, timeout=5) as resp:
            data = json.loads(resp.read().decode())
        self.assertEqual(data["ok"], 1)

    def test_agent_survives_bad_server(self):
        # 收集端不可达: 代理仍正常退出 (--once), 不崩溃
        env = {"IMGTOOL_AGENT_SERVER": "http://127.0.0.1:1",
               "IMGTOOL_MINER_LOG": os.path.join(self.dir, "none.log")}
        r = run_agent(env)
        self.assertEqual(r.returncode, 0, r.stderr)


class TestGuiSmoke(unittest.TestCase):
    """GUI 冒烟: 应用能启动并收上报.

    在**子进程**里跑 —— 同一个进程里存在两个 Tk 根时, 后建的那个会在
    after 回调里抛 "main thread is not in main loop"; 前面的 GUI 测试
    (test_gui / test_presets) 很难保证完全清理干净, 子进程最稳。
    """

    def test_app_boot_and_collect(self):
        import subprocess
        import sys
        inner = r'''
import json, os, sys, tempfile, urllib.request
sys.path.insert(0, r"__MONDIR__")
import minermon
d = tempfile.mkdtemp(prefix="minermon-gui-")
core = minermon.MinerCore(d)
app = minermon.App(core=core, port=0)
app.update()
port = app.srv.server_address[1]
body = json.dumps({"name": "smoke", "ip": "192.168.9.9", "gpus": [],
                   "hashrate_hs": None, "hashrate_str": "", "log": "hi\n"}).encode()
req = urllib.request.Request("http://127.0.0.1:%d/report" % port, data=body,
                             headers={"Content-Type": "application/json"})
with urllib.request.urlopen(req, timeout=10) as resp:
    assert resp.status == 200, resp.status
assert "192.168.9.9" in core.miners, list(core.miners)
app.destroy()
print("SMOKE-OK")
'''.replace("__MONDIR__",
               os.path.dirname(os.path.abspath(minermon.__file__)))
        r = subprocess.run([sys.executable, "-c", inner],
                           capture_output=True, text=True, timeout=90)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("SMOKE-OK", r.stdout)


class TestLogHealth(unittest.TestCase):
    """日志体检: 判断矿机良好 / 存疑 / 异常."""

    def _m(self, **kw):
        d = {"last_seen": time.time(),
             "gpus": [{"index": i, "temp": 65} for i in range(8)],
             "hashrate_hs": 2.5e14, "cpu_temp": 45,
             "mem_used_mb": 2000, "mem_total_mb": 3815,
             "alerts": [], "log": []}
        d.update(kw)
        return d

    def _a(self, m):
        return minermon.analyze_miner(m, list(m.get("log") or []))

    def test_healthy_is_good(self):
        m = self._m(log=["Total 250.0 TH/s accepted 3",
                         "[gpu-install] install OK: 8 GPU(s) detected"])
        r = self._a(m)
        self.assertEqual(r["level"], "good")
        self.assertEqual(r["reasons"], [])

    def test_xid_is_bad(self):
        r = self._a(self._m(log=["NVRM: Xid 79: GPU has fallen off the bus"]))
        self.assertEqual(r["level"], "bad")

    def test_cuda_zero_gpus_is_bad(self):
        r = self._a(self._m(log=[
            "CUDA device enumeration returned 0 GPUs — mining device 0 ONLY"]))
        self.assertEqual(r["level"], "bad")

    def test_multigpu_mismatch_is_bad(self):
        r = self._a(self._m(log=[
            "[gpu-install] WARN: PCI 上有 8 张 NVIDIA 卡, 驱动只认出 5 张!"]))
        self.assertEqual(r["level"], "bad")

    def test_gpu_retired_is_bad(self):
        r = self._a(self._m(log=["FAULT during startup ... retiring this GPU"]))
        self.assertEqual(r["level"], "bad")

    def test_watchdog_restart_is_warn(self):
        r = self._a(self._m(log=["拉起矿工", "矿工退出 (rc=1), 15s 后重启"]))
        self.assertEqual(r["level"], "warn")

    def test_hot_gpu_is_bad(self):
        r = self._a(self._m(gpus=[{"index": i, "temp": 88} for i in range(8)]))
        self.assertEqual(r["level"], "bad")

    def test_zero_hashrate_is_bad(self):
        r = self._a(self._m(hashrate_hs=0))
        self.assertEqual(r["level"], "bad")

    def test_dead_heartbeat_is_bad(self):
        r = self._a(self._m(last_seen=time.time() - 300))
        self.assertEqual(r["level"], "bad")

    def test_high_memory_is_warn(self):
        r = self._a(self._m(mem_used_mb=3620, mem_total_mb=3815))
        self.assertEqual(r["level"], "warn")

    def test_share_reject_below_5pct_is_good(self):
        """少量拒绝是正常的, 不该报存疑."""
        line = "Total  498.5 TH/s    1795 / 90     eff 100.0%    768W"
        r = self._a(self._m(log=[line]))          # 90/1885 = 4.8% → 正常
        self.assertEqual(r["level"], "good", r["reasons"])

    def test_share_reject_above_5pct_is_warn(self):
        line = "Total  498.5 TH/s    1739 / 151    eff 100.0%    768W"
        r = self._a(self._m(log=[line]))          # 151/1890 = 7.99% → 存疑
        self.assertEqual(r["level"], "warn", r["reasons"])
        self.assertTrue(any("拒绝率" in x for x in r["reasons"]))

    def test_share_small_sample_ignored(self):
        r = self._a(self._m(log=["Total  1.0 TH/s    15 / 5     eff 75%"]))
        self.assertEqual(r["level"], "good", r["reasons"])

    def test_share_stats_parsed(self):
        self.assertEqual(
            minermon.share_stats(["Total  498.5 TH/s  1890 / 0  eff 100%"]),
            (1890, 0))

    def test_thermal_config_is_not_throttling(self):
        """回归: "thermal throttle enabled/disabled" 是配置信息, 不是过热降频.

        早先正则匹配到 "thermal throttle" 就标"过热降频", 而实际温度才 70°C,
        用户看到会困惑 —— 这两条消息一条是"保护开着", 一条是"保护被关"。
        """
        r = self._a(self._m(log=[
            "INFO device 0: thermal throttle enabled: pause ≥105°C resume ≤95°C"]))
        self.assertEqual(r["level"], "good", r["reasons"])
        self.assertFalse(any("过热降频" in x for x in r["reasons"]))

    def test_thermal_disabled_is_warned(self):
        """保护被关 (读不到温度) 要提示, 但措辞不能是"过热降频"."""
        r = self._a(self._m(log=[
            "WARN GPU telemetry unavailable — thermal throttle disabled "
            "(cannot read GPU temperature)"]))
        self.assertEqual(r["level"], "warn", r["reasons"])
        self.assertTrue(any("过热保护被关闭" in x for x in r["reasons"]))

    def test_absurd_temp_threshold_warned(self):
        """阈值 200°C 等于没保护 → 提示 (105 则不该提示)."""
        r200 = self._a(self._m(log=[
            "INFO device 0: thermal throttle enabled: pause ≥200°C resume ≤190°C"]))
        self.assertTrue(any("过高" in x for x in r200["reasons"]))
        r105 = self._a(self._m(log=[
            "INFO device 0: thermal throttle enabled: pause ≥105°C resume ≤95°C"]))
        self.assertFalse(any("过高" in x for x in r105["reasons"]))

    def test_core_analyze_uses_stored_log(self):
        """Core.analyze 要真的读已存日志 (曾因漏传 log_lines 全部判成良好)."""
        import tempfile
        core = minermon.MinerCore(tempfile.mkdtemp(prefix="lanh-"))
        m = core.miners.setdefault("1.2.3.4", {})
        m.update(self._m())
        m["log"] = minermon.deque(["NVRM: Xid 79: GPU has fallen off the bus"],
                                  maxlen=50)
        r = core.analyze("1.2.3.4")
        self.assertEqual(r["level"], "bad",
                         "Core.analyze 未读取已存日志: %r" % (r,))


class TestReboot(unittest.TestCase):
    """重启矿机: 指令下发 + 二次确认."""

    def setUp(self):
        import tempfile
        self.core = minermon.MinerCore(tempfile.mkdtemp(prefix="reb-"))
        self.core.handle_report({"name": "t", "ip": "10.0.0.5", "gpus": [],
                                 "heartbeat": False}, "10.0.0.5")

    def test_reboot_queued_and_delivered_once(self):
        """重启指令: 只在"状态包"里下发, 且最多重投一次后删除。

        (旧实现是"发一次就删", 但那样会在增量包里被取走而丢失 —— 见
         TestCommandDelivery。现在改成: 状态包发一次、保留, 第二次发完删除。)
        """
        self.core.queue_reboot("10.0.0.5")
        state = {"name": "t", "ip": "10.0.0.5", "gpus": [], "heartbeat": True}
        resp = self.core.handle_report(state, "10.0.0.5")
        cmd = resp["commands"][0]
        self.assertEqual(cmd["type"], "reboot")
        self.assertEqual(cmd["delay"], 3)
        # 第一次保留(防响应丢失) → 第二次重投后删除
        resp2 = self.core.handle_report(state, "10.0.0.5")
        self.assertEqual(len(resp2["commands"]), 1, "应重投一次")
        # 之后不再下发 (否则会反复重启)
        resp3 = self.core.handle_report(state, "10.0.0.5")
        self.assertEqual(resp3["commands"], [])

    def test_reboot_offline_rejected(self):
        with self.assertRaises(ValueError):
            self.core.queue_reboot("不存在的矿机")

    def test_agent_reboot_is_delayed_and_detached(self):
        """agent 侧: 延迟执行 + 脱离服务进程 (否则响应发不回去)."""
        import imgtool.agent as A
        calls = []

        class FakePopen:
            def __init__(self, cmd, **kw):
                calls.append((cmd, kw.get("start_new_session")))

        old = A.subprocess.Popen
        A.subprocess.Popen = FakePopen
        try:
            A.run_commands({"commands": [{"type": "reboot", "delay": 3}]})
        finally:
            A.subprocess.Popen = old
        self.assertTrue(calls, "未触发重启")
        cmd, detached = calls[0]
        self.assertIn("sleep 3", cmd[2])          # 先让响应发回
        self.assertIn("systemctl reboot", cmd[2])
        self.assertTrue(detached)                 # 脱离 systemd 服务

    def test_agent_reboot_delay_clamped(self):
        import imgtool.agent as A
        calls = []

        class FakePopen:
            def __init__(self, cmd, **kw):
                calls.append(cmd)

        old = A.subprocess.Popen
        A.subprocess.Popen = FakePopen
        try:
            A.run_commands({"commands": [{"type": "reboot", "delay": 9999}]})
            A.run_commands({"commands": [{"type": "reboot", "delay": "abc"}]})
        finally:
            A.subprocess.Popen = old
        self.assertIn("sleep 60", calls[0][2])     # 夹到上限
        self.assertIn("sleep 3", calls[1][2])      # 非法值回落默认

    def test_reboot_requires_confirmation(self):
        """二次确认: 默认选'否', 且说明影响."""
        import os as _os
        src = open(_os.path.join(REPO, "lan-monitor", "minermon.py"),
                   encoding="utf-8").read()
        self.assertIn("askyesno", src)
        self.assertIn("确认重启矿机", src)
        self.assertIn("default=messagebox.NO", src)
        self.assertIn("挖矿中断", src)


class TestGpuOc(unittest.TestCase):
    """单卡超频: queue_oc 支持逗号列表 (空槽=用全局)."""

    def setUp(self):
        import tempfile
        self.core = minermon.MinerCore(tempfile.mkdtemp(prefix="goc-"))
        self.core.handle_report({"name": "t", "ip": "k",
                                 "gpus": [], "heartbeat": False}, "k")

    def test_global_only(self):
        self.core.queue_oc("k", "150", "810", "300")
        c = self.core.pending["k"][0]
        self.assertEqual((c["core"], c["mem"], c["power"]),
                         ("150", "810", "300"))
        self.assertEqual(c["gpu_core"], "")

    def test_per_gpu_list_accepted(self):
        self.core.queue_oc("k", "150", "810", "", gpu_core=",,100",
                           gpu_power="280")
        c = self.core.pending["k"][0]
        self.assertEqual(c["gpu_core"], ",,100")
        self.assertEqual(c["gpu_power"], "280")
        self.assertEqual(c["gpu_mem"], "")

    def test_bad_per_gpu_value_rejected(self):
        with self.assertRaises(ValueError):
            self.core.queue_oc("k", "150", "", "", gpu_core="200,abc")

    def test_bad_global_rejected(self):
        with self.assertRaises(ValueError):
            self.core.queue_oc("k", "abc", "", "")


class TestDriverReadiness(unittest.TestCase):
    """驱动/显卡未就绪必须报异常, 不能"体检良好但其实没在挖矿"。

    真实事故: 3070-3 装驱动时被 SIGTERM 中断(模块没落地), 标记却写了
    "2 gpus"; 之后 BIOS 层再也枚举不到卡, 矿工一直在"等驱动", 算力为空,
    但体检只看算力/温度 → 报"良好", 完全误导。
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="minermon-drv-")
        self.core = minermon.MinerCore(self.dir)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _rep(self, driver, **kw):
        d = {"name": "r", "ip": "1.2.3.4", "gpus": [], "hashrate_hs": None,
             "hashrate_str": "", "log": "", "driver": driver}
        d.update(kw)
        return d

    def test_no_pci_device_is_bad(self):
        """PCI 上一个 NVIDIA 都没有 → 明确说是 BIOS/硬件层问题。"""
        self.core.handle_report(self._rep(
            {"nvidia_smi": False, "gpus": None, "pci_nv": 0}), "1.2.3.4")
        hp = self.core.analyze_now("1.2.3.4")
        self.assertEqual(hp["level"], "bad", hp)
        self.assertTrue(any("PCI 上找不到任何显卡" in r for r in hp["reasons"]), hp)

    def test_pci_has_gpu_but_no_driver(self):
        """PCI 有卡但 nvidia-smi 不可用 → 驱动未就绪。"""
        self.core.handle_report(self._rep(
            {"nvidia_smi": False, "gpus": None, "pci_nv": 16}), "1.2.3.4")
        hp = self.core.analyze_now("1.2.3.4")
        self.assertEqual(hp["level"], "bad", hp)
        self.assertTrue(any("驱动未就绪" in r for r in hp["reasons"]), hp)

    def test_driver_up_but_zero_gpus(self):
        self.core.handle_report(self._rep(
            {"nvidia_smi": True, "gpus": 0, "pci_nv": 16}), "1.2.3.4")
        hp = self.core.analyze_now("1.2.3.4")
        self.assertEqual(hp["level"], "bad", hp)

    def test_partial_gpus_recognized_is_warn(self):
        """PCI 8 张、驱动只认 3 张 → 提示(不算致命, 但要说清)。"""
        self.core.handle_report(self._rep(
            {"nvidia_smi": True, "gpus": 3, "pci_nv": 16},
            hashrate_hs=1.8e14, hashrate_str="180 TH/s",
            gpus=[{"index": i, "name": "x", "temp": 60} for i in range(3)]), "1.2.3.4")
        hp = self.core.analyze_now("1.2.3.4")
        self.assertTrue(any("驱动只认出" in r for r in hp["reasons"]), hp)

    def test_all_good_stays_good(self):
        self.core.handle_report(self._rep(
            {"nvidia_smi": True, "gpus": 8, "pci_nv": 16},
            hashrate_hs=5e14, hashrate_str="500 TH/s",
            gpus=[{"index": i, "name": "x", "temp": 60} for i in range(8)]), "1.2.3.4")
        hp = self.core.analyze_now("1.2.3.4")
        self.assertEqual(hp["level"], "good", hp)


class TestGpuParseTolerance(unittest.TestCase):
    """nvidia-smi 字段为 [N/A] 时不能让整张卡消失。

    真实故障: 8 卡机器(7×3070M + 1×4050M)面板只显示 7 卡。
    根因: 笔记本 GPU 的风扇字段是 [N/A] (风扇归主板/EC 管, NVIDIA 读不到),
    代理原来 int(float("[N/A]")) 抛 ValueError 然后 `continue`
    → **整条 GPU 记录被丢弃**。
    """

    def test_na_fan_does_not_drop_gpu(self):
        import sys as _s
        _s.path.insert(0, os.path.join(REPO, "src"))
        from imgtool import agent as A
        # 直接构造 nvidia-smi 的原始输出 (第 8 张卡风扇是 [N/A])
        raw = (
            "0, NVIDIA GeForce RTX 3070 Laptop GPU, 69, 1635, 810, 45, 94.63, 100, 00000000:01:00.0\n"
            "7, NVIDIA GeForce RTX 4050 Laptop GPU, 71, 2715, 810, [N/A], 66.50, 100, 00000000:09:00.0\n"
        )
        orig_run, orig_api = A.run, A.miner_api
        try:
            A.run = lambda cmd: raw
            A.miner_api = lambda: {}
            got = A.gpu_list()
        finally:
            A.run, A.miner_api = orig_run, orig_api
        self.assertEqual(len(got), 2, "风扇 [N/A] 的卡不能被丢掉")
        self.assertEqual(got[1]["index"], 7)
        self.assertIsNone(got[1]["fan"], "[N/A] 应映射为 None 而不是抛异常")
        self.assertEqual(got[1]["power"], 66.5)
        self.assertEqual(got[1]["core_mhz"], 2715)

    def test_na_other_fields_tolerated(self):
        import sys as _s
        _s.path.insert(0, os.path.join(REPO, "src"))
        from imgtool import agent as A
        raw = ("0, RTX 3070, [N/A], 1635, 810, [N/A], [N/A], 100, 00000000:01:00.0\n")
        orig_run, orig_api = A.run, A.miner_api
        try:
            A.run = lambda cmd: raw
            A.miner_api = lambda: {}
            got = A.gpu_list()
        finally:
            A.run, A.miner_api = orig_run, orig_api
        self.assertEqual(len(got), 1)
        self.assertIsNone(got[0]["temp"])
        self.assertIsNone(got[0]["power"])


class TestTotalHashrate(unittest.TestCase):
    """总算力: 必须只累计**在线**矿机。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="minermon-tot-")
        self.core = minermon.MinerCore(self.dir)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _rep(self, ip, hs, name=None):
        return {"name": name or ip, "ip": ip,
                "gpus": [{"index": 0, "name": "x", "temp": 60}],
                "hashrate_hs": hs, "hashrate_str": "",
                "heartbeat": True, "log": ""}

    def test_total_sums_online_only(self):
        """在线的累加, 离线的(很久没上报)不计入 —— 否则数字虚高。"""
        self.core.handle_report(self._rep("1.1.1.1", 5e14), "1.1.1.1")
        self.core.handle_report(self._rep("2.2.2.2", 2.5e14), "2.2.2.2")
        self.core.handle_report(self._rep("3.3.3.3", 9e14), "3.3.3.3")
        # 第 3 台变离线
        self.core.miners["3.3.3.3"]["last_seen"] = 0
        online = [r for r in self.core.rows() if r["online"]]
        total = sum(r.get("hashrate_hs") or 0 for r in online)
        self.assertAlmostEqual(total, 5e14 + 2.5e14)
        self.assertEqual(len(online), 2)

    def test_zero_and_none_hashrate_ignored(self):
        self.core.handle_report(self._rep("1.1.1.1", 5e14), "1.1.1.1")
        self.core.handle_report(self._rep("2.2.2.2", None), "2.2.2.2")
        self.core.handle_report(self._rep("3.3.3.3", 0), "3.3.3.3")
        online = [r for r in self.core.rows() if r["online"]]
        total = sum(r.get("hashrate_hs") or 0 for r in online
                    if isinstance(r.get("hashrate_hs"), (int, float)))
        self.assertAlmostEqual(total, 5e14)


class TestCommandDelivery(unittest.TestCase):
    """指令可靠性: 必须只跟随"状态包", 且要能应付重投。

    真实故障("关机有时不生效"):
      代理 0.2s 发日志增量包、5s 发状态包, 但**只在状态包那次执行指令**
      (agent.py: `if send_stat: run_commands(data)`)。
      而收集端原来对每个包都 pop 出指令并返回 →
      指令常在增量包里被取走, 代理因 send_stat=False 直接丢弃,
      队列却已空 → 指令永久丢失且不重试。
    修法(只改收集端): ①增量包一律回空 ②状态包里发指令并保留一次, 第二次才删。
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="minermon-cmd-")
        self.core = minermon.MinerCore(self.dir)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _state(self, ip="1.2.3.4"):
        """5s 状态包: 带 gpus 字段。"""
        return {"name": "r", "ip": ip, "gpus": [{"index": 0, "name": "x",
                                                "temp": 60}],
                "hashrate_hs": 1e8, "hashrate_str": "1 TH/s",
                "log": "", "heartbeat": True}

    def _delta(self, ip="1.2.3.4"):
        """0.2s 日志增量包: heartbeat=False, 没有 gpus。"""
        return {"name": "r", "ip": ip, "log": "x\n", "heartbeat": False}

    def test_delta_packet_never_carries_commands(self):
        """关键: 增量包绝不能把指令取走 (取走就是永丢)。"""
        self.core.handle_report(self._state(), "1.2.3.4")
        self.core.queue_shutdown("1.2.3.4")
        resp = self.core.handle_report(self._delta(), "1.2.3.4")
        self.assertEqual(resp["commands"], [], "增量包不该带指令")
        # 指令还在队列里
        self.assertTrue(self.core.pending.get("1.2.3.4"))

    def test_state_packet_delivers_command(self):
        self.core.handle_report(self._state(), "1.2.3.4")
        self.core.queue_shutdown("1.2.3.4")
        resp = self.core.handle_report(self._state(), "1.2.3.4")
        self.assertEqual(len(resp["commands"]), 1)
        self.assertEqual(resp["commands"][0]["type"], "shutdown")
        self.assertNotIn("_sent", resp["commands"][0], "内部标记不该下发")

    def test_command_resent_once_then_removed(self):
        """状态包发出后指令要保留一轮 (防响应丢失), 第二次才删。"""
        self.core.handle_report(self._state(), "1.2.3.4")
        self.core.queue_shutdown("1.2.3.4")
        r1 = self.core.handle_report(self._state(), "1.2.3.4")
        self.assertEqual(len(r1["commands"]), 1)
        self.assertTrue(self.core.pending.get("1.2.3.4"), "第一次后应保留")

        r2 = self.core.handle_report(self._state(), "1.2.3.4")
        self.assertEqual(len(r2["commands"]), 1, "第二次应重投")
        self.assertFalse(self.core.pending.get("1.2.3.4"), "第二次后应删除")

        r3 = self.core.handle_report(self._state(), "1.2.3.4")
        self.assertEqual(r3["commands"], [], "之后不该再发")

    def test_delta_between_states_does_not_lose_command(self):
        """真实时序: 状态包 → 大量增量包 → 状态包, 指令必须还在。"""
        self.core.handle_report(self._state(), "1.2.3.4")
        self.core.queue_shutdown("1.2.3.4")
        for _ in range(25):                      # 模拟 5 秒内的增量包
            resp = self.core.handle_report(self._delta(), "1.2.3.4")
            self.assertEqual(resp["commands"], [])
        resp = self.core.handle_report(self._state(), "1.2.3.4")
        self.assertEqual(len(resp["commands"]), 1, "指令不能丢")

    def test_offline_miner_rejects_shutdown(self):
        """离线的矿机不该接受关机指令 (否则用户以为点了)。"""
        self.core.handle_report(self._state(), "1.2.3.4")
        self.core.miners["1.2.3.4"]["last_seen"] = time.time() - 999
        with self.assertRaises(ValueError) as cm:
            self.core.queue_shutdown("1.2.3.4")
        self.assertIn("离线", str(cm.exception))

    def test_offline_miner_rejects_reboot(self):
        self.core.handle_report(self._state(), "1.2.3.4")
        self.core.miners["1.2.3.4"]["last_seen"] = time.time() - 999
        with self.assertRaises(ValueError):
            self.core.queue_reboot("1.2.3.4")


class TestShutdownCommand(unittest.TestCase):
    """关机指令 (断电前用)。

    矿机电源没有 ATX 的 PS_ON, `poweroff` 后 12V 仍带电, 用户必须去拔 AC。
    所以关机前必须 sync + 停矿工, 否则就是"硬掉电" → ext4 可能损坏。
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="minermon-sd-")
        self.core = minermon.MinerCore(self.dir)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_queue_shutdown(self):
        self.core.handle_report({"name": "r", "ip": "1.2.3.4", "gpus": [],
                                 "hashrate_hs": 1e8, "log": ""}, "1.2.3.4")
        self.core.queue_shutdown("1.2.3.4")
        cmds = self.core.pending["1.2.3.4"]
        self.assertEqual(cmds[-1]["type"], "shutdown")
        self.assertIn("delay", cmds[-1])

    def test_shutdown_unknown_miner_raises(self):
        with self.assertRaises(ValueError):
            self.core.queue_shutdown("9.9.9.9")

    def test_shutdown_distinct_from_reboot(self):
        self.core.handle_report({"name": "r", "ip": "1.2.3.4", "gpus": [],
                                 "hashrate_hs": 1e8, "log": ""}, "1.2.3.4")
        self.core.queue_reboot("1.2.3.4")
        self.core.queue_shutdown("1.2.3.4")
        types = [c["type"] for c in self.core.pending["1.2.3.4"]]
        self.assertEqual(types, ["reboot", "shutdown"])

    def test_agent_shutdown_syncs_before_poweroff(self):
        """代理端: 关机脚本必须先 sync + 停矿工, 再 poweroff。"""
        import inspect
        import sys as _s
        _s.path.insert(0, os.path.join(REPO, "src"))
        from imgtool import agent as _a
        src = inspect.getsource(_a.apply_shutdown)
        self.assertIn("sync", src, "关机前必须 sync, 否则硬掉电伤文件系统")
        self.assertIn("imgtool-minerd", src, "关机前要先停矿工")
        self.assertIn("poweroff", src)
        # sync 必须出现在 poweroff 之前
        self.assertLess(src.index("sync"), src.index("poweroff"))


class TestRestartDetection(unittest.TestCase):
    """周期性重启必须能被体检发现。

    事故: 矿工被看门狗每 5 分钟重启一次, 但秒级就恢复 → 算力/温度全正常 →
    体检一直"良好", 监控端只看到偶尔"离线"。根因是体检只看"当前状态",
    没有"重启次数"这个概念。修法: 代理上报 miner_uptime_s / sys_uptime_s,
    收集端发现"已运行时长变小"就记一次重启, 窗口内次数超阈值判异常。
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="minermon-rs-")
        self.core = minermon.MinerCore(self.dir)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _rep(self, mu=None, su=None, **kw):
        d = {"name": "r", "ip": "1.2.3.4",
             "gpus": [{"index": 0, "name": "x", "temp": 60}],
             "hashrate_hs": 2.5e14, "hashrate_str": "250 TH/s", "log": ""}
        if mu is not None:
            d["miner_uptime_s"] = mu
        if su is not None:
            d["sys_uptime_s"] = su
        d.update(kw)
        return d

    def test_uptime_drop_counts_as_restart(self):
        self.core.handle_report(self._rep(mu=600), "1.2.3.4")
        self.assertEqual(len(self.core.miners["1.2.3.4"].get("_restarts") or []), 0)
        # 已运行时长变小 → 发生了一次重启
        self.core.handle_report(self._rep(mu=8), "1.2.3.4")
        self.assertEqual(len(self.core.miners["1.2.3.4"]["_restarts"]), 1)

    def test_uptime_growing_is_not_restart(self):
        for mu in (100, 200, 300, 400):
            self.core.handle_report(self._rep(mu=mu), "1.2.3.4")
        self.assertEqual(self.core.miners["1.2.3.4"].get("_restarts") or [], [])

    def test_frequent_restarts_marked_bad(self):
        """窗口内重启 ≥2 次 → 体检判异常 (这是原来的盲区)。

        注意: 每次"重启"要让已运行时长**掉超过 RESTART_MIN_DROP(300秒)**,
        否则按新规则只算读数跳变, 不算重启。
        """
        su = 100000
        self.core.handle_report(self._rep(mu=2000, su=su), "1.2.3.4")
        self.core.handle_report(self._rep(mu=10, su=su + 5), "1.2.3.4")     # 第 1 次重启
        self.core.handle_report(self._rep(mu=2000, su=su + 300), "1.2.3.4")
        self.core.handle_report(self._rep(mu=12, su=su + 305), "1.2.3.4")   # 第 2 次重启
        hp = self.core.analyze_now("1.2.3.4")
        self.assertEqual(hp["level"], "bad", hp)
        self.assertTrue(any("重启" in r for r in hp["reasons"]), hp)

    def test_single_restart_is_warn(self):
        self.core.handle_report(self._rep(mu=600), "1.2.3.4")
        self.core.handle_report(self._rep(mu=10), "1.2.3.4")
        hp = self.core.analyze_now("1.2.3.4")
        self.assertEqual(hp["level"], "warn", hp)

    def test_recent_system_reboot_warns(self):
        self.core.handle_report(self._rep(mu=600, su=90), "1.2.3.4")
        hp = self.core.analyze_now("1.2.3.4")
        self.assertTrue(any("整机刚启动" in r for r in hp["reasons"]), hp)

    def test_shutting_down_in_log_warns(self):
        """日志里有 shutting down = 矿工被主动停掉 (崩溃不会打这行)。"""
        self.core.handle_report(
            self._rep(mu=600, log="2026-10-17 09:29:17  INFO shutting down\n"), "1.2.3.4")
        hp = self.core.analyze_now("1.2.3.4")
        self.assertTrue(any("shutting down" in r for r in hp["reasons"]), hp)

    def test_small_uptime_jitter_is_not_restart(self):
        """读数小跳变不算重启 —— 真实误报案例。

        peakminer 是"父进程 + fork 子进程"结构, 代理取 max(所有进程的运行时长)。
        某次只读到子进程时该值会突然变小几十秒, 但那只是读数跳变。
        实测: 矿工连续运行 27 小时, 监控却报"6 分钟前重启过 1 次"。
        """
        self.core.handle_report(self._rep(mu=99078, su=99816), "1.2.3.4")
        # 只小了几十秒 → 不是重启
        self.core.handle_report(self._rep(mu=99040, su=99820), "1.2.3.4")
        self.assertEqual(self.core.miners["1.2.3.4"].get("_restarts") or [], [])
        hp = self.core.analyze_now("1.2.3.4")
        self.assertEqual(hp["level"], "good", hp)

    def test_fork_reading_jump_is_not_restart(self):
        """从父进程读数切到子进程读数(差几秒)也不能判重启。"""
        self.core.handle_report(self._rep(mu=101020, su=101040), "1.2.3.4")
        self.core.handle_report(self._rep(mu=101017, su=101045), "1.2.3.4")
        self.assertEqual(self.core.miners["1.2.3.4"].get("_restarts") or [], [])

    def test_real_restart_still_detected_with_sys_uptime(self):
        """真重启(时长掉到很小)仍然要能被抓到。"""
        self.core.handle_report(self._rep(mu=99078, su=99816), "1.2.3.4")
        self.core.handle_report(self._rep(mu=12, su=99840), "1.2.3.4")
        self.assertEqual(len(self.core.miners["1.2.3.4"]["_restarts"]), 1)

    def test_rows_exposes_uptime_for_debugging(self):
        """rows() 要暴露运行时长, 方便排查"到底重启没有"。"""
        self.core.handle_report(self._rep(mu=99078, su=99816), "1.2.3.4")
        row = self.core.rows()[0]
        self.assertEqual(row["miner_uptime_s"], 99078)
        self.assertEqual(row["sys_uptime_s"], 99816)
        self.assertEqual(row["restarts"], 0)

    def test_normal_miner_stays_good(self):
        self.core.handle_report(self._rep(mu=3600, su=7200), "1.2.3.4")
        hp = self.core.analyze_now("1.2.3.4")
        self.assertEqual(hp["level"], "good", hp)


class TestLoopbackIpGuard(unittest.TestCase):
    """代理报来回环 IP 时, 收集端必须改用 TCP 源地址。

    事故: 代理探测本机 IP 失败会退化到解析主机名, /etc/hosts 里是
    "127.0.1.1 <主机名>" → 报来 127.0.0.1 → 收集端按 IP 做主键 →
    列表里多出一台 127.0.0.1 的幽灵机器(同名、0 卡、一直"心跳中断")。
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="minermon-lo-")
        self.core = minermon.MinerCore(self.dir)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _rep(self, ip):
        return {"name": "3070x4", "ip": ip, "gpus": [],
                "hashrate_hs": 2.5e14, "hashrate_str": "251.0 TH/s", "log": ""}

    def test_loopback_ip_falls_back_to_client_ip(self):
        self.core.handle_report(self._rep("127.0.0.1"), "192.168.2.147")
        keys = list(self.core.miners)
        self.assertEqual(keys, ["192.168.2.147"],
                         "回环 IP 不该成为主键")
        self.assertNotIn("127.0.0.1", keys)

    def test_127_0_1_1_also_guarded(self):
        """/etc/hosts 里常见的是 127.0.1.1, 也要挡掉。"""
        self.core.handle_report(self._rep("127.0.1.1"), "192.168.2.147")
        self.assertEqual(list(self.core.miners), ["192.168.2.147"])

    def test_empty_and_unspecified_guarded(self):
        for bad in ("", "0.0.0.0"):
            c = minermon.MinerCore(tempfile.mkdtemp(prefix="minermon-lo2-"))
            c.handle_report(self._rep(bad), "192.168.2.147")
            self.assertEqual(list(c.miners), ["192.168.2.147"], "bad=%r" % bad)

    def test_normal_ip_untouched(self):
        self.core.handle_report(self._rep("192.168.2.147"), "10.0.0.9")
        self.assertEqual(list(self.core.miners), ["192.168.2.147"])

    def test_no_duplicate_when_agent_flaps(self):
        """先报正常 IP 再报回环 → 必须合并成同一条, 不能多出一台。"""
        self.core.handle_report(self._rep("192.168.2.147"), "192.168.2.147")
        self.core.handle_report(self._rep("127.0.0.1"), "192.168.2.147")
        self.assertEqual(len(self.core.rows()), 1, "不该出现幽灵机器")


class TestHealthPerf(unittest.TestCase):
    """体检性能: 必须缓存 + 只看日志尾部。

    事故: 原来 rows() 对每台矿机把**全部 2000 行**日志拼成 ~150KB 大字符串,
    跑 20 条正则; GUI 每 0.5s 刷一次, 多台线性叠加 —— 日志缓冲填满后
    实测 195ms/s 的 CPU 占用, 界面越来越卡(用户:"时间长了卡卡的")。
    修法: ①只看最近 HEALTH_TAIL_LINES 行 ②预编译正则 ③结果带 TTL 缓存。
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="minermon-perf-")
        self.core = minermon.MinerCore(self.dir)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _fill(self, ip="1.2.3.4", n=3000):
        log = "".join("INFO accepted GPU 0 lat 211ms\n" for _ in range(n))
        self.core.handle_report(
            {"name": ip, "ip": ip, "gpus": [{"index": 0, "name": "x", "temp": 60}],
             "hashrate_hs": 1e8, "hashrate_str": "100 MH/s", "log": log}, ip)

    def test_tail_limit_constant_is_sane(self):
        """尾部行数不能太大 (否则性能退化) 也不能太小 (否则漏掉早期事件)。"""
        self.assertTrue(100 <= minermon.HEALTH_TAIL_LINES <= 800,
                        "HEALTH_TAIL_LINES=%d 不合理" % minermon.HEALTH_TAIL_LINES)

    def test_health_result_is_cached(self):
        """同一台矿机连续两次 rows() 应命中缓存 (第二次明显更快)。"""
        self._fill()
        self.core.rows()                     # 第一次: 冷
        hit1 = self.core._health.get("1.2.3.4")
        self.assertIsNotNone(hit1, "应写入体检缓存")
        self.core.rows()                     # 第二次: 命中
        self.assertEqual(self.core._health.get("1.2.3.4"), hit1,
                         "TTL 内不应重算")

    def test_analyze_now_bypasses_cache(self):
        """按钮点"日志体检"要拿到最新结论, 不能给缓存。"""
        self._fill()
        self.core.rows()
        before = self.core._health.get("1.2.3.4")
        res = self.core.analyze_now("1.2.3.4")
        self.assertIn(res.get("level"), ("good", "warn", "bad"))
        self.assertNotEqual(self.core._health.get("1.2.3.4"), before,
                            "analyze_now 应刷新缓存时间戳")

    def test_remove_clears_health_cache(self):
        """删机器要清缓存, 否则同 key 复用时拿到旧结论。"""
        self._fill()
        self.core.rows()
        self.core.remove("1.2.3.4")
        self.assertNotIn("1.2.3.4", self.core._health)

    def test_fatal_in_tail_still_detected(self):
        """限制尾部后, 近期的致命事件仍要能被发现 (不能因为截断漏报)。"""
        log = "INFO ok\n" * 500 + "Xid 79: GPU has fallen off the bus\n"
        self.core.handle_report(
            {"name": "r", "ip": "9.9.9.9", "gpus": [{"index": 0, "name": "x"}],
             "hashrate_hs": 1e8, "hashrate_str": "1 MH/s", "log": log}, "9.9.9.9")
        hp = self.core.analyze_now("9.9.9.9")
        self.assertEqual(hp["level"], "bad", "尾部里的 Xid 必须被判为异常")

    def test_old_event_outside_tail_is_ignored(self):
        """很早以前的致命事件(在尾部之外)不再触发告警 —— 这是有意的取舍。"""
        log = ("Xid 79: fallen off the bus\n" + "INFO ok\n" * 1000)
        self.core.handle_report(
            {"name": "r2", "ip": "9.9.9.8", "gpus": [{"index": 0, "name": "x"}],
             "hashrate_hs": 1e8, "hashrate_str": "1 MH/s", "log": log}, "9.9.9.8")
        hp = self.core.analyze_now("9.9.9.8")
        self.assertNotEqual(hp["level"], "bad",
                            "1000 行之前的旧事件已被滚出尾部")


class TestRemoveMiner(unittest.TestCase):
    """删除机器 (清列表)。

    关键行为要锁住: 在线的机器删掉后会**立刻重新出现** —— 它每 0.2s 还在上报,
    handle_report 会重建条目。这是设计如此 (删的是列表条目, 不是矿机),
    所以 UI 必须提示用户"在线的删了会回来"。
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="minermon-del-")
        self.core = minermon.MinerCore(self.dir)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _report(self, **kw):
        base = {"name": "rig01", "ip": "192.168.2.11",
                "gpus": [{"index": 0, "name": "RTX 3070 Mobile", "temp": 62,
                          "core_mhz": 1395, "mem_mhz": 8501, "fan": 71,
                          "power": 110.5, "util": 99,
                          "bus_id": "0000:01:00.0", "slot": "1"}],
                "hashrate_hs": 4.5e7, "hashrate_str": "45.0 MH/s",
                "log": "start\n"}
        base.update(kw)
        return base

    def test_remove_drops_entry_and_log_file(self):
        self.core.handle_report(self._report(), "10.0.0.9")
        path = self.core.log_path("192.168.2.11")
        self.assertTrue(os.path.isfile(path))
        gone = self.core.remove("192.168.2.11")
        self.assertIsNotNone(gone)
        self.assertEqual(self.core.rows(), [])
        self.assertFalse(os.path.isfile(path), "日志文件应一并删除")

    def test_remove_missing_returns_none(self):
        self.assertIsNone(self.core.remove("192.168.9.9"))
        self.assertEqual(self.core.rows(), [])

    def test_remove_clears_pending_commands(self):
        """删掉的机器不该还留着待下发的指令 (否则会串到重名的新机器上)。"""
        self.core.handle_report(self._report(), "10.0.0.9")
        self.core.queue_oc("192.168.2.11", "150", "810", "")
        self.assertTrue(self.core.pending.get("192.168.2.11"))
        self.core.remove("192.168.2.11")
        self.assertNotIn("192.168.2.11", self.core.pending)

    def test_online_miner_reappears_after_remove(self):
        """设计如此: 删完它再上报一次就回来了 (所以 UI 要警告"在线删不掉")。"""
        self.core.handle_report(self._report(), "10.0.0.9")
        self.core.remove("192.168.2.11")
        self.assertEqual(self.core.rows(), [])
        self.core.handle_report(self._report(), "10.0.0.9")
        self.assertEqual(len(self.core.rows()), 1, "在线机器删了会重新出现")

    def test_remove_leaves_other_miners_alone(self):
        self.core.handle_report(self._report(), "10.0.0.9")
        self.core.handle_report(self._report(name="rig02", ip="192.168.2.12"),
                                "10.0.0.9")
        self.assertEqual(len(self.core.rows()), 2)
        self.core.remove("192.168.2.11")
        rows = self.core.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ip"], "192.168.2.12")


if __name__ == "__main__":
    unittest.main()
