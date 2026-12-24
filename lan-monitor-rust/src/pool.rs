//! 矿池侧算力取回 + 身份解析 (对应 pool_stats.py)。
//!
//! 本地读到的是"矿工自己报的速度", 矿池记的是"真正被接受的有效算力"。
//! 设计要点与 Python 版一致:
//!   · 不改矿机端: 币种/钱包/worker/矿池域名全部从矿工日志解析;
//!   · 取数在后台线程做, 结果按 (provider, coin, wallet, host) 缓存 90s;
//!   · 只用公开只读接口, 不需要 key。
use regex::Regex;
use serde::Serialize;
use serde_json::Value;
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;
use std::time::{SystemTime, UNIX_EPOCH};

/// 同 (矿池, 币, 钱包) 的最小取数间隔(秒)
pub const POOL_TTL: f64 = 90.0;
pub const HTTP_TIMEOUT_SECS: u64 = 10;
const UA: &str = "miner-lan-monitor/1.0";

fn now_f() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

// ---------------------------------------------------------------- 身份解析

fn re_coin() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"\bcoin=([A-Za-z0-9]+)\s+wallet=(\S+)").unwrap())
}
fn re_pool() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"\bpool\s+([A-Za-z0-9][A-Za-z0-9.\-]*)\:(\d+)").unwrap())
}

/// 币种名 → kryptex 的 ticker (日志里写的是全名, URL 里要 ticker)
fn kryptex_ticker(coin: &str) -> String {
    match coin {
        "pearl" => "prl".to_string(),
        "quantus" => "qtc".to_string(),
        other => other.to_string(),
    }
}

pub fn provider_of(host: &str) -> String {
    let host = host.to_lowercase();
    if host.is_empty() {
        return String::new();
    }
    if host.contains("kryptex") {
        "kryptex".into()
    } else if host.contains("herominers") {
        "herominers".into()
    } else if host.contains("2miners") {
        "2miners".into()
    } else if host.contains("alephium") {
        // alephium.herominers.com 走同一套接口
        "herominers".into()
    } else {
        "other".into()
    }
}

/// 矿池身份 (币/钱包/worker/矿池域名/厂商)。
#[derive(Clone, Debug, Default, PartialEq, Serialize)]
pub struct Identity {
    pub coin: String,
    pub wallet: String,
    pub worker: String,
    pub host: String,
    pub port: String,
    pub provider: String,
    pub ticker: String,
}

/// 从矿工日志行里解析身份 (倒序扫, 最后一次启动的行优先)。
/// 返回 None 表示没认出来 (wallet 为空)。
pub fn parse_identity(lines: &[String]) -> Option<Identity> {
    let mut coin = String::new();
    let mut wallet = String::new();
    let mut worker = String::new();
    let mut host = String::new();
    let mut port = String::new();
    for ln in lines.iter().rev() {
        if host.is_empty() {
            if let Some(c) = re_pool().captures(ln) {
                host = c[1].to_string();
                port = c[2].to_string();
            }
        }
        if wallet.is_empty() {
            if let Some(c) = re_coin().captures(ln) {
                coin = c[1].to_lowercase();
                let raw = &c[2];
                if let Some(idx) = raw.find('/') {
                    // peakminer: wallet/worker
                    wallet = raw[..idx].trim().to_string();
                    worker = raw[idx + 1..].trim().to_string();
                } else if provider_of(&host) == "2miners" && raw.contains('.') {
                    // 2miners: wallet.worker
                    let idx = raw.rfind('.').unwrap();
                    wallet = raw[..idx].trim().to_string();
                    worker = raw[idx + 1..].trim().to_string();
                } else {
                    wallet = raw.trim().to_string();
                }
            }
        }
        if !host.is_empty() && !wallet.is_empty() {
            break;
        }
    }
    if wallet.is_empty() {
        return None;
    }
    let prov = provider_of(&host);
    let ticker = kryptex_ticker(&coin);
    Some(Identity {
        coin,
        wallet,
        worker,
        host,
        port,
        provider: prov,
        ticker,
    })
}

// ---------------------------------------------------------------- 日志读取

/// 读日志文件开头 n 字节 (身份行在启动处, 环形缓冲里早没了)。
pub fn read_head(path: &Path, n: u64) -> Vec<String> {
    use std::io::{Read, Seek, SeekFrom};
    let Ok(mut f) = std::fs::File::open(path) else {
        return Vec::new();
    };
    let mut buf = vec![0u8; n as usize];
    let mut got = Vec::new();
    loop {
        match f.read(&mut buf) {
            Ok(0) => break,
            Ok(k) => got.extend_from_slice(&buf[..k]),
            Err(_) => break,
        }
        if got.len() as u64 >= n {
            break;
        }
    }
    let _ = f.seek(SeekFrom::Start(0));
    split_lines_lossy(&got)
}

/// 从文件末尾往前读 nbytes 字节并按行切开 (近似: 首行可能是半截, 无妨)。
pub fn read_tail_lines(path: &Path, nbytes: u64) -> Vec<String> {
    use std::io::{Read, Seek, SeekFrom};
    let Ok(meta) = std::fs::metadata(path) else {
        return Vec::new();
    };
    let size = meta.len();
    let Ok(mut f) = std::fs::File::open(path) else {
        return Vec::new();
    };
    let start = size.saturating_sub(nbytes);
    if f.seek(SeekFrom::Start(start)).is_err() {
        return Vec::new();
    }
    let mut got = Vec::new();
    if f.read_to_end(&mut got).is_err() {
        return Vec::new();
    }
    split_lines_lossy(&got)
}

fn split_lines_lossy(bytes: &[u8]) -> Vec<String> {
    let text = String::from_utf8_lossy(bytes);
    text.split('\n').map(|l| l.trim_end_matches('\r').to_string()).collect()
}

// ---------------------------------------------------------------- 全文件扫描

static IDENT_CACHE: OnceLock<std::sync::Mutex<HashMap<PathBuf, (u64, Option<Identity>)>>> =
    OnceLock::new();

fn ident_cache() -> &'static std::sync::Mutex<HashMap<PathBuf, (u64, Option<Identity>)>> {
    IDENT_CACHE.get_or_init(|| std::sync::Mutex::new(HashMap::new()))
}

/// 从日志全文件里找身份行: 从末尾按 4MB 块向前翻, 每块内复用 parse_identity,
/// 找到即停, 最多翻 64MB。结果按 (path, size) 缓存; 轮转后 size 变小自动重扫。
/// 当前日志被轮转过且此后矿工没重启 → 回退到 <path>.1 / <path>.old。
pub fn read_identity_scan(path: &Path, block: u64, max_bytes: u64) -> Option<Identity> {
    let Ok(size) = std::fs::metadata(path).map(|m| m.len()) else {
        return None;
    };
    {
        let cache = ident_cache().lock().unwrap();
        if let Some((cached_size, ident)) = cache.get(path) {
            if *cached_size == size {
                return ident.clone();
            }
        }
    }
    let mut ident: Option<Identity> = None;
    {
        use std::io::{Read, Seek, SeekFrom};
        if let Ok(mut f) = std::fs::File::open(path) {
            let mut pos = size;
            let mut scanned = 0u64;
            while pos > 0 && scanned < max_bytes {
                let step = block.min(pos);
                pos -= step;
                scanned += step;
                if f.seek(SeekFrom::Start(pos)).is_err() {
                    break;
                }
                let mut buf = vec![0u8; step as usize];
                let mut got = Vec::new();
                let mut ok = true;
                while got.len() < step as usize {
                    match f.read(&mut buf) {
                        Ok(0) => {
                            ok = false;
                            break;
                        }
                        Ok(k) => got.extend_from_slice(&buf[..k]),
                        Err(_) => {
                            ok = false;
                            break;
                        }
                    }
                }
                if !ok && got.is_empty() {
                    break;
                }
                let lines = split_lines_lossy(&got);
                if let Some(found) = parse_identity(&lines) {
                    ident = Some(found);
                    break;
                }
            }
        }
    }
    {
        let mut cache = ident_cache().lock().unwrap();
        cache.insert(path.to_path_buf(), (size, ident.clone()));
    }
    if ident.is_some() {
        return ident;
    }
    // 回退到轮转前的日志
    for alt in [
        {
            let mut p = path.as_os_str().to_os_string();
            p.push(".1");
            PathBuf::from(p)
        },
        {
            let mut p = path.as_os_str().to_os_string();
            p.push(".old");
            PathBuf::from(p)
        },
    ] {
        if !alt.is_file() {
            continue;
        }
        if let Some(alt_ident) = read_identity_scan(&alt, block, max_bytes) {
            let mut cache = ident_cache().lock().unwrap();
            cache.insert(path.to_path_buf(), (size, Some(alt_ident.clone())));
            return Some(alt_ident);
        }
    }
    ident
}

// ---------------------------------------------------------------- HTTP + 归一化

fn num(v: &Value) -> Option<f64> {
    match v {
        Value::Number(n) => n.as_f64(),
        Value::String(s) => s.trim().parse::<f64>().ok(),
        _ => None,
    }
}

fn http_json(url: &str) -> Result<Value, String> {
    let client = reqwest::blocking::Client::builder()
        .user_agent(UA)
        .timeout(std::time::Duration::from_secs(HTTP_TIMEOUT_SECS))
        .build()
        .map_err(|e| e.to_string())?;
    let resp = client
        .get(url)
        .header("Accept", "application/json")
        .send()
        .map_err(|e| e.to_string())?;
    if !resp.status().is_success() {
        return Err(format!("HTTP {}", resp.status()));
    }
    let text = resp.text().map_err(|e| e.to_string())?;
    serde_json::from_str(&text).map_err(|e| format!("JSON 解析失败: {e}"))
}

fn kryptex_url(ident: &Identity) -> String {
    let ticker = if ident.ticker.is_empty() {
        ident.coin.clone()
    } else {
        ident.ticker.clone()
    };
    format!(
        "https://pool.kryptex.com/{}/api/v3/miner/workers/{}",
        ticker, ident.wallet
    )
}

const HEROMINERS_REGIONS: [&str; 14] = [
    "de", "eu", "us", "sg", "hk", "ru", "ae", "br", "jp", "kr", "cn", "ca", "au", "int",
];

fn herominers_url(ident: &Identity) -> String {
    let host = ident.host.to_lowercase();
    let base = if host.contains("herominers") {
        let parts: Vec<&str> = host.split('.').collect();
        if parts.len() >= 3 {
            // de.pearl.herominers.com → pearl.herominers.com (接口不在区域子域上)
            parts[parts.len() - 3..].join(".")
        } else {
            host.clone()
        }
    } else {
        format!("{}.herominers.com", ident.coin)
    };
    let _ = HEROMINERS_REGIONS; // 区域子域判断在 Python 版里是冗余分支, 结果一致
    format!("https://{base}/api/stats_address?address={}", ident.wallet)
}

fn twominers_url(ident: &Identity) -> String {
    let host = ident.host.to_lowercase();
    let base = if host.contains("2miners") {
        host
    } else {
        format!("{}.2miners.com", ident.coin)
    };
    format!("https://{base}/api/accounts/{}", ident.wallet)
}

/// 矿池侧单个 worker 的统计。
#[derive(Clone, Debug, Default, Serialize)]
pub struct WorkerStat {
    pub status: String,
    pub hs_30m: Option<f64>,
    pub hs_3h: Option<f64>,
    pub hs_24h: Option<f64>,
    pub valid: Value,
    pub stale: Value,
    pub invalid: Value,
    pub agent: String,
    pub last_share: Value,
}

fn val(v: Option<&Value>) -> Value {
    v.cloned().unwrap_or(Value::Null)
}

/// kryptex v3 workers → {worker: {...}}
fn norm_kryptex(d: &Value) -> HashMap<String, WorkerStat> {
    let mut out = HashMap::new();
    let Some(results) = d.get("results").and_then(|v| v.as_array()) else {
        return out;
    };
    for w in results {
        let Some(w) = w.as_object() else { continue };
        let name = w.get("worker").and_then(|v| v.as_str()).unwrap_or("").to_string();
        if name.is_empty() {
            continue;
        }
        out.insert(
            name,
            WorkerStat {
                status: w.get("status").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                hs_30m: w.get("avg_hashrate_30m").and_then(num),
                hs_3h: w.get("avg_hashrate_3h").and_then(num),
                hs_24h: w.get("avg_hashrate_24h").and_then(num),
                valid: val(w.get("valid")),
                stale: val(w.get("stale")),
                invalid: val(w.get("invalid")),
                agent: w.get("agent").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                last_share: val(w.get("last_share")),
            },
        );
    }
    out
}

/// HeroMiners stats_address → {worker: {...}}
fn norm_herominers(d: &Value) -> HashMap<String, WorkerStat> {
    let mut out = HashMap::new();
    let Some(workers) = d.get("workers").and_then(|v| v.as_array()) else {
        return out;
    };
    for w in workers {
        let Some(w) = w.as_object() else { continue };
        let name = w
            .get("name")
            .or_else(|| w.get("worker"))
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        if name.is_empty() {
            continue;
        }
        let mut hs: Option<f64> = None;
        for k in ["hashrate", "currentHashrate", "current_hashrate"] {
            if let Some(v) = w.get(k).and_then(num) {
                hs = Some(v);
                break;
            }
        }
        let offline = w.get("offline").and_then(|v| v.as_bool());
        let h30 = w.get("hashrate_30m").and_then(num).or(hs);
        let h3 = w.get("hashrate_3h").and_then(num).or(hs);
        out.insert(
            name,
            WorkerStat {
                status: if offline == Some(true) { "offline" } else { "online" }.to_string(),
                hs_30m: h30,
                hs_3h: h3,
                hs_24h: w.get("hashrate_24h").and_then(num),
                valid: val(w.get("valid")),
                stale: val(w.get("stale")),
                invalid: val(w.get("invalid")),
                agent: w.get("agent").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                last_share: w
                    .get("lastShare")
                    .or_else(|| w.get("last_share"))
                    .cloned()
                    .unwrap_or(Value::Null),
            },
        );
    }
    out
}

/// 2miners accounts → {worker: {...}} (hr=24h, hr2/hr6=6h, rhr=当前)
fn norm_2miners(d: &Value) -> HashMap<String, WorkerStat> {
    let mut out = HashMap::new();
    let Some(workers) = d.get("workers").and_then(|v| v.as_object()) else {
        return out;
    };
    for (name, w) in workers {
        let Some(w) = w.as_object() else { continue };
        let offline = w.get("offline").and_then(|v| v.as_bool()).unwrap_or(false);
        let rhr = w.get("rhr").and_then(num);
        let hr6 = w.get("hr6").and_then(num);
        let hr = w.get("hr").and_then(num);
        out.insert(
            name.clone(),
            WorkerStat {
                status: if offline { "offline" } else { "online" }.to_string(),
                hs_30m: rhr.or(hr6),
                hs_3h: hr6.or(hr),
                hs_24h: hr,
                valid: val(w.get("sharesValid")),
                stale: val(w.get("sharesStale")),
                invalid: val(w.get("sharesInvalid")),
                agent: w.get("miner").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                last_share: val(w.get("lastBeat")),
            },
        );
    }
    out
}

// ---------------------------------------------------------------- PoolWatcher

#[derive(Clone, Debug, Default, Serialize)]
pub struct PoolData {
    pub workers: HashMap<String, WorkerStat>,
    pub ts: f64,
    pub error: String,
}

type PoolKey = (String, String, String, String); // provider, coin, wallet, host

#[derive(Default)]
struct WatcherInner {
    cache: HashMap<PoolKey, PoolData>,
    busy: std::collections::HashSet<PoolKey>,
}

/// 矿池侧 worker 算力的带缓存取数器 (后台线程, 绝不阻塞界面)。
#[derive(Clone)]
pub struct PoolWatcher {
    ttl: f64,
    inner: std::sync::Arc<std::sync::Mutex<WatcherInner>>,
}

impl Default for PoolWatcher {
    fn default() -> Self {
        Self::new()
    }
}

impl PoolWatcher {
    pub fn new() -> Self {
        Self {
            ttl: POOL_TTL,
            inner: std::sync::Arc::new(std::sync::Mutex::new(WatcherInner::default())),
        }
    }

    fn key(ident: &Identity) -> PoolKey {
        (
            ident.provider.clone(),
            ident.coin.clone(),
            ident.wallet.clone(),
            ident.host.clone(),
        )
    }

    /// 立即返回 (可能是上次的缓存); 数据过期时后台线程刷新。
    pub fn get(&self, ident: &Identity) -> PoolData {
        if ident.wallet.is_empty() {
            return PoolData {
                workers: HashMap::new(),
                ts: 0.0,
                error: "未识别到钱包".into(),
            };
        }
        let supported = matches!(
            ident.provider.as_str(),
            "kryptex" | "herominers" | "2miners"
        );
        if !supported {
            let shown = if ident.host.is_empty() {
                ident.provider.clone()
            } else {
                ident.host.clone()
            };
            return PoolData {
                workers: HashMap::new(),
                ts: 0.0,
                error: format!("不支持的矿池: {shown}"),
            };
        }
        let key = Self::key(ident);
        let hit: Option<PoolData> = {
            let inner = self.inner.lock().unwrap();
            inner.cache.get(&key).cloned()
        };
        let fresh = hit
            .as_ref()
            .map(|d| now_f() - d.ts < self.ttl)
            .unwrap_or(false);
        if !fresh {
            self.spawn(ident.clone(), key);
        }
        if let Some(d) = hit {
            return d;
        }
        PoolData {
            workers: HashMap::new(),
            ts: 0.0,
            error: "正在获取矿池数据…".into(),
        }
    }

    fn spawn(&self, ident: Identity, key: PoolKey) {
        {
            let mut inner = self.inner.lock().unwrap();
            if inner.busy.contains(&key) {
                return;
            }
            inner.busy.insert(key.clone());
        }
        let inner = self.inner.clone();
        std::thread::spawn(move || {
            let mut workers = HashMap::new();
            let mut err = String::new();
            let result = fetch_pool(&ident);
            match result {
                Ok(ws) => {
                    if ws.is_empty() {
                        err = "矿池没有返回任何 worker".into();
                    }
                    workers = ws;
                }
                Err(e) => err = e,
            }
            let mut inner = inner.lock().unwrap();
            let old = inner.cache.get(&key).cloned().unwrap_or_default();
            // 取失败时保留上次成功的 workers, 只更新错误信息与时间戳
            let keep = if !err.is_empty() && !old.workers.is_empty() {
                old.workers
            } else {
                HashMap::new()
            };
            let final_workers = if workers.is_empty() { keep } else { workers };
            inner.busy.remove(&key);
            inner.cache.insert(
                key,
                PoolData {
                    workers: final_workers,
                    ts: now_f(),
                    error: err,
                },
            );
        });
    }
}

fn fetch_pool(ident: &Identity) -> Result<HashMap<String, WorkerStat>, String> {
    let (url_fn, norm): (fn(&Identity) -> String, fn(&Value) -> HashMap<String, WorkerStat>) =
        match ident.provider.as_str() {
            "kryptex" => (kryptex_url, norm_kryptex as fn(&Value) -> _),
            "herominers" => (herominers_url, norm_herominers as fn(&Value) -> _),
            "2miners" => (twominers_url, norm_2miners as fn(&Value) -> _),
            other => {
                return Err(format!("不支持的矿池: {other}"));
            }
        };
    let url = url_fn(ident);
    let d = http_json(&url)?;
    if let Some(e) = d.get("error").and_then(|v| v.as_str()) {
        if !e.is_empty() {
            return Err(format!("矿池返回: {e}"));
        }
    }
    Ok(norm(&d))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn lines(v: &[&str]) -> Vec<String> {
        v.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn test_parse_identity_peakminer() {
        let id = parse_identity(&lines(&[
            "noise line",
            "INFO peakminer/2.19.2 — coin=pearl wallet=prl1abc.../3070-3 worker= xxx",
            "INFO peakminer/2.19.2 — coin=pearl wallet=prl1xyz/3070-3",
            "pool prl-us.kryptex.network:8048",
        ]))
        .unwrap();
        assert_eq!(id.coin, "pearl");
        assert_eq!(id.wallet, "prl1xyz");
        assert_eq!(id.worker, "3070-3");
        assert_eq!(id.host, "prl-us.kryptex.network");
        assert_eq!(id.port, "8048");
        assert_eq!(id.provider, "kryptex");
        assert_eq!(id.ticker, "prl");
    }

    #[test]
    fn test_parse_identity_2miners_dot() {
        // 注意行序: 倒序扫描时 pool 行必须排在 wallet 行**之后** (先被处理),
        // host 已知后才能触发 2miners 的 wallet.worker 点号拆分 (与 Python 版一致)
        let id = parse_identity(&lines(&[
            "coin=eth wallet=0xabc.3070-12",
            "pool eth-us.2miners.com:3333",
        ]))
        .unwrap();
        assert_eq!(id.wallet, "0xabc");
        assert_eq!(id.worker, "3070-12");
        assert_eq!(id.provider, "2miners");
    }

    #[test]
    fn test_parse_identity_none() {
        assert!(parse_identity(&lines(&["nothing here"])).is_none());
        assert!(parse_identity(&[]).is_none());
    }

    #[test]
    fn test_provider_of() {
        assert_eq!(provider_of("prl-us.kryptex.network"), "kryptex");
        assert_eq!(provider_of("alephium.herominers.com"), "herominers");
        assert_eq!(provider_of(""), "");
        assert_eq!(provider_of("xmr.minexmr.com"), "other");
    }

    #[test]
    fn test_urls() {
        let id = Identity {
            coin: "pearl".into(),
            wallet: "prl1x".into(),
            worker: "w".into(),
            host: "de.pearl.herominers.com".into(),
            port: "3333".into(),
            provider: "herominers".into(),
            ticker: "prl".into(),
        };
        assert_eq!(
            herominers_url(&id),
            "https://pearl.herominers.com/api/stats_address?address=prl1x"
        );
        let id2 = Identity {
            coin: "pearl".into(),
            wallet: "prl1x".into(),
            host: "prl-us.kryptex.network".into(),
            provider: "kryptex".into(),
            ticker: "prl".into(),
            ..Default::default()
        };
        assert_eq!(
            kryptex_url(&id2),
            "https://pool.kryptex.com/prl/api/v3/miner/workers/prl1x"
        );
    }

    #[test]
    fn test_norm_kryptex() {
        let d = serde_json::json!({"results": [
            {"worker": "3070-3", "status": "online", "avg_hashrate_30m": 470e9,
             "avg_hashrate_3h": 468e9, "avg_hashrate_24h": 460e9,
             "valid": 100, "stale": 2, "invalid": 0, "agent": "peakminer 2.22", "last_share": 123},
            {"worker": ""},
            "junk"
        ]});
        let ws = norm_kryptex(&d);
        assert_eq!(ws.len(), 1);
        let w = ws.get("3070-3").unwrap();
        assert_eq!(w.hs_30m, Some(470e9));
        assert_eq!(w.valid, serde_json::json!(100));
    }
}