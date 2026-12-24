"""网卡驱动扫描与分类.

classify(name, path) -> "wired" | "wireless" | "other"
scan_drivers(vol)    -> DriverReport (清单: 有线/无线/内建/别名统计)
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .ext4read import FT_DIR

# 路径关键词优先判定 (path 小写)
_PATH_WIRED = ("/drivers/net/ethernet/", "/drivers/net/usb/", "/drivers/net/dsa/",
               "/drivers/net/phy/", "/drivers/net/virtio", "/drivers/net/wan/")
_PATH_WIRELESS = ("/drivers/net/wireless/", "/drivers/net/ieee802154/",
                  "/drivers/staging/rtl8723bs", "/drivers/staging/rtl8xxxu")
# 扁平布局用的已知网卡驱动名 (裸名, 不含 .ko)
_KNOWN_WIRED = {
    # Intel
    "e1000", "e1000e", "igb", "igc", "ixgbe", "i40e", "ice", "ixgb", "e100",
    # Realtek
    "r8169", "r8168", "r8125", "r8152", "8139cp", "8139too", "via-rhine", "via-velocity",
    # Broadcom
    "tg3", "bnx2", "bnx2x", "bnxt_en", "bna", "tigon3",
    # 服务器/云
    "mlx4_en", "mlx5_core", "mlx5_ib", "ena", "gve", "hv_netvsc", "netvsc", "vif",
    "vmxnet3", "virtio_net", "xen-netfront", "xen_netfront", "qede", "qed", "bnx2fc",
    # 通用/SoC
    "forcedeth", "amd-xgbe", "stmmac", "stmmac-platform", "dwmac-generic", "dwmac-intel",
    "dwmac-sunxi", "fec", "macb", "macb_phy", "realtek" , "dpmac",
    "pcnet32", "ne2k-pci", "tulip", "de4x5", "sym53c8xx", "dmfe", "sundance",
    "starfire", "hp100", "atl2", "atl1c", "atl1e", "atlantic", "aquantia",
    "usbnet", "asix", "ax88179_178a", "cdc_ether", "rndis_host", "smsc95xx",
    "mcs7830", "rtl8150", "pegasus", "kaweth",
    "pppoe", "gtp", "wireguard",          # 软路由常见 (归 wired 便于展示)
    "ifb", "dummy", "tun", "tap",
}

_KNOWN_WIRELESS = {
    # Intel
    "iwlwifi", "iwldvm", "iwlmvm",
    # Qualcomm/Atheros
    "ath", "ath5k", "ath6kl", "ath9k", "ath9k_common", "ath9k_hw", "ath9k_htc",
    "ath10k_core", "ath10k_pci", "ath10k_usb", "ath11k", "ath11k_pci", "ath11k_ahb",
    "ath12k", "ath12k_pci", "wcn36xx", "wil6210",
    # Ralink/MediaTek
    "rt2x00lib", "rt2x00pci", "rt2x00usb", "rt2800pci", "rt2800usb", "rt2800lib",
    "rt73usb", "rt5572sta", "mt76", "mt7603e", "mt7615", "mt7615_common", "mt7663s",
    "mt7915e", "mt7921e", "mt7921_common", "mt792x", "mt792x_lib", "mt7996e", "mt7601u",
    # Realtek
    "rtl8192cu", "rtl8192ce", "rtl8192de", "rtl8192se", "rtl8723bs", "rtl8188ee",
    "rtl8192ee", "rtl8723be", "rtl8723de", "rtl8188eu", "rtl8192eu", "rtl8xxxu",
    "rtl8225", "rtl8226", "rtw88_core", "rtw88_pci", "rtw88_8822ce", "rtw89_core",
    "rtw89_pci", "rtw89_8852ae", "rtw89_8852ce",
    # Broadcom
    "brcmfmac", "brcmutil", "b43", "b43legacy", "wl", "ssb", "bcma",
    # Marvell/libertas
    "libertas", "libertas_tf", "libertas_sdio", "mwifiex", "mwifiex_pcie", "mwifiex_sdio",
    "mwl8k",
    # ZyDAS/Ralink others
    "zd1211rw", "zd1201",
    # USB 网卡 (常见 USB 无线)
    "rt2500usb", "rt73usb", "orinoco_usb", "p54usb", "adm8211",
    # 无线协议栈 (出现即视为无线相关)
    "mac80211", "cfg80211", "mac802154",
}

# 明确不是网卡的干扰项 (即使命中关键词也归 other)
# 注意: 不要放 "/net/wireless/" 这类会误伤 "drivers/net/wireless/" 的短模式
_PATH_OTHER = ("/net/bridge/", "/net/8021q/", "/net/sched/", "/net/rfkill/",
               "/drivers/net/ppp/", "/drivers/net/slip/",
               "/drivers/net/hamradio/", "/drivers/net/ieee802154/",
               "/drivers/net/tun", "/drivers/net/veth", "/drivers/net/macvlan",
               "/drivers/net/dummy", "/drivers/net/loopback", "/drivers/net/bareudp",
               "/drivers/net/geneve", "/drivers/net/vxlan", "/drivers/net/wireguard",
               "/drivers/net/bonding", "/drivers/net/team", "/drivers/net/ifb")


def classify(name: str, path: str) -> str:
    """把模块名+相对路径分类为 wired / wireless / other.

    path: 如 "kernel/drivers/net/ethernet/intel/igb/igb.ko" 或 modules.builtin 行; 可为空.
    name: 模块名 (可含 .ko 或不含).
    """
    n = name[:-3] if name.endswith(".ko") else name
    p = (path or "").replace("\\", "/").lower()
    np = (n + " " + p)

    # 干扰项优先: 桥/协议/虚拟设备
    if any(k in p for k in _PATH_OTHER):
        return "other"
    if n in ("bridge", "8021q", "tun", "tap", "macvlan", "veth", "bonding", "dummy",
             "ifb", "wireguard", "geneve", "vxlan", "vrf"):
        return "other"

    # 无线优先判定 (无线名通常也带 wireless 路径)
    if n in _KNOWN_WIRELESS:
        return "wireless"
    if any(k in p for k in _PATH_WIRELESS):
        return "wireless"
    if n in _KNOWN_WIRED:
        return "wired"
    if any(k in p for k in _PATH_WIRED):
        return "wired"
    if "/drivers/net/" in p:
        # 未知 net 驱动: 按经验归 wired (USB net 芯片多为有线)
        return "wired"
    return "other"


@dataclass
class DriverReport:
    kernels: list[str] = field(default_factory=list)
    wired: list[str] = field(default_factory=list)        # 含 .ko 后缀的显示名
    wireless: list[str] = field(default_factory=list)
    builtin: list[str] = field(default_factory=list)      # 内建驱动 (显示名)
    other_count: int = 0
    alias: dict[str, int] = field(default_factory=dict)   # 显示名 -> alias 条数
    paths: dict[str, str] = field(default_factory=dict)   # 显示名 -> 镜像内相对路径

    def alias_count(self, display_name: str) -> int:
        return self.alias.get(display_name, 0)


def _norm_display(name: str) -> str:
    return name if name.endswith(".ko") else name + ".ko"


def scan_drivers(vol) -> DriverReport:
    """扫描镜像的 /lib/modules, 生成网卡驱动清单.

    vol: 提供 exists/isdir/listdir/read_file 的文件系统接口 (Ext4Volume 或测试桩).
    """
    rep = DriverReport()
    base = "/lib/modules"
    if not vol.exists(base):
        return rep
    rep.kernels = sorted(vol.listdir(base))

    for kver in rep.kernels:
        kdir = f"{base}/{kver}"
        seen: set[str] = set()

        # 1) 可加载模块 (.ko / .ko.xz / .ko.zst / .ko.gz)
        _walk_modules(vol, kdir, seen, rep)

        # 2) modules.builtin
        builtin_path = f"{kdir}/modules.builtin"
        if vol.exists(builtin_path):
            for line in vol.read_file(builtin_path).decode("utf-8", "replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                disp = _norm_display(line.rsplit("/", 1)[-1])
                cat = classify(line.rsplit("/", 1)[-1], line)
                if disp not in seen:
                    seen.add(disp)
                    rep.paths.setdefault(disp, line)
                    rep.builtin.append(disp)
                    if cat == "wired" and disp not in rep.wired:
                        rep.wired.append(disp)
                    elif cat == "wireless" and disp not in rep.wireless:
                        rep.wireless.append(disp)
                    elif cat == "other":
                        rep.other_count += 1

        # 3) modules.alias (有则解析, 统计每个驱动支持的硬件 ID 数)
        alias_path = f"{kdir}/modules.alias"
        if vol.exists(alias_path):
            for line in vol.read_file(alias_path).decode("utf-8", "replace").splitlines():
                if not line.startswith("alias "):
                    continue
                parts = line.split()
                if len(parts) < 3:
                    continue
                mod = parts[-1]
                disp = _norm_display(mod)
                rep.alias[disp] = rep.alias.get(disp, 0) + 1

    rep.wired.sort()
    rep.wireless.sort()
    rep.builtin.sort()
    return rep


_EXT_RE = re.compile(r"\.(ko|ko\.xz|ko\.zst|ko\.gz|ko\.bz2)$")


def _add_module(full: str, kdir: str, entry: str, seen: set[str],
                rep: DriverReport):
    m = _EXT_RE.search(entry)
    if not m:
        return
    rel = full[len(kdir) + 1:]
    base = entry[:m.start()] + ".ko"          # 统一显示名 (带 .ko)
    if base in seen:
        return
    seen.add(base)
    cat = classify(base, rel)
    rep.paths.setdefault(base, rel)
    if cat == "wired":
        rep.wired.append(base)
    elif cat == "wireless":
        rep.wireless.append(base)
    else:
        rep.other_count += 1


def _walk_modules(vol, kdir: str, seen: set[str], rep: DriverReport):
    """遍历 /lib/modules/<ver> 下的模块文件.

    快路径: 用目录项自带的 ftype 判断子目录, 避免对每个条目调 isdir()。
    isdir() 会从根重新解析整条路径, 且每级都线性扫描目录 —— 在数千个 .ko
    的镜像上要 60+ 秒 (实测 68s)。用 ftype 后每个目录只读一遍。
    """
    fast = (all(hasattr(vol, m) for m in ("iter_dir", "stat", "inode"))
            and getattr(vol, "has_filetype", False))
    if fast:
        try:
            root = vol.stat(kdir)
        except Exception:                     # noqa: BLE001
            return
        stack = [(kdir, root)]
        while stack:
            d, node = stack.pop()
            try:
                entries = list(vol.iter_dir(node))
            except Exception:                 # noqa: BLE001
                continue
            for e in entries:
                if e.name in (".", ".."):
                    continue
                if e.ftype == FT_DIR:
                    try:
                        stack.append((f"{d}/{e.name}", vol.inode(e.ino)))
                    except Exception:         # noqa: BLE001
                        pass
                    continue
                _add_module(f"{d}/{e.name}", kdir, e.name, seen, rep)
        return

    # 回退路径 (测试桩 / 无 filetype 的文件系统): 逐条 isdir
    stack = [kdir]
    while stack:
        d = stack.pop()
        if not vol.isdir(d):
            continue
        for entry in vol.listdir(d):
            full = f"{d}/{entry}"
            if vol.isdir(full):
                stack.append(full)
                continue
            _add_module(full, kdir, entry, seen, rep)
