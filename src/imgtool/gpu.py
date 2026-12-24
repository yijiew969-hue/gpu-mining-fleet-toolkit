"""显卡驱动包预置: drivers/ 库扫描 + NVIDIA .run 进镜像 + 首启自动安装.

用法:
  scan_packages(default_drivers_dir()) — 列出驱动库 (.run/.ko/固件)
  build_gpu_plan(...)                   — 包写入 /opt/gpu-driver/ + 首启安装脚本
                                          + 开机自启 (复用 diskopt.autostart_at_boot)

NVIDIA .run 的内核模块必须在目标机上按其内核现场编译 (DKMS/头文件),
预编译 .ko 过不了 vermagic 校验 — 所以走"包进镜像 + 首启安装"路线.
"""
from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass

from .diskopt import autostart_at_boot
from .plan import ChangePlan

NVIDIA_RE = re.compile(r"^NVIDIA-Linux-x86_64-([\d.]+)(?:[-.].*)?\.run$", re.I)
FIRMWARE_EXT = (".bin", ".fw", ".ucode")
MODULE_EXT = (".ko", ".ko.xz", ".ko.zst", ".ko.gz")

INSTALL_PATH = "/usr/sbin/imgtool-gpu-install"
PKG_DIR = "/opt/gpu-driver"
MARK_FILE = "/var/lib/imgtool-gpu-installed"

_INSTALL_SCRIPT = """\
#!/bin/sh
# imgtool: first-boot NVIDIA driver install (.run)
# On success write a marker and skip on later boots; on failure only log.
#
# Four pitfalls observed in the field (miss one -> 0 GPUs detected):
# 1) /tmp is often a 256M tmpfs; a 442MB .run will not fit -> --tmpdir
# 2) gcc/make alone is not enough; libc6-dev is required
# 3) nouveau grabs the dGPU -> must blacklist + unload, else no nvidia-uvm
# 4) restart the miner afterwards (it latches at 0 GPUs if started early)
LOG=/var/lib/imgtool-logs/gpu-install.log
MARK=/var/lib/imgtool-gpu-installed
STAGE=/var/tmp/nv-staging

mkdir -p /var/lib/imgtool-logs "$STAGE" 2>/dev/null

elog() {
 _ts=$(date '+%F %T' 2>/dev/null)
 echo "$_ts $*" >> "$LOG" 2>/dev/null
}

# ---- 已装过就跳过? 但要先核对卡数 ----
# 只看到标记就 exit 是不够的: 标记里记着"当时"的卡数。后来加了卡、
# 或换到一台卡数不同的机器上, 就必须重装/重验一次 (至少要重跑逐卡初始化
# 与持久模式)。否则会出现"标记写 2 gpus, 实际 8 张卡"的长期不一致。
if [ -f "$MARK" ]; then
    # 用 awk 取最后一个逗号后面的数字 —— 避开 sed 反向引用在
    # Python 非 raw 字符串里被解析成八进制转义(控制字符)的历史坑。
    _was=$(awk -F, 'NF>1{gsub(/[^0-9]/,"",$NF); if($NF!="") print $NF}' "$MARK" 2>/dev/null | head -n1)
    _now=$(nvidia-smi -L 2>/dev/null | wc -l)
    case "$_was" in ''|*[!0-9]*) _was=-1 ;; esac
    if [ "$_was" = "$_now" ] && [ "$_now" -ge 1 ] 2>/dev/null; then
        elog "already installed ($_now gpus, matches MARK) - skip"
        exit 0
    fi
    elog "GPU count changed: MARK=$_was now=$_now -> re-verify/reinstall"
    rm -f "$MARK"
fi
pkg="__PKG__"
pkg_url="__PKG_URL__"
tmp_pkg=""

# The installer unpacks into /tmp by default; force it onto the real disk
_KD=$(uname -r)
TMPDIR=/var/tmp
export TMPDIR

if [ -z "$pkg" ] && [ -n "$pkg_url" ]; then
 tmp_pkg="/var/tmp/imgtool-gpu.run"
 elog "no bundled .run; downloading on first boot: $pkg_url"
 if command -v curl >/dev/null 2>&1; then
 curl -fL --retry 3 -o "$tmp_pkg" "$pkg_url" >> "$LOG" 2>&1
 elif command -v wget >/dev/null 2>&1; then
 wget -O "$tmp_pkg" "$pkg_url" >> "$LOG" 2>&1
 else
 elog "neither curl nor wget available; cannot download driver"
 exit 1
 fi
 if [ -s "$tmp_pkg" ]; then
 chmod +x "$tmp_pkg"
 pkg="$tmp_pkg"
 else
 elog "driver download failed or produced an empty file"
 exit 1
 fi
fi

# ---------- 1) build deps (libc6-dev included) ----------
ensure_build_deps() {
 # path prefix: empty in production; tests inject IMGTOOL_ROOT
 _R=${IMGTOOL_ROOT:-}
 # self-contained: works even when extracted standalone (tests)
 _KD=${_KD:-$(uname -r)}
 _hdr=0
 [ -d "$_R/lib/modules/$_KD/build" ] && _hdr=1
 [ -d "$_R/usr/src/linux-headers-$_KD" ] && _hdr=1
 _tc=0
 command -v make >/dev/null 2>&1 && command -v gcc >/dev/null 2>&1 && _tc=1
 _libc=0
 [ -f "$_R/usr/include/stdio.h" ] && _libc=1
 [ "$_hdr" = "1" ] && [ "$_tc" = "1" ] && [ "$_libc" = "1" ] && return 0
 command -v apt-get >/dev/null 2>&1 || return 1
 _mf=${IMGTOOL_APT_MIRROR_FILE:-/etc/imgtool-apt-mirror}
 _m=$(head -n1 "$_mf" 2>/dev/null | tr -d '\r')
 if [ -n "$_m" ]; then
 _sd=${IMGTOOL_APT_SOURCES:-/etc/apt}
 for _f in "$_sd"/sources.list "$_sd"/sources.list.d/*.list "$_sd"/sources.list.d/*.sources; do
 [ -f "$_f" ] || continue
 sed -i.imgtool-bak -E "s#https?://[^/ ]*(archive\\.ubuntu\\.com|security\\.ubuntu\\.com|deb\\.debian\\.org|security\\.debian\\.org)#https://$_m#g" "$_f" 2>/dev/null
 done
 elog "switched apt mirror to $_m"
 fi
 elog "installing build deps: make gcc libc6-dev linux-headers-$_KD"
 # ---- 等真实网络就绪再跑 apt ----
 # 为什么不能只靠 After=network-online.target:
 #   systemd-networkd-wait-online 在网卡拿到 **IPv6 链路本地地址** 时就判定
 #   "网络已就绪" —— 实测它比 DHCPv4 早 **9 秒** 返回 (23:07:40 vs 23:07:49),
 #   于是 apt 在 DNS 还没配好时就跑 → "Temporary failure resolving ..."
 #   → 装不了 gcc/make → 驱动编不出来 → 矿机报 0 张卡。
 # 这里直接轮询 DNS (最多 5 分钟), 不依赖 systemd 的排序。
 _netwait=0
 while [ "$_netwait" -lt 60 ]; do
  if getent hosts "$_m" >/dev/null 2>&1 || getent hosts deb.debian.org >/dev/null 2>&1; then
   break
  fi
  [ "$_netwait" = 0 ] && elog "waiting for DNS before apt (up to 5 min)"
  _netwait=$((_netwait + 1))
  sleep 5
 done
 [ "$_netwait" -lt 60 ] || elog "WARN: DNS still failing after 5 min, trying apt anyway"
 # apt update 再重试几轮 (DNS 可能刚好在这一刻才通)
 _ar=0
 while [ "$_ar" -lt 6 ]; do
  DEBIAN_FRONTEND=noninteractive apt-get update >> "$LOG" 2>&1 && break
  _ar=$((_ar + 1))
  elog "apt-get update failed, retry $_ar/6 in 10s"
  sleep 10
 done
 [ "$_ar" -lt 6 ] || return 1
 DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
 make gcc libc6-dev "linux-headers-$_KD" >> "$LOG" 2>&1 || return 1
 [ -f "$_R/usr/include/stdio.h" ] || return 1
 [ -d "$_R/lib/modules/$_KD/build" ] || [ -d "$_R/usr/src/linux-headers-$_KD" ] || return 1
 command -v make >/dev/null 2>&1 && command -v gcc >/dev/null 2>&1
}
if ! ensure_build_deps; then
 elog "missing build deps and install failed; run: apt install make gcc libc6-dev linux-headers-$_KD, then reboot"
 exit 1
fi

# ---------- 2) blacklist nouveau ----------
blacklist_nouveau() {
 mkdir -p /etc/modprobe.d 2>/dev/null
 if ! grep -qs 'blacklist nouveau' /etc/modprobe.d/blacklist-nouveau.conf 2>/dev/null; then
 printf 'blacklist nouveau\noptions nouveau modeset=0\n' \
 > /etc/modprobe.d/blacklist-nouveau.conf 2>/dev/null
 elog "nouveau blacklist written"
 fi
 # 多卡关键内核参数 (老主板 B75/H61 上 8 卡全靠这几条):
 #   pci=realloc=on   BIOS 分配的 MMIO 不够时让内核重分配 —— 否则部分卡
 #                    拿不到 BAR, 驱动只认出几张 (最常见的"只认第一张")
 #   pcie_aspm=off    关 PCIe 链路省电 (riser 质量差时易掉卡)
 #   iommu=pt         IOMMU 直通模式, 避免多设备 DMA 映射问题
 _GP="nouveau.modeset=0 modprobe.blacklist=nouveau pci=realloc=on pcie_aspm=off iommu=pt"
 if [ -f /etc/default/grub ] && ! grep -qs 'pci=realloc=on' /etc/default/grub; then
 sed -i 's/^GRUB_CMDLINE_LINUX_DEFAULT="\\(.*\\)"/GRUB_CMDLINE_LINUX_DEFAULT="\\1 '"$_GP"'"/' \
 /etc/default/grub 2>/dev/null
 command -v update-grub >/dev/null 2>&1 && update-grub >> "$LOG" 2>&1
 elog "added multi-GPU kernel params: $_GP"
 fi
 # 老主板多卡常共用 IRQ → 打开 MSI 更稳 (选项不认识也只是 dmesg 警告)
 if [ ! -f /etc/modprobe.d/nvidia-imgtool.conf ]; then
 printf 'options nvidia NVreg_EnableMSI=1\n' \
 > /etc/modprobe.d/nvidia-imgtool.conf 2>/dev/null
 elog "nvidia NVreg_EnableMSI=1 written"
 fi
 if lsmod 2>/dev/null | grep -q '^nouveau'; then
 modprobe -r nouveau >> "$LOG" 2>&1 || true
 elog "nouveau unload attempted"
 fi
}
blacklist_nouveau

# ---------- 3) install (--tmpdir on real disk) ----------
if [ -n "$pkg" ] && [ -f "$pkg" ]; then
 args="--silent --no-questions --no-nouveau-check --no-recursion --tmpdir $STAGE"
 command -v dkms >/dev/null 2>&1 && args="$args --dkms"
 sh "$pkg" $args >> "$LOG" 2>&1
 rc=$?
 if [ "$rc" -ne 0 ]; then
 elog "installer exit code $rc (see $LOG)"
 if grep -q 'nvidia-uvm kernel module was not created' "$LOG" 2>/dev/null; then
 elog "uvm failure detected; retrying with --no-unified-memory"
 sh "$pkg" --silent --no-questions --no-nouveau-check \
 --no-unified-memory --tmpdir "$STAGE" >> "$LOG" 2>&1
 rc=$?
 elog "retry exit code $rc"
 fi
 [ "$rc" -ne 0 ] && exit "$rc"
 fi
else
 command -v apt-get >/dev/null 2>&1 || { elog "no local package and no apt-get"; exit 1; }
 elog "no bundled .run: installing NVIDIA driver via apt"
 DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends dkms nvidia-driver-550 >> "$LOG" 2>&1 \
  || DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends dkms nvidia-driver-535 >> "$LOG" 2>&1 \
  || DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends dkms nvidia-driver >> "$LOG" 2>&1 \
  || { elog "apt NVIDIA driver install failed (tried 550/535/generic)"; exit 1; }
 ldconfig 2>/dev/null
 modprobe nvidia 2>/dev/null
fi

rm -rf "$STAGE" 2>/dev/null
[ -n "$tmp_pkg" ] && rm -f "$tmp_pkg" 2>/dev/null

# ---------- 4) verify + restart miner ----------
if ! command -v nvidia-smi >/dev/null 2>&1; then
 for c in /usr/bin/nvidia-smi /usr/local/bin/nvidia-smi; do
 [ -x "$c" ] && ln -sf "$c" /usr/bin/nvidia-smi 2>/dev/null && break
 done
fi
if command -v nvidia-smi >/dev/null 2>&1; then
 _n=$(nvidia-smi -L 2>/dev/null | wc -l)
 elog "install OK: $_n GPU(s) detected"
 # 多卡校验: 对比 PCI 上的 NVIDIA 卡数, 少了就明确说清原因
 _pci=$( (lspci 2>/dev/null || true) | grep -ci 'nvidia' )
 if [ -n "$_pci" ] && [ "$_pci" -gt "$_n" ] 2>/dev/null; then
 elog "WARN: PCI 上有 $_pci 张 NVIDIA 卡, 驱动只认出 $_n 张!"
 elog "WARN: 常见原因: (a) MMIO 不足 → 需 pci=realloc=on 并重启;"
 elog "WARN: (b) riser/供电问题 → 单卡测试排查; (c) 卡未插稳或 BIOS 未开 Above 4G"
 fi
 # 逐卡确认 (而不是只看总数): 列出每张卡的 PCI 地址与温度
 nvidia-smi --query-gpu=index,pci.bus_id,name,temperature.gpu \
 --format=csv,noheader 2>/dev/null | while read -r _l; do
 elog "  GPU: $_l"
 done
 # 全部 GPU 打开持久模式 (多卡下避免逐个初始化)
 for _g in $(nvidia-smi --query-gpu=index --format=csv,noheader 2>/dev/null); do
 nvidia-smi -i "$_g" -pm 1 >> "$LOG" 2>&1 || true
 done
 # ---- 决定要不要写"已安装"标记 ----
 # 血泪教训: 原来只要能跑 nvidia-smi 就写标记, 哪怕是 "0 gpus" —— 于是
 #   ① 装驱动过程中被 SIGTERM 中断 (模块没落地), 标记却写了 → 以后永远跳过安装;
 #   ② 只插 1 张卡时装好, 标记写 "1 gpus", 后来加卡也不重装 → 配置永远落后;
 #   ③ 卡在 BIOS 层没被枚举 (Init Display First=IGD / 没插稳 / riser 坏),
 #      nvidia-smi 认到 0 张, 标记照样写 → 装了个寂寞。
 # 现在: 必须"认到 ≥1 张卡" **且** "nvidia.ko 真的存在" 才写标记;
 #       否则删掉标记, 下次开机自动重试。
 _ko=0
 for _m in /lib/modules/"$_KD"/updates/nvidia.ko \
           /lib/modules/"$_KD"/updates/dkms/nvidia.ko \
           /lib/modules/"$_KD"/kernel/drivers/video/nvidia.ko \
           /lib/modules/"$_KD"/updates/nvidia-*.ko; do
     [ -f "$_m" ] && { _ko=1; elog "nvidia.ko found: $_m"; break; }
 done
 if [ "$_ko" = "0" ]; then
     # 某些发行版模块放在其它路径, 用 modinfo 再确认一次
     modinfo nvidia >/dev/null 2>&1 && _ko=1 && elog "modinfo nvidia OK"
 fi
 if [ "$_n" -ge 1 ] 2>/dev/null && [ "$_ko" = "1" ]; then
     mkdir -p /var/lib 2>/dev/null
     echo "driver installed $(date '+%F'), $_n gpus" > "$MARK" 2>/dev/null
     elog "MARK written: $_n gpus, nvidia.ko present"
 else
     rm -f "$MARK" 2>/dev/null
     elog "NOT writing MARK: gpus=$_n ko=$_ko"
     elog "  -> 下次开机会自动重试安装 (不要手动造标记)"
     if [ "$_n" = "0" ]; then
         elog "  -> 驱动认到 0 张卡。常见原因:"
         elog "     (a) BIOS 里 Init Display First=IGD (有核显的板子会跳过独显初始化)";
         elog "         改成 PEG / PCIe, 并开 Above 4G Decoding"
         elog "     (b) 卡没插到底 / riser 供电没插 / 插槽坏"
         elog "     (c) PCI 上根本没有卡 (先确认 sysfs 里有没有 0x10de 设备)"
     fi
 fi
 if systemctl is-active --quiet imgtool-minerd 2>/dev/null; then
 systemctl restart imgtool-minerd >> "$LOG" 2>&1 || true
 elog "restarted imgtool-minerd"
 fi
 exit 0
fi
elog "nvidia-smi still missing after install; see $LOG"
exit 1
"""


@dataclass
class DriverPackage:
    path: str        # 本机路径
    name: str        # 文件名
    kind: str        # nvidia-run / module / firmware
    size: int
    version: str = ""


def default_drivers_dir() -> str:
    """驱动库目录: exe 旁的 drivers/ (运行时), 开发态为项目根 drivers/."""
    if getattr(sys, "frozen", False):
        base = os.path.dirname(sys.executable)
    else:
        base = os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))))
    return os.path.join(base, "drivers")


def scan_packages(folder: str) -> list[DriverPackage]:
    """扫描驱动库; 不存在/为空 → []. 非驱动文件 (README 等) 忽略."""
    out: list[DriverPackage] = []
    if not os.path.isdir(folder):
        return out
    for n in sorted(os.listdir(folder)):
        p = os.path.join(folder, n)
        if not os.path.isfile(p):
            continue
        low = n.lower()
        if low.startswith("readme") or low.startswith("."):
            continue
        kind = ""
        version = ""
        m = NVIDIA_RE.match(n)
        if m:
            kind, version = "nvidia-run", m.group(1)
        elif low.endswith(MODULE_EXT):
            kind = "module"
        elif low.endswith(FIRMWARE_EXT) or "." not in n:
            kind = "firmware"
        else:
            continue
        out.append(DriverPackage(path=p, name=n, kind=kind,
                                 size=os.path.getsize(p), version=version))
    # NVIDIA 安装包排最前, 其余按名
    out.sort(key=lambda x: (0 if x.kind == "nvidia-run" else 1, x.name))
    return out


MULTIGPU_KPARAM = ("nouveau.modeset=0 modprobe.blacklist=nouveau "
                  "pci=realloc=on pcie_aspm=off iommu=pt")


def _bake_grub_params(plan, default_grub, grub_cfg) -> None:
    """把多卡内核参数**烘焙进镜像**的 grub —— 不能只靠首启脚本。

    为什么必须在镜像里: 老主板(B75/H61)BIOS 给 8 张卡分的 MMIO 窗口常常不够,
    靠 pci=realloc=on 让内核重分配。但**第一次开机**就正是需要它的时候 ——
    如果只在首启安装脚本里加, 那时卡已经枚举不出来/驱动装不上, 脚本根本没机会跑。

    两处都改:
      /etc/default/grub            → 以后 update-grub 不会丢
      /boot/grub/grub.cfg          → 首启立即生效 (真正起作用的是这个)
    """
    if default_grub is not None:
        txt = default_grub.decode("utf-8", "replace")
        if "pci=realloc=on" not in txt:
            m = re.search(r'^\s*GRUB_CMDLINE_LINUX_DEFAULT="([^"]*)"', txt, re.M)
            if m:
                txt = txt[:m.start(1)] + (m.group(1) + " " if m.group(1).strip()
                                          else "") + MULTIGPU_KPARAM + txt[m.end(1):]
            else:
                txt = 'GRUB_CMDLINE_LINUX_DEFAULT="' + MULTIGPU_KPARAM + '"\n' + txt
            plan.files_put["/etc/default/grub"] = txt.encode()
            plan.chmod["/etc/default/grub"] = 0o644
            plan.skipped.append(
                "grub: 内核参数已写入 /etc/default/grub (pci=realloc=on 等)")

    if grub_cfg is not None:
        txt = grub_cfg.decode("utf-8", "replace")
        if "pci=realloc=on" not in txt:
            out, n = [], 0
            for line in txt.split("\n"):
                # 注意两件事: ①行首可能有缩进 (menuentry 块里是 "\tlinux\t...")
                # ②linux 与内核路径之间是**制表符**不是空格。
                # 所以既不能 startswith("linux") 也不能 startswith("linux ") ——
                # 必须 lstrip() 后再判断。 (实测: 不加 lstrip 一个都匹配不上)
                if line.lstrip().startswith("linux") and "root=" in line:
                    line = line.rstrip() + " " + MULTIGPU_KPARAM
                    n += 1
                out.append(line)
            if n:
                plan.files_put["/boot/grub/grub.cfg"] = "\n".join(out).encode()
                plan.chmod["/boot/grub/grub.cfg"] = 0o600
                plan.skipped.append(
                    f"grub: 已给 grub.cfg 里 {n} 个启动项追加多卡内核参数 "
                    f"(首启即生效, 不必等驱动装完)")
            else:
                plan.warnings.append(
                    "grub: grub.cfg 里没找到可追加的 linux 启动行 —— 请确认引导方式")


def build_gpu_plan(info, *, run_name: str = "", run_bytes: bytes = b"",
                   has_headers: bool, has_toolchain: bool,
                   apt_mirror: str = "", apt_online: bool = False,
                   run_url: str = "", default_grub: bytes | None = None,
                   grub_cfg: bytes | None = None) -> ChangePlan:
    """NVIDIA 驱动预置计划: 包 + 首启安装脚本 + 开机自启.

    apt_online=True 且未给 .run: 首启走 apt 装发行版驱动 (dkms, 需联网).
    run_url: 镜像放不下 .run 时改用「首启下载」——此时不写包, 只记 URL,
             首启 (根分区已扩容) 再下载安装。
    """
    if not run_name and not apt_online and not run_url:
        raise ValueError("未选择 NVIDIA 驱动安装包 (.run), 也未勾选在线安装模式")
    plan = ChangePlan()
    if run_name and run_bytes:
        # 预置模式: 包写进镜像
        pkg_path = f"{PKG_DIR}/{os.path.basename(run_name)}"
        plan.files_put[pkg_path] = run_bytes
        plan.chmod[pkg_path] = 0o755
    else:
        # 无本地包: run_url → 首启下载; 否则 apt 在线安装
        pkg_path = ""          # 脚本内 [ -n "$pkg" ] 判空 → 下载/apt 分支
        if run_url:
            plan.warnings.append(
                f"驱动改为「首启下载」模式 ({os.path.basename(run_name) if run_name else ''}): "
                f"镜像当前装不下 .run, 首启扩容后自动下载并安装 "
                f"(需联网; 下载地址已写入镜像)")
        else:
            plan.warnings.append(
                "驱动为在线安装模式: 首启自动 apt 安装发行版 NVIDIA 驱动 (dkms), "
                "需联网; 启动比预置 .run 慢约 5-15 分钟")
    _inst = (_INSTALL_SCRIPT.replace("__PKG__", pkg_path)
                           .replace("__PKG_URL__", run_url))
    # 防呆: 占位符必须全部替换掉。留着的话脚本里 $pkg 是字面量 "__PKG__",
    # `[ -f "$pkg" ]` 失败 → 静默跳过自带的 .run → 回退 apt → 装不上驱动,
    # 表现为矿机"0 张卡", 而且日志只写一句 "no bundled .run", 极难排查。
    if "__PKG__" in _inst or "__PKG_URL__" in _inst:
        raise ValueError(
            "驱动安装脚本占位符未替换 (__PKG__/__PKG_URL__) —— 内部错误, 拒绝生成")
    plan.files_put[INSTALL_PATH] = _inst.encode()
    plan.chmod[INSTALL_PATH] = 0o755
    if apt_mirror:
        host = apt_mirror.strip()
        if "://" in host or "/" in host:
            raise ValueError(
                "APT 镜像源只填主机名 (如 mirrors.tuna.tsinghua.edu.cn)")
        plan.files_put["/etc/imgtool-apt-mirror"] = (host + "\n").encode()
    if not has_headers:
        plan.warnings.append(
            "镜像缺内核头文件 (linux-headers): 首启安装脚本将尝试 apt 自动补装 "
            "(需联网); 失败则驱动装不上, 可换 Ubuntu 云镜像 (自带匹配内核头)")
    if not has_toolchain:
        plan.warnings.append(
            "镜像缺 gcc/make: 首启安装脚本将自动 apt 补装 (需联网, 仅首次)")
    autostart_at_boot(plan, info, script_path=INSTALL_PATH,
                      name="gpu-driver-install")
    # ★ 必须让 network-online.target 真的会等 ★
    # 安装脚本的 unit 写着 After=/Wants=network-online.target, 但多数镜像里
    # systemd-networkd-wait-online.service 是 disabled 的 → 该 target 立刻达成
    # → 脚本在 DHCP 拿到租约前就跑 → DNS 失败 → apt 装不了 gcc/make →
    # 驱动编不出来 → 矿机报 0 张卡 (实测踩过: 日志 "Temporary failure resolving")。
    if info.init == "systemd":
        plan.symlinks[
            "/etc/systemd/system/network-online.target.wants/"
            "systemd-networkd-wait-online.service"
        ] = "/usr/lib/systemd/system/systemd-networkd-wait-online.service"
        plan.skipped.append(
            "已启用 systemd-networkd-wait-online (保证首启装驱动时网络/ DNS 就绪)")
    # 多卡内核参数烘焙进镜像 (首启即生效)
    _bake_grub_params(plan, default_grub, grub_cfg)
    return plan
