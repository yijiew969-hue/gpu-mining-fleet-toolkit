"""镜像加载: 解压 (gz/xz/zst/zip) → 分区解析 → 定位 ext4 根分区.

对外入口: open_image(path) -> LoadedImage
  LoadedImage.partitions / .rootfs_offset / .ext4 (Ext4Volume) / .kinds 检测
"""
from __future__ import annotations

import gzip
import lzma
import os
import tarfile
import zipfile
from dataclasses import dataclass, field
from typing import Optional

from .diskimg import Partition, parse_partitions
from .ext4read import Ext4Volume

ISO_MAGIC = b"CD001"          # @32769
SQUASHFS_MAGIC = b"hsqs"      # @0 (小端)


def sniff_format(path: str) -> str:
    """返回 'iso' / 'squashfs' / 'ext4' / 'disk' / 'compressed:<ext>' / 'unknown'"""
    with open(path, "rb") as f:
        head = f.read(32768 + 6)
        if len(head) >= 32774 and head[32769:32774] == ISO_MAGIC:
            return "iso"
        if head[:4] == SQUASHFS_MAGIC:
            return "squashfs"
        if len(head) >= 1026 and head[1024 + 56:1024 + 58] == b"\x53\xef":
            return "ext4"
        if len(head) >= 512 and head[510:512] == b"\x55\xaa":
            return "disk"
        if head[:2] == b"\x1f\x8b":
            return "compressed:gz"
        if head[:6] == b"\xfd7zXZ\x00":
            return "compressed:xz"
        if head[:4] == b"\x28\xb5\x2f\xfd":
            return "compressed:zst"
        if head[:4] == b"PK\x03\x04":
            return "zip"
        if head[:4] == b"QFI\xfb":
            return "qcow2"
    return "unknown"


def decompress(src: str, dest_dir: Optional[str] = None, progress=None) -> str:
    """解压/转换镜像到同目录 (或 dest_dir), 返回镜像文件路径. 已处理过则复用."""
    from .qcow2 import is_qcow2, convert_if_needed
    if is_qcow2(src):
        return convert_if_needed(src, dest_dir, progress=progress)
    low = src.lower()
    tar_exts = {".tar": "r:", ".tar.gz": "r:gz", ".tgz": "r:gz",
                ".tar.xz": "r:xz"}
    for cand in (".tar.xz", ".tar.gz", ".tgz", ".tar"):
        if low.endswith(cand):
            ext = cand
            break
    else:
        ext = os.path.splitext(src)[1].lower()
    out_base = (src[: -len(os.path.splitext(src)[1])]
                if ext in (".gz", ".xz", ".zst", ".zip") else src)
    if ext not in (".gz", ".xz", ".zst", ".zip", ".tar", ".tar.gz",
                   ".tgz", ".tar.xz"):
        return src
    # 压缩包若内含多文件 zip, 取最大的镜像成员
    stem = os.path.basename(out_base)
    out = os.path.join(dest_dir or os.path.dirname(os.path.abspath(src)), stem)
    if (ext not in tar_exts and os.path.exists(out)
            and os.path.getmtime(out) >= os.path.getmtime(src)):
        return out

    total = os.path.getsize(src)
    done = 0
    chunk = 1024 * 1024

    def _p():
        if progress:
            progress(done, total)

    if ext in tar_exts:
        base = os.path.basename(src)
        for t in tar_exts:
            if base.lower().endswith(t):
                base = base[: -len(t)]
                break
        out = os.path.join(os.path.dirname(out), base + ".img")
        if (os.path.exists(out)
                and os.path.getmtime(out) >= os.path.getmtime(src)):
            return out
    tmp = out + ".part"
    try:
        if ext in tar_exts:
            with tarfile.open(src, tar_exts[ext]) as tf:
                members = [m for m in tf.getmembers() if m.isfile()]
                if not members:
                    raise ValueError("tar 内没有文件")
                pick = max(members, key=lambda m: m.size)
                fi = tf.extractfile(pick)
                with open(tmp, "wb") as fo:
                    while True:
                        b = fi.read(chunk)
                        if not b:
                            break
                        fo.write(b)
                        done += len(b)
                        _p()
        elif ext == ".zip":
            with zipfile.ZipFile(src) as zf:
                members = [i for i in zf.infolist() if not i.is_dir()]
                if not members:
                    raise ValueError("zip 内没有文件")
                pick = max(members, key=lambda i: i.file_size)
                out = os.path.join(os.path.dirname(out), pick.filename.replace("/", "_"))
                with zf.open(pick) as fi, open(tmp, "wb") as fo:
                    while True:
                        b = fi.read(chunk)
                        if not b:
                            break
                        fo.write(b)
                        done += len(b)
                        _p()
        else:
            opener = {".gz": gzip.open, ".xz": lzma.open}.get(ext)
            if ext == ".zst":
                from compression import zstd  # py3.14 stdlib
                fi = zstd.open(src, "rb")
            else:
                fi = opener(src, "rb")
            with fi, open(tmp, "wb") as fo:
                while True:
                    b = fi.read(chunk)
                    if not b:
                        break
                    fo.write(b)
                    done += len(b)
                    _p()
        os.replace(tmp, out)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return out


@dataclass
class LoadedImage:
    path: str                          # 实际使用的镜像文件 (解压后)
    source_path: str                   # 用户原始选择
    fmt: str                           # disk/ext4/iso/squashfs
    partitions: list[Partition] = field(default_factory=list)
    rootfs: Optional[Partition] = None
    _vol: Optional[Ext4Volume] = None

    @property
    def rootfs_offset(self) -> int:
        return (self.rootfs.start_lba * 512) if self.rootfs else 0

    @property
    def ext4(self) -> Ext4Volume:
        if self._vol is None:
            self._vol = Ext4Volume(self.path, offset=self.rootfs_offset)
        return self._vol

    def close(self):
        if self._vol is not None:
            self._vol.close()
            self._vol = None


def _probe_ext4(path: str, offset: int) -> bool:
    try:
        with open(path, "rb") as f:
            f.seek(offset + 1024 + 56)
            return f.read(2) == b"\x53\xef"
    except OSError:
        return False


def _adapt_progress(p):
    """让 progress 同时兼容两种调用风格.

    GUI 传的是 progress(msg: str) (1 参), 而解压循环用的是
    progress(done, total) (2 参) —— 直接混用会 TypeError, 导致"打开压缩/qcow2
    镜像直接崩"。这里统一适配: 2 参时先按 2 参调用, 不支持就转成百分比字符串。
    """
    if p is None:
        return None

    def _cb(a, b=None):
        if b is None:
            p(a)
            return
        try:
            p(a, b)
        except TypeError:
            p("解压/转换 %d%%" % (int(a * 100 / b) if b else 0))
    return _cb


def open_image(path: str, decompress_dir: Optional[str] = None, progress=None) -> LoadedImage:
    """打开镜像. 支持: 直接可读的 .img/.raw/.dd, 以及 gz/xz/zst/zip 压缩包.

    抛出 UnsupportedImageError (iso/squashfs/非ext4) 或 CorruptImageError.
    """
    fmt = sniff_format(path)
    if fmt.startswith("compressed") or fmt == "qcow2":
        path = decompress(path, decompress_dir, progress=_adapt_progress(progress))
        fmt = sniff_format(path)

    if fmt == "iso":
        raise UnsupportedImageError(
            "这是 ISO 安装/启动光盘镜像 (ISO9660). 本工具面向可直接写盘的 .img 整盘镜像 "
            "(ext 根文件系统). Ubuntu/Debian 官方 ISO 属于安装器, 请改用对应的整盘 img 镜像 "
            "(如 cloud 镜像、OpenWrt、iStoreOS、DietPi 等 .img/.raw), 或告知我你的具体镜像来源."
        )
    if fmt == "squashfs":
        raise UnsupportedImageError(
            "这是 squashfs 只读文件系统镜像, 无法直接写入配置. 请提供带 ext4 分区的整盘镜像."
        )

    parts = parse_partitions(path)
    if not parts and fmt == "ext4":
        parts = [Partition(0, 0, None, "raw", "raw")]
    if not parts:
        raise UnsupportedImageError("无法识别镜像的分区表 (MBR/GPT), 且不是整盘 ext4 文件系统.")

    # 定位 ext4 分区: 优先体积最大的 ext4
    rootfs = None
    for p in parts:
        if p.sectors is None:
            off = 0
        else:
            off = p.start_lba * 512
        if _probe_ext4(path, off):
            if rootfs is None or (p.size_bytes or 0) > (rootfs.size_bytes or 0):
                rootfs = p
    if rootfs is None:
        raise UnsupportedImageError(
            "镜像里没有找到 ext2/3/4 分区 (可能是 btrfs/xfs/f2fs 或纯安装器镜像), 暂不支持."
        )

    return LoadedImage(path=path, source_path=path, fmt=fmt, partitions=parts, rootfs=rootfs)


class UnsupportedImageError(Exception):
    pass
