"""挖矿部署: miners/ 扫描 → start.sh (钱包/矿池/设备名) + 看门狗 + 开机自启.

约定:
  miners/<子文件夹>/  放矿工软件 (二进制+依赖库), 扫描时整夹复制进镜像
  miners/<二进制>     平铺单文件也可
  矿工名默认 $(hostname) → 与"设备名称"功能联动 (上报名 = 设备名)
看门狗: 循环拉起脚本 (所有 init 通用); systemd/procd 崩溃重启语义由该循环承担.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass

from .diskopt import autostart_at_boot
from .plan import ChangePlan

SERVICE_NAME = "imgtool-minerd"
# 看门狗路径: systemd 镜像用完整版 (实机布局 /usr/local/sbin, 与 2026-12 矿队一致);
# 非 systemd (OpenWrt/procd 等, 无 bash/journalctl) 回落最小版循环.
WATCHDOG_PATH = "/usr/sbin/imgtool-miner-watchdog"
WATCHDOG_PATH_SYSTEMD = "/usr/local/sbin/imgtool-miner-watchdog"
MINER_ROOT = "/opt/miner"

# 已知矿工的命令行模板 (占位: $POOL $MUSER $ALGO — 生成为 shell 变量引用)
# 过热保护默认值: 3070M 结温上限 105°C, 到点暂停该卡, 回落到 95°C 恢复。
# (设成 85 会在夏天正常挖矿时就误暂停 —— 实测满载已在 75°C 上下)
TEMP_STOP_DEFAULT = 105
TEMP_START_DEFAULT = 95

TEMPLATES: dict[str, str] = {
    "trex": '-a "$ALGO" -o "$POOL" -u "$MUSER" -p x',
    "lolminer": '--algo "$ALGO" --pool "$POOL" --user "$MUSER"',
    "nbminer": '-a "$ALGO" -o "$POOL" -u "$MUSER" -p x',
    "gminer": '-a "$ALGO" -o "$POOL" -u "$MUSER"',
    "xmrig": '-a "$ALGO" -o "$POOL" -u "$MUSER" -p x',
    # PeakMiner 用 --url/--user (不是 xmrig 的 -o/-u)。
    # --api-port 绑 127.0.0.1: 监控代理是本机读它, 不需要暴露到局域网
    # (原来 0.0.0.0 且无认证, 同网段任何人都能读/干扰)。
    # --gpu-temp-stop/start: 过热保护 —— 到 85°C 暂停该卡, 降到 75°C 恢复。
    "peakminer": '--coin "$ALGO" --url "$POOL" --user "$MUSER" '
                 '--api-port 127.0.0.1:4068 '
                 '--gpu-temp-stop {temp_stop} --gpu-temp-start {temp_start}',
    "unknown": "",
}
# 钱包/矿工名分隔符 (多数矿工用 ".", PeakMiner 用 "/")
USER_SEP: dict[str, str] = {"peakminer": "/"}

# 自带超频参数的矿工: (核心偏移参数, 显存锁频参数)
# 经 2026-12 矿队实机 (PeakMiner 2.22.2) 确认:
#   --gpu-core  = 核心偏移 (MHz, 正=超频/负=降频)
#   --gpu-lmem  = 显存锁频 (MHz, 绝对值)
#   --gpu-power = 功耗上限 (W) —— 2.22 起原生支持 (2026-12 实机确认);
#     旧 2.19 无此参数, 传了会被当成未知参数
#   --gpu-lcore = 定频/频率上限 (MHz, 绝对值)
NATIVE_OC: dict[str, tuple[str, str]] = {
    "peakminer": ("--gpu-core", "--gpu-lmem"),
}

# 超频模式取值 (UI 下拉用; 非法值回落到默认)
OC_CORE_MODES = ("offset", "fixed", "off")     # 偏移(±) / 定频 / 不设
OC_MEM_MODES = ("lock", "offset", "off")       # 锁频 / 偏移(±) / 不设
OC_POWER_MODES = ("limit", "off")              # 上限 / 不设
OC_MODE_DEFAULT = {"core": "offset", "mem": "lock", "power": "limit"}



def norm_oc_mode(kind: str, v: str) -> str:
    table = {"core": OC_CORE_MODES, "mem": OC_MEM_MODES,
             "power": OC_POWER_MODES}[kind]
    v = (v or "").strip().lower()
    return v if v in table else OC_MODE_DEFAULT[kind]

_KIND_HINTS = (("peakminer", "peakminer"), ("t-rex", "trex"),
               ("trex", "trex"), ("lolminer", "lolminer"),
               ("nbminer", "nbminer"), ("gminer", "gminer"),
               ("xmrig", "xmrig"))

# 币种 → 算法 (PeakMiner 类矿工该值即 --coin 值). 每个币的矿池候选列表,
# 第一项为默认 (PRL/QTC 默认走 Kryptex); 地址以矿池官网为准, 界面可改.
DEFAULT_WALLET = "<PRL钱包>"

COIN_ALGO: dict[str, str] = {
    "PRL (Pearl)": "pearl",
    "QTC (Quantus)": "quantus",
    "RVN (Ravencoin)": "kawpow",
    "ETC (Ethereum Classic)": "etchash",
    "ERGO": "autolykos2",
    "ALPH (Alephium)": "blake3",
    "KAS (Kaspa)": "kheavyhash",
    "XMR (Monero, CPU)": "rx/0",
    "自定义": "",
}
COIN_POOLS: dict[str, list[str]] = {
    "PRL (Pearl)": [
        # 2026-12 矿队现行: 美国节点 SSL (big/<矿机2> 等全部在挖); 其余为备选
        "stratum+ssl://prl-us.kryptex.network:8048",      # Kryptex 美国 (默认)
        "stratum+ssl://prl-hk.kryptex.network:8048",      # Kryptex 港
        "stratum+ssl://prl-jp.kryptex.network:8048",      # Kryptex 日
        "stratum+tcp://prl.kryptex.network:7048",         # Kryptex 全球 (旧 tcp 端点)
        "stratum+tcp://prl-sg.kryptex.network:7048",      # Kryptex 新加坡 (旧 tcp)
        "stratum+tcp://de.pearl.herominers.com:1200",     # HeroMiners 欧洲
    ],
    "QTC (Quantus)": [
        "stratum+ssl://qtc-us.kryptex.network:8049",      # Kryptex 美国 (2026-12 实机)
        "stratum+tcp://qtc.kryptex.network:7049",         # Kryptex 全球 (旧 tcp 端点)
    ],
    "RVN (Ravencoin)": ["stratum+tcp://rvn.2miners.com:6060"],
    "ETC (Ethereum Classic)": ["stratum+tcp://etc.2miners.com:1010"],
    "ERGO": ["stratum+tcp://ergo.2miners.com:8888"],
    "ALPH (Alephium)": ["stratum+tcp://stratum.alephium.org:9999"],
    "KAS (Kaspa)": ["stratum+tcp://kas.2miners.com:21111"],
    "XMR (Monero, CPU)": ["stratum+tcp://pool.minexmr.com:4444"],
    "自定义": [""],
}


def default_miners_dir() -> str:
    if getattr(sys, "frozen", False):
        base = os.path.dirname(sys.executable)
    else:
        base = os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))))
    return os.path.join(base, "miners")


@dataclass
class MiningBinary:
    path: str        # ELF 绝对路径
    name: str        # 文件名
    kind: str        # trex/lolminer/nbminer/gminer/xmrig/unknown
    subdir: str      # 在 miners/<subdir>/ 下; 平铺为 ""
    size: int        # 单文件或所在子目录总大小


def _kind_of(name: str) -> str:
    low = name.lower()
    for hint, kind in _KIND_HINTS:
        if hint in low:
            return kind
    return "unknown"


def _is_elf(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            h = f.read(20)
    except OSError:
        return False
    if h[:4] != b"\x7fELF" or len(h) < 20:
        return False
    et = int.from_bytes(h[16:18], "little")
    em = int.from_bytes(h[18:20], "little")
    # ET_EXEC/ET_DYN, x86_64(0x3E) 或 aarch64(0xB7); .so 由调用方按名排除
    return et in (2, 3) and em in (0x3E, 0xB7)


def _dir_size(d: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(d):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    return total


def _find_elf_in(d: str) -> str | None:
    """子目录里挑主二进制: 目录同名 > 已知矿工名 > 第一个 ELF."""
    cands: list[str] = []
    for root, _dirs, files in os.walk(d):
        for fn in sorted(files):
            if ".so" in fn.lower() or fn.startswith("."):
                continue
            p = os.path.join(root, fn)
            if _is_elf(p):
                cands.append(p)
    if not cands:
        return None
    base = os.path.basename(d).lower()
    for c in cands:
        if os.path.basename(c).lower() == base:
            return c
    for c in cands:
        if _kind_of(os.path.basename(c)) != "unknown":
            return c
    return cands[0]


def scan_mining_dir(folder: str) -> list[MiningBinary]:
    """扫描矿工库; 目录不存在/为空 → []."""
    out: list[MiningBinary] = []
    if not os.path.isdir(folder):
        return out
    for entry in sorted(os.listdir(folder)):
        if entry.startswith("."):
            continue
        p = os.path.join(folder, entry)
        if os.path.isdir(p):
            elf = _find_elf_in(p)
            if elf:
                out.append(MiningBinary(
                    path=elf, name=os.path.basename(elf),
                    kind=_kind_of(os.path.basename(elf)),
                    subdir=entry, size=_dir_size(p)))
        elif os.path.isfile(p) and ".so" not in entry.lower() and _is_elf(p):
            out.append(MiningBinary(
                path=p, name=entry, kind=_kind_of(entry), subdir="",
                size=os.path.getsize(p)))
    out.sort(key=lambda b: (0 if b.kind != "unknown" else 1, b.name))
    return out


def _oc_block(oc_core: str, oc_mem: str, oc_power: str,
              core_mode: str = "offset", mem_mode: str = "lock",
              power_mode: str = "limit", native: bool = False) -> list[str]:
    """超频块 —— 全部走矿工原生参数 (支持单卡覆盖 + 全局).

    核心 offset(偏移±) → --gpu-core  | fixed(定频) → --gpu-lcore
    显存 lock(锁频)    → --gpu-lmem  | offset(偏移±) → --gpu-mem
    功耗 limit(上限)   → --gpu-power

    单卡覆盖: /etc/imgtool-oc.conf 里的 GPU_CORE/GPU_MEM/GPU_POWER
    (逗号列表, 空槽 = 用全局值), 运行时按实际卡数展开成每卡列表。
    例: 全局 150, GPU2 覆盖 100, 8 卡 → --gpu-core 150,150,100,150,150,150,150,150
    """
    core = (oc_core or "").strip()
    mem = (oc_mem or "").strip()
    power = (oc_power or "").strip()
    cm = norm_oc_mode("core", core_mode)
    mm = norm_oc_mode("mem", mem_mode)
    pm = norm_oc_mode("power", power_mode)

    def _i(v: str, what: str) -> int:
        try:
            return int(v)
        except ValueError:
            raise ValueError(
                f"{what}须为整数 (MHz/W, 核心偏移可为负): {v!r}") from None

    if core and cm != "off":
        _i(core, "核心")
    if mem and mm != "off":
        _i(mem, "显存")
    if power and pm != "off":
        _i(power, "功耗")

    return [
        "# ---- 超频 (核心/显存/功耗) ----",
        "# 全部走矿工原生参数, 原生支持单卡: --gpu-coreN / --gpu-lmemN / ...",
        "# 核心: offset=偏移(±) → --gpu-core | fixed=定频 → --gpu-lcore",
        "# 显存: lock=锁频 → --gpu-lmem | offset=偏移(±) → --gpu-mem",
        "# 功耗: limit=上限W → --gpu-power",
        "# 单卡覆盖: GPU_CORE/GPU_MEM/GPU_POWER 逗号列表 (空槽=用全局值)",
        "# 可被 /etc/imgtool-oc.conf 运行时覆盖 (局域网监控代理写入)。",
        "OC_CORE_MODE='" + cm + "'",
        "OC_CORE='" + core + "'",
        "OC_MEM_MODE='" + mm + "'",
        "OC_MEM='" + mem + "'",
        "OC_POWER_MODE='" + pm + "'",
        "OC_POWER='" + power + "'",
        "OC_CAP=''",
        "GPU_CORE=''",
        "GPU_MEM=''",
        "GPU_POWER=''",
        "GPU_CAP=''",
        "MODEL_CORE=''",
        "MODEL_MEM=''",
        "MODEL_CAP=''",
        "MODEL_POWER=''",
        'OCC=${IMGTOOL_OC_CONF:-/etc/imgtool-oc.conf}',
        'if [ -f "$OCC" ]; then',
        '    _cfg() { sed -n "s/^$1=//p" "$OCC" 2>/dev/null | head -n 1; }',
        '    _v=$(_cfg CORE);        [ -n "$_v" ] && OC_CORE=$_v',
        '    _v=$(_cfg MEM);         [ -n "$_v" ] && OC_MEM=$_v',
        '    _v=$(_cfg POWER);       [ -n "$_v" ] && OC_POWER=$_v',
        '    _v=$(_cfg CORE_MODE);   [ -n "$_v" ] && OC_CORE_MODE=$_v',
        '    _v=$(_cfg MEM_MODE);    [ -n "$_v" ] && OC_MEM_MODE=$_v',
        '    _v=$(_cfg POWER_MODE);  [ -n "$_v" ] && OC_POWER_MODE=$_v',
        '    _v=$(_cfg GPU_CORE);    [ -n "$_v" ] && GPU_CORE=$_v',
        '    _v=$(_cfg GPU_MEM);     [ -n "$_v" ] && GPU_MEM=$_v',
        '    _v=$(_cfg GPU_POWER);   [ -n "$_v" ] && GPU_POWER=$_v',
        '    _v=$(_cfg CAP);         [ -n "$_v" ] && OC_CAP=$_v',
        '    _v=$(_cfg GPU_CAP);     [ -n "$_v" ] && GPU_CAP=$_v',
        '    _v=$(_cfg MODEL_CORE);  [ -n "$_v" ] && MODEL_CORE=$_v',
        '    _v=$(_cfg MODEL_MEM);   [ -n "$_v" ] && MODEL_MEM=$_v',
        '    _v=$(_cfg MODEL_CAP);   [ -n "$_v" ] && MODEL_CAP=$_v',
        '    _v=$(_cfg MODEL_POWER); [ -n "$_v" ] && MODEL_POWER=$_v',
        'fi',
        '# ---- 掉卡自动降频的惩罚值 ----',
        '# 看门狗判定"本来跑得好好的却突然掉卡"时写入这里, 每次 +50MHz。',
        '# **不写进 /etc/imgtool-oc.conf**, 因为那份会被面板下发 OC 时整份覆盖:',
        '#   GLOBAL  全局核心再降多少 (同时掉多张卡 → 共同供电/PCIe 分支嫌疑)',
        '#   GPU     单卡列表, 第 N 槽 = 第 N 张卡再降多少 (单卡反复掉 → 怀疑那张卡)',
        '# 语义: offset 模式 = 偏移量减去惩罚; fixed 模式 = 定频值减去惩罚。',
        '# 只想撤销降频就删掉这个文件 (或把值改回 0)。',
        'PEN=${IMGTOOL_OC_PENALTY:-/etc/imgtool-oc-penalty}',
        'PEN_G=0',
        "PEN_GPU=''",
        'if [ -f "$PEN" ]; then',
        '    _p=$(sed -n \'s/^GLOBAL=//p\' "$PEN" 2>/dev/null | head -n 1)',
        '    case "$_p" in \'\'|*[!0-9]*) _p=0 ;; esac',
        '    PEN_G=$_p',
        '    PEN_GPU=$(sed -n \'s/^GPU=//p\' "$PEN" 2>/dev/null | head -n 1)',
        'fi',
        '[ "$PEN_G" -gt 0 ] 2>/dev/null && echo "[start.sh] 掉卡降频生效中: 全局核心 -${PEN_G}MHz, 单卡 [${PEN_GPU}]" >> "$(dirname "$LOG")/start.log"',
        ':',
        '# 按模式选标志名',
        'case "$OC_CORE_MODE" in',
        '    fixed) _oc_fc="--gpu-lcore" ;;',
        '    off)   _oc_fc="" ;;',
        '    *)     _oc_fc="--gpu-core" ;;',
        'esac',
        'case "$OC_MEM_MODE" in',
        '    offset) _oc_fm="--gpu-mem" ;;',
        '    off)    _oc_fm="" ;;',
        '    *)      _oc_fm="--gpu-lmem" ;;',
        'esac',
        '_oc_fp=""; [ "$OC_POWER_MODE" != "off" ] && _oc_fp="--gpu-power"',
        '# 卡数 (用于把单卡覆盖展开成每卡列表)',
        '_oc_n=$(nvidia-smi --query-gpu=index --format=csv,noheader '
        '2>/dev/null | wc -l)',
        'case "$_oc_n" in ""|*[!0-9]*) _oc_n=1 ;; esac',
        '[ "$_oc_n" -ge 1 ] 2>/dev/null || _oc_n=1',
        r'''# ---- 按型号超频 (MODEL_*): 逐卡按 GPU 名称匹配设定参数 ----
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
''',

        '# 把基准值 + 单卡覆盖 + 掉卡惩罚 合成每卡列表',
        '#   $1=基准值(全局)  $2=单卡覆盖(可空)  $3=卡数  $4=惩罚全局  $5=惩罚单卡列表(可空)',
        '_oc_expand() {',
        '    _i=0; _o=""; _pen=0',
        '    while [ "$_i" -lt "$3" ]; do',
        '        _v=$(printf "%s" "$2" | cut -d, -f$((_i + 1)))',
        '        [ -z "$_v" ] && _v="$1"',
        '        # 加这张卡自己的惩罚 (第 _i+1 槽)',
        '        if [ -n "$5" ]; then',
        '            _pen=$(printf "%s" "$5" | cut -d, -f$((_i + 1)))',
        "            case \"$_pen\" in ''|*[!0-9]*) _pen=0 ;; esac",
        '        else',
        '            _pen=0',
        '        fi',
        '        _v=$(( _v - ${4:-0} - _pen ))',
        "        # 兜底: 累加降频后别算出离谱的负偏移 (基准才 150, 扣 500 变 -350 毫无意义)",
        '        [ "$_v" -lt -500 ] && _v=-500',
        '        _o="${_o:+$_o,}$_v"',
        '        _i=$((_i + 1))',
        '    done',
        '    printf "%s" "$_o"',
        '}',
        '# 各项先算出每卡展开值(含掉卡惩罚): 既给 ARGS 用, 也写进下面的生效记录',
        '_core_v=""; _mem_v=""; _pow_v=""; _cap_v=""',
        '[ -n "$_oc_fc" ] && [ -n "$OC_CORE" ] && '
        '_core_v=$(_oc_expand "$OC_CORE" "$GPU_CORE" "$_oc_n" "$PEN_G" "$PEN_GPU")',
        '[ -n "$_oc_fm" ] && [ -n "$OC_MEM" ] && '
        '_mem_v=$(_oc_expand "$OC_MEM" "$GPU_MEM" "$_oc_n" 0 "")',
        '[ -n "$_oc_fp" ] && [ -n "$OC_POWER" ] && '
        '_pow_v=$(_oc_expand "$OC_POWER" "$GPU_POWER" "$_oc_n" 0 "")',
        '# 频率上限: 独立于偏移, 让偏移带来的降压真正变成省电',
        '_oc_fcap=""',
        '[ "$OC_CORE_MODE" != "fixed" ] && [ -n "$OC_CAP" ] && _oc_fcap="--gpu-lcore"',
        '[ -n "$_oc_fcap" ] && _cap_v=$(_oc_expand "$OC_CAP" "$GPU_CAP" "$_oc_n")',
        '[ -n "$_core_v" ] && ARGS="$ARGS $_oc_fc $_core_v"',
        '[ -n "$_mem_v" ] && ARGS="$ARGS $_oc_fm $_mem_v"',
        '[ -n "$_pow_v" ] && ARGS="$ARGS $_oc_fp $_pow_v"',
        '[ -n "$_cap_v" ] && ARGS="$ARGS $_oc_fcap $_cap_v"',
        '# ---- 生效记录(无歧义) ----',
        '# 矿工命令行的 --gpu-core/--gpu-lcore 是**双义**的(偏移 vs 上限/定频), 靠回读方',
        '# 猜语义已经出过事故: 偏移被上限顶掉、卡被锁死在 400MHz。这里在唯一知道语义的',
        '# 地方把结论写死, agent 优先读本文件, 命令行只作兜底。',
        '{',
        '    echo "CORE_MODE=$OC_CORE_MODE"',
        '    if [ "$OC_CORE_MODE" = "offset" ]; then',
        '        echo "CORE_OFFSET=$_core_v"',   # 偏移(每卡列表)
        '        echo "CORE_LOCK="',
        '    else',
        '        echo "CORE_OFFSET="',
        '        echo "CORE_LOCK=$_core_v"',     # 定频(每卡列表)
        '    fi',
        '    echo "CAP=$_cap_v"',                 # 频率上限(每卡列表, 独立于定频)
        '    echo "MEM=$_mem_v"',
        '    echo "MEM_MODE=$OC_MEM_MODE"',
        '    echo "POWER=$_pow_v"',
        '    echo "POWER_MODE=$OC_POWER_MODE"',
        '} > /run/imgtool-oc-effective.conf 2>/dev/null || true',
    ]


def temp_stop_value(v) -> int:
    """校验过热保护温度 (默认 105°C, 允许 50–115)."""
    s = str(v if v is not None else "").strip().rstrip("°C").strip()
    if not s:
        return TEMP_STOP_DEFAULT
    try:
        n = int(s)
    except ValueError:
        raise ValueError(f"过热保护温度须为整数 (°C): {v!r}") from None
    if not 50 <= n <= 115:
        raise ValueError(f"过热保护温度应在 50–115°C 之间 (收到 {n}); "
                         f"3070M 结温上限 105°C")
    return n


def start_script_body(*, pool: str, wallet: str, algo: str, worker: str,
                      template: str, destdir: str, binname: str,
                      pool_backup: str = "", temp_stop: str = "",
                      oc_core: str = "", oc_mem: str = "",
                      oc_power: str = "", oc_core_mode: str = "offset",
                      oc_mem_mode: str = "lock",
                      oc_power_mode: str = "limit") -> str:
    """生成 /opt/miner/.../start.sh 内容 (变量可在目标机直接改).

    顺序很重要: 先起 ARGS 模板 → 加设备列表 → 加超频参数 → exec。
    """
    worker_repr = "'" + worker + "'" if worker else '"$(hostname)"'
    sep = USER_SEP.get(template, ".")
    args = TEMPLATES.get(template, "")
    native = NATIVE_OC.get(template)
    if args and "{temp_stop}" in args:
        _ts = temp_stop_value(temp_stop)
        args = args.format(temp_stop=_ts, temp_start=max(0, _ts - 10))

    head = [
        "#!/bin/sh",
        "# imgtool: 挖矿启动脚本 — 以下变量可直接修改, 改完重启生效",
        "POOL='" + pool + "'",
        "POOL2='" + (pool_backup or "") + "'",
        "WALLET='" + wallet + "'",
        "WORKER=" + worker_repr,
        '# 改名联动: 监控软件下发的新名字优先 (写 /etc/imgtool-name.conf 后重启)',
        'if [ -f /etc/imgtool-name.conf ]; then',
        '    _nm=$(grep -m1 "^NAME=" /etc/imgtool-name.conf 2>/dev/null '
        '| cut -d= -f2-)',
        '    _wk=$(grep -m1 "^WORKER=" /etc/imgtool-name.conf 2>/dev/null '
        '| cut -d= -f2-)',
        '    [ -n "$_nm" ] && [ "$_wk" != "0" ] && WORKER="$_nm"',
        'fi',
        'if [ -n "$WORKER" ]; then MUSER="$WALLET' + sep + '$WORKER"; '
        'else MUSER="$WALLET"; fi',
        "ALGO='" + (algo or "") + "'",
        '# 矿工输出必须落到这个文件 —— 监控代理就是读它来实时上报日志的。',
        '# (丢了这行 → 日志进 journal, 监控端就再也看不到实时日志)',
        'LOG=${IMGTOOL_MINER_LOG:-/var/lib/imgtool-logs/miner.log}',
        'mkdir -p "$(dirname "$LOG")" 2>/dev/null',
        '# ---- 等驱动就绪 ----',
        '# 首启时驱动可能还在编译安装; 此时启动矿工 → CUDA 枚举 0 卡 →',
        '# 矿工定格在 device 0 只挖一张卡 (且不会自己恢复)。最多等 15 分钟。',
        '# IMGTOOL_SKIP_DRIVER_WAIT=1 可跳过等待 (测试 / 已知无驱动时)',
        'if [ "${IMGTOOL_SKIP_DRIVER_WAIT:-0}" != "1" ] '
        '&& { ! command -v nvidia-smi >/dev/null 2>&1 '
        '|| ! nvidia-smi -L >/dev/null 2>&1; }; then',
        '    echo "[start.sh] 等待显卡驱动就绪 (最多 15 分钟)..." '
        '>> "$(dirname "$LOG")/start.log"',
        '    for i in $(seq 1 180); do',
        '        if command -v nvidia-smi >/dev/null 2>&1 '
        '&& nvidia-smi -L >/dev/null 2>&1; then',
        '            echo "[start.sh] 驱动就绪 (等了 $((i*5)) 秒), '
        '卡数: $(nvidia-smi -L | wc -l)" >> "$(dirname "$LOG")/start.log"',
        '            break',
        '        fi',
        '        sleep 5',
        '    done',
        'fi',
    ]

    if native:
        body = [
            'ARGS="' + args + '"',
            '# 备用矿池: 主池挂了自动切 (PeakMiner 多 --url 按序 failover)',
            '[ -n "$POOL2" ] && ARGS="$ARGS --url $POOL2"',
            "# 多卡: 显式列出所有 GPU 地址。",
            "# PeakMiner 的 --devices=all 在部分老平台 (B75/H61) 枚举会返回 0 张,",
            '# 于是"只挖 device 0" —— 8 卡变 1 卡。显式列表最稳。',
            '_dev=""',
            '# 注意: 此处 _cfg() 尚未定义(它在超频块里), 所以直接内联读配置',
            '_dev_mode=$(sed -n "s/^DEV_MODE=//p" "${IMGTOOL_OC_CONF:-/etc/imgtool-oc.conf}" 2>/dev/null | head -n 1)',
            '[ -z "$_dev_mode" ] && _dev_mode="bdf"',
            'if command -v nvidia-smi >/dev/null 2>&1; then',
            '    if [ "$_dev_mode" = "index" ]; then',
            '        # 老行为: nvidia-smi 索引列表。',
            '        # 用于 CUDA 枚举不稳的机器 (如 big 的 06:00.0 RmInitAdapter 失败会让',
            '        # CUDA 枚举返回 0 张, 此时 BDF 模式会直接拒绝启动, 索引模式还能跑)。',
            '        # 必须用 nvidia-smi 返回的*真实索引*, 不能生成 0..n-1:',
            '        # 掉一张卡后索引会不连续 (比如只返回 "1"), 生成 0 就会指向坏卡',
            '        # -> CUDA sm=0 -> 矿工冻结, 整机算力归零 (test 机实测 52 分钟零算力)。',
            "        _dev=$(nvidia-smi --query-gpu=index --format=csv,noheader 2>/dev/null \\",
            "               | tr -d '\\r' | grep -E '^[0-9]+$' | tr '\\n' ',' | sed 's/,$//')",
            '    else',
            '        # BDF 锁卡 (默认): 索引在掉卡后会出现空洞 (0,1,3,4,5,6,7),',
            '        # peakminer 当设备序号用会串位 —— 少挖一张卡, 还多出一行幽灵卡。',
            "        # BDF 是稳定地址, 且掉线的卡不出现在 bus_id 列表里, 自动排除。",
            "        _dev=$(nvidia-smi --query-gpu=pci.bus_id --format=csv,noheader 2>/dev/null \\",
            "               | tr -d '\\r' | sed 's/^00000000://; s/^0000://' \\",
            "               | grep -E '^[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\\.[0-7]$' \\",
            "               | tr '\\n' ',' | sed 's/,$//')",
            '    fi',
            'fi',
            '[ -n "$_dev" ] && ARGS="$ARGS --devices=$_dev"',
        ]
        body += _oc_block(oc_core, oc_mem, oc_power,
                          core_mode=oc_core_mode, mem_mode=oc_mem_mode,
                          power_mode=oc_power_mode, native=True)
        body += [
            'cd "' + destdir + '" || exit 1',
            'exec ./' + binname + ' $ARGS >> "$LOG" 2>&1',
        ]
    else:
        if args:
            exec_line = "exec ./" + binname + " " + args
        else:
            exec_line = (
                '# 未识别矿工的命令行模板: 请编辑本文件, 在 exec 行填入参数\n'
                '# 常见写法: -o "$POOL" -u "$MUSER" -a "$ALGO" (参考矿工文档)\n'
                "exec ./" + binname)
        body = [
            "# 注: 该矿工未收录原生超频参数, 超频需在矿机上手改或用 nvidia-smi",
            'cd "' + destdir + '" || exit 1',
            exec_line + ' >> "$LOG" 2>&1',
        ]
    return "\n".join(head + body) + "\n"


_WATCHDOG_BODY = """\
#!/bin/sh
# imgtool 看门狗: 矿工退出/崩溃 → 15 秒后重新拉起 (进程级守护).
# 矿池断连的自动重连由矿工内部处理; 日志见本文件输出.
RUN='{start}'
LOG=${{IMGTOOL_MINER_LOG:-/var/lib/imgtool-logs/miner.log}}
mkdir -p "$(dirname "$LOG")" 2>/dev/null
while :; do
    echo "$(date '+%F %T') 拉起矿工" >> "$LOG"
    sh "$RUN" >> "$LOG" 2>&1
    echo "$(date '+%F %T') 矿工退出 (rc=$?), 15s 后重启" >> "$LOG"
    sleep 15
done
"""


def _toolkit_root() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))


def _full_watchdog_source(start_path: str) -> bytes | None:
    """完整版看门狗 (实机验证版: 掉卡自动降频惩罚 + 驱动级故障升级重启).

    从工具包 watchdog/imgtool-miner-watchdog 读取 (exe 模式读内嵌副本);
    文件缺失返回 None, 由调用方回落最小版循环。
    脚本内 START 默认值 (/opt/miner/start.sh) 会被替换成本次部署的
    实际 start.sh 路径 —— 嵌套布局 (/opt/miner/<矿工名>/start.sh) 下
    默认值指向的是旧文件, 必须改。
    """
    cands = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            cands.append(os.path.join(meipass, "watchdog",
                                      "imgtool-miner-watchdog"))
    cands.append(os.path.join(_toolkit_root(), "watchdog",
                              "imgtool-miner-watchdog"))
    for p in cands:
        try:
            with open(p, "rb") as f:
                src = f.read()
        except OSError:
            continue
        return src.replace(
            b"START=${MINER_START:-/opt/miner/start.sh}",
            ("START=${MINER_START:-" + start_path + "}").encode())
    return None


def _v(s: str, what: str) -> str:
    s = (s or "").strip()
    if not s:
        raise ValueError(f"{what}不能为空")
    if any(c.isspace() for c in s):
        raise ValueError(f"{what}不能含空格: {s!r}")
    return s


def resolve_template(template: str, bin_name: str) -> str:
    """auto → 按二进制名推断; 已知名 → 用之; 其余 → unknown (留空+告警)."""
    t = (template or "auto").strip().lower()
    if t in ("", "auto"):
        return _kind_of(bin_name)
    if t in TEMPLATES:
        return t
    return "unknown"


def plan_miner_copy(bin_path: str) -> tuple[str, dict[str, str]]:
    """(dest 子目录名, {源绝对路径: dest 内相对路径}).

    bin 在 miners/ 子目录 → 整个子目录树复制 (矿工常带依赖库);
    平铺在 miners/ 根或外部路径 → 仅复制该二进制.
    dest 名净化为 [A-Za-z0-9._+-] (避免空格/中文破坏脚本).
    """
    import re as _re

    def san(s: str) -> str:
        return _re.sub(r"[^A-Za-z0-9._+-]", "_", s) or "miner"

    folder = os.path.abspath(default_miners_dir())
    p = os.path.abspath(bin_path)
    d = os.path.dirname(p)
    stem = os.path.splitext(os.path.basename(p))[0]
    if d == folder:
        return san(stem), {p: san(os.path.basename(p))}
    try:
        inside = os.path.commonpath([d, folder]) == folder
    except ValueError:
        inside = False
    if inside:
        sub = os.path.relpath(d, folder).split(os.sep)[0]
        entry = os.path.join(folder, sub)
        out: dict[str, str] = {}
        for root, _dirs, files in os.walk(entry):
            for fn in files:
                fp = os.path.join(root, fn)
                rel = os.path.relpath(fp, entry).replace(os.sep, "/")
                out[fp] = rel
        return san(sub), out
    return san(stem), {p: san(os.path.basename(p))}


def build_mining_plan(info, *, miner_files: dict[str, bytes],
                      bin_dest: str, destdir: str, pool: str, wallet: str,
                      algo: str, worker: str, template: str,
                      watchdog: bool, has_gpu: bool,
                      oc_core: str = "", oc_mem: str = "",
                      oc_power: str = "", oc_core_mode: str = "offset",
                      oc_mem_mode: str = "lock",
                      oc_power_mode: str = "limit",
                      temp_stop: str = "") -> ChangePlan:
    """矿工文件 + start.sh + (看门狗) + 开机自启 → ChangePlan."""
    pool = _v(pool, "矿池地址")
    wallet = _v(wallet, "钱包地址")
    worker = (worker or "").strip()
    if worker:
        worker = _v(worker, "矿工名")
    if not miner_files or not bin_dest:
        raise ValueError("未选择矿工软件")
    plan = ChangePlan()
    destdir = destdir.rstrip("/")
    for dest, data in miner_files.items():
        plan.files_put[dest] = data
    start_path = f"{destdir}/start.sh"
    bin_rel = bin_dest
    if bin_rel.startswith(destdir + "/"):
        bin_rel = bin_rel[len(destdir) + 1:]
    else:
        bin_rel = os.path.basename(bin_dest)
    plan.files_put[start_path] = start_script_body(
        pool=pool, wallet=wallet, algo=(algo or "").strip(),
        worker=worker, template=template, destdir=destdir,
        binname=bin_rel, oc_core=oc_core, oc_mem=oc_mem,
        oc_power=oc_power, oc_core_mode=oc_core_mode,
        oc_mem_mode=oc_mem_mode, oc_power_mode=oc_power_mode,
        temp_stop=temp_stop).encode()
    plan.chmod[start_path] = 0o755

    if template not in TEMPLATES or template == "unknown":
        plan.warnings.append(
            "未识别矿工命令行模板: start.sh 参数已留空, "
            "首次启动后请在目标机编辑 /opt/miner/.../start.sh 填入参数")
    entry = start_path
    if watchdog:
        # systemd 镜像 → 完整版看门狗 (实机布局 /usr/local/sbin, 掉卡降频+故障升级重启);
        # 其他 init (OpenWrt/procd/sysv/openrc, 无 bash/journalctl) → 最小版循环,
        # 保持全 init 兼容。完整版脚本缺失时也回落最小版。
        wd_path, wd_data = WATCHDOG_PATH, None
        if getattr(info, "init", "") == "systemd":
            wd_data = _full_watchdog_source(start_path)
            if wd_data is not None:
                wd_path = WATCHDOG_PATH_SYSTEMD
            else:
                plan.warnings.append(
                    "未找到 watchdog/imgtool-miner-watchdog, 已回落最小版看门狗 "
                    "(无掉卡降频/故障重启)")
        if wd_data is None:
            wd_data = _WATCHDOG_BODY.format(start=start_path).encode()
        plan.files_put[wd_path] = wd_data
        plan.chmod[wd_path] = 0o755
        entry = wd_path
    if not has_gpu:
        plan.warnings.append(
            "未选 NVIDIA 驱动包: GPU 挖矿 (如 3070M) 需同时勾选 drivers/ 中的 "
            ".run — CUDA 运行库由显卡驱动提供")
    if "stratum" not in pool.lower():
        plan.warnings.append(
            f"矿池地址通常形如 stratum+tcp://主机:端口, 当前值请核对: {pool}")

    autostart_at_boot(plan, info, script_path=entry, name=SERVICE_NAME,
                      unit_after="network-online.target",
                      unit_wants="network-online.target",
                      background=True, unit_type="simple",
                      unit_restart="always", unit_restart_sec="5",
                      unit_nice="-5",
                      unit_env="IMGTOOL_SKIP_DRIVER_WAIT=1")
    return plan
