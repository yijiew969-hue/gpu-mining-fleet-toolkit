//! 米家云电量查询 (对应 mijia_stats.py + mienergy/mijia_api.py)。
//!
//! 接口 (抓包+解密得到, 见 mijia-energy-monitor 技能):
//!   POST https://api.io.mi.com/app/v2/user/get_home_energy_device_data
//!   {"home_id": <家ID>, "owner_uid": <账号UID>, "time_start": <秒>, "time_end": <秒>}
//!   返回 device_data[].power_consumption = 该区间用电度数
//!
//! 主机名与令牌的绑定 (2026-11 实测): api.io.mi.com + Web 会话令牌
//! (session.json, sid=xiaomiio) → energy 接口可用; App 令牌会过期, 不依赖。
//!
//! 加密 (自包含实现, 无第三方加密依赖):
//!   nonce   = base64(8B 随机 + 分钟数的变长字节)
//!   signed  = base64(sha256(b64d(ssecurity) + b64d(nonce)))
//!   签名路径 = /app 之后的路径
//!   加密     = RC4(key=b64d(signed), 丢弃前 1024 字节) → base64
//!
//! 只读: 本模块只调用查询接口。任何失败都走返回值, 绝不 panic。
use crate::config::mi_energy_dir;
use crate::energy::{blended_rate, load_cfg};
use crate::powermap;
use base64::{engine::general_purpose::STANDARD, Engine as _};
use chrono::{Local, NaiveDate, TimeZone};
use rand::Rng as _;
use serde_json::{json, Value};
use sha1::{Digest as _, Sha1};
use sha2::Sha256;

const HOST: &str = "api.io.mi.com";
const HOME_ID: i64 = 224001206920;
const OWNER_UID: i64 = 2458699753;
const SKIP: usize = 1024;

// ---------------------------------------------------------------- 加密

/// RC4 (KSA + PRGA), 与 Python 版 _rc4 逐行等价。
fn rc4(key: &[u8], data: &[u8]) -> Vec<u8> {
    let mut s = [0u8; 256];
    for i in 0..256 {
        s[i] = i as u8;
    }
    let mut j = 0u8;
    for i in 0..256 {
        // Python 是任意精度加法后 &0xFF; Rust 用 u16 中转避免 u8 溢出 panic
        j = ((j as u16 + s[i] as u16 + key[i % key.len()] as u16) & 0xFF) as u8;
        s.swap(i, j as usize);
    }
    let mut out = Vec::with_capacity(data.len());
    let (mut i, mut j) = (0u8, 0u8);
    for &ch in data {
        i = i.wrapping_add(1); // 等价 (i+1) & 0xFF
        j = j.wrapping_add(s[i as usize]);
        s.swap(i as usize, j as usize);
        let idx = ((s[i as usize] as u16 + s[j as usize] as u16) & 0xFF) as usize;
        out.push(ch ^ s[idx]);
    }
    out
}

/// base64(8B 随机 + 分钟数的变长字节) —— 与 Python 版 gen_nonce 等价
/// (Python 的 signed to_bytes 技巧等价于裸 8 字节大端)。
fn gen_nonce() -> String {
    let mut rand8 = [0u8; 8];
    rand::thread_rng().fill(&mut rand8[..]);
    let millis = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0);
    let part2 = millis / 60000;
    // 分钟数的大端变长编码 (0 字节编码为空)
    let mut mb: Vec<u8> = Vec::new();
    let mut m = part2;
    while m > 0 {
        mb.insert(0, (m & 0xFF) as u8);
        m >>= 8;
    }
    let mut b = Vec::with_capacity(8 + mb.len());
    b.extend_from_slice(&rand8);
    b.extend_from_slice(&mb);
    STANDARD.encode(b)
}

fn b64d(s: &str) -> Result<Vec<u8>, String> {
    STANDARD.decode(s.trim()).map_err(|e| format!("base64 解码失败: {e}"))
}

fn signed_nonce(ssecret: &str, nonce: &str) -> Result<String, String> {
    let a = b64d(ssecret)?;
    let b = b64d(nonce)?;
    let mut h = Sha256::new();
    h.update(&a);
    h.update(&b);
    Ok(STANDARD.encode(h.finalize()))
}

/// RC4 加密 (丢弃前 1024 字节) → base64。
fn encrypt_rc4(password: &str, payload: &str) -> Result<String, String> {
    let key = b64d(password)?;
    let mut buf = vec![0u8; SKIP];
    buf.extend_from_slice(payload.as_bytes());
    let enc = rc4(&key, &buf);
    Ok(STANDARD.encode(&enc[SKIP..]))
}

/// base64(RC4 解密(丢弃前 1024 字节)) 的逆变换。
fn decrypt_rc4(password: &str, payload_b64: &str) -> Result<Vec<u8>, String> {
    let key = b64d(password)?;
    let mut buf = vec![0u8; SKIP];
    buf.extend_from_slice(&b64d(payload_b64)?);
    let dec = rc4(&key, &buf);
    Ok(dec[SKIP..].to_vec())
}

// ---------------------------------------------------------------- 请求

struct Session {
    ssecurity: String,
    service_token: String,
    user_id: String,
}

fn session_path() -> std::path::PathBuf {
    mi_energy_dir().join("session.json")
}

fn load_session() -> Result<Session, String> {
    let text = std::fs::read_to_string(session_path())
        .map_err(|e| format!("读不到 session.json ({}): {e}", session_path().display()))?;
    let v: Value = serde_json::from_str(&text).map_err(|e| format!("session.json 解析失败: {e}"))?;
    let ssecurity = v
        .get("ssecurity")
        .and_then(|x| x.as_str())
        .ok_or("session.json 缺 ssecurity")?
        .to_string();
    let service_token = v
        .get("serviceToken")
        .and_then(|x| x.as_str())
        .ok_or("session.json 缺 serviceToken")?
        .to_string();
    let user_id = v
        .get("userId")
        .map(|x| match x {
            Value::String(s) => s.clone(),
            other => other.to_string(),
        })
        .unwrap_or_default();
    Ok(Session {
        ssecurity,
        service_token,
        user_id,
    })
}

/// 签名: base64(sha1("METHOD&path&k=v&...&signed"))。params 顺序敏感 (与 Python dict 插入序一致)。
fn sign(method: &str, path: &str, signed: &str, params: &[(String, String)]) -> String {
    let mut s = String::new();
    s.push_str(&method.to_uppercase());
    s.push('&');
    s.push_str(path);
    for (k, v) in params {
        s.push('&');
        s.push_str(k);
        s.push('=');
        s.push_str(v);
    }
    s.push('&');
    s.push_str(signed);
    STANDARD.encode(Sha1::digest(s.as_bytes()))
}

/// 签名并加密地 POST 一个接口; 返回解析后的 JSON (或 {"_http"/"_raw"} 错误形状)。
fn request(path: &str, data_json: &str, host: &str) -> Result<Value, String> {
    let s = load_session()?;
    let url = format!("https://{host}/app{path}");
    let nonce = gen_nonce();
    let signed = signed_nonce(&s.ssecurity, &nonce)?;

    let mut params: Vec<(String, String)> = vec![("data".into(), data_json.to_string())];
    let rc4_hash = sign("POST", path, &signed, &params);
    params.push(("rc4_hash__".into(), rc4_hash));
    // 所有值都 RC4 加密
    let mut enc_params: Vec<(String, String)> = Vec::with_capacity(params.len());
    for (k, v) in &params {
        enc_params.push((k.clone(), encrypt_rc4(&signed, v)?));
    }
    let signature = sign("POST", path, &signed, &enc_params);
    let mut final_params = enc_params;
    final_params.push(("signature".into(), signature));
    final_params.push(("ssecurity".into(), s.ssecurity.clone()));
    final_params.push(("_nonce".into(), nonce));

    let cookies = format!(
        "userId={}; serviceToken={}; yetAnotherServiceToken={}; locale=zh_CN; channel=MI_APP_STORE",
        s.user_id, s.service_token, s.service_token
    );
    let client = reqwest::blocking::Client::builder()
        .timeout(std::time::Duration::from_secs(25))
        .build()
        .map_err(|e| format!("构建 HTTP 客户端失败: {e}"))?;
    let resp = client
        .post(&url)
        .header("MIOT-ENCRYPT-ALGORITHM", "ENCRYPT-RC4")
        .header("User-Agent", "Android-13-1.0.0-M2101K9C-144-mijia")
        .header("Cookie", cookies)
        .form(&final_params)
        .send()
        .map_err(|e| format!("请求 {host} 失败: {e}"))?;
    let status = resp.status().as_u16();
    let text = resp.text().map_err(|e| format!("读响应失败: {e}"))?;
    if status >= 400 {
        let raw: String = text.chars().take(300).collect();
        return Ok(json!({"_http": status, "_raw": raw}));
    }
    // 正常响应: RC4 解密后是 JSON; 解不开就按明文 JSON 试; 再不行带原文返回
    if let Ok(plain) = decrypt_rc4(&signed, &text) {
        let s = String::from_utf8_lossy(&plain).to_string();
        if let Ok(v) = serde_json::from_str::<Value>(&s) {
            return Ok(v);
        }
    }
    if let Ok(v) = serde_json::from_str::<Value>(&text) {
        return Ok(v);
    }
    let raw: String = text.chars().take(300).collect();
    Ok(json!({"_raw": raw}))
}

// ---------------------------------------------------------------- 查询

/// Web 登录令牌已用小时数 (session.json 的 mtime)。
fn service_token_age_hours() -> Option<f64> {
    let meta = std::fs::metadata(session_path()).ok()?;
    let mtime = meta.modified().ok()?;
    let dur = std::time::SystemTime::now().duration_since(mtime).ok()?;
    Some(dur.as_secs_f64() / 3600.0)
}

/// 峰谷加权均价 (云端只有按天粒度, 按 13h峰/11h谷 均匀分布估算)。
fn price_now() -> f64 {
    let cfg = load_cfg();
    blended_rate(&cfg)
}

/// 按日期区间查米家插排电量 (云端按天)。返回 (文本行, 汇总 {"kwh","cost","devices"})。
pub fn query(start_s: &str, end_s: &str) -> (Vec<String>, Value) {
    let price = price_now();
    let parse_date = |s: &str| NaiveDate::parse_from_str(s.trim(), "%Y-%m-%d").ok();
    let (Some(d0), Some(d1)) = (parse_date(start_s), parse_date(end_s)) else {
        return (
            vec!["日期格式不对，示例：2026-12-18".into()],
            json!({}),
        );
    };
    let (t0, t1) = if d1 < d0 { (d1, d0) } else { (d0, d1) };
    let s_epoch = Local
        .from_local_datetime(&t0.and_hms_opt(0, 0, 0).unwrap())
        .single()
        .map(|d| d.timestamp())
        .unwrap_or(0);
    let e_epoch = Local
        .from_local_datetime(&t1.and_hms_opt(23, 59, 59).unwrap())
        .single()
        .map(|d| d.timestamp())
        .unwrap_or(0);

    let mut out = vec![format!(
        "云端统计：{} → {}   峰谷加权均价 {:.4} 元/度（按天粒度估算）",
        t0, t1, price
    )];
    out.push(String::new());

    // data 的键序与 Python 版 dict 插入序一致 (home_id, owner_uid, time_start, time_end)
    let data_json = format!(
        "{{\"home_id\":{},\"owner_uid\":{},\"time_start\":{},\"time_end\":{}}}",
        HOME_ID, OWNER_UID, s_epoch, e_epoch
    );
    let r = match request(
        "/v2/user/get_home_energy_device_data",
        &data_json,
        HOST,
    ) {
        Ok(v) => v,
        Err(e) => {
            out.push(format!("云端查询失败：{e}"));
            return (out, json!({}));
        }
    };

    let code = r.get("code").and_then(|v| v.as_i64());
    if code != Some(0) {
        // 把原始返回带上: 令牌失效是 401/code2, 参数错是 code -8
        let mut detail = String::new();
        if let Some(http) = r.get("_http") {
            let raw: String = r
                .get("_raw")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .chars()
                .take(120)
                .collect();
            detail = format!(" (HTTP {http}: {raw})");
        }
        out.push(format!(
            "云端返回错误：{} {}{detail}",
            code.map(|c| c.to_string()).unwrap_or_else(|| "?".into()),
            r.get("message").and_then(|v| v.as_str()).unwrap_or("")
        ));
        return (out, json!({}));
    }

    let dd = r
        .get("result")
        .and_then(|v| v.get("device_data"))
        .and_then(|v| v.as_array())
        .cloned()
        .unwrap_or_default();
    if dd.is_empty() {
        out.push("这段区间云端还没有数据。".into());
        out.push("说明：云端按“天”聚合，当天的数据要等次日才出现；".into());
        out.push("      想看今天的实时用电，用「本地采样」口径（按小时）。".into());
        return (out, json!({"kwh": 0, "cost": 0, "devices": {}}));
    }

    let checked = powermap::checked_set();
    out.push(format!(
        "{:<26} {:>12} {:>10} {:>9}",
        "设备", "用电(度)", "占比", "电费(元)"
    ));
    out.push("（合计只计勾选设备；标 * 的未勾选，不计费）".into());

    // 按用电量降序 (稳定排序, 与 Python sorted(key=-consumption) 一致)
    let mut items: Vec<&Value> = dd.iter().collect();
    items.sort_by(|a, b| {
        let ka = a.get("power_consumption").and_then(|v| v.as_f64()).unwrap_or(0.0);
        let kb = b.get("power_consumption").and_then(|v| v.as_f64()).unwrap_or(0.0);
        kb.partial_cmp(&ka).unwrap_or(std::cmp::Ordering::Equal)
    });

    let mut tot = 0.0f64;
    let mut devs = serde_json::Map::new();
    for x in &items {
        let k = x.get("power_consumption").and_then(|v| v.as_f64()).unwrap_or(0.0);
        let nm = x.get("device_name").and_then(|v| v.as_str()).unwrap_or("");
        let is_checked = checked.contains(nm);
        if is_checked {
            tot += k;
            devs.insert(nm.to_string(), json!(k));
        }
        let mark = if is_checked { "" } else { " *" };
        let pct = x
            .get("percentage")
            .and_then(|v| v.as_f64())
            .filter(|p| *p != 0.0)
            .unwrap_or_else(|| {
                if tot > 0.0 {
                    k / tot * 100.0
                } else {
                    0.0
                }
            });
        let nm_marked: String = format!("{nm}{mark}").chars().take(26).collect();
        out.push(format!(
            "{:<26} {:>12.3} {:>9.1}% {:>9.2}",
            nm_marked,
            k,
            pct,
            k * price
        ));
    }
    out.push(format!(
        "{:<26} {:>12.3} {:>10} {:>9.2}",
        "合计", tot, "", tot * price
    ));

    let days = t1.signed_duration_since(t0).num_days() + 1;
    if days > 1 {
        out.push(String::new());
        out.push(format!(
            "日均 {:.3} 度 / {:.2} 元",
            tot / days as f64,
            tot / days as f64 * price
        ));
    }
    if let Some(age) = service_token_age_hours() {
        if age > 24.0 * 20.0 {
            out.push(String::new());
            out.push(format!(
                "提示：Web 登录令牌已用 {:.0} 天，失效后重跑 login_once.py 扫码登录即可（不需要手机抓包）。",
                age / 24.0
            ));
        }
    }
    (out, json!({"kwh": tot, "cost": tot * price, "devices": Value::Object(devs)}))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dump_query_month() {
        let (lines, tot) = query("2026-12-01", "2026-12-21");
        eprintln!("TOT={}", tot);
        for l in &lines {
            eprintln!("| {}", l);
        }
    }

    #[test]
    fn test_rc4_roundtrip() {
        // 经典 RC4 测试向量: key "Key", 明文 "Plaintext" → BBF316E8D940AF0AD3
        let key = b64d(&STANDARD.encode(b"Key")).unwrap();
        let enc = rc4(&key, b"Plaintext");
        let hex: String = enc.iter().map(|b| format!("{b:02X}")).collect();
        assert_eq!(hex, "BBF316E8D940AF0AD3");
        assert_eq!(rc4(&key, &enc), b"Plaintext");
    }

    #[test]
    fn test_nonce_shape() {
        let n = gen_nonce();
        let raw = STANDARD.decode(&n).unwrap();
        // 8 字节随机 + 分钟数变长 (当前 ≈ 4 字节) → 12~13 字节
        assert!(raw.len() >= 8 && raw.len() <= 16, "len={}", raw.len());
    }

    #[test]
    fn test_signed_nonce_deterministic() {
        let secret = STANDARD.encode(b"0123456789abcdef");
        let nonce = STANDARD.encode(b"xxxxxxxx");
        let a = signed_nonce(&secret, &nonce).unwrap();
        let b = signed_nonce(&secret, &nonce).unwrap();
        assert_eq!(a, b);
        // 32 字节 sha256 → base64 44 字符
        assert_eq!(a.len(), 44);
    }
}