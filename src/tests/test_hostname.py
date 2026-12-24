"""自定义设备名称 (主机名): 校验 + 各发行版写入 + 批量命名规则.

主机名即矿机上报名的来源 (挖矿软件常取 $(hostname)).
RED: 先写测试.
"""
import unittest

from imgtool.inspect import SystemInfo
from imgtool.netcfg import hostnames_for_ips
from imgtool.plan import build_hostname_plan, validate_hostname


def _info(**kw):
    base = dict(distro_id="debian", init="systemd")
    base.update(kw)
    return SystemInfo(**base)


class TestValidate(unittest.TestCase):
    def test_valid(self):
        for n in ("rig-01", "RIG1", "miner01", "a", "node-1-2"):
            self.assertEqual(validate_hostname(n), n)

    def test_strips_whitespace(self):
        self.assertEqual(validate_hostname("  rig-01 \n"), "rig-01")

    def test_invalid(self):
        for bad in ("", "   ", "-rig", "rig-", "a_b", "a b", "a.b",
                    "x" * 64, "矿机01", "rig;rm"):
            with self.assertRaises(ValueError, msg=bad):
                validate_hostname(bad)


class TestHostnamePlan(unittest.TestCase):
    def test_hostname_and_hosts_written(self):
        plan = build_hostname_plan(
            _info(), "rig-01",
            files={"/etc/hostname": b"oldhost\n",
                   "/etc/hosts": b"127.0.0.1 localhost\n127.0.1.1 oldhost\n"})
        self.assertEqual(plan.files_put["/etc/hostname"], b"rig-01\n")
        hosts = plan.files_put["/etc/hosts"].decode()
        self.assertIn("127.0.1.1 rig-01", hosts)
        self.assertNotIn("oldhost", hosts)
        self.assertIn("127.0.0.1 localhost", hosts)     # 其余保留

    def test_hosts_no_127011_appends(self):
        plan = build_hostname_plan(
            _info(), "rig-01",
            files={"/etc/hosts": b"127.0.0.1 localhost\n"})
        hosts = plan.files_put["/etc/hosts"].decode()
        self.assertIn("127.0.1.1 rig-01", hosts)

    def test_hosts_missing_creates(self):
        plan = build_hostname_plan(_info(), "rig-01", files={})
        hosts = plan.files_put["/etc/hosts"].decode()
        self.assertIn("127.0.0.1 localhost", hosts)
        self.assertIn("127.0.1.1 rig-01", hosts)
        self.assertEqual(plan.files_put["/etc/hostname"], b"rig-01\n")

    def test_openwrt_uci(self):
        sysc = ("config system\n"
                "\toption hostname 'OpenWrt'\n"
                "\toption timezone 'CST-8'\n")
        plan = build_hostname_plan(
            _info(distro_id="openwrt", init="procd"), "rig-01",
            files={"/etc/config/system": sysc.encode()})
        out = plan.files_put["/etc/config/system"].decode()
        self.assertIn("option hostname 'rig-01'", out)
        self.assertNotIn("OpenWrt'", out.split("option timezone")[0])
        self.assertIn("option timezone 'CST-8'", out)   # 其余不动
        self.assertEqual(plan.files_put["/etc/hostname"], b"rig-01\n")

    def test_openwrt_uci_insert_when_no_hostname_opt(self):
        sysc = "config system\n\toption timezone 'CST-8'\n"
        plan = build_hostname_plan(
            _info(distro_id="openwrt"), "rig-01",
            files={"/etc/config/system": sysc.encode()})
        out = plan.files_put["/etc/config/system"].decode()
        self.assertIn("config system", out)
        self.assertIn("option hostname 'rig-01'", out)
        # 插在 config system 段内 (timezone 之前)
        self.assertLess(out.index("hostname"), out.index("timezone"))

    def test_cloud_init_warns(self):
        plan = build_hostname_plan(
            _info(cloud_init=True), "rig-01", files={})
        self.assertTrue(any("cloud-init" in w for w in plan.warnings),
                        plan.warnings)

    def test_invalid_name_raises(self):
        with self.assertRaises(ValueError):
            build_hostname_plan(_info(), "bad_name", files={})


class TestBatchNames(unittest.TestCase):
    def test_suffix_by_last_octet(self):
        ips = ["192.168.2.10", "192.168.2.11"]
        self.assertEqual(hostnames_for_ips("rig", ips),
                         ["rig-10", "rig-11"])

    def test_empty_base_returns_empty(self):
        self.assertEqual(hostnames_for_ips("", ["192.168.2.10"]), [])

    def test_invalid_base_raises(self):
        with self.assertRaises(ValueError):
            hostnames_for_ips("bad_name", ["192.168.2.10"])
        with self.assertRaises(ValueError):
            # 生成名也要合法: 前缀超长 + 后缀会超 63
            hostnames_for_ips("x" * 60, ["192.168.2.250"])


if __name__ == "__main__":
    unittest.main()
