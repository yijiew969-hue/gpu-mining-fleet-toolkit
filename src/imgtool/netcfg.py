"""固定 IP 配置生成: 按镜像的网络管理器写对应配置.

支持: openwrt(uci) / ifupdown / dhcpcd / netplan / systemd-networkd / networkmanager
纯函数: files 参数传入镜像内既有文件内容, 输出 ChangePlan.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass

from .plan import ChangePlan, validate_hostname

IPV4_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")

MANAGERS = ("openwrt", "ifupdown", "dhcpcd", "netplan",
            "systemd-networkd", "networkmanager")


def _valid_ip(s: str) -> bool:
    m = IPV4_RE.match(s or "")
    return bool(m) and all(int(g) <= 255 for g in m.groups())


def netmask_of(prefix: int) -> str:
    mask = (0xFFFFFFFF << (32 - prefix)) & 0xFFFFFFFF
    return ".".join(str((mask >> (8 * i)) & 0xFF) for i in (3, 2, 1, 0))


# 默认 DNS: 用户不填时用这两个 (否则镜像无 nameserver, 矿池域名解析不了)
DEFAULT_DNS = ("223.5.5.5", "119.29.29.29")


@dataclass
class NetOptions:
    iface: str = ""          # 网卡名/接口名; 空 = 尽量自动推断
    ip_prefix: str = ""      # 必填: 192.168.1.50/24 (裸 IP 默认 /24)
    gateway: str = ""
    dns: str = ""            # 空格/逗号分隔; 空 = 用 DEFAULT_DNS

    def parsed(self) -> tuple[str, int, str | None, list[str]]:
        raw = (self.ip_prefix or "").strip()
        if not raw:
            raise ValueError("必须指定静态 IP (如 192.168.1.50/24)")
        if "/" in raw:
            ip, _, pfx = raw.partition("/")
        else:
            ip, pfx = raw, "24"
        if not _valid_ip(ip):
            raise ValueError(f"非法 IP: {ip!r}")
        try:
            n = int(pfx)
        except ValueError:
            raise ValueError(f"非法前缀长度: {pfx!r}") from None
        if not 0 <= n <= 32:
            raise ValueError(f"前缀长度须在 0-32: {n}")
        gw = (self.gateway or "").strip()
        if gw and not _valid_ip(gw):
            raise ValueError(f"非法网关: {gw!r}")
        dns = [x for x in re.split(r"[,;\s]+", (self.dns or "").strip()) if x]
        if not dns:
            dns = list(DEFAULT_DNS)      # 不填 → 用常用 DNS, 否则镜像无法解析矿池域名
        for d in dns:
            if not _valid_ip(d):
                raise ValueError(f"非法 DNS: {d!r}")
        return ip, n, (gw or None), dns


def ips_from_subnet(subnet: str, start, count) -> list[str]:
    """展开网段为 IP 列表: '192.168.2.x' / '192.168.2' + start..start+count-1.

    范围限定 .1–.254 (避开网络/广播地址). 输入非法 → ValueError.
    """
    s = (subnet or "").strip().lower().rstrip(".")
    if s.endswith(".x"):
        s = s[:-2]
    parts = s.split(".")
    if len(parts) != 3:
        raise ValueError(
            f"网段格式应为 192.168.2 或 192.168.2.x (收到 {subnet!r})")
    try:
        octets = [int(p) for p in parts]
    except ValueError:
        raise ValueError(f"网段含非数字: {subnet!r}") from None
    if any(not 0 <= o <= 255 for o in octets):
        raise ValueError(f"网段越界: {subnet!r}")
    try:
        start = int(start)
        count = int(count)
    except (TypeError, ValueError):
        raise ValueError("起始末位/数量必须是整数") from None
    if count < 1:
        raise ValueError("数量至少 1")
    if start < 1 or start + count - 1 > 254:
        raise ValueError(f"IP 范围须在 .1–.254 (起始 {start}, 数量 {count})")
    base = ".".join(str(o) for o in octets)
    return [f"{base}.{i}" for i in range(start, start + count)]


def hostnames_for_ips(base: str, ips: list[str]) -> list[str]:
    """批量命名: base → base-<末位IP> (rig + .10 → rig-10, 便于 IP↔设备对应).

    base 为空 → [] (不改主机名); 生成名非法 → ValueError.
    """
    base = (base or "").strip()
    if not base:
        return []
    out = []
    for ip in ips:
        octet = ip.split("/")[-1].rsplit(".", 1)[-1]
        out.append(validate_hostname(f"{base}-{octet}"))
    return out


def build_net_plan(manager: str, opts: NetOptions, files: dict[str, bytes]) -> ChangePlan:
    """生成静态 IP 变更计划. manager 未知 → ValueError."""
    ip, pfx, gw, dnss = opts.parsed()
    if manager not in MANAGERS:
        raise ValueError(f"未识别的网络管理器 ({manager or 'unknown'}), 无法自动配置静态 IP; "
                         "请手动修改镜像内的网络配置")
    plan = _BUILDERS[manager](opts, files, ip, pfx, gw, dnss)
    # systemd 系统额外装"首启网络自愈": 拿不到 IP 会自动重试,
    # 并把诊断写到 EFI 分区 (无核显看不到屏幕时, 拆盘插 Windows 就能读)。
    if manager == "systemd-networkd":
        try:
            plan.merge(_netfix_plan())
        except Exception:                      # noqa: BLE001
            pass
    return plan


# ---------------------------------------------------------------- openwrt
def _openwrt(opts, files, ip, pfx, gw, dnss) -> ChangePlan:
    plan = ChangePlan()
    sec = opts.iface
    if sec not in ("lan", "wan", "wan6"):
        if sec:
            plan.warnings.append(
                f"OpenWrt 接口段名为 lan/wan, 已按 lan 配置 (收到 {sec!r})")
        sec = "lan"
    mask = netmask_of(pfx)
    lines = [
        "#!/bin/sh",
        f"uci set network.{sec}.proto='static'",
        f"uci set network.{sec}.ipaddr='{ip}'",
        f"uci set network.{sec}.netmask='{mask}'",
    ]
    if sec == "lan":
        if gw or dnss:
            plan.warnings.append(
                "OpenWrt(lan): 仅设置接口 IP/掩码; 网关/DNS 不适用 (本机即网关), 已忽略")
    else:
        if gw:
            lines.append(f"uci set network.{sec}.gateway='{gw}'")
        if dnss:
            lines.append(f"uci set network.{sec}.dns='{' '.join(dnss)}'")
    lines += ["uci commit network", "exit 0"]
    path = "/etc/uci-defaults/99-imgtool-static"
    plan.files_put[path] = ("\n".join(lines) + "\n").encode()
    plan.chmod[path] = 0o755
    return plan


# ---------------------------------------------------------------- ifupdown
_IFACE_RE = re.compile(r"^\s*iface\s+(\S+)\s+inet\s+(\S+)", re.M)


def _discover_ifupdown_iface(content: str) -> str | None:
    for meth in ("dhcp", "static", "bootp", "ppp"):
        m = re.search(rf"^\s*iface\s+(\S+)\s+inet\s+{meth}\b", content, re.M)
        if m:
            return m.group(1)
    m = re.search(r"^\s*iface\s+(\S+)\s+inet\s+(?!loopback\b)\S+", content, re.M)
    return m.group(1) if m else None


# 网卡名未知时的兜底: 用 udev 规则把"第一块有线网卡"固定命名为 eth0。
# Debian 的 /etc/network/interfaces 不支持通配网卡名 (不像 netplan 的 match),
# 猜错就完全没网 —— 所以要么发现真名, 要么用规则保证 eth0 一定存在。
_UDEV_RENAME = """\
# imgtool: 网卡名未知时的兜底 —— 把有线网卡固定命名为 eth0,
# 使 /etc/network/interfaces 里的 eth0 配置一定生效 (单网卡机器安全)。
SUBSYSTEM=="net", ACTION=="add", ATTR{type}=="1", KERNEL!="eth0", NAME="eth0"
"""


def _ifupdown(opts, files, ip, pfx, gw, dnss) -> ChangePlan:
    plan = ChangePlan()
    path = "/etc/network/interfaces"
    content = files.get(path, b"").decode("utf-8", "replace")
    iface = opts.iface or _discover_ifupdown_iface(content)
    if not iface:
        iface = "eth0"
        # 只写配置不写规则 = 大概率没网; 加 udev 规则保证 eth0 存在
        plan.files_put["/etc/udev/rules.d/70-imgtool-net.rules"] = \
            _UDEV_RENAME.encode()
        plan.warnings.append(
            "未能推断网卡名 → 已用 eth0, 并写入 udev 规则把有线网卡固定"
            "命名为 eth0 (单网卡机器可正常工作; 多网卡机器请手动指定网卡名)")

    opt_lines = [f"    address {ip}/{pfx}"]
    if gw:
        opt_lines.append(f"    gateway {gw}")
    if dnss:
        opt_lines.append(f"    dns-nameservers {' '.join(dnss)}")

    lines = content.splitlines()
    out: list[str] = []
    i = 0
    replaced = False
    while i < len(lines):
        line = lines[i]
        m = re.match(rf"^\s*iface\s+{re.escape(iface)}\s+inet\s+\S+", line)
        if m and not replaced:
            # 收集整个 stanza (头行 + 后续缩进/注释/空行)
            indent = line[:len(line) - len(line.lstrip())]
            out.append(f"{indent}iface {iface} inet static")
            out.extend(opt_lines)
            replaced = True
            i += 1
            while i < len(lines):
                nxt = lines[i]
                if nxt.strip() == "" or nxt[:1] in (" ", "\t", "#"):
                    i += 1          # 丢弃旧的 address/gateway 等选项行 (空行保留)
                    if nxt.strip() == "":
                        out.append("")
                        # 空行属于 stanza 分隔, 但旧选项行已过滤 — 继续到下一个 stanza 头
                        # 保守: 遇空行即停止消费
                        while i < len(lines) and lines[i].strip() == "":
                            i += 1
                        break
                    continue
                break
            continue
        out.append(line)
        i += 1

    if not replaced:
        body = "\n".join(out)
        if body and not body.endswith("\n"):
            body += "\n"
        if body and not body.endswith("\n\n"):
            body += "\n"
        body += f"auto {iface}\niface {iface} inet static\n" + "\n".join(opt_lines) + "\n"
        out = body.splitlines()

    plan.files_put[path] = ("\n".join(out) + "\n").encode()
    return plan


# ---------------------------------------------------------------- dhcpcd
def _dhcpcd(opts, files, ip, pfx, gw, dnss) -> ChangePlan:
    plan = ChangePlan()
    path = "/etc/dhcpcd.conf"
    content = files.get(path, b"").decode("utf-8", "replace")
    iface = opts.iface
    if not iface:
        m = re.search(r"^\s*interface\s+(\S+)", content, re.M)
        iface = m.group(1) if m else ""
    static = [f"static ip_address={ip}/{pfx}"]
    if gw:
        static.append(f"static routers={gw}")
    if dnss:
        static.append(f"static domain_name_servers={' '.join(dnss)}")
    if iface:
        block = "\n" + f"interface {iface}\n" + "\n".join(static) + "\n"
    else:
        block = "\n" + "\n".join(static) + "\n"
        plan.warnings.append(
            "dhcpcd: 未指定网卡名, 静态配置将应用于所有接口 (单网卡设备适用)")
    if path in files:
        plan.files_append[path] = block.encode()
    else:
        plan.files_put[path] = block.encode()
    return plan


# ---------------------------------------------------------------- netplan
def _netplan_yaml(entries: list[tuple[str, dict]], ip, pfx, gw, dnss) -> str:
    def body() -> str:
        s = (f"      dhcp4: false\n      dhcp6: false\n"
             f"      addresses:\n        - {ip}/{pfx}\n")
        if gw:
            s += f"      routes:\n        - to: default\n          via: {gw}\n"
        if dnss:
            s += "      nameservers:\n        addresses:\n"
            s += "".join(f"          - {d}\n" for d in dnss)
        return s

    out = ["network:", "  version: 2", "  ethernets:"]
    for eid, match in entries:
        out.append(f"    {eid}:")
        out.append("      match:")
        out.append(f"        name: {match['name']}")
        out.append(body().rstrip("\n"))
    return "\n".join(out) + "\n"


# 未指定网卡名时用「一条规则匹配所有有线网卡」:
#   - 网卡名规则 (systemd 可预测命名: eno1 板载 / ens3 PCIe / enp2s0 槽位 / eth0 老式)
#   - driver 规则: 先拿到第一个以太网驱动, 再用 set-name 定成固定名 net0
# 这样无论物理网卡叫什么都能配上, 且只有一条 netplan ID ——
# 不能用多条重叠通配 (en* 会同时匹配 enp2s0/ens3/eno1, netplan 会因
# 同一接口命中多个 ID 而报冲突/行为不确定)。
_NETPLAN_ALL_IFACE_ID = "imgtool-lan"
_NETPLAN_ALL_IFACE_MATCH = {
    # en* 覆盖 systemd 可预测命名 (eno*/ens*/enp*), eth* 覆盖老式命名
    "name": '"en*,eth*"',
    "extra": {
        "dhcp4": False,
        "dhcp6": False,
    },
}
# 兜底: 万一网卡既不是 en* 也不是 eth* (如 USB 网卡 enx...) —
# 这些其实也在 en* 里; 其他少见前缀用 driver 兜 (见 netplan_driver_fallback)


def _netplan(opts, files, ip, pfx, gw, dnss) -> ChangePlan:
    plan = ChangePlan()
    dirp = "/etc/netplan"
    # 只在「确实要写静态 IP」时才禁用镜像自带的 DHCP 配置。
    # 判定必须收紧 —— 否则会把镜像自身的联网能力误删 (曾把 en* 的
    # 50-cloud-init.yaml 删掉, 导致 DHCP 也拿不到地址)。
    for p, c in sorted(files.items()):
        if not (p.startswith(dirp + "/") and p.endswith(".yaml")):
            continue
        text = c.decode("utf-8", "replace")
        has_dhcp = ("dhcp4: true" in text or "dhcp: true" in text)
        if not has_dhcp:
            continue
        if opts.iface:
            # 明确指定网卡: 只有该网卡出现在这份配置里才禁用
            if opts.iface in text:
                plan.files_rm.append(p)
                plan.files_put[p + ".imgtool-off"] = c
                plan.warnings.append(
                    f"netplan: 已禁用冲突的 DHCP 配置 {p} (改名 .imgtool-off)")
        else:
            # 未指定网卡: 本工具写的规则会覆盖所有有线网卡, 与镜像自带 DHCP
            # 冲突, 必须禁用 (否则两个来源抢同一接口)。但先备份可恢复。
            plan.files_rm.append(p)
            plan.files_put[p + ".imgtool-off"] = c
            plan.warnings.append(
                f"netplan: 已禁用冲突的 DHCP 配置 {p} (改名 .imgtool-off, "
                f"如需恢复可改回 .yaml)")
    if opts.iface:
        entries = [("imgtool-static", {"name": opts.iface})]
    else:
        # 一条规则匹配所有有线网卡 (见 _NETPLAN_ALL_IFACE_MATCH 注释)
        entries = [(_NETPLAN_ALL_IFACE_ID,
                    {"name": _NETPLAN_ALL_IFACE_MATCH["name"]})]
    path = f"{dirp}/60-imgtool-static.yaml"
    plan.files_put[path] = _netplan_yaml(entries, ip, pfx, gw, dnss).encode()
    plan.chmod[path] = 0o600
    return plan


# ---------------------------------------------------------------- systemd-networkd
NETFIX_PATH = "/usr/sbin/imgtool-netfix"
NETFIX_UNIT = "/etc/systemd/system/imgtool-netfix.service"


def _netfix_plan() -> ChangePlan:
    """首启网络自愈 + 诊断 (systemd 系统).

    为什么: 镜像里只有 systemd-networkd 一个 DHCP 机制。它一旦没配上,
    机器就完全没网 —— 路由器看不到、监控看不到; 而矿板常无核显,
    连屏幕都看不到, 只能靠猜。
    这个服务: 等 networkd → 没 IP 就强制 link up + 重启 networkd →
    仍失败则把诊断写到 EFI 分区 (硬盘拆下来插 Windows 就能读 NETFIX.TXT)。
    """
    plan = ChangePlan()
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "assets", "netfix.sh")
    try:
        with open(src, "rb") as f:
            body = f.read()
    except OSError:
        plan.warnings.append("缺少 assets/netfix.sh, 未安装网络自愈脚本")
        return plan
    plan.files_put[NETFIX_PATH] = body
    plan.chmod[NETFIX_PATH] = 0o755
    plan.files_put[NETFIX_UNIT] = (
        b"[Unit]\n"
        b"Description=imgtool: first-boot network self-heal + diagnostics\n"
        b"After=systemd-networkd.service\n"
        b"Wants=systemd-networkd.service\n\n"
        b"[Service]\n"
        b"Type=oneshot\n"
        b"ExecStart=" + NETFIX_PATH.encode() + b"\n"
        b"RemainAfterExit=yes\n"
        b"TimeoutStartSec=300\n\n"
        b"[Install]\n"
        b"WantedBy=multi-user.target\n")
    plan.chmod[NETFIX_UNIT] = 0o644
    plan.symlinks["/etc/systemd/system/multi-user.target.wants/"
                  "imgtool-netfix.service"] = NETFIX_UNIT
    plan.skipped.append(
        "已装网络自愈: 拿不到 IP 会自动重试, 并把诊断写到 EFI 分区 NETFIX.TXT")
    return plan


def _networkd(opts, files, ip, pfx, gw, dnss) -> ChangePlan:
    plan = ChangePlan()
    dirp = "/etc/systemd/network"
    # 基础镜像可能带着构建环境留下的 /etc/resolv.conf (如在 WSL 里构建 →
    # "nameserver 172.30.64.1" 这种根本不存在的地址) → DNS 全挂。
    # 统一重写: 先走 resolved(从 DHCP 学), 再兜底公共 DNS。
    old_rc = files.get("/etc/resolv.conf")
    if old_rc is not None:
        _rc = old_rc.decode("utf-8", "replace")
        if "172.30." in _rc or "WSL" in _rc:
            plan.files_put["/etc/resolv.conf"] = (
                b"# imgtool: base image had a build-host resolv.conf (WSL)\n"
                b"nameserver 127.0.0.53\n"
                b"nameserver 223.5.5.5\n"
                b"nameserver 119.29.29.29\n"
                b"options edns0 trust-ad\n")
            plan.chmod["/etc/resolv.conf"] = 0o644
            plan.warnings.append(
                "resolv.conf 是构建环境残留 (WSL), 已重写为 resolved + 公共 DNS")
    # 冲突: DHCP 的 .network 改名禁用
    for p, c in sorted(files.items()):
        if not (p.startswith(dirp + "/") and p.endswith(".network")):
            continue
        text = c.decode("utf-8", "replace")
        has_dhcp = re.search(r"^\s*DHCP=(yes|true|on|route)\s*$", text, re.M)
        if has_dhcp and (not opts.iface or opts.iface in text):
            plan.files_rm.append(p)
            plan.files_put[p + ".imgtool-off"] = c
            plan.warnings.append(f"systemd-networkd: 已禁用冲突配置 {p} (改名 .imgtool-off)")
    # 网卡名留空时: 匹配"任何以太网卡"(按类型), 不要用 Name=en* eth*。
    # 事故: 基础镜像里那条 DHCP 配置写的是 Name=en* eth*, 目标机网卡若被
    # 命名成别的 (或名字规则不同), networkd **直接不配置它** → 拿不到 IP →
    # 路由器后台和监控都看不到这台机器, 看起来像"刷完就没网"。
    # Type=ether 与名字无关, 换主板/换网卡都不会失效。
    if opts.iface:
        match_block = f"[Match]\nName={opts.iface}\n"
    else:
        match_block = ("# imgtool: match ANY wired NIC by type (not by name)\n"
                       "[Match]\nType=ether\n")
    body = (match_block + f"\n[Network]\nAddress={ip}/{pfx}\n")
    if gw:
        body += f"Gateway={gw}\n"
    if dnss:
        body += "DNS=" + ";".join(dnss) + "\n"
    path = f"{dirp}/00-imgtool-static.network"
    plan.files_put[path] = body.encode()

    # 启用 networkd (按 unit 的 [Install] WantedBy)
    for upath in ("/lib/systemd/system/systemd-networkd.service",
                  "/usr/lib/systemd/system/systemd-networkd.service"):
        if upath in files:
            text = files[upath].decode("utf-8", "replace")
            m = re.search(r"^WantedBy=(.+)$", text, re.M)
            if m:
                for tgt in m.group(1).split():
                    subdir = tgt if tgt.endswith((".wants", ".requires")) \
                        else tgt + ".wants"
                    link = f"/etc/systemd/system/{subdir}/systemd-networkd.service"
                    plan.symlinks[link] = upath
            else:
                plan.skipped.append("systemd-networkd unit 无 [Install] WantedBy, 未创建启用链接")
            break
    return plan


# ---------------------------------------------------------------- NetworkManager
def _networkmanager(opts, files, ip, pfx, gw, dnss) -> ChangePlan:
    plan = ChangePlan()
    dirp = "/etc/NetworkManager/system-connections"
    # 冲突: 同网卡的 DHCP profile 禁用
    for p, c in sorted(files.items()):
        if not (p.startswith(dirp + "/") and p.endswith(".nmconnection")):
            continue
        text = c.decode("utf-8", "replace")
        hit = ((f"interface-name={opts.iface}" in text) if opts.iface
               else ("type=ethernet" in text and "method=auto" in text))
        if hit and "method=auto" in text:
            plan.files_rm.append(p)
            plan.files_put[p + ".imgtool-off"] = c
            plan.warnings.append(f"NetworkManager: 已禁用冲突 profile {p} (改名 .imgtool-off)")
    addr = f"address1={ip}/{pfx}" + (f",{gw}" if gw else "")
    body = ("[connection]\nid=imgtool-static\ntype=ethernet\n"
            "autoconnect=true\n")
    if opts.iface:
        body += f"interface-name={opts.iface}\n"
    body += f"\n[ipv4]\nmethod=manual\n{addr}\n"
    if dnss:
        body += "dns=" + ";".join(dnss) + ";\n"
    body += "\n[ipv6]\nmethod=ignore\n"
    path = f"{dirp}/90-imgtool-static.nmconnection"
    plan.files_put[path] = body.encode()
    plan.chmod[path] = 0o600
    return plan


_BUILDERS = {
    "openwrt": _openwrt,
    "ifupdown": _ifupdown,
    "dhcpcd": _dhcpcd,
    "netplan": _netplan,
    "systemd-networkd": _networkd,
    "networkmanager": _networkmanager,
}
