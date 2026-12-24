"""首启自动扩容 + U盘/低寿命磁盘写入优化.

build_expand_plan: 生成扩容脚本 + 按 init 系统启用 (systemd/procd/sysv/openrc).
build_wear_plan:   fstab noatime/禁swap/tmpfs + journald 落内存 + 屏蔽 apt 定时器
                    + OpenWrt remount 脚本.
扩容脚本为 POSIX sh (busybox ash 兼容), 幂等且任何失败只记日志不影响开机.
"""
from __future__ import annotations

import re

from .plan import ChangePlan

EXPAND_PATH = "/usr/sbin/imgtool-expand"
WEAR_UCIDEF = "/etc/uci-defaults/99-imgtool-wear"

# ------------------------------------------------------------------ 扩容脚本
EXPAND_SCRIPT = """\
#!/bin/sh
# imgtool-expand - 首次/每次启动将根(或 overlay)分区扩展到整盘.
# 原则: 幂等 (已到盘尾即退出)、任何失败只写日志, 绝不影响开机.
# 库模式: IMGTOOL_EXPAND_LIB=1 后 source 本文件, 只定义函数不执行主流程.
# 日志每轮覆盖, 避免日志文件本身持续增长消耗闪存.

LOG=/tmp/imgtool-expand.log

elog() {
    _ts=$(date '+%F %T' 2>/dev/null)
    echo "$_ts $*" >> "$LOG" 2>/dev/null
}

# parse_rootdev sda2 -> "sda 2" (stdout); 解析失败 return 1
parse_rootdev() {
    _b=${1#/dev/}
    _b=${_b##*/}
    case "$_b" in
        *[0-9]*) ;;
        *) return 1 ;;
    esac
    # 分区式命名: mmcblk0p2 / nvme0n1p3 / loop0p2
    case "$_b" in
        *[0-9]p[0-9]*)
            echo "${_b%p*} ${_b##*p}"
            return 0
            ;;
    esac
    # 尾数式命名: sda2 / vda1 / hda10
    _p=""
    _r=$_b
    while [ -n "$_r" ]; do
        _ch=${_r%"${_r#?}"}
        case "$_ch" in
            [0-9]) break ;;
        esac
        _p=$_p$_ch
        _r=${_r#?}
    done
    [ -n "$_p" ] || return 1
    case "$_r" in
        "" | *[!0-9]*) return 1 ;;
    esac
    echo "$_p $_r"
}

# 读取扩容百分比配置 (1..100, 缺省/非法 = 100 整盘)
read_pct() {
    _p=100
    if [ -f "$1" ]; then
        _v=$(sed -n 's/^PERCENT=//p' "$1" 2>/dev/null | head -n 1)
        case "$_v" in
            "" | *[!0-9]*) ;;
            *)
                if [ "$_v" -ge 1 ] 2>/dev/null && [ "$_v" -le 100 ] 2>/dev/null; then
                    _p=$_v
                fi
                ;;
        esac
    fi
    echo "$_p"
}

# grow_sizes total start size pct -> "gap target_size target_end"; 不可扩 -> "0 0 0"
grow_sizes() {
    _gap=$(($1 - $2 - $3))
    if [ "$_gap" -lt 2048 ]; then
        echo "0 0 0"
        return 0
    fi
    _by=$((_gap * $4 / 100))
    [ "$_by" -lt 1 ] && _by=1
    _ts=$(($3 + _by))
    echo "$_gap $_ts $(($2 + $_ts - 1))"
}

# 输出 "<块设备>|<挂载点>|<文件系统>"; 找不到 return 1
find_target() {
    for _m in / /overlay; do
        _line=$(awk -v m="$_m" '$2 == m { print; exit }' /proc/mounts 2>/dev/null)
        [ -n "$_line" ] || continue
        set -- $_line
        case "$1" in
            /dev/*)
                echo "$1|$_m|$3"
                return 0
                ;;
        esac
    done
    return 1
}

main() {
    : > "$LOG" 2>/dev/null
    _t=$(find_target) || {
        elog "未找到可扩展的根/overlay 块设备, skip"
        exit 0
    }
    _dev=${_t%%|*}
    _rest=${_t#*|}
    _mnt=${_rest%%|*}
    _fst=${_rest#*|}
    _pr=$(parse_rootdev "$_dev")
    if [ -z "$_pr" ]; then
        elog "设备名解析失败: $_dev, skip"
        exit 0
    fi
    set -- $_pr
    disk=$1
    part=$2
    sysname=${_dev#/dev/}
    sysname=${sysname##*/}
    BLK=/sys/block/$disk
    [ -d "$BLK" ] || { elog "无 $BLK, skip"; exit 0; }
    start=$(cat "$BLK/$sysname/start" 2>/dev/null)
    size=$(cat "$BLK/$sysname/size" 2>/dev/null)
    total=$(cat "$BLK/size" 2>/dev/null)
    if [ -z "$start" ] || [ -z "$size" ] || [ -z "$total" ]; then
        elog "sysfs 读取失败, skip"
        exit 0
    fi
    # 必须是最后一个分区, 否则会与后面的分区重叠
    for _pd in "$BLK"/*/; do
        [ -e "$_pd/start" ] || continue
        _s=$(cat "$_pd/start" 2>/dev/null)
        [ -n "$_s" ] || continue
        if [ "$_s" -gt "$start" ]; then
            elog "后面还有分区 ${_pd}start, 不是最后分区, skip"
            exit 0
        fi
    done
    PCT=$(read_pct /etc/imgtool-expand.conf)
    set -- $(grow_sizes "$total" "$start" "$size" "$PCT")
    _gap=$1
    target_size=$2
    target_end=$3
    # 幂等: 已到盘尾 (留 1MB 余量给 GPT 备份头/对齐)
    if [ "$_gap" = 0 ]; then
        elog "已到盘尾, 无需扩容"
        exit 0
    fi
    # 部分扩容 (PCT<100) 幂等标记: 同百分比只执行一次
    if [ "$PCT" -lt 100 ] && [ -f /etc/imgtool-expand.done ]; then
        if [ "$(cat /etc/imgtool-expand.done 2>/dev/null)" = "$PCT" ]; then
            elog "已按 ${PCT}% 扩容过, skip"
            exit 0
        fi
    fi
    if [ "$PCT" -ge 100 ]; then
        # 整盘: growpart (在线扩容专用) → sfdisk → parted
        if command -v growpart >/dev/null 2>&1; then
            growpart "/dev/$disk" "$part" >>"$LOG" 2>&1 || elog "growpart rc=$?"
        elif command -v sfdisk >/dev/null 2>&1; then
            echo ', +' | sfdisk --force -N "$part" "/dev/$disk" >>"$LOG" 2>&1 \
                || elog "sfdisk rc=$?"
        elif command -v parted >/dev/null 2>&1; then
            parted -s "/dev/$disk" resizepart "$part" 100% >>"$LOG" 2>&1 \
                || elog "parted rc=$?"
        else
            elog "无 growpart/sfdisk/parted, 无法扩分区, skip (可安装后重试)"
            exit 0
        fi
    else
        # 部分扩容: 只吃剩余空间的 PCT% (growpart 只会扩满, 不适用)
        elog "部分扩容 PCT=${PCT}%: 目标 ${target_size} 扇区 (剩余 ${_gap})"
        if command -v parted >/dev/null 2>&1; then
            parted -s "/dev/$disk" resizepart "$part" "${target_end}s" \
                >>"$LOG" 2>&1 || elog "parted rc=$?"
        elif command -v sfdisk >/dev/null 2>&1; then
            printf '%s,%s\n' "$start" "$target_size" \
                | sfdisk --force -N "$part" "/dev/$disk" >>"$LOG" 2>&1 \
                || elog "sfdisk rc=$?"
        else
            elog "部分扩容需要 parted/sfdisk (growpart 只能扩到整盘), skip"
            exit 0
        fi
    fi
    # 通知内核重新读取分区表 (partx 走 BLKPG, 分区在挂载中也允许)
    command -v partx >/dev/null 2>&1 && partx -u "/dev/$disk" >>"$LOG" 2>&1
    command -v partprobe >/dev/null 2>&1 && partprobe "/dev/$disk" >>"$LOG" 2>&1
    newsz=$(cat "$BLK/$sysname/size" 2>/dev/null)
    if [ -z "$newsz" ] || [ "$newsz" = "$size" ]; then
        elog "分区表未能通知内核, 文件系统不扩容, 下次启动重试"
        exit 0
    fi
    # 文件系统扩容 (ext 支持在线扩容)
    case "$_fst" in
        ext2 | ext3 | ext4)
            if command -v resize2fs >/dev/null 2>&1; then
                resize2fs "$_dev" >>"$LOG" 2>&1 || elog "resize2fs rc=$?"
            else
                elog "缺 resize2fs: 分区已扩, 文件系统待有工具后扩展"
            fi
            ;;
        btrfs)
            if command -v btrfs >/dev/null 2>&1; then
                btrfs filesystem resize max "$_mnt" >>"$LOG" 2>&1 \
                    || elog "btrfs resize rc=$?"
            else
                elog "缺 btrfs 工具, skip"
            fi
            ;;
        xfs)
            if command -v xfs_growfs >/dev/null 2>&1; then
                xfs_growfs "$_mnt" >>"$LOG" 2>&1 || elog "xfs_growfs rc=$?"
            else
                elog "缺 xfs_growfs, skip"
            fi
            ;;
        squashfs)
            elog "squashfs 只读, 分区已扩; 上层 overlay 自动利用剩余空间"
            ;;
        *)
            elog "fstype=$_fst 暂不支持在线扩容, skip"
            ;;
    esac
    # 部分扩容成功 → 写幂等标记 (同百分比下次开机不再扩)
    if [ "$PCT" -lt 100 ] && [ "$newsz" != "$size" ]; then
        echo "$PCT" > /etc/imgtool-expand.done 2>/dev/null
    fi
    elog "完成: $_dev ${size} -> ${newsz} sectors"
    exit 0
}

case "${IMGTOOL_EXPAND_LIB:-0}" in
    1 | yes | true) : ;;
    *) main "$@" ;;
esac
"""

def autostart_at_boot(plan: ChangePlan, info, *, script_path: str,
                      name: str, unit_after: str = "local-fs.target",
                      unit_wants: str = "", background: bool = False,
                      unit_type: str = "oneshot",
                      unit_restart: str = "on-failure",
                      unit_restart_sec: str = "10",
                      unit_nice: str = "",
                      unit_env: str = "") -> None:
    """把脚本挂到开机自启: systemd/procd/sysv/openrc 四种 init 通用.

    unit_after/unit_wants: systemd 单元依赖 (挖矿用 network-online.target).
    background: 服务脚本是常驻进程 (矿工/看门狗) 时置 True →
                procd/sysv/openrc 的 start 后台执行, 避免阻塞开机.
    unit_type="simple" 时 (常驻进程): unit_restart/unit_restart_sec/
    unit_nice/unit_env 按场景传入 (2026-12 矿队规格: 看门狗
    always/5s/Nice=-5/SKIP_DRIVER_WAIT; 代理 always/5s/服务器地址)。
    ⚠ 前台常驻脚本绝不能用默认 oneshot —— systemd 会一直等 ExecStart
    退出, TimeoutStartSec=1800 到点把进程杀掉 (挖矿 30 分钟必死)。
    """
    init = info.init
    if init == "systemd":
        unit = f"/etc/systemd/system/{name}.service"
        wants_line = f"Wants={unit_wants}\n" if unit_wants else ""
        if unit_type == "simple":
            # 常驻进程 (挖矿看门狗/监控代理): 主进程即服务, 崩了自动拉起
            env_line = f"Environment={unit_env}\n" if unit_env else ""
            nice_line = f"Nice={unit_nice}\n" if unit_nice else ""
            svc = (
                "\n[Service]\n"
                "Type=simple\n"
                f"ExecStart={script_path}\n"
                f"{nice_line}"
                f"{env_line}"
                f"Restart={unit_restart}\n"
                f"RestartSec={unit_restart_sec}\n")
        else:
            svc = (
                "\n[Service]\n"
                "Type=oneshot\n"
                f"ExecStart={script_path}\n"
                "RemainAfterExit=yes\n"
                "TimeoutStartSec=1800\n")
        plan.files_put[unit] = (
            "[Unit]\n"
            f"Description=imgtool: {name}\n"
            f"After={unit_after}\n"
            f"{wants_line}"
            "DefaultDependencies=yes\n"
            f"{svc}"
            "\n[Install]\n"
            "WantedBy=multi-user.target\n").encode()
        plan.symlinks[
            f"/etc/systemd/system/multi-user.target.wants/{name}.service"] = unit
    elif init == "procd":
        d = f"/etc/init.d/{name}"
        tail = " &" if background else ""
        plan.files_put[d] = (
            "#!/bin/sh /etc/rc.common\n"
            "START=99\n"
            "start() {\n"
            f"    {script_path}{tail}\n"
            "}\n").encode()
        plan.chmod[d] = 0o755
        plan.symlinks[f"/etc/rc.d/S99{name}"] = f"../init.d/{name}"
    elif init == "sysv":
        d = f"/etc/init.d/{name}"
        if background:
            # 常驻服务: 后台运行 + pidfile 停止
            body = (
                "#!/bin/sh\n"
                "### BEGIN INIT INFO\n"
                f"# Provides:          {name}\n"
                "# Required-Start:    $local_fs\n"
                "# Required-Stop:     $local_fs\n"
                "# Default-Start:     2 3 4 5\n"
                "# Default-Stop:\n"
                f"# Short-Description: imgtool: {name}\n"
                "### END INIT INFO\n"
                "\nPIDFILE=/var/run/" + name + ".pid\n"
                "\ncase \"$1\" in\n"
                "    start | restart | force-reload)\n"
                f"        {script_path} >/dev/null 2>&1 &\n"
                "        echo $! > \"$PIDFILE\"\n"
                "        ;;\n"
                "    stop)\n"
                "        if [ -f \"$PIDFILE\" ]; then\n"
                "            kill $(cat \"$PIDFILE\") 2>/dev/null\n"
                "            rm -f \"$PIDFILE\"\n"
                "        fi\n"
                "        ;;\n"
                "    *)\n"
                "        echo \"Usage: $0 {start|stop|restart}\" >&2\n"
                "        exit 1\n"
                "        ;;\n"
                "esac\n"
                "exit 0\n")
        else:
            body = (
                "#!/bin/sh\n"
                "### BEGIN INIT INFO\n"
                f"# Provides:          {name}\n"
                "# Required-Start:    $local_fs\n"
                "# Required-Stop:     $local_fs\n"
                "# Default-Start:     2 3 4 5\n"
                "# Default-Stop:\n"
                f"# Short-Description: imgtool: {name}\n"
                "### END INIT INFO\n"
                "\ncase \"$1\" in\n"
                "    start | restart | force-reload)\n"
                f"        {script_path}\n"
                "        ;;\n"
                "    *)\n"
                "        echo \"Usage: $0 {start|restart}\" >&2\n"
                "        exit 1\n"
                "        ;;\n"
                "esac\n"
                "exit 0\n")
        plan.files_put[d] = body.encode()
        plan.chmod[d] = 0o755
        plan.symlinks[f"/etc/rc2.d/S99{name}"] = f"../init.d/{name}"
    elif init == "openrc":
        d = f"/etc/init.d/{name}"
        tail = " >/dev/null 2>&1 &" if background else ""
        eend = "0" if background else "$?"
        plan.files_put[d] = (
            "#!/sbin/openrc-run\n"
            "\ndepend() {\n"
            "    need localmount\n"
            "    after boot\n"
            "}\n"
            "\nstart() {\n"
            f'    ebegin "imgtool: {name}"\n'
            f"    {script_path}{tail}\n"
            f"    eend {eend}\n"
            "}\n").encode()
        plan.chmod[d] = 0o755
        plan.symlinks[f"/etc/runlevels/default/{name}"] = d
    else:
        plan.warnings.append(
            f"未知 init 系统 ({init}): 已写入 {script_path}, "
            "请手动将其加入开机启动")


def build_expand_plan(info, percent: int = 100) -> ChangePlan:
    """生成扩容脚本 + 按 init 系统创建开机启用.

    percent: 占"整盘剩余空间"的扩容百分比 (100 = 用尽整盘, 缺省).
             非 100 时写入 /etc/imgtool-expand.conf, 脚本读取执行.
    """
    if not isinstance(percent, int) or isinstance(percent, bool) \
            or not 1 <= percent <= 100:
        raise ValueError(f"扩容百分比须为 1–100 的整数 (收到 {percent!r})")
    plan = ChangePlan()
    plan.files_put[EXPAND_PATH] = EXPAND_SCRIPT.encode()
    plan.chmod[EXPAND_PATH] = 0o755
    if percent != 100:
        plan.files_put["/etc/imgtool-expand.conf"] = f"PERCENT={percent}\n".encode()
    autostart_at_boot(plan, info, script_path=EXPAND_PATH,
                      name="imgtool-expand")
    if info.distro_id == "openwrt":
        plan.warnings.append(
            "OpenWrt 默认不含 growpart/sfdisk/parted/resize2fs, 镜像内有这些工具才会实际扩容; "
            "无工具时脚本仅记录日志 (opkg install parted e2fsprogs 后可生效)")
    return plan


# ------------------------------------------------------------------ 寿命优化
def fstab_wear_edits(text: str) -> tuple[str, list[str]]:
    """fstab: / 加 noatime、禁用 swap、确保 /tmp 与 /var/log 是 tmpfs.

    返回 (新内容, 说明列表). 幂等: 已有的配置不动.
    """
    notes: list[str] = []
    lines = text.splitlines()
    out: list[str] = []
    has_tmp = has_log = False
    for line in lines:
        s = line.strip()
        if s and not s.startswith("#"):
            f = s.split()
            if len(f) >= 6 and f[1] == "/":
                opts = f[3].split(",")
                if "noatime" not in opts:
                    f[3] = f[3] + ",noatime"
                    line = " ".join(f)
                    notes.append("fstab: / 挂载选项已加入 noatime")
                else:
                    notes.append("fstab: / 已有 noatime")
            elif len(f) >= 3 and f[2] == "swap":
                line = "# " + s + "   # imgtool: U盘禁用 swap 减少写入"
                notes.append(f"fstab: 已禁用 swap ({f[0]})")
            if len(f) >= 2:
                if f[1] == "/tmp":
                    has_tmp = True
                    # 已存在但容量太小 → 提到 1G (驱动解包需数百 MB)。
                    # 幂等不等于"放着坏的不改": 旧版本留下的 64M 会让首启装驱动失败。
                    if len(f) >= 4 and f[2] == "tmpfs":
                        opts_t = [o for o in f[3].split(",")
                                  if not o.startswith("size=")]
                        opts_t.append("size=1024M")
                        f[3] = ",".join(opts_t)
                        line = " ".join(f)
                        notes.append("fstab: /tmp tmpfs 容量已提到 1024M")
                if f[1] == "/var/log":
                    has_log = True
                    # 日志必须落盘 (断电后要查死机原因) → 取消 tmpfs
                    if len(f) >= 4 and f[2] == "tmpfs":
                        line = ("# " + s + "   # imgtool: /var/log 需落盘, "
                                "便于断电后追查死机原因")
                        has_log = False
                        notes.append("fstab: 已取消 /var/log tmpfs (日志改落盘)")
        out.append(line)
    body = "\n".join(out)
    if body and not body.endswith("\n"):
        body += "\n"
    add = []
    if not has_tmp:
        # 1G: 显卡驱动解包需要数百 MB (原 64M 会让首启装驱动直接失败)
        add.append("tmpfs /tmp tmpfs defaults,nosuid,nodev,size=1024M 0 0")
        notes.append("fstab: /tmp 改为 tmpfs (1G, 够驱动解包; 不写盘)")
    else:
        notes.append("fstab: /tmp 已有挂载条目, 不重复添加")
    # /var/log 刻意【不】挂 tmpfs: 日志需落盘, 否则断电/死机后无法追查原因。
    # (原实现挂 32M tmpfs, 与"能查死机原因"的目标直接冲突)
    if not has_log:
        notes.append("fstab: /var/log 保持落盘 (便于断电后追查死机原因)")
    else:
        notes.append("fstab: /var/log 已有挂载条目, 不重复添加")
    if add:
        if body and not body.endswith("\n\n"):
            body += "\n"
        body += "\n".join(add) + "\n"
    return body, notes


def _journald_persistent_capped(text: str, max_mb: int = 96) -> str:
    """journald: 跨重启保留但**限量** (U盘寿命 vs 崩溃取证 的平衡).

    原来是 Storage=volatile (只存内存) —— 矿机重启/断电后内核日志全部丢失,
    "上次为什么死机" 就查不到了。改成持久化 + 小上限:
      上限 96MB, 单文件 16MB, 超出自动轮转丢弃最老的。
    对 U 盘写入是可接受的 (开机会写一次, 之后按需), 换来的是死机原因可追溯。
    """
    lines = text.splitlines()
    want = {
        "Storage": "persistent",
        "SystemMaxUse": "%dM" % max_mb,
        "SystemMaxFileSize": "16M",
        "RuntimeMaxUse": "32M",
        "Compress": "yes",
    }
    out: list[str] = []
    done: set = set()
    for l in lines:
        m = re.match(r"^#?\s*(\w+)=", l)
        if m and m.group(1) in want:
            k = m.group(1)
            if k not in done:
                out.append("%s=%s" % (k, want[k]))
                done.add(k)
            continue
        out.append(l)
    missing = [k for k in want if k not in done]
    if missing:
        inserted = False
        for i, l in enumerate(out):
            if l.strip() == "[Journal]":
                for j, k in enumerate(missing):
                    out.insert(i + 1 + j, "%s=%s" % (k, want[k]))
                inserted = True
                break
        if not inserted:
            out += ["", "[Journal]"]
            out += ["%s=%s" % (k, want[k]) for k in missing]
    return "\n".join(out) + "\n"


def _journald_volatile(text: str) -> str:
    lines = text.splitlines()
    out: list[str] = []
    found = False
    for l in lines:
        if re.match(r"^#?Storage=", l):
            if not found:
                out.append("Storage=volatile")
                found = True
            continue
        out.append(l)
    if not found:
        for i, l in enumerate(out):
            if l.strip() == "[Journal]":
                out.insert(i + 1, "Storage=volatile")
                found = True
                break
        if not found:
            out += ["", "[Journal]", "Storage=volatile"]
    return "\n".join(out) + "\n"


_WEAR_UCIDEF = """\
#!/bin/sh
# imgtool: U盘寿命优化 - 重新挂载为 noatime, 减少元数据写入
mount -o remount,noatime / 2>/dev/null || true
grep ' /overlay ' /proc/mounts >/dev/null 2>&1 && \\
    mount -o remount,noatime /overlay 2>/dev/null || true
exit 0
"""


def build_wear_plan(info, *, files: dict[str, bytes]) -> ChangePlan:
    """U盘/低寿命磁盘写入优化 (按镜像环境取舍)."""
    plan = ChangePlan()

    # OpenWrt: 专用 remount 脚本 (其 /var/log 本为 tmpfs, logd 本在内存)
    if info.distro_id == "openwrt":
        plan.files_put[WEAR_UCIDEF] = _WEAR_UCIDEF.encode()
        plan.chmod[WEAR_UCIDEF] = 0o755
        plan.skipped.append(
            "OpenWrt: 日志 (logd) 默认驻留内存、DHCP 租约在 /tmp(tmpfs) — 磁盘写入本就很少 ✓")

    # fstab: noatime / 禁 swap / tmpfs (systemd/sysv/openrc);
    # OpenWrt 挂载由 block-mount/UCI 管理, 不动它的 /etc/fstab (防 mount -a 双挂载)
    if info.distro_id == "openwrt":
        plan.skipped.append(
            "OpenWrt: 挂载由 block-mount 管理, 不改 /etc/fstab (noatime 由 remount 脚本负责)")
    else:
        fstab = files.get("/etc/fstab")
        if fstab is not None:
            old = fstab.decode("utf-8", "replace")
            new, notes = fstab_wear_edits(old)
            if new != old:
                plan.files_put["/etc/fstab"] = new.encode()
            plan.skipped.extend(notes)
        else:
            plan.warnings.append(
                "未找到 /etc/fstab, 无法设置 noatime/禁用 swap/添加 tmpfs")

    # systemd: journald 持久化(限量) + 屏蔽 apt 自动更新定时器 (减少后台写盘)
    if info.init == "systemd":
        j = files.get("/etc/systemd/journald.conf")
        if j is not None:
            old = j.decode("utf-8", "replace")
            new = _journald_persistent_capped(old, max_mb=96)
            if new != old:
                plan.files_put["/etc/systemd/journald.conf"] = new.encode()
                plan.skipped.append(
                    "journald: Storage=persistent 上限 96MB (跨重启保留, "
                    "死机原因可追溯)")

        # ★★ drop-in 对账 (血泪教训) ★★
        # 只改 /etc/systemd/journald.conf 是**没用的**: drop-in 目录里的文件
        # 按**字母序**应用, 排在后面的会覆盖主配置。很多基础镜像自带
        # /etc/systemd/journald.conf.d/volatile.conf (Storage=volatile) ——
        # 它排在 "90-persist.conf" 之类后面 → 主配置的 persistent 被吃掉,
        # 表现为"配了落盘, 日志照样每次重启全丢"。
        # 两道保险: ①改掉已有 drop-in 里的 volatile ②再放一个字母序最后的兜底。
        jd_dir = "/etc/systemd/journald.conf.d"
        ours = "zz-imgtool-persist.conf"
        conflicts = []
        for p in sorted(files):
            if not p.startswith(jd_dir + "/") or not p.endswith(".conf"):
                continue
            if p.rsplit("/", 1)[-1] == ours:
                continue
            txt = files[p].decode("utf-8", "replace")
            if re.search(r"^\s*Storage\s*=\s*volatile\b", txt, re.M):
                conflicts.append(p.rsplit("/", 1)[-1])
                plan.files_put[p] = re.sub(
                    r"^(\s*Storage\s*=\s*)volatile\b", r"\1persistent",
                    txt, flags=re.M).encode()
        if conflicts:
            plan.skipped.append(
                "journald: 已把 drop-in 里的 volatile 改成 persistent ("
                + ", ".join(conflicts) + ") — 否则它按字母序覆盖主配置")
        plan.files_put[jd_dir + "/" + ours] = (
            b"# imgtool: sorts last among drop-ins - forces Storage=persistent\n"
            b"[Journal]\nStorage=persistent\nSystemMaxUse=96M\n"
            b"SystemMaxFileSize=16M\nRuntimeMaxUse=32M\nCompress=yes\n")
        plan.chmod[jd_dir + "/" + ours] = 0o644
        plan.dirs_mkdir.append(jd_dir)
        for p in files:
            m = re.match(r"^/(?:usr/)?lib/systemd/system/"
                         r"(apt-daily(?:-upgrade)?\.(?:timer|socket))$", p)
            if m:
                plan.symlinks[f"/etc/systemd/system/{m.group(1)}"] = "/dev/null"
        if any(v == "/dev/null" for v in plan.symlinks.values()):
            plan.skipped.append("apt 自动更新定时器已屏蔽 (减少后台写盘)")

    if "/etc/dphys-swapfile" in files:
        plan.warnings.append(
            "检测到 dphys-swapfile (树莓派): 请手动关闭 swap "
            "(/etc/dphys-swapfile 中 CONF_SWAPSIZE 注释掉)")
    return plan
