#!/bin/bash
# 等 3070-3 完全回来 (SSH 可用 + 矿工出算力), 最多 25 分钟
KEY=~/.ssh/id_5700g; IP=192.168.2.115
for i in $(seq 1 50); do
  if (echo > /dev/tcp/$IP/22) 2>/dev/null; then
    out=$(ssh -o BatchMode=yes -o ConnectTimeout=6 -i $KEY hhhq@$IP '
      up=$(uptime -p | sed "s/up //")
      cards=$(nvidia-smi --list-gpus 2>/dev/null | wc -l)
      mpid=$(pgrep -x peakminer | head -1)
      hs=$(curl -s -m 5 http://127.0.0.1:4068/summary | python3 -c "import json,sys;d=json.load(sys.stdin);print(int((d.get(\"hashrate\") or 0)/1e12))" 2>/dev/null || echo 0)
      clk=$(nvidia-smi --query-gpu=clocks.sm --format=csv,noheader 2>/dev/null | head -1)
      echo "up=$up cards=$cards miner=$mpid th=$hs clk=$clk"' 2>/dev/null)
    echo "[$(date +%H:%M:%S)] $out"
    case "$out" in *"th=0"*) sleep 20; continue ;; *th=*) echo "READY"; exit 0 ;; esac
  else
    echo "[$(date +%H:%M:%S)] 22 未开"
  fi
  sleep 25
done
echo "TIMEOUT"
exit 1
