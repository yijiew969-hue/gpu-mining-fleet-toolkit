#!/bin/bash
# 全网点体检: 卡数 / 温度 / 频率 / 功耗 / 份额 / 内核错误 / 链路
KEY=~/.ssh/id_<矿机9>
check() {
  ip=$1; name=$2
  out=$(ssh -o BatchMode=yes -o ConnectTimeout=8 -i $KEY <SSH用户>@$ip '
    cards=$(nvidia-smi --list-gpus 2>/dev/null | wc -l)
    echo "cards=$cards"
    # 每张卡: 索引/温度/功耗/核心/显存/状态
    nvidia-smi --query-gpu=index,temperature.gpu,power.draw,clocks.sm,utilization.gpu --format=csv,noheader 2>/dev/null | tr "\n" ";"
    echo
    curl -s -m 6 http://127.0.0.1:4068/summary 2>/dev/null | python3 -c "
import json,sys
try: d=json.load(sys.stdin)
except Exception: print(\"api=down\"); raise SystemExit
print(\"hr=%d pw=%d acc=%s inv=%s up=%d\"%(int((d.get(\"hashrate\") or 0)/1e12), d.get(\"power_w\") or 0, d.get(\"accepted_shares\"), d.get(\"invalid_shares\"), d.get(\"uptime\") or 0))
gpus=d.get(\"gpus\") or []
print(\"percard=\"+\",\".join(str(int((g.get(\"hashrate\") or 0)/1e12)) for g in gpus))
" 2>/dev/null || echo "api=err"
    echo -n "xid="; sudo dmesg 2>/dev/null | grep -icE "Nvidia.*Xid|GPU has fallen off|GPU lost from the bus"
    echo -n "pen="; cat /etc/imgtool-oc-penalty 2>/dev/null | tr "\n" " "; echo
    echo -n "mode="; grep -E "^CORE_MODE=" /etc/imgtool-oc.conf | cut -d= -f2
  ' 2>/dev/null)
  echo "### $name"
  echo "$out"
}
for h in <IP>:<矿机1> <IP>:<矿机3> <IP>:<矿机4> <IP>:<矿机6> <IP>:<矿机7> <IP>:<矿机8>; do
  check "${h%%:*}" "${h#*:}" &
done
wait
