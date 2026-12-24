#!/bin/sh
# imgtool-netfix - 首启网络自愈 + 诊断
#
# 为什么要这个:
#   镜像里只有 systemd-networkd 一个 DHCP 机制。如果它没能把网卡配起来
#   (网卡名字特殊 / 驱动加载晚 / 板载 5V-3.3V 供电不足导致网口起不来),
#   机器就完全没有网 —— 路由器看不到、监控也看不到, 而且**没核显看不到屏幕**,
#   只能靠猜。
#
# 这个脚本做三件事:
#   1) 等一会儿, 看 networkd 有没有配好网卡; 有 IP 就直接退出(正常路径);
#   2) 没有 → 强制把每块有线网卡 link up, 重启 networkd, 再等;
#   3) 把全过程写进日志, 并且**复制一份到 EFI 分区** ——
#      这样即使机器完全没网、也没屏幕, 你把硬盘拆下来插到 Windows 电脑上,
#      就能在 EFI 分区根目录看到 NETFIX.TXT, 一眼知道卡在哪一步。
#
# 任何失败都只记日志, 绝不影响开机。

LOG=/var/lib/imgtool-logs/netfix.log
EFI_DST=/boot/efi/NETFIX.TXT
EFI_FALLBACK=/var/lib/imgtool-logs/NETFIX.TXT

mkdir -p /var/lib/imgtool-logs 2>/dev/null

log() {
    echo "$(date '+%F %T') $*" >> "$LOG" 2>/dev/null
}

# 所有"有线"网卡 (ARPHRD_ETHER = 1), 排除虚拟网卡
ifaces() {
    for d in /sys/class/net/*; do
        [ -e "$d" ] || continue
        n=$(basename "$d")
        [ "$n" = "lo" ] && continue
        [ "$(cat "$d/type" 2>/dev/null)" = "1" ] || continue
        case "$n" in veth*|docker*|br-*|virbr*|tun*|tap*) continue ;; esac
        echo "$n"
    done
}

has_ip() {
    ip -4 addr show dev "$1" 2>/dev/null | grep -q "inet "
}

any_ip() {
    for n in $(ifaces); do has_ip "$n" && return 0; done
    return 1
}

snapshot() {
    echo "===== 网络诊断 ($(date '+%F %T')) ====="
    echo "主机名: $(hostname)"
    echo "内核:   $(uname -r)"
    echo
    echo "--- 有线网卡 ---"
    _n=0
    for n in $(ifaces); do
        _n=$((_n + 1))
        echo "  $n"
        echo "    MAC:      $(cat /sys/class/net/$n/address 2>/dev/null)"
        echo "    状态:     $(cat /sys/class/net/$n/operstate 2>/dev/null)"
        echo "    载波:     $(cat /sys/class/net/$n/carrier 2>/dev/null) (1=网线插好且有信号)"
        echo "    速率:     $(cat /sys/class/net/$n/speed 2>/dev/null) Mb/s"
        echo "    驱动:     $(basename "$(readlink -f /sys/class/net/$n/device/driver 2>/dev/null)" 2>/dev/null)"
        echo "    厂商:     $(cat /sys/class/net/$n/device/vendor 2>/dev/null) $(cat /sys/class/net/$n/device/device 2>/dev/null)"
        echo "    IPv4:     $(ip -4 -o addr show dev $n 2>/dev/null | awk '{print $4}' | tr '\n' ' ')"
    done
    [ "$_n" = "0" ] && echo "  ** 一块有线网卡都没有! **"
    echo
    echo "--- 判定 ---"
    if [ "$_n" = "0" ]; then
        echo "  ✗ 没有任何有线网卡"
        echo "  原因: 网卡驱动没加载 / 网卡硬件故障 / BIOS 里网卡被禁用"
    elif any_ip; then
        echo "  ✓ 已有 IPv4 地址"
    else
        _car=0
        for n in $(ifaces); do [ "$(cat /sys/class/net/$n/carrier 2>/dev/null)" = "1" ] && _car=1; done
        if [ "$_car" = "0" ]; then
            echo "  ✗ 网卡在, 但**没有载波**(carrier=0)"
            echo "  原因: 网线没插好 / 网线坏 / 交换机口坏 / 网口硬件故障"
        else
            echo "  ✗ 网卡在、网线也通, 但**没拿到 DHCP 地址**"
            echo "  原因: 交换机/路由器侧没响应 / DHCP 池满 / 网卡驱动异常"
        fi
    fi
    echo
    echo "--- 最近 40 行 networkd 日志 ---"
    journalctl -b -u systemd-networkd --no-pager 2>/dev/null | tail -40
    echo
    echo "--- 所有有线网卡的链路状态 ---"
    ip -br link 2>/dev/null
    echo
    echo "=========================================="
}

publish() {
    # 把诊断同时放到 EFI 分区 (FAT32) —— 硬盘拆下来插 Windows 就能看到
    _f="$1"
    snapshot > "$_f" 2>/dev/null
    if [ -d /boot/efi ] && mountpoint -q /boot/efi 2>/dev/null; then
        cp -f "$_f" "$EFI_DST" 2>/dev/null && sync
    fi
}

log "netfix 启动, 有线网卡: $(ifaces | tr '\n' ' ')"

# ---- 第 1 阶段: 等 networkd (最多 60s) ----
i=0
while [ "$i" -lt 30 ]; do
    if any_ip; then
        log "OK: networkd 已配好 ($(ifaces | tr '\n' ' '))"
        publish "$EFI_FALLBACK"
        exit 0
    fi
    sleep 2
    i=$((i + 1))
done

# ---- 第 2 阶段: 强制 link up + 重启 networkd (最多再 60s) ----
log "60s 内没有 IP —— 强制 link up 并重启 networkd"
for n in $(ifaces); do
    ip link set "$n" up >> "$LOG" 2>&1
done
systemctl restart systemd-networkd >> "$LOG" 2>&1
systemctl restart systemd-networkd-wait-online 2>/dev/null
i=0
while [ "$i" -lt 30 ]; do
    if any_ip; then
        log "OK: 重启 networkd 后拿到 IP"
        publish "$EFI_FALLBACK"
        exit 0
    fi
    sleep 2
    i=$((i + 1))
done

# ---- 第 3 阶段: 失败, 出诊断 ----
log "FAILED: 仍然没有 IP, 输出诊断"
publish "$EFI_FALLBACK"
log "诊断已写到 $EFI_FALLBACK 和 $EFI_DST"
exit 0
