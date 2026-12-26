#!/bin/sh
# imgtool: 挖矿启动脚本 — 以下变量可直接修改, 改完重启生效
POOL='stratum+ssl://prl-us.kryptex.network:8048'
POOL2=''
WALLET='<PRL钱包>'
WORKER="$(hostname)"
# 改名联动: 监控软件下发的新名字优先 (写 /etc/imgtool-name.conf 后重启)
if [ -f /etc/imgtool-name.conf ]; then
    _nm=$(grep -m1 "^NAME=" /etc/imgtool-name.conf 2>/dev/null | cut -d= -f2-)
    _wk=$(grep -m1 "^WORKER=" /etc/imgtool-name.conf 2>/dev/null | cut -d= -f2-)
    [ -n "$_nm" ] && [ "$_wk" != "0" ] && WORKER="$_nm"
fi
if [ -n "$WORKER" ]; then MUSER="$WALLET/$WORKER"; else MUSER="$WALLET"; fi
ALGO='pearl'
# 矿工输出必须落到这个文件 —— 监控代理就是读它来实时上报日志的。
# (丢了这行 → 日志进 journal, 监控端就再也看不到实时日志)
LOG=${IMGTOOL_MINER_LOG:-/var/lib/imgtool-logs/miner.log}
mkdir -p "$(dirname "$LOG")" 2>/dev/null
# ---- 等驱动就绪 ----
# 首启时驱动可能还在编译安装; 此时启动矿工 → CUDA 枚举 0 卡 →
# 矿工定格在 device 0 只挖一张卡 (且不会自己恢复)。最多等 15 分钟。
# IMGTOOL_SKIP_DRIVER_WAIT=1 可跳过等待 (测试 / 已知无驱动时)
if [ "${IMGTOOL_SKIP_DRIVER_WAIT:-0}" != "1" ] && { ! command -v nvidia-smi >/dev/null 2>&1 || ! nvidia-smi -L >/dev/null 2>&1; }; then
    echo "[start.sh] 等待显卡驱动就绪 (最多 15 分钟)..." >> "$(dirname "$LOG")/start.log"
    for i in $(seq 1 180); do
        if command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi -L >/dev/null 2>&1; then
            echo "[start.sh] 驱动就绪 (等了 $((i*5)) 秒), 卡数: $(nvidia-smi -L | wc -l)" >> "$(dirname "$LOG")/start.log"
            break
        fi
        sleep 5
    done
fi
ARGS="--coin "$ALGO" --url "$POOL" --user "$MUSER" --api-port 127.0.0.1:4068 --gpu-temp-stop 105 --gpu-temp-start 95"
# 备用矿池: 主池挂了自动切 (PeakMiner 多 --url 按序 failover)
[ -n "$POOL2" ] && ARGS="$ARGS --url $POOL2"
# 多卡: 显式列出所有 GPU 索引。
# PeakMiner 的 --devices=all 在部分老平台 (B75/H61) 枚举会返回 0 张,
# 于是"只挖 device 0" —— 8 卡变 1 卡。显式列表最稳。
_dev=""
# 注意: 此处 _cfg() 尚未定义(它在第 80 行), 所以直接内联读配置
_dev_mode=$(sed -n "s/^DEV_MODE=//p" "${IMGTOOL_OC_CONF:-/etc/imgtool-oc.conf}" 2>/dev/null | head -n 1)
[ -z "$_dev_mode" ] && _dev_mode="bdf"
if command -v nvidia-smi >/dev/null 2>&1; then
    if [ "$_dev_mode" = "index" ]; then
        # 老行为：nvidia-smi 索引列表。
        # 用于 CUDA 枚举不稳的机器（如 big 的 06:00.0 RmInitAdapter 失败会让
        # CUDA 枚举返回 0 张，此时 BDF 模式会直接拒绝启动，索引模式还能跑）。
        _dev=$(nvidia-smi --query-gpu=index --format=csv,noheader 2>/dev/null \
               | tr -d '\r' | grep -E '^[0-9]+$' | tr '\n' ',' | sed 's/,$//')
    else
        # BDF 锁卡：索引在掉卡后会出现空洞 (0,1,3,4,5,6,7)，
        # peakminer 当设备序号用会串位 —— 少挖一张卡，还多出一行幽灵卡。
        # BDF 是稳定地址，且掉线的卡不出现在 bus_id 列表里，自动排除。
        _dev=$(nvidia-smi --query-gpu=pci.bus_id --format=csv,noheader 2>/dev/null \
               | tr -d '\r' | sed 's/^00000000://; s/^0000://' \
               | grep -E '^[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]$' \
               | tr '\n' ',' | sed 's/,$//')
    fi
fi
[ -n "$_dev" ] && ARGS="$ARGS --devices=$_dev"
# ---- 超频 (核心/显存/功耗) ----
# 全部走矿工原生参数, 原生支持单卡: --gpu-coreN / --gpu-lmemN / ...
# 核心: offset=偏移(±) → --gpu-core | fixed=定频 → --gpu-lcore
# 显存: lock=锁频 → --gpu-lmem | offset=偏移(±) → --gpu-mem
# 功耗: limit=上限W → --gpu-power
# 单卡覆盖: GPU_CORE/GPU_MEM/GPU_POWER 逗号列表 (空槽=用全局值)
# 可被 /etc/imgtool-oc.conf 运行时覆盖 (局域网监控代理写入)。
OC_CORE_MODE='offset'
OC_CAP=''
GPU_CAP=''
OC_CORE='150'
OC_MEM_MODE='lock'
OC_MEM='810'
OC_POWER_MODE='limit'
OC_POWER=''
GPU_CORE=''
GPU_MEM=''
GPU_POWER=''
MODEL_CORE=''
MODEL_MEM=''
MODEL_CAP=''
MODEL_POWER=''
OCC=${IMGTOOL_OC_CONF:-/etc/imgtool-oc.conf}
if [ -f "$OCC" ]; then
    _cfg() { sed -n "s/^$1=//p" "$OCC" 2>/dev/null | head -n 1; }
    _v=$(_cfg CORE);        [ -n "$_v" ] && OC_CORE=$_v
    _v=$(_cfg MEM);         [ -n "$_v" ] && OC_MEM=$_v
    _v=$(_cfg POWER);       [ -n "$_v" ] && OC_POWER=$_v
    _v=$(_cfg CORE_MODE);   [ -n "$_v" ] && OC_CORE_MODE=$_v
    _v=$(_cfg MEM_MODE);    [ -n "$_v" ] && OC_MEM_MODE=$_v
    _v=$(_cfg POWER_MODE);  [ -n "$_v" ] && OC_POWER_MODE=$_v
    _v=$(_cfg GPU_CORE);    [ -n "$_v" ] && GPU_CORE=$_v
    _v=$(_cfg GPU_MEM);     [ -n "$_v" ] && GPU_MEM=$_v
    _v=$(_cfg GPU_POWER);   [ -n "$_v" ] && GPU_POWER=$_v
    _v=$(_cfg CAP);         [ -n "$_v" ] && OC_CAP=$_v
    _v=$(_cfg GPU_CAP);     [ -n "$_v" ] && GPU_CAP=$_v
    _v=$(_cfg MODEL_CORE);  [ -n "$_v" ] && MODEL_CORE=$_v
    _v=$(_cfg MODEL_MEM);   [ -n "$_v" ] && MODEL_MEM=$_v
    _v=$(_cfg MODEL_CAP);   [ -n "$_v" ] && MODEL_CAP=$_v
    _v=$(_cfg MODEL_POWER); [ -n "$_v" ] && MODEL_POWER=$_v
fi
# ---- 掉卡自动降频的惩罚值 ----
# 看门狗判定"本来跑得好好的却突然掉卡"时写入这里, 每次 +50MHz。
# **不写进 /etc/imgtool-oc.conf**, 因为那份会被面板下发 OC 时整份覆盖:
#   GLOBAL  全局核心再降多少 (同时掉多张卡 → 共同供电/PCIe 分支嫌疑)
#   GPU     单卡列表, 第 N 槽 = 第 N 张卡再降多少 (单卡反复掉 → 怀疑那张卡)
# 语义: offset 模式 = 偏移量减去惩罚; fixed 模式 = 定频值减去惩罚。
# 只想撤销降频就删掉这个文件 (或把值改回 0)。
PEN=${IMGTOOL_OC_PENALTY:-/etc/imgtool-oc-penalty}
PEN_G=0
PEN_GPU=''
if [ -f "$PEN" ]; then
    _p=$(sed -n 's/^GLOBAL=//p' "$PEN" 2>/dev/null | head -n 1)
    case "$_p" in ''|*[!0-9]*) _p=0 ;; esac
    PEN_G=$_p
    PEN_GPU=$(sed -n 's/^GPU=//p' "$PEN" 2>/dev/null | head -n 1)
fi
[ "$PEN_G" -gt 0 ] 2>/dev/null && echo "[start.sh] 掉卡降频生效中: 全局核心 -${PEN_G}MHz, 单卡 [${PEN_GPU}]" >> "$(dirname "$LOG")/start.log"
:
# 按模式选标志名
case "$OC_CORE_MODE" in
    fixed) _oc_fc="--gpu-lcore" ;;
    off)   _oc_fc="" ;;
    *)     _oc_fc="--gpu-core" ;;
esac
case "$OC_MEM_MODE" in
    offset) _oc_fm="--gpu-mem" ;;
    off)    _oc_fm="" ;;
    *)      _oc_fm="--gpu-lmem" ;;
esac
_oc_fp=""; [ "$OC_POWER_MODE" != "off" ] && _oc_fp="--gpu-power"
# 卡数 (用于把单卡覆盖展开成每卡列表)
_oc_n=$(nvidia-smi --query-gpu=index --format=csv,noheader 2>/dev/null | wc -l)
case "$_oc_n" in ""|*[!0-9]*) _oc_n=1 ;; esac
[ "$_oc_n" -ge 1 ] 2>/dev/null || _oc_n=1
# ---- 按型号超频 (MODEL_*): 逐卡按 GPU 名称匹配设定参数 ----
# 为什么: GPU_CORE/GPU_CAP 位置列表在拔卡/挪卡后错位 —— <IP> 12-26 实例:
#   3070m 占槽0 吃到 5070 Ti 的 400/2850 档 → NVRM TLB 超时挂死整机, nvidia-smi 全 D 状态。
# 格式: MODEL_CORE="5070 Ti=400,3070 Laptop=100"
#   - 名称子串匹配 (case "$name" in *"$pat"*), 先命中先生效; 未命中 = 全局基准值 (OC_CORE 等)
#   - 值可写 off = 该卡不超频 (peakminer 空槽语义); 设了 MODEL_* 即覆盖位置式 GPU_* 列表
#   - 不设 MODEL_* 时保持旧位置式行为 (其余矿机不受影响)
_NAMES=$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | tr -d '\r')
_model_pick() {
    _mp_map="$1"; _mp_def="$2"; _mp_out=""
    while IFS= read -r _mp_name; do
        [ -z "$_mp_name" ] && continue
        _mp_v="$_mp_def"
        _mp_oldIFS="$IFS"; IFS=','
        for _mp_pair in $_mp_map; do
            case "$_mp_pair" in
                *=*)
                    _mp_pat="${_mp_pair%%=*}"
                    _mp_cand="${_mp_pair#*=}"
                    case "$_mp_name" in
                        *"${_mp_pat}"*) _mp_v="$_mp_cand"; break ;;
                    esac
                    ;;
            esac
        done
        IFS="$_mp_oldIFS"
        if [ -z "$_mp_out" ]; then _mp_out="$_mp_v"; else _mp_out="$_mp_out,$_mp_v"; fi
    done <<_MPNAMES
$_NAMES
_MPNAMES
    printf "%s" "$_mp_out"
}
[ -n "$MODEL_CORE" ]  && GPU_CORE=$(_model_pick "$MODEL_CORE"  "$OC_CORE")
[ -n "$MODEL_MEM" ]   && GPU_MEM=$(_model_pick  "$MODEL_MEM"   "$OC_MEM")
[ -n "$MODEL_CAP" ]   && GPU_CAP=$(_model_pick  "$MODEL_CAP"   "$OC_CAP")
[ -n "$MODEL_POWER" ] && GPU_POWER=$(_model_pick "$MODEL_POWER" "$OC_POWER")
# 把基准值 + 单卡覆盖 + 掉卡惩罚 合成每卡列表
#   $1=基准值(全局)  $2=单卡覆盖(可空)  $3=卡数  $4=惩罚全局  $5=惩罚单卡列表(可空)
_oc_expand() {
    _i=0; _o=""; _pen=0
    while [ "$_i" -lt "$3" ]; do
        _v=$(printf "%s" "$2" | cut -d, -f$((_i + 1)))
        [ -z "$_v" ] && _v="$1"
        # 加这张卡自己的惩罚 (第 _i+1 槽)
        if [ -n "$5" ]; then
            _pen=$(printf "%s" "$5" | cut -d, -f$((_i + 1)))
            case "$_pen" in ''|*[!0-9]*) _pen=0 ;; esac
        else
            _pen=0
        fi
        _v=$(( _v - ${4:-0} - _pen ))
        # 兜底: 累加降频后别算出离谱的负偏移 (基准才 150, 扣 500 变 -350 毫无意义)
        [ "$_v" -lt -500 ] && _v=-500
        _o="${_o:+$_o,}$_v"
        _i=$((_i + 1))
    done
    printf "%s" "$_o"
}
[ -n "$_oc_fc" ] && [ -n "$OC_CORE" ] && ARGS="$ARGS $_oc_fc $(_oc_expand "$OC_CORE" "$GPU_CORE" "$_oc_n" "$PEN_G" "$PEN_GPU")"
[ -n "$_oc_fm" ] && [ -n "$OC_MEM" ] && ARGS="$ARGS $_oc_fm $(_oc_expand "$OC_MEM" "$GPU_MEM" "$_oc_n" 0 "")"
[ -n "$_oc_fp" ] && [ -n "$OC_POWER" ] && ARGS="$ARGS $_oc_fp $(_oc_expand "$OC_POWER" "$GPU_POWER" "$_oc_n" 0 "")"
# 频率上限: 独立于偏移, 让偏移带来的降压真正变成省电
_oc_fcap=""
[ "$OC_CORE_MODE" != "fixed" ] && [ -n "$OC_CAP" ] && _oc_fcap="--gpu-lcore"
[ -n "$_oc_fcap" ] && ARGS="$ARGS $_oc_fcap $(_oc_expand "$OC_CAP" "$GPU_CAP" "$_oc_n")"
cd "/opt/miner" || exit 1
exec ./peakminer $ARGS >> "$LOG" 2>&1
