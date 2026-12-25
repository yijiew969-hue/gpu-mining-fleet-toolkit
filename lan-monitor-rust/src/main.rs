//! 局域网矿机监控 — Rust 版入口 (对应 minermon.py 的 __main__)。
//!
//!   lanmon.exe                收集端 (HTTP 8788 + 拉取轮询 + GUI)
//!   lanmon.exe --selftest     核心链路自检 (通过打印 "selftest OK", 退出码 0)
//!   lanmon.exe --port 8790    换收集端端口
//!
//! 运行状态文件 (logs/ pull.log crash.log cols.json hs_units.json energy*.json)
//! 全部落在 exe 旁边 —— 与 Python 版目录完全隔离, 不动原软件。
mod config;
mod core;
mod crash;
mod energy;
mod gui;
mod gui_dialogs;
mod health;
mod history;
mod mijia;
mod pool;
mod poller;
mod powermap;
mod server;
mod shares;
mod util;

use std::time::Duration;

fn main() {
    // 崩溃现场: GUI 无控制台, crash.log 是唯一线索 (对应 _install_crash_handlers)
    crash::install_panic_hook();

    // 双击/bat 启动时隐藏自动分配的控制台黑窗 (Python 版 pythonw 无此窗);
    // 终端共享启动不受影响 (GetConsoleProcessList 保护)
    util::hide_console();
    let args: Vec<String> = std::env::args().collect();
    if args.iter().any(|a| a == "--selftest") {
        std::process::exit(selftest());
    }

    let port: u16 = args
        .windows(2)
        .find(|w| w[0] == "--port")
        .and_then(|w| w[1].parse().ok())
        .unwrap_or(core::DEFAULT_PORT);

    // 首次启动: 从 Python 版目录播种用户配置 (只读复制, 绝不动原软件)
    config::seed_configs_from_original();
    util::load_hs_units();

    let core = core::new_shared_core();

    // 收集端 HTTP 服务 (端口被占 → 弹窗明确提示后退出, 与 Python 版一致;
    // 用户偏好 GUI, 不能只让控制台错误一闪而过)
    let server_handle = match server::start_server(core.clone(), "0.0.0.0", port) {
        Ok(h) => h,
        Err(msg) => {
            eprintln!("{msg}");
            util::message_box(&msg, "局域网矿机监控 (Rust 版)");
            std::process::exit(1);
        }
    };

    // 拉取轮询 (推失效时主动拉; 定期扫网段, DHCP 换 IP 也能按 MAC 认回来)
    let (_poller_handle, _stats, _stop) = poller::start_poller(core.clone());

    // HTTP 线程看门狗挪到后台线程 (对应 Python 版 _serve 的
    // "异常 → crash.log → 1 秒后重启服务循环"), 主线程跑 GUI。
    let wd_core = core.clone();
    std::thread::spawn(move || {
        let mut h = server_handle;
        loop {
            std::thread::sleep(Duration::from_secs(10));
            if h.is_finished() {
                crash::log_line("HTTP 线程异常, 1 秒后重启服务循环");
                std::thread::sleep(Duration::from_secs(1));
                match server::start_server(wd_core.clone(), "0.0.0.0", port) {
                    Ok(nh) => h = nh,
                    Err(e) => crash::log_line(&format!("HTTP 重启失败: {e}")),
                }
            }
        }
    });

    println!("收集端已启动: http://0.0.0.0:{port}");
    // GUI (主线程阻塞; 关窗 = 退出进程)
    if let Err(e) = gui::run(core, port) {
        crash::log_line(&format!("GUI 异常退出: {e}"));
        std::process::exit(1);
    }
}

/// 对应 Python 版 selftest(): 核心链路自检。通过打印 "selftest OK" 返回 0。
fn selftest() -> i32 {
    let d = std::env::temp_dir().join(format!("minermon-selftest-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&d);
    std::fs::create_dir_all(&d).unwrap();
    let mut core = core::MinerCore::new(Some(d.clone()));
    let report = serde_json::json!({
        "name": "rig01", "ip": "<IP>",
        "gpus": [{"index": 0, "name": "RTX 3070 Mobile", "temp": 62,
                  "core_mhz": 1395, "mem_mhz": 8501, "fan": 71,
                  "power": 110.5, "util": 99, "bus_id": "0000:01:00.0",
                  "slot": "1"}],
        "hashrate_hs": 4.5e7, "hashrate_str": "45.0 MH/s",
        "log": "line1\nline2\n",
    });
    let rc = (|| -> Result<(), String> {
        core.handle_report(&report, "127.0.0.1", true).map_err(|e| e)?;
        let rows = core.rows();
        if rows[0]["name"] != serde_json::json!("rig01") {
            return Err("rows name != rig01".into());
        }
        let gr = core.gpu_rows("<IP>");
        if gr[0]["temp"] != serde_json::json!(62) {
            return Err("gpu temp != 62".into());
        }
        core.queue_oc("<IP>", "1200", "8500", "130", "", "", "", "", "", "", "", "")
            .map_err(|e| e)?;
        let resp = core.handle_report(&report, "127.0.0.1", true).map_err(|e| e)?;
        if resp["commands"][0]["core"] != serde_json::json!("1200") {
            return Err("cmd core != 1200".into());
        }
        // 重投语义: 指令第 1 条状态包发出后不删除(标记已发), 第 2 条
        // 状态包再发一次才真正删除 —— 防"状态包发出但响应丢了"。
        let resp2 = core.handle_report(&report, "127.0.0.1", true).map_err(|e| e)?;
        if resp2["commands"][0]["core"] != serde_json::json!("1200") {
            return Err("cmd resend != 1200".into());
        }
        let resp3 = core.handle_report(&report, "127.0.0.1", true).map_err(|e| e)?;
        if resp3["commands"].as_array().map(|a| a.len()) != Some(0) {
            return Err("cmd not cleared".into());
        }
        if !core.tail("<IP>", 400).contains("line2") {
            return Err("tail missing line2".into());
        }
        if !std::path::Path::new(&core.log_path("<IP>")).is_file() {
            return Err("log file missing".into());
        }
        // 算力单位按软件指定: 配置后按指定单位显示, 未配置保持原行为
        let saved = std::mem::take(&mut *util::hs_prefs().write().unwrap());
        util::hs_prefs().write().unwrap().insert("peakminer".into(), "GH/s".into());
        if util::norm_software("PeakMiner 2.20.5") != "peakminer" {
            return Err("norm_software".into());
        }
        if util::fmt_hs_for(Some(4.5e10), "PeakMiner 2.20.5", "") != "45.00 GH/s" {
            return Err("fmt_hs_for GH/s".into());
        }
        util::hs_prefs().write().unwrap().remove("peakminer");
        if util::fmt_hs_for(Some(4.5e7), "peakminer", "45.0 MH/s") != "45.0 MH/s" {
            return Err("fmt_hs_for raw fallback".into());
        }
        *util::hs_prefs().write().unwrap() = saved;

        // ---- 份额正则回归 (真实日志格式穷举; 2026-12-26 审计发现 3 种格式全漏后固化) ----
        {
            use shares::ShareTracker;
            let acc_cases = [
                (
                    "2026-10-27 12:53:44 accepted   GPU 1  lat 150ms",
                    "peakminer 标准",
                ),
                ("19:47:01.186 share accepted: GPU0 246ms", "冒号写法(实机 1024 条)"),
                (
                    "[2026-11-15 10:05:52] GPU0[t0] share accepted [  229ms] [pearlhash][0]",
                    "SRB accepted",
                ),
            ];
            for (ln, desc) in acc_cases {
                let mut tr = ShareTracker::new();
                tr.feed_line(ln);
                let s = tr.stats(None);
                if s.acc_24h != 1 {
                    return Err(format!("accepted 漏认({desc}): acc_24h={} 行={}", s.acc_24h, ln));
                }
            }
            let stale_cases = [
                (
                    "2026-10-27 11:34:32 stale      GPU 7  lat 22134ms",
                    "peakminer stale",
                ),
                (
                    "GPU3[t1] share rejected [stale share] [pearlhash][7]",
                    "SRB rejected-stale(实测 166 条)",
                ),
                ("GPU2[t1] share stale [  812ms] [pearlhash][1]", "SRB stale"),
            ];
            for (ln, desc) in stale_cases {
                let mut tr = ShareTracker::new();
                tr.feed_line(ln);
                let s = tr.stats(None);
                if s.stale_24h != 1 {
                    return Err(format!("stale 漏认({desc}): stale_24h={} 行={}", s.stale_24h, ln));
                }
            }
            // 反例: 普通 rejected 不能算成份额事件
            let mut tr = ShareTracker::new();
            tr.feed_line("GPU1[t0] share rejected [low difficulty] [pearlhash][2]");
            let s = tr.stats(None);
            if s.stale_24h != 0 || s.acc_24h != 0 {
                return Err("普通 rejected 被误算成份额事件".into());
            }
        }
        Ok(())
    })();
    let _ = std::fs::remove_dir_all(&d);
    match rc {
        Ok(()) => {
            println!("selftest OK");
            0
        }
        Err(e) => {
            eprintln!("selftest 失败: {e}");
            1
        }
    }
}