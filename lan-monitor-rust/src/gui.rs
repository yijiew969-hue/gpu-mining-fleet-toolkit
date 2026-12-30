//! GUI — minermon.py App 类 + apple_theme.py 主题层的 egui 移植。
//!
//! 文案与 Python 版逐字一致 (含确认框/提示/单元格格式); 已知偏差见 README。
//! 对话框窗口在 gui_dialogs.rs (同一套 MonitorApp 状态)。
use crate::core::{now, SharedCore};
use crate::util;
use chrono::Datelike;
use egui::{Color32, Context, RichText};
use egui_extras::{Column, TableBuilder};
use serde_json::Value;
use std::collections::HashMap;
use std::sync::mpsc::{self, Receiver};

// ---------------------------------------------------------------- 主题
// 色值照抄 apple_theme.py 的 DARK/LIGHT (每个色值在模式内唯一)。

#[derive(Clone, Copy)]
pub struct Pal {
    pub window: Color32,
    pub card: Color32,
    pub control: Color32,
    pub control_hover: Color32,
    pub border: Color32,
    pub label: Color32,
    pub secondary: Color32,
    pub tertiary: Color32,
    pub accent: Color32,
    pub accent_hover: Color32,
    pub on_accent: Color32,
    pub ok: Color32,
    pub warn: Color32,
    pub danger: Color32,
    pub danger_on_bg: Color32,
    pub info: Color32,
    pub mint: Color32,
    pub danger_bg: Color32,
    pub warn_bg: Color32,
    pub sel_bg: Color32,
    pub heading_bg: Color32,
    pub field: Color32,
    pub field_border: Color32,
    pub text_area: Color32,
    pub text_fg: Color32,
    pub disabled: Color32,
}

const DARK: Pal = Pal {
    window: Color32::from_rgb(0x1C, 0x1C, 0x1E),
    card: Color32::from_rgb(0x2C, 0x2C, 0x2E),
    control: Color32::from_rgb(0x3A, 0x3A, 0x3C),
    control_hover: Color32::from_rgb(0x48, 0x48, 0x4A),
    border: Color32::from_rgb(0x45, 0x45, 0x4A),
    label: Color32::from_rgb(0xF5, 0xF5, 0xF7),
    secondary: Color32::from_rgb(0xA1, 0xA1, 0xA7),
    tertiary: Color32::from_rgb(0x86, 0x86, 0x8C),
    accent: Color32::from_rgb(0x00, 0x91, 0xFF),
    accent_hover: Color32::from_rgb(0x3D, 0xA5, 0xFF),
    on_accent: Color32::from_rgb(0xFF, 0xFF, 0xFF),
    ok: Color32::from_rgb(0x30, 0xD1, 0x58),
    warn: Color32::from_rgb(0xFF, 0x92, 0x30),
    danger: Color32::from_rgb(0xFF, 0x61, 0x65),
    danger_on_bg: Color32::from_rgb(0xFF, 0x9E, 0xA1),
    info: Color32::from_rgb(0x5C, 0xB8, 0xFF),
    mint: Color32::from_rgb(0x00, 0xDA, 0xC3),
    danger_bg: Color32::from_rgb(0x4D, 0x2F, 0x32),
    warn_bg: Color32::from_rgb(0x46, 0x38, 0x2F),
    sel_bg: Color32::from_rgb(0x20, 0x48, 0x68),
    heading_bg: Color32::from_rgb(0x34, 0x34, 0x36),
    field: Color32::from_rgb(0x37, 0x37, 0x3B),
    field_border: Color32::from_rgb(0x4E, 0x4E, 0x54),
    text_area: Color32::from_rgb(0x16, 0x16, 0x18),
    text_fg: Color32::from_rgb(0xD6, 0xD6, 0xDA),
    disabled: Color32::from_rgb(0x6E, 0x6E, 0x73),
};

const LIGHT: Pal = Pal {
    window: Color32::from_rgb(0xF2, 0xF2, 0xF7),
    card: Color32::from_rgb(0xFF, 0xFF, 0xFF),
    control: Color32::from_rgb(0xE4, 0xE4, 0xE7),
    control_hover: Color32::from_rgb(0xD5, 0xD5, 0xDA),
    border: Color32::from_rgb(0xE0, 0xE0, 0xE5),
    label: Color32::from_rgb(0x1D, 0x1D, 0x1F),
    secondary: Color32::from_rgb(0x5F, 0x5F, 0x64),
    tertiary: Color32::from_rgb(0x7C, 0x7C, 0x80),
    accent: Color32::from_rgb(0x00, 0x88, 0xFF),
    accent_hover: Color32::from_rgb(0x3D, 0xA2, 0xFF),
    on_accent: Color32::from_rgb(0xFF, 0xFF, 0xFF),
    ok: Color32::from_rgb(0x00, 0x89, 0x32),
    warn: Color32::from_rgb(0xC5, 0x53, 0x00),
    danger: Color32::from_rgb(0xD7, 0x00, 0x15),
    danger_on_bg: Color32::from_rgb(0xC4, 0x00, 0x18),
    info: Color32::from_rgb(0x1E, 0x6E, 0xF4),
    mint: Color32::from_rgb(0x00, 0x85, 0x75),
    danger_bg: Color32::from_rgb(0xFF, 0xEB, 0xEB),
    warn_bg: Color32::from_rgb(0xFF, 0xF4, 0xE5),
    sel_bg: Color32::from_rgb(0xDB, 0xEE, 0xFF),
    heading_bg: Color32::from_rgb(0xEC, 0xEC, 0xF1),
    field: Color32::from_rgb(0xFC, 0xFC, 0xFE),
    field_border: Color32::from_rgb(0xC7, 0xC7, 0xCC),
    text_area: Color32::from_rgb(0xF8, 0xF8, 0xFA),
    text_fg: Color32::from_rgb(0x20, 0x20, 0x24),
    disabled: Color32::from_rgb(0xAE, 0xAE, 0xB2),
};

fn apply_visuals(ctx: &Context, p: &Pal) {
    let mut v = ctx.style().visuals.clone();
    v.panel_fill = p.window;
    v.faint_bg_color = p.card;
    v.window_fill = p.card;
    v.window_stroke = egui::Stroke::new(1.0, p.border);
    v.extreme_bg_color = p.text_area;
    v.selection.bg_fill = p.sel_bg;
    v.selection.stroke = egui::Stroke::NONE;
    v.hyperlink_color = p.accent;
    v.widgets.noninteractive.bg_fill = p.card;
    v.widgets.noninteractive.weak_bg_fill = p.card;
    v.widgets.inactive.bg_fill = p.control;
    v.widgets.inactive.weak_bg_fill = p.control;
    v.widgets.hovered.bg_fill = p.control_hover;
    v.widgets.hovered.weak_bg_fill = p.control_hover;
    v.widgets.active.bg_fill = p.accent;
    v.widgets.active.weak_bg_fill = p.accent_hover;
    ctx.set_visuals(v);
    // 字号对齐 Python 版: 正文/表格 10pt=13.3px (TkDefaultFont/TkTextFont/Treeview),
    // 按钮 9pt=12px (TButton/Tool.TButton), 等宽 9pt=12px (mono_font Consolas)。
    // Python 版显式 ui_font(9)=12px 的位置已逐项 .size(12.0)。
    ctx.all_styles_mut(|s| {
        s.text_styles.insert(
            egui::TextStyle::Body,
            egui::FontId::new(13.3, egui::FontFamily::Proportional),
        );
        s.text_styles.insert(
            egui::TextStyle::Button,
            egui::FontId::new(12.0, egui::FontFamily::Proportional),
        );
        s.text_styles.insert(
            egui::TextStyle::Monospace,
            egui::FontId::new(12.0, egui::FontFamily::Monospace),
        );
        // 滚动条不用浮动模式: egui 默认 floating=true 时滚动条"休眠透明"(不悬停
        // 近隐形)。Python 版 (ttk.Scrollbar) 是常显的 —— 关掉浮动, 需要时始终
        // 可见, 也让用户知道表格可以滚。
        s.spacing.scroll.floating = false;
    });
}

/// Windows 系统外观 (对应 apple_theme.system_mode 的注册表读取)。
fn system_dark() -> bool {
    let out = std::process::Command::new("reg")
        .args([
            "query",
            r"HKCU\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            "/v",
            "AppsUseLightTheme",
        ])
        .output();
    match out {
        Ok(o) => {
            let s = String::from_utf8_lossy(&o.stdout).to_lowercase();
            // "appsuselighttheme    reg_dword    0x1"
            for tok in s.split_whitespace() {
                if let Some(hex) = tok.strip_prefix("0x") {
                    return u32::from_str_radix(hex, 16).map(|v| v == 0).unwrap_or(true);
                }
            }
            true
        }
        Err(_) => true,
    }
}

/// 中文字体: simhei → Deng → 微软雅黑, 找到哪个用哪个。
fn load_cjk_fonts(ctx: &Context) {
    // 对齐 Python 版字体: apple_theme FAMILY_UI = Microsoft YaHei UI
    // (msyh.ttc), FAMILY_MONO = Consolas。之前 simhei(黑体)排第一,
    // 渲染出来和 Python 版明显不一样。
    let candidates = [
        "C:\\Windows\\Fonts\\msyh.ttc",
        "C:\\Windows\\Fonts\\Deng.ttf",
        "C:\\Windows\\Fonts\\simhei.ttf",
    ];
    let mut fonts = egui::FontDefinitions::default();
    let mut loaded = false;
    for path in candidates {
        if let Ok(data) = std::fs::read(path) {
            fonts.font_data.insert("cjk".to_owned(), egui::FontData::from_owned(data));
            loaded = true;
            break;
        }
    }
    if !loaded {
        return;
    }
    // 符号兜底: Segoe UI 提供 msyh 缺的 ↔(U+2194)/×(U+00D7)/→ 等字形。
    // (⇄U+21C4/✕U+2715 两者都缺 → 豆腐块, 故功率拓扑界面已改用 ↔ 和 ×)
    let mut has_segoeui = false;
    if let Ok(data) = std::fs::read("C:\\Windows\\Fonts\\segoeui.ttf") {
        fonts
            .font_data
            .insert("segoeui".to_owned(), egui::FontData::from_owned(data));
        has_segoeui = true;
    }
    // 比例字体: 中文优先, Segoe UI 符号兜底排第二
    let prop = fonts
        .families
        .entry(egui::FontFamily::Proportional)
        .or_default();
    prop.insert(0, "cjk".to_owned());
    if has_segoeui {
        prop.insert(1, "segoeui".to_owned());
    }
    // 等宽: Consolas 排前 (ASCII 日志与 Python 版一致), 中文回退主字体
    if let Ok(data) = std::fs::read("C:\\Windows\\Fonts\\consola.ttf") {
        fonts
            .font_data
            .insert("consolas".to_owned(), egui::FontData::from_owned(data));
    }
    let mono = fonts
        .families
        .entry(egui::FontFamily::Monospace)
        .or_default();
    if fonts.font_data.contains_key("consolas") {
        mono.insert(0, "consolas".to_owned());
    }
    mono.push("cjk".to_owned());
    ctx.set_fonts(fonts);
}

// ---------------------------------------------------------------- 表格列定义

/// 矿机列表 16 列 (id, 标题, 宽度) —— 照抄 _col_table。
const COLS: [(&str, &str, f32); 16] = [
    ("name", "矿机名", 116.0),
    ("health", "体检", 72.0),
    ("ip", "IP", 108.0),
    ("gpus", "卡数", 44.0),
    ("miner", "矿工软件", 110.0),
    ("hashrate", "算力", 96.0),
    ("eff", "效率", 64.0),
    ("poolhr", "矿池算力", 96.0),
    ("poolpct", "矿池/本地", 84.0),
    ("shares", "份额1h/24h", 118.0),
    ("oc", "当前超频", 126.0),
    ("cpu", "CPU温度", 66.0),
    ("cpupct", "CPU占用", 68.0),
    ("mem", "内存", 74.0),
    ("alarm", "告警", 216.0),
    ("state", "状态", 92.0),
];

/// GPU 明细 14 列 —— 照抄 _build 的 gcols。
const GCOLS: [(&str, &str, f32); 14] = [
    ("index", "卡#", 42.0),
    ("hashrate", "单卡算力", 92.0),
    ("shares", "份额 成/拒/失效", 114.0),
    ("lat", "延迟ms 均/峰", 100.0),
    ("bus_id", "PCI地址", 88.0),
    ("slot", "ACPI槽位", 72.0),
    ("name", "型号", 240.0),
    ("temp", "温度℃", 58.0),
    ("core_mhz", "核心MHz", 72.0),
    ("pen", "惩罚MHz", 66.0),
    ("mem_mhz", "显存MHz", 74.0),
    ("util", "占用%", 54.0),
    ("power", "功耗W", 58.0),
    ("fan", "风扇%", 54.0),
];

// ---------------------------------------------------------------- 小工具

fn vstr(v: &Value, key: &str) -> String {
    v.get(key)
        .and_then(|x| x.as_str())
        .unwrap_or("")
        .to_string()
}

fn vnum(v: &Value, key: &str) -> Option<f64> {
    v.get(key).and_then(|x| x.as_f64())
}

/// JSON 数字 → 显示串 (整数不带小数点; 与 Python str(int/float) 对齐)。
fn vdisp(v: Option<&Value>) -> String {
    match v {
        Some(Value::Number(n)) => {
            if let Some(i) = n.as_i64() {
                i.to_string()
            } else {
                py_float(n.as_f64().unwrap_or(0.0))
            }
        }
        Some(Value::String(s)) if !s.is_empty() => s.clone(),
        _ => "-".into(),
    }
}

/// Python str(float) 的对齐版: 6.0 → "6.0" (Rust 默认是 "6")。
pub fn py_float(s: f64) -> String {
    if s.is_finite() && s == s.trunc() && s.abs() < 1e15 {
        format!("{:.1}", s)
    } else {
        format!("{}", s)
    }
}

/// 该日期所在月的 1 号 (chrono 的 NaiveDate 没有 with_day)。
fn month_first(d: chrono::NaiveDate) -> chrono::NaiveDate {
    chrono::NaiveDate::from_ymd_opt(d.year(), d.month(), 1).unwrap_or(d)
}

/// 份额单元格 "N·X%/M·Y%" (照抄 _tick)。返回 (文本, 是否 >2% 染橙)。
fn shares_cell(sh: Option<&Value>) -> (String, bool) {
    let Some(sh) = sh.filter(|v| v.is_object()) else {
        return ("-".into(), false);
    };
    let s1 = sh.get("stale_1h").and_then(|v| v.as_i64()).unwrap_or(0);
    let s24 = sh.get("stale_24h").and_then(|v| v.as_i64()).unwrap_or(0);
    let h1 = sh.get("pct_1h").and_then(|v| v.as_f64());
    let h24 = sh.get("pct_24h").and_then(|v| v.as_f64());
    let side = |s: i64, h: Option<f64>| -> String {
        match h {
            Some(hv) => format!("{s}·{hv:.1}%"),
            None => {
                if s != 0 {
                    format!("{s}·-")
                } else {
                    "-".into()
                }
            }
        }
    };
    let warn = h1.map_or(false, |h| h > 2.0);
    (format!("{}/{}", side(s1, h1), side(s24, h24)), warn)
}

/// 当前超频单元格 (照抄 _tick 3111-3136 + 2026-12-27 热改档可见性)。返回 (文本, 惩罚是否生效)。
/// source 含 "peakminer-API" = 运行档来自单卡热改 (API 运行时 profile, 不持久):
/// 本列改显运行值 (gpu_*) 并加 ⚡热改 标记; conf 档值看单卡超频弹窗/「含全局」下发。
fn oc_cell(r: &Value) -> (String, bool) {
    let oc = r.get("oc").filter(|v| v.is_object());
    let gs = |k: &str| {
        oc.and_then(|o| o.get(k))
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string()
    };
    let hot = oc
        .and_then(|o| o.get("source"))
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .contains("peakminer-API");
    let blank = |s: &str| s.trim().trim_matches(',').is_empty();
    // 热改档 → 显示运行时值 (gpu_*), 空槽回落 conf; 否则照旧显示 conf
    let (core, mem, power) = if hot {
        let pick = |rk: &str, ck: &str| {
            let v = gs(rk);
            if blank(&v) { gs(ck) } else { v }
        };
        (pick("gpu_core", "core"), pick("gpu_mem", "mem"), pick("gpu_power", "power"))
    } else {
        (gs("core"), gs("mem"), gs("power"))
    };
    let mut parts: Vec<String> = Vec::new();
    if !core.is_empty() {
        parts.push(format!("核{core}"));
    }
    if !mem.is_empty() {
        parts.push(format!("显{mem}"));
    }
    if !power.is_empty() {
        parts.push(format!("功{power}W"));
    }
    let mut oc_s = parts.join(" ");
    if oc_s.is_empty() {
        oc_s = "-".into();
    }
    // 掉卡降频惩罚: 全局 + 单卡最大 (isdigit 口径: 纯数字, 不含负号)
    let pg = oc
        .and_then(|o| o.get("penalty_global"))
        .and_then(|v| v.as_i64())
        .unwrap_or(0);
    let pgl_raw: Vec<String> = oc
        .and_then(|o| o.get("penalty_gpu"))
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .split(',')
        .map(|x| x.trim().to_string())
        .collect();
    let pgv_max = pgl_raw
        .iter()
        .filter(|x| !x.is_empty() && x.chars().all(|c| c.is_ascii_digit()))
        .filter_map(|x| x.parse::<i64>().ok())
        .max()
        .unwrap_or(0);
    let worst = pg + pgv_max;
    let pen_on = worst > 0;
    if pen_on {
        oc_s = format!("⬇-{worst} {oc_s}");
    }
    let single = ["gpu_core", "gpu_mem", "gpu_power"]
        .iter()
        .any(|k| !oc.and_then(|o| o.get(k)).and_then(|v| v.as_str()).unwrap_or("").trim_matches(',').is_empty());
    if single {
        oc_s.push_str(" ⚙单卡");
    }
    if hot {
        oc_s.push_str(" ⚡热改");
    }
    if let Some(ver) = r
        .get("miner_version")
        .and_then(|v| v.get("version"))
        .and_then(|v| v.as_str())
        .filter(|s| !s.is_empty())
    {
        let nm = r
            .get("miner_version")
            .and_then(|v| v.get("name"))
            .and_then(|v| v.as_str())
            .unwrap_or("miner");
        oc_s.push_str(&format!(" | {nm} {ver}"));
    }
    (oc_s, pen_on)
}

/// 矿机列表一行的 16 个单元格 + 行着色 tag (照抄 _tick 3038-3178 的完整顺序)。
fn fleet_cells(r: &Value) -> ([String; 16], String) {
    let mut vals: [String; 16] = Default::default();
    let mut tag = String::new();
    // 0 矿机名 / 1 体检
    vals[0] = vstr(r, "name");
    let hlv = r
        .get("health")
        .and_then(|h| h.get("level"))
        .and_then(|v| v.as_str())
        .unwrap_or("good");
    vals[1] = match hlv {
        "good" => "✅ 良好",
        "warn" => "⚠ 存疑",
        "bad" => "⛔ 异常",
        _ => "—",
    }
    .to_string();
    // 2 IP / 3 卡数 / 4 矿工软件 / 5 算力 / 6 效率
    vals[2] = vstr(r, "ip");
    vals[3] = r.get("gpus").and_then(|v| v.as_u64()).unwrap_or(0).to_string();
    let miner = vstr(r, "miner");
    vals[4] = if miner.is_empty() { "-".into() } else { miner };
    vals[5] = vstr(r, "hashrate");
    vals[6] = vstr(r, "eff");
    // 11 CPU温度 / 12 CPU占用 (+ 着色)
    let cpu = vnum(r, "cpu_temp");
    vals[11] = cpu
        .map(|c| format!("{:.0}°C", c))
        .unwrap_or_else(|| "-".into());
    let mut cp = vnum(r, "cpu_pct");
    if cp.is_none() {
        cp = r
            .get("driver")
            .and_then(|d| d.get("cpu_pct"))
            .and_then(|v| v.as_f64());
    }
    vals[12] = cp
        .map(|c| format!("{:.0}%", c))
        .unwrap_or_else(|| "-".into());
    if let Some(c) = cpu {
        tag = if c >= 85.0 {
            "hot".into()
        } else if c >= 75.0 {
            "warm".into()
        } else {
            String::new()
        };
    }
    if let Some(c) = cp {
        if c >= 90.0 && tag != "hot" {
            tag = "hot".into();
        } else if c >= 70.0 && tag.is_empty() {
            tag = "warm".into();
        }
    }
    // 7 矿池算力 / 8 矿池-本地 (彩色圆点标记)
    let pool = r.get("pool").filter(|v| v.is_object());
    let ratio = pool.and_then(|p| p.get("ratio")).and_then(|v| v.as_f64());
    let mut dot = String::new();
    if let Some(pr) = ratio {
        if pr < 0.70 || pr > 1.30 {
            dot = "🔴 ".into();
        } else if pr < 0.85 || pr > 1.15 {
            dot = "🟠 ".into();
        }
    }
    let phr_base = pool
        .and_then(|p| p.get("hs_30m"))
        .and_then(|v| v.as_f64())
        .and_then(|h| {
            let s = util::fmt_hs(Some(h));
            if s.is_empty() {
                None
            } else {
                Some(s)
            }
        })
        .unwrap_or_else(|| "-".into());
    vals[7] = format!("{dot}{phr_base}");
    vals[8] = match ratio {
        Some(pr) => format!("{dot}{:.0}%", pr * 100.0),
        None => "-".into(),
    };
    // 9 份额 1h/24h (+ sharewarn)
    let (sh_s, sh_warn) = shares_cell(r.get("shares"));
    vals[9] = sh_s;
    if sh_warn && tag != "fatal" && tag != "hot" {
        tag = "sharewarn".into();
    }
    // 体检 tag (bad 无条件覆盖; warn 只抬空行)
    if hlv == "bad" {
        tag = "fatal".into();
    } else if hlv == "warn" && tag.is_empty() {
        tag = "warn".into();
    }
    // 10 当前超频
    let (oc_s, pen_on) = oc_cell(r);
    vals[10] = oc_s;
    // 13 内存 (+ ≥90% 橙)
    let (mu, mt) = (vnum(r, "mem_used_mb"), vnum(r, "mem_total_mb"));
    match (mu, mt) {
        (Some(u), Some(t)) if t > 0.0 => {
            vals[13] = format!("{}/{}M", u as i64, t as i64);
            if (u * 100.0 / t).floor() >= 90.0 && tag.is_empty() {
                tag = "warm".into();
            }
        }
        _ => vals[13] = "-".into(),
    }
    // 14 告警 (僵死 > 致命 > 警告 > 心跳中断)
    let stale = r.get("stale_alert").filter(|v| v.is_object());
    let mut al_s = String::new();
    if let Some(st) = stale {
        if let Some(msg) = st.get("message").and_then(|v| v.as_str()).filter(|s| !s.is_empty()) {
            let t = st.get("time").and_then(|v| v.as_f64());
            al_s = format!("💤 {} {}", msg, util::hhmmss(t));
            if st.get("level").and_then(|v| v.as_str()) == Some("bad") {
                tag = "fatal".into();
            } else if tag.is_empty() {
                tag = "warn".into();
            }
        }
    }
    if al_s.is_empty() {
        let last_kind = vstr(r, "last_alert");
        let last_ts = r.get("last_alert_ts").and_then(|v| v.as_f64());
        if r.get("fatal").and_then(|v| v.as_u64()).unwrap_or(0) > 0 {
            let kind = if last_kind.is_empty() { "硬件错误" } else { &last_kind };
            al_s = util::alert_cell("⛔", kind, last_ts, 14);
            tag = "fatal".into();
        } else if r.get("alerts").and_then(|v| v.as_u64()).unwrap_or(0) > 0 {
            let kind = if last_kind.is_empty() { "警告" } else { &last_kind };
            al_s = util::alert_cell("⚠", kind, last_ts, 14);
            if tag.is_empty() {
                tag = "warn".into();
            }
        }
    }
    let dead = r.get("dead").and_then(|v| v.as_bool()).unwrap_or(false);
    let online = r.get("online").and_then(|v| v.as_bool()).unwrap_or(false);
    if dead && !online {
        if al_s.is_empty() {
            al_s = "☠ 心跳中断".into();
        }
        tag = "fatal".into();
    }
    vals[14] = al_s;
    // 矿池占比出区间 → 橙 (guard: 不盖 fatal/hot)
    if let Some(pr) = ratio {
        if (pr >= 1.15 || pr < 0.85) && tag != "fatal" && tag != "hot" {
            tag = "warm".into();
        }
    }
    // 降频惩罚行 → 只抬空行
    if pen_on && tag.is_empty() {
        tag = "warm".into();
    }
    // 15 状态
    let age = r.get("age").and_then(|v| v.as_i64()).unwrap_or(0);
    vals[15] = if online {
        format!("在线 {age}s")
    } else {
        format!("离线 {age}s")
    };
    (vals, tag)
}

fn tag_colors(tag: &str, p: &Pal) -> (Option<Color32>, Option<Color32>) {
    match tag {
        "fatal" => (Some(p.danger_bg), Some(p.danger_on_bg)),
        "hot" => (None, Some(p.danger)),
        "warm" | "sharewarn" | "warn" => (None, Some(p.warn)),
        _ => (None, None),
    }
}

fn cell(ui: &mut egui::Ui, text: &str, fg: Option<Color32>, bg: Option<Color32>) {
    if let Some(bg) = bg {
        ui.painter()
            .rect_filled(ui.min_rect().expand2(egui::vec2(1.0, 0.0)), 0.0, bg);
    }
    match fg {
        Some(c) => {
            ui.colored_label(c, text);
        }
        None => {
            ui.label(text);
        }
    }
}

// ---------------------------------------------------------------- 确认框

#[derive(Clone)]
pub enum ConfirmAction {
    Reboot { key: String },
    ShutdownOffline { key: String, name: String },
    Shutdown { key: String, name: String },
    Remove { key: String },
    ClearPenalty { key: String },
    ResetBaseline,
    PowerLimitApply,
    /// 纯提示 (只有一个"确定")
    Info,
}

#[derive(Clone)]
pub struct Confirm {
    pub title: String,
    pub text: String,
    pub action: ConfirmAction,
}

/// 功耗限制"应用"确认后排好的参数 (照抄 _show_power_limit._apply 的组装)。
pub struct PlApply {
    pub key: String,
    pub gpu_power: String,
    pub oc_core: String,
    pub oc_mem: String,
    pub oc_power: String,
    pub oc_gpu_core: String,
    pub oc_gpu_mem: String,
    pub oc_core_mode: String,
    pub oc_mem_mode: String,
    pub power_mode: String,
}

// ---------------------------------------------------------------- 应用状态

pub struct MonitorApp {
    pub core: SharedCore,
    pub port: u16,
    pub pal: Pal,
    pub dark: bool,
    // ---- 数据快照 (每帧刷新) ----
    pub rows: Vec<Value>,
    pub gpu_rows: Vec<Value>,
    pub selected: Option<String>,
    pub selected_row: Option<Value>,
    pub hist_hint: String,
    pub lat_hint: String,
    pub gpu_hint: String,
    pub miner_log: String,
    miner_log_key: String,
    miner_log_count: usize,
    // ---- 页眉/卡片 ----
    pub status_msg: String,
    pub auto_restart: bool,
    prev_total: Option<f64>,
    count_text: String,
    count_sub: String,
    total_text: String,
    total_sub: String,
    total_color: Color32,
    pool_text: String,
    pool_sub: String,
    pool_color: Color32,
    share_text: String,
    share_color: Color32,
    // ---- 告警横幅 ----
    alert_text: String,
    alert_sig: Option<Vec<String>>,
    /// 上次告过的「agent 版本漂移」签名 (去重, 否则每 0.5s 重复告)
    agent_ver_sig: Option<String>,
    // ---- 电费 ----
    bill_text: String,
    pub bill_ts: f64,
    // ---- 区间条 ----
    pub rng_from: String,
    pub rng_to: String,
    range_result: String,
    query_rx: Option<Receiver<(Vec<String>, Value)>>,
    // ---- 超频/改名输入 ----
    pub e_core: String,
    pub e_cap: String,
    pub e_mem: String,
    pub e_power: String,
    pub e_name: String,
    pub rn_host: bool,
    pub rn_worker: bool,
    // ---- 列可见性 ----
    pub cols_on: Vec<bool>,
    /// 右键列菜单 (对应 Python 版 tree.bind("<Button-3>", _col_menu))
    pub col_menu_open: bool,
    pub col_menu_pos: egui::Pos2,
    // ---- 对话框开关与状态 (gui_dialogs 使用) ----
    pub dlg_health_open: bool,
    pub health_lines: Vec<String>,
    pub health_title: String,
    pub dlg_crash_open: bool,
    pub crash_lines: Vec<String>,
    pub crash_title: String,
    pub dlg_power_limit_open: bool,
    pub pl_title: String,
    /// 打开弹窗时记住的目标机器 key。弹窗是非模态的, 期间在列表点另一行会让
    /// app.selected 漂移 → 把 A 机器的每卡数值下发给 B 机器。应用一律用这个。
    pub pl_key: String,
    pub pl_rows: Vec<PlRow>,
    pub pl_fill_all: String,
    pub pl_apply: Option<PlApply>,
    pub dlg_gpu_oc_open: bool,
    pub gpuoc_title: String,
    /// 同 pl_key: 打开单卡超频弹窗时记住的目标机器, 防 app.selected 漂移发错机器
    pub gpuoc_key: String,
    pub gpuoc_global: String,
    pub gpuoc_rows: Vec<[String; 4]>,
    /// 打开时的逐卡原值 (热改 diff 用, 对应 Python 的 gc/gcap/gm/gp 列表)
    pub gpuoc_orig: Vec<[String; 4]>,
    pub dlg_bill_open: bool,
    pub bill_price: String,
    pub bill_valley: String,
    pub bill_start: String,
    pub dlg_units_open: bool,
    pub units_rows: Vec<(String, String)>,
    pub units_new: String,
    pub units_add: bool,
    /// 队内在跑的矿工软件 (备注列用)
    pub units_detected: Vec<String>,
    /// "添加软件"行选中的单位
    pub units_new_row: String,
    pub dlg_energy_open: bool,
    pub energy_from: String,
    pub energy_to: String,
    pub energy_cloud: bool,
    pub energy_lines: Vec<String>,
    pub energy_rx: Option<Receiver<(Vec<String>, Value)>>,
    pub dlg_powermap_open: bool,
    pub pm_plugs: Vec<crate::powermap::PlugInfo>,
    pub pm_checked: Vec<String>,
    pub pm_links: Vec<[String; 2]>,
    pub pm_sel_plug: Option<String>,
    pub pm_rigs: Vec<Value>,
    pub pm_ts: f64,
    // ---- 确认框 ----
    pub confirm: Option<Confirm>,
}

/// 功耗限制弹窗的一行。
pub struct PlRow {
    pub idx: i64,
    pub name: String,
    pub cur: Option<f64>,
    pub lo: Option<f64>,
    pub hi: Option<f64>,
    pub input: String,
}

impl MonitorApp {
    pub fn new(core: SharedCore, port: u16, ctx: &Context) -> Self {
        let dark = system_dark();
        let pal = if dark { DARK } else { LIGHT };
        apply_visuals(ctx, &pal);
        load_cjk_fonts(ctx);
        // 区间默认: 上月 1 号 → 昨天 (照抄 _build 的初始值)
        let yday = chrono::Local::now().date_naive() - chrono::Duration::days(1);
        let cols_on = load_col_prefs();
        Self {
            core,
            port,
            pal,
            dark,
            rows: Vec::new(),
            gpu_rows: Vec::new(),
            selected: None,
            selected_row: None,
            hist_hint: String::new(),
            lat_hint: String::new(),
            gpu_hint: String::new(),
            miner_log: String::new(),
            miner_log_key: String::new(),
            miner_log_count: usize::MAX,
            status_msg: "等待矿机上报…".into(),
            auto_restart: false,
            prev_total: None,
            count_text: "0 台".into(),
            count_sub: "等待上报…".into(),
            total_text: "-".into(),
            total_sub: "暂无在线矿机".into(),
            total_color: pal.ok,
            pool_text: "-".into(),
            pool_sub: "暂无矿池数据".into(),
            pool_color: pal.label,
            share_text: "-".into(),
            share_color: pal.label,
            alert_text: String::new(),
            alert_sig: None,
            agent_ver_sig: None,
            bill_text: String::new(),
            bill_ts: 0.0,
            rng_from: month_first(yday).to_string(),
            rng_to: yday.to_string(),
            range_result: "（选日期后点「查询」）".into(),
            query_rx: None,
            e_core: String::new(),
            e_cap: String::new(),
            e_mem: String::new(),
            e_power: String::new(),
            e_name: String::new(),
            rn_host: true,
            rn_worker: true,
            cols_on,
            col_menu_open: false,
            col_menu_pos: egui::pos2(0.0, 0.0),
            dlg_health_open: false,
            health_lines: Vec::new(),
            health_title: String::new(),
            dlg_crash_open: false,
            crash_lines: Vec::new(),
            crash_title: String::new(),
            dlg_power_limit_open: false,
            pl_title: String::new(),
            pl_key: String::new(),
            pl_rows: Vec::new(),
            pl_fill_all: String::new(),
            pl_apply: None,
            dlg_gpu_oc_open: false,
            gpuoc_title: String::new(),
            gpuoc_key: String::new(),
            gpuoc_global: String::new(),
            gpuoc_rows: Vec::new(),
            gpuoc_orig: Vec::new(),
            dlg_bill_open: false,
            bill_price: String::new(),
            bill_valley: String::new(),
            bill_start: String::new(),
            dlg_units_open: false,
            units_rows: Vec::new(),
            units_new: String::new(),
            units_add: false,
            units_detected: Vec::new(),
            units_new_row: String::new(),
            dlg_energy_open: false,
            energy_from: chrono::Local::now().date_naive().to_string(),
            energy_to: chrono::Local::now().date_naive().to_string(),
            energy_cloud: true,
            energy_lines: Vec::new(),
            energy_rx: None,
            dlg_powermap_open: false,
            pm_plugs: Vec::new(),
            pm_checked: Vec::new(),
            pm_links: Vec::new(),
            pm_sel_plug: None,
            pm_rigs: Vec::new(),
            pm_ts: 0.0,
            confirm: None,
        }
    }

    /// 对应 Python 的 App.log(): 状态行 + (日志框的瞬态行 —— 本移植只保留状态行,
    /// 因为 Python 里日志框 0.5s 后就被矿机日志覆盖, 等效于状态行)。
    pub fn log(&mut self, msg: &str) {
        self.status_msg = msg.to_string();
    }

    pub fn info(&mut self, title: &str, text: &str) {
        self.confirm = Some(Confirm {
            title: title.into(),
            text: text.into(),
            action: ConfirmAction::Info,
        });
    }

    // ---- 告警横幅 (对应 _check_alert) ----
    fn check_alert(&mut self, rows: &[Value]) {
        // ---- agent 版本漂移 (2026-12-26: 曾发现 3 台跑 3 个不同 agent 版本而无人察觉) ----
        {
            use std::collections::BTreeSet;
            let vers: BTreeSet<String> = rows
                .iter()
                .filter(|r| r.get("online").and_then(|v| v.as_bool()).unwrap_or(false))
                .filter_map(|r| {
                    let v = vstr(r, "agent_ver");
                    if v.is_empty() {
                        None
                    } else {
                        Some(v)
                    }
                })
                .collect();
            let sig2 = vers.iter().cloned().collect::<Vec<_>>().join("|");
            if vers.len() > 1 && self.agent_ver_sig.as_ref() != Some(&sig2) {
                self.agent_ver_sig = Some(sig2.clone());
                self.log(&format!(
                    "⚠ 矿机代理版本不一致({} 种): {} —— 建议统一后再排查别的问题",
                    vers.len(),
                    vers.into_iter().collect::<Vec<_>>().join(" / ")
                ));
            }
        }
        let bad: Vec<&Value> = rows
            .iter()
            .filter(|r| {
                r.get("health")
                    .and_then(|h| h.get("level"))
                    .and_then(|v| v.as_str())
                    == Some("bad")
                    || !r.get("online").and_then(|v| v.as_bool()).unwrap_or(false)
            })
            .collect();
        let mut sig: Vec<String> = bad
            .iter()
            .filter_map(|r| r.get("key").and_then(|v| v.as_str()).map(String::from))
            .collect();
        sig.sort();
        let Some(prev) = self.alert_sig.as_ref() else {
            self.alert_sig = Some(sig); // 首次不提醒 (启动时本就有离线项)
            return;
        };
        if *prev == sig {
            return;
        }
        self.alert_sig = Some(sig);
        if !bad.is_empty() {
            let names: Vec<String> = bad
                .iter()
                .take(5)
                .map(|r| {
                    let n = vstr(r, "name");
                    if n.is_empty() {
                        vstr(r, "key")
                    } else {
                        n
                    }
                })
                .collect();
            let more = if bad.len() > 5 {
                format!(" 等 {} 台", bad.len())
            } else {
                String::new()
            };
            self.alert_text = format!(
                "⚠ 异常/离线 {} 台: {}{}  (点『日志体检』看原因)",
                bad.len(),
                names.join("、"),
                more
            );
            util::beep();
        } else {
            self.alert_text = String::new();
        }
    }

    // ---- 每帧数据刷新 (对应 _tick 的数据部分) ----
    fn refresh(&mut self) {
        // 云端查询结果回收
        if let Some(rx) = self.query_rx.take() {
            if let Ok((_lines, tot)) = rx.try_recv() {
                self.apply_range_result(&tot);
            } else {
                // 还没回来: 放回, 下帧再取
                self.query_rx = Some(rx);
                self.range_result = "查询中…".into();
            }
        }
        if let Some(rx) = self.energy_rx.take() {
            if let Ok((lines, _tot)) = rx.try_recv() {
                self.energy_lines = lines;
            } else {
                self.energy_rx = Some(rx);
            }
        }

        let mut core = self.core.lock().unwrap_or_else(|e| e.into_inner());
        let rows = core.rows();
        // 选中行还在不在 (Python: tree.exists(sel_key))
        if let Some(sel) = &self.selected {
            if !rows.iter().any(|r| r.get("key").and_then(|v| v.as_str()) == Some(sel.as_str()))
            {
                self.selected = None;
            }
        }
        let sel_key = self.selected.clone();
        let gpu_rows = sel_key
            .as_deref()
            .map(|k| core.gpu_rows(k))
            .unwrap_or_default();
        let selected_row = sel_key
            .as_deref()
            .and_then(|k| rows.iter().find(|r| r.get("key").and_then(|v| v.as_str()) == Some(k)))
            .cloned();
        // 矿机日志 (对应 _refresh_log: 行数没变就不重建)
        let mut miner_log = String::new();
        if let Some(k) = sel_key.as_deref() {
            miner_log = core.tail(k, 400);
        }
        let count = miner_log.matches('\n').count();
        let log_changed = miner_log.len() != self.miner_log.len() || count != self.miner_log_count;
        drop(core);

        self.check_alert(&rows);
        self.rows = rows.clone();
        self.gpu_rows = gpu_rows;
        self.selected_row = selected_row.clone();

        // ---- 自动重启僵死矿工: Python 版触发点已注释禁用 (853-856 行), 照旧 inert ----

        // ---- 统计卡 ----
        let online = rows
            .iter()
            .filter(|r| r.get("online").and_then(|v| v.as_bool()).unwrap_or(false))
            .count();
        self.count_text = format!("{} 台", rows.len());
        self.count_sub = format!("在线 {}", online);
        // 总算力 (只累计在线)
        let mut tot = 0.0f64;
        let mut n = 0usize;
        for r in &rows {
            if !r.get("online").and_then(|v| v.as_bool()).unwrap_or(false) {
                continue;
            }
            if let Some(v) = vnum(r, "hashrate_hs") {
                if v.is_finite() && v > 0.0 {
                    tot += v;
                    n += 1;
                }
            }
        }
        if n > 0 {
            self.total_text = util::fmt_hs(Some(tot));
            self.total_sub = format!("{} 台在线", n);
            let dropped = self.prev_total.map_or(false, |p| tot < p * 0.9);
            self.total_color = if dropped { self.pal.warn } else { self.pal.ok };
            self.prev_total = Some(tot);
        } else {
            self.total_text = "-".into();
            self.total_sub = "暂无在线矿机".into();
            self.prev_total = None;
        }
        // 矿池算力
        let pt = crate::health::pool_total(&rows);
        let pt_miners = pt.get("miners").and_then(|v| v.as_u64()).unwrap_or(0);
        if pt_miners > 0 {
            let hs = pt.get("hs_30m").and_then(|v| v.as_f64()).unwrap_or(0.0);
            self.pool_text = util::fmt_hs(Some(hs));
            match pt.get("ratio").and_then(|v| v.as_f64()) {
                Some(pr) => {
                    self.pool_sub = format!("占本地 {:.0}%", pr * 100.0);
                    self.pool_color = if pr < 0.85 || pr > 1.15 {
                        self.pal.warn
                    } else {
                        self.pal.ok
                    };
                }
                None => {
                    self.pool_sub = "占比暂缺".into();
                    self.pool_color = self.pal.ok;
                }
            }
        } else {
            self.pool_text = "-".into();
            self.pool_sub = "暂无矿池数据".into();
            self.pool_color = self.pal.label;
        }
        // 过时份额 (只计在线)
        let mut sh1 = 0i64;
        let mut sh24 = 0i64;
        for r in &rows {
            if !r.get("online").and_then(|v| v.as_bool()).unwrap_or(false) {
                continue;
            }
            if let Some(s) = r.get("shares").filter(|v| v.is_object()) {
                sh1 += s.get("stale_1h").and_then(|v| v.as_i64()).unwrap_or(0);
                sh24 += s.get("stale_24h").and_then(|v| v.as_i64()).unwrap_or(0);
            }
        }
        if sh1 != 0 || sh24 != 0 {
            self.share_text = format!("{sh1} / {sh24}");
            self.share_color = if sh1 != 0 { self.pal.warn } else { self.pal.label };
        } else {
            self.share_text = "-".into();
            self.share_color = self.pal.label;
        }

        // ---- GPU 区提示 (对应 _on_select 的三行) ----
        if let Some(row) = &selected_row {
            self.gpu_hint = format!(
                "共 {} 张卡 (这是实际卡数)。『份额 成/拒/失效』: 成=矿池已接受, 拒=被矿池拒绝, \
                 失效=提交太慢被判过期 stale(24h 窗口)。『PCI地址』是总线位置 (如 09:00.0), \
                 不是卡槽编号 —— 总线号跳号是正常的。『惩罚MHz』= 掉卡自动降频惩罚 (看门狗在无故掉卡时累加写入; \
                 每卡生效值 = 全局+本卡; 用工具栏『取消降频惩罚』撤销)。",
                self.gpu_rows.len()
            );
            // 延迟份额分档
            let sh = row.get("shares").filter(|v| v.is_object());
            match sh {
                Some(sh) => {
                    let lat_n = sh.get("lat_n").and_then(|v| v.as_i64()).unwrap_or(0);
                    if lat_n > 0 {
                        let b = sh.get("lat_buckets");
                        let fast = b.and_then(|x| x.get("fast")).and_then(|v| v.as_i64()).unwrap_or(0);
                        let mid = b.and_then(|x| x.get("mid")).and_then(|v| v.as_i64()).unwrap_or(0);
                        let slow = b.and_then(|x| x.get("slow")).and_then(|v| v.as_i64()).unwrap_or(0);
                        let avg = sh.get("lat_avg").and_then(|v| v.as_f64()).unwrap_or(0.0);
                        let max_s = sh
                            .get("lat_max")
                            .and_then(|v| v.as_i64())
                            .map(|m| m.to_string())
                            .unwrap_or_else(|| "-".into());
                        self.lat_hint = format!(
                            "延迟份额 (24h, 共 {} 条): 快<500ms {} | 中 500-1500ms {} | 慢≥1500ms {}    均值 {:.0}ms · 峰值 {}ms",
                            lat_n, fast, mid, slow, avg, max_s
                        );
                    } else {
                        self.lat_hint = "延迟份额 (24h): 暂无样本 (需等矿工出份额后累积; 老版本矿工不报 lat 则会一直为空)".into();
                    }
                }
                None => {
                    self.lat_hint = "延迟份额 (24h): 暂无样本 (需等矿工出份额后累积; 老版本矿工不报 lat 则会一直为空)".into();
                }
            }
            // 1 小时历史统计
            let key = vstr(row, "key");
            let stats = {
                let core = self.core.lock().unwrap_or_else(|e| e.into_inner());
                core.history.get_stats(&key, 1.0)
            };
            match stats {
                Some(st) => {
                    let hr_avg = st.get("hashrate_avg").and_then(|v| v.as_f64()).unwrap_or(0.0);
                    let hr_fmt = if hr_avg != 0.0 {
                        util::fmt_hs(Some(hr_avg))
                    } else {
                        "-".into()
                    };
                    let gpu_t = st.get("gpu_temp_max").and_then(|v| v.as_f64());
                    let gpu_t_s = gpu_t
                        .map(|t| format!("{:.0}°C", t))
                        .unwrap_or_else(|| "-".into());
                    let samples = st.get("samples").and_then(|v| v.as_i64()).unwrap_or(0);
                    self.hist_hint = format!(
                        "1小时统计: 平均算力 {} | GPU最高温 {} | 采样 {} 次",
                        hr_fmt, gpu_t_s, samples
                    );
                }
                None => {
                    self.hist_hint = "1小时统计: 无数据 (需运行 30 秒后开始采样)".into();
                }
            }
        } else {
            self.gpu_hint = "选择上方矿机 → 查看逐卡明细".into();
            self.lat_hint = String::new();
            self.hist_hint = String::new();
        }

        // ---- 日志区 ----
        if log_changed {
            self.miner_log = miner_log;
            self.miner_log_count = count;
            self.miner_log_key = sel_key.clone().unwrap_or_default();
        }

        // ---- 电费行 (60s 缓存) ----
        self.refresh_bill();
    }

    fn apply_range_result(&mut self, tot: &Value) {
        let a = self.rng_from.trim().to_string();
        let b = self.rng_to.trim().to_string();
        let k = tot.get("kwh").and_then(|v| v.as_f64()).unwrap_or(0.0);
        if k <= 0.0 {
            self.range_result =
                format!("{a} → {b}：云端暂无数据（当天数据次日才出）");
            return;
        }
        let c = tot.get("cost").and_then(|v| v.as_f64()).unwrap_or(0.0);
        let days = (chrono::NaiveDate::parse_from_str(b.trim(), "%Y-%m-%d")
            .ok()
            .zip(chrono::NaiveDate::parse_from_str(a.trim(), "%Y-%m-%d").ok())
            .map(|(d1, d0)| (d1 - d0).num_days() + 1)
            .unwrap_or(1))
        .max(1);
        self.range_result =
            format!("{a} → {b}：{k:.2} 度    ¥{c:.2}    日均 {:.2} 度", k / days as f64);
    }

    /// 区间查询 (云端, 后台线程 —— Python 版是阻塞 UI 的, 这里不冻结界面)。
    pub fn query_range(&mut self) {
        let a = self.rng_from.trim().to_string();
        let b = self.rng_to.trim().to_string();
        self.range_result = "查询中…".into();
        let (tx, rx) = mpsc::channel();
        self.query_rx = Some(rx);
        std::thread::spawn(move || {
            let r = crate::mijia::query(&a, &b);
            let _ = tx.send(r);
        });
    }

    fn refresh_bill(&mut self) {
        let now_t = now();
        if now_t - self.bill_ts < 60.0 && !self.bill_text.is_empty() {
            return;
        }
        self.bill_ts = now_t;
        // 算力按矿机名 (TH/s) —— 照抄 _bill_snapshot
        let mut hr: HashMap<String, f64> = HashMap::new();
        let mut names: Vec<String> = Vec::new();
        for r in &self.rows {
            let nm = vstr(r, "name");
            let v = vnum(r, "hashrate_hs").unwrap_or(0.0) / 1e12;
            hr.insert(nm.clone(), v);
            names.push(nm);
        }
        let snap = crate::energy::snapshot(&hr, &names);
        if !snap.ok {
            return; // 无 energy_now.json → 保持空行 (Python 版同样静默)
        }
        let cfg = crate::energy::load_cfg();
        let rate = crate::energy::blended_rate(&cfg);
        let vp = crate::energy::valley_price(&cfg);
        let age_sfx = snap
            .data_age_s
            .map(|a| format!("    (插排读数 {a}s 前)"))
            .unwrap_or_default();
        let start = if snap.start.is_empty() {
            "首次读数".to_string()
        } else {
            snap.start.clone()
        };
        self.bill_text = format!(
            "总功率 {} W    今日 {} 度 / ¥{}    本期 {} 度 / ¥{}    均价 {} 元/度(峰{}/谷{})    计费自 {}{}",
            snap.total_power_w as i64,
            py_float(snap.today_kwh),
            py_float(snap.today_cost),
            py_float(snap.period_kwh),
            py_float(snap.period_cost),
            py_float(rate),
            py_float(snap.price),
            py_float(vp),
            start,
            age_sfx,
        );
    }

    // ---- 工具栏动作 ----

    fn selected_key(&self) -> Option<String> {
        self.selected.clone()
    }

    fn disp_name(&self) -> Option<String> {
        let row = self.selected_row.as_ref()?;
        Some(vstr(row, "name"))
    }

    /// 重启矿机 (对应 _reboot_selected 的完整确认流)。
    pub fn act_reboot(&mut self) {
        let Some(key) = self.selected_key() else {
            self.info("重启矿机", "请先在列表里选中一台矿机");
            return;
        };
        let online = self
            .selected_row
            .as_ref()
            .map(|r| r.get("online").and_then(|v| v.as_bool()).unwrap_or(false))
            .unwrap_or(false);
        let name = self.disp_name().unwrap_or_else(|| key.clone());
        if !online {
            self.info(
                "重启矿机",
                &format!(
                    "{} 当前离线, 重启指令发不出去。\n（离线说明它已经不在上报, 需要现场处理）",
                    name
                ),
            );
            return;
        }
        self.confirm = Some(Confirm {
            title: "确认重启矿机".into(),
            text: format!(
                "确定要重启 {name} 吗？\n\n\
                 · 矿机会立即重启, 挖矿中断约 1–2 分钟\n\
                 · 重启后自动恢复挖矿, 不用手动操作\n\
                 · 指令下发后无法撤销\n\n\
                 （刷完机重启一次, 可让 grub 里的 8 卡内核参数生效）"
            ),
            action: ConfirmAction::Reboot { key },
        });
    }

    /// 关机 (对应 _shutdown_selected: 离线先问"排队", 再问"断电")。
    pub fn act_shutdown(&mut self) {
        let Some(key) = self.selected_key() else {
            self.info("关机", "请先在列表里选中一台矿机");
            return;
        };
        let online = self
            .selected_row
            .as_ref()
            .map(|r| r.get("online").and_then(|v| v.as_bool()).unwrap_or(false))
            .unwrap_or(false);
        let name = self.disp_name().unwrap_or_else(|| key.clone());
        if !online {
            self.confirm = Some(Confirm {
                title: "关机 (目标当前离线)".into(),
                text: format!(
                    "{name} 当前显示离线。\n\n\
                     离线可能是它已经关机, 也可能是驱动卡死后停止上报。\n\
                     继续会把关机指令排队, 它一恢复上报就执行。\n\n\
                     确定继续吗？"
                ),
                action: ConfirmAction::ShutdownOffline { key, name },
            });
            return;
        }
        self.confirm_shutdown_main(key, name);
    }

    fn confirm_shutdown_main(&mut self, key: String, name: String) {
        self.confirm = Some(Confirm {
            title: "确认关机 (准备断电)".into(),
            text: format!(
                "确定要让 {name} 关机吗？\n\n\
                 · 会先 sync + 停止矿工, 再 poweroff —— 数据会安全落盘\n\
                 · 关机后它**不会自动开机**, 需要你手动上电\n\
                 · 挖矿会停止, 直到你下次开机\n\
                 · 指令下发后无法撤销\n\n\
                 ⚠ 重点: 矿机电源没有 PS_ON, poweroff 之后 12V 仍然带电,\n\
                     风扇还会转 —— 这是正常的。请等硬盘灯不再闪(约 20 秒)\n\
                     再去拔 AC, 不要一按就拔。"
            ),
            action: ConfirmAction::Shutdown { key, name },
        });
    }

    /// 删除机器 (对应 _remove_selected)。
    pub fn act_remove(&mut self) {
        let Some(key) = self.selected_key() else {
            self.info("删除机器", "请先在列表里选中一台矿机");
            return;
        };
        let row = self.selected_row.clone().unwrap_or(Value::Null);
        let name = vstr(&row, "name");
        let name = if name.is_empty() { key.clone() } else { name };
        let ip = vstr(&row, "ip");
        let ip = if ip.is_empty() { "-".to_string() } else { ip };
        let online = row.get("online").and_then(|v| v.as_bool()).unwrap_or(false);
        let extra = if online {
            "\n\n⚠ 这台当前【在线】—— 删掉后它会**马上重新出现**。\n   要真正清掉: 先把机器关机/断电, 等状态变『离线』再删。"
        } else {
            ""
        };
        self.confirm = Some(Confirm {
            title: "删除机器".into(),
            text: format!(
                "确定从列表里删除 {name} ({ip}) 吗？\n\n\
                 · 只清列表, **不会**影响矿机本身 (不关机、不停挖矿)\n\
                 · 会一并删掉它在 logs\\ 目录下的日志文件{extra}"
            ),
            action: ConfirmAction::Remove { key },
        });
    }

    /// 取消降频惩罚 (对应 _clear_penalty_selected)。
    pub fn act_clear_penalty(&mut self) {
        let Some(key) = self.selected_key() else {
            self.info("取消降频惩罚", "请先在列表里选中一台矿机");
            return;
        };
        let online = self
            .selected_row
            .as_ref()
            .map(|r| r.get("online").and_then(|v| v.as_bool()).unwrap_or(false))
            .unwrap_or(false);
        let name = self.disp_name().unwrap_or_else(|| key.clone());
        if !online {
            self.info("取消降频惩罚", &format!("{name} 当前离线，指令发不出去。"));
            return;
        }
        let mut cur = String::new();
        if let Some(row) = &self.selected_row {
            if let Some(oc) = row.get("oc").filter(|v| v.is_object()) {
                if let Some(pg) = oc.get("penalty_global").and_then(|v| v.as_i64()) {
                    if pg != 0 {
                        cur.push_str(&format!("\n\n当前惩罚: 全局 -{pg} MHz"));
                    }
                }
                if let Some(pgl) = oc.get("penalty_gpu").and_then(|v| v.as_str()) {
                    if !pgl.is_empty() {
                        cur.push_str(&format!("，单卡 [{pgl}]"));
                    }
                }
            }
        }
        self.confirm = Some(Confirm {
            title: "取消降频惩罚".into(),
            text: format!(
                "对 {name} 取消掉卡降频惩罚？\n\n\
                 会删除矿机上的 /etc/imgtool-oc-penalty（看门狗累加的临时降频），\
                 然后重启矿工让它回到 /etc/imgtool-oc.conf 的正常偏移。{cur}\n\n\
                 重启期间算力会中断约 30 秒。"
            ),
            action: ConfirmAction::ClearPenalty { key },
        });
    }

    /// 选中矿机时把全局超频输入框回填成该机上报值 (2026-12-27, 对应
    /// Python 侧 minermon._on_select 的同款修复): e_core/e_cap/e_mem/e_power
    /// 以前只有用户手输才有值、从不与矿机实际配置同步 —— 「设置完的/重开
    /// 显示的/实际生效的」各说各话的根源之一。只回填单个整数值 (列表值如
    /// "400,400" 属于单卡对话框, 塞进来会被整数校验拒掉)。
    fn refill_oc_fields(&mut self) {
        let Some(key) = self.selected_key() else { return };
        let oc = {
            let core = self.core.lock().unwrap_or_else(|e| e.into_inner());
            core.miner_snapshot_values(&key)
                .map(|s| s.get("oc").cloned().unwrap_or(serde_json::Value::Null))
                .unwrap_or(serde_json::Value::Null)
        };
        let g = |k: &str| -> String {
            let s = oc.get(k).and_then(|v| v.as_str())
                .unwrap_or("").trim().to_string();
            if s.parse::<i32>().is_ok() { s } else { String::new() }
        };
        self.e_core = g("core");
        self.e_mem = g("mem");
        self.e_power = g("power");
        self.e_cap = g("cap");
    }

    /// 应用到所选矿机 (对应 _apply_oc)。
    pub fn act_apply_oc(&mut self) {
        let Some(key) = self.selected_key() else {
            self.info("提示", "请先在矿机列表中选择一台");
            return;
        };
        let name = self.disp_name().unwrap_or_else(|| key.clone());
        // 回传该机当前单卡覆盖 (gpu_*) 再改全局 (2026-12-27, 对应 Python 侧
        // 同款修复): queue_oc -> agent apply_oc 整份覆盖写 oc.conf, 不回传就
        // 把单卡槽位冲掉 (「面板操作后要补」的老坑, 两侧同犯)。
        let (mut oc_gc, mut oc_gm, mut oc_gp, mut oc_gcap) = {
            let core = self.core.lock().unwrap_or_else(|e| e.into_inner());
            let oc = core.miner_snapshot_values(&key)
                .map(|s| s.get("oc").cloned().unwrap_or(serde_json::Value::Null))
                .unwrap_or(serde_json::Value::Null);
            let g = |k: &str| oc.get(k).and_then(|v| v.as_str())
                .unwrap_or("").to_string();
            (g("gpu_core"), g("gpu_mem"), g("gpu_power"), g("gpu_cap"))
        };
        // **主面板这一项说了算**: 输入框留空 = 这一项不设; 填了值 = 以它为准。
        // 否则 GPU_CAP 会一直压着全局 CAP —— 实测 <矿机6>: conf 里 CAP=4000 而
        // GPU_CAP=2850, 面板预填的是生效值 2850, 用户把「核心上限」清空提交后
        // CAP="" 但 GPU_CAP 被"保留"下来 → 矿工照收 --gpu-lcore 2850, 上限纹丝不动。
        // 唯一例外: 单卡覆盖里**含逗号**的是逐卡明细(每张卡不同值), 那种才保留不动。
        let blank = |s: &str| s.trim().is_empty();
        let follow = |field: &str, per: &mut String| {
            if blank(field) {
                per.clear();
            } else if !per.contains(',') {
                // 单值或空 → 跟随主面板, 否则用户刚填的值会被旧的单值盖掉
                *per = field.trim().to_string();
            }
        };
        follow(&self.e_core, &mut oc_gc);
        follow(&self.e_mem, &mut oc_gm);
        follow(&self.e_power, &mut oc_gp);
        follow(&self.e_cap, &mut oc_gcap);
        let res = {
            let mut core = self.core.lock().unwrap_or_else(|e| e.into_inner());
            core.queue_oc(
                &key,
                &self.e_core,
                &self.e_mem,
                &self.e_power,
                &oc_gc,
                &oc_gm,
                &oc_gp,
                "offset",
                "",
                "",
                &self.e_cap,
                &oc_gcap,
            )
        };
        if let Err(e) = res {
            self.info("参数错误", &e);
            return;
        }
        self.log(&format!(
            "已下发超频指令 → {name} (写入 conf·持久化, 重启不丢；约 5s 内生效；SRB 矿工偏移需等约 25s 才落到频率上)"
        ));
    }

    /// 应用改名 (对应 _apply_rename)。
    pub fn act_apply_rename(&mut self) {
        let Some(key) = self.selected_key() else {
            self.info("提示", "请先在矿机列表中选择一台");
            return;
        };
        let name = self.e_name.trim().to_string();
        let res = {
            let mut core = self.core.lock().unwrap_or_else(|e| e.into_inner());
            core.queue_rename(&key, &name, self.rn_host, self.rn_worker)
        };
        if let Err(e) = res {
            self.info("参数错误", &e);
            return;
        }
        let mut what = vec!["A 显示名"];
        if self.rn_host {
            what.push("B 主机名");
        }
        if self.rn_worker {
            what.push("C 矿池worker名");
        }
        self.log(&format!(
            "已下发改名 → {name} (改: {}; 约 5s 内生效)",
            what.join(" + ")
        ));
        self.e_name.clear();
    }

    pub fn act_open_logs(&mut self) {
        let dir = {
            let core = self.core.lock().unwrap_or_else(|e| e.into_inner());
            core.log_dir.clone()
        };
        util::open_folder(&dir);
    }

    // ---- 确认框动作执行 ----
    fn do_confirm(&mut self, action: ConfirmAction) {
        match action {
            ConfirmAction::Info => {}
            ConfirmAction::Reboot { key } => {
                let name = self
                    .rows
                    .iter()
                    .find(|r| r.get("key").and_then(|v| v.as_str()) == Some(key.as_str()))
                    .map(|r| vstr(r, "name"))
                    .unwrap_or_else(|| key.clone());
                {
                    let mut core = self.core.lock().unwrap_or_else(|e| e.into_inner());
                    let _ = core.queue_reboot(&key, 3);
                }
                self.log(&format!("已下发重启指令 → {name} (矿机将在几秒内重启)"));
            }
            ConfirmAction::ShutdownOffline { key, name } => {
                self.confirm_shutdown_main(key, name);
                return; // 替换为下一层确认框
            }
            ConfirmAction::Shutdown { key, name } => {
                {
                    let mut core = self.core.lock().unwrap_or_else(|e| e.into_inner());
                    let _ = core.queue_shutdown(&key, 5);
                }
                self.log(&format!(
                    "已下发关机指令 → {name} (约 5 秒后 sync + 停矿工 + poweroff)"
                ));
                self.log("  → 看到状态变『离线』后, 再等约 20 秒(硬盘灯不闪), 才能拔 AC");
            }
            ConfirmAction::Remove { key } => {
                let name = self
                    .rows
                    .iter()
                    .find(|r| r.get("key").and_then(|v| v.as_str()) == Some(key.as_str()))
                    .map(|r| vstr(r, "name"))
                    .unwrap_or_else(|| key.clone());
                let ip = self
                    .rows
                    .iter()
                    .find(|r| r.get("key").and_then(|v| v.as_str()) == Some(key.as_str()))
                    .map(|r| vstr(r, "ip"))
                    .unwrap_or_else(|| "-".into());
                let gone = {
                    let mut core = self.core.lock().unwrap_or_else(|e| e.into_inner());
                    core.remove(&key, true)
                };
                if gone.is_none() {
                    self.log(&format!("没找到 {name} (可能已被删除)"));
                } else {
                    self.log(&format!("已删除 {name} ({ip})"));
                }
            }
            ConfirmAction::ClearPenalty { key } => {
                let res = {
                    let mut core = self.core.lock().unwrap_or_else(|e| e.into_inner());
                    core.queue_clear_penalty(&key, 3)
                };
                match res {
                    Ok(()) => self.info(
                        "取消降频惩罚",
                        "指令已排队，矿机下次上报时会执行（约 5 秒内）。\n执行后会重启矿工，算力短暂中断属正常。",
                    ),
                    Err(e) => self.info("取消降频惩罚", &e),
                }
            }
            ConfirmAction::ResetBaseline => {
                crate::energy::reset_baseline();
                self.bill_ts = 0.0;
            }
            ConfirmAction::PowerLimitApply => {
                if let Some(pl) = self.pl_apply.take() {
                    let res = {
                        let mut core = self.core.lock().unwrap_or_else(|e| e.into_inner());
                        core.queue_oc(
                            &pl.key,
                            &pl.oc_core,
                            &pl.oc_mem,
                            &pl.oc_power,
                            &pl.oc_gpu_core,
                            &pl.oc_gpu_mem,
                            &pl.gpu_power,
                            &pl.oc_core_mode,
                            &pl.oc_mem_mode,
                            &pl.power_mode,
                            "",
                            "",
                        )
                    };
                    match res {
                        Ok(()) => {
                            self.dlg_power_limit_open = false;
                            self.info(
                                "功耗限制",
                                "指令已排队，矿机下次上报时执行（约 5 秒内）。\n执行后会自动观察 60 秒，异常则回滚。",
                            );
                        }
                        Err(e) => self.info("功耗限制", &e),
                    }
                }
            }
        }
    }
}

// ---------------------------------------------------------------- 列偏好

fn load_col_prefs() -> Vec<bool> {
    let all: Vec<String> = COLS.iter().map(|(id, _, _)| id.to_string()).collect();
    let v: Value = crate::config::load_json_or(&crate::config::cols_path(), Value::Null);
    if let Some(arr) = v.as_array() {
        let on: Vec<String> = arr
            .iter()
            .filter_map(|x| x.as_str().map(String::from))
            .filter(|c| all.contains(c))
            .collect();
        if !on.is_empty() {
            return all.iter().map(|c| on.contains(c)).collect();
        }
    }
    vec![true; 16]
}

fn save_col_prefs(cols_on: &[bool]) {
    let ids: Vec<String> = COLS
        .iter()
        .enumerate()
        .filter(|(i, _)| cols_on.get(*i).copied().unwrap_or(true))
        .map(|(_, (id, _, _))| id.to_string())
        .collect();
    let mut ids = ids;
    ids.sort(); // 与 Python 版一致: sorted(_cols_on)
    let _ = crate::config::save_json_atomic(
        &crate::config::cols_path(),
        &Value::Array(ids.into_iter().map(Value::String).collect()),
    );
}

// ---------------------------------------------------------------- 表格与面板 (续)

impl eframe::App for MonitorApp {
    fn update(&mut self, ctx: &Context, _frame: &mut eframe::Frame) {
        self.refresh();
        let pal = self.pal;

        // ---- 页眉 ----
        egui::TopBottomPanel::top("header").show(ctx, |ui| {
            ui.horizontal(|ui| {
                ui.add_space(6.0);
                ui.label(RichText::new("局域网矿机监控").strong().size(20.0).color(pal.label));
                ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                    // 主题切换 (Python 版跟随系统; egui 版给个手动开关)
                    if ui
                        .button(if self.dark { "☀" } else { "🌙" })
                        .on_hover_text("切换深浅色 (默认跟随系统)")
                        .clicked()
                    {
                        self.dark = !self.dark;
                        self.pal = if self.dark { DARK } else { LIGHT };
                        apply_visuals(ctx, &self.pal);
                    }
                    ui.checkbox(&mut self.auto_restart, RichText::new("自动重启僵死矿工").size(12.0))
                        .on_hover_text("Python 版此开关的触发已禁用 (防误触), 此处保持一致");
                    ui.label(RichText::new(&self.status_msg).color(pal.secondary).size(12.0));
                    // Apple 胶囊 (对应 at.pill: control 底 + 圆角 + 10pt 次色)
                    egui::Frame::default()
                        .fill(pal.control)
                        .rounding(egui::Rounding::same(9.0))
                        .inner_margin(egui::Margin::symmetric(9.0, 2.0))
                        .show(ui, |ui| {
                            ui.label(
                                RichText::new(format!("0.0.0.0:{}", self.port))
                                    .size(13.3)
                                    .color(pal.secondary),
                            );
                        });
                    ui.label(RichText::new("收集端监听 · 矿机代理地址填这个").color(pal.tertiary).size(12.0));
                });
            });
        });

        // ---- 主体 ----
        egui::CentralPanel::default().show(ctx, |ui| {
            // (2026-12-22 拆掉页面级 ScrollArea: 矿机列表/GPU 明细的 body 滚到底后,
            // 滚轮残余会被页面接走 → 整页滚 → GPU 明细跟着位移 ("一滚动就全滚动")。
            // 现在矿机/GPU/日志各自内滚, body 到底后残余无处可去(丢弃), 三者互不牵连。
            // 内容高于窗口时底部裁切 —— 靠缩小日志面板补偿。)
            {
                ui.add_space(4.0);
                // == 统计卡 ==
                ui.horizontal(|ui| {
                    ui.add_space(10.0);
                    stat_card(ui, pal, "矿机", &self.count_text, &self.count_sub, pal.label);
                    stat_card(ui, pal, "总算力", &self.total_text, &self.total_sub, self.total_color);
                    stat_card(ui, pal, "矿池算力", &self.pool_text, &self.pool_sub, self.pool_color);
                    stat_card(ui, pal, "过时份额", &self.share_text, "近 1h / 24h", self.share_color);
                });
                ui.add_space(8.0);
                // == 工具栏 ==
                self.toolbar(ui);
                // == 告警横幅 ==
                if !self.alert_text.is_empty() {
                    ui.add_space(4.0);
                    egui::Frame::default()
                        .fill(pal.danger_bg)
                        .inner_margin(egui::Margin::symmetric(10.0, 4.0))
                        .rounding(egui::Rounding::same(4.0))
                        .show(ui, |ui| {
                            ui.label(
                                RichText::new(&self.alert_text).strong().color(pal.danger_on_bg),
                            );
                        });
                }
                ui.add_space(6.0);
                // == 矿机列表 ==
                section_header(ui, pal, "矿机列表");
                // push_id 隔离: Table::body 内部 ScrollArea 用 父ui.make_persistent_id("scroll_area")
                // 生成 id 且没设 id_source —— 两表 body ScrollArea 撞 id 共享 offset state,
                // 表现为滚轮互换 (滚矿机列表却滚 GPU 明细)。push_id 让父 ui 不同 → id 不同。
                ui.push_id("fleet_tbl", |ui| self.fleet_table(ui));
                // == 电费汇总行 ==
                if !self.bill_text.is_empty() {
                    ui.label(RichText::new(&self.bill_text).color(pal.mint).size(12.0));
                }
                // == 区间统计条 ==
                self.range_bar(ui);
                ui.add_space(6.0);
                // == GPU 明细 ==
                section_header(ui, pal, "GPU 明细");
                ui.push_id("gpu_tbl", |ui| self.gpu_table(ui));
                ui.label(RichText::new(&self.hist_hint).color(pal.ok).size(12.0));
                ui.label(RichText::new(&self.lat_hint).color(pal.info).size(12.0));
                ui.label(RichText::new(&self.gpu_hint).color(pal.tertiary).size(12.0));
                ui.add_space(6.0);
                // == 底部面板 (远程超频 + 改名 + 日志) 装进自己的 ScrollArea ==
                // 矿机/GPU 表在上方各自内滚, 滚轮不链到这里; 这里内容超出剩余空间时
                // 自己滚 —— 底部不再被裁死, 也不用恢复整页 ScrollArea (那样会链级抢滚轮)。
                egui::ScrollArea::vertical().show(ui, |ui| {
                // == 远程超频 ==
                section_header(ui, pal, "远程超频");
                self.oc_panel(ui);
                ui.add_space(6.0);
                // == 底部: 改名(左) + 日志(右) ==
                ui.horizontal(|ui| {
                    ui.set_width(ui.available_width());
                    ui.columns(2, |cols| {
                        // 左列: 远程改名
                        cols[0].vertical(|ui| {
                            section_header(ui, pal, "远程改名");
                            self.rename_panel(ui);
                        });
                        // 右列: 矿工日志 —— 高度可鼠标拖拽调节。
                        // 原来写死 max_height(140.0) 且没有手柄, 日志一多只能滚动看,
                        // 「那块地方太小」就是这么来的。egui::Resize 给一条拖拽边,
                        // 尺寸按 id 记住(同一会话内跨面板切换保留)。
                        cols[1].vertical(|ui| {
                            section_header(ui, pal, "矿工日志 (自动存到本机 logs\\ 目录)");
                            egui::Resize::default()
                                .id(egui::Id::new("miner_log_h"))
                                .default_height(320.0)
                                .min_height(120.0)
                                .max_height(1400.0)
                                .show(ui, |ui| {
                                    egui::Frame::default()
                                        .fill(pal.text_area)
                                        .stroke(egui::Stroke::new(1.0, pal.border))
                                        .rounding(egui::Rounding::same(4.0))
                                        .show(ui, |ui| {
                                            // 跟着 Resize 给的高度走, 别再用固定值
                                            let h = (ui.available_height() - 10.0).max(60.0);
                                            egui::ScrollArea::vertical()
                                                .stick_to_bottom(true)
                                                .max_height(h)
                                                .show(ui, |ui| {
                                                    ui.add(
                                                        egui::Label::new(
                                                            RichText::new(&self.miner_log).monospace(),
                                                        )
                                                        .wrap(),
                                                    );
                                                });
                                        });
                                });
                        });
                    });
                });
                });
                ui.add_space(8.0);
            }
        });

        // ---- 对话框 ----
        self.dialogs(ctx);
        // ---- 确认框 ----
        self.confirm_window(ctx);
        // ---- 右键列菜单 (矿机列表上右键弹出, 最后渲染保证盖在最上层) ----
        self.col_menu(ctx);

        ctx.request_repaint_after(std::time::Duration::from_millis(500));
    }
}

fn stat_card(ui: &mut egui::Ui, pal: Pal, title: &str, value: &str, sub: &str, vcolor: Color32) {
    egui::Frame::default()
        .fill(pal.card)
        .stroke(egui::Stroke::new(1.0, pal.border))
        .rounding(egui::Rounding::same(14.0))
        .inner_margin(egui::Margin::symmetric(14.0, 8.0))
        .show(ui, |ui| {
            ui.set_min_width(210.0);
            ui.label(RichText::new(title).color(pal.secondary).size(12.0));
            ui.label(RichText::new(value).strong().size(17.3).color(vcolor));
            ui.label(RichText::new(sub).color(pal.tertiary).size(12.0));
        });
}

fn section_header(ui: &mut egui::Ui, pal: Pal, title: &str) {
    ui.add_space(2.0);
    ui.label(RichText::new(title).strong().size(12.0).color(pal.secondary));
    ui.add_space(2.0);
}

// ---------------------------------------------------------------- 表格与面板 (续)

impl MonitorApp {
    /// 工具栏 13 键 + 列勾选菜单 (顺序照抄 _build)。
    fn toolbar(&mut self, ui: &mut egui::Ui) {
        let pal = self.pal;
        ui.horizontal_wrapped(|ui| {
            ui.add_space(6.0);
            if ui.button("打开日志文件夹").clicked() {
                self.act_open_logs();
            }
            if ui.button("崩溃现场").clicked() {
                crate::gui_dialogs::open_crash(self);
            }
            if ui.button("用电统计").clicked() {
                crate::gui_dialogs::open_energy(self);
            }
            if ui.button("电费设置").clicked() {
                crate::gui_dialogs::open_bill(self);
            }
            if ui.button("功率拓扑").clicked() {
                crate::gui_dialogs::open_powermap(self);
            }
            if ui.button("算力单位").clicked() {
                crate::gui_dialogs::open_units(self);
            }
            if ui.button("日志体检").clicked() {
                crate::gui_dialogs::open_health(self);
            }
            if ui.button("单卡超频").clicked() {
                crate::gui_dialogs::open_gpu_oc(self);
            }
            if ui.button("功耗限制").clicked() {
                crate::gui_dialogs::open_power_limit(self);
            }
            // 破坏性 = 中性底 + 红字 (HIG), 不用红色实心
            let danger_btn = |text: &str| {
                egui::Button::new(RichText::new(text).color(pal.danger))
                    .fill(pal.control)
                    .stroke(egui::Stroke::NONE)
            };
            if ui.add(danger_btn("删除机器")).clicked() {
                self.act_remove();
            }
            if ui.add(danger_btn("关机(断电前)")).clicked() {
                self.act_shutdown();
            }
            if ui.button("重启矿机").clicked() {
                self.act_reboot();
            }
            if ui.button("取消降频惩罚").clicked() {
                self.act_clear_penalty();
            }
            ui.separator();
            // 列显示选择 (存 cols.json, 重启不丢)
            ui.menu_button("列", |ui| {
                for (i, (_, title, _)) in COLS.iter().enumerate() {
                    let mut on = self.cols_on.get(i).copied().unwrap_or(true);
                    if ui.checkbox(&mut on, *title).changed() {
                        if let Some(slot) = self.cols_on.get_mut(i) {
                            *slot = on;
                        }
                        let snapshot = self.cols_on.clone();
                        save_col_prefs(&snapshot);
                    }
                }
                ui.separator();
                if ui.button("全部显示").clicked() {
                    self.cols_on = vec![true; COLS.len()];
                    let snapshot = self.cols_on.clone();
                    save_col_prefs(&snapshot);
                    ui.close_menu();
                }
            });
        });
    }

    /// 矿机列表 (16 列, 列宽/文案/着色照抄 _tick)。
    fn fleet_table(&mut self, ui: &mut egui::Ui) {
        let pal = self.pal;
        let cols_on = self.cols_on.clone();
        let rows = self.rows.clone();
        let selected = self.selected.clone();
        let mut clicked_key: Option<String> = None;
        // 右键检测区 = 本表格整块矩形 (Frame 前后记边界)
        let area_x0 = ui.min_rect().min.x;
        let area_y0 = ui.min_rect().max.y;
        egui::Frame::default()
            .fill(pal.card)
            .stroke(egui::Stroke::new(1.0, pal.border))
            .rounding(egui::Rounding::same(4.0))
            .inner_margin(egui::Margin::same(2.0))
            .show(ui, |ui| {
                let vis: Vec<usize> = COLS
                            .iter()
                            .enumerate()
                            .filter(|(i, _)| cols_on.get(*i).copied().unwrap_or(true))
                            .map(|(i, _)| i)
                            .collect();
                        // 列宽合计(含列间距)超可视宽时按比例缩 (Python 版铁律: 列宽合计
                        // 必须 ≤ 可视宽, 否则最右列被挤出可视区)。注意两件事:
                        // ① TableBuilder 排布时列与列之间有 item_spacing (默认 8px),
                        //   必须算进总宽; ② 非浮动滚动条还要占 bar 宽, 再留 24px 余量。
                        // 用户手动拖过列宽后 TableState 接管, 缩放只影响默认宽。
                        let spacing_x = ui.spacing().item_spacing.x;
                        let gaps_w = (vis.len().saturating_sub(1)) as f32 * spacing_x;
                        let sum_w: f32 = vis.iter().map(|&i| COLS[i].2).sum();
                        let total_w = sum_w + gaps_w;
                        let avail_w = (ui.available_width() - 24.0).max(200.0);
                        let k = if total_w > avail_w && avail_w > 1.0 {
                            avail_w / total_w
                        } else {
                            1.0
                        };
                        // 表内置 body 滚动 (2026-12-20 冻结标题行): header() 渲染在 body
                        // 滚动区之外 → 恒固定顶部 (WPS「冻结标题行」效果), body 内部滚;
                        // max_scroll_height = 172 - 24(表头) = body 视口高; 整表仍 172。
                        // rows() 的 skip_space 预分配让 body ScrollArea content_size 正确
                        // (虚拟化照旧)。drag_to_scroll(false): 防拖滚与列宽拖拽抢手势。
                        let mut tb = TableBuilder::new(ui)
                            .id_source("fleet")
                            .resizable(true)
                            .max_scroll_height(148.0)
                            // min_scrolled_height 默认 200: body 被垫到 ≥200, 压过
                            // max_scroll_height (实测 60/148 都得 ~224 body, 内部余量只剩
                            // ~56 → 滚 1-2 格就链给整页 = "一滚动就全滚动")。设 0 解除下限,
                            // max_scroll_height 真正生效 → body ~148, 余量 ~130。
                            .min_scrolled_height(0.0)
                            .drag_to_scroll(false)
                            .cell_layout(egui::Layout::left_to_right(egui::Align::Center));
                        for &i in &vis {
                            // clip(true) 关键: 否则 egui_extras 会把列撑大到内容宽
                            // (table.rs "Unless we clip we don't want to shrink below
                            // the size that was actually used") —— 超频列的长字符串
                            // 曾把列撑到 460px 挤掉右侧列。clip 后列宽=设定值, 内容
                            // 超宽被裁 (与 Python Treeview 行为一致), 且不影响拖动。
                            tb = tb.column(Column::initial(COLS[i].2 * k).at_least(30.0).clip(true));
                        }
                        tb.header(24.0, |mut header| {
                            for &i in &vis {
                                    header.col(|ui| {
                                        ui.strong(COLS[i].1);
                                    });
                                }
                            })
                            .body(|mut body| {
                                // 25.0 + item_spacing(3) = 28px 行距, 对齐 Python rowheight=28。
                                body.rows(25.0, rows.len(), |mut row| {
                                    let r = &rows[row.index()];
                                    let key = r
                                        .get("key")
                                        .and_then(|v| v.as_str())
                                        .unwrap_or("")
                                        .to_string();
                                    let (vals, tag) = fleet_cells(r);
                                    let (row_bg, row_fg) = tag_colors(&tag, &pal);
                                    let is_sel = selected.as_deref() == Some(key.as_str());
                                    for &i in &vis {
                                        row.col(|ui| {
                                            if i == 0 {
                                                // 矿机名 = 选择控件
                                                let text = RichText::new(&vals[0])
                                                    .color(row_fg.unwrap_or(pal.label));
                                                let resp = ui.selectable_label(is_sel, text);
                                                if resp.clicked() {
                                                    clicked_key = Some(key.clone());
                                                }
                                            } else {
                                                cell(ui, &vals[i], row_fg, row_bg);
                                            }
                                        });
                                    }
                                });
                            });
            });
        // 表格上右键 → 列显隐菜单 (对应 Python 版 <Button-3> _col_menu)
        let area = egui::Rect::from_min_max(
            egui::pos2(area_x0, area_y0),
            egui::pos2(ui.min_rect().max.x, ui.min_rect().max.y),
        );
        if ui.rect_contains_pointer(area) && ui.input(|i| i.pointer.secondary_clicked()) {
            if let Some(p) = ui.input(|i| i.pointer.latest_pos()) {
                self.col_menu_pos = p;
                self.col_menu_open = true;
            }
        }
        if let Some(k) = clicked_key {
            self.selected = Some(k);
            self.refill_oc_fields();
        }
    }

    /// 区间统计条 (对应 _build 的 bar + _query_range/_range_preset)。
    fn range_bar(&mut self, ui: &mut egui::Ui) {
        let pal = self.pal;
        ui.horizontal(|ui| {
            ui.add_space(2.0);
            ui.label(RichText::new("统计区间").color(pal.secondary).size(12.0));
            ui.add(
                egui::TextEdit::singleline(&mut self.rng_from)
                    .desired_width(88.0)
                    .hint_text("2026-12-13"),
            );
            ui.label(RichText::new("→").color(pal.tertiary));
            ui.add(
                egui::TextEdit::singleline(&mut self.rng_to)
                    .desired_width(88.0)
                    .hint_text("2026-12-18"),
            );
            if ui.button("查询").clicked() {
                self.query_range();
            }
            if ui.button("近7天").clicked() {
                self.range_preset(7);
            }
            if ui.button("本月").clicked() {
                self.range_preset(0);
            }
            if ui.button("上月").clicked() {
                self.range_preset(-1);
            }
            ui.label(RichText::new(&self.range_result).color(pal.secondary).size(12.0));
        });
    }

    /// 区间预设 (对应 _range_preset)。
    fn range_preset(&mut self, days: i64) {
        let y = chrono::Local::now().date_naive() - chrono::Duration::days(1);
        let (a, b) = if days == 7 {
            (y - chrono::Duration::days(6), y)
        } else if days == 0 {
            (month_first(y), y)
        } else {
            let first = month_first(y);
            let b = first - chrono::Duration::days(1);
            let a = month_first(b);
            (a, b)
        };
        self.rng_from = a.to_string();
        self.rng_to = b.to_string();
        self.query_range();
    }

    /// GPU 明细表 (14 列 + 空状态提示)。
    fn gpu_table(&mut self, ui: &mut egui::Ui) {
        let pal = self.pal;
        let gpu_rows = self.gpu_rows.clone();
        let selected_row = self.selected_row.clone();
        egui::Frame::default()
            .fill(pal.card)
            .stroke(egui::Stroke::new(1.0, pal.border))
            .rounding(egui::Rounding::same(4.0))
            .inner_margin(egui::Margin::same(2.0))
            .show(ui, |ui| {
                if gpu_rows.is_empty() {
                    ui.add_space(26.0);
                    ui.horizontal(|ui| {
                        ui.add_space(ui.available_width() * 0.32);
                        ui.label(
                            RichText::new("选择上方矿机 → 查看逐卡明细")
                                .color(pal.tertiary)
                                .size(13.3),
                        );
                    });
                    ui.add_space(26.0);
                    return;
                }
                // 同矿机列表: 表内置 body 滚动, 表头冻结 (max_scroll_height = 220-24)。
                let spacing_x = ui.spacing().item_spacing.x;
                let gaps_w = (GCOLS.len().saturating_sub(1)) as f32 * spacing_x;
                let sum_w: f32 = GCOLS.iter().map(|(_, _, w)| *w).sum();
                let total_w = sum_w + gaps_w;
                let avail_w = (ui.available_width() - 24.0).max(200.0);
                let k = if total_w > avail_w && avail_w > 1.0 {
                    avail_w / total_w
                } else {
                    1.0
                };
                let mut tb = TableBuilder::new(ui)
                    .id_source("gpu")
                    .resizable(true)
                    .max_scroll_height(196.0)
                    .min_scrolled_height(0.0) // 同矿机列表: 解除 200 默认下限, 让 max 生效
                    .drag_to_scroll(false)
                    .cell_layout(egui::Layout::left_to_right(egui::Align::Center));
                for &(_, _, w) in GCOLS.iter() {
                    tb = tb.column(Column::initial(w * k).at_least(30.0).clip(true));
                }
                tb.header(24.0, |mut header| {
                        for (_, t, _) in GCOLS.iter() {
                            header.col(|ui| {
                                ui.strong(*t);
                            });
                        }
                    })
                    .body(|mut body| {
                        body.rows(25.0, gpu_rows.len(), |mut row| {
                            let g = &gpu_rows[row.index()];
                            let cells = gpu_row_cells(g, selected_row.as_ref());
                            for c in cells.iter() {
                                row.col(|ui| {
                                    cell(ui, c, None, None);
                                });
                            }
                        });
                    });
            });
    }

    /// 远程超频面板 (对应 _build 的 f3 + _apply_oc)。
    fn oc_panel(&mut self, ui: &mut egui::Ui) {
        let pal = self.pal;
        egui::Frame::default()
            .fill(pal.card)
            .stroke(egui::Stroke::new(1.0, pal.border))
            .rounding(egui::Rounding::same(4.0))
            .inner_margin(egui::Margin::symmetric(10.0, 6.0))
            .show(ui, |ui| {
                ui.horizontal_wrapped(|ui| {
                    ui.label(
                        RichText::new("调算力/超频 (对所选矿机全部 GPU 生效; 留空=不改):")
                            .color(pal.secondary)
                            .size(12.0),
                    );
                    oc_input(ui, pal, "核心偏移 MHz(+超/-降)", &mut self.e_core);
                    oc_input(ui, pal, "核心上限 MHz(可空)", &mut self.e_cap);
                    oc_input(ui, pal, "显存锁频 MHz(固定值)", &mut self.e_mem);
                    oc_input(ui, pal, "功耗上限 W", &mut self.e_power);
                    // 每屏唯一的 prominent 按钮
                    if ui
                        .add(
                            egui::Button::new(RichText::new("应用到所选矿机").strong())
                                .fill(pal.accent)
                                .stroke(egui::Stroke::NONE),
                        )
                        .clicked()
                    {
                        self.act_apply_oc();
                    }
                });
            });
    }

    /// 远程改名面板 (对应 _build 的 f3b + _apply_rename)。
    fn rename_panel(&mut self, ui: &mut egui::Ui) {
        let pal = self.pal;
        egui::Frame::default()
            .fill(pal.card)
            .stroke(egui::Stroke::new(1.0, pal.border))
            .rounding(egui::Rounding::same(4.0))
            .inner_margin(egui::Margin::symmetric(10.0, 6.0))
            .show(ui, |ui| {
                ui.horizontal_wrapped(|ui| {
                    ui.label(RichText::new("新名字").color(pal.secondary).size(12.0));
                    ui.add(
                        egui::TextEdit::singleline(&mut self.e_name).desired_width(140.0),
                    );
                    ui.checkbox(&mut self.rn_host, "B 主机名");
                    ui.checkbox(&mut self.rn_worker, "C 矿池worker");
                    if ui.button("应用改名").clicked() {
                        self.act_apply_rename();
                    }
                    ui.label(RichText::new("(A 显示名始终生效)").color(pal.tertiary).size(12.0));
                });
            });
    }

    /// 对话框分发 (gui_dialogs 实现各窗口)。
    fn dialogs(&mut self, ctx: &Context) {
        let mut open = self.dlg_health_open;
        if open {
            crate::gui_dialogs::health_window(ctx, self, &mut open);
            self.dlg_health_open = open;
        }
        open = self.dlg_crash_open;
        if open {
            crate::gui_dialogs::crash_window(ctx, self, &mut open);
            self.dlg_crash_open = open;
        }
        open = self.dlg_power_limit_open;
        if open {
            crate::gui_dialogs::power_limit_window(ctx, self, &mut open);
            self.dlg_power_limit_open = open;
        }
        open = self.dlg_gpu_oc_open;
        if open {
            crate::gui_dialogs::gpu_oc_window(ctx, self, &mut open);
            self.dlg_gpu_oc_open = open;
        }
        open = self.dlg_bill_open;
        if open {
            crate::gui_dialogs::bill_window(ctx, self, &mut open);
            self.dlg_bill_open = open;
        }
        open = self.dlg_units_open;
        if open {
            crate::gui_dialogs::units_window(ctx, self, &mut open);
            self.dlg_units_open = open;
        }
        open = self.dlg_energy_open;
        if open {
            crate::gui_dialogs::energy_window(ctx, self, &mut open);
            self.dlg_energy_open = open;
        }
        open = self.dlg_powermap_open;
        if open {
            crate::gui_dialogs::powermap_window(ctx, self, &mut open);
            self.dlg_powermap_open = open;
        }
    }

    /// 右键列菜单 (对应 Python 版 _col_menu: 逐列勾选 + 全部显示)。
    fn col_menu(&mut self, ctx: &Context) {
        if !self.col_menu_open {
            return;
        }
        let mut close = false;
        let resp = egui::Window::new("##col_menu")
            .fixed_pos(self.col_menu_pos)
            .resizable(false)
            .collapsible(false)
            .title_bar(false)
            .default_width(180.0)
            .show(ctx, |ui| {
                for (i, (_, title, _)) in COLS.iter().enumerate() {
                    let mut on = self.cols_on.get(i).copied().unwrap_or(true);
                    if ui.checkbox(&mut on, *title).changed() {
                        if let Some(slot) = self.cols_on.get_mut(i) {
                            *slot = on;
                        }
                        let snapshot = self.cols_on.clone();
                        save_col_prefs(&snapshot);
                    }
                }
                ui.separator();
                if ui.button("全部显示").clicked() {
                    self.cols_on = vec![true; COLS.len()];
                    let snapshot = self.cols_on.clone();
                    save_col_prefs(&snapshot);
                    close = true;
                }
            });
        // 菜单外点击 / 再次右键 (且不是落在表格上重新定位) → 关闭
        let ptr_now = ctx.input(|i| i.pointer.latest_pos());
        let repositioned = ptr_now == Some(self.col_menu_pos);
        let dismiss = match resp {
            Some(r) => {
                let menu_rect = r.response.rect;
                (ctx.input(|i| {
                    i.pointer.primary_clicked()
                        && !ptr_now.map_or(true, |p| menu_rect.contains(p))
                })) || (ctx.input(|i| i.pointer.secondary_clicked()) && !repositioned)
            }
            // 窗口没渲染出来 (理论上不会) → 直接关, 防止卡死在打开态
            None => true,
        };
        if close || dismiss {
            self.col_menu_open = false;
        }
    }

    /// 确认框 (通用模态; 文案由调用方给全)。
    fn confirm_window(&mut self, ctx: &Context) {
        let Some(confirm) = self.confirm.clone() else {
            return;
        };
        let mut open = true;
        let mut clicked_ok = false;
        let mut cancel = false;
        egui::Window::new(&confirm.title)
            .collapsible(false)
            .resizable(false)
            .min_width(430.0)
            .anchor(egui::Align2::CENTER_CENTER, [0.0, 0.0])
            .open(&mut open)
            .show(ctx, |ui| {
                ui.add(egui::Label::new(RichText::new(&confirm.text).size(13.0)).wrap());
                ui.add_space(10.0);
                ui.horizontal(|ui| {
                    if ui.button("确定").clicked() {
                        clicked_ok = true;
                    }
                    if !matches!(confirm.action, ConfirmAction::Info)
                        && ui.button("取消").clicked()
                    {
                        cancel = true;
                    }
                });
            });
        if cancel {
            open = false;
        }
        if !open {
            // Python 版: 取消删除后状态栏提示「已取消删除」
            if matches!(confirm.action, ConfirmAction::Remove { .. }) {
                self.status_msg = "已取消删除".into();
            }
            self.confirm = None;
        } else if clicked_ok {
            let action = confirm.action;
            self.confirm = None;
            self.do_confirm(action);
        }
    }
}

fn oc_input(ui: &mut egui::Ui, pal: Pal, label: &str, buf: &mut String) {
    ui.vertical(|ui| {
        ui.label(RichText::new(label).color(pal.secondary).size(12.0));
        ui.add(egui::TextEdit::singleline(buf).desired_width(84.0));
    });
}

/// GPU 明细一行的 14 个单元格 (照抄 _on_select 2198-2237)。
fn gpu_row_cells(g: &Value, row: Option<&Value>) -> [String; 14] {
    let mut c: [String; 14] = Default::default();
    c[0] = vdisp(g.get("index"));
    let hr = vstr(g, "hashrate");
    c[1] = if hr.is_empty() { "-".into() } else { hr };
    let gi = g.get("index").and_then(|v| v.as_i64()).unwrap_or(-1);
    let shares_obj = row.and_then(|r| r.get("shares")).filter(|v| v.is_object());
    // 份额 成/拒/失效
    let so = g.get("shares_ok");
    c[2] = if so.map(|v| !v.is_null()).unwrap_or(false) {
        let sb = vdisp(g.get("shares_bad"));
        let gs = shares_obj
            .and_then(|s| s.get("gpu_stale"))
            .and_then(|v| v.get(gi.to_string()))
            .and_then(|v| v.as_i64())
            .unwrap_or(0);
        format!("{} / {} / {}", vdisp(so), sb, gs)
    } else {
        "-".into()
    };
    // 延迟 均/峰
    c[3] = shares_obj
        .and_then(|s| s.get("gpu_lat"))
        .and_then(|v| v.get(gi.to_string()))
        .map(|ld| {
            let avg = ld.get("avg").and_then(|v| v.as_f64()).unwrap_or(0.0);
            let max = ld.get("max").and_then(|v| v.as_i64()).unwrap_or(0);
            format!("{:.0} / {}", avg, max)
        })
        .unwrap_or_else(|| "-".into());
    // PCI地址: 去掉 00000000: 前缀
    let bus = vstr(g, "bus_id").replace("00000000:", "");
    c[4] = if bus.is_empty() { "-".into() } else { bus };
    let slot = vstr(g, "slot");
    c[5] = if slot.is_empty() { "-".into() } else { slot };
    c[6] = vstr(g, "name");
    c[7] = vdisp(g.get("temp"));
    c[8] = vdisp(g.get("core_mhz"));
    // 惩罚MHz = 全局 + 本槽位
    let oc = row.and_then(|r| r.get("oc")).filter(|v| v.is_object());
    let pgv = oc
        .and_then(|o| o.get("penalty_global"))
        .and_then(|v| v.as_i64())
        .unwrap_or(0);
    let pgl: Vec<String> = oc
        .and_then(|o| o.get("penalty_gpu"))
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .split(',')
        .map(|x| x.trim().to_string())
        .collect();
    let slot_pen = if gi >= 0 && (gi as usize) < pgl.len() {
        let x = &pgl[gi as usize];
        let t = x.strip_prefix('-').unwrap_or(x);
        if !t.is_empty() && t.chars().all(|ch| ch.is_ascii_digit()) {
            x.parse::<i64>().unwrap_or(0)
        } else {
            0
        }
    } else {
        0
    };
    let eff = pgv + slot_pen;
    c[9] = if eff != 0 { format!("-{eff}") } else { "-".into() };
    c[10] = vdisp(g.get("mem_mhz"));
    c[11] = vdisp(g.get("util"));
    c[12] = vdisp(g.get("power"));
    c[13] = vdisp(g.get("fan"));
    c
}

// ---------------------------------------------------------------- 入口

pub fn run(core: SharedCore, port: u16) -> eframe::Result {
    let mut native = eframe::NativeOptions::default();
    native.viewport = egui::ViewportBuilder::default()
        .with_inner_size([1520.0, 1000.0])
        .with_min_inner_size([1180.0, 720.0])
        .with_title("局域网矿机监控");
    eframe::run_native(
        "局域网矿机监控",
        native,
        Box::new(move |cc| {
            let app = MonitorApp::new(core, port, &cc.egui_ctx);
            Ok(Box::new(app))
        }),
    )
}