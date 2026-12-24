//! 矿机电费统计 (对应 energy_bill.py)。
//!
//! 数据源: C:/Users/14737/mienergy/energy_now.json (米家采集端每 60s 刷新)
//!         C:/Users/14737/mienergy/energy.csv (本地功率采样, 峰谷拆分计价的依据)
//! 本目录: energy.json (电价/计费起始/插排→矿机映射)、energy_baseline.json (起始读数)
//!
//! 只读原则: 本模块只读插排数据, 不向插排下发任何指令。
//! 计费/合计口径唯一真相: 功率拓扑窗口写入的勾选名单 (powermap.rs)。
use crate::config::{energy_base_path, energy_cfg_path, mi_energy_dir, load_json_or, save_json_atomic};
use crate::powermap;
use crate::util::now;
use chrono::{Local, NaiveDate, NaiveDateTime, Timelike, TimeZone};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};

// ---------------------------------------------------------------- 配置

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct EnergyCfg {
    /// 峰电价 元/kWh (8:00-21:00)
    #[serde(default = "def_price")]
    pub price: f64,
    /// 谷电价 元/kWh (其余时段); None = 按约定 峰价-0.3
    #[serde(default)]
    pub valley_price: Option<f64>,
    /// 计费起始时间 "YYYY-MM-DD HH:MM:SS", 空 = 首次读到即开始
    #[serde(default)]
    pub start: String,
    /// {"插排名": ["矿机名", ...]}
    #[serde(default)]
    pub map: HashMap<String, Vec<String>>,
}

fn def_price() -> f64 {
    0.55
}

impl Default for EnergyCfg {
    fn default() -> Self {
        Self {
            price: 0.55,
            valley_price: None,
            start: String::new(),
            map: HashMap::new(),
        }
    }
}

/// 峰电时段 [8:00, 21:00), 其余为谷电 (用户定的口径)。
fn is_peak_dt(dt: &NaiveDateTime) -> bool {
    (8..21).contains(&dt.hour())
}

/// ts (epoch 秒) 是否峰段。
pub fn is_peak(ts: f64) -> bool {
    Local.timestamp_opt(ts as i64, 0)
        .single()
        .map(|d| is_peak_dt(&d.naive_local()))
        .unwrap_or(false)
}

/// 谷电价: 显式设置优先, 没设就按 峰价 - 0.3。
pub fn valley_price(cfg: &EnergyCfg) -> f64 {
    match cfg.valley_price {
        Some(v) => round_n(v, 4),
        None => round_n(cfg.price - 0.3, 4),
    }
}

/// 全天均匀分布时的加权均价 (云端只有按天粒度时用这个估算)。13h峰/11h谷。
pub fn blended_rate(cfg: &EnergyCfg) -> f64 {
    let p = cfg.price;
    let v = valley_price(cfg);
    let n_peak = 13.0f64;
    (p * n_peak + v * (24.0 - n_peak)) / 24.0
}

/// 单条样本按所在时段计价。
pub fn cost_of(kwh: f64, dt: &NaiveDateTime, cfg: &EnergyCfg) -> f64 {
    kwh * (if is_peak_dt(dt) { cfg.price } else { valley_price(cfg) })
}

/// 读配置; 文件不存在 → 写一份默认配置 (与 Python 版 load_cfg 的副作用一致)。
pub fn load_cfg() -> EnergyCfg {
    let p = energy_cfg_path();
    if !p.exists() {
        let cfg = EnergyCfg::default();
        if let Ok(v) = serde_json::to_value(&cfg) {
            let _ = save_json_atomic(&p, &v);
        }
        return cfg;
    }
    load_json_or(&p, EnergyCfg::default())
}

/// 局部更新配置 (None = 不动该项), 保存并返回新配置。
pub fn save_cfg(
    price: Option<f64>,
    valley: Option<f64>,
    start: Option<&str>,
    map: Option<&HashMap<String, Vec<String>>>,
) -> EnergyCfg {
    let mut cfg = load_cfg();
    if let Some(p) = price {
        cfg.price = p;
    }
    if let Some(v) = valley {
        cfg.valley_price = Some(v);
    }
    if let Some(s) = start {
        cfg.start = s.trim().to_string();
    }
    if let Some(m) = map {
        cfg.map = m.clone();
    }
    if let Ok(v) = serde_json::to_value(&cfg) {
        let _ = save_json_atomic(&energy_cfg_path(), &v);
    }
    cfg
}

/// 插排名里含矿机名的自动配对 (如 '3070-12 3900xt' → ['3070-12','3900xt'])。
/// 防止 '3070-1' 命中 '3070-12' 这种前缀误配: 优先长名字。
pub fn auto_map(plug_name: &str, rig_names: &[String]) -> Vec<String> {
    let mut hits: Vec<&String> = rig_names
        .iter()
        .filter(|r| !r.is_empty() && plug_name.contains(r.as_str()))
        .collect();
    hits.sort_by(|a, b| b.len().cmp(&a.len()));
    let mut kept: Vec<String> = Vec::new();
    for h in hits {
        if !kept.iter().any(|k| k != h && k.contains(h.as_str())) {
            kept.push(h.clone());
        }
    }
    kept
}

/// "YYYY-MM-DD[ HH:MM[:SS]]" → NaiveDateTime; 解析不了 → None。
fn parse_start(s: &str) -> Option<NaiveDateTime> {
    let s = s.trim();
    if s.is_empty() {
        return None;
    }
    for fmt in ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"] {
        if let Ok(dt) = NaiveDateTime::parse_from_str(s, fmt) {
            return Some(dt);
        }
    }
    NaiveDate::parse_from_str(s, "%Y-%m-%d")
        .ok()
        .and_then(|d| d.and_hms_opt(0, 0, 0))
}

// ---------------------------------------------------------------- 采样与积分

#[derive(Clone, Copy)]
struct Sample {
    ts: NaiveDateTime,
    power_w: f64,
    counter: Option<f64>,
}

/// Python round() 的等价物 (对 f64 的精确十进制值做正确舍入)。
fn round_n(x: f64, n: usize) -> f64 {
    format!("{:.*}", n, x).parse::<f64>().unwrap_or(x)
}

/// 读本地 CSV 采样 → {设备: [Sample...]} (只含已勾选计费的插排, 按时间升序)。
fn load_samples() -> HashMap<String, Vec<Sample>> {
    let mut per: HashMap<String, Vec<Sample>> = HashMap::new();
    let csv_path = mi_energy_dir().join("energy.csv");
    let Ok(text) = std::fs::read_to_string(&csv_path) else {
        return per;
    };
    let text = text.strip_prefix('\u{feff}').unwrap_or(&text);
    let mut rdr = csv::Reader::from_reader(text.as_bytes());
    let headers = match rdr.headers() {
        Ok(h) => h.clone(),
        Err(_) => return per,
    };
    let idx = |name: &str| headers.iter().position(|h| h == name);
    let (Some(i_dev), Some(i_ts), Some(i_p), Some(i_c)) =
        (idx("设备"), idx("时间"), idx("功率W"), idx("累计kWh"))
    else {
        return per;
    };
    let checked = powermap::checked_set();
    for rec in rdr.records() {
        let Ok(rec) = rec else { continue };
        let dev = rec.get(i_dev).unwrap_or("");
        if !checked.contains(dev) {
            continue;
        }
        let ts = match NaiveDateTime::parse_from_str(
            rec.get(i_ts).unwrap_or(""),
            "%Y-%m-%d %H:%M:%S",
        ) {
            Ok(t) => t,
            Err(_) => continue,
        };
        let p: f64 = match rec.get(i_p).unwrap_or("").trim().parse::<f64>() {
            Ok(v) if v.is_finite() => v,
            _ => continue,
        };
        let c: Option<f64> = rec.get(i_c).unwrap_or("").trim().parse().ok();
        per.entry(dev.to_string()).or_default().push(Sample {
            ts,
            power_w: p,
            counter: c,
        });
    }
    for xs in per.values_mut() {
        xs.sort_by(|a, b| a.ts.cmp(&b.ts));
    }
    per
}

/// (峰度, 谷度, 总度): 梯形积分 + 按样本时刻分峰谷。断档 >2h 不补。
fn integrate_breakdown(
    start_dt: Option<NaiveDateTime>,
    samples: &HashMap<String, Vec<Sample>>,
) -> (f64, f64, f64) {
    let mut peak = 0.0f64;
    let mut valley = 0.0f64;
    for xs in samples.values() {
        for w in xs.windows(2) {
            let (t1, p1) = (w[0].ts, w[0].power_w);
            let (t2, p2) = (w[1].ts, w[1].power_w);
            if let Some(sd) = start_dt {
                if t2 <= sd {
                    continue;
                }
            }
            let d = t2.signed_duration_since(t1).num_seconds() as f64 / 3600.0;
            if d > 0.0 && d <= 2.0 {
                let kwh = (p1 + p2) / 2.0 * d / 1000.0;
                if is_peak_dt(&t1) {
                    peak += kwh;
                } else {
                    valley += kwh;
                }
            }
        }
    }
    (round_n(peak, 3), round_n(valley, 3), round_n(peak + valley, 3))
}

/// 按功率积分算 start 至今的用电量(度)。插排自报计数不可靠, 这是准确口径。
pub fn integrated_kwh(start: NaiveDateTime) -> f64 {
    integrate_breakdown(Some(start), &load_samples()).2
}

// ---------------------------------------------------------------- 快照

#[derive(Clone, Debug, Serialize)]
pub struct PlugSnap {
    pub power_w: Option<f64>,
    pub counter_kwh: Option<f64>,
    pub counter_age_s: Option<i64>,
    pub kwh: Option<f64>,
    pub cost: Option<f64>,
    pub peak_kwh: Option<f64>,
    pub valley_kwh: Option<f64>,
    pub rigs: Vec<String>,
}

#[derive(Clone, Copy, Debug, Default, Serialize)]
pub struct RigAlloc {
    pub power_w: f64,
    pub kwh: f64,
    pub cost: f64,
}

#[derive(Clone, Debug, Serialize)]
pub struct EnergySnapshot {
    pub ok: bool,
    pub ts: f64,
    pub price: f64,
    pub start: String,
    pub plugs: HashMap<String, PlugSnap>,
    pub rigs: HashMap<String, RigAlloc>,
    pub total_power_w: f64,
    pub total_kwh: f64,
    pub total_cost: f64,
    pub error: String,
    pub data_age_s: Option<i64>,
    pub today_kwh: f64,
    pub today_peak_kwh: f64,
    pub today_valley_kwh: f64,
    pub today_cost: f64,
    pub period_kwh: f64,
    pub period_peak_kwh: f64,
    pub period_valley_kwh: f64,
    pub period_cost: f64,
}

#[derive(Default, Serialize, Deserialize)]
struct Baseline {
    #[serde(default)]
    counters: HashMap<String, f64>,
    /// 基线锁定时刻 (峰谷拆分积分起点)
    #[serde(default)]
    counters_ts: HashMap<String, f64>,
    #[serde(default)]
    seen_max: HashMap<String, f64>,
    #[serde(default)]
    last_change: HashMap<String, f64>,
}

/// 把插排读数分摊到矿机 —— 纯函数, 每 tick 都可以重算 (算力变化即时反映)。
fn allocate(
    plugs: &HashMap<String, PlugSnap>,
    hr: &HashMap<String, f64>,
    rig_names: &[String],
    checked: &HashSet<String>,
) -> HashMap<String, RigAlloc> {
    let mut rigs: HashMap<String, RigAlloc> = HashMap::new();
    for (name, pl) in plugs {
        if !checked.contains(name) {
            // 未勾选不分摊 (不计费)
            continue;
        }
        // 每次现算映射: 快照可能是启动时(矿机列表还空)算的, 缓存里的 rigs 会是空的
        let rs: Vec<String> = {
            let m = auto_map(name, rig_names);
            if m.is_empty() {
                pl.rigs.clone()
            } else {
                m
            }
        };
        if rs.is_empty() {
            continue;
        }
        let ws: Vec<f64> = rs
            .iter()
            .map(|r| hr.get(r).copied().unwrap_or(0.0).max(1e-9))
            .collect();
        let tot_w: f64 = ws.iter().sum();
        for (r, w) in rs.iter().zip(ws.iter()) {
            let share = if tot_w > 0.0 { w / tot_w } else { 1.0 / rs.len() as f64 };
            let rec = rigs.entry(r.clone()).or_default();
            if let Some(pw) = pl.power_w {
                rec.power_w += pw * share;
            }
            if let Some(k) = pl.kwh {
                rec.kwh += k * share;
            }
            if let Some(c) = pl.cost {
                rec.cost += c * share;
            }
        }
    }
    for rec in rigs.values_mut() {
        rec.power_w = round_n(rec.power_w, 0);
        rec.kwh = round_n(rec.kwh, 2);
        rec.cost = round_n(rec.cost, 1);
    }
    rigs
}

/// 返回当前电费快照。
/// hashrate_by_rig: {矿机名: 算力}, 用于把一路多机插排的电费按算力分摊。
pub fn snapshot(hashrate_by_rig: &HashMap<String, f64>, rig_names: &[String]) -> EnergySnapshot {
    let cfg = load_cfg();
    let now_t = now();
    let now_file = mi_energy_dir().join("energy_now.json");
    let data: Option<Value> = std::fs::read_to_string(&now_file)
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok());
    let mut out = EnergySnapshot {
        ok: false,
        ts: now_t,
        price: cfg.price,
        start: cfg.start.clone(),
        plugs: HashMap::new(),
        rigs: HashMap::new(),
        total_power_w: 0.0,
        total_kwh: 0.0,
        total_cost: 0.0,
        error: String::new(),
        data_age_s: None,
        today_kwh: 0.0,
        today_peak_kwh: 0.0,
        today_valley_kwh: 0.0,
        today_cost: 0.0,
        period_kwh: 0.0,
        period_peak_kwh: 0.0,
        period_valley_kwh: 0.0,
        period_cost: 0.0,
    };
    let Some(data) = data else {
        out.error = "没有 energy_now.json（采集器未运行）".into();
        return out;
    };
    let Some(devs) = data.get("devices").and_then(|v| v.as_object()).cloned() else {
        out.error = "没有 energy_now.json（采集器未运行）".into();
        return out;
    };
    out.data_age_s = data
        .get("ts")
        .and_then(|v| v.as_f64())
        .filter(|t| *t > 0.0)
        .map(|t| (now_t - t) as i64);
    out.ok = true;

    let mut base: Baseline = load_json_or(&energy_base_path(), Baseline::default());
    let start_dt = parse_start(&cfg.start);
    let now_local = Local::now();
    let billing_started = match start_dt {
        None => true,
        Some(sd) => now_local.naive_local() >= sd,
    };
    let samples = load_samples();
    let rate = blended_rate(&cfg);
    let checked = powermap::checked_set();

    for (name, d) in &devs {
        let p = d.get("power_w").and_then(|v| v.as_f64());
        let mut c = d.get("counter_kwh").and_then(|v| v.as_f64());
        if p.is_none() && c.is_none() {
            continue;
        }
        // 计数只增: 用见过的最大值, 避免云端偶发回退
        if let Some(cv) = c {
            let mx = base.seen_max.get(name).copied();
            match mx {
                None => {
                    base.seen_max.insert(name.clone(), cv);
                    base.last_change.insert(name.clone(), now_t);
                }
                Some(m) => {
                    if cv > m {
                        base.seen_max.insert(name.clone(), cv);
                        base.last_change.insert(name.clone(), now_t);
                    } else {
                        c = Some(m);
                    }
                }
            }
        }
        // 计费开始时锁定基线读数
        if billing_started && !base.counters.contains_key(name) {
            if let Some(cv) = c {
                base.counters.insert(name.clone(), cv);
                base.counters_ts.insert(name.clone(), now_t);
            }
        }
        let c0 = base.counters.get(name).copied();
        let kwh = match (c, c0) {
            (Some(cv), Some(c0v)) => Some(round_n((cv - c0v).max(0.0), 3)),
            _ => None,
        };
        // 峰谷拆分: 从基线时刻起对本地采样积分; 没有采样的插排退回单一电价
        let mut pk: Option<f64> = None;
        let mut vl: Option<f64> = None;
        let cost: Option<f64>;
        if let Some(kwhv) = kwh {
            let mut cts = base.counters_ts.get(name).copied().filter(|t| *t > 0.0);
            if cts.is_none() {
                // 老基线没有锁定时刻: 默认口径"首次读到即开始" = 该插排第一条采样
                if let Some(xs) = samples.get(name) {
                    if let Some(first) = xs.first() {
                        cts = Local
                            .from_local_datetime(&first.ts)
                            .single()
                            .map(|d| d.timestamp() as f64);
                    }
                }
            }
            let base_dt = cts.and_then(|t| {
                Local.timestamp_opt(t as i64, 0)
                    .single()
                    .map(|d| d.naive_local())
            });
            let xs = samples.get(name).filter(|v| !v.is_empty());
            match (xs, base_dt) {
                (Some(xs), Some(bdt)) => {
                    let mut pkv = 0.0f64;
                    let mut vlv = 0.0f64;
                    for w in xs.windows(2) {
                        let (t1, p1) = (w[0].ts, w[0].power_w);
                        let (t2, p2) = (w[1].ts, w[1].power_w);
                        if t2 <= bdt {
                            continue;
                        }
                        let dh = t2.signed_duration_since(t1).num_seconds() as f64 / 3600.0;
                        if dh > 0.0 && dh <= 2.0 {
                            let k = (p1 + p2) / 2.0 * dh / 1000.0;
                            if is_peak_dt(&t1) {
                                pkv += k;
                            } else {
                                vlv += k;
                            }
                        }
                    }
                    pk = Some(round_n(pkv, 3));
                    vl = Some(round_n(vlv, 3));
                    cost = Some(round_n((pkv + vlv) * rate, 2));
                }
                _ => {
                    cost = Some(round_n(kwhv * rate, 2));
                }
            }
        } else {
            cost = None;
        }
        let age = base.last_change.get(name).map(|t| (now_t - t) as i64);
        let rigs_field: Vec<String> = cfg
            .map
            .get(name)
            .filter(|v| !v.is_empty())
            .cloned()
            .unwrap_or_else(|| auto_map(name, rig_names));
        out.plugs.insert(
            name.clone(),
            PlugSnap {
                power_w: p,
                counter_kwh: c,
                counter_age_s: age,
                kwh,
                cost,
                peak_kwh: pk,
                valley_kwh: vl,
                rigs: rigs_field,
            },
        );
    }

    let base_val = serde_json::to_value(&base).unwrap_or_else(|_| json!({}));
    let _ = save_json_atomic(&energy_base_path(), &base_val);

    out.rigs = allocate(&out.plugs, hashrate_by_rig, rig_names, &checked);
    for (nm, pl) in &out.plugs {
        if !checked.contains(nm) {
            // 未勾选不计入合计
            continue;
        }
        if let Some(pw) = pl.power_w {
            out.total_power_w += pw;
        }
        if let Some(k) = pl.kwh {
            out.total_kwh += k;
        }
        if let Some(c) = pl.cost {
            out.total_cost += c;
        }
    }
    out.total_kwh = round_n(out.total_kwh, 2);
    out.total_cost = round_n(out.total_cost, 2);
    out.total_power_w = round_n(out.total_power_w, 0);

    // 准确口径: 功率积分 (插排自带计数在云端更新不可靠, 仅作参考)
    let day0 = Local::now().date_naive().and_hms_opt(0, 0, 0).unwrap_or_default();
    let (tp, tv, tt) = integrate_breakdown(Some(day0), &samples);
    out.today_kwh = tt;
    out.today_peak_kwh = tp;
    out.today_valley_kwh = tv;
    out.today_cost = round_n(tt * rate, 2);
    let (pp, pv, pt) = match start_dt {
        Some(sd) => integrate_breakdown(Some(sd), &samples),
        None => (tp, tv, tt),
    };
    out.period_kwh = pt;
    out.period_peak_kwh = pp;
    out.period_valley_kwh = pv;
    out.period_cost = round_n(pt * rate, 2);
    out
}

/// 重新开始计费: 清空基线, 下次读取即为新起点 (电价/映射保留)。
pub fn reset_baseline() -> bool {
    let _ = save_json_atomic(
        &energy_base_path(),
        &json!({"counters": {}, "counters_ts": {}, "seen_max": {}, "last_change": {}}),
    );
    true
}

// ---------------------------------------------------------------- 区间报表

/// 按本地采样统计任意区间的用电量与电费 (峰谷分开计价)。
/// 返回 (文本行列表, 汇总 {"kwh":..,"cost":..} 或空对象)。数据源 = 本地 energy.csv。
pub fn range_report(start_s: &str, end_s: &str) -> (Vec<String>, Value) {
    let cfg = load_cfg();
    let price = cfg.price; // 峰价 (展示用)
    let vp = valley_price(&cfg); // 谷价 (展示用)
    let rate = blended_rate(&cfg); // 统一按加权均价计价 (用户定)

    let parse = |s: &str, end: bool| -> Option<NaiveDateTime> {
        let s = s.trim();
        for fmt in ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"] {
            if let Ok(dt) = NaiveDateTime::parse_from_str(s, fmt) {
                return Some(dt);
            }
        }
        NaiveDate::parse_from_str(s, "%Y-%m-%d")
            .ok()
            .map(|d| {
                if end {
                    d.and_hms_opt(23, 59, 59).unwrap_or_else(|| d.and_hms_opt(0, 0, 0).unwrap())
                } else {
                    d.and_hms_opt(0, 0, 0).unwrap()
                }
            })
    };

    let (Some(t0), Some(t1)) = (parse(start_s, false), parse(end_s, true)) else {
        return (
            vec!["时间格式不对，示例：2026-11-04 或 2026-11-04 08:00".into()],
            json!({}),
        );
    };

    let mut per = load_samples();
    let first_ts = per
        .values()
        .filter(|v| !v.is_empty())
        .map(|v| v[0].ts)
        .min();
    for xs in per.values_mut() {
        xs.retain(|x| x.ts >= t0 && x.ts <= t1);
    }
    per.retain(|_, v| !v.is_empty());

    let mut out = vec![format!(
        "统计区间：{} → {}      计价均价 {} 元/度（峰 {}/谷 {} 按 13h/11h 加权）",
        t0.format("%Y-%m-%d %H:%M:%S"),
        t1.format("%Y-%m-%d %H:%M:%S"),
        round_n(rate, 4),
        price,
        vp
    )];
    out.push(String::new());
    if per.is_empty() {
        out.push("这段时间没有本地记录。".into());
        if let Some(ft) = first_ts {
            out.push(format!(
                "本地记录从 {} 开始；更早的用量云端没有可查接口。",
                ft.format("%Y-%m-%d %H:%M")
            ));
        }
        return (out, json!({}));
    }

    out.push(format!(
        "{:<22} {:>10} {:>12} {:>11} {:>9}",
        "设备", "用电(度)", "插排自报(度)", "平均功率W", "电费(元)"
    ));
    let mut total_k = 0.0f64;
    let mut total_c = 0.0f64;
    let mut total_pk = 0.0f64;
    let mut total_vl = 0.0f64;
    let mut hours: HashMap<String, HashMap<String, f64>> = HashMap::new();
    let mut devs: Vec<&String> = per.keys().collect();
    devs.sort();
    for d in devs {
        let rs = &per[d];
        if rs.len() < 2 {
            continue;
        }
        // 梯形积分 (准确): 相邻样本, 断档不补; 峰谷分开
        let (mut k, mut pk, mut vl) = (0.0f64, 0.0f64, 0.0f64);
        for w in rs.windows(2) {
            let dts = w[1]
                .ts
                .signed_duration_since(w[0].ts)
                .num_seconds() as f64
                / 3600.0;
            if dts <= 0.0 || dts > 2.0 {
                continue;
            }
            let kwh = (w[0].power_w + w[1].power_w) / 2.0 * dts / 1000.0;
            k += kwh;
            if is_peak_dt(&w[0].ts) {
                pk += kwh;
            } else {
                vl += kwh;
            }
            let hk = w[0].ts.format("%m-%d %H时").to_string();
            hours
                .entry(hk)
                .or_default()
                .entry(d.to_string())
                .and_modify(|e| *e += kwh)
                .or_insert(kwh);
        }
        let cost = (pk + vl) * rate;
        total_k += k;
        total_c += cost;
        total_pk += pk;
        total_vl += vl;
        // 插排自报增量 (参考): 只增口径
        let cs: Vec<f64> = rs.iter().filter_map(|x| x.counter).collect();
        let cdelta = if cs.len() >= 2 {
            cs.iter().cloned().fold(f64::MIN, f64::max)
                - cs.iter().cloned().fold(f64::MAX, f64::min)
        } else {
            0.0
        };
        let avg_p = rs.iter().map(|x| x.power_w).sum::<f64>() / rs.len() as f64;
        let d22: String = d.chars().take(22).collect();
        out.push(format!(
            "{:<22} {:>10.3} {:>12.3} {:>11.0} {:>9.2}",
            d22, k, cdelta, avg_p, cost
        ));
    }
    out.push(format!(
        "{:<22} {:>10.3} {:>12} {:>11} {:>9.2}",
        "合计", total_k, "", "", total_c
    ));
    out.push(format!(
        "（参考）峰电 {:.3} 度  谷电 {:.3} 度  → 按均价计 ¥{:.2}",
        total_pk, total_vl, total_c
    ));

    if !hours.is_empty() {
        out.push(String::new());
        out.push("按小时明细（度）".into());
        let mut hkeys: Vec<&String> = hours.keys().collect();
        hkeys.sort();
        for h in hkeys {
            let mut items: Vec<(&String, &f64)> = hours[h].iter().collect();
            items.sort_by(|a, b| a.0.cmp(b.0));
            let joined = items
                .iter()
                .map(|(x, v)| {
                    let x14: String = x.chars().take(14).collect();
                    format!("{x14}={v:.3}")
                })
                .collect::<Vec<_>>()
                .join("  ");
            out.push(format!("  {h}   {joined}"));
        }
    }
    (out, json!({"kwh": total_k, "cost": total_c}))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_valley_and_rate() {
        let cfg = EnergyCfg::default(); // price 0.55, valley None
        assert!((valley_price(&cfg) - 0.25).abs() < 1e-9);
        // (0.55*13 + 0.25*11)/24
        let r = blended_rate(&cfg);
        assert!((r - 0.4125).abs() < 1e-9, "rate={r}");
    }

    #[test]
    fn test_auto_map_prefix_guard() {
        let rigs = vec![
            "3070-1".to_string(),
            "3070-12".to_string(),
            "3900xt".to_string(),
        ];
        // '3070-12 3900xt' 含 3070-12 与 3900xt; '3070-1' 是 '3070-12' 的子串 → 被丢
        let m = auto_map("3070-12 3900xt", &rigs);
        assert_eq!(m, vec!["3070-12".to_string(), "3900xt".to_string()]);
        // 单独 '3070-1 xxx' → 只有 3070-1
        let m2 = auto_map("3070-1 box", &rigs);
        assert_eq!(m2, vec!["3070-1".to_string()]);
    }

    #[test]
    fn test_is_peak_boundaries() {
        let d = |h: u32| {
            NaiveDate::from_ymd_opt(2026, 12, 19)
                .unwrap()
                .and_hms_opt(h, 0, 0)
                .unwrap()
        };
        assert!(is_peak_dt(&d(8)));
        assert!(is_peak_dt(&d(20)));
        assert!(!is_peak_dt(&d(21)));
        assert!(!is_peak_dt(&d(7)));
        assert!(!is_peak_dt(&d(0)));
    }

    #[test]
    fn test_integrate_gap_and_peak_split() {
        let mk = |h: i64, p: f64| Sample {
            ts: NaiveDate::from_ymd_opt(2026, 12, 19)
                .unwrap()
                .and_hms_opt(0, 0, 0)
                .unwrap()
                + chrono::Duration::hours(h),
            power_w: p,
            counter: None,
        };
        let mut per: HashMap<String, Vec<Sample>> = HashMap::new();
        // 8:00→9:00 全峰 1000W → 1.0 度; 9:00→12:00 断档 3h 不补; 20:00→21:00 峰谷分界
        per.insert(
            "a".into(),
            vec![mk(8, 1000.0), mk(9, 1000.0), mk(12, 1000.0), mk(20, 500.0), mk(21, 500.0)],
        );
        let (pk, vl, tt) = integrate_breakdown(None, &per);
        // 8-9 点 (1.0 度) + 20-21 点 (0.5 度, t1=20 仍在峰段 [8,21)) = 1.5; 断档不补
        assert!((pk - 1.5).abs() < 1e-9, "peak={pk}");
        assert!((vl - 0.0).abs() < 1e-9, "valley={vl}");
        assert!((tt - 1.5).abs() < 1e-9);
    }
}