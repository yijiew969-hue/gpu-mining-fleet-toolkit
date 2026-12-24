#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发送 Wake-on-LAN magic packet，用来验证矿机的网络唤醒是否真的生效。

用法:
    python wol.py                      # 用内置的 <矿机1> 网卡 MAC
    python wol.py <MAC>    # 指定 MAC
    python wol.py <mac> <IP> 255.255.255.255

原理: 6 个 0xFF + 目标 MAC 重复 16 次，发到广播地址的 UDP 9 端口。
前提: 目标机 BIOS/网卡侧已允许 WOL(ErP 不为 Enabled)，且关机后网卡保持供电。
"""
import socket
import sys

# 矿机网卡 MAC（enp42s0, Realtek RTL8125）
DEFAULT_MAC = "<MAC>"


def send(mac, bcast="<IP>", port=9):
    mac_clean = mac.replace(":", "").replace("-", "").replace(".", "")
    if len(mac_clean) != 12:
        raise SystemExit("MAC 格式不对: %r" % mac)
    payload = b"\xff" * 6 + bytes.fromhex(mac_clean) * 16
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    # 广播 + 直连各发一次，避免广播被网关拦掉
    for dst in (bcast, "<IP>"):
        try:
            s.sendto(payload, (dst, port))
            print("已发送 %d 字节 -> %s:%d" % (len(payload), dst, port))
        except OSError as e:
            print("发送到 %s 失败: %s" % (dst, e))
    s.close()
    print("目标 MAC: %s" % mac)


if __name__ == "__main__":
    mac = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_MAC
    bcast = sys.argv[2] if len(sys.argv) > 2 else "<IP>"
    send(mac, bcast)
