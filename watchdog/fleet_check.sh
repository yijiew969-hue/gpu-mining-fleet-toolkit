#!/bin/bash
# 全网点体检: 卡数 / 温度 / 频率 / 功耗 / 份额 / 内核错误 / 链路
KEY=~/.ssh/id_5700g
check() {
  ip=$1; name=$2
  out=$(ssh -o BatchMode=yes -o ConnectTimeout=8 -i $KEY hhhq@$ip '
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
for h in 192.168.2.100:big 192.168.2.115:3070-3 192.168.2.147:3070x4 192.168.2.156:3900xt 192.168.2.178:3070-12 192.168.2.233:3070-15; do
  check "${h%%:*}" "${h#*:}" &
done
wait
