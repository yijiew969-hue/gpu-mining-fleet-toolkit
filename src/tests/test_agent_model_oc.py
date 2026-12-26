"""agent.apply_oc 合并保留写 + MODEL_* 型号折算 (12-26 面板下发覆盖 conf 的修复)."""
import os
import tempfile
import unittest

from imgtool import agent


class TestModelMapValue(unittest.TestCase):
    PATS = ["RTX 3070 Laptop GPU", "RTX 5070 Ti", "RTX 5070 Ti", "RTX 5070 Ti"]

    def test_mixed_builds_map(self):
        self.assertEqual(
            agent._model_map_value("100,400,400,400", self.PATS),
            "RTX 3070 Laptop GPU=100,RTX 5070 Ti=400")

    def test_uniform_is_none(self):
        self.assertIsNone(agent._model_map_value("400,400,400,400", self.PATS))

    def test_empty_is_none(self):
        self.assertIsNone(agent._model_map_value("", self.PATS))
        self.assertIsNone(agent._model_map_value("100,400", None))

    def test_conflict_keeps_positional(self):
        # 同型号两槽取值不同 → 型号映射折叠会丢每卡差异 → 返回 None 走位置式
        self.assertIsNone(
            agent._model_map_value("400,450", ["RTX 5070 Ti", "RTX 5070 Ti"]))
        # 同型号同值 + 别型号不同值 → 正常折叠
        self.assertEqual(
            agent._model_map_value("100,400,400", ["RTX A", "RTX B", "RTX B"]),
            "RTX A=100,RTX B=400")

    def test_empty_slot_skipped(self):
        self.assertEqual(
            agent._model_map_value("100,,400", ["A", "B", "C"]),
            "A=100,C=400")

    def test_extra_slots_ignored(self):
        self.assertEqual(
            agent._model_map_value("100,400,300", ["A", "B"]),
            "A=100,B=400")


class TestApplyOcMerge(unittest.TestCase):
    CMD = {"core": "150", "mem": "810", "power": "", "cap": "",
           "core_mode": "offset", "mem_mode": "lock", "power_mode": "limit",
           "gpu_core": "100,400,400,400", "gpu_mem": "", "gpu_power": "",
           "gpu_cap": "1700,2850,2850,2850"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conf = os.path.join(self.tmp.name, "imgtool-oc.conf")
        self._oc = agent.OC_CONF
        self._gp = agent._gpu_patterns
        self._ro = agent.run_ok
        agent.OC_CONF = self.conf
        agent.run_ok = lambda *a, **k: True

    def tearDown(self):
        agent.OC_CONF = self._oc
        agent._gpu_patterns = self._gp
        agent.run_ok = self._ro
        self.tmp.cleanup()

    def _write(self, text):
        with open(self.conf, "w") as f:
            f.write(text)

    def _read(self):
        out = {}
        with open(self.conf) as f:
            for l in f:
                l = l.strip()
                if l and "=" in l:
                    k, v = l.split("=", 1)
                    out[k] = v
        return out

    def test_preserves_unknown_and_builds_model(self):
        self._write("DEV_MODE=index\nMODEL_CORE=old-value\nCORE=9\n")
        agent._gpu_patterns = lambda: ["RTX 3070 Laptop GPU", "RTX 5070 Ti",
                                       "RTX 5070 Ti", "RTX 5070 Ti"]
        agent.apply_oc(dict(self.CMD))
        got = self._read()
        self.assertEqual(got["DEV_MODE"], "index")
        self.assertEqual(got["GPU_CORE"], "100,400,400,400")
        self.assertEqual(got["MODEL_CORE"],
                         "RTX 3070 Laptop GPU=100,RTX 5070 Ti=400")
        self.assertEqual(got["MODEL_CAP"],
                         "RTX 3070 Laptop GPU=1700,RTX 5070 Ti=2850")
        self.assertEqual(got["CORE"], "150")

    def test_clears_model_when_uniform(self):
        self._write("MODEL_CORE=stale\n")
        agent._gpu_patterns = lambda: ["RTX 5070 Ti", "RTX 5070 Ti"]
        agent.apply_oc(dict(self.CMD, gpu_core="400,400", gpu_cap="2850,2850"))
        got = self._read()
        self.assertNotIn("MODEL_CORE", got)
        self.assertNotIn("MODEL_CAP", got)
        self.assertEqual(got["GPU_CORE"], "400,400")

    def test_keeps_model_when_names_unavailable(self):
        self._write("MODEL_CORE=keepme\n")
        agent._gpu_patterns = lambda: None
        agent.apply_oc(dict(self.CMD))
        self.assertEqual(self._read().get("MODEL_CORE"), "keepme")

    def test_removes_model_when_list_cleared(self):
        self._write("MODEL_CORE=stale\nGPU_CORE=1,2\n")
        agent._gpu_patterns = lambda: ["A", "B"]
        agent.apply_oc(dict(self.CMD, gpu_core="", gpu_cap=""))
        got = self._read()
        self.assertNotIn("MODEL_CORE", got)
        self.assertEqual(got["GPU_CORE"], "")


if __name__ == "__main__":
    unittest.main()
