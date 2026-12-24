"""ImageSession: GUI/CLI 与核心之间的编排层.

一个 Session 对应一次"打开镜像 → 分析 → 配置 → 应用"的生命周期.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field

from .apply import execute
from .catalog import annotate_in_image, catalog_by_kind
from .drivers import DriverReport, scan_drivers
from .image import LoadedImage, open_image
from .inspect import SystemInfo, inspect_system
from .diskopt import build_expand_plan, build_wear_plan
from .netcfg import NetOptions, build_net_plan, hostnames_for_ips
from .plan import (ChangePlan, build_account_plan, build_cloud_init_disable_plan,
                    build_driver_plan, build_hostname_plan, build_ssh_plan)

if getattr(sys, "frozen", False):          # PyInstaller onefile: 数据解压到 _MEIPASS
    TOOLS_DIR = os.path.join(sys._MEIPASS, "tools")
else:
    TOOLS_DIR = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools")


# 首启下载 .run 用的内置 HTTP 服务 (单例)
_RUN_HTTP_SERVER: dict = {}
_RUN_HTTP_LOCK = __import__("threading").Lock()


class SessionError(Exception):
    pass


def batch_customize(source: str, out_dir: str, ips: list[str], *,
                    username: str = "", password: str = "",
                    root_password: bool = False, add_sudo: bool = True,
                    ssh: bool = True, ssh_pw: bool = True,
                    iface: str = "", gateway: str = "", dns: str = "",
                    prefix: int = 24,
                    expand: bool = False, expand_pct: int = 100,
                    wear: bool = False, gpu_run: str = "",
                    hostname_base: str = "",
                    mine_bin: str = "", mine_pool: str = "",
                    mine_wallet: str = "", mine_algo: str = "",
                    mine_worker: str = "", mine_watchdog: bool = True,
                    mine_oc_core: str = "", mine_oc_mem: str = "",
                    mine_oc_power: str = "", mine_oc_core_mode: str = "offset",
                    mine_oc_mem_mode: str = "lock",
                    mine_oc_power_mode: str = "limit",
                    mine_temp_stop: str = "",
                    monitor_server: str = "",
                    ko_files: list[str] | None = None,
                    fw_files: list[str] | None = None,
                    progress=None) -> dict:
    """一份源镜像 → N 个副本, 每个写不同静态 IP, 其余定制项相同.

    返回 {"ok": [(ip, path), ...], "failed": [(ip, 错误), ...]};
    单张失败不中断整批.
    """
    import shutil

    from .image import decompress, sniff_format

    if not os.path.isfile(source):
        raise SessionError(f"源镜像不存在: {source}")
    if not ips:
        raise SessionError("IP 列表为空")
    fmt = sniff_format(source)
    if fmt.startswith("compressed") or fmt == "qcow2":
        if progress:
            progress(f"解压/转换源镜像: {os.path.basename(source)} …")
        source = decompress(source, progress=None)
    os.makedirs(out_dir, exist_ok=True)
    stem = os.path.basename(source)
    for suf in (".img", ".raw", ".dd", ".bin"):
        if stem.lower().endswith(suf):
            stem = stem[: -len(suf)]
            break
    hnames = hostnames_for_ips(hostname_base, ips)   # 提前校验命名规则
    ok: list[tuple[str, str]] = []
    failed: list[tuple[str, str]] = []
    for i, ip in enumerate(ips, 1):
        dest = os.path.join(out_dir, f"{stem}_{ip}.img")
        tag = f"[{i}/{len(ips)}] {ip}"
        try:
            if progress:
                progress(f"{tag}: 复制镜像 …")
            shutil.copyfile(source, dest)
            s = Session()
            try:
                s.open(dest)
                if hnames:
                    s.plan_hostname(hnames[i - 1])
                if root_password:
                    s.plan_account("", password, set_root_password=True)
                elif username:
                    s.plan_account(username, password, add_sudo=add_sudo)
                if ssh or ssh_pw:
                    s.plan_ssh(enable=ssh, password_auth=ssh_pw)
                s.plan_net(iface=iface, ip_prefix=f"{ip}/{prefix}",
                           gateway=gateway, dns=dns)
                if expand:
                    s.plan_expand(percent=expand_pct)
                if wear:
                    s.plan_wear()
                if gpu_run:
                    s.plan_gpu(gpu_run)
                if ko_files or fw_files:
                    s.plan_drivers(list(ko_files or []), list(fw_files or []))
                if mine_bin:
                    s.plan_mining(mine_bin, pool=mine_pool,
                                  wallet=mine_wallet, algo=mine_algo,
                                  worker=mine_worker, watchdog=mine_watchdog,
                                  oc_core=mine_oc_core, oc_mem=mine_oc_mem,
                                  oc_power=mine_oc_power,
                                  oc_core_mode=mine_oc_core_mode,
                                  oc_mem_mode=mine_oc_mem_mode,
                                  oc_power_mode=mine_oc_power_mode,
                                  temp_stop=mine_temp_stop)
                if monitor_server:
                    s.plan_monitor(monitor_server)
                res = s.apply()
                if not res.ok:
                    raise SessionError("; ".join(res.warnings) or "apply 失败")
            finally:
                s.close()
            ok.append((ip, dest))
            if progress:
                progress(f"{tag}: ✓ {os.path.basename(dest)}")
        except Exception as e:  # noqa: BLE001 — 单张失败不中断整批
            failed.append((ip, str(e)))
            if progress:
                progress(f"{tag}: ✗ {e}")
    return {"ok": ok, "failed": failed}


@dataclass
class Session:
    image_path: str = ""
    work_dir: str = ""
    loaded: LoadedImage | None = None
    info: SystemInfo | None = None
    drivers: DriverReport | None = None
    plan: ChangePlan = field(default_factory=ChangePlan)
    _kernels: list[str] = field(default_factory=list)

    # ---- 打开与分析 ----
    def open(self, image_path: str, decompress_dir: str | None = None,
             progress=None) -> SystemInfo:
        self.close()
        self.image_path = image_path
        self.loaded = open_image(image_path, decompress_dir, progress=progress)
        self.info = inspect_system(self.loaded.ext4)
        self.drivers = scan_drivers(self.loaded.ext4)
        self._kernels = list(self.drivers.kernels)
        return self.info

    @property
    def kernel(self) -> str:
        return self._kernels[0] if self._kernels else ""

    def catalog(self):
        if self.drivers is None:
            return []
        for e in catalog_by_kind("wired") + catalog_by_kind("wireless"):
            e.in_image = False
            e.is_builtin = False
        annotate_in_image(catalog_by_kind("wired") + catalog_by_kind("wireless"),
                          self.drivers)
        return catalog_by_kind("wired") + catalog_by_kind("wireless")

    # ---- 计划 ----
    def plan_account(self, username: str, password: str, add_sudo: bool = True,
                     set_root_password: bool = False) -> ChangePlan:
        self._require_open()
        vol = self.loaded.ext4
        files = {}
        for p in ("/etc/passwd", "/etc/shadow", "/etc/group"):
            try:
                files[p] = vol.read_file(p)
            except (FileNotFoundError, IsADirectoryError):
                pass
        p = build_account_plan(self.info, username=username, password=password,
                               files=files, add_sudo=add_sudo,
                               set_root_password=set_root_password)
        self.plan.merge(p)
        return p

    def plan_ssh(self, enable: bool = True, password_auth: bool = True) -> ChangePlan:
        self._require_open()
        vol = self.loaded.ext4
        ssh_enabled = False
        unit_path = ""
        if self.info.init == "systemd" and self.info.sshd_unit:
            unit_path = f"/lib/systemd/system/{self.info.sshd_unit}"
            if not vol.exists(unit_path):
                unit_path = f"/usr/lib/systemd/system/{self.info.sshd_unit}"
            unit_name = self.info.sshd_unit
            ssh_enabled = vol.exists(
                f"/etc/systemd/system/multi-user.target.wants/{unit_name}")
        conf = b""
        if password_auth:
            try:
                conf = vol.read_file("/etc/ssh/sshd_config")
            except (FileNotFoundError, IsADirectoryError):
                conf = b""
        if enable:
            p = build_ssh_plan(self.info, ssh_enabled=ssh_enabled,
                               ssh_unit=unit_path,
                               ensure_password_auth=password_auth,
                               sshd_config=conf)
            self.plan.merge(p)
            return p
        c = ChangePlan()
        c.skipped.append("未选择开启 SSH")
        return c

    def plan_drivers(self, ko_files: list[str] | None = None,
                     firmware_files: list[str] | None = None) -> ChangePlan:
        self._require_open()
        vol = self.loaded.ext4
        rep = self.drivers
        existing = set(rep.wired) | set(rep.wireless) | set(rep.builtin)
        existing_paths = {}
        for name, rel in rep.paths.items():
            existing_paths[name[:-3] if name.endswith(".ko") else name] = \
                "/lib/modules/" + self.kernel + "/" + rel \
                if not rel.startswith("/") else rel
        p = build_driver_plan(self.info, kernel=self.kernel,
                              ko_files=ko_files, firmware_files=firmware_files,
                              existing_modules=existing,
                              existing_paths=existing_paths)
        self.plan.merge(p)
        return p

    def plan_net(self, iface: str = "", ip_prefix: str = "", gateway: str = "",
                 dns: str = "") -> ChangePlan:
        """设置固定 IP: 按镜像的网络管理器生成对应配置 (openwrt/ifupdown/...)."""
        self._require_open()
        if not (ip_prefix or "").strip():
            raise SessionError("设置固定 IP 需要指定 IP/前缀 (如 192.168.1.50/24)")
        vol = self.loaded.ext4
        files: dict[str, bytes] = {}

        def take(path: str):
            try:
                files[path] = vol.read_file(path)
            except (FileNotFoundError, IsADirectoryError, OSError):
                pass

        # 注意: /etc/resolv.conf 必须一起收集!
        # 基础镜像若是在 WSL 之类的构建环境里做的, 会带着
        # "nameserver 172.30.64.1"(不存在的虚拟网关) → 刷到矿机上 DNS 全挂。
        # 不收集它, netcfg 里的重写逻辑就永远看不到这个文件、静默失效。
        for pth in ("/etc/network/interfaces", "/etc/dhcpcd.conf",
                    "/etc/resolv.conf",
                    "/lib/systemd/system/systemd-networkd.service",
                    "/usr/lib/systemd/system/systemd-networkd.service"):
            take(pth)
        for dirp, suffix in (("/etc/netplan", ".yaml"),
                             ("/etc/NetworkManager/system-connections", ".nmconnection"),
                             ("/etc/systemd/network", ".network")):
            try:
                names = vol.listdir(dirp)
            except (FileNotFoundError, OSError):
                names = []
            for n in sorted(names):
                if n in (".", "..") or n.startswith(".") or not n.endswith(suffix):
                    continue
                take(f"{dirp}/{n}")
        try:
            p = build_net_plan(self.info.net_manager,
                               NetOptions(iface=(iface or "").strip(),
                                          ip_prefix=(ip_prefix or "").strip(),
                                          gateway=(gateway or "").strip(),
                                          dns=(dns or "").strip()),
                               files)
        except ValueError as e:
            raise SessionError(str(e)) from e
        self.plan.merge(p)
        return p

    def plan_mining(self, bin_path: str, *, pool: str, wallet: str,
                    algo: str = "", worker: str = "",
                    template: str = "auto", watchdog: bool = True,
                    oc_core: str = "", oc_mem: str = "",
                    oc_power: str = "", oc_core_mode: str = "offset",
                    oc_mem_mode: str = "lock",
                    oc_power_mode: str = "limit",
                    temp_stop: str = "") -> ChangePlan:
        """部署矿工: 矿工文件 → /opt/miner/ + start.sh + 看门狗 + 开机自启."""
        self._require_open()
        if not os.path.isfile(bin_path):
            raise SessionError(f"矿工二进制不存在: {bin_path}")
        from .mining import (_is_elf, build_mining_plan, plan_miner_copy,
                             resolve_template)
        vol = self.loaded.ext4
        dest_sub, relmap = plan_miner_copy(bin_path)
        try:
            total = sum(os.path.getsize(src) for src in relmap)
        except OSError as e:
            raise SessionError(f"读取矿工文件失败: {e}") from e
        free = vol.free_bytes
        if total > free * 9 // 10:
            raise SessionError(
                f"矿工文件合计 {total // 1024 // 1024}MB 超过镜像根分区剩余空间 "
                f"{free // 1024 // 1024}MB, 无法注入")
        files_map: dict[str, bytes] = {}
        exec_dests: list[str] = []
        bin_abs = os.path.abspath(bin_path)
        bin_dest = ""
        for src, rel in relmap.items():
            dest = f"/opt/miner/{dest_sub}/{rel}"
            with open(src, "rb") as f:
                files_map[dest] = f.read()
            if os.path.abspath(src) == bin_abs:
                bin_dest = dest
            if dest.endswith(".sh") or dest == bin_dest or _is_elf(src):
                exec_dests.append(dest)
        destdir = f"/opt/miner/{dest_sub}"
        tmpl = resolve_template(template, os.path.basename(bin_abs))
        has_gpu = any(k.startswith("/opt/gpu-driver/")
                      for k in self.plan.files_put)
        try:
            p = build_mining_plan(
                self.info, miner_files=files_map, bin_dest=bin_dest,
                destdir=destdir, pool=pool, wallet=wallet, algo=algo,
                worker=worker, template=tmpl, watchdog=watchdog,
                has_gpu=has_gpu, oc_core=oc_core, oc_mem=oc_mem,
                oc_power=oc_power, oc_core_mode=oc_core_mode,
                oc_mem_mode=oc_mem_mode, oc_power_mode=oc_power_mode,
                temp_stop=temp_stop)
        except ValueError as e:
            raise SessionError(str(e)) from e
        for dest in exec_dests:
            p.chmod[dest] = 0o755
        self.plan.merge(p)
        return p

    def plan_monitor(self, server_url: str,
                     instant_alert: bool = True) -> ChangePlan:
        """局域网监控代理: 开机向 Windows 收集端上报 (算力/温度/频率/槽位/日志),
        并接收远程超频指令 (立即生效 + 持久化到 /etc/imgtool-oc.conf)."""
        self._require_open()
        from .monitor import build_monitor_plan
        p = build_monitor_plan(self.info, server_url=server_url,
                              instant_alert=instant_alert)
        self.plan.merge(p)
        return p

    def plan_hostname(self, hostname: str) -> ChangePlan:
        """自定义设备名称 (主机名) — 挖矿软件上报名常取 $(hostname)."""
        self._require_open()
        vol = self.loaded.ext4
        files: dict[str, bytes] = {}
        for pth in ("/etc/hostname", "/etc/hosts", "/etc/config/system"):
            try:
                files[pth] = vol.read_file(pth)
            except (FileNotFoundError, IsADirectoryError, OSError):
                pass
        try:
            p = build_hostname_plan(self.info, hostname, files=files)
        except ValueError as e:
            raise SessionError(str(e)) from e
        self.plan.merge(p)
        return p

    def plan_gpu(self, run_path: str = "", *, apt_online: bool = False,
                 apt_mirror: str = "", will_expand: bool = False) -> ChangePlan:
        """NVIDIA 驱动: 预置 .run (需空间校验) 或 apt 在线安装模式.

        will_expand: 是否同时启用了「首启自动扩容」。
            启用了的话, 镜像烧到盘上首启会把根分区扩到整盘 —— 那时空间
            远大于当前的固定小分区 (Ubuntu cloud 镜像根分区只有 ~2.5GB,
            NVIDIA .run 有 ~440MB, 现在塞不下但扩容后绰绰有余)。
            因此扩容开启时放宽校验, 只提示不阻断。
        """
        self._require_open()
        data = b""
        name = ""
        run_url = ""
        if run_path:
            if not os.path.isfile(run_path):
                raise SessionError(f"驱动包不存在: {run_path}")
            size = os.path.getsize(run_path)
            free = self.loaded.ext4.free_bytes
            fits = size <= free * 9 // 10
            if not fits:
                if will_expand:
                    # 装不下但会扩容 → 改成「首启下载」: 镜像里只留 URL,
                    # 首启扩容后再下载安装 (此时空间充足)
                    run_url = self._run_local_url(run_path)
                    if not run_url:
                        raise SessionError(
                            f"驱动包 {size // 1024 // 1024}MB 超过镜像根分区剩余 "
                            f"{free // 1024 // 1024}MB, 且无法建立本机下载地址。"
                            f"请把 .run 放到已启用的 HTTP 目录, 或改用在线安装模式")
                    name = os.path.basename(run_path)
                    self.plan.warnings.append(
                        f"驱动包 {size // 1024 // 1024}MB 装不进当前根分区 "
                        f"(剩余 {free // 1024 // 1024}MB) → 已改为「首启下载」: "
                        f"目标机首启扩容后自动从 {run_url} 下载安装 "
                        f"(需联网, 约 {size // 1024 // 1024}MB)")
                else:
                    raise SessionError(
                        f"驱动包 {size // 1024 // 1024}MB 超过镜像根分区剩余空间 "
                        f"{free // 1024 // 1024}MB, 无法注入。两种解法: "
                        f"① 勾选「首启自动扩容」(推荐, 会改成首启下载安装); "
                        f"② 改用在线安装模式 (不选 .run 并勾选在线安装)")
            else:
                with open(run_path, "rb") as f:
                    data = f.read()
                name = os.path.basename(run_path)
        elif not apt_online:
            raise SessionError("未选择驱动包, 也未启用在线安装模式")
        from .gpu import build_gpu_plan

        def _try(path: str):
            try:
                return self.loaded.ext4.read_file(path)
            except (FileNotFoundError, IsADirectoryError, OSError):
                return None

        p = build_gpu_plan(self.info, run_name=name, run_bytes=data,
                           has_headers=self.info.has_kernel_headers,
                           has_toolchain=self.info.has_toolchain,
                           apt_mirror=apt_mirror, apt_online=apt_online,
                           run_url=run_url,
                           default_grub=_try("/etc/default/grub"),
                           grub_cfg=_try("/boot/grub/grub.cfg"))
        self.plan.merge(p)
        return p

    def _run_local_url(self, run_path: str) -> str:
        """把 .run 通过本机内置 HTTP 服务暴露给矿机首启下载。

        镜像装不下 .run 时用: 首启脚本从 http://<本机局域网IP>:<端口>/<文件名>
        拉取。返回 URL, 起不来则返回 "" (调用方报错)。
        """
        import http.server
        import socket
        import threading

        # 已在跑就直接复用 (按目录缓存)
        served_dir = os.path.dirname(os.path.abspath(run_path))
        with _RUN_HTTP_LOCK:
            inst = _RUN_HTTP_SERVER.get("server")
            if inst and _RUN_HTTP_SERVER.get("dir") == served_dir:
                return _RUN_HTTP_SERVER["url_template"] % os.path.basename(run_path)

        # 本机局域网 IP (矿机要能访问到)
        lan_ip = ""
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            # 只为让内核按路由表选出口地址, 不真发包; 用公网地址避免依赖
            # 某个特定局域网 (原实现写死 192.168.2.1, 换网段就取不到)
            s.connect(("8.8.8.8", 80))
            lan_ip = s.getsockname()[0]
            s.close()
        except Exception:
            try:
                lan_ip = socket.gethostbyname(socket.gethostname())
            except Exception:
                lan_ip = ""
        if not lan_ip:
            return ""

        class _H(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *a, **kw):
                super().__init__(*a, directory=served_dir, **kw)
            def log_message(self, *a):
                pass

        try:
            srv = http.server.ThreadingHTTPServer(("0.0.0.0", 0), _H)
        except OSError:
            return ""
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        tpl = f"http://{lan_ip}:{port}/%s"
        with _RUN_HTTP_LOCK:
            _RUN_HTTP_SERVER.update({"server": srv, "dir": served_dir,
                                     "url_template": tpl})
        return tpl % os.path.basename(run_path)

    def plan_expand(self, percent: int = 100) -> ChangePlan:
        """首启自动扩容: 生成扩容脚本 + 按 init 系统启用 (幂等).

        percent: 占整盘剩余空间的百分比, 100 = 用尽整盘.
        """
        self._require_open()
        p = build_expand_plan(self.info, percent=percent)
        self.plan.merge(p)
        return p

    def plan_cloud_init_disable(self) -> ChangePlan:
        """禁用 cloud-init: 避免首启被云初始化改掉静态 IP / 主机名."""
        self._require_open()
        vol = self.loaded.ext4
        files: dict[str, bytes] = {}
        for p in ("/etc/cloud/cloud.cfg", "/etc/cloud/cloud.cfg.d/90_dpkg.cfg"):
            try:
                files[p] = vol.read_file(p)
            except (FileNotFoundError, IsADirectoryError, OSError):
                pass
        p = build_cloud_init_disable_plan(self.info, files=files)
        self.plan.merge(p)
        return p

    def plan_wear(self) -> ChangePlan:
        """U盘寿命优化: 减少磁盘写入 (fstab/journald/apt 定时器/OpenWrt remount)."""
        self._require_open()
        vol = self.loaded.ext4
        files: dict[str, bytes] = {}

        def take(path: str):
            try:
                files[path] = vol.read_file(path)
            except (FileNotFoundError, IsADirectoryError, OSError):
                pass

        for pth in ("/etc/fstab", "/etc/systemd/journald.conf",
                    "/etc/dphys-swapfile"):
            take(pth)
        # journald drop-in 目录: 基础镜像常在这里放 volatile.conf, 会按字母序
        # 覆盖主配置 —— 必须读进来交给 build_wear_plan 对账。
        for d in ("/etc/systemd/journald.conf.d",
                  "/usr/lib/systemd/journald.conf.d",
                  "/run/systemd/journald.conf.d"):
            try:
                for nm in vol.listdir(d):
                    take(f"{d}/{nm}")
            except (FileNotFoundError, IsADirectoryError, OSError):
                pass
        for base in ("/lib/systemd/system", "/usr/lib/systemd/system"):
            for unit in ("apt-daily.timer", "apt-daily-upgrade.timer",
                         "apt-daily.socket", "apt-daily-upgrade.socket"):
                take(f"{base}/{unit}")
        p = build_wear_plan(self.info, files=files)
        self.plan.merge(p)
        return p

    # ---- 执行 ----
    def apply(self, progress=None, out_path: str | None = None,
              backup: bool = False) -> "object":
        """执行计划.

        out_path: 另存到该路径 (源镜像不动); None = 就地修改源镜像.
        backup:   就地模式下先备份源镜像.
        """
        self._require_open()
        if self.plan.empty:
            raise SessionError("计划为空: 请先勾选要执行的定制项")
        if not os.path.isdir(TOOLS_DIR):
            raise SessionError(f"缺少 tools 目录 (e2fsprogs): {TOOLS_DIR}")
        li = self.loaded
        # ★ drop-in 覆盖对账 (通用保险) ★
        # 检查计划里要写的文件会不会被**同目录已有文件**覆盖:
        #   systemd/journald/netplan/apt/modprobe → 字母序靠后者生效
        #   sshd                                   → 靠前者生效 (相反!)
        # 这类冲突**不会报错**, 只会"配了不生效还查不出原因", 必须提前发现。
        try:
            from .plan import audit_dropin_order
            for _w in audit_dropin_order(self.plan, li.ext4):
                self.plan.warnings.append("drop-in 对账: " + _w)
        except Exception:                      # noqa: BLE001
            pass
        # modules 元数据并入 + existing 收集交给 execute 内部处理
        res = execute(li.path, li.rootfs_offset, li.rootfs.size_bytes,
                      self.plan, TOOLS_DIR, self.work_dir or
                      os.path.join(os.path.dirname(li.path), ".imgtool_work"),
                      progress=progress, out_path=out_path, backup=backup)
        # 另存模式: 后续 verify 要读输出文件
        if out_path and getattr(res, "ok", False):
            try:
                res.out_path = os.path.abspath(out_path)
            except Exception:  # noqa: BLE001
                pass
        return res

    def verify(self) -> list[str]:
        """应用后重读镜像, 返回人话验证清单."""
        self._require_open()
        self.close()
        self.loaded = open_image(self.image_path)
        vol = self.loaded.ext4
        self.info = inspect_system(vol)
        self.drivers = scan_drivers(vol)
        checks = []
        pw = vol.read_file("/etc/passwd").decode("utf-8", "replace")
        sh = vol.read_file("/etc/shadow").decode("utf-8", "replace")
        orig_names = {"root", "daemon", "nobody", "service"}
        for line in pw.splitlines():
            name = line.split(":")[0]
            m = [l for l in sh.splitlines() if l.startswith(name + ":")]
            if m and m[0].split(":")[1].startswith("$6$"):
                verb = "已设密码" if name in orig_names else "已创建"
                checks.append(f"账户 {name}: {verb}, 密码哈希 $6$ ✓")
        if self.info.ssh_server:
            checks.append(f"SSH 服务端: {self.info.ssh_server}")
        for pth in sorted(self.plan.files_put):
            if pth in ("/etc/passwd", "/etc/shadow", "/etc/group"):
                continue        # 账户三件套已单独校验
            try:
                ok = vol.exists(pth)
            except OSError:
                ok = False
            checks.append(f"文件 {pth}: " + ("已写入 ✓" if ok else "缺失 ✗"))
        checks.append(f"有线驱动 {len(self.drivers.wired)} 个, "
                      f"无线 {len(self.drivers.wireless)} 个")

        # ---- 产物自检 (方案 C): 读回关键文件, 检查"会不会开不了机/上不了网/挖不了矿"
        from .selfcheck import check_files, summarize
        texts: dict[str, str] = {}
        for p in ("/etc/fstab", "/etc/systemd/journald.conf",
                  "/etc/netplan/60-imgtool-static.yaml"):
            try:
                texts[p] = vol.read_file(p).decode("utf-8", "replace")
            except (FileNotFoundError, IsADirectoryError, OSError):
                pass
        # 挖矿启动脚本 (路径随矿工名)
        for p in sorted(self.plan.files_put):
            if p.endswith("/start.sh"):
                try:
                    texts[p] = vol.read_file(p).decode("utf-8", "replace")
                except (FileNotFoundError, IsADirectoryError, OSError):
                    pass
        sc = check_files(texts)
        errs, warns = summarize(sc)
        for lv, msg in sc:
            if lv == "error":
                checks.append(f"⛔ 自检: {msg}")
            elif lv == "warn":
                checks.append(f"⚠ 自检: {msg}")
        if errs == 0 and warns == 0:
            checks.append("产物自检: 无问题 ✓")
        return checks

    def close(self):
        if self.loaded is not None:
            self.loaded.close()
            self.loaded = None

    def _require_open(self):
        if self.loaded is None or self.info is None:
            raise SessionError("请先打开镜像")
