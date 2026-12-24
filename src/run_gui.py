"""双击或 python run_gui.py 启动 GUI; --selftest 为打包后自检 (只回退出码)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def selftest() -> int:
    """exe 自检: 核心模块可导入 + tools 完整 + 各后端计划可生成."""
    try:
        from imgtool.netcfg import MANAGERS, NetOptions, build_net_plan
        from imgtool.session import TOOLS_DIR
        assert os.path.isdir(TOOLS_DIR), f"tools 缺失: {TOOLS_DIR}"
        assert os.path.exists(os.path.join(TOOLS_DIR, "debugfs.exe")), "debugfs 缺失"
        assert os.path.exists(os.path.join(TOOLS_DIR, "e2fsck.exe")), "e2fsck 缺失"
        for mgr in MANAGERS:
            build_net_plan(mgr, NetOptions(iface="eth0", ip_prefix="1.2.3.4/24"),
                           files={})
        from imgtool.diskopt import build_expand_plan, build_wear_plan
        from imgtool.gpu import build_gpu_plan, default_drivers_dir, scan_packages
        from imgtool.gui import App  # noqa: F401 — tkinter 可用
        from imgtool import image, inspect, drivers  # noqa: F401
        from imgtool import presets  # noqa: F401 — DPAPI 模块可导入
        from imgtool.inspect import SystemInfo
        from imgtool.netcfg import hostnames_for_ips, ips_from_subnet
        from imgtool.mining import scan_mining_dir, start_script_body
        from imgtool.plan import build_hostname_plan, validate_hostname
        from compression import zstd  # noqa: F401 — .zst 解压能力
        build_expand_plan(SystemInfo(init="systemd"))
        build_expand_plan(SystemInfo(init="systemd"), percent=40)
        build_wear_plan(SystemInfo(init="systemd"), files={})
        assert ips_from_subnet("192.168.2.x", 10, 3)[-1] == "192.168.2.12"
        assert hostnames_for_ips("rig", ["192.168.2.10"]) == ["rig-10"]
        validate_hostname("rig-01")
        build_hostname_plan(SystemInfo(), "rig-01", files={})
        pkgs = scan_packages(default_drivers_dir())     # 驱动库可扫描
        from imgtool.mining import default_miners_dir
        scan_mining_dir(default_miners_dir())           # 矿工库可扫描
        sb = start_script_body(pool="stratum+tcp://p:1", wallet="W",
                               algo="a", worker="", template="trex",
                               destdir="/opt/miner/x", binname="x")
        assert "\n" in sb and "hostname" in sb
        build_gpu_plan(SystemInfo(init="systemd"), run_name="NVIDIA-Linux-x86_64-1.0.run",
                       run_bytes=b"#!/bin/sh\n", has_headers=True,
                       has_toolchain=True)
        assert all(p.size > 0 for p in pkgs) if pkgs else True
        # 局域网监控: 代理源码随包 + 计划可生成
        import ast
        from imgtool import monitor
        assert os.path.isfile(monitor.agent_source_path()), "agent.py 未随包"
        with open(monitor.agent_source_path(), encoding="utf-8") as f:
            ast.parse(f.read())
        assert monitor.validate_server_url("http://192.168.2.100:8788")
        import types as _t
        mon = monitor.build_monitor_plan(
            _t.SimpleNamespace(init="systemd", has_python=True),
            server_url="http://192.168.2.100:8788")
        assert monitor.AGENT_PATH in mon.files_put
        return 0
    except Exception:  # noqa: BLE001
        # 打包自检失败必须可诊断: 只回退出码的话, windowed exe 连报错都看不到
        try:
            import traceback
            with open(os.path.join(
                    os.environ.get("TEMP", "."), "imgtool-selftest.err"),
                    "w", encoding="utf-8") as f:
                f.write(traceback.format_exc())
        except Exception:  # noqa: BLE001
            pass
        return 1


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        raise SystemExit(selftest())
    from imgtool.gui import main
    main()
