//! 日志体检 + 矿池视图 (对应 minermon.py 的 HEALTH_RULES / analyze_miner /
//! share_stats / build_pool_view)。规则文案与 Python 版逐字一致。
use crate::pool::{Identity, PoolData};
use crate::shares::ShareStats;
use crate::util::{fmt_hs, hhmmss, norm_bdf};
use regex::Regex;
use serde::Serialize;
use serde_json::{json, Map, Value};
use std::sync::OnceLock;
use std::time::{SystemTime, UNIX_EPOCH};

pub const OFFLINE_SEC: f64 = 15.0;
/// 内核致命告警多久没复发就不再算"异常"。
pub const FATAL_ALERT_TTL: f64 = 3600.0;
/// 心跳超时(秒): 实时模式正常 0.2s 一次。
pub const DEAD_SEC: f64 = 60.0;
/// 故意从 nvidia 驱动手里摘掉的卡 (pci-stub): 体检按「已知排除」处理。
pub const STUBBED_BDFS: [(&str, &[&str]); 1] = [("<矿机6>", &["08:00.0"])];

/// 体检只看日志的最近 N 行。
pub const HEALTH_TAIL_LINES: usize = 300;
/// 体检结果缓存时长(秒)。
pub const HEALTH_TTL: f64 = 3.0;

pub const RESTART_MIN_DROP: f64 = 300.0;
pub const RESTART_WINDOW_SEC: f64 = 600.0;
pub const RESTART_BAD_COUNT: usize = 2;
pub const REBOOT_WARN_SEC: f64 = 300.0;

pub const SHARE_REJECT_WARN_PCT: f64 = 5.0;
pub const SHARE_REJECT_MIN_SAMPLE: i64 = 50;

pub fn now_f() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

// ---------------------------------------------------------------- 日志规则

/// (级别, 正则, 人话说明). bad = 必须处理; warn = 存疑。与 Python 版逐字一致。
const HEALTH_RULES: [(&str, &str, &str); 15] = [
    (
        "bad",
        r"CUDA device enumeration returned 0 GPUs",
        "矿工枚举不到显卡 (会只挖 device 0)",
    ),
    (
        "bad",
        r"FAULT during startup|retiring this GPU|all GPUs retired",
        "矿工启动即故障, 有卡被退役",
    ),
    (
        "bad",
        r"Xid|GPU has fallen off the bus|fallen off the bus",
        "显卡掉线 (Xid / 供电 / PCIe)",
    ),
    (
        "bad",
        r"驱动只认出|只认出 \d+ 张|PCI 上有 \d+ 张",
        "多卡没认全 (驱动只认出部分显卡)",
    ),
    (
        "bad",
        r"\[Hardware Error\]|Machine check exception|Machine check events logged|EDAC MC\d+:.*\b(CE|UE)\b",
        "硬件错误 (MCE / 内存 ECC)",
    ),
    ("bad", r"EXT4-fs error|ext4-fs error|I/O error", "文件系统 / 磁盘错误"),
    ("bad", r"Out of memory|oom-kill", "内存耗尽 (进程被 OOM 杀掉)"),
    (
        "warn",
        r"thermal throttle:?\s*(?:paus|resum)",
        "触发了过热保护 (有卡被暂停/恢复)",
    ),
    (
        "warn",
        r"thermal throttle disabled",
        "读不到 GPU 温度 → 过热保护被关闭 (多为驱动未就绪)",
    ),
    (
        "warn",
        r"Temperature above threshold|thermal.*critical",
        "温度触及阈值",
    ),
    (
        "warn",
        r"nvidia-uvm kernel module was not created",
        "驱动 nvidia-uvm 模块缺失 (CUDA 会不可用)",
    ),
    (
        "warn",
        r"memory-clock activation failed|clock-query device initialization failed",
        "超频/锁频未生效 (驱动未就绪)",
    ),
    ("warn", r"拉起矿工", "看门狗重启过矿工 (有过崩溃/退出)"),
    ("warn", r"no shares", "还没有被接受的份额"),
    (
        "warn",
        r"driver installed.*0 gpus|install OK: 0 GPU",
        "驱动装完但认出 0 张卡",
    ),
];

struct CompiledRule {
    bad: bool,
    re: Regex,
    desc: &'static str,
}

fn rules() -> &'static Vec<CompiledRule> {
    static R: OnceLock<Vec<CompiledRule>> = OnceLock::new();
    R.get_or_init(|| {
        HEALTH_RULES
            .iter()
            .map(|(lv, rx, desc)| CompiledRule {
                bad: *lv == "bad",
                re: Regex::new(&format!("(?i){rx}")).unwrap(),
                desc,
            })
            .collect()
    })
}

fn re_share() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"Total\s+[\d.]+\s+\S+\s+(\d+)\s*/\s*(\d+)").unwrap())
}

fn re_shutdown() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"INFO\s+shutting down").unwrap())
}

fn re_thermal_th() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"thermal throttle enabled: pause\s*≥\s*(\d+)").unwrap())
}

/// 从矿工状态行解析 (接受, 拒绝)。取最后一条; 解析不到返回 None。
pub fn share_stats(log_lines: &[String]) -> Option<(i64, i64)> {
    let mut acc: Option<i64> = None;
    let mut rej: Option<i64> = None;
    for ln in log_lines {
        if let Some(c) = re_share().captures(ln) {
            acc = c[1].parse().ok();
            rej = c[2].parse().ok();
        }
    }
    match (acc, rej) {
        (Some(a), Some(r)) => Some((a, r)),
        _ => None,
    }
}

// ---------------------------------------------------------------- 矿池视图

/// 矿池/本地算力对比视图 (对应 build_pool_view; 纯读内存, 不发网络请求)。
#[derive(Clone, Debug, Default, Serialize)]
pub struct PoolView {
    pub provider: String,
    pub wallet: String,
    pub worker: String,
    pub matched: String,
    pub hs_30m: Option<f64>,
    pub hs_3h: Option<f64>,
    pub hs_24h: Option<f64>,
    pub ratio: Option<f64>,
    pub ratio_24h: Option<f64>,
    pub valid: Value,
    pub stale: Value,
    pub invalid: Value,
    pub ts: f64,
    pub error: String,
    pub age: Option<i64>,
}

pub fn build_pool_view(
    pool_data: Option<&PoolData>,
    ident: Option<&Identity>,
    display: &str,
    name: &str,
    hashrate_hs: Option<f64>,
) -> Option<PoolView> {
    let pd = pool_data?;
    let ident = ident?;
    if ident.wallet.is_empty() {
        return None;
    }
    // 匹配优先级: ① 日志里的 worker 精确相等 ② 本机显示名/上报名精确相等。
    // 都不中 → matched="": 宁可显示 '-' 也绝不模糊匹配。
    let mut wname = String::new();
    let mut w: Option<&crate::pool::WorkerStat> = None;
    for cand in [ident.worker.as_str(), display, name] {
        if !cand.is_empty() {
            if let Some(hit) = pd.workers.get(cand) {
                wname = cand.to_string();
                w = Some(hit);
                break;
            }
        }
    }
    let hs30 = w.and_then(|x| x.hs_30m);
    let hs3 = w.and_then(|x| x.hs_3h);
    let hs24 = w.and_then(|x| x.hs_24h);
    let local = hashrate_hs;
    let mut ratio = None;
    let mut ratio_24h = None;
    if let Some(lv) = local {
        if lv.is_finite() && lv > 0.0 {
            ratio = hs30.map(|v| v / lv);
            ratio_24h = hs24.map(|v| v / lv);
        }
    }
    Some(PoolView {
        provider: ident.provider.clone(),
        wallet: ident.wallet.clone(),
        worker: ident.worker.clone(),
        matched: wname,
        hs_30m: hs30,
        hs_3h: hs3,
        hs_24h: hs24,
        ratio,
        ratio_24h,
        valid: w.map(|x| x.valid.clone()).unwrap_or(Value::Null),
        stale: w.map(|x| x.stale.clone()).unwrap_or(Value::Null),
        invalid: w.map(|x| x.invalid.clone()).unwrap_or(Value::Null),
        ts: pd.ts,
        error: pd.error.clone(),
        age: if pd.ts > 0.0 {
            Some((now_f() - pd.ts) as i64)
        } else {
            None
        },
    })
}

/// 矿池侧汇总 (对应 pool_total): 只统计匹配上 worker 且在线的矿机。
pub fn pool_total(rows: &[Value]) -> Value {
    let mut hs30 = 0.0f64;
    let mut hs3 = 0.0f64;
    let mut hs24 = 0.0f64;
    let mut local = 0.0f64;
    let mut n = 0usize;
    let mut errors: Vec<String> = Vec::new();
    for r in rows {
        let online = r.get("online").and_then(|v| v.as_bool()).unwrap_or(false);
        if !online {
            continue;
        }
        let Some(p) = r.get("pool").filter(|v| !v.is_null()) else {
            continue;
        };
        let matched = p.get("matched").and_then(|v| v.as_str()).unwrap_or("");
        if matched.is_empty() {
            continue;
        }
        n += 1;
        if let Some(v) = p.get("hs_30m").and_then(|v| v.as_f64()) {
            hs30 += v;
        }
        if let Some(v) = p.get("hs_3h").and_then(|v| v.as_f64()) {
            hs3 += v;
        }
        if let Some(v) = p.get("hs_24h").and_then(|v| v.as_f64()) {
            hs24 += v;
        }
        if let Some(v) = r.get("hashrate_hs").and_then(|v| v.as_f64()) {
            local += v;
        }
        let err = p.get("error").and_then(|v| v.as_str()).unwrap_or("");
        if !err.is_empty() {
            let nm = r
                .get("name")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .or_else(|| r.get("key").and_then(|v| v.as_str()))
                .unwrap_or("");
            errors.push(format!("{nm}: {err}"));
        }
    }
    json!({
        "hs_30m": hs30, "hs_3h": hs3, "hs_24h": hs24,
        "local_hs": local,
        "ratio": if local > 0.0 { Some(hs30 / local) } else { None },
        "ratio_24h": if local > 0.0 { Some(hs24 / local) } else { None },
        "miners": n,
        "errors": errors,
    })
}

// ---------------------------------------------------------------- 体检

/// 体检结论 (对应 analyze_miner 返回 dict; generated_at 由打时刻函数补)。
#[derive(Clone, Debug, Serialize)]
pub struct HealthOut {
    pub level: String,
    pub title: String,
    pub reasons: Vec<String>,
    pub pool: Vec<String>,
    pub generated_at: f64,
}

/// 体检需要的告警轻量视图。
pub struct AlertLite {
    pub level: String,
    pub kind: String,
    pub ts: Option<f64>,
    pub seen_ts: Option<f64>,
}

/// analyze_miner 的输入 (core.rs 从 MinerState 摘出来)。
pub struct AnalyzeInput<'a> {
    pub name: &'a str,
    pub last_seen: f64,
    pub hashrate_hs: Option<f64>,
    pub gpus: &'a [Value],
    pub links: &'a [Value],
    pub driver: &'a Value,
    /// 超频配置。用来数「配置里预期有几张卡」——`oc.gpu_core` / `oc.gpu_cap`
    /// 是逗号分隔的逐卡列表, 列表长度就是装机时告诉面板的卡数。
    /// <矿机2> 那次: 配了 5 个值但 nvidia-smi 认 0 张, 只看 driver 是发现不了的。
    pub oc: &'a Value,
    pub restarts: &'a [f64],
    pub sys_uptime_s: Option<f64>,
    pub cpu_temp: Option<f64>,
    pub mem_used_mb: Option<f64>,
    pub mem_total_mb: Option<f64>,
    pub alerts: &'a [AlertLite],
    pub pool_view: Option<PoolView>,
    pub share_stats_now: Option<ShareStats>,
}

/// Python 的 %g 格式化 (2.5 → "2.5", 5.0 → "5")。
fn fmt_g(v: f64) -> String {
    if v.fract() == 0.0 && v.abs() < 1e15 {
        format!("{}", v as i64)
    } else {
        format!("{v}")
    }
}

fn vnum(v: &Value) -> Option<f64> {
    v.as_f64()
}

fn stubbed_for(name: &str) -> Vec<String> {
    let key = name.trim().to_lowercase();
    STUBBED_BDFS
        .iter()
        .find(|(k, _)| *k == key)
        .map(|(_, v)| v.iter().map(|s| norm_bdf(s)).collect())
        .unwrap_or_default()
}

/// 对一台矿机做体检 (日志规则 + 遥测规则)。log_tail 是最近 HEALTH_TAIL_LINES 行。
pub fn analyze_with_log(
    m: &AnalyzeInput,
    log_tail: &[String],
    offline_sec: f64,
    dead_sec: f64,
) -> HealthOut {
    let mut reasons_bad: Vec<String> = Vec::new();
    let mut reasons_warn: Vec<String> = Vec::new();

    // --- 日志文本规则 (只看最近 HEALTH_TAIL_LINES 行) ---
    let text = log_tail.join("\n");
    for rule in rules().iter() {
        if rule.re.is_match(&text) {
            if rule.bad {
                reasons_bad.push(rule.desc.to_string());
            } else {
                reasons_warn.push(rule.desc.to_string());
            }
        }
    }

    // --- 遥测规则 ---
    let gpus = m.gpus;
    if m.last_seen <= 0.0 {
        reasons_warn.push("从未上报过数据".into());
    } else {
        let age = now_f() - m.last_seen;
        if age > dead_sec {
            reasons_bad.push(format!("心跳中断 {age:.0} 秒 (疑似断电/死机)"));
        } else if age > offline_sec {
            reasons_warn.push(format!("超过 {age:.0} 秒没上报"));
        }
    }

    let hr = m.hashrate_hs;
    match hr {
        Some(v) if v <= 0.0 => reasons_bad.push("算力为 0".into()),
        None if !gpus.is_empty() => reasons_warn.push("读不到算力".into()),
        _ => {}
    }

    for g in gpus {
        if let Some(t) = g.get("temp").and_then(vnum) {
            let idx = g
                .get("index")
                .map(display_value)
                .unwrap_or_else(|| "None".into());
            if t >= 85.0 {
                reasons_bad.push(format!("GPU{idx} 温度 {}°C 过高", t as i64));
            } else if t >= 80.0 {
                reasons_warn.push(format!("GPU{idx} 温度 {}°C 偏高", t as i64));
            }
        }
    }

    // --- PCIe 链路健康 (降速 / 降宽 / AER 错误) ---
    let stub = stubbed_for(m.name);
    let mut links: Vec<&Value> = m.links.iter().collect();
    if !stub.is_empty() {
        links.retain(|x| {
            let bdf = x.get("bdf").and_then(|v| v.as_str()).unwrap_or("");
            !stub.contains(&norm_bdf(bdf))
        });
    }
    if !links.is_empty() {
        let spd = |v: &Value| -> f64 {
            v.as_str()
                .and_then(|s| s.split_whitespace().next())
                .and_then(|t| t.parse::<f64>().ok())
                .unwrap_or(0.0)
        };
        let spds: Vec<f64> = links.iter().map(|x| spd(x.get("speed").unwrap_or(&Value::Null))).collect();
        let good: Vec<f64> = spds.iter().cloned().filter(|s| *s > 0.0).collect();
        let top = good.iter().cloned().fold(0.0f64, f64::max);
        if top > 0.0 {
            for (x, s) in links.iter().zip(spds.iter()) {
                if *s > 0.0 && *s < top {
                    let bdf = x.get("bdf").and_then(|v| v.as_str()).unwrap_or("null");
                    reasons_warn.push(format!(
                        "PCIe 链路降级: {bdf} 只跑 {}GT/s (本机最高 {}GT/s) —— 线/接口接触不良",
                        fmt_g(*s),
                        fmt_g(top)
                    ));
                }
            }
        }
        // 宽度: 同机多数是 1 就不报; 有比多数更窄的才报
        let width_of = |x: &Value| -> Option<i64> {
            let v = x.get("width")?;
            let s = match v {
                Value::String(s) => s.clone(),
                Value::Number(n) => n.to_string(),
                _ => return None,
            };
            if !s.is_empty() && s.chars().all(|c| c.is_ascii_digit()) {
                s.parse().ok()
            } else {
                None
            }
        };
        let wid: Vec<i64> = links.iter().filter_map(|x| width_of(x)).collect();
        if wid.len() >= 2 {
            let wm = *wid.iter().max().unwrap();
            let distinct: std::collections::HashSet<i64> = wid.iter().cloned().collect();
            if wm > 0 && distinct.len() > 1 {
                let width_map: Map<String, Value> = links
                    .iter()
                    .filter_map(|x| {
                        let bdf = x.get("bdf").and_then(|v| v.as_str())?.to_string();
                        Some((bdf.clone(), x.get("width")?.clone()))
                    })
                    .collect();
                for x in &links {
                    if let Some(w) = width_of(x) {
                        if w < wm {
                            let bdf = x.get("bdf").and_then(|v| v.as_str()).unwrap_or("null");
                            let wv = width_map.get(bdf).map(display_value).unwrap_or_default();
                            reasons_warn.push(format!(
                                "PCIe 链路宽度不足: {bdf} x{wv} (本机最高 x{wm})"
                            ));
                        }
                    }
                }
            }
        }
        // AER 可纠错错误: 端点 + 上游口 都看
        for x in &links {
            let nodes: [( &str, &Value); 2] = [
                ("", x),
                ("上游口 ", x.get("up").unwrap_or(&Value::Null)),
            ];
            for (tag, node) in nodes {
                let aer = node.get("aer").unwrap_or(&Value::Null);
                let Some(obj) = aer.as_object() else { continue };
                let mut bad: Vec<(String, i64)> = obj
                    .iter()
                    .filter_map(|(k, v)| v.as_i64().filter(|n| *n > 0).map(|n| (k.clone(), n)))
                    .collect();
                if !bad.is_empty() {
                    bad.sort_by(|a, b| a.0.cmp(&b.0));
                    bad.truncate(3);
                    let txt = bad
                        .iter()
                        .map(|(k, v)| format!("{k}={v}"))
                        .collect::<Vec<_>>()
                        .join(", ");
                    let nbdf = node
                        .get("bdf")
                        .and_then(|v| v.as_str())
                        .filter(|s| !s.is_empty())
                        .or_else(|| x.get("bdf").and_then(|v| v.as_str()))
                        .unwrap_or("null");
                    reasons_warn.push(format!(
                        "PCIe 链路错误: {tag}{nbdf} {txt} (可纠错)"
                    ));
                }
            }
        }
        // 总线上有卡但驱动没认到 → 明确点名是哪一张
        let drv_set: std::collections::HashSet<String> = gpus
            .iter()
            .filter_map(|g| g.get("bus_id").and_then(|v| v.as_str()))
            .filter(|s| !s.is_empty())
            .map(norm_bdf)
            .collect();
        if !drv_set.is_empty() {
            let mut miss: Vec<String> = links
                .iter()
                .filter_map(|x| x.get("bdf").and_then(|v| v.as_str()))
                .map(norm_bdf)
                .filter(|b| !drv_set.contains(b))
                .collect();
            if !miss.is_empty() {
                miss.sort();
                miss.truncate(3);
                reasons_bad.push(format!(
                    "总线上的 {} 未被驱动认到 (枚举到但 probe 失败)",
                    miss.join(", ")
                ));
            }
        }
    }

    // --- 驱动/显卡就绪状态 ---
    let drv = m.driver;
    if let Some(dobj) = drv.as_object().filter(|o| !o.is_empty()) {
        let nv = dobj.get("pci_nv").and_then(|v| v.as_i64()).unwrap_or(0);
        let g_count = dobj.get("gpus").and_then(|v| v.as_i64());
        let smi = dobj.get("nvidia_smi").and_then(|v| v.as_bool()).unwrap_or(false);
        if nv == 0 {
            reasons_bad.push(
                "PCI 上找不到任何显卡 (0 个 NVIDIA 设备) —— 不是驱动问题: \
BIOS 里 Init Display First 要设 PEG(有核显的板子常默认 IGD)、\
开启 Above 4G Decoding; 并检查卡是否插到底 / riser 供电 / 插槽"
                    .into(),
            );
        } else if !smi {
            reasons_bad.push(format!(
                "检测到 {} 个显卡设备, 但 nvidia-smi 不可用 —— 驱动未就绪\
(首次开机装驱动需 5-15 分钟; 若持续超时, 看 /var/lib/imgtool-logs/\
gpu-install.log)",
                nv / 2
            ));
        } else if g_count == Some(0) {
            reasons_bad.push("驱动在但认出 0 张卡 —— MMIO/插槽/供电问题, 查 gpu-install.log".into());
        } else if let Some(g) = g_count {
            let expect = nv / 2 - stub.len() as i64;
            if expect > g {
                reasons_warn.push(format!(
                    "PCI 上有 {expect} 张卡, 驱动只认出 {g} 张 (差 {} 张) —— \
常见是 MMIO 不足(需 pci=realloc=on 并重启)或 riser 接触不良",
                    expect - g
                ));
            }
        }
    }

    // --- 三方卡数对照: 配置预期 vs PCI 枚举 vs nvidia-smi 认出 ---
    // 上面那段比的是 driver.gpus(PCI 视角), 会漏掉「PCI 看得见但驱动认不出」
    // 这一档。实测 <矿机2> 换卡后: 配了 5 个逐卡值, 但 pci_nv=2(只 1 张上总线),
    // 而那 1 张 RmInitAdapter 失败 → nvidia-smi -L = "No devices found" → 行数据
    // gpus=0。三段数字各指不同故障, 光看面板的「0 张」分不出来。
    {
        // `nv` 只在上面那个 if-let 里有效, 这里从原始 json 重算一次
        let pci_cards = drv
            .as_object()
            .and_then(|o| o.get("pci_nv"))
            .and_then(|v| v.as_i64())
            .unwrap_or(0)
            / 2;
        let smi_cards = m.gpus.len() as i64;
        // 配置里有几张卡: gpu_core / gpu_cap 是逗号分隔的逐卡列表, 取最长的
        let cfg_cards = ["gpu_core", "gpu_cap"]
            .iter()
            .filter_map(|k| m.oc.get(*k).and_then(|v| v.as_str()))
            .map(|s| s.split(',').filter(|x| !x.trim().is_empty()).count())
            .max()
            .unwrap_or(0) as i64;

        if cfg_cards > 0 && smi_cards < cfg_cards {
            let diff = cfg_cards - smi_cards;
            if pci_cards == 0 {
                reasons_bad.push(format!(
                    "配置里预期 {cfg_cards} 张卡, 但 PCI 总线上一张都没枚举到 \
(差 {diff}) —— 先查硬件: 卡是否插到底 / riser 供电 / BIOS 的 Above 4G Decoding",
                ));
            } else if pci_cards < cfg_cards {
                reasons_bad.push(format!(
                    "配置里预期 {cfg_cards} 张卡, PCI 总线只枚举到 {pci_cards} 张 \
(有 {} 张连总线都没上), nvidia-smi 认出 {smi_cards} 张 —— 没上总线的那几张查 \
插槽/供电/riser; 上了的那几张查 dmesg 的 NVRM 报错",
                    cfg_cards - pci_cards,
                ));
            } else {
                reasons_bad.push(format!(
                    "PCI 总线枚举到 {pci_cards} 张, 但 nvidia-smi 只认出 {smi_cards} 张 \
(差 {diff}) —— 是「上了总线但驱动没认起来」(RmInitAdapter 失败), 常见于 BAR1/MMIO \
地址窗口不够(大 BAR 卡多张时尤其); 查 dmesg 里的 NVRM / bar1 报错",
                ));
            }
        }
    }

    // --- 重启频率 ---
    let now = now_f();
    let rl: Vec<f64> = m
        .restarts
        .iter()
        .cloned()
        .filter(|t| now - t <= RESTART_WINDOW_SEC)
        .collect();
    if rl.len() >= RESTART_BAD_COUNT {
        reasons_bad.push(format!(
            "矿工在 {} 分钟内重启 {} 次 (最近一次 {} 秒前) —— 典型是看门狗误判\
或进程崩溃循环, 会持续丢算力",
            (RESTART_WINDOW_SEC / 60.0) as i64,
            rl.len(),
            (now - rl[rl.len() - 1]) as i64
        ));
    } else if rl.len() == 1 {
        reasons_warn.push(format!(
            "矿工 {} 分钟前重启过 1 次",
            ((now - rl[0]) / 60.0) as i64
        ));
    }

    if let Some(su) = m.sys_uptime_s {
        if su < REBOOT_WARN_SEC {
            reasons_warn.push(format!(
                "整机刚启动 {} 秒 (刚重启过; 若反复出现说明在重启循环)",
                su as i64
            ));
        }
    }

    // 日志里出现"干净关闭" = 矿工被主动停掉 (崩溃不会打这行)
    if re_shutdown().is_match(&text) {
        reasons_warn.push("日志里有 shutting down —— 矿工是被主动停掉的, 不是崩溃".into());
    }

    // 过热保护阈值是否设得形同虚设 (如 200°C)
    if let Some(c) = re_thermal_th().captures(&text) {
        if let Ok(cap) = c[1].parse::<i64>() {
            if cap >= 110 {
                reasons_warn.push(format!(
                    "过热保护阈值 {cap}°C 过高 (基本等于没保护, 建议 105°C 左右)"
                ));
            }
        }
    }

    // 份额拒绝率: 少量拒绝正常, 超过 5% 才提示
    if let Some((acc, rej)) = share_stats(log_tail) {
        let tot = acc + rej;
        if tot >= SHARE_REJECT_MIN_SAMPLE {
            let pct = rej as f64 * 100.0 / tot as f64;
            if pct > SHARE_REJECT_WARN_PCT {
                reasons_warn.push(format!(
                    "份额拒绝率 {pct:.1}% (超过 {SHARE_REJECT_WARN_PCT:.0}%, 共 {rej} 拒 / {acc} 接受)"
                ));
            }
        }
    }

    if let Some(ct) = m.cpu_temp {
        if ct >= 90.0 {
            reasons_bad.push(format!("CPU 温度 {ct:.0}°C 过高"));
        } else if ct >= 80.0 {
            reasons_warn.push(format!("CPU 温度 {ct:.0}°C 偏高"));
        }
    }

    if let (Some(mu), Some(mt)) = (m.mem_used_mb, m.mem_total_mb) {
        if mu > 0.0 && mt > 0.0 {
            let pct = (mu * 100.0 / mt) as i64; // Python 整除
            if pct >= 92 {
                reasons_warn.push(format!("内存占用 {pct}% (接近耗尽)"));
            }
        }
    }

    // 内核致命告警 (只报最近 1 小时内的)
    let now_ts = now_f();
    for a in m.alerts {
        if a.level == "fatal" {
            let ats = a.ts.or(a.seen_ts).unwrap_or(0.0);
            if ats > 0.0 && (now_ts - ats) > FATAL_ALERT_TTL {
                continue;
            }
            let kind = if a.kind.is_empty() { "硬件错误" } else { &a.kind };
            let suffix = if ats > 0.0 {
                format!("  〔{}〕", hhmmss(Some(ats)))
            } else {
                String::new()
            };
            reasons_bad.push(format!("内核告警: {kind}{suffix}"));
        }
    }

    // --- 矿池/本地算力占比 (不进 reasons, 单独 pool notes) ---
    let mut pool_notes: Vec<String> = Vec::new();
    if let (Some(pv), Some(hrv)) = (&m.pool_view, hr) {
        if let Some(ratio) = pv.ratio {
            if hrv.is_finite() && hrv > 0.0 {
                let pct = ratio * 100.0;
                if pct < 85.0 {
                    pool_notes.push(format!(
                        "矿池算力只有本地的 {pct:.0}% (矿池30分钟均值 {} vs 本地 {}) \
—— 份额在途丢失/被拒, 查 stale 与延迟",
                        fmt_hs(pv.hs_30m),
                        fmt_hs(Some(hrv))
                    ));
                } else if pct > 115.0 {
                    pool_notes.push(format!(
                        "矿池算力比本地高 {:.0}% (矿池30分钟均值 {} vs 本地 {}) \
—— 本地读数偏低或矿池在平滑/别的 worker 同名",
                        pct - 100.0,
                        fmt_hs(pv.hs_30m),
                        fmt_hs(Some(hrv))
                    ));
                }
            }
        }
    }

    // --- 份额过时 (stale) 监控 ---
    if let Some(st) = &m.share_stats_now {
        if let Some(pct_1h) = st.pct_1h {
            if pct_1h > 2.0 {
                reasons_warn.push(format!(
                    "近1小时份额过时 {pct_1h:.1}%（{} 过时 / {} 接受）—— 线路延迟偏高，可考虑按矿机换专线",
                    st.stale_1h, st.acc_1h
                ));
            }
        }
        if let Some(max_lat) = st.max_lat_24h {
            if max_lat > 10000 {
                reasons_warn.push(format!(
                    "24h内出现过时份额峰值延迟 {:.0} 秒 —— 线路抖动",
                    max_lat as f64 / 1000.0
                ));
            }
        }
    }

    // --- 汇总 ---
    let generated_at = now_f();
    if !reasons_bad.is_empty() {
        let mut reasons = reasons_bad;
        reasons.extend(reasons_warn);
        HealthOut {
            level: "bad".into(),
            title: "异常".into(),
            reasons,
            pool: pool_notes,
            generated_at,
        }
    } else if !reasons_warn.is_empty() {
        HealthOut {
            level: "warn".into(),
            title: "存疑".into(),
            reasons: reasons_warn,
            pool: pool_notes,
            generated_at,
        }
    } else {
        HealthOut {
            level: "good".into(),
            title: "良好".into(),
            reasons: Vec::new(),
            pool: pool_notes,
            generated_at,
        }
    }
}

fn display_value(v: &Value) -> String {
    match v {
        Value::Null => "None".into(),
        Value::String(s) => s.clone(),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                format!("{i}")
            } else {
                format!("{n}")
            }
        }
        other => other.to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_share_stats_last_wins() {
        let lines = vec![
            "Total  100.0 TH/s  10 / 1  eff 100.0%  700W".to_string(),
            "blah".to_string(),
            "Total  498.5 TH/s  1890 / 0  eff 100.0%  768W".to_string(),
        ];
        let (a, r) = share_stats(&lines).unwrap();
        assert_eq!((a, r), (1890, 0));
        assert!(share_stats(&["nothing".to_string()]).is_none());
    }

    #[test]
    fn test_rules_match_xid() {
        let text = "2026-12-01 kernel: NVRM: GPU has fallen off the bus";
        assert!(rules()[2].re.is_match(text));
        // 裸 MCE 启动信息不误报
        assert!(!rules()[4].re.is_match("MCE: In-kernel MCE decoding enabled."));
        // 真硬件错误要报
        assert!(rules()[4].re.is_match("[Hardware Error]: CPU 0: Machine Check Exception"));
    }

    #[test]
    fn test_pool_view_exact_match_only() {
        use crate::pool::{WorkerStat, POOL_TTL};
        let _ = POOL_TTL;
        let mut workers = std::collections::HashMap::new();
        workers.insert(
            "<矿机3>".to_string(),
            WorkerStat {
                hs_30m: Some(400e9),
                ..Default::default()
            },
        );
        let pd = PoolData {
            workers,
            ts: now_f(),
            error: String::new(),
        };
        let ident = Identity {
            wallet: "prl1x".into(),
            worker: "<矿机3>".into(),
            provider: "kryptex".into(),
            ..Default::default()
        };
        let pv = build_pool_view(Some(&pd), Some(&ident), "display", "name", Some(500e9)).unwrap();
        assert_eq!(pv.matched, "<矿机3>");
        assert!((pv.ratio.unwrap() - 0.8).abs() < 1e-9);
        // worker 对不上 → matched 空 (绝不模糊匹配)
        let ident2 = Identity {
            worker: "other-rig".into(),
            ..ident.clone()
        };
        let pv2 = build_pool_view(Some(&pd), Some(&ident2), "display", "name", Some(500e9)).unwrap();
        assert!(pv2.matched.is_empty());
        assert!(pv2.ratio.is_none());
    }
}