# GPU 矿机集群运维工具箱 (gpu-mining-fleet-toolkit)

矿机从**装机**到**日常运维**的全套工具，三个模块：

| 模块 | 干什么 | 入口 |
|---|---|---|
| **镜像定制工坊 (imgtool)** | Linux 整盘镜像 (`.img`) **烧录前**预置管理员账户密码、开启 SSH、查看/注入网卡驱动、设置固定 IP，并一键塞入矿工 + 看门狗 + 监控代理 | `Linux镜像定制工坊.exe` |
| **矿机监控面板** | 算力/份额/温度/功耗/风扇实时监控；远程超频、改名、重启、掉卡诊断、用电统计 | `lan-monitor-rust/`（Rust 版，**唯一在维护**）、`lan-monitor/`（Python 版，**已冻结 2026-12-26**） |
| **看门狗与运维** | 掉卡自动降频惩罚、矿队体检、镜像内部机制与历史事故全书 | `watchdog/`、`docs/` |

**镜像定制在 Windows 上即用**：无需管理员权限、无需安装 WSL、无需 Python——
**双击 `Linux镜像定制工坊.exe` 即可**（Python 运行时与所需工具已全部内嵌）。

## 仓库导览（接手请先读这个）

| 你想干什么 | 读哪 |
|---|---|
| **全套工作流交接**（镜像定制 / 上机自动汇报 / 监控软件运作 / 矿队访问速查 / 排查速查） | `docs/linux-image-toolkit交接文档.md` ★ |
| 镜像内部机制与历史事故（最全参考书） | `docs/矿机镜像与监控系统说明.md` |
| 只用监控收集端 | `lan-monitor/README.md`（Python 源码基线）/ `lan-monitor-rust/README.md`（Rust 版，**现生产**） |
| 加 / 换矿工软件 | `miners/README.txt` |
| NVIDIA 驱动 .run 去哪了 | `drivers/README.txt`（442MB 超 GitHub 单文件限制不入库，本机放回即被工具识别） |

**最快上手**：ZIP 下载解压 → ① 双击 `Linux镜像定制工坊.exe`（镜像定制，含挖矿部署）→ ② 矿机侧流程看交接文档 §3-4 → ③ 监控端双击 `lan-monitor-rust\启动监控Rust版.bat`（无构建会自动构建）。

**给 AI 用**：把本仓库直接丢给 AI 助手即可——`docs/` 两篇是给人也是给 AI 的完整上下文（工作流、文件地图、口径、坑都在里面）。

**脱敏说明**（git clean filter：工作区留真值，库内为占位符）：米家令牌（在库外 session.json）、矿池钱包→`<PRL钱包>`、SSH 账密→`<SSH用户>`、Windows 路径→`<Win用户>`、内网 IP→`<IP>`、MAC→`<MAC>`、矿机主机名→`<矿机N>`/`<Win主机>`、美国 VPS 地址→`<VPS>`；驱动大包、运行日志/备份/归档不进库。详见交接文档 §2.2。

## 快速开始

```
双击 Linux镜像定制工坊.exe     # 图形界面 (推荐)
双击 启动工具.bat              # 同上 (无 exe 时回退源码启动, 需 Python)
```

流程: 选镜像 → 自动分析 → (概览 / 网卡驱动 / 定制配置) → 应用 → 烧录进 U 盘
(Rufus 选 DD 模式 或 balenaEtcher)。

### 命令行 (可选, 需 Python, 在 src/ 下运行)

```
cd src
python -m imgtool analyze <镜像>
python -m imgtool customize <镜像> --user admin --password 'Pass123!' --ssh \
    --ip <IP>/24 --gateway <IP> --dns "1.1.1.1 8.8.8.8" \
    --expand --expand-pct 60 --usb-opt

# 批量: 5 份, <IP>–14, 各带不同静态 IP
python -m imgtool batch <源镜像> --subnet 192.168.2.x --start 10 --count 5 \
    --user admin --password 'Pass123!' --gateway <IP> \
    --hostname rig --expand --usb-opt -o ./batch-out
# 单张: --hostname miner-001
# 挖矿: --mine-bin miners/peakminer/peakminer \\
#       --pool stratum+ssl://prl-us.kryptex.network:8048 --wallet <钱包> --algo pearl \\
#       --oc-core 1200 --oc-mem 8100 --oc-power 150
#       (矿工名默认取设备名; --no-watchdog 关看门狗; 超频为 nvidia-smi 锁频)
```

## 功能

| 功能 | 说明 |
|---|---|
| 打开镜像 | `.img/.raw/.dd` 及其 `.gz/.xz/.zst/.zip` 压缩包；MBR/GPT 分区表解析；自动定位最大 ext4 分区 |
| 只读分析 | 发行版、init 系统、SSH 服务端与启用状态、sudo、账户、内核版本、**网络管理器** |
| 网卡驱动查看 | 扫描 `/lib/modules`，区分**有线 / 无线 / 内建**，兼容 Debian 分层布局与 OpenWrt 扁平布局 |
| 管理员账户 | 创建用户 + `$6$` 密码哈希（glibc 兼容）+ sudo 免密；或"仅设 root 密码"模式 (OpenWrt) |
| 开启 SSH | systemd wants 链接 / sysv rc 链接 / OpenRC runlevels；`sshd_config.d` drop-in 允许密码登录 |
| **设置固定 IP** | 自动识别镜像的网络管理器并写入对应配置（见下表）；网卡名可留空自动推断 |
| **首启自动扩容** | 每次开机扩根分区(或 overlay): 可选**整盘或占剩余空间 N%** (一次性,写幂等标记), growpart→sfdisk→parted 链, 无工具/失败只记日志 |
| **预设保存** | 账户/密码/SSH/静态IP/扩容/优化一键保存与读取; 密码经 **Windows DPAPI 加密**存 `%LOCALAPPDATA%/imgtool/presets.json`, 磁盘无明文 |
| **批量生成** | 一份源镜像 → N 个副本各带不同静态 IP (网段如 192.168.2.x + 起始/数量), 其余定制相同; GUI 对话框或 CLI `batch` 子命令 |
| **挖矿部署** | `miners/` 放矿工软件 (子目录整夹带入) → 界面选 币种/矿池/钱包/算法; 生成 `start.sh` (变量可在目标机改), **矿工名默认=设备名** (`钱包.$(hostname)` 上报); 开机联网自启 + **看门狗** (systemd 镜像=完整版: 退出拉起 + 无端掉卡自动降频惩罚 + 驱动级故障升级重启; 其他 init=进程级守护 退出 15s 拉起); 已适配 **PeakMiner/t-rex/lolMiner/nbminer/gminer/xmrig** 命令行, 未知矿工留参数位; 币种内置 **PRL (Pearl)/QTC (Quantus)** 等, PRL/QTC 默认矿池 **Kryptex 美国节点 (SSL, 2026-12 矿队现行)**; 内置 **PeakMiner 2.22.2** (`--coin pearl/quantus` 双币, 原生 `--gpu-power` 功耗上限); 服务 `imgtool-minerd`, 日志 `/var/lib/imgtool-logs/miner.log` |
| **GPU 超频** | 核心锁频/显存锁频/功耗上限 → `start.sh` 内 `nvidia-smi -lgc/-lmc/-pl` **逐卡执行** (免 X, 负值=降频省电, 每次看门狗重启自动重放); 烘焙值 + **运行时覆盖** `/etc/imgtool-oc.conf` (远程改参持久化, 优先于烘焙值); 不支持的设置仅记日志不阻断, 日志 `/tmp/imgtool-oc.log` |
| **局域网监控** | `lan-monitor/局域网矿机监控.exe` (Windows 收集端) + 镜像内置 `/opt/imgtool-agent/agent.py` (常驻代理, Type=simple 崩溃自愈); 矿机每 5s 出站上报: **主机名/卡数/每卡温度·核心·显存·风扇·功耗·占用/PCI总线·槽位/算力** (解析矿工日志 MH/s); Windows 端看板 + **远程超频** (立即逐卡生效并持久化) + **矿工日志实时收存到 Windows** `logs/`; 无认证, 仅限可信局域网 |
| **设备名称 (主机名)** | 自定义主机名 → `/etc/hostname`+`/etc/hosts` (OpenWrt 走 UCI); 挖矿软件可直接取本机名作上报名; 批量模式 `rig` → 各副本 `rig-10/rig-11` (前缀-末位IP, 与静态IP一一对应); 可存预设 |
| **显卡驱动预置** | `drivers/` 驱动库 (内置 **NVIDIA 610.57.04 .run, 支持 3070M** 等全系); 勾选后包写入镜像 `/opt/gpu-driver/`, 首启自动编译安装 (DKMS/头文件优先), 有空间校验与依赖告警; 其他 .ko/固件放同文件夹即列出 |
| **磁盘寿命优化** | U盘/劣质硬盘减少写入: journald 进内存、/tmp 与 /var/log 挂 tmpfs、noatime、禁 swap、屏蔽 apt 后台定时器; OpenWrt 走 remount 脚本 |
| 注入驱动 | 本地 `.ko` 模块 (vermagic 强校验 + 自动更新 `modules.dep`/`modules.alias`) 与固件文件 |
| 安全验证 | 每次写入后 `e2fsck -fy` 修复 + `e2fsck -fn` 终验 + 内容读回校验，不通过**不写回原镜像** |
| 常见驱动速查 | 内置 Intel/Realtek/Broadcom/Atheros/MediaTek 等 20+ 常见网卡目录，标注镜像内是否已含 |

### 固定 IP 按镜像类型分派

| 识别到的网络管理器 | 写入位置 | 生效时机 |
|---|---|---|
| OpenWrt (uci) | `/etc/uci-defaults/99-imgtool-static` | 下次启动 uci 自动应用后删除脚本 |
| Debian/ifupdown | `/etc/network/interfaces` (dhcp stanza 原位替换) | 下次启动 |
| dhcpcd (Raspberry Pi OS 等) | `/etc/dhcpcd.conf` 追加 static 块 | 下次启动 |
| netplan (Ubuntu) | `/etc/netplan/60-imgtool-static.yaml`，冲突 DHCP 配置自动禁用 | 下次启动 |
| systemd-networkd | `/etc/systemd/network/00-imgtool-static.network` + 启用 networkd | 下次启动 |
| NetworkManager | `/etc/NetworkManager/system-connections/90-imgtool-static.nmconnection` | 下次启动 |

## 支持的镜像

- ✅ 直接可写的整盘镜像：OpenWrt、iStoreOS、Proxmox（dd 型）、Debian/Ubuntu genericcloud `.img`、
  Armbian、Raspberry Pi OS `.img.xz` 等（ext2/3/4 根文件系统）
- ✅ 压缩包：`.gz .xz .zst .zip`（自动解压到镜像同目录，已解压过则复用）
- ❌ ISO 安装镜像 (ISO9660)：会给出去向指引，不支持修改
- ❌ squashfs 只读镜像、btrfs/xfs/f2fs 根：不支持

## 工作原理

```
镜像 ─ 解压 ─ MBR/GPT 解析 ─ 定位 ext4 根分区
                                  │
      ┌── 只读分析 (纯 Python ext4 解析器) ── 发行版/账户/驱动/网络管理器
      │
      └── 写入: 切出根分区 → debugfs -w 脚本批量改
                 → e2fsck -fy → e2fsck -fn (须 0) → 写回原镜像
```

- **纯 Python ext4 只读解析器**：extent 树、htree 目录、64bit GDT、符号链接，对拍 7z 提取结果验证
- **写入引擎**：e2fsprogs (debugfs/e2fsck/mke2fs)，源码版在 `src/tools/`，exe 已内嵌
- **debugfs 关键语法**（均为实测结论）：
  - `write` 目标名不能含 `/` → 脚本先 `cd` 父目录再写相对名；已存在须先 `rm`
  - `symlink <链接绝对路径> <目标>`（目标可以不存在）
  - `set_inode_field <名> mode 0100440`（八进制须前导 0 且含类型位）
  - debugfs/e2fsck **不支持分区偏移** → 切片 → 修改 → 写回
- 密码哈希 `$6$` (sha512-crypt) 为自实现，与 `openssl passwd -6` 及 Drepper 规范向量对拍

## 目录结构

> **命名对照**：GitHub 仓库名 = `gpu-mining-fleet-toolkit`；本机工具夹目录名随意（历史上叫
> `linux-image-toolkit\`，含硬编码路径故未改名）。文中绝对路径以你本机实际目录为准。

```
gpu-mining-fleet-toolkit/
├── Linux镜像定制工坊.exe   # 双击即用 (自包含: Python + e2fsprogs)
├── lan-monitor/            # 局域网监控 (Windows 收集端, 独立于定制工具)
│   ├── 局域网矿机监控.exe   #   收集/看板/远程超频/日志收存
│   ├── minermon.py         #   源码 (python minermon.py --selftest 自检)
│   ├── 启动监控.bat
│   └── logs/               #   矿机日志自动按 IP_主机名 存这里
├── miners/                 # 矿工库: 子文件夹放矿工 (README.txt 有说明)
│   └── peakminer/          #   已内置 PeakMiner 2.22.2 (PRL/QTC, 与 2026-12 矿队同版)
├── miners-archive-2.19.1/  #   旧版 PeakMiner 2.19.x 归档 (2026-12-06 升级时移出扫描目录)
├── drivers/                # 驱动库: 内置 NVIDIA-Linux-x86_64-610.57.04.run (3070M等);
│                           #   其他 .run/.ko/固件丢进来即被列出 (版权: NVIDIA 官方
│                           #   安装包, 仅本地使用; 首启安装即视为接受其许可)
├── 启动工具.bat            # 无 exe 时的源码启动回退
├── README.md
└── src/                    # 源码 (二次开发/命令行时用)
    ├── run_gui.py          # GUI 入口 (--selftest 为打包自检)
    ├── imgtool/            # 核心: gui/cli/session/image/diskimg/ext4read/
    │                       #       inspect/drivers/catalog/plan/apply/netcfg/
    │   │                       #       diskopt/kmod/crypt/monitor/agent
    ├── tests/              # 284 个测试 (含真实镜像端到端/批量/显卡/主机名/挖矿/超频/
                            #   局域网监控协议与真代理集成)
    └── tools/              # e2fsprogs (源码运行时使用; exe 内已内嵌)
```

## 重新打包 exe (开发者)

```
cd src && python -m unittest discover -s tests    # 先跑测试
cd .. && pyinstaller --noconfirm --onefile --windowed \
    --name "Linux镜像定制工坊" \
    --add-data "C:/<本目录绝对路径>/src/tools;tools" \
    --add-data "C:/<本目录绝对路径>/src/imgtool/agent.py;imgtool" \
    --hidden-import compression.zstd src/run_gui.py
"dist/Linux镜像定制工坊.exe" --selftest && echo OK

# 局域网监控收集端 (Windows, 独立 exe)
pyinstaller --noconfirm --onefile --windowed --name "局域网矿机监控" \
    lan-monitor/minermon.py && "dist/局域网矿机监控.exe" --selftest
```

注意: `--add-data` 需用绝对路径（PyInstaller 的 --specpath 会改变相对路径基准）；
`agent.py` 是写进镜像的矿机端代理源码，必须随包。

## 安全须知

1. **应用定制会就地修改镜像文件**——重要镜像请先自行复制备份，或用 `-o` 参数输出副本
2. 密码以 `$6$` 哈希写入 `/etc/shadow`，但**选镜像时请确认来源可信**（镜像本身可能被植入后门）
3. 每次应用强制 `e2fsck` 校验；校验失败不会写回
4. `.ko` 注入强制校验 vermagic，版本不符直接拒绝（防止内核 panic）
5. 固定 IP 配置文件在镜像内明文（网络配置本非机密），密码绝不明文写入
6. 预设文件中的密码经 Windows DPAPI 加密（绑定当前 Windows 账户），换账户后需重新输入

## 测试

```
cd src && python -m unittest discover -s tests     # 284 tests, ~40s
    (Windows 下建议把 TMP/TEMP 指到空闲盘, 如 TMP=D:/tmp TEMP=D:/tmp, 测试会生成镜像副本)
```

端到端测试在真实 OpenWrt 24.10 镜像副本上执行完整的账户+SSH+驱动注入+固定 IP+
扩容/寿命优化流程，用 e2fsck 验证并读回每一个改动文件。

## 局域网监控与日志收集 (Windows 端)

镜像勾选「局域网监控」后, 矿机开机自动运行 `/opt/imgtool-agent/agent.py`
(systemd `Type=simple` + `Restart=on-failure`; procd/sysv/openrc 后台+开机自启):
每 5 秒向 Windows 收集端 (`lan-monitor/局域网矿机监控.exe`) 出站上报一次, 内容为
主机名、卡数、每张卡的温度/核心/显存频率/风扇/功耗/占用、PCI 总线与 ACPI 槽位、
算力 (从矿工日志解析 MH/s) 及日志增量。Windows 端: 看板展示 + 超频参数远程下发
(立即逐卡生效, 同时写 `/etc/imgtool-oc.conf`, 重启后 start.sh 沿用, 优先于烘焙值)
+ 矿工日志实时存本机 `logs\<IP>_<主机名>.log`。

- 代理**只做出站连接**, 矿机侧无需开端口; 无认证, **仅限可信局域网**
- 镜像需自带 python3 (概览页「解释器」可见); 缺失会有告警但不影响挖矿
- 代理异常/收集端不可达只重试不崩溃, 与挖矿进程完全隔离

**关于 U 盘写入**: 矿工日志经代理到 Windows 存储, 配合「磁盘寿命优化」
(/tmp 与日志全在内存 tmpfs) 后, 挖矿稳态下 U 盘只剩**每次开机 KB 级**写入
(random-seed 等), 不存在持续磨损; 首启 NVIDIA 驱动编译约一次性 200MB 写入属例外。
日志保留在 Windows 端, 矿机断电重启也不丢历史。

## 扩容与寿命优化说明

- **扩容**: 脚本每次开机幂等执行 (已到盘尾即退出)。百分比模式 (非100) 为**一次性**扩容,
  成功后写 `/etc/imgtool-expand.done` 标记, 改百分比后需删标记或重烧再生效; 100% 模式天然幂等。
  分区工具链 growpart→sfdisk→parted
  依次尝试, 通知内核用 partx/partprobe (BLKPG, 挂载中也允许); 文件系统 resize2fs/btrfs/xfs_growfs.
  日志在 `/tmp/imgtool-expand.log` (每轮覆盖, 不产生持续写入)。
- **挖矿部署**: 看门狗在 systemd 镜像上是**完整版** (实机验证版 `watchdog/imgtool-miner-watchdog`:
  进程退出 5s 拉起 + 无端掉卡自动降频惩罚 (写 `/etc/imgtool-oc-penalty`, start.sh 拼参数时扣减,
  单卡掉只降那张/多卡同掉降全局) + 启动即故障连续 3 次升级 `systemctl reboot` (限速+上限));
  非 systemd 镜像回落进程级守护 (退出/崩溃 15 秒重启)。矿池断连重连由矿工
  内部处理, "进程活着但卡死"的深度健康检查 v1 未做 (多数矿工自带 stale/超时自恢复)。
  首次开机若同时部署了 NVIDIA 驱动, 驱动编译期间矿工可能失败数轮 —
  看门狗会持续重试直到 CUDA 就绪, 属预期行为。固定矿工名=直接填; 留空则
  `WORKER="$(hostname)"` 每次开机取设备名。
- **显卡驱动 (NVIDIA .run)**: 预编译 nvidia.ko 必须与目标内核 vermagic 完全一致,
  跨镜像不可行 → 采用"包进镜像 + 首启编译安装"方案。前提: 镜像内有**内核头文件 +
  gcc/make** (概览页会标注"编译依赖"), OpenWrt/精简云镜像默认没有。包大小受根分区
  剩余空间限制 (概览页"根分区剩余"), 超限会明确拒绝。安装日志在目标机
  `/tmp/imgtool-gpu-install.log`, 成功标记 `/var/lib/imgtool-gpu-installed`。
- **OpenWrt 注意**: 默认 busybox 不含扩分区工具, 脚本会优雅跳过并记录日志;
  `opkg install parted e2fsprogs` 后重开机会自动生效。
- **寿命优化**: systemd 系统改 journald.conf (Storage=volatile) + fstab (noatime/禁swap/tmpfs)
  + 屏蔽 apt-daily 定时器 (mask 到 /dev/null); OpenWrt 用 uci-defaults remount noatime
  (其 logd/租约本在内存)。已有的配置不重复添加, 全部动作在应用前确认清单里可见。
