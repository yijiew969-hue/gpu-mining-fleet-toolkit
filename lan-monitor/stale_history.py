"""矿工僵死检测 + 历史数据记录"""
import json
import os
import time
from collections import deque

# 僵死检测阈值（保守，避免误判）
STALE_REPORT_SEC = 600       # 10 分钟无任何上报（agent 死了或机器断电）
STALE_HASHRATE_SEC = 900     # 15 分钟算力为 0（给矿工足够的恢复时间）
STALE_SAMPLES = 3            # 连续 N 次检测到才告警（防瞬时波动误判）
STALE_COOLDOWN_SEC = 600     # 告警冷却期（10 分钟内不重复告警）
RESTART_COOLDOWN_SEC = 1800  # 重启冷却期（30 分钟内不自动重启）

# 历史数据采样间隔
HISTORY_INTERVAL = 30
HISTORY_MAX_HOURS = 24


class MinerHistory:
    """矿机历史数据 (算力/温度/功耗)"""
    
    def __init__(self, max_hours=HISTORY_MAX_HOURS):
        self.max_hours = max_hours
        self.data = {}
    
    def add(self, key, hashrate, gpus, cpu_temp, mem_used):
        """添加一个采样点"""
        now = time.time()
        if key not in self.data:
            self.data[key] = []
        
        gpu_temps = []
        gpu_powers = []
        if isinstance(gpus, list):
            for g in gpus:
                if isinstance(g, dict):
                    t = g.get("temp") or g.get("temperature")
                    p = g.get("power") or g.get("power_w")
                    if isinstance(t, (int, float)):
                        gpu_temps.append(t)
                    if isinstance(p, (int, float)):
                        gpu_powers.append(p)
        
        sample = {
            "time": now,
            "hashrate": float(hashrate) if isinstance(hashrate, (int, float)) else 0,
            "gpu_count": len(gpus) if isinstance(gpus, list) else 0,
            "gpu_temp_max": max(gpu_temps) if gpu_temps else None,
            "gpu_temp_avg": sum(gpu_temps) / len(gpu_temps) if gpu_temps else None,
            "gpu_power_total": sum(gpu_powers) if gpu_powers else None,
            "cpu_temp": float(cpu_temp) if isinstance(cpu_temp, (int, float)) else None,
            "mem_used_mb": float(mem_used) if isinstance(mem_used, (int, float)) else None,
        }
        self.data[key].append(sample)
        
        cutoff = now - self.max_hours * 3600
        self.data[key] = [s for s in self.data[key] if s["time"] > cutoff]
    
    def get_stats(self, key, hours=1):
        """获取最近 N 小时的统计"""
        if key not in self.data:
            return None
        
        cutoff = time.time() - hours * 3600
        recent = [s for s in self.data[key] if s["time"] > cutoff]
        
        if not recent:
            return None
        
        hashrates = [s["hashrate"] for s in recent if s["hashrate"] > 0]
        
        return {
            "samples": len(recent),
            "time_range": (recent[0]["time"], recent[-1]["time"]),
            "hashrate_min": min(hashrates) if hashrates else 0,
            "hashrate_max": max(hashrates) if hashrates else 0,
            "hashrate_avg": sum(hashrates) / len(hashrates) if hashrates else 0,
            "gpu_temp_max": max((s["gpu_temp_max"] for s in recent if s["gpu_temp_max"]), default=None),
            "gpu_power_total_avg": sum(s["gpu_power_total"] for s in recent if s["gpu_power_total"]) / max(1, len([s for s in recent if s["gpu_power_total"]])),
        }
    
    def get_series(self, key, hours=1, max_points=60):
        """获取绘图用的时间序列 (降采样)"""
        if key not in self.data:
            return []
        
        cutoff = time.time() - hours * 3600
        recent = [s for s in self.data[key] if s["time"] > cutoff]
        
        if not recent or len(recent) <= max_points:
            return recent
        
        step = len(recent) // max_points
        return recent[::step]


class MinerStaleDetector:
    """矿工僵死检测器（多维度、防误判）
    
    检测策略：
    1. 上报中断：10 分钟无任何上报（最可靠，说明 agent 死了或断电）
    2. 算力归零：15 分钟算力为 0（给矿工足够恢复时间）
    
    防误判机制：
    - 连续 STALE_SAMPLES 次检测到才算（防瞬时波动）
    - 矿机刚启动时跳过检测（避免启动阶段误判）
    - 告警冷却期（避免频繁告警）
    - 自动重启冷却期（避免重启风暴）
    """
    
    def __init__(self):
        self.stale_counter = {}
        self.last_alert = {}
        self.last_restart = {}
        self.miner_start_time = {}  # key -> 记录首次见到的时间
    
    def check(self, key, m, now=None):
        """检查矿机是否僵死
        
        Args:
            key: 矿机标识
            m: 矿机状态 dict
            now: 当前时间
        
        Returns:
            dict: {is_stale, reason, level, should_restart} 或 None
        """
        if now is None:
            now = time.time()
        
        # 首次见到这台矿机，记录时间
        if key not in self.miner_start_time:
            self.miner_start_time[key] = now
        
        # 矿机刚启动（< 3 分钟），跳过检测（避免启动阶段误判）
        if now - self.miner_start_time[key] < 180:
            return None
        
        reasons = []
        
        # 1. 检查上报时间（最可靠指标）
        last_report = m.get("_last_report") or m.get("last_seen") or 0
        if last_report and (now - last_report) > STALE_REPORT_SEC:
            minutes = int((now - last_report) / 60)
            reasons.append("上报中断 %d 分钟" % minutes)
        
        # 2. 检查算力（连续为 0）
        hr = m.get("hashrate_hs")
        if isinstance(hr, (int, float)) and hr == 0:
            hr_zero_times = m.setdefault("_hr_zero_times", [])
            hr_zero_times.append(now)
            hr_zero_times[:] = [t for t in hr_zero_times if now - t < STALE_HASHRATE_SEC + 60]
            
            if len(hr_zero_times) >= STALE_SAMPLES:
                span = hr_zero_times[-1] - hr_zero_times[0]
                if span > STALE_HASHRATE_SEC:
                    reasons.append("算力归零 %d 分钟" % int(span / 60))
        else:
            # 算力正常，清零计数器
            m.pop("_hr_zero_times", None)
        
        # 综合判断
        if not reasons:
            self.stale_counter.pop(key, None)
            return None
        
        # 累计连续检测次数
        count = self.stale_counter.get(key, 0) + 1
        self.stale_counter[key] = count
        
        # 连续检测到 STALE_SAMPLES 次才告警
        if count < STALE_SAMPLES:
            return {
                "is_stale": False,
                "reason": reasons,
                "level": "warn",
                "count": count,
                "samples_needed": STALE_SAMPLES,
                "message": "疑似僵死 (第 %d/%d 次检测)" % (count, STALE_SAMPLES),
            }
        
        # 告警冷却期
        last = self.last_alert.get(key, 0)
        if now - last < STALE_COOLDOWN_SEC:
            return {
                "is_stale": True,
                "reason": reasons,
                "level": "warn",
                "throttled": True,
                "message": "疑似僵死 (冷却期内不重复告警)",
            }
        
        self.last_alert[key] = now
        
        # 判断是否应该自动重启 (已禁用 - 防止误触发)
        should_restart = False  # 硬禁用，防止误报触发远程重启
        last_rst = self.last_restart.get(key, 0)
        if now - last_rst > RESTART_COOLDOWN_SEC:
            # should_restart = True  # 禁用自动重启
            self.last_restart[key] = now
        
        level = "bad" if count >= STALE_SAMPLES * 2 else "warn"
        
        return {
            "is_stale": True,
            "reason": reasons,
            "level": level,
            "count": count,
            "should_restart": should_restart,
            "message": "矿工疑似僵死: " + "; ".join(reasons),
        }
