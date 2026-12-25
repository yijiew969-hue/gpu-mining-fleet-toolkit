//! 历史数据记录 + 矿工僵死检测 (对应 stale_history.py)。
use crate::util::now;
use serde_json::Value;
use std::collections::HashMap;

// 僵死检测阈值（保守，避免误判）
pub const STALE_REPORT_SEC: f64 = 600.0; // 10 分钟无任何上报
pub const STALE_HASHRATE_SEC: f64 = 900.0; // 15 分钟算力为 0
pub const STALE_SAMPLES: usize = 3; // 连续 N 次检测到才告警
pub const STALE_COOLDOWN_SEC: f64 = 600.0; // 告警冷却期

pub const HISTORY_INTERVAL: f64 = 30.0; // 历史数据采样间隔 (秒)
pub const HISTORY_MAX_HOURS: f64 = 24.0;

/// 一个采样点 (对应 MinerHistory.add 里的 sample dict)。
#[derive(Clone, Debug, serde::Serialize)]
pub struct Sample {
    pub time: f64,
    pub hashrate: f64,
    pub gpu_count: usize,
    pub gpu_temp_max: Option<f64>,
    pub gpu_temp_avg: Option<f64>,
    pub gpu_power_total: Option<f64>,
    pub cpu_temp: Option<f64>,
    pub mem_used_mb: Option<f64>,
}

fn opt_f64(v: &Value) -> Option<f64> {
    match v {
        Value::Number(n) => n.as_f64(),
        _ => None,
    }
}

/// 矿机历史数据 (算力/温度/功耗), 24h 滚动窗口。
pub struct MinerHistory {
    pub max_hours: f64,
    data: HashMap<String, Vec<Sample>>,
}

impl Default for MinerHistory {
    fn default() -> Self {
        Self::new()
    }
}

impl MinerHistory {
    pub fn new() -> Self {
        Self {
            max_hours: HISTORY_MAX_HOURS,
            data: HashMap::new(),
        }
    }

    /// 添加一个采样点。gpus 是 agent 上报的 GPU dict 列表。
    pub fn add(
        &mut self,
        key: &str,
        hashrate: Option<f64>,
        gpus: &[Value],
        cpu_temp: Option<f64>,
        mem_used: Option<f64>,
    ) {
        let t = now();
        let mut gpu_temps: Vec<f64> = Vec::new();
        let mut gpu_powers: Vec<f64> = Vec::new();
        for g in gpus {
            let Value::Object(_) = g else { continue };
            let temp = g
                .get("temp")
                .and_then(opt_f64)
                .or_else(|| g.get("temperature").and_then(opt_f64));
            let power = g
                .get("power")
                .and_then(opt_f64)
                .or_else(|| g.get("power_w").and_then(opt_f64));
            if let Some(v) = temp {
                gpu_temps.push(v);
            }
            if let Some(v) = power {
                gpu_powers.push(v);
            }
        }
        let sample = Sample {
            time: t,
            hashrate: hashrate.unwrap_or(0.0),
            gpu_count: gpus.len(),
            gpu_temp_max: if gpu_temps.is_empty() {
                None
            } else {
                Some(gpu_temps.iter().cloned().fold(f64::NEG_INFINITY, f64::max))
            },
            gpu_temp_avg: if gpu_temps.is_empty() {
                None
            } else {
                Some(gpu_temps.iter().sum::<f64>() / gpu_temps.len() as f64)
            },
            gpu_power_total: if gpu_powers.is_empty() {
                None
            } else {
                Some(gpu_powers.iter().sum())
            },
            cpu_temp,
            mem_used_mb: mem_used,
        };
        let list = self.data.entry(key.to_string()).or_default();
        list.push(sample);
        let cutoff = t - self.max_hours * 3600.0;
        list.retain(|s| s.time > cutoff);
    }

    fn recent(&self, key: &str, hours: f64) -> Vec<&Sample> {
        let Some(list) = self.data.get(key) else {
            return Vec::new();
        };
        let cutoff = now() - hours * 3600.0;
        list.iter().filter(|s| s.time > cutoff).collect()
    }

    /// 最近 N 小时的统计 (对应 get_stats; 无数据返回 None)。
    pub fn get_stats(&self, key: &str, hours: f64) -> Option<serde_json::Value> {
        if !self.data.contains_key(key) {
            return None;
        }
        let recent = self.recent(key, hours);
        if recent.is_empty() {
            return None;
        }
        let hashrates: Vec<f64> = recent.iter().filter(|s| s.hashrate > 0.0).map(|s| s.hashrate).collect();
        let temps: Vec<f64> = recent.iter().filter_map(|s| s.gpu_temp_max).collect();
        let powers: Vec<f64> = recent.iter().filter_map(|s| s.gpu_power_total).collect();
        Some(serde_json::json!({
            "samples": recent.len(),
            "time_range": [recent[0].time, recent[recent.len()-1].time],
            // 注意: 不能写 .min(0.0) —— 那会把任何正的最小算力压成 0, hashrate_min 恒 0
            "hashrate_min": if hashrates.is_empty() {
                0.0
            } else {
                hashrates.iter().cloned().fold(f64::INFINITY, f64::min)
            },
            "hashrate_max": if hashrates.is_empty() { 0.0 } else { hashrates.iter().cloned().fold(f64::NEG_INFINITY, f64::max) },
            "hashrate_avg": if hashrates.is_empty() { 0.0 } else { hashrates.iter().sum::<f64>() / hashrates.len() as f64 },
            "gpu_temp_max": if temps.is_empty() { Value::Null } else { serde_json::json!(temps.iter().cloned().fold(f64::NEG_INFINITY, f64::max)) },
            "gpu_power_total_avg": if powers.is_empty() { 0.0 } else { powers.iter().sum::<f64>() / powers.len() as f64 },
        }))
    }

    /// 绘图用时间序列 (降采样到 max_points 以内)。
    pub fn get_series(&self, key: &str, hours: f64, max_points: usize) -> Vec<Sample> {
        let recent: Vec<Sample> = self.recent(key, hours).into_iter().cloned().collect();
        if recent.is_empty() || recent.len() <= max_points {
            return recent;
        }
        let step = recent.len() / max_points;
        if step == 0 {
            return recent;
        }
        recent.into_iter().step_by(step).collect()
    }
}

/// 僵死检测结论 (对应 MinerStaleDetector.check 的返回 dict)。
#[derive(Clone, Debug)]
pub struct StaleCheck {
    pub is_stale: bool,
    pub reason: Vec<String>,
    pub level: String,
    pub throttled: bool,
    pub message: String,
    pub count: usize,
}

/// 矿工僵死检测器（多维度、防误判）。
#[derive(Default)]
pub struct MinerStaleDetector {
    stale_counter: HashMap<String, usize>,
    last_alert: HashMap<String, f64>,
    miner_start_time: HashMap<String, f64>,
}

impl MinerStaleDetector {
    /// 检查一台矿机是否僵死。
    /// hr_zero_times 是 miner 状态里的 _hr_zero_times (就地维护)。
    pub fn check(
        &mut self,
        key: &str,
        last_report: f64,
        hashrate: Option<f64>,
        hr_zero_times: &mut Vec<f64>,
        now_t: f64,
    ) -> Option<StaleCheck> {
        // 首次见到这台矿机，记录时间
        let start = *self.miner_start_time.entry(key.to_string()).or_insert(now_t);
        // 矿机刚启动（< 3 分钟），跳过检测（避免启动阶段误判）
        if now_t - start < 180.0 {
            return None;
        }

        let mut reasons: Vec<String> = Vec::new();

        // 1. 检查上报时间（最可靠指标）
        let last_report = if last_report > 0.0 { last_report } else { 0.0 };
        if last_report > 0.0 && (now_t - last_report) > STALE_REPORT_SEC {
            let minutes = ((now_t - last_report) / 60.0) as i64;
            reasons.push(format!("上报中断 {minutes} 分钟"));
        }

        // 2. 检查算力（连续为 0）
        match hashrate {
            Some(hr) if hr == 0.0 => {
                hr_zero_times.push(now_t);
                let win = STALE_HASHRATE_SEC + 60.0;
                hr_zero_times.retain(|t| now_t - t < win);
                if hr_zero_times.len() >= STALE_SAMPLES {
                    let span = hr_zero_times[hr_zero_times.len() - 1] - hr_zero_times[0];
                    if span > STALE_HASHRATE_SEC {
                        reasons.push(format!("算力归零 {} 分钟", (span / 60.0) as i64));
                    }
                }
            }
            _ => {
                // 算力正常，清零计数器
                hr_zero_times.clear();
            }
        }

        // 综合判断
        if reasons.is_empty() {
            self.stale_counter.remove(key);
            return None;
        }

        // 累计连续检测次数
        let count = self.stale_counter.entry(key.to_string()).or_insert(0);
        *count += 1;
        let count = *count;

        // 连续检测到 STALE_SAMPLES 次才告警
        if count < STALE_SAMPLES {
            return Some(StaleCheck {
                is_stale: false,
                reason: reasons,
                level: "warn".into(),
                throttled: false,
                message: format!("疑似僵死 (第 {count}/{STALE_SAMPLES} 次检测)"),
                count,
            });
        }

        // 告警冷却期
        let last = self.last_alert.get(key).copied().unwrap_or(0.0);
        if now_t - last < STALE_COOLDOWN_SEC {
            return Some(StaleCheck {
                is_stale: true,
                reason: reasons,
                level: "warn".into(),
                throttled: true,
                message: "疑似僵死 (冷却期内不重复告警)".into(),
                count,
            });
        }

        self.last_alert.insert(key.to_string(), now_t);
        let level = if count >= STALE_SAMPLES * 2 { "bad" } else { "warn" };
        Some(StaleCheck {
            is_stale: true,
            reason: reasons.clone(),
            level: level.into(),
            throttled: false,
            message: format!("矿工疑似僵死: {}", reasons.join("; ")),
            count,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_history_add_and_stats() {
        let mut h = MinerHistory::new();
        let gpus = vec![serde_json::json!({"temp": 60, "power": 100.0}), serde_json::json!({"temp": 70, "power": 110.0})];
        h.add("k1", Some(1.0e9), &gpus, Some(55.0), Some(4096.0));
        h.add("k1", Some(2.0e9), &gpus, Some(56.0), Some(4096.0));
        let st = h.get_stats("k1", 1.0).unwrap();
        assert_eq!(st["samples"], 2);
        assert_eq!(st["hashrate_avg"], 1.5e9);
        assert_eq!(st["gpu_temp_max"], 70.0);
        assert_eq!(st["gpu_power_total_avg"], <IP>.0);
        assert!(h.get_stats("missing", 1.0).is_none());
    }

    #[test]
    fn test_stale_detector_grace() {
        let mut d = MinerStaleDetector::default();
        let mut zeros = Vec::new();
        // 首次见到 → 记录时间, 3 分钟内跳过
        let r = d.check("k", 0.0, Some(0.0), &mut zeros, 1000.0);
        assert!(r.is_none());
        // 上报中断超 600s → 第一次检测就出"疑似"结论 (is_stale=false, 连续 3 次才真告警)
        let r = d.check("k", 100.0, Some(1.0), &mut zeros, 2000.0).unwrap();
        assert!(!r.is_stale);
        assert_eq!(r.count, 1);
        assert!(r.message.contains("第 1/3"));
    }
}