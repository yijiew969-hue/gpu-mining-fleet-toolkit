"""常见网卡驱动/固件目录 — "额外添加驱动"面板的数据源.

每条目:
  id          唯一标识
  kind        wired / wireless
  name        显示名
  chips       适配芯片 (人话)
  in_image    镜像内是否已含 (扫描后填入)
  firmware    需要的固件文件 (相对 /lib/firmware; 从 linux-firmware 上游获取)
  ko_hint     若需 .ko: 获取说明 (内核版本相关, 需用户自备)
  pkg_names   各发行版包名 (Debian 系 firmware 包为 noarch, 离线解包可用)

固件上游: https://git.kernel.org/pub/scm/linux/kernel/git/firmware/linux-firmware.git/plain/<path>
"""
from __future__ import annotations

from dataclasses import dataclass, field

FIRMWARE_BASE = "https://git.kernel.org/pub/scm/linux/kernel/git/firmware/linux-firmware.git/plain/"


@dataclass
class DriverEntry:
    id: str
    kind: str                # wired / wireless
    name: str
    chips: str
    module: str              # 内核模块名 (扫描匹配用, 可为空)
    firmware: list[str] = field(default_factory=list)   # 上游固件相对路径
    ko_hint: str = ""
    pkg_names: dict = field(default_factory=dict)        # {distro_family: [pkg,...]}
    builtin_common: bool = False   # 主线内核通常自带该模块
    notes: str = ""
    in_image: bool = False         # 扫描后回填: 镜像内是否已含
    is_builtin: bool = False       # 扫描后回填: 是否为内建


CATALOG: list[DriverEntry] = [
    # ---------------- 有线 ----------------
    DriverEntry("rtl8168", "wired", "Realtek RTL8168/8411 (r8169)",
                "RTL8168C/D/E, RTL8411, RTL8111/8168 家家户户千兆", "r8169",
                builtin_common=True,
                notes="主线内核自带 r8169; 老内核或不稳时可换厂商 r8168.ko (需同内核编译)",
                pkg_names={"debian": ["firmware-realtek"]}),
    DriverEntry("rtl8125", "wired", "Realtek RTL8125 2.5GbE",
                "RTL8125BG/BF/CG 2.5G 网卡", "r8169",
                builtin_common=False,
                notes="内核 >=5.9 的 r8169 支持 8125; 更老内核需厂商 r8125.ko (同内核编译)",
                pkg_names={"debian": ["firmware-realtek"]}),
    DriverEntry("e1000e", "wired", "Intel 825xx 千兆 (e1000e)",
                "82540EM/82545EM/8257x 等板载千兆", "e1000e", builtin_common=True),
    DriverEntry("igb", "wired", "Intel I210/I340/I350 (igb)",
                "I210-T1, I340-T4, I350-T4 服务器千兆", "igb", builtin_common=True),
    DriverEntry("igc", "wired", "Intel I225/I226 2.5G (igc)",
                "I225-V/I226-LM 2.5G 网卡", "igc", builtin_common=True),
    DriverEntry("ixgbe", "wired", "Intel 82599/X520/X540 万兆 (ixgbe)",
                "X520-SFP+, X540-T2 万兆", "ixgbe", builtin_common=True),
    DriverEntry("bnx2", "wired", "Broadcom NetXtreme II (bnx2)",
                "BCM5706/5708/5709/5716 千兆", "bnx2", builtin_common=True),
    DriverEntry("tg3", "wired", "Broadcom Tigon3 (tg3)",
                "BCM5702/5705/5722/57710 等", "tg3", builtin_common=True),
    DriverEntry("forcedeth", "wired", "NVIDIA MCP 网卡 (forcedeth)",
                "nForce 系列板载网卡", "forcedeth", builtin_common=True),
    DriverEntry("r8152", "wired", "Realtek USB 千兆 (r8152)",
                "RTL8152/8153/8156 USB 网卡 (扩展坞常见)", "r8152",
                builtin_common=True,
                notes="USB 2.5G (RTL8156) 需内核 >=5.4; 无则需厂商 .ko"),
    DriverEntry("atlantic", "wired", "Aquantia/Marvell AQC107/AQC113 (atlantic)",
                "AQC107/AQC113 5G/10G 网卡", "atlantic", builtin_common=True),
    # ---------------- 无线 ----------------
    DriverEntry("iwlwifi", "wireless", "Intel 无线 (iwlwifi)",
                "AX200/AX210/AX211/9260/8265 等绝大多数 Intel 无线网卡", "iwlwifi",
                firmware=["iwlwifi-gl-cdb-fm-cdb-89.ucode", "iwlwifi-ty-a0-gf-a0-89.ucode",
                          "iwlwifi-so-a0-gf-a0-89.ucode", "iwlwifi-so-a0-hr-b0-89.ucode",
                          "iwlwifi-cc-a0-89.ucode", "iwlwifi-Qu-b0-hr-b0-89.ucode",
                          "iwlwifi-Qu-b0-jf-b0-89.ucode", "iwlwifi-Qu-c0-hr-b0-89.ucode",
                          "iwlwifi-Qu-c0-jf-b0-89.ucode", "iwlwifi-9000-pujalone-39.ucode",
                          "iwlwifi-9260-th-39.ucode", "iwlwifi-9260-th-46.ucode",
                          "iwlwifi-8000C-39.ucode", "iwlwifi-8000C-36.ucode",
                          "iwlwifi-8265-39.ucode", "iwlwifi-8265-36.ucode",
                          "iwlwifi-3168-38.ucode", "iwlwifi-3168-36.ucode"],
                builtin_common=True,
                notes="驱动常在, 缺的是 ucode 固件; 固件与内核版本解耦, 可放心注入",
                pkg_names={"debian": ["firmware-iwlwifi"], "fedora": ["iwlwifi5000-firmware"]}),
    DriverEntry("ath9k_htc", "wireless", "Atheros USB 无线 (ath9k_htc)",
                "AR9271/AR7010 USB 无线网卡", "ath9k_htc",
                firmware=["htc_9271.fw", "htc_7010.fw"],
                builtin_common=True, pkg_names={"debian": ["firmware-atheros"]}),
    DriverEntry("ath10k", "wireless", "Qualcomm QCA988x/6174 (ath10k)",
                "QCA9880/9882 PCIe, QCA6174 笔记本模块", "ath10k_pci",
                firmware=["ath10k/QCA988X/hw2.0/firmware-6.bin",
                          "ath10k/QCA988X/hw2.0/board.bin",
                          "ath10k/QCA988X/hw2.0/firmware-5.bin",
                          "ath10k/QCA6174/hw3.0/board.bin",
                          "ath10k/QCA6174/hw2.1/board.bin"],
                builtin_common=True, pkg_names={"debian": ["firmware-atheros"]}),
    DriverEntry("ath11k", "wireless", "Qualcomm WCN6855/QCA6390 (ath11k)",
                "QCN9074/WCN6855 新款高通无线", "ath11k_pci",
                firmware=["ath11k/WCN6855/hw2.0/board-2.bin",
                          "ath11k/QCA6390/hw2.0/board.bin"],
                builtin_common=False, pkg_names={"debian": ["firmware-atheros"]}),
    DriverEntry("mt76", "wireless", "MediaTek MT76 系列 (mt76)",
                "MT7612U/MT7615/MT7915/MT7921 USB 与 PCIe", "mt76",
                firmware=["mediatek/mt7615_rom_patch.bin",
                          "mediatek/mt7663w_rom_patch.bin"],
                builtin_common=True, pkg_names={"debian": ["firmware-misc-nonfree"]}),
    DriverEntry("rt2800", "wireless", "Ralink/MediaTek RT 系列 (rt2800usb)",
                "RT5370/RT73 等经典 USB 无线", "rt2800usb",
                firmware=["rt2870.bin", "rt73usb.bin"],
                builtin_common=True, pkg_names={"debian": ["firmware-ralink"]}),
    DriverEntry("rtl8192", "wireless", "Realtek RTL8192/8723 系列",
                "RTL8192EU/8723BE/8821CE 等常见 USB/PCIe 无线", "rtl8192cu",
                builtin_common=False,
                notes="部分型号 (8188EU/8188GU) 主线不含, 需厂商驱动或换镜像内核",
                pkg_names={"debian": ["firmware-realtek"]}),
    DriverEntry("brcmfmac", "wireless", "Broadcom FullMAC (brcmfmac)",
                "BCM43430/43455/43665 等 (树莓派/笔记本)", "brcmfmac",
                firmware=["brcm/brcmfmac43430-sdio.bin", "brcm/brcmfmac43430-sdio.txt",
                          "brcm/brcmfmac43455-sdio.bin", "brcm/brcmfmac43455-sdio.txt"],
                builtin_common=True, pkg_names={"debian": ["firmware-brcm80211"]}),
]


def catalog_by_kind(kind: str) -> list[DriverEntry]:
    return [e for e in CATALOG if e.kind == kind]


def find_entry(entry_id: str) -> DriverEntry | None:
    for e in CATALOG:
        if e.id == entry_id:
            return e
    return None


def annotate_in_image(entries: list[DriverEntry], report) -> None:
    """根据 scan_drivers 结果回填 in_image / builtin 状态 (原地修改)."""
    have = set(report.wired) | set(report.wireless) | set(report.builtin)
    have_names = {n[:-3] if n.endswith(".ko") else n for n in have}
    # 路径型匹配: e.g. r8169 -> 哪些驱动名含 r8169
    for e in entries:
        if not e.module:
            e.notes = e.notes
            continue
        hit = e.module in have_names or any(
            n.replace("_", "-") == e.module.replace("_", "-") for n in have_names)
        e.in_image = hit
        if hit:
            e.is_builtin = any(
                (e.module + ".ko") == b or b[:-3] == e.module
                for b in report.builtin)
