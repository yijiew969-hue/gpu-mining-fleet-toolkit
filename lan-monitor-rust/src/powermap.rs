//! 功率拓扑配置 (对应 powermap_ui.py 的 DEFAULT_SEED / _load_cfg / _save_cfg / _read_plugs)。
//!
//! 勾选名单 (checked) 是计费/合计口径的唯一真相 —— energy.rs / mijia.rs 都从这里读。
//! 配置文件: C:/Users/14737/mienergy/powermap/config.json (与 Python 版共用同一份)。
use crate::config::{mi_energy_dir, powermap_cfg_path, save_json_atomic};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::HashSet;

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct PowermapCfg {
    /// 勾选 = 计入电费的插排名单
    #[serde(default)]
    pub checked: Vec<String>,
    /// 多对多连线 [[插排, 矿机], ...]
    #[serde(default)]
    pub links: Vec<[String; 2]>,
}

/// 出厂种子 (照抄 powermap_ui.py 的 DEFAULT_SEED)。
fn default_seed() -> PowermapCfg {
    PowermapCfg {
        checked: [
            "3070x4+big",
            "3070-12 3900xt",
            "3070-15",
            "3070-1（1×4050m） 7900xtx",
            "7卡",
        ]
        .iter()
        .map(|s| s.to_string())
        .collect(),
        links: [
            ["3070x4+big", "big"],
            ["3070x4+big", "3070x4"],
            ["3070-12 3900xt", "3070-12"],
            ["3070-12 3900xt", "3900xt"],
            ["3070-15", "3070-15"],
            ["3070-3", "3070-3"],
            ["5700g", "5700g"],
        ]
        .iter()
        .map(|a| [a[0].to_string(), a[1].to_string()])
        .collect(),
    }
}

/// 读配置: 文件缺失/损坏 → 出厂种子; 文件在但缺键 → 按空表补齐 (与 Python 版一致)。
pub fn load_cfg() -> PowermapCfg {
    match std::fs::read_to_string(powermap_cfg_path()) {
        Ok(s) => match serde_json::from_str::<Value>(&s) {
            Ok(v) => {
                let checked = v
                    .get("checked")
                    .and_then(|x| x.as_array())
                    .map(|a| {
                        a.iter()
                            .filter_map(|x| x.as_str().map(String::from))
                            .collect()
                    })
                    .unwrap_or_default();
                let links = v
                    .get("links")
                    .and_then(|x| x.as_array())
                    .map(|a| {
                        a.iter()
                            .filter_map(|x| {
                                let arr = x.as_array()?;
                                if arr.len() != 2 {
                                    return None;
                                }
                                Some([
                                    arr[0].as_str()?.to_string(),
                                    arr[1].as_str()?.to_string(),
                                ])
                            })
                            .collect()
                    })
                    .unwrap_or_default();
                PowermapCfg { checked, links }
            }
            Err(_) => default_seed(),
        },
        Err(_) => default_seed(),
    }
}

/// 保存 (原子写; 失败静默 —— 与 Python 版 _save_cfg 一致)。
pub fn save_cfg(cfg: &PowermapCfg) {
    let _ = save_json_atomic(
        &powermap_cfg_path(),
        &serde_json::json!({"checked": cfg.checked, "links": cfg.links}),
    );
}

/// 勾选名单 → HashSet (计费口径用)。
pub fn checked_set() -> HashSet<String> {
    load_cfg().checked.into_iter().collect()
}

/// 一路插排的实时读数 (powermap_ui._read_plugs)。
#[derive(Clone, Debug, Serialize)]
pub struct PlugInfo {
    pub name: String,
    pub power_w: Option<f64>,
    /// 插排自报累计度数 (energy_now.json 的 counter_kwh)
    pub kwh: Option<f64>,
    pub model: String,
}

/// 读 energy_now.json 的 devices, 按功率降序 (None 按 0)。文件缺失 → 空表。
pub fn read_plugs() -> Vec<PlugInfo> {
    let path = mi_energy_dir().join("energy_now.json");
    let Ok(text) = std::fs::read_to_string(&path) else {
        return Vec::new();
    };
    let Ok(v) = serde_json::from_str::<Value>(&text) else {
        return Vec::new();
    };
    let mut out = Vec::new();
    if let Some(devs) = v.get("devices").and_then(|x| x.as_object()) {
        for (name, d) in devs {
            if !d.is_object() {
                continue;
            }
            out.push(PlugInfo {
                name: name.clone(),
                power_w: d.get("power_w").and_then(|x| x.as_f64()),
                kwh: d.get("counter_kwh").and_then(|x| x.as_f64()),
                model: d.get("model").and_then(|x| x.as_str()).unwrap_or("").to_string(),
            });
        }
    }
    out.sort_by(|a, b| {
        b.power_w
            .unwrap_or(0.0)
            .partial_cmp(&a.power_w.unwrap_or(0.0))
            .unwrap_or(std::cmp::Ordering::Equal)
    });
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_seed_shape() {
        let s = default_seed();
        assert_eq!(s.checked.len(), 5);
        assert_eq!(s.links.len(), 7);
        assert_eq!(s.links[0], ["3070x4+big", "big"]);
    }
}