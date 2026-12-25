//! 拉取轮询器 (对应 minermon.py 的 PullPoller): 收集端主动去矿机拉数据。
//!
//! 矿机端跑 agent 的 HTTP 接口 (默认端口 8790, 环境变量 IMGTOOL_PULL_PORT 可改):
//!   GET  /api  取状态包 (与矿机推给收集端 /report 的形状一致)
//!   POST /cmd  下发指令队列
//!
//! 为什么反过来拉: 原先是"矿机推给收集端固定 IP", 采集电脑一换 IP 全断。
//! 这里由收集端主动拉, 电脑 IP 怎么变都不影响; 定期扫网段找 8790 端口,
//! DHCP 换了新 IP 的机器能按 MAC 自己认回来。
//!
//! 设计要点 (与 Python 版逐条对齐):
//!   · 只在"推"失效时才真拉 —— 心跳超过 stale_after 秒没更新的机器才去拉,
//!     正常运行时零额外开销, 也不会和推送重复入库;
//!   · 认证墙冷却: 端口开着但不是矿机 (401/403/响应非JSON/无身份字段) → 冷却 1h,
//!     免得每轮扫描都白打一遍还刷爆 pull.log; 连接拒绝/超时不冷却 (矿机可能只是重启中);
//!   · 局域网请求必须绕过系统代理 (本机开着 Clash 时 urllib 默认走 HTTP_PROXY,
//!     局域网 IP 被代理吞掉 → 拉取永远失败);
//!   · pull.log 滚动截断: 超 4MB 只保留最后 512KB (无上限追加实测长到 23.5MB)。
use crate::config::pull_log_path;
use crate::core::{now, SharedCore};
use crate::util::hhmmss_date;
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::net::{IpAddr, SocketAddr, TcpStream, UdpSocket};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

/// 拉取统计 (对应 Python 版的 stats 字典: polls/ok/sweeps/found)。
#[derive(Default)]
pub struct PollStats {
    pub polls: AtomicU64,
    pub ok: AtomicU64,
    pub sweeps: AtomicU64,
    pub found: AtomicU64,
}

impl PollStats {
    /// (polls, ok, sweeps, found) 快照。
    pub fn snapshot(&self) -> (u64, u64, u64, u64) {
        (
            self.polls.load(Ordering::Relaxed),
            self.ok.load(Ordering::Relaxed),
            self.sweeps.load(Ordering::Relaxed),
            self.found.load(Ordering::Relaxed),
        )
    }
}

pub struct PullPoller {
    core: SharedCore,
    /// 局域网 HTTP 客户端: no_proxy 绕开系统代理, 4s 超时 (对应 Python 的 timeout=4.0)。
    http: reqwest::blocking::Client,
    port: u16,
    interval: Duration,
    sweep_every: f64,
    stale_after: f64,
    timeout: Duration,
    /// {ip: 冷却到期 epoch} —— 只对"响应了但解析不出矿机数据"的冷却。
    wall_cool: Mutex<HashMap<String, f64>>,
    last_sweep: Mutex<f64>,
    sweeping: AtomicBool,
    stop: Arc<AtomicBool>,
    stats: Arc<PollStats>,
}

impl PullPoller {
    pub fn new(core: SharedCore) -> Self {
        let port = std::env::var("IMGTOOL_PULL_PORT")
            .ok()
            .and_then(|s| s.parse().ok())
            .unwrap_or(8790u16);
        let http = reqwest::blocking::Client::builder()
            .no_proxy()
            .timeout(Duration::from_secs(4))
            .build()
            .expect("构建 reqwest 客户端失败");
        Self {
            core,
            http,
            port,
            interval: Duration::from_secs_f64(5.0),
            sweep_every: 180.0,
            stale_after: 20.0,
            timeout: Duration::from_secs(4),
            wall_cool: Mutex::new(HashMap::new()),
            last_sweep: Mutex::new(0.0),
            sweeping: AtomicBool::new(false),
            stop: Arc::new(AtomicBool::new(false)),
            stats: Arc::new(PollStats::default()),
        }
    }

    fn cool(&self, ip: &str) {
        if let Ok(mut m) = self.wall_cool.lock() {
            m.insert(ip.to_string(), now() + 3600.0);
        }
    }

    fn cooled(&self, ip: &str) -> bool {
        self.wall_cool
            .lock()
            .map(|m| m.get(ip).map_or(false, |&until| now() < until))
            .unwrap_or(false)
    }

    /// 拉取线程的诊断日志 (GUI 无控制台, 出问题只能靠文件)。
    /// 滚动截断: 超过 4MB 只保留最后 512KB —— 从第一个完整行开始留。
    fn dbg(&self, msg: &str) {
        let p = pull_log_path();
        if let Ok(meta) = std::fs::metadata(&p) {
            if meta.len() > 4 * 1024 * 1024 {
                if let Ok(data) = std::fs::read(&p) {
                    let start = data.len().saturating_sub(512 * 1024);
                    let tail = &data[start..];
                    let cut = tail
                        .iter()
                        .position(|&b| b == b'\n')
                        .map(|i| i + 1)
                        .unwrap_or(tail.len());
                    let _ = std::fs::write(&p, &tail[cut..]);
                }
            }
        }
        use std::io::Write;
        if let Ok(mut f) = std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(&p)
        {
            let _ = writeln!(f, "{}  {}", hhmmss_date(), msg);
        }
    }

    // ---------- 单个机器 ----------

    /// 拉一台机器, 成功返回 true。
    fn fetch(&self, ip: &str) -> bool {
        if self.cooled(ip) {
            return false; // 认证墙冷却中, 不白打
        }
        let url = format!("http://{}:{}/api", ip, self.port);
        let resp = match self.http.get(&url).send() {
            Ok(r) => r,
            Err(e) => {
                // 连接拒绝/超时不冷却: 矿机可能只是重启中, 下轮还要再试
                self.dbg(&format!("拉取失败 {}: {}", ip, e));
                return false;
            }
        };
        let status = resp.status().as_u16();
        // 401/403 = 端口被别的服务占着 (如 caddy-panel 的 Basic-Auth), 不是矿机
        // → 冷却 1h, 免得每轮扫描都白打+刷日志。
        if status == 401 || status == 403 {
            self.cool(ip);
            self.dbg(&format!("跳过 {}: HTTP {} (非矿机服务, 冷却1h)", ip, status));
            return false;
        }
        if !resp.status().is_success() {
            self.dbg(&format!("拉取失败 {}: HTTP {}", ip, status));
            return false;
        }
        let text = match resp.text() {
            Ok(t) => t,
            Err(e) => {
                self.cool(ip);
                self.dbg(&format!("跳过 {}: 响应读取失败 ({}), 冷却1h", ip, e));
                return false;
            }
        };
        // Python: json.loads(r.read().decode("utf-8") or "{}") —— 空体按 {} 处理
        // (走"无身份字段"冷却), 不是非JSON。
        let payload: Value = if text.trim().is_empty() {
            json!({})
        } else {
            match serde_json::from_str::<Value>(&text) {
                Ok(v) => v,
                Err(e) => {
                    // 有响应但根本不是 JSON (空体/网关页) —— 同样按"非矿机"冷却
                    self.cool(ip);
                    self.dbg(&format!("跳过 {}: 响应非JSON ({}), 冷却1h", ip, e));
                    return false;
                }
            }
        };
        let has_name = payload
            .get("name")
            .and_then(|v| v.as_str())
            .map(|s| !s.is_empty())
            .unwrap_or(false);
        if !payload.is_object() || !has_name {
            // 有响应但解析不出矿机数据 (JSON 但没 name)
            self.cool(ip);
            self.dbg(&format!("跳过 {}: 响应无矿机身份字段, 冷却1h", ip));
            return false;
        }
        self.stats.polls.fetch_add(1, Ordering::Relaxed);
        let name = payload
            .get("name")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        {
            let mut core = self.core.lock().unwrap_or_else(|e| e.into_inner());
            if let Err(e) = core.handle_report(&payload, ip, false) {
                self.dbg(&format!("拉取入库失败 {}: {}", ip, e));
                return false;
            }
        }
        self.stats.ok.fetch_add(1, Ordering::Relaxed);
        self.dbg(&format!("拉取入库成功 {} ({})", ip, name));
        self.deliver_cmds(ip, &payload);
        true
    }

    /// 把队列里的指令通过 POST /cmd 直接发给机器。
    /// key 与 handle_report 的主键一致 (mac → mid → payload ip → 拨号 ip);
    /// POST 成功才清队列 (对应 Python 的 pending.pop), 失败静默留下轮再试。
    fn deliver_cmds(&self, ip: &str, payload: &Value) {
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
            .to_lowercase();
        let pip = payload
            .get("ip")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim();
        let key = if !mac.is_empty() {
            mac
        } else if !mid.is_empty() {
            mid
        } else if !pip.is_empty() {
            pip.to_string()
        } else {
            ip.to_string()
        };
        let cmds = {
            let core = self.core.lock().unwrap_or_else(|e| e.into_inner());
            core.peek_pending_cmds(&key)
        };
        if cmds.is_empty() {
            return;
        }
        let url = format!("http://{}:{}/cmd", ip, self.port);
        let body = json!({"commands": cmds});
        let res = self
            .http
            .post(&url)
            .timeout(self.timeout + Duration::from_secs(2))
            .header("Content-Type", "application/json")
            .json(&body)
            .send();
        // 必须看 HTTP 状态码: 只要 TCP 有响应就出队的话, agent 回 500/404
        // (例如旧版没有 /cmd 路由) 也会被当成"已送达", 指令实际从未执行
        let delivered = res.map(|r| r.status().is_success()).unwrap_or(false);
        if delivered {
            let mut core = self.core.lock().unwrap_or_else(|e| e.into_inner());
            core.drop_pending(&key);
        } else {
            // 保留队列, 下轮重试
        }
    }

    // ---------- 网段发现 ----------

    /// 要扫的网段: (展示串, 网络号 u32, 前缀)。
    /// 环境变量 IMGTOOL_SCAN_NETS 可覆盖 (逗号分隔 CIDR);
    /// 默认固定扫有线 192.168.2.x + Wi-Fi 192.168.10.x, 再加按现有行推断的网段。
    /// 不能只从"现有行"推断 —— 一台机器一旦从列表里消失, 它的网段就不在推断
    /// 结果里了, 于是永远扫不到、再也拉不回来。去重保持顺序。
    fn nets(&self) -> Vec<(String, u32, u32)> {
        let mut out: Vec<(String, u32, u32)> = Vec::new();
        let env = std::env::var("IMGTOOL_SCAN_NETS").unwrap_or_default();
        if !env.trim().is_empty() {
            for x in env.split(',') {
                let x = x.trim();
                if x.is_empty() {
                    continue;
                }
                if let Some(n) = parse_cidr(x) {
                    out.push(n);
                }
            }
            return dedup_nets(out);
        }
        for x in ["<IP>/24", "<IP>/24"] {
            if let Some(n) = parse_cidr(x) {
                out.push(n);
            }
        }
        let mut seeds: Vec<String> = Vec::new();
        // 按现有行推断
        if let Ok(mut core) = self.core.lock() {
            for r in core.rows() {
                if let Some(ip) = r.get("ip").and_then(|v| v.as_str()) {
                    if ip.matches('.').count() == 3 {
                        if let Some((prefix, _)) = ip.rsplit_once('.') {
                            seeds.push(prefix.to_string());
                        }
                    }
                }
            }
        }
        // 本机出口网段 (UDP connect 不发包, 只查路由表)
        if let Ok(s) = UdpSocket::bind("0.0.0.0:0") {
            if s.connect("8.8.8.8:80").is_ok() {
                if let Ok(addr) = s.local_addr() {
                    if let IpAddr::V4(v4) = addr.ip() {
                        let o = v4.octets();
                        seeds.push(format!("{}.{}.{}", o[0], o[1], o[2]));
                    }
                }
            }
        }
        for s0 in seeds {
            if let Some(n) = parse_cidr(&format!("{s0}.0/24")) {
                out.push(n);
            }
        }
        dedup_nets(out)
    }

    /// 扫一遍网段: 探测开放 8790 的主机, 逐个 fetch。
    fn sweep(&self) {
        let nets = self.nets();
        let net_strs: Vec<&str> = nets.iter().map(|(s, _, _)| s.as_str()).collect();
        let mut ips: Vec<String> = Vec::new();
        for &(_, net, prefix) in nets.iter() {
            if prefix < 8 {
                // 掩段太小的"网段"是误配置, 扫不动 (Python 版会挂死在这里)
                self.dbg(&format!("跳过过大的网段 /{prefix}"));
                continue;
            }
            ips.extend(enumerate_hosts(net, prefix));
        }
        self.dbg(&format!(
            "扫描开始 网段=[{}] 主机数={}",
            net_strs.join(", "),
            ips.len()
        ));
        if ips.is_empty() {
            return;
        }
        // 96 并发探测 (对应 ThreadPoolExecutor(max_workers=96));
        // ex.map 保序 → 结果按主机索引排序, 与 Python 版顺序一致。
        let port = self.port;
        let found: Vec<String> = std::thread::scope(|s| {
            let ips_ref = &ips;
            let n = ips_ref.len();
            let nw = 96usize.min(n);
            let mut handles = Vec::new();
            // 静态跨步分片: 第 k 号工线程负责下标 k, k+nw, k+2nw… (无需共享计数器;
            // 结果最后按下标排序, 与 Python ex.map 的保序一致)
            for k in 0..nw {
                handles.push(s.spawn(move || {
                    let mut local: Vec<(usize, String)> = Vec::new();
                    let mut i = k;
                    while i < n {
                        if let Ok(addr) =
                            format!("{}:{}", ips_ref[i], port).parse::<SocketAddr>()
                        {
                            if TcpStream::connect_timeout(&addr, Duration::from_millis(350))
                                .is_ok()
                            {
                                local.push((i, ips_ref[i].clone()));
                            }
                        }
                        i += nw;
                    }
                    local
                }));
            }
            let mut all: Vec<(usize, String)> = Vec::new();
            for h in handles {
                if let Ok(local) = h.join() {
                    all.extend(local);
                }
            }
            all.sort_by_key(|(i, _)| *i);
            all.into_iter().map(|(_, ip)| ip).collect()
        });
        self.stats.sweeps.fetch_add(1, Ordering::Relaxed);
        self.stats.found.store(found.len() as u64, Ordering::Relaxed);
        self.dbg(&format!(
            "扫描完成 开放 {} 台: [{}]",
            found.len(),
            found.join(", ")
        ));
        for ip in found {
            if self.stop.load(Ordering::Relaxed) {
                break;
            }
            self.fetch(&ip);
        }
    }
}

// ---------------------------------------------------------------- 工具函数

/// "a.b.c.d/nn" → (规范展示串, 网络号, 前缀)。非法 → None。
fn parse_cidr(s: &str) -> Option<(String, u32, u32)> {
    let (addr, prefix) = s.split_once('/')?;
    let prefix: u32 = prefix.trim().parse().ok()?;
    if prefix > 32 {
        return None;
    }
    let oct: Vec<u32> = addr
        .split('.')
        .map(|p| p.trim().parse().ok())
        .collect::<Option<Vec<_>>>()?;
    if oct.len() != 4 || oct.iter().any(|o| *o > 255) {
        return None;
    }
    let net = (oct[0] << 24) | (oct[1] << 16) | (oct[2] << 8) | oct[3];
    let mask = if prefix == 0 {
        0u32
    } else if prefix >= 32 {
        u32::MAX
    } else {
        u32::MAX << (32 - prefix)
    };
    let network = net & mask;
    Some((format!("{}/{}", fmt_ip(network), prefix), network, prefix))
}

fn fmt_ip(n: u32) -> String {
    format!(
        "{}.{}.{}.{}",
        (n >> 24) & 0xFF,
        (n >> 16) & 0xFF,
        (n >> 8) & 0xFF,
        n & 0xFF
    )
}

/// 去重 (按 网络号+前缀), 保持顺序 —— 固定网段与按行推断的网段经常重叠
/// (实测扫出 5 段里 2 段重复, 1270 台主机白扫一遍)。
fn dedup_nets(v: Vec<(String, u32, u32)>) -> Vec<(String, u32, u32)> {
    let mut seen = HashSet::new();
    let mut out = Vec::new();
    for (s, net, prefix) in v {
        if seen.insert((net, prefix)) {
            out.push((s, net, prefix));
        }
    }
    out
}

/// n.hosts() 的等价物: /24 → 254 个可用主机 (去掉网络号和广播地址);
/// /31 → 两个地址, /32 → 一个 (与 Python ipaddress 的行为一致)。
fn enumerate_hosts(net: u32, prefix: u32) -> Vec<String> {
    if prefix < 8 {
        return Vec::new(); // 防御: 巨大的"网段"不扫
    }
    let host_bits = 32 - prefix;
    let total = 1u64 << host_bits;
    if total <= 2 {
        if prefix >= 32 {
            return vec![fmt_ip(net)];
        }
        return vec![fmt_ip(net), fmt_ip(net | 1)];
    }
    let broadcast = net + (total as u32) - 1;
    let first = net + 1;
    let last = broadcast - 1;
    (first..=last).map(fmt_ip).collect()
}

// ---------------------------------------------------------------- 启动

/// 启动拉取轮询 (只启一次)。返回 (线程句柄, 统计, 停止标志)。
pub fn start_poller(
    core: SharedCore,
) -> (std::thread::JoinHandle<()>, Arc<PollStats>, Arc<AtomicBool>) {
    let poller = Arc::new(PullPoller::new(core));
    let stats = poller.stats.clone();
    let stop = poller.stop.clone();
    let handle = std::thread::spawn(move || poller_loop(poller));
    (handle, stats, stop)
}

/// 主循环 (对应 Python 版 PullPoller.run):
///   睡 3s 让主程序先起来 → 每 5s 一轮: 到期就起扫描线程, 再对心跳超龄的行主动拉。
fn poller_loop(poller: Arc<PullPoller>) {
    std::thread::sleep(Duration::from_secs(3));
    while !poller.stop.load(Ordering::Relaxed) {
        let now_t = now();
        // 定期扫网段 (sweep 在独立线程跑, sweeping 标志防重入)
        let due = {
            let mut ls = poller.last_sweep.lock().unwrap_or_else(|e| e.into_inner());
            let due =
                !poller.sweeping.load(Ordering::Relaxed) && now_t - *ls >= poller.sweep_every;
            if due {
                *ls = now_t;
            }
            due
        };
        if due {
            poller.sweeping.store(true, Ordering::Relaxed);
            let p = poller.clone();
            std::thread::spawn(move || {
                let r = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| p.sweep()));
                if r.is_err() {
                    crate::crash::log_line("拉取扫描异常");
                }
                p.sweeping.store(false, Ordering::Relaxed);
            });
        }
        // 心跳超龄的行 → 主动拉 (推失效的机器)
        let stale_ips: Vec<String> = {
            let mut core = poller.core.lock().unwrap_or_else(|e| e.into_inner());
            let mut v = Vec::new();
            for r in core.rows() {
                let age = r.get("age").and_then(|v| v.as_i64()).unwrap_or(0) as f64;
                if age <= poller.stale_after {
                    continue;
                }
                if let Some(ip) = r.get("ip").and_then(|v| v.as_str()) {
                    if ip.matches('.').count() == 3 {
                        v.push(ip.to_string());
                    }
                }
            }
            v
        };
        for ip in stale_ips {
            if poller.stop.load(Ordering::Relaxed) {
                break;
            }
            poller.fetch(&ip);
        }
        std::thread::sleep(poller.interval);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_parse_cidr() {
        let (s, net, prefix) = parse_cidr("<IP>/24").unwrap();
        assert_eq!(s, "<IP>/24");
        assert_eq!(prefix, 24);
        assert_eq!(fmt_ip(net), "<IP>");
        // 主机位被忽略 (strict=False)
        let (s2, net2, _) = parse_cidr("<IP>/24").unwrap();
        assert_eq!(s2, "<IP>/24");
        assert_eq!(net2, net);
        assert!(parse_cidr("bogus").is_none());
        assert!(parse_cidr("<IP>/33").is_none());
    }

    #[test]
    fn test_enumerate_hosts() {
        let hosts = enumerate_hosts(parse_cidr("<IP>/24").unwrap().1, 24);
        assert_eq!(hosts.len(), 254);
        assert_eq!(hosts[0], "<IP>");
        assert_eq!(hosts[253], "<IP>");
        // /31 两个地址, /32 一个
        assert_eq!(enumerate_hosts(parse_cidr("<IP>.0/31").unwrap().1, 31).len(), 2);
        assert_eq!(enumerate_hosts(parse_cidr("<IP>.7/32").unwrap().1, 32).len(), 1);
    }

    #[test]
    fn test_dedup_nets() {
        let a = parse_cidr("<IP>/24").unwrap();
        let b = parse_cidr("<IP>/24").unwrap(); // 同网段
        let c = parse_cidr("<IP>/24").unwrap();
        let out = dedup_nets(vec![a, b, c]);
        assert_eq!(out.len(), 2);
        assert_eq!(out[0].0, "<IP>/24");
        assert_eq!(out[1].0, "<IP>/24");
    }
}