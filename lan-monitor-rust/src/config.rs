//! 应用目录与配置文件路径。
//!
//! 对应 Python 版 minermon.py 的 app_dir() + 各配置文件:
//!   logs/  pull.log  crash.log  cols.json  hs_units.json
//!   energy.json  energy_baseline.json
//! 首次启动时从旁边的 Python 版目录播种配置(只读复制, 不改动原软件)。
use std::fs;
use std::path::{Path, PathBuf};

/// 程序所在目录 (exe 旁边)。LANMON_APP_DIR 可覆盖(测试用)。
pub fn app_dir() -> PathBuf {
    if let Ok(v) = std::env::var("LANMON_APP_DIR") {
        if !v.is_empty() {
            return PathBuf::from(v);
        }
    }
    std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(|x| x.to_path_buf()))
        .unwrap_or_else(|| PathBuf::from("."))
}

pub fn logs_dir() -> PathBuf {
    let d = app_dir().join("logs");
    let _ = fs::create_dir_all(&d);
    d
}

pub fn pull_log_path() -> PathBuf {
    app_dir().join("pull.log")
}

pub fn crash_log_path() -> PathBuf {
    app_dir().join("crash.log")
}

pub fn cols_path() -> PathBuf {
    app_dir().join("cols.json")
}

pub fn hs_units_path() -> PathBuf {
    app_dir().join("hs_units.json")
}

pub fn energy_cfg_path() -> PathBuf {
    app_dir().join("energy.json")
}

pub fn energy_base_path() -> PathBuf {
    app_dir().join("energy_baseline.json")
}

/// 米家采集目录 (mi_energy.py 每 60s 刷新 energy_now.json / energy.csv)。
pub fn mi_energy_dir() -> PathBuf {
    std::env::var("MI_ENERGY_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from(r"C:\Users\<Win用户>\mienergy"))
}

/// 功率拓扑配置 (计费勾选名单的唯一真相, 与 Python 版 powermap_ui 共享)。
pub fn powermap_cfg_path() -> PathBuf {
    mi_energy_dir().join("powermap").join("config.json")
}

/// 播种来源: Python 版 lan-monitor 目录 (LANMON_SEED_DIR 可覆盖)。
pub fn seed_dir() -> PathBuf {
    if let Ok(v) = std::env::var("LANMON_SEED_DIR") {
        if !v.is_empty() {
            return PathBuf::from(v);
        }
    }
    // 依次尝试: exe 旁边的 ../lan-monitor (成品摆放方式), 开发目录固定路径
    for cand in [
        app_dir().join("..").join("lan-monitor"),
        PathBuf::from(r"C:\Users\<Win用户>\Desktop\linux-image-toolkit\lan-monitor"),
    ] {
        if cand.join("minermon.py").is_file() {
            return cand;
        }
    }
    app_dir().join("..").join("lan-monitor")
}

/// 首次启动: 把 Python 版的用户配置复制过来 (目标已存在则不动)。
/// 只读原目录, 绝不写它。
pub fn seed_configs_from_original() {
    let src = seed_dir();
    for name in [
        "cols.json",
        "hs_units.json",
        "energy.json",
        "energy_baseline.json",
    ] {
        let s = src.join(name);
        let d = app_dir().join(name);
        if s.is_file() && !d.exists() {
            let _ = fs::copy(&s, &d);
        }
    }
}

/// 读 JSON 文件; 失败返回默认值 (对应 Python 的 _load(path, default))。
pub fn load_json_or<T: serde::de::DeserializeOwned>(path: &Path, default: T) -> T {
    fs::read_to_string(path)
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or(default)
}

/// 原子写 JSON (tmp + rename, 对应 Python 的 _save)。
pub fn save_json_atomic(path: &Path, value: &serde_json::Value) -> std::io::Result<()> {
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    let tmp = path.with_extension("new");
    let text = serde_json::to_string_pretty(value)?;
    fs::write(&tmp, text)?;
    fs::rename(&tmp, path)
}