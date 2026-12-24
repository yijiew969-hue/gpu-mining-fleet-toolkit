"""内核错误即时上报: 开关读取 + 致命告警全量瞬时上报."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


class TestInstantAlert(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="alert-")
        self.af = os.path.join(self.dir, "instant_alert")
        self.logf = os.path.join(self.dir, "miner.log")
        with open(self.logf, "w") as f:
            f.write("[boot] start\n")
        # 保存原值, tearDown 还原 —— 否则会污染后续测试 (曾导致集成测试超时)
        self._old_env = {k: os.environ.get(k) for k in
                         ("IMGTOOL_INSTANT_ALERT_FILE", "IMGTOOL_MINER_LOG")}
        os.environ["IMGTOOL_INSTANT_ALERT_FILE"] = self.af
        os.environ["IMGTOOL_MINER_LOG"] = self.logf

    def tearDown(self):
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_toggle_reads_file(self):
        import imgtool.agent as A
        with open(self.af, "w") as f:
            f.write("1\n")
        self.assertTrue(A.instant_alert_enabled())
        with open(self.af, "w") as f:
            f.write("0\n")
        self.assertFalse(A.instant_alert_enabled())
        os.remove(self.af)
        # 文件不存在 → 默认开 (宁可多报, 别漏掉死机征兆)
        self.assertTrue(A.instant_alert_enabled())

    def test_fatal_alert_sends_full_payload(self):
        import imgtool.agent as A
        with open(self.af, "w") as f:
            f.write("1\n")

        got = []

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                got.append(json.loads(self.rfile.read(n) or b"{}"))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *a):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        alerts = [{"level": "fatal", "kind": "NVIDIA Xid",
                   "line": "NVRM: Xid 79", "ts": time.time()}]

        class FakeKern:
            def __init__(self):
                self.done = False

            def poll(self):
                if not self.done:
                    self.done = True
                    return alerts
                return []

            def drain(self):
                return []

        old_kern, old_gpu = A.KernWatcher, A.gpu_list
        old_api = A.miner_api
        A.KernWatcher = FakeKern
        A.gpu_list = lambda: [{"index": 0, "temp": 80}]
        # 告警路径不能等矿工 API 探测: 真实机器上矿工死掉时 API 恰恰不可达,
        # 开发机上 127.0.0.1:4068 还会静默挂到 4s 超时 (测试窗口只有 1s)。
        # 打桩成即时返回 —— 本测试验的是告警流转, 不是 API 探测。
        A.miner_api = lambda *a, **k: {}
        stop = threading.Event()
        try:
            shipper = A.LogShipper(self.logf)
            th = threading.Thread(
                target=A.stream_loop,
                args=(shipper, "http://127.0.0.1:%d" % port),
                kwargs={"tick": 0.1, "stat_every": 99, "stop_event": stop},
                daemon=True)
            th.start()
            time.sleep(1.0)
        finally:
            # 必须停掉线程: 否则它会永远跑下去 (每 tick 还 spawn 一次
            # journalctl), 拖慢整个测试套件并干扰后续用例。
            stop.set()
            srv.shutdown()
            srv.server_close()
            th.join(timeout=3)
            A.KernWatcher, A.gpu_list, A.miner_api = old_kern, old_gpu, old_api

        pkts = [g for g in got if g.get("alerts")]
        self.assertTrue(pkts, "未收到告警包")
        p = pkts[0]
        self.assertEqual(p["alerts"][0]["kind"], "NVIDIA Xid")
        # 致命告警必须带上最新日志 + 完整状态 (不等 5s 周期)
        self.assertIn("log", p)
        self.assertIn("gpus", p)
        self.assertEqual(p["gpus"][0]["temp"], 80)


class TestKernWatcherNoFalsePositives(unittest.TestCase):
    """内核告警正则不能误报 —— 每条误报都会让用户白紧张一次.

    真实误报案例:
      · "r8169 eth0: RTL8106e, XID 449"  ← 网卡芯片标识符, 不是 NVIDIA Xid
      · "EDAC ie31200: No ECC support"   ← 能力说明, 不是 ECC 错误
      · "EDAC MC: Ver: 3.0.0"            ← 初始化行
      · "EDAC MC0: 0 CE ..."             ← 计数为 0, 即没有错误
    """

    def _hit(self, line):
        import imgtool.agent as A
        kw = A.KernWatcher()
        return any(rx.search(line) for rx, lv, d in kw._RE)

    def test_no_false_positives(self):
        for line in (
            "r8169 0000:02:00.0 eth0: RTL8106e, 00:e0:0d:02:48:df, XID 449, IRQ 26",
            "EDAC ie31200: No ECC support",
            "EDAC MC: Ver: 3.0.0",
            "EDAC MC0: 0 CE memory read error on CPU_SrcID#0",
            "device 0: thermal throttle enabled: pause ≥105°C resume ≤95°C",
            "INFO device 3: OC applied lmem=810 MHz core=+150 MHz",
            "API listening on http://127.0.0.1:4068/summary",
        ):
            self.assertFalse(self._hit(line), "误报: %s" % line)

    def test_real_problems_still_caught(self):
        for line in (
            "NVRM: Xid (PCI:0000:01:00): 79, GPU has fallen off the bus",
            "NVRM: Xid 13: GRAPHICS_ENGINE_EXCEPTION",
            "GPU has fallen off the bus",
            "EDAC MC0: 1 CE memory read error on CPU_SrcID#0",
            "EDAC MC0: 2 UE memory read error",
            "mce: [Hardware Error]: Machine check events logged",
        ):
            self.assertTrue(self._hit(line), "漏报: %s" % line)


if __name__ == "__main__":
    unittest.main()
