# 局域网矿机监控 — Rust 版 (lanmon)

Python 版 (`../lan-monitor/minermon.py`) 的 Rust 重写: **同一套收集端协议、同一套界面行为、
同一套电费/矿池/僵死检测口径**。原 Python 软件零改动 —— 两者可并存 (端口错开即可)。

## 模块对应关系

| Python | Rust 模块 | 说明 |
|---|---|---|
| minermon.py `MinerCore` | `src/core.rs` | 矿机注册表 / 指令队列 / 日志落盘+轮转 / 体检缓存 |
| minermon.py `make_handler`/`start_server` | `src/server.rs` | HTTP 收集端 (tiny_http, 每请求一线程+panic 隔离) |
| minermon.py `PullPoller` | `src/poller.rs` | 8790 主动拉取 + 网段扫描 + 认证墙冷却 |
| minermon.py 体检/告警规则 | `src/health.rs` | 日志规则正则 + 体检结论 + 矿池占比视图 |
| minermon.py `ShareTracker` | `src/shares.rs` | 份额/延迟统计 (24h 窗口, peakminer+SRB 双格式) |
| stale_history.py | `src/history.rs` | 30s 采样历史 + 僵死检测 (防误判三连检) |
| pool_stats.py | `src/pool.rs` | 矿池身份识别 (倒序扫描) + kryptex/2miners/herominers API |
| energy_bill.py | `src/energy.rs` | 电费统计 (本地 CSV 梯形积分, 峰谷分计价) |
| mijia_stats.py + mienergy/mijia_api.py | `src/mijia.rs` | 米家云电量查询 (RC4+SHA1/256 签名自包含) |
| powermap_ui.py (数据部分) | `src/powermap.rs` | 功率拓扑配置 / 插排读数 |
| minermon.py `App` (Tk) + apple_theme.py | `src/gui.rs` | egui 图形界面 (深色/浅色调色板) |
| `_log_crash` / crash.log | `src/crash.rs` | 崩溃现场 + panic 钩子 |
| `selftest()` | `src/main.rs::selftest` | `--selftest` 核心链路自检 |

## 构建

环境 (本机已装好):
- rustup `stable-x86_64-pc-windows-gnu` (rustc 1.100)
- winlibs mingw64: `winget install -e --id BrechtSanders.WinLibs.POSIX.MSVCRT`

**`.cargo/config.toml` 别删**: 里面 `[env]` 强制注入 Windows 格式临时目录变量 ——
Hermes 终端会给 bash 会话注入 MSYS 风格的小写 `tmp` 变量, mingw 工具链命中它会报
`Cannot create temporary file in C:\c\...` 导致链接失败。

```bat
build.bat            :: 双击构建 (自动找 mingw + 修 TMP)
:: 或手动:
set PATH=%USERPROFILE%\.cargo\bin;%LOCALAPPDATA%\Microsoft\WinGet\Packages\BrechtSanders.WinLibs.POSIX.MSVCRT_Microsoft.Winget.Source_8wekyb3d8bbwe\mingw64\bin;%PATH%
cargo build --release
```

产物: `target\release\lanmon.exe`

## 运行

双击 `启动监控Rust版.bat` (没有 release 构建会先自动构建)。

运行状态文件 (`logs\`、`pull.log`、`crash.log`、`cols.json`、`hs_units.json`、
`energy.json`、`energy_baseline.json`) 全部落在 **exe 旁边** —— 与 Python 版目录完全隔离。
首次启动自动从 `../lan-monitor` 只读复制用户配置 (cols/算力单位/电费/基线), 不动原软件。

- 收集端口默认 **8788** (与 Python 版同号 —— 别同时开两个; `--port 18788` 可换)
- 矿机端 agent 上报地址: `http://<收集端IP>:8788/report` (协议与 Python 版完全一致, agent 无感)
- 拉取端口 **8790** (`IMGTOOL_PULL_PORT` 可改); 网段扫描 `IMGTOOL_SCAN_NETS` 可覆盖 (逗号分隔 CIDR)
- `lanmon.exe --selftest` — 核心链路自检, 通过打印 `selftest OK`

## 超频档位：热改 vs 下发 (2026-12-27 加)

- **⚡热改** (单卡超频弹窗「应用 (只改这张卡·不重启)」): 走 peakminer `--api-control oc`
  的运行时 profile —— 立即生效、不重启矿工, **但不持久: 矿工重启后回落 conf 档**。
  热改生效期间主列表「当前超频」列显示**运行值** (gpu_*) 并带 ⚡热改 标记
  (oc.source 含 "peakminer-API"); API 写限频 ~35-60s, 撞限频排队重放 (_OC_PENDING)。
- **下发/含全局** (主面板「应用到所选矿机」或弹窗「应用 (含全局·重启矿工)」): 写
  `/etc/imgtool-oc.conf` + 重启矿工 —— **持久化, 重启不丢**; 单卡覆盖 (gpu_*) 一并保留。
- 判别当前哪档生效: 面板行 oc.source (「运行中矿工+覆盖文件+peakminer-API」= 含热改叠加)。

## 协议兼容 (矿机/外部脚本无感切换)

- `POST /report` → `{"commands": [...]}` (重投语义/幂等标记与 Python 版逐条一致)
- `GET /` → 全量快照 JSON (rows 37 键逐键对齐, `fleet_status_gen.py` 等脚本可直接用)
- `GET /api/pool`、`POST /api/remove|reboot|shutdown|history` 形状一致
- 矿机 agent 的 `GET /api` (拉取) 与 `POST /cmd` (指令下发) 口径一致

## 验证状态

- `cargo test`: **44/44 通过** (含 Python selftest 场景移植、MAC 主键迁移、重启检测、
  增量包不覆盖遥测、超频/改名参数校验、体检打刻缓存、矿池身份解析、份额统计、
  电费梯形积分、米家 RC4 向量、CIDR 枚举、URL 解码等)
- `lanmon.exe --selftest`: **selftest OK**
- HTTP 冒烟: /report 入库、GET / 快照、/api/pool、400/404 分支 —— 见开发记录
- GUI 冒烟 (2026-12-19, `--port 8799` 与生产 Python 版并存实测): 主窗口完整渲染
  (顶栏/统计卡/14 按钮工具栏/16 列表格/电费行读到真实插排数据/远程超频改名面板),
  「功率拓扑」对话框打开正常 (插排勾选+连线列表+米家云读数)。测试实例已关闭。

## 已知差异 (相对 Python 版)

- GUI: Tkinter → egui; 功率拓扑的"自由画布连线"用 列表+连线按钮 替代 (交互语义一致:
  点插排→点矿机=连线/再点取消/勾选持久化)
- 电费 CSV 解析加了 (mtime,size) 缓存, 结果与 Python 版逐次全量读一致
- 其余行为差异以 `src/gui.rs` 头部注释与开发记录为准

## 开发备忘 (改 GUI 前必读, 2026-12-19 实测)

- **TableBuilder 放进 ScrollArea 必须显式定高 (2026-12-20 滚轮 bug 教训)**:
  `body.row()` 逐行加的单元格是绝对定位摆放, **不扩展 content ui 的 min_size** →
  ScrollArea 的 `content_size`(=min_size) 停留在视口高 → 误判"内容放得下"
  (无滚动条, max_offset≤0) → 内层滚不动 → 滚轮 delta 按 egui 规则
  (scroll_area.rs: "Clear scroll delta so no parent scroll will use it" —— 只有
  真滚动了才清零) **链给父级 ScrollArea** → 表现为"滚轮滚的是别的区域"。
  修法两步 (矿机列表/GPU 明细同款): ① `body.rows(h, n, ...)` 官方虚拟化 API
  (skip_space 预分配未渲染行高); ② 内容闭开头 `ui.set_height(表头高 + n×行距)`
  (= show_rows 同款机制, set_min_height 会 expand min_rect)。行距传 `28 - spacing.y`。
  另: egui 默认 `spacing.scroll.floating=true` 滚动条"休眠透明"(不悬停近隐形),
  已在 apply_visuals 关掉对齐 Python 常显滚动条。
- **列宽必须 `.clip(true)` (2026-12-20 列被挤掉 bug 教训)**: egui_extras 对非 clip
  列执行 `column_width = column_width.at_least(max_used_widths[i])` (table.rs:
  "Unless we clip we don't want to shrink below the size that was actually used")
  —— **内容多宽的单元格就把列撑到多宽**: 超频列的长字符串曾把列撑到 460px,
  把右侧 内存/告警/状态 三列挤出可视区。`.clip(true)` 后列宽=设定值、超宽内容
  被裁 (与 Python Treeview 一致), 且 `resizable` 拖动不受影响 (range 仍 30..INF)。
  另: 列宽合计要算上**列间距** `item_spacing.x×(n-1)` (默认 8px), 超宽时按比例
  `k = (available_width-24)/total` 缩初始宽。
- **字号映射铁律**: Python 用磅 (pt), egui 用像素 —— **egui_px = pt × 4/3**
  (9pt=12px 标签/按钮, 10pt=13.3px 表格/弹窗默认, 13pt=17.3px 卡片数值,
  15pt=20px 主标题)。全局字号在 `apply_visuals` 的 `text_styles` 里设
  (Body=13.3 / Button=12 / Monospace=12 Consolas), 逐项差异用 `.size()` 覆盖。
  字体对齐 apple_theme: 正文=微软雅黑 (msyh.ttc), 等宽=Consolas。
- **egui 0.29 API 与旧文档差异**: 换行枚举叫 `TextWrapMode` (只有 Truncate/Wrap,
  没有 None; Label 不设 wrap_mode 即不软换行); `Frame` 圆角是 `.rounding(Rounding::same(x))`
  不是 `.corner_radius()`; `TableBuilder` 用 `.id_source("x")` 不是 `.id(Id)`;
  `fonts.font_data.insert` 直接放 `FontData` 不用 Arc; chrono 的 `NaiveDate` 没有
  `with_day` (用 `from_ymd_opt`)。
- **egui Window 借用铁律**: `.open(open)` 持有 `&mut bool` 期间, show 闭包里不能再写
  `*open` (E0500/E0499) —— 闭包里只置局部 `cancel/action` 标志, show 之后统一落账。
- **验证命令**: `cargo check` 默认不编译测试目标, 要 `cargo check --tests`;
  终端里 `cargo ... | grep` 会吞退出码, 判定成败先重定向到文件再 `echo $?`。