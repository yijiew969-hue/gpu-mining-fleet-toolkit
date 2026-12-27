"""局域网矿机监控 — Windows 收集端.

功能: 接收矿机代理上报 (主机名/GPU库存: 温度·核心·显存频率·PCI总线·槽位/
算力/矿工日志增量), 看板展示; 下发超频指令 (立即生效 + 矿机端持久化);
矿工日志按矿机存到本机 logs/ 目录.
安全: 无认证, 仅限可信局域网; 监听 0.0.0.0:8788.
运行: python minermon.py [--selftest]
"""
import json
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from stale_history import MinerHistory, MinerStaleDetector
# 矿池取数模块: 文件缺失/损坏时降级为"无矿池功能", 不能让整个收集端起不来
try:
    from pool_stats import (PoolWatcher, parse_identity, read_head,
                            read_identity_scan, read_tail_lines, ShareTracker)
except Exception:                      # noqa: BLE001
    PoolWatcher = parse_identity = read_head = read_tail_lines = None
    read_identity_scan = None
# 电费统计: 读米家插排自带度数; 模块缺失时整块功能降级为不显示
try:
    import energy_bill
except Exception:                      # noqa: BLE001
    energy_bill = None
# 云端按天统计(米家 App 私有接口, 见 mijia_stats)
try:
    import mijia_stats
except Exception:                      # noqa: BLE001
    mijia_stats = None
# 日历选择器(可选依赖): 缺失时退回手输日期
try:
    from tkcalendar import DateEntry
except Exception:                      # noqa: BLE001
    DateEntry = None
import re
import socket
import ipaddress
import urllib.request
import urllib.error
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
import time
import tkinter as tk
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from tkinter import messagebox, simpledialog, ttk
import apple_theme as at          # Apple HIG 主题层 (2026-12-10 美化改造)

def app_dir():
    """程序所在目录 —— 打包成 onefile exe 后不能用 __file__。

    PyInstaller onefile 会把代码解包到 %TEMP%\\_MEIxxxx\\ 再运行, __file__
    指向那个临时目录: 往它下面写 logs/ 和 crash.log, 程序一退出就被连带删掉
    (实测: exe 跑起来后 lan-monitor\\logs\\ 里的文件 mtime 停在启动之前,
    33MB 矿机日志全进了临时目录, 退出即丢)。
    frozen 时改用 sys.executable 的目录, 源码运行仍用 __file__。
    """
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


DEFAULT_PORT = 8788


# ---------------------------------------------------------------- 时间戳
# 告警必须能看出"什么时候发生的"。体检结论每 0.5 秒重算一次, 直接打当前时间
# 毫无意义(永远显示现在), 所以理由要记住**首次出现**的时刻。
def _hhmmss(ts=None):
    """本地时间的 HH:MM:SS —— 界面上的告警一律用这个格式。"""
    try:
        return time.strftime("%H:%M:%S", time.localtime(ts if ts else time.time()))
    except (TypeError, ValueError, OSError):
        return "--:--:--"


def _full_ts(ts=None):
    """完整时间戳 —— 体检窗口标题/事后追查用。"""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S",
                             time.localtime(ts if ts else time.time()))
    except (TypeError, ValueError, OSError):
        return "?"


def _alert_cell(icon, kind, ts, maxlen=14):
    """告警列的单行文本: 图标 + 名称 + 时间。

    告警列只有 224px。名称过长会把时间挤到看不见, 而"什么时候发生的"正是
    这条需求的意义所在 —— 所以宁可截断名称, 也要保证时间完整可见。
    """
    kind = (kind or "告警").strip()
    if maxlen and len(kind) > maxlen:
        kind = kind[:maxlen - 1] + "…"
    return "%s %s %s" % (icon, kind, _hhmmss(ts))


def _dur_cn(sec):
    """把秒数说成人话 (这条告警已经挂了多久)。"""
    try:
        sec = int(max(0, sec))
    except (TypeError, ValueError):
        return "?"
    if sec < 60:
        return "%d秒" % sec
    if sec < 3600:
        return "%d分" % (sec // 60)
    if sec < 86400:
        return "%d小时%d分" % (sec // 3600, sec % 3600 // 60)
    return "%d天%d小时" % (sec // 86400, sec % 86400 // 3600)

OFFLINE_SEC = 15
# 内核致命告警(Xid/MCE/掉卡)多久没复发就不再算"异常" —— 事件型告警不能永久挂红灯
FATAL_ALERT_TTL = 3600
# 心跳超时(秒): 实时模式正常 0.2s 一次, 静默这么久基本等于断电/死机
DEAD_SEC = 60
# 故意从 nvidia 驱动手里摘掉的卡(开机由 pci-stub 认领): 体检时按「已知排除」处理,
# 不参与链路降级/未被驱动认到/卡数差 判定, 否则这三条会永久挂红。键 = 面板机器名(小写)。
STUBBED_BDFS = {"<矿机6>": ["08:00.0"]}


def _norm_bdf(b):
    """把 0000:0c:00.0 和 00000000:0C:00.0 归一成 0c:00.0"""
    p = str(b or "").strip().lower().split(":")
    return ":".join(p[-2:]) if len(p) >= 2 else str(b or "")


TAIL_LINES = 2000
INT_RE = re.compile(r"^-?\d+$")
HOSTNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")

# 收集端日志轮转上限 (超过就转成 .1, 防止长期运行撑爆磁盘)
LOG_ROTATE_BYTES = int(os.environ.get("MINERMON_LOG_MAX",
                                      str(32 * 1024 * 1024)))


def rotate_if_big(path, limit=None):
    """日志超过上限就转成 <path>.1 (覆盖旧的 .1). 失败静默."""
    limit = LOG_ROTATE_BYTES if limit is None else limit
    try:
        if limit <= 0 or not os.path.exists(path):
            return
        if os.path.getsize(path) < limit:
            return
        bak = path + ".1"
        try:
            os.remove(bak)
        except OSError:
            pass
        os.replace(path, bak)
    except OSError:
        pass


def dbg_log(msg):
    """收集端内部诊断日志 (写 stderr, 不影响界面)."""
    try:
        sys.stderr.write("[minermon] %s\n" % msg)
    except Exception:                          # noqa: BLE001
        pass


# ---------------------------------------------------------------- 日志体检
# (级别, 正则, 人话说明). bad = 必须处理; warn = 存疑, 值得看一眼。
HEALTH_RULES = [
    ("bad", r"CUDA device enumeration returned 0 GPUs",
     "矿工枚举不到显卡 (会只挖 device 0)"),
    ("bad", r"FAULT during startup|retiring this GPU|all GPUs retired",
     "矿工启动即故障, 有卡被退役"),
    ("bad", r"Xid|GPU has fallen off the bus|fallen off the bus",
     "显卡掉线 (Xid / 供电 / PCIe)"),
    ("bad", r"驱动只认出|只认出 \d+ 张|PCI 上有 \d+ 张",
     "多卡没认全 (驱动只认出部分显卡)"),
    # 裸 "MCE" 会匹配内核正常启动信息 "MCE: In-kernel MCE decoding enabled."
    # (每台机都有, 不是错误) —— 早先据此报 "CPU/硬件机器检查异常" 是误报。
    # 真正的硬件错误只认: [Hardware Error] / Machine check exception|events logged / EDAC CE|UE
    ("bad", r"\[Hardware Error\]|Machine check exception|Machine check events logged|EDAC MC\d+:.*\b(CE|UE)\b",
     "硬件错误 (MCE / 内存 ECC)"),
    ("bad", r"EXT4-fs error|ext4-fs error|I/O error",
     "文件系统 / 磁盘错误"),
    ("bad", r"Out of memory|oom-kill", "内存耗尽 (进程被 OOM 杀掉)"),
    # 注意: PeakMiner 的 "thermal throttle enabled/disabled" 是**配置信息**,
    # 不是过热事件 —— 早先把它标成"过热降频"是误报 (温度根本不高)。
    # 真正触发保护才会出现 pause / resume。
    ("warn", r"thermal throttle:?\s*(?:paus|resum)",
     "触发了过热保护 (有卡被暂停/恢复)"),
    ("warn", r"thermal throttle disabled",
     "读不到 GPU 温度 → 过热保护被关闭 (多为驱动未就绪)"),
    ("warn", r"Temperature above threshold|thermal.*critical",
     "温度触及阈值"),
    ("warn", r"nvidia-uvm kernel module was not created",
     "驱动 nvidia-uvm 模块缺失 (CUDA 会不可用)"),
    ("warn", r"memory-clock activation failed|clock-query device initialization failed",
     "超频/锁频未生效 (驱动未就绪)"),
    ("warn", r"拉起矿工", "看门狗重启过矿工 (有过崩溃/退出)"),
    ("warn", r"no shares", "还没有被接受的份额"),
    ("warn", r"driver installed.*0 gpus|install OK: 0 GPU",
     "驱动装完但认出 0 张卡"),
]


# 体检只看日志的**最近 N 行**。
# 为什么: 原来对全部 2000 行跑 20 条正则 (还要先 "\n".join 成 ~150KB 大字符串),
# 单台 ~33ms; GUI 每 0.5s 刷一次 × 多台 → 日志填满后 CPU 被吃满、界面发卡。
# 致命事件都是**近期**发生的, 看最近 300 行足够, 成本降一个数量级。
HEALTH_TAIL_LINES = 300
# 体检结果缓存时长(秒)。体检不需要 0.5s 级实时性; 紧急告警走即时上报通道,
# 不受这个影响。
HEALTH_TTL = 3.0

# 重启频率告警: 窗口内重启达到这个次数就判异常。
# 事故: 矿工被看门狗每 5 分钟重启一次, 但秒级就恢复 → 算力/温度全正常 →
# 体检一直"良好", 只能看到偶尔"离线"。必须专门统计重启次数才看得见。
# 矿工"已运行时长"至少要掉这么多秒才算真的重启 (防止读数跳变误报)
RESTART_MIN_DROP = 300
RESTART_WINDOW_SEC = 600        # 10 分钟窗口
RESTART_BAD_COUNT = 2           # 窗口内 ≥2 次 = 异常
REBOOT_WARN_SEC = 300           # 系统启动不足 5 分钟 → 提示刚重启过

# 预编译正则: 避免每次 re.search 都走字符串→pattern 的查找
_HEALTH_RULES_C = [(lv, re.compile(rx, re.I), desc)
                   for lv, rx, desc in HEALTH_RULES]

# 份额拒绝率超过这个百分比才提示 (少量拒绝是正常的)
SHARE_REJECT_WARN_PCT = 5.0
# 累计份额少于此数不做比例判断 (刚开机 1 拒 5 接受 = 17%, 会误报)
SHARE_REJECT_MIN_SAMPLE = 50
# 矿工状态行: "Total  498.5 TH/s  1890 / 0  eff 100.0%  768W ..."
#                                              ↑接受 ↑拒绝
# 容错两种实际格式: "Total 298.84 MH/s 3 / 0" (标准), 以及算力暂缺时的
# "Total —  414 / 0" (em-dash, 实测 414 条) —— 原来要求数字开头会整行漏掉,
# 份额拒绝率告警对这些机器永久失效(漏报不误报)。
_SHARE_RE = re.compile(
    r"Total\s*(?::\s*)?(?:[\d.]+\s*\S*|—|-)\s+(\d+)\s*/\s*(\d+)")


def share_stats(log_lines):
    """从矿工状态行解析 (接受, 拒绝). 取最后一条; 解析不到返回 None."""
    acc = rej = None
    for ln in log_lines or []:
        m = _SHARE_RE.search(ln)
        if m:
            acc, rej = int(m.group(1)), int(m.group(2))
    if acc is None:
        return None
    return acc, rej


def build_pool_view(m):
    """矿池/本地算力对比视图 —— 纯读 m 里的内存数据, 不发任何网络请求.

    数据来自 handle_report 状态包里存的 m["pool_data"] (PoolWatcher 后台
    线程取回) 和 m["pool_ident"] (日志解析出的身份). 老 agent 没有身份行
    → 两者都没有 → 返回 None: 界面显示 '-'、体检跳过、不刷日志。
    """
    pd = m.get("pool_data")
    ident = m.get("pool_ident")
    if not isinstance(pd, dict) or not isinstance(ident, dict) \
            or not ident.get("wallet"):
        return None
    workers = pd.get("workers") or {}
    wname, w = "", None
    # 匹配优先级: ① 日志里的 worker 精确相等 ② 本机显示名/上报名精确相等。
    # 都不中 → matched="": 宁可显示 '-' 也绝不模糊匹配 —— 同一钱包下挂着
    # 多台机器的 worker, 拿错数据比没有数据更危险。
    for cand in (ident.get("worker") or "", m.get("display") or "",
                 m.get("name") or ""):
        if cand and cand in workers:
            wname, w = cand, workers[cand]
            break
    hs30 = w.get("hs_30m") if w else None
    hs3 = w.get("hs_3h") if w else None
    hs24 = w.get("hs_24h") if w else None
    local = m.get("hashrate_hs")
    ratio = ratio_24h = None
    if isinstance(local, (int, float)) and local > 0:
        if isinstance(hs30, (int, float)):
            ratio = hs30 / local
        if isinstance(hs24, (int, float)):
            ratio_24h = hs24 / local
    ts = pd.get("ts") or 0
    return {
        "provider": ident.get("provider") or "",
        "wallet": ident.get("wallet") or "",
        "worker": ident.get("worker") or "",
        "matched": wname,
        "hs_30m": hs30, "hs_3h": hs3, "hs_24h": hs24,
        "ratio": ratio, "ratio_24h": ratio_24h,
        "valid": w.get("valid") if w else None,
        "stale": w.get("stale") if w else None,
        "invalid": w.get("invalid") if w else None,
        "ts": ts,
        "error": pd.get("error") or "",
        "age": int(time.time() - ts) if ts else None,
    }


def analyze_miner(m, log_lines=None, offline_sec=OFFLINE_SEC,
                  dead_sec=None) -> dict:
    """对一台矿机做体检.

    返回 {"level": "good"|"warn"|"bad", "title": str, "reasons": [str]}
    """
    import time as _t
    dead_sec = dead_sec if dead_sec is not None else DEAD_SEC
    reasons_bad, reasons_warn = [], []

    # --- 日志文本规则 (只看最近 HEALTH_TAIL_LINES 行, 见常量处说明) ---
    _tail = log_lines[-HEALTH_TAIL_LINES:] if log_lines else []
    text = "\n".join(_tail)
    for lv, rx, desc in _HEALTH_RULES_C:
        if rx.search(text):
            (reasons_bad if lv == "bad" else reasons_warn).append(desc)

    # --- 遥测规则 ---
    gpus = m.get("gpus") or []
    if not m.get("last_seen"):
        reasons_warn.append("从未上报过数据")
    else:
        age = _t.time() - m["last_seen"]
        if age > dead_sec:
            reasons_bad.append("心跳中断 %.0f 秒 (疑似断电/死机)" % age)
        elif age > offline_sec:
            reasons_warn.append("超过 %.0f 秒没上报" % age)

    hr = m.get("hashrate_hs")
    if hr is not None and hr <= 0:
        reasons_bad.append("算力为 0")
    elif hr is None and gpus:
        reasons_warn.append("读不到算力")

    for g in gpus:
        t = g.get("temp")
        if isinstance(t, (int, float)):
            if t >= 85:
                reasons_bad.append("GPU%s 温度 %d°C 过高" % (g.get("index"), t))
            elif t >= 80:
                reasons_warn.append("GPU%s 温度 %d°C 偏高" % (g.get("index"), t))

    # --- PCIe 链路健康 (降速 / 降宽 / AER 错误) ---
    # 为什么要在面板里体现: 显卡不是"突然掉线"的, 掉之前通常先降速
    # (5.0->2.5 GT/s) 或累积可纠错错误。big 实测: 第二块一分四板的口 3
    # 链路只训练到 2.5GT/s、没有设备, 而面板当时全绿, 只能靠人工 lspci 才发现。
    _links = m.get("links") or []
    _stub = set(_norm_bdf(b) for b in STUBBED_BDFS.get(
        str(m.get("name") or "").strip().lower(), []))
    if _stub:
        _links = [x for x in _links if _norm_bdf(x.get("bdf")) not in _stub]
    if _links:
        def _spd(v):
            """'5.0 GT/s PCIe' → 5.0 ; 认不出返回 0"""
            try:
                return float(str(v).split()[0])
            except (TypeError, ValueError, IndexError):
                return 0.0

        def _norm(b):
            """把 0000:0c:00.0 和 00000000:0C:00.0 归一成 0c:00.0"""
            p = str(b or "").strip().lower().split(":")
            return ":".join(p[-2:]) if len(p) >= 2 else str(b or "")

        _spds = [_spd(x.get("speed")) for x in _links]
        _good = [s for s in _spds if s > 0]
        _top = max(_good) if _good else 0.0
        if _top > 0:
            _slow = [(x.get("bdf"), _spd(x.get("speed"))) for x in _links
                     if 0 < _spd(x.get("speed")) < _top]
            for _bdf, _s in _slow:
                reasons_warn.append(
                    "PCIe 链路降级: %s 只跑 %gGT/s (本机最高 %gGT/s) —— 线/接口接触不良"
                    % (_bdf, _s, _top))
        # 宽度: 同机多数是 1 就不报; 有比多数更窄的才报
        _wid = [x.get("width") for x in _links if str(x.get("width", "")).isdigit()]
        if len(_wid) >= 2:
            _wm = max(int(w) for w in _wid)
            if _wm > 0 and len(set(_wid)) > 1:
                _narrow = [x.get("bdf") for x in _links
                           if str(x.get("width", "")).isdigit() and int(x["width"]) < _wm]
                for _bdf in _narrow:
                    reasons_warn.append("PCIe 链路宽度不足: %s x%s (本机最高 x%d)"
                                        % (_bdf, dict((x.get("bdf"), x.get("width")) for x in _links).get(_bdf), _wm))
        # AER 可纠错错误: 端点 + **上游口** 都看。
        # 关键: 链路错误绝大多数记在上游口/一分四板的下游口上, 显卡端点
        # 自己常年是 0 (big 实测端点全 0、口上 RxErr+/BadTLP+)。只查端点会漏。
        for x in _links:
            for _tag, _node in (("", x), ("上游口 ", x.get("up") or {})):
                _aer = (_node or {}).get("aer") or {}
                _bad = [(k, v) for k, v in _aer.items() if isinstance(v, int) and v > 0]
                if _bad:
                    _txt = ", ".join("%s=%d" % kv for kv in sorted(_bad)[:3])
                    reasons_warn.append("PCIe 链路错误: %s%s %s (可纠错)"
                                        % (_tag, (_node or {}).get("bdf") or x.get("bdf"), _txt))
        # 总线上有卡但驱动没认到 → 明确点名是哪一张
        _drv_set = set(_norm(g.get("bus_id")) for g in gpus if g.get("bus_id"))
        _miss = [_norm(x.get("bdf")) for x in _links if _norm(x.get("bdf")) not in _drv_set]
        if _miss and _drv_set:
            reasons_bad.append("总线上的 %s 未被驱动认到 (枚举到但 probe 失败)"
                               % ", ".join(sorted(_miss)[:3]))

    # --- 驱动/显卡就绪状态 (没在挖矿时必须说清原因, 不能报"良好") ---
    drv = m.get("driver") or {}
    if drv:
        _nv = drv.get("pci_nv") or 0        # sysfs 里 NVIDIA 设备个数 (一卡=2)
        _g = drv.get("gpus")                # nvidia-smi 认到的卡数
        _smi = bool(drv.get("nvidia_smi"))
        if _nv == 0:
            # PCI 上连卡都没有 —— BIOS 层就没枚举到
            reasons_bad.append(
                "PCI 上找不到任何显卡 (0 个 NVIDIA 设备) —— 不是驱动问题: "
                "BIOS 里 Init Display First 要设 PEG(有核显的板子常默认 IGD)、"
                "开启 Above 4G Decoding; 并检查卡是否插到底 / riser 供电 / 插槽")
        elif not _smi:
            # 卡在, 但驱动没起来
            reasons_bad.append(
                "检测到 %d 个显卡设备, 但 nvidia-smi 不可用 —— 驱动未就绪"
                "(首次开机装驱动需 5-15 分钟; 若持续超时, 看 /var/lib/imgtool-logs/"
                "gpu-install.log)" % (_nv // 2))
        elif _g == 0:
            reasons_bad.append(
                "驱动在但认出 0 张卡 —— MMIO/插槽/供电问题, 查 gpu-install.log")
        elif _g is not None and (_nv // 2 - len(_stub)) > _g:
            reasons_warn.append(
                "PCI 上有 %d 张卡, 驱动只认出 %d 张 (差 %d 张) —— "
                "常见是 MMIO 不足(需 pci=realloc=on 并重启)或 riser 接触不良"
                % (_nv // 2 - len(_stub), _g, _nv // 2 - len(_stub) - _g))

    # --- 重启频率 (关键: 周期性重启靠算力/温度看不出来) ---
    _now = _t.time()
    _rl = [t for t in (m.get("_restarts") or [])
           if _now - t <= RESTART_WINDOW_SEC]
    if len(_rl) >= RESTART_BAD_COUNT:
        reasons_bad.append(
            "矿工在 %d 分钟内重启 %d 次 (最近一次 %d 秒前) —— 典型是看门狗误判"
            "或进程崩溃循环, 会持续丢算力" % (
                RESTART_WINDOW_SEC // 60, len(_rl), int(_now - _rl[-1])))
    elif len(_rl) == 1:
        reasons_warn.append(
            "矿工 %d 分钟前重启过 1 次" % int((_now - _rl[0]) / 60))

    _su = m.get("sys_uptime_s")
    if isinstance(_su, (int, float)) and _su < REBOOT_WARN_SEC:
        reasons_warn.append(
            "整机刚启动 %d 秒 (刚重启过; 若反复出现说明在重启循环)" % int(_su))

    # 日志里出现"干净关闭" = 矿工被主动停掉 (崩溃不会打这行)
    if re.search(r"INFO\s+shutting down", text):
        reasons_warn.append("日志里有 shutting down —— 矿工是被主动停掉的, 不是崩溃")

    # 过热保护阈值是否设得形同虚设 (如 200°C)
    _th = re.search(r"thermal throttle enabled: pause\s*≥\s*(\d+)", text)
    if _th and int(_th.group(1)) >= 110:
        reasons_warn.append(
            "过热保护阈值 %s°C 过高 (基本等于没保护, 建议 105°C 左右)"
            % _th.group(1))

    # 份额拒绝率: 少量拒绝正常, 超过 5% 才提示
    ss = share_stats(_tail)
    if ss:
        acc, rej = ss
        tot = acc + rej
        if tot >= SHARE_REJECT_MIN_SAMPLE:   # 样本太少不判断 (刚开机易误报)
            pct = rej * 100.0 / tot
            if pct > SHARE_REJECT_WARN_PCT:
                reasons_warn.append(
                    "份额拒绝率 %.1f%% (超过 %.0f%%, 共 %d 拒 / %d 接受)"
                    % (pct, SHARE_REJECT_WARN_PCT, rej, acc))
    ct = m.get("cpu_temp")
    if isinstance(ct, (int, float)):
        if ct >= 90:
            reasons_bad.append("CPU 温度 %.0f°C 过高" % ct)
        elif ct >= 80:
            reasons_warn.append("CPU 温度 %.0f°C 偏高" % ct)

    mu, mt = m.get("mem_used_mb"), m.get("mem_total_mb")
    if mu and mt and mu * 100 // mt >= 92:
        reasons_warn.append("内存占用 %d%% (接近耗尽)" % (mu * 100 // mt))

    # 内核致命告警（只报最近 1 小时内的）
    #
    # 为什么要按时间过滤: Xid/MCE 是"已发生的事件"，一旦记录就永远留在列表里，
    # 于是机器早就恢复了、面板还一直标红"异常"(实测 <矿机5> 的 10:54 Xid 挂了两天)。
    # 已经 1 小时没复发的，说明恢复了，就不再参与"异常"判定。
    _now_ts = time.time()
    for a in (m.get("alerts") or []):
        if a.get("level") == "fatal":
            _ats = a.get("ts") or a.get("seen_ts") or 0
            if _ats and (_now_ts - _ats) > FATAL_ALERT_TTL:
                continue
            reasons_bad.append("内核告警: %s%s" % (
                a.get("kind") or "硬件错误",
                ("  〔%s〕" % _hhmmss(_ats)) if _ats else ""))

    # --- 矿池/本地算力占比 (只读 m["pool_data"], 不发网络请求) ---
    # 矿池记的是"被接受的有效算力", 本地是"矿工自报速度"。
    # 占比明显偏低 = 份额在途丢失 (stale/被拒/延迟高); 偏高 = 本地读数偏低
    # 或矿池在平滑。
    # **不进 reasons_warn**: 算力对不上不代表机器有问题, 把整行染红会盖掉
    # 真正的硬件故障信号。单独返回 pool_notes, 面板只标"矿池算力"那两列。
    pool_notes = []
    pv = build_pool_view(m)
    if pv and pv.get("ratio") is not None and hr and hr > 0:
        _pct = pv["ratio"] * 100
        if _pct < 85:
            pool_notes.append(
                "矿池算力只有本地的 %.0f%% (矿池30分钟均值 %s vs 本地 %s) "
                "—— 份额在途丢失/被拒, 查 stale 与延迟"
                % (_pct, _fmt_hs(pv["hs_30m"]), _fmt_hs(hr)))
        elif _pct > 115:
            pool_notes.append(
                "矿池算力比本地高 %.0f%% (矿池30分钟均值 %s vs 本地 %s) "
                "—— 本地读数偏低或矿池在平滑/别的 worker 同名"
                % (_pct - 100, _fmt_hs(pv["hs_30m"]), _fmt_hs(hr)))

    # --- 份额过时 (stale) 监控: 基于 m["_shares"] (ShareTracker 实例) ---
    # 阈值: 近1小时 stale 率 > 2.0% (正常专线 <0.5%, 抖动线路 1~9%)
    #       或 24h 内峰值延迟 > 10000ms (即10秒, 说明线路抖动)
    tr = m.get("_shares")
    if tr is not None:
        st = tr.stats()
        pct_1h = st.get("pct_1h")          # None = 近1小时无样本
        if pct_1h is not None and pct_1h > 2.0:
            reasons_warn.append(
                "近1小时份额过时 %.1f%%（%d 过时 / %d 接受）—— 线路延迟偏高，可考虑按矿机换专线"
                % (pct_1h, st["stale_1h"], st["acc_1h"]))
        max_lat_24h = st.get("max_lat_24h")  # 毫秒
        if max_lat_24h is not None and max_lat_24h > 10000:   # 10秒
            reasons_warn.append(
                "24h内出现过时份额峰值延迟 %.0f 秒 —— 线路抖动"
                % (max_lat_24h / 1000))

    # --- 汇总 ---
    if reasons_bad:
        return {"level": "bad", "title": "异常",
                "reasons": reasons_bad + reasons_warn, "pool": pool_notes}
    if reasons_warn:
        return {"level": "warn", "title": "存疑",
                "reasons": reasons_warn, "pool": pool_notes}
    # 只有矿池对不上、机器本身没毛病 → 仍是"良好", 面板只标矿池列
    return {"level": "good", "title": "良好", "reasons": [], "pool": pool_notes}


# ---------------------------------------------------------------- 核心状态


def _fmt_hs(hs):
    """把 hashrate_hs 数值格式化成显示串 (字符串缺失时兜底)."""
    try:
        v = float(hs)
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    for div, unit in ((1e12, "TH/s"), (1e9, "GH/s"), (1e6, "MH/s"),
                      (1e3, "kH/s")):
        if v >= div:
            return "%.1f %s" % (v / div, unit)
    return "%.0f H/s" % v


# ------------------------------------------- 算力单位 (按挖矿软件指定)
# 不同矿工上报的算力单位不统一, 按软件名指定显示单位; 留空/自动 = 原自动升档。
# 选择存 hs_units.json (软件名小写 -> 单位), 重启不丢。
HS_UNIT_CHOICES = ("自动", "H/s", "kH/s", "MH/s", "GH/s", "TH/s", "PH/s")
HS_UNIT_MULT = {"H/s": 1.0, "kH/s": 1e3, "MH/s": 1e6, "GH/s": 1e9,
                "TH/s": 1e12, "PH/s": 1e15}
_hs_unit_prefs = {}


def _hs_units_path():
    return os.path.join(app_dir(), "hs_units.json")


def _load_hs_units():
    global _hs_unit_prefs
    try:
        with open(_hs_units_path(), encoding="utf-8") as f:
            v = json.load(f)
        if isinstance(v, dict):
            _hs_unit_prefs = {str(k).strip().lower(): str(x)
                              for k, x in v.items() if k}
    except Exception:                       # noqa: BLE001
        pass


def _norm_software(name):
    """矿工软件名归一: 小写 + 去掉版本号 (peakminer 2.20.5 -> peakminer)."""
    return re.split(r"[\s,;]+", (name or "").strip().lower())[0]


def _fmt_hs_for(hs, software, raw_str=""):
    """按该软件配置的显示单位格式化算力 (hs 为归一化 H/s 数值)。
    未配置/自动: 有原上报串用原串, 否则自动升档 (原行为)。"""
    unit = _hs_unit_prefs.get(_norm_software(software), "自动")
    if unit in HS_UNIT_MULT and hs is not None:
        try:
            v = float(hs)
        except (TypeError, ValueError):
            v = None
        if v is not None and v > 0:
            return "%.*f %s" % (2, v / HS_UNIT_MULT[unit], unit)
    return raw_str or _fmt_hs(hs)


def sanitize(s):
    return re.sub(r"[^A-Za-z0-9._-]", "_", s or "unknown")[:64]


class MinerCore(object):
    """矿机状态注册表 + 指令队列 (与 HTTP/GUI 解耦, 可单测)."""

    def __init__(self, log_dir):
        self.log_dir = log_dir
        os.makedirs(log_dir, exist_ok=True)
        self.miners = {}      # key -> dict
        self.pending = {}     # key -> [cmd]
        self._health = {}     # key -> (过期时刻, 体检结果) —— 见 _health_of
        # key -> {理由签名: 首次出现时刻} —— 让告警能说出"什么时候开始的"
        self._reason_seen = {}
        self.history = MinerHistory()  # 历史数据
        self.stale_detector = MinerStaleDetector()  # 僵死检测
        self._last_sample = {}  # key -> last sample time
        # 矿池取数器 (后台线程 + 缓存, get() 立即返回)。pool_stats 导入
        # 失败时为 None → 整个矿池功能静默关闭, 不影响其它功能。
        self.pool = PoolWatcher() if PoolWatcher is not None else None
        # 份额事件追踪器类型 (按矿机各建一个, 存 m["_shares"]); pool_stats
        # 缺失时为 None → 该功能静默关闭, 不影响上报与 GUI。
        self.ShareTracker = ShareTracker

    # ---- 矿池身份识别 ----
    def _ensure_pool_ident(self, m):
        """从矿工日志解析 (币/钱包/worker/矿池), 结果永久缓存.

        为什么懒识别: 身份行只在矿工**启动时**打一次, 而启动日志在内存
        环形缓冲里早被冲掉 —— 所以先查 m["log"] (deque), 查不到再从落盘
        日志**开头**找 (read_head)。
        为什么加守卫: 日志包 0.2s 一个, 不能每次都跑正则。只在没有 ident
        或 ident 里 worker 为空时尝试; 解析成功后一直缓存, 直到 worker 名
        变了 (改名功能会改 worker) 才重新识别 —— 判据是"缓存的 worker 名
        在日志里已找不到"。
        """
        if self.pool is None or parse_identity is None:
            return
        # 代理直接报上来的身份优先 —— SRB 机器日志里没有 coin= 行, 日志解析
        # 永远失败, 只能靠这条。只补一次, 之后按普通缓存处理。
        _pi = m.get("payload_ident")
        _cur = m.get("pool_ident")
        if isinstance(_pi, dict) and _pi.get("wallet") \
                and not (isinstance(_cur, dict) and _cur.get("wallet")):
            d = dict(_pi)
            host = d.get("host") or ""
            d["provider"] = ("kryptex" if "kryptex" in host else
                             ("2miners" if "2miners" in host else ""))
            coin = (d.get("coin") or "").lower()
            if not coin and "kryptex" in host:
                coin = "pearl"       # peakminer 用 --coin pearl, 代理只认 --algorithm
            d["ticker"] = {"pearl": "prl", "quantus": "qtc"}.get(coin, coin)
            m["pool_ident"] = d
        ident = m.get("pool_ident")
        if isinstance(ident, dict) and ident.get("wallet"):
            if ident.get("worker"):
                # worker 名可能已被改名 —— 日志里还找得到旧名 = 没改, 直接
                # 用缓存 (这一步只是 200 行字符串包含检查, 不跑正则)
                if any(ident["worker"] in ln
                       for ln in list(m["log"])[-200:]):
                    return
                # 旧名从近期日志消失: 要么是改名, 要么只是身份行滚出缓冲
                # (长跑机器很常见)。**不能直接丢缓存** —— 丢了就每包都
                # 重解析+重读文件头。改为节流重解析: 解析出新 worker 名
                # = 改名, 更新缓存; 解析不到 = 只是滚出去了, 保留旧缓存。
                if time.time() - m.get("_pool_ident_try", 0) < 30:
                    return
                m["_pool_ident_try"] = time.time()
                new = parse_identity(list(m["log"] or []))
                if not new and read_tail_lines is not None and m.get("log_path"):
                    new = parse_identity(read_tail_lines(m["log_path"]))
                if not new and read_identity_scan is not None and m.get("log_path"):
                    new = read_identity_scan(m["log_path"])
                if not new and read_head is not None and m.get("log_path"):
                    new = parse_identity(read_head(m["log_path"]))
                if new and new.get("wallet") and new.get("worker"):
                    m["pool_ident"] = new
                return
            else:
                # worker 为空 (身份行没带 /worker): 允许重试, 但加节流 ——
                # 日志包 0.2s 一个, 不能每次都跑正则
                if time.time() - m.get("_pool_ident_try", 0) < 30:
                    return
                m["_pool_ident_try"] = time.time()
        else:
            # 完全没识别出身份 (老 agent 日志里根本没有 coin= 行): 这种机器
            # 永远不会解析成功, 必须节流, 否则每个 0.2s 日志包都白跑一遍
            # 正则 —— 多台老 agent 会明显吃 CPU。30s 试一次足够 (矿工重启
            # 后身份行重新出现, 最迟 30s 内就能识别上)。
            if time.time() - m.get("_pool_ident_try", 0) < 30:
                return
            m["_pool_ident_try"] = time.time()
        # ① 内存环形缓冲 (启动后不久能命中)
        if parse_identity is not None:
            ident = parse_identity(list(m["log"] or []))
        # ② 落盘日志尾部 (追加写的日志, 最后一次身份行通常在靠尾位置)
        if not ident and read_tail_lines is not None and m.get("log_path"):
            ident = parse_identity(read_tail_lines(m["log_path"]))
        # ③ 全文件扫描 (身份行可能落在文件正中间: 只在启动时打, 又跑了好几天)
        if not ident and read_identity_scan is not None and m.get("log_path"):
            ident = read_identity_scan(m["log_path"])
        # ④ 落盘日志开头 (兜底: 有些机器只在首次启动打过身份行)
        if not ident and read_head is not None and m.get("log_path"):
            ident = parse_identity(read_head(m["log_path"]))
        if ident and ident.get("wallet"):
            m["pool_ident"] = ident

    # ---- 上报 ----
    def handle_report(self, payload, client_ip, dispatch=True):
        """接收矿机上报 (实时日志 + 周期状态包)。

        dispatch=False 时(拉取模式)绝不消费指令队列 —— 见下方指令下发块注释。
        """
        if not isinstance(payload, dict):
            raise ValueError("上报须为 JSON 对象")
        name = str(payload.get("name") or "unknown")
        ip = str(payload.get("ip") or "").strip()
        # 代理报来的 IP 若是回环/空/0.0.0.0, 一律改用 TCP 源地址。
        # 事故: 代理探测本机 IP 失败时会退化到解析主机名, 而 /etc/hosts 里是
        # "127.0.1.1 <主机名>" → 报来 127.0.0.1 → 这里按 IP 做主键, 于是列表里
        # **多出一台 127.0.0.1 的幽灵机器**(同名、0 卡、一直"心跳中断")。
        if not ip or ip.startswith("127.") or ip == "0.0.0.0":
            ip = client_ip
        # ---- 机器主键: MAC 优先 ----
        # 按 IP 做主键时, DHCP 换个地址就会多出一条同名"幽灵行", 面板显示
        # "离线 N 小时", 用户会误以为机器挂了 (实测 <矿机6> 因此被手动断电重启)。
        # MAC 不随 DHCP 变, 每条链路唯一 → 用它做键。老 agent 没有 mac 字段时
        # 自动退回 mid → ip, 完全向后兼容。
        _mac = str(payload.get("mac") or "").strip().lower()
        # mid 也要 lower —— _deliver_cmds 那边按小写查队列, 这里不转会算出两个不同 key
        _mid = str(payload.get("mid") or "").strip().lower()
        key = _mac or _mid or ip or name
        if key not in self.miners and key != ip:
            # 这台机器以前是按 IP 记的 → 把旧行整体接过来, 保住日志/份额/告警历史
            old = self.miners.pop(ip, None)
            if old is None:
                for k2, m2 in list(self.miners.items()):
                    if ((m2.get("display") or m2.get("name")) == name
                            and not m2.get("mac")):
                        old = self.miners.pop(k2, None)
                        break
            if old is not None:
                old["_migrated_from"] = ip
                self.miners[key] = old
        m = self.miners.setdefault(key, {"log": deque(maxlen=TAIL_LINES),
                                         "log_path": ""})
        # 矿工身份: 优先用代理直接报上来的 (SRBMiner 日志里不打 coin=/wallet= 行,
        # 只能由代理读进程命令行得到; 日志解析在 SRB 机器上永远失败)。
        _pid = payload.get("identity")
        if isinstance(_pid, dict) and _pid.get("wallet"):
            m["payload_ident"] = _pid
        if _mac:
            m["mac"] = _mac
        if _mid:
            m["mid"] = _mid
        # 实时模式下会收到"只带日志增量"的包 (heartbeat=False):
        # 这种包不含 gpus/hashrate, 不能拿它覆盖已存的完整状态。
        partial = payload.get("heartbeat") is False
        upd = {
            "key": key,
            "name": name,
            # 矿工软件+版本 (agent 从矿工 API 取; 老 agent 无此字段时保留旧值)
            "miner": payload.get("miner") or m.get("miner") or "",
            # 若本地已改名(display), 保留本地显示名, 不被上报覆盖
            "display": m.get("display") or name,
            "ip": ip,
            "last_seen": time.time(),
            "_last_report": time.time(),  # 僵死检测用 (任何包都更新)
        }
        # 运行时长 (任何包都收, 用于发现重启)
        _mu = payload.get("miner_uptime_s")
        _su = payload.get("sys_uptime_s")
        if isinstance(_mu, (int, float)):
            prev = m.get("miner_uptime_s")
            # 已运行时长"变小" = 矿工可能被重启了。
            #
            # ⚠ 不能一见变小就判定重启 —— 会误报。真实踩过的坑:
            #   peakminer 是"父进程 + fork 子进程"的结构, 代理取的是
            #   max(所有 peakminer 的已运行时长)。某次扫描只读到子进程、
            #   或子进程重新 fork 时, 这个值会**突然变小几百秒到几千秒**,
            #   但那只是"读数跳变", 矿工根本没重启过 (实测: 矿工已连续运行
            #   27 小时, 监控却报"6 分钟前重启过 1 次")。
            #
            # 现在的判据:
            #   ① 系统启动时长(sys_uptime_s)没有同时变小 —— 整机没重启;
            #   ② 矿工时长比上次小 > 300 秒 —— 真正的重启会让计时从 0 开始,
            #      跨度量级是"几千秒", 而读数跳变通常只有几秒~几十秒。
            _sys_prev = m.get("sys_uptime_s")
            # 变量必须是 _su(sys_uptime_s) —— 之前误写成 _mu(矿工时长), 该子句恒为
            # False 成死代码, 且 _su 为字符串时 `_su >= _sys_prev - 5` 直接 TypeError
            _sys_ok = (not isinstance(_su, (int, float))
                       or not isinstance(_sys_prev, (int, float))
                       or _su is None
                       or _su >= _sys_prev - 5)      # 系统没重启
            if (prev is not None and _mu < prev - RESTART_MIN_DROP
                    and _sys_ok):
                rl = m.setdefault("_restarts", [])
                rl.append(time.time())
                del rl[:-40]                      # 只留最近 40 次
                # 矿工重启 → 丢弃矿池身份缓存 (钱包/矿池可能已随 start.sh 改;
                # 旧缓存只在 worker 名消失时才重解析, 钱包变了 worker 没变
                # → 永远不刷新)。置 None 后 _ensure_pool_ident 从日志尾部重解析。
                m["pool_ident"] = None
            m["miner_uptime_s"] = _mu
        if isinstance(_su, (int, float)):
            prevb = m.get("sys_uptime_s")
            if prevb is not None and _su < prevb - 5:
                bl = m.setdefault("_reboots", [])
                bl.append(time.time())
                del bl[:-40]
            m["sys_uptime_s"] = _su
        if not partial:
            gpus = payload.get("gpus")
            upd["gpus"] = gpus if isinstance(gpus, list) else []
            # PCIe 链路状态 (agent 2.6+ 才有; 老 agent 没有这个键 → 空列表, 面板显示 "-")
            _lk = payload.get("links")
            upd["links"] = _lk if isinstance(_lk, list) else []
            upd["hashrate_hs"] = payload.get("hashrate_hs")
            upd["hashrate_str"] = payload.get("hashrate_str") or ""
            # CPU / 内存 / 负载
            upd["cpu_temp"] = payload.get("cpu_temp")
            upd["cpu_cores"] = payload.get("cpu_cores") or []
            upd["cpu_pct"] = payload.get("cpu_pct")
            upd["cpu_threads"] = payload.get("cpu_threads")
            upd["load"] = payload.get("load") or []
            upd["mem_used_mb"] = payload.get("mem_used_mb")
            upd["mem_total_mb"] = payload.get("mem_total_mb")
            oc = payload.get("oc")
            if isinstance(oc, dict):
                upd["oc"] = oc
            # 功耗上限: 当前值 + 允许范围, GUI 的「功耗限制」窗口要用
            pl = payload.get("power_limits")
            if isinstance(pl, list):
                upd["power_limits"] = pl
            drv = payload.get("driver")
            if isinstance(drv, dict):
                upd["driver"] = drv
            mv = payload.get("miner_version")
            if isinstance(mv, dict):
                upd["miner_version"] = mv
        m.update(upd)
        
        # 记录历史数据 (每 30 秒采样一次)
        now = time.time()
        last_sample = self._last_sample.get(key, 0)
        if not partial and (now - last_sample) >= 30:
            self._last_sample[key] = now
            self.history.add(key, upd.get("hashrate_hs"), upd.get("gpus"),
                           upd.get("cpu_temp"), upd.get("mem_used_mb"))
        
        # 僵死检测 (只在状态包时检查, 避免日志包频繁误判)
        if not partial:
            stale = self.stale_detector.check(key, m, now)
            if stale and stale.get("is_stale") and not stale.get("throttled"):
                m["stale_alert"] = {
                    "level": stale.get("level", "warn"),
                    "message": stale.get("message", ""),
                    "reasons": stale.get("reason", []),
                    "time": now,
                }
                # 触发自动重启（已禁用 - 防止误触发）
                # if stale.get("should_restart"):
                #     m["_should_auto_restart"] = True
                pass

        # 崩溃现场: 保留最后一份状态快照 (断电后仍在, 用于事后复盘)
        snap = payload.get("snapshot")
        if isinstance(snap, list) and snap:
            m["snapshot"] = snap
        # 内核告警 (Xid/MCE/掉卡): 累积保留, 去重
        pending = []
        al = payload.get("alerts")
        if isinstance(al, list):
            for a in al:
                if not isinstance(a, dict):
                    continue
                sig = (a.get("kind"), (a.get("line") or "")[:80])
                seen = m.setdefault("_alert_seen", set())
                if sig in seen:
                    continue
                seen.add(sig)
                # 告警必须带时间: 优先用矿机代理给的 ts, 没有就记收集端首次看到的时间
                a.setdefault("ts", now)
                a["seen_ts"] = now
                m.setdefault("alerts", []).append(a)
                pending.append(a)
        # 日志落盘 (按矿机分文件) + 内存环形缓冲
        chunk = payload.get("log") or ""
        if chunk or pending:
            if not m["log_path"]:
                fname = "%s_%s.log" % (sanitize(key.replace(":", "-")), sanitize(name))
                m["log_path"] = os.path.join(self.log_dir, fname)
        for a in pending:      # 告警同时写日志文件, 便于事后 grep
            try:
                with open(m["log_path"], "a", encoding="utf-8",
                          errors="replace") as lf:
                    lf.write("[%s] %s >>> %s\n" % (
                        time.strftime("%H:%M:%S"), a.get("kind"),
                        a.get("line")))
            except (OSError, TypeError):
                pass
        chunk = payload.get("log") or ""
        if chunk:
            if not m["log_path"]:
                fname = "%s_%s.log" % (sanitize(key.replace(":", "-")), sanitize(name))
                m["log_path"] = os.path.join(self.log_dir, fname)
            # 写盘失败不能让指令投递被跳过 —— 之前这里裸奔, 一旦写失败
            # (并发/权限/磁盘满) 就抛异常, pending 永远清不掉, 远程超频失效。
            try:
                rotate_if_big(m["log_path"])
                with open(m["log_path"], "a", encoding="utf-8") as f:
                    f.write(chunk)
            except OSError as e:
                dbg_log("日志写盘失败 (%s): %s" % (m["log_path"], e))
            for line in chunk.splitlines():
                m["log"].append(line)
                if self.ShareTracker is not None:
                    try:
                        tr = m.get("_shares")
                        if tr is None:
                            # 每台矿机一个份额追踪器, 保证占比按机器隔离
                            # (全局一个会把所有机器的 stale 混在一起)
                            tr = m["_shares"] = self.ShareTracker()
                            # 首建时从落盘日志回补近24h事件, 让重启后
                            # 份额列立即有历史, 不用等跑满一天
                            try:
                                tr.backfill(m.get("log_path"))
                            except Exception:              # noqa: BLE001
                                pass
                        tr.feed_line(line)
                    except Exception:                      # noqa: BLE001
                        pass      # 份额统计坏了不能影响日志主流程
        # 矿池身份识别: 必须放在日志追加**之后** —— 身份行(coin=…/worker)
        # 可能就在这个包里, 放在前面首包永远拿不到。内部有守卫+节流,
        # 已识别的机器只是 200 行包含检查, 不跑正则。
        self._ensure_pool_ident(m)
        # 矿池侧算力取数 (紧跟身份识别, 首包识别成功首包就能取到数)。
        # 只在状态包时做 —— 5s 一次, 且 PoolWatcher 内部按 (池,币,钱包)
        # 缓存 90s, get() 立即返回, 绝不在请求处理线程里做阻塞 HTTP。
        if not partial:
            ident = m.get("pool_ident")
            if self.pool is not None and isinstance(ident, dict) \
                    and ident.get("wallet"):
                try:
                    m["pool_data"] = self.pool.get(ident)
                except Exception:                      # noqa: BLE001
                    pass      # 矿池功能坏了不能影响上报主流程
        # ---- 指令下发: 只跟随"状态包", 且要能应付重投 ----
        #
        # 为什么不能见包就给 (真实故障: "关机有时不生效"):
        #   代理是 0.2s 一次"日志增量包" + 5s 一次"状态包"。
        #   但代理只在**状态包**那次才执行返回的指令
        #   (agent.py: `if send_stat: run_commands(data)`)。
        #   原来这里对每个包都 `pop` 出指令并返回 —— 于是指令经常在
        #   **增量包**里被取走, 代理拿到后因为 send_stat=False 直接丢弃,
        #   而队列已经空了 → 指令永久丢失, 且不会重试。
        #
        # 修法(只改收集端, 矿机上的代理一行都不用动):
        #   ① 只把指令塞给"状态包"(带 gpus 字段的那个), 增量包一律回空;
        #   ② 指令不立刻 pop, 而是标记 _sent 并保留, 等下一条状态包再发一次,
        #      收到第 2 条状态包才真正删除 —— 防"状态包发出但响应丢了"。
        is_state = isinstance(payload.get("gpus"), list)
        # dispatch=False(拉取模式): 之前 fetch 走这条路径会把 pending 消费掉塞进
        # 返回值, 而 fetch 把返回值丢弃 → reboot/shutdown 永远发不出去(用户以为
        # 机器会关机就去拔 AC, 实际指令丢了 → 硬断电损坏文件系统)。拉取模式的投递
        # 统一交给 _deliver_cmds(POST /cmd, 成功才出队)。
        if not is_state or not dispatch:
            return {"commands": []}
        pend = self.pending.get(key) or []
        out = []
        for c in list(pend):
            # reboot / shutdown 必须「发一次就出队」：
            #   双发机制对超频/改名是安全的(幂等)，但对重启/关机不是 ——
            #   机器重启回来后第二次投递会让它再重启一次
            #   (实测留下一条只有 42 秒的 boot 记录)。这类一次性动作不重发。
            if c.get("type") in ("reboot", "shutdown"):
                out.append({k: v for k, v in c.items() if k != "_sent"})
                pend.remove(c)
                continue
            if not c.get("_sent"):
                c["_sent"] = 1
                out.append({k: v for k, v in c.items() if k != "_sent"})
            else:
                # 已经发过一次(说明上一轮状态包代理没收到/没执行) → 再发一次并删掉
                out.append({k: v for k, v in c.items() if k != "_sent"})
                pend.remove(c)
        if not pend:
            self.pending.pop(key, None)
        return {"commands": out}

    # ---- 指令 ----
    def queue_oc(self, key, core, mem, power, gpu_core="", gpu_mem="",
                 gpu_power="", core_mode="", mem_mode="", power_mode="",
                 cap="", gpu_cap=""):
        vals = {}
        for label, v in (("核心", core), ("显存", mem), ("功耗", power)):
            v = str(v or "").strip()
            if v and not INT_RE.match(v):
                raise ValueError("%s锁频/上限须为整数, 当前: %r" % (label, v))
            vals["core" if label == "核心" else
                 "mem" if label == "显存" else "power"] = v
        _cap = str(cap or "").strip()
        if _cap and not INT_RE.match(_cap):
            raise ValueError("核心上限须为整数, 当前: %r" % _cap)
        vals["cap"] = _cap
        # 单卡覆盖: 逗号列表 (空槽=用全局). 逐槽校验, 空串允许。
        for gk, gv in (("gpu_core", gpu_core), ("gpu_mem", gpu_mem),
                       ("gpu_power", gpu_power), ("gpu_cap", gpu_cap)):
            raw = (gv or "").strip()
            if not raw:
                vals[gk] = ""
                continue
            for part in raw.split(","):
                part = part.strip()
                if part and not INT_RE.match(part):
                    raise ValueError("单卡 %s 的值须为整数: %r" % (gk, part))
            vals[gk] = ",".join(p.strip() for p in raw.split(","))
        # 模式 (偏移/定频/锁频); 空 = 用镜像烘焙值
        for mk, mv in (("core_mode", core_mode), ("mem_mode", mem_mode),
                       ("power_mode", power_mode)):
            v = str(mv or "").strip().lower()
            if v and v not in ("offset", "fixed", "lock", "off", "limit"):
                raise ValueError("未知模式: %r" % mv)
            vals[mk] = v
        if not any(vals.values()):
            raise ValueError("未填写任何超频参数")
        if key not in self.miners:
            raise ValueError("矿机不在线, 无法下发")
        # 必须把单卡覆盖和模式一起下发 —— 之前漏了, 单卡超频永远发不出去
        self.pending.setdefault(key, []).append(
            {"type": "oc", "core": vals["core"],
             "mem": vals["mem"], "power": vals["power"],
             "core_mode": vals.get("core_mode", ""),
             "mem_mode": vals.get("mem_mode", ""),
             "power_mode": vals.get("power_mode", ""),
             "gpu_core": vals.get("gpu_core", ""),
             "gpu_mem": vals.get("gpu_mem", ""),
             "gpu_power": vals.get("gpu_power", ""),
             "cap": vals.get("cap", ""),
             "gpu_cap": vals.get("gpu_cap", "")})

    def queue_oc_live(self, key, items):
        """热改单卡超频：只动 items 里列出的卡，不重启矿工。

        items: [{"i": 0, "core": 350, "cap": 2900, "mem": 810, "power": 250}]
               字段可省略 = 不改。
        """
        if key not in self.miners:
            raise ValueError("矿机不在线, 无法下发")
        clean = []
        for it in items or []:
            try:
                idx = int(it.get("i"))
            except (TypeError, ValueError):
                continue
            row = {"i": idx}
            for f in ("core", "cap", "mem", "power"):
                v = str(it.get(f, "") or "").strip()
                if v:
                    if not INT_RE.match(v):
                        raise ValueError("GPU%d 的 %s 须为整数: %r" % (idx, f, v))
                    row[f] = int(v)
            if len(row) > 1:
                clean.append(row)
        if not clean:
            raise ValueError("没有检测到任何修改")
        self.pending.setdefault(key, []).append(
            {"type": "oc_live", "items": clean})

    def queue_reboot(self, key, delay=3):
        """下发重启指令 (刷完机让 grub 多卡内核参数生效).

        延迟执行: 矿机端先回本次响应, 收集端才知道是"重启"而不是"死机"。
        """
        if key not in self.miners:
            raise ValueError("这台矿机还没有任何记录, 无法下发")
        # 离线也入队（理由同 queue_shutdown）：回网后立即执行。
        self.pending.setdefault(key, []).append(
            {"type": "reboot", "delay": int(delay)})

    def queue_clear_penalty(self, key, delay=3):
        """下发"取消降频惩罚"：删掉 /etc/imgtool-oc-penalty 并重启矿工。

        惩罚文件是看门狗在"无端掉卡"时累加写的（每次 +50MHz），面板原来
        没有撤销入口，只能登机器手动删。这条指令清掉它，矿工就回到
        /etc/imgtool-oc.conf 里配置的正常偏移。
        """
        if key not in self.miners:
            raise ValueError("矿机不在线, 无法下发")
        m = self.miners.get(key) or {}
        age = time.time() - (m.get("last_seen") or 0)
        if age > OFFLINE_SEC:
            raise ValueError(
                "矿机已 %d 秒没有上报(离线), 指令发不出去。\n"
                "请确认它还在线再试。" % int(age))
        self.pending.setdefault(key, []).append(
            {"type": "clear_penalty", "delay": int(delay)})

    def queue_shutdown(self, key, delay=5):
        """下发关机指令 (供断电前使用)。

        与重启不同: 关机后不会自己起来, 用户要去拔 AC。矿机电源没有 PS_ON,
        关机后 12V 仍带电, 所以矿机端会先 sync + 停矿工再 poweroff,
        保证落盘干净 —— 用户看到"关机完成"提示后再拔电才安全。
        """
        if key not in self.miners:
            raise ValueError("这台矿机还没有任何记录, 无法下发")
        # 离线也照样入队：驱动卡死的机器会停止上报(状态掉成"离线"),
        # 但它其实还在跑 —— 这时拒发才是死路。入队后它回网的第一条状态包就会执行。
        self.pending.setdefault(key, []).append(
            {"type": "shutdown", "delay": int(delay)})

    def queue_rename(self, key, name, do_host=True, do_worker=True):
        """远程改名: 三处独立开关 —— A 显示名 / B 主机名 / C 矿池 worker 名."""
        name = str(name or "").strip()
        if not name:
            raise ValueError("请填写新名字")
        if not HOSTNAME_RE.match(name):
            raise ValueError("名字限 1-63 位: 字母数字和 - _ . (不能有空格/中文)")
        if key not in self.miners:
            raise ValueError("矿机不在线, 无法下发")
        # A) 显示名: 收集端本地生效 (改文件名 + 列表显示)
        if do_host or do_worker or True:
            m = self.miners[key]
            old = m.get("name") or ""
            m["display"] = name
            # 日志文件名跟着改 (内容追加进新文件)
            if old and old != name:
                m["log_path"] = ""      # 下次上报按新名字重建文件
        self.pending.setdefault(key, []).append(
            {"type": "rename", "name": name,
             "host": bool(do_host), "worker": bool(do_worker)})

    # ---- 删除 ----
    def remove(self, key, drop_log=True):
        """把一台矿机从列表里移除 (连带它的指令队列与日志文件)。

        注意: 只在线的机器删了会**马上又出现** —— 它每 0.2s 还在上报,
        handle_report 会重建条目。所以这个功能是给"已经拆掉/换掉/不再用"
        的机器清列表用的; 调用方应据此提示用户。

        返回被删掉的条目 (dict), 不存在则返回 None。
        """
        m = self.miners.pop(key, None)
        self.pending.pop(key, None)
        self._health.pop(key, None)
        if m is None:
            return None
        if drop_log:
            p = m.get("log_path") or ""
            if not p:      # 还没写过日志文件 → 按命名规则推
                p = os.path.join(self.log_dir, "%s_%s.log" % (
                    sanitize(m.get("ip") or key), sanitize(m.get("name") or "")))
            try:
                if p and os.path.isfile(p):
                    os.remove(p)
            except OSError:
                pass
        return m

    # ---- 查询 ----
    _last_ghost_sweep = 0.0

    def _drop_ghost_rows(self):
        """删掉"同名但长期离线"的幽灵行。

        现象: 同一台矿机换过 IP(或从另一网段上报过一次), 面板按 IP 做主键就会多出
        一条同名记录, 一直显示"离线 N 小时"。实测 <矿机6> 因此有一条
        <IP> 的幽灵(离线 11 小时), 用户看到后以为机器挂了, 手动断电重启。
        规则: 同名多条时保留在线的那条, 其余离线超过 1 小时的直接删。
        """
        now = time.time()
        if now - self._last_ghost_sweep < 300:      # 5 分钟扫一次就够
            return
        self._last_ghost_sweep = now
        groups = {}
        for k, m in list(self.miners.items()):
            nm = m.get("display") or m.get("name") or k
            groups.setdefault(nm, []).append((k, m))
        for nm, items in groups.items():
            if len(items) < 2:
                continue
            alive = [k for k, m in items
                     if now - (m.get("last_seen") or 0) <= OFFLINE_SEC]
            if not alive:
                continue                            # 全离线: 可能是真断电, 别删
            for k, m in items:
                if k in alive:
                    continue
                if now - (m.get("last_seen") or 0) > 3600:
                    try:
                        self.remove(k)
                    except Exception:
                        pass

    def rows(self):
        self._drop_ghost_rows()
        now = time.time()
        out = []
        for key, m in list(self.miners.items()):
            age = now - m.get("last_seen", 0)
            al = m.get("alerts") or []
            fatal = [a for a in al if a.get("level") == "fatal"]
            # 效率 = 算力 ÷ 功耗 (功耗为各卡上报之和, W; 单位归一到 MH/W 显示,
            # 大数自动升档 GH/W; 任一缺失则留空)
            eff_s = ""
            try:
                _hs = float(m.get("hashrate_hs") or 0)
                _pw = sum(float((g or {}).get("power") or 0)
                          for g in (m.get("gpus") or []) if isinstance(g, dict))
                if _hs > 0 and _pw > 0:
                    _mhw = _hs / _pw / 1e6
                    eff_s = ("%.1f GH/W" % (_mhw / 1000.0)
                             if _mhw >= 1000 else "%.2f MH/W" % _mhw)
            except Exception:                   # noqa: BLE001
                pass
            out.append({
                "key": key,
                "name": m.get("display") or m.get("name", ""),
                "ip": m.get("ip", ""),
                "gpus": len(m.get("gpus") or []),
                "hashrate": _fmt_hs_for(m.get("hashrate_hs"), m.get("miner") or "",
                                        m.get("hashrate_str") or ""),
                "hashrate_hs": m.get("hashrate_hs"),
                "eff": eff_s,
                "display": m.get("display") or "",
                "miner": m.get("miner") or "",
                "cpu_temp": m.get("cpu_temp"),
                "cpu_cores": m.get("cpu_cores") or [],
                "cpu_pct": m.get("cpu_pct"),
                "cpu_threads": m.get("cpu_threads") or (m.get("driver") or {}).get("cpu_threads"),
                "load": m.get("load") or [],
                "mem_used_mb": m.get("mem_used_mb"),
                "mem_total_mb": m.get("mem_total_mb"),
                "oc": m.get("oc") or {},
                "power_limits": m.get("power_limits") or [],
                "links": m.get("links") or [],
                "online": age <= OFFLINE_SEC,
                "age": int(age),
                # 告警: fatal 级别优先展示; dead=心跳超时(疑似断电/死机)
                "alerts": len(al),
                "fatal": len(fatal),
                "last_alert": (al[-1].get("kind") if al else ""),
                # 最后一条告警的发生时间 (界面告警列要显示"什么时候")
                "last_alert_ts": ((al[-1].get("ts") or al[-1].get("seen_ts"))
                                  if al else None),
                "dead": age > DEAD_SEC,
                "snapshot": m.get("snapshot") or [],
                # 运行时长与重启记录 (排查用: 定位"到底重启过没有")
                "miner_uptime_s": m.get("miner_uptime_s"),
                "sys_uptime_s": m.get("sys_uptime_s"),
                # 驱动/显卡就绪状态 (体检用, 也方便界面显示原因)
                "driver": m.get("driver") or {},
                "miner_version": m.get("miner_version") or {},
                "restarts": len(m.get("_restarts") or []),
                "reboots": len(m.get("_reboots") or []),
                "health": self._health_of(key, m),
                "stale_alert": m.get("stale_alert") or {},
                # 矿池/本地算力对比 (老 agent 无身份行 → None, 界面显示 '-')
                "pool": build_pool_view(m),
                # 份额事件统计 (近1h/近24h accepted/stale 占比, 见 ShareTracker)
                "shares": (m.get("_shares").stats()
                           if m.get("_shares") is not None else None),
            })
        out.sort(key=lambda r: (not r["online"], r["ip"]))
        return out

    def _health_of(self, key, m):
        """带 TTL 缓存的体检结果。

        为什么需要: analyze_miner 要对日志跑 20 条正则, 单台约 33ms;
        GUI 每 0.5 秒刷新一次, 多台矿机线性叠加 —— 日志缓冲填满后
        会把 CPU 吃满, 界面发卡(用户实测"时间长了卡卡的")。
        体检结论不需要 0.5 秒级实时性, 缓存 HEALTH_TTL 秒足够;
        真正的紧急告警走代理的"即时上报"通道, 不受这里影响。
        """
        now = time.time()
        hit = self._health.get(key)
        if hit and now < hit[0]:
            return self._stamp_reasons(key, hit[1])
        res = analyze_miner(m, list(m.get("log") or []))
        self._health[key] = (now + HEALTH_TTL, res)
        return self._stamp_reasons(key, res)

    def _stamp_reasons(self, key, res):
        """给每条体检理由补上「什么时候开始 · 已经持续多久」。

        为什么不能直接打当前时间: 体检每 0.5 秒重算一次, 打"现在"永远是同一
        秒, 看了等于没看。必须记住每条理由**第一次出现**的时刻, 才分得清
        "刚冒出来的"和"已经挂了三小时的"。

        理由正文里的数字会被归一化 (85°C → #°C) 再当签名, 否则温度抖一格就
        被当成新告警, 起始时间永远从 0 开始。恢复后签名即丢弃, 下次出现重新
        计时 —— 这样"恢复过又复发"能看出来是新一轮。
        """
        now = time.time()
        seen = self._reason_seen.setdefault(key, {})
        cur, out = {}, []
        for rtext in (res.get("reasons") or []):
            sig = re.sub(r"\d+", "#", str(rtext))[:120]
            cur[sig] = True
            # 内核告警(Xid/MCE/掉卡)是**已发生的事件**, 本身不带"持续"语义
            # —— analyze_miner 已经打上发生时刻, 这里不要再加时长, 否则会
            # 显示成"已持续 3 天"(其实只是三天前掉过一次卡)。而且这类告警
            # 在 m["alerts"] 里是累积保留的, 永远不会自行消失。
            if str(rtext).startswith("内核告警:"):
                out.append(rtext)
                continue
            first = seen.get(sig)
            if first is None:
                first = seen[sig] = now
            out.append("%s  〔%s 起 · 已持续 %s〕" % (
                rtext, _hhmmss(first), _dur_cn(now - first)))
        for sig in [s for s in seen if s not in cur]:
            seen.pop(sig, None)      # 已恢复: 忘掉, 下次再出现重新从 0 计时
        res = dict(res)
        res["reasons"] = out
        res["generated_at"] = now
        return res

    def analyze_now(self, key):
        """强制重算体检 (点"日志体检"按钮时用, 保证看到的是最新结论)."""
        m = self.miners.get(key) or {}
        res = analyze_miner(m, list(m.get("log") or []))
        self._health[key] = (time.time() + HEALTH_TTL, res)
        return self._stamp_reasons(key, res)

    def gpu_rows(self, key):
        m = self.miners.get(key) or {}
        m_miner = m.get("miner") or ""
        out = []
        for g in (m.get("gpus") or []):
            if not isinstance(g, dict):
                continue
            out.append({
                "index": g.get("index"),
                "bus_id": g.get("bus_id", ""),
                "slot": g.get("slot", ""),
                "hashrate": _fmt_hs_for(g.get("hashrate"), m_miner,
                                        g.get("hashrate_str") or ""),
                "shares_ok": g.get("shares_ok"),
                "shares_bad": g.get("shares_bad"),
                "status": g.get("status", ""),
                "name": g.get("name", ""),
                "temp": g.get("temp"),
                "core_mhz": g.get("core_mhz"),
                "mem_mhz": g.get("mem_mhz"),
                "util": g.get("util"),
                "power": g.get("power"),
                "fan": g.get("fan"),
            })
        return out

    def tail(self, key, n=400):
        m = self.miners.get(key) or {}
        lines = list(m.get("log") or [])
        return "\n".join(lines[-n:])

    def log_path(self, key):
        m = self.miners.get(key) or {}
        return m.get("log_path") or ""


# ---------------------------------------------------------------- HTTP 服务


def pool_total(rows):
    """矿池侧汇总: 只统计**匹配上 worker 且在线**的矿机 (匹配不上的
    宁缺毋滥, 避免把别的机器的算力算进来)."""
    hs = {"hs_30m": 0.0, "hs_3h": 0.0, "hs_24h": 0.0}
    local = 0.0
    n = 0
    errors = []
    for r in rows:
        if not r.get("online"):
            continue
        p = r.get("pool")
        if not p or not p.get("matched"):
            continue
        n += 1
        for k in hs:
            v = p.get(k)
            if isinstance(v, (int, float)):
                hs[k] += v
        lv = r.get("hashrate_hs")
        if isinstance(lv, (int, float)):
            local += lv
        if p.get("error"):
            errors.append("%s: %s" % (r.get("name") or r["key"],
                                      p["error"]))
    return {
        "hs_30m": hs["hs_30m"], "hs_3h": hs["hs_3h"],
        "hs_24h": hs["hs_24h"],
        "local_hs": local,
        "ratio": (hs["hs_30m"] / local) if local > 0 else None,
        "ratio_24h": (hs["hs_24h"] / local) if local > 0 else None,
        "miners": n,
        "errors": errors,
    }


def make_handler(core):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):     # 静音访问日志
            pass

        def _send(self, code, obj):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            # 按路径分派: /api/pool 单独返回矿池汇总; 其余路径保留原行为
            # (一律回全量快照) 作为兜底
            if self.path.rstrip("/") == "/api/pool":
                self._send(200, {"ok": 1,
                                 "pool_total": pool_total(core.rows())})
                return
            # 带状态快照, 便于浏览器/脚本查看看板 (原来只回矿机数量)
            rows = core.rows()
            online_rows = [r for r in rows if r["online"]]
            total_hs = sum(r.get("hashrate_hs") or 0 for r in online_rows
                           if isinstance(r.get("hashrate_hs"), (int, float)))
            self._send(200, {
                "ok": 1,
                "miners": len(core.miners),
                "online": len(online_rows),
                # 总算力: 只统计在线矿机 (离线的不计入, 免得虚高)
                "total_hashrate_hs": total_hs,
                "total_hashrate": _fmt_hs(total_hs),
                "total_gpus": sum(r.get("gpus") or 0 for r in online_rows),
                # 矿池侧汇总 (rows 里每台已带 pool 字段)
                "pool_total": pool_total(rows),
                "rows": rows,
            })

        def do_POST(self):
            path = self.path.rstrip("/")
            if path == "/api/remove":
                # 删除一台矿机 (清列表)。body: {"key": "<IP 或 名字>"}
                # 用 POST 而非 GET: 这是改状态的操作, 不该被浏览器预取触发。
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    data = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
                except Exception:                  # noqa: BLE001
                    data = {}
                k = str(data.get("key") or "")
                if not k:
                    self._send(400, {"error": "缺少 key"})
                    return
                gone = core.remove(k)
                self._send(200, {"ok": 1 if gone else 0, "key": k,
                                 "found": bool(gone)})
                return
            if path in ("/api/reboot", "/api/shutdown"):
                # 脚本/命令行下发重启或关机 (GUI 按钮走的是同一套队列)
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    data = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
                except Exception:                  # noqa: BLE001
                    data = {}
                k = str(data.get("key") or "")
                if not k:
                    self._send(400, {"error": "缺少 key"})
                    return
                try:
                    if path == "/api/shutdown":
                        core.queue_shutdown(k, delay=int(data.get("delay") or 5))
                    else:
                        core.queue_reboot(k, delay=int(data.get("delay") or 3))
                except ValueError as e:
                    self._send(409, {"ok": 0, "error": str(e)})
                    return
                self._send(200, {"ok": 1, "key": k,
                                 "action": path.rsplit("/", 1)[-1]})
                return
            # 历史数据 API
            if path.startswith("/api/history"):
                from urllib.parse import urlparse, parse_qs
                u = urlparse(path)
                q = parse_qs(u.query)
                k = q.get("key", [None])[0]
                hours = float(q.get("hours", [1])[0])
                if not k or k not in core.miners:
                    self._send(404, {"error": "矿机不存在"})
                    return
                stats = core.history.get_stats(k, hours)
                series = core.history.get_series(k, hours, max_points=120)
                self._send(200, {"ok": 1, "key": k, "stats": stats, "series": series})
                return
            if path != "/report":
                self._send(404, {"error": "支持 /report, /api/remove, "
                                          "/api/reboot, /api/shutdown, "
                                          "/api/history?key=<key>&hours=<N>, "
                                          "GET /api/pool"})
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(n).decode("utf-8"))
                client = self.client_address[0]
                resp = core.handle_report(data, client)
                self._send(200, resp)
            except ValueError as e:
                self._send(400, {"error": str(e)})
            except Exception as e:             # noqa: BLE001
                self._send(500, {"error": repr(e)})

    return Handler


class PullPoller(threading.Thread):
    """收集端主动去矿机拉数据 (矿机端跑 agent 的 HTTP 接口, 默认 8790)。

    为什么: 原先是"矿机推给收集端固定 IP", 采集电脑一换 IP 全断。
    这里反过来, 由收集端主动拉, 电脑 IP 怎么变都不影响。

    设计要点:
      · 只在"推"失效时才真拉 —— 心跳超过 stale_after 秒没更新的机器才去拉,
        正常运行时零额外开销, 也不会和推送重复入库。
      · 定期扫网段找 8790 端口, DHCP 换了新 IP 的机器能按 MAC 自己认回来。
      · 下发指令也走这条路 (POST /cmd), 不再依赖推送响应捎带。
    """

    PORT = int(os.environ.get("IMGTOOL_PULL_PORT", "8790"))

    def __init__(self, core, interval=5.0, sweep_every=180.0,
                 stale_after=20.0, timeout=4.0):
        threading.Thread.__init__(self)
        self.core = core
        self.interval = interval
        self.sweep_every = sweep_every
        self.stale_after = stale_after
        self.timeout = timeout
        self._last_sweep = 0.0
        self._sweeping = False
        # 认证墙冷却: 端口开着但不是矿机(如 <AI服务器> 的 caddy-panel :8788 要
        # Basic-Auth, 返回 401 空体)——每轮扫描都白打一遍还刷爆 pull.log。
        # {ip: 冷却到期时间戳}; 只对"响应了但解析不出矿机数据"的冷却,
        # 连接拒绝/超时不冷却(矿机可能只是重启中, 下轮还要再试)。
        self._wall_cool = {}
        self.stats = {"polls": 0, "ok": 0, "sweeps": 0, "found": 0}

    # ---------- 单个机器 ----------
    def fetch(self, ip):
        """拉一台机器, 成功返回 True。"""
        if time.time() < self._wall_cool.get(ip, 0):
            return False                      # 认证墙冷却中, 不白打
        try:
            url = "http://%s:%d/api" % (ip, self.PORT)
            # 必须绕过系统代理: 本机开着 Clash, urllib 默认会走 HTTP_PROXY,
            # 局域网 IP 被代理吞掉 → 拉取永远失败 (实测卡在这里)。
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(url, timeout=self.timeout) as r:
                payload = json.loads(r.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as e:
            # 401/403 = 端口被别的服务占着(如 caddy-panel 的 Basic-Auth),
            # 不是矿机 —— 冷却 1 小时, 免得每轮扫描都白打+刷日志。
            if e.code in (401, 403):
                self._wall_cool[ip] = time.time() + 3600
                self._dbg("跳过 %s: HTTP %d (非矿机服务, 冷却1h)" % (ip, e.code))
            else:
                self._dbg("拉取失败 %s: %r" % (ip, e))
            return False
        except json.JSONDecodeError as e:
            # 有响应但根本不是 JSON(空体/网关页) —— 同样按"非矿机"冷却。
            # 实测踩过: <AI服务器> 双网卡(2.177/10.102)的 caddy-panel 每轮刷这行。
            self._wall_cool[ip] = time.time() + 3600
            self._dbg("跳过 %s: 响应非JSON (%s), 冷却1h" % (ip, e))
            return False
        except Exception as e:                 # noqa: BLE001
            self._dbg("拉取失败 %s: %r" % (ip, e))
            return False
        if not isinstance(payload, dict) or not payload.get("name"):
            # 有响应但解析不出矿机数据(空体/非JSON被上面接住, 这里是JSON但没name)
            self._wall_cool[ip] = time.time() + 3600
            self._dbg("跳过 %s: 响应无矿机身份字段, 冷却1h" % ip)
            return False
        self.stats["polls"] += 1
        try:
            self.core.handle_report(payload, ip, dispatch=False)
            self.stats["ok"] += 1
            self._dbg("拉取入库成功 %s (%s)" % (ip, payload.get("name")))
        except Exception as e:                 # noqa: BLE001
            import traceback
            self._dbg("拉取入库失败 %s: %s\n%s" % (ip, repr(e), traceback.format_exc()[:600]))
            return False
        self._deliver_cmds(ip, payload)
        return True

    def _deliver_cmds(self, ip, payload):
        """把队列里的指令通过 POST /cmd 直接发给机器。"""
        # 主键必须与 handle_report 完全同口径: 否则 pending 按 A 键入队、这里按
        # B 键查找 → 指令永远投不出去、队列也永不清理。ip 回退也要做 127.x/0.0.0.0
        # 的改写(正是 /etc/hosts 报 127.0.0.1 的事故场景)。
        _pip = str(payload.get("ip") or "").strip()
        if not _pip or _pip.startswith("127.") or _pip == "0.0.0.0":
            _pip = ip
        key = (str(payload.get("mac") or "").strip().lower()
               or str(payload.get("mid") or "").strip().lower()
               or _pip)
        pend = self.core.pending.get(key) or []
        if not pend:
            return
        cmds = [{k: v for k, v in c.items() if k != "_sent"} for c in list(pend)]
        try:
            body = json.dumps({"commands": cmds}).encode("utf-8")
            req = urllib.request.Request(
                "http://%s:%d/cmd" % (ip, self.PORT), data=body,
                headers={"Content-Type": "application/json"})
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=self.timeout + 2) as r:
                r.read()
            self.core.pending.pop(key, None)
        except Exception:                      # noqa: BLE001
            pass

    # ---------- 网段发现 ----------
    def _nets(self):
        env = os.environ.get("IMGTOOL_SCAN_NETS", "").strip()
        out = []
        if env:
            for x in env.split(","):
                x = x.strip()
                if x:
                    try:
                        out.append(ipaddress.ip_network(x, strict=False))
                    except ValueError:
                        pass
            return out
        # 默认固定扫这两个网段: 有线 192.168.2.x + Wi-Fi 192.168.10.x。
        # 不能只从"现有行"推断 —— 一台机器一旦从列表里消失(长时间离线/换网段),
        # 它的网段就不在推断结果里了, 于是永远扫不到、再也拉不回来。
        for x in ("<IP>/24", "<IP>/24"):
            try:
                out.append(ipaddress.ip_network(x, strict=False))
            except ValueError:
                pass
        seeds = set()
        try:
            for r in self.core.rows():
                ip = str(r.get("ip") or "")
                if ip.count(".") == 3:
                    seeds.add(ip.rsplit(".", 1)[0])
        except Exception:                      # noqa: BLE001
            pass
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            seeds.add(s.getsockname()[0].rsplit(".", 1)[0])
            s.close()
        except Exception:                      # noqa: BLE001
            pass
        for s0 in seeds:
            try:
                out.append(ipaddress.ip_network(s0 + ".0/24", strict=False))
            except ValueError:
                pass
        # 去重: 固定网段与按行推断的网段经常重叠(实测扫出 5 段里 2 段重复,
        # 1270 台主机白扫一遍, 同一台机器每轮被 fetch 两次、日志翻倍)。
        seen, uniq = set(), []
        for n in out:
            if n not in seen:
                seen.add(n)
                uniq.append(n)
        return uniq

    def _probe(self, ip):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.35)
        try:
            return ip, s.connect_ex((ip, self.PORT)) == 0
        except Exception:                      # noqa: BLE001
            return ip, False
        finally:
            s.close()

    def _dbg(self, msg):
        """拉取线程的诊断日志 (GUI 无控制台, 出问题只能靠文件)。

        滚动截断: 超过 4MB 只保留最后 512KB —— 无上限追加实测长到 23.5MB,
        全是每轮扫描对非矿机主机(端口开着但 /api 不返回 JSON)的重复失败行。
        """
        try:
            p = os.path.join(app_dir(), "pull.log")
            try:
                if os.path.getsize(p) > 4 * 1024 * 1024:
                    with open(p, "rb") as f:
                        f.seek(-512 * 1024, 2)
                        tail = f.read()
                    i = tail.find(b"\n")
                    with open(p, "wb") as f:
                        f.write(tail[i + 1:] if i >= 0 else b"")
            except OSError:
                pass
            with open(p, "a", encoding="utf-8") as f:
                f.write("%s  %s\n" % (time.strftime("%m-%d %H:%M:%S"), msg))
        except Exception:                      # noqa: BLE001
            pass

    def sweep(self):
        self._sweeping = True
        try:
            ips = []
            nets = self._nets()
            for n in nets:
                for h in n.hosts():
                    ips.append(str(h))
            self._dbg("扫描开始 网段=%s 主机数=%d" % ([str(n) for n in nets], len(ips)))
            if not ips:
                return
            found = []
            with ThreadPoolExecutor(max_workers=96) as ex:
                for ip, ok in ex.map(self._probe, ips):
                    if ok:
                        found.append(ip)
            self.stats["sweeps"] += 1
            self.stats["found"] = len(found)
            self._dbg("扫描完成 开放 %d 台: %s" % (len(found), found))
            for ip in found:
                self.fetch(ip)
        except Exception:                      # noqa: BLE001
            _log_crash("拉取扫描异常")
        finally:
            self._sweeping = False

    # ---------- 主循环 ----------
    def run(self):
        time.sleep(3)                          # 让主程序先起来
        while True:
            try:
                now = time.time()
                if (not self._sweeping) and (now - self._last_sweep >= self.sweep_every):
                    self._last_sweep = now
                    threading.Thread(target=self.sweep, daemon=True,
                                     name="imgtool-sweep").start()
                for r in list(self.core.rows()):
                    try:
                        age = float(r.get("age") or 0)
                    except (TypeError, ValueError):
                        age = 0.0
                    if age <= self.stale_after:
                        continue
                    ip = str(r.get("ip") or "")
                    if ip.count(".") == 3:
                        self.fetch(ip)
            except Exception:                  # noqa: BLE001
                _log_crash("拉取主循环异常")
            time.sleep(self.interval)


_POLLER = {"obj": None}


def _start_poller(core):
    """启动拉取线程 (只启一次)。"""
    if _POLLER["obj"] is not None:
        return _POLLER["obj"]
    p = PullPoller(core)
    p.daemon = True
    p.start()
    _POLLER["obj"] = p
    return p


def start_server(core, host="0.0.0.0", port=DEFAULT_PORT):
    """启动收集端 HTTP 服务.

    端口被占用时明确报错 —— 否则会"看起来在跑但收不到任何上报"
    (实测踩过: 端口被其它服务占用, 界面正常但 /report 打到别人那里)。
    """
    # 先探测端口是否已被占: 另起一个收集端实例会静默失败, 必须挡在前面。
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind((host, port))
    except OSError as e:
        raise SystemExit(
            "端口 %d 已被占用 (%s) —— 无法启动收集端。\n"
            "常见原因: 已有一个『局域网矿机监控』在运行, 或别的程序占了该端口。\n"
            "处理: 关掉占用的程序, 或换端口启动 (--port 8790), "
            "并确保矿机端上报地址用的是同一端口。" % (port, e))
    finally:
        probe.close()
    srv = ThreadingHTTPServer((host, port), make_handler(core))
    srv.allow_reuse_address = True
    # 请求处理里出的异常不能让整个 serve_forever 线程死掉 ——
    # 那会导致"界面看着在跑, 但其实一条上报都收不到"(10061 拒绝连接就是这样)。
    srv.handle_error = _safe_handle_error

    def _serve():
        while True:
            try:
                srv.serve_forever(poll_interval=0.5)
                return                      # 正常退出 (shutdown 被调用)
            except BaseException:           # noqa: BLE001
                _log_crash("HTTP 线程异常, 1 秒后重启服务循环")
                time.sleep(1)

    t = threading.Thread(target=_serve, daemon=True, name="imgtool-http")
    t.start()
    try:
        _start_poller(core)          # 主动拉取: 推送断了/IP 变了也能取到数据
    except Exception:                  # noqa: BLE001
        _log_crash("拉取线程启动失败")
    return srv


def _log_crash(msg):
    """把崩溃写进 crash.log (pythonw 无控制台, 这是唯一线索)。"""
    import traceback
    try:
        log = os.path.join(app_dir(), "crash.log")
        with open(log, "a", encoding="utf-8") as f:
            f.write("\n===== %s  %s =====\n" % (
                msg, time.strftime("%Y-%m-%d %H:%M:%S")))
            f.write(traceback.format_exc())
    except Exception:                       # noqa: BLE001
        pass


def _safe_handle_error(self, request, client_address):
    """替换 socketserver 默认的 handle_error: 记录而不是把异常往上抛。"""
    _log_crash("请求处理异常 (来自 %s)" % (client_address[0] if client_address else "?"))


# ---------------------------------------------------------------- GUI


class App(tk.Tk):
    def __init__(self, core=None, port=DEFAULT_PORT, log_dir=None):
        tk.Tk.__init__(self)
        self.title("局域网矿机监控")
        try:    # 应用图标 (深色卡+绿心电线); 找不到就静默跳过
            for _ic in (os.path.join(app_dir(), "minermon.ico"),
                        os.path.join(getattr(sys, "_MEIPASS", ""), "minermon.ico")):
                if os.path.isfile(_ic):
                    self.iconbitmap(_ic)
                    break
        except Exception:
            pass
        # 1520x1000: 15 列矿机列表(列宽合计 1472)+GPU 明细表在 1920x1080 屏上
        # 都能完整显示。旧的 1080/1400 宽放不下全部列, 右边几列被挤出可视区。
        # 900→1000: Apple 改造新增统计卡行+5 个分组标题, 900 高会把超频/改名/
        # 日志挤出可视区 (2026-12-10 截图取证), 1000 高在 1080 屏上仍放得下。
        self.geometry("1520x1000")
        if core is None:
            core = MinerCore(log_dir or os.path.join(app_dir(), "logs"))
        self.core = core
        _load_hs_units()
        self.srv = start_server(core, port=port)
        bound = self.srv.server_address[1]
        self._log_key = ""
        self._log_count = 0
        # 自动重启僵死矿工开关
        self.auto_restart_var = tk.BooleanVar(value=False)
        self._build(bound)
        self.after(800, self._tick)
        self.after(3000, self._query_range)   # 启动后自动查一次上次的区间

    def _build(self, port):
        # ==== Apple HIG 主题层 (2026-12-10 美化改造) ====
        # 设计令牌/深色模式/系统外观跟随全部收敛在 apple_theme.py;
        # 这里只管布局: 颜色一律 from at.THEME, 别写死 hex。
        at.apply(self)
        self.configure(bg=at.THEME["window"])
        self.minsize(1180, 720)
        at.watch(self)      # Windows 深浅色切换 → 界面实时跟随 (HIG: 尊重系统外观)
        self.after(250, lambda: at.dark_titlebar(self))   # Win10 深色标题栏

        T = at.THEME
        # ---- 页眉: 大标题 + 收集端地址胶囊 (原"收集端监听…"长句 → 胶囊) ----
        hdr = tk.Frame(self)
        hdr.pack(fill="x", padx=16, pady=(10, 0))
        tk.Label(hdr, text="局域网矿机监控", font=at.ui_font(15, "bold"),
                 bg=T["window"], fg=T["label"]).pack(side="left")
        tk.Label(hdr, text="收集端监听 · 矿机代理地址填这个",
                 font=at.ui_font(9), fg=T["tertiary"],
                 bg=T["window"]).pack(side="right", padx=(0, 8), pady=(2, 0))
        at.pill(hdr, "0.0.0.0:%d" % port, font=at.num_font(10),
                fg_key="secondary").pack(side="right", pady=(2, 0))
        # 状态行+自动重启开关挪到页眉右侧: 工具栏 13 键已占满整行, 原来放
        # 行尾的状态文字被右缘裁得只剩几个字 (2026-12-11 截图取证); 页眉
        # 右侧有 ~750px 空档, 最长的指令反馈也放得下。
        self.status_var = tk.StringVar(value="等待矿机上报…")
        tk.Label(hdr, textvariable=self.status_var, font=at.ui_font(9),
                 fg=T["secondary"], bg=T["window"]).pack(
            side="right", padx=(0, 10), pady=(2, 0))
        # 自动重启开关 (保留绿字语义: 这是个"兜底"开关; Apple 自绘 —
        # Tk 原生指示器未勾选也被 selectcolor 填满, 状态误导)
        at.apple_check(hdr, "自动重启僵死矿工", self.auto_restart_var,
                       fg_key="ok_text").pack(side="right", pady=(2, 0))

        # ---- 统计卡行: 台数/总算力/矿池/过时份额 ----
        # (原顶栏文字行 → Apple「小标签大数字」卡; 值=纯数字, 注脚=辅助信息)
        # 总算力: 只累加**在线**矿机, 离线的不计入 (否则数字虚高)
        cards = tk.Frame(self)
        cards.pack(fill="x", padx=16, pady=(10, 0))
        self.count_var = tk.StringVar(value="0 台")
        self.count_sub_var = tk.StringVar(value="等待上报…")
        at.stat_card(cards, "矿机", self.count_var, self.count_sub_var,
                     width=210, value_font=at.ui_font(13, "bold"))
        self.total_var = tk.StringVar(value="-")
        self.total_sub_var = tk.StringVar(value="暂无在线矿机")
        self.total_lbl = at.stat_card(cards, "总算力", self.total_var,
                                      self.total_sub_var, width=210,
                                      value_color_key="ok_text")["value"]
        # 矿池侧汇总: 不覆盖 total_var 的原文本
        self.pool_total_var = tk.StringVar(value="-")
        self.pool_total_sub_var = tk.StringVar(value="暂无矿池数据")
        self.pool_total_lbl = at.stat_card(cards, "矿池算力", self.pool_total_var,
                                           self.pool_total_sub_var, width=210,
                                           value_color_key="ok_text")["value"]
        # 份额过时汇总: 全场 stale 计数 (1h / 24h), 按矿机各自统计后合计
        self.share_total_var = tk.StringVar(value="-")
        self.share_total_sub_var = tk.StringVar(value="近 1h / 24h")
        self.share_total_lbl = at.stat_card(cards, "过时份额", self.share_total_var,
                                            self.share_total_sub_var, width=210)["value"]
        # ---- 工具栏: ttk 扁平按钮; 破坏性=中性底+红字 (HIG), 不用红色实心 ----
        top2 = tk.Frame(self)
        top2.pack(fill="x", padx=(10, 16), pady=(10, 0))  # 首键左缘=16, 与卡片/表格对齐

        def _tbtn(text, cmd, style="Tool.TButton"):
            ttk.Button(top2, text=text, command=cmd,
                       style=style).pack(side="left", padx=(5, 0))
        _tbtn("打开日志文件夹", self._open_logs)
        _tbtn("崩溃现场", self._show_crash)
        _tbtn("用电统计", self._show_energy_range)
        _tbtn("电费设置", self._show_bill_settings)
        _tbtn("功率拓扑", self._show_powermap)
        _tbtn("算力单位", self._show_unit_settings)
        _tbtn("日志体检", self._show_health)
        _tbtn("单卡超频", self._show_gpu_oc)
        _tbtn("功耗限制", self._show_power_limit)
        _tbtn("删除机器", self._remove_selected, "Danger.TButton")
        _tbtn("关机(断电前)", self._shutdown_selected, "Danger.TButton")
        _tbtn("重启矿机", self._reboot_selected)
        _tbtn("取消降频惩罚", self._clear_penalty_selected)

        # 异常横幅: 有矿机变异常/离线时醒目提示 (不用一直盯着界面)
        self.alert_var = tk.StringVar(value="")
        self.alert_lbl = tk.Label(self, textvariable=self.alert_var,
                                  bg=T["danger_bg"], fg=T["danger_on_bg"],
                                  anchor="w", padx=10, pady=4,
                                  font=at.ui_font(9, "bold"))
        at.register(lambda: self.alert_lbl.configure(
            bg=at.THEME["danger_bg"], fg=at.THEME["danger_on_bg"]))
        self._alert_shown = False

        # ---- 矿机列表 (描边卡片 + Apple 表格样式; 右键勾列不变) ----
        at.section_header(self, "矿机列表")
        f1 = tk.Frame(self)
        f1.pack(fill="x", padx=16)
        tw = at.panel(f1)
        tw.pack(fill="x")
        cols = ("name", "health", "ip", "gpus", "miner", "hashrate", "eff",
                "poolhr", "poolpct", "shares", "oc", "cpu",
                "cpupct", "mem", "alarm", "state")
        self.tree = ttk.Treeview(tw, columns=cols, show="headings",
                                 height=5, selectmode="browse")
        # 列宽合计必须 ≤ 可视宽, 否则右边几列被挤出可视区而 Tk 不报错
        # (只是"新加的列看不到")。本组合计 1472 ≤ 1520-32(页边)-2(描边)-2=1484。
        # 右键列表可勾选显示哪些列 (选择存 cols.json, 重启不丢)。
        self._col_table = (("name", "矿机名", 116), ("health", "体检", 72),
                           ("ip", "IP", 108),
                           ("gpus", "卡数", 44),
                           ("miner", "矿工软件", 110),
                           ("hashrate", "算力", 96),
                           ("eff", "效率", 64),
                           ("poolhr", "矿池算力", 96),
                           ("poolpct", "矿池/本地", 84),
                           ("shares", "份额1h/24h", 118),
                           ("oc", "当前超频", 126),
                           ("cpu", "CPU温度", 66),
                           ("cpupct", "CPU占用", 68),
                           ("mem", "内存", 74),
                           ("alarm", "告警", 216), ("state", "状态", 92))
                           # 告警列 224→216: 给新增的纵向滚动条让位, 列宽合计不超可视宽
        for c, t, w in self._col_table:
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor="center")
        self._cols_all = [c for c, _, _ in self._col_table]
        self._cols_on = set(self._load_col_prefs()) or set(self._cols_all)
        self._apply_cols()
        self.tree.bind("<Button-3>", self._col_menu)
        self.tree.pack(side="left", fill="both", expand=True,
                       padx=(1, 0), pady=1)
        # 纵向滚动条: 矿机 9+ 台时 5 行放不下, 原来没滚动条 = 后面的行根本看不见
        tree_sb = ttk.Scrollbar(tw, command=self.tree.yview)
        self.tree.configure(yscrollcommand=tree_sb.set)
        tree_sb.pack(side="right", fill="y", pady=1)
        # 电费汇总行(实时) — mint 语义色
        self.bill_var = tk.StringVar(value="")
        tk.Label(f1, textvariable=self.bill_var, anchor="w", fg=T["mint_text"],
                 font=at.ui_font(9)).pack(fill="x", padx=4, pady=(4, 0))

        # 区间统计条: 选起止日期 → 云端算这段时间用了多少电、多少钱
        import datetime as _dt0
        _y = _dt0.date.today() - _dt0.timedelta(days=1)
        bar = tk.Frame(f1)
        bar.pack(fill="x", padx=2, pady=(2, 0))
        tk.Label(bar, text="统计区间", fg=T["secondary"],
                 font=at.ui_font(9)).pack(side="left")
        self.rng_from = tk.StringVar(value=str(_y.replace(day=1)))
        self.rng_to = tk.StringVar(value=str(_y))
        def _picker(var):
            if DateEntry is None:
                return tk.Entry(bar, textvariable=var, width=11)
            for kw in ({"state": "readonly"}, {}):
                try:
                    want = var.get()
                    d = DateEntry(bar, textvariable=var, width=11,
                                  date_pattern="yyyy-mm-dd", locale="zh_CN",
                                  justify="center", **kw)
                    # DateEntry 初始化会把 textvariable 覆盖成今天, 这里按预设值设回去
                    try:
                        d.set_date(want)
                    except Exception:
                        var.set(want)
                    return d
                except Exception:
                    continue
            return tk.Entry(bar, textvariable=var, width=11)

        _picker(self.rng_from).pack(side="left", padx=(4, 2))
        tk.Label(bar, text="→", fg=T["tertiary"],
                 bg=T["window"]).pack(side="left")
        _picker(self.rng_to).pack(side="left", padx=(2, 6))
        ttk.Button(bar, text="查询", command=self._query_range,
                   style="Tool.TButton").pack(side="left")
        for txt, days in (("近7天", 7), ("本月", 0), ("上月", -1)):
            ttk.Button(bar, text=txt,
                       command=lambda d=days: self._range_preset(d),
                       style="Tool.TButton").pack(side="left", padx=(6, 0))
        self.range_var = tk.StringVar(value="（选日期后点「查询」）")
        tk.Label(bar, textvariable=self.range_var, anchor="w", fg=T["secondary"],
                 font=at.ui_font(9)).pack(side="left", padx=(10, 0))
        # CPU 高温着色 (≥75 橙 / ≥85 红 / 内存≥90% 橙) — Apple 语义色;
        # 主题热切换由 apple_theme._walk 按旧值→新值映射重设
        self.tree.tag_configure("warm", foreground=T["warn_text"])
        self.tree.tag_configure("hot", foreground=T["danger_text"])
        self.tree.tag_configure("warn", foreground=T["warn_text"])
        self.tree.tag_configure("sharewarn", foreground=T["warn_text"])
        self.tree.tag_configure("fatal", foreground=T["danger_on_bg"],
                                background=T["danger_bg"])
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        # ---- GPU 明细 (描边卡片) ----
        at.section_header(self, "GPU 明细")
        f2 = tk.Frame(self)
        f2.pack(fill="x", padx=16)
        gw = at.panel(f2)
        gw.pack(fill="x")
        gcols = ("index", "hashrate", "shares", "lat", "bus_id", "slot", "name",
                 "temp", "core_mhz", "pen", "mem_mhz", "util", "power", "fan")
        self.gtree = ttk.Treeview(gw, columns=gcols, show="headings",
                                  height=7, selectmode="browse")
        # 注意: bus_id 是 PCI **地址** (如 09:00.0), 不是槽位编号 ——
        # 用户曾把总线号 09 误当成"第 9 个卡槽"。槽位只在 ACPI 提供时才有。
        for c, t, w in (("index", "卡#", 42), ("hashrate", "单卡算力", 92),
                        ("shares", "份额 成/拒/失效", 114),
                        ("lat", "延迟ms 均/峰", 100),
                        ("bus_id", "PCI地址", 88),
                        ("slot", "ACPI槽位", 72), ("name", "型号", 240),
                        ("temp", "温度℃", 58), ("core_mhz", "核心MHz", 72),
                        ("pen", "惩罚MHz", 66),
                        ("mem_mhz", "显存MHz", 74), ("util", "占用%", 54),
                        ("power", "功耗W", 58), ("fan", "风扇%", 54)):
            self.gtree.heading(c, text=t)
            self.gtree.column(c, width=w, anchor="center")
        self.gtree.pack(side="left", fill="both", expand=True,
                        padx=(1, 0), pady=1)
        gpu_sb = ttk.Scrollbar(gw, command=self.gtree.yview)
        self.gtree.configure(yscrollcommand=gpu_sb.set)
        gpu_sb.pack(side="right", fill="y", pady=1)
        # 空状态: 未选矿机时明细区中央给提示文字 (原来是一片大黑空框, 像坏了)
        self.gempty = tk.Label(gw, text="选择上方矿机 → 查看逐卡明细",
                               font=at.ui_font(10),
                               fg=at.THEME["tertiary"], bg=at.THEME["card"])
        at.register(lambda: self.gempty.configure(
            fg=at.THEME["tertiary"], bg=at.THEME["card"]))
        self.gpu_hint = tk.StringVar(value="")
        self.hist_hint = tk.StringVar(value="")
        self.lat_hint = tk.StringVar(value="")
        # 提示行用 tk.Label (ttk 逐件前景色在主题热切换时不被 _walk 覆盖)
        tk.Label(f2, textvariable=self.hist_hint, foreground=T["ok_text"],
                 font=at.ui_font(9), bg=T["window"]).pack(
            side="top", anchor="w", padx=4, pady=(3, 0))
        tk.Label(f2, textvariable=self.lat_hint, foreground=T["info_text"],
                 font=at.ui_font(9), bg=T["window"]).pack(
            side="top", anchor="w", padx=4)
        tk.Label(f2, textvariable=self.gpu_hint, foreground=T["tertiary"],
                 font=at.ui_font(9), bg=T["window"]).pack(
            anchor="w", padx=4, pady=(2, 0))

        # ---- 远程超频 (全界面唯一 prominent 按钮=「应用到所选矿机」,
        #      HIG: 每屏只留一个主操作) ----
        at.section_header(self, "远程超频")
        f3 = tk.Frame(self)
        f3.pack(fill="x", padx=16)
        ow = at.panel(f3)
        ow.pack(fill="x")
        tk.Label(ow, text="调算力/超频 (对所选矿机全部 GPU 生效; 留空=不改):",
                 font=at.ui_font(9), fg=T["secondary"], bg=T["card"]).pack(
            side="left", padx=(10, 0), pady=8)
        # 核心: 偏移 和 频率上限 是两个独立参数，可以同时用。
        #   偏移  → 改 V/F 曲线（同频率落在更低电压点 = 省电）
        #   上限  → 压频率天花板（可空 = 不限制，让卡自己 boost）
        # 实测 +400 偏移 + 锁 2700：频率 2692、功耗从 250W 降到 185W，偏移仍生效。
        fcore = tk.Frame(ow, bg=T["card"])
        fcore.pack(side="left", padx=6, pady=4)
        tk.Label(fcore, text="核心偏移 MHz(+超/-降)", font=at.ui_font(9),
                 fg=T["secondary"], bg=T["card"]).pack(anchor="w")
        self.e_core = tk.Entry(fcore, width=9)
        self.e_core.pack()
        fcap = tk.Frame(ow, bg=T["card"])
        fcap.pack(side="left", padx=6, pady=4)
        tk.Label(fcap, text="核心上限 MHz(可空)", font=at.ui_font(9),
                 fg=T["secondary"], bg=T["card"]).pack(anchor="w")
        self.e_cap = tk.Entry(fcap, width=9)
        self.e_cap.pack()
        self.e_mem = self._entry(ow, "显存锁频 MHz(固定值)")
        self.e_power = self._entry(ow, "功耗上限 W")
        ttk.Button(ow, text="应用到所选矿机", command=self._apply_oc,
                   style="Primary.TButton").pack(side="left", padx=10, pady=6)

        # ---- 底部区: 改名(左列) + 日志(右列) 并排 ----
        # 上下叠放会把日志挤出 1000 高的窗口 (2026-12-11 截图取证); 并排
        # 省出 ~70px 纵向空间, 日志区反而更宽。
        bot = tk.Frame(self)
        bot.pack(fill="both", expand=True, padx=16, pady=(0, 10))
        colL = tk.Frame(bot)
        colL.pack(side="left", fill="y")
        # 远程改名 (A 显示名 / B 主机名 / C 矿池 worker 名)
        at.section_header(colL, "远程改名", padx=1)
        f3b = tk.Frame(colL)
        f3b.pack(fill="x")
        rw = at.panel(f3b)
        rw.pack(fill="x")
        tk.Label(rw, text="新名字", font=at.ui_font(9), fg=T["secondary"],
                 bg=T["card"]).pack(side="left", padx=(10, 2), pady=6)
        self.e_name = tk.Entry(rw, width=16)
        self.e_name.pack(side="left", pady=6)
        self.rn_host = tk.BooleanVar(value=True)     # B 主机名
        self.rn_worker = tk.BooleanVar(value=True)   # C 矿池 worker 名
        at.apple_check(rw, "B 主机名", self.rn_host, bg_key="card"
                       ).pack(side="left", padx=(8, 0))
        at.apple_check(rw, "C 矿池worker", self.rn_worker, bg_key="card"
                       ).pack(side="left", padx=(6, 0))
        ttk.Button(rw, text="应用改名", command=self._apply_rename,
                   style="Tool.TButton").pack(side="left", padx=8)
        tk.Label(rw, text="(A 显示名始终生效)", font=at.ui_font(9),
                 fg=T["tertiary"], bg=T["card"]).pack(side="left")
        # 矿工日志 (右列, 下沉暗区, 等宽字体)
        colR = tk.Frame(bot)
        colR.pack(side="left", fill="both", expand=True, padx=(12, 0))
        at.section_header(colR, "矿工日志 (自动存到本机 logs\\ 目录)", padx=1)
        f4 = tk.Frame(colR)
        f4.pack(fill="both", expand=True)
        self.log_text = tk.Text(f4, height=5, state="disabled",
                                font=at.mono_font(9),
                                bg=T["text_area"], fg=T["text_fg"],
                                insertbackground=T["label"],
                                highlightthickness=1,
                                highlightbackground=T["border"],
                                highlightcolor=T["border"],
                                padx=8, pady=6)
        sb = ttk.Scrollbar(f4, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True)

        # 初始空状态: 启动时未选矿机 → GPU 明细区显示提示 (而非黑空框)
        self._on_select()

    def _entry(self, parent, tip):
        """超频面板里的小输入组 (标签在上/输入框在下), 父容器=卡片。"""
        f = tk.Frame(parent, bg=at.THEME["card"])
        f.pack(side="left", padx=6, pady=4)
        tk.Label(f, text=tip, font=at.ui_font(9), fg=at.THEME["secondary"],
                 bg=at.THEME["card"]).pack(anchor="w")
        e = tk.Entry(f, width=10)
        e.pack()
        return e

    def _selected(self):
        sel = self.tree.selection()
        if not sel:
            return None
        for r in self.core.rows():
            if r["key"] == sel[0]:
                return r
        return None

    def _on_select(self, _evt=None):
        r = self._selected()
        self.gtree.delete(*self.gtree.get_children())
        if not r:
            self.gempty.place(relx=0.5, rely=0.5, anchor="center")
            return
        self.gempty.place_forget()
        # 全局超频输入框回填该机的上报值 (2026-12-27): 之前这四个框只有用户
        # 手输才有值、从不与矿机实际配置同步 —— 「设置完的/重开显示的/实际
        # 生效的」三份数据各说各话的根源之一。回填后框里=该机当前配置,
        # 清掉哪个哪个才真的没了。列表值 (如 <矿机5> 的 "400,400") 不是单整数,
        # 不回填 (那是单卡对话框的领域), 免得应用时被整数校验拒掉。
        oc = r.get("oc") or {}
        for e_, k_ in ((self.e_core, "core"), (self.e_mem, "mem"),
                       (self.e_power, "power"), (self.e_cap, "cap")):
            e_.delete(0, "end")
            v_ = str(oc.get(k_) or "").strip()
            if v_ and v_.lstrip("-").isdigit():
                e_.insert(0, v_)
        rows_g = self.core.gpu_rows(r["key"])
        self.gpu_hint.set(
            "共 %d 张卡 (这是实际卡数)。『份额 成/拒/失效』: 成=矿池已接受, "
            "拒=被矿池拒绝, 失效=提交太慢被判过期 stale(24h 窗口)。"
            "『PCI地址』是总线位置 (如 09:00.0), 不是卡槽编号 —— 总线号跳号是正常的。"
            "『惩罚MHz』= 掉卡自动降频惩罚 (看门狗在无故掉卡时累加写入; "
            "每卡生效值 = 全局+本卡; 用工具栏『取消降频惩罚』撤销)。"
            % len(rows_g))
        # 延迟统计来自 ShareTracker (从矿工日志 accepted/stale 行解析出的 lat)
        sh = r.get("shares") or {}
        gpu_lat = sh.get("gpu_lat") or {}
        gpu_stale = sh.get("gpu_stale") or {}
        for g in rows_g:
            bus = (g["bus_id"] or "").replace("00000000:", "") or "-"
            try:
                gi = int(g["index"])
            except (TypeError, ValueError):
                gi = g["index"]
            so, sb = g.get("shares_ok"), g.get("shares_bad")
            # 第三段 = 该卡近24h 因延迟过高被矿池判失效的份额 (stale)
            gs = gpu_stale.get(gi)
            if gs is None and isinstance(gi, int):
                gs = gpu_stale.get(str(gi))
            if so is not None:
                shares = "%s / %s / %s" % (so, sb, gs if gs is not None else 0)
            else:
                shares = "-"
            # 该卡 24h 延迟: 均值/峰值 (无样本显示 "-")
            ld = gpu_lat.get(gi)
            if not ld and isinstance(gi, int):
                ld = gpu_lat.get(str(gi))
            lat_s = ("%.0f / %d" % (ld["avg"], ld["max"])) if ld else "-"
            # 有些字段可能读不到 (笔记本 GPU 的风扇常为 None) → 显示 "-"
            def _v(x):
                return "-" if x is None or x == "" else x
            # 该卡实际生效的降频惩罚 = 全局惩罚 + 本槽位惩罚 (看门狗文件, agent 上报;
            # 槽位 N = 第 N 张卡, 列表缺位按 0 —— 与 start.sh 口径一致)
            _ogc = r.get("oc") or {}
            _pgv = _ogc.get("penalty_global") or 0
            _pgl = [x.strip() for x in (_ogc.get("penalty_gpu") or "").split(",")]
            _slot_pen = 0
            if isinstance(gi, int) and 0 <= gi < len(_pgl) \
                    and _pgl[gi].lstrip("-").isdigit():
                _slot_pen = int(_pgl[gi])
            _eff_pen = _pgv + _slot_pen
            pen_s = ("-%d" % _eff_pen) if _eff_pen else "-"
            self.gtree.insert("", "end", values=(
                g["index"], g.get("hashrate") or "-", shares, lat_s, bus,
                g["slot"] or "-", g["name"],
                _v(g.get("temp")), _v(g.get("core_mhz")), pen_s,
                _v(g.get("mem_mhz")),
                _v(g.get("util")), _v(g.get("power")), _v(g.get("fan"))))

        # 延迟份额分档 (这台机器近24h所有带 lat 的份额)
        try:
            b = sh.get("lat_buckets") or {}
            n = sh.get("lat_n") or 0
            if n:
                self.lat_hint.set(
                    "延迟份额 (24h, 共 %d 条): 快<500ms %d | 中 500-1500ms %d | "
                    "慢≥1500ms %d    均值 %.0fms · 峰值 %sms"
                    % (n, b.get("fast", 0), b.get("mid", 0), b.get("slow", 0),
                       sh.get("lat_avg") or 0,
                       ("%d" % sh["lat_max"]) if sh.get("lat_max") is not None else "-"))
            else:
                self.lat_hint.set(
                    "延迟份额 (24h): 暂无样本 (需等矿工出份额后累积; "
                    "老版本矿工不报 lat 则会一直为空)")
        except Exception:
            self.lat_hint.set("延迟份额: 统计失败")

        
        # 显示历史数据统计
        try:
            stats = self.core.history.get_stats(r["key"], hours=1)
            if stats:
                hr_avg = stats.get("hashrate_avg", 0)
                hr_fmt = _fmt_hs(hr_avg) if hr_avg else "-"  # 使用模块级函数
                gpu_t = stats.get("gpu_temp_max")
                gpu_t_s = "%.0f°C" % gpu_t if gpu_t else "-"
                self.hist_hint.set(
                    "1小时统计: 平均算力 %s | GPU最高温 %s | 采样 %d 次" % (
                        hr_fmt, gpu_t_s, stats.get("samples", 0)))
            else:
                self.hist_hint.set("1小时统计: 无数据 (需运行 30 秒后开始采样)")
        except Exception as e:
            self.hist_hint.set("历史数据读取失败: %s" % e)

    def _apply_oc(self):
        r = self._selected()
        if not r:
            messagebox.showwarning("提示", "请先在矿机列表中选择一台")
            return
        mode = "offset"
        # 回传该机当前的单卡覆盖 (gpu_*) 再改全局: queue_oc -> apply_oc 是
        # 整份覆盖写 conf, 不回传就把单卡槽位冲掉 (skill 里「面板操作后要补」
        # 的老坑)。2026-12-27: 用户清全局上限时差点连单卡 400/810 一起冲掉。
        _oc = r.get("oc") or {}
        try:
            self.core.queue_oc(r["key"], self.e_core.get(),
                               self.e_mem.get(), self.e_power.get(),
                               gpu_core=_oc.get("gpu_core", ""),
                               gpu_mem=_oc.get("gpu_mem", ""),
                               gpu_power=_oc.get("gpu_power", ""),
                               gpu_cap=_oc.get("gpu_cap", ""),
                               core_mode=mode, cap=self.e_cap.get())
        except ValueError as e:
            messagebox.showerror("参数错误", str(e))
            return
        self.status_var.set("已下发超频指令 → %s (约 5s 内生效%s)" % (
            r["name"],
            "；SRB 矿工偏移需等约 25s 才落到频率上" if mode != "fixed" else ""))

    def _apply_rename(self):
        r = self._selected()
        if not r:
            messagebox.showwarning("提示", "请先在矿机列表中选择一台")
            return
        name = self.e_name.get().strip()
        try:
            self.core.queue_rename(r["key"], name,
                                   do_host=self.rn_host.get(),
                                   do_worker=self.rn_worker.get())
        except ValueError as e:
            messagebox.showerror("参数错误", str(e))
            return
        what = ["A 显示名"]
        if self.rn_host.get():
            what.append("B 主机名")
        if self.rn_worker.get():
            what.append("C 矿池worker名")
        tgt = " + ".join(what)
        self.status_var.set("已下发改名 → %s (改: %s; 约 5s 内生效)"
                            % (name, tgt))
        self.e_name.delete(0, "end")

    def _remove_selected(self):
        """把所选矿机从列表里删掉 (清列表用, 不动矿机本身)。

        连带删掉它的日志文件。注意: **在线**的机器删了会立刻又出现 ——
        它每 0.2s 还在上报, 服务端会按上报重建条目。所以要先说清楚。
        """
        r = self._selected()
        if not r:
            messagebox.showwarning("删除机器", "请先在列表里选中一台矿机")
            return
        key, name = r["key"], r.get("name") or r["key"]
        ip = r.get("ip") or "-"
        online = bool(r.get("online"))
        extra = ("\n\n⚠ 这台当前【在线】—— 删掉后它会**马上重新出现**。\n"
                 "   要真正清掉: 先把机器关机/断电, 等状态变『离线』再删。"
                 if online else "")
        if not messagebox.askyesno(
                "删除机器",
                "确定从列表里删除 %s (%s) 吗？\n\n"
                "· 只清列表, **不会**影响矿机本身 (不关机、不停挖矿)\n"
                "· 会一并删掉它在 logs\\ 目录下的日志文件"
                % (name, ip) + extra,
                default="no"):
            self.status_var.set("已取消删除")
            return
        gone = self.core.remove(key)
        if gone is None:
            self.status_var.set("没找到 %s (可能已被删除)" % name)
        else:
            self.status_var.set("已删除 %s (%s)" % (name, ip))
        self._tick()

    def _open_logs(self):
        try:
            os.startfile(self.core.log_dir)      # noqa: S606
        except OSError:
            messagebox.showinfo("日志目录", self.core.log_dir)

    # ---------- 列显示选择 (右键勾选) ----------
    def _col_prefs_path(self):
        return os.path.join(app_dir(), "cols.json")

    def _load_col_prefs(self):
        try:
            with open(self._col_prefs_path(), encoding="utf-8") as f:
                v = json.load(f)
            return [c for c in v if c in self._cols_all]
        except Exception:                       # noqa: BLE001
            return list(self._cols_all)

    def _save_col_prefs(self):
        try:
            with open(self._col_prefs_path(), "w", encoding="utf-8") as f:
                json.dump(sorted(self._cols_on), f, ensure_ascii=False)
        except Exception:                       # noqa: BLE001
            pass

    def _apply_cols(self):
        self.tree["displaycolumns"] = [c for c in self._cols_all
                                       if c in self._cols_on]

    def _toggle_col(self, c, var):
        if var.get():
            self._cols_on.add(c)
        else:
            self._cols_on.discard(c)
        self._apply_cols()
        self._save_col_prefs()

    def _show_all_cols(self):
        self._cols_on = set(self._cols_all)
        self._apply_cols()
        self._save_col_prefs()

    def _col_menu(self, ev):
        m = tk.Menu(self, tearoff=0)
        for c, label, _w in self._col_table:
            var = tk.BooleanVar(master=self, value=(c in self._cols_on))
            m.add_checkbutton(label=label, variable=var,
                              command=lambda c=c, v=var: self._toggle_col(c, v))
        m.add_separator()
        m.add_command(label="全部显示", command=self._show_all_cols)
        m.tk_popup(ev.x_root, ev.y_root)

    def _reboot_selected(self):
        """重启所选矿机 —— 必须二次确认.

        重启会中断挖矿 1-2 分钟, 且误点代价高, 所以:
          · 明确写出矿机名和影响
          · 默认按钮是"否" (回车/误触不会重启)
        """
        r = self._selected()
        if not r:
            messagebox.showwarning("重启矿机", "请先在列表里选中一台矿机")
            return
        if not r.get("online"):
            messagebox.showwarning(
                "重启矿机",
                "%s 当前离线, 重启指令发不出去。\n"
                "（离线说明它已经不在上报, 需要现场处理）"
                % (r.get("name") or r["key"]))
            return
        name = r.get("name") or r["key"]
        ok = messagebox.askyesno(
            "确认重启矿机",
            "确定要重启 %s 吗？\n\n"
            "· 矿机会立即重启, 挖矿中断约 1–2 分钟\n"
            "· 重启后自动恢复挖矿, 不用手动操作\n"
            "· 指令下发后无法撤销\n\n"
            "（刷完机重启一次, 可让 grub 里的 8 卡内核参数生效）" % name,
            icon="warning", default=messagebox.NO)
        if not ok:
            self.log("已取消重启: %s" % name)
            return
        try:
            self.core.queue_reboot(r["key"])
        except ValueError as e:
            messagebox.showerror("重启矿机", str(e))
            return
        self.log("已下发重启指令 → %s (矿机将在几秒内重启)" % name)

    def _shutdown_selected(self):
        """关机 —— 给"要拔 AC 断电"准备的。

        为什么单独做一个: 矿机电源(服务器电源/转接板)没有 ATX 的 PS_ON 控制,
        `poweroff` 之后 **12V 仍然带电**, 风扇还会转。所以必须:
          ① 让矿机先 sync + 停矿工, 把数据写完
          ② 等它真正停下来 (硬盘灯不闪)
          ③ 用户再去拔 AC
        直接拔电 = 硬掉电 → ext4 可能损坏、日志丢、反复几次文件系统会坏。
        """
        r = self._selected()
        if not r:
            messagebox.showwarning("关机", "请先在列表里选中一台矿机")
            return
        name = r.get("name") or r["key"]
        if not r.get("online"):
            # 驱动卡死的机器会掉成"离线", 但人还在跑 —— 允许排队, 回网即执行。
            if not messagebox.askyesno(
                    "关机 (目标当前离线)",
                    "%s 当前显示离线。\n\n"
                    "离线可能是它已经关机, 也可能是驱动卡死后停止上报。\n"
                    "继续会把关机指令排队, 它一恢复上报就执行。\n\n"
                    "确定继续吗？" % name):
                return
        ok = messagebox.askyesno(
            "确认关机 (准备断电)",
            "确定要让 %s 关机吗？\n\n"
            "· 会先 sync + 停止矿工, 再 poweroff —— 数据会安全落盘\n"
            "· 关机后它**不会自动开机**, 需要你手动上电\n"
            "· 挖矿会停止, 直到你下次开机\n"
            "· 指令下发后无法撤销\n\n"
            "⚠ 重点: 矿机电源没有 PS_ON, poweroff 之后 12V 仍然带电,\n"
            "    风扇还会转 —— 这是正常的。请等硬盘灯不再闪(约 20 秒)\n"
            "    再去拔 AC, 不要一按就拔。" % name,
            icon="warning", default=messagebox.NO)
        if not ok:
            self.log("已取消关机: %s" % name)
            return
        try:
            self.core.queue_shutdown(r["key"])
        except ValueError as e:
            messagebox.showerror("关机", str(e))
            return
        self.log("已下发关机指令 → %s (约 5 秒后 sync + 停矿工 + poweroff)" % name)
        self.log("  → 看到状态变『离线』后, 再等约 20 秒(硬盘灯不闪), 才能拔 AC")

    def _show_power_limit(self):
        """功耗限制: 逐卡设置功耗上限（W）。

        和「锁频」的区别: 这里给的是**功率预算**，卡自己在预算内决定频率，
        体质好的卡自然跑得更高，不会像锁频那样把好卡一起压平。

        安全: agent 侧在应用后 60 秒内会检查 Xid，有新增就自动回滚到上一份配置。
        """
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("功耗限制", "请先在列表里选中一台矿机")
            return
        key = sel[0]
        m = self.core.miners.get(key) or {}
        name = m.get("display") or m.get("name") or key
        pl = m.get("power_limits") or []
        gpus = m.get("gpus") or []
        oc = m.get("oc") or {}

        if not pl:
            messagebox.showwarning(
                "功耗限制",
                "%s 的代理还没有上报功耗范围（可能是旧版 agent）。\n"
                "请先升级矿机上的 imgtool-agent。" % name)
            return

        w = tk.Toplevel(self)
        w.title("功耗限制 — %s" % name)
        w.geometry("640x420")
        ttk.Label(w, padding=8, foreground=at.THEME["secondary"], wraplength=600, text=(
            "给每张卡设一个功耗预算，卡会自己在预算内挑频率（不是锁频）。\n"
            "应用后 60 秒内若出现新 Xid，矿机会自动回滚到上一份配置。")).pack(anchor="w")

        body = ttk.Frame(w, padding=(8, 0))
        body.pack(fill="both", expand=True)
        heads = ("GPU", "型号", "当前", "允许范围", "设为(W)")
        widths = (5, 26, 9, 12, 11)
        for c, (t, wd) in enumerate(zip(heads, widths)):
            ttk.Label(body, text=t, width=wd, anchor="center").grid(
                row=0, column=c, pady=4)

        ents = []
        for i, info in enumerate(pl):
            idx = int(info.get("i") or 0)
            nm = ""
            for g in gpus:
                try:
                    if int(g.get("index")) == idx:
                        nm = str(g.get("name") or "")
                        break
                except (TypeError, ValueError):
                    continue
            ttk.Label(body, text="#%d" % idx, width=widths[0],
                      anchor="center").grid(row=i + 1, column=0, pady=2)
            # 去掉 "NVIDIA GeForce " 前缀，否则列宽不够被截断
            short = nm.replace("NVIDIA GeForce ", "").strip() or nm
            ttk.Label(body, text=short[:26], width=widths[1], anchor="w").grid(
                row=i + 1, column=1, pady=2)
            cur = info.get("cur")
            ttk.Label(body, text=("%.0f W" % cur) if cur else "-",
                      width=widths[2], anchor="center").grid(row=i + 1, column=2)
            lo, hi = info.get("min"), info.get("max")
            # 有些卡（如 3070 Laptop）只报上限，下限是占位值 → 显示 "≤115"
            if lo is not None and hi is not None:
                rng = "%.0f-%.0f" % (lo, hi)
            elif hi is not None:
                rng = "≤%.0f" % hi
            else:
                rng = "-"
            ttk.Label(body, text=rng, width=widths[3], anchor="center").grid(
                row=i + 1, column=3)
            e = ttk.Entry(body, width=widths[4], justify="center")
            e.grid(row=i + 1, column=4, padx=4)
            e.insert(0, ("%.0f" % cur) if cur else "")
            ents.append((idx, e, lo, hi))

        ttk.Label(w, padding=8, foreground=at.THEME["tertiary"],
                  text="提示：填的数字会被校验在「允许范围」内，超范围会拒绝并提示。").pack(anchor="w")

        btns = ttk.Frame(w, padding=8)
        btns.pack(fill="x")

        def _apply():
            new_vals = {}
            for idx, e, lo, hi in ents:
                raw = (e.get() or "").strip()
                if not raw:
                    continue
                try:
                    v = float(raw)
                except ValueError:
                    messagebox.showwarning("功耗限制", "GPU#%d 的值不是数字: %r" % (idx, raw))
                    return
                if lo is not None and v < lo:
                    messagebox.showwarning(
                        "功耗限制",
                        "GPU#%d 的 %.0fW 低于驱动下限 %.0fW。\n\n"
                        "这是驱动限制，改不了——设更低会被拒绝。" % (idx, v, lo))
                    return
                if hi is not None and v > hi:
                    messagebox.showwarning(
                        "功耗限制",
                        "GPU#%d 的 %.0fW 超过驱动上限 %.0fW。" % (idx, v, hi))
                    return
                new_vals[idx] = int(v)
            if not new_vals:
                messagebox.showinfo("功耗限制", "没有填任何值")
                return

            # 保留现有的核心/显存配置，只改功耗
            lst = []
            max_idx = max(new_vals) if new_vals else 0
            cur_gp = [x.strip() for x in str(oc.get("gpu_power") or "").split(",")]
            for i in range(max_idx + 1):
                if i in new_vals:
                    lst.append(str(new_vals[i]))
                elif i < len(cur_gp) and cur_gp[i]:
                    lst.append(cur_gp[i])
                else:
                    lst.append("")
            gp_str = ",".join(lst).rstrip(",")

            desc = "、".join("GPU#%d→%dW" % (k, v) for k, v in sorted(new_vals.items()))
            if not messagebox.askyesno(
                    "功耗限制",
                    "对 %s 应用：%s\n\n"
                    "矿工将重启使配置生效（算力中断约 30 秒）。\n"
                    "60 秒内若出现新 Xid 会自动回滚。" % (name, desc)):
                return
            try:
                self.core.queue_oc(
                    key,
                    oc.get("core", ""), oc.get("mem", ""), oc.get("power", ""),
                    oc.get("gpu_core", ""), oc.get("gpu_mem", ""), gp_str,
                    oc.get("core_mode", ""), oc.get("mem_mode", ""),
                    oc.get("power_mode", "") or "limit")
            except ValueError as e:
                messagebox.showwarning("功耗限制", str(e))
                return
            w.destroy()
            messagebox.showinfo(
                "功耗限制",
                "指令已排队，矿机下次上报时执行（约 5 秒内）。\n"
                "执行后会自动观察 60 秒，异常则回滚。")

        def _fill_all():
            v = simpledialog.askinteger("全部设为", "所有卡统一设为多少 W？",
                                        parent=w)
            if not v:
                return
            for idx, e, lo, hi in ents:
                e.delete(0, "end")
                e.insert(0, str(v))

        ttk.Button(btns, text="全部设为…", command=_fill_all).pack(side="left")
        ttk.Button(btns, text="应用", command=_apply).pack(side="right")
        ttk.Button(btns, text="取消", command=w.destroy).pack(side="right", padx=6)

    def _show_gpu_oc(self):
        """单卡超频: 逐卡设置 (留空=用全局值). 也可一键清除全部单卡覆盖."""
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("单卡超频", "请先在列表里选中一台矿机")
            return
        key = sel[0]
        m = self.core.miners.get(key) or {}
        name = m.get("display") or m.get("name") or key
        oc = m.get("oc") or {}
        n = len(m.get("gpus") or []) or 8

        def _split(s):
            return [x.strip() for x in (s or "").split(",")]

        gc, gm, gp = _split(oc.get("gpu_core")), _split(oc.get("gpu_mem")), \
            _split(oc.get("gpu_power"))
        gcap = _split(oc.get("gpu_cap"))

        def _cur(lst, i, glob):
            return lst[i] if i < len(lst) and lst[i] else glob

        w = tk.Toplevel(self)
        w.title("单卡超频 — %s" % name)
        w.geometry("620x480")
        ttk.Label(w, padding=8, foreground=at.THEME["secondary"], wraplength=580, text=(
            "留空 = 该卡用上面的全局值; 填了 = 只对这一张卡生效。\n"
            "偏移 和 上限 可以同时填：先按偏移降电压，再按上限压频率，同频更省电。\n"
            "当前全局: 偏移%s 上限%s 显%s 功%s"
            % (oc.get("core") or "-", oc.get("cap") or "不限",
               oc.get("mem") or "-", oc.get("power") or "-"))).pack(anchor="w")

        body = ttk.Frame(w, padding=(8, 0))
        body.pack(fill="both", expand=True)
        heads = ((0, "GPU"), (1, "偏移"), (2, "上限"), (3, "显存"), (4, "功耗"))
        for c, t in heads:
            ttk.Label(body, text=t, width=8, anchor="center").grid(
                row=0, column=c, pady=4)
        ents = []
        for i in range(n):
            ttk.Label(body, text="#%d" % i, width=8, anchor="center").grid(
                row=i + 1, column=0)
            row_e = []
            for col, lst in ((1, gc), (2, gcap), (3, gm), (4, gp)):
                var = tk.StringVar(value=_cur(lst, i, ""))
                ttk.Entry(body, textvariable=var, width=8).grid(
                    row=i + 1, column=col, padx=3)
                row_e.append(var)
            ents.append(row_e)

        bar = ttk.Frame(w, padding=8)
        bar.pack(fill="x")

        def _apply(clear=False):
            gc2, gcap2, gm2, gp2 = [], [], [], []
            for row_e in ents:
                for lst, var in zip((gc2, gcap2, gm2, gp2), row_e):
                    lst.append("" if clear else var.get().strip())
            # 去掉尾部空槽 (让列表尽量短)
            def _trim(lst):
                while lst and not lst[-1]:
                    lst.pop()
                return ",".join(lst)
            try:
                self.core.queue_oc(
                    key, self.e_core.get(), self.e_mem.get(),
                    self.e_power.get(),
                    gpu_core=_trim(gc2), gpu_mem=_trim(gm2),
                    gpu_power=_trim(gp2), gpu_cap=_trim(gcap2),
                    cap=self.e_cap.get())
            except ValueError as e:
                messagebox.showerror("单卡超频", str(e))
                return
            self.log("已下发单卡超频 → %s" % name)
            w.destroy()

        def _apply_live():
            """只把改动过的卡热改下发，不重启矿工。"""
            items = []
            for i, row_e in enumerate(ents):
                cur = {
                    "core": _cur(gc, i, ""),
                    "cap": _cur(gcap, i, ""),
                    "mem": _cur(gm, i, ""),
                    "power": _cur(gp, i, ""),
                }
                item = {"i": i}
                for f, var in zip(("core", "cap", "mem", "power"), row_e):
                    new = var.get().strip()
                    if new != (cur[f] or "").strip():
                        item[f] = new
                if len(item) > 1:
                    items.append(item)
            if not items:
                messagebox.showinfo("单卡超频", "没有检测到修改")
                return
            try:
                self.core.queue_oc_live(key, items)
            except ValueError as e:
                messagebox.showerror("单卡超频", str(e))
                return
            names = ", ".join("#%d" % it["i"] for it in items)
            self.log("已热改 %s → %s (未重启矿工)" % (names, name))
            w.destroy()

        ttk.Button(bar, text="应用 (只改这张卡·不重启)",
                   command=_apply_live).pack(side="left")
        ttk.Button(bar, text="应用 (含全局·重启矿工)",
                   command=_apply).pack(side="left")
        ttk.Button(bar, text="清除全部单卡覆盖",
                   command=lambda: _apply(clear=True)).pack(side="left",
                                                            padx=(8, 0))
        ttk.Button(bar, text="取消", command=w.destroy).pack(side="right")

    def _show_health(self):
        """日志体检: 逐条列出判断依据 (良好 / 存疑 / 异常)."""
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("日志体检", "请先在列表里选中一台矿机")
            return
        key = sel[0]
        m = self.core.miners.get(key) or {}
        name = m.get("display") or m.get("name") or key
        hp = self.core.analyze_now(key)      # 按钮要最新结论, 跳过缓存
        lv = hp.get("level", "good")
        icon = {"good": "✅", "warn": "⚠", "bad": "⛔"}.get(lv, "—")
        w = tk.Toplevel(self)
        w.title("日志体检 — %s" % name)
        w.geometry("760x460")
        txt = tk.Text(w, wrap="word", font=("Consolas", 10))
        sb = ttk.Scrollbar(w, command=txt.yview)
        txt.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        txt.pack(fill="both", expand=True)

        def put(s=""):
            txt.insert("end", s + "\n")

        put("矿机: %s   (%s)" % (name, m.get("ip") or key))
        put("体检时间: %s" % _full_ts(hp.get("generated_at")))
        put("结论: %s %s" % (icon, hp.get("title", "?")))
        put("=" * 60)
        # 算力类问题独立一栏: 它不影响上面的结论 (机器本身没毛病)
        _pool_notes = hp.get("pool") or []
        if _pool_notes:
            put()
            put("  ⚠ 算力对不上 (仅提示, 不计入体检结论):")
            for x in _pool_notes:
                put("     · %s" % x)
        reasons = hp.get("reasons") or []
        if not reasons:
            put()
            put("  ✅ 未发现任何异常征兆:")
            put("     · 内核日志无 Xid / 掉卡 / MCE / 过热")
            put("     · 算力正常, 温度在安全范围")
            put("     · 驱动与矿工运行正常")
        else:
            put()
            put("  发现 %d 条值得注意的情况:" % len(reasons))
            for x in reasons:
                put("     · %s" % x)
        put()
        put("-" * 60)
        # PCIe 链路明细: 这是"掉卡"的最早征兆 (降速/降宽/AER), 单独一块列出来
        _links = m.get("links") or []
        if _links:
            put()
            put("PCIe 链路明细 (掉卡前通常先在这里出问题):")
            put("   BDF            速率              宽度   AER 可纠错")
            for x in sorted(_links, key=lambda r: str(r.get("bdf"))):
                _aer = x.get("aer") or {}
                _atxt = ", ".join("%s=%d" % kv for kv in sorted(_aer.items())) or "—"
                put("   %-14s %-17s x%-4s %s" % (
                    x.get("bdf", ""), x.get("speed", "?"),
                    x.get("width", "?"), _atxt))
        else:
            put()
            put("PCIe 链路明细: 该矿机的代理还是旧版 (未上报链路数据)")
        put("当前遥测:")
        put("   算力    : %s" % (_fmt_hs_for(m.get("hashrate_hs"),
                                             m.get("miner") or "",
                                             m.get("hashrate_str") or "") or "-"))
        put("   卡数    : %d" % len(m.get("gpus") or []))
        put("   CPU温度 : %s" % (m.get("cpu_temp") if m.get("cpu_temp")
                                 is not None else "-"))
        _cpv = m.get("cpu_pct")
        if not isinstance(_cpv, (int, float)) and isinstance(m.get("driver"), dict):
            _cpv = m["driver"].get("cpu_pct")
        _cpt = m.get("cpu_threads")
        if _cpt is None and isinstance(m.get("driver"), dict):
            _cpt = m["driver"].get("cpu_threads")
        put("   CPU占用 : %s" % (
            ("%.1f%%" % _cpv + (" (%s 线程)" % _cpt if _cpt else ""))
            if isinstance(_cpv, (int, float)) else "- (矿机 agent 未上报)"))
        mu, mt = m.get("mem_used_mb"), m.get("mem_total_mb")
        put("   内存    : %s" % ("%d/%d MB" % (mu, mt) if mu and mt else "-"))
        oc = m.get("oc") or {}
        _cm = (oc.get("core_mode") or "offset").strip().lower()
        _mm = (oc.get("mem_mode") or "lock").strip().lower()
        put("   当前超频: 核%s%s 显%s%s 功%s  [%s]" % (
            oc.get("core") or "-",
            "(定频)" if _cm == "fixed" else "(偏移)",
            oc.get("mem") or "-",
            "(锁频)" if _mm == "lock" else "",
            oc.get("power") or "-", oc.get("source") or "-"))
        _mv = m.get("miner_version") or {}
        put("   挖矿软件: %s" % (
            ("%s %s" % (_mv.get("name") or "", _mv.get("version") or "")).strip()
            or "-"))
        al = m.get("alerts") or []
        put("   内核告警: %d 条" % len(al))
        for a in al[-8:]:
            _t = a.get("ts") or a.get("seen_ts")
            put("      %s  [%s] %s" % (_hhmmss(_t) if _t else "--:--:--",
                                       a.get("level"), a.get("kind")))
        put()
        put("最近日志 (尾部 20 行):")
        for ln in (list(m.get("log") or []))[-20:]:
            put("   " + str(ln)[:150])
        txt.configure(state="disabled")

    def _show_crash(self):
        """崩栈现场: 展示所选矿机最后 30 秒的温度/功耗曲线 + 硬件告警."""
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("崩溃现场", "请先在列表里选中一台矿机")
            return
        key = sel[0]
        m = self.core.miners.get(key) or {}
        name = m.get("display") or m.get("name") or key
        snap = m.get("snapshot") or []
        al = m.get("alerts") or []
        w = tk.Toplevel(self)
        w.title("崩溃现场 — %s" % name)
        w.geometry("900x600")
        txt = tk.Text(w, wrap="none", font=("Consolas", 9))
        sb = ttk.Scrollbar(w, command=txt.yview)
        txt.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        txt.pack(fill="both", expand=True)

        def put(s):
            txt.insert("end", s + "\n")

        put("=== 硬件告警 (Xid / MCE / 掉卡 / 过热) ===")
        if not al:
            put("  (无 — 这台没有硬件级报错)")
        for a in al[-40:]:
            lvl = "⛔" if a.get("level") == "fatal" else "⚠"
            _t = a.get("ts") or a.get("seen_ts")
            put("  %s %s %-22s %s" % (lvl, _hhmmss(_t) if _t else "--:--:--",
                                      a.get("kind"), a.get("line")))
        put("")
        put("=== 最后 30 秒状态快照 (断电/死机前) ===")
        if not snap:
            put("  (还没收到状态包, 等 5 秒)")
        else:
            last = snap[-1]
            put("  共 %d 个采样点; 最后一次 #%s" % (len(snap), last.get("t")))
            put("")
            put("  时间偏移 | 算力 | CPU | 每卡温度/功耗/风扇")
            t0 = snap[0].get("t") or 0
            for s in snap[-30:]:
                ts = (s.get("t") or 0) - t0
                hr = s.get("hr")
                hr_s = (_fmt_hs(hr) or "-") if hr else "-"
                cs = "%.0f" % s["cpu"] if s.get("cpu") else "-"
                gs = " ".join(
                    "#%s:%s°C/%sW/%s%%" % (g.get("i"), g.get("t"),
                                          g.get("p"), g.get("f"))
                    for g in (s.get("g") or []))
                put("  %6.1fs | %10s | %3s | %s" % (ts, hr_s, cs, gs))
            put("")
            put("  ★ 重点看: 温度是否冲到 80+ / 功耗是否骤降(供电不足) / 算力是否归零")
        txt.configure(state="disabled")

    def _notify(self):
        """响一声 (失败就静默)."""
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONHAND)
        except Exception:                      # noqa: BLE001
            try:
                self.bell()
            except Exception:                  # noqa: BLE001
                pass

    def _check_alert(self, rows):
        """矿机从正常 → 异常/离线时提醒一次 (状态不变则不吵)."""
        bad = [r for r in rows
               if (r.get("health") or {}).get("level") == "bad"
               or not r.get("online")]
        sig = tuple(sorted(r["key"] for r in bad))
        if not hasattr(self, "_alert_sig"):
            self._alert_sig = sig          # 首次不提醒 (启动时本就有离线项)
            return
        if sig != self._alert_sig:
            self._alert_sig = sig
            if bad:
                names = "、".join((r.get("name") or r["key"]) for r in bad[:5])
                more = "" if len(bad) <= 5 else " 等 %d 台" % len(bad)
                self.alert_var.set("⚠ 异常/离线 %d 台: %s%s  (点『日志体检』看原因)"
                                   % (len(bad), names, more))
                if not self.alert_lbl.winfo_ismapped():
                    self.alert_lbl.pack(fill="x", padx=8, pady=(0, 4),
                                        before=self.tree.master)
                self._notify()
            else:
                self.alert_var.set("")
                self.alert_lbl.pack_forget()

    def _tick(self):
        # 整体防护: 任何单次刷新异常都不能让刷新循环停摆 ——
        # 原来异常发生在结尾 after() 之前, _tick 就不再重调度, 界面永久不更新
        # (HTTP 入库还在跑, 表面"活着"但数据不刷新)。
        try:
            self._tick_body()
        except Exception as e:                       # noqa: BLE001
            try:
                self.log("界面刷新异常(已忽略, 下轮继续): %r" % (e,))
            except Exception:                        # noqa: BLE001
                pass
        finally:
            self.after(500, self._tick)

    def _tick_body(self):
        rows = self.core.rows()
        self._check_alert(rows)
        
        # 自动重启僵死矿工
        if self.auto_restart_var.get():
            # 必须快照迭代: 上报线程/拉取线程随时在 setdefault/pop 这个 dict,
            # 裸 .items() 会抛 "dictionary changed size during iteration" →
            # 异常发生在结尾 after() 之前 → _tick 不再重调度 → 界面刷新永久停摆
            try:
                for key, m in list(self.core.miners.items()):
                    if m.pop("_should_auto_restart", False):
                        name = m.get("display") or m.get("name", key)
                        self.log("检测到僵死，自动重启矿工: %s" % name)
                        self.core.queue_reboot(key, delay=0)  # 立即重启
            except Exception as e:                   # noqa: BLE001
                self.log("自动重启检查异常(不影响刷新): %r" % (e,))
        online = sum(1 for r in rows if r["online"])
        # Apple 统计卡: 值=纯数字, 注脚=辅助信息 (原顶栏长句拆成 标题/大数字/注脚)
        self.count_var.set("%d 台" % len(rows))
        self.count_sub_var.set("在线 %d" % online)
        # ---- 总算力 (仅累计在线矿机) ----
        _tot = 0.0
        _n = 0
        for _r in rows:
            if not _r.get("online"):
                continue
            _v = _r.get("hashrate_hs")
            if isinstance(_v, (int, float)) and _v > 0:
                _tot += _v
                _n += 1
        if _n:
            self.total_var.set(_fmt_hs(_tot))
            self.total_sub_var.set("%d 台在线" % _n)
            # 和上一次比, 掉了就标橙 (快速发现整体算力下滑)
            _prev = getattr(self, "_prev_total", None)
            # 注意: fg="" 不是合法颜色名 (会抛 TclError)。
            # 要"恢复默认颜色"得用具体颜色, 不能给空串。
            if _prev and _tot < _prev * 0.9:
                self.total_lbl.configure(fg=at.THEME["warn_text"])
            else:
                self.total_lbl.configure(fg=at.THEME["ok_text"])
            self._prev_total = _tot
        else:
            self.total_var.set("-")
            self.total_sub_var.set("暂无在线矿机")
            self._prev_total = None
        # ---- 矿池侧汇总 (只统计匹配上 worker 的在线矿机) ----
        _pt = pool_total(rows)
        if _pt["miners"]:
            _pr = _pt["ratio"]
            if isinstance(_pr, (int, float)):
                self.pool_total_var.set(_fmt_hs(_pt["hs_30m"]))
                self.pool_total_sub_var.set("占本地 %.0f%%" % (_pr * 100))
                # 偏离 85%~115% 区间(份额丢失 / 本地算力被低估)标橙,
                # 正常变绿。fg 不能给空串(会抛 TclError), 必须给具体颜色。
                self.pool_total_lbl.configure(
                    fg=at.THEME["warn_text"] if (_pr < 0.85 or _pr > 1.15)
                    else at.THEME["ok_text"])
            else:
                # 有矿池算力但算不出 ratio(本地算力为 0 等): 只显示算力不带百分比。
                self.pool_total_var.set(_fmt_hs(_pt["hs_30m"]))
                self.pool_total_sub_var.set("占比暂缺")
                self.pool_total_lbl.configure(fg=at.THEME["ok_text"])
        else:
            # 没有任何匹配上的矿池数据: 显示"-"而不是留空(留空会让人以为
            # 功能没做)。fg 同样不能给空串, 必须给具体颜色。
            self.pool_total_var.set("-")
            self.pool_total_sub_var.set("暂无矿池数据")
            self.pool_total_lbl.configure(fg=at.THEME["label"])
        # ---- 份额过时汇总 (按矿机各自统计后合计, 只计在线) ----
        _sh1 = _sh24 = 0
        for _r in rows:
            if not _r.get("online"):
                continue
            _s = _r.get("shares")
            if not isinstance(_s, dict):
                continue
            _sh1 += _s.get("stale_1h") or 0
            _sh24 += _s.get("stale_24h") or 0
        if _sh1 or _sh24:
            self.share_total_var.set("%d / %d" % (_sh1, _sh24))
            self.share_total_lbl.configure(
                fg=at.THEME["warn_text"] if _sh1 else at.THEME["label"])
        else:
            self.share_total_var.set("-")
            self.share_total_lbl.configure(fg=at.THEME["label"])
        sel = self.tree.selection()
        sel_key = sel[0] if sel else ""
        # 电费: 只统计总功率/总度数(用户要求不按机器拆分), 读数 60s 刷新一次
        self._bill_snapshot()
        # 记住滚动位置: 列表每 0.5s 重建, 不保持的话滚动条每秒被弹回顶部
        _yv0 = self.tree.yview()[0]
        self.tree.delete(*self.tree.get_children())
        for r in rows:
            cpu = r.get("cpu_temp")
            cpu_s = "%.0f°C" % cpu if cpu is not None else "-"
            # CPU 占用率 (由矿机 agent 上报, 老版本 agent 没有则为 "-")
            _cp = r.get("cpu_pct")
            if (not isinstance(_cp, (int, float))) and isinstance(r.get("driver"), dict):
                _cp = r["driver"].get("cpu_pct")
            cp_s = "%.0f%%" % _cp if isinstance(_cp, (int, float)) else "-"
            # 温度着色: ≥85 红, ≥75 橙 (矿机 CPU 长时间高温是死机诱因)
            tag = ""
            if cpu is not None:
                tag = "hot" if cpu >= 85 else ("warm" if cpu >= 75 else "")
            # CPU 占用着色: ≥90% 红, ≥70% 橙
            if isinstance(_cp, (int, float)):
                if _cp >= 90 and tag != "hot":
                    tag = "hot"
                elif _cp >= 70 and not tag:
                    tag = "warm"
            # 矿池/本地占比: <70% 红, <85% 橙 (份额在途丢失)。
            # 放在体检着色**之前**: 后面 hlv=="bad" 会无条件 tag="fatal",
            # fatal 优先级最高, 不会被这里的橙/红盖掉。
            _p = r.get("pool") or {}
            # 矿池算力: 无数据(或数值无效)显示 "-", 空串在表格里看着像列错位
            _phr = (_fmt_hs(_p.get("hs_30m")) if _p else "") or "-"
            _pct = _p.get("ratio") if _p else None
            # 算力对不上 **只标这两列**, 不染整行:
            # Tk Treeview 的 tag 是行级着色, 做不了"某一个格子变红"。用彩色圆点
            # 当格内标记 —— emoji 自带颜色, 不受行前景色影响, 效果就是这一列红/橙,
            # 其余列和整行保持原色。
            _pool_lvl = None
            if isinstance(_pct, (int, float)):
                if _pct < 0.70 or _pct > 1.30:
                    _pool_lvl = "red"
                elif _pct < 0.85 or _pct > 1.15:
                    _pool_lvl = "orange"
            _dot = {"red": "🔴 ", "orange": "🟠 "}.get(_pool_lvl, "")
            if _dot:
                _phr = _dot + _phr
            if isinstance(_pct, (int, float)):
                _pct_s = "%.0f%%" % (_pct * 100)
                if _dot:
                    _pct_s = _dot + _pct_s
            else:
                _pct_s = "-"
            # 份额占比: 近1h/近24h 的 stale 条数 + 占比 (数量在前, 一眼看到
            # 这台机器过时了多少; 如 "5·9.1%/12·3.2%")。无事件显示 "-",
            # 近1h > 2.0% 染橙红 (正常专线 <0.5%, 抖动线路 1~9%)
            sh = r.get("shares")
            if sh is None:
                sh_s = "-"
            else:
                _s1 = sh.get("stale_1h") or 0
                _s24 = sh.get("stale_24h") or 0
                _h1 = sh.get("pct_1h")
                _h24 = sh.get("pct_24h")
                sh_s = "%s/%s" % (
                    ("%d·%.1f%%" % (_s1, _h1)
                     if isinstance(_h1, (int, float)) else
                     ("%d·-" % _s1 if _s1 else "-")),
                    ("%d·%.1f%%" % (_s24, _h24)
                     if isinstance(_h24, (int, float)) else
                     ("%d·-" % _s24 if _s24 else "-")))
                if isinstance(_h1, (int, float)) and _h1 > 2.0 \
                        and tag not in ("fatal", "hot"):
                    tag = "sharewarn"
            hp = r.get("health") or {}
            hlv = hp.get("level", "good")
            h_s = {"good": "✅ 良好", "warn": "⚠ 存疑",
                   "bad": "⛔ 异常"}.get(hlv, "—")
            if hlv == "bad":
                tag = "fatal"
            elif hlv == "warn" and not tag:
                tag = "warn"
            oc = r.get("oc") or {}
            _gc = (oc.get("gpu_core") or "").strip(",")
            _gm = (oc.get("gpu_mem") or "").strip(",")
            _gp = (oc.get("gpu_power") or "").strip(",")
            _single = any(x for x in (_gc, _gm, _gp))
            # 掉卡降频惩罚 (看门狗写 /etc/imgtool-oc-penalty, agent 上报):
            # 列宽有限 → 惩罚排最前保证完整可见 (最重幅度 = 全局+单卡最大);
            # 逐卡明细看 GPU 明细「惩罚MHz」列或「取消降频惩罚」对话框。
            _pg = oc.get("penalty_global") or 0
            _pgl_raw = [x.strip() for x in (oc.get("penalty_gpu") or "").split(",")]
            _pgv_max = max([int(x) for x in _pgl_raw if x.isdigit()] or [0])
            _worst = _pg + _pgv_max
            _pen_on = _worst > 0
            oc_s = " ".join(
                s for s in (
                    ("核%s" % oc["core"]) if oc.get("core") else "",
                    ("显%s" % oc["mem"]) if oc.get("mem") else "",
                    ("功%sW" % oc["power"]) if oc.get("power") else "",
                ) if s) or "-"
            if _pen_on:
                oc_s = "⬇-%d %s" % (_worst, oc_s)
            if _single:
                oc_s += " ⚙单卡"
            _mv = r.get("miner_version") or {}
            if _mv.get("version"):
                oc_s += " | %s %s" % (_mv.get("name") or "miner", _mv["version"])
            mu, mt = r.get("mem_used_mb"), r.get("mem_total_mb")
            mem_s = "%d/%dM" % (mu, mt) if mu is not None and mt else "-"
            if mu is not None and mt and mu * 100 // mt >= 90:
                tag = tag or "warm"
            # 告警文字: 致命告警优先, 其次僵死检测, 最后心跳超时(疑似断电死机)
            stale = r.get("stale_alert") or {}
            if stale.get("message"):
                al_s = "💤 %s %s" % (stale["message"], _hhmmss(stale.get("time")))
                if stale.get("level") == "bad":
                    tag = "fatal"
                elif not tag:
                    tag = "warn"
            elif r.get("fatal"):
                al_s = _alert_cell("⛔", r.get("last_alert") or "硬件错误",
                                   r.get("last_alert_ts"))
                tag = "fatal"
            elif r.get("alerts"):
                al_s = _alert_cell("⚠", r.get("last_alert") or "警告",
                                   r.get("last_alert_ts"))
                tag = tag or "warn"
            else:
                al_s = ""
            if r.get("dead") and not r["online"]:
                al_s = al_s or "☠ 心跳中断"
                tag = "fatal"
            # 矿池占比异常变色(与 _pct_s 的 ⚠ 同阈值 85%~115%): 有数据且偏离区间
            # 才染橙; 无数据不参与告警。放在**所有 fatal 赋值之后**, 故 guard
            # tag != "fatal" 防止矿池的橙盖掉心跳中断/硬件错误的红; 同时不降级
            # 已有的 hot(红), 只把空/warn 抬成 warm(橙)。
            if isinstance(_pct, (int, float)):
                if (_pct >= 1.15 or _pct < 0.85) and tag not in ("fatal", "hot"):
                    tag = "warm"
            # 降频惩罚行: 橙提示 —— 放在所有 fatal/hot 赋值之后, 只抬空行不盖红
            if _pen_on and not tag:
                tag = "warm"
            self.tree.insert("", "end", iid=r["key"], values=(
                r["name"], h_s, r["ip"], r["gpus"], r.get("miner") or "-",
                r["hashrate"], r.get("eff") or "",
                _phr, _pct_s, sh_s, oc_s,
                cpu_s, cp_s, mem_s, al_s,
                "在线 %ds" % r["age"] if r["online"]
                else "离线 %ds" % r["age"]), tags=(tag,) if tag else ())
        try:
            self.tree.yview_moveto(_yv0)      # 恢复滚动位置
        except Exception:
            pass
        if sel_key and self.tree.exists(sel_key):
            self.tree.selection_set(sel_key)
        if sel_key:
            self._refresh_log(sel_key)
        # (重调度已上移到 _tick 的 finally, 这里不再重复)

    def _bill_snapshot(self):
        """电费快照(60s 缓存)。插排数据本身 1-2 分钟才跳一次, 不必每 0.5s 重读。"""
        if energy_bill is None:
            return None
        now = time.time()
        if now - getattr(self, "_bill_ts", 0) < 60 and getattr(self, "_bill", None):
            return self._bill
        try:
            rows = self.core.rows()
            hr = {r["name"]: (r.get("hashrate_hs") or 0) / 1e12 for r in rows}
            snap = energy_bill.snapshot(hashrate_by_rig=hr,
                                        rig_names=[r["name"] for r in rows])
        except Exception:
            return getattr(self, "_bill", None)
        self._bill, self._bill_ts = snap, now
        try:
            t = snap["total"]
            age = snap.get("data_age_s")
            self.bill_var.set(
                "总功率 %d W    今日 %s 度 / ¥%s    本期 %s 度 / ¥%s    均价 %s 元/度(峰%s/谷%s)    计费自 %s%s"
                % (t["power_w"], snap.get("today_kwh"), snap.get("today_cost"),
                   snap.get("period_kwh"), snap.get("period_cost"),
                   round(energy_bill.blended_rate(), 4), snap["price"],
                   energy_bill.valley_price(),
                   snap["start"] or "首次读数",
                   ("    (插排读数 %ds 前)" % age) if age is not None else ""))
        except Exception:
            pass
        return snap

    def _range_preset(self, days):
        import datetime as _dt
        y = _dt.date.today() - _dt.timedelta(days=1)
        if days == 7:
            a, b = y - _dt.timedelta(days=6), y
        elif days == 0:
            a, b = y.replace(day=1), y
        else:
            first = y.replace(day=1)
            b = first - _dt.timedelta(days=1)
            a = b.replace(day=1)
        self.rng_from.set(str(a))
        self.rng_to.set(str(b))
        self._query_range()

    def _query_range(self):
        """查所选区间的用电量与电费（云端按天）。"""
        a, b = self.rng_from.get().strip(), self.rng_to.get().strip()
        if mijia_stats is None:
            self.range_var.set("云端统计模块不可用")
            return
        try:
            self.range_var.set("查询中…")
            self.update_idletasks()
            lines, tot = mijia_stats.query(a, b)
        except Exception as e:
            self.range_var.set("查询失败: %s" % type(e).__name__)
            return
        k = (tot or {}).get("kwh")
        c = (tot or {}).get("cost")
        if not k:
            self.range_var.set("%s → %s：云端暂无数据（当天数据次日才出）" % (a, b))
            return
        import datetime as _dt
        try:
            days = (_dt.date.fromisoformat(b) - _dt.date.fromisoformat(a)).days + 1
        except Exception:
            days = 1
        self.range_var.set("%s → %s：%.2f 度    ¥%.2f    日均 %.2f 度"
                           % (a, b, k, c, k / days))

    def _show_energy_range(self):
        """按日期区间查用电量（读数来自插排自带度数，数据源=本地 energy.csv）。"""
        import datetime as _dt
        w = tk.Toplevel(self)
        w.title("用电量统计")
        w.transient(self)
        w.geometry("760x520")
        bar = tk.Frame(w)
        bar.pack(fill="x", padx=10, pady=8)
        today = _dt.date.today()
        tk.Label(bar, text="起始").pack(side="left")
        s_v = tk.StringVar(value=str(today))
        tk.Entry(bar, textvariable=s_v, width=14).pack(side="left", padx=(4, 12))
        tk.Label(bar, text="结束").pack(side="left")
        e_v = tk.StringVar(value=str(today))
        tk.Entry(bar, textvariable=e_v, width=14).pack(side="left", padx=(4, 12))
        src = tk.StringVar(value="cloud")
        tk.Radiobutton(bar, text="云端(按天)", variable=src, value="cloud",
                       command=lambda: _run()).pack(side="left", padx=(10, 0))
        tk.Radiobutton(bar, text="本地(按小时)", variable=src, value="local",
                       command=lambda: _run()).pack(side="left")

        txt = tk.Text(w, wrap="none", font=("Consolas", 9))
        txt.pack(fill="both", expand=True, padx=10, pady=(0, 8))

        def _run():
            a, b = s_v.get().strip(), e_v.get().strip()
            if src.get() == "cloud":
                if mijia_stats is None:
                    lines = ["mijia_stats 模块不可用"]
                else:
                    lines, _t = mijia_stats.query(a, b)
            else:
                if energy_bill is None:
                    lines = ["energy_bill 模块不可用"]
                else:
                    lines, _t = energy_bill.range_report(a, b)
            txt.delete("1.0", "end")
            txt.insert("end", "\n".join(lines))

        tk.Button(bar, text="查询", command=_run).pack(side="left", padx=(8, 0))
        tk.Button(bar, text="近 24 小时", command=lambda: (
            s_v.set(str(_dt.datetime.now() - _dt.timedelta(hours=24))[:16]),
            e_v.set(str(_dt.datetime.now())[:16]), _run())).pack(side="left", padx=(6, 0))
        tk.Button(bar, text="今天", command=lambda: (
            s_v.set(str(today)), e_v.set(str(today)), _run())).pack(side="left", padx=(6, 0))
        _run()

    def _clear_penalty_selected(self):
        """取消所选矿机的掉卡降频惩罚。

        只会删 /etc/imgtool-oc-penalty（看门狗累加的临时降频），
        不动 /etc/imgtool-oc.conf 里的正常超频配置。
        """
        r = self._selected()
        if not r:
            messagebox.showwarning("取消降频惩罚", "请先在列表里选中一台矿机")
            return
        if not r.get("online"):
            messagebox.showwarning(
                "取消降频惩罚",
                "%s 当前离线，指令发不出去。" % r.get("name"))
            return
        # 先把当前惩罚值显示出来，让用户知道撤掉的是什么
        cur = ""
        try:
            oc = r.get("oc") or {}
            if oc.get("penalty_global"):
                cur = "\n\n当前惩罚: 全局 -%s MHz" % oc.get("penalty_global")
            if oc.get("penalty_gpu"):
                cur += "，单卡 [%s]" % oc.get("penalty_gpu")
        except Exception:                      # noqa: BLE001
            pass
        if not messagebox.askyesno(
                "取消降频惩罚",
                "对 %s 取消掉卡降频惩罚？\n\n"
                "会删除矿机上的 /etc/imgtool-oc-penalty（看门狗累加的临时降频），"
                "然后重启矿工让它回到 /etc/imgtool-oc.conf 的正常偏移。%s\n\n"
                "重启期间算力会中断约 30 秒。" % (r.get("name"), cur)):
            return
        try:
            self.core.queue_clear_penalty(r["key"])
        except ValueError as e:
            messagebox.showwarning("取消降频惩罚", str(e))
            return
        messagebox.showinfo(
            "取消降频惩罚",
            "指令已排队，矿机下次上报时会执行（约 5 秒内）。\n"
            "执行后会重启矿工，算力短暂中断属正常。")

    def _show_powermap(self):
        """功率拓扑：插排 ⇄ 矿机 多对多连线 + 计费勾选。

        窗口只开一个，重复点按钮就提到前面。
        """
        w = getattr(self, "_powermap_win", None)
        if w is not None and getattr(w, "winfo_exists", lambda: 0)():
            w.deiconify(); w.lift(); w.focus_force()
            return
        try:
            import powermap_ui
        except Exception as e:                 # noqa: BLE001
            messagebox.showwarning("功率拓扑", "加载 powermap_ui 失败: %r" % (e,))
            return
        self._powermap_win = powermap_ui.PowerMapWindow(self, self.core)

    def _show_bill_settings(self):
        """电价 / 计费起始时间 / 重新开始计费。"""
        if energy_bill is None:
            messagebox.showwarning("电费", "energy_bill 模块不可用")
            return
        cfg = energy_bill.load_cfg()
        w = tk.Toplevel(self)
        w.title("电费设置")
        w.transient(self)
        w.grab_set()
        w.geometry("480x270")
        tk.Label(w, text="峰电价 元/度 (8-21时)", anchor="w").grid(row=0, column=0, sticky="w", padx=12, pady=(14, 4))
        price_v = tk.StringVar(value=str(cfg.get("price", 0.55)))
        tk.Entry(w, textvariable=price_v, width=18).grid(row=0, column=1, sticky="w", pady=(14, 4))
        tk.Label(w, text="谷电价 元/度 (其余时段)", anchor="w").grid(row=1, column=0, sticky="w", padx=12, pady=4)
        valley_v = tk.StringVar(value=str(cfg.get("valley_price")
                                           if cfg.get("valley_price") is not None
                                           else round(float(cfg.get("price", 0.55)) - 0.3, 4)))
        tk.Entry(w, textvariable=valley_v, width=18).grid(row=1, column=1, sticky="w", pady=4)
        tk.Label(w, text="计费起始时间", anchor="w").grid(row=2, column=0, sticky="w", padx=12, pady=4)
        start_v = tk.StringVar(value=cfg.get("start", ""))
        tk.Entry(w, textvariable=start_v, width=22).grid(row=2, column=1, sticky="w", pady=4)
        tk.Label(w, text="计费按加权均价（13h峰/11h谷）；格式 2026-11-04 01:30:00；起始时间留空=从首次读到读数开始",
                 fg=at.THEME["tertiary"], anchor="w").grid(row=3, column=0, columnspan=2, sticky="w", padx=12)

        def _save():
            try:
                price = float(price_v.get().strip())
                if price <= 0 or price > 20:
                    raise ValueError
            except Exception:
                messagebox.showerror("电费", "电价要填 0-20 之间的数字（元/度）", parent=w)
                return
            try:
                valley = float(valley_v.get().strip())
                if valley < -5 or valley > 20:
                    raise ValueError
            except Exception:
                messagebox.showerror("电费", "谷电价要填 -5 到 20 之间的数字（元/度）", parent=w)
                return
            energy_bill.save_cfg(price=price, valley_price=valley, start=start_v.get().strip())
            self._bill_ts = 0
            w.destroy()

        def _reset():
            if not messagebox.askyesno("重新计费",
                                       "把当前插排读数作为新的计费起点？\n（已累计的本期电量/电费会清零）",
                                       parent=w):
                return
            energy_bill.reset_baseline()
            self._bill_ts = 0
            w.destroy()

        bar = tk.Frame(w)
        bar.grid(row=3, column=0, columnspan=2, sticky="e", padx=12, pady=16)
        ttk.Button(bar, text="保存", command=_save).pack(side="left", padx=6)
        ttk.Button(bar, text="重新开始计费", command=_reset,
                   style="Danger.TButton").pack(side="left", padx=6)
        ttk.Button(bar, text="取消", command=w.destroy).pack(side="left", padx=6)

    def _show_unit_settings(self):
        """算力单位: 按挖矿软件指定显示单位 (不同矿工上报的单位不统一)。"""
        detected = {}
        for m in (self.core.miners or {}).values():
            sw = _norm_software(m.get("miner") or "")
            if sw:
                detected[sw] = True
        merged = dict(_hs_unit_prefs)
        for sw in detected:
            merged.setdefault(sw, "自动")
        w = tk.Toplevel(self)
        w.title("算力单位 — 按挖矿软件指定")
        w.transient(self)
        w.grab_set()
        tk.Label(w, text="挖矿软件", anchor="w").grid(row=0, column=0, sticky="w", padx=12, pady=(12, 4))
        tk.Label(w, text="显示单位", anchor="w").grid(row=0, column=1, sticky="w", padx=12, pady=(12, 4))
        tk.Label(w, text="备注", anchor="w").grid(row=0, column=2, sticky="w", padx=12, pady=(12, 4))
        rows_ui = []
        r = 1
        for sw in sorted(merged, key=lambda s: (s not in detected, s)):
            note = "当前队内在跑" if sw in detected else "已保存"
            tk.Label(w, text=sw, anchor="w").grid(row=r, column=0, sticky="w", padx=12, pady=2)
            cb = ttk.Combobox(w, values=list(HS_UNIT_CHOICES), state="readonly", width=10)
            cb.set(merged.get(sw, "自动"))
            cb.grid(row=r, column=1, sticky="w", padx=12, pady=2)
            tk.Label(w, text=note, fg=at.THEME["tertiary"], anchor="w").grid(row=r, column=2, sticky="w", padx=12, pady=2)
            rows_ui.append((sw, cb, False))
            r += 1

        def _add_row():
            nonlocal r
            e = tk.Entry(w, width=14)
            cb = ttk.Combobox(w, values=list(HS_UNIT_CHOICES), state="readonly", width=10)
            cb.set("自动")
            e.grid(row=r, column=0, sticky="w", padx=12, pady=2)
            cb.grid(row=r, column=1, sticky="w", padx=12, pady=2)
            rows_ui.append((None, cb, True, e))
            r += 1

        def _save():
            out = {}
            for item in rows_ui:
                if len(item) == 4:
                    sw = _norm_software(item[3].get())
                else:
                    sw = item[0]
                unit = item[1].get()
                if sw and unit and unit != "自动":
                    out[sw] = unit
            try:
                with open(_hs_units_path(), "w", encoding="utf-8") as f:
                    json.dump(out, f, ensure_ascii=False, indent=1)
            except OSError:
                messagebox.showerror("算力单位", "hs_units.json 写入失败", parent=w)
                return
            _load_hs_units()
            w.destroy()

        bar = tk.Frame(w)
        bar.grid(row=r, column=0, columnspan=3, sticky="ew", padx=12, pady=14)
        ttk.Button(bar, text="添加软件", command=_add_row).pack(side="left", padx=6)
        ttk.Button(bar, text="保存", command=_save).pack(side="left", padx=6)
        ttk.Button(bar, text="取消", command=w.destroy).pack(side="left", padx=6)
        tk.Label(w, anchor="w", fg=at.THEME["tertiary"],
                 text=("只影响「算力」列 (矿机列表/单卡明细/体检弹窗); 顶栏总算力与矿池列保持自动升档;\n"
                       "选「自动」= 沿用矿工上报的原样显示。保存后列表立即生效。")
                 ).grid(row=r + 1, column=0, columnspan=3, sticky="w", padx=12, pady=(0, 10))

    def log(self, msg):
        """往界面状态行 + 日志框追一行。

        为什么需要: 重启/关机/单卡超频这些回调里都在调 self.log(...), 但
        App 从来没有这个方法 —— 每次点按钮都抛
        `AttributeError: '_tkinter.tkapp' object has no attribute 'log'`,
        指令其实已下发, 用户却看不到任何反馈 (崩溃现场里攒了一堆)。
        """
        try:
            self.status_var.set(msg)
        except Exception:                    # noqa: BLE001
            pass
        try:
            self.log_text.configure(state="normal")
            self.log_text.insert("end", "[%s] %s\n" % (_hhmmss(), msg))
            # 只留最近 500 行, 免得日志框无限膨胀拖慢界面
            if int(self.log_text.index("end-1c").split(".")[0]) > 500:
                self.log_text.delete("1.0", "100.0")
            self.log_text.configure(state="disabled")
            self.log_text.see("end")
        except Exception:                    # noqa: BLE001
            pass

    def _refresh_log(self, key):
        text = self.core.tail(key, 400)
        count = text.count("\n")
        if count == self._log_count and key == self._log_key:
            return
        self._log_key, self._log_count = key, count
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.insert("1.0", text)
        self.log_text.configure(state="disabled")
        self.log_text.see("end")


# ---------------------------------------------------------------- 自检


def selftest():
    import shutil
    import tempfile
    d = tempfile.mkdtemp(prefix="minermon-")
    try:
        core = MinerCore(d)
        report = {
            "name": "rig01", "ip": "<IP>",
            "gpus": [{"index": 0, "name": "RTX 3070 Mobile", "temp": 62,
                      "core_mhz": 1395, "mem_mhz": 8501, "fan": 71,
                      "power": 110.5, "util": 99, "bus_id": "0000:01:00.0",
                      "slot": "1"}],
            "hashrate_hs": 4.5e7, "hashrate_str": "45.0 MH/s",
            "log": "line1\nline2\n",
        }
        core.handle_report(report, "127.0.0.1")
        assert core.rows()[0]["name"] == "rig01"
        assert core.gpu_rows("<IP>")[0]["temp"] == 62
        core.queue_oc("<IP>", "1200", "8500", "130")
        resp = core.handle_report(report, "127.0.0.1")
        assert resp["commands"][0]["core"] == "1200"
        # 重投语义: 指令第 1 条状态包发出后不删除(标记 _sent), 第 2 条
        # 状态包再发一次才真正删除 —— 防"状态包发出但响应丢了"。
        # (旧断言期望第 2 条就清空, 在重投改造后已失效)
        resp2 = core.handle_report(report, "127.0.0.1")
        assert resp2["commands"][0]["core"] == "1200"
        resp3 = core.handle_report(report, "127.0.0.1")
        assert resp3["commands"] == []
        assert "line2" in core.tail("<IP>")
        assert os.path.isfile(core.log_path("<IP>"))
        # 算力单位按软件指定: 配置后按指定单位显示, 未配置保持原行为
        _saved_units = dict(_hs_unit_prefs)
        try:
            _hs_unit_prefs["peakminer"] = "GH/s"
            assert _norm_software("PeakMiner 2.20.5") == "peakminer"
            assert _fmt_hs_for(4.5e10, "PeakMiner 2.20.5") == "45.00 GH/s"
            _hs_unit_prefs.pop("peakminer", None)
            assert _fmt_hs_for(4.5e7, "peakminer", "45.0 MH/s") == "45.0 MH/s"
        finally:
            _hs_unit_prefs.clear()
            _hs_unit_prefs.update(_saved_units)
        print("selftest OK")
        return 0
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _install_crash_handlers(app=None):
    """装全局异常捕获 —— pythonw 没有控制台, 不装的话崩了什么都不留。

    真实痛点: 收集端隔几小时就"自己没了"(10061 拒绝连接), 而
    Windows 事件日志里也没有任何 record, 完全查不到原因。
    """
    import sys
    import traceback
    log = os.path.join(app_dir(), "crash.log")

    def _write(kind, exc_type, exc, tb):
        try:
            with open(log, "a", encoding="utf-8") as f:
                f.write("\n===== %s  %s =====\n" % (
                    kind, time.strftime("%Y-%m-%d %H:%M:%S")))
                f.write("".join(traceback.format_exception(exc_type, exc, tb)))
                f.flush()
                try:
                    f.write("--- 当时在线矿机: %s\n" % (
                        ", ".join(sorted(getattr(app, "core", None).miners)
                                  if app and hasattr(app, "core") else [])))
                except Exception:                  # noqa: BLE001
                    pass
        except Exception:                          # noqa: BLE001
            pass

    def _hook(exc_type, exc, tb):
        _write("未捕获异常", exc_type, exc, tb)
        # 保留默认行为 (打印到 stderr; 有控制台时能看到)
        sys.__excepthook__(exc_type, exc, tb)

    sys.excepthook = _hook

    # Tkinter 回调里抛的异常默认只打 traceback 到 stderr 然后**继续跑**,
    # 但某些情况下 (如主循环所在线程出错) 会直接把进程带崩。
    # 用 report_callback_exception 兜住, 至少留下记录。
    if app is not None:
        def _tk_cb(exc_type, exc, tb):
            _write("Tk 回调异常", exc_type, exc, tb)
        try:
            app.report_callback_exception = _tk_cb
        except Exception:                          # noqa: BLE001
            pass


if __name__ == "__main__":
    import sys
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    _app = None
    try:
        _app = App()
        _install_crash_handlers(_app)
        _app.mainloop()
    except BaseException:                          # noqa: BLE001
        import traceback
        _install_crash_handlers(_app)
        try:
            _log = os.path.join(app_dir(), "crash.log")
            with open(_log, "a", encoding="utf-8") as _f:
                _f.write("\n===== 主循环崩溃  %s =====\n" %
                         time.strftime("%Y-%m-%d %H:%M:%S"))
                _f.write(traceback.format_exc())
        except Exception:                          # noqa: BLE001
            pass
        raise
