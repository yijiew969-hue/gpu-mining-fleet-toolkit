#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""刷新《矿机运行状态说明.md》的「当前快照」章节。

只改第 1 节的数据表和时间戳，其余章节手工维护的内容原样保留。
数据来源：收集端 http://127.0.0.1:8788/（无需 SSH，秒级完成）

用法：
    python fleet_status_gen.py              # 直接改写文档
    python fleet_status_gen.py --dry-run    # 只打印表格
    python fleet_status_gen.py --doc D:\path\to\说明.md
"""
import argparse
import datetime
import json
import os
import re
import sys
import urllib.request

DEFAULT_DOC = r"D:/BaiduSyncdisk/Hermes备份同步/矿机运行状态说明.md"
API = "http://127.0.0.1:8788/"

# 每台机器一句固定备注（硬件层面的已知情况，不随实时状态变化）
NOTES = {
    "big":     "9 卡（8×3070L+5050）；0D 位历史不枚举",
    "3070-3":  "03/04/05 三个相邻 x1 口 RmInitAdapter 失败",
    "3070x4":  "驱动版本落后（595）",
    "3900xt":  "4 卡 @.121（12-24 实测）；名字从旧 .156 B板 5 卡机迁移而来（该机现无行），以面板为准",
    "3070-12": "PCI 枚举 9 / 识别 8",
    "3070-15": "稳定",
    "3900x":   "现无行（历史名：.121 曾跑 SRBMiner 2 卡，更早 5070Ti 2 张直插）",
    "5700g":   "服务名 miner；4068 API 常返回 0；12-24 实测 4 卡 263 TH/s",
    "5070ti":  "4 卡（12-24 实测 676 TH/s；12-18 时还是 2 卡，扩容过）",
}

# 期望卡数（用于判断「缺卡」）
EXPECT = {
    "big": 9, "3070-3": 8, "3070x4": 8, "3900xt": 4,  # 3900xt: 12-24 实测 4 卡 @.121（旧 .156 5 卡机已无行）
    "3070-12": 8, "3070-15": 8, "3900x": 2, "5700g": 4,  # 5700g: 12-24 实测 4 卡（旧值 1 已过时）
    "5070ti": 4,  # 12-24 实测 4 卡 676 TH/s（12-18 时为 2 卡）
}


def fetch():
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(API, timeout=15) as r:
        return json.load(r)


def build_table(d):
    rows = d.get("rows") or []
    lines = [
        "| 机器 | IP | 算力 | 卡数 | 状态 | 备注 |",
        "|---|---|---:|---:|---|---|",
    ]
    total_hr = 0.0
    total_gpu = 0
    problems = []
    for r in sorted(rows, key=lambda x: -(x.get("hashrate_hs") or 0)):
        name = r.get("name") or "?"
        ip = r.get("ip") or ""
        hr = (r.get("hashrate_hs") or 0) / 1e12
        gpus = r.get("gpus") or 0
        total_hr += hr
        total_gpu += gpus
        exp = EXPECT.get(name)
        online = bool(r.get("online"))

        if not online:
            state = "**离线**"
            problems.append("%s 离线" % name)
        elif exp and gpus < exp:
            state = "**缺 %d 卡**" % (exp - gpus)
            problems.append("%s 缺 %d 卡" % (name, exp - gpus))
        else:
            state = "正常"

        note = NOTES.get(name, "")
        if name == "5700g":
            mv = r.get("miner_version")
            if isinstance(mv, dict) and not mv.get("name"):
                note = note or "矿工未识别"

        lines.append("| %s | %s | %.1f TH/s | %d | %s | %s |"
                     % (name, ip, hr, gpus, state, note))

    lines.append("| **合计** | | **≈%.0f TH/s** | **%d** | | |"
                 % (total_hr, total_gpu))
    return "\n".join(lines), problems, total_hr, total_gpu


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", default=DEFAULT_DOC)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    try:
        d = fetch()
    except Exception as e:
        print("收集端不可达: %s" % e)
        return 1

    table, problems, hr, gpu = build_table(d)
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")

    if a.dry_run:
        print(table)
        print("\n合计 %.0f TH/s / %d 卡" % (hr, gpu))
        if problems:
            print("问题: " + "；".join(problems))
        return 0

    path = os.path.abspath(a.doc)
    if not os.path.exists(path):
        print("文档不存在: %s" % path)
        return 1
    src = open(path, encoding="utf-8").read()

    # 换掉「最后更新」时间
    src = re.sub(r"\*\*最后更新：[^*]*\*\*",
                 "**最后更新：%s（CST）**" % now, src, count=1)

    # 换掉第 1 节的表格（从表头到合计行）
    pat = re.compile(
        r"\| 机器 \| IP \| 算力 \| 卡数 \| 状态 \| 备注 \|\n"
        r"\|[-\s|:]+\|\n"
        r"(?:\|.*\|\n)+")
    if not pat.search(src):
        print("找不到快照表格，请检查文档结构")
        return 1
    src = pat.sub(table + "\n", src, count=1)

    open(path, "w", encoding="utf-8").write(src)
    print("已刷新 %s" % path)
    print("合计 %.0f TH/s / %d 卡" % (hr, gpu))
    if problems:
        print("需要关注: " + "；".join(problems))
    return 0


if __name__ == "__main__":
    sys.exit(main())
