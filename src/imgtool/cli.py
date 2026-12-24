"""CLI: 分析 / 定制 镜像 (无 GUI 场景, 也便于脚本化).

用法:
  python -m imgtool analyze <镜像>
  python -m imgtool customize <镜像> --user admin --password Passw0rd! [--ssh]
                               [--root-password] [--ko a.ko ...] [--firmware fw...]
                               [-o 输出镜像]
"""
from __future__ import annotations

import argparse
import shutil
import sys

from .session import Session, SessionError


def cmd_analyze(path: str) -> int:
    s = Session()
    try:
        s.open(path)
    except Exception as e:  # noqa: BLE001
        print(f"错误: {e}", file=sys.stderr)
        return 2
    i, d = s.info, s.drivers
    print(f"发行版     : {i.distro_name or i.distro_id}")
    print(f"init       : {i.init}")
    print(f"SSH        : {i.ssh_server or '未检测到'} ({i.ssh_enabled_hint})")
    print(f"sudo       : {'有 ' + i.sudo_group if i.has_sudo else '无'}")
    print(f"网络管理   : {i.net_manager}"
          + (f" (推断网卡 {i.net_iface_hint})" if i.net_iface_hint else ""))
    print(f"内核       : {s.kernel}")
    try:
        hn = s.loaded.ext4.read_file("/etc/hostname").decode(
            "utf-8", "replace").strip()
    except OSError:
        hn = ""
    if not hn and i.distro_id == "openwrt":
        import re as _re
        try:
            m = _re.search(r"option hostname '([^']*)'",
                           s.loaded.ext4.read_file(
                               "/etc/config/system").decode("utf-8", "replace"))
            hn = m.group(1) if m else ""
        except OSError:
            hn = ""
    print(f"主机名     : {hn or '(未设置)'}")
    print(f"根分区剩余 : {i.rootfs_free_mb} MB")
    print(f"编译依赖   : 头文件 {'有' if i.has_kernel_headers else '无'}, "
          f"gcc+make {'有' if i.has_toolchain else '无'}")
    from .gpu import default_drivers_dir, scan_packages
    pkgs = scan_packages(default_drivers_dir())
    print(f"驱动包库   : {len(pkgs)} 个 ({default_drivers_dir()})")
    for pkg in pkgs:
        extra = f" v{pkg.version}" if pkg.version else ""
        print(f"  - [{pkg.kind}] {pkg.name} "
              f"({pkg.size // 1024 // 1024}MB){extra}")
    print(f"有线驱动   : {len(d.wired)} 个")
    for n in d.wired:
        print(f"  - {n}")
    print(f"无线驱动   : {len(d.wireless)} 个")
    for n in d.wireless:
        print(f"  - {n}")
    for n in i.notes:
        print(f"提示       : {n}")
    s.close()
    return 0


def cmd_customize(args) -> int:
    s = Session()
    try:
        s.open(args.image)
        if args.output and args.output != args.image:
            shutil.copystat if False else shutil.copy2(args.image, args.output)
            s.close()
            s.open(args.output)
        if args.root_password:
            # root-only 模式: 只设 root 密码, 不建新用户
            s.plan_account("", args.password or "", set_root_password=True)
        elif args.user and args.password:
            s.plan_account(args.user, args.password, add_sudo=not args.no_sudo,
                           set_root_password=False)
        if args.ssh or args.no_password_auth:
            s.plan_ssh(enable=args.ssh, password_auth=not args.no_password_auth)
        if args.ko or args.firmware:
            s.plan_drivers(args.ko or [], args.firmware or [])
        if args.ip:
            s.plan_net(iface=args.iface or "", ip_prefix=args.ip,
                       gateway=args.gateway or "", dns=args.dns or "")
        if args.hostname:
            s.plan_hostname(args.hostname)
        if args.mine_bin:
            s.plan_mining(args.mine_bin, pool=args.pool or "",
                          wallet=args.wallet or "",
                          algo=args.algo or "", worker=args.worker or "",
                          watchdog=not args.no_watchdog,
                          oc_core=args.oc_core or "",
                          oc_mem=args.oc_mem or "",
                          oc_power=args.oc_power or "")
        if args.monitor:
            s.plan_monitor(args.monitor)
        if args.gpu_run or getattr(args, "gpu_apt", False):
            s.plan_gpu(args.gpu_run or "",
                       apt_online=not bool(args.gpu_run),
                       apt_mirror=getattr(args, "apt_mirror", "") or "")
        if args.expand or args.expand_pct != 100:
            s.plan_expand(percent=args.expand_pct)
        if args.usb_opt:
            s.plan_wear()
        if s.plan.empty:
            print("没有配置任何变更", file=sys.stderr)
            return 1
        from .gui import App
        print("计划变更:")
        for line in App._describe_plan(s.plan):
            print(" ", line)
        res = s.apply(progress=print)
        if not res.ok:
            print("失败: " + "; ".join(res.warnings), file=sys.stderr)
            return 3
        for c in s.verify():
            print(" ✓", c)
        print("完成: 镜像已通过 e2fsck 校验")
        return 0
    except (ValueError, SessionError) as e:
        print(f"错误: {e}", file=sys.stderr)
        return 2
    finally:
        s.close()


def cmd_batch(args) -> int:
    """批量: 一份源镜像 → N 个副本, 各带不同静态 IP."""
    from .netcfg import ips_from_subnet
    from .session import batch_customize
    try:
        ips = ips_from_subnet(args.subnet, args.start, args.count)
    except ValueError as e:
        print(f"错误: {e}", file=sys.stderr)
        return 2
    if not args.password:
        print("错误: 批量需要 --password (或 --root-password 模式下同样需要)",
              file=sys.stderr)
        return 2
    out = args.output or "batch-out"
    print(f"批量生成 {len(ips)} 份: {ips[0]} … {ips[-1]} → {out}")
    rep = batch_customize(
        args.image, out, ips,
        username=args.user or "", password=args.password,
        root_password=args.root_password, add_sudo=not args.no_sudo,
        ssh=args.ssh, ssh_pw=not args.no_password_auth,
        iface=args.iface or "", gateway=args.gateway or "",
        dns=args.dns or "",
        expand=(args.expand or args.expand_pct != 100),
        expand_pct=args.expand_pct, wear=args.usb_opt,
        gpu_run=args.gpu_run or "",
        hostname_base=args.hostname or "",
        mine_bin=args.mine_bin or "", mine_pool=args.pool or "",
        mine_wallet=args.wallet or "", mine_algo=args.algo or "",
        mine_worker=args.worker or "",
        mine_watchdog=not args.no_watchdog,
        mine_oc_core=args.oc_core or "", mine_oc_mem=args.oc_mem or "",
        mine_oc_power=args.oc_power or "",
        monitor_server=args.monitor or "",
        ko_files=args.ko, fw_files=args.firmware,
        progress=print)
    print(f"成功 {len(rep['ok'])} / {len(ips)}")
    for ip, err in rep["failed"]:
        print(f"  ✗ {ip}: {err}", file=sys.stderr)
    return 0 if not rep["failed"] else 4


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="imgtool", description="Linux 镜像定制工具")
    sub = ap.add_subparsers(dest="cmd", required=True)
    pa = sub.add_parser("analyze", help="只读分析镜像")
    pa.add_argument("image")
    pc = sub.add_parser("customize", help="定制镜像 (就地修改, 先备份!)")
    pc.add_argument("image")
    pc.add_argument("-o", "--output", help="输出到新镜像 (默认就地修改)")
    pc.add_argument("--user")
    pc.add_argument("--password")
    pc.add_argument("--root-password", action="store_true", help="仅设 root 密码")
    pc.add_argument("--no-sudo", action="store_true")
    pc.add_argument("--ssh", action="store_true", default=True)
    pc.add_argument("--no-password-auth", action="store_true")
    pc.add_argument("--ko", nargs="*", default=[])
    pc.add_argument("--firmware", nargs="*", default=[])
    pc.add_argument("--ip", help="静态 IP/前缀, 如 192.168.1.50/24 (按镜像网络管理器写入)")
    pc.add_argument("--iface", help="网卡名 (留空按镜像配置推断)")
    pc.add_argument("--gateway")
    pc.add_argument("--dns", help="多个用空格/逗号分隔")
    pc.add_argument("--expand", action="store_true",
                    help="首启自动扩容根分区至整盘")
    pc.add_argument("--expand-pct", type=int, default=100, metavar="1-100",
                    help="扩容占剩余空间百分比 (100=整盘, 非100时蕴含 --expand)")
    pc.add_argument("--gpu-run", metavar="PATH",
                    help="预置 NVIDIA .run 安装包 (首启自动编译安装)")
    pc.add_argument("--hostname", metavar="NAME",
                    help="自定义设备名称 (主机名, 挖矿上报名可取本机名)")
    pc.add_argument("--mine-bin", metavar="PATH",
                    help="矿工二进制 (miners/ 内; 子目录整夹带入)")
    pc.add_argument("--pool", help="矿池地址, 如 stratum+tcp://host:port")
    pc.add_argument("--wallet", help="钱包地址")
    pc.add_argument("--algo", default="", help="算法 (如 kawpow)")
    pc.add_argument("--worker", default="", help="矿工名 (留空=开机取设备名)")
    pc.add_argument("--no-watchdog", action="store_true",
                    help="不启用看门狗")
    pc.add_argument("--oc-core", metavar="MHz",
                    help="GPU 核心锁频 (nvidia-smi -lgc, 负值=降频)")
    pc.add_argument("--oc-mem", metavar="MHz",
                    help="显存锁频 (nvidia-smi -lmc)")
    pc.add_argument("--oc-power", metavar="W", help="功耗上限 (nvidia-smi -pl)")
    pc.add_argument("--monitor", metavar="URL",
                    help="局域网监控收集端地址 (如 http://192.168.2.100:8788)")
    pc.add_argument("--gpu-apt", action="store_true",
                    help="NVIDIA 驱动在线安装模式 (镜像根分区放不下 .run 时用)")
    pc.add_argument("--apt-mirror", metavar="HOST", default="",
                    help="可选 APT 镜像源主机名 (如 mirrors.tuna.tsinghua.edu.cn), "
                         "首启自动换源加速")
    pc.add_argument("--usb-opt", action="store_true",
                    help="U盘寿命优化: 日志进内存/noatime/禁swap/关后台定时器")
    # ---- 批量 ----
    pb = sub.add_parser("batch", help="批量: 一份源镜像 → 多个不同静态 IP 副本")
    pb.add_argument("image")
    pb.add_argument("--subnet", required=True, help="网段, 如 192.168.2 或 192.168.2.x")
    pb.add_argument("--start", required=True, type=int, help="起始末位 (1-254)")
    pb.add_argument("--count", required=True, type=int, help="生成数量")
    pb.add_argument("--output", "-o", help="输出目录 (默认 ./batch-out)")
    pb.add_argument("--user")
    pb.add_argument("--password")
    pb.add_argument("--root-password", action="store_true", help="仅设 root 密码")
    pb.add_argument("--no-sudo", action="store_true")
    pb.add_argument("--ssh", action="store_true", default=True)
    pb.add_argument("--no-password-auth", action="store_true")
    pb.add_argument("--iface", help="网卡名 (留空按镜像配置推断)")
    pb.add_argument("--gateway")
    pb.add_argument("--dns", help="多个用空格/逗号分隔")
    pb.add_argument("--expand", action="store_true", help="首启自动扩容")
    pb.add_argument("--expand-pct", type=int, default=100, metavar="1-100",
                    help="扩容占剩余空间百分比 (100=整盘)")
    pb.add_argument("--usb-opt", action="store_true", help="U盘寿命优化")
    pb.add_argument("--gpu-run", metavar="PATH",
                    help="预置 NVIDIA .run 安装包")
    pb.add_argument("--hostname", metavar="PREFIX",
                    help="设备名前缀: rig → 各副本为 rig-<末位IP>")
    pb.add_argument("--mine-bin", metavar="PATH", help="矿工二进制")
    pb.add_argument("--pool", help="矿池地址")
    pb.add_argument("--wallet", help="钱包地址")
    pb.add_argument("--algo", default="", help="算法")
    pb.add_argument("--worker", default="", help="矿工名 (留空=设备名)")
    pb.add_argument("--no-watchdog", action="store_true",
                    help="不启用看门狗")
    pb.add_argument("--oc-core", metavar="MHz", help="GPU 核心锁频")
    pb.add_argument("--oc-mem", metavar="MHz", help="显存锁频")
    pb.add_argument("--oc-power", metavar="W", help="功耗上限")
    pb.add_argument("--monitor", metavar="URL",
                    help="局域网监控收集端地址 (所有镜像相同)")
    pb.add_argument("--ko", nargs="*", default=[])
    pb.add_argument("--firmware", nargs="*", default=[])
    args = ap.parse_args(argv)
    if args.cmd == "analyze":
        return cmd_analyze(args.image)
    if args.cmd == "batch":
        return cmd_batch(args)
    return cmd_customize(args)


if __name__ == "__main__":
    raise SystemExit(main())
