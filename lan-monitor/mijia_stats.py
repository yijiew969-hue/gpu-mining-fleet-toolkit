#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按日期区间查米家插排电量（云端按天，来源=米家 App 私有统计接口）。

接口（抓包+解密得到，见 mijia-energy-monitor 技能）：
  POST https://api.io.mi.com/app/v2/user/get_home_energy_device_data
  {"home_id": <家ID>, "owner_uid": <账号UID>, "time_start": <秒>, "time_end": <秒>}
  返回 device_data[].power_consumption = 该区间用电度数

**主机名与令牌的绑定（2026-11 实测，推翻了旧结论）**：
  - `api.io.mi.com` + **Web 会话令牌**（session.json, sid=xiaomiio）→ 三个 energy 接口全部可用 ✅
  - `api.mijia.tech` + App 令牌 → 401 code 3（App 令牌 32 天后失效，续期要手机抓包）
  - `api.mijia.tech` + Web 令牌 → 401 code 2
  也就是说**不需要 App 令牌**，用长期有效的 Web 令牌走 io.mi.com 就行。

只读：本模块只调用查询接口。
"""
import datetime as dt
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
MI_DIR = os.environ.get("MI_ENERGY_DIR", r"C:\Users\<Win用户>\mienergy")
CFG = os.path.join(HERE, "energy.json")
# 计费/合计口径唯一真相：功率拓扑窗口(powermap_ui)写入的勾选名单
POWERMAP_CFG = os.path.join(MI_DIR, "powermap", "config.json")


def _checked():
    try:
        with open(POWERMAP_CFG, encoding="utf-8") as f:
            return set(json.load(f).get("checked") or [])
    except Exception:
        return set()


def _mijia():
    import sys
    if MI_DIR not in sys.path:
        sys.path.insert(0, MI_DIR)
    import mijia_api
    # 用 Web 会话令牌(sid=xiaomiio), 配 api.io.mi.com 才能读 energy 接口。
    # App 令牌(session_mijia.json)会过期且续期要抓包, 不依赖它。
    mijia_api.SESSION = os.path.join(MI_DIR, "session.json")
    return mijia_api


HOST = "api.io.mi.com"          # energy 统计接口只在这个域名下可用(配 Web 令牌)


def _price():
    """峰谷加权均价（云端只有按天粒度，无法逐时段拆分，按 13h峰/11h谷 均匀分布估算）。"""
    try:
        with open(CFG, encoding="utf-8") as f:
            cfg = json.load(f)
        p = float(cfg.get("price", 0.55))
        v = cfg.get("valley_price")
        v = float(v) if v is not None else p - 0.3
        return (p * 13 + v * 11) / 24.0
    except Exception:
        return 0.55


def _service_token_age_hours():
    p = os.path.join(MI_DIR, "session.json")   # 现在用的是 Web 令牌
    try:
        return (dt.datetime.now().timestamp() - os.path.getmtime(p)) / 3600.0
    except Exception:
        return None


def query(start_s, end_s, price=None):
    """返回 (文本行, 汇总 dict)。云端只有按天粒度。"""
    price = _price() if price is None else price
    t0 = dt.datetime.strptime(start_s.strip(), "%Y-%m-%d").date()
    t1 = dt.datetime.strptime(end_s.strip(), "%Y-%m-%d").date()
    if t1 < t0:
        t0, t1 = t1, t0
    s = int(dt.datetime.combine(t0, dt.time(0, 0)).timestamp())
    e = int(dt.datetime.combine(t1, dt.time(23, 59, 59)).timestamp())

    out = ["云端统计：%s → %s   峰谷加权均价 %.4f 元/度（按天粒度估算）" % (t0, t1, price), ""]
    try:
        api = _mijia()
        hid, uid = 224001206920, 2458699753
        r = api.request("/v2/user/get_home_energy_device_data",
                        {"home_id": hid, "owner_uid": uid,
                         "time_start": s, "time_end": e},
                        host=HOST)
    except Exception as ex:
        return out + ["云端查询失败：%s" % ex], {}

    if r.get("code") != 0:
        # 把原始返回带上: 令牌失效是 401/code2, 参数错是 code -8
        detail = ""
        if r.get("_http"):
            detail = " (HTTP %s: %s)" % (r.get("_http"), (r.get("_raw") or "")[:120])
        return out + ["云端返回错误：%s %s%s" % (r.get("code"), r.get("message"), detail)], {}

    dd = (r.get("result") or {}).get("device_data") or []
    if not dd:
        out.append("这段区间云端还没有数据。")
        out.append("说明：云端按“天”聚合，当天的数据要等次日才出现；")
        out.append("      想看今天的实时用电，用「本地采样」口径（按小时）。")
        return out, {"kwh": 0, "cost": 0, "devices": {}}

    checked = _checked()
    out.append("%-26s %12s %10s %9s" % ("设备", "用电(度)", "占比", "电费(元)"))
    out.append("（合计只计勾选设备；标 * 的未勾选，不计费）")
    tot = 0.0
    devs = {}
    # 占比的分母必须是**最终合计**: 不能用循环里的累加小计 (列表按用电降序,
    # 每行拿 k/截至当前小计 算百分比全错, 而且与合计行不自洽)
    grand = sum(float(y.get("power_consumption") or 0)
                for y in dd if (y.get("device_name") or "") in checked)
    for x in sorted(dd, key=lambda y: -(y.get("power_consumption") or 0)):
        k = float(x.get("power_consumption") or 0)
        nm = x.get("device_name") or ""
        if nm in checked:
            tot += k
            devs[nm] = k
        mark = "" if nm in checked else " *"
        # percentage 为 0 是合法值, 不能用 `or` 当"缺失"判断
        _pct = x.get("percentage")
        if _pct is None:
            _pct = k / grand * 100 if grand else 0
        out.append("%-26s %12.3f %9.1f%% %9.2f%s"
                   % ((nm + mark)[:26], k,
                      _pct, k * price,
                      "" if nm in checked else ""))
    out.append("%-26s %12.3f %10s %9.2f" % ("合计", tot, "", tot * price))
    days = (t1 - t0).days + 1
    if days > 1:
        out.append("")
        out.append("日均 %.3f 度 / %.2f 元" % (tot / days, tot / days * price))
    age = _service_token_age_hours()
    if age is not None and age > 24 * 20:
        out.append("")
        out.append("提示：Web 登录令牌已用 %.0f 天，失效后重跑 login_once.py 扫码登录即可"
                   "（不需要手机抓包）。" % (age / 24.0))
    return out, {"kwh": tot, "cost": tot * price, "devices": devs}


if __name__ == "__main__":
    import sys
    a = sys.argv[1] if len(sys.argv) > 1 else (dt.date.today() - dt.timedelta(days=1)).isoformat()
    b = sys.argv[2] if len(sys.argv) > 2 else a
    lines, tot = query(a, b)
    print("\n".join(lines))
    print("\n汇总:", tot)
