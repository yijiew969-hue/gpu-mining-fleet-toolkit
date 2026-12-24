"""局域网监控部署 (矿机端代理写入镜像) 的单元与端到端测试."""
import ast
import os
import shutil
import tempfile
import types
import unittest

from imgtool import monitor
from imgtool.apply import execute
from imgtool.image import open_image
from imgtool.inspect import inspect_system

SRC = "D:/imgtool-test/openwrt-ext4.img"
TOOLS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "tools")
have = os.path.exists(SRC) and os.path.exists(os.path.join(TOOLS, "debugfs.exe"))


def fake_info(init="systemd", has_python=True):
    return types.SimpleNamespace(init=init, has_python=has_python)


class TestMonitorPlan(unittest.TestCase):
    def test_agent_source_valid_python(self):
        path = monitor.agent_source_path()
        with open(path, encoding="utf-8") as f:
            src = f.read()
        ast.parse(src)                       # 语法必须有效
        for marker in ("--query-gpu", "IMGTOOL_OC_CONF", "--once",
                       "/report", "pci.bus_id"):
            self.assertIn(marker, src)

    def test_url_validation(self):
        self.assertEqual(
            monitor.validate_server_url("http://192.168.1.5:8788/"),
            "http://192.168.1.5:8788")
        # 不写端口 → 自动补默认端口 (否则代理走 80 端口, 收集端收不到)
        self.assertEqual(
            monitor.validate_server_url("http://192.168.1.5"),
            f"http://192.168.1.5:{monitor.DEFAULT_PORT}")
        self.assertEqual(
            monitor.validate_server_url("http://192.168.1.5/"),
            f"http://192.168.1.5:{monitor.DEFAULT_PORT}")
        # 已写端口保持不变
        self.assertEqual(
            monitor.validate_server_url("http://192.168.1.5:9999"),
            "http://192.168.1.5:9999")
        # 不写 scheme → 自动补 http:// (工具不再强制用户手写)
        self.assertEqual(
            monitor.validate_server_url("192.168.1.5"),
            f"http://192.168.1.5:{monitor.DEFAULT_PORT}")
        self.assertEqual(
            monitor.validate_server_url("192.168.1.5:9000"),
            "http://192.168.1.5:9000")
        self.assertEqual(
            monitor.validate_server_url("192.168.1.5/"),
            f"http://192.168.1.5:{monitor.DEFAULT_PORT}")
        # 已写端口保持不变
        self.assertEqual(
            monitor.validate_server_url("http://192.168.1.5:9999"),
            "http://192.168.1.5:9999")
        for bad in ("", "ftp://x:1", "http://", "http://a b:1",
                    "http://x:99999", "192.168.1.5:99999"):
            with self.assertRaises(ValueError, msg=bad):
                monitor.validate_server_url(bad)

    def test_url_without_port_autofill_warns(self):
        """未写端口时: 写入镜像的地址带默认端口, 且给出告警."""
        plan = monitor.build_monitor_plan(
            fake_info(), server_url="http://192.168.1.5")
        self.assertEqual(plan.files_put[monitor.SERVER_PATH],
                         b"http://192.168.1.5:8788\n")
        self.assertTrue(any("端口" in w for w in plan.warnings))
        # 写了端口则不多嘴
        plan2 = monitor.build_monitor_plan(
            fake_info(), server_url="http://192.168.1.5:8788")
        self.assertFalse(any("自动补" in w for w in plan2.warnings))

    def test_plan_contents_systemd(self):
        plan = monitor.build_monitor_plan(fake_info(), server_url=
                                          "http://192.168.1.5:8788")
        self.assertTrue(plan.files_put[monitor.AGENT_PATH].startswith(
            b"#!/usr/bin/env python3"))
        self.assertEqual(plan.chmod[monitor.AGENT_PATH], 0o755)
        self.assertEqual(plan.files_put[monitor.SERVER_PATH],
                         b"http://192.168.1.5:8788\n")
        self.assertIn(monitor.AGENT_DIR, plan.dirs_mkdir)
        unit = plan.files_put["/etc/systemd/system/imgtool-agent.service"] \
            .decode()
        # 常驻服务: Type=simple + 崩溃自愈, 而不是 oneshot+启动超时;
        # 2026-12 矿队规格: Restart=always/5s + 服务器地址进 Environment
        self.assertIn("Type=simple", unit)
        self.assertNotIn("TimeoutStartSec", unit)
        self.assertIn("Restart=always", unit)
        self.assertIn("RestartSec=5", unit)
        self.assertIn("Environment=IMGTOOL_AGENT_SERVER="
                      "http://192.168.1.5:8788", unit)
        self.assertIn("ExecStart=/opt/imgtool-agent/agent.py", unit)
        self.assertIn("After=network-online.target", unit)
        self.assertIn("/etc/systemd/system/multi-user.target.wants/"
                      "imgtool-agent.service", plan.symlinks)

    def test_plan_sysv_background(self):
        plan = monitor.build_monitor_plan(fake_info(init="sysv"),
                                          server_url="http://10.0.0.2:8788")
        init = plan.files_put["/etc/init.d/imgtool-agent"].decode()
        self.assertIn("/opt/imgtool-agent/agent.py >/dev/null 2>&1 &", init)
        self.assertEqual(plan.chmod["/etc/init.d/imgtool-agent"], 0o755)

    def test_no_python_warns(self):
        plan = monitor.build_monitor_plan(fake_info(has_python=False),
                                          server_url="http://10.0.0.2:8788")
        self.assertTrue(any("python3" in w for w in plan.warnings))
        # 仍然部署 (用户可能先补 python 再启用)


@unittest.skipUnless(have, "需要镜像与 tools/")
class TestMonitorEndToEnd(unittest.TestCase):
    def test_agent_written_and_read_back(self):
        work = tempfile.mkdtemp(prefix="imgtool-monitor-")
        try:
            img = os.path.join(work, "o.img")
            shutil.copyfile(SRC, img)
            li = open_image(img)
            self.addCleanup(li.close)
            info = inspect_system(li.ext4)
            from imgtool.monitor import build_monitor_plan
            plan = build_monitor_plan(
                info, server_url="http://192.168.2.100:8788")
            res = execute(img, li.rootfs_offset, li.rootfs.size_bytes,
                          plan, TOOLS, os.path.join(work, "apply"))
            self.assertTrue(res.ok, res.warnings)
            # 重新打开读回
            l2 = open_image(img)
            self.addCleanup(l2.close)
            with open(monitor.agent_source_path(), "rb") as f:
                src = f.read()
            self.assertEqual(
                l2.ext4.read_file("/opt/imgtool-agent/agent.py"), src)
            self.assertEqual(
                l2.ext4.read_file("/opt/imgtool-agent/server"),
                b"http://192.168.2.100:8788\n")
            # 按镜像实际 init 断言自启项 (OpenWrt 夹具 = procd)
            self.assertEqual(info.init, "procd")
            init = l2.ext4.read_file("/etc/init.d/imgtool-agent").decode()
            self.assertIn("/opt/imgtool-agent/agent.py", init)
            self.assertTrue(
                l2.ext4.exists("/etc/rc.d/S99imgtool-agent"))
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
