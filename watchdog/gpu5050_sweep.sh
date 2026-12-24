#!/bin/bash
# RTX 5050 能效扫描: 逐档锁核心, 采算力与功耗, 算 GH/W
# 只动 GPU2 (5050), 不重启矿工; 结束时恢复默认.
set -u
ID=2
NAME=$(nvidia-smi -i $ID --query-gpu=name --format=csv,noheader)
echo "=== $NAME 能效扫描 ==="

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
  lbl="$1"
  sleep 40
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
print('%-18s 算力 %6.1f TH/s   功耗 %6.1f W   %6.0f GH/W   %2d C   核 %4s MHz  显 %5s MHz' % ('$lbl',h,pw,(h*1000/pw if pw>0 else 0),int($t),'$cl','$mem'))"
}

restore() { nvidia-smi -i $ID -rgc >/dev/null 2>&1; nvidia-smi -i $ID -rmc >/dev/null 2>&1; }

restore; sleep 5
sample "stock(默认130W)"
for c in 2600 2400 2200 2000 1800; do
  if nvidia-smi -i $ID -lgc $c >/dev/null 2>&1; then sample "core ${c}MHz"
  else echo "core ${c}MHz 不支持"; fi
done
restore
echo "=== 已恢复默认 ==="
