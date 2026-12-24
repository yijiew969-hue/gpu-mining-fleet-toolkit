"""局域网监控: 把矿机端代理写入镜像并开机自启.

矿机端代理 (agent.py, 纯标准库) 周期向 Windows 收集端上报:
主机名 / GPU 库存(温度/核心/显存频率/PCI总线/槽位) / 算力(解析矿工日志) /
矿工日志增量; 并接收超频指令: 立即逐卡生效 + 写 /etc/imgtool-oc.conf 持久化
(start.sh 每次启动都会加载该覆盖文件).
"""
import os
import re

from imgtool.diskopt import autostart_at_boot
from imgtool.plan import ChangePlan

AGENT_DIR = "/opt/imgtool-agent"
AGENT_PATH = AGENT_DIR + "/agent.py"
SERVER_PATH = AGENT_DIR + "/server"
INSTANT_ALERT_PATH = AGENT_DIR + "/instant_alert"
SERVICE_NAME = "imgtool-agent"

_URL_RE = re.compile(r"^https?://[A-Za-z0-9.\-]+(:([0-9]{1,5}))?$")

# 收集端默认端口 (与 lan-monitor/minermon.py 的 DEFAULT_PORT 一致)
DEFAULT_PORT = 8788


def agent_source_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent.py")


def validate_server_url(url: str) -> str:
    """校验并规范化收集端地址:
    - 不写 `http://` 前缀 → 自动补上
    - 不写端口 → 自动补默认端口 8788
    不补端口会让矿机端代理走 HTTP 默认 80 端口, 而收集端监听 8788 →
    静默收不到数据 (面板里矿机永不出线), 故这里统一补齐。
    """
    url = (url or "").strip().rstrip("/")
    if not url:
        raise ValueError(
            f"收集端地址形如 192.168.1.100 或 192.168.1.100:{DEFAULT_PORT} "
            f"(Windows 上『局域网矿机监控』所在机器的 IP; "
            f"http:// 与端口均可省略, 默认 http:// + {DEFAULT_PORT})")
    if not re.match(r"^https?://", url, re.I):
        url = "http://" + url          # 不强制用户手写 http://
    m = _URL_RE.match(url)
    if not m or (m.group(2) and int(m.group(2)) > 65535):
        raise ValueError(
            f"收集端地址形如 192.168.1.100 或 192.168.1.100:{DEFAULT_PORT} "
            f"(Windows 上『局域网矿机监控』监听的地址; "
            f"http:// 与端口均可省略, 默认 http:// + {DEFAULT_PORT})")
    if not m.group(2):
        url = f"{url}:{DEFAULT_PORT}"
    return url


def _url_had_scheme(url: str) -> bool:
    return bool(re.match(r"^https?://", (url or "").strip(), re.I))


def _url_has_port(url: str) -> bool:
    m = _URL_RE.match((url or "").strip().rstrip("/"))
    return bool(m and m.group(2))


def build_monitor_plan(info, *, server_url: str,
                       instant_alert: bool = True) -> ChangePlan:
    """代理文件 + 收集端地址 + 开机自启 (常驻服务) → ChangePlan."""
    url = validate_server_url(server_url)
    plan = ChangePlan()
    _notes = []
    if not _url_had_scheme(server_url):
        _notes.append("自动补 http://")
    if not _url_has_port(server_url):
        _notes.append(f"自动补端口 {DEFAULT_PORT}")
    if _notes:
        plan.warnings.append(
            f"收集端地址已规范化: {url} (共 {'、'.join(_notes)}; "
            f"否则矿机端会走 80 端口, 收不到数据)")
    with open(agent_source_path(), "rb") as f:
        src = f.read()
    plan.dirs_mkdir.append(AGENT_DIR)
    plan.files_put[AGENT_PATH] = src
    plan.chmod[AGENT_PATH] = 0o755
    plan.files_put[SERVER_PATH] = (url + "\n").encode()
    plan.chmod[SERVER_PATH] = 0o644
    # 内核错误/紧急事件即时上报开关 (默认开): 命中 Xid/MCE/掉卡 等致命征兆时,
    # 代理立刻连最新日志+完整状态一起送出, 不等 5s 周期。
    plan.files_put[INSTANT_ALERT_PATH] = (
        b"1\n" if instant_alert else b"0\n")
    plan.chmod[INSTANT_ALERT_PATH] = 0o644
    if not info.has_python:
        plan.warnings.append(
            "镜像内未发现 python3: 监控代理无法运行 (矿工本身不受影响)")
    plan.warnings.append(
        "监控代理已启用: 开机后实时上报 (日志增量 0.2s, 状态每 5s) → " + url
        + "; 内核错误/紧急事件即时上报: "
        + ("开" if instant_alert else "关") + "; 仅限可信局域网使用")
    autostart_at_boot(plan, info, script_path=AGENT_PATH,
                      name=SERVICE_NAME,
                      unit_after="network-online.target",
                      unit_wants="network-online.target",
                      background=True, unit_type="simple",
                      unit_restart="always", unit_restart_sec="5",
                      unit_env="IMGTOOL_AGENT_SERVER=" + url)
    return plan
