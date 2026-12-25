//! HTTP 收集端 (对应 minermon.py 的 make_handler / start_server)。
//! 路由与响应形状和 Python 版完全一致 —— 矿机 agent 与外部脚本
//! (fleet_status_gen.py 等) 无感切换。
//!
//!   POST /report                 矿机上报 → {"commands": [...]}
//!   GET  /                       全量快照 (rows/pool_total/总算力)
//!   GET  /api/pool               矿池汇总
//!   POST /api/remove             {"key"} → 删除矿机
//!   POST /api/reboot             {"key","delay"} → 重启指令
//!   POST /api/shutdown           {"key","delay"} → 关机指令
//!   POST /api/history?key=&hours=  历史统计
use crate::core::SharedCore;
use crate::health::pool_total;
use serde_json::{json, Value};

/// 端口被占时的报错文案 (与 Python 版一致: 必须挡在前面, 不能"看着在跑但收不到上报")。
pub fn port_in_use_message(port: u16, err: impl std::fmt::Display) -> String {
    format!(
        "端口 {port} 已被占用 ({err}) —— 无法启动收集端。\n\
常见原因: 已有一个『局域网矿机监控』在运行, 或别的程序占了该端口。\n\
处理: 关掉占用的程序, 或换端口启动 (--port 8790), \
并确保矿机端上报地址用的是同一端口。"
    )
}

fn read_body(request: &mut tiny_http::Request) -> Vec<u8> {
    // 上限 16MB: 防超大 POST 把收集端 OOM。
    // (as_reader() 是 &mut dyn Read, trait object 上不能调 take, 所以手动分块读并限长)
    const MAX_BODY: usize = 16 * 1024 * 1024;
    let mut buf = Vec::new();
    let reader = request.as_reader();
    let mut chunk = [0u8; 65536];
    loop {
        let n = match reader.read(&mut chunk) {
            Ok(0) | Err(_) => break,
            Ok(n) => n,
        };
        let room = MAX_BODY.saturating_sub(buf.len());
        if n >= room {
            buf.extend_from_slice(&chunk[..room]);
            break;
        }
        buf.extend_from_slice(&chunk[..n]);
    }
    buf
}

fn parse_json_body(body: &[u8]) -> Value {
    serde_json::from_slice(body).unwrap_or_else(|_| json!({}))
}

fn json_response(code: u16, value: &Value) -> tiny_http::Response<std::io::Cursor<Vec<u8>>> {
    let body = serde_json::to_vec(value).unwrap_or_else(|_| b"{}".to_vec());
    let len = body.len();
    tiny_http::Response::new(
        tiny_http::StatusCode(code),
        vec![tiny_http::Header::from_bytes(&b"Content-Type"[..], &b"application/json"[..]).unwrap()],
        std::io::Cursor::new(body),
        Some(len),
        None,
    )
    .with_header(tiny_http::Header::from_bytes(&b"Access-Control-Allow-Origin"[..], &b"*"[..]).unwrap())
}

fn client_ip(request: &tiny_http::Request) -> String {
    request
        .remote_addr()
        .map(|a| a.ip().to_string())
        .unwrap_or_default()
}

fn handle_request(core: &SharedCore, request: &mut tiny_http::Request) -> tiny_http::Response<std::io::Cursor<Vec<u8>>> {
    let method = request.method().as_str().to_string();
    let path = request.url().split('?').next().unwrap_or("/").trim_end_matches('/').to_string();
    let path = if path.is_empty() { "/".to_string() } else { path };
    let query = request.url().split_once('?').map(|(_, q)| q.to_string()).unwrap_or_default();

    if method == "GET" {
        if path == "/api/pool" {
            let rows = core.lock().unwrap_or_else(|e| e.into_inner()).rows();
            return json_response(200, &json!({"ok": 1, "pool_total": pool_total(&rows)}));
        }
        // 其余 GET 一律回全量快照 (与 Python 版兜底行为一致)
        let mut core_g = core.lock().unwrap_or_else(|e| e.into_inner());
        let rows = core_g.rows();
        let online_rows: Vec<&Value> = rows
            .iter()
            .filter(|r| r.get("online").and_then(|v| v.as_bool()).unwrap_or(false))
            .collect();
        let total_hs: f64 = online_rows
            .iter()
            .filter_map(|r| r.get("hashrate_hs").and_then(|v| v.as_f64()))
            .filter(|v| v.is_finite())
            .sum();
        let total_gpus: u64 = online_rows
            .iter()
            .filter_map(|r| r.get("gpus").and_then(|v| v.as_u64()))
            .sum();
        let miners_n = core_g.miners.len();
        let body = json!({
            "ok": 1,
            "miners": miners_n,
            "online": online_rows.len(),
            "total_hashrate_hs": total_hs,
            "total_hashrate": crate::util::fmt_hs(Some(total_hs)),
            "total_gpus": total_gpus,
            "pool_total": pool_total(&rows),
            "rows": rows,
        });
        return json_response(200, &body);
    }

    if method == "POST" {
        let body = read_body(request);
        match path.as_str() {
            "/report" => {
                let payload = serde_json::from_slice::<Value>(&body)
                    .unwrap_or(Value::Null);
                let ip = client_ip(request);
                let mut core_g = core.lock().unwrap_or_else(|e| e.into_inner());
                match core_g.handle_report(&payload, &ip, true) {
                    Ok(resp) => json_response(200, &resp),
                    Err(e) => json_response(400, &json!({"error": e})),
                }
            }
            "/api/remove" => {
                let data = parse_json_body(&body);
                let k = data.get("key").and_then(|v| v.as_str()).unwrap_or("").to_string();
                if k.is_empty() {
                    return json_response(400, &json!({"error": "缺少 key"}));
                }
                let gone = core.lock().unwrap_or_else(|e| e.into_inner()).remove(&k, true);
                json_response(
                    200,
                    &json!({"ok": if gone.is_some() { 1 } else { 0 }, "key": k, "found": gone.is_some()}),
                )
            }
            "/api/reboot" | "/api/shutdown" => {
                let data = parse_json_body(&body);
                let k = data.get("key").and_then(|v| v.as_str()).unwrap_or("").to_string();
                if k.is_empty() {
                    return json_response(400, &json!({"error": "缺少 key"}));
                }
                let delay = data.get("delay").and_then(|v| v.as_i64()).unwrap_or(if path == "/api/shutdown" { 5 } else { 3 });
                let res = {
                    let mut core_g = core.lock().unwrap_or_else(|e| e.into_inner());
                    if path == "/api/shutdown" {
                        core_g.queue_shutdown(&k, delay)
                    } else {
                        core_g.queue_reboot(&k, delay)
                    }
                };
                match res {
                    Ok(()) => json_response(
                        200,
                        &json!({"ok": 1, "key": k, "action": path.trim_start_matches("/api/")}),
                    ),
                    Err(e) => json_response(409, &json!({"ok": 0, "error": e})),
                }
            }
            "/api/history" => {
                // query: key=<key>&hours=<N>
                let mut key = String::new();
                let mut hours: f64 = 1.0;
                for (k, v) in form_pairs(&query) {
                    if k == "key" {
                        key = v;
                    } else if k == "hours" {
                        hours = v.parse().unwrap_or(1.0);
                    }
                }
                let core_g = core.lock().unwrap_or_else(|e| e.into_inner());
                if key.is_empty() || !core_g.miners.contains_key(&key) {
                    return json_response(404, &json!({"error": "矿机不存在"}));
                }
                let stats = core_g.history.get_stats(&key, hours);
                let series = core_g.history.get_series(&key, hours, 120);
                json_response(
                    200,
                    &json!({"ok": 1, "key": key, "stats": stats, "series": series}),
                )
            }
            _ => json_response(
                404,
                &json!({"error": "支持 /report, /api/remove, /api/reboot, /api/shutdown, /api/history?key=<key>&hours=<N>, GET /api/pool"}),
            ),
        }
    } else {
        json_response(404, &json!({"error": "不支持的方法"}))
    }
}

fn form_pairs(query: &str) -> Vec<(String, String)> {
    query
        .split('&')
        .filter(|s| !s.is_empty())
        .filter_map(|pair| {
            let (k, v) = pair.split_once('=')?;
            Some((
                urldecode(k),
                urldecode(v),
            ))
        })
        .collect()
}

fn urldecode(s: &str) -> String {
    // 按字节收集再整体 UTF-8 解码 (%E4%BD%A0 这类多字节序列不能逐字节转 char)
    let mut out: Vec<u8> = Vec::new();
    let mut iter = s.bytes().peekable();
    while let Some(b) = iter.next() {
        match b {
            b'%' => {
                let h1 = iter.next().unwrap_or(b'0');
                let h2 = iter.next().unwrap_or(b'0');
                let buf = [h1, h2];
                let hex = std::str::from_utf8(&buf).unwrap_or("00");
                if let Ok(v) = u8::from_str_radix(hex, 16) {
                    out.push(v);
                }
            }
            b'+' => out.push(b' '),
            _ => out.push(b),
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

/// 启动收集端。返回 join 句柄; 端口被占 → Err(带文案)。
/// 请求处理里的 panic 不能拖垮整个服务 (对应 Python 版 _safe_handle_error)。
pub fn start_server(
    core: SharedCore,
    host: &str,
    port: u16,
) -> Result<std::thread::JoinHandle<()>, String> {
    // tiny_http 直接绑; 绑不上 = 端口被占 → 明确报错退出。
    // (与 Python 版的探测语义一致: 必须挡在前面, 不能"看着在跑但收不到上报")
    let server = match tiny_http::Server::http((host, port)) {
        Ok(s) => s,
        Err(e) => return Err(port_in_use_message(port, e)),
    };
    let core2 = core.clone();
    let handle = std::thread::spawn(move || {
        for mut request in server.incoming_requests() {
            let core3 = core2.clone();
            // 每请求一个线程 (对应 ThreadingHTTPServer); panic 隔离 + crash.log
            std::thread::spawn(move || {
                let resp = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                    handle_request(&core3, &mut request)
                }));
                match resp {
                    Ok(r) => {
                        let _ = request.respond(r);
                    }
                    Err(_) => {
                        crate::crash::log_line(&format!("请求处理异常 (来自 {})", client_ip_of(&request)));
                        let _ = request.respond(json_response(500, &json!({"error": "internal"})));
                    }
                }
            });
        }
    });
    Ok(handle)
}

fn client_ip_of(request: &tiny_http::Request) -> String {
    request
        .remote_addr()
        .map(|a| a.ip().to_string())
        .unwrap_or_else(|| "?".into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_urldecode() {
        assert_eq!(urldecode("a%20b"), "a b");
        assert_eq!(urldecode("x+y"), "x y");
        assert_eq!(urldecode("%E4%BD%A0"), "你");
    }

    #[test]
    fn test_form_pairs() {
        let p = form_pairs("key=<IP>&hours=2");
        assert_eq!(p[0], ("key".into(), "<IP>".into()));
        assert_eq!(p[1], ("hours".into(), "2".into()));
    }
}