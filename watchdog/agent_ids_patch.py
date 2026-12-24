#!/usr/bin/env python3
# 给 imgtool-agent 增加稳定机器标识: mac + machine-id (幂等)
import sys

P = "/opt/imgtool-agent/agent.py"
src = open(P, encoding="utf-8").read()

if "def _ids(" in src:
    print("already patched")
    sys.exit(0)

FUNC = '''
_IDS_CACHE = {"v": None, "ts": 0.0}


def _ids():
    """稳定机器标识 (mac, machine-id) —— 用于收集端做机器主键。

    为什么需要: 收集端原本按 IP 做主键, 而家用 DHCP 会让 IP 变; 一变就多出
    一条同名"幽灵行", 面板上显示"离线 N 小时", 容易误判成机器挂了。
    MAC 不随 DHCP 变, 每条链路唯一, 拿来当主键最稳。
    取"到收集端那块网卡"的 MAC(用 SIOCGIFADDR 比对上报 IP), 取不到就取第一块
    有效网卡。machine-id 只作辅助(重刷镜像会变)。
    """
    now = time.time()
    if _IDS_CACHE["v"] and now - _IDS_CACHE["ts"] < 600:
        return _IDS_CACHE["v"]
    mac = ""
    try:
        ip = local_ip()
        fallback = ""
        for name in sorted(os.listdir("/sys/class/net")):
            if name == "lo":
                continue
            try:
                addr = open("/sys/class/net/%s/address" % name).read().strip().lower()
            except OSError:
                continue
            if not addr or addr == "00:00:00:00:00:00":
                continue
            if not fallback:
                fallback = addr
            try:
                import fcntl
                import struct
                sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                packed = fcntl.ioctl(sk.fileno(), 0x8915,
                                     struct.pack("256s", name[:15].encode()))
                sk.close()
                if socket.inet_ntoa(packed[20:24]) == ip:
                    mac = addr
                    break
            except Exception:                    # noqa: BLE001
                continue
        if not mac:
            mac = fallback
    except Exception:                            # noqa: BLE001
        pass
    mid = ""
    for p in ("/etc/machine-id", "/var/lib/dbus/machine-id",
              "/sys/class/dmi/id/product_uuid"):
        try:
            mid = open(p).read().strip()
            if mid:
                break
        except OSError:
            continue
    val = (mac, mid)
    _IDS_CACHE["v"] = val
    _IDS_CACHE["ts"] = now
    return val


'''

anchor = "def build_payload("
if anchor not in src:
    print("ANCHOR build_payload NOT FOUND")
    sys.exit(1)
src = src.replace(anchor, FUNC.lstrip("\n") + anchor, 1)

old = '"ip": local_ip(),'
n = src.count(old)
if n == 0:
    print("ANCHOR ip NOT FOUND")
    sys.exit(1)
src = src.replace(old, old + '\n        "mac": _ids()[0], "mid": _ids()[1],')

open(P, "w", encoding="utf-8").write(src)
print("patched OK, ip-anchors:", n)
