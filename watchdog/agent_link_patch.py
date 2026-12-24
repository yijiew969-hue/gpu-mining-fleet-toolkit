#!/usr/bin/env python3
# 给 imgtool-agent 增加 PCIe 链路健康采集 (幂等, 可重复执行)
import re, sys

P = "/opt/imgtool-agent/agent.py"
src = open(P, encoding="utf-8").read()

if "def link_info(" in src:
    print("already patched")
    sys.exit(0)

FUNC = '''
def link_info():
    """每张 NVIDIA 显卡的 PCIe 链路状态 + AER 可纠错计数 (纯 sysfs, 不依赖 lspci)。

    为什么需要: 显卡掉线前通常先"链路劣化"——降速 (5.0->2.5 GT/s)、降宽、
    或 AER 可纠错错误累积。这些 nvidia-smi 看不到, 只有 sysfs 有:
        /sys/bus/pci/devices/<bdf>/current_link_speed   "5.0 GT/s PCIe"
        /sys/bus/pci/devices/<bdf>/current_link_width   1
        /sys/bus/pci/devices/<bdf>/aer_dev_correctable  "RxErr 12" 等
    采集端只负责原样上报, 判定(和本机其他卡比)放在收集端做。
    """
    out = []
    try:
        import glob as _glob
        for d in sorted(_glob.glob("/sys/bus/pci/devices/*")):
            try:
                with open(d + "/vendor") as f:
                    if f.read().strip() != "0x10de":
                        continue
                with open(d + "/class") as f:
                    cls = f.read().strip()
            except OSError:
                continue
            # 只取显卡 (0x03xxxx = VGA/3D), 跳过同卡的 HDMI 音频 (0x040300)
            if not cls.startswith("0x03"):
                continue
            rec = {"bdf": os.path.basename(d)}
            for key, fn in (("speed", "current_link_speed"),
                            ("width", "current_link_width"),
                            ("max_speed", "max_link_speed"),
                            ("max_width", "max_link_width")):
                try:
                    with open(d + "/" + fn) as f:
                        rec[key] = f.read().strip()
                except OSError:
                    rec[key] = ""
            aer = {}
            for fn in ("aer_dev_correctable", "aer_dev_nonfatal", "aer_dev_fatal"):
                try:
                    with open(d + "/" + fn) as f:
                        for line in f:
                            name, _, val = line.partition(" ")
                            val = val.strip()
                            if val.isdigit() and int(val) > 0:
                                aer[name] = int(val)
                except OSError:
                    pass
            rec["aer"] = aer
            out.append(rec)
    except Exception:                       # noqa: BLE001
        return []
    return out


'''

anchor = "def build_payload(shipper, log_chunk=None):"
if anchor not in src:
    print("ANCHOR1 NOT FOUND")
    sys.exit(1)
src = src.replace(anchor, FUNC.lstrip("\n") + anchor, 1)

anchor2 = '        "gpus": gpu_list(),\n'
if anchor2 not in src:
    print("ANCHOR2 NOT FOUND")
    sys.exit(1)
src = src.replace(anchor2,
                  anchor2 + '        "links": link_info(),        # PCIe 链路状态 (降速/降宽/AER)\n',
                  1)

open(P, "w", encoding="utf-8").write(src)
print("patched OK")
