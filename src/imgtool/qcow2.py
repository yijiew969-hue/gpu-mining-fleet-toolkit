"""QCOW2 → raw 整盘镜像转换 (纯 Python).

Ubuntu/Debian 官方 cloud 镜像的 .img 文件实际是 QCOW2 容器 (magic 'QFI\\xfb'),
本模块把分配的簇平铺写出为 raw .img, 之后走与普通整盘镜像完全相同的流程.
支持: qcow2 v2/v3 (标准 L1/L2 表, 含压缩簇; 无快照/加密/外部数据文件).
压缩簇: QEMU 布局 (bit62=v3 / bit1=v2 标志; offset=bits 0..x-1 非对齐;
        大小 = offset 所在扇区 + nb_csectors 个附加扇区; 数据为 raw deflate,
        解压产出恰好一个 cluster). 2026-10-15 实证于 Ubuntu 24.04 cloudimg.
"""
from __future__ import annotations

import os
import struct
import zlib

QCOW2_MAGIC = b"QFI\xfb"
RAW_SUFFIX = ".raw.img"

_H = struct.Struct(">IIQIIQIIQQIIQ")     # v2 头 72 字节
_OFFSET_MASK = 0x00FFFFFFFFFFFE00        # 簇偏移 (bit0=存在, bit1=压缩, bit2=零簇)
_F_INCOMPAT_UNSUPPORTED = ~0x7           # 除 dirty/corroded/external 外的不兼容特性


def is_qcow2(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(4) == QCOW2_MAGIC
    except OSError:
        return False


def read_header(f) -> dict:
    f.seek(0)
    raw = f.read(_H.size)
    if len(raw) < _H.size:
        raise ValueError("qcow2: 文件太小")
    (magic, version, _bfoff, _bfsize, cluster_bits, size, crypt,
     l1_size, l1_off, _rct, _rtc, _nbs, _snaps) = _H.unpack(raw)
    if magic != int.from_bytes(QCOW2_MAGIC, "<矿机1>"):
        raise ValueError("qcow2: magic 不符")
    if version not in (2, 3):
        raise ValueError(f"qcow2: 不支持的版本 v{version}")
    if not 9 <= cluster_bits <= 21:
        raise ValueError(f"qcow2: cluster_bits 越界: {cluster_bits}")
    if crypt != 0:
        raise ValueError("qcow2: 加密镜像不支持")
    h = {"version": version, "cluster_bits": cluster_bits,
         "cluster": 1 << cluster_bits, "size": size,
         "l1_size": l1_size, "l1_offset": l1_off}
    if version >= 3:
        f.seek(72)
        (incompat, _compat, _autoclear, _rcorder,
         _hdrlen) = struct.unpack(">QQQII", f.read(32))
        if incompat & 0x4:
            raise ValueError("qcow2: external data file 不支持")
        if incompat & _F_INCOMPAT_UNSUPPORTED:
            raise ValueError(f"qcow2: 不支持的不兼容特性 0x{incompat:x}")
    if h["size"] <= 0 or h["l1_size"] <= 0:
        raise ValueError("qcow2: 头部字段异常")
    return h


def _entries_per_l2(cluster: int) -> int:
    return cluster // 8


def _decompress_cluster(raw: bytes, cluster: int) -> bytes:
    """raw deflate (无 zlib 头) 解压一个压缩簇, 产出恰好 cluster 字节."""
    d = zlib.decompressobj(-15)
    data = d.decompress(raw, cluster + 1)
    if len(data) < cluster:
        data = data + b"\x00" * (cluster - len(data))
    return data[:cluster]


def convert(src: str, dst: str, progress=None) -> str:
    """把 qcow2 转为 raw 整盘镜像 (仅写已分配簇, 其余为零). 返回 dst."""
    done_clusters = 0
    with open(src, "rb") as f:
        h = read_header(f)
        cs = h["cluster"]
        cbits = h["cluster_bits"]
        vsize = h["size"]
        v3 = h["version"] >= 3
        # 压缩簇: offset 位宽 x = 62 - (cluster_bits - 8) (QEMU csize_shift)
        x = 62 - (cbits - 8)
        off_mask = (1 << x) - 1
        nsec_mask = (1 << (cbits - 8)) - 1
        comp_flag = (1 << 62) if v3 else 0x2   # v3: bit62; v2 spec: bit1
        f.seek(h["l1_offset"])
        l1 = list(struct.unpack(">%dQ" % h["l1_size"],
                                f.read(8 * h["l1_size"])))
        if len(l1) != h["l1_size"]:
            raise ValueError("qcow2: L1 表读取不完整")
        total = h["l1_size"] * _entries_per_l2(cs)
        with open(dst, "wb") as fo:
            fo.truncate(vsize)          # 逻辑拉到整盘大小, 零区不落盘
            for i, l1e in enumerate(l1):
                if l1e == 0:          # L1 无 present 位: 0=空, 非0=L2 偏移
                    continue
                l2_off = l1e & _OFFSET_MASK
                f.seek(l2_off)
                blob = f.read(cs)
                if len(blob) != cs:
                    raise ValueError("qcow2: L2 表读取不完整")
                l2 = struct.unpack(">%dQ" % _entries_per_l2(cs), blob)
                base = i * _entries_per_l2(cs) * cs
                for j, l2e in enumerate(l2):
                    if l2e == 0:
                        continue
                    if l2e & comp_flag:            # 压缩簇
                        coff = l2e & off_mask
                        nb = (l2e >> x) & nsec_mask
                        f.seek(coff)
                        raw = f.read((nb + 1) * 512)
                        data = _decompress_cluster(raw, cs)
                    elif v3 and (l2e & 1) and (l2e & _OFFSET_MASK) == 0:
                        continue                    # v3 零簇
                    elif not v3 and not (l2e & 1):
                        continue                    # v2: bit0=used
                    else:                           # 普通数据簇
                        host = l2e & _OFFSET_MASK
                        if host == 0:
                            continue
                        f.seek(host)
                        data = f.read(cs)
                        if len(data) < cs:
                            data = data + b"\x00" * (cs - len(data))
                    voff = base + j * cs
                    if voff >= vsize:
                        continue
                    fo.seek(voff)
                    fo.write(data)
                    done_clusters += 1
                    if progress and done_clusters % 256 == 0:
                        progress(done_clusters, total)
    if progress:
        progress(done_clusters, total)
    return dst


def convert_if_needed(src: str, dest_dir: str | None = None,
                      progress=None) -> str:
    """qcow2 → 同目录 <名>.raw.img (已转换过且更新则复用); 非 qcow2 原样返回."""
    if not is_qcow2(src):
        return src
    stem = os.path.basename(src)
    for suf in (".img", ".qcow2", ".raw"):
        if stem.lower().endswith(suf):
            stem = stem[: -len(suf)]
            break
    out = os.path.join(dest_dir or os.path.dirname(os.path.abspath(src)),
                       stem + RAW_SUFFIX)
    if os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(src):
        return out
    tmp = out + ".part"
    try:
        convert(src, tmp, progress=progress)
        os.replace(tmp, out)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return out
