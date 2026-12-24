"""产物自检 — 应用前后校验, 防止"坏镜像出门".

设计目标 (方案 C): 工具最危险的不是"没改", 而是"改出一个开不了机/上不了网/
挖不了矿的镜像, 而用户看不出来"。本模块在写入前 (计划) 和写入后 (读回)
各跑一遍, 把问题显式列出来。

返回 [(level, 说明)]: level ∈ "error"(必坏) / "warn"(可能坏) / "ok"(正常)。
"""
from __future__ import annotations

import re

# ---------------------------------------------------------------- 启动脚本
# 各矿工的"正确"命令行特征 (键为小写矿工名)
_EXPECT = {
    "peakminer": {"must": ["--url", "--user"], "never": ["-o ", "-u "]},
    "xmrig": {"must": ["-o", "-u"], "never": []},
    "trex": {"must": ["-o", "-u"], "never": []},
    "nbminer": {"must": ["-o", "-u"], "never": []},
    "lolminer": {"must": ["--pool", "--user"], "never": []},
    "gminer": {"must": ["-o", "-u"], "never": []},
}


def _placeholder_left(text: str) -> list[str]:
    """找未替换的模板占位符 (排除 shell 自身的 ${VAR})."""
    return re.findall(r"\{[a-z_][a-z0-9_]*\}", text)


def _control_chars(text: str) -> list[int]:
    """找出不该出现在脚本里的控制字符 (\n \t \r 除外)."""
    return sorted({ord(c) for c in text
                   if ord(c) < 32 and c not in "\n\t\r"})


def check_start_script(text: str, template: str = "") -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    t = (template or "").lower()

    # 控制字符混入: 典型来源是 Python 非 raw 字符串把 \1 当成八进制转义
    # (变成 chr(1)), 会让脚本静默损坏 (如 sed 反向引用变成控制字符)。
    cc = _control_chars(text)
    if cc:
        out.append(("error",
                    "脚本含控制字符 %s —— 通常是模板字符串转义写错 "
                    "(如 \\1 被解析成 chr(1))" % cc))

    if "exec " not in text:
        out.append(("error", "start.sh 没有 exec 启动行 → 矿工不会被拉起"))

    ph = _placeholder_left(text)
    if ph:
        out.append(("error",
                    "start.sh 残留未替换占位符 %s → 参数不完整" % ",".join(sorted(set(ph)))))

    spec = _EXPECT.get(t)
    if spec:
        for m in spec["must"]:
            if m not in text:
                out.append(("error",
                            "%s 命令行缺少 %s (矿工不认 → 起不来)" % (t, m)))
        for bad in spec["never"]:
            # 仅当 exec 行里出现该写法才判错
            m = re.search(r"exec .*" + re.escape(bad), text)
            if m:
                out.append(("error",
                            "%s 命令行出现 %r (该矿工不认 → 起不来)"
                            % (t, bad.strip())))

    # 核心"偏移"被当作"绝对锁频"用 (历史 bug: nvidia-smi -lgc <偏移值>)
    if "-lgc" in text and t == "peakminer":
        out.append(("error",
                    "PeakMiner 用 nvidia-smi -lgc 设核心: -lgc 是绝对锁频, "
                    "会把核心锁死成该数字 → 应用 --gpu-core 偏移"))

    # 日志落到 tmpfs (断电即失, 无法事后查死机原因)
    if re.search(r"LOG=.*?/tmp/", text) or "imgtool-miner.log" in text and "/tmp/" in text:
        out.append(("warn", "矿工日志写 /tmp (内存) → 断电后丢失, 建议 /var/lib/imgtool-logs"))

    if not out:
        out.append(("ok", "start.sh 检查通过"))
    return out


# ---------------------------------------------------------------- netplan
_DNS_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")


def _yaml_load(text: str):
    try:
        import yaml                       # type: ignore
        return yaml.safe_load(text), None
    except ImportError:
        return None, "no-yaml"
    except Exception as e:                # noqa: BLE001
        return None, str(e)


def check_netplan(text: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []

    # ---- 结构校验 (不依赖 PyYAML: 打包成 exe 时更稳) ----
    # 1) YAML 禁止 tab 缩进 (最常见的语法错误)
    if "\t" in text:
        out.append(("error", "netplan 含 Tab 缩进 → YAML 非法, 首启没网"))
    # 2) 必备骨架
    if not re.search(r"^\s*network:\s*$", text, re.M):
        out.append(("error", "netplan 缺少顶层 network: → 配置不生效"))
    if not re.search(r"^\s*version:\s*2\s*$", text, re.M):
        out.append(("error", "netplan 缺少 version: 2 → 配置不生效"))
    # 3) 缩进必须为偶数空格 (手工拼接出错时最容易坏在这)
    bad_indent = [ln for ln in text.splitlines()
                  if ln.strip() and (len(ln) - len(ln.lstrip(" "))) % 2]
    if bad_indent:
        out.append(("error",
                    "netplan 缩进非偶数空格 (%d 行) → YAML 可能解析失败"
                    % len(bad_indent)))
    # 4) 有 PyYAML 就再做一次真解析 (最强校验)
    data, err = _yaml_load(text)
    if err and err != "no-yaml":
        out.append(("error", "netplan YAML 语法错误: %s → 首启会没网" % err))

    # ---- 语义校验 ----
    # 网卡匹配写死 eth0 是现代 Ubuntu 的经典坑 (网卡名多为 enp*/enx*)
    for m in re.finditer(r'name:\s*"?([^"\n]+)"?', text):
        nm = m.group(1).strip()
        if nm == "eth0":
            out.append(("warn",
                        'netplan 网卡写死 "eth0": 现代系统网卡名多为 enp*/enx*, '
                        '匹配不上会没网; 建议留空用通配 "en*,eth*"'))

    # DNS / 地址合法性 (曾出现 114.114.11 这种截断)
    for m in re.finditer(r"-\s*([0-9][0-9.]*)\s*(?:/\d+)?\s*$", text, re.M):
        ip = m.group(1).rstrip(".")
        if "." in ip and not _DNS_RE.match(ip):
            out.append(("error", "netplan 里地址非法: %r" % ip))

    if not out:
        out.append(("ok", "netplan 检查通过"))
    return out


# ---------------------------------------------------------------- journald
def check_journald(text: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    active = [l.strip() for l in text.splitlines()
              if l.strip().startswith("Storage=")]
    if any(l == "Storage=volatile" for l in active):
        out.append(("warn",
                    "journald Storage=volatile: 日志只在内存, 矿机重启/断电后"
                    "查不到死机原因; 建议 persistent + 上限"))
    if not out:
        out.append(("ok", "journald 检查通过"))
    return out


# ---------------------------------------------------------------- fstab
def check_fstab(text: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        f = s.split()
        if len(f) >= 4 and f[2] == "tmpfs":
            mnt = f[1]
            sz = 0
            for o in f[3].split(","):
                if o.startswith("size="):
                    v = o[5:]
                    sz = int(v[:-1]) if v.endswith(("M", "m")) else 0
            if mnt == "/tmp" and sz and sz < 256:
                out.append(("warn",
                            "/tmp 是 tmpfs 且仅 %dM: 装不下显卡驱动解包 (数百 MB) "
                            "→ 首启装驱动会失败" % sz))
            if mnt == "/var/log":
                out.append(("warn",
                            "/var/log 是 tmpfs: 日志进内存, 断电后丢失 "
                            "(与『能查死机原因』冲突)"))
    if not out:
        out.append(("ok", "fstab 检查通过"))
    return out


# ---------------------------------------------------------------- 汇总
def check_files(files: dict[str, str]) -> list[tuple[str, str]]:
    """files: {镜像内路径: 文本内容}. 按类型分发检查."""
    out: list[tuple[str, str]] = []
    for path, text in sorted(files.items()):
        if path.endswith("/start.sh") or path.endswith("start.sh"):
            tmpl = ""
            m = re.search(r"/opt/miner/([^/]+)/start\.sh$", path)
            if m:
                tmpl = m.group(1)
            out += check_start_script(text, tmpl)
        elif "/netplan/" in path and path.endswith(".yaml"):
            out += check_netplan(text)
        elif path.endswith("journald.conf"):
            out += check_journald(text)
        elif path.endswith("fstab"):
            out += check_fstab(text)
    if not out:
        out.append(("ok", "无可检查项"))
    return out


def summarize(results: list[tuple[str, str]]) -> tuple[int, int]:
    """返回 (错误数, 警告数)."""
    return (sum(1 for lv, _ in results if lv == "error"),
            sum(1 for lv, _ in results if lv == "warn"))
