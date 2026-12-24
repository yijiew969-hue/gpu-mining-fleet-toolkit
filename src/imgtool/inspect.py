"""镜像内系统探测: 发行版 / init 系统 / SSH 服务 / sudo / 账户.

所有函数只读, 输入为 vol (Ext4Volume 或测试桩, 提供 exists/isdir/listdir/read_file).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass
class SystemInfo:
    distro_id: str = "unknown"          # ubuntu / debian / alpine / openwrt / ...
    distro_name: str = ""               # PRETTY_NAME
    distro_version: str = ""
    init: str = "unknown"               # systemd / openrc / procd / sysv / unknown
    sshd_unit: str = ""                 # ssh.service / sshd.service (systemd)
    ssh_server: str = ""                # openssh / dropbear / ""
    ssh_enabled_hint: str = ""          # 现状描述 (给人看)
    has_sudo: bool = False
    sudo_group: str = ""                # sudo / wheel
    shell: str = "/bin/sh"
    existing_users: list[tuple[str, int]] = field(default_factory=list)  # (name, uid)
    next_uid: int = 1000
    cloud_init: bool = False
    has_useradd: bool = False
    net_manager: str = "unknown"       # openwrt/ifupdown/dhcpcd/netplan/systemd-networkd/networkmanager
    net_iface_hint: str = ""           # 从既有配置推断的网卡名
    has_kernel_headers: bool = False   # 内核头文件 (NVIDIA .run 编译必需)
    has_toolchain: bool = False        # gcc + make
    rootfs_free_mb: int = 0            # 根分区剩余空间 MB
    has_python: bool = False           # python3 (局域网监控代理需要)
    notes: list[str] = field(default_factory=list)


def _read(vol, path: str) -> str:
    try:
        return vol.read_file(path).decode("utf-8", "replace")
    except (FileNotFoundError, IsADirectoryError, OSError):
        return ""


def parse_os_release(text: str) -> dict[str, str]:
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


_UID_RE = re.compile(r"^([^:]+):[^:]*:(\d+):")


def parse_passwd(text: str) -> list[tuple[str, int]]:
    users = []
    for line in text.splitlines():
        m = _UID_RE.match(line)
        if m:
            users.append((m.group(1), int(m.group(2))))
    return users


def detect_net_manager(vol, info: SystemInfo) -> tuple[str, str]:
    """探测镜像由哪个网络组件管理 (静态 IP 配置按此分派).

    返回 (net_manager, net_iface_hint). 顺序即优先级:
    netplan 的 yaml 覆盖全局; ifupdown 有真实 stanza 时优先于 dhcpcd;
    dhcpcd 是 RPi 默认; 都没有但有 systemd → networkd 兜底.
    """
    # OpenWrt (uci)
    if info.distro_id == "openwrt" or vol.exists("/etc/config/network"):
        if info.distro_id == "openwrt" or info.init == "procd":
            return "openwrt", ""
    # netplan
    if vol.isdir("/etc/netplan") or vol.exists("/usr/sbin/netplan"):
        return "netplan", ""
    # ifupdown: /etc/network/interfaces 须有非 loopback 的真实 stanza
    text = _read(vol, "/etc/network/interfaces")
    m = re.search(r"^\s*iface\s+(\S+)\s+inet\s+(dhcp|static|bootp)\b", text, re.M)
    if m:
        return "ifupdown", m.group(1)
    if vol.isdir("/etc/network/interfaces.d"):
        try:
            extra = [x for x in vol.listdir("/etc/network/interfaces.d")
                     if x not in (".", "..") and not x.startswith(".")]
        except OSError:
            extra = []
        if extra:
            return "ifupdown", ""
    # dhcpcd
    if vol.exists("/etc/dhcpcd.conf"):
        m = re.search(r"^\s*interface\s+(\S+)", _read(vol, "/etc/dhcpcd.conf"), re.M)
        return "dhcpcd", (m.group(1) if m else "")
    # NetworkManager
    if (vol.exists("/usr/sbin/NetworkManager") or vol.exists("/sbin/NetworkManager")
            or vol.isdir("/etc/NetworkManager")):
        return "networkmanager", ""
    # systemd-networkd 兜底
    if info.init == "systemd":
        return "systemd-networkd", ""
    return "unknown", ""


def inspect_system(vol) -> SystemInfo:
    info = SystemInfo()

    # ---- 发行版 ----
    osr = _read(vol, "/etc/os-release") or _read(vol, "/usr/lib/os-release")
    if osr:
        d = parse_os_release(osr)
        info.distro_id = d.get("ID", "unknown").lower()
        info.distro_name = d.get("PRETTY_NAME", "")
        info.distro_version = d.get("VERSION_ID", "")
    elif vol.exists("/etc/openwrt_release"):
        info.distro_id = "openwrt"
        m = re.search(r"DISTRIB_ID='([^']+)'", _read(vol, "/etc/openwrt_release"))
        info.distro_name = m.group(1) if m else "OpenWrt"
    elif vol.exists("/etc/alpine-release"):
        info.distro_id = "alpine"
        info.distro_name = "Alpine Linux"
    elif vol.exists("/etc/debian_version"):
        info.distro_id = "debian"

    # ---- init 系统 ----
    if vol.exists("/usr/lib/systemd/systemd") or vol.exists("/lib/systemd/systemd"):
        info.init = "systemd"
    elif vol.exists("/sbin/procd") or vol.exists("/etc/openwrt_release"):
        info.init = "procd"
    elif vol.exists("/sbin/openrc-run") or vol.exists("/etc/init.d/openrc"):
        info.init = "openrc"
    elif vol.isdir("/etc/init.d"):
        info.init = "sysv"

    # ---- SSH 服务端 ----
    if vol.isdir("/etc/init.d") and vol.exists("/etc/init.d/dropbear"):
        info.ssh_server = "dropbear"
    if info.init == "systemd":
        sd = "/lib/systemd/system"
        if not vol.isdir(sd):
            sd = "/usr/lib/systemd/system"
        for unit in ("ssh.service", "sshd.service"):
            if vol.exists(f"{sd}/{unit}"):
                info.ssh_server = "openssh"
                info.sshd_unit = unit
                break
        if not info.ssh_server and vol.exists("/usr/sbin/sshd"):
            info.ssh_server = "openssh"
            info.notes.append("检测到 /usr/sbin/sshd 但缺少 systemd unit 文件")
    elif not info.ssh_server:
        if vol.exists("/usr/sbin/sshd") or vol.exists("/usr/sbin/dropbear"):
            info.ssh_server = "openssh" if vol.exists("/usr/sbin/sshd") else "dropbear"

    # SSH 是否已启用 (systemd wants 链接 / sysv rc 链接 / OpenWrt 默认开)
    if info.init == "systemd" and info.sshd_unit:
        wants = f"/etc/systemd/system/multi-user.target.wants/{info.sshd_unit}"
        info.ssh_enabled_hint = "已启用" if vol.exists(wants) else "未启用 (缺 wants 链接)"
    elif info.ssh_server == "dropbear":
        info.ssh_enabled_hint = "dropbear 随镜像默认启用"
    elif info.init in ("sysv", "openrc") and info.ssh_server:
        info.ssh_enabled_hint = "需检查 rc 链接"
    else:
        info.ssh_enabled_hint = "未检测到 SSH 服务端" if not info.ssh_server else "未知"

    # ---- sudo ----
    if vol.exists("/usr/bin/sudo") or vol.exists("/bin/sudo"):
        info.has_sudo = True
        group_text = _read(vol, "/etc/group")
        if re.search(r"^sudo:", group_text, re.M):
            info.sudo_group = "sudo"
        elif re.search(r"^wheel:", group_text, re.M):
            info.sudo_group = "wheel"

    # ---- shell ----
    if vol.exists("/bin/bash"):
        info.shell = "/bin/bash"
    elif vol.exists("/bin/ash"):
        info.shell = "/bin/ash"
    else:
        info.shell = "/bin/sh"

    # ---- 已有账户 ----
    users = parse_passwd(_read(vol, "/etc/passwd"))
    info.existing_users = users
    taken = {uid for _, uid in users}
    uid = 1000
    while uid in taken:
        uid += 1
    info.next_uid = uid

    # ---- cloud-init (可能覆盖首次启动配置) ----
    info.cloud_init = vol.isdir("/etc/cloud")
    if info.cloud_init:
        info.notes.append("镜像含 cloud-init, 首次联网可能触发云初始化 (不影响已写入的账户)")

    info.has_useradd = (vol.exists("/usr/sbin/useradd") or vol.exists("/sbin/useradd")
                        or vol.exists("/usr/sbin/adduser") or vol.exists("/sbin/adduser"))

    # ---- 显卡驱动安装依赖 ----
    try:
        srcs = vol.listdir("/usr/src")
    except OSError:
        srcs = []
    info.has_kernel_headers = any(n.startswith("linux-headers-") for n in srcs)
    info.has_toolchain = (vol.exists("/usr/bin/gcc")
                          and vol.exists("/usr/bin/make"))
    info.has_python = (vol.exists("/usr/bin/python3")
                       or vol.exists("/usr/local/bin/python3")
                       or vol.exists("/usr/bin/python"))
    info.rootfs_free_mb = int(getattr(vol, "free_bytes", 0)) // (1024 * 1024)

    info.net_manager, info.net_iface_hint = detect_net_manager(vol, info)
    if not info.has_useradd:
        info.notes.append("镜像无 useradd/adduser, 将直接改写 /etc/passwd,/etc/shadow")
    if info.distro_id == "unknown":
        info.notes.append("未能识别发行版, 部分自动化功能可能不适用")

    return info
