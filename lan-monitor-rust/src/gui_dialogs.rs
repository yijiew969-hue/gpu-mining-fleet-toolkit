//! GUI 对话框 (对应 minermon.py 的各 _show_* 弹窗) —— 文案逐字照抄 Python 版。
//! 状态存在 MonitorApp 的 pub 字段里; 每个对话框 = open_*(构建数据) + *_window(渲染)。
use crate::gui::{Confirm, ConfirmAction, MonitorApp, PlRow};
use crate::util;
use egui::{Context, RichText};
use serde_json::Value;

fn jstr(v: &Value, key: &str) -> String {
    v.get(key).and_then(|x| x.as_str()).unwrap_or("").to_string()
}

fn jnum(v: &Value, key: &str) -> Option<f64> {
    v.get(key).and_then(|x| x.as_f64())
}

/// 显示名 (display → name → key, 与 Python 的 m.get("display") or m.get("name") or key 一致)。
fn disp_of(snap: &Value, key: &str) -> String {
    let d = jstr(snap, "display");
    if !d.is_empty() {
        return d;
    }
    let n = jstr(snap, "name");
    if !n.is_empty() {
        return n;
    }
    key.to_string()
}

fn mono_text(ui: &mut egui::Ui, text: &str, size: f32) {
    egui::ScrollArea::both().show(ui, |ui| {
        // 不设 wrap_mode → 默认不软换行, 长行走横向滚动条
        ui.add(egui::Label::new(RichText::new(text).monospace().size(size)));
    });
}

// ---------------------------------------------------------------- 日志体检

/// 对应 _show_health: 构建全文 (打开时算一次, 与 Python 一致)。
pub fn open_health(app: &mut MonitorApp) {
    let Some(key) = app.selected.clone() else {
        app.info("日志体检", "请先在列表里选中一台矿机");
        return;
    };
    let (snap, health, tail) = {
        let mut core = app.core.lock().unwrap_or_else(|e| e.into_inner());
        let snap = core.miner_snapshot_values(&key).unwrap_or(Value::Null);
        let health = core.analyze_now(&key);
        let tail = core.tail(&key, 20);
        (snap, health, tail)
    };
    let name = disp_of(&snap, &key);
    app.health_title = format!("日志体检 — {name}");
    let ip = jstr(&snap, "ip");
    let ip = if ip.is_empty() { key.as_str() } else { &ip };
    let mut lines: Vec<String> = Vec::new();
    let mut put = |s: String| lines.push(s);
    put(format!("矿机: {name}   ({ip})"));
    let gen = health.as_ref().map(|h| h.generated_at).unwrap_or(0.0);
    put(format!("体检时间: {}", util::full_ts(Some(gen))));
    let (icon, title) = match health.as_ref() {
        Some(h) => {
            let ic = match h.level.as_str() {
                "good" => "✅",
                "warn" => "⚠",
                "bad" => "⛔",
                _ => "—",
            };
            (ic, h.title.clone())
        }
        None => ("—", "?".to_string()),
    };
    put(format!("结论: {icon} {title}"));
    put("=".repeat(60));
    let pool_notes: Vec<String> = health
        .as_ref()
        .map(|h| h.pool.clone())
        .unwrap_or_default();
    if !pool_notes.is_empty() {
        put(String::new());
        put("  ⚠ 算力对不上 (仅提示, 不计入体检结论):".into());
        for x in &pool_notes {
            put(format!("     · {x}"));
        }
    }
    let reasons: Vec<String> = health
        .as_ref()
        .map(|h| h.reasons.clone())
        .unwrap_or_default();
    if reasons.is_empty() {
        put(String::new());
        put("  ✅ 未发现任何异常征兆:".into());
        put("     · 内核日志无 Xid / 掉卡 / MCE / 过热".into());
        put("     · 算力正常, 温度在安全范围".into());
        put("     · 驱动与矿工运行正常".into());
    } else {
        put(String::new());
        put(format!("  发现 {} 条值得注意的情况:", reasons.len()));
        for x in &reasons {
            put(format!("     · {x}"));
        }
    }
    put(String::new());
    put("-".repeat(60));
    // PCIe 链路明细
    let links = snap.get("links").and_then(|v| v.as_array()).cloned().unwrap_or_default();
    if !links.is_empty() {
        put(String::new());
        put("PCIe 链路明细 (掉卡前通常先在这里出问题):".into());
        put("   BDF            速率              宽度   AER 可纠错".into());
        let mut sorted: Vec<&Value> = links.iter().collect();
        sorted.sort_by_key(|x| jstr(x, "bdf"));
        for x in sorted {
            let aer = x.get("aer").filter(|v| v.is_object());
            let mut kvs: Vec<(String, i64)> = Vec::new();
            if let Some(a) = aer {
                if let Some(obj) = a.as_object() {
                    for (k, v) in obj {
                        if let Some(iv) = v.as_i64() {
                            kvs.push((k.clone(), iv));
                        }
                    }
                }
            }
            kvs.sort_by(|a, b| a.0.cmp(&b.0));
            let atxt = if kvs.is_empty() {
                "—".to_string()
            } else {
                kvs.iter()
                    .map(|(k, v)| format!("{k}={v}"))
                    .collect::<Vec<_>>()
                    .join(", ")
            };
            let bdf = jstr(x, "bdf");
            let speed = {
                let s = jstr(x, "speed");
                if s.is_empty() { "?".into() } else { s }
            };
            let width = {
                let s = jstr(x, "width");
                if s.is_empty() { "?".into() } else { s }
            };
            put(format!(
                "   {:<14} {:<17} x{:<4} {}",
                bdf.chars().take(14).collect::<String>(),
                speed.chars().take(17).collect::<String>(),
                width.chars().take(4).collect::<String>(),
                atxt
            ));
        }
    } else {
        put(String::new());
        put("PCIe 链路明细: 该矿机的代理还是旧版 (未上报链路数据)".into());
    }
    // 当前遥测
    put("当前遥测:".into());
    let hs = snap.get("hashrate_hs").and_then(|v| v.as_f64());
    let miner_s = jstr(&snap, "miner");
    let hs_str = jstr(&snap, "hashrate_str");
    let disp = util::fmt_hs_for(hs, &miner_s, &hs_str);
    put(format!(
        "   算力    : {}",
        if disp.is_empty() { "-".into() } else { disp }
    ));
    let gpus = snap.get("gpus").and_then(|v| v.as_array()).map(|a| a.len()).unwrap_or(0);
    put(format!("   卡数    : {gpus}"));
    let cpu_temp = jnum(&snap, "cpu_temp");
    put(format!(
        "   CPU温度 : {}",
        cpu_temp
            .map(crate::gui::py_float)
            .unwrap_or_else(|| "-".into())
    ));
    let mut cpv = jnum(&snap, "cpu_pct");
    if cpv.is_none() {
        cpv = snap.get("driver").and_then(|d| d.get("cpu_pct")).and_then(|v| v.as_f64());
    }
    let mut cpt = snap.get("cpu_threads").and_then(|v| v.as_i64());
    if cpt.is_none() {
        cpt = snap
            .get("driver")
            .and_then(|d| d.get("cpu_threads"))
            .and_then(|v| v.as_i64());
    }
    let cp_s = match cpv {
        Some(v) => {
            let th = cpt.map(|t| format!(" ({t} 线程)")).unwrap_or_default();
            format!("{:.1}%{th}", v)
        }
        None => "- (矿机 agent 未上报)".into(),
    };
    put(format!("   CPU占用 : {cp_s}"));
    let (mu, mt) = (jnum(&snap, "mem_used_mb"), jnum(&snap, "mem_total_mb"));
    let mem_s = match (mu, mt) {
        (Some(u), Some(t)) if u != 0.0 && t != 0.0 => {
            format!("{}/{} MB", u as i64, t as i64)
        }
        _ => "-".into(),
    };
    put(format!("   内存    : {mem_s}"));
    let oc = snap.get("oc").cloned().unwrap_or(Value::Null);
    let _cm = {
        let s = jstr(&oc, "core_mode");
        let s = if s.is_empty() { "offset" } else { &s };
        s.to_lowercase()
    };
    let _mm = {
        let s = jstr(&oc, "mem_mode");
        let s = if s.is_empty() { "lock" } else { &s };
        s.to_lowercase()
    };
    let core_s = jstr(&oc, "core");
    let core_s = if core_s.is_empty() { "-".into() } else { core_s };
    let mem_oc = jstr(&oc, "mem");
    let mem_oc = if mem_oc.is_empty() { "-".into() } else { mem_oc };
    let power_oc = jstr(&oc, "power");
    let power_oc = if power_oc.is_empty() { "-".into() } else { power_oc };
    let source = jstr(&oc, "source");
    let source = if source.is_empty() { "-".into() } else { source };
    // 上限(cap) 单独显示: 定频模式下 core 本身就是天花板, 不重复显示
    let cap_oc = jstr(&oc, "cap");
    let cap_s = if cap_oc.is_empty() || _cm == "fixed" {
        String::new()
    } else {
        format!(" 上限{}", cap_oc)
    };
    put(format!(
        "   当前超频: 核{}{}{} 显{}{} 功{}  [{source}]",
        core_s,
        if _cm == "fixed" { "(定频)" } else { "(偏移)" },
        cap_s,
        mem_oc,
        if _mm == "lock" { "(锁频)" } else { "" },
        power_oc,
    ));
    let mv = snap.get("miner_version").cloned().unwrap_or(Value::Null);
    let mv_s = format!("{} {}", jstr(&mv, "name"), jstr(&mv, "version"))
        .trim()
        .to_string();
    put(format!(
        "   挖矿软件: {}",
        if mv_s.is_empty() { "-".into() } else { mv_s }
    ));
    let alerts = snap.get("alerts").and_then(|v| v.as_array()).cloned().unwrap_or_default();
    put(format!("   内核告警: {} 条", alerts.len()));
    for a in alerts.iter().rev().take(8).rev() {
        let t = a.get("ts").and_then(|v| v.as_f64()).or_else(|| a.get("seen_ts").and_then(|v| v.as_f64()));
        let ts_s = match t {
            Some(t) if t != 0.0 => util::hhmmss(Some(t)),
            _ => "--:--:--".into(),
        };
        put(format!(
            "      {}  [{}] {}",
            ts_s,
            jstr(a, "level"),
            jstr(a, "kind")
        ));
    }
    put(String::new());
    put("最近日志 (尾部 20 行):".into());
    let tail_lines: Vec<&str> = tail.lines().collect();
    for ln in tail_lines.iter().rev().take(20).rev() {
        let s: String = ln.chars().take(150).collect();
        put(format!("   {s}"));
    }
    app.health_lines = lines;
    app.dlg_health_open = true;
}

pub fn health_window(ctx: &Context, app: &mut MonitorApp, open: &mut bool) {
    let title = app.health_title.clone();
    egui::Window::new(title)
        .open(open)
        .default_size([760.0, 460.0])
        .show(ctx, |ui| {
            mono_text(ui, &app.health_lines.join("\n"), 13.3);
        });
}

// ---------------------------------------------------------------- 崩溃现场

/// 对应 _show_crash。
pub fn open_crash(app: &mut MonitorApp) {
    let Some(key) = app.selected.clone() else {
        app.info("崩溃现场", "请先在列表里选中一台矿机");
        return;
    };
    let snap = {
        let core = app.core.lock().unwrap_or_else(|e| e.into_inner());
        core.miner_snapshot_values(&key).unwrap_or(Value::Null)
    };
    let name = disp_of(&snap, &key);
    app.crash_title = format!("崩溃现场 — {name}");
    let mut lines: Vec<String> = Vec::new();
    let mut put = |s: String| lines.push(s);
    put("=== 硬件告警 (Xid / MCE / 掉卡 / 过热) ===".into());
    let alerts = snap.get("alerts").and_then(|v| v.as_array()).cloned().unwrap_or_default();
    if alerts.is_empty() {
        put("  (无 — 这台没有硬件级报错)".into());
    }
    for a in alerts.iter().rev().take(40).rev() {
        let lvl = if jstr(a, "level") == "fatal" { "⛔" } else { "⚠" };
        let t = a.get("ts").and_then(|v| v.as_f64()).or_else(|| a.get("seen_ts").and_then(|v| v.as_f64()));
        let ts_s = match t {
            Some(t) if t != 0.0 => util::hhmmss(Some(t)),
            _ => "--:--:--".into(),
        };
        let kind: String = jstr(a, "kind").chars().take(22).collect();
        let kind = format!("{kind:<22}");
        put(format!("  {lvl} {ts_s} {kind} {}", jstr(a, "line")));
    }
    put(String::new());
    put("=== 最后 30 秒状态快照 (断电/死机前) ===".into());
    let snap_pts = snap.get("snapshot").and_then(|v| v.as_array()).cloned().unwrap_or_default();
    if snap_pts.is_empty() {
        put("  (还没收到状态包, 等 5 秒)".into());
    } else {
        let last = &snap_pts[snap_pts.len() - 1];
        put(format!(
            "  共 {} 个采样点; 最后一次 #{}",
            snap_pts.len(),
            vdisp_num(last.get("t"))
        ));
        put(String::new());
        put("  时间偏移 | 算力 | CPU | 每卡温度/功耗/风扇".into());
        let t0 = snap_pts[0].get("t").and_then(|v| v.as_f64()).unwrap_or(0.0);
        for s in snap_pts.iter().rev().take(30).rev() {
            let ts = s.get("t").and_then(|v| v.as_f64()).unwrap_or(0.0) - t0;
            let hr = s.get("hr").and_then(|v| v.as_f64()).unwrap_or(0.0);
            let hr_s = if hr != 0.0 {
                let f = util::fmt_hs(Some(hr));
                if f.is_empty() { "-".into() } else { f }
            } else {
                "-".into()
            };
            let cpu = s.get("cpu").and_then(|v| v.as_f64()).unwrap_or(0.0);
            let cs = if cpu != 0.0 { format!("{cpu:.0}") } else { "-".into() };
            let gs: Vec<String> = s
                .get("g")
                .and_then(|v| v.as_array())
                .map(|arr| {
                    arr.iter()
                        .map(|g| {
                            format!(
                                "#{}:{}°C/{}W/{}%",
                                vdisp_num(g.get("i")),
                                vdisp_num(g.get("t")),
                                vdisp_num(g.get("p")),
                                vdisp_num(g.get("f"))
                            )
                        })
                        .collect()
                })
                .unwrap_or_default();
            put(format!(
                "  {ts:6.1}s | {hr_s:>10} | {cs:>3} | {}",
                gs.join(" ")
            ));
        }
        put(String::new());
        put("  ★ 重点看: 温度是否冲到 80+ / 功耗是否骤降(供电不足) / 算力是否归零".into());
    }
    app.crash_lines = lines;
    app.dlg_crash_open = true;
}

fn vdisp_num(v: Option<&Value>) -> String {
    match v {
        Some(Value::Number(n)) => {
            if let Some(i) = n.as_i64() {
                i.to_string()
            } else {
                format!("{}", n.as_f64().unwrap_or(0.0))
            }
        }
        Some(Value::String(s)) => s.clone(),
        _ => "?".into(),
    }
}

pub fn crash_window(ctx: &Context, app: &mut MonitorApp, open: &mut bool) {
    let title = app.crash_title.clone();
    egui::Window::new(title)
        .open(open)
        .default_size([900.0, 600.0])
        .show(ctx, |ui| {
            mono_text(ui, &app.crash_lines.join("\n"), 12.0);
        });
}

// ---------------------------------------------------------------- 功耗限制

/// 对应 _show_power_limit: 打开时构建行数据。
pub fn open_power_limit(app: &mut MonitorApp) {
    let Some(key) = app.selected.clone() else {
        app.info("功耗限制", "请先在列表里选中一台矿机");
        return;
    };
    let snap = {
        let core = app.core.lock().unwrap_or_else(|e| e.into_inner());
        core.miner_snapshot_values(&key).unwrap_or(Value::Null)
    };
    let name = disp_of(&snap, &key);
    let pl = snap.get("power_limits").and_then(|v| v.as_array()).cloned().unwrap_or_default();
    if pl.is_empty() {
        app.info(
            "功耗限制",
            &format!(
                "{name} 的代理还没有上报功耗范围（可能是旧版 agent）。\n请先升级矿机上的 imgtool-agent。"
            ),
        );
        return;
    }
    let gpus = snap.get("gpus").and_then(|v| v.as_array()).cloned().unwrap_or_default();
    let mut rows: Vec<PlRow> = Vec::new();
    for info in &pl {
        let idx = info.get("i").and_then(|v| v.as_i64()).unwrap_or(0);
        let mut nm = String::new();
        for g in &gpus {
            if g.get("index").and_then(|v| v.as_i64()) == Some(idx) {
                nm = jstr(g, "name");
                break;
            }
        }
        // 去掉 "NVIDIA GeForce " 前缀, 否则列宽不够被截断
        let short = nm.replace("NVIDIA GeForce ", "").trim().to_string();
        let short = if short.is_empty() { nm } else { short };
        let short: String = short.chars().take(26).collect();
        let cur = info.get("cur").and_then(|v| v.as_f64());
        let input = cur.map(|c| format!("{c:.0}")).unwrap_or_default();
        rows.push(PlRow {
            idx,
            name: short,
            cur,
            lo: info.get("min").and_then(|v| v.as_f64()),
            hi: info.get("max").and_then(|v| v.as_f64()),
            input,
        });
    }
    app.pl_rows = rows;
    app.pl_title = format!("功耗限制 — {name}");
    // 记住目标机器 (弹窗非模态, 应用时 app.selected 可能已漂移)
    app.pl_key = app.selected.clone().unwrap_or_default();
    app.pl_fill_all.clear();
    app.dlg_power_limit_open = true;
}

pub fn power_limit_window(ctx: &Context, app: &mut MonitorApp, open: &mut bool) {
    let pal = app.pal;
    let title = app.pl_title.clone();
    let mut do_apply = false;
    let mut cancel = false;
    egui::Window::new(title)
        .open(open)
        .default_size([640.0, 420.0])
        .resizable(false)
        .show(ctx, |ui| {
            ui.label(
                RichText::new(
                    "给每张卡设一个功耗预算，卡会自己在预算内挑频率（不是锁频）。\n应用后 60 秒内若出现新 Xid，矿机会自动回滚到上一份配置。",
                )
                .color(pal.secondary)
                .size(12.5),
            );
            ui.add_space(6.0);
            ui.horizontal(|ui| {
                ui.add(
                    egui::TextEdit::singleline(&mut app.pl_fill_all)
                        .desired_width(60.0)
                        .hint_text("全部设为…"),
                );
                if ui.button("全部设为").clicked() {
                    if let Ok(v) = app.pl_fill_all.trim().parse::<f64>() {
                        let vs = format!("{v:.0}");
                        for r in app.pl_rows.iter_mut() {
                            r.input = vs.clone();
                        }
                    }
                }
            });
            ui.add_space(4.0);
            egui::Grid::new("pl_grid")
                .num_columns(5)
                .spacing([10.0, 4.0])
                .show(ui, |ui| {
                    for t in ["GPU", "型号", "当前", "允许范围", "设为(W)"] {
                        ui.strong(t);
                    }
                    ui.end_row();
                    for r in app.pl_rows.iter_mut() {
                        ui.label(format!("#{}", r.idx));
                        ui.label(&r.name);
                        ui.label(
                            r.cur
                                .map(|c| format!("{c:.0} W"))
                                .unwrap_or_else(|| "-".into()),
                        );
                        let rng = match (r.lo, r.hi) {
                            (Some(lo), Some(hi)) => format!("{lo:.0}-{hi:.0}"),
                            (None, Some(hi)) => format!("≤{hi:.0}"),
                            _ => "-".into(),
                        };
                        ui.label(rng);
                        ui.add(
                            egui::TextEdit::singleline(&mut r.input).desired_width(56.0),
                        );
                        ui.end_row();
                    }
                });
            ui.add_space(4.0);
            ui.label(
                RichText::new("提示：填的数字会被校验在「允许范围」内，超范围会拒绝并提示。")
                    .color(pal.tertiary)
                    .size(12.0),
            );
            ui.add_space(6.0);
            ui.horizontal(|ui| {
                if ui.button("应用").clicked() {
                    do_apply = true;
                }
                if ui.button("取消").clicked() {
                    cancel = true;
                }
            });
        });
    if cancel {
        *open = false;
        return;
    }
    if !do_apply {
        return;
    }
    // ---- 校验 + 组装 (照抄 _apply) ----
    let mut new_vals: Vec<(i64, i64)> = Vec::new();
    for r in app.pl_rows.iter() {
        let raw = r.input.trim();
        if raw.is_empty() {
            continue;
        }
        let v: f64 = match raw.parse::<f64>() {
            Ok(v) if v.is_finite() => v,
            _ => {
                app.info("功耗限制", &format!("GPU#{} 的值不是数字: '{raw}'", r.idx));
                return;
            }
        };
        if let Some(lo) = r.lo {
            if v < lo {
                app.info(
                    "功耗限制",
                    &format!(
                        "GPU#{} 的 {v:.0}W 低于驱动下限 {lo:.0}W。\n\n这是驱动限制，改不了——设更低会被拒绝。",
                        r.idx
                    ),
                );
                return;
            }
        }
        if let Some(hi) = r.hi {
            if v > hi {
                app.info(
                    "功耗限制",
                    &format!("GPU#{} 的 {v:.0}W 超过驱动上限 {hi:.0}W。", r.idx),
                );
                return;
            }
        }
        new_vals.push((r.idx, v as i64));
    }
    if new_vals.is_empty() {
        app.info("功耗限制", "没有填任何值");
        return;
    }
    // 保留现有的核心/显存配置, 只改功耗
    let snap = {
        let core = app.core.lock().unwrap_or_else(|e| e.into_inner());
        core.miner_snapshot_values(&app.selected.clone().unwrap_or_default())
            .unwrap_or(Value::Null)
    };
    let oc = snap.get("oc").cloned().unwrap_or(Value::Null);
    // i 必须在合理卡数内: 值过大会让下面 0..=max_idx 基本不终止(GUI 主线程卡死),
    // 负数则 0..=max_idx 是空区间、该卡功耗被静默丢弃
    let new_vals: Vec<(i64, i64)> = new_vals
        .into_iter()
        .filter(|(i, _)| (0.<IP>).contains(i))
        .collect();
    let max_idx = new_vals.iter().map(|(i, _)| *i).max().unwrap_or(0);
    let cur_gp: Vec<String> = jstr(&oc, "gpu_power")
        .split(',')
        .map(|x| x.trim().to_string())
        .collect();
    let mut lst: Vec<String> = Vec::new();
    for i in 0..=max_idx {
        if let Some((_, v)) = new_vals.iter().find(|(k, _)| *k == i) {
            lst.push(v.to_string());
        } else if (i as usize) < cur_gp.len() && !cur_gp[i as usize].is_empty() {
            lst.push(cur_gp[i as usize].clone());
        } else {
            lst.push(String::new());
        }
    }
    let gp_str = lst.join(",").trim_end_matches(',').to_string();
    let mut nv_sorted = new_vals.clone();
    nv_sorted.sort(); // 按卡号排序 (Python: sorted(new_vals.items()))
    let descs: Vec<String> = nv_sorted
        .iter()
        .map(|(k, v)| format!("GPU#{k}→{v}W"))
        .collect();
    let desc = descs.join("、");
    let name = app.pl_title.trim_start_matches("功耗限制 — ").to_string();
    // agent 上报的 core/mem/power 可能是每卡 CSV(如 "-50,50,100,100,100,100"),
    // 而 queue_oc 的全局单值字段只收整数 → 塞进去整单拒绝, 功耗限制永远下发失败。
    // 含逗号的一律置空(=不改全局), 每卡值本来就走 gpu_core/gpu_mem 字段。
    let _single = |s: String| -> String {
        if s.contains(',') { String::new() } else { s }
    };
    // 存好参数, 弹确认框 (确认动作在 gui.rs 的 do_confirm 里执行)
    app.pl_apply = Some(crate::gui::PlApply {
        key: if app.pl_key.is_empty() {
            app.selected.clone().unwrap_or_default()
        } else {
            app.pl_key.clone()
        },
        gpu_power: gp_str,
        oc_core: _single(jstr(&oc, "core")),
        oc_mem: _single(jstr(&oc, "mem")),
        oc_power: _single(jstr(&oc, "power")),
        oc_gpu_core: jstr(&oc, "gpu_core"),
        oc_gpu_mem: jstr(&oc, "gpu_mem"),
        oc_core_mode: jstr(&oc, "core_mode"),
        oc_mem_mode: jstr(&oc, "mem_mode"),
        power_mode: {
            let pm = jstr(&oc, "power_mode");
            if pm.is_empty() { "limit".into() } else { pm }
        },
    });
    app.confirm = Some(Confirm {
        title: "功耗限制".into(),
        text: format!(
            "对 {name} 应用：{desc}\n\n矿工将重启使配置生效（算力中断约 30 秒）。\n60 秒内若出现新 Xid 会自动回滚。"
        ),
        action: ConfirmAction::PowerLimitApply,
    });
    *open = false;
}

// ---------------------------------------------------------------- 单卡超频

/// 对应 _show_gpu_oc。
pub fn open_gpu_oc(app: &mut MonitorApp) {
    let Some(key) = app.selected.clone() else {
        app.info("单卡超频", "请先在列表里选中一台矿机");
        return;
    };
    let snap = {
        let core = app.core.lock().unwrap_or_else(|e| e.into_inner());
        core.miner_snapshot_values(&key).unwrap_or(Value::Null)
    };
    let name = disp_of(&snap, &key);
    let oc = snap.get("oc").cloned().unwrap_or(Value::Null);
    // Python: n = len(m.get("gpus") or []) or 8 —— 无卡数据退回 8
    let n = snap
        .get("gpus")
        .and_then(|v| v.as_array())
        .map(|a| a.len())
        .filter(|l| *l > 0)
        .unwrap_or(8);
    let split = |k: &str| -> Vec<String> {
        jstr(&oc, k).split(',').map(|x| x.trim().to_string()).collect()
    };
    let (gc, gm, gp, gcap) = (split("gpu_core"), split("gpu_mem"), split("gpu_power"), split("gpu_cap"));
    // 档位预填 (2026-12-20): gpu_* 每卡覆盖优先; 空则回退 core/mem/power/cap 列表
    // 第 i 项 —— agent 把每卡档位放在这些字段 (实测: big core="-50,50,100,...",
    // <矿机2> core="100,400,400,400", DESKTOP core="2600" 单值)。
    // 列表仅 1 项且卡数>1 → 视为全局值, 铺满所有卡 (即"该卡用全局值")。
    let (core_l, mem_l, power_l, cap_l) = (split("core"), split("mem"), split("power"), split("cap"));
    let cur = |ov: &Vec<String>, lst: &Vec<String>, i: usize| -> String {
        if let Some(s) = ov.get(i).filter(|s| !s.is_empty()) {
            return s.clone();
        }
        if let Some(s) = lst.get(i).filter(|s| !s.is_empty()) {
            return s.clone();
        }
        if lst.len() == 1 && n > 1 {
            if let Some(s) = lst.first().filter(|s| !s.is_empty()) {
                return s.clone();
            }
        }
        String::new()
    };
    // 定频(core_mode=fixed)时 core/gpu_core 是锁定频率(天花板), 不是偏移 →
    // 归到「上限」列,「偏移」列留空。否则 2850 这种定频值会被填进偏移列,
    // 用户一点应用就当成 +2850MHz 偏移下发 (会把卡打飞)。
    let core_mode = {
        let s = jstr(&oc, "core_mode");
        if s.is_empty() { "offset".to_string() } else { s.to_lowercase() }
    };
    let core_fixed = core_mode == "fixed";
    let mut rows: Vec<[String; 4]> = Vec::new();
    let mut orig: Vec<[String; 4]> = Vec::new();
    for i in 0..n {
        // 列序 = Python heads: 偏移(core) 上限(gcap) 显存(gm) 功耗(gp)
        let (off, capv) = if core_fixed {
            (String::new(), cur(&gc, &core_l, i))
        } else {
            (cur(&gc, &core_l, i), cur(&gcap, &cap_l, i))
        };
        let row = [off, capv, cur(&gm, &mem_l, i), cur(&gp, &power_l, i)];
        orig.push(row.clone());
        rows.push(row);
    }
    app.gpuoc_rows = rows;
    app.gpuoc_orig = orig;
    let g = |k: &str, dft: &str| {
        let s = jstr(&oc, k);
        if s.is_empty() { dft.to_string() } else { s }
    };
    app.gpuoc_global = if core_fixed {
        format!(
            "【定频模式】core 是锁定频率, 已填到「上限」列,「偏移」列留空。\n当前全局: 定频{} 显{} 功{}",
            g("core", "-"),
            g("mem", "-"),
            g("power", "-"),
        )
    } else {
        format!(
            "当前全局: 偏移{} 上限{} 显{} 功{}",
            g("core", "-"),
            g("cap", "不限"),
            g("mem", "-"),
            g("power", "-"),
        )
    };
    app.gpuoc_title = format!("单卡超频 — {name}");
    app.gpuoc_key = key;
    app.dlg_gpu_oc_open = true;
}

pub fn gpu_oc_window(ctx: &Context, app: &mut MonitorApp, open: &mut bool) {
    let pal = app.pal;
    let title = app.gpuoc_title.clone();
    let global = app.gpuoc_global.clone();
    let mut action: Option<u8> = None; // 1=热改 2=含全局 3=清除
    let mut cancel = false;
    egui::Window::new(title)
        .open(open)
        .default_size([620.0, 480.0])
        .show(ctx, |ui| {
            ui.label(
                RichText::new(format!(
                    "留空 = 该卡用上面的全局值; 填了 = 只对这一张卡生效。\n偏移 和 上限 可以同时填：先按偏移降电压，再按上限压频率，同频更省电。\n⚡「应用 (只改这张卡·不重启)」= API 热改档：立即生效但不持久——矿工重启后回落 conf；主列表「当前超频」列显示运行值并带 ⚡热改 标记。\n　「应用 (含全局·重启矿工)」= 写入 conf 持久化，重启不丢。\n{global}"
                ))
                .color(pal.secondary)
                .size(12.5),
            );
            ui.add_space(6.0);
            egui::Grid::new("gpuoc_grid")
                .num_columns(5)
                .spacing([8.0, 4.0])
                .show(ui, |ui| {
                    for t in ["GPU", "偏移", "上限", "显存", "功耗"] {
                        ui.strong(t);
                    }
                    ui.end_row();
                    for (i, row) in app.gpuoc_rows.iter_mut().enumerate() {
                        ui.label(format!("#{i}"));
                        for slot in row.iter_mut() {
                            ui.add(egui::TextEdit::singleline(slot).desired_width(64.0));
                        }
                        ui.end_row();
                    }
                });
            ui.add_space(8.0);
            ui.horizontal_wrapped(|ui| {
                if ui.button("应用 (只改这张卡·不重启)").clicked() {
                    action = Some(1);
                }
                if ui.button("应用 (含全局·重启矿工)").clicked() {
                    action = Some(2);
                }
                if ui.button("清除全部单卡覆盖").clicked() {
                    action = Some(3);
                }
                if ui.button("取消").clicked() {
                    cancel = true;
                }
            });
        });
    if cancel {
        *open = false;
        return;
    }
    let Some(act) = action else { return };
    // 用打开时记住的目标机器: 弹窗非模态, 期间在列表点另一行会让 app.selected
    // 漂移, 把 A 机器的每卡数值/GPU 序号下发给 B 机器
    let key = if app.gpuoc_key.is_empty() {
        app.selected.clone().unwrap_or_default()
    } else {
        app.gpuoc_key.clone()
    };
    let name = app
        .gpuoc_title
        .trim_start_matches("单卡超频 — ")
        .to_string();
    let trim = |lst: &[String]| -> String {
        let mut v: Vec<String> = lst.to_vec();
        while v.last().map(|s| s.is_empty()).unwrap_or(false) {
            v.pop();
        }
        v.join(",")
    };
    match act {
        1 => {
            // 只把改动过的卡热改下发, 不重启矿工
            let mut items: Vec<Value> = Vec::new();
            for (i, row) in app.gpuoc_rows.iter().enumerate() {
                let orig = &app.gpuoc_orig[i];
                let fields = ["core", "cap", "mem", "power"];
                let mut item = serde_json::Map::new();
                item.insert("i".into(), serde_json::json!(i));
                let mut changed = false;
                for (f, slot) in fields.iter().zip(row.iter()) {
                    let new = slot.trim();
                    if new != orig[fields.iter().position(|x| x == f).unwrap()].trim() {
                        item.insert((*f).into(), serde_json::json!(new));
                        changed = true;
                    }
                }
                if changed {
                    items.push(Value::Object(item));
                }
            }
            if items.is_empty() {
                app.info("单卡超频", "没有检测到修改");
                return;
            }
            let res = {
                let mut core = app.core.lock().unwrap_or_else(|e| e.into_inner());
                core.queue_oc_live(&key, &items)
            };
            if let Err(e) = res {
                app.info("单卡超频", &e);
                return;
            }
            let names: Vec<String> = items
                .iter()
                .map(|it| format!("#{}", it.get("i").and_then(|v| v.as_i64()).unwrap_or(0)))
                .collect();
            app.log(&format!(
                "已热改 {} → {name} (⚡热改档·未持久：未重启矿工, 但矿工重启后回落 conf；要持久走「应用 (含全局·重启矿工)」)",
                names.join(", ")
            ));
            *open = false;
        }
        2 | 3 => {
            let (gc2, gcap2, gm2, gp2): (Vec<String>, Vec<String>, Vec<String>, Vec<String>) =
                if act == 3 {
                    (vec![], vec![], vec![], vec![])
                } else {
                    let mut a = vec![];
                    let mut b = vec![];
                    let mut c = vec![];
                    let mut d = vec![];
                    for row in app.gpuoc_rows.iter() {
                        a.push(row[0].trim().to_string());
                        b.push(row[1].trim().to_string());
                        c.push(row[2].trim().to_string());
                        d.push(row[3].trim().to_string());
                    }
                    (a, b, c, d)
                };
            let res = {
                let mut core = app.core.lock().unwrap_or_else(|e| e.into_inner());
                core.queue_oc(
                    &key,
                    &app.e_core,
                    &app.e_mem,
                    &app.e_power,
                    &trim(&gc2),
                    &trim(&gm2),
                    &trim(&gp2),
                    "",
                    "",
                    "",
                    &app.e_cap,
                    &trim(&gcap2),
                )
            };
            if let Err(e) = res {
                app.info("单卡超频", &e);
                return;
            }
            app.log(&format!("已下发单卡超频 → {name}"));
            *open = false;
        }
        _ => {}
    }
}

// ---------------------------------------------------------------- 电费设置

/// 对应 _show_bill_settings。
pub fn open_bill(app: &mut MonitorApp) {
    let cfg = crate::energy::load_cfg();
    app.bill_price = crate::gui::py_float(cfg.price);
    app.bill_valley = crate::gui::py_float(crate::energy::valley_price(&cfg));
    app.bill_start = cfg.start.clone();
    app.dlg_bill_open = true;
}

pub fn bill_window(ctx: &Context, app: &mut MonitorApp, open: &mut bool) {
    let mut save = false;
    let mut reset = false;
    let mut cancel = false;
    egui::Window::new("电费设置")
        .open(open)
        .default_size([480.0, 270.0])
        .resizable(false)
        .show(ctx, |ui| {
            egui::Grid::new("bill_grid")
                .num_columns(2)
                .spacing([12.0, 6.0])
                .show(ui, |ui| {
                    ui.label("峰电价 元/度 (8-21时)");
                    ui.add(egui::TextEdit::singleline(&mut app.bill_price).desired_width(150.0));
                    ui.end_row();
                    ui.label("谷电价 元/度 (其余时段)");
                    ui.add(egui::TextEdit::singleline(&mut app.bill_valley).desired_width(150.0));
                    ui.end_row();
                    ui.label("计费起始时间");
                    ui.add(egui::TextEdit::singleline(&mut app.bill_start).desired_width(190.0));
                    ui.end_row();
                });
            ui.label(
                RichText::new("计费按加权均价（13h峰/11h谷）；格式 2026-11-04 01:30:00；起始时间留空=从首次读到读数开始")
                    .color(app.pal.tertiary)
                    .size(11.5),
            );
            ui.add_space(10.0);
            ui.horizontal(|ui| {
                if ui.button("保存").clicked() {
                    save = true;
                }
                if ui
                    .add(
                        egui::Button::new(RichText::new("重新开始计费").color(app.pal.danger))
                            .fill(app.pal.control)
                            .stroke(egui::Stroke::NONE),
                    )
                    .clicked()
                {
                    reset = true;
                }
                if ui.button("取消").clicked() {
                    cancel = true;
                }
            });
        });
    if cancel {
        *open = false;
    }
    if save {
        let price: f64 = app.bill_price.trim().parse().unwrap_or(f64::NAN);
        if !(price > 0.0 && price <= 20.0) {
            app.info("电费", "电价要填 0-20 之间的数字（元/度）");
            return;
        }
        let valley: f64 = app.bill_valley.trim().parse().unwrap_or(f64::NAN);
        if !(valley >= -5.0 && valley <= 20.0) {
            app.info("电费", "谷电价要填 -5 到 20 之间的数字（元/度）");
            return;
        }
        crate::energy::save_cfg(Some(price), Some(valley), Some(app.bill_start.trim()), None);
        app.bill_ts = 0.0;
        *open = false;
    }
    if reset {
        app.confirm = Some(Confirm {
            title: "重新计费".into(),
            text: "把当前插排读数作为新的计费起点？\n（已累计的本期电量/电费会清零）".into(),
            action: ConfirmAction::ResetBaseline,
        });
        *open = false;
    }
}

// ---------------------------------------------------------------- 算力单位

/// 对应 _show_unit_settings。
pub fn open_units(app: &mut MonitorApp) {
    // 队内在跑的矿工软件
    let mut detected: Vec<String> = Vec::new();
    for r in &app.rows {
        let sw = util::norm_software(&jstr(r, "miner"));
        if !sw.is_empty() && !detected.contains(&sw) {
            detected.push(sw);
        }
    }
    // 已保存的偏好
    let saved: serde_json::Map<String, Value> = {
        let v: Value = crate::config::load_json_or(
            &crate::config::hs_units_path(),
            serde_json::json!({}),
        );
        v.as_object().cloned().unwrap_or_default()
    };
    let mut merged: Vec<(String, String, bool)> = Vec::new(); // (sw, unit, detected)
    let mut all: Vec<String> = detected.clone();
    for k in saved.keys() {
        if !all.contains(k) {
            all.push(k.clone());
        }
    }
    // 排序: 队内在跑的在前, 再按名字 (照抄 Python 的 sorted key)
    all.sort_by(|a, b| {
        let da = !detected.contains(a);
        let db = !detected.contains(b);
        da.cmp(&db).then(a.cmp(b))
    });
    for sw in all {
        let unit = saved
            .get(&sw)
            .and_then(|v| v.as_str())
            .unwrap_or("自动")
            .to_string();
        let det = detected.contains(&sw);
        merged.push((sw, unit, det));
    }
    app.units_rows = merged.into_iter().map(|(a, b, _)| (a, b)).collect();
    app.units_detected = detected;
    app.units_new.clear();
    app.units_add = false;
    app.dlg_units_open = true;
}

pub fn units_window(ctx: &Context, app: &mut MonitorApp, open: &mut bool) {
    let mut save = false;
    let mut cancel = false;
    egui::Window::new("算力单位 — 按挖矿软件指定")
        .open(open)
        .default_size([560.0, 420.0])
        .show(ctx, |ui| {
            egui::Grid::new("units_grid")
                .num_columns(3)
                .spacing([12.0, 4.0])
                .show(ui, |ui| {
                    ui.strong("挖矿软件");
                    ui.strong("显示单位");
                    ui.strong("备注");
                    ui.end_row();
                    for (i, (sw, unit)) in app.units_rows.iter_mut().enumerate() {
                        ui.label(sw.as_str());
                        egui::ComboBox::from_id_source(format!("unit_{i}"))
                            .selected_text(unit.clone())
                            .show_ui(ui, |ui| {
                                for choice in util::HS_UNIT_CHOICES.iter() {
                                    ui.selectable_value(unit, choice.to_string(), *choice);
                                }
                            });
                        let note = if app.units_detected.contains(sw) {
                            "当前队内在跑"
                        } else {
                            "已保存"
                        };
                        ui.label(RichText::new(note).color(app.pal.tertiary).size(12.0));
                        ui.end_row();
                    }
                    if app.units_add {
                        ui.add(egui::TextEdit::singleline(&mut app.units_new).desired_width(110.0));
                        let mut unit = "自动".to_string();
                        egui::ComboBox::from_id_source("unit_new")
                            .selected_text(unit.clone())
                            .show_ui(ui, |ui| {
                                for choice in util::HS_UNIT_CHOICES.iter() {
                                    ui.selectable_value(&mut unit, choice.to_string(), *choice);
                                }
                            });
                        app.units_new_row = unit;
                        ui.label("");
                        ui.end_row();
                    }
                });
            ui.add_space(6.0);
            ui.horizontal(|ui| {
                if ui.button("添加软件").clicked() {
                    app.units_add = true;
                }
                if ui.button("保存").clicked() {
                    save = true;
                }
                if ui.button("取消").clicked() {
                    cancel = true;
                }
            });
            ui.label(
                RichText::new("只影响「算力」列 (矿机列表/单卡明细/体检弹窗); 顶栏总算力与矿池列保持自动升档;\n选「自动」= 沿用矿工上报的原样显示。保存后列表立即生效。")
                    .color(app.pal.tertiary)
                    .size(11.5),
            );
        });
    if cancel {
        *open = false;
    }
    if save {
        let mut out: std::collections::HashMap<String, String> = std::collections::HashMap::new();
        for (sw, unit) in app.units_rows.iter() {
            if !unit.is_empty() && unit != "自动" {
                out.insert(sw.clone(), unit.clone());
            }
        }
        if app.units_add {
            let sw = util::norm_software(app.units_new.trim());
            if !sw.is_empty() && app.units_new_row != "自动" {
                out.insert(sw, app.units_new_row.clone());
            }
        }
        if !util::save_hs_units(&out) {
            app.info("算力单位", "hs_units.json 写入失败");
        }
        *open = false;
    }
}

// ---------------------------------------------------------------- 用电量统计

/// 对应 _show_energy_range。
pub fn open_energy(app: &mut MonitorApp) {
    let today = chrono::Local::now().date_naive().to_string();
    app.energy_from = today.clone();
    app.energy_to = today;
    app.energy_cloud = true;
    app.dlg_energy_open = true;
    run_energy_query(app);
}

fn run_energy_query(app: &mut MonitorApp) {
    let a = app.energy_from.trim().to_string();
    let b = app.energy_to.trim().to_string();
    if app.energy_cloud {
        app.energy_lines = vec!["查询中…".into()];
        let (tx, rx) = std::sync::mpsc::channel();
        app.energy_rx = Some(rx);
        std::thread::spawn(move || {
            let r = crate::mijia::query(&a, &b);
            let _ = tx.send(r);
        });
    } else {
        let (lines, _tot) = crate::energy::range_report(&a, &b);
        app.energy_lines = lines;
    }
}

pub fn energy_window(ctx: &Context, app: &mut MonitorApp, open: &mut bool) {
    // 查询结果回收
    if let Some(rx) = app.energy_rx.take() {
        match rx.try_recv() {
            Ok((lines, _tot)) => app.energy_lines = lines,
            Err(_) => {
                app.energy_rx = Some(rx);
            }
        }
    }
    let mut rerun = false;
    let mut preset: Option<u8> = None;
    egui::Window::new("用电量统计")
        .open(open)
        .default_size([760.0, 520.0])
        .show(ctx, |ui| {
            ui.horizontal_wrapped(|ui| {
                ui.label("起始");
                ui.add(
                    egui::TextEdit::singleline(&mut app.energy_from).desired_width(130.0),
                );
                ui.label("结束");
                ui.add(egui::TextEdit::singleline(&mut app.energy_to).desired_width(130.0));
                let cloud = app.energy_cloud;
                ui.radio_value(&mut app.energy_cloud, true, "云端(按天)");
                ui.radio_value(&mut app.energy_cloud, false, "本地(按小时)");
                if app.energy_cloud != cloud {
                    rerun = true; // Python: 切换数据源立即重查
                }
                if ui.button("查询").clicked() {
                    rerun = true;
                }
                if ui.button("近 24 小时").clicked() {
                    preset = Some(1);
                }
                if ui.button("今天").clicked() {
                    preset = Some(2);
                }
            });
            ui.add_space(6.0);
            let lines = app.energy_lines.join("\n");
            egui::Frame::default()
                .fill(app.pal.text_area)
                .stroke(egui::Stroke::new(1.0, app.pal.border))
                .show(ui, |ui| {
                    mono_text(ui, &lines, 12.0);
                });
        });
    match preset {
        Some(1) => {
            let now = chrono::Local::now();
            app.energy_from = (now - chrono::Duration::hours(24))
                .format("%Y-%m-%d %H:%M")
                .to_string();
            app.energy_to = now.format("%Y-%m-%d %H:%M").to_string();
            rerun = true;
        }
        Some(2) => {
            let today = chrono::Local::now().date_naive().to_string();
            app.energy_from = today.clone();
            app.energy_to = today;
            rerun = true;
        }
        _ => {}
    }
    if rerun {
        run_energy_query(app);
    }
}

// ---------------------------------------------------------------- 功率拓扑

/// 对应 powermap_ui.PowerMapWindow (egui 版: 连线用列表+按钮替代自由画布, 交互语义一致)。
pub fn open_powermap(app: &mut MonitorApp) {
    let cfg = crate::powermap::load_cfg();
    app.pm_plugs = crate::powermap::read_plugs();
    app.pm_checked = cfg.checked;
    app.pm_links = cfg.links;
    app.pm_rigs = app
        .rows
        .iter()
        .map(|r| {
            serde_json::json!({
                "name": r.get("name").cloned().unwrap_or(Value::Null),
                "gpus": r.get("gpus").cloned().unwrap_or(Value::Null),
                "hr": r.get("hashrate").cloned().unwrap_or(Value::Null),
                "online": r.get("online").cloned().unwrap_or(Value::Null),
                "health": r.get("health").and_then(|h| h.get("title")).cloned().unwrap_or(Value::Null),
                "level": r.get("health").and_then(|h| h.get("level")).cloned().unwrap_or(Value::Null),
            })
        })
        .collect();
    app.pm_rigs.sort_by(|a, b| {
        jstr(a, "name").cmp(&jstr(b, "name"))
    });
    filter_pm_links(app);
    app.pm_ts = crate::core::now();
    app.dlg_powermap_open = true;
}

/// 清掉指向已消失插排/矿机的连线 (对应 _refresh 的过滤)。
fn filter_pm_links(app: &mut MonitorApp) {
    let names_p: Vec<String> = app.pm_plugs.iter().map(|p| p.name.clone()).collect();
    let names_r: Vec<String> = app.pm_rigs.iter().map(|r| jstr(r, "name")).collect();
    app.pm_links
        .retain(|l| names_p.contains(&l[0]) && names_r.contains(&l[1]));
}

fn pm_save(app: &MonitorApp) {
    let cfg = crate::powermap::PowermapCfg {
        checked: app.pm_checked.clone(),
        links: app.pm_links.clone(),
    };
    crate::powermap::save_cfg(&cfg);
}

pub fn powermap_window(ctx: &Context, app: &mut MonitorApp, open: &mut bool) {
    // 3 秒节流刷新插排读数 (对应 PowerMapWindow._tick)
    if crate::core::now() - app.pm_ts >= 3.0 {
        app.pm_ts = crate::core::now();
        app.pm_plugs = crate::powermap::read_plugs();
        app.pm_rigs = app
            .rows
            .iter()
            .map(|r| {
                serde_json::json!({
                    "name": r.get("name").cloned().unwrap_or(Value::Null),
                    "gpus": r.get("gpus").cloned().unwrap_or(Value::Null),
                    "hr": r.get("hashrate").cloned().unwrap_or(Value::Null),
                    "online": r.get("online").cloned().unwrap_or(Value::Null),
                    "health": r.get("health").and_then(|h| h.get("title")).cloned().unwrap_or(Value::Null),
                    "level": r.get("health").and_then(|h| h.get("level")).cloned().unwrap_or(Value::Null),
                })
            })
            .collect();
        app.pm_rigs
            .sort_by(|a, b| jstr(a, "name").cmp(&jstr(b, "name")));
        filter_pm_links(app);
    }
    let pal = app.pal;
    // 汇总行 (对应 _summary)
    let total: f64 = app
        .pm_plugs
        .iter()
        .filter(|p| app.pm_checked.contains(&p.name))
        .filter_map(|p| p.power_w)
        .sum();
    let linked_rigs: Vec<&String> = {
        let mut v: Vec<&String> = Vec::new();
        for l in &app.pm_links {
            if !v.contains(&&l[1]) {
                v.push(&l[1]);
            }
        }
        v
    };
    let summary = format!(
        "计入合计 {:.0} W    {:.1} kWh/天    {:.1} 元/天(0.55)    已连线矿机 {}/{}",
        total,
        total * 24.0 / 1000.0,
        total * 24.0 / 1000.0 * 0.55,
        linked_rigs.len(),
        app.pm_rigs.len()
    );
    let mut reload = false;
    let mut sel_plug_click: Option<String> = None;
    let mut rig_click: Option<String> = None;
    let mut del_link: Option<[String; 2]> = None;
    let mut check_toggle: Option<(String, bool)> = None;
    egui::Window::new("功率拓扑 —— 插排 ↔ 矿机")
        .open(open)
        .default_size([1180.0, 720.0])
        .show(ctx, |ui| {
            ui.horizontal(|ui| {
                ui.label(RichText::new(&summary).strong().size(14.7).color(pal.label));
                ui.label(
                    RichText::new("  点插排 → 点矿机 = 连线；再点一次取消；点连线删除")
                        .color(pal.secondary)
                        .size(12.0),
                );
                ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                    if ui.button("刷新").clicked() {
                        reload = true;
                    }
                });
            });
            ui.separator();
            // 三列高度 = 窗口剩余空间（减列头 ~24px + 底部提示行 ~28px），随窗口缩放；
            // 下面 min=max 强制撑满（内容少也占满列高 → 又高又能随窗口拉伸），
            // 下限 160 防窗口压扁时挤没。
            let col_h = (ui.available_height() - 52.0).clamp(160.0, 4000.0);
            ui.horizontal(|ui| {
                ui.set_width(ui.available_width());
                ui.columns(3, |cols| {
                    // ---- 左: 计量插排 ----
                    cols[0].vertical(|ui| {
                        ui.label(
                            RichText::new("计量插排（勾选 = 计入电费）")
                                .strong()
                                .color(pal.secondary),
                        );
                        let linked_plugs: Vec<&String> = app
                            .pm_links
                            .iter()
                            .map(|l| &l[0])
                            .collect();
                        egui::ScrollArea::vertical()
                            .id_source("pm_plugs")
                            .min_scrolled_height(col_h)
                            .max_height(col_h)
                            .show(ui, |ui| {
                                for p in app.pm_plugs.iter() {
                                    ui.horizontal(|ui| {
                                        let mut on = app.pm_checked.contains(&p.name);
                                        if ui.checkbox(&mut on, "").changed() {
                                            check_toggle = Some((p.name.clone(), on));
                                        }
                                        let unlinked = !linked_plugs.contains(&&p.name);
                                        let name_color = if unlinked { pal.tertiary } else { pal.label };
                                        let is_sel = app.pm_sel_plug.as_deref() == Some(p.name.as_str());
                                        let resp = ui.selectable_label(
                                            is_sel,
                                            RichText::new(&p.name).color(name_color),
                                        );
                                        if resp.clicked() {
                                            sel_plug_click = Some(p.name.clone());
                                        }
                                        let w = p
                                            .power_w
                                            .map(|w| format!("{} W", w as i64))
                                            .unwrap_or_else(|| "—".into());
                                        ui.label(RichText::new(w).color(pal.secondary).size(12.0));
                                    });
                                }
                            });
                    });
                    // ---- 中: 连线列表 ----
                    cols[1].vertical(|ui| {
                        ui.label(RichText::new("连线").strong().color(pal.secondary));
                        if let Some(sp) = &app.pm_sel_plug {
                            ui.label(
                                RichText::new(format!("已选插排: {sp} → 点右侧矿机连线"))
                                    .color(pal.info)
                                    .size(12.0),
                            );
                        }
                        egui::ScrollArea::vertical()
                            .id_source("pm_links")
                            .min_scrolled_height(col_h)
                            .max_height(col_h)
                            .show(ui, |ui| {
                                for l in app.pm_links.clone() {
                                    ui.horizontal(|ui| {
                                        ui.label(RichText::new(format!("{} ↔ {}", l[0], l[1])).size(12.5));
                                        if ui.button("×").clicked() {
                                            del_link = Some(l);
                                        }
                                    });
                                }
                            });
                    });
                    // ---- 右: 矿机 ----
                    cols[2].vertical(|ui| {
                        ui.label(RichText::new("矿机").strong().color(pal.secondary));
                        let linked_rigs2: Vec<&String> =
                            app.pm_links.iter().map(|l| &l[1]).collect();
                        egui::ScrollArea::vertical()
                            .id_source("pm_rigs")
                            .min_scrolled_height(col_h)
                            .max_height(col_h)
                            .show(ui, |ui| {
                                for r in app.pm_rigs.iter() {
                                    let name = jstr(r, "name");
                                    let online = r.get("online").and_then(|v| v.as_bool()).unwrap_or(false);
                                    let level = jstr(r, "level");
                                    let health = jstr(r, "health");
                                    let mut st = if online { "在线".to_string() } else { "离线".into() };
                                    if !health.is_empty() {
                                        let h4: String = health.chars().take(4).collect();
                                        st.push_str(&format!("·{h4}"));
                                    }
                                    let nopwr = !linked_rigs2.contains(&&name);
                                    let bg = if nopwr && online { Some(pal.warn_bg) } else { None };
                                    let fg = if !online {
                                        pal.tertiary
                                    } else if level == "good" {
                                        pal.ok
                                    } else if matches!(level.as_str(), "warn" | "fatal" | "bad") {
                                        pal.warn
                                    } else {
                                        pal.label
                                    };
                                    ui.horizontal(|ui| {
                                        if let Some(bg) = bg {
                                            ui.painter().rect_filled(
                                                ui.min_rect().expand2(egui::vec2(2.0, 0.0)),
                                                2.0,
                                                bg,
                                            );
                                        }
                                        let resp = ui.selectable_label(
                                            false,
                                            RichText::new(&name).color(fg),
                                        );
                                        if resp.clicked() {
                                            rig_click = Some(name.clone());
                                        }
                                        ui.label(
                                            RichText::new(format!(
                                                "{}卡",
                                                r.get("gpus").and_then(|v| v.as_u64()).unwrap_or(0)
                                            ))
                                            .color(pal.secondary)
                                            .size(12.0),
                                        );
                                        let hr = jstr(r, "hr");
                                        ui.label(
                                            RichText::new(if hr.is_empty() { "-" } else { &hr })
                                                .color(pal.secondary)
                                                .size(12.0),
                                        );
                                        ui.label(
                                            RichText::new(&st).color(fg).size(12.0),
                                        );
                                    });
                                }
                            });
                    });
                });
            });
            ui.separator();
            ui.label(
                RichText::new("插排功率来自米家云（60 秒刷新）；矿机数据来自本监控（实时）")
                    .color(pal.tertiary)
                    .size(12.0),
            );
        });
    // ---- 交互落地 ----
    if reload {
        app.pm_plugs = crate::powermap::read_plugs();
        filter_pm_links(app);
        app.pm_ts = crate::core::now();
    }
    if let Some((name, on)) = check_toggle {
        if on {
            if !app.pm_checked.contains(&name) {
                app.pm_checked.push(name);
            }
        } else {
            app.pm_checked.retain(|x| x != &name);
        }
        pm_save(app);
    }
    if let Some(name) = sel_plug_click {
        app.pm_sel_plug = if app.pm_sel_plug.as_deref() == Some(name.as_str()) {
            None
        } else {
            Some(name)
        };
    }
    if let Some(rig) = rig_click {
        if let Some(plug) = app.pm_sel_plug.clone() {
            // 连线开关: 已有 → 删, 没有 → 加
            if let Some(pos) = app.pm_links.iter().position(|l| l[0] == plug && l[1] == rig) {
                app.pm_links.remove(pos);
            } else {
                app.pm_links.push([plug, rig]);
            }
            pm_save(app);
        }
        app.pm_sel_plug = None;
    }
    if let Some(l) = del_link {
        if let Some(pos) = app.pm_links.iter().position(|x| *x == l) {
            app.pm_links.remove(pos);
            pm_save(app);
        }
    }
}