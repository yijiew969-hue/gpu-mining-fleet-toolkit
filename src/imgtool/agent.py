#!/usr/bin/env python3
# imgtool 局域网监控代理 — 由 imgtool 写入矿机镜像 /opt/imgtool-agent/agent.py
# 职责: 周期向 Windows 收集端上报 (主机名/GPU库存与槽位/算力/矿工日志),
#       接收超频指令并"立即生效 + 写入 /etc/imgtool-oc.conf 持久化".
# 只做出站连接; 任何异常都只记日志, 不影响矿工本身.
import glob
import json
import os
import re
import socket
from collections import deque
import subprocess
import sys
import time
import urllib.error
import urllib.request

SERVER_FILE = os.environ.get("IMGTOOL_AGENT_SERVER_FILE",
                             "/opt/imgtool-agent/server")
SERVER_ENV = os.environ.get("IMGTOOL_AGENT_SERVER", "")
LOG_FILE = os.environ.get("IMGTOOL_MINER_LOG", "/tmp/imgtool-miner.log")
# 上报给收集端的代理版本号: 面板据此识别矿机跑的是哪版 agent (版本漂移排查用)。
# **改 agent.py 行为时必须同步改这里** —— 否则面板看不出差异。
AGENT_VERSION = "2026.12.26-3"

# 一并上报的其它日志 (驱动安装 / 启动)。用 ":" 分隔, 可用环境变量覆盖。
# 驱动安装脚本的多卡校验告警 (PCI 卡数 vs 驱动认出卡数) 就在 gpu-install.log,
# 不带上它就永远到不了监控端。
_EXTRA_DEFAULT = ("/var/lib/imgtool-logs/gpu-install.log:"
                  "/var/lib/imgtool-logs/start.log")
EXTRA_LOGS = [x for x in
              os.environ.get("IMGTOOL_LOG_FILES", _EXTRA_DEFAULT).split(":")
              if x and x != LOG_FILE]
OC_CONF = os.environ.get("IMGTOOL_OC_CONF", "/etc/imgtool-oc.conf")
INTERVAL = float(os.environ.get("IMGTOOL_AGENT_INTERVAL", "5"))
# 改名配置 (监控软件远程下发): NAME/HOST/WORKER
NAME_CONF = os.environ.get("IMGTOOL_NAME_CONF", "/etc/imgtool-name.conf")
HOSTNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
# 上报失败的指数退避状态 (0 = 正常)
_BACKOFF = 0
ROTATE_AT = 512 * 1024
ROTATE_KEEP = 32 * 1024

HR_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*([kKMGTP]?[Hh])/s")
GPU_Q = ("index,name,temperature.gpu,clocks.gr,clocks.mem,fan.speed,"
         "power.draw,utilization.gpu,pci.bus_id")
INT_RE = re.compile(r"^-?\d+$")


# "假活"检测: 矿工进程在跑、矿池已连上, 但算力持续为 0 这么久 → 重启矿工。
# (systemd 看门狗只管"进程退出"; 矿工卡死不退出的情况它救不了)
STALL_SECS = int(os.environ.get("IMGTOOL_STALL_SECS", "300"))


def dbg(msg):
    try:
        sys.stderr.write("imgtool-agent: %s\n" % msg)
    except Exception:
        pass


def run(cmd, timeout=8):
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL,
                             universal_newlines=True)
        out, _ = p.communicate(timeout=timeout)
        return out or ""
    except subprocess.TimeoutExpired:
        # 必须 kill+回收: 不杀的话挂死的子进程(nvidia-smi 遇死卡/systemctl 卡住)
        # 会一直占着 PIPE 和进程表, 每次调用都漏一个
        try:
            p.kill()
            p.communicate()
        except Exception:                            # noqa: BLE001
            pass
        return ""
    except Exception:                                # noqa: BLE001
        return ""


def run_ok(cmd, timeout=8):
    """按返回码判断成败 (systemctl 成功时无输出, 裸 run 会把成功记成失败)."""
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        p.communicate(timeout=timeout)
        return p.returncode == 0
    except subprocess.TimeoutExpired:
        try:
            p.kill()
            p.communicate()
        except Exception:                            # noqa: BLE001
            pass
        return False
    except Exception:                                # noqa: BLE001
        return False


_MINER_SVC_CACHE = None


def _miner_service():
    """矿工服务名 —— **每台机器不一定叫同一个名**。

    实测 <矿机9>(<矿机15> 镜像)的矿工服务是 `miner.service`, 不是标准的
    `imgtool-minerd.service`。写死一个会让 `systemctl restart` 必然失败,
    agent 只能报「矿工重启失败 (参数已持久化, 下次开机生效)」——
    于是面板下发的超频/改名/功耗**永远不生效**(2026-12-26 实测:
    <矿机9> 设了上限, 两次重启全失败, 卡纹丝不动)。
    按候选名逐个探测, 结果缓存(每进程只探一次)。
    """
    global _MINER_SVC_CACHE
    if _MINER_SVC_CACHE:
        return _MINER_SVC_CACHE
    for cand in ("imgtool-minerd", "miner", "imgtool-miner", "peakminer"):
        try:
            rc = subprocess.call(["systemctl", "cat", "%s.service" % cand],
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        except OSError:
            continue
        if rc == 0:
            _MINER_SVC_CACHE = cand
            if cand != "imgtool-minerd":
                dbg("矿工服务名 = %s (非标准名, 已自动适配)" % cand)
            return cand
    _MINER_SVC_CACHE = "imgtool-minerd"
    return _MINER_SVC_CACHE


def instant_alert_enabled():
    """内核错误/紧急事件是否即时上报 (默认开).

    由镜像里的 /opt/imgtool-agent/instant_alert 控制 (1=开, 0=关);
    文件不存在时默认开启 —— 宁可多报, 也不要漏掉死机前的关键征兆。
    路径在调用时读取 (便于测试/运行时改环境变量)。
    """
    path = os.environ.get("IMGTOOL_INSTANT_ALERT_FILE",
                          "/opt/imgtool-agent/instant_alert")
    try:
        with open(path) as f:
            return f.read().strip() != "0"
    except OSError:
        return True


def server_url():
    if SERVER_ENV:
        return SERVER_ENV.strip()
    try:
        with open(SERVER_FILE) as f:
            return f.read().strip() or None
    except OSError:
        return None


def _usable_ip(ip):
    """本机 IP 是否可用作标识 —— 回环/空/0.0.0.0 都不行。

    事故: 代理原来用 connect(("8.8.8.8", 80)) 探测本机 IP, 机器没有外网路由时
    走回退 socket.gethostbyname(hostname) —— 而 /etc/hosts 里是
    "127.0.1.1 <主机名>" → 拿到回环地址 → 收集端按 IP 做主键, 于是列表里
    **多出一台 127.0.0.1 的幽灵机器**(名字相同、卡数 0、一直"心跳中断")。
    """
    return bool(ip) and not ip.startswith("127.") and ip != "0.0.0.0"


_SP_CACHE = {}


def _server_host_port():
    """从收集端 URL 里取出 (主机, 端口); 解析失败返回 ("", 0)。

    带缓存: 这个函数被 local_ip() 每次上报都调, 而 local_ip() 在实时模式下
    每 0.2 秒跑一次 —— 不加缓存就是每秒 5 次读磁盘。
    """
    u = server_url() or ""
    hit = _SP_CACHE.get(u)
    if hit is not None:
        return hit
    if not u:
        return "", 0
    body = u.split("://", 1)[-1].split("/", 1)[0]
    if ":" in body:
        h, _, p = body.rpartition(":")
        try:
            res = (h, int(p))
        except ValueError:
            res = (h, 8788)
    else:
        res = (body, 8788)
    _SP_CACHE[u] = res
    return res


def _server_host():
    return _server_host_port()[0]


def _server_port():
    return _server_host_port()[1]


_IP_CACHE = {"ip": "", "ts": 0.0}
_IP_TTL = 60.0


def local_ip():
    """本机 IP: 优先用"到收集端那条路"的源地址。

    带 60 秒缓存: 实时模式下每 0.2 秒被调一次, 每次都建 socket 会让代理
    CPU 飙到 18% (实测)。IP 不会频繁变, 60 秒刷新一次足够。

    为什么不用 8.8.8.8: 那需要外网路由。矿机常常只有局域网,
    一旦外网不通就会退化到解析主机名 → 拿到 127.x.x.x。
    直接问"我到收集端的源地址是什么"最准, 且不依赖外网。
    """
    now = time.time()
    if _IP_CACHE["ip"] and now - _IP_CACHE["ts"] < _IP_TTL:
        return _IP_CACHE["ip"]
    _rip = os.environ.get("IMGTOOL_REPORT_IP", "").strip()
    if _usable_ip(_rip):
        return _rip
    target = _server_host()
    for host, port in ((target, _server_port()), ("8.8.8.8", 80)):
        if not host:
            continue
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.settimeout(2.0)
            s.connect((host, port))
            ip = s.getsockname()[0]
            if _usable_ip(ip):
                _IP_CACHE.update(ip=ip, ts=now)
                return ip
        except Exception:                       # noqa: BLE001
            pass
        finally:
            try:
                s.close()
            except Exception:                   # noqa: BLE001
                pass
    # 兜底: 遍历网卡, 取第一个非回环的 IPv4
    try:
        import subprocess as _sp
        out = _sp.run(["ip", "-4", "-o", "addr", "show"], capture_output=True,
                      text=True, timeout=5).stdout
        for ln in out.splitlines():
            parts = ln.split()
            if len(parts) >= 4 and parts[1] != "lo":
                ip = parts[3].split("/")[0]
                if _usable_ip(ip):
                    _IP_CACHE.update(ip=ip, ts=now)
                    return ip
    except Exception:                           # noqa: BLE001
        pass
    try:
        ip = socket.gethostbyname(socket.gethostname())
        return ip if _usable_ip(ip) else ""
    except Exception:                           # noqa: BLE001
        return ""


def miner_uptime_s():
    """矿工进程已运行多少秒; 找不到进程返回 None。

    为什么要这个: 监控原来只看"当前算力/温度", 矿工被看门狗周期性重启时,
    秒级就恢复了 → 体检永远"良好"。有了这个字段, 收集端一发现
    "已运行时长变小"就知道发生了一次重启, 才能统计重启频率。
    """
    import glob
    try:
        pids = []
        for d in glob.glob("/proc/[0-9]*"):
            try:
                with open(d + "/comm") as f:
                    if f.read().strip() != "peakminer":
                        continue
            except OSError:
                continue
            try:
                with open(d + "/stat") as f:
                    # comm 可能带空格, 取最后一个 ')' 之后的字段
                    fields = f.read().rsplit(")", 1)[1].split()
                starttime = int(fields[19])       # 第 22 个字段 (0-based 19)
                with open("/proc/uptime") as f:
                    up = float(f.read().split()[0])
                hz = os.sysconf("SC_CLK_TCK") or 100
                pids.append(up - starttime / hz)
            except (OSError, IndexError, ValueError):
                continue
        return int(max(pids)) if pids else None
    except Exception:                             # noqa: BLE001
        return None


def driver_state():
    """驱动/显卡就绪状态 —— 给监控判断"没在干活"的原因。

    返回 {"nvidia_smi": bool, "gpus": int|None, "pci_nv": int, "mark": str}
    pci_nv: sysfs 里 NVIDIA 设备的**个数**(一张卡 2 个: 显卡+音频)
    事故: 装驱动被 SIGTERM 中断 / BIOS 没初始化独显时, 矿工一直"等驱动",
    算力为空, 但监控的体检只看算力/温度 → 照样报"良好", 完全误导。
    """
    out = {"nvidia_smi": False, "gpus": None, "pci_nv": 0, "mark": ""}
    try:
        import subprocess as _sp
        r = _sp.run(["nvidia-smi", "-L"], capture_output=True, text=True, timeout=6)
        if r.returncode == 0:
            out["nvidia_smi"] = True
            out["gpus"] = len([x for x in r.stdout.splitlines() if x.strip()])
    except Exception:                             # noqa: BLE001
        pass
    try:
        import glob
        n = 0
        for vf in glob.glob("/sys/bus/pci/devices/*/vendor"):
            try:
                with open(vf) as f:
                    if f.read().strip() == "0x10de":
                        n += 1
            except OSError:
                continue
        out["pci_nv"] = n
    except Exception:                             # noqa: BLE001
        pass
    try:
        with open("/var/lib/imgtool-gpu-installed") as f:
            out["mark"] = f.read().strip()[:80]
    except OSError:
        out["mark"] = ""
    return out


def sys_uptime_s():
    """系统已运行多少秒 (用于发现整机重启)。"""
    try:
        with open("/proc/uptime") as f:
            return int(float(f.read().split()[0]))
    except Exception:                             # noqa: BLE001
        return None


def slot_of(bus):
    """ACPI 槽位尽力而为: /sys/bus/pci/devices/<bus>/slot 符号链接末端即槽号."""
    try:
        target = os.readlink("/sys/bus/pci/devices/%s/slot" % bus)
        return os.path.basename(target.rstrip("/"))
    except OSError:
        return ""


# loopback 直连 opener: 矿工 API 在 127.0.0.1, 绝不能走系统代理
# (矿机/开发机设了 http_proxy 时, 走代理必然失败; 开发机上还会把
# 致命告警的瞬时上报拖到 4 秒级超时 —— 告警恰恰在矿工死掉时才最需要快)
_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def miner_api(path="/summary", timeout=4):
    """读矿工自带的 HTTP API (PeakMiner /summary).

    里面有**每卡算力/份额/温度/功耗/频率**, 比解析日志准得多。失败返回 {}。
    端口默认 4068 (start.sh 里用 --api-port 0.0.0.0:4068 打开)。
    2026-12-04: krig-miner 没有 /summary (JSON 在根路径 "/"), 格式是
    devices[].algorithms[] —— /summary 空时回落根路径并归一成 gpus[] 格式。
    2026-12-26: --api-key *** 全要 key (除 /health), 见下方 _peak_api 解析。
    """
    # 2026-12-26: start.sh 带 --api-key 后 peakminer 除 /health 全部 401
    # (单卡算力从面板消失的事故) → port+key 从矿工 cmdline 解析 (_peak_api),
    # 请求带 X-API-Key; 解析不到回落 env/默认端口 + 无 key (老式开放 API)。
    api = _peak_api()
    if api:
        base, key = api
    else:
        port = os.environ.get("IMGTOOL_API_PORT", "4068")
        base, key = "http://127.0.0.1:%s" % port, ""

    def _get(url):
        req = urllib.request.Request(url)
        if key:
            req.add_header("X-API-Key", key)
        with _LOOPBACK_OPENER.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace") or "{}")

    try:
        data = _get(base + path)
    except Exception:                          # noqa: BLE001
        data = {}
    if not data and path == "/summary":
        try:
            data = _get(base + "/")
        except Exception:                      # noqa: BLE001
            return {}
    if not (data.get("gpus") or []) and data.get("devices"):
        gpus = []
        for d in data["devices"]:
            if not isinstance(d, dict):
                continue
            algs = [a for a in (d.get("algorithms") or []) if isinstance(a, dict)]
            if not algs:
                continue
            sh = algs[0].get("shares") or {}
            gpus.append({
                "id": d.get("index"),
                "hashrate": algs[0].get("hashrate"),
                "accepted_shares": sh.get("accepted"),
                "invalid_shares": sh.get("invalid", sh.get("rejected")),
            })
        data = dict(data)
        data["gpus"] = gpus
    return data


def miner_software():
    """矿工软件名+版本 (API 字段: krig=miner_name/miner_version,
    peakminer/SRB=miner/version). 读不到返回空串."""
    d = miner_api()
    name = d.get("miner_name") or d.get("miner") or ""
    ver = d.get("miner_version") or d.get("version") or ""
    if not name and not ver:
        return ""
    if not name:
        name = "PeakMiner"  # /summary 只回 version 不回名字, 兜底
    return ("%s %s" % (name, ver)).strip()


def _hs(v):
    """算力数值 → 可读字符串 (H/s → TH/s)."""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return ""
    for unit, div in (("PH/s", 1e15), ("TH/s", 1e12), ("GH/s", 1e9),
                      ("MH/s", 1e6), ("kH/s", 1e3)):
        if v >= div:
            return "%.1f %s" % (v / div, unit)
    return "%.0f H/s" % v


def gpu_list():
    out = run(["nvidia-smi", "--query-gpu=" + GPU_Q,
               "--format=csv,noheader,nounits"])
    # 矿工 API: 每卡算力/份额 (nvidia-smi 给不了)
    api = miner_api()
    api_gpus = {}
    for g in (api.get("gpus") or []):
        if isinstance(g, dict) and g.get("id") is not None:
            api_gpus[int(g["id"])] = g
    res = []
    for line in out.splitlines():
        f = [x.strip() for x in line.split(",")]
        if len(f) < 9:
            continue
        name = ",".join(f[1:-7]).strip()   # 名称可能含逗号

        def _num(s, cast=int, default=None):
            """把 nvidia-smi 的字段转数字; [N/A] / 空 / 非数字 → default。

            为什么必须容忍: 笔记本 GPU 的 **风扇**字段经常是 [N/A]
            (风扇由主板/EC 控制, NVIDIA 读不到)。原来直接 int(float(...))
            抛 ValueError, 然后 `continue` **把整张卡丢掉了** ——
            实测 8 卡机器(7×3070M + 1×4050M)面板只显示 7 卡,
            就是 4050M 因为风扇 [N/A] 被整条跳过。
            """
            try:
                t = str(s).strip()
                if not t or t.upper() in ("[N/A]", "N/A", "[NOT SUPPORTED]"):
                    return default
                return cast(float(t))
            except (TypeError, ValueError):
                return default

        try:
            idx = int(f[0])
            d = {
                "index": idx,
                "name": name,
                "temp": _num(f[-7]),
                "core_mhz": _num(f[-6]),
                "mem_mhz": _num(f[-5]),
                "fan": _num(f[-4]),        # 笔记本卡常为 None
                "power": _num(f[-3], float),
                "util": _num(f[-2]),
                "bus_id": f[-1],
                "slot": slot_of(f[-1]),
            }
        except (ValueError, IndexError):
            continue
        a = api_gpus.get(idx)
        if a:
            hr = a.get("hashrate")
            d["hashrate"] = hr
            d["hashrate_str"] = _hs(hr)
            d["shares_ok"] = a.get("accepted_shares")
            d["shares_bad"] = a.get("invalid_shares")
            # 矿工 API 字段同样走 _num: 某些矿工会返回 "GPU0"/"N/A"/"" 等非数字,
            # 裸 int()/float() 一抛异常就炸掉 build_payload → stream_loop 反复重启、遥测全黑
            def _put(key, val, cast=int):
                n = _num(val, cast)
                if n is not None:
                    d[key] = n
            _put("temp", a.get("temperature_c"))
            _put("power", a.get("power_w"), float)
            _put("fan", a.get("fan_pct"))
            _put("core_mhz", a.get("core_clock_mhz"))
            _put("mem_mhz", a.get("mem_clock_mhz"))
            if a.get("status"):
                d["status"] = str(a["status"])
        res.append(d)
    return res


def tail(path, n):
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            start = max(0, size - n)
            f.seek(start)
            data = f.read()
        return start, size, data.decode("utf-8", "replace")
    except OSError:
        return 0, 0, ""


def maybe_rotate(path):
    try:
        size = os.path.getsize(path)
        if size > ROTATE_AT:
            _, _, keep = tail(path, ROTATE_KEEP)
            tmp = path + ".new"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(keep)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
    except OSError:
        pass


class Snapshot(object):
    """崩溃现场快照: 滚动保留最近 30 秒的电报数据.

    矿机突然断电时, "最后 30 秒" 的值钱信息 (温度爬升 / 功率骤降 / 算力归零)
    必须在断线前送出去 —— 所以每个状态包都带一份, 收集端保留最后一份。
    """

    def __init__(self, keep=30):
        self.ring = deque(maxlen=keep)

    def add(self, gpus, hashrate, cpu):
        self.ring.append({
            "t": round(time.time(), 1),
            "hr": hashrate,
            "cpu": cpu,
            "g": [{"i": g.get("index"), "t": g.get("temp"),
                   "p": g.get("power"), "u": g.get("util"),
                   "f": g.get("fan")} for g in (gpus or [])],
        })

    def data(self):
        return list(self.ring)


class KernWatcher(object):
    """内核日志监控: 抓 Xid / MCE / PCIe AER / 掉卡 等致命征兆.

    这些是"矿机突然死机/开不了机"前最可靠的软件征兆, 一旦出现立即上报。
    用 journalctl -k 增量跟随 (不装额外工具), 取不到时退回 dmesg。
    """

    # (正则, 严重级别, 人话说明)
    # 注意: 这里全部用 re.I 匹配, 所以模式要写得足够具体, 避免误伤:
    #   · 网卡也会打 "XID 449" (芯片标识符) → 必须限定 NVRM / Xid (PCI:
    #   · "EDAC MC: Ver" 是初始化行, "No ECC support" 是能力说明 → 都不算错误
    PATTERNS = [
        (r"NVRM.*Xid|Xid\s*\(PCI|Xid.*fallen off", "fatal", "NVIDIA Xid"),
        (r"GPU has fallen off the bus", "fatal", "显卡掉线(供电/PCIe)"),
        (r"fallen off the bus", "fatal", "设备掉线"),
        (r"machine check|mce:|MCE:", "fatal", "CPU/硬件机器检查异常"),
        # 只认真正的 ECC 报错。要排除:
        #   "No ECC support" (能力说明) / "EDAC MC: Ver" (初始化)
        #   "EDAC MC0: 0 CE ..." (计数为 0, 即没有错误)
        # 故: 计数必须是 ≥1 的正整数。
        (r"EDAC[^\n]*\b[1-9]\d*\s+(?:UE|CE)\b", "fatal", "内存 ECC 错误"),
        (r"EDAC[^\n]*(?:uncorrected|Uncorrected|fatal)", "fatal",
         "内存 ECC 错误 (不可纠正)"),
        (r"AER:.*error|AER.*Corrected|pcieport.*error", "warn", "PCIe 总线错误"),
        (r"nvrm: Xid", "fatal", "NVIDIA 驱动错误"),
        (r"Out of memory|oom-kill", "warn", "内存耗尽"),
        (r"thermal.*critical|CPU\d+: Temperature above threshold", "fatal",
         "过热保护"),
        (r"NVRM:.*GPU.*(lost|fault|reset)", "warn", "GPU 异常"),
        (r"Task .* blocked for more than", "warn", "内核任务阻塞"),
        (r"I/O error|ata\d+.*failed command", "warn", "磁盘 I/O 错误"),
        (r"Buffered I/O error|ext4-fs error|EXT4-fs error", "fatal",
         "文件系统错误"),
    ]
    _RE = [(re.compile(p, re.I), sev, name) for p, sev, name in PATTERNS]

    def __init__(self):
        self.seen = set()          # 去重 (同一行不重复报)
        self.buf = []              # 待上报队列
        self.since = ""            # journalctl 游标时间
        self.fallback = False

    @staticmethod
    def _cmd():
        if os.path.exists("/usr/bin/journalctl"):
            since = time.strftime("%Y-%m-%d %H:%M:%S",
                                  time.localtime(time.time() - 60))
            return ["journalctl", "-k", "--no-pager", "-o", "short-iso",
                    "--since", since]
        return ["dmesg", "--time-format", "iso"]

    def poll(self):
        """取增量内核日志, 返回本次命中的告警列表."""
        try:
            out = subprocess.run(self._cmd(), capture_output=True,
                                 timeout=6).stdout.decode("utf-8", "replace")
        except (OSError, subprocess.SubprocessError):
            return []
        hits = []
        for ln in out.splitlines():
            ln = ln.strip()
            if not ln or len(ln) > 400:
                continue
            key = ln[:120]
            if key in self.seen:
                continue
            for rx, sev, name in self._RE:
                if rx.search(ln):
                    self.seen.add(key)
                    hits.append({"level": sev, "kind": name,
                                 "line": ln[:300], "ts": time.time()})
                    break
        # 去重集合别无限增长
        if len(self.seen) > 4000:
            self.seen = set(list(self.seen)[-1000:])
        # 注意: 不再往 self.buf 塞 —— 调用方(即时上报路径)拿到返回值就直接发了,
        # 再入队的话下一个 stat 周期 kern.drain() 会把同一批告警重发一遍。
        # 即时上报失败时由调用方回填 self.buf。
        return hits

    def drain(self):
        out, self.buf = self.buf, []
        return out


def cpu_temp():
    """读 CPU 温度 (°C). 优先 x86_pkg_temp (封装温度), 退回 coretemp 最高值.

    优先用 sysfs (不依赖 lm-sensors), 矿机镜像通常没装 sensors。
    返回 (封装温度, 每核心列表, 取数来源) —— 读不到时返回 (None, [], "")。
    """
    pkg = None
    cores = []
    src = ""
    # 1) hwmon: coretemp / k10temp(AMD) / cpu_thermal
    try:
        for h in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
            try:
                with open(os.path.join(h, "name")) as f:
                    nm = f.read().strip()
            except OSError:
                continue
            if nm not in ("coretemp", "k10temp", "zenpower", "cpu_thermal",
                          "acpitz"):
                continue
            vals = []
            for label_f in sorted(glob.glob(os.path.join(h, "temp*_input"))):
                try:
                    with open(label_f) as f:
                        v = int(f.read().strip())
                except (OSError, ValueError):
                    continue
                if 0 < v < 150000:
                    vals.append(v / 1000.0)
            if not vals:
                continue
            if nm in ("coretemp", "k10temp", "zenpower"):
                cores = [round(v, 1) for v in vals]
                pkg = max(cores)          # 封装 = 最高核心温
                src = nm
                break
            if pkg is None:
                pkg = max(vals)
                src = nm
    except Exception:                     # noqa: BLE001
        pass
    # 2) 退回 thermal_zone
    if pkg is None:
        try:
            for z in sorted(glob.glob("/sys/class/thermal/thermal_zone*")):
                try:
                    with open(os.path.join(z, "type")) as f:
                        t = f.read().strip()
                    if t != "x86_pkg_temp":
                        continue
                    with open(os.path.join(z, "temp")) as f:
                        v = int(f.read().strip())
                    if 0 < v < 150000:
                        pkg = round(v / 1000.0, 1)
                        src = "thermal_zone"
                        break
                except (OSError, ValueError):
                    continue
        except Exception:                 # noqa: BLE001
            pass
    return pkg, cores, src


def load_avg():
    """1/5/15 分钟负载."""
    try:
        with open("/proc/loadavg") as f:
            return [float(x) for x in f.read().split()[:3]]
    except (OSError, ValueError):
        return []


def mem_used_mb():
    """(已用 MB, 总 MB)."""
    try:
        tot = avail = 0
        with open("/proc/meminfo") as f:
            for ln in f:
                if ln.startswith("MemTotal:"):
                    tot = int(ln.split()[1]) // 1024
                elif ln.startswith("MemAvailable:"):
                    avail = int(ln.split()[1]) // 1024
        return (tot - avail, tot) if tot else (None, None)
    except (OSError, ValueError):
        return (None, None)


def display_name():
    """上报用的显示名: 优先读 /etc/imgtool-name.conf 的 NAME, 否则主机名."""
    try:
        with open(NAME_CONF) as f:
            for ln in f:
                if ln.startswith("NAME="):
                    v = ln.split("=", 1)[1].strip()
                    if v:
                        return v
    except OSError:
        pass
    return socket.gethostname()


def hashrate_of(text):
    ms = HR_RE.findall(text)
    if not ms:
        return None, ""
    val, unit = ms[-1]
    head = unit[0]
    # 单位倍率 (k/K=千 M=兆 G=吉 T=太 P=拍).
    # 原实现: 正则和倍率表都漏了 T —— 而 PRL 的算力正是 TH/s 级,
    # 结果 hashrate_hs 恒为 None, 面板"总算力"显示空白。
    mult = {"k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9,
            "T": 1e12, "P": 1e15}.get(head, 1)
    disp = val + (" " + head + "H/s" if len(unit) > 1 else "H/s")
    return float(val) * mult, disp


class LogShipper(object):
    """矿工日志增量读取 (首次取尾部 32KB, 之后只取新增).

    watch=False 时只按调用点取增量; 实时模式由 stream_loop() 用 0.2s 轮询驱动。
    """

    def __init__(self, path):
        self.path = path
        self.offset = None

    def lines(self):
        start, size, text = tail(self.path, 32 * 1024)
        if self.offset is None:
            self.offset = size
            return text
        if size < self.offset:
            self.offset = size          # 被截断/轮转 → 从头来
            return text
        if size == self.offset:
            return ""
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                data = f.read()
            self.offset = size
            return data.decode("utf-8", "replace")
        except OSError:
            return ""


class MultiShipper(object):
    """同时跟踪多个日志文件, 增量返回; 非首个文件加来源前缀.

    前缀只加在"非矿工日志"上 —— 矿工日志保持原样, 以免影响算力解析。
    """

    def __init__(self, main_path, extra_paths):
        self.main = LogShipper(main_path)
        self.extras = [(p, LogShipper(p)) for p in extra_paths]

    def lines(self):
        out = []
        chunk = self.main.lines()
        if chunk:
            out.append(chunk)
        for path, sh in self.extras:
            c = sh.lines()
            if not c:
                continue
            tag = os.path.basename(path).replace(".log", "")
            for ln in c.splitlines():
                if ln.strip():
                    out.append("[%s] %s" % (tag, ln))
        return ("\n".join(out) + "\n") if out else ""


def post_report(url, payload, timeout=8):
    """发一次上报; 返回 (ok, 响应 dict)."""
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url.rstrip("/") + "/report", data=body,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8") or "{}")
        # 收集端可能返回合法 JSON 但不是对象(null/[]/"str"); 不校验的话
        # 调用方 data.get("commands") 直接 AttributeError 打爆上报循环
        if not isinstance(data, dict):
            data = {}
        return True, data
    except (urllib.error.URLError, ValueError, OSError):
        return False, {}


def apply_reboot(cmd):
    """重启矿机 (刷完机让 grub 里的多卡内核参数生效).

    延迟几秒再重启, 好让本次 HTTP 响应先发回去 (否则收集端只会看到连接断开,
    不知道是"重启"还是"死机")。用独立会话脱离 systemd 服务, 免得被一起杀掉。
    """
    try:
        delay = int(cmd.get("delay") or 3)
    except (TypeError, ValueError):
        delay = 3
    delay = max(1, min(delay, 60))
    dbg("收到重启指令: %d 秒后重启 (让本次响应先发回收集端)" % delay)
    # setsid + 后台: 脱离当前进程组, 服务被 systemd 停掉也不影响
    subprocess.Popen(
        ["/bin/sh", "-c", "sleep %d; systemctl reboot || reboot" % delay],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True)


def apply_clear_penalty(cmd):
    """取消降频惩罚: 删掉 /etc/imgtool-oc-penalty 并重启矿工。

    看门狗每掉一次卡就往这个文件写 +50MHz(GLOBAL 全局 + GPU 每卡列表),
    start.sh 拼矿工参数时把它们减掉。面板点「取消降频惩罚」= 删文件 + 重启矿工,
    让超频回到用户设的基准值。

    之前 agent 压根没认 `clear_penalty` 这个指令类型(两个分发块都没有), 所以
    面板点了没反应、惩罚文件原地不动 —— 2026-12-26 实测 big 上 GLOBAL=100 一直没清掉。

    延迟重启的理由同 apply_reboot: 好让本次 HTTP 响应先发回收集端, 否则收集端
    只看到连接断开, 分不清是"重启"还是"死机"。
    """
    try:
        os.remove(PEN_FILE)
        dbg("已删除降频惩罚文件 %s" % PEN_FILE)
    except FileNotFoundError:
        dbg("降频惩罚文件本就不存在 (%s), 无需清除" % PEN_FILE)
    except OSError as e:
        dbg("删 %s 失败: %s" % (PEN_FILE, e))
        return
    try:
        delay = int(cmd.get("delay") or 3)
    except (TypeError, ValueError):
        delay = 3
    delay = max(1, min(delay, 60))
    svc = _miner_service()
    dbg("%d 秒后重启矿工 %s (超频回到基准, 不再扣惩罚)" % (delay, svc))
    subprocess.Popen(
        ["/bin/sh", "-c", "sleep %d; systemctl restart %s" % (delay, svc)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True)


def apply_shutdown(cmd):
    """关机 (供断电前使用)。

    与重启的区别: 关机后**不会再起来**, 用户要去拔 AC。而矿机电源(服务器电源/
    转接板)**没有 ATX 的 PS_ON 控制 —— 关机后 12V 仍然带电**, 所以必须确保
    数据真的落盘了再让用户拔电, 否则就是"硬拔电"。

    顺序 (重要):
      1. sync           —— 把页缓存刷到盘上
      2. 停矿工         —— 让它把日志/份额写完, 避免 CPU/GPU 还在写盘
      3. 再 sync
      4. poweroff       —— 卸载文件系统、停服务
    延迟几秒执行, 好让本次 HTTP 响应先发回收集端。
    """
    try:
        delay = int(cmd.get("delay") or 5)
    except (TypeError, ValueError):
        delay = 5
    delay = max(1, min(delay, 120))
    dbg("收到关机指令: %d 秒后关机 (先 sync + 停矿工, 再 poweroff)" % delay)
    script = (
        "sleep %d; "
        "sync; "
        # 矿工先停, 别在写盘时掉电; 服务名按机器探测(有的叫 miner 而非 imgtool-minerd)
        "systemctl stop %s 2>/dev/null; "
        "sync; "
        "sleep 1; "
        "systemctl poweroff || poweroff || shutdown -h now"
    ) % (delay, _miner_service())
    subprocess.Popen(["/bin/sh", "-c", script],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)


def run_commands(data):
    """执行收集端下发的指令 (超频/改名/重启/关机)."""
    for cmd in data.get("commands") or []:
        try:
            if cmd.get("type") == "oc":
                apply_oc(cmd)
            elif cmd.get("type") == "oc_live":
                apply_oc_live(cmd)
            elif cmd.get("type") == "rename":
                apply_rename(cmd)
            elif cmd.get("type") == "reboot":
                apply_reboot(cmd)
            elif cmd.get("type") == "shutdown":
                apply_shutdown(cmd)
            elif cmd.get("type") == "clear_penalty":
                apply_clear_penalty(cmd)
        except Exception as e:            # 单条指令失败不影响心跳
            dbg("指令执行失败: %s" % e)


_STALL = {"since": 0.0}


def check_stall(payload, now):
    """假活看门狗: 矿池连着但算力为 0 超过阈值 → 重启矿工.

    只在**矿池已连接**时判定 —— 池子挂了/断网时算力为 0 是正常的,
    那种情况重启矿工没用 (矿工自己会重连)。
    """
    if STALL_SECS <= 0:
        return
    hr = payload.get("hashrate_hs")
    api = miner_api()
    pool = api.get("pool") or {}
    connected = bool(pool.get("connected")) if isinstance(pool, dict) else False
    stalled = connected and (hr is None or hr <= 0)
    if not stalled:
        _STALL["since"] = 0.0
        return
    if _STALL["since"] == 0.0:
        _STALL["since"] = now
        dbg("算力为 0 且矿池已连接 → 开始计时 (超过 %ds 将重启矿工)"
            % STALL_SECS)
        return
    if now - _STALL["since"] >= STALL_SECS:
        dbg("矿工假活 %.0f 秒 (矿池已连但算力 0) → 重启矿工"
            % (now - _STALL["since"]))
        run(["systemctl", "restart", _miner_service()], timeout=30)
        _STALL["since"] = now


def stream_loop(shipper, url, tick=0.2, stat_every=5.0, stop_event=None):
    """实时模式: 高频只推日志增量, 低频带完整状态 (GPU/算力).

    日志一有新行就立刻上报, 目标机断电时收集端最多丢 0.2s 的内容。
    指令仍由带状态的整包回传 (低频, 避免每次都跑 nvidia-smi)。
    内核致命告警 (Xid/MCE/掉卡) 一出现立刻单独发一包, 不等 5s 周期。
    """
    last_stat = 0.0
    fails = 0
    kern = KernWatcher()
    snap = Snapshot(keep=30)
    while not (stop_event is not None and stop_event.is_set()):
        time.sleep(tick)
        chunk = shipper.lines()
        now = time.time()
        send_stat = (now - last_stat) >= stat_every
        # 内核告警: 每次 tick 扫一遍, 命中即刻上报
        alerts = kern.poll()
        if alerts:
            payload = {"name": display_name(), "ip": local_ip(),
                       "agent": "imgtool1", "agent_ver": AGENT_VERSION, "heartbeat": False,
                       "alerts": alerts, "snapshot": snap.data()}
            fatal = any(a.get("level") == "fatal" for a in alerts)
            if fatal and instant_alert_enabled():
                # 紧急: 立刻把最新日志 + 完整状态一起送出, 不等 5s 周期,
                # 让收集端第一时间拿到"死机前现场"。
                payload["log"] = shipper.lines()
                try:
                    _oc_pending_flush()
                    st = build_payload(shipper, log_chunk="")
                    for k in ("gpus", "hashrate_hs", "hashrate_str",
                              "cpu_temp", "cpu_cores", "load",
                              "mem_used_mb", "mem_total_mb", "oc"):
                        if k in st:
                            payload[k] = st[k]
                    snap.add(st.get("gpus"), st.get("hashrate_hs"),
                             st.get("cpu_temp"))
                    payload["snapshot"] = snap.data()
                    last_stat = time.time()
                except Exception as e:            # noqa: BLE001
                    dbg("紧急全量上报组装失败: %s" % e)
                dbg("致命告警 → 已瞬时全量上报: %s"
                    % ", ".join(a.get("kind", "?") for a in alerts))
            ok_a, _ = post_report(url, payload)
            if not ok_a:
                # 即时上报失败 → 回填队列, 留给下一个 stat 周期的 kern.drain() 重发
                kern.buf.extend(alerts)
        if not chunk and not send_stat:
            continue
        if send_stat:
            _oc_pending_flush()
            payload = build_payload(shipper, log_chunk=chunk)
            snap.add(payload.get("gpus"), payload.get("hashrate_hs"),
                     payload.get("cpu_temp"))
            try:
                check_stall(payload, now)
            except Exception as e:                 # noqa: BLE001
                dbg("check_stall 异常(跳过本轮停摆检测): %s" % e)
            payload["snapshot"] = snap.data()
            payload["alerts"] = kern.drain()
            last_stat = now
        else:
            payload = {"name": display_name(), "ip": local_ip(),
                       "agent": "imgtool1", "agent_ver": AGENT_VERSION, "log": chunk,
                       "miner_uptime_s": miner_uptime_s(),
                       "sys_uptime_s": sys_uptime_s(),
                       "heartbeat": False}
        ok, data = post_report(url, payload)
        if ok:
            if fails:
                dbg("上报已恢复")
            fails = 0
            if send_stat:
                try:
                    run_commands(data)
                except Exception as e:             # noqa: BLE001
                    # 单条指令出错不该拆掉整个上报循环
                    dbg("run_commands 异常(不影响后续上报): %s" % e)
        else:
            fails += 1
            if fails == 1 or fails % 50 == 0:
                dbg("上报失败 %d 次 (继续重试)" % fails)


def _gpu_patterns():
    """逐卡型号名 pattern (nvidia-smi 枚举序, 与 start.sh 的每卡列表同序).

    供 MODEL_* 折算: 面板每卡列表是位置的, start.sh 的 MODEL_* 是型号名的 ——
    下发时把「槽位值+当前卡型号」折成型号映射, 拔卡/换卡/挪序后仍按名给对档.
    剥掉 "NVIDIA GeForce " 前缀 ("RTX 5070 Ti" 已足够唯一匹配);
    取不到返回 None (调用方保留既有 MODEL_* 行不动).
    """
    out = run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
              timeout=15)
    pats = []
    for line in out.splitlines():
        n = line.strip()
        if not n:
            continue
        if n.startswith("NVIDIA GeForce "):
            n = n[len("NVIDIA GeForce "):]
        pats.append(n)
    return pats or None


def _model_map_value(list_str, patterns):
    """位置式每卡列表 + 卡序型号 pattern → "pat=val,..." 型号映射串.

    规则: 空槽不入映射 (=用全局基准值); 超出卡数的槽忽略;
    同型号多槽取值全同 → 折叠成一条; 取值不同 → 位置列表更准,
    返回 None (调用方删掉对应 MODEL_* 行, 位置式接管).
    """
    if not list_str or not patterns:
        return None
    seen = {}
    for i, part in enumerate(list_str.split(",")):
        part = part.strip()
        if not part or i >= len(patterns):
            continue
        pat = patterns[i]
        if pat in seen and seen[pat] != part:
            return None   # 同型号多槽取值不同 → 位置列表更准 (保每卡差异), 不折叠
        seen[pat] = part
    if len(set(seen.values())) <= 1:
        return None       # 全同(或单值) → 位置列表本就位置无关
    return ",".join("%s=%s" % (k, v) for k, v in seen.items())


def apply_oc(cmd):
    """超频指令: 校验 → 写覆盖文件 → 重启矿工生效.

    全部走矿工原生参数 (PeakMiner 原生支持单卡), 不再用 nvidia-smi。

    cmd: {"type":"oc",
          "core":"150", "mem":"810", "power":"300",        # 全局
          "core_mode":"offset|fixed|off",
          "mem_mode":"lock|offset|off",
          "power_mode":"limit|off",
          "gpu_core":"200,,100",   # 单卡覆盖 (逗号列表, 空槽=用全局)
          "gpu_mem":"", "gpu_power":""}

    写入语义: 合并保留 (下发 10 键覆盖, MODEL_*/DEV_MODE 等未知键保留);
    每卡列表同时折算成 MODEL_* 型号映射 (_gpu_patterns/_model_map_value),
    拔卡/换卡/挪序后 start.sh 仍按型号名匹配给对档.
    """
    ints = ("core", "mem", "power", "cap")
    vals = {}
    for key in ints:
        v = str(cmd.get(key, "") or "").strip()
        if v and not INT_RE.match(v):
            raise ValueError("%s 须为整数 (MHz/W, 核心偏移可为负): %r"
                             % (key, v))
        vals[key] = v

    def _list(key):
        """单卡列表: 逗号分隔, 每槽可空 (空=用全局)."""
        raw = str(cmd.get(key, "") or "").strip()
        if not raw:
            return ""
        for part in raw.split(","):
            part = part.strip()
            if part and not INT_RE.match(part):
                raise ValueError("%s 的每卡值须为整数: %r" % (key, part))
        return ",".join(p.strip() for p in raw.split(","))

    gpu_core, gpu_mem, gpu_power, gpu_cap = (_list("gpu_core"), _list("gpu_mem"),
                                    _list("gpu_power"), _list("gpu_cap"))

    def _mode(key, allowed, default):
        v = str(cmd.get(key, "") or "").strip().lower()
        return v if v in allowed else default

    # ---- 合并保留式写入: 先读现有 conf (MODEL_*/DEV_MODE 等未知键保留),
    #      再叠上本次下发的 10 键; MODEL_* 按本次每卡列表+当前卡型号重建 ----
    old = {}
    try:
        with open(OC_CONF) as f:
            for l in f:
                l = l.strip()
                if l and not l.startswith("#") and "=" in l:
                    k, v = l.split("=", 1)
                    old[k.strip()] = v.strip()
    except OSError:
        pass
    new = dict(old)
    new.update({
        "CORE": vals["core"], "MEM": vals["mem"], "POWER": vals["power"],
        "CORE_MODE": _mode("core_mode", ("offset", "fixed", "off"), "offset"),
        "MEM_MODE": _mode("mem_mode", ("lock", "offset", "off"), "lock"),
        "POWER_MODE": _mode("power_mode", ("limit", "off"), "limit"),
        "GPU_CORE": gpu_core, "GPU_MEM": gpu_mem, "GPU_POWER": gpu_power,
        "CAP": vals["cap"], "GPU_CAP": gpu_cap,
    })
    # MODEL_* = 每卡列表的型号名版 (start.sh _model_pick 按名匹配, 免疫拔卡/换卡/挪序).
    # 空列表或值全同 → 位置列表已位置无关 → 删掉该 MODEL_* 行;
    # 取不到型号名 (nvidia-smi 挂) → 保留旧 MODEL_* 行不动.
    pats = _gpu_patterns()
    if pats is None and (gpu_core or gpu_mem or gpu_power or gpu_cap):
        dbg("MODEL_* 折算: 取不到显卡型号名, 保留既有 MODEL_* 行")
    for key, lst in (("CORE", gpu_core), ("MEM", gpu_mem),
                     ("POWER", gpu_power), ("CAP", gpu_cap)):
        if pats is None:
            continue
        mm = _model_map_value(lst, pats)
        mk = "MODEL_" + key
        if mm is None:
            new.pop(mk, None)
        else:
            new[mk] = mm
    order = ["CORE", "MEM", "POWER", "CORE_MODE", "MEM_MODE", "POWER_MODE",
             "GPU_CORE", "GPU_MEM", "GPU_POWER", "CAP", "GPU_CAP",
             "MODEL_CORE", "MODEL_MEM", "MODEL_POWER", "MODEL_CAP"]
    keys = ([k for k in order if k in new]
            + [k for k in new if k not in order])
    content = "".join("%s=%s\n" % (k, new[k]) for k in keys)
    tmp = OC_CONF + ".new"
    with open(tmp, "w") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())   # 矿机频繁硬断电: 不 fsync 的 rename 掉电可能留 0 字节配置
    os.replace(tmp, OC_CONF)
    if not any(vals.values()) and not (gpu_core or gpu_mem or gpu_power or gpu_cap):
        return
    # 交给 start.sh 展开成矿工原生参数 → 重启矿工生效
    if run_ok(["systemctl", "restart", _miner_service()], timeout=30):
        dbg("超频已下发 (含单卡覆盖/上限), 矿工已重启生效")
    else:
        dbg("矿工重启失败 (参数已持久化, 下次开机生效)")


def _sm_clock(idx):
    """当前 SM 实跑频率 (MHz), 取不到返回 None."""
    try:
        out = run(["nvidia-smi", "--query-gpu=clocks.sm",
                   "--format=csv,noheader,nounits", "-i", str(idx)], timeout=8)
        return int(str(out).strip().splitlines()[0].strip())
    except Exception:                                # noqa: BLE001
        return None


def _core_offset(idx):
    """矿工当前生效的核心偏移 (从运行中矿工 cmdline 的 --gpu-core 列表取第 idx 项)。"""
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as f:
                raw = f.read().decode("utf-8", "replace")
        except OSError:
            continue
        if "--gpu-core" not in raw:
            continue
        args = [a for a in raw.split("\x00") if a]
        for i, a in enumerate(args):
            if a == "--gpu-core" and i + 1 < len(args):
                parts = [p.strip() for p in args[i + 1].split(",")]
                if idx < len(parts) and parts[idx]:
                    try:
                        return int(parts[idx])
                    except ValueError:
                        return None
                return None
    return None


BASE_FILE = "/run/imgtool-oc-base.json"


def _gpu_uuid(idx):
    out = run(["nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader", "-i", str(idx)])
    return out.strip().splitlines()[0].strip() if out else ""


def _gpu_cap(idx):
    """矿工当前生效的核心上限 (--gpu-lcore 列表第 idx 项), 无则 None。"""
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as f:
                raw = f.read().decode("utf-8", "replace")
        except OSError:
            continue
        if "--gpu-lcore" not in raw:
            continue
        args = [a for a in raw.split("\x00") if a]
        for i, a in enumerate(args):
            if a == "--gpu-lcore" and i + 1 < len(args):
                parts = [p.strip() for p in args[i + 1].split(",")]
                if idx < len(parts) and parts[idx]:
                    try:
                        return int(parts[idx])
                    except ValueError:
                        return None
                return None
    return None


def _base_clock(idx):
    """GPU 的 boost 基准 = 偏移的零点 (lock = base + 偏移)。

    **必须持久化缓存**: 若每次拿「当前频率 − 矿工偏移」现算, 热改后当前频率已经是
    被锁过的值, 再算就会叠加上涨 (实测: 同一个「偏移400→425」连点两次, 时钟
    2842→2867→2882)。首次算出后落盘, 之后一直用同一基准 → 重复点结果不变。
    """
    d = {}
    try:
        with open(BASE_FILE) as f:
            d = json.load(f)
    except Exception:                                # noqa: BLE001
        pass
    u = _gpu_uuid(idx) or ("idx%d" % idx)
    # 缓存值必须是合理整数; 损坏(截断 JSON/字符串/负数)一律当 miss 重算,
    # 否则 base+偏移 会折算出错误定频(叠加上涨那类 bug 复现)
    cached = d.get(u)
    if isinstance(cached, int) and not isinstance(cached, bool) and 800 <= cached <= 4000:
        return cached
    cur = _sm_clock(idx)
    old = _core_offset(idx)
    if cur and old is not None:
        b = cur - old
        if 800 <= b <= 4000:
            d[u] = b
            # 原子写 + fsync: 矿机频繁硬断电, 直接 open("w") 留下截断 JSON 会污染缓存
            try:
                tmp = BASE_FILE + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(d, f)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, BASE_FILE)
            except Exception:                        # noqa: BLE001
                pass
            return b
    return None


_PEAK_API_CACHE = {"t": 0.0, "v": None}


def _peak_api():
    """从运行中矿工的 cmdline 解析 (base_url, api_key), 5s 缓存; 无 --api-port 返回 None.

    缓存原因: miner_api/read_oc/gpu_list 每个上报 tick (~0.2s) 都会调, /proc 扫描
    不便宜; port/key 在矿工运行期间不变, 5s 陈旧无感。
    """
    _now = time.time()
    if _now - _PEAK_API_CACHE["t"] < 5:
        return _PEAK_API_CACHE["v"]
    port = key = None
    try:
        _pids = os.listdir("/proc")
    except OSError:                      # Windows/测试环境无 /proc
        _pids = []
    for pid in _pids:
        if not pid.isdigit():
            continue
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as f:
                raw = f.read().decode("utf-8", "replace")
        except OSError:
            continue
        if "--api-port" not in raw:
            continue
        args = [a for a in raw.split("\x00") if a]
        for i, a in enumerate(args):
            if a == "--api-port" and i + 1 < len(args):
                port = args[i + 1].strip().split(":")[-1]
            elif a == "--api-key" and i + 1 < len(args):
                key = args[i + 1]
        if port:
            break
    result = ("http://127.0.0.1:%s" % port, key or "") if port else None
    _PEAK_API_CACHE["t"] = _now
    _PEAK_API_CACHE["v"] = result
    return result


def _api_json(base, key, method, path, body=None, timeout=8):
    req = urllib.request.Request(
        base + path,
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        method=method)
    req.add_header("Content-Type", "application/json")
    if key:
        req.add_header("X-API-Key", key)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        txt = r.read().decode("utf-8", "replace")
    return json.loads(txt) if txt.strip() else None


def _oc_profiles(api):
    """GET /control/oc → {gpu_id: entry}; None = API 不可用 (矿工没开 --api-control)."""
    try:
        lst = _api_json(api[0], api[1], "GET", "/control/oc")
    except Exception:                                # noqa: BLE001
        return None
    if not isinstance(lst, list):
        return None
    out = {}
    for e in lst:
        if isinstance(e, dict) and isinstance(e.get("id"), int):
            out[e["id"]] = e
    return out or None


_OC_PENDING = []   # [(deadline_ts, api, idx, item)] — 限频热改排队, 到点由主循环重放


def _oc_pending_flush():
    """限频队列重放: 主循环每 tick 调一次 (空列表时零成本).

    GET 当前 profile → 合并排队 item → PUT; 又撞限频就按 Retry-After 重排;
    卡已不在 API 列表 → 丢弃。队列是内存态 (agent 重启丢未重放项, 可接受)。
    """
    global _OC_PENDING
    if not _OC_PENDING:
        return
    now = time.time()
    still = []
    for dl, api, idx, item in _OC_PENDING:
        if now < dl:
            still.append((dl, api, idx, item))
            continue
        ent = "MISSING"
        try:
            lst = _api_json(api[0], api[1], "GET", "/control/oc", timeout=8)
            ent = next((e for e in (lst or [])
                        if isinstance(e, dict) and e.get("id") == idx), None)
        except Exception:                          # noqa: BLE001
            ent = None                             # GET 失败 → 稍后再试
        if ent == "MISSING":
            dbg("GPU%d 已不在 API 列表, 丢弃排队热改" % idx)
            continue
        if ent is None:
            still.append((now + 37, api, idx, item))
            continue
        prof = {k: v for k, v in (ent.get("profile") or {}).items()
                if v is not None}
        for k, pk in (("core", "core"), ("cap", "lcore"),
                      ("mem", "lmem"), ("power", "power")):
            if item.get(k) is not None:
                prof[pk] = int(item[k])
        try:
            r = _api_json(api[0], api[1], "PUT", "/control/oc/%d" % idx,
                          prof, timeout=10)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                ra = ""
                try:
                    ra = str(e.headers.get("Retry-After") or "")
                except Exception:                  # noqa: BLE001
                    pass
                m = re.search(r"\d+", ra)
                r = {"error": "try again in %s s" % (m.group(0) if m else 36)}
            else:
                r = {"error": str(e)}
        except Exception as e:                     # noqa: BLE001
            r = {"error": str(e)}
        if isinstance(r, dict) and "applied" in r:
            dbg("GPU%d 延迟热改 → %s (source=%s)" % (
                idx, ", ".join(r.get("applied") or []), r.get("source")))
            continue
        err = str((r or {}).get("error", ""))
        m = re.search(r"(\d+)\s*s", err)
        if err and m:
            still.append((now + int(m.group(1)) + 1, api, idx, item))
        else:
            dbg("GPU%d 延迟热改失败 %r" % (idx, r))
    _OC_PENDING = still


def apply_oc_live(cmd):
    """热改单卡超频 (不重启矿工): peakminer API 优先, nvidia-smi 兜底.

    cmd: {"type":"oc_live","items":[{"i":0,"cap":2700,"mem":810,"power":250}]}

    ① API 路 (start.sh 带 --api-control oc): GET /control/oc 取每卡当前 profile
       → 合并 item → PUT 回**完整** profile (剥 null)。矿工自己用与 CLI 同一套
       引擎生效 (source→"api") —— 单卡、不重启、不被写回、偏移走曲线。
       **写入限频 ~35s: 撞限频不再就地 sleep (会把上报循环卡断 → 面板整机
       离线一分钟, 12-26 实测), 而是入 _OC_PENDING 队列, 主循环到点重放
       (_oc_pending_flush), 遥测不断流。**
       注意: API profile 只活到下次矿工重启 (持久化走 apply_oc 下断路)。
    ② nvidia-smi 兜底 (老矿工没开 --api-control, 404): 无偏移接口, core 偏移
       折算定频 lock = boost基准 + 偏移, 再与生效上限取小; 不能拿偏移当定频
       (旧 bug 锁死 400MHz)。
    """
    ok = 0
    api = _peak_api()
    profiles = None
    oc_ok = False
    if api:
        try:
            lst = _api_json(api[0], api[1], "GET", "/control/oc", timeout=8)
            profiles = {}
            for e in (lst or []):
                if isinstance(e, dict) and isinstance(e.get("id"), int):
                    profiles[e["id"]] = e
            oc_ok = bool(profiles)
        except urllib.error.HTTPError as e:
            oc_ok = e.code != 404      # 404=老矿工没 control; 429/断连=排队
        except Exception:                          # noqa: BLE001
            oc_ok = False
    if profiles:
        dbg("OC 热改 → peakminer API (%s, %d 卡)" % (api[0], len(profiles)))
    for it in (cmd.get("items") or []):
        try:
            idx = int(it.get("i"))
        except (TypeError, ValueError):
            continue

        def _i(v):
            try:
                return int(v)
            except (TypeError, ValueError):
                return None

        raw_core, raw_cap = it.get("core"), it.get("cap")
        core = _i(raw_core) if raw_core is not None else None
        cap = _i(raw_cap) if raw_cap is not None else None
        mem = _i(it.get("mem")) if it.get("mem") is not None else None
        power = _i(it.get("power")) if it.get("power") is not None else None
        # 非法值要跳过**该卡**而不是中断整批: 一条坏 item 不该让其余 GPU 全部被跳过
        if raw_core is not None and core is None:
            dbg("GPU%d 偏移值非法 %r, 跳过该卡" % (idx, raw_core))
            continue
        if raw_cap is not None and cap is None:
            dbg("GPU%d 上限值非法 %r, 跳过该卡" % (idx, raw_cap))
            continue
        # ---- ① peakminer API: 合并后全量 PUT; 限频 → 延迟队列 ----
        if oc_ok:
            qitem = {"core": core, "cap": cap, "mem": mem, "power": power}
            if profiles and idx in profiles:
                prof = {k: v for k, v in
                        (profiles[idx].get("profile") or {}).items()
                        if v is not None}
                touched = False
                if core is not None:
                    prof["core"] = core
                    touched = True
                if cap is not None:
                    prof["lcore"] = cap
                    touched = True
                if mem is not None:
                    prof["lmem"] = mem
                    touched = True
                if power is not None:
                    prof["power"] = power
                    touched = True
                if touched:
                    try:
                        r = _api_json(api[0], api[1], "PUT",
                                      "/control/oc/%d" % idx, prof, timeout=10)
                    except urllib.error.HTTPError as e:
                        if e.code == 429:
                            ra = ""
                            try:
                                ra = str(e.headers.get("Retry-After") or "")
                            except Exception:      # noqa: BLE001
                                pass
                            mm = re.search(r"\d+", ra)
                            wait = int(mm.group(0)) if mm else 36
                            _OC_PENDING.append(
                                (time.time() + wait + 1, api, idx, qitem))
                            dbg("GPU%d API 限频, 排队 ~%ds 后重试" % (idx, wait + 1))
                            continue
                        r = {"error": str(e)}
                    except Exception as e:         # noqa: BLE001
                        r = {"error": str(e)}
                    if isinstance(r, dict) and "applied" in r:
                        dbg("GPU%d API 热改 → %s (source=%s)" % (
                            idx, ", ".join(r.get("applied") or []),
                            r.get("source")))
                        ok += 1
                        continue
                    err = str((r or {}).get("error", ""))
                    mm = re.search(r"(\d+)\s*s", err)
                    if err and mm:
                        _OC_PENDING.append(
                            (time.time() + int(mm.group(1)) + 1, api, idx, qitem))
                        dbg("GPU%d API 限频, 排队 ~%ds 后重试"
                            % (idx, int(mm.group(1)) + 1))
                        continue
                    dbg("GPU%d API 热改失败 %r → nvidia-smi 兜底" % (idx, r))
            else:
                # 读 profile 也被限频/断连 → 排队 (别走 nvidia-smi: 照样被写回)
                _OC_PENDING.append((time.time() + 37, api, idx, qitem))
                dbg("GPU%d API 读限频, 排队 ~37s 后重试" % idx)
                continue
        # ---- ② nvidia-smi 兜底 (原逻辑) ----
        lock = None
        if core is not None:
            base = _base_clock(idx)
            if base:
                lock = base + core
            else:
                dbg("GPU%d 偏移热改取不到基准, 该卡跳过" % idx)
        # 上限: 命令给了就用新的; 只改偏移时也要拿配置里的上限来钳, 保证永不越限
        eff_cap = cap if raw_cap is not None else (_gpu_cap(idx) if core is not None else None)
        if eff_cap is not None:
            lock = eff_cap if lock is None else min(lock, eff_cap)
        if core is not None and lock is not None:
            dbg("GPU%d 偏移%d → 定频%d%s" % (
                idx, core, lock,
                "" if eff_cap is None else " (上限%d钳制)" % eff_cap))
        if lock is not None:
            if lock <= 0:
                dbg("GPU%d 折算出非法定频 %r, 跳过" % (idx, lock))
            elif run_ok(["nvidia-smi", "-i", str(idx), "-lgc", str(lock)]):
                ok += 1
            else:
                dbg("GPU%d -lgc %s 失败" % (idx, lock))
        if mem is not None:
            if not run_ok(["nvidia-smi", "-i", str(idx), "-lmc", str(mem)]):
                dbg("GPU%d -lmc %s 失败" % (idx, mem))
        if power is not None:
            if not run_ok(["nvidia-smi", "-i", str(idx), "-pl", str(power)]):
                dbg("GPU%d -pl %s 失败" % (idx, power))
    dbg("热改超频完成 (%d 项)" % ok)


def apply_rename(cmd):
    """改名指令: 同时改 主机名 / 矿池 worker 名 / 上报显示名, 并持久化.

    cmd: {"type":"rename", "name":"<矿机7>",
          "host": True/False, "worker": True/False}
    三处可独立开关 (ABC 都能单独改)。
    """
    name = str(cmd.get("name") or "").strip()
    if not name or not HOSTNAME_RE.match(name):
        raise ValueError("非法名字 (限 1-63 位: 字母数字和 - _ .): %r" % name)
    do_host = bool(cmd.get("host", True))
    do_worker = bool(cmd.get("worker", True))

    # 统一写到 /etc/imgtool-name.conf, 三个使用方都读它
    lines = ["NAME=%s" % name,
             "HOST=%s" % ("1" if do_host else "0"),
             "WORKER=%s" % ("1" if do_worker else "0")]
    tmp = NAME_CONF + ".new"
    try:
        with open(tmp, "w") as f:
            f.write("\n".join(lines) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, NAME_CONF)
    except OSError as e:
        dbg("写 %s 失败: %s" % (NAME_CONF, e))

    # B) 改真实主机名
    if do_host:
        try:
            run(["hostnamectl", "set-hostname", name], timeout=10)
            dbg("主机名已改为 %s" % name)
        except Exception as e:                    # noqa: BLE001
            dbg("改主机名失败: %s" % e)
        try:                                      # /etc/hosts 的 127.0.1.1
            p = "/etc/hosts"
            with open(p) as f:
                txt = f.read()
            out = []
            for ln in txt.splitlines():
                # 整词匹配: 用 startswith("127.0.1.1") 会误伤 127.0.1.10/127.0.1.11
                # 这类行, 把它们也改写成 127.0.1.1 丢掉原主机条目
                out.append("127.0.1.1\t" + name
                           if ln.split()[:1] == ["127.0.1.1"] else ln)
            with open(p + ".new", "w") as f:
                f.write("\n".join(out) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(p + ".new", p)
        except OSError:
            pass

    # C) 改矿池 worker 名 -> 重启矿工 (start.sh 从 NAME_CONF 读 WORKER)
    if do_worker:
        try:
            run(["systemctl", "restart", _miner_service()], timeout=20)
            dbg("矿工已重启 (worker 名生效)")
        except Exception as e:                    # noqa: BLE001
            dbg("重启矿工失败: %s" % e)



PEN_FILE = os.environ.get("IMGTOOL_OC_PENALTY", "/etc/imgtool-oc-penalty")


def _read_penalty():
    """掉卡自动降频惩罚 (看门狗写 /etc/imgtool-oc-penalty, 每次掉卡 +50MHz)。

    GLOBAL = 全局核心再降多少; GPU = 单卡列表 (第 N 槽 = 第 N 张卡)。
    start.sh 拼矿工参数时把它们从超频偏移/定频里减掉; 这里只读取上报
    供监控面板展示, 不影响挖矿。文件缺失 = 无惩罚 (0/"")。
    """
    out = {"penalty_global": 0, "penalty_gpu": ""}
    try:
        with open(PEN_FILE) as f:
            for ln in f:
                k, _, v = ln.partition("=")
                k, v = k.strip().upper(), v.strip()
                if k == "GLOBAL":
                    out["penalty_global"] = int(v) if v.isdigit() else 0
                elif k == "GPU":
                    out["penalty_gpu"] = v
    except OSError:
        pass
    return out


def _read_oc_base():
    """回读矿机当前生效的超频参数 (供监控软件展示).

    优先级: 运行中矿工的命令行 (最准) > /etc/imgtool-oc.conf > start.sh 烘焙值。
    返回 {"core","mem","power","core_mode","mem_mode","power_mode",
          "gpu_core","gpu_mem","gpu_power","source",
          "penalty_global","penalty_gpu"}  ← 惩罚两键恒在 (无惩罚=0/"")。
    """
    out = {"core": "", "mem": "", "power": "",
           "core_mode": "offset", "mem_mode": "lock", "power_mode": "limit",
           "gpu_core": "", "gpu_mem": "", "gpu_power": "",
           "cap": "", "gpu_cap": "", "source": ""}
    out.update(_read_penalty())   # 掉卡降频惩罚: 与 OC 来源无关, 三条路径都带上

    def _conf(path):
        """读 KEY=VALUE 配置; 值剥掉成对引号 (烘焙值是 shell 赋值 OC_CORE='150')。

        不剥引号的话: 空值 '' 读成两个引号字符, 会被当成"已设置"上报成 "''"。
        """
        try:
            with open(path) as f:
                txt = f.read()
        except OSError:
            return None
        got = {}
        for ln in txt.splitlines():
            if "=" in ln:
                k, _, v = ln.partition("=")
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                    v = v[1:-1].strip()
                got[k.strip().upper()] = v
        return got

    # 0) 生效记录 (start.sh 落的**无歧义**记录, 优先级最高)。
    #    矿工命令行的 --gpu-core/--gpu-lcore 是双义的(偏移 vs 上限/定频), 靠猜语义
    #    出过事故(偏移被上限顶掉、卡被锁死在 400MHz)。start.sh 是唯一知道语义的
    #    地方, 它把结论写死在这里; 命令行只作老版本的兜底。
    got = _conf("/run/imgtool-oc-effective.conf")
    if got and (got.get("CORE_OFFSET") or got.get("CORE_LOCK") or got.get("CAP")
                or got.get("MEM") or got.get("POWER")):
        _off = got.get("CORE_OFFSET", "")
        _lock = got.get("CORE_LOCK", "")
        # core 字段: 偏移模式放偏移; 定频模式放锁定频率(配 core_mode=fixed,
        # 监控端据此把它归到「上限」列、「偏移」列留空)
        out["core"], out["core_mode"] = ((_off, "offset") if _off
                                        else (_lock, "fixed"))
        out["cap"] = got.get("CAP", "")
        out["mem"] = got.get("MEM", "")
        out["mem_mode"] = got.get("MEM_MODE", "lock") or "lock"
        out["power"] = got.get("POWER", "")
        out["power_mode"] = got.get("POWER_MODE", "limit") or "limit"
        out["source"] = "生效记录(start.sh)"
        return out

    # 标志名 → 字段 + 模式 (--gpu-core/--gpu-lcore 双义, 单独消歧)
    FLAGS = {
        "--gpu-mem": ("mem", "offset"), "--gpu-lmem": ("mem", "lock"),
        "--gpu-power": ("power", "limit"),
    }

    # 1) 运行中矿工命令行 (真实生效值) —— 只收集、不短路返回。
    #    旧代码解析不出值也照样 return「运行中矿工」+全空, 把下面的 oc.conf
    #    真值全屏蔽掉。<矿机9> 就是这样: 它的 OC 由 start.sh 启动后按 oc.conf
    #    用 NVML 应用, cmdline 里只有 --gpu-lmem0 810 这种编号标志 ——
    #    substring 门被 "--gpu-lmem" ⊂ "--gpu-lmem0" 误触发, 解析循环又只认
    #    不带编号的 FLAGS 键, 于是空手返回, 单卡对话框无预填。
    #    (2026-12-27 修)
    cmd_hit = False
    try:
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open("/proc/%s/cmdline" % pid, "rb") as f:
                    raw = f.read().decode("utf-8", "replace")
            except OSError:
                continue
            # 含任一已知 OC 标志的进程都要认: 只带功耗限制(--gpu-power, 核心/显存 off)
            # 的矿工以前被 continue 跳过, 于是最准的 cmdline 来源失效、回退到烘焙值
            if not any(t in raw for t in ("--gpu-core", "--gpu-lmem",
                                          "--gpu-lcore", "--gpu-mem",
                                          "--gpu-power")):
                continue
            args = [a for a in raw.split("\x00") if a]
            core_v = lcore_v = None
            num = {}
            for i, a in enumerate(args):
                if i + 1 >= len(args):
                    break
                if a == "--gpu-core":
                    core_v = args[i + 1]
                elif a == "--gpu-lcore":
                    lcore_v = args[i + 1]
                else:
                    spec = FLAGS.get(a)
                    if spec:
                        field, mode = spec
                        out[field] = args[i + 1]
                        out[field + "_mode"] = mode
                        cmd_hit = True
                        continue
                    m = re.match(r"--gpu-(core|lcore|mem|lmem|power)(\d+)$", a)
                    if m:
                        # 编号单卡形式 (--gpu-lmem0 810): 落进 gpu_* 列表对应槽位
                        kind, gi = m.group(1), int(m.group(2))
                        key = {"core": "gpu_core", "lcore": "gpu_cap",
                               "mem": "gpu_mem", "lmem": "gpu_mem",
                               "power": "gpu_power"}[kind]
                        lst = num.setdefault(key, [])
                        while len(lst) <= gi:
                            lst.append("")
                        lst[gi] = args[i + 1].strip()
                        cmd_hit = True
            # --gpu-lcore 双义 (start.sh 展开规则): offset+CAP 时同时发
            # --gpu-core <偏移> 和 --gpu-lcore <上限>; fixed 时只发 --gpu-lcore。
            # --gpu-lcore 恒为「上限/锁定频率」→ 只写 cap, 永不写 core(偏移字段)。
            if core_v is not None:
                out["core"], out["core_mode"] = core_v, "offset"
                cmd_hit = True
            if lcore_v is not None:
                out["cap"] = lcore_v
                cmd_hit = True
            for key, lst in num.items():
                if any(lst):
                    out[key] = ",".join(lst)
            if cmd_hit:
                break    # 第一个认出 OC 标志的矿工进程就是它(同旧逻辑)
    except OSError:
        pass

    # 2) 覆盖文件 / 镜像烘焙值 —— 收进 conf, 最后与 cmdline 按字段合并。
    #    门槛修正(2026-12-27): 全局 CORE/MEM/POWER 或单卡 GPU_CORE/GPU_MEM/
    #    GPU_POWER/CAP/GPU_CAP 任一有值都算「配了」。旧门槛只看全局三项 ——
    #    <矿机9> 这种「全局全空、只配单卡槽位」(GPU_CORE=400,,400,400) 的机器
    #    被判成没配置, 整份 oc.conf 被跳过 (单卡无预填的根因之二)。
    conf = {}
    conf_src = ""
    for path, src_name in ((OC_CONF, "覆盖文件"),
                           ("/opt/miner/start.sh", "镜像烘焙值"),
                           ("/opt/miner/peakminer/start.sh", "镜像烘焙值")):
        got = _conf(path)
        if not got:
            continue
        pre = "" if src_name == "覆盖文件" else "OC_"
        if not any(got.get(pre + k) for k in
                   ("CORE", "MEM", "POWER", "GPU_CORE", "GPU_MEM",
                    "GPU_POWER", "CAP", "GPU_CAP")):
            continue
        conf["core"] = got.get(pre + "CORE", "")
        conf["mem"] = got.get(pre + "MEM", "")
        conf["power"] = got.get(pre + "POWER", "")
        if src_name == "覆盖文件":
            conf["core_mode"] = got.get("CORE_MODE", "offset") or "offset"
            conf["mem_mode"] = got.get("MEM_MODE", "lock") or "lock"
            conf["power_mode"] = got.get("POWER_MODE", "limit") or "limit"
            conf["gpu_core"] = got.get("GPU_CORE", "")
            conf["gpu_mem"] = got.get("GPU_MEM", "")
            conf["gpu_power"] = got.get("GPU_POWER", "")
            # CAP/GPU_CAP 之前从没回读过 → 监控「上限」列恒空。
            # start.sh 在 CORE_MODE=fixed 时忽略 CAP, 那种情况下不显示。
            if conf["core_mode"] != "fixed":
                conf["cap"] = got.get("CAP", "")
                conf["gpu_cap"] = got.get("GPU_CAP", "")
        conf_src = src_name
        break

    # 3) 合并: cmdline(实际在跑)优先, 空字段用 conf 补; source 拼来源。
    #    gpu_* 是「每卡逗号列表」→ 必须按槽位合并, 不能整串取舍: cmdline 的
    #    --gpu-lmem0 810 只占槽0, 整串取舍会把 conf 的 GPU_MEM=810,810,810,810
    #    截成 "810" → 单卡对话框显存列 1-3 号卡显示为空 (2026-12-27 实测:
    #    用户设了 810x4, 重开对话框只剩槽0 —— 「设置完 != 再次打开显示」)。
    _LIST_KEYS = ("gpu_core", "gpu_mem", "gpu_power", "gpu_cap")
    for k in _LIST_KEYS:
        cv = (out.get(k) or "").strip()
        nv = (conf.get(k) or "").strip()
        if not nv:
            continue
        cl = [x.strip() for x in cv.split(",")] if cv else []
        nl = [x.strip() for x in nv.split(",")] if nv else []
        merged = []
        for i in range(max(len(cl), len(nl))):
            a = cl[i] if i < len(cl) else ""
            b = nl[i] if i < len(nl) else ""
            merged.append(a or b)      # cmdline 槽位优先, 空槽用 conf 补
        while merged and not merged[-1]:
            merged.pop()               # 尾部空槽不保留(与面板 _trim 同口径)
        out[k] = ",".join(merged)
    _MODE_DEFAULT = {"core_mode": "offset", "mem_mode": "lock",
                     "power_mode": "limit"}
    for k, v in conf.items():
        if k in _LIST_KEYS or not v:
            continue
        cur = out.get(k)
        if not cur or (k in _MODE_DEFAULT and cur == _MODE_DEFAULT[k]):
            out[k] = v
    if cmd_hit and conf_src:
        out["source"] = "运行中矿工+" + conf_src
    elif cmd_hit:
        out["source"] = "运行中矿工"
    elif conf_src:
        out["source"] = conf_src
    return out


def read_oc():
    """回读 OC = _read_oc_base() + peakminer API 运行时 profile 叠加.

    开了 --api-control oc 时 GET /control/oc 给出每卡实时 profile (含 API 热改的值)
    → 叠加到 gpu_* 列表, 面板数字跟着按钮走; source 加 "+peakminer-API" 后缀。
    API 不可用时完全走老路 (生效记录 > cmdline > conf > 烘焙值)。
    """
    out = _read_oc_base()
    try:
        api = _peak_api()
        profiles = _oc_profiles(api) if api else None
    except Exception:                                # noqa: BLE001
        profiles = None
    if profiles:
        ids = sorted(profiles)

        def _pv(i, k):
            v = (profiles[i].get("profile") or {}).get(k)
            return "" if v is None else str(v)

        out["gpu_core"] = ",".join(_pv(i, "core") for i in ids)
        out["gpu_mem"] = ",".join(_pv(i, "lmem") for i in ids)
        out["gpu_cap"] = ",".join(_pv(i, "lcore") for i in ids)
        out["gpu_power"] = ",".join(_pv(i, "power") for i in ids)
        out["source"] = (out.get("source") or "") + "+peakminer-API"
    return out



def build_payload(shipper, log_chunk=None):
    if log_chunk is None:
        log_chunk = shipper.lines()
    # 总算力: 优先 = 单卡实时算力求和 (矿工 API 经 gpu_list 注入, 最准);
    # API 拿不到才回落日志解析 —— 否则换矿工/日志停更后, 面板算力标签会永远
    # 冻结在旧矿工最后一行 (2026-12-04 <矿机10> 实测踩坑)。
    _gl = gpu_list()
    _sum = 0.0
    for _g in _gl:
        try:
            _sum += float(_g.get("hashrate") or 0)
        except (TypeError, ValueError):
            pass
    if _sum > 0:
        hs, disp = _sum, _hs(_sum)
    else:
        hs, disp = hashrate_of(tail(LOG_FILE, 16 * 1024)[2])
    cpu, cores, csrc = cpu_temp()
    used, tot = mem_used_mb()
    return {
        "name": display_name(),                 # A) 界面显示名 (改名后即时生效)
        "hostname": socket.gethostname(),       # 真实主机名 (备查)
        "ip": local_ip(),
        "agent": "imgtool1", "agent_ver": AGENT_VERSION,
        # 运行时长: 收集端靠"变小"来判断发生了一次重启
        # (矿工被看门狗周期性重启时, 算力秒级恢复, 光看遥测永远正常)
        "miner_uptime_s": miner_uptime_s(),
        "sys_uptime_s": sys_uptime_s(),
        "driver": driver_state(),      # 驱动/显卡就绪状态 (没在挖时用来说明原因)
        "gpus": _gl,
        "miner": miner_software(),   # 矿工软件+版本 (监控软件展示列)
        "hashrate_hs": hs,
        "hashrate_str": disp,
        # CPU / 内存 / 负载 (宕机排查用: CPU 过热/内存耗尽也是死机常见原因)
        "cpu_temp": cpu,
        "cpu_cores": cores,
        "cpu_temp_src": csrc,
        "load": load_avg(),
        "mem_used_mb": used,
        "mem_total_mb": tot,
        "oc": read_oc(),            # 当前生效的超频参数 (监控软件展示)
        "log": log_chunk,
    }


def report_once(shipper):
    url = server_url()
    if not url:
        dbg("未配置收集端 (%s 或环境变量 IMGTOOL_AGENT_SERVER)" % SERVER_FILE)
        return False
    payload = build_payload(shipper)
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url.rstrip("/") + "/report", data=body,
        headers={"Content-Type": "application/json"})
    global _BACKOFF
    try:
        resp = urllib.request.urlopen(req, timeout=8)
        data = json.loads(resp.read().decode("utf-8") or "{}")
        if _BACKOFF:                       # 恢复后打印一条, 便于确认
            dbg("上报已恢复 (退避到 %.0fs 后重试过)" % _BACKOFF)
        _BACKOFF = 0
    except (urllib.error.URLError, ValueError, OSError) as e:
        # 首启时网络可能还没就绪 (Network is unreachable): 指数退避持续重试,
        # 最长 60s 一次, 网络一通立刻恢复上报, 不再"一次失败就等下一轮 5s"。
        _BACKOFF = INTERVAL if _BACKOFF == 0 else min(_BACKOFF * 2, 60)
        dbg("上报失败(%.0fs 后重试): %s" % (_BACKOFF, e))
        return False
    for cmd in data.get("commands") or []:
        try:
            if cmd.get("type") == "oc":
                apply_oc(cmd)
            elif cmd.get("type") == "oc_live":
                apply_oc_live(cmd)
            elif cmd.get("type") == "rename":
                apply_rename(cmd)
            elif cmd.get("type") == "clear_penalty":
                apply_clear_penalty(cmd)
        except Exception as e:            # 单条指令失败不影响心跳
            dbg("指令执行失败: %s" % e)
    maybe_rotate(LOG_FILE)
    return True


def main(argv):
    once = "--once" in argv
    shipper = MultiShipper(LOG_FILE, EXTRA_LOGS)
    url = server_url()
    if once:
        try:
            report_once(shipper)
        except Exception as e:            # noqa: BLE001
            dbg("循环异常: %s" % e)
        return 0
    if not url:
        dbg("未配置收集端 (%s 或环境变量 IMGTOOL_AGENT_SERVER)" % SERVER_FILE)
        return 0
    # 实时模式: 日志一有新行立刻上报 (tick 默认 0.2s), 状态每 5s 带一次
    try:
        tick = float(os.environ.get("IMGTOOL_AGENT_TICK", "0.2"))
    except ValueError:
        tick = 0.2
    dbg("实时上报模式启动 (tick=%.1fs, 状态每 5s)" % tick)
    while True:
        try:
            stream_loop(shipper, url, tick=tick)
        except Exception as e:            # 绝不崩溃
            dbg("实时循环异常(重来): %s" % e)
            time.sleep(3)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
