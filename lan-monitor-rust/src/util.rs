//! 通用工具: 时间戳 / 算力格式化 / sanitize / 日志轮转 / 提示音。
//! 逐条对应 minermon.py 里的同名小函数, 行为保持一致。
use chrono::{Local, TimeZone};
use regex::Regex;
use std::collections::HashMap;
use std::path::Path;
use std::sync::{OnceLock, RwLock};
use std::time::{SystemTime, UNIX_EPOCH};

pub fn now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn local(t: f64) -> Option<chrono::DateTime<Local>> {
    Local.timestamp_opt(t as i64, ((t.fract()) * 1e6) as u32).single()
}

/// 本地时间 HH:MM:SS —— 界面上的告警一律用这个格式。
pub fn hhmmss(ts: Option<f64>) -> String {
    let t = ts.unwrap_or_else(now);
    match local(t) {
        Some(dt) => dt.format("%H:%M:%S").to_string(),
        None => "--:--:--".to_string(),
    }
}

/// 完整时间戳 —— 体检窗口标题/事后追查用。
pub fn full_ts(ts: Option<f64>) -> String {
    let t = ts.unwrap_or_else(now);
    match local(t) {
        Some(dt) => dt.format("%Y-%m-%d %H:%M:%S").to_string(),
        None => "?".to_string(),
    }
}

/// "MM-DD HH:MM:SS" (pull.log 的时间戳格式)。
pub fn hhmmss_date() -> String {
    match local(now()) {
        Some(dt) => dt.format("%m-%d %H:%M:%S").to_string(),
        None => "?".to_string(),
    }
}

/// 把秒数说成人话 (这条告警已经挂了多久)。
pub fn dur_cn(sec: f64) -> String {
    let sec = sec.max(0.0) as i64;
    if sec < 60 {
        format!("{sec}秒")
    } else if sec < 3600 {
        format!("{}分", sec / 60)
    } else if sec < 86400 {
        format!("{}小时{}分", sec / 3600, sec % 3600 / 60)
    } else {
        format!("{}天{}小时", sec / 86400, sec % 86400 / 3600)
    }
}

/// 告警列的单行文本: 图标 + 名称 + 时间 (名称截断保时间完整可见)。
pub fn alert_cell(icon: &str, kind: &str, ts: Option<f64>, maxlen: usize) -> String {
    let kind = kind.trim();
    let kind = if kind.is_empty() { "告警" } else { kind };
    let chars: Vec<char> = kind.chars().collect();
    let kind = if maxlen > 0 && chars.len() > maxlen {
        let mut s: String = chars[..maxlen - 1].iter().collect();
        s.push('…');
        s
    } else {
        kind.to_string()
    };
    format!("{icon} {kind} {}", hhmmss(ts))
}

/// 文件名安全化: 非 [A-Za-z0-9._-] 一律换 _, 截 64 字符, 空则 unknown。
pub fn sanitize(s: &str) -> String {
    static RE: OnceLock<Regex> = OnceLock::new();
    let re = RE.get_or_init(|| Regex::new(r"[^A-Za-z0-9._-]").unwrap());
    let base = if s.is_empty() { "unknown" } else { s };
    let out = re.replace_all(base, "_").to_string();
    out.chars().take(64).collect()
}

/// 把 0000:0c:00.0 / 00000000:0C:00.0 归一成 0c:00.0。
pub fn norm_bdf(b: &str) -> String {
    let b = b.trim().to_lowercase();
    let parts: Vec<&str> = b.split(':').collect();
    if parts.len() >= 2 {
        parts[parts.len() - 2..].join(":")
    } else {
        b
    }
}

/// 日志超过上限就转成 <path>.1 (覆盖旧的 .1)。失败静默。
pub fn rotate_if_big(path: &Path, limit: u64) {
    if limit == 0 {
        return;
    }
    let Ok(meta) = std::fs::metadata(path) else {
        return;
    };
    if meta.len() < limit {
        return;
    }
    let bak = {
        let mut p = path.as_os_str().to_os_string();
        p.push(".1");
        std::path::PathBuf::from(p)
    };
    let _ = std::fs::remove_file(&bak);
    let _ = std::fs::rename(path, &bak);
}

/// hashrate_hs 数值 → 显示串 (自动升档; ≤0 或缺失 → 空串)。
pub fn fmt_hs(hs: Option<f64>) -> String {
    let Some(v) = hs else { return String::new() };
    if !v.is_finite() || v <= 0.0 {
        return String::new();
    }
    for (div, unit) in [(1e12, "TH/s"), (1e9, "GH/s"), (1e6, "MH/s"), (1e3, "kH/s")] {
        if v >= div {
            return format!("{:.1} {unit}", v / div);
        }
    }
    format!("{:.0} H/s", v)
}

pub const HS_UNIT_CHOICES: [&str; 7] = ["自动", "H/s", "kH/s", "MH/s", "GH/s", "TH/s", "PH/s"];

fn unit_mult(unit: &str) -> Option<f64> {
    Some(match unit {
        "H/s" => 1.0,
        "kH/s" => 1e3,
        "MH/s" => 1e6,
        "GH/s" => 1e9,
        "TH/s" => 1e12,
        "PH/s" => 1e15,
        _ => return None,
    })
}

/// 算力单位偏好 (软件名小写 → 单位), 存 hs_units.json, 重启不丢。
static HS_UNIT_PREFS: OnceLock<RwLock<HashMap<String, String>>> = OnceLock::new();

pub(crate) fn hs_prefs() -> &'static RwLock<HashMap<String, String>> {
    HS_UNIT_PREFS.get_or_init(|| RwLock::new(HashMap::new()))
}

pub fn load_hs_units() {
    let v: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(crate::config::hs_units_path()).unwrap_or_default())
            .unwrap_or_else(|_| serde_json::json!({}));
    let mut map = HashMap::new();
    if let Some(obj) = v.as_object() {
        for (k, val) in obj {
            if k.is_empty() {
                continue;
            }
            if let Some(s) = val.as_str() {
                map.insert(k.trim().to_lowercase(), s.to_string());
            }
        }
    }
    *hs_prefs().write().unwrap() = map;
}

pub fn save_hs_units(map: &HashMap<String, String>) -> bool {
    let mut obj = serde_json::Map::new();
    for (k, v) in map {
        obj.insert(k.clone(), serde_json::Value::String(v.clone()));
    }
    let ok = crate::config::save_json_atomic(
        &crate::config::hs_units_path(),
        &serde_json::Value::Object(obj),
    )
    .is_ok();
    *hs_prefs().write().unwrap() = map.clone();
    ok
}

pub fn hs_unit_of(software: &str) -> String {
    match hs_prefs().read() {
        Ok(m) => m
            .get(&norm_software(software))
            .cloned()
            .unwrap_or_else(|| "自动".to_string()),
        Err(_) => "自动".to_string(),
    }
}

/// 矿工软件名归一: 小写 + 去掉版本号 (peakminer 2.20.5 → peakminer)。
pub fn norm_software(name: &str) -> String {
    static RE: OnceLock<Regex> = OnceLock::new();
    let re = RE.get_or_init(|| Regex::new(r"[\s,;]+").unwrap());
    let s = name.trim().to_lowercase();
    re.split(&s).next().unwrap_or("").to_string()
}

/// 按该软件配置的显示单位格式化算力; 未配置/自动 → 原上报串或自动升档。
pub fn fmt_hs_for(hs: Option<f64>, software: &str, raw_str: &str) -> String {
    let unit = hs_unit_of(software);
    if let (Some(mult), Some(v)) = (unit_mult(&unit), hs) {
        if v.is_finite() && v > 0.0 {
            return format!("{:.2} {unit}", v / mult);
        }
    }
    if !raw_str.is_empty() {
        return raw_str.to_string();
    }
    fmt_hs(hs)
}

/// 效率 = 算力 ÷ 功耗 (MH/W, 大数自动升 GH/W); 任一缺失 → 空串。
pub fn fmt_eff(hashrate_hs: Option<f64>, gpus: &[serde_json::Value]) -> String {
    let Some(hs) = hashrate_hs else {
        return String::new();
    };
    if !(hs.is_finite() && hs > 0.0) {
        return String::new();
    }
    let mut pw = 0.0f64;
    for g in gpus {
        if let Some(p) = g.get("power").and_then(|v| v.as_f64()) {
            pw += p;
        }
    }
    if !(pw.is_finite() && pw > 0.0) {
        return String::new();
    }
    let mhw = hs / pw / 1e6;
    if mhw >= 1000.0 {
        format!("{:.1} GH/W", mhw / 1000.0)
    } else {
        format!("{:.2} MH/W", mhw)
    }
}

/// 响一声 (失败就静默) —— 对应 winsound.MessageBeep(MB_ICONHAND)。
/// 直接 extern 声明, 不依赖 windows-sys 的模块路径差异 (0.59 把 link! 放在
/// Debug 模块下但 cfg 门控在 UI 特性, 路径混乱)。
#[cfg(windows)]
pub fn beep() {
    #[link(name = "user32")]
    extern "system" {
        #[link_name = "MessageBeep"]
        fn message_beep(utype: u32) -> i32;
    }
    let _ = unsafe { message_beep(16) }; // MB_ICONHAND
}

#[cfg(not(windows))]
pub fn beep() {}

/// 原生弹窗 (MessageBoxW) —— GUI 还没起来时 (端口被占等) 至少给用户
/// 图形化提示, 不要只让控制台一闪而过。
#[cfg(windows)]
pub fn message_box(text: &str, caption: &str) {
    #[link(name = "user32")]
    extern "system" {
        #[link_name = "MessageBoxW"]
        fn message_box_w(
            hwnd: *mut std::ffi::c_void,
            text: *const u16,
            caption: *const u16,
            flags: u32,
        ) -> i32;
    }
    let mut t: Vec<u16> = text.encode_utf16().collect();
    t.push(0);
    let mut c: Vec<u16> = caption.encode_utf16().collect();
    c.push(0);
    // MB_ICONERROR | MB_SETFOREGROUND | MB_TOPMOST
    unsafe {
        message_box_w(std::ptr::null_mut(), t.as_ptr(), c.as_ptr(), 0x10 | 0x10000 | 0x40000);
    }
}

#[cfg(not(windows))]
pub fn message_box(_text: &str, _caption: &str) {}

/// 隐藏自动分配的控制台窗口 (双击/bat 启动时 console 子系统 exe 会带个黑窗;
/// Python 版走 pythonw 没有)。只有"这个控制台里仅我们自己一个进程"才隐藏 ——
/// 从终端启动时控制台是共享的 (父 shell 也在里面), 绝不能藏用户的终端。
#[cfg(windows)]
pub fn hide_console() {
    #[link(name = "kernel32")]
    extern "system" {
        fn GetConsoleWindow() -> *mut std::ffi::c_void;
        fn GetConsoleProcessList(list: *mut u32, count: u32) -> u32;
        fn ShowWindow(hwnd: *mut std::ffi::c_void, cmd_show: i32) -> i32;
    }
    let mut pids = [0u32; 2];
    unsafe {
        // 返回 1 = 控制台里只有我们 (start/双击新分配的) → 可安全隐藏;
        // 返回 0 = 缓冲不够 (≥2 个进程共享, 比如从终端拉起) → 不动。
        let n = GetConsoleProcessList(pids.as_mut_ptr(), 2);
        if n == 1 {
            let hwnd = GetConsoleWindow();
            if !hwnd.is_null() {
                ShowWindow(hwnd, 0); // SW_HIDE
            }
        }
    }
}

#[cfg(not(windows))]
pub fn hide_console() {}

/// 打开文件夹 (对应 os.startfile)。
pub fn open_folder(path: &Path) {
    #[cfg(windows)]
    {
        let _ = std::process::Command::new("explorer").arg(path).spawn();
    }
    #[cfg(not(windows))]
    {
        let _ = path;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_fmt_hs() {
        assert_eq!(fmt_hs(Some(4.5e7)), "45.0 MH/s");
        assert_eq!(fmt_hs(Some(4.5e10)), "45.0 GH/s");
        assert_eq!(fmt_hs(Some(2.195e14)), "219.5 TH/s");
        assert_eq!(fmt_hs(Some(999.0)), "999 H/s");
        assert_eq!(fmt_hs(Some(0.0)), "");
        assert_eq!(fmt_hs(None), "");
        assert_eq!(fmt_hs(Some(-5.0)), "");
    }

    #[test]
    fn test_sanitize() {
        assert_eq!(sanitize("192.168.2.11"), "192.168.2.11");
        assert_eq!(sanitize("aa:bb:cc"), "aa_bb_cc");
        // 冒号不在安全集 → 换下划线
        assert_eq!(sanitize("aa:bb"), "aa_bb");
        assert_eq!(sanitize(""), "unknown");
        assert_eq!(sanitize("中文名"), "___");
    }

    #[test]
    fn test_norm_bdf() {
        assert_eq!(norm_bdf("0000:0c:00.0"), "0c:00.0");
        assert_eq!(norm_bdf("00000000:0C:00.0"), "0c:00.0");
    }

    #[test]
    fn test_dur_cn() {
        assert_eq!(dur_cn(45.0), "45秒");
        assert_eq!(dur_cn(125.0), "2分");
        assert_eq!(dur_cn(3725.0), "1小时2分");
        assert_eq!(dur_cn(90000.0), "1天1小时");
    }

    #[test]
    fn test_norm_software() {
        assert_eq!(norm_software("PeakMiner 2.20.5"), "peakminer");
        assert_eq!(norm_software("SRBMiner-MULTI 3.8.8"), "srbminer-multi");
    }

    #[test]
    fn test_fmt_hs_for() {
        // 未配置单位 → 原串优先, 无原串自动升档
        assert_eq!(fmt_hs_for(Some(4.5e7), "peakminer", "45.0 MH/s"), "45.0 MH/s");
        assert_eq!(fmt_hs_for(Some(4.5e7), "peakminer", ""), "45.0 MH/s");
    }
}