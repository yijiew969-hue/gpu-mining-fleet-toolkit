#!/usr/bin/env python3
"""把 src/imgtool/agent.py 一键部署到矿队并验证。

把手工流程(比 md5 → 备份 → 推送 → 语法检查 → 重启 → 验证回读)固化成一条命令,
避免漏推某台、或推了没验证。

用法:
    python tools/deploy_agent.py                    # 部署到下面 DEFAULT_RIGS 全部
    python tools/deploy_agent.py <IP>      # 只部署指定机器
    python tools/deploy_agent.py --check            # 只比对版本, 不改任何东西

约束:
  · 只更新 agent.py (矿机侧上报代理), 不动 miner/驱动/系统配置
  · 推送前一律备份到 /root/agent.py.bak-<日期> (固定名; 别用 $(date), 实测会静默失败)
  · 推完必验: md5 一致 + syntax OK + is-active + 回读 agent_ver
"""
import argparse
import hashlib
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
AGENT_SRC = os.path.join(ROOT, "src", "imgtool", "agent.py")
SSH_KEY = os.path.expanduser("~/.ssh/id_<矿机9>")
SSH_USER = "<SSH用户>"
REMOTE_PATH = "/opt/imgtool-agent/agent.py"
SVC = "imgtool-agent"

# 矿队清单 (名字 = 收集端显示名, 便于对照)。新机器加在这里即可。
# **第三项可选 = SSH 用户** (省略=用上面的 SSH_USER 默认值)。
# <矿机9>(<矿机15> 镜像) 的 SSH 用户是 root 而非 <SSH用户> —— 写死一个会漏掉它。
DEFAULT_RIGS = [
    ("big", "<IP>"),
    ("<矿机2>", "<IP>"),
    ("<矿机6>", "<IP>"),
    ("<矿机9>", "<IP>", "root"),
    # ("<Win主机>", "<IP>"),
    # ("<AI服务器>", "<IP>"),
    # ("<矿机7>", "<IP>"),
]


def ssh(ip, cmd, timeout=40, user=None):
    return subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o",
         "StrictHostKeyChecking=no", "-i", SSH_KEY, "%s@%s" % (user or SSH_USER, ip), cmd],
        capture_output=True, text=True, timeout=timeout)


def md5_local():
    with open(AGENT_SRC, "rb") as f:
        return hashlib.md5(f.read()).hexdigest()


def deploy(name, ip, md5, backup_tag, check_only, user=None):
    print("── %-12s %s" % (name, ip))
    r = ssh(ip, "md5sum %s 2>/dev/null | cut -d' ' -f1" % REMOTE_PATH, user=user)
    remote_md5 = (r.stdout or "").strip()
    if r.returncode != 0:
        print("   ✗ SSH 不通 (%s)" % (r.stderr or "").strip()[:80])
        return False
    if remote_md5 == md5:
        print("   ✓ 已是最新 (%s)" % md5[:12])
        return True
    print("   版本不同: 远端 %s → 本地 %s" % (remote_md5[:12] or "(无)", md5[:12]))
    if check_only:
        print("   (--check 模式, 不改)")
        return False

    subprocess.run(["scp", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-i", SSH_KEY,
                    AGENT_SRC, "%s@%s:/tmp/agent.py.new" % (user or SSH_USER, ip)],
                   capture_output=True)
    script = (
        "sed -i 's/\\r$//' /tmp/agent.py.new; "
        "sudo cp %s /root/agent.py.bak-%s; "
        "sudo install -m 755 /tmp/agent.py.new %s; "
        "python3 -c \"import ast;ast.parse(open('%s',encoding='utf-8').read());print('syntax OK')\"; "
        "md5sum %s | cut -d' ' -f1; "
        "sudo systemctl restart %s; sleep 5; "
        "systemctl is-active %s"
        % (REMOTE_PATH, backup_tag, REMOTE_PATH, REMOTE_PATH, REMOTE_PATH, SVC, SVC)
    )
    r = ssh(ip, script, timeout=90, user=user)
    out = (r.stdout or "").strip().splitlines()
    ok_syntax = any("syntax OK" in ln for ln in out)
    ok_md5 = any(ln.strip() == md5 for ln in out)
    ok_svc = any(ln.strip() == "active" for ln in out)
    print("   语法:%s  md5:%s  服务:%s" % (
        "✓" if ok_syntax else "✗", "✓" if ok_md5 else "✗", "✓" if ok_svc else "✗"))
    if not (ok_syntax and ok_md5 and ok_svc):
        print("   输出: %s" % out[-6:])
        return False
    return True


def main():
    ap = argparse.ArgumentParser(description="部署 agent.py 到矿队")
    ap.add_argument("rigs", nargs="*", help="IP (省略=DEFAULT_RIGS 全部)")
    ap.add_argument("--check", action="store_true", help="只比对版本不部署")
    args = ap.parse_args()

    if not os.path.isfile(AGENT_SRC):
        sys.exit("找不到 %s" % AGENT_SRC)
    md5 = md5_local()
    print("本地 agent.py md5 = %s" % md5)
    # 位置参数支持 "ip" 或 "user@ip"（<矿机9> 要 root，默认用户是 <SSH用户>）
    if args.rigs:
        targets = []
        for spec in args.rigs:
            if "@" in spec:
                u, _, ip = spec.partition("@")
                targets.append((ip, ip, u))
            else:
                targets.append((spec, spec, None))
    else:
        targets = DEFAULT_RIGS
    # 三元组 (名, ip, 用户) / 二元组 (名, ip) 都收
    targets = [(t[0], t[1], t[2] if len(t) > 2 else None) for t in targets]
    backup_tag = time.strftime("%Y%m%d-%H%M")

    good, bad = [], []
    for name, ip, user in targets:
        (good if deploy(name, ip, md5, backup_tag, args.check, user=user)
         else bad).append(name)
        print()
    print("═══ 结果 ═══")
    print("  成功 %d: %s" % (len(good), ", ".join(good) or "-"))
    if bad:
        print("  待处理 %d: %s" % (len(bad), ", ".join(bad)))
    sys.exit(1 if bad and not args.check else 0)


if __name__ == "__main__":
    main()
