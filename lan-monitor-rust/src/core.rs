//! 核心状态: 矿机注册表 + 指令队列 (对应 minermon.py 的 MinerCore)。
//! 与 HTTP/GUI 解耦, 可单测。语义与 Python 版逐条对齐:
//!   · 机器主键 MAC 优先 (DHCP 换 IP 不产生幽灵行), 老 agent 无 mac 时回退 mid → ip;
//!   · 增量包 (heartbeat=false) 不覆盖遥测、不投递指令;
//!   · 指令只跟随状态包, 幂等指令双发 (_sent 标记), reboot/shutdown 单发;
//!   · 日志按矿机分文件落盘 + 32MB 轮转 + 内存环形缓冲;
//!   · 体检结果 3s TTL 缓存 + 理由"首次出现时刻"打刻。
use crate::config::logs_dir;
use crate::health::{
    self, AlertLite, AnalyzeInput, HealthOut, HEALTH_TAIL_LINES, HEALTH_TTL, OFFLINE_SEC,
    RESTART_MIN_DROP, DEAD_SEC,
};
use crate::history::{MinerHistory, MinerStaleDetector, StaleCheck};
use crate::pool::{self, Identity, PoolData, PoolWatcher};
use crate::shares::ShareTracker;
use crate::util::{fmt_hs_for, hhmmss, dur_cn, rotate_if_big, sanitize};
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet, VecDeque};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};

pub const DEFAULT_PORT: u16 = 8788;
pub const TAIL_LINES: usize = 2000;
pub const LOG_ROTATE_BYTES: u64 = 32 * 1024 * 1024;
/// 收集端日志轮转上限可用环境变量覆盖 (与 Python 版 MINERMON_LOG_MAX 一致)。
pub fn log_rotate_limit() -> u64 {
    std::env::var("MINERMON_LOG_MAX")
        .ok()
        .and_then(|s| s.parse().ok())
        .unwrap_or(LOG_ROTATE_BYTES)
}

pub fn now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

pub fn dbg_log(msg: &str) {
    eprintln!("[lanmon] {msg}");
}

// ---------------------------------------------------------------- 内部告警

#[derive(Clone, Debug)]
pub struct AlertRec {
    pub level: String,
    pub kind: String,
    pub line: String,
    pub ts: Option<f64>,
    pub seen_ts: Option<f64>,
}

impl AlertRec {
    fn to_value(&self) -> Value {
        json!({
            "level": self.level,
            "kind": self.kind,
            "line": self.line,
            "ts": self.ts,
            "seen_ts": self.seen_ts,
        })
    }
    fn lite(&self) -> AlertLite {
        AlertLite {
            level: self.level.clone(),
            kind: self.kind.clone(),
            ts: self.ts,
            seen_ts: self.seen_ts,
        }
    }
}

#[derive(Clone, Debug)]
pub struct StaleAlert {
    pub level: String,
    pub message: String,
    pub reasons: Vec<String>,
    pub time: f64,
}

impl StaleAlert {
    fn to_value(&self) -> Value {
        json!({
            "level": self.level,
            "message": self.message,
            "reasons": self.reasons,
            "time": self.time,
        })
    }
}

/// 待投递指令: cmd 是发给 agent 的 JSON (不含内部标记), sent 表示已投过一次。
#[derive(Clone, Debug)]
pub struct PendingCmd {
    pub cmd: Value,
    pub sent: bool,
}

// ---------------------------------------------------------------- 矿机状态

pub struct MinerState {
    pub key: String,
    pub name: String,
    /// 本地改名后的显示名 (不被上报覆盖)。
    pub display: Option<String>,
    pub ip: String,
    pub mac: String,
    pub mid: String,
    pub miner: String,
    pub last_seen: f64,
    pub last_report: f64,
    pub gpus: Vec<Value>,
    pub links: Vec<Value>,
    pub hashrate_hs: Option<f64>,
    pub hashrate_str: String,
    pub cpu_temp: Option<f64>,
    pub cpu_cores: Vec<Value>,
    pub cpu_pct: Option<f64>,
    pub cpu_threads: Option<i64>,
    pub load: Vec<Value>,
    pub mem_used_mb: Option<f64>,
    pub mem_total_mb: Option<f64>,
    pub oc: Value,
    pub power_limits: Vec<Value>,
    pub driver: Value,
    pub miner_version: Value,
    /// 上报里带的 agent 版本号 (面板据此识别版本漂移)
    pub agent_ver: String,
    pub snapshot: Vec<Value>,
    pub alerts: Vec<AlertRec>,
    pub alert_seen: HashSet<(String, String)>,
    pub log: VecDeque<String>,
    pub log_path: PathBuf,
    pub miner_uptime_s: Option<f64>,
    pub sys_uptime_s: Option<f64>,
    pub restarts: Vec<f64>,
    pub reboots: Vec<f64>,
    pub payload_ident: Option<Value>,
    pub pool_ident: Option<Identity>,
    pub pool_ident_try: f64,
    pub pool_data: Option<PoolData>,
    pub shares: Option<ShareTracker>,
    pub stale_alert: Option<StaleAlert>,
    pub hr_zero_times: Vec<f64>,
    pub migrated_from: Option<String>,
}

impl MinerState {
    fn new(key: &str) -> Self {
        Self {
            key: key.to_string(),
            name: String::new(),
            display: None,
            ip: String::new(),
            mac: String::new(),
            mid: String::new(),
            miner: String::new(),
            last_seen: 0.0,
            last_report: 0.0,
            gpus: Vec::new(),
            links: Vec::new(),
            hashrate_hs: None,
            hashrate_str: String::new(),
            cpu_temp: None,
            cpu_cores: Vec::new(),
            cpu_pct: None,
            cpu_threads: None,
            load: Vec::new(),
            mem_used_mb: None,
            mem_total_mb: None,
            oc: json!({}),
            power_limits: Vec::new(),
            driver: json!({}),
            miner_version: json!({}),
            agent_ver: String::new(),
            snapshot: Vec::new(),
            alerts: Vec::new(),
            alert_seen: HashSet::new(),
            log: VecDeque::with_capacity(TAIL_LINES),
            log_path: PathBuf::new(),
            miner_uptime_s: None,
            sys_uptime_s: None,
            restarts: Vec::new(),
            reboots: Vec::new(),
            payload_ident: None,
            pool_ident: None,
            pool_ident_try: 0.0,
            pool_data: None,
            shares: None,
            stale_alert: None,
            hr_zero_times: Vec::new(),
            migrated_from: None,
        }
    }

    fn display_name(&self) -> &str {
        self.display.as_deref().filter(|s| !s.is_empty()).unwrap_or(&self.name)
    }
}

fn vnum(v: &Value) -> Option<f64> {
    v.as_f64()
}

fn vstr<'a>(v: &'a Value) -> Option<&'a str> {
    v.as_str()
}

fn vlist(v: &Value) -> Option<&Vec<Value>> {
    v.as_array()
}

/// 等价于 Python 的 str.splitlines(): 按 \n / \r\n / \r 切分, 不产生尾随空行,
/// 中间空行保留 ("a\n\n" → ["a", ""])。
fn splitlines_compat(s: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut cur = String::new();
    let mut chars = s.chars().peekable();
    while let Some(c) = chars.next() {
        match c {
            '\n' => out.push(std::mem::take(&mut cur)),
            '\r' => {
                if chars.peek() == Some(&'\n') {
                    chars.next();
                }
                out.push(std::mem::take(&mut cur));
            }
            _ => cur.push(c),
        }
    }
    if !cur.is_empty() {
        out.push(cur);
    }
    out
}

// ---------------------------------------------------------------- MinerCore

pub struct MinerCore {
    pub log_dir: PathBuf,
    pub miners: HashMap<String, MinerState>,
    pub pending: HashMap<String, Vec<PendingCmd>>,
    /// key -> (过期时刻, 体检结果)
    health: HashMap<String, (f64, HealthOut)>,
    /// key -> {理由签名: 首次出现时刻}
    reason_seen: HashMap<String, HashMap<String, f64>>,
    pub history: MinerHistory,
    stale_detector: MinerStaleDetector,
    last_sample: HashMap<String, f64>,
    pub pool: PoolWatcher,
    last_ghost_sweep: f64,
}

impl Default for MinerCore {
    fn default() -> Self {
        Self::new(None)
    }
}

impl MinerCore {
    pub fn new(log_dir: Option<PathBuf>) -> Self {
        let dir = log_dir.unwrap_or_else(logs_dir);
        let _ = std::fs::create_dir_all(&dir);
        Self {
            log_dir: dir,
            miners: HashMap::new(),
            pending: HashMap::new(),
            health: HashMap::new(),
            reason_seen: HashMap::new(),
            history: MinerHistory::new(),
            stale_detector: MinerStaleDetector::default(),
            last_sample: HashMap::new(),
            pool: PoolWatcher::new(),
            last_ghost_sweep: 0.0,
        }
    }

    // ---- 矿池身份识别 ----

    /// 从矿工日志解析 (币/钱包/worker/矿池), 结果缓存 + 30s 节流。
    /// 必须放在日志追加之后调用 (身份行可能就在这个包里)。
    fn ensure_pool_ident(m: &mut MinerState) {
        // 代理直接报上来的身份优先 (SRB 机器日志里没有 coin= 行)。只补一次。
        if let Some(pi) = &m.payload_ident {
            let has_wallet = pi.get("wallet").and_then(|v| v.as_str()).unwrap_or("").chars().count() > 0;
            let cur_has = m
                .pool_ident
                .as_ref()
                .map(|i| !i.wallet.is_empty())
                .unwrap_or(false);
            if has_wallet && !cur_has {
                let host = pi.get("host").and_then(|v| v.as_str()).unwrap_or("").to_string();
                let provider = if host.contains("kryptex") {
                    "kryptex"
                } else if host.contains("2miners") {
                    "2miners"
                } else {
                    ""
                };
                let mut coin = pi
                    .get("coin")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_lowercase();
                if coin.is_empty() && host.contains("kryptex") {
                    coin = "pearl".into();
                }
                let ticker = match coin.as_str() {
                    "pearl" => "prl".to_string(),
                    "quantus" => "qtc".to_string(),
                    other => other.to_string(),
                };
                m.pool_ident = Some(Identity {
                    coin,
                    wallet: pi.get("wallet").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                    worker: pi.get("worker").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                    host,
                    port: String::new(),
                    provider: provider.to_string(),
                    ticker,
                });
            }
        }

        let t = now();
        let has_wallet = m.pool_ident.as_ref().map(|i| !i.wallet.is_empty()).unwrap_or(false);
        if has_wallet {
            if let Some(ident) = &m.pool_ident {
                if !ident.worker.is_empty() {
                    // worker 名可能已被改名 —— 日志里还找得到旧名 = 没改, 直接用缓存
                    let start = m.log.len().saturating_sub(200);
                    let found = m.log.iter().skip(start).any(|ln| ln.contains(&ident.worker));
                    if found {
                        return;
                    }
                    // 旧名从近期日志消失: 节流重解析; 解析不出新名 = 只是滚出去了, 保留旧缓存
                    if t - m.pool_ident_try < 30.0 {
                        return;
                    }
                    m.pool_ident_try = t;
                    let mut new: Option<Identity> = pool::parse_identity(&m.log.iter().cloned().collect::<Vec<_>>());
                    if new.is_none() && m.log_path.is_file() {
                        new = pool::parse_identity(&pool::read_tail_lines(&m.log_path, 2 * 1024 * 1024));
                    }
                    if new.is_none() && m.log_path.is_file() {
                        new = pool::read_identity_scan(&m.log_path, 4 * 1024 * 1024, 64 * 1024 * 1024);
                    }
                    if new.is_none() && m.log_path.is_file() {
                        new = pool::parse_identity(&pool::read_head(&m.log_path, 65536));
                    }
                    if let Some(n) = new {
                        if !n.wallet.is_empty() && !n.worker.is_empty() {
                            m.pool_ident = Some(n);
                        }
                    }
                    return;
                }
                // worker 为空: 允许重试, 但节流
                if t - m.pool_ident_try < 30.0 {
                    return;
                }
                m.pool_ident_try = t;
            }
        } else {
            // 完全没识别出身份: 必须节流, 否则每个日志包都白跑一遍正则
            if t - m.pool_ident_try < 30.0 {
                return;
            }
            m.pool_ident_try = t;
        }

        // ① 内存环形缓冲
        let mut ident = pool::parse_identity(&m.log.iter().cloned().collect::<Vec<_>>());
        // ② 落盘日志尾部
        if ident.is_none() && m.log_path.is_file() {
            ident = pool::parse_identity(&pool::read_tail_lines(&m.log_path, 2 * 1024 * 1024));
        }
        // ③ 全文件扫描 (身份行可能落在文件正中间)
        if ident.is_none() && m.log_path.is_file() {
            ident = pool::read_identity_scan(&m.log_path, 4 * 1024 * 1024, 64 * 1024 * 1024);
        }
        // ④ 落盘日志开头 (兜底)
        if ident.is_none() && m.log_path.is_file() {
            ident = pool::parse_identity(&pool::read_head(&m.log_path, 65536));
        }
        if let Some(i) = ident {
            if !i.wallet.is_empty() {
                m.pool_ident = Some(i);
            }
        }
    }

    // ---- 上报 ----

    /// 接收矿机上报 (实时日志 + 周期状态包)。Err(消息) 对应 Python 的 ValueError → HTTP 400。
    pub fn handle_report(&mut self, payload: &Value, client_ip: &str, dispatch: bool) -> Result<Value, String> {
        if !payload.is_object() {
            return Err("上报须为 JSON 对象".into());
        }
        let name = payload
            .get("name")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .unwrap_or("unknown")
            .to_string();
        let mut ip = payload
            .get("ip")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim()
            .to_string();
        // 代理报来的 IP 若是回环/空/0.0.0.0, 一律改用 TCP 源地址 (防幽灵行)。
        if ip.is_empty() || ip.starts_with("127.") || ip == "0.0.0.0" {
            ip = client_ip.to_string();
        }
        // ---- 机器主键: MAC 优先 ----
        let mac = payload
            .get("mac")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim()
            .to_lowercase();
        let mid = payload
            .get("mid")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim()
            // 必须与 poller::deliver_cmds 的 key 规则一致(那边 to_lowercase):
            // 大小写不统一会算出两个不同 key, 拉取模式下 peek 不到队列、指令全发不出
            .to_lowercase();
        let key = if !mac.is_empty() {
            mac.clone()
        } else if !mid.is_empty() {
            mid.clone()
        } else if !ip.is_empty() {
            ip.clone()
        } else {
            name.clone()
        };

        // 以前按 IP 记的 → 把旧行整体接过来, 保住日志/份额/告警历史
        if !self.miners.contains_key(&key) && key != ip {
            let mut old_key = ip.clone();
            let mut old = self.miners.remove(&ip);
            if old.is_none() {
                let hit = self.miners.iter().find_map(|(k2, m2)| {
                    let nm = m2.display.as_deref().filter(|s| !s.is_empty()).unwrap_or(&m2.name);
                    if nm == name.as_str() && m2.mac.is_empty() {
                        Some(k2.clone())
                    } else {
                        None
                    }
                });
                if let Some(k2) = hit {
                    old_key = k2.clone();
                    old = self.miners.remove(&k2);
                }
            }
            if let Some(mut old) = old {
                old.migrated_from = Some(ip.clone());
                old.key = key.clone();
                // 关联状态必须跟着搬: 否则迁移前排队的指令永远发不出去(pending 孤儿),
                // 体检"首次出现时刻"、30s 采样节流也全部断档重来
                for src in [old_key.clone(), ip.clone()] {
                    if src == key {
                        continue;
                    }
                    if let Some(p) = self.pending.remove(&src) {
                        self.pending.entry(key.clone()).or_default().extend(p);
                    }
                    if let Some(h) = self.health.remove(&src) {
                        self.health.insert(key.clone(), h);
                    }
                    if let Some(r) = self.reason_seen.remove(&src) {
                        self.reason_seen.entry(key.clone()).or_default().extend(r);
                    }
                    if let Some(t) = self.last_sample.remove(&src) {
                        self.last_sample.insert(key.clone(), t);
                    }
                }
                self.miners.insert(key.clone(), old);
            }
        }

        let m = self.miners.entry(key.clone()).or_insert_with(|| MinerState::new(&key));
        m.name = name.clone();

        // 矿工身份: 优先用代理直接报上来的
        if let Some(pi) = payload.get("identity").filter(|v| v.is_object()) {
            if pi.get("wallet").and_then(|v| v.as_str()).unwrap_or("").chars().count() > 0 {
                m.payload_ident = Some(pi.clone());
            }
        }
        if !mac.is_empty() {
            m.mac = mac;
        }
        if !mid.is_empty() {
            m.mid = mid.clone();
        }

        // 实时模式下的"只带日志增量"包 (heartbeat=false): 不含遥测, 不能覆盖完整状态。
        let partial = payload.get("heartbeat").and_then(|v| v.as_bool()) == Some(false);

        // 基础字段 (任何包都收)
        let t = now();
        m.last_seen = t;
        m.last_report = t;
        if let Some(mn) = payload.get("miner").and_then(|v| v.as_str()).filter(|s| !s.is_empty()) {
            m.miner = mn.to_string();
        }
        if m.display.is_none() {
            m.display = Some(name.clone());
        }
        m.ip = ip.clone();

        // 运行时长 → 重启/整机重启检测
        if let Some(mu) = payload.get("miner_uptime_s").and_then(vnum) {
            let prev = m.miner_uptime_s;
            let sys_prev = m.sys_uptime_s;
            let su = payload.get("sys_uptime_s").and_then(vnum);
            // 系统没重启的判据 (与 Python 版一致)
            let sys_ok = match (su, sys_prev) {
                (_, None) => true,
                (None, Some(_)) => true,
                (Some(a), Some(b)) => a >= b - 5.0,
            };
            if let Some(p) = prev {
                if mu < p - RESTART_MIN_DROP && sys_ok {
                    m.restarts.push(t);
                    let n = m.restarts.len();
                    if n > 40 {
                        m.restarts.drain(..n - 40);
                    }
                    // 矿工重启 → 丢弃矿池身份缓存: start.sh 里的钱包/矿池可能
                    // 已改, 而旧缓存只在 worker 名消失时才重解析 (钱包变了
                    // worker 没变 → 永远不刷新)。置 None 后 ensure_pool_ident
                    // 会从日志尾部重新解析 (新身份行就在最近一次启动处)。
                    m.pool_ident = None;
                }
            }
            m.miner_uptime_s = Some(mu);
        }
        if let Some(su) = payload.get("sys_uptime_s").and_then(vnum) {
            if let Some(prevb) = m.sys_uptime_s {
                if su < prevb - 5.0 {
                    m.reboots.push(t);
                    let n = m.reboots.len();
                    if n > 40 {
                        m.reboots.drain(..n - 40);
                    }
                }
            }
            m.sys_uptime_s = Some(su);
        }

        if !partial {
            m.gpus = vlist(payload.get("gpus").unwrap_or(&Value::Null))
                .cloned()
                .unwrap_or_default();
            m.links = vlist(payload.get("links").unwrap_or(&Value::Null))
                .cloned()
                .unwrap_or_default();
            m.hashrate_hs = payload.get("hashrate_hs").and_then(vnum);
            m.hashrate_str = payload
                .get("hashrate_str")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            m.cpu_temp = payload.get("cpu_temp").and_then(vnum);
            m.cpu_cores = vlist(payload.get("cpu_cores").unwrap_or(&Value::Null))
                .cloned()
                .unwrap_or_default();
            m.cpu_pct = payload.get("cpu_pct").and_then(vnum);
            m.cpu_threads = payload
                .get("cpu_threads")
                .and_then(|v| v.as_i64())
                .or_else(|| payload.get("cpu_threads").and_then(vnum).map(|v| v as i64));
            m.load = vlist(payload.get("load").unwrap_or(&Value::Null))
                .cloned()
                .unwrap_or_default();
            m.mem_used_mb = payload.get("mem_used_mb").and_then(vnum);
            m.mem_total_mb = payload.get("mem_total_mb").and_then(vnum);
            if let Some(oc) = payload.get("oc").filter(|v| v.is_object()) {
                m.oc = oc.clone();
            }
            if let Some(pl) = vlist(payload.get("power_limits").unwrap_or(&Value::Null)) {
                m.power_limits = pl.clone();
            }
            if let Some(drv) = payload.get("driver").filter(|v| v.is_object()) {
                m.driver = drv.clone();
            }
            if let Some(mv) = payload.get("miner_version").filter(|v| v.is_object()) {
                m.miner_version = mv.clone();
            }
            if let Some(v) = payload.get("agent_ver").and_then(|v| v.as_str()) {
                m.agent_ver = v.to_string();
            }
        }

        // 记录历史数据 (每 30 秒采样一次, 只采状态包)
        if !partial {
            let last_sample = self.last_sample.get(&key).copied().unwrap_or(0.0);
            if t - last_sample >= 30.0 {
                self.last_sample.insert(key.clone(), t);
                self.history.add(
                    &key,
                    m.hashrate_hs,
                    &m.gpus,
                    m.cpu_temp,
                    m.mem_used_mb,
                );
            }
        }

        // 僵死检测 (只在状态包时检查)
        if !partial {
            let stale: Option<StaleCheck> = self.stale_detector.check(
                &key,
                m.last_report,
                m.hashrate_hs,
                &mut m.hr_zero_times,
                t,
            );
            if let Some(st) = stale {
                if st.is_stale && !st.throttled {
                    m.stale_alert = Some(StaleAlert {
                        level: st.level,
                        message: st.message,
                        reasons: st.reason,
                        time: t,
                    });
                }
            }
        }

        // 崩溃现场: 保留最后一份状态快照
        if let Some(snap) = vlist(payload.get("snapshot").unwrap_or(&Value::Null)) {
            if !snap.is_empty() {
                m.snapshot = snap.clone();
            }
        }

        // 内核告警: 累积保留, 去重
        let mut pending_alerts: Vec<AlertRec> = Vec::new();
        if let Some(al) = vlist(payload.get("alerts").unwrap_or(&Value::Null)) {
            for a in al {
                let Some(obj) = a.as_object() else { continue };
                let kind = obj.get("kind").and_then(|v| v.as_str()).unwrap_or("").to_string();
                let line = obj.get("line").and_then(|v| v.as_str()).unwrap_or("");
                let line80: String = line.chars().take(80).collect();
                if m.alert_seen.contains(&(kind.clone(), line80.clone())) {
                    continue;
                }
                m.alert_seen.insert((kind.clone(), line80));
                // 告警必须带时间: 优先用矿机代理给的 ts, 没有就记收集端首次看到的时间
                let ts = obj.get("ts").and_then(vnum).or(Some(t));
                let rec = AlertRec {
                    level: obj.get("level").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                    kind,
                    line: line.to_string(),
                    ts,
                    seen_ts: Some(t),
                };
                m.alerts.push(rec.clone());
                pending_alerts.push(rec);
            }
        }

        // 日志落盘 (按矿机分文件) + 内存环形缓冲
        let chunk = payload.get("log").and_then(|v| v.as_str()).unwrap_or("");
        if !chunk.is_empty() || !pending_alerts.is_empty() {
            if m.log_path.as_os_str().is_empty() {
                m.log_path = Self::log_file_path(&self.log_dir, &key, &name);
            }
        }
        for a in &pending_alerts {
            // 告警同时写日志文件, 便于事后 grep
            let _ = std::fs::OpenOptions::new()
                .create(true)
                .append(true)
                .open(&m.log_path)
                .and_then(|mut f| {
                    use std::io::Write;
                    writeln!(f, "[{}] {} >>> {}", hhmmss(None), a.kind, a.line)
                });
        }
        if !chunk.is_empty() {
            if m.log_path.as_os_str().is_empty() {
                m.log_path = Self::log_file_path(&self.log_dir, &key, &name);
            }
            // 写盘失败不能让指令投递被跳过
            rotate_if_big(&m.log_path, log_rotate_limit());
            // 份额追踪器: 每台矿机一个, 首建时从落盘日志回补近 24h 事件。
            // 必须在**写入本次 chunk 之前**建并回补 —— 否则刚写进文件的行会被
            // backfill 读到一次、下面 feed_line 又灌一次, 收集端启动后每台机器
            // 第一块的 accepted/stale 事件被计两遍。
            if m.shares.is_none() {
                let mut tr = ShareTracker::new();
                if m.log_path.is_file() {
                    let _ = tr.backfill(&m.log_path, 8 * 1024 * 1024);
                }
                m.shares = Some(tr);
            }
            let write_res = std::fs::OpenOptions::new()
                .create(true)
                .append(true)
                .open(&m.log_path)
                .and_then(|mut f| {
                    use std::io::Write;
                    f.write_all(chunk.as_bytes())
                });
            if let Err(e) = write_res {
                dbg_log(&format!("日志写盘失败 ({}): {}", m.log_path.display(), e));
            }
            for line in splitlines_compat(chunk) {
                m.log.push_back(line.clone());
                if m.log.len() > TAIL_LINES {
                    m.log.pop_front();
                }
                if let Some(tr) = m.shares.as_mut() {
                    let _ = tr.feed_line(&line);
                }
            }
        }

        // 矿池身份识别: 必须在日志追加之后
        Self::ensure_pool_ident(m);

        // 矿池侧算力取数 (只在状态包时做; get() 立即返回缓存, 后台线程刷新)
        if !partial {
            if let Some(ident) = m.pool_ident.clone() {
                if !ident.wallet.is_empty() {
                    m.pool_data = Some(self.pool.get(&ident));
                }
            }
        }

        // ---- 指令下发: 只跟随"状态包", 且要能应付重投 ----
        // dispatch=false 时(拉取模式)绝不碰指令队列: 之前 fetch 走这条路径会把
        // pending 消费掉塞进返回值, 而 poller 把返回值丢弃 → reboot/shutdown 永远
        // 发不出去、幂等指令一次失败就静默丢失。拉取模式的投递统一交给
        // poller::deliver_cmds (peek → POST /cmd → 2xx 才出队)。
        let is_state = vlist(payload.get("gpus").unwrap_or(&Value::Null)).is_some();
        if !is_state || !dispatch {
            return Ok(json!({"commands": []}));
        }
        let Some(pend) = self.pending.get_mut(&key) else {
            return Ok(json!({"commands": []}));
        };
        let mut out: Vec<Value> = Vec::new();
        let mut i = 0;
        while i < pend.len() {
            let ty = pend[i]
                .cmd
                .get("type")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            // reboot / shutdown 发一次就出队 (双发会让回来的机器再重启一次)
            if ty == "reboot" || ty == "shutdown" {
                out.push(pend[i].cmd.clone());
                pend.remove(i);
                continue;
            }
            if !pend[i].sent {
                pend[i].sent = true;
                out.push(pend[i].cmd.clone());
            } else {
                // 已经发过一次 (上一轮状态包代理没收到/没执行) → 再发一次并删掉
                out.push(pend[i].cmd.clone());
                pend.remove(i);
                continue;
            }
            i += 1;
        }
        if pend.is_empty() {
            self.pending.remove(&key);
        }
        Ok(json!({"commands": out}))
    }

    fn log_file_path(log_dir: &Path, key: &str, name: &str) -> PathBuf {
        let k = key.replace(':', "-");
        log_dir.join(format!("{}_{}.log", sanitize(&k), sanitize(name)))
    }

    // ---- 指令 ----

    fn is_int_str(s: &str) -> bool {
        !s.is_empty() && s.chars().all(|c| c.is_ascii_digit() || c == '-') && {
            let t = s.strip_prefix('-').unwrap_or(s);
            !t.is_empty() && t.chars().all(|c| c.is_ascii_digit())
        }
    }

    /// 全局超频 (核心/显存/功耗 + 模式 + 单卡覆盖列表)。Err = ValueError 文案。
    #[allow(clippy::too_many_arguments)]
    pub fn queue_oc(
        &mut self,
        key: &str,
        core: &str,
        mem: &str,
        power: &str,
        gpu_core: &str,
        gpu_mem: &str,
        gpu_power: &str,
        core_mode: &str,
        mem_mode: &str,
        power_mode: &str,
        cap: &str,
        gpu_cap: &str,
    ) -> Result<(), String> {
        let mut vals = Map::new();
        for (label, v, field) in [
            ("核心", core, "core"),
            ("显存", mem, "mem"),
            ("功耗", power, "power"),
        ] {
            let v = v.trim();
            if !v.is_empty() && !Self::is_int_str(v) {
                return Err(format!("{label}锁频/上限须为整数, 当前: {v:?}"));
            }
            vals.insert(field.to_string(), json!(v));
        }
        let cap = cap.trim();
        if !cap.is_empty() && !Self::is_int_str(cap) {
            return Err(format!("核心上限须为整数, 当前: {cap:?}"));
        }
        vals.insert("cap".into(), json!(cap));
        // 单卡覆盖: 逗号列表 (空槽=用全局). 逐槽校验, 空串允许。
        for (gk, gv) in [
            ("gpu_core", gpu_core),
            ("gpu_mem", gpu_mem),
            ("gpu_power", gpu_power),
            ("gpu_cap", gpu_cap),
        ] {
            let raw = gv.trim();
            if raw.is_empty() {
                vals.insert(gk.into(), json!(""));
                continue;
            }
            let parts: Vec<String> = raw
                .split(',')
                .map(|p| {
                    let p = p.trim();
                    if !p.is_empty() && !Self::is_int_str(p) {
                        Err(format!("单卡 {gk} 的值须为整数: {p:?}"))
                    } else {
                        Ok(p.to_string())
                    }
                })
                .collect::<Result<Vec<_>, _>>()?;
            vals.insert(gk.into(), json!(parts.join(",")));
        }
        // 模式 (偏移/定频/锁频); 空 = 用镜像烘焙值
        for (mk, mv) in [
            ("core_mode", core_mode),
            ("mem_mode", mem_mode),
            ("power_mode", power_mode),
        ] {
            let v = mv.trim().to_lowercase();
            if !v.is_empty() && !matches!(v.as_str(), "offset" | "fixed" | "lock" | "off" | "limit")
            {
                return Err(format!("未知模式: {mv:?}"));
            }
            vals.insert(mk.into(), json!(v));
        }
        if vals.values().all(|v| v.as_str().unwrap_or("").is_empty()) {
            return Err("未填写任何超频参数".into());
        }
        if !self.miners.contains_key(key) {
            return Err("矿机不在线, 无法下发".into());
        }
        let mut cmd = Map::new();
        cmd.insert("type".into(), json!("oc"));
        for (k, v) in vals {
            cmd.insert(k, v);
        }
        self.pending
            .entry(key.to_string())
            .or_default()
            .push(PendingCmd {
                cmd: Value::Object(cmd),
                sent: false,
            });
        Ok(())
    }

    /// 热改单卡超频：只动 items 里列出的卡，不重启矿工。
    pub fn queue_oc_live(&mut self, key: &str, items: &[Value]) -> Result<(), String> {
        if !self.miners.contains_key(key) {
            return Err("矿机不在线, 无法下发".into());
        }
        let mut clean: Vec<Value> = Vec::new();
        for it in items {
            let Some(obj) = it.as_object() else { continue };
            let idx = match obj.get("i").and_then(|v| v.as_i64()) {
                Some(i) => i,
                None => continue,
            };
            let mut row = Map::new();
            row.insert("i".into(), json!(idx));
            let mut has = false;
            for f in ["core", "cap", "mem", "power"] {
                let v = obj.get(f).and_then(|v| v.as_str()).unwrap_or("").trim();
                if v.is_empty() {
                    continue;
                }
                if !Self::is_int_str(v) {
                    return Err(format!("GPU{idx} 的 {f} 须为整数: {v:?}"));
                }
                // 超长数字串能过 is_int_str 但 i64 溢出; 以前 unwrap_or(0) 会静默下发 0
                let n = match v.parse::<i64>() {
                    Ok(n) => n,
                    Err(_) => {
                        return Err(format!("GPU{idx} 的 {f} 数值超出范围: {v:?}"));
                    }
                };
                row.insert(f.into(), json!(n));
                has = true;
            }
            if has {
                clean.push(Value::Object(row));
            }
        }
        if clean.is_empty() {
            return Err("没有检测到任何修改".into());
        }
        self.pending.entry(key.to_string()).or_default().push(PendingCmd {
            cmd: json!({"type": "oc_live", "items": clean}),
            sent: false,
        });
        Ok(())
    }

    /// 重启指令。延迟执行: 矿机端先回本次响应, 收集端才知道是"重启"而不是"死机"。
    /// 离线也入队：回网后立即执行。
    pub fn queue_reboot(&mut self, key: &str, delay: i64) -> Result<(), String> {
        if !self.miners.contains_key(key) {
            return Err("这台矿机还没有任何记录, 无法下发".into());
        }
        self.pending.entry(key.to_string()).or_default().push(PendingCmd {
            cmd: json!({"type": "reboot", "delay": delay}),
            sent: false,
        });
        Ok(())
    }

    /// "取消降频惩罚"：删掉 /etc/imgtool-oc-penalty 并重启矿工。离线拒发。
    pub fn queue_clear_penalty(&mut self, key: &str, delay: i64) -> Result<(), String> {
        if !self.miners.contains_key(key) {
            return Err("矿机不在线, 无法下发".into());
        }
        let age = now() - self.miners.get(key).map(|m| m.last_seen).unwrap_or(0.0);
        if age > OFFLINE_SEC {
            return Err(format!(
                "矿机已 {} 秒没有上报(离线), 指令发不出去。\n请确认它还在线再试。",
                age as i64
            ));
        }
        self.pending.entry(key.to_string()).or_default().push(PendingCmd {
            cmd: json!({"type": "clear_penalty", "delay": delay}),
            sent: false,
        });
        Ok(())
    }

    /// 关机指令 (供断电前使用)。离线也照样入队：回网的第一条状态包就会执行。
    pub fn queue_shutdown(&mut self, key: &str, delay: i64) -> Result<(), String> {
        if !self.miners.contains_key(key) {
            return Err("这台矿机还没有任何记录, 无法下发".into());
        }
        self.pending.entry(key.to_string()).or_default().push(PendingCmd {
            cmd: json!({"type": "shutdown", "delay": delay}),
            sent: false,
        });
        Ok(())
    }

    /// 远程改名: 三处独立开关 —— A 显示名 / B 主机名 / C 矿池 worker 名。
    pub fn queue_rename(
        &mut self,
        key: &str,
        name: &str,
        do_host: bool,
        do_worker: bool,
    ) -> Result<(), String> {
        let name = name.trim();
        if name.is_empty() {
            return Err("请填写新名字".into());
        }
        // HOSTNAME_RE = ^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$
        let mut cs = name.chars();
        let ok = cs
            .next()
            .map(|c| c.is_ascii_alphanumeric())
            .unwrap_or(false)
            && {
                let rest: String = cs.collect();
                rest.len() <= 62
                    && rest
                        .chars()
                        .all(|c| c.is_ascii_alphanumeric() || c == '.' || c == '_' || c == '-')
            };
        if !ok {
            return Err("名字限 1-63 位: 字母数字和 - _ . (不能有空格/中文)".into());
        }
        if !self.miners.contains_key(key) {
            return Err("矿机不在线, 无法下发".into());
        }
        // A) 显示名: 收集端本地生效; 日志文件名跟着改
        {
            let m = self.miners.get_mut(key).unwrap();
            let old = m.name.clone();
            m.display = Some(name.to_string());
            if !old.is_empty() && old != name {
                m.log_path = PathBuf::new(); // 下次上报按新名字重建文件
            }
        }
        self.pending.entry(key.to_string()).or_default().push(PendingCmd {
            cmd: json!({"type": "rename", "name": name, "host": do_host, "worker": do_worker}),
            sent: false,
        });
        Ok(())
    }

    /// 把一台矿机从列表里移除 (连带指令队列与日志文件)。
    /// 在线的机器删了会马上又出现 —— 调用方应据此提示用户。
    pub fn remove(&mut self, key: &str, drop_log: bool) -> Option<Value> {
        let m = self.miners.remove(key)?;
        self.pending.remove(key);
        self.health.remove(key);
        self.reason_seen.remove(key);
        let mut info = Map::new();
        info.insert("key".into(), json!(key));
        info.insert("name".into(), json!(m.name));
        info.insert("display".into(), json!(m.display));
        info.insert("ip".into(), json!(m.ip));
        if drop_log {
            let p = if m.log_path.as_os_str().is_empty() {
                // Python 版兜底: sanitize(m.get("ip") or key) —— 不做冒号替换
                let base = if m.ip.is_empty() {
                    key.to_string()
                } else {
                    m.ip.clone()
                };
                self.log_dir
                    .join(format!("{}_{}.log", sanitize(&base), sanitize(&m.name)))
            } else {
                m.log_path.clone()
            };
            if p.is_file() {
                let _ = std::fs::remove_file(&p);
            }
            info.insert("log_path".into(), json!(p.display().to_string()));
        }
        Some(Value::Object(info))
    }

    // ---- 查询 ----

    /// 删掉"同名但长期离线"的幽灵行 (5 分钟扫一次)。
    fn drop_ghost_rows(&mut self) {
        let t = now();
        if t - self.last_ghost_sweep < 300.0 {
            return;
        }
        self.last_ghost_sweep = t;
        let mut groups: HashMap<String, Vec<(String, f64)>> = HashMap::new();
        for (k, m) in &self.miners {
            let nm = m.display_name().to_string();
            groups.entry(nm).or_default().push((k.clone(), m.last_seen));
        }
        let mut to_remove: Vec<String> = Vec::new();
        for (_nm, items) in &groups {
            if items.len() < 2 {
                continue;
            }
            let alive: Vec<&String> = items
                .iter()
                .filter(|(_, ls)| t - ls <= OFFLINE_SEC)
                .map(|(k, _)| k)
                .collect();
            if alive.is_empty() {
                continue; // 全离线: 可能是真断电, 别删
            }
            for (k, ls) in items {
                if alive.contains(&k) {
                    continue;
                }
                if t - ls > 3600.0 {
                    to_remove.push(k.clone());
                }
            }
        }
        for k in to_remove {
            let _ = self.remove(&k, true);
        }
    }

    /// 全量行视图 (GUI 表格 + HTTP GET / 共用)。
    pub fn rows(&mut self) -> Vec<Value> {
        self.drop_ghost_rows();
        let t = now();
        let mut out: Vec<Value> = Vec::new();
        // 不相交字段借用: miners 只读, health/reason_seen 可写。
        // (对应 Python 版 rows() 里"每 0.5s 重算体检 + TTL 缓存 + 理由打刻")
        for (key, m) in &self.miners {
            let age = t - m.last_seen;
            let fatal: Vec<&AlertRec> = m.alerts.iter().filter(|a| a.level == "fatal").collect();
            let eff = crate::util::fmt_eff(m.hashrate_hs, &m.gpus);
            let pool_view = health::build_pool_view(
                m.pool_data.as_ref(),
                m.pool_ident.as_ref(),
                m.display.as_deref().unwrap_or(""),
                &m.name,
                m.hashrate_hs,
            );
            let shares_val = m.shares.as_ref().map(|tr| {
                serde_json::to_value(tr.stats(Some(t))).unwrap_or(Value::Null)
            });
            // ---- 体检: 3s TTL 缓存 ----
            let cached = self
                .health
                .get(key)
                .filter(|(expiry, _)| t < *expiry)
                .map(|(_, res)| res.clone());
            let health = match cached {
                Some(res) => res,
                None => {
                    let res = self.analyze_inner(m);
                    self.health.insert(key.clone(), (t + HEALTH_TTL, res.clone()));
                    res
                }
            };
            let seen = self.reason_seen.entry(key.clone()).or_default();
            let health = Self::stamp_reasons(seen, health);
            let last_alert = m.alerts.last();
            let cpu_threads = m
                .cpu_threads
                .or_else(|| m.driver.get("cpu_threads").and_then(|v| v.as_i64()));
            let row = json!({
                "key": key,
                "name": m.display_name(),
                "ip": m.ip,
                "gpus": m.gpus.len(),
                "hashrate": fmt_hs_for(m.hashrate_hs, &m.miner, &m.hashrate_str),
                "hashrate_hs": m.hashrate_hs,
                "eff": eff,
                "display": m.display.clone().unwrap_or_default(),
                "miner": m.miner,
                "cpu_temp": m.cpu_temp,
                "cpu_cores": m.cpu_cores,
                "cpu_pct": m.cpu_pct,
                "cpu_threads": cpu_threads,
                "load": m.load,
                "mem_used_mb": m.mem_used_mb,
                "mem_total_mb": m.mem_total_mb,
                "oc": m.oc,
                "power_limits": m.power_limits,
                "links": m.links,
                "online": age <= OFFLINE_SEC,
                "age": age as i64,
                "alerts": m.alerts.len(),
                "fatal": fatal.len(),
                "last_alert": last_alert.map(|a| a.kind.clone()).unwrap_or_default(),
                "last_alert_ts": last_alert.and_then(|a| a.ts.or(a.seen_ts)),
                "dead": age > DEAD_SEC,
                "snapshot": m.snapshot,
                "miner_uptime_s": m.miner_uptime_s,
                "sys_uptime_s": m.sys_uptime_s,
                "driver": m.driver,
                "miner_version": m.miner_version,
                "agent_ver": m.agent_ver,
                "restarts": m.restarts.len(),
                "reboots": m.reboots.len(),
                "health": serde_json::to_value(&health).unwrap_or(Value::Null),
                "stale_alert": m.stale_alert.as_ref().map(|s| s.to_value()).unwrap_or_else(|| json!({})),
                "pool": pool_view.map(|pv| serde_json::to_value(&pv).unwrap_or(Value::Null)).filter(|v| !v.is_null()),
                "shares": shares_val.unwrap_or(Value::Null),
            });
            out.push(row);
        }
        // 排序: 在线优先, 再按 IP (与 Python 版 (not online, ip) 一致)
        out.sort_by(|a, b| {
            let ao = a.get("online").and_then(|v| v.as_bool()).unwrap_or(false);
            let bo = b.get("online").and_then(|v| v.as_bool()).unwrap_or(false);
            bo.cmp(&ao).then_with(|| {
                let ai = a.get("ip").and_then(|v| v.as_str()).unwrap_or("");
                let bi = b.get("ip").and_then(|v| v.as_str()).unwrap_or("");
                ai.cmp(bi)
            })
        });
        out
    }

    fn analyze_inner(&self, m: &MinerState) -> HealthOut {
        let log_tail: Vec<String> = {
            let start = m.log.len().saturating_sub(HEALTH_TAIL_LINES);
            m.log.iter().skip(start).cloned().collect()
        };
        let alerts: Vec<AlertLite> = m.alerts.iter().map(|a| a.lite()).collect();
        let pool_view = health::build_pool_view(
            m.pool_data.as_ref(),
            m.pool_ident.as_ref(),
            m.display.as_deref().unwrap_or(""),
            &m.name,
            m.hashrate_hs,
        );
        let share_stats_now = m.shares.as_ref().map(|tr| tr.stats(Some(now())));
        let input = AnalyzeInput {
            name: &m.name,
            last_seen: m.last_seen,
            hashrate_hs: m.hashrate_hs,
            gpus: &m.gpus,
            links: &m.links,
            driver: &m.driver,
            oc: &m.oc,
            restarts: &m.restarts,
            sys_uptime_s: m.sys_uptime_s,
            cpu_temp: m.cpu_temp,
            mem_used_mb: m.mem_used_mb,
            mem_total_mb: m.mem_total_mb,
            alerts: &alerts,
            pool_view,
            share_stats_now,
        };
        health::analyze_with_log(&input, &log_tail, OFFLINE_SEC, DEAD_SEC)
    }

    /// 给每条体检理由补上「什么时候开始 · 已经持续多久」。
    /// 签名把数字归一成 # (温度抖一格不算新告警); 恢复后签名丢弃。
    /// seen 是这台机器的「理由签名 → 首次出现时刻」表 (调用方从 reason_seen 取)。
    fn stamp_reasons(seen: &mut HashMap<String, f64>, mut res: HealthOut) -> HealthOut {
        let t = now();
        let mut cur: HashSet<String> = HashSet::new();
        let mut out: Vec<String> = Vec::new();
        for rtext in res.reasons.clone() {
            // sig = re.sub(r"\d+", "#", text)[:120]
            let mut sig = String::new();
            let mut in_digit = false;
            for c in rtext.chars() {
                if c.is_ascii_digit() {
                    if !in_digit {
                        sig.push('#');
                        in_digit = true;
                    }
                } else {
                    sig.push(c);
                    in_digit = false;
                }
                if sig.chars().count() >= 120 {
                    break;
                }
            }
            let sig: String = sig.chars().take(120).collect();
            cur.insert(sig.clone());
            // 内核告警是"已发生的事件", 不加持续时长
            if rtext.starts_with("内核告警:") {
                out.push(rtext);
                continue;
            }
            let first = *seen.entry(sig).or_insert(t);
            out.push(format!(
                "{rtext}  〔{} 起 · 已持续 {}〕",
                hhmmss(Some(first)),
                dur_cn(t - first)
            ));
        }
        seen.retain(|s, _| cur.contains(s));
        res.reasons = out;
        res.generated_at = t;
        res
    }

    /// 强制重算体检 (点"日志体检"按钮时用)。
    pub fn analyze_now(&mut self, key: &str) -> Option<HealthOut> {
        let res = {
            let m = self.miners.get(key)?;
            self.analyze_inner(m)
        };
        self.health.insert(key.to_string(), (now() + HEALTH_TTL, res.clone()));
        let seen = self.reason_seen.entry(key.to_string()).or_default();
        Some(Self::stamp_reasons(seen, res))
    }

    /// 逐卡明细 (GPU 表格)。
    pub fn gpu_rows(&self, key: &str) -> Vec<Value> {
        let Some(m) = self.miners.get(key) else {
            return Vec::new();
        };
        let mut out = Vec::new();
        for g in &m.gpus {
            out.push(json!({
                "index": g.get("index").cloned().unwrap_or(Value::Null),
                "bus_id": g.get("bus_id").and_then(|v| v.as_str()).unwrap_or(""),
                "slot": g.get("slot").and_then(|v| v.as_str()).unwrap_or(""),
                "hashrate": fmt_hs_for(
                    g.get("hashrate").and_then(vnum),
                    &m.miner,
                    g.get("hashrate_str").and_then(|v| v.as_str()).unwrap_or(""),
                ),
                "shares_ok": g.get("shares_ok").cloned().unwrap_or(Value::Null),
                "shares_bad": g.get("shares_bad").cloned().unwrap_or(Value::Null),
                "status": g.get("status").and_then(|v| v.as_str()).unwrap_or(""),
                "name": g.get("name").and_then(|v| v.as_str()).unwrap_or(""),
                "temp": g.get("temp").cloned().unwrap_or(Value::Null),
                "core_mhz": g.get("core_mhz").cloned().unwrap_or(Value::Null),
                "mem_mhz": g.get("mem_mhz").cloned().unwrap_or(Value::Null),
                "util": g.get("util").cloned().unwrap_or(Value::Null),
                "power": g.get("power").cloned().unwrap_or(Value::Null),
                "fan": g.get("fan").cloned().unwrap_or(Value::Null),
            }));
        }
        out
    }

    /// 选中矿机的日志尾部 n 行。
    pub fn tail(&self, key: &str, n: usize) -> String {
        let Some(m) = self.miners.get(key) else {
            return String::new();
        };
        let start = m.log.len().saturating_sub(n);
        m.log.iter().skip(start).cloned().collect::<Vec<_>>().join("\n")
    }

    pub fn log_path(&self, key: &str) -> String {
        self.miners
            .get(key)
            .map(|m| m.log_path.display().to_string())
            .unwrap_or_default()
    }

    /// 某台机器的原始状态 (GUI 弹窗用: 功耗限制/单卡超频/体检/崩溃现场)。
    pub fn miner_snapshot_values(&self, key: &str) -> Option<Value> {
        let m = self.miners.get(key)?;
        Some(json!({
            "key": m.key,
            "name": m.name,
            "display": m.display,
            "ip": m.ip,
            "miner": m.miner,
            "gpus": m.gpus,
            "oc": m.oc,
            "power_limits": m.power_limits,
            "driver": m.driver,
            "miner_version": m.miner_version,
                "agent_ver": m.agent_ver,
            "links": m.links,
            "snapshot": m.snapshot,
            "alerts": m.alerts.iter().map(|a| a.to_value()).collect::<Vec<_>>(),
            "hashrate_hs": m.hashrate_hs,
            "hashrate_str": m.hashrate_str,
            "cpu_temp": m.cpu_temp,
            "cpu_pct": m.cpu_pct,
            "cpu_threads": m.cpu_threads,
            "mem_used_mb": m.mem_used_mb,
            "mem_total_mb": m.mem_total_mb,
            "stale_alert": m.stale_alert.as_ref().map(|s| s.to_value()).unwrap_or(Value::Null),
            "pool": health::build_pool_view(
                m.pool_data.as_ref(),
                m.pool_ident.as_ref(),
                m.display.as_deref().unwrap_or(""),
                &m.name,
                m.hashrate_hs,
            ).map(|pv| serde_json::to_value(&pv).unwrap_or(Value::Null)),
            "last_seen": m.last_seen,
            "online": now() - m.last_seen <= OFFLINE_SEC,
            "miner_uptime_s": m.miner_uptime_s,
            "sys_uptime_s": m.sys_uptime_s,
        }))
    }

    /// 窥视某 key 的全部待投指令 (不出队)。poller 用: POST /cmd 成功后才 drop。
    pub fn peek_pending_cmds(&self, key: &str) -> Vec<Value> {
        self.pending
            .get(key)
            .map(|v| v.iter().map(|p| p.cmd.clone()).collect())
            .unwrap_or_default()
    }

    /// POST 成功后清掉某 key 的全部待投指令 (对应 Python 的 pending.pop(key))。
    pub fn drop_pending(&mut self, key: &str) {
        self.pending.remove(key);
    }

    /// 供 poller 拉取路径下发指令用: 取走某 key 的全部待投指令 (剥掉内部标记)。
    #[allow(dead_code)]
    pub fn take_pending_cmds(&mut self, key: &str) -> Vec<Value> {
        match self.pending.remove(key) {
            Some(v) => v.into_iter().map(|p| p.cmd).collect(),
            None => Vec::new(),
        }
    }

    pub fn has_pending(&self, key: &str) -> bool {
        self.pending.get(key).map(|v| !v.is_empty()).unwrap_or(false)
    }
}

// ---------------------------------------------------------------- 共享句柄

pub type SharedCore = Arc<Mutex<MinerCore>>;

pub fn new_shared_core() -> SharedCore {
    Arc::new(Mutex::new(MinerCore::new(None)))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn tmpdir(tag: &str) -> PathBuf {
        let d = std::env::temp_dir().join(format!("lanmon-test-{}-{}", tag, std::process::id()));
        let _ = std::fs::remove_dir_all(&d);
        std::fs::create_dir_all(&d).unwrap();
        d
    }

    fn sample_report() -> Value {
        json!({
            "name": "rig01", "ip": "<IP>",
            "gpus": [{"index": 0, "name": "RTX 3070 Mobile", "temp": 62,
                      "core_mhz": 1395, "mem_mhz": 8501, "fan": 71,
                      "power": 110.5, "util": 99, "bus_id": "0000:01:00.0", "slot": "1"}],
            "hashrate_hs": 4.5e7, "hashrate_str": "45.0 MH/s",
            "log": "line1\nline2\n",
        })
    }

    #[test]
    fn test_selftest_port() {
        // 对应 Python 版 selftest()
        let d = tmpdir("selftest");
        let mut core = MinerCore::new(Some(d.clone()));
        let report = sample_report();
        core.handle_report(&report, "127.0.0.1", true).unwrap();
        let rows = core.rows();
        assert_eq!(rows[0]["name"], "rig01");
        let gr = core.gpu_rows("<IP>");
        assert_eq!(gr[0]["temp"], 62);
        core.queue_oc("<IP>", "1200", "8500", "130", "", "", "", "", "", "", "", "")
            .unwrap();
        let resp = core.handle_report(&report, "127.0.0.1", true).unwrap();
        assert_eq!(resp["commands"][0]["core"], "1200");
        // 重投语义: 第 1 条状态包发出后不删除(标记 _sent), 第 2 条再发一次才删除
        let resp2 = core.handle_report(&report, "127.0.0.1", true).unwrap();
        assert_eq!(resp2["commands"][0]["core"], "1200");
        let resp3 = core.handle_report(&report, "127.0.0.1", true).unwrap();
        assert_eq!(resp3["commands"].as_array().unwrap().len(), 0);
        assert!(core.tail("<IP>", 400).contains("line2"));
        assert!(Path::new(&core.log_path("<IP>")).is_file());
        std::fs::remove_dir_all(&d).ok();
    }

    #[test]
    fn test_increment_packet_no_commands() {
        let d = tmpdir("incr");
        let mut core = MinerCore::new(Some(d.clone()));
        let mut report = sample_report();
        core.handle_report(&report, "127.0.0.1", true).unwrap();
        core.queue_reboot("<IP>", 3).unwrap();
        // 增量包 (heartbeat=false, 无 gpus) → 指令必须回空
        report["heartbeat"] = json!(false);
        report.as_object_mut().unwrap().remove("gpus");
        let resp = core.handle_report(&report, "127.0.0.1", true).unwrap();
        assert_eq!(resp["commands"].as_array().unwrap().len(), 0);
        // 状态包 → 指令发出且只发一次
        let resp2 = core.handle_report(&sample_report(), "127.0.0.1", true).unwrap();
        assert_eq!(resp2["commands"][0]["type"], "reboot");
        let resp3 = core.handle_report(&sample_report(), "127.0.0.1", true).unwrap();
        assert_eq!(resp3["commands"].as_array().unwrap().len(), 0);
        std::fs::remove_dir_all(&d).ok();
    }

    #[test]
    fn test_mac_key_migration() {
        // 先按 IP 上报 (老 agent 无 mac), 后来带 mac 上报 → 旧行被接过来
        let d = tmpdir("macmig");
        let mut core = MinerCore::new(Some(d.clone()));
        let mut r = sample_report();
        r.as_object_mut().unwrap().remove("ip");
        core.handle_report(&r, "<IP>.5", true).unwrap(); // key = <IP>.5 (name 兜底不用)
        assert!(core.miners.contains_key("<IP>.5"));
        let mut r2 = sample_report();
        r2["mac"] = json!("<MAC>");
        r2.as_object_mut().unwrap().remove("ip");
        core.handle_report(&r2, "<IP>.5", true).unwrap();
        assert!(core.miners.contains_key("<MAC>"));
        assert!(!core.miners.contains_key("<IP>.5"));
        assert_eq!(core.miners["<MAC>"].migrated_from.as_deref(), Some("<IP>.5"));
        std::fs::remove_dir_all(&d).ok();
    }

    #[test]
    fn test_restart_detection() {
        let d = tmpdir("restart");
        let mut core = MinerCore::new(Some(d.clone()));
        let mut r = sample_report();
        r["miner_uptime_s"] = json!(3600.0);
        r["sys_uptime_s"] = json!(86400.0);
        core.handle_report(&r, "127.0.0.1", true).unwrap();
        // 读数跳变 (变小但不足 300s) → 不算重启
        let mut r2 = sample_report();
        r2["miner_uptime_s"] = json!(3500.0);
        r2["sys_uptime_s"] = json!(86400.0);
        core.handle_report(&r2, "127.0.0.1", true).unwrap();
        assert!(core.miners["<IP>"].restarts.is_empty());
        // 真重启 (掉 3000s, 系统没重启) → 记一次
        let mut r3 = sample_report();
        r3["miner_uptime_s"] = json!(50.0);
        r3["sys_uptime_s"] = json!(86400.0);
        core.handle_report(&r3, "127.0.0.1", true).unwrap();
        assert_eq!(core.miners["<IP>"].restarts.len(), 1);
        std::fs::remove_dir_all(&d).ok();
    }

    #[test]
    fn test_partial_no_telemetry_overwrite() {
        let d = tmpdir("partial");
        let mut core = MinerCore::new(Some(d.clone()));
        core.handle_report(&sample_report(), "127.0.0.1", true).unwrap();
        // 增量包不能把算力/卡数冲掉
        let incr = json!({"name": "rig01", "ip": "<IP>", "heartbeat": false, "log": "more\n"});
        core.handle_report(&incr, "127.0.0.1", true).unwrap();
        let m = &core.miners["<IP>"];
        assert_eq!(m.hashrate_hs, Some(4.5e7));
        assert_eq!(m.gpus.len(), 1);
        assert!(m.log.iter().any(|l| l == "more"));
        std::fs::remove_dir_all(&d).ok();
    }

    #[test]
    fn test_rename_validation() {
        let d = tmpdir("rename");
        let mut core = MinerCore::new(Some(d.clone()));
        core.handle_report(&sample_report(), "127.0.0.1", true).unwrap();
        assert!(core.queue_rename("<IP>", "", true, true).is_err());
        assert!(core.queue_rename("<IP>", "有中文", true, true).is_err());
        assert!(core.queue_rename("<IP>", "ok-name_1.2", true, true).is_ok());
        assert_eq!(core.miners["<IP>"].display.as_deref(), Some("ok-name_1.2"));
        std::fs::remove_dir_all(&d).ok();
    }

    #[test]
    fn test_oc_validation() {
        let d = tmpdir("ocval");
        let mut core = MinerCore::new(Some(d.clone()));
        core.handle_report(&sample_report(), "127.0.0.1", true).unwrap();
        // 全空 → 拒绝
        assert!(core.queue_oc("<IP>", "", "", "", "", "", "", "", "", "", "", "").is_err());
        // 非整数 → 拒绝
        assert!(core.queue_oc("<IP>", "abc", "", "", "", "", "", "", "", "", "", "").is_err());
        // 单卡列表里的非整数 → 拒绝
        assert!(core.queue_oc("<IP>", "", "", "", "100,xy", "", "", "", "", "", "", "").is_err());
        // 未知模式 → 拒绝
        assert!(core.queue_oc("<IP>", "100", "", "", "", "", "", "weird", "", "", "", "").is_err());
        // 不存在的机器 → 拒绝
        assert!(core.queue_oc("nope", "100", "", "", "", "", "", "", "", "", "", "").is_err());
        // 合法
        assert!(core.queue_oc("<IP>", "150", "", "-100", "", "", "", "offset", "", "limit", "2700", "").is_ok());
        std::fs::remove_dir_all(&d).ok();
    }

    #[test]
    fn test_log_rotation_and_files() {
        let d = tmpdir("rot");
        let mut core = MinerCore::new(Some(d.clone()));
        let mut r = sample_report();
        r["log"] = json!("x\n");
        core.handle_report(&r, "127.0.0.1", true).unwrap();
        let p = core.log_path("<IP>");
        assert!(p.ends_with("<IP>_rig01.log"));
        assert!(Path::new(&p).is_file());
        // 轮转: 造一个超过上限的文件
        std::fs::write(&p, vec![b'x'; 100]).unwrap();
        rotate_if_big(Path::new(&p), 50);
        assert!(!Path::new(&p).exists());
        assert!(Path::new(&format!("{p}.1")).is_file());
        std::fs::remove_dir_all(&d).ok();
    }

    #[test]
    fn test_remove_drops_log() {
        let d = tmpdir("rm");
        let mut core = MinerCore::new(Some(d.clone()));
        core.handle_report(&sample_report(), "127.0.0.1", true).unwrap();
        let p = core.log_path("<IP>");
        assert!(core.remove("<IP>", true).is_some());
        assert!(!Path::new(&p).exists());
        assert!(core.remove("<IP>", true).is_none());
        std::fs::remove_dir_all(&d).ok();
    }

    #[test]
    fn test_health_stamp_and_cache() {
        let d = tmpdir("health");
        let mut core = MinerCore::new(Some(d.clone()));
        // 从没上报过的机器 → 体检 "从未上报过数据"? 不, rows 只含已注册的。
        let mut r = sample_report();
        r.as_object_mut().unwrap().remove("gpus");
        r.as_object_mut().unwrap().remove("hashrate_hs");
        r.as_object_mut().unwrap().remove("hashrate_str");
        // 注册但立即判离线太慢 —— 直接构造: 上报一次后把 last_seen 拨老
        core.handle_report(&r, "127.0.0.1", true).unwrap();
        core.miners.get_mut("<IP>").unwrap().last_seen = now() - 100.0;
        let h1 = core.analyze_now("<IP>").unwrap();
        assert_eq!(h1.level, "bad"); // 心跳中断 100 秒 > DEAD_SEC
        assert!(h1.reasons.iter().any(|r| r.contains("心跳中断") && r.contains("〔") && r.contains("已持续")));
        // 缓存命中路径 (health_of)
        let rows = core.rows();
        assert_eq!(rows[0]["health"]["level"], "bad");
        std::fs::remove_dir_all(&d).ok();
    }

    #[test]
    fn test_pool_ident_from_payload() {
        let d = tmpdir("ident");
        let mut core = MinerCore::new(Some(d.clone()));
        let mut r = sample_report();
        r["identity"] = json!({"wallet": "prl1abc", "worker": "rig01", "host": "prl-us.kryptex.network"});
        core.handle_report(&r, "127.0.0.1", true).unwrap();
        let m = &core.miners["<IP>"];
        let ident = m.pool_ident.as_ref().unwrap();
        assert_eq!(ident.wallet, "prl1abc");
        assert_eq!(ident.provider, "kryptex");
        // payload 身份没有 coin 字段, kryptex 域名兜底成 pearl → ticker prl
        assert_eq!(ident.ticker, "prl");
        std::fs::remove_dir_all(&d).ok();
    }
}