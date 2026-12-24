#!/usr/bin/env python3
# agent 链路采集 v3: 修正上游设备定位
#   /sys/bus/pci/devices/<bdf> 是符号链接, dirname() 给的是 ".../devices",
#   必须 realpath 之后才能拿到真正的父设备目录。
import sys

P = "/opt/imgtool-agent/agent.py"
src = open(P, encoding="utf-8").read()

if "os.path.realpath(d)" in src:
    print("already patched v3")
    sys.exit(0)

old = "_up = os.path.dirname(d)"
if old not in src:
    print("ANCHOR NOT FOUND")
    sys.exit(1)
src = src.replace(old, "_up = os.path.dirname(os.path.realpath(d))", 1)
open(P, "w", encoding="utf-8").write(src)
print("patched v3 OK")
