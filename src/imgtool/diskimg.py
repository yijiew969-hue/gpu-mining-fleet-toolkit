"""磁盘镜像分区表解析: MBR(含 EBR 逻辑分区) / GPT / 无分区表整盘 ext4"""
from __future__ import annotations

import io
import os
import struct
from dataclasses import dataclass
from typing import BinaryIO, Optional

GPT_TYPE_LINUX = "0FC63DAF-8483-4772-8E79-3D69D8477DE4"


@dataclass
class Partition:
    index: int
    start_lba: int
    sectors: Optional[int]          # None = 未知(整文件文件系统)
    ptype: str                      # MBR 类型字节(hex) / GPT 分区类型 GUID / "raw"
    kind: str = "primary"           # primary / logical / gpt / raw
    name: str = ""
    bootable: bool = False

    @property
    def size_bytes(self) -> Optional[int]:
        return None if self.sectors is None else self.sectors * 512


_file_cache: dict[str, io.BufferedReader] = {}


def _as_stream(img) -> BinaryIO:
    if isinstance(img, (str, os.PathLike)):
        key = os.fspath(img)
        f = _file_cache.get(key)
        if f is None:
            f = open(key, "rb")
            _file_cache[key] = f
        return f
    if isinstance(img, (bytes, bytearray)):
        return io.BytesIO(bytes(img))
    return img


def _read(img, off: int, n: int) -> bytes:
    s = _as_stream(img)
    s.seek(off)
    data = s.read(n)
    return data if data else b""


def _parse_mbr(img, sector0: bytes) -> list[Partition]:
    parts: list[Partition] = []
    entries = []
    for i in range(4):
        e = sector0[446 + i * 16:446 + (i + 1) * 16]
        status, _cs, ptype, _ce, lba, nsec = struct.unpack("<B3sB3sII", e)
        entries.append((status, ptype, lba, nsec))

    ext_start = ext_count = 0
    logical_seen = 0
    for status, ptype, lba, nsec in entries:
        if nsec == 0 or lba == 0:
            continue
        if ptype in (0x05, 0x0F, 0x85):            # 扩展分区
            ext_start, ext_count = lba, nsec
            continue
        parts.append(Partition(len(parts), lba, nsec, f"{ptype:02x}",
                               "primary", bootable=bool(status & 0x80)))

    # EBR 链: 逻辑分区
    if ext_start:
        cur = ext_start
        while cur and logical_seen < 16:
            ebr = _read(img, cur * 512, 512)
            if len(ebr) < 512 or ebr[510:512] != b"\x55\xaa":
                break
            e1 = ebr[446:462]
            e2 = ebr[462:478]
            _s, _c, t1, _e, rel1, n1 = struct.unpack("<B3sB3sII", e1)
            _s, _c, t2, _e, rel2, n2 = struct.unpack("<B3sB3sII", e2)
            if n1 and t1 not in (0x05, 0x0F, 0x85):
                parts.append(Partition(len(parts), ext_start + rel1, n1, f"{t1:02x}",
                                       "logical"))
                logical_seen += 1
            if n2 and t2 in (0x05, 0x0F, 0x85):
                cur = ext_start + rel2
            else:
                break
    return parts


def _parse_gpt(img) -> Optional[list[Partition]]:
    hdr = _read(img, 512, 512)
    if len(hdr) < 512 or hdr[:8] != b"EFI PART":
        return None
    entries_lba, num, esize = struct.unpack_from("<QII", hdr, 72)
    if not (1 <= num <= 4096) or esize not in (128, 256):
        return None
    raw = _read(img, entries_lba * 512, num * esize)
    parts: list[Partition] = []
    import uuid as uuidlib
    for i in range(num):
        e = raw[i * esize:(i + 1) * esize]
        if len(e) < esize or e[:16] == b"\x00" * 16:
            continue
        type_guid = uuidlib.UUID(bytes_le=e[:16])
        first, last = struct.unpack_from("<QQ", e, 32)
        name_raw = e[56:56 + 72]
        name = name_raw.decode("utf-16-le", "ignore").split("\x00")[0]
        parts.append(Partition(len(parts), first, last - first + 1,
                               str(type_guid).upper(), "gpt", name=name))
    return parts


def parse_partitions(img) -> list[Partition]:
    """返回分区列表; 无分区表但 1024 偏移有 ext magic 时返回单个 raw 分区。"""
    sector0 = _read(img, 0, 512)
    if len(sector0) < 512:
        return []

    # 无分区表: 整文件即文件系统 (ext2/3/4 superblock magic @1024+56)
    sb = _read(img, 1024 + 56, 2)
    if sb == b"\x53\xef":
        return [Partition(0, 0, None, "raw", "raw")]

    if sector0[510:512] == b"\x55\xaa":
        # 保护性 MBR (单一 0xEE) → GPT
        entries = [sector0[446 + i * 16:446 + (i + 1) * 16] for i in range(4)]
        non_zero = [e for e in entries if e[4:8] != b"\x00\x00\x00\x00"]
        if len(non_zero) == 1 and non_zero[0][4] == 0xEE:
            gpt = _parse_gpt(img)
            if gpt is not None:
                return gpt
        return _parse_mbr(img, sector0)

    # 也可能是 GPT 但 MBR 破损 —— 直接探一下 GPT 头
    gpt = _parse_gpt(img)
    if gpt is not None:
        return gpt
    return []
