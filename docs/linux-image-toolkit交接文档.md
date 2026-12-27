# gpu-mining-fleet-toolkit 交接文档 —— GPU 矿机集群运维（装机 / 监控 / 远程运维）

> **命名对照**：GitHub 仓库 `yijiew969-hue/gpu-mining-fleet-toolkit`（2026-12-25 由
> `linux-image-toolkit` 改名，旧地址 GitHub 自动重定向）；本机工具夹目录仍叫
> `linux-image-toolkit\`（含硬编码路径，未改名）。文中绝对路径以本机为准。

> **给谁看**：接手矿队运维/开发的人（不需要懂全部历史，照本文操作即可）。
> **什么时候读**：接手这套工具、加矿机、改镜像/监控、排查矿队问题时，先读这篇；细节按 §1.5 的指向再深入。
> **工具夹位置**：`C:\Users\<Win用户>\Desktop\linux-image-toolkit\`（⛓ 本机，没进同步盘；本文进了同步盘）。
> **最后更新**：2026-12-24（Hermes 整理，事实均经当日核实）。

---

## 0. 三十秒总览

这套工具夹 = **矿机的「造机器 + 开机自动干活 + 集中看住它」三件套**，全在 Windows 上操作：

```
 ┌─ Windows 监控机（本机，<IP> 一带）────────────────────┐
 │                                                                │
 │  ① Linux镜像定制工坊.exe (imgtool)                             │
 │     烧录前把 账户/SSH/IP/驱动/矿工/看门狗/监控代理 烘进整盘镜像   │
 │              │ 产出/定制                                        │
 │              ▼                                                 │
 │  ② 母盘 miner-os-trixie-x64-6g.img (Debian 13) + miners/ 矿工库 │
 │              │ Rufus(DD)/Etcher/dd 刷进矿机盘                    │
 │              ▼                                                 │
 │  ③ 矿机（Linux，多台）                                          │
 │     开机 → 服务链自动跑（扩容/驱动/校时/矿工/看门狗）             │
 │     agent.py 每 5s 出站上报 ──────POST /report──────►  收集端    │
 │     指令（超频/重启/关机/改名）◄────{commands:[...]}────  :8788  │
 │                                            （现生产=Rust lanmon.exe）│
 └────────────────────────────────────────────────────────────────┘
```

| 组成部分 | 是什么 | 在哪 |
|---|---|---|
| **① 镜像定制工具 imgtool** | Windows GUI（双击 exe），烧录前定制整盘 Linux 镜像；含「挖矿部署」「局域网监控」两个勾选区 | `linux-image-toolkit\Linux镜像定制工坊.exe` + `src\` 源码 |
| **② 母盘 + 矿工库 + 驱动库 + 看门狗** | 矿机操作系统母盘、peakminer 等矿工、NVIDIA 驱动、start.sh/看门狗脚本 | 桌面 `miner-os-trixie-x64-6g.img`；toolkit 的 `miners\` `drivers\` `watchdog\` |
| **③ 局域网监控（收集端）** | Windows 桌面看板：矿机列表/每卡指标/远程超频/日志收存/电费/矿池占比 | `lan-monitor\`（Python 源码基线）+ `lan-monitor-rust\`（**现生产 exe**） |

**关键数字**（2026-12 口径）：矿机每 **5 秒**上报一次；收集端口 **8788**；拉取扫描端口 **8790**；矿工全矿队 **peakminer 2.22.2**（<IP> 已升 2.22.3；<矿机5>/<矿机9> 两台跑 SRBMiner）；矿池 **prl-us.kryptex.network:8048（SSL）**；全队 ~**4.0 PH/s / 48 卡**（2026-12-24 实测 3965 TH/s；其中 <矿机4>/<矿机8> 两台当晚 ~18:30 起离线——<矿机7> 已于 21:52 恢复——按最后已知值计，在线 7 台 ≈2.3 PH/s）。

---

## 1. 新人上手路径

### 1.1 五分钟确认一切正常

1. **收集端活着吗**：任务管理器看 `lanmon.exe`（Rust 收集端，生产）；或浏览器开 `http://127.0.0.1:8788/` 应返回一大段 JSON（rows = 每台矿机的全量快照）。
2. **矿队在线吗**：看 JSON 里各行 `age`（秒）——个位数=活着；或看面板窗口。
3. **面板**：`lan-monitor-rust\启动监控Rust版.bat`（没有构建会自动构建）。没在跑就双击它。
4. 出问题时按 **§7 排查速查** 走，基本一行定位。

### 1.2 最常见的四个操作

| 想干什么 | 走哪节 |
|---|---|
| 加一台新矿机 / 重刷系统 | §3.2 |
| 改矿池、升矿工、调超频、换驱动 | §3.3 速查表 |
| 矿机不上报 / 面板数据不对 | §4.3 + §7 |
| 改监控软件本身 | §5.5 |

### 1.3 三条铁律（前人用事故换的）

1. **机器身份认 MAC 不认 IP**（DHCP 会换 IP；面板主键 MAC → machine-id → IP 自动回退）。
2. **矿机侧永远只做出站连接**，不开端口、无认证——整个方案限定可信局域网，别映射公网。
3. **掉卡先想供电和冷断电，Xid 13 才想超频**；`systemctl reboot` 救不活「GPU lost from bus」的机器，要断电（§7）。

### 1.4 权威文档分工（谁说了算）

| 问题 | 看哪份 |
|---|---|
| 这套工具怎么用、工作流 | **本文** |
| 镜像内部细节、首启机制、历史事故 | `项目文档\矿机与下载机\矿机镜像与监控系统说明.md`（44KB，最全） |
| 矿队**现在**什么状态、每台硬件/OC 台账 | 收集端 `GET /` rows（实时）+ `..\矿机运行状态说明.md`（台账）+ skill `gpu-mining-fleet-monitoring` 的 `references\fleet-baseline-2026-12.md`（最新基线） |
| 排查手册（按「5 分钟出结论」排序） | `Desktop\miner-fleet\docs\故障排查清单.md`、`Xid错误对照.md` |
| 全部踩坑与操作规程（活文档，一直在长） | skill `gpu-mining-fleet-monitoring`（Hermes 侧） |
| 早期运维快照（已过时，仅考古） | `矿机运维交接-20261025.md` |

### 1.5 读序建议

本文通读 → 要动镜像读《矿机镜像与监控系统说明》§一 → 要动监控读 `lan-monitor\README.md` + `lan-monitor-rust\README.md` → 要排查读 skill。

---

## 2. 目录与文件地图

### 2.1 工具夹（`C:\Users\<Win用户>\Desktop\linux-image-toolkit\`）

```
linux-image-toolkit/
├── Linux镜像定制工坊.exe        # ★ GUI 主程序（自包含，双击即用；dist\ 有同构建物）
├── Linux镜像定制工坊.exe.bak-*  # 旧版备份
├── 启动工具.bat / 用源码启动.bat  # 无 exe 时回退 src\run_gui.py（需 Python）
├── src/                        # 源码（二次开发/命令行）
│   ├── run_gui.py              #   GUI 入口（--selftest 打包自检）
│   ├── imgtool/                #   核心包: gui/cli/session/image/diskimg/ext4read/
│   │   │                       #   inspect/drivers/catalog/plan/apply/netcfg/
│   │   │                       #   diskopt/kmod/crypt/gpu/mining/monitor/agent
│   │   └── agent.py            #   ★ 写进矿机镜像的监控代理源码（打包必须随带）
│   ├── tests/                  #   445 个测试（基线 4 失败 1 错 50 skip，见 §3.6）
│   └── tools/                  #   e2fsprogs（debugfs/e2fsck；exe 已内嵌）
├── miners/                     # ★ 矿工库：子文件夹=整夹带入镜像
│   ├── peakminer/peakminer     #   PeakMiner 2.22.2（md5 5daf458f…，全队同版）
│   └── README.txt              #   放置约定（只认 ELF；已知模板 t-rex/lolMiner/…）
├── miners-archive-2.19.1/      # 旧版归档（移出扫描目录防误选，别删别用）
├── drivers/                    # 驱动库：NVIDIA-Linux-x86_64-610.57.04.run（3070M 等全系）
├── watchdog/                   # ★ 矿机侧脚本的源稿
│   ├── start.sh                #   矿工启动脚本模板（烘进 /opt/miner/start.sh）
│   ├── imgtool-miner-watchdog  #   完整版看门狗（→ /usr/local/sbin/）
│   ├── imgtool-cardguard / fancurve / latguard (+.service)  # 辅助守护
│   └── *.bak-* / *_patch*.py   # 历史版本与补丁脚本
├── lan-monitor/                # ★ 监控收集端（Python 源码基线 + 打包 exe）
│   ├── minermon.py             #   主程序（Tkinter，175KB；--selftest 自检）
│   ├── apple_theme.py          #   Apple HIG 主题（颜色全走 at.THEME）
│   ├── energy_bill.py / mijia_stats.py / pool_stats.py / powermap_ui.py
│   │                           #   电费 / 米家云电量 / 矿池占比 / 功率拓扑
│   ├── stale_history.py        #   30s 采样 + 僵死检测
│   ├── fleet_status_gen.py     #   刷新《矿机运行状态说明.md》快照章节
│   ├── wol.py                  #   WoL 魔法包（唤醒矿机）
│   ├── 局域网矿机监控.exe       #   PyInstaller 打包版（生产现在跑 Rust 版，见 §5.1）
│   ├── 启动监控.bat             #   源码启动（单实例守卫：8788 被占即退出）
│   ├── logs\                   #   矿机日志按 <IP>_<主机名>.log 落盘（Python 版目录）
│   ├── _archive_web_20261027/  #   旧 Web 层（Flask 8789）已归档，不再维护
│   └── *.bak-*                 #   历次改版备份（appleui/oc/pull/… 命名即事由）
├── lan-monitor-rust/           # ★ Rust 重写版（现生产收集端）
│   ├── src/ (core/server/poller/health/shares/history/pool/energy/mijia/powermap/gui/crash)
│   ├── build.bat               #   一键构建（自动找 mingw + 修 TMP）
│   ├── .cargo/config.toml      #   ★ 别删：注入 Windows 格式 TMP 六件套（否则链接失败）
│   ├── 启动监控Rust版.bat       #   双击即跑（无构建先构建）
│   └── target/release/         #   lanmon.exe + 运行状态文件（logs/ pull.log
│                               #   cols.json energy*.json hs_units.json 都在这，
│                               #   与 Python 版目录完全隔离）
├── dist/                       # imgtool 构建产物
└── build/ build-imgtool.log    # PyInstaller 中间产物
```

### 2.2 工具夹之外的关键文件

| 路径 | 是什么 |
|---|---|
| `C:\Users\<Win用户>\Desktop\miner-os-trixie-x64-6g.img` | **母盘**（6GB，Debian Trixie 13；已升级到矿队规格：peakminer 2.22.2 扁平布局 + 完整看门狗 + agent + 离线 deb + r8125.ko + DHCP 网络配置） |
| `D:\temp\img-backup\miner-os-trixie-x64-6g.img.bak-20261206` | 母盘升级前备份（旧栈：HK 池/2.19.x/最小看门狗） |
| `D:\BaiduSyncdisk\Hermes备份同步\矿机运行状态说明.md` | **每台机器台账**（硬件/软件/OC/已知问题）；「当前快照」节可由 `fleet_status_gen.py` 自动刷新 |
| `D:\BaiduSyncdisk\Hermes备份同步\项目文档\矿机与下载机\矿机镜像与监控系统说明.md` | 镜像+监控最全说明（含 BIOS 设置、首启机制、历史事故） |
| `C:\Users\<Win用户>\Desktop\miner-fleet\` | 矿机集群工具集 **git 仓库**（docs\故障排查清单.md、Xid错误对照.md、miners\ 约定） |
| `C:\Users\<Win用户>\`（桌面用户目录） | 历史补丁/运维脚本：`img_patch_full.py` `fix_image_upload.py` `fix_symlink2.py` `select_debs.py` `download_debs.py` `embed_debs.py` `verify_debs.py` `deb_plan.json` `debs\`(42 deb) `imgtool-timefix` `deploy_netconsole.py` `netconsole_listener.py` `netconsole\` `flash_range.py` `verify_flash.py` `fix_usb_grub.py` `pm2192.bin` 等（详见《矿机镜像与监控系统说明》§七） |
| `C:\Users\<Win用户>\AppData\Local\hermes\scripts\` | Hermes 侧自动化：`miner_failover.py`（矿池自动切换阶梯）、`fleet_alert.py`（静默巡检告警）+ 各自 state.json |
| **GitHub** | **`https://github.com/yijiew969-hue/gpu-mining-fleet-toolkit`**（2026-12-24 上传，public；**2026-12-25 由 `linux-image-toolkit` 改名为 `gpu-mining-fleet-toolkit`**，旧地址 GitHub 自动重定向）：工具夹整套的脱敏镜像。**脱敏全经 git clean filter**（本地工作区保留真值，克隆/下载得到占位符版）：米家令牌在库外（mienergy/session.json）、钱包地址→`<PRL钱包>`、SSH 账密→`<SSH用户>`、Win 路径→`<Win用户>`、内网 IP→`<IP>`、MAC→`<MAC>`、矿机主机名→`<矿机N>`/`<Win主机>`、美国 VPS 地址→`<VPS>`；`drivers/*.run`（442MB>GitHub 单文件限制）与 logs/备份/归档/target 不进库；`docs/` 内含本文与《矿机镜像与监控系统说明》副本 |
| `C:\Users\<Win用户>\Desktop\项目文档` | junction → 百度同步盘 `项目文档\`（跨设备同步） |
| skill `gpu-mining-fleet-monitoring` | 全部操作规程与踩坑（含 `references\fleet-baseline-2026-12.md`、`scripts\mijia_plug_cold_revive.py`） |

---

## 3. 工作流 A —— 挖矿系统修改（镜像侧）

### 3.1 两条修改路线

| 路线 | 适用 | 做法 |
|---|---|---|
| **A1：imgtool GUI（常规）** | 日常定制：新镜像、批量装机、改账户/IP/主机名、挖矿部署、超频烘焙、勾监控 | 双击 `Linux镜像定制工坊.exe` → 选镜像 → 自动分析（概览页看发行版/SSH/网络管理器/解释器/编译依赖/根分区剩余）→ 各页签配置 → 「应用」（就地改镜像，强制 e2fsck 校验，不过不写回） |
| **A2：母盘 + 脚本注入（队级变更）** | 要复刻实机**扁平布局**（`/opt/miner/peakminer` + `/opt/miner/start.sh`）的变更——工具包 CLI 的 `--mine-bin` 走的是嵌套布局 `/opt/miner/peakminer/`，与实机不同 | 写 scratch 脚本用 `Session + ChangePlan` 直接注入（先例：`upgrade_img.py` 2026-12-06 全队升级），e2fsck 校验 + 读回 md5 |

命令行等价物（在 `src\` 下，需 Python）：

```
python -m imgtool analyze <镜像>
python -m imgtool customize <镜像> --user admin --password <密码> --ssh --ip <IP>/24 ...
python -m imgtool batch <源镜像> --subnet 192.168.2.x --start 10 --count 5 --user admin ... \
    --hostname rig --expand --usb-opt -o ./batch-out      # 批量: rig-10/rig-11…
# 挖矿部署参数: --mine-bin miners/peakminer/peakminer --pool stratum+ssl://prl-us.kryptex.network:8048 \
#   --wallet <钱包> --algo pearl --oc-core 1200 --oc-mem 8100 --oc-power 150 [--no-watchdog]
```

**改镜像前必备份**（或 `-o` 输出副本）；预设（账户/IP/挖矿参数）可存 `%LOCALAPPDATA%\imgtool\presets.json`（密码 DPAPI 加密，绑 Windows 账户）。

### 3.2 标准流程：上一台新矿机（最常用）

1. **定制母盘**（或直接用已升级的母盘）：imgtool 里填 主机名 / 静态 IP（或留 DHCP）/ 挖矿部署（矿工=peakminer，池=prl-us:8048 SSL，钱包，`--algo pearl` 或 quantus）/ 超频（可留空，上线后面板远程下）/ 勾「局域网监控」填收集端地址 `http://<监控机IP>:8788`。
2. **刷盘**：Rufus 选 **DD 模式** 或 balenaEtcher 或 `dd`。**不要用 Ventoy**（只当文件放，分区不成块设备）。
3. **BIOS 三项**：Secure Boot=Disabled、Fast Boot=Disabled、启动模式按机器（UEFI 选带 `UEFI:` 前缀的启动项；不认盘换后置 USB 2.0 口）。
4. **首启**（预期 3-8 分钟，别急）：firstboot 生成主机名/扩分区 → netfix 网络自愈 → 内置 42 deb 离线装编译链 → 编译安装 NVIDIA 驱动（写标记 `/var/lib/imgtool-gpu-installed`，**含卡数**，换卡数不同的机器自动重装）→ timefix 校时 → minerd+看门狗 → agent 上线。
5. **上线确认**：面板出现该行（主键=MAC）；矿机侧 `nvidia-smi -L`、`curl -s 127.0.0.1:4068/summary`。
6. **主机名**：首启会生成 `miner-xxxx` 式名字；要队内规范名就在面板「远程改名」或刷前 `--hostname`。
7. **网卡坑**：新板载 2.5G（RTL8125）镜像已烘 r8125.ko 自启加载；更老的怪网卡先插 USB 千兆网卡顶上线，再 `apt install <chip>-dkms`。
8. **排障入口**：不上线先看 U 盘 EFI 分区根的 `NETFIX.TXT`（netfix 写的诊断：有没有有线网卡/有没有 IP）。

### 3.3 常用修改速查表

| 要改什么 | 改哪里 | 怎么生效 |
|---|---|---|
| **矿池节点** | 矿机 `/opt/miner/start.sh` 的 `POOL=`（**不是** `/opt/miner/peakminer/start.sh`） | `sed` 替换后 `sudo systemctl restart imgtool-minerd`。全队统一 **prl-us**（prl-hk 从矿机房完全不通，事故会伪装成硬件故障：在线、卡好、利用率 0、池双 0） |
| **升级矿工** | ① `miners/<名>/` 放新二进制（供以后刷镜）② 逐台替换 `/opt/miner/` 下的二进制 | 矿机间常不互通，二进制经 Windows 中转两跳。升级前按「卡代」过滤 release notes（30 系对 50 系专用改动零收益）；<IP> 类 apt/自编译混装机先核对 `libcuda.so.1` 指向 == 内核模块版本，否则 BDF 模式报 "CUDA enumeration returned 0 GPUs" |
| **超频（烘焙）** | imgtool 挖矿部署页 → start.sh 内 `nvidia-smi -lgc/-lmc/-pl` 逐卡执行 | 看门狗每次重启自动重放；负值=降频省电 |
| **超频（运行时）** | 面板选中矿机 → 填参数 → 「应用到所选矿机」 | 立即逐卡生效 + 写矿机 `/etc/imgtool-oc.conf`（**优先于烘焙值**，重启沿用，远程改参持久化）；日志 `/tmp/imgtool-oc.log` |
| **看门狗行为** | `watchdog\imgtool-miner-watchdog` → 注入 `/usr/local/sbin/` | 见 §3.4 |
| **NVIDIA 驱动** | `drivers\` 丢新 .run；镜像勾选预置 | 首启编译安装（需镜像内有 headers+gcc；概览页会标注）；日志 `/var/lib/imgtool-logs/gpu-install.log`，标记 `/var/lib/imgtool-gpu-installed` |
| **上报地址** | 矿机 `/etc/systemd/system/imgtool-agent.service.d/server.conf` 的 `IMGTOOL_AGENT_SERVER` | 换监控机/端口时改这里 + restart agent |
| **主机名/显示名** | 面板远程改名（写 `/etc/imgtool-name.conf`）或刷前 `--hostname` | 矿工名默认=设备名（`钱包.$(hostname)` 上报名） |
| **风扇曲线** | `imgtool-fan.service`（NVML 直控，无 X；3070m 实测支持，台式卡可能 NOT_SUPPORTED） | 底 70%、每高 1℃ 加 3%、≥80℃ 满转；日志 fan.log |
| **校时** | `imgtool-timefix.service`（HTTP Date 头校时，绕开被 Clash fake-ip 劫持的 NTP） | 必须 `Before=imgtool-agent.service`（时钟回跳会让 agent 停发状态包→面板「在线但 0 卡」） |

### 3.4 矿工库与看门狗机制

**矿工库约定**（`miners\README.txt`）：子文件夹 = 整夹复制进镜像（依赖库一起带）；只识别 x86_64/arm64 ELF；已知命令行模板 PeakMiner/t-rex/lolMiner/nbminer/gminer/xmrig，未知矿工留参数位待补填；币种内置 PRL(Pearl)/QTC(Quantus)，默认池 Kryptex 美国节点。

**看门狗（systemd 镜像 = 完整版，实机验证）**，三层：

1. **进程退出 → 5s 拉起**（`imgtool-minerd.service` Type=simple / Restart=always / RestartSec=5 / Nice=-5）。
2. **无端掉卡 → 自动降频惩罚**：归因认四种签名（`GPU lost from the bus` / `fallen off the bus` / `Xid 13|31|43|79`；**不含 Xid 154**——那是邻居卡的通知，算进来会罚好卡）；写 `/etc/imgtool-oc-penalty`，start.sh 拼参数时扣减；**单卡掉只降那张、多卡同掉降全局**。Xid 13 = 那张卡超频过头，必须单卡降。
3. **启动即故障连续 3 次 → `systemctl reboot`**（限速 REBOOT_GAP=1800s、MAX_REBOOTS=3 封顶）。

非 systemd 镜像回落进程级守护（退出 15s 拉起）。矿池断连重连由矿工内部处理；首启驱动编译期间矿工失败数轮属预期（看门狗会重试到 CUDA 就绪）。**devfee 坑**：peakminer 2.22.2 在 devfee 被屏蔽 ≥1800s 且挖矿健康时 worker 自杀（exit code 71）——重启即恢复。

### 3.5 安全重启矿工（改完 watchdog/OC 必须重启时）

直接 `systemctl restart imgtool-minerd` 可能把卡搞成 `sm=0` → 全卡退役 → 看门狗数满 → 整机重启（掉线 8-10 分钟）。安全顺序：

```bash
sudo nvidia-smi -rgc -rmc        # ① 先复位核心/显存回默认态
sleep 3
sudo systemctl stop imgtool-minerd
sleep 8                          # ② 等驱动完全释放上下文
sudo systemctl start imgtool-minerd
sleep 20; curl -s 127.0.0.1:4068/summary | head -c 200   # ③ 确认真在算
```

刚冷启动完的机器风险最高，批量部署分批推，每批看一眼 4068/summary 再推下一批。另：`systemctl stop` 只杀主进程，start.sh/矿工子进程可能残留 → 换二进制报 `Text file busy` 时用 `pkill -x`（`pkill -f` 会杀掉自己的远程 shell）。

### 3.6 重新打包 exe 与测试（开发者）

**imgtool exe 必须 Python 3.14 构建**（`compression.zstd` 是 3.14+ stdlib；3.11 构建的 selftest 必挂）：

```
cd src && uv venv <dir> --python 3.14.7 && uv pip install --python <venv>\Scripts\python.exe pyinstaller
pyinstaller --noconfirm --onefile --windowed --name "Linux镜像定制工坊" \
  --add-data "<TK>/src/tools;tools" --add-data "<TK>/src/imgtool/agent.py;imgtool" \
  --add-data "<TK>/watchdog/imgtool-miner-watchdog;watchdog" \
  --hidden-import compression.zstd src/run_gui.py
"dist\Linux镜像定制工坊.exe" --selftest    # 失败看 %TEMP%\imgtool-selftest.err
:: 产物拷回工具夹根目录（根目录旧 exe 有 .bak）
```

- `--add-data` 必须绝对路径；`agent.py` 是写进镜像的代理源码，必须随包。
- 测试基线：`cd src && TMP=D:/temp TEMP=D:/temp python -m unittest discover -s tests` → **445 tests / 4 failures / 1 error / 50 skipped**（4 个 test_lanmonitor + 1 个 test_gpu 是既有失败，别当回归修；TMP 指空闲盘）。
- 监控收集端打包见 §5.5。

---

## 4. 工作流 B —— 上机自动汇报（矿机侧）

### 4.1 开机服务链

| 服务 | 何时跑 | 干什么 | 幂等标记/日志 |
|---|---|---|---|
| `firstboot.service` | 首启 | 生成唯一主机名 + 扩根分区 | — |
| `imgtool-expand.service` | 每次开机（幂等） | 扩根分区到盘尾/剩余 N%（growpart→sfdisk→parted 链） | 百分比模式写 `/etc/imgtool-expand.done`（改百分比要删标记）；日志 `/tmp/imgtool-expand.log` |
| `imgtool-netfix.service` | 首启+异常时 | 网络自修复（DHCP 异常重置网卡）+ U 盘 EFI 分区写 `NETFIX.TXT` 诊断 | — |
| `imgtool-deps-offline.service` | 首启 | 内置 42 deb 离线装 gcc/headers（补建 `/lib/modules/<ver>/build`、`linux-kbuild` 软链） | 成功自删 deb；日志 `/var/lib/imgtool-logs/deps-offline.log` |
| `gpu-driver-install.service` | 首启/卡数变化 | 编译安装 NVIDIA 驱动（**只此一个安装服务，别再加第二个**） | `/var/lib/imgtool-gpu-installed`（含卡数）；`gpu-install.log` |
| `imgtool-r8125.service` | 每次开机 | 加载板载 2.5G 网卡模块（幂等） | — |
| `imgtool-timefix.service` | 每次开机（**Before=agent**） | HTTP Date 头校时（NTP 被 fake-ip 劫持） | `timefix.log` |
| `imgtool-minerd.service` | 每次开机 | start.sh → peakminer（ExecStart=看门狗） | `/var/lib/imgtool-logs/miner.log` |
| `imgtool-agent.service` | 每次开机 | **监控上报代理（核心）** | Type=simple + Restart=on-failure |
| 内核级兜底 | — | 硬件看门狗 `RuntimeWatchdogSec=10`(softdog) + `hung_task 120s` + `panic=10` | 死机 30-40s 自动重启 |

### 4.2 agent 上报协议（`/opt/imgtool-agent/agent.py`）

- **每 5 秒** `POST http://<收集端>:8788/report`，响应 `{"commands": [...]}` 带回指令（超频/重启/关机/改名/历史）。
- **上报内容**：主机名、卡数、每卡 温度/核心频率/显存频率/风扇/功耗/占用、PCI 总线地址 + ACPI 槽位（riser 布局按总线号对槽位）、算力（解析矿工日志 MH/s）、日志增量、CPU 温度/占用/内存、驱动信息。
- **身份行**（币种/钱包/worker）：优先从 `/proc/<pid>/cmdline` 取 `--pool/--wallet/--algorithm`（peakminer 用 `--coin`、SRB 用 `--algorithm`）；收集端再兜底解析日志。日志解析要读**尾部→中部→轮转文件 .1** 三层（身份行只在矿工启动时打印，可能埋在 26MB 日志中间）。
- **主键**：MAC（去收集端那块网卡，跳过 Wi-Fi 随机 MAC）→ machine-id → IP 自动回退；收集端首次见到 MAC 会整体接管旧 IP 行（历史不丢），同名幽灵行离线 1h 自动清（全离线时不动手）。
- **只做出站**、无认证、仅限可信局域网；矿机侧无需开端口、无需 python3 之外依赖（镜像缺 python3 会告警但不影响挖矿）。
- 代理异常/收集端不可达只重试不崩溃，与挖矿进程完全隔离。

### 4.3 「不上报 / 报错数据」排查

**整台不上报**（按序）：
1. 矿机 IP ping 通？（Windows 上 ping 失败可能收到的是**本机 ARP 的 ICMP**，不算数；硬判据 `echo > /dev/tcp/<ip>/22`）
2. SSH 能进？（Debian 矿机 `<SSH用户>@<ip>` + 密钥 `~/.ssh/id_<矿机9>`；<矿机9> 用 **root** + 同一密钥）
3. `systemctl status imgtool-agent` + `journalctl -u imgtool-agent`
4. `IMGTOOL_AGENT_SERVER` 配置对不对（server.conf drop-in）
5. 收集端 8788 在听？矿机与收集端同网段？
6. 全队同时挂 → 先查**路由器 DNS**（PassWall2 xray 死 → dnsmasq 上游 15353 无人听 → 全网 DNS 灭；口诀见 baseline 追加9）。

**在线但 0 卡 / 无算力**：
- 时钟回跳（timefix 没跑在 agent 前）→ `systemctl restart imgtool-agent`；
- NVML 库/内核模块版本错配（apt 驱动包 vs 自编译模块混装）→ 上机跑 `nvidia-smi`，报 mismatch 就对齐 `libnvidia-ml.so.1`（<IP> 先例）；
- 驱动没装好 → `cat /var/lib/imgtool-gpu-installed`、`gpu-install.log`、`ls -l /lib/modules/$(uname -r)/build`。

**面板缺卡/功率但算力正常** = agent 的 gpu_list() 靠 nvidia-smi，先上机验证 nvidia-smi（§4.3 第二条）。

### 4.4 其他机侧机制

- **netconsole**（死前最后遗言）：矿机内核日志 UDP 6666 推到 `C:\Users\<Win用户>\netconsole_listener.py` → `netconsole\<ip>.log`；部署脚本 `deploy_netconsole.py`（网卡名自动探测，矿机侧是 `enp2s0` 不是 eth0；目标 MAC 写死，换网卡要同步改）。「静默死亡」类故障靠它定性（正常关机 vs 断电 vs 死机）。
- **U 盘写入友好**：矿工日志经代理存到 Windows，配合磁盘寿命优化（journald 进内存、/tmp 与 /var/log tmpfs、noatime、禁 swap、屏蔽 apt 定时器）→ 稳态下 U 盘只剩每次开机 KB 级写入；首启驱动编译约 200MB 一次性写入属例外。
- **U 盘矿机通病**：大块写入可能掉线（SM328x 主控实测两次）；「GPU lost + 软重启卡死」的机器断电才救得回来（§7）。

---

## 5. 工作流 C —— 监控软件怎么运作（Windows 侧）

### 5.1 现状：哪个是生产（重要）

| 版本 | 状态 | 说明 |
|---|---|---|
| **Rust 版 `lanmon.exe`** | ★ **现生产收集端**（2026-12-20 起常驻，端口 8788） | `lan-monitor-rust\`；egui 界面；**同一套协议/行为/口径**，矿机 agent 无感；运行状态文件全落在 `target\release\` 旁边（logs/、pull.log、cols.json、energy*.json、hs_units.json），与 Python 版目录完全隔离；首次启动自动从 `..\lan-monitor` 只读复制用户配置 |
| **Python 版 `minermon.py`** | 源码基线 + 备份（Tkinter + Apple HIG 主题） | `lan-monitor\`；`启动监控.bat` 有单实例守卫（8788 被占即退出，crash.log 里 12-22 那条就是让位退出，不是故障）；exe 副本在但生产不跑它 |
| 旧 Web 层（Flask 8789） | **已归档**（`_archive_web_20261027\`） | 旧文档里「启动Web监控.bat / 8789」的说法已过时 |
| 8799 端口 | 不是监控 | 是 `C:\Users\<Win用户>\mienergy\powermap\server.py`（米家功率拓扑服务，另一套东西） |

两版可并存（端口错开即可，`--port`）。**协议兼容契约**（改任何一边都要守）：`POST /report` → `{commands:[…]}`（重投语义/幂等标记逐条一致）；`GET /` → 全量快照 JSON（rows 37 键逐键对齐，`fleet_status_gen.py` 等脚本直接依赖）；`GET /api/pool`、`POST /api/remove|reboot|shutdown|history` 同形状；矿机侧 `GET /api`（拉取）与 `POST /cmd`（指令）口径一致。

### 5.2 面板功能清单

- **矿机列表**：矿机名/IP/卡数/实时算力（矿工日志解析 MH/s）/矿池算力+占比/超频/CPU 温度·占用/内存/告警/状态。
- **GPU 明细**：每卡 温度/核心频率/显存频率/风扇/功耗/占用 + PCI 总线 + ACPI 槽位。
- **矿池占比**：本机日志读数 vs 矿池记录交叉验证；占比 <85% 或 >115% 进体检标「存疑」；身份自动从日志/agent 解析，矿机端零改动；支持 Kryptex/HeroMiners/2miners，90s 缓存。
- **远程超频**：核心/显存锁频、功耗上限 → 立即逐卡生效 + 写 `/etc/imgtool-oc.conf` 持久化（见 §3.3）。
- **远程改名 / 重启 / 关机**；**日志收存**：矿机日志实时落 `logs\<IP>_<矿机名>.log`（矿机断电重启不丢历史）。
- **体检与告警**：日志规则正则 + 体检结论；算力类与硬件类告警着色粒度不同；告警带「什么时候」。
- **电费统计**：米家插排累计度数 + 本地功率积分（梯形积分），峰谷加权计价（8-21 时为峰、其余为谷，谷价默认峰价−0.3，「电费设置」可改）；区间查询与重新计费；基线 `energy_baseline.json`。
- **僵死检测**：30s 采样历史 + 防误判三连检（上报中断 600s / 算力归零 900s 口径；**自动重启已硬禁用**，防误报）。
- **崩溃现场**：收集端崩溃写 `crash.log`（含端口被占的自愈提示）。
- **矿机主键 MAC**：IP 变了行不分裂（§4.2）。

### 5.3 启动 / 停止 / 自检

```
:: 生产（Rust）
lan-monitor-rust\启动监控Rust版.bat        # 无构建先自动 build.bat
lan-monitor-rust\lanmon.exe --selftest    # 通过打印 selftest OK
lanmon.exe --port 18788                   # 与生产并存换端口

:: 源码基线（Python）
lan-monitor\启动监控.bat                    # = python minermon.py（单实例守卫）
python minermon.py --selftest
```

- 收集端窗口顶部显示**收集端地址**（如 `0.0.0.0:8788`）——这是矿机上报地址，不是网页。
- **必须脱离终端启动**（双击 bat/exe；关窗口=停收集端）。
- 矿机端要改的只有 `IMGTOOL_AGENT_SERVER=http://<收集端IP>:8788`。

### 5.4 数据核对口径（判断「矿队到底什么状态」）

1. **唯一权威 = 收集端 `GET /` 的 rows**（agent push，活行 age 3-4s）；`fleet_status_gen.py` / `miner_failover.py` / `fleet_alert.py` 全读它。
2. **别只看面板行**：st.json 面板行 ≠ 全矿队（曾有 <IP>/<IP> 正常上报但不在旧快照里）；核对真实状态 = rows + `lan-monitor-rust\target\release\logs\` + 路由器 conntrack（SSH root@<IP>，密钥 id_<矿机9>；`/proc/net/nf_conntrack` 看池流量走没走 VPS 专用隧道）。
3. **别信 ping 和网口灯**（§4.3）；**别被 pull.log 误导**（<IP> 离线时它刷「拉取失败」像全网挂了）。
4. 汇报「各机算力+超频参数」不要只读面板（面板没有实测频率和 OC 配置）：每台 SSH 打 `127.0.0.1:4068/summary` + `/etc/imgtool-oc.conf` + `/etc/imgtool-oc-penalty`，配置≠实测，用 API 的 `core_clock_mhz` 反证。

### 5.5 改监控端 / 重打包

**Python 版**：改 `minermon.py`（改前留 `.bak-事由-日期`）→ 重打包 `pyinstaller --noconfirm 局域网矿机监控.spec`（hermes venv；注意 py3.14 坑同 §3.6）→ exe 只是副本，**生产习惯跑源码/或直接跑 Rust 版**。Apple HIG 主题细节与踩坑：skill `gpu-mining-fleet-monitoring` → `references\apple-theme-ui.md`；回滚锚点 `*.bak-appleui-20261210`。

**Rust 版**：
- 环境（本机已装好）：rustup `stable-x86_64-pc-windows-gnu` + winlibs mingw64（winget `BrechtSanders.WinLibs.POSIX.MSVCRT`）。
- **`.cargo\config.toml` 别删**：Hermes 终端给 bash 注入 MSYS 风格小写 `tmp` 变量，mingw 工具链命中它报 `Cannot create temporary file in C:\c\...`；该文件 `[env] force=true` 注入 Windows 格式 TMP/TEMP/TMPDIR 及小写变体六件套。
- 构建：`build.bat`（双击，自动找 mingw + 修 TMP）或手动 cargo（PATH 要含 `~/.cargo/bin` 和 mingw64\bin）。验证：`cargo test`（基线 **44/44**）+ `lanmon.exe --selftest`。
- 改 GUI 前读 `lan-monitor-rust\README.md` §开发备忘（TableBuilder 定高/列 clip/字号映射 px=pt×4/3/egui 0.29 API 差异/Window 借用铁律——全是踩过的坑）。

### 5.6 Hermes 侧自动化（都在跑，接手的人要知道有它们）

| 东西 | 位置 | 干什么 |
|---|---|---|
| `miner_failover.py` | `~\AppData\Local\hermes\scripts\`（10 分钟 no_agent cron） | 矿池端点自动切换阶梯：stale%+pool.connected 连续 2 轮才动；改 start.sh POOL= + 安全序列重启；**有回切**（稳定 N 轮切回主端点）；每台每小时最多切 1 次；state JSON 记录；`%TEMP%\miner_failover.off` 人工一键停手 |
| `fleet_alert.py` | 同上（静默 cron） | 巡检告警：离线/卡数少于基线/算力<基线80%（连续2次）/health bad/卡≥85℃；Xid 只报**增量**（首轮记基线，state JSON 跨 tick）；正常时输出空=不发消息 |
| `fleet_status_gen.py` | `lan-monitor\` | 刷新 `..\矿机运行状态说明.md` 的「当前快照」节（`--dry-run` 只打印）；EXPECT 表判「缺卡」 |
| 米家插座冷断电 | skill `scripts\mijia_plug_cold_revive.py` | `python <mienergy venv python> scripts\mijia_plug_cold_revive.py <did> <名字关键字> [断电秒]`；先 get_devices 核对 did↔名字不符即中止。**2026-12-22 起用户指令：暂停一切动插座的行为**（冷断电复活暂停、上电改手动）；旧 did↔名映射作废，查全表跑该脚本 |
| netconsole 接收端 | `C:\Users\<Win用户>\netconsole_listener.py` | UDP 6666 落盘；机器重启后需手动再起 |

---

## 6. 矿队快照与访问速查（2026-12-24 晚实测口径）

> 实时状态看收集端 `GET /` rows；逐台硬件/OC 台账看 `..\矿机运行状态说明.md`（快照已由 fleet_status_gen.py 刷到 12-24）；最新基线看 skill `references\fleet-baseline-2026-12.md`。
> **矿队在流动**（用户频繁挪卡/改名/换 IP）：12-24 实测 <矿机6> 在 <IP>（4 卡 PeakMiner 409 TH/s）、<IP> 无行、<IP> 扩到 4 卡 676 TH/s、<矿机9> 4 卡 263 TH/s、三台 3070 机 ~18:30 起离线。本表记**访问方式与稳定怪癖**；卡数/名字/算力以面板为准。

### 6.1 机器表（访问方式 + 怪癖）

| IP | 名 | 卡/矿工 | 访问 | 怪癖备忘 |
|---|---|---|---|---|
| <IP> | <矿机1> | 9 卡槽位（8×3070L+5050）；**12-24 只报 6 卡**（417 TH/s） | `<SSH用户>@` 密码 <SSH用户> 或密钥 | 0D 位历史不枚举；DEFAULT_WALLET 钱包就是它的；带降频惩罚（penalty_gpu/penalty_global） |
| <IP> | <矿机2> | **4 卡**（12-24 实测 676 TH/s，从 2 卡扩容），peakminer **2.22.3** | 密钥 | apt/自编译混装机：libcuda/libnvidia-ml 三件套已对齐 610.57.04，580 apt 包已 hold；GSP 固件丢过→已有 `imgtool-nvidia-fw-heal.service` 开机自愈 |
| <IP> | <矿机3> | 8 卡槽位、**现挖 5 卡**（03/04/05 三卡硬件阵亡，348 TH/s） | 密钥 | 三卡同槽位齐死→疑 riser/供电线/PSU 轨；**没配来电自启**，断电后要用 WoL（`wol.py`，MAC <MAC>） |
| <IP> | **<矿机6>**（原名 <矿机5>） | **4 卡 PeakMiner 2.22.2**（12-24，409 TH/s，fixed 2850/1750×3 + 显存 810） | 密钥 | 旧 <矿机5> = 5050+5060Ti SRBMiner 是历史（SRB 不打印身份行→矿池列靠 agent 从 cmdline 取）；**名字/卡数会漂移，以面板为准** |
| <IP> | <矿机4> | 8×3070M（最后已知 520 TH/s；**12-24 ~18:30 起离线**，TCP 22 不通） | 密钥 | 0b:00.0 弱体质卡（Xid 13 惯犯），全局偏移前要单卡降 |
| <IP> | <矿机6>（旧） | **收集端无行**（12-20 起离线/摘除） | 密钥 | B 板惯犯：2F=头号嫌疑（riser/供电线/B 板供电三处检修欠账）；「GPU lost+软重启卡死」=直接冷断电；摘卡姿势=冷断电后**趁健康** sysfs remove；摘除不跨重启 |
| <IP> | <矿机7> | 8×3070M（557 TH/s；**12-24 18:29 正常关机、21:52 恢复上线**） | 密钥 | PCI 枚举 9 / 识别 8（旧疾）；**磁盘为 10-17 构建的 <矿机8> 镜像**（SSH host key 变过），当晚已把 name-conf/hostname/矿池 worker 改回 <矿机7>；**主交换机原口 link 闪断**（直连时每 5-10 秒 down/up 一轮、双灯齐闪，17 分钟 carrier_changes 22 次），现接二级交换机稳定 |
| <IP> | <矿机8> | 8×3070M（最后已知 557；**12-24 ~18:30 起离线**，TCP 22 不通） | 密钥 | 稳定 |
| <IP> | <矿机9> | **4 卡 263 TH/s**（12-24 实测；旧登记写单卡 5050，以面板为准） | **root@** + `~/.ssh/id_<矿机9>`（没有 <SSH用户> 用户） | 服务名 `miner`；4068 API 常返回 0；收集端行 key=IP（老 agent 无 MAC） |
| <IP> | <矿机10> (<Win主机>) | 1×4080S，**WSL Ubuntu-22.04 内 peakminer**（~216 TH/s） | Windows 本机 | 见 §6.3 专段 |
| <IP> | <AI服务器> | 7900 XTX（QTC/krig）；12-24 面板 0 TH/s / 0 卡 | 见 AI 服务器档案 | 也在收集端 rows 里；krig 面板不解析 |
| <IP> | 路由器 | OpenWrt + PassWall2 | root@ + id_<矿机9> | DNS 链/矿池流量隧道/conntrack 都在这查 |

**SSH 通道通式**：Debian/Ubuntu 矿机 `<SSH用户>@<ip>` + `~/.ssh/id_<矿机9>`（root@ 反而不行）；Windows 侧用 plink/pscp（`矿机运维交接-20261025.md` §八有命令模板）。

### 6.2 命名与身份陷阱

- **<矿机5> / <矿机6> / <矿机9> 三台名字极像、配置全不同**（且**名字会迁移**：12-24 实测 <IP> 上报为 <矿机6> 4 卡、<IP> 无行、<矿机9> 4 卡）——用户报机型必须落到 IP；只知道配置特征时先全网扫卡型：`nvidia-smi --query-gpu=name --format=csv,noheader | sort | uniq -c`。
- 用户会用「那个插了 5060ti 的」「<矿机6>」指代某台，先按 IP 确认再动手。
- **显卡身份只记 UUID 不记槽位**（用户频繁挪卡换槽；槽位/BDF/index 随插拔失效）：名册 = `项目文档\显卡UUID名册.csv`，脚本断言一律 `--query-gpu=uuid`。

### 6.3 特殊机：<IP>（<矿机10>，Windows+WSL）

- 生产矿工 = **WSL 内** peakminer（`/home/<SSH用户>/prl/start.sh`，池 prl-us，worker <矿机10>）；**WSL 进程在 Windows tasklist/nvidia-smi 完全不可见（只显 vmmem），排查必须 `wsl ps aux`**。
- 常驻方案 v2（2026-12-21）：Windows 计划任务 `MinerWslHolder4080S`（S4U 无头 + Boot/5min/Logon 三触发 + ExecutionTimeLimit=0）跑 `wsl.exe … holder_loop.sh`（flock 单实例 + 30s 自愈 + 挖矿开关 `/home/<SSH用户>/prl/.mining_on` + Windows 侧显存锁 810 重放）。
- 桌面 `开始挖矿.bat` / `停止挖矿.bat` 手动切换（停止=rm 开关文件+解锁回游戏档；**810 显存锁是挖矿档不是故障**，停矿必须 -rmc 解锁否则游戏降频）。
- 面板行 key=WSL NAT IP（每次 VM 启动变，<IP>.18.x→<IP>.20.x），旧行自然淡出；health「PCI 上找不到显卡」是 WSL 误报，无视。
- WSL 坑：重启 distro 用 `wsl --shutdown` 别用 `--terminate`（terminate 后 NVML "GPU access blocked" 不恢复）；`&` 后台作业会留同名子 shell，别被进程数吓到。

### 6.4 矿池与算力口径

- 池：**prl-us.kryptex.network:8048（SSL）**，worker = `钱包.$(hostname)`；母盘 DEFAULT_WALLET = <矿机1> 的 <PRL钱包>（全名看矿机 `/opt/miner/start.sh`）。
- **prl-hk 从矿机房完全不通**（用户定死口径「都改成 us」）；判别：矿工日志 `TLS handshake … timed out` + 池 API worker offline + `openssl s_client` 对 hk 全卡 Connecting。**从 Windows 测 prl-hk 是通的（本机有代理），不能拿 Windows 结果代表矿机**。
- 算力基线（判「掉了」要比同档位历史值）：3070M 八卡 470-560 TH/s；<矿机6> 五卡≈323 / 四卡≈238；5060Ti 单卡 offset+150≈97-101 TH/s、fixed 2400≈87；5050≈53；4080S≈219-232。**基线必须跟着 OC 改动更新**，否则把调优后的正常值当故障。
- 挖矿流量走美国 VPS（<VPS>）出口是矿队铁律（krig/peakminer 两条路无例外；验证看路由器 conntrack）。

---

## 7. 排查速查表（症状 → 第一动作 → 详见）

| 症状 | 第一动作 | 详见 |
|---|---|---|
| 矿机离线 | TCP 22 试探（别信 ping）；再查电源/插座/来电自启；Windows 矿机查计划任务 | skill「判断矿机在不在线」 |
| 整机同时掉卡 | **先判供电塌陷**（空载能活、负载即死=供电），别判卡坏 | skill「整机同时掉卡」 |
| Xid 79 / GPU lost from bus | 冷断电（米家插座/物理），**别 systemctl reboot**（会卡死失联） | baseline 追加8/16 |
| Xid 13 | 那张卡超频过头 → **单卡降**，不能全局；改全局偏移前先扫历史 Xid | skill「Xid 13」 |
| 卡突然全灭+反复重启 | 查 `/lib/firmware/nvidia/<版本>/` 在不在（GSP 固件）；已有 fw-heal 自愈服务 | baseline 追加7 |
| 面板缺卡/功率但算力正常 | 上机 `nvidia-smi`；报 mismatch = NVML 库/模块错配 | baseline 追加4 |
| 在线但 0 卡无算力 | 时钟回跳→restart agent；或驱动没装好 | §4.3 |
| 矿工起不来 / sm=0 | 安全重启序列（§3.5）；刚冷启动的机器风险最高 | §3.5 |
| 换二进制报 Text file busy | 子进程残留 → `pkill -x` 全实例 | §3.5 |
| 全队算力空+池 disconnected | 路由器 DNS（PassWall2/xray 15353） | baseline 追加9 |
| 某台池列一直 `-` | SRBMiner 不打印身份行 → 看 agent 是否从 cmdline 上报 identity | skill Always-on #2 |
| <矿机10>「miner 起了又死、无声无息」 | `pgrep holder_loop` 看常驻会话；`schtasks /query /tn MinerWslHolder4080S` | §6.3 |
| 首启黑屏 | 黑屏≠没启动（consoleblank=0 已进镜像），按回车应唤出 login | baseline 追加2 |
| 新板不上线 | U 盘 EFI 分区 `NETFIX.TXT`；RTL8125 已烘 r8125.ko；更怪网卡插 USB 千兆 | §3.2 |
| 静默死亡（无关机记录） | netconsole 最后遗言定性：断电 vs 死机 vs 根盘掉线 | §4.4 |
| 收集端没数据 | 8788 在听？`curl http://127.0.0.1:8788/`；crash.log；单实例守卫 | §5.3 |
| devfee 自杀（code 71） | 重启即恢复；频繁复发查 devfee 出口 | §3.4 |
| 矿机时间不对 | timefix 服务 + `Before=agent`；NTP 被 fake-ip 劫持是根因 | 《镜像说明》§5.1.3 |

更长的清单：`miner-fleet\docs\故障排查清单.md`（按 5 分钟出结论排序）、`Xid错误对照.md`、skill 全部 Procedure。

---

## 8. 维护约定

1. **文档更新**：矿队状态变 → skill `references\fleet-baseline-2026-12.md`；某台硬件/OC 变 → `..\矿机运行状态说明.md`；镜像机制变 → 《矿机镜像与监控系统说明》；**工作流/新坑 → 本文 + skill**（skill 是活文档，持续长）。
2. **写入授权**：`项目文档\` 与 `记忆明细\` 与 skills 的 agent 撰写 .md 有实质变更直接改（改完更新「最后更新」）；用户在编辑的成品另存副本。
3. **备份命名惯例**：`.bak-事由-日期`（如 `.bak-appleui-20261210`、`.bak-20261206`）；母盘大备份放 `D:\temp\img-backup\`。
4. **改生产前问一句**：这台/这份是不是「正在被编辑/正在跑」——监控收集端改动选矿机空闲时段（重启收集端 = 所有行 age 重新爬）。

### 变更记录

| 日期 | 变更 |
|---|---|
| 2026-12-24 | 初版：整理 linux-image-toolkit 全流程交接（镜像定制 / 上机自动汇报 / 监控软件运作 / 矿队快照 / 排查速查）；同步更新 _INDEX.md 与《矿机运行状态说明.md》头部收集端口径 |
| 2026-12-24（当日二刷） | §0/§6 改为 12-24 晚实测口径：矿队漂移（<IP>=<矿机6> 4 卡、<IP> 扩到 4 卡、<IP> 无行、<矿机9> 4 卡、三台 3070 机 ~18:30 起离线 TCP22 不通）；台账快照用 fleet_status_gen.py 刷新，其 NOTES/EXPECT 同步修正 |
| 2026-12-24（GitHub 上传） | 上传 GitHub 镜像 `yijiew969-hue/linux-image-toolkit`：钱包地址经 clean filter 脱敏为 `<PRL钱包>`（mining.py/start.sh/docs，本地工作区保留真值）；米家令牌（库外）/drivers .run（超 100MB）/日志备份归档（运行数据）不进库 |
| 2026-12-24（四刷·二层脱敏） | GitHub 镜像全文件挂 clean filter：SSH 账密→`<SSH用户>`、Win 路径→`<Win用户>`、内网 IP→`<IP>`、MAC→`<MAC>`、矿机主机名→`<矿机N>`/`<Win主机>`、美国 VPS 地址→`<VPS>`（本地工作区仍真值，工具行为不变） |
| 2026-12-24（当晚三刷） | <矿机7>（<IP>）18:29:52 与 <矿机8>（18:29:57）一同正常关机（netconsole 遗言 + 插排「<矿机8>-12」2176→401→0W，停机 ~3h），<矿机4>（<IP>）18:43  likewise；21:26:58 上电、21:52 起来——**主交换机原口 link 闪断（直连时每 5-10 秒 down/up 一轮，NIC 双灯齐闪；改接二级交换机后 link 稳定、carrier_changes 不再增长）**。该机磁盘为 10-17 构建的 <矿机8> 镜像（SSH host key 变更、hostname/矿池 worker/name-conf 全是 <矿机8>，与 MAC .48:df/IP <IP>/面板 <矿机7> 不符）：已把 name-conf/hostnamectl//etc/hosts/worker 改回 <矿机7> 并重启 agent+minerd，矿池 worker 现为 <PRL钱包>/<矿机7>，面板 557 TH/s 8 卡、插排 1018W。**待办：<矿机8>（<IP>）上线时核对其自报身份——若也是 <矿机7> 说明两块盘对调过** |
| 2026-12-25（GitHub 改名） | 仓库 `linux-image-toolkit` → **`yijiew969-hue/gpu-mining-fleet-toolkit`**（旧名只说了镜像工具，而仓库是「装机 + 监控 + 远程运维」全套，名字要一眼看出功能）；简介与 topics 同步按新名重写（新增 mining-rig / mining-fleet / overclocking / remote-management）；README 主标题改为三模块导览（镜像定制 / 监控面板 / 看门狗运维）+ 命名对照说明。**本机工具夹目录 `linux-image-toolkit\` 未改**（config.rs / .spec / .bat 含硬编码路径）。旧地址 GitHub 自动重定向 |
| 2026-12-26（全库审计 + 优化 + 矿机侧三修） | ① **全库审计**：3 路子agent 深读 + clippy，36 条真问题修 32 处（详见提交 e35e6af / c200ddc）。② **整体优化**：收集端补回归测试（`--selftest` 加份额正则用例）、agent 上报 `agent_ver` + 面板版本漂移告警、新增 `tools/deploy_agent.py` 一键部署、**`lan-monitor/` Python 收集端冻结**（FROZEN.md，以后只维护 Rust 版）。③ **脱敏 filter 修 bug**：裸数字规则把代码里的阈值/延时当 IP 末位替换、主机名规则把变量名 `<矿机1>` 换掉 → 公开仓库里 6 个 .py 是坏的；新增 `.git/desens_code.pl` 给源码用（不做裸数字替换、跳过 <矿机1>）。④ **矿机侧三修**：<矿机9> 面板超频不生效（agent 写死 `imgtool-minerd` 而该机服务叫 `miner` → 加 `_miner_service()` 自动探测；start.sh 硬编码 `--gpu-lcore0 2400` 盖掉每卡上限 → 去掉，备份 `/root/start.sh.bak-1226`）；<矿机1> 的「取消降频惩罚」不生效（agent 压根没认 `clear_penalty` 指令类型 → 新增 `apply_clear_penalty`，删文件 + 延迟重启矿工）。<矿机9> 的 start.sh 是**手写版**（<矿机15> 镜像遗留，不走 mining.py 生成），故第④项的 start.sh 改动只存在那台机器上——**以后给别的机器刷 <矿机15> 镜像会再踩同一个坑** |
| 2026-12-27（单卡超频数据链三修 + <矿机9> 无头桌面 + 5060Ti 楔死） | ① **agent `_read_oc_base` 三断点**（提交 0acdc1d，deploy 全矿队 4 台）：单卡超频对话框无预填——cmdline 门 substring 误触发编号标志 `--gpu-lmem0` 而解析只认无编号键 → 空手短路掉 oc.conf；oc.conf 门槛只看全局 CORE/MEM/POWER → 「全局空+只配单卡槽位」被判没配置；gpu_* 合并曾整串取舍 → 把 conf 的 810×4 截成 810。修法 = cmdline（含编号标志→gpu_* 槽位）与 conf 各自收集、按字段/槽位合并（cmdline 优先），source 拼「运行中矿工+覆盖文件」。② **面板两侧**（f37c572，Python 冻结档 + Rust 生产同改，cargo 验证）：全局应用不回传 gpu_* → 整份覆盖冲掉单卡槽位（现从该机上报 oc 回传）；四个全局输入框从不回填 → 选中矿机时按上报值回填（仅单整数）。③ **deploy_agent.py**：位置参数支持 user@ip（<矿机9> 要 root）。④ **<矿机9> 无头桌面**：headless-display（Xvfb :0）+ headless-desktop（kwin+plasmashell+手工会话脚本 /usr/local/bin/headless-plasma-session.sh——startplasma-x11 重启后卡死、Xorg 被 4 张 N 卡 G0「Failed to create pixmap」拖死，故绕开）→ 开机不登录即起桌面+qb 双实例；sddm 停用（配置留着，接显示器可复活）。⑤ **<矿机9> 5060 Ti 楔死**：每次矿工初始化 Xid 62（HALT）+ Xid 154（要求 PF FLR），`nvidia-smi -r` Not Supported、sysfs FLR 进 D 状态、整机重启不解、serial=0 → 待冷断电/重插验证；期间 3 卡在挖。⑥ 全局 CAP=1850→清空（apply_oc.py 自动 -rgc 解锁：5050 1845→3082 MHz，整机 <IP>→181 TH/s）。 |