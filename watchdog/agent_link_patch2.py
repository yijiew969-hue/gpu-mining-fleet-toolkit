#!/usr/bin/env python3
# agent 链路采集 v2: 增加"上游口"的速率/宽度/AER (链路错误大多记在桥/下游口, 不在显卡端点)
import sys

P = "/opt/imgtool-agent/agent.py"
src = open(P, encoding="utf-8").read()

if '"up"' in src:
    print("already patched v2")
    sys.exit(0)

anchor = '            rec["aer"] = aer\n'
if anchor not in src:
    print("ANCHOR NOT FOUND")
    sys.exit(1)

ADD = '''            rec["aer"] = aer
            # 上游桥 / 一分四板的下游口: 链路错误绝大多数记在这里,
            # 显卡端点自己的 AER 常年是 0 (<矿机1> 实测: 口上 RxErr+/BadTLP+,
            # 端点全 0)。父目录名的 basename 就是上游设备的 BDF。
            try:
                _up = os.path.dirname(d)
                _upb = os.path.basename(_up)
                if _upb and ":" in _upb:
                    u = {"bdf": _upb}
                    for key, fn in (("speed", "current_link_speed"),
                                    ("width", "current_link_width")):
                        try:
                            with open(os.path.join(_up, fn)) as f:
                                u[key] = f.read().strip()
                        except OSError:
                            u[key] = ""
                    uaer = {}
                    for fn in ("aer_dev_correctable", "aer_dev_nonfatal",
                               "aer_dev_fatal"):
                        try:
                            with open(os.path.join(_up, fn)) as f:
                                for line in f:
                                    name, _, val = line.partition(" ")
                                    val = val.strip()
                                    if val.isdigit() and int(val) > 0:
                                        uaer[name] = int(val)
                        except OSError:
                            pass
                    u["aer"] = uaer
                    rec["up"] = u
            except Exception:               # noqa: BLE001
                pass
'''

src = src.replace(anchor, ADD, 1)
open(P, "w", encoding="utf-8").write(src)
print("patched v2 OK")
