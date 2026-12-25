//! 份额事件追踪 (对应 pool_stats.py 的 ShareTracker)。
//!
//! 按矿机粒度统计 accepted / stale 事件 (带时间戳, 滑动 24h 窗口),
//! 以及延迟分档 / 每卡延迟统计。事件从日志行流式灌入; 启动时从落盘
//! 日志尾部回补, 让份额列重启后立刻有历史。
use crate::pool::read_tail_lines;
use regex::Regex;
use serde::Serialize;
use std::collections::BTreeMap;
use std::time::{SystemTime, UNIX_EPOCH};

/// 份额统计保留时长(秒): 24h 窗口。
pub const SHARE_WINDOW_SEC: f64 = 24.0 * 3600.0;
/// 延迟分档(毫秒)。
pub const LAT_FAST: f64 = 500.0;
pub const LAT_SLOW: f64 = 1500.0;

fn re_acc() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    // 兼容三种实际在用的 accepted 写法 (实机日志验证过):
    //   "accepted   GPU 1  lat 150ms ..."   peakminer 标准
    //   "share accepted: GPU0 246ms"        <矿机10>/DESKTOP 实机 1024 条
    R.get_or_init(|| {
        Regex::new(r"(?i)accepted\s*:?\s*GPU\s*(\d+)(?:\s+(?:lat\s+)?(\d+)ms)?").unwrap()
    })
}
fn re_stale() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"(?i)stale\s+GPU\s+(\d+)\s+lat\s+(\d+)ms").unwrap())
}
fn re_acc_srb() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| {
        Regex::new(r"(?i)GPU(\d+)\[t\d+\]\s+share\s+accepted\s*\[\s*(\d+)ms\s*\]").unwrap()
    })
}
fn re_stale_srb() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| {
        Regex::new(r"(?i)GPU(\d+)\[t\d+\]\s+share\s+(?:stale|dead|expired)\s*\[\s*(\d+)ms\s*\]")
            .unwrap()
    })
}
/// SRB 的过时份额另一种写法 (实测 166 条, 无延迟):
///   "GPU3[t1] share rejected [stale share] [pearlhash][7]"
/// 只认 `stale share`, 别把 `share rejected [low difficulty]` 算成 stale。
fn re_stale_srb2() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| {
        Regex::new(
            r"(?i)GPU(\d+)\[t\d+\]\s+share\s+rejected\s*\[\s*stale share\s*\](?:\s+lat\s+(\d+)ms)?",
        )
        .unwrap()
    })
}
fn re_ts() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"(\d{4})-(\d{2})-(\d{2})\s+(\d{2}):(\d{2}):(\d{2})").unwrap())
}

use std::sync::OnceLock;

/// (timestamp, gpu, lat_ms|None)
#[derive(Clone, Copy)]
struct Ev {
    ts: f64,
    gpu: i64,
    lat: Option<i64>,
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct GpuLat {
    pub n: usize,
    pub avg: f64,
    pub max: i64,
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct LatBuckets {
    pub fast: usize,
    pub mid: usize,
    pub slow: usize,
}

/// stats() 的返回 (键名与 Python 版逐一对应, 直接进 rows()["shares"])。
#[derive(Clone, Debug, Serialize)]
pub struct ShareStats {
    pub acc_1h: usize,
    pub stale_1h: usize,
    pub pct_1h: Option<f64>,
    pub acc_24h: usize,
    pub stale_24h: usize,
    pub pct_24h: Option<f64>,
    pub max_lat_24h: Option<i64>,
    pub lat_n: usize,
    pub lat_avg: Option<f64>,
    pub lat_max: Option<i64>,
    pub lat_buckets: LatBuckets,
    pub gpu_lat: BTreeMap<String, GpuLat>,
    pub gpu_stale: BTreeMap<String, usize>,
}

fn now_f() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

pub struct ShareTracker {
    window: f64,
    acc: std::collections::VecDeque<Ev>,
    st: std::collections::VecDeque<Ev>,
}

impl Default for ShareTracker {
    fn default() -> Self {
        Self::new()
    }
}

impl ShareTracker {
    pub fn new() -> Self {
        Self {
            window: SHARE_WINDOW_SEC,
            acc: std::collections::VecDeque::new(),
            st: std::collections::VecDeque::new(),
        }
    }

    /// 带显式时间戳灌入 (实时用 now, 回补用日志行首时间戳)。
    /// 兼容 peakminer 与 SRBMiner 两种日志格式。返回本行事件数。
    fn push_ts(&mut self, ts: f64, line: &str) -> usize {
        let mut n = 0;
        if let Some(c) = re_acc().captures(line) {
            let gpu: i64 = c[1].parse().unwrap_or(0);
            let lat = c.get(2).and_then(|m| m.as_str().parse::<i64>().ok());
            self.acc.push_back(Ev { ts, gpu, lat });
            n += 1;
        } else if let Some(c) = re_acc_srb().captures(line) {
            let gpu: i64 = c[1].parse().unwrap_or(0);
            let lat: i64 = c[2].parse().unwrap_or(0);
            self.acc.push_back(Ev { ts, gpu, lat: Some(lat) });
            n += 1;
        }
        if let Some(c) = re_stale().captures(line) {
            let gpu: i64 = c[1].parse().unwrap_or(0);
            let lat: i64 = c[2].parse().unwrap_or(0);
            self.st.push_back(Ev { ts, gpu, lat: Some(lat) });
            n += 1;
        } else if let Some(c) = re_stale_srb().captures(line) {
            let gpu: i64 = c[1].parse().unwrap_or(0);
            let lat: i64 = c[2].parse().unwrap_or(0);
            self.st.push_back(Ev { ts, gpu, lat: Some(lat) });
            n += 1;
        } else if let Some(c) = re_stale_srb2().captures(line) {
            // rejected [stale share] 无延迟, 延迟组是可选的 —— 不能用 c[2] (会 panic)
            let gpu: i64 = c[1].parse().unwrap_or(0);
            let lat = c.get(2).and_then(|m| m.as_str().parse::<i64>().ok());
            self.st.push_back(Ev { ts, gpu, lat });
            n += 1;
        }
        n
    }

    /// 灌入一条日志行 (实时, ts=now)。
    pub fn feed_line(&mut self, line: &str) -> usize {
        if line.is_empty() {
            return 0;
        }
        let t = now_f();
        let n = self.push_ts(t, line);
        self.trim(t);
        n
    }

    /// 启动时从落盘日志尾部回补窗口内事件 (近24h)。
    /// 取事件行里最新时间戳为基准平移到 now, 只灌窗口内的。
    pub fn backfill(&mut self, path: &std::path::Path, nbytes: u64) -> usize {
        if path.as_os_str().is_empty() {
            return 0;
        }
        let lines = read_tail_lines(path, nbytes);
        if lines.is_empty() {
            return 0;
        }
        let mut evs: Vec<(f64, String)> = Vec::new();
        let mut tmax: Option<f64> = None;
        for ln in &lines {
            let Some(c) = re_ts().captures(ln) else {
                continue;
            };
            let Some(t) = parse_log_ts(&c) else { continue };
            if t <= 0.0 {
                continue;
            }
            // 回补过滤必须认全部 5 种正则: 只认 peakminer 两种会让 SRB 机器
            // 重启收集端后回补为 0, 份额/延迟列要等跑满 24h 才有数
            if !(re_acc().is_match(ln)
                || re_stale().is_match(ln)
                || re_acc_srb().is_match(ln)
                || re_stale_srb().is_match(ln)
                || re_stale_srb2().is_match(ln))
            {
                continue;
            }
            evs.push((t, ln.clone()));
            tmax = Some(tmax.map_or(t, |m: f64| m.max(t)));
        }
        let Some(tmax) = tmax else { return 0 };
        let now = now_f();
        let offset = now - tmax; // 日志最新事件 ≈ 现在
        evs.sort_by(|a, b| a.0.partial_cmp(&b.0).unwrap());
        let mut cnt = 0;
        for (t, ln) in evs {
            let ts = t + offset;
            if ts >= now - self.window {
                cnt += self.push_ts(ts, &ln);
            }
        }
        self.trim(now);
        cnt
    }

    fn trim(&mut self, now: f64) {
        let cut = now - self.window;
        while self.acc.front().map_or(false, |e| e.ts < cut) {
            self.acc.pop_front();
        }
        while self.st.front().map_or(false, |e| e.ts < cut) {
            self.st.pop_front();
        }
    }

    /// 统计时间戳 >= since 的条数 (按时间升序, 二分)。
    fn count_since(list: &std::collections::VecDeque<Ev>, since: f64) -> usize {
        let mut lo = 0usize;
        let mut hi = list.len();
        while lo < hi {
            let mid = (lo + hi) / 2;
            if list[mid].ts >= since {
                hi = mid;
            } else {
                lo = mid + 1;
            }
        }
        list.len() - lo
    }

    /// 只读统计 (trim 在灌入路径做 —— rows() 需要在借用 miners 的同时调用,
    /// 对应 Python 版 stats() 的并发重试包装在 Rust 里由借用规则天然解决)。
    pub fn stats(&self, now: Option<f64>) -> ShareStats {
        let now = now.unwrap_or_else(now_f);
        let acc_24 = self.acc.len();
        let st_24 = self.st.len();
        let acc_1h = Self::count_since(&self.acc, now - 3600.0);
        let st_1h = Self::count_since(&self.st, now - 3600.0);
        let max_lat = self.st.iter().filter_map(|e| e.lat).max();

        // ---- 延迟统计 (accepted 与 stale 合并; 只算带 lat 的) ----
        let mut agg: BTreeMap<i64, (usize, i64, i64)> = BTreeMap::new(); // gpu -> (n, sum, max)
        let mut buckets = LatBuckets::default();
        let mut lat_n = 0usize;
        let mut lat_sum = 0f64;
        let mut lat_peak: Option<i64> = None;
        for e in self.acc.iter().chain(self.st.iter()) {
            let Some(lat) = e.lat else { continue };
            lat_n += 1;
            lat_sum += lat as f64;
            let slot = agg.entry(e.gpu).or_insert((0, 0, i64::MIN));
            slot.0 += 1;
            slot.1 += lat;
            if lat > slot.2 {
                slot.2 = lat;
            }
            if (lat as f64) < LAT_FAST {
                buckets.fast += 1;
            } else if (lat as f64) < LAT_SLOW {
                buckets.mid += 1;
            } else {
                buckets.slow += 1;
            }
            lat_peak = Some(lat_peak.map_or(lat, |p: i64| p.max(lat)));
        }
        let gpu_lat: BTreeMap<String, GpuLat> = agg
            .into_iter()
            .map(|(g, (n, s, mx))| {
                (
                    g.to_string(),
                    GpuLat {
                        n,
                        avg: s as f64 / n as f64,
                        max: mx,
                    },
                )
            })
            .collect();
        let mut gpu_stale: BTreeMap<String, usize> = BTreeMap::new();
        for e in &self.st {
            *gpu_stale.entry(e.gpu.to_string()).or_insert(0) += 1;
        }

        let pct = |a: usize, s: usize| -> Option<f64> {
            if a + s == 0 {
                None
            } else {
                Some(100.0 * s as f64 / (a + s) as f64)
            }
        };
        ShareStats {
            acc_1h,
            stale_1h: st_1h,
            pct_1h: pct(acc_1h, st_1h),
            acc_24h: acc_24,
            stale_24h: st_24,
            pct_24h: pct(acc_24, st_24),
            max_lat_24h: max_lat,
            lat_n,
            lat_avg: if lat_n > 0 { Some(lat_sum / lat_n as f64) } else { None },
            lat_max: lat_peak,
            lat_buckets: buckets,
            gpu_lat,
            gpu_stale,
        }
    }
}

/// 解析日志行首 "YYYY-MM-DD HH:MM:SS" 为本地 epoch 秒 (对应 time.mktime)。
fn parse_log_ts(caps: &regex::Captures) -> Option<f64> {
    use chrono::{Local, NaiveDate, TimeZone};
    let y: i32 = caps[1].parse().ok()?;
    let mo: u32 = caps[2].parse().ok()?;
    let d: u32 = caps[3].parse().ok()?;
    let h: u32 = caps[4].parse().ok()?;
    let mi: u32 = caps[5].parse().ok()?;
    let s: u32 = caps[6].parse().ok()?;
    let date = NaiveDate::from_ymd_opt(y, mo, d)?;
    let ndt = date.and_hms_opt(h, mi, s)?;
    let dt = Local.from_local_datetime(&ndt).single()?;
    Some(dt.timestamp() as f64)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_peakminer_formats() {
        let mut t = ShareTracker::new();
        let n = t.feed_line("2026-10-27 11:34:32 accepted   GPU 0  lat 477ms  diff 9.01 PH");
        assert_eq!(n, 1);
        let n = t.feed_line("2026-10-27 11:34:35 stale      GPU 7  lat 22134ms");
        assert_eq!(n, 1);
        // 无 lat 的 accepted (老矿工)
        let n = t.feed_line("accepted GPU 3");
        assert_eq!(n, 1);
        let st = t.stats(Some(now_f()));
        assert_eq!(st.acc_24h, 2);
        assert_eq!(st.stale_24h, 1);
        assert_eq!(st.max_lat_24h, Some(22134));
        assert_eq!(st.lat_n, 2); // 477 + 22134
        assert_eq!(st.lat_buckets.fast, 1);
        assert_eq!(st.lat_buckets.slow, 1);
        assert_eq!(st.gpu_lat.get("0").unwrap().avg, 477.0);
        assert_eq!(st.gpu_stale.get("7"), Some(&1));
    }

    #[test]
    fn test_srb_formats() {
        let mut t = ShareTracker::new();
        let n = t.feed_line("[2026-11-15 10:05:52] GPU0[t0] share accepted [  229ms] [pearlhash][0]");
        assert_eq!(n, 1);
        let n = t.feed_line("[2026-11-15 10:06:02] GPU2[t0] share stale     [ 3200ms] [pearlhash][0]");
        assert_eq!(n, 1);
        let st = t.stats(Some(now_f()));
        assert_eq!(st.acc_24h, 1);
        assert_eq!(st.stale_24h, 1);
        assert_eq!(st.gpu_lat.get("0").unwrap().max, 229);
    }

    #[test]
    fn test_pct_none_when_empty() {
        let t = ShareTracker::new();
        let st = t.stats(Some(now_f()));
        assert!(st.pct_1h.is_none());
        assert!(st.pct_24h.is_none());
    }
}