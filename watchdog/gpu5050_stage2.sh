#!/bin/bash
# 第二阶段: 在锁核心基础上再锁显存 810, 并试功耗墙 110W
set -u
ID=2
hs() {
  curl -s -m 6 http://127.0.0.1:4068/summary 2>/dev/null | python3 -c "
import json,sys
try: d=json.load(sys.stdin)
except Exception: print('0.0'); raise SystemExit
for g in d.get('gpus',[]):
    if str(g.get('id'))=='$ID': print('%.2f'%((g.get('hashrate') or 0)/1e12)); break
else: print('0.0')"
}
sample() {
  lbl="$1"; sleep 40
  h1=$(hs); sleep 15; h2=$(hs)
  pw=$(python3 -c "
import subprocess,time
v=[]
for i in range(6):
    v.append(float(subprocess.check_output(['nvidia-smi','-i','$ID','--query-gpu=power.draw','--format=csv,noheader,nounits']).decode().strip()))
    time.sleep(3)
print('%.1f'%(sum(v)/len(v)))")
  IFS=',' read -r t cl mem <<EOF
$(nvidia-smi -i $ID --query-gpu=temperature.gpu,clocks.sm,clocks.mem --format=csv,noheader,nounits | tr -d ' ')
EOF
  python3 -c "
h1=$h1; h2=$h2; pw=$pw
h=(h1+h2)/2
print('%-26s 算力 %6.1f TH/s   功耗 %6.1f W   %6.0f GH/W   %2d C   核 %4s  显 %5s' % ('$lbl',h,pw,(h*1000/pw if pw>0 else 0),int($t),'$cl','$mem'))"
}
reset() { nvidia-smi -i $ID -rgc >/dev/null 2>&1; nvidia-smi -i $ID -rmc >/dev/null 2>&1; nvidia-smi -i $ID -pl 130 >/dev/null 2>&1; }

echo "=== 5050 第二阶段 (锁显存 810 / 功耗墙) ==="
reset; sleep 8; sample "参考: 全默认"

for c in 2600 2400 2200; do
  reset; nvidia-smi -i $ID -lgc $c >/dev/null 2>&1; nvidia-smi -i $ID -lmc 810 >/dev/null 2>&1
  sample "core ${c} + mem810"
done

reset; nvidia-smi -i $ID -lgc 2400 >/dev/null 2>&1; nvidia-smi -i $ID -lmc 810 >/dev/null 2>&1; nvidia-smi -i $ID -pl 110 >/dev/null 2>&1
sample "core2400+mem810+pl110"

reset
echo "=== 已恢复默认 ==="
