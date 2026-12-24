"""ext4 只读解析器 (纯 Python, 无外部依赖).

支持: extent 树 / htree 目录索引 / 64bit GDT / flex_bg / 间接块 /
符号链接(快速+慢速) / 大端? 不, 仅小端 (ext4 规范如此).
用于读取 Linux 镜像内的文件, 写操作走 debugfs (见 imgtool/debugfsops).
"""
from __future__ import annotations

import os
import struct
from dataclasses import dataclass
from typing import Iterator, Optional

MAGIC = 0xEF53

# incompat 特性位
INCOMPAT_COMPRESSION = 0x0001
INCOMPAT_FILETYPE = 0x0002
INCOMPAT_JOURNAL_DEV = 0x0008
INCOMPAT_META_BG = 0x0010
INCOMPAT_EXTENTS = 0x0040
INCOMPAT_64BIT = 0x0080
INCOMPAT_MMP = 0x0100
INCOMPAT_FLEX_BG = 0x0200
INCOMPAT_INLINE_DATA = 0x8000
INCOMPAT_ENCRYPT = 0x10000
INCOMPAT_CASEFOLD = 0x20000

# i_flags
EXT4_INDEX_FL = 0x00001000
EXT4_EXTENTS_FL = 0x00080000
EXT4_INLINE_DATA_FL = 0x10000000
EXT4_ENCRYPT_FL = 0x00000800

# 文件类型 (FILETYPE 特性)
FT_UNKNOWN, FT_REG, FT_DIR, FT_CHR, FT_BLK, FT_FIFO, FT_SOCK, FT_LNK = range(8)

S_IFMT = 0o170000
S_IFDIR = 0o040000
S_IFREG = 0o100000
S_IFLNK = 0o120000

EXT_MAGIC = 0xF30A

_MAX_SYMLINK = 40
_MAX_HTREE_DEPTH = 4


class CorruptImageError(Exception):
    """镜像结构损坏或不支持的特性."""


@dataclass
class Inode:
    ino: int
    mode: int
    size: int
    flags: int
    links: int
    blocks: int
    raw: bytes            # 128 字节基础 inode
    inode_size: int

    @property
    def is_dir(self) -> bool:
        return (self.mode & S_IFMT) == S_IFDIR

    @property
    def is_reg(self) -> bool:
        return (self.mode & S_IFMT) == S_IFREG

    @property
    def is_lnk(self) -> bool:
        return (self.mode & S_IFMT) == S_IFLNK


@dataclass
class DirEntry:
    ino: int
    name: str
    ftype: int


def _fail(msg):
    raise CorruptImageError(msg)


class Ext4Volume:
    def __init__(self, src, offset: int = 0):
        """src: 文件路径或已打开的二进制文件; offset: 文件系统在文件内的字节偏移."""
        self._own = False
        if isinstance(src, (str, os.PathLike)):
            self._f = open(src, "rb")
            self._own = True
        else:
            self._f = src
        self._base = offset
        self._cache: dict[int, bytes] = {}
        self._read_super()
        self._inode_cache: dict[int, Inode] = {}

    # ---------------- 基础 IO ----------------
    def close(self):
        if self._own:
            self._f.close()
            self._own = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _pread(self, off: int, n: int) -> bytes:
        self._f.seek(self._base + off)
        data = self._f.read(n)
        if len(data) != n:
            _fail(f"short read @0x{off:x} want {n} got {len(data)}")
        return data

    @property
    def free_bytes(self) -> int:
        """根分区可用空间 (含 root 保留块; root 身份可全部使用)."""
        return getattr(self, "free_blocks", 0) * self.block_size

    def _block(self, blk: int) -> bytes:
        if blk in self._cache:
            return self._cache[blk]
        data = self._pread(blk * self.block_size, self.block_size)
        if len(self._cache) > 4096:
            self._cache.clear()
        self._cache[blk] = data
        return data

    # ---------------- 超级块 ----------------
    def _read_super(self):
        sb = self._pread(1024, 1024)
        magic = struct.unpack_from("<H", sb, 56)[0]
        if magic != MAGIC:
            _fail(f"不是 ext 文件系统 (magic=0x{magic:04x})")
        log_bs = struct.unpack_from("<I", sb, 24)[0]
        if log_bs > 6:
            _fail(f"非法 block size log={log_bs}")
        self.block_size = 1024 << log_bs
        self.inodes_per_group = struct.unpack_from("<I", sb, 40)[0]
        self.blocks_per_group = struct.unpack_from("<I", sb, 32)[0]
        self.first_data_block = struct.unpack_from("<I", sb, 20)[0]
        self.rev = struct.unpack_from("<I", sb, 76)[0]
        self.inode_size = struct.unpack_from("<H", sb, 88)[0] if self.rev >= 1 else 128
        if self.inode_size < 128 or self.inode_size > self.block_size or (self.inode_size & (self.inode_size - 1)):
            _fail(f"非法 inode size {self.inode_size}")
        # 空闲块 (64bit: lo@12 + hi@0x158) — 用于注入前的空间检查
        self.free_blocks = struct.unpack_from("<I", sb, 12)[0]
        self.free_blocks += struct.unpack_from("<I", sb, 0x158)[0] << 32
        self.compat = struct.unpack_from("<I", sb, 92)[0]
        self.incompat = struct.unpack_from("<I", sb, 96)[0]
        self.ro_compat = struct.unpack_from("<I", sb, 100)[0]

        unsupported = self.incompat & (INCOMPAT_COMPRESSION | INCOMPAT_JOURNAL_DEV | INCOMPAT_MMP)
        if unsupported:
            _fail(f"不支持的 incompat 特性: 0x{unsupported:x}")

        self.has_64bit = bool(self.incompat & INCOMPAT_64BIT)
        self.has_filetype = bool(self.incompat & INCOMPAT_FILETYPE)
        self.blocks_count = struct.unpack_from("<I", sb, 4)[0]
        if self.has_64bit:
            self.desc_size = struct.unpack_from("<H", sb, 254)[0]
            if self.desc_size < 64:
                _fail(f"64bit 文件系统 desc_size 非法: {self.desc_size}")
            self.blocks_count |= struct.unpack_from("<I", sb, 0x150)[0] << 32
        else:
            self.desc_size = 32

        # group descriptor 表: 紧跟超级块所在块之后
        gdt_block = (1024 // self.block_size) + 1 if self.block_size > 1024 else self.first_data_block + 1
        if self.block_size == 1024:
            gdt_block = self.first_data_block + 1  # = 2
        self._gdt_off = gdt_block * self.block_size

        n_groups = (self.blocks_count - self.first_data_block + self.blocks_per_group - 1) // self.blocks_per_group
        if n_groups <= 0 or n_groups > 1 << 24:
            _fail(f"非法 group 数 {n_groups}")
        self.n_groups = n_groups

    def _group_inode_table(self, group: int) -> int:
        if group >= self.n_groups:
            _fail(f"group {group} 越界 (共 {self.n_groups})")
        off = self._gdt_off + group * self.desc_size
        desc = self._pread(off, self.desc_size)
        lo = struct.unpack_from("<I", desc, 8)[0]
        if self.has_64bit:
            hi = struct.unpack_from("<I", desc, 40)[0]
            return lo | (hi << 32)
        return lo

    # ---------------- inode ----------------
    def inode(self, ino: int) -> Inode:
        if ino <= 0:
            _fail(f"非法 inode 号 {ino}")
        if ino in self._inode_cache:
            return self._inode_cache[ino]
        idx = (ino - 1) % self.inodes_per_group
        group = (ino - 1) // self.inodes_per_group
        itable = self._group_inode_table(group)
        off = itable * self.block_size + idx * self.inode_size
        raw = self._pread(off, self.inode_size)
        mode, = struct.unpack_from("<H", raw, 0)
        size_lo, = struct.unpack_from("<I", raw, 4)
        links, = struct.unpack_from("<H", raw, 26)
        blocks_lo, = struct.unpack_from("<I", raw, 28)
        flags, = struct.unpack_from("<I", raw, 32)
        if self.ro_compat & 0x2:  # LARGE_FILE
            size_hi, = struct.unpack_from("<I", raw, 108)
        else:
            size_hi = 0
        size = size_lo | (size_hi << 32)
        node = Inode(ino=ino, mode=mode, size=size, flags=flags, links=links,
                     blocks=blocks_lo, raw=raw, inode_size=self.inode_size)
        self._inode_cache[ino] = node
        if flags & EXT4_INLINE_DATA_FL:
            pass  # 读取时按需报错
        return node

    # ---------------- 块映射 ----------------
    def _extent_map(self, node: Inode) -> dict[int, tuple[int, int, bool]]:
        """返回 {logical_block: (physical_block, length, unwritten)}"""
        ib = node.raw[40:100]
        out: dict[int, tuple[int, int, bool]] = {}

        def walk(buf: bytes, depth: int, level: int):
            magic, entries, _mx, _dg = struct.unpack_from("<HHHH", buf, 0)
            if magic != EXT_MAGIC:
                _fail(f"extent header magic=0x{magic:04x} (ino {node.ino})")
            if entries > 500:
                _fail(f"extent entries 异常 {entries}")
            for i in range(entries):
                eoff = 12 + i * 12
                if depth > 0:
                    # ext4_extent_index: ei_block(4) ei_leaf_lo(4) ei_leaf_hi(2) ei_unused(2)
                    eblock, leaf_lo, leaf_hi, _unused = struct.unpack_from("<IIHH", buf, eoff)
                    phys = leaf_lo | (leaf_hi << 32)
                    if level + 1 > _MAX_HTREE_DEPTH:
                        _fail("extent 树过深")
                    walk(self._block(phys), depth - 1, level + 1)
                else:
                    eblock, ee_len, start_hi, start_lo = struct.unpack_from("<IHHI", buf, eoff)
                    phys = start_lo | (start_hi << 32)
                    unwritten = ee_len > 32768
                    ln = ee_len - 32768 if unwritten else ee_len
                    if ln == 0:
                        _fail(f"extent 长度为0 (ino {node.ino})")
                    out[eblock] = (phys, ln, unwritten)

        root_depth = struct.unpack_from("<H", ib, 6)[0]
        walk(ib, root_depth, 0)
        return out

    def _indirect_map(self, node: Inode) -> dict[int, tuple[int, int, bool]]:
        """老式间接块映射: i_block[0..11] 直接, [12..14] 一/二/三级间接"""
        ptrs = struct.unpack_from("<15I", node.raw, 40)
        bsz = self.block_size
        per = bsz // 4
        out: dict[int, tuple[int, int, bool]] = {}

        def add_ptr(logical: int, phys: int):
            if phys:
                out[logical] = (phys, 1, False)

        def walk_indirect(phys: int, depth: int, logical_base: int):
            if not phys:
                return
            raw = self._block(phys)
            vals = struct.unpack_from(f"<{per}I", raw, 0)
            for i, v in enumerate(vals):
                if not v:
                    continue
                if depth == 0:
                    add_ptr(logical_base + i, v)
                else:
                    walk_indirect(v, depth - 1, logical_base + i * (per ** depth))

        for i in range(12):
            add_ptr(i, ptrs[i])
        if ptrs[12]:
            walk_indirect(ptrs[12], 0, 12)
        if ptrs[13]:
            walk_indirect(ptrs[13], 1, 12 + per)
        if ptrs[14]:
            walk_indirect(ptrs[14], 2, 12 + per + per * per)
        return out

    def _block_map(self, node: Inode) -> dict[int, tuple[int, int, bool]]:
        if node.flags & EXT4_EXTENTS_FL:
            return self._extent_map(node)
        ib = node.raw[40:100]
        if struct.unpack_from("<H", ib, 0)[0] == EXT_MAGIC:
            return self._extent_map(node)
        return self._indirect_map(node)

    # ---------------- 文件读取 ----------------
    def _read_inode_range(self, node: Inode, start: int, length: int) -> bytes:
        if length <= 0:
            return b""
        if node.flags & EXT4_INLINE_DATA_FL:
            _fail(f"inode {node.ino} 使用 inline_data (不支持)")
        if node.flags & EXT4_ENCRYPT_FL:
            _fail(f"inode {node.ino} 被加密 (不支持)")
        bmap = self._block_map(node)
        bsz = self.block_size
        out = bytearray()
        pos = start
        end = start + length
        while pos < end:
            lblk = pos // bsz
            within = pos % bsz
            n = min(bsz - within, end - pos)
            phys_blk, _ln, unwritten = self._extent_lookup(bmap, lblk)
            if phys_blk is None or unwritten:
                out += b"\x00" * n          # 稀疏洞 / 未初始化块
            else:
                out += self._block(phys_blk)[within:within + n]
            pos += n
        return bytes(out)

    def _extent_lookup(self, bmap: dict[int, tuple[int, int, bool]], lblk: int) -> tuple[Optional[int], int, bool]:
        """map 键是 extent 起始逻辑块; 返回覆盖 lblk 的 (物理块, 剩余长度, unwritten)."""
        if lblk in bmap:
            phys, ln, unw = bmap[lblk]
            return phys, ln, unw
        best = None
        for k in bmap:
            if k <= lblk and (best is None or k > best):
                best = k
        if best is None:
            return None, 0, False
        phys, ln, unw = bmap[best]
        if lblk < best + ln:
            return phys + (lblk - best), ln - (lblk - best), unw
        return None, 0, False

    def read_inode(self, node: Inode, size: Optional[int] = None) -> bytes:
        if not node.is_reg and not node.is_lnk:
            raise IsADirectoryError(f"inode {node.ino} 不是普通文件")
        total = node.size if size is None else size
        return self._read_inode_range(node, 0, total)

    def read_file(self, path: str) -> bytes:
        node = self._resolve(path, follow=True)
        if node.is_dir:
            raise IsADirectoryError(path)
        return self.read_inode(node)

    def readlink(self, path: str) -> str:
        node = self._resolve(path, follow=False)
        if not node.is_lnk:
            raise OSError(f"{path} 不是符号链接")
        return self._readlink_target(node).decode("utf-8", "surrogateescape")

    def _readlink_target(self, node: Inode) -> bytes:
        if node.blocks == 0 and node.size < self.block_size:
            return node.raw[40:40 + node.size]
        return self.read_inode(node, node.size)

    # ---------------- 目录 ----------------
    def _parse_dirents_block(self, buf: bytes) -> list[DirEntry]:
        entries: list[DirEntry] = []
        pos = 0
        bsz = len(buf)
        while pos < bsz:
            ino, rec_len = struct.unpack_from("<IH", buf, pos)
            if rec_len < 8 or rec_len % 4 or pos + rec_len > bsz:
                _fail(f"非法 rec_len {rec_len} @块内 {pos}")
            if self.has_filetype:
                name_len = buf[pos + 6]
                ftype = buf[pos + 7]
            else:
                name_len, = struct.unpack_from("<H", buf, pos + 6)
                ftype = FT_UNKNOWN
            if name_len > 255 or 8 + name_len > rec_len:
                _fail(f"非法 name_len {name_len} @块内 {pos}")
            if ino and name_len:
                name = buf[pos + 8:pos + 8 + name_len].decode("utf-8", "surrogateescape")
                entries.append(DirEntry(ino=ino, name=name, ftype=ftype))
            pos += rec_len
        return entries

    def _dir_blocks(self, node: Inode) -> list[Optional[int]]:
        """按逻辑顺序返回目录数据物理块 (None=洞)."""
        bmap = self._block_map(node)
        n = (node.size + self.block_size - 1) // self.block_size
        out = []
        for lblk in range(n):
            hit = self._extent_lookup(bmap, lblk)
            out.append(None if hit[0] is None else hit[0])
        return out

    def iter_dir(self, node: Inode) -> Iterator[DirEntry]:
        if not node.is_dir:
            raise NotADirectoryError(f"inode {node.ino} 不是目录")
        if node.flags & EXT4_INLINE_DATA_FL:
            _fail(f"目录 inode {node.ino} 使用 inline_data (不支持)")
        blocks = self._dir_blocks(node)
        if node.flags & EXT4_INDEX_FL:
            yield from self._iter_htree(node, blocks)
        else:
            for phys in blocks:
                if phys is None:
                    continue
                yield from self._parse_dirents_block(self._block(phys))

    def _iter_htree(self, node: Inode, blocks: list[Optional[int]]) -> Iterator[DirEntry]:
        if not blocks or blocks[0] is None:
            return
        root = self._block(blocks[0])
        # 先走 . 和 .. 找到 dx_root_info
        pos = 0
        for _ in range(2):
            ino, rec_len = struct.unpack_from("<IH", root, pos)
            name_len = root[pos + 6]
            if ino == 0 or name_len not in (1, 2):
                # 与线性解析兜底互换
                break
            pos += rec_len
        else:
            if pos + 8 > self.block_size or struct.unpack_from("<I", root, pos)[0] != 0:
                yield from self._linear_fallback(node, blocks)
                return
            limit, count = struct.unpack_from("<HH", root, pos + 8)
            if not (1 <= count <= limit <= (self.block_size - pos - 8) // 8 + 1):
                yield from self._linear_fallback(node, blocks)
                return
            seen = set()
            for i in range(count):
                blk = struct.unpack_from("<I", root, pos + 12 + i * 8)[0]
                if not blk or blk in seen or blk >= self.blocks_count:
                    continue
                seen.add(blk)
                yield from self._htree_child(blk, depth=1)
            return
        yield from self._linear_fallback(node, blocks)

    def _linear_fallback(self, node: Inode, blocks: list[Optional[int]]) -> Iterator[DirEntry]:
        for phys in blocks:
            if phys is None:
                continue
            yield from self._parse_dirents_block(self._block(phys))

    def _htree_child(self, blk: int, depth: int) -> Iterator[DirEntry]:
        if depth > _MAX_HTREE_DEPTH:
            _fail("htree 过深")
        buf = self._block(blk)
        # 尝试按叶子解析: rec_len 链必须铺满整块, 且至少一个有效条目
        try:
            entries = self._parse_dirents_block(buf)
        except CorruptImageError:
            entries = None
        if entries is not None:
            # 链是否铺满由 _parse_dirents_block 保证 (pos+rec_len<=bsz 且终止于 pos==bsz)
            # 内部 dx_node 的 fake dirent 会解析成 0 个有效条目 → 视为内部节点
            real = [e for e in entries if e.name not in (".", "..")]
            if real:
                yield from entries
                return
        # 按内部节点解析: 在候选偏移找 countlimit
        for cand in (12, 8, 0):
            if cand + 8 > self.block_size:
                continue
            limit, count = struct.unpack_from("<HH", buf, cand)
            if not (1 <= count <= limit <= (self.block_size - cand) // 8 + 1):
                continue
            seen = set()
            ok = True
            ptrs = []
            for i in range(count):
                p = struct.unpack_from("<I", buf, cand + 4 + i * 8)[0]
                if not p or p >= self.blocks_count or p in seen:
                    ok = False
                    break
                seen.add(p)
                ptrs.append(p)
            if not ok:
                continue
            for p in ptrs:
                yield from self._htree_child(p, depth + 1)
            return
        _fail(f"htree 块 {blk} 无法解析")

    def listdir(self, path: str) -> list[str]:
        node = self._resolve(path, follow=True)
        if not node.is_dir:
            raise NotADirectoryError(path)
        return [e.name for e in self.iter_dir(node) if e.name not in (".", "..")]

    def isdir(self, path: str) -> bool:
        try:
            node = self._resolve(path, follow=True)
        except FileNotFoundError:
            return False
        return node.is_dir

    def exists(self, path: str) -> bool:
        try:
            self._resolve(path, follow=True)
            return True
        except FileNotFoundError:
            return False

    def stat(self, path: str) -> Inode:
        return self._resolve(path, follow=True)

    # ---------------- 路径解析 ----------------
    def _lookup(self, dir_node: Inode, name: str) -> Inode:
        for e in self.iter_dir(dir_node):
            if e.name == name:
                return self.inode(e.ino)
        raise FileNotFoundError(name)

    def _resolve(self, path: str, follow: bool = True) -> Inode:
        if not path.startswith("/"):
            path = "/" + path
        parts = [p for p in path.split("/") if p]
        stack = [self.inode(2)]          # 目录栈, 栈顶=当前目录
        queue = list(parts)
        hops = 0
        while True:
            if not queue:
                return stack[-1]
            name = queue.pop(0)
            if name == ".":
                continue
            if name == "..":
                if len(stack) > 1:
                    stack.pop()
                continue
            cur = stack[-1]
            if not cur.is_dir:
                raise NotADirectoryError("/".join(parts))
            try:
                child = self._lookup(cur, name)
            except FileNotFoundError:
                raise FileNotFoundError("/" + "/".join(parts)) from None
            is_last = not queue
            if child.is_lnk and (follow or not is_last):
                hops += 1
                if hops > _MAX_SYMLINK:
                    raise OSError(40, "Too many levels of symbolic links: " + path)
                target = self._readlink_target(child).decode("utf-8", "surrogateescape")
                tparts = [p for p in target.split("/") if p]
                if target.startswith("/"):
                    stack = [self.inode(2)]
                queue = tparts + queue
                continue
            if not is_last and not child.is_dir:
                raise NotADirectoryError("/" + "/".join(parts))
            stack.append(child)
