"""固定 IP 配置: 按镜像的网络管理器生成对应配置.

RED: 先写测试再实现 imgtool/netcfg.py
"""
import unittest

from imgtool.inspect import detect_net_manager
from imgtool.netcfg import (NetOptions, build_net_plan, ips_from_subnet,
                            netmask_of)


class TestValidate(unittest.TestCase):
    def test_ip_prefix_parsed(self):
        o = NetOptions(ip_prefix="192.168.1.50/24", gateway="192.168.1.1",
                       dns="1.1.1.1 8.8.8.8")
        ip, pfx, gw, dns = o.parsed()
        self.assertEqual((ip, pfx, gw), ("192.168.1.50", 24, "192.168.1.1"))
        self.assertEqual(dns, ["1.1.1.1", "8.8.8.8"])

    def test_bare_ip_defaults_24(self):
        ip, pfx, _, _ = NetOptions(ip_prefix="10.0.0.5").parsed()
        self.assertEqual((ip, pfx), ("10.0.0.5", 24))

    def test_dns_comma_separated(self):
        _, _, _, dns = NetOptions(ip_prefix="1.2.3.4/24", dns="9.9.9.9,8.8.4.4").parsed()
        self.assertEqual(dns, ["9.9.9.9", "8.8.4.4"])

    def test_bad_ip_rejected(self):
        for bad in ("", "999.1.1.1/24", "1.2.3", "abc/24", "1.2.3.4/33", "1.2.3.4/x"):
            with self.assertRaises(ValueError, msg=bad):
                NetOptions(ip_prefix=bad).parsed()

    def test_bad_gateway_rejected(self):
        with self.assertRaises(ValueError):
            NetOptions(ip_prefix="1.2.3.4/24", gateway="1.2.3.999").parsed()

    def test_netmask_of(self):
        self.assertEqual(netmask_of(24), "255.255.255.0")
        self.assertEqual(netmask_of(16), "255.255.0.0")
        self.assertEqual(netmask_of(32), "255.255.255.255")
        self.assertEqual(netmask_of(0), "0.0.0.0")


def opts(iface="eth0", ip="192.168.1.50/24", gw="192.168.1.1", dns="1.1.1.1"):
    return NetOptions(iface=iface, ip_prefix=ip, gateway=gw, dns=dns)


class TestOpenWrt(unittest.TestCase):
    def test_uci_defaults_script(self):
        plan = build_net_plan("openwrt", opts(iface=""), files={})
        path = "/etc/uci-defaults/99-imgtool-static"
        self.assertIn(path, plan.files_put)
        body = plan.files_put[path].decode()
        self.assertIn("uci set network.lan.ipaddr='192.168.1.50'", body)
        self.assertIn("uci set network.lan.netmask='255.255.255.0'", body)
        self.assertIn("uci set network.lan.proto='static'", body)
        self.assertIn("uci commit network", body)
        self.assertTrue(body.rstrip().endswith("exit 0"))
        self.assertEqual(plan.chmod.get(path), 0o755)

    def test_openwrt_wan_section(self):
        plan = build_net_plan("openwrt", opts(iface="wan", ip="10.1.1.2/24"), files={})
        body = plan.files_put["/etc/uci-defaults/99-imgtool-static"].decode()
        self.assertIn("network.wan.ipaddr='10.1.1.2'", body)

    def test_openwrt_gateway_dns_warned_not_applied(self):
        plan = build_net_plan("openwrt", opts(iface=""), files={})
        self.assertTrue(any("网关" in w or "DNS" in w or "不" in w
                            for w in plan.warnings), plan.warnings)


class TestIfupdown(unittest.TestCase):
    BASE = (b"# interfaces(5)\nauto lo\niface lo inet loopback\n\n"
            b"allow-hotplug eth0\niface eth0 inet dhcp\n")

    def test_replace_dhcp_stanza(self):
        plan = build_net_plan("ifupdown", opts(), files={"/etc/network/interfaces": self.BASE})
        out = plan.files_put["/etc/network/interfaces"].decode()
        self.assertNotIn("inet dhcp", out)
        self.assertIn("iface eth0 inet static", out)
        self.assertIn("address 192.168.1.50/24", out)
        self.assertIn("gateway 192.168.1.1", out)
        self.assertIn("dns-nameservers 1.1.1.1", out)
        # 其他行保留
        self.assertIn("iface lo inet loopback", out)

    def test_append_when_no_stanza(self):
        plan = build_net_plan("ifupdown", opts(iface="ens3"),
                              files={"/etc/network/interfaces": b"auto lo\niface lo inet loopback\n"})
        out = plan.files_put["/etc/network/interfaces"].decode()
        self.assertIn("auto ens3", out)
        self.assertIn("iface ens3 inet static", out)

    def test_discover_iface_when_empty(self):
        base = b"auto lo\niface lo inet loopback\niface enp2s0 inet dhcp\n"
        plan = build_net_plan("ifupdown", opts(iface=""),
                              files={"/etc/network/interfaces": base})
        out = plan.files_put["/etc/network/interfaces"].decode()
        self.assertIn("iface enp2s0 inet static", out)

    def test_missing_file_creates_new(self):
        plan = build_net_plan("ifupdown", opts(iface="eth1"), files={})
        out = plan.files_put["/etc/network/interfaces"].decode()
        self.assertIn("iface eth1 inet static", out)

    def test_unknown_iface_hint_warns(self):
        plan = build_net_plan("ifupdown", opts(iface=""), files={})
        self.assertTrue(any("eth0" in w for w in plan.warnings), plan.warnings)


class TestDhcpcd(unittest.TestCase):
    def test_interface_block(self):
        plan = build_net_plan("dhcpcd", opts(iface="eth0"),
                              files={"/etc/dhcpcd.conf": b"# dhcpcd\n"})
        body = plan.files_append["/etc/dhcpcd.conf"].decode()
        self.assertIn("interface eth0", body)
        self.assertIn("static ip_address=192.168.1.50/24", body)
        self.assertIn("static routers=192.168.1.1", body)
        self.assertIn("static domain_name_servers=1.1.1.1", body)

    def test_global_when_no_iface(self):
        plan = build_net_plan("dhcpcd", opts(iface=""),
                              files={"/etc/dhcpcd.conf": b"# dhcpcd\n"})
        body = plan.files_append["/etc/dhcpcd.conf"].decode()
        self.assertNotIn("interface ", body)
        self.assertIn("static ip_address=", body)

    def test_discover_from_existing_block(self):
        base = b"# dhcpcd\ninterface eth1\n"
        plan = build_net_plan("dhcpcd", opts(iface=""), files={"/etc/dhcpcd.conf": base})
        body = plan.files_append["/etc/dhcpcd.conf"].decode()
        self.assertIn("interface eth1", body)


class TestNetplan(unittest.TestCase):
    def test_yaml_written_0600(self):
        plan = build_net_plan("netplan", opts(iface="eth0"), files={})
        path = "/etc/netplan/60-imgtool-static.yaml"
        self.assertIn(path, plan.files_put)
        body = plan.files_put[path].decode()
        self.assertIn("version: 2", body)
        self.assertIn("addresses:", body)
        self.assertIn("192.168.1.50/24", body)
        self.assertIn("via: 192.168.1.1", body)
        self.assertIn("1.1.1.1", body)
        self.assertIn("name: eth0", body)
        self.assertEqual(plan.chmod.get(path), 0o600)

    def test_empty_iface_single_all_lan_rule(self):
        """网卡名留空 → 仅一条规则匹配所有有线网卡 (不能多条重叠通配).

        netplan 里同一接口命中多个 ID 会冲突, 所以必须一条:
        match.name 用 "en*,eth*" 同时覆盖 systemd 可预测命名与老式命名。
        """
        plan = build_net_plan("netplan", opts(iface=""), files={})
        body = plan.files_put["/etc/netplan/60-imgtool-static.yaml"].decode()
        # 只有一个 ethernets 子条目
        self.assertEqual(body.count("      match:"), 1)
        self.assertIn('name: "en*,eth*"', body)
        # 不应出现会重叠的多条通配
        for bad in ('name: "en*"\n', 'name: "enp*"', 'name: "ens*"',
                    'name: "eno*"', 'name: "eth*"\n'):
            self.assertNotIn(bad, body, bad)
        self.assertIn("192.168.1.50/24", body)
        # 夹具显式给了 dns，应原样写入
        self.assertIn("1.1.1.1", body)

    def test_empty_iface_default_dns(self):
        """未填 DNS → 自动用常用 DNS (否则解析不了矿池域名)."""
        plan = build_net_plan("netplan", opts(iface="", dns=""), files={})
        body = plan.files_put["/etc/netplan/60-imgtool-static.yaml"].decode()
        self.assertIn("223.5.5.5", body)
        self.assertIn("119.29.29.29", body)

    def test_conflicting_dhcp_file_disabled(self):
        files = {"/etc/netplan/50-cloud-init.yaml":
                 b"network:\n  version: 2\n  ethernets:\n    eth0:\n      dhcp4: true\n"}
        plan = build_net_plan("netplan", opts(iface="eth0"), files=files)
        # 明确指定了 eth0 且冲突文件里就有 eth0 → 改名禁用
        disabled = [k for k in plan.files_put if k.endswith(".imgtool-off")]
        self.assertEqual(disabled, ["/etc/netplan/50-cloud-init.yaml.imgtool-off"])
        # 原文件删除 (改名语义: rm 旧 + put 新)
        self.assertIn("/etc/netplan/50-cloud-init.yaml", plan.files_rm)
        self.assertEqual(plan.files_put["/etc/netplan/50-cloud-init.yaml.imgtool-off"],
                         files["/etc/netplan/50-cloud-init.yaml"])
        self.assertTrue(any("禁用" in w for w in plan.warnings))

    def test_dhcp_disabled_with_backup_when_iface_unspecified(self):
        """未指定网卡名: 本工具规则覆盖所有有线网卡, 必须禁用镜像自带 DHCP。

        但必须**改名备份** (可恢复), 不能直接删 —— 上一个是「删了导致没网」的 bug。
        """
        files = {"/etc/netplan/50-cloud-init.yaml":
                 b"network:\n  version: 2\n  ethernets:\n    enp2s0:\n      dhcp4: true\n"}
        plan = build_net_plan("netplan", opts(iface=""), files=files)
        # 原文件被移除 (netplan 只读 *.yaml)
        self.assertIn("/etc/netplan/50-cloud-init.yaml", plan.files_rm)
        # 但内容改名保留, 可手工改回恢复
        bak = "/etc/netplan/50-cloud-init.yaml.imgtool-off"
        self.assertEqual(plan.files_put[bak],
                         files["/etc/netplan/50-cloud-init.yaml"])
        self.assertTrue(any("如需恢复" in w for w in plan.warnings))

    def test_dhcp_kept_when_iface_mismatch(self):
        """指定了网卡名但冲突文件里是别的网卡 → 也不该删 (会误伤)."""
        files = {"/etc/netplan/50-cloud-init.yaml":
                 b"network:\n  version: 2\n  ethernets:\n    eth0:\n      dhcp4: true\n"}
        plan = build_net_plan("netplan", opts(iface="enp2s0"), files=files)
        self.assertEqual(plan.files_rm, [])
        self.assertEqual([k for k in plan.files_put if k.endswith(".imgtool-off")], [])

    def test_unrelated_yaml_kept(self):
        files = {"/etc/netplan/70-vlan.yaml":
                 b"network:\n  version: 2\n  vlans:\n    eth0.10: {id: 10}\n"}
        plan = build_net_plan("netplan", opts(), files=files)
        disabled = [k for k in plan.files_put if k.endswith(".imgtool-off")]
        self.assertEqual(disabled, [])


class TestNetworkd(unittest.TestCase):
    def test_network_file(self):
        plan = build_net_plan("systemd-networkd", opts(iface="eth0"), files={})
        path = "/etc/systemd/network/00-imgtool-static.network"
        self.assertIn(path, plan.files_put)
        body = plan.files_put[path].decode()
        self.assertIn("[Match]", body)
        self.assertIn("Name=eth0", body)
        self.assertIn("Address=192.168.1.50/24", body)
        self.assertIn("Gateway=192.168.1.1", body)
        self.assertIn("DNS=1.1.1.1", body)

    def test_empty_iface_matches_by_type(self):
        """网卡名留空 → 按 Type=ether 匹配, 不用 Name=en* eth*。

        事故: 基础镜像那条 DHCP 配置写 Name=en* eth*, 目标机网卡若命名不同
        (或命名规则不一样), networkd 直接不配置它 → 拿不到 IP → 路由器和
        监控都看不到这台机器。Type=ether 与名字无关, 换主板/网卡都不失效。
        """
        plan = build_net_plan("systemd-networkd", opts(iface=""), files={})
        body = plan.files_put["/etc/systemd/network/00-imgtool-static.network"].decode()
        self.assertIn("Type=ether", body)
        self.assertNotIn("Name=en* eth*", body)

    def test_explicit_iface_still_uses_name(self):
        """用户显式填了网卡名时, 仍然按名字匹配 (尊重用户输入)。"""
        plan = build_net_plan("systemd-networkd", opts(iface="eth0"), files={})
        body = plan.files_put["/etc/systemd/network/00-imgtool-static.network"].decode()
        self.assertIn("Name=eth0", body)

    def test_netfix_installed_and_enabled(self):
        """systemd-networkd 系统要装"首启网络自愈"并 enable。

        事故: 刷完机后机器完全没网(路由器看不到、监控看不到), 而矿板无核显
        看不到屏幕, 只能靠猜。加了自愈后: 拿不到 IP 会强制 link up + 重启
        networkd 重试, 并把诊断写到 EFI 分区 NETFIX.TXT (拆盘插 Windows 可读)。
        """
        plan = build_net_plan("systemd-networkd", opts(), files={})
        self.assertIn("/usr/sbin/imgtool-netfix", plan.files_put)
        self.assertEqual(plan.chmod["/usr/sbin/imgtool-netfix"], 0o755)
        self.assertIn("/etc/systemd/system/imgtool-netfix.service", plan.files_put)
        self.assertIn(
            "/etc/systemd/system/multi-user.target.wants/imgtool-netfix.service",
            plan.symlinks)
        body = plan.files_put["/usr/sbin/imgtool-netfix"].decode()
        self.assertIn("NETFIX.TXT", body)      # 诊断要能落到 EFI 分区
        self.assertIn("carrier", body)         # 要能区分"网线没插"和"没拿到IP"

    def test_netfix_not_installed_for_openwrt(self):
        """OpenWrt 用 uci/procd, 不该塞 systemd 服务进去。"""
        plan = build_net_plan("openwrt", opts(), files={})
        self.assertNotIn("/usr/sbin/imgtool-netfix", plan.files_put)

    def test_wsl_resolv_conf_is_rewritten(self):
        """构建环境(WSL)留下的 resolv.conf 必须被重写, 否则 DNS 全挂。"""
        plan = build_net_plan("systemd-networkd", opts(), files={
            "/etc/resolv.conf":
                b"# This file was automatically generated by WSL.\n"
                b"nameserver 172.30.64.1\n"})
        rc = plan.files_put["/etc/resolv.conf"].decode()
        self.assertNotIn("172.30.64.1", rc)
        self.assertIn("223.5.5.5", rc)

    def test_enable_networkd_from_unit_install(self):
        unit = (b"[Unit]\nDescription=x\n\n"
                b"[Install]\nWantedBy=multi-user.target\n")
        plan = build_net_plan("systemd-networkd", opts(),
                              files={"/lib/systemd/system/systemd-networkd.service": unit})
        link = "/etc/systemd/system/multi-user.target.wants/systemd-networkd.service"
        self.assertEqual(plan.symlinks.get(link),
                         "/lib/systemd/system/systemd-networkd.service")

    def test_conflicting_dhcp_network_disabled(self):
        files = {"/etc/systemd/network/10-dhcp.network":
                 b"[Match]\nName=eth0\n\n[Network]\nDHCP=yes\n"}
        plan = build_net_plan("systemd-networkd", opts(iface="eth0"), files=files)
        disabled = [k for k in plan.files_put if k.endswith(".imgtool-off")]
        self.assertEqual(disabled,
                         ["/etc/systemd/network/10-dhcp.network.imgtool-off"])


class TestNetworkManager(unittest.TestCase):
    def test_keyfile(self):
        plan = build_net_plan("networkmanager", opts(iface="eth0"), files={})
        path = "/etc/NetworkManager/system-connections/90-imgtool-static.nmconnection"
        self.assertIn(path, plan.files_put)
        body = plan.files_put[path].decode()
        self.assertIn("method=manual", body)
        self.assertIn("address1=192.168.1.50/24,192.168.1.1", body)
        self.assertIn("interface-name=eth0", body)
        self.assertEqual(plan.chmod.get(path), 0o600)

    def test_empty_iface_omits_match(self):
        plan = build_net_plan("networkmanager", opts(iface=""), files={})
        body = list(plan.files_put.values())[0].decode()
        self.assertNotIn("interface-name", body)

    def test_dhcp_keyfile_disabled(self):
        conn = ("/etc/NetworkManager/system-connections/cloud-init.nmconnection",
                b"[connection]\nid=cloud-init\ntype=ethernet\ninterface-name=eth0\n\n"
                b"[ipv4]\nmethod=auto\n")
        plan = build_net_plan("networkmanager", opts(iface="eth0"),
                              files={conn[0]: conn[1]})
        disabled = [k for k in plan.files_put if k.endswith(".imgtool-off")]
        self.assertEqual(disabled, [conn[0] + ".imgtool-off"])


class TestUnknown(unittest.TestCase):
    def test_unknown_manager_raises(self):
        with self.assertRaises(ValueError):
            build_net_plan("unknown", opts(), files={})


class TestIpsFromSubnet(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(ips_from_subnet("192.168.2.x", 10, 3),
                         ["192.168.2.10", "192.168.2.11", "192.168.2.12"])
        self.assertEqual(ips_from_subnet("192.168.2", 1, 2),
                         ["192.168.2.1", "192.168.2.2"])
        self.assertEqual(ips_from_subnet("10.0.7.X", 200, 1), ["10.0.7.200"])

    def test_single(self):
        self.assertEqual(ips_from_subnet("172.16.5.x", 50, 1),
                         ["172.16.5.50"])

    def test_bad_subnet(self):
        for bad in ("", "192.168.2.50", "10.0", "192.168.256.x", "abc"):
            with self.assertRaises(ValueError, msg=bad):
                ips_from_subnet(bad, 1, 1)

    def test_bad_range(self):
        with self.assertRaises(ValueError):
            ips_from_subnet("192.168.2.x", 0, 1)      # .0 为网络地址
        with self.assertRaises(ValueError):
            ips_from_subnet("192.168.2.x", 254, 2)     # 超出 .254
        with self.assertRaises(ValueError):
            ips_from_subnet("192.168.2.x", 10, 0)      # 数量 0
        with self.assertRaises(ValueError):
            ips_from_subnet("192.168.2.x", 10, 999)


class TestNetcfgBatchCli(unittest.TestCase):
    def test_cli_batch_args_parse(self):
        from imgtool.cli import main
        # 仅验证参数存在与解析, 不执行 (image 不存在也不会在此步报错)
        import argparse
        import imgtool.cli as cli
        ap_args = ["batch", "nonexistent.img", "--subnet", "192.168.2",
                   "--start", "10", "--count", "2", "--password", "x"]
        # 解析路径: 构造 parser 逻辑跑一遍
        from unittest import mock
        with mock.patch.object(cli, "cmd_batch",
                               return_value=0) as mb:
            rc = cli.main(ap_args)
        self.assertEqual(rc, 0)
        self.assertTrue(mb.called)


class DetectVol:
    """detect_net_manager 用的最小桩: dict 文件 + 目录集合."""

    def __init__(self, files=None, dirs=()):
        self.files = dict(files or {})
        self.dirs = set(dirs)

    def exists(self, path):
        return path in self.files or path in self.dirs

    def isdir(self, path):
        return path in self.dirs

    def listdir(self, path):
        if path not in self.dirs:
            raise FileNotFoundError(path)
        return sorted({f.rsplit("/", 1)[1] for f in self.files
                       if f.startswith(path.rstrip("/") + "/")})

    def read_file(self, path):
        if path in self.files:
            return self.files[path]
        if path in self.dirs:
            raise IsADirectoryError(path)
        raise FileNotFoundError(path)


def _info(**kw):
    from imgtool.inspect import SystemInfo
    return SystemInfo(**kw)


class TestDetect(unittest.TestCase):
    def test_openwrt(self):
        v = DetectVol(files={"/etc/openwrt_release": b"DISTRIB_ID='OpenWrt'\n"},
                      dirs={"/etc/config"})
        self.assertEqual(detect_net_manager(v, _info(distro_id="openwrt",
                                                     init="procd"))[0], "openwrt")

    def test_netplan(self):
        v = DetectVol(dirs={"/etc/netplan"})
        self.assertEqual(detect_net_manager(v, _info())[0], "netplan")

    def test_ifupdown_with_hint(self):
        v = DetectVol(files={"/etc/network/interfaces":
                             b"auto lo\niface lo inet loopback\niface ens3 inet dhcp\n"})
        mgr, hint = detect_net_manager(v, _info())
        self.assertEqual(mgr, "ifupdown")
        self.assertEqual(hint, "ens3")

    def test_loopback_only_falls_through(self):
        # 只有 lo stanza (RPi 风格) → 不算 ifupdown, 落到 dhcpcd
        v = DetectVol(files={"/etc/network/interfaces": b"auto lo\niface lo inet loopback\n",
                             "/etc/dhcpcd.conf": b"interface eth0\n"})
        mgr, hint = detect_net_manager(v, _info())
        self.assertEqual((mgr, hint), ("dhcpcd", "eth0"))

    def test_networkmanager(self):
        v = DetectVol(dirs={"/etc/NetworkManager"})
        self.assertEqual(detect_net_manager(v, _info())[0], "networkmanager")

    def test_systemd_networkd_fallback(self):
        v = DetectVol(files={"/usr/lib/systemd/systemd": b""})
        self.assertEqual(detect_net_manager(v, _info(init="systemd"))[0],
                         "systemd-networkd")

    def test_unknown(self):
        self.assertEqual(detect_net_manager(DetectVol(), _info())[0], "unknown")

    def test_real_openwrt_image_detect(self):
        import os
        from imgtool.inspect import inspect_system
        from imgtool.image import open_image
        root = r"D:/imgtool-test/openwrt-ext4.img"
        if not os.path.exists(root):
            self.skipTest("无 OpenWrt 夹具")
        li = open_image(root)
        try:
            info = inspect_system(li.ext4)
            self.assertEqual(info.net_manager, "openwrt")
        finally:
            li.close()


class _StubVol:
    """最小 ext4 桩: 只有 read_file / listdir。"""

    def __init__(self, files):
        self.files = files

    def read_file(self, p):
        if p in self.files:
            return self.files[p]
        raise FileNotFoundError(p)

    def listdir(self, p):
        pre = p.rstrip("/") + "/"
        got = [k[len(pre):] for k in self.files
               if k.startswith(pre) and "/" not in k[len(pre):]]
        if not got:
            raise FileNotFoundError(p)
        return got


class TestPlanNetCollectsResolvConf(unittest.TestCase):
    """plan_net 必须把 /etc/resolv.conf 一起收进来。

    事故: netcfg._networkd 里有"重写 WSL 残留 resolv.conf"的逻辑, 但
    session.plan_net 收集文件时**漏了 /etc/resolv.conf** → files.get() 拿到
    None → 重写逻辑静默失效。源码看着"改了", 产物里根本没生效 ——
    只有真跑一遍读回产物才抓得到。
    """

    def _session(self, files):
        from imgtool.session import Session
        from imgtool.plan import ChangePlan

        class _Info:
            net_manager = "systemd-networkd"

        s = Session.__new__(Session)          # 不跑 __init__ (不打开真镜像)
        s.loaded = type("L", (), {"ext4": _StubVol(files)})()
        s.info = _Info()
        s.plan = ChangePlan()
        return s

    def test_resolv_conf_is_collected(self):
        s = self._session({
            "/etc/resolv.conf":
                b"# This file was automatically generated by WSL.\n"
                b"nameserver 172.30.64.1\n",
            "/etc/systemd/network/20-wired.network":
                b"[Match]\nName=en* eth*\n\n[Network]\nDHCP=yes\n",
        })
        plan = s.plan_net(ip_prefix="192.168.2.9/24", gateway="192.168.2.1")
        rc = plan.files_put.get("/etc/resolv.conf")
        self.assertIsNotNone(rc, "plan_net 没收集 /etc/resolv.conf → 重写逻辑会失效")
        txt = rc.decode()
        self.assertNotIn("172.30.64.1", txt)

    def test_missing_resolv_conf_is_not_fatal(self):
        """镜像里没有 resolv.conf 也不能报错。"""
        s = self._session({"/etc/systemd/network/20-wired.network": b"[Match]\n"})
        plan = s.plan_net(ip_prefix="192.168.2.9/24")
        self.assertIsNotNone(plan)


if __name__ == "__main__":
    unittest.main()
