"""矿池侧算力取回 + 矿池/本地算力占比。

为什么需要这个:
    本地读到的是"矿工自己报的速度", 矿池记的是"真正被接受的有效算力"。
    两者一致 = 一切正常; 矿池明显低于本地 = 份额在途丢失 (stale / 被拒 /
    延迟太高 / 网络抖动), 矿池高得多 = 本地读数偏低或矿池在平滑。
    只显示本地算力的面板看不见这种偏差 (实测某台本地 519 TH/s,
    矿池 24h 只记 ~468 TH/s, 差 10%, 面板上完全看不出来)。

设计要点:
  · **不改矿机端**: 币种 / 钱包 / worker / 矿池域名全部从矿工日志里解析,
    agent 一行都不用重刷 (现场机器重刷镜像代价太大)。
  · 取数在后台线程做, 界面永不因网络卡住; 结果按 (provider, coin, wallet)
    缓存 POOL_TTL 秒 —— 矿池本身就是 1 分钟一更新的统计, 问得再勤也只是
    白费带宽。
  · 只用公开只读接口, 不需要 key:
      kryptex    https://pool.kryptex.com/<ticker>/api/v3/miner/workers/<wallet>
      herominers https://<coin>.herominers.com/api/stats_address?address=<wallet>
      2miners    https://<coin>.2miners.com/api/accounts/<wallet>
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections import deque

# 同 (矿池, 币, 钱包) 的最小取数间隔(秒)
POOL_TTL = 90
HTTP_TIMEOUT = 10
UA = "miner-lan-monitor/1.0"

# 日志里的身份行 (peakminer / 多数矿工启动时都会打):
#   INFO peakminer/2.19.2 — coin=pearl wallet=prl1.../<矿机3> worker= ...
# 也兼容 "wallet=..." 里带 worker 的 "钱包.worker" 写法。
_COIN_RE = re.compile(r"\bcoin=([A-Za-z0-9]+)\s+wallet=(\S+)")
_POOL_RE = re.compile(r"\bpool\s+([A-Za-z0-9][A-Za-z0-9.\-]*)\:(\d+)")

# 币种名 → kryptex 的 ticker (日志里写的是全名, URL 里要 ticker)
_KRYPTEX_TICKER = {
    "pearl": "prl", "quantus": "qtc",
}


def _provider_of(host):
    host = (host or "").lower()
    if "kryptex" in host:
        return "kryptex"
    if "herominers" in host:
        return "herominers"
    if "2miners" in host:
        return "2miners"
    if "alephium" in host:
        return "herominers"      # alephium.herominers.com 走同一套接口
    if "minexmr" in host:
        return "other"
    return "other" if host else ""


def parse_identity(lines):
    """从矿工日志行里解析 (币/钱包/worker/矿池域名/厂商)。

    日志可能只有启动时打了那一行 (环形缓冲早被冲掉), 所以调用方还应从
    落盘日志的**开头**再找一遍 —— 见 read_head()。
    返回 {} 表示没认出来。
    """
    coin = wallet = worker = host = port = ""
    for ln in reversed(list(lines or [])):
        if not host:
            m = _POOL_RE.search(ln)
            if m:
                host, port = m.group(1), m.group(2)
        if not wallet:
            m = _COIN_RE.search(ln)
            if m:
                coin = m.group(1).lower()
                raw = m.group(2)
                if "/" in raw:
                    # peakminer: wallet/worker
                    wallet, worker = raw.split("/", 1)
                elif _provider_of(host or "") == "2miners" and "." in raw:
                    # 2miners: wallet.worker
                    wallet, worker = raw.rsplit(".", 1)
                else:
                    wallet = raw
                wallet = wallet.strip()
                worker = worker.strip()
        if host and wallet:
            break
    if not wallet:
        return {}
    prov = _provider_of(host)
    return {
        "coin": coin,
        "wallet": wallet,
        "worker": worker,
        "host": host,
        "port": port,
        "provider": prov,
        "ticker": _KRYPTEX_TICKER.get(coin, coin),
    }


_IDENT_CACHE = {}          # path -> (size, ident): 全文件扫描结果缓存
_IDENT_LOCK = threading.Lock()


def read_identity_scan(path, block=4 * 1024 * 1024, max_bytes=64 * 1024 * 1024):
    """从日志**全文件**里找身份行 (coin=/wallet= 与 pool host:port)。

    为什么需要第三层: read_head(64KB) 只覆盖启动那一刻, read_tail_lines(2MB)
    只覆盖最近这段时间 —— 但身份行是**只在矿工启动时**打的, 对一台已经连续
    跑了几天的机器, 最后一次身份行可能落在文件正中间 (实测 26MB 的日志里
    身份行在 13.1MB, 开头没有、末尾 2MB 也没有), 于是那台机器的矿池列永远
    是 "-"。

    实现: 从文件末尾按 block 向前翻, 每块内复用 parse_identity (它本身倒序
    扫描)。找到即停, 最多翻 max_bytes。结果按 (path, size) 缓存 —— 日志只
    追加, size 不变就不必再扫; 轮转后 size 变小会自动重扫。
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return {}
    with _IDENT_LOCK:
        hit = _IDENT_CACHE.get(path)
    if hit and hit[0] == size:
        return dict(hit[1])
    ident = {}
    try:
        with open(path, "rb") as f:
            pos, scanned = size, 0
            while pos > 0 and scanned < max_bytes:
                step = min(block, pos)
                pos -= step
                scanned += step
                f.seek(pos)
                ident = parse_identity(
                    f.read(step).decode("utf-8", "replace").splitlines())
                if ident.get("wallet"):
                    break
    except OSError:
        return {}
    with _IDENT_LOCK:
        _IDENT_CACHE[path] = (size, ident)
    if ident.get("wallet"):
        return dict(ident)
    # 当前日志被轮转过 (rotate_if_big) 且此后矿工没重启过 → 身份行只在
    # *.log.1 里。这种情况上面永远扫不到, 必须回退到上一份日志。
    for alt in (path + ".1", path + ".old"):
        if not os.path.isfile(alt):
            continue
        alt_ident = read_identity_scan(alt, block, max_bytes)
        if alt_ident.get("wallet"):
            with _IDENT_LOCK:
                _IDENT_CACHE[path] = (size, alt_ident)
            return dict(alt_ident)
    return dict(ident)


def read_head(path, n=65536):
    """读日志文件开头 n 字节 (身份行在启动处, 环形缓冲里早没了)。"""
    try:
        with open(path, "rb") as f:
            return f.read(n).decode("utf-8", "replace").splitlines()
    except OSError:
        return []


def read_tail_lines(path, nbytes=2 * 1024 * 1024):
    """从文件**末尾**往前读 nbytes 字节并按行切开 (近似: 首行可能是半截, 无妨)。

    为什么需要: read_head() 只读开头 64KB, 但身份行是**追加写**的 —— 矿工每
    次重启再打一次, 对长跑机器最后一次往往在文件深处的靠尾位置 (实测
    10.8MB 的日志里身份行在 offset 10.5MB)。只看开头会漏掉这些机器,
    它们的矿池列就永远是 "-"。
    近似切行完全可以接受: parse_identity() 是正则扫描, 半截行匹配不上就跳过。
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return []
    try:
        with open(path, "rb") as f:
            if size > nbytes:
                f.seek(size - nbytes)
            data = f.read()
    except OSError:
        return []
    return data.decode("utf-8", "replace").splitlines()


def _num(v):
    """矿池字段可能是数字或字符串 → float; 认不出来返回 None。"""
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return None


def _http_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8", "replace") or "{}")


def _kryptex_url(ident):
    ticker = ident.get("ticker") or ident.get("coin") or ""
    return "https://pool.kryptex.com/%s/api/v3/miner/workers/%s" % (
        ticker, ident.get("wallet"))


def _herominers_url(ident):
    host = (ident.get("host") or "").lower()
    if "herominers" in host:
        parts = host.split(".")
        # de.pearl.herominers.com → pearl.herominers.com (接口不在区域子域上)
        base = ".".join(parts[-3:]) if len(parts) >= 3 else host
        if parts[0] in ("de", "eu", "us", "sg", "hk", "ru", "ae", "br",
                        "jp", "kr", "cn", "ca", "au"):
            base = ".".join(parts[-3:])
    else:
        base = "%s.herominers.com" % (ident.get("coin") or "")
    return "https://%s/api/stats_address?address=%s" % (
        base, ident.get("wallet"))


def _2miners_url(ident):
    host = (ident.get("host") or "").lower()
    base = host if "2miners" in host else "%s.2miners.com" % (
        ident.get("coin") or "")
    return "https://%s/api/accounts/%s" % (base, ident.get("wallet"))


def _norm_kryptex(d):
    """kryptex v3 workers → {worker: {hs_30m, hs_3h, hs_24h, ...}}"""
    out = {}
    for w in (d.get("results") or []):
        if not isinstance(w, dict):
            continue
        name = str(w.get("worker") or "")
        if not name:
            continue
        out[name] = {
            "status": w.get("status") or "",
            "hs_30m": _num(w.get("avg_hashrate_30m")),
            "hs_3h": _num(w.get("avg_hashrate_3h")),
            "hs_24h": _num(w.get("avg_hashrate_24h")),
            "valid": w.get("valid"),
            "stale": w.get("stale"),
            "invalid": w.get("invalid"),
            "agent": w.get("agent") or "",
            "last_share": w.get("last_share"),
        }
    return out


def _norm_herominers(d):
    """HeroMiners stats_address → {worker: {...}}"""
    out = {}
    for w in (d.get("workers") or []):
        if not isinstance(w, dict):
            continue
        name = str(w.get("name") or w.get("worker") or "")
        if not name:
            continue
        hs = None
        for k in ("hashrate", "currentHashrate", "current_hashrate"):
            hs = _num(w.get(k))
            if hs is not None:
                break
        out[name] = {
            "status": "online" if w.get("offline") is not True else "offline",
            "hs_30m": _num(w.get("hashrate_30m")) or hs,
            "hs_3h": _num(w.get("hashrate_3h")) or hs,
            "hs_24h": _num(w.get("hashrate_24h")),
            "valid": w.get("valid"),
            "stale": w.get("stale"),
            "invalid": w.get("invalid"),
            "agent": w.get("agent") or "",
            "last_share": w.get("lastShare") or w.get("last_share"),
        }
    return out


def _norm_2miners(d):
    """2miners accounts → {worker: {...}} (hr=24h, hr2=6h, rhr=当前)"""
    out = {}
    for name, w in (d.get("workers") or {}).items():
        if not isinstance(w, dict):
            continue
        out[str(name)] = {
            "status": "offline" if w.get("offline") else "online",
            "hs_30m": _num(w.get("rhr")) or _num(w.get("hr6")),
            "hs_3h": _num(w.get("hr6")) or _num(w.get("hr")),
            "hs_24h": _num(w.get("hr")),
            "valid": w.get("sharesValid"),
            "stale": w.get("sharesStale"),
            "invalid": w.get("sharesInvalid"),
            "agent": w.get("miner") or "",
            "last_share": w.get("lastBeat"),
        }
    return out


_FETCHERS = {
    "kryptex": (_kryptex_url, _norm_kryptex),
    "herominers": (_herominers_url, _norm_herominers),
    "2miners": (_2miners_url, _norm_2miners),
}


class PoolWatcher(object):
    """矿池侧 worker 算力的带缓存取数器 (后台线程, 绝不阻塞界面)。

    用法:
        pw = PoolWatcher()
        info = pw.get(ident)     # 立即返回 (可能是上次的缓存)
        info["workers"][worker]["hs_30m"]

    返回 {"workers": {...}, "ts": float, "error": str} —— error 非空表示
    这次没取到 (网络/接口改动/钱包不在该池), workers 可能仍是旧缓存。
    """

    def __init__(self, ttl=POOL_TTL):
        self.ttl = ttl
        self._cache = {}      # key -> {"workers":…, "ts":…, "error":…}
        self._busy = set()
        self._lock = threading.Lock()

    @staticmethod
    def _key(ident):
        return (ident.get("provider") or "", ident.get("coin") or "",
                ident.get("wallet") or "", ident.get("host") or "")

    def get(self, ident):
        if not ident or not ident.get("wallet"):
            return {"workers": {}, "ts": 0, "error": "未识别到钱包"}
        prov = ident.get("provider") or ""
        if prov not in _FETCHERS:
            return {"workers": {}, "ts": 0,
                    "error": "不支持的矿池: %s" % (ident.get("host") or prov)}
        key = self._key(ident)
        with self._lock:
            hit = self._cache.get(key) or {}
        fresh = hit and (time.time() - (hit.get("ts") or 0) < self.ttl)
        if not fresh:
            self._spawn(ident, key)
        if hit:
            return hit
        return {"workers": {}, "ts": 0, "error": "正在获取矿池数据…"}

    def _spawn(self, ident, key):
        with self._lock:
            if key in self._busy:
                return
            self._busy.add(key)
        t = threading.Thread(target=self._refresh, args=(ident, key),
                             name="pool-fetch", daemon=True)
        t.start()

    def _refresh(self, ident, key):
        prov = ident.get("provider") or ""
        url_fn, norm = _FETCHERS[prov]
        err = ""
        workers = {}
        try:
            d = _http_json(url_fn(ident))
            if isinstance(d, dict) and d.get("error"):
                err = "矿池返回: %s" % d.get("error")
            else:
                workers = norm(d if isinstance(d, dict) else {})
                if not workers:
                    err = "矿池没有返回任何 worker"
        except (urllib.error.URLError, OSError, ValueError) as e:
            err = "取矿池数据失败: %s" % e
        except Exception as e:                      # noqa: BLE001
            err = "取矿池数据异常: %r" % e
        with self._lock:
            old = self._cache.get(key) or {}
            # 取失败时保留上次成功的 workers, 只更新错误信息与时间戳,
            # 免得网络抖一下面板上占比就全变 "—"。
            keep = old.get("workers") if err and old.get("workers") else {}
            self._cache[key] = {"workers": workers or keep or {},
                                "ts": time.time(), "error": err}
            self._busy.discard(key)


# ---------------------------------------------------------------------------
# 份额事件追踪 (按矿机粒度统计 accepted / stale, 近1h / 近24h 占比)
#
# 为什么不用矿池 API 的 invalid/stale: 矿池的 worker 接口只有**累计值**,
# 没有时段; chart 接口只有**钱包级 10 分钟桶**, 分不到单台机器。用户的
# 观察是"拒绝率 9%" —— 那是对应峰值时段的**短窗口**占比, 只有本地日志
# 的逐事件流 (accept/stale 每 0.2~5s 一条) 能还原出"哪台机器、哪个小时
# 抖"。矿工日志格式:
#   2026-10-27 11:34:32 stale      GPU 7  lat 22134ms
#   2026-10-27 12:53:44 accepted   GPU 1  lat 150ms  diff 9.01 PH  effort 78%
# ---------------------------------------------------------------------------
# 兼容三种实际在用的 accepted 写法 (实机日志验证过):
#   "accepted   GPU 1  lat 150ms ..."        peakminer 标准
#   "share accepted: GPU0 246ms"             <矿机10>/DESKTOP 实机 1024 条, 冒号+无 lat 前缀
_SHARE_ACC_RE = re.compile(
    r"accepted\s*:?\s*GPU\s*(\d+)(?:\s+(?:lat\s+)?(\d+)ms)?", re.I)
_SHARE_STALE_RE = re.compile(r"stale\s+GPU\s+(\d+)\s+lat\s+(\d+)ms", re.I)

# SRBMiner-MULTI 的格式完全不同, 卡号在前:
#   [2026-11-15 10:05:52] GPU0[t0] share accepted [  229ms] [pearlhash][0]
# 换矿工后若不认这种写法, 延迟/份额统计会全空。
_SHARE_ACC_SRB_RE = re.compile(
    r"GPU(\d+)\[t\d+\]\s+share\s+accepted\s*\[\s*(\d+)ms\s*\]", re.I)
_SHARE_STALE_SRB_RE = re.compile(
    r"GPU(\d+)\[t\d+\]\s+share\s+(?:stale|dead|expired)\s*\[\s*(\d+)ms\s*\]", re.I)
# SRB 的过时份额还有另一种写法 (实测 166 条, 无延迟):
#   "GPU3[t1] share rejected [stale share] [pearlhash][7]"
# 注意不要把 "share rejected [low difficulty]" 之类算成 stale —— 只认 stale share。
_SHARE_STALE_SRB2_RE = re.compile(
    r"GPU(\d+)\[t\d+\]\s+share\s+rejected\s*\[\s*stale share\s*\]"
    r"(?:\s+lat\s+(\d+)ms)?", re.I)

# 延迟分档(毫秒): 矿池正常往返 200-400ms; >1.5s 说明线路/丢包已经影响份额有效性
LAT_FAST = 500
LAT_SLOW = 1500
# 日志行行首时间戳 (矿机本地时区; 只做日志内**相对**排序和窗口, 不跨时区比较)
_SHARE_TS_RE = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})\s+(\d{2}):(\d{2}):(\d{2})")

# 份额统计保留时长(秒): 24h 窗口, 事件量级 ~50 份额/分/台, 24h ≈ 72k
# 条/台 —— 内存 deque 存得住, 但越界就丢老的, 正好保证窗口是滑动近24h。
SHARE_WINDOW_SEC = 24 * 3600
# 近1h 内占比超过这个百分比就判"线路抖动" (和用户观察的 9% 峰值对得上;
# 正常专线 <0.5%, 波动线路 1~9%)
SHARE_1H_WARN_PCT = 2.0


class ShareTracker(object):
    """按矿机累计 accepted/stale 事件 (带时间戳, 滑动 24h 窗口)。

    事件从每条日志行流式灌入 (在 handle_report 里), 后台无需线程;
    查询时只扫 deques, 代价 ~每秒几万条, GUI 0.5s tick 完全扛得住。
    """

    def __init__(self, window=SHARE_WINDOW_SEC):
        self.window = window
        # (timestamp, gpu, lat_ms|None) —— accepted 行多数带 lat, 老矿工可能没有
        self._acc = deque()
        self._st = deque()       # (timestamp, gpu, lat_ms)

    def _push_ts(self, ts, line):
        """带显式时间戳灌入 (实时用 now, 回补用日志行首时间戳)。

        兼容两种矿工日志格式 (换矿工后历史日志仍要能统计):
          peakminer : "accepted   GPU 0  lat 477ms ..."
          SRBMiner  : "GPU0[t0] share accepted [  229ms] [pearlhash][0]"
        """
        n = 0
        m = _SHARE_ACC_RE.search(line)
        if m:
            try:
                lat = int(m.group(2)) if m.group(2) is not None else None
            except (TypeError, ValueError):
                lat = None
            self._acc.append((ts, int(m.group(1)), lat))
            n += 1
        else:
            m = _SHARE_ACC_SRB_RE.search(line)
            if m:
                try:
                    lat = int(m.group(2))
                except (TypeError, ValueError):
                    lat = None
                self._acc.append((ts, int(m.group(1)), lat))
                n += 1
        m = _SHARE_STALE_RE.search(line)
        if m:
            self._st.append((ts, int(m.group(1)), int(m.group(2))))
            n += 1
        else:
            # SRB 两种过时写法: 带延迟的 [stale|dead|expired]、以及
            # "share rejected [stale share]" (实测 166 条, 无延迟)
            m = (_SHARE_STALE_SRB_RE.search(line)
                 or _SHARE_STALE_SRB2_RE.search(line))
            if m:
                try:
                    lat = int(m.group(2)) if m.group(2) is not None else None
                except (TypeError, ValueError):
                    lat = None
                self._st.append((ts, int(m.group(1)), lat))
                n += 1
        return n

    def feed_line(self, line):
        """灌入一条日志行, 若含 accepted/stale 事件则记录。返回本行事件数。"""
        if not line:
            return 0
        return self._push_ts(time.time(), line)

    def backfill(self, path, nbytes=8 * 1024 * 1024):
        """启动时从落盘日志**尾部**回补窗口内事件 (近24h)。

        为什么需要: 采集端重启后 ShareTracker 从零开始, 24h 窗口要跑满
        一天才有数, 而\"哪台机器一直出过时份额\"正是要看历史 —— 回补让
        份额列在重启后立刻就有近24h数据。日志行首带时间戳 (矿机本地),
        取事件行里最新时间戳为基准平移到 now, 只灌窗口内的。
        """
        if read_tail_lines is None or not path:
            return 0
        lines = read_tail_lines(path, nbytes) or []
        if not lines:
            return 0
        evs = []            # (t_epoch, line)
        tmax = None
        for ln in lines:
            m = _SHARE_TS_RE.search(ln)
            if not m:
                continue
            try:
                t = time.mktime(tuple(int(x) for x in m.groups())
                                + (0, 0, -1))
            except (TypeError, ValueError, OverflowError):
                continue
            if t <= 0:
                continue
            if not (_SHARE_ACC_RE.search(ln)
                    or _SHARE_STALE_RE.search(ln)
                    # 回补必须认 SRB 格式: 否则 SRB 机器重启收集端后回补为 0,
                    # 份额/延迟列要等跑满 24h 才有数 (与"重启后立即有近24h数据"相反)
                    or _SHARE_ACC_SRB_RE.search(ln)
                    or _SHARE_STALE_SRB_RE.search(ln)
                    or _SHARE_STALE_SRB2_RE.search(ln)):
                continue
            evs.append((t, ln))
            tmax = t if tmax is None else max(tmax, t)
        if tmax is None:
            return 0
        now = time.time()
        offset = now - tmax          # 日志最新事件 ≈ 现在
        cnt = 0
        for t, ln in sorted(evs, key=lambda x: x[0]):
            ts = t + offset
            if ts >= now - self.window:
                cnt += self._push_ts(ts, ln)
        return cnt

    def _trim(self, now):
        cut = now - self.window
        while self._acc and self._acc[0][0] < cut:
            self._acc.popleft()
        while self._st and self._st[0][0] < cut:
            self._st.popleft()

    def _count_since(self, dq, now, since):
        """统计 deque 里时间戳 >= since 的条数 (dq 按时间升序)。"""
        # 二分定位阈值, 避免大窗口每次都全扫
        lo, hi = 0, len(dq)
        while lo < hi:
            mid = (lo + hi) // 2
            if dq[mid][0] >= since:
                hi = mid
            else:
                lo = mid + 1
        return len(dq) - lo

    def stats(self, now=None):
        """对外入口: 并发上报时 deque 可能正在被追加, 迭代会抛 RuntimeError。

        收集端是多线程的 (每台机器一个请求线程 + 拉取线程), 原来一次
        "deque mutated during iteration" 就把整个 GUI 打挂了 —— 这里重试几次,
        拿一次干净快照即可。
        """
        for _ in range(6):
            try:
                return self._stats(now)
            except RuntimeError:
                time.sleep(0.01)
        return self._stats(now)

    def _stats(self, now=None):
        """返回份额与**延迟**统计。

        字段:
          acc_1h / stale_1h / pct_1h / acc_24h / stale_24h / pct_24h /
          max_lat_24h —— 原有窗口统计
          lat_n        —— 24h 内带延迟数据的份额条数 (accepted+stale)
          lat_avg/lat_max —— 全部份额的延迟均值/峰值 (ms)
          lat_buckets  —— {'fast': <500ms, 'mid': 500-1500ms, 'slow': >=1500ms}
          gpu_lat      —— {卡号(int): {'n': 条数, 'avg': 均值, 'max': 峰值}}

        无事件时 pct 为 None; 老矿工不报 lat 时延迟字段为 None / 全 0。
        """
        now = now or time.time()
        self._trim(now)
        acc_24 = len(self._acc)
        st_24 = len(self._st)
        acc_1h = self._count_since(self._acc, now, now - 3600)
        st_1h = self._count_since(self._st, now, now - 3600)
        max_lat = max((e[2] for e in self._st), default=None)

        # ---- 延迟统计 (accepted 与 stale 合并; 只算带 lat 的) ----
        agg = {}                 # gpu -> [n, sum, max]
        buckets = {"fast": 0, "mid": 0, "slow": 0}
        lat_n = 0
        lat_sum = 0
        lat_peak = None
        for e in self._acc:
            if len(e) < 3 or e[2] is None:
                continue
            g, lat = e[1], e[2]
            lat_n += 1
            lat_sum += lat
            a = agg.get(g)
            if a is None:
                agg[g] = [1, lat, lat]
            else:
                a[0] += 1
                a[1] += lat
                if lat > a[2]:
                    a[2] = lat
            if lat < LAT_FAST:
                buckets["fast"] += 1
            elif lat < LAT_SLOW:
                buckets["mid"] += 1
            else:
                buckets["slow"] += 1
            if lat_peak is None or lat > lat_peak:
                lat_peak = lat
        for e in self._st:
            if len(e) < 3 or e[2] is None:
                continue
            g, lat = e[1], e[2]
            lat_n += 1
            lat_sum += lat
            a = agg.get(g)
            if a is None:
                agg[g] = [1, lat, lat]
            else:
                a[0] += 1
                a[1] += lat
                if lat > a[2]:
                    a[2] = lat
            if lat < LAT_FAST:
                buckets["fast"] += 1
            elif lat < LAT_SLOW:
                buckets["mid"] += 1
            else:
                buckets["slow"] += 1
            if lat_peak is None or lat > lat_peak:
                lat_peak = lat

        gpu_lat = {}
        for g, (n, s, mx) in agg.items():
            gpu_lat[g] = {"n": n, "avg": s / n, "max": mx}

        # 每卡 24h 延迟失效(stale)条数 —— 界面"份额 成/拒/失效"的第三段
        stale_by_gpu = {}
        for e in self._st:
            g = e[1]
            stale_by_gpu[g] = stale_by_gpu.get(g, 0) + 1

        def _pct(a, s):
            if a + s == 0:
                return None
            return 100.0 * s / (a + s)
        return {
            "acc_1h": acc_1h, "stale_1h": st_1h,
            "pct_1h": _pct(acc_1h, st_1h),
            "acc_24h": acc_24, "stale_24h": st_24,
            "pct_24h": _pct(acc_24, st_24),
            "max_lat_24h": max_lat,
            "lat_n": lat_n,
            "lat_avg": (lat_sum / lat_n) if lat_n else None,
            "lat_max": lat_peak,
            "lat_buckets": buckets,
            "gpu_lat": gpu_lat,
            "gpu_stale": stale_by_gpu,
        }
