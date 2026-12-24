#!/bin/bash
# 等某台矿机回来: $1=IP  $2=名字  (最多 ~20 分钟)
IP=${1:?ip}; NAME=${2:-$1}; KEY=~/.ssh/id_<矿机9>
for i in $(seq 1 48); do
  if (echo > /dev/tcp/$IP/22) 2>/dev/null; then
    out=$(ssh -o BatchMode=yes -o ConnectTimeout=6 -i $KEY <SSH用户>@$IP '
      echo -n "up=$(uptime -p | sed "s/up //") cards=$(nvidia-smi --list-gpus 2>/dev/null | wc -l) "
      echo -n "th=$(curl -s -m 5 http://127.0.0.1:4068/summary 2>/dev/null | python3 -c "import json,sys;d=json.load(sys.stdin);print(int((d.get(\"hashrate\") or 0)/1e12))" 2>/dev/null || echo 0) "' 2>/dev/null)
    echo "[$(date +%H:%M:%S)] $NAME $out"
    case "$out" in *"th=0"*) sleep 25; continue ;; *th=*) echo "READY"; exit 0 ;; esac
  fi
  sleep 20
done
echo "TIMEOUT"; exit 1
