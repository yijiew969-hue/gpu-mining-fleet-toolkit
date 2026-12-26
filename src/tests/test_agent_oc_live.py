"""apply_oc_live API 路 (合并 PUT + 限频延迟队列 + nvidia-smi 兜底) & read_oc 叠加 & miner_api key."""
import os
import time
import unittest

from imgtool import agent


def _prof(i, core, lcore, lmem):
    return {"id": i, "source": "cli",
            "profile": {"vdd": None, "vddoff": None, "core": core, "lcore": lcore,
                        "mem": None, "lmem": lmem, "power": None},
            "applied": [], "skipped": [], "fan": None}


class FakeAPI:
    def __init__(self, profiles):
        self.profiles = profiles
        self.puts = []
        self.put_replies = []

    def __call__(self, base, key, method, path, body=None, timeout=8):
        if method == "GET" and path == "/control/oc":
            return [dict(e) for e in self.profiles]
        if method == "PUT":
            self.puts.append((path, body))
            if self.put_replies:
                return self.put_replies.pop(0)
            return {"id": 0, "source": "api", "applied": ["ok"]}
        raise AssertionError(path + method)


class TestOcLiveApi(unittest.TestCase):
    def setUp(self):
        self._api = agent._peak_api
        self._json = agent._api_json
        self._sleep = agent.time.sleep
        agent.time.sleep = lambda s: None
        agent._OC_PENDING.clear()

    def tearDown(self):
        agent._peak_api = self._api
        agent._api_json = self._json
        agent.time.sleep = self._sleep
        agent._OC_PENDING.clear()

    def test_merge_put_preserves_other_fields(self):
        fake = FakeAPI([_prof(0, 100, 1800, 810), _prof(1, 400, 2850, 810)])
        agent._peak_api = lambda: ("http://x", "k")
        agent._api_json = fake
        agent.apply_oc_live({"items": [{"i": 0, "core": 200}]})
        self.assertEqual(len(fake.puts), 1)
        path, body = fake.puts[0]
        self.assertEqual(path, "/control/oc/0")
        self.assertEqual(body["core"], 200)
        self.assertEqual(body["lcore"], 1800)
        self.assertEqual(body["lmem"], 810)
        self.assertTrue(all(v is not None for v in body.values()),
                        "PUT body must not carry explicit nulls (422)")

    def test_rate_limit_defers_not_blocks(self):
        fake = FakeAPI([_prof(0, 100, 1800, 810)])
        fake.put_replies = [{"error": "try again in 21 s"},
                            {"id": 0, "source": "api", "applied": ["lcore=1750 MHz"]}]
        agent._peak_api = lambda: ("http://x", "k")
        agent._api_json = fake
        agent.apply_oc_live({"items": [{"i": 0, "cap": 1750}]})
        self.assertEqual(len(fake.puts), 1)          # 只 PUT 一次, 不就地重试
        self.assertEqual(len(agent._OC_PENDING), 1)  # 进延迟队列
        dl, api, idx, item = agent._OC_PENDING[0]
        agent._OC_PENDING[0] = (time.time() - 1, api, idx, item)
        agent._oc_pending_flush()
        self.assertEqual(len(fake.puts), 2)
        self.assertEqual(fake.puts[1][1]["lcore"], 1750)
        self.assertEqual(fake.puts[1][1]["core"], 100)   # 合并保留当前值
        self.assertEqual(agent._OC_PENDING, [])

    def test_http_429_defers(self):
        import urllib.error
        fake = FakeAPI([_prof(0, 100, 1800, 810)])
        n = {"c": 0}

        def flaky(base, key, method, path, body=None, timeout=8):
            if method == "GET":
                return [dict(e) for e in fake.profiles]
            n["c"] += 1
            if n["c"] == 1:
                raise urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)
            return {"id": 0, "source": "api", "applied": ["core=+100 MHz"]}

        agent._peak_api = lambda: ("http://x", "k")
        agent._api_json = flaky
        agent.apply_oc_live({"items": [{"i": 0, "core": 100}]})
        self.assertEqual(n["c"], 1)
        self.assertEqual(len(agent._OC_PENDING), 1)
        dl, api, idx, item = agent._OC_PENDING[0]
        agent._OC_PENDING[0] = (time.time() - 1, api, idx, item)
        agent._oc_pending_flush()
        self.assertEqual(n["c"], 2)
        self.assertEqual(agent._OC_PENDING, [])

    def test_get_429_queues(self):
        import urllib.error
        fake = FakeAPI([_prof(0, 100, 1800, 810)])

        def get429(base, key, method, path, body=None, timeout=8):
            if method == "GET":
                raise urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)
            return fake(base, key, method, path, body, timeout)

        agent._peak_api = lambda: ("http://x", "k")
        agent._api_json = get429
        agent.apply_oc_live({"items": [{"i": 0, "core": 200}]})
        self.assertEqual(len(fake.puts), 0)
        self.assertEqual(len(agent._OC_PENDING), 1)

    def test_no_api_falls_back_to_nvidia_smi(self):
        cmds = []
        real = agent.run_ok
        agent._peak_api = lambda: None
        agent.run_ok = lambda c, timeout=8: (cmds.append(c), True)[1]
        try:
            agent.apply_oc_live({"items": [{"i": 1, "cap": 2700}]})
        finally:
            agent.run_ok = real
        joined = " ".join(" ".join(c) for c in cmds)
        self.assertIn("-lgc", joined)
        self.assertIn("2700", joined)


class TestReadOcOverlay(unittest.TestCase):
    def test_api_overlays_gpu_lists(self):
        real = (agent._peak_api, agent._api_json)
        agent._peak_api = lambda: ("http://x", "k")
        agent._api_json = FakeAPI([_prof(0, 100, 1800, 810), _prof(1, 400, 2850, 810)])
        try:
            out = agent.read_oc()
        finally:
            agent._peak_api, agent._api_json = real
        self.assertEqual(out["gpu_core"], "100,400")
        self.assertEqual(out["gpu_cap"], "1800,2850")
        self.assertEqual(out["gpu_mem"], "810,810")
        self.assertIn("+peakminer-API", out["source"])


class _Resp:
    def __init__(self, payload):
        self._p = payload

    def read(self):
        return self._p

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Op:
    def __init__(self, payload):
        self.payload = payload
        self.headers = []

    def open(self, req, timeout=4):
        self.headers.append({k.lower(): v for k, v in req.headers.items()})
        return _Resp(self.payload)


class TestMinerApiKey(unittest.TestCase):
    def setUp(self):
        self._api = agent._peak_api
        self._op = agent._LOOPBACK_OPENER
        agent._PEAK_API_CACHE["t"] = 0.0
        agent._PEAK_API_CACHE["v"] = None

    def tearDown(self):
        agent._peak_api = self._api
        agent._LOOPBACK_OPENER = self._op
        agent._PEAK_API_CACHE["t"] = 0.0
        agent._PEAK_API_CACHE["v"] = None

    def test_key_sent(self):
        import json as _j
        op = _Op(_j.dumps({"gpus": [{"id": 0, "hashrate": 7.0e13}]}).encode())
        agent._LOOPBACK_OPENER = op
        agent._peak_api = lambda: ("http://127.0.0.1:4068", "imgtool4068")
        d = agent.miner_api()
        self.assertEqual(d["gpus"][0]["hashrate"], 7.0e13)
        self.assertEqual(op.headers[0].get("x-api-key"), "imgtool4068")

    def test_no_key_fallback(self):
        import json as _j
        op = _Op(_j.dumps({"gpus": []}).encode())
        agent._LOOPBACK_OPENER = op
        agent._peak_api = lambda: None
        os.environ.pop("IMGTOOL_API_PORT", None)
        d = agent.miner_api()
        self.assertEqual(d, {"gpus": []})
        self.assertNotIn("x-api-key", op.headers[0])


if __name__ == "__main__":
    unittest.main()
