//! 崩溃现场: crash.log (对应 minermon.py 的 _log_crash / _install_crash_handlers)。
//!
//! GUI 程序 (pythonw / windows_subsystem) 没有控制台, crash.log 是唯一的崩溃线索。
//! 所有写盘失败都静默 —— 崩溃日志不能反过来制造崩溃。
use crate::config::crash_log_path;
use std::io::Write;

fn full_ts() -> String {
    chrono::Local::now()
        .format("%Y-%m-%d %H:%M:%S")
        .to_string()
}

fn append_block(body: &str) {
    let _ = (|| -> std::io::Result<()> {
        let p = crash_log_path();
        let mut f = std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(&p)?;
        f.write_all(body.as_bytes())?;
        f.flush()
    })();
}

/// 写一条记录 (格式与 Python 版一致: "\n===== msg  ts =====\n")。
pub fn log_line(msg: &str) {
    append_block(&format!("\n===== {}  {} =====\n", msg, full_ts()));
}

/// 带明细的记录 (panic 消息 / backtrace 等)。
pub fn log_detail(msg: &str, detail: &str) {
    append_block(&format!("\n===== {}  {} =====\n{}\n", msg, full_ts(), detail));
}

/// 安装 panic 钩子: 任何 panic (含被 catch_unwind 接住的) 都写进 crash.log,
/// 并保留 stderr 输出 (有控制台时能看到)。对应 Python 版的 sys.excepthook。
pub fn install_panic_hook() {
    std::panic::set_hook(Box::new(|info| {
        let payload = info.payload();
        let msg = if let Some(s) = payload.downcast_ref::<&str>() {
            (*s).to_string()
        } else if let Some(s) = payload.downcast_ref::<String>() {
            s.clone()
        } else {
            "panic (未知载荷)".to_string()
        };
        let loc = info
            .location()
            .map(|l| format!("{}:{}:{}", l.file(), l.line(), l.column()))
            .unwrap_or_else(|| "?".to_string());
        let tname = std::thread::current()
            .name()
            .unwrap_or("?")
            .to_string();
        let bt = std::backtrace::Backtrace::force_capture();
        eprintln!("[lanmon] panic: {msg} (at {loc})");
        log_detail(
            "panic",
            &format!("线程: {tname}\n位置: {loc}\n信息: {msg}\n{bt}"),
        );
    }));
}