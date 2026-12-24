#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""矿机电费统计 —— 读米家插排自带的累计度数，按电价折算成本期电费。

数据源：C:/Users/14737/mienergy/energy_now.json（由 mi_energy.py 每 60s 刷新）
本目录：energy.json（电价 / 计费起始时间 / 插排→矿机映射）、energy_baseline.json（起始读数）

只读原则：本模块只读插排数据，不向插排下发任何指令。
"""
import json
import os
import time

HERE = os.path.dirname(os.path.abspath(__file__))
MI_ENERGY_DIR = os.environ.get("MI_ENERGY_DIR", r"C:\Users\14737\mienergy")
NOW_FILE = os.path.join(MI_ENERGY_DIR, "energy_now.json")
CFG_FILE = os.path.join(HERE, "energy.json")
BASE_FILE = os.path.join(HERE, "energy_baseline.json")
# 计费/合计口径唯一真相：功率拓扑窗口(powermap_ui)写入的勾选名单
POWERMAP_CFG = os.path.join(MI_ENERGY_DIR, "powermap", "config.json")


def load_checked():
    try:
        with open(POWERMAP_CFG, encoding="utf-8") as f:
            return set(json.load(f).get("checked") or [])
    except Exception:
        return set()


DEFAULT_CFG = {
    "price": 0.55,          # 峰电价 元/kWh（8:00-21:00）
    "valley_price": None,   # 谷电价 元/kWh（其余时段）；None=按约定 峰价-0.3
    "start": "",            # 计费起始时间 "YYYY-MM-DD HH:MM:SS"，空=首次读到即开始
    "map": {},              # {"插排名": ["矿机名", ...]}
}

# 峰电时段 [8:00, 21:00)，其余为谷电（用户定的口径）
PEAK_HOURS = range(8, 21)


def valley_price(cfg=None):
    """谷电价：显式设置优先，没设就按 峰价 - 0.3。"""
    cfg = cfg or load_cfg()
    v = cfg.get("valley_price")
    return round(float(v), 4) if v is not None else round(float(cfg["price"]) - 0.3, 4)


def is_peak(ts):
    """ts 是 datetime。8:00 ≤ t < 21:00 为峰。"""
    return ts.hour in PEAK_HOURS


def blended_rate(cfg=None):
    """全天均匀分布时的加权均价（云端只有按天粒度时用这个估算）。"""
    cfg = cfg or load_cfg()
    p, v = float(cfg["price"]), valley_price(cfg)
    n_peak = len(PEAK_HOURS)               # 13 小时
    return (p * n_peak + v * (24 - n_peak)) / 24.0


def cost_of(kwh, ts, cfg=None):
    """单条样本按所在时段计价。"""
    cfg = cfg or load_cfg()
    return kwh * (float(cfg["price"]) if is_peak(ts) else valley_price(cfg))


def _load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save(path, obj):
    tmp = path + ".new"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def load_cfg():
    cfg = dict(DEFAULT_CFG)
    cfg.update(_load(CFG_FILE, {}) or {})
    if not os.path.exists(CFG_FILE):
        _save(CFG_FILE, cfg)
    return cfg


def save_cfg(price=None, start=None, mapping=None, valley_price=None):
    cfg = load_cfg()
    if price is not None:
        cfg["price"] = float(price)
    if valley_price is not None:
        cfg["valley_price"] = float(valley_price)
    if start is not None:
        cfg["start"] = str(start).strip()
    if mapping is not None:
        cfg["map"] = mapping
    _save(CFG_FILE, cfg)
    return cfg


def auto_map(plug_name, rig_names):
    """插排名里含矿机名的自动配对（如 '3070-12 3900xt' → ['3070-12','3900xt']）。"""
    hits = [r for r in rig_names if r and r in plug_name]
    # 防止 '3070-1' 命中 '3070-12' 这种前缀误配：优先长名字
    hits.sort(key=len, reverse=True)
    kept = []
    for h in hits:
        if not any(h != k and h in k for k in kept):
            kept.append(h)
    return kept


def _parse_start(s):
    import datetime as dt
    s = (s or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def allocate(plugs, hashrate_by_rig=None, rig_names=None):
    """把插排读数分摊到矿机 —— 纯函数, 每 tick 都可以重算(算力变化即时反映)。"""
    hr = hashrate_by_rig or {}
    rig_names = rig_names or []
    rigs = {}
    checked = load_checked()
    for name, pl in plugs.items():
        if name not in checked:      # 未勾选不分摊(不计费)
            continue
        # 每次现算映射: 快照可能是启动时(矿机列表还空)算的, 缓存里的 rigs 会是空的
        rs = auto_map(name, rig_names) or (pl.get("rigs") or [])
        if not rs:
            continue
        ws = [max(hr.get(r, 0) or 0, 1e-9) for r in rs]
        tot_w = sum(ws)
        for r, w in zip(rs, ws):
            share = (w / tot_w) if tot_w else (1.0 / len(rs))
            rec = rigs.setdefault(r, {"power_w": 0.0, "kwh": 0.0, "cost": 0.0})
            if pl.get("power_w") is not None:
                rec["power_w"] += pl["power_w"] * share
            if pl.get("kwh") is not None:
                rec["kwh"] += pl["kwh"] * share
            if pl.get("cost") is not None:
                rec["cost"] += pl["cost"] * share
    for rec in rigs.values():
        rec["power_w"] = round(rec["power_w"])
        rec["kwh"] = round(rec["kwh"], 2)
        rec["cost"] = round(rec["cost"], 1)
    return rigs


def _load_samples():
    """读本地 CSV 采样 → {设备: [(ts, power_w, counter_kwh), ...]}（只含已勾选计费的插排）。"""
    import csv
    import datetime as dt
    per = {}
    if not os.path.exists(CSV_PATH):
        return per
    checked = load_checked()
    with open(CSV_PATH, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            dev = r.get("设备")
            if dev not in checked:
                continue
            try:
                ts = dt.datetime.strptime(r["时间"], "%Y-%m-%d %H:%M:%S")
                p = float(r["功率W"])
            except Exception:
                continue
            try:
                c = float(r["累计kWh"])
            except Exception:
                c = None
            per.setdefault(dev, []).append((ts, p, c))
    for xs in per.values():
        xs.sort(key=lambda x: x[0])
    return per


def integrate_breakdown(start_dt, samples=None):
    """(峰度, 谷度, 总度)：梯形积分 + 按样本时刻分峰谷。断档 >2h 不补。"""
    import datetime as dt
    start_dt = start_dt or dt.datetime.min
    peak = valley = 0.0
    for xs in (samples if samples is not None else _load_samples()).values():
        for (t1, p1, _c1), (t2, p2, _c2) in zip(xs, xs[1:]):
            if t2 <= start_dt:
                continue
            d = (t2 - t1).total_seconds() / 3600.0
            if 0 < d <= 2:
                kwh = (p1 + p2) / 2.0 * d / 1000.0
                if is_peak(t1):
                    peak += kwh
                else:
                    valley += kwh
    return round(peak, 3), round(valley, 3), round(peak + valley, 3)


def snapshot(hashrate_by_rig=None, rig_names=None):
    """返回当前电费快照。

    hashrate_by_rig: {矿机名: 算力 TH/s}，用于把一路多机插排的电费按算力分摊
    """
    cfg = load_cfg()
    now = time.time()
    data = _load(NOW_FILE, None)
    out = {"ok": False, "ts": now, "price": cfg["price"], "start": cfg["start"],
           "plugs": {}, "rigs": {}, "total": {"power_w": 0.0, "kwh": 0.0, "cost": 0.0},
           "error": ""}
    if not data:
        out["error"] = "没有 energy_now.json（采集器未运行）"
        return out

    devs = data.get("devices") or {}
    out["data_age_s"] = int(now - data.get("ts", 0)) if data.get("ts") else None
    out["ok"] = True

    base = _load(BASE_FILE, {}) or {}
    base.setdefault("counters", {})
    base.setdefault("counters_ts", {})   # 基线锁定时刻(峰谷拆分积分起点)
    base.setdefault("seen_max", {})
    base.setdefault("last_change", {})
    start_dt = _parse_start(cfg["start"])
    now_dt = __import__("datetime").datetime.now()
    billing_started = (start_dt is None) or (now_dt >= start_dt)

    mapping = cfg.get("map") or {}
    rig_names = rig_names or []
    hr = hashrate_by_rig or {}
    samples = _load_samples()          # 峰谷拆分计价用（本地采样口径）
    vp = valley_price(cfg)
    rate = blended_rate(cfg)           # 统一口径: 峰谷加权均价(13h峰/11h谷)

    for name, d in devs.items():
        p = d.get("power_w")
        c = d.get("counter_kwh")
        if p is None and c is None:
            continue
        # 计数只增：用见过的最大值，避免云端偶发回退
        mx = base["seen_max"].get(name)
        if isinstance(c, (int, float)):
            if mx is None or c > mx:
                base["seen_max"][name] = c
                base["last_change"][name] = now
            else:
                c = mx
        # 计费开始时锁定基线读数
        if billing_started and name not in base["counters"] and isinstance(c, (int, float)):
            base["counters"][name] = c
            base["counters_ts"][name] = now
        c0 = base["counters"].get(name)
        kwh = round(max(c - c0, 0.0), 3) if isinstance(c, (int, float)) and isinstance(c0, (int, float)) else None
        # 峰谷拆分：从基线时刻起对本地采样积分；没有采样的插排退回单一电价
        if kwh is not None:
            cts = base.get("counters_ts", {}).get(name)
            if not cts and name in samples and samples[name]:
                # 老基线没有锁定时刻：默认口径"首次读到即开始"= 该插排第一条采样
                cts = samples[name][0][0].timestamp()
            base_dt = __import__("datetime").datetime.fromtimestamp(cts) if cts else None
            xs = samples.get(name)
            if xs and base_dt:
                pk = vl = 0.0
                for (t1, p1, _c1), (t2, p2, _c2) in zip(xs, xs[1:]):
                    if t2 <= base_dt:
                        continue
                    d = (t2 - t1).total_seconds() / 3600.0
                    if 0 < d <= 2:
                        k = (p1 + p2) / 2.0 * d / 1000.0
                        if is_peak(t1):
                            pk += k
                        else:
                            vl += k
                pk, vl = round(pk, 3), round(vl, 3)
                cost = round((pk + vl) * rate, 2)
            else:
                pk = vl = None
                cost = round(kwh * rate, 2)
        else:
            cost = pk = vl = None
        age = int(now - base["last_change"][name]) if name in base["last_change"] else None
        out["plugs"][name] = {"power_w": p, "counter_kwh": c, "counter_age_s": age,
                              "kwh": kwh, "cost": cost, "peak_kwh": pk, "valley_kwh": vl,
                              "rigs": mapping.get(name) or auto_map(name, rig_names)}

    _save(BASE_FILE, base)
    out["rigs"] = allocate(out["plugs"], hr, rig_names)
    checked = load_checked()
    for nm, pl in out["plugs"].items():
        if nm not in checked:        # 未勾选不计入合计
            continue
        if pl.get("power_w") is not None:
            out["total"]["power_w"] += pl["power_w"]
        if pl.get("kwh") is not None:
            out["total"]["kwh"] += pl["kwh"]
        if pl.get("cost") is not None:
            out["total"]["cost"] += pl["cost"]
    for k in ("kwh", "cost"):
        out["total"][k] = round(out["total"][k], 2)
    out["total"]["power_w"] = round(out["total"]["power_w"])

    # 准确口径: 功率积分(插排自带计数在云端更新不可靠, 仅作参考)
    import datetime as _dt
    day0 = _dt.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    tp, tv, tt = integrate_breakdown(day0, samples)
    out["today_kwh"] = tt
    out["today_peak_kwh"], out["today_valley_kwh"] = tp, tv
    out["today_cost"] = round(tt * rate, 2)
    if start_dt:
        pp, pv, pt = integrate_breakdown(start_dt, samples)
    else:
        pp, pv, pt = tp, tv, tt
    out["period_kwh"] = pt
    out["period_peak_kwh"], out["period_valley_kwh"] = pp, pv
    out["period_cost"] = round(pt * rate, 2)
    return out


def reset_baseline(keep_config=True):
    """重新开始计费：清空基线，下次读取即为新起点（电价/映射保留）。"""
    _save(BASE_FILE, {"counters": {}, "counters_ts": {}, "seen_max": {}, "last_change": {}})
    return True


CSV_PATH = os.path.join(MI_ENERGY_DIR, "energy.csv")
_KWH_CACHE = {"ts": 0, "start": None, "kwh": None}


def integrated_kwh(start_dt):
    """按功率积分算 start_dt 至今的用电量(度)。插排自报计数不可靠, 这是准确口径。"""
    return integrate_breakdown(start_dt)[2]


def range_report(start_s, end_s, price=None, by="hour"):
    """按本地采样统计任意区间的用电量与电费（峰谷分开计价）。

    返回 (文本行列表, 汇总 dict)。数据来源 = 本地 energy.csv 样本。
    """
    import datetime as dt
    cfg = load_cfg()
    price = float(cfg["price"]) if price is None else price   # 峰价(展示用)
    vp = valley_price(cfg)                                    # 谷价(展示用)
    rate = blended_rate(cfg)                                  # 统一按加权均价计价(用户定)

    def _p(s, end=False):
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                d = dt.datetime.strptime(str(s).strip(), fmt)
                if end and fmt == "%Y-%m-%d":
                    d = d.replace(hour=23, minute=59, second=59)
                return d
            except ValueError:
                continue
        return None

    t0, t1 = _p(start_s), _p(end_s, end=True)
    if not t0 or not t1:
        return ["时间格式不对，示例：2026-11-04 或 2026-11-04 08:00"], {}

    per = _load_samples()
    first_ts = min((xs[0][0] for xs in per.values() if xs), default=None)
    per = {d: [x for x in xs if t0 <= x[0] <= t1] for d, xs in per.items()}
    per = {d: xs for d, xs in per.items() if xs}

    out = ["统计区间：%s → %s      计价均价 %s 元/度（峰 %s/谷 %s 按 13h/11h 加权）"
           % (t0, t1, round(rate, 4), price, vp), ""]
    if not per:
        out.append("这段时间没有本地记录。")
        if first_ts:
            out.append("本地记录从 %s 开始；更早的用量云端没有可查接口。" % first_ts.strftime("%Y-%m-%d %H:%M"))
        return out, {}

    out.append("%-22s %10s %12s %11s %9s"
               % ("设备", "用电(度)", "插排自报(度)", "平均功率W", "电费(元)"))
    total_k = total_c = 0.0
    total_pk = total_vl = 0.0
    hours = {}
    for d in sorted(per):
        rs = per[d]
        if len(rs) < 2:
            continue
        # 梯形积分(准确): 相邻样本, 断档不补; 峰谷分开
        k = pk = vl = 0.0
        for a, b in zip(rs, rs[1:]):
            dts = (b[0] - a[0]).total_seconds() / 3600.0
            if dts <= 0 or dts > 2:
                continue
            kwh = (a[1] + b[1]) / 2.0 * dts / 1000.0
            k += kwh
            if is_peak(a[0]):
                pk += kwh
            else:
                vl += kwh
            hours.setdefault(a[0].strftime("%m-%d %H时"), {})[d] = \
                hours.setdefault(a[0].strftime("%m-%d %H时"), {}).get(d, 0) + kwh
        cost = (pk + vl) * rate
        total_k += k
        total_c += cost
        total_pk += pk
        total_vl += vl
        # 插排自报增量(参考): 只增口径
        cs = [x[2] for x in rs if x[2] is not None]
        cdelta = (max(cs) - min(cs)) if len(cs) >= 2 else 0.0
        out.append("%-22s %10.3f %12.3f %11.0f %9.2f"
                   % (d[:22], k, cdelta, (sum(x[1] for x in rs) / len(rs)), cost))
    out.append("%-22s %10.3f %12s %11s %9.2f" % ("合计", total_k, "", "", total_c))
    out.append("（参考）峰电 %.3f 度  谷电 %.3f 度  → 按均价计 ¥%.2f"
               % (total_pk, total_vl, total_c))

    if by == "hour" and hours:
        out += ["", "按小时明细（度）"]
        for h in sorted(hours):
            out.append("  %s   %s" % (h, "  ".join("%s=%.3f" % (x[:14], v)
                                                   for x, v in sorted(hours[h].items()))))
    return out, {"kwh": total_k, "cost": total_c}


if __name__ == "__main__":
    import datetime as dt
    s = snapshot()
    print("计费开始:", s["start"] or "(首次读到即开始)",
          "| 计价均价:", round(blended_rate(), 4), "元/度 (峰", s["price"], "/谷", valley_price(), "按 13h/11h 加权)",
          "| 数据年龄:", s.get("data_age_s"), "s")
    print("今日: 峰 %s 度 + 谷 %s 度 = %s 度 → ¥%s"
          % (s.get("today_peak_kwh"), s.get("today_valley_kwh"),
             s.get("today_kwh"), s.get("today_cost")))
    for n, p in s["plugs"].items():
        print("  %-24s %6s W  读数=%s kWh  本期=%s kWh  %s 元  计数已静止 %ss  矿机=%s"
              % (n[:24], p.get("power_w"), p.get("counter_kwh"), p.get("kwh"),
                 p.get("cost"), p.get("counter_age_s"), p.get("rigs")))
    print("  合计: %s W  %s kWh  %s 元" % (s["total"]["power_w"], s["total"]["kwh"], s["total"]["cost"]))
