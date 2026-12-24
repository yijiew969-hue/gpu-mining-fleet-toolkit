#!/bin/bash
# 看门狗单卡归因单元测试 (在真机上跑, 用真 nvidia-smi 做 BDF→索引映射)
set -u
WD=${1:-/usr/local/sbin/imgtool-miner-watchdog}

# 取出待测函数
eval "$(sed -n '/^lost_bdfs()/,/^}/p' "$WD")"
eval "$(sed -n '/^bdf_bus_to_index()/,/^}/p' "$WD")"
eval "$(sed -n '/^kern_lost_cards()/,/^}/p' "$WD")"
eval "$(sed -n '/^apply_penalty()/,/^}/p' "$WD")"
eval "$(sed -n '/^pen_global()/,/^}/p' "$WD")"
eval "$(sed -n '/^pen_cards()/,/^}/p' "$WD")"
eval "$(sed -n '/^pen_write()/,/^}/p' "$WD")"
eval "$(sed -n '/^card_add()/,/^}/p' "$WD")"
eval "$(sed -n '/^core_mode()/,/^}/p' "$WD")"
eval "$(sed -n '/^core_base()/,/^}/p' "$WD")"
STEP=${STEP_DOWN_MHZ:-50}; MAX_PEN=${MAX_PEN_MHZ:-500}
OCC=${IMGTOOL_OC_CONF:-/etc/imgtool-oc.conf}
PEN=${IMGTOOL_OC_PENALTY:-/tmp/t_penalty}
log() { echo "  [log] $*"; }
trim() { :; }

echo "== 真机 nvidia-smi 映射表 =="
nvidia-smi --query-gpu=index,pci.bus_id --format=csv,noheader | head -8

echo
echo "== 用例1: BDF 写法 (NVRM: GPU 0000:0d:00.0) =="
T1='Nov 05 22:51:52 x kernel: NVRM: GPU 0000:0d:00.0: GPU has fallen off the bus.'
echo -n "  BDF 抽出: "; printf '%s\n' "$T1" | lost_bdfs; echo
echo -n "  → 索引: "; bdf_bus_to_index $(printf '%s\n' "$T1" | lost_bdfs); echo

echo
echo "== 用例2: Xid 79 写法 (PCI:0000:08:00) =="
T2='Nov 05 22:51:52 x kernel: NVRM: Xid (PCI:0000:08:00): 79, GPU has fallen off the bus.'
echo -n "  BDF 抽出: "; printf '%s\n' "$T2" | lost_bdfs; echo
echo -n "  → 索引: "; bdf_bus_to_index $(printf '%s\n' "$T2" | lost_bdfs); echo

echo
echo "== 用例3: 只有序号 (NVRM: GPU7) → 走兜底 =="
T3='Nov 05 22:51:52 x kernel: NVRM: GPU7 nvCheckOkFailedNoLog: Check failed: GPU lost from the bus [NV_ERR_GPU_IS_LOST]'
echo -n "  BDF 抽出(应空): [$(printf '%s\n' "$T3" | lost_bdfs)]"; echo

echo
echo "== 用例4: 空输入 → apply_penalty 不应写文件 =="
rm -f /tmp/t_penalty
apply_penalty ""
if [ -f /tmp/t_penalty ]; then echo "  ❌ 竟然写了 penalty: $(cat /tmp/t_penalty)"; else echo "  ✅ 没有降频 (符合预期)"; fi

echo
echo "== 用例5: 单卡 (索引4) → 只降那一张 =="
rm -f /tmp/t_penalty
printf 'GLOBAL=0\nGPU=\n' > /tmp/t_penalty
apply_penalty "4"
echo "  penalty 结果: $(tr '\n' ' ' < /tmp/t_penalty)"

echo
echo "== 用例6: 两张卡 → 全局降 =="
printf 'GLOBAL=0\nGPU=\n' > /tmp/t_penalty
apply_penalty "4 5"
echo "  penalty 结果: $(tr '\n' ' ' < /tmp/t_penalty)"
rm -f /tmp/t_penalty
