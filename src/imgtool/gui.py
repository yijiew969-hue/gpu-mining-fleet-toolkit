"""Linux 镜像定制工坊 — tkinter 图形界面.

流程: 选镜像 → 分析 → (概览/网卡驱动/定制配置) → 应用 → 校验报告.
逻辑全部委托 imgtool.session.Session, 本文件只做展示与事件转发.
"""
from __future__ import annotations

import os
import queue
import re
import socket
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .gpu import default_drivers_dir, scan_packages
from .mining import (COIN_ALGO, COIN_POOLS, DEFAULT_WALLET, default_miners_dir,
                     scan_mining_dir)
from .netcfg import ips_from_subnet
from . import presets
from .presets import PresetError, load_preset, save_preset
from .monitor import DEFAULT_PORT
from .session import Session, SessionError, batch_customize

APP_TITLE = "Linux 镜像定制工坊"

# 超频模式下拉 (显示名 → 内部值). 核心/显存/功耗 各自一套。
CORE_MODES = ("偏移(±)", "定频(MHz)", "不设")
MEM_MODES = ("锁频(MHz)", "偏移(±)", "不设")
POWER_MODES = ("上限(W)", "不设")
_MODE_MAP = {
    "core": {"偏移(±)": "offset", "定频(MHz)": "fixed", "不设": "off"},
    "mem": {"锁频(MHz)": "lock", "偏移(±)": "offset", "不设": "off"},
    "power": {"上限(W)": "limit", "不设": "off"},
}
_MODE_REV = {k: {v: d for d, v in m.items()} for k, m in _MODE_MAP.items()}


def mode_to_val(kind: str, disp: str) -> str:
    return _MODE_MAP[kind].get((disp or "").strip(),
                               {"core": "offset", "mem": "lock",
                                "power": "limit"}[kind])


def mode_to_disp(kind: str, val: str) -> str:
    return _MODE_REV[kind].get((val or "").strip(),
                               list(_MODE_MAP[kind])[0])


def local_ip() -> str:
    """探测本机在局域网中的 IP (不会真的发包, 只让内核选出口地址)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return "127.0.0.1"
    finally:
        s.close()
IMG_TYPES = [
    ("磁盘镜像", "*.img *.raw *.dd *.bin *.img.gz *.img.xz *.img.zst *.img.zip *.gz *.xz *.zst *.zip"),
    ("全部文件", "*.*"),
]


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("980x930")
        self.minsize(860, 800)
        self.session = Session()
        self._log_q: queue.Queue[str] = queue.Queue()
        self._busy = False
        self._build()
        self.after(100, self._poll_log)

    # ---------------- UI 构建 ----------------
    def _build(self):
        top = ttk.Frame(self, padding=8)
        top.pack(fill="x")
        ttk.Button(top, text="1. 选择镜像…", command=self.on_pick_image).pack(side="left")
        self.path_var = tk.StringVar(value="未选择")
        ttk.Label(top, textvariable=self.path_var, foreground="#555").pack(
            side="left", padx=8, fill="x", expand=True)
        self.apply_btn = ttk.Button(top, text="4. 应用定制", command=self.on_apply,
                                    state="disabled")
        self.apply_btn.pack(side="right")

        # 输出位置: 留空 = 就地修改源镜像; 指定路径 = 另存 (源镜像不动, 自动加 .bak 保护)
        orow = ttk.Frame(self, padding=(8, 0, 8, 4))
        orow.pack(fill="x")
        ttk.Label(orow, text="输出镜像:").pack(side="left")
        self.out_path_var = tk.StringVar()
        ttk.Entry(orow, textvariable=self.out_path_var).pack(
            side="left", fill="x", expand=True, padx=6)
        ttk.Button(orow, text="浏览…", command=self.on_pick_out_path).pack(side="left")
        ttk.Button(orow, text="用源目录", command=self.on_use_src_dir).pack(
            side="left", padx=(6, 0))
        ttk.Label(orow, text="(留空 = 直接改源镜像, 会先备份 .bak)",
                  foreground="#777").pack(side="left", padx=6)
        # 加速: 跳过备份 (省一整趟 6GB 拷贝; 你自己已有副本时勾选)
        self.skip_backup_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(orow, text="跳过备份(加速)",
                        variable=self.skip_backup_var).pack(side="left", padx=6)

        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=8, pady=(0, 4))

        self._build_overview()
        self._build_drivers()
        self._build_config()

        # 底部全局预设栏 (任何 tab 都可见; 账户 tab 里另有一组同功能按钮)
        pbar = ttk.Frame(self, padding=(8, 0, 8, 2))
        pbar.pack(fill="x")
        ttk.Label(pbar, text="预设卡槽:").pack(side="left")
        self.bottom_slot_combo = ttk.Combobox(pbar, textvariable=self.slot_var,
                                              width=22, state="readonly")
        self.bottom_slot_combo.pack(side="left", padx=4)
        ttk.Button(pbar, text="保存", command=self.on_save_preset).pack(side="left")
        ttk.Button(pbar, text="另存为…", command=self.on_save_slot_as).pack(
            side="left", padx=(6, 0))
        ttk.Button(pbar, text="读取", command=self.on_load_preset).pack(
            side="left", padx=(6, 0))
        ttk.Button(pbar, text="重命名…", command=self.on_rename_slot).pack(
            side="left", padx=(6, 0))
        ttk.Button(pbar, text="删除", command=self.on_delete_slot).pack(
            side="left", padx=(6, 0))
        ttk.Label(pbar, textvariable=self.preset_status,
                  foreground="#777").pack(side="left", padx=10)
        # _refresh_slots 等沿用 slot_combo 这个名字
        self.slot_combo = self.bottom_slot_combo
        self.bottom_slot_combo.bind("<<ComboboxSelected>>", self.on_pick_slot)
        self._refresh_slots()

        # 进度条: 长任务可见反馈 (备份/切片/写回 均按 % 更新)
        pfr = ttk.Frame(self, padding=(8, 0, 8, 2))
        pfr.pack(fill="x")
        self.prog_var = tk.DoubleVar(value=0)
        self.prog = ttk.Progressbar(pfr, mode="determinate", maximum=100,
                                    variable=self.prog_var)
        self.prog.pack(side="left", fill="x", expand=True)
        self.prog_lbl = tk.StringVar(value="")
        ttk.Label(pfr, textvariable=self.prog_lbl, width=22,
                  anchor="e").pack(side="left", padx=(8, 0))

        # 日志
        lf = ttk.LabelFrame(self, text="日志", padding=4)
        lf.pack(fill="x", padx=8, pady=(0, 8))
        self.log_text = tk.Text(lf, height=7, state="disabled",
                                font=("Consolas", 9), wrap="none")
        self.log_text.pack(fill="both", expand=True)

        self.status_var = tk.StringVar(value="就绪: 请选择 Linux 镜像文件")
        ttk.Label(self, textvariable=self.status_var, relief="sunken",
                  anchor="w", padding=(6, 2)).pack(fill="x", side="bottom")

    def _build_overview(self):
        f = ttk.Frame(self.nb, padding=10)
        self.nb.add(f, text="  概览  ")
        self.ov_text = tk.Text(f, state="disabled", font=("Consolas", 10),
                               wrap="none", background="#f7f7f7")
        self.ov_text.pack(fill="both", expand=True)

    def _build_drivers(self):
        f = ttk.Frame(self.nb, padding=10)
        self.nb.add(f, text="  驱动总览  ")
        cols = ("name", "status", "note")
        self.drv_tree = ttk.Treeview(f, columns=cols, show="headings", height=20)
        self.drv_tree.heading("name", text="驱动模块")
        self.drv_tree.heading("status", text="类型")
        self.drv_tree.heading("note", text="说明")
        self.drv_tree.column("name", width=200, anchor="w")
        self.drv_tree.column("status", width=110, anchor="center")
        self.drv_tree.column("note", width=520, anchor="w")
        vsb = ttk.Scrollbar(f, orient="vertical", command=self.drv_tree.yview)
        self.drv_tree.configure(yscrollcommand=vsb.set)
        self.drv_tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

    def _build_config(self):
        host = ttk.Frame(self.nb)
        self.nb.add(host, text="  定制配置  ")
        canvas = tk.Canvas(host, highlightthickness=0)
        vsb = ttk.Scrollbar(host, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        f = ttk.Frame(canvas, padding=10)
        win = canvas.create_window((0, 0), window=f, anchor="nw")
        f.bind("<Configure>",
               lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",
                    lambda e: canvas.itemconfig(win, width=e.width))

        def _wheel(evt):
            canvas.yview_scroll(int(-1 * (evt.delta // 120)), "units")

        def _bind_wheel(w):
            # Treeview/Text 自己有滚动条, 别抢它们的滚轮
            if not isinstance(w, (ttk.Treeview, tk.Text, tk.Listbox)):
                w.bind("<MouseWheel>", _wheel)
            for ch in w.winfo_children():
                _bind_wheel(ch)
        canvas.bind("<MouseWheel>", _wheel)
        # 控件都建好后再递归绑定 (子控件创建晚于此处)
        self.after(300, lambda: _bind_wheel(f))

        # --- 账户 ---
        acc = ttk.LabelFrame(f, text="管理员账户", padding=8)
        acc.pack(fill="x", pady=(0, 8))
        self.acc_enabled = tk.BooleanVar(value=True)
        ttk.Checkbutton(acc, text="创建管理员账户 / 设置密码",
                        variable=self.acc_enabled).grid(row=0, column=0, sticky="w")
        self.root_pw = tk.BooleanVar(value=False)
        ttk.Checkbutton(acc, text="仅设 root 密码 (OpenWrt 等无 sudo 系统)",
                        variable=self.root_pw).grid(row=0, column=1, sticky="w", padx=12)
        ttk.Label(acc, text="用户名:").grid(row=1, column=0, sticky="e", pady=4)
        self.user_var = tk.StringVar(value="admin")
        ttk.Entry(acc, textvariable=self.user_var, width=24).grid(
            row=1, column=1, sticky="w", pady=4)
        ttk.Label(acc, text="密码:").grid(row=1, column=2, sticky="e", pady=4,
                                          padx=(16, 0))
        self.pw_var = tk.StringVar()
        pw_e = ttk.Entry(acc, textvariable=self.pw_var, width=24, show="•")
        pw_e.grid(row=1, column=3, sticky="w", pady=4)
        ttk.Label(acc, text="确认:").grid(row=1, column=4, sticky="e", pady=4,
                                          padx=(16, 0))
        self.pw2_var = tk.StringVar()
        ttk.Entry(acc, textvariable=self.pw2_var, width=24, show="•").grid(
            row=1, column=5, sticky="w", pady=4)
        self.sudo_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(acc, text="加入 sudo (免密)",
                        variable=self.sudo_var).grid(row=2, column=0, sticky="w")

        # 预设卡槽: 界面在底部常驻栏 (见 _build), 这里只准备变量。
        # (原先此处另有一整套同功能按钮, 与底部重复, 已移除)
        self.slot_var = tk.StringVar(value=presets.DEFAULT_SLOT)
        self.preset_status = tk.StringVar(
            value="预设保存账户/网络/矿工/驱动/勾选项等全部内容; 密码 DPAPI 加密")

        # --- SSH ---
        ssh = ttk.LabelFrame(f, text="SSH", padding=8)
        ssh.pack(fill="x", pady=(0, 8))
        self.ssh_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(ssh, text="开启 SSH 服务 (systemd/sysv 链接)",
                        variable=self.ssh_var).grid(row=0, column=0, sticky="w")
        self.ssh_pw_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(ssh, text="允许密码登录 (sshd_config drop-in)",
                        variable=self.ssh_pw_var).grid(row=0, column=1, sticky="w",
                                                       padx=12)

        # --- 固定 IP (可选) ---
        netf = ttk.LabelFrame(f, text="设置固定 IP (可选, 首次启动生效)", padding=8)
        netf.pack(fill="x", pady=(0, 8))
        self.net_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(netf, text="启用静态 IP",
                        variable=self.net_var).grid(row=0, column=0, sticky="w")
        ttk.Label(netf, text="网卡:").grid(row=0, column=1, sticky="e", padx=(16, 4))
        self.net_iface_var = tk.StringVar()
        ttk.Entry(netf, textvariable=self.net_iface_var, width=12).grid(
            row=0, column=2, sticky="w")
        ttk.Label(netf, text="IP/前缀:").grid(row=0, column=3, sticky="e",
                                               padx=(16, 4))
        self.net_ip_var = tk.StringVar()
        ttk.Entry(netf, textvariable=self.net_ip_var, width=18).grid(
            row=0, column=4, sticky="w")
        ttk.Label(netf, text="网关:").grid(row=0, column=5, sticky="e",
                                            padx=(16, 4))
        self.net_gw_var = tk.StringVar()
        ttk.Entry(netf, textvariable=self.net_gw_var, width=16).grid(
            row=0, column=6, sticky="w")
        ttk.Label(netf, text="DNS:").grid(row=0, column=7, sticky="e",
                                           padx=(16, 4))
        self.net_dns_var = tk.StringVar()
        ttk.Entry(netf, textvariable=self.net_dns_var, width=22).grid(
            row=0, column=8, sticky="w")
        ttk.Label(netf, text="设备名:").grid(row=1, column=0, sticky="e",
                                              pady=(4, 0))
        self.net_hostname_var = tk.StringVar()
        ttk.Entry(netf, textvariable=self.net_hostname_var, width=18).grid(
            row=1, column=1, columnspan=2, sticky="w", padx=(4, 0), pady=(4, 0))
        ttk.Label(netf, foreground="#777",
                  text="主机名; 挖矿软件可直接取本机名作上报名 (rig-01); 留空不改"
                  ).grid(row=1, column=3, columnspan=6, sticky="w",
                         padx=(8, 0), pady=(4, 0))
        self.batch_btn = ttk.Button(
            netf, text="按本网段批量生成多个镜像…",
            command=self.open_batch_dialog)
        self.batch_btn.grid(row=3, column=0, columnspan=3, sticky="w",
                            pady=(6, 0))
        ttk.Label(netf, text="批量: 一份源镜像 → N 个副本, 每个带不同末位 IP "
                             "(其余定制按当前页勾选)",
                  foreground="#777").grid(row=3, column=3, columnspan=6,
                                          sticky="w", padx=(10, 0), pady=(6, 0))
        ttk.Label(netf, text="网卡留空=自动适配机器上现有的有线网卡 (推荐, 无需知道网卡名); "
                             "IP 例 192.168.1.50/24; "
                             "DNS 多个用空格/逗号分隔; "
                             "配置按系统写入 (OpenWrt=uci-defaults, Debian=interfaces, "
                             "Ubuntu=netplan, systemd=networkd)",
                  foreground="#777", wraplength=880).grid(
            row=2, column=0, columnspan=9, sticky="w", pady=(6, 0))

        # --- U盘部署 (可选) ---
        usb = ttk.LabelFrame(f, text="U盘部署 (可选)", padding=8)
        usb.pack(fill="x", pady=(0, 8))
        self.expand_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(usb, text="首启自动扩容 (幂等)",
                        variable=self.expand_var).grid(row=0, column=0,
                                                       sticky="w")
        ttk.Label(usb, text="占剩余空间:").grid(row=0, column=1, sticky="e",
                                                 padx=(10, 4))
        self.expand_pct_var = tk.StringVar(value="100")
        ttk.Entry(usb, textvariable=self.expand_pct_var, width=5).grid(
            row=0, column=2, sticky="w")
        ttk.Label(usb, text="% (100 = 整盘)").grid(row=0, column=3,
                                                    sticky="w", padx=(4, 0))
        self.wear_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(usb, text="磁盘寿命优化 (U盘/劣质硬盘: 日志进内存、noatime、"
                                  "禁 swap、关后台自动更新)",
                        variable=self.wear_var).grid(row=0, column=4,
                                                     sticky="w", padx=16)
        # cloud-init: 默认开 (云镜像首启会自动改网络/主机名, 必须关掉)
        self.cloudinit_off_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(usb, text="禁用云初始化 (cloud-init) — 防止首启改掉静态 IP/主机名",
                        variable=self.cloudinit_off_var).grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(6, 0))
        ttk.Label(usb, text="扩容每次开机自动执行, 无工具 (如 OpenWrt 默认) 时仅记录日志; "
                            "百分比为一次性扩容 (写标记, 改值后重烧/删标记再生效); "
                            "寿命优化按镜像环境取舍, 具体动作见应用前确认清单",
                  foreground="#777", wraplength=880).grid(
            row=1, column=0, columnspan=5, sticky="w", pady=(6, 0))

        # --- 挖矿部署 (可选) ---
        mine = ttk.LabelFrame(
            f, text="挖矿部署 (可选: 开机自动开挖 + 看门狗)", padding=10)
        mine.pack(fill="x", pady=(0, 8))

        r0 = ttk.Frame(mine)
        r0.pack(fill="x")
        self.mine_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(r0, text="启用挖矿",
                        variable=self.mine_var).pack(side="left")
        self.mine_watchdog_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(r0, text="退出/崩溃 15 秒自动重启",
                        variable=self.mine_watchdog_var).pack(
            side="left", padx=(24, 0))

        r1 = ttk.Frame(mine)
        r1.pack(fill="x", pady=(6, 0))
        ttk.Label(r1, text="矿工软件:").pack(side="left")
        self.mine_bin_var = tk.StringVar()
        self.mine_bin_combo = ttk.Combobox(
            r1, textvariable=self.mine_bin_var, width=32, state="readonly")
        self.mine_bin_combo.pack(side="left", padx=(6, 6))
        ttk.Button(r1, text="扫描 miners/",
                   command=self._refresh_mining).pack(side="left")

        r2 = ttk.Frame(mine)
        r2.pack(fill="x", pady=(6, 0))
        ttk.Label(r2, text="币种:").pack(side="left")
        self.mine_coin_var = tk.StringVar(value="PRL (Pearl)")
        self.mine_coin_combo = ttk.Combobox(
            r2, textvariable=self.mine_coin_var, width=16, state="readonly",
            values=list(COIN_ALGO.keys()))
        self.mine_coin_combo.pack(side="left", padx=(6, 20))
        self.mine_coin_combo.bind("<<ComboboxSelected>>", self._on_coin_pick)
        ttk.Label(r2, text="算法/--coin:").pack(side="left")
        self.mine_algo_var = tk.StringVar(value=COIN_ALGO["PRL (Pearl)"])
        ttk.Entry(r2, textvariable=self.mine_algo_var, width=16).pack(
            side="left", padx=(6, 0))

        r3 = ttk.Frame(mine)
        r3.pack(fill="x", pady=(6, 0))
        ttk.Label(r3, text="矿池:").pack(side="left")
        self.mine_pool_var = tk.StringVar(value=COIN_POOLS["PRL (Pearl)"][0])
        self.mine_pool_combo = ttk.Combobox(
            r3, textvariable=self.mine_pool_var, width=30,
            values=COIN_POOLS["PRL (Pearl)"])
        self.mine_pool_combo.pack(side="left", padx=(6, 0),
                                  fill="x", expand=True)

        r4 = ttk.Frame(mine)
        r4.pack(fill="x", pady=(6, 0))
        ttk.Label(r4, text="钱包地址:").pack(side="left")
        self.mine_wallet_var = tk.StringVar(value=DEFAULT_WALLET)
        ttk.Entry(r4, textvariable=self.mine_wallet_var).pack(
            side="left", padx=(6, 0), fill="x", expand=True)

        r5 = ttk.Frame(mine)
        r5.pack(fill="x", pady=(6, 0))
        ttk.Label(r5, text="矿工名:").pack(side="left")
        self.mine_worker_var = tk.StringVar()
        ttk.Entry(r5, textvariable=self.mine_worker_var, width=20).pack(
            side="left", padx=(6, 6))
        ttk.Label(r5, text="留空 = 用设备名", foreground="#777",
                  wraplength=200).pack(side="left")

        # ---- 超频 (核心 / 显存 / 功耗) ----
        oc = ttk.LabelFrame(mine, text="超频", padding=8)
        oc.pack(fill="x", pady=(10, 0))

        def _oc_row(parent, label, modes, mode_var, val_var, unit,
                    first=False):
            """一行: [名称] [模式▾] [数值] [单位] —— 紧凑对齐, 不塞长提示.

            长提示若放行内会把整个面板撑宽 → 配置页横向溢出
            (用户得拉水平滚动条才能看全), 故统一放到块下方图例里。
            """
            row = ttk.Frame(parent)
            row.pack(fill="x", pady=(0 if first else 6, 0))
            ttk.Label(row, text=label, width=6,
                      anchor="e").pack(side="left")
            combo = ttk.Combobox(row, textvariable=mode_var, width=12,
                                 state="readonly", values=list(modes))
            combo.pack(side="left", padx=(8, 6))
            ttk.Entry(row, textvariable=val_var, width=10).pack(side="left")
            ttk.Label(row, text=unit, width=4,
                      anchor="w").pack(side="left", padx=(4, 0))
            return combo

        self.mine_oc_core_mode_var = tk.StringVar(value=CORE_MODES[0])
        self.mine_oc_core_var = tk.StringVar()
        _oc_row(oc, "核心:", CORE_MODES, self.mine_oc_core_mode_var,
                self.mine_oc_core_var, "MHz", first=True)

        self.mine_oc_mem_mode_var = tk.StringVar(value=MEM_MODES[0])
        self.mine_oc_mem_var = tk.StringVar()
        _oc_row(oc, "显存:", MEM_MODES, self.mine_oc_mem_mode_var,
                self.mine_oc_mem_var, "MHz")

        self.mine_oc_power_mode_var = tk.StringVar(value=POWER_MODES[0])
        self.mine_oc_power_var = tk.StringVar()
        _oc_row(oc, "功耗:", POWER_MODES, self.mine_oc_power_mode_var,
                self.mine_oc_power_var, "W")

        # 过热保护: 到该温度暂停该卡, 回落 10°C 恢复 (3070M 结温上限 105°C)
        tr = ttk.Frame(oc)
        tr.pack(fill="x", pady=(6, 0))
        ttk.Label(tr, text="过热保护:", width=6, anchor="e").pack(side="left")
        self.mine_temp_stop_var = tk.StringVar(value="105")
        ttk.Entry(tr, textvariable=self.mine_temp_stop_var,
                  width=10).pack(side="left", padx=(8, 4))
        ttk.Label(tr, text="°C", width=4, anchor="w").pack(side="left")
        ttk.Label(tr, text="到该温度暂停该卡 (3070M 结温上限 105; 默认 105)",
                  foreground="#777").pack(side="left")

        # 图例放块下方 (自动换行, 不撑宽面板)
        ttk.Label(
            oc, foreground="#777", wraplength=820, justify="left",
            text="核心 偏移(±) = 相对频率增减 (如 150), 走矿工参数, 推荐; "
                 "定频 = 锁定绝对频率 (如 1500), 走 nvidia-smi。\n"
                 "显存 锁频 = 固定频率 (如 810), 推荐; "
                 "偏移(±) = 相对最大显存频率增减。\n"
                 "功耗 = 显卡功耗上限 (W); 留空 = 不改。"
                 ).pack(anchor="w", pady=(8, 0))

        ttk.Label(
            mine, foreground="#777", wraplength=860,
            text="矿工软件放 miners/ 文件夹 (子文件夹整夹带入); 矿工名留空 = 用设备名 "
                 "$(hostname); 超频参数可在『局域网监控』里远程改并即时生效。"
                 ).pack(anchor="w", pady=(8, 0))

        # --- 局域网监控 (可选) ---
        mon = ttk.LabelFrame(
            f, text="局域网监控 (可选: Windows 端看算力/温度/频率/槽位, "
                    "远程超频, 日志收存)", padding=8)
        mon.pack(fill="x", pady=(0, 8))
        self.mon_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(mon, text="启用监控代理",
                        variable=self.mon_var).grid(row=0, column=0,
                                                    sticky="w")
        ttk.Label(mon, text=f"收集端地址 (http:// 与端口可省, 默认 :{DEFAULT_PORT}):").grid(
            row=0, column=1, sticky="e", padx=(10, 4))
        self.mon_url_var = tk.StringVar()
        ttk.Entry(mon, textvariable=self.mon_url_var, width=30).grid(
            row=0, column=2, sticky="w")
        ttk.Button(mon, text="检测本机IP", command=self.on_detect_ip).grid(
            row=0, column=3, sticky="w", padx=(6, 0))
        # 默认勾选: 内核错误/紧急事件即时上报
        self.mon_instant_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            mon, text="内核错误 / 紧急事件即时上报 (Xid·掉卡·过热·MCE 等立刻全量上报)",
            variable=self.mon_instant_var).grid(
            row=1, column=0, columnspan=4, sticky="w", pady=(6, 0))
        ttk.Label(
            mon, foreground="#777", wraplength=880,
            text="Windows 电脑运行 lan-monitor/『局域网矿机监控.exe』, "
                 "地址填它 (形如 http://192.168.2.100:8788); 代理每 5s 出站上报 "
                 "(主机名/卡数/每卡温度·核心·显存/PCI总线/槽位/算力), 远程超频立即生效"
                 "并持久化, 矿工日志存到该 Windows 的 logs\\ 目录; 仅限可信局域网 "
                 "(镜像需有 python3, 概览页可见)").grid(
            row=2, column=0, columnspan=4, sticky="w", pady=(4, 0))

        # --- 额外驱动 ---
        drv = ttk.LabelFrame(f, text="额外添加驱动 (.ko / 固件)", padding=8)
        drv.pack(fill="both", expand=True)
        hint = ("说明: .ko 必须为镜像内核版本编译 (vermagic 不符会被拒绝); "
                "固件文件名中的 @ 表示子目录, 如 ath10k@QCA988X@board.bin")
        ttk.Label(drv, text=hint, foreground="#777", wraplength=880).pack(
            anchor="w", pady=(0, 6))
        btns = ttk.Frame(drv)
        btns.pack(fill="x")
        self.ko_label = ttk.Label(btns, text="未选择 .ko 文件")
        ttk.Button(btns, text="选择 .ko…", command=self.on_pick_ko).pack(side="left")
        self.ko_label.pack(side="left", padx=8)
        ttk.Button(btns, text="选择固件文件…", command=self.on_pick_fw).pack(
            side="left", padx=(16, 0))
        self.fw_label = ttk.Label(btns, text="未选择固件文件")
        self.fw_label.pack(side="left", padx=8)
        f2 = ttk.Frame(drv)
        f2.pack(fill="x", pady=(6, 0))
        self.gpu_apt_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            f2, text="在线安装 NVIDIA 驱动 (首启 apt 装, 需联网)",
            variable=self.gpu_apt_var).pack(side="left")
        ttk.Label(f2, text="  APT源:").pack(side="left")
        self.apt_mirror_var = tk.StringVar()
        ttk.Entry(f2, textvariable=self.apt_mirror_var, width=30).pack(
            side="left", padx=4)
        ttk.Label(f2, foreground="#777", wraplength=240,
                  text="如 mirrors.tuna.tsinghua.edu.cn"
                  ).pack(side="left")
        self.ko_files: list[str] = []
        self.fw_files: list[str] = []

        # --- drivers/ 驱动包库 (含内置 NVIDIA 安装包) ---
        lib_head = ttk.Frame(drv)
        lib_head.pack(fill="x", pady=(10, 2))
        ttk.Label(lib_head, text="驱动包库 (drivers/ 文件夹, 单击勾选):",
                  foreground="#777").pack(side="left")
        self.refresh_pkg_btn = ttk.Button(lib_head, text="重新扫描",
                                          command=self._refresh_pkgs)
        self.refresh_pkg_btn.pack(side="right")
        pkg_box = ttk.Frame(drv)
        pkg_box.pack(fill="x", pady=(2, 0))
        cols = ("name", "kind", "size", "note")
        self.drv_pkg_tree = ttk.Treeview(pkg_box, columns=cols,
                                         show="headings", height=5)
        self.drv_pkg_tree.heading("name", text="驱动包")
        self.drv_pkg_tree.heading("kind", text="类型")
        self.drv_pkg_tree.heading("size", text="大小")
        self.drv_pkg_tree.heading("note", text="说明")
        self.drv_pkg_tree.column("name", width=320, anchor="w")
        self.drv_pkg_tree.column("kind", width=90, anchor="center")
        self.drv_pkg_tree.column("size", width=80, anchor="e")
        self.drv_pkg_tree.column("note", width=340, anchor="w")
        psb = ttk.Scrollbar(pkg_box, orient="vertical",
                            command=self.drv_pkg_tree.yview)
        self.drv_pkg_tree.configure(yscrollcommand=psb.set)
        self.drv_pkg_tree.pack(side="left", fill="x", expand=True)
        psb.pack(side="right", fill="y")
        self.drv_pkg_tree.bind("<Button-1>", self._on_pkg_click)
        self.pkg_checked: set[str] = set()
        self._scanned_pkgs = []
        ttk.Label(drv, foreground="#777",
                  text="勾选的 .run → 首启自动编译安装; .ko → 注入内核模块 "
                       "(vermagic 校验); 固件 → /lib/firmware。"
                       "NVIDIA 包需镜像有『内核头文件+编译工具』(见概览)"
                  ).pack(anchor="w", pady=(2, 0))

        # 常见驱动速查表
        ttk.Label(drv, text="镜像内驱动速查 (来自目录, 仅展示):",
                  foreground="#777").pack(anchor="w", pady=(10, 2))
        box = ttk.Frame(drv)
        box.pack(fill="both", expand=True)
        cats = ttk.Treeview(box, columns=("kind", "name"), show="headings", height=6)
        cats.heading("kind", text="类别")
        cats.heading("name", text="驱动")
        cats.column("kind", width=70, anchor="center")
        cats.column("name", width=700, anchor="w")
        cats.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(box, orient="vertical", command=cats.yview)
        cats.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.catalog_tree = cats
        self._mining_bins = []
        self._refresh_pkgs()
        self._refresh_mining()

    # ---------------- 事件 ----------------
    # ---------------- 输出位置 ----------------
    def _default_out_path(self, src: str) -> str:
        """按源文件名推导默认输出名 (同目录 + -customized 后缀)."""
        base = os.path.basename(src)
        stem, ext = os.path.splitext(base)
        # .raw.img / .img.gz 这类双后缀保留
        if stem.lower().endswith((".raw", ".qcow2")):
            stem = os.path.splitext(stem)[0]
        return os.path.join(os.path.dirname(src), f"{stem}-customized{ext}")

    def on_use_src_dir(self):
        """按当前源镜像填一个默认输出路径 (不再强制改源文件)."""
        src = self.path_var.get()
        if not os.path.isfile(src):
            messagebox.showinfo(APP_TITLE, "先选择镜像")
            return
        self.out_path_var.set(self._default_out_path(src))

    def on_pick_out_path(self):
        src = self.path_var.get()
        init = self.out_path_var.get() or (
            os.path.dirname(src) if os.path.isfile(src) else "")
        path = filedialog.asksaveasfilename(
            title="选择输出镜像保存位置",
            initialdir=init or None,
            initialfile=(os.path.basename(self._default_out_path(src))
                         if os.path.isfile(src) else "customized.img"),
            defaultextension=".img",
            filetypes=[("磁盘镜像", "*.img"), ("全部文件", "*.*")])
        if path:
            self.out_path_var.set(path)

    def on_pick_image(self):
        path = filedialog.askopenfilename(title="选择 Linux 镜像", filetypes=IMG_TYPES)
        if not path:
            return
        self.path_var.set(path)
        self.status_var.set("分析中…")
        self._prog_reset(0)
        self._set_prog(None, "分析镜像…")
        self.log(f"打开镜像: {path}")
        threading.Thread(target=self._open_worker, args=(path,), daemon=True).start()

    def _open_worker(self, path: str):
        try:
            info = self.session.open(path, progress=self.log)
            self.after(0, lambda: self._open_done(info))
        except Exception as e:  # noqa: BLE001 — 任何错误都要回显给用户
            self.after(0, lambda: self._open_fail(str(e)))

    def _open_done(self, info):
        self._prog_reset(100)
        s = self.session
        lines = [
            f"发行版      : {s.info.distro_name or s.info.distro_id} "
            f"({s.info.distro_id} {s.info.distro_version})",
            f"init 系统   : {s.info.init}",
            f"SSH 服务端  : {s.info.ssh_server or '未检测到'}  "
            f"({s.info.ssh_enabled_hint})",
            f"sudo        : {'有' if s.info.has_sudo else '无'}"
            + (f" (组: {s.info.sudo_group})" if s.info.sudo_group else ""),
            f"shell       : {s.info.shell}",
            f"网络管理    : {s.info.net_manager}"
            + (f" (推断网卡 {s.info.net_iface_hint})"
               if s.info.net_iface_hint else ""),
            f"内核        : {s.kernel or '未安装模块'}",
            f"根分区剩余  : {s.info.rootfs_free_mb} MB",
            f"编译依赖    : 内核头文件 {'有' if s.info.has_kernel_headers else '无'}, "
            f"gcc+make {'有' if s.info.has_toolchain else '无'}"
            + ("" if (s.info.has_kernel_headers and s.info.has_toolchain)
               else "  ⚠ NVIDIA 驱动首启编译需要两者都为『有』"),
            f"分区        : " + ", ".join(
                f"#{p.index} LBA{p.start_lba}"
                f"({'无大小' if p.sectors is None else str(p.size_bytes // 1024 // 1024) + 'MB'})"
                for p in s.loaded.partitions),
            f"已有账户    : " + ", ".join(f"{n}({u})" for n, u in s.info.existing_users),
            "",
            f"有线驱动 {len(s.drivers.wired)} 个: "
            + ", ".join(s.drivers.wired[:15]) + (" …" if len(s.drivers.wired) > 15 else ""),
            f"无线驱动 {len(s.drivers.wireless)} 个: "
            + (", ".join(s.drivers.wireless[:15]) or "无"),
            f"内建驱动 {len(s.drivers.builtin)} 个 (含 {len([b for b in s.drivers.builtin if b.endswith('_net.ko') or b.startswith('virtio')])} 个网络相关)",
        ]
        for n in s.info.notes:
            lines.append(f"提示        : {n}")
        self._set_text(self.ov_text, "\n".join(lines))

        # 驱动表
        self.drv_tree.delete(*self.drv_tree.get_children())
        for name in s.drivers.wired:
            self.drv_tree.insert("", "end", values=(name, "有线",
                                                    s.drivers.paths.get(name, "")))
        for name in s.drivers.wireless:
            self.drv_tree.insert("", "end", values=(name, "无线",
                                                    s.drivers.paths.get(name, "")))
        for name in s.drivers.builtin:
            self.drv_tree.insert("", "end", values=(name, "内建(其他)",
                                                    s.drivers.paths.get(name, "")))

        # 速查表
        self.catalog_tree.delete(*self.catalog_tree.get_children())
        for e in s.catalog():
            kind = "有线" if e.kind == "wired" else "无线"
            mark = "✓已含" if e.in_image else "✗缺"
            self.catalog_tree.insert("", "end", values=(
                kind, f"[{mark}] {e.name} — {e.chips}"))

        self._refresh_pkgs()

        # 静态 IP: 预填推断的网卡名
        if s.info.net_iface_hint and not self.net_iface_var.get():
            self.net_iface_var.set(s.info.net_iface_hint)

        # root 密码模式: 无 sudo 时默认切过去
        if not s.info.has_sudo:
            self.root_pw.set(True)
            self.sudo_var.set(False)
        self.apply_btn.configure(state="normal")
        self.status_var.set(f"分析完成: {s.info.distro_name or s.info.distro_id} / "
                            f"内核 {s.kernel or '?'}")
        self.log("分析完成 ✓")
        self.nb.select(0)

    def _open_fail(self, msg: str):
        self._prog_reset(0)
        self.status_var.set("打开失败")
        self.log(f"错误: {msg}")
        messagebox.showerror(APP_TITLE, msg)

    # ---------------- 驱动包库 ----------------
    def _refresh_pkgs(self):
        self._scanned_pkgs = scan_packages(default_drivers_dir())
        tree = self.drv_pkg_tree
        tree.delete(*tree.get_children())
        kind_cn = {"nvidia-run": "显卡安装包", "module": "内核模块",
                   "firmware": "固件"}
        for pkg in self._scanned_pkgs:
            mark = "☑" if pkg.path in self.pkg_checked else "☐"
            if pkg.kind == "nvidia-run":
                note = (f"NVIDIA {pkg.version} 安装包 — 支持 3070M 等全系; "
                        "写入镜像后首启自动编译安装")
                size = f"{pkg.size // 1024 // 1024}MB"
            elif pkg.kind == "module":
                note = "内核模块 .ko — vermagic 须与镜像内核一致"
                size = f"{pkg.size // 1024}KB"
            else:
                note = "固件 → 镜像 /lib/firmware/"
                size = f"{pkg.size // 1024}KB"
            tree.insert("", "end", iid=pkg.path,
                        values=(f"{mark} {pkg.name}", kind_cn[pkg.kind],
                                size, note))
        if not self._scanned_pkgs:
            tree.insert("", "end", values=(
                "☐ (驱动库为空)", "", "",
                f"把 .run / .ko / 固件文件放入 {default_drivers_dir()} 即可列出"))

    def _on_pkg_click(self, event):
        row = self.drv_pkg_tree.identify_row(event.y)
        if not row:
            return
        if row in self.pkg_checked:
            self.pkg_checked.discard(row)
            mark = "☐"
        else:
            self.pkg_checked.add(row)
            mark = "☑"
        vals = list(self.drv_pkg_tree.item(row, "values"))
        if vals and vals[0][:1] in ("☑", "☐"):
            vals[0] = mark + vals[0][1:]
            self.drv_pkg_tree.item(row, values=vals)

    # ---------------- 挖矿部署 ----------------
    def _refresh_mining(self):
        from .mining import scan_mining_dir, default_miners_dir
        self._mining_bins = scan_mining_dir(default_miners_dir())
        labels = []
        for b in self._mining_bins:
            size = (f"{b.size // 1024 // 1024}MB"
                    if b.size >= 1024 * 1024 else f"{b.size // 1024}KB")
            sub = f" [{b.subdir}]" if b.subdir else ""
            kind = "" if b.kind == "unknown" else f" ({b.kind})"
            labels.append(f"{b.name}{sub}{kind} — {size}")
        self.mine_bin_combo.configure(values=labels)
        if labels and not self.mine_bin_var.get():
            self.mine_bin_combo.current(0)
        elif not labels:
            self.mine_bin_var.set("")

    def _on_coin_pick(self, _event):
        coin = self.mine_coin_var.get()
        self.mine_algo_var.set(COIN_ALGO.get(coin, ""))
        pools = [p for p in COIN_POOLS.get(coin, []) if p]
        self.mine_pool_combo.configure(values=pools)
        if pools:
            self.mine_pool_var.set(pools[0])

    def _mine_bin_path(self) -> str:
        idx = self.mine_bin_combo.current()
        if idx < 0 or idx >= len(getattr(self, "_mining_bins", [])):
            raise ValueError("请先选择矿工软件 (miners/ 未扫描到可执行文件, "
                             "把矿工软件放入 miners/ 后点『扫描 miners/』)")
        return self._mining_bins[idx].path

    def _collect_mining(self) -> dict:
        return {
            "mine_bin": self._mine_bin_path(),
            "mine_pool": self.mine_pool_var.get().strip(),
            "mine_wallet": self.mine_wallet_var.get().strip(),
            "mine_algo": self.mine_algo_var.get().strip(),
            "mine_worker": self.mine_worker_var.get().strip(),
            "mine_watchdog": self.mine_watchdog_var.get(),
            "mine_oc_core": self.mine_oc_core_var.get().strip(),
            "mine_oc_mem": self.mine_oc_mem_var.get().strip(),
            "mine_oc_power": self.mine_oc_power_var.get().strip(),
            "mine_oc_core_mode": mode_to_val(
                "core", self.mine_oc_core_mode_var.get()),
            "mine_oc_mem_mode": mode_to_val(
                "mem", self.mine_oc_mem_mode_var.get()),
            "mine_oc_power_mode": mode_to_val(
                "power", self.mine_oc_power_mode_var.get()),
            "mine_temp_stop": self.mine_temp_stop_var.get().strip(),
        }

    # ---------------- 预设 ----------------
    def _expand_percent(self) -> int:
        raw = (self.expand_pct_var.get() or "100").strip().rstrip("%").strip()
        try:
            n = int(raw)
        except ValueError:
            raise ValueError(f"扩容百分比须为 1–100 的整数: {raw!r}") from None
        if not 1 <= n <= 100:
            raise ValueError(f"扩容百分比须为 1–100: {n}")
        return n

    def _collect_form(self) -> dict:
        return {
            "acc_enabled": self.acc_enabled.get(),
            "username": self.user_var.get().strip(),
            "password": self.pw_var.get(),
            "root_pw": self.root_pw.get(),
            "sudo": self.sudo_var.get(),
            "ssh": self.ssh_var.get(),
            "ssh_pw": self.ssh_pw_var.get(),
            "hostname": self.net_hostname_var.get().strip(),
            "mine_enabled": self.mine_var.get(),
            "mine_bin": (self._mine_bin_path()
                         if self.mine_var.get() else ""),
            "mine_pool": self.mine_pool_var.get().strip(),
            "mine_wallet": self.mine_wallet_var.get().strip(),
            "mine_algo": self.mine_algo_var.get().strip(),
            "mine_worker": self.mine_worker_var.get().strip(),
            "mine_watchdog": self.mine_watchdog_var.get(),
            "mine_oc_core": self.mine_oc_core_var.get().strip(),
            "mine_oc_mem": self.mine_oc_mem_var.get().strip(),
            "mine_oc_power": self.mine_oc_power_var.get().strip(),
            "mine_oc_core_mode": mode_to_val(
                "core", self.mine_oc_core_mode_var.get()),
            "mine_oc_mem_mode": mode_to_val(
                "mem", self.mine_oc_mem_mode_var.get()),
            "mine_oc_power_mode": mode_to_val(
                "power", self.mine_oc_power_mode_var.get()),
            "mine_temp_stop": self.mine_temp_stop_var.get().strip(),
            "monitor_enabled": self.mon_var.get(),
            "monitor_server": self.mon_url_var.get().strip(),
            "monitor_instant": self.mon_instant_var.get(),
            "net_enabled": self.net_var.get(),
            "iface": self.net_iface_var.get().strip(),
            "ip": self.net_ip_var.get().strip(),
            "gateway": self.net_gw_var.get().strip(),
            "dns": self.net_dns_var.get().strip(),
            "expand": self.expand_var.get(),
            "expand_pct": self._expand_percent(),
            "wear": self.wear_var.get(),
            "cloudinit_off": self.cloudinit_off_var.get(),
            "out_path": self.out_path_var.get().strip(),
            "gpu_apt": self.gpu_apt_var.get(),
            "apt_mirror": self.apt_mirror_var.get().strip(),
            "pkg_checked": list(self.pkg_checked),
            "ko_files": list(self.ko_files),
            "fw_files": list(self.fw_files),
        }

    def _apply_form(self, d: dict):
        self.acc_enabled.set(bool(d.get("acc_enabled", True)))
        self.user_var.set(str(d.get("username", "")))
        self.pw_var.set(str(d.get("password", "")))
        self.pw2_var.set(str(d.get("password", "")))
        self.root_pw.set(bool(d.get("root_pw", False)))
        self.sudo_var.set(bool(d.get("sudo", True)))
        self.ssh_var.set(bool(d.get("ssh", True)))
        self.ssh_pw_var.set(bool(d.get("ssh_pw", True)))
        self.net_hostname_var.set(str(d.get("hostname", "")))
        self.mine_var.set(bool(d.get("mine_enabled", False)))
        self.mine_pool_var.set(str(d.get("mine_pool", "")))
        self.mine_wallet_var.set(str(d.get("mine_wallet", "")))
        self.mine_algo_var.set(str(d.get("mine_algo", "")))
        self.mine_worker_var.set(str(d.get("mine_worker", "")))
        self.mine_watchdog_var.set(bool(d.get("mine_watchdog", True)))
        self.mine_oc_core_var.set(str(d.get("mine_oc_core", "")))
        self.mine_oc_mem_var.set(str(d.get("mine_oc_mem", "")))
        self.mine_oc_power_var.set(str(d.get("mine_oc_power", "")))
        self.mine_oc_core_mode_var.set(mode_to_disp(
            "core", str(d.get("mine_oc_core_mode", "offset"))))
        self.mine_oc_mem_mode_var.set(mode_to_disp(
            "mem", str(d.get("mine_oc_mem_mode", "lock"))))
        self.mine_oc_power_mode_var.set(mode_to_disp(
            "power", str(d.get("mine_oc_power_mode", "limit"))))
        self.mine_temp_stop_var.set(str(d.get("mine_temp_stop", "105") or "105"))
        self.mon_var.set(bool(d.get("monitor_enabled", False)))
        self.mon_url_var.set(str(d.get("monitor_server", "")))
        self.mon_instant_var.set(bool(d.get("monitor_instant", True)))
        # 矿工二进制: 按路径回选 (扫描列表里找)
        want = str(d.get("mine_bin", ""))
        if want:
            for i, b in enumerate(getattr(self, "_mining_bins", [])):
                if b.path == want:
                    self.mine_bin_combo.current(i)
                    break
        self.net_var.set(bool(d.get("net_enabled", False)))
        self.net_iface_var.set(str(d.get("iface", "")))
        self.net_ip_var.set(str(d.get("ip", "")))
        self.net_gw_var.set(str(d.get("gateway", "")))
        self.net_dns_var.set(str(d.get("dns", "")))
        self.expand_var.set(bool(d.get("expand", False)))
        self.expand_pct_var.set(str(d.get("expand_pct", 100)))
        self.wear_var.set(bool(d.get("wear", False)))
        self.cloudinit_off_var.set(bool(d.get("cloudinit_off", True)))
        self.out_path_var.set(str(d.get("out_path", "")))
        self.gpu_apt_var.set(bool(d.get("gpu_apt", False)))
        self.apt_mirror_var.set(str(d.get("apt_mirror", "")))
        self.pkg_checked = set(x for x in (d.get("pkg_checked") or []))
        try:
            self._refresh_pkgs()      # 重绘驱动包勾选 (重扫本地目录, 很快)
        except Exception:             # noqa: BLE001 — 驱动库缺失不应阻断预设读取
            pass
        self.ko_files = list(d.get("ko_files") or [])
        self.fw_files = list(d.get("fw_files") or [])
        self.ko_label.configure(
            text=(f"已选 {len(self.ko_files)} 个 .ko"
                  if self.ko_files else "未选择 .ko 文件"))
        self.fw_label.configure(
            text=(f"已选 {len(self.fw_files)} 个固件"
                  if self.fw_files else "未选择固件文件"))

    # ---------------- 预设卡槽管理 ----------------
    def _refresh_slots(self, select: str | None = None):
        try:
            names = presets.list_slots()
        except PresetError as e:
            self.preset_status.set(f"预设读取失败: {e}")
            names = []
        if not names:
            names = [presets.DEFAULT_SLOT]
        self.slot_combo.configure(values=names)
        want = select or self.slot_var.get()
        if want not in names:
            want = presets.DEFAULT_SLOT if presets.DEFAULT_SLOT in names else names[0]
        self.slot_var.set(want)
        self.preset_status.set(f"{len(names)} 个卡槽 · 当前: {want}")

    def on_pick_slot(self, _evt=None):
        """切卡槽时自动加载该槽 (无需再点读取)."""
        name = self.slot_var.get()
        try:
            data = presets.load_slot(name)
        except PresetError as e:
            messagebox.showerror(APP_TITLE, str(e))
            return
        if data is None:
            self.preset_status.set(f"卡槽 {name} 为空 (点『保存』把当前设置存入)")
            return
        self._apply_form(data)
        self.preset_status.set(f"已载入卡槽 {name} ✓")
        self.log(f"已载入预设卡槽: {name}")

    def on_save_preset(self):
        """保存到当前选中的卡槽 (全部字段, 含所有勾选项)."""
        name = self.slot_var.get() or presets.DEFAULT_SLOT
        try:
            data = self._collect_form()
            path = presets.save_slot(data, name=name)
        except (PresetError, ValueError, OSError) as e:
            messagebox.showerror(APP_TITLE, f"保存预设失败: {e}")
            return
        self._refresh_slots(select=name)
        self.preset_status.set(f"已存入卡槽「{name}」(全部字段+密码加密) ✓")
        self.log(f"预设已保存到卡槽 {name}: {path}")

    def on_save_slot_as(self):
        from tkinter import simpledialog
        name = simpledialog.askstring(APP_TITLE, "新卡槽名称:",
                                      initialvalue=self.slot_var.get(),
                                      parent=self)
        if not name:
            return
        try:
            data = self._collect_form()
            presets.save_slot(data, name=name.strip())
        except (PresetError, ValueError, OSError) as e:
            messagebox.showerror(APP_TITLE, f"另存云失败: {e}")
            return
        self._refresh_slots(select=name.strip())
        self.preset_status.set(f"已另存为卡槽「{name.strip()}」✓")

    def on_load_preset(self):
        name = self.slot_var.get()
        try:
            data = presets.load_slot(name)
        except PresetError as e:
            messagebox.showerror(APP_TITLE, str(e))
            return
        if data is None:
            self.preset_status.set(f"卡槽 {name} 还没有内容")
            return
        self._apply_form(data)
        self.preset_status.set(f"已读取卡槽「{name}」全部设置 ✓")
        self.log(f"预设已读取: {name}")

    def on_rename_slot(self):
        from tkinter import simpledialog
        old = self.slot_var.get()
        new = simpledialog.askstring(APP_TITLE, f"把卡槽「{old}」重命名为:",
                                     initialvalue=old, parent=self)
        if not new or new.strip() == old:
            return
        try:
            presets.rename_slot(old, new.strip())
        except PresetError as e:
            messagebox.showerror(APP_TITLE, str(e))
            return
        self._refresh_slots(select=new.strip())

    def on_delete_slot(self):
        name = self.slot_var.get()
        if not messagebox.askyesno(APP_TITLE, f"删除卡槽「{name}」?"):
            return
        try:
            presets.delete_slot(name)
        except PresetError as e:
            messagebox.showerror(APP_TITLE, str(e))
            return
        self._refresh_slots()

    # ---------------- 批量生成 ----------------
    def open_batch_dialog(self):
        dlg = tk.Toplevel(self)
        dlg.title("批量生成静态 IP 镜像")
        dlg.transient(self)
        dlg.resizable(False, False)
        frm = ttk.Frame(dlg, padding=12)
        frm.pack(fill="both", expand=True)

        ttk.Label(frm, text="源镜像:").grid(row=0, column=0, sticky="e", pady=4)
        cur = self.path_var.get()
        self.b_src_var = tk.StringVar(value=cur if os.path.isfile(cur) else "")
        ttk.Entry(frm, textvariable=self.b_src_var, width=54).grid(
            row=0, column=1, sticky="w", padx=6)
        ttk.Button(frm, text="浏览…", command=self._pick_batch_src).grid(
            row=0, column=2)

        ttk.Label(frm, text="输出目录:").grid(row=1, column=0, sticky="e", pady=4)
        self.b_out_var = tk.StringVar(
            value=os.path.dirname(cur) if os.path.isfile(cur) else "")
        ttk.Entry(frm, textvariable=self.b_out_var, width=54).grid(
            row=1, column=1, sticky="w", padx=6)
        ttk.Button(frm, text="选择…", command=self._pick_batch_out).grid(
            row=1, column=2)

        ttk.Label(frm, text="网段:").grid(row=2, column=0, sticky="e", pady=4)
        self.b_subnet_var = tk.StringVar(value="192.168.2.x")
        ttk.Entry(frm, textvariable=self.b_subnet_var, width=14).grid(
            row=2, column=1, sticky="w", padx=6)
        ttk.Label(frm, text="起始末位:").grid(row=3, column=0, sticky="e", pady=4)
        self.b_start_var = tk.StringVar(value="10")
        ttk.Entry(frm, textvariable=self.b_start_var, width=8).grid(
            row=3, column=1, sticky="w", padx=6)
        ttk.Label(frm, text="数量:").grid(row=4, column=0, sticky="e", pady=4)
        self.b_count_var = tk.StringVar(value="5")
        ttk.Entry(frm, textvariable=self.b_count_var, width=8).grid(
            row=4, column=1, sticky="w", padx=6)
        ttk.Label(frm, text="前缀长度:").grid(row=5, column=0, sticky="e", pady=4)
        self.b_prefix_var = tk.StringVar(value="24")
        ttk.Entry(frm, textvariable=self.b_prefix_var, width=8).grid(
            row=5, column=1, sticky="w", padx=6)
        ttk.Label(frm, text="设备名前缀:").grid(row=6, column=0, sticky="e",
                                                 pady=4)
        self.b_host_var = tk.StringVar(value="")
        ttk.Entry(frm, textvariable=self.b_host_var, width=18).grid(
            row=6, column=1, sticky="w", padx=6)
        ttk.Label(frm, foreground="#777",
                  text="留空=不改主机名; 填 rig → 各机为 rig-10, rig-11 "
                       "(前缀-末位IP, 与静态IP一一对应)").grid(
            row=6, column=2, sticky="w", padx=(6, 0))

        ttk.Label(
            frm, foreground="#777", wraplength=430,
            text="其余定制 (账户/SSH/网关/DNS/扩容/寿命优化/驱动) 按主窗口"
                 "『定制配置』页当前勾选执行; 网关/DNS 用主窗口固定 IP 一栏的值; "
                 "每份文件名自带 IP, 如 openwrt_192.168.2.10.img").grid(
            row=7, column=0, columnspan=3, sticky="w", pady=(8, 0))

        # 变量同时挂到 dlg 上 (对话框自包含, 便于测试与复用)
        for _n in ("b_src_var", "b_out_var", "b_subnet_var", "b_start_var",
                   "b_count_var", "b_prefix_var", "b_host_var"):
            setattr(dlg, _n, getattr(self, _n))

        btns = ttk.Frame(frm)
        btns.grid(row=8, column=0, columnspan=3, sticky="e", pady=(12, 0))
        self.batch_start_btn = ttk.Button(btns, text="开始生成",
                                          command=lambda: self.on_batch_start(dlg))
        self.batch_start_btn.pack(side="left", padx=(0, 8))
        ttk.Button(btns, text="关闭", command=dlg.destroy).pack(side="left")
        return dlg

    def _pick_batch_src(self):
        path = filedialog.askopenfilename(title="选择源镜像", filetypes=IMG_TYPES)
        if path:
            self.b_src_var.set(path)
            if not self.b_out_var.get():
                self.b_out_var.set(os.path.dirname(path))

    def _pick_batch_out(self):
        d = filedialog.askdirectory(title="选择输出目录")
        if d:
            self.b_out_var.set(d)

    def on_batch_start(self, dlg):
        try:
            src = self.b_src_var.get().strip()
            if not os.path.isfile(src):
                raise ValueError(f"源镜像不存在: {src or '(未选择)'}")
            out = self.b_out_var.get().strip()
            if not out:
                raise ValueError("请选择输出目录")
            ips = ips_from_subnet(self.b_subnet_var.get(),
                                  self.b_start_var.get(),
                                  self.b_count_var.get())
            try:
                prefix = int((self.b_prefix_var.get() or "24").strip())
            except ValueError:
                raise ValueError("前缀长度须为整数") from None
            if not 0 <= prefix <= 32:
                raise ValueError(f"前缀长度须为 0–32: {prefix}")
            pct = self._expand_percent()
            chosen = [p for p in self._scanned_pkgs
                      if p.path in self.pkg_checked]
            runs = [p for p in chosen if p.kind == "nvidia-run"]
            if len(runs) > 1:
                raise ValueError("NVIDIA 安装包只能勾选一个")
            mods = [p.path for p in chosen if p.kind == "module"]
            fws = [p.path for p in chosen if p.kind == "firmware"]
            mc = None
            if self.mine_var.get():
                mc = self._collect_mining()   # 会校验矿工已选
                if not mc["mine_pool"] or not mc["mine_wallet"]:
                    raise ValueError("挖矿部署需填写矿池地址与钱包地址")
            host_base = self.b_host_var.get().strip()
            if host_base:
                from .netcfg import hostnames_for_ips
                hostnames_for_ips(host_base, ips)   # 提前校验命名
            acc_on = self.acc_enabled.get()
            pw, pw2 = self.pw_var.get(), self.pw2_var.get()
            user = self.user_var.get().strip()
            if acc_on and pw != pw2:
                raise ValueError("两次输入的密码不一致")
            if acc_on and not self.root_pw.get() and not user:
                raise ValueError("请填写用户名, 或勾选『仅设 root 密码』")
        except ValueError as e:
            messagebox.showerror(APP_TITLE, str(e))
            return
        cfg = dict(
            username=(user if acc_on else ""),
            password=(pw if acc_on else ""),
            root_password=(self.root_pw.get() if acc_on else False),
            add_sudo=self.sudo.get(),
            ssh=self.ssh_var.get(), ssh_pw=self.ssh_pw_var.get(),
            iface=self.net_iface_var.get().strip(),
            gateway=self.net_gw_var.get().strip(),
            dns=self.net_dns_var.get().strip(),
            expand=self.expand_var.get(), expand_pct=pct,
            wear=self.wear_var.get(),
            gpu_run=(runs[0].path if runs else ""),
            hostname_base=host_base,
            **({"mine_bin": mc["mine_bin"], "mine_pool": mc["mine_pool"],
                "mine_wallet": mc["mine_wallet"], "mine_algo": mc["mine_algo"],
                "mine_worker": mc["mine_worker"],
                "mine_watchdog": mc["mine_watchdog"],
                "mine_oc_core": mc["mine_oc_core"],
                "mine_oc_mem": mc["mine_oc_mem"],
                "mine_oc_power": mc["mine_oc_power"],
                "mine_oc_core_mode": mc["mine_oc_core_mode"],
                "mine_oc_mem_mode": mc["mine_oc_mem_mode"],
                "mine_oc_power_mode": mc["mine_oc_power_mode"],
                "mine_temp_stop": mc["mine_temp_stop"]} if mc else {}),
            monitor_server=(self.mon_url_var.get().strip()
                            if self.mon_var.get() else ""),
            ko_files=list(self.ko_files) + mods,
            fw_files=list(self.fw_files) + fws)
        self.batch_start_btn.configure(state="disabled")
        self.status_var.set(f"批量生成中 (0/{len(ips)}) …")
        threading.Thread(target=self._batch_worker,
                         args=(dlg, src, out, ips, prefix, cfg),
                         daemon=True).start()

    def _batch_worker(self, dlg, src, out, ips, prefix, cfg):
        def prog(msg: str):
            self.log(msg)
        try:
            rep = batch_customize(src, out, ips, prefix=prefix,
                                  progress=prog, **cfg)
            self.after(0, lambda: self._batch_done(dlg, rep, None))
        except Exception as e:  # noqa: BLE001
            self.after(0, lambda e=e: self._batch_done(dlg, None, str(e)))

    def _batch_done(self, dlg, rep, err):
        self.status_var.set("就绪" if err is None else "批量失败")
        try:
            dlg.destroy()
        except tk.TclError:
            pass
        try:
            self.batch_start_btn.configure(state="normal")
        except tk.TclError:
            pass
        if err:
            messagebox.showerror(APP_TITLE, f"批量生成失败: {err}")
            return
        msg = [f"成功 {len(rep['ok'])} 份, 失败 {len(rep['failed'])} 份"]
        for ip, path in rep["ok"][:8]:
            msg.append(f"✓ {ip} → {os.path.basename(path)}")
        if len(rep["ok"]) > 8:
            msg.append(f"… 其余 {len(rep['ok']) - 8} 份见日志")
        for ip, e in rep["failed"]:
            msg.append(f"✗ {ip}: {e}")
        messagebox.showinfo(APP_TITLE, "\n".join(msg))

    def on_pick_ko(self):
        paths = filedialog.askopenfilenames(
            title="选择 .ko 模块文件", filetypes=[("内核模块", "*.ko *.ko.xz *.ko.zst"), ("全部", "*.*")])
        if paths:
            self.ko_files = list(paths)
            self.ko_label.configure(text=f"已选 {len(paths)} 个 .ko")

    def on_pick_fw(self):
        paths = filedialog.askopenfilenames(title="选择固件文件")
        if paths:
            self.fw_files = list(paths)
            self.fw_label.configure(text=f"已选 {len(paths)} 个固件")

    def on_apply(self):
        if self._busy:
            return
        s = self.session
        try:
            s.plan = type(s.plan)()   # 重置计划
            if self.acc_enabled.get():
                pw, pw2 = self.pw_var.get(), self.pw2_var.get()
                if pw != pw2:
                    messagebox.showwarning(APP_TITLE, "两次输入的密码不一致")
                    return
                s.plan_account(self.user_var.get().strip(), pw,
                               add_sudo=self.sudo_var.get(),
                               set_root_password=self.root_pw.get())
            if self.ssh_var.get() or self.ssh_pw_var.get():
                s.plan_ssh(enable=self.ssh_var.get(),
                           password_auth=self.ssh_pw_var.get())
            if self.cloudinit_off_var.get():
                s.plan_cloud_init_disable()
            # 驱动包库勾选项
            chosen = [p for p in self._scanned_pkgs
                      if p.path in self.pkg_checked]
            runs = [p for p in chosen if p.kind == "nvidia-run"]
            if len(runs) > 1:
                messagebox.showwarning(APP_TITLE,
                                       "NVIDIA 安装包只能勾选一个, 已取第一个")
                runs = runs[:1]
            mods = [p.path for p in chosen if p.kind == "module"]
            fws = [p.path for p in chosen if p.kind == "firmware"]
            if runs:
                s.plan_gpu(runs[0].path,
                           apt_mirror=self.apt_mirror_var.get().strip(),
                           will_expand=self.expand_var.get())
            elif self.gpu_apt_var.get():
                s.plan_gpu("", apt_online=True,
                           apt_mirror=self.apt_mirror_var.get().strip())
            if self.ko_files or self.fw_files or mods or fws:
                s.plan_drivers(list(self.ko_files) + mods,
                               list(self.fw_files) + fws)
            hn = self.net_hostname_var.get().strip()
            if hn:
                s.plan_hostname(hn)
            if self.net_var.get():
                s.plan_net(iface=self.net_iface_var.get().strip(),
                           ip_prefix=self.net_ip_var.get().strip(),
                           gateway=self.net_gw_var.get().strip(),
                           dns=self.net_dns_var.get().strip())
            if self.expand_var.get():
                s.plan_expand(percent=self._expand_percent())
            if self.wear_var.get():
                s.plan_wear()
            if self.mine_var.get():
                mc = self._collect_mining()
                s.plan_mining(mc["mine_bin"], pool=mc["mine_pool"],
                              wallet=mc["mine_wallet"], algo=mc["mine_algo"],
                              worker=mc["mine_worker"],
                              watchdog=mc["mine_watchdog"],
                              oc_core=mc["mine_oc_core"],
                              oc_mem=mc["mine_oc_mem"],
                              oc_power=mc["mine_oc_power"],
                              oc_core_mode=mc["mine_oc_core_mode"],
                              oc_mem_mode=mc["mine_oc_mem_mode"],
                              oc_power_mode=mc["mine_oc_power_mode"],
                              temp_stop=mc["mine_temp_stop"])
            if self.mon_var.get():
                s.plan_monitor(self.mon_url_var.get().strip(),
                               instant_alert=self.mon_instant_var.get())
        except (ValueError, SessionError) as e:
            messagebox.showerror(APP_TITLE, str(e))
            return

        # ---- 产物自检 (方案 C): 计划里的关键文件先自检, 防"坏镜像出门" ----
        from .selfcheck import check_files, summarize
        texts: dict[str, str] = {}
        for p, b in s.plan.files_put.items():
            if (p.endswith("/start.sh") or "/netplan/" in p
                    or p.endswith("journald.conf") or p.endswith("fstab")):
                try:
                    texts[p] = b.decode("utf-8", "replace")
                except Exception:                       # noqa: BLE001
                    pass
        sc = check_files(texts)
        errs, warns = summarize(sc)
        if errs:
            messagebox.showerror(
                APP_TITLE,
                "产物自检发现 %d 个致命问题, 已阻止 (否则镜像大概率不可用):\n\n"
                % errs + "\n".join("⛔ " + m for lv, m in sc if lv == "error"))
            self.log("自检拦截: " + "; ".join(m for lv, m in sc if lv == "error"))
            return

        plan_lines = self._describe_plan(s.plan)
        if not plan_lines:
            messagebox.showinfo(APP_TITLE, "没有需要执行的变更")
            return
        if warns:
            plan_lines = ["⚠ 自检警告 %d 条:" % warns] + \
                ["   ⚠ " + m for lv, m in sc if lv == "warn"] + [""] + plan_lines
        if not messagebox.askokcancel(
                "确认定制",
                "将对镜像执行以下修改 (镜像会被就地修改):\n\n" + "\n".join(plan_lines)):
            return

        self._busy = True
        self.apply_btn.configure(state="disabled")
        self._prog_reset(0)
        self.status_var.set("应用中…")
        threading.Thread(target=self._apply_worker, daemon=True).start()

    @staticmethod
    def _describe_plan(plan) -> list[str]:
        out = []
        for d in plan.dirs_mkdir:
            out.append(f"mkdir  {d}")
        for p in plan.files_put:
            out.append(f"写入   {p}")
        for p in plan.files_append:
            out.append(f"追加   {p}")
        for p in plan.files_rm:
            out.append(f"禁用   {p} (改名 .imgtool-off)")
        for link, tgt in plan.symlinks.items():
            out.append(f"链接   {link} → {tgt}")
        for rel, _ in plan.ko_payloads:
            out.append(f"注入   {rel}")
        for w in plan.warnings:
            out.append(f"⚠ {w}")
        return out

    def _apply_worker(self):
        out = self.out_path_var.get().strip()
        try:
            res = self.session.apply(progress=self.log,
                                     out_path=out or None,
                                     backup=(not out)
                                     and not self.skip_backup_var.get())
            if res.ok:
                checks = self.session.verify()
                self.after(0, lambda: self._apply_done(res, checks))
            else:
                self.after(0, lambda: self._apply_fail(res))
        except Exception as e:  # noqa: BLE001
            self.after(0, lambda: self._apply_fail_msg(str(e)))

    def _apply_done(self, res, checks):
        self._busy = False
        self._prog_reset(100)
        self.apply_btn.configure(state="normal")
        self.status_var.set("应用完成 ✓ 镜像已可烧录")
        self.log("e2fsck 验证通过 (rc=0) ✓")
        messagebox.showinfo(
            APP_TITLE,
            "定制完成, 镜像已通过文件系统校验!\n\n" + "\n".join(checks) +
            "\n\n现在可以用 Rufus/balenaEtcher 烧录进 U 盘.")
        self.nb.select(0)

    def _apply_fail(self, res):
        self._busy = False
        self._prog_reset(0)
        self.apply_btn.configure(state="normal")
        self.status_var.set("应用失败")
        self.log("失败: " + "; ".join(res.warnings))
        messagebox.showerror(APP_TITLE,
                             "应用失败 (原镜像未被修改或已回滚前状态):\n"
                             + "\n".join(res.warnings))

    def _apply_fail_msg(self, msg: str):
        self._busy = False
        self._prog_reset(0)
        self.apply_btn.configure(state="normal")
        self.status_var.set("应用失败")
        self.log(f"错误: {msg}")
        messagebox.showerror(APP_TITLE, msg)

    # ---------------- 工具 ----------------
    def log(self, msg: str):
        self._log_q.put(msg)
        text = msg or ""
        m = re.search(r"(\d{1,3})%", text)
        if m:
            self._log_q.put(("prog", min(100, int(m.group(1))), text))
        elif any(k in text for k in ("切片", "复制源镜像", "备份原镜像",
                                     "写回镜像", "debugfs", "e2fsck",
                                     "逐项读回")):
            self._log_q.put(("prog", None, text))

    def _set_prog(self, p, text=""):
        """p=None → 不确定态(动画); 0-100 → 确定态."""
        try:
            if p is None:
                if str(self.prog.cget("mode")) != "indeterminate":
                    self.prog.stop()
                    self.prog.configure(mode="indeterminate")
                    self.prog.start(15)
            else:
                if str(self.prog.cget("mode")) != "determinate":
                    self.prog.stop()
                    self.prog.configure(mode="determinate")
                self.prog_var.set(p)
            if text:
                self.prog_lbl.set(text[:22])
        except tk.TclError:
            pass

    def _prog_reset(self, val=0):
        try:
            self.prog.stop()
            self.prog.configure(mode="determinate")
            self.prog_var.set(val)
            self.prog_lbl.set("")
        except tk.TclError:
            pass

    def on_detect_ip(self):
        """检测本机 IP 并填入收集端地址 (可手改)."""
        ip = local_ip()
        self.mon_url_var.set(f"http://{ip}:{DEFAULT_PORT}")
        self.log(f"检测到本机 IP: {ip} → 收集端地址已填入 "
                 f"(形如 http://{ip}:{DEFAULT_PORT})")

    def _poll_log(self):
        try:
            while True:
                msg = self._log_q.get_nowait()
                if isinstance(msg, tuple) and msg and msg[0] == "prog":
                    self._set_prog(msg[1], msg[2] if len(msg) > 2 else "")
                    continue
                self.log_text.configure(state="normal")
                self.log_text.insert("end", msg + "\n")
                self.log_text.see("end")
                self.log_text.configure(state="disabled")
        except queue.Empty:
            pass
        self.after(100, self._poll_log)

    @staticmethod
    def _set_text(widget: tk.Text, content: str):
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", content)
        widget.configure(state="disabled")


def main():
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()
