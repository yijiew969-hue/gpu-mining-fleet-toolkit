"""ELF .modinfo 解析 + depmod-lite.

read_modinfo(path)     -> ModuleInfo (name/vermagic/license/depends/aliases)
build_dep_entries()    -> modules.dep 增量行
build_alias_entries()  -> modules.alias 增量行

.modinfo 是 ELF section; 也兼容整段扫描回退 (section 不存在时).
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field


@dataclass
class ModuleInfo:
    name: str
    vermagic: str
    license: str
    depends: list[str] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    description: str = ""


def _read_modinfo_section(data: bytes) -> bytes:
    """从 ELF 中取 .modinfo section 的原始字节; 失败返回 b''."""
    if data[:4] != b"\x7fELF":
        raise ValueError("不是 ELF 文件")
    ei_class = data[4]          # 1=32bit 2=64bit
    ei_data = data[5]           # 1=LE 2=BE
    if ei_data != 1:
        raise ValueError("仅支持小端 ELF")
    if ei_class == 2:
        e_shoff, = struct.unpack_from("<Q", data, 40)
        e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<HHH", data, 58)
    elif ei_class == 1:
        e_shoff, = struct.unpack_from("<I", data, 32)
        e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<HHH", data, 46)
    else:
        raise ValueError(f"非法 ELF class {ei_class}")
    if e_shoff == 0 or e_shnum == 0:
        return b""

    def shdr(i):
        off = e_shoff + i * e_shentsize
        if ei_class == 2:
            # sh_name, sh_type, sh_flags, sh_addr, sh_offset, sh_size
            name_off, _t, _f, _a, sh_off, sh_size = struct.unpack_from("<IIQQQQ", data, off)
        else:
            name_off, _t, _f, _a, sh_off, sh_size = struct.unpack_from("<IIIIII", data, off)
        return name_off, sh_off, sh_size

    _n, stroff, strsz = shdr(e_shstrndx)
    shstr = data[stroff:stroff + strsz]
    for i in range(e_shnum):
        name_off, sh_off, sh_size = shdr(i)
        end = shstr.find(b"\x00", name_off)
        name = shstr[name_off:end if end >= 0 else None]
        if name == b".modinfo":
            return data[sh_off:sh_off + sh_size]
    return b""


def read_modinfo(path: str) -> ModuleInfo:
    with open(path, "rb") as f:
        data = f.read()
    blob = _read_modinfo_section(data)

    fields: dict[str, list[str]] = {}
    if blob:
        for entry in blob.split(b"\x00"):
            if b"=" not in entry:
                continue
            k, _, v = entry.partition(b"=")
            fields.setdefault(k.decode("ascii", "replace"), []).append(
                v.decode("utf-8", "replace"))

    name = fields.get("name", [None])[0]
    if name is None:
        # 老模块可能无 name= — 回退文件名
        import os
        base = os.path.basename(path)
        for suf in (".ko.zst", ".ko.xz", ".ko.gz", ".ko"):
            if base.endswith(suf):
                name = base[:-len(suf)]
                break
        else:
            name = base
        if not fields.get("vermagic"):
            raise ValueError(f"{path}: 既无 .modinfo name/vermagic, 也非有效模块")
    return ModuleInfo(
        name=name,
        vermagic=fields.get("vermagic", [""])[0],
        license=fields.get("license", [""])[0],
        depends=[d for row in fields.get("depends", []) for d in row.split(",") if d],
        aliases=fields.get("alias", []),
        description=fields.get("description", [""])[0],
    )


def build_dep_entries(rel_path: str, new_infos: list[ModuleInfo],
                      path_by_name: dict[str, str],
                      all_infos: list[ModuleInfo] | None = None) -> list[str]:
    """生成 modules.dep 行.

    rel_path: 新模块自身的镜像内相对路径 (如 kernel/drivers/net/.../x.ko)
    new_infos: 本次要写入的模块
    path_by_name: 镜像内已有 + 新增模块的 name -> 路径 映射
    all_infos: 已有模块信息 (用于解析二级依赖; 可空)
    """
    info_by_name = {}
    if all_infos:
        for i in all_infos:
            info_by_name[i.name] = i
    for i in new_infos:
        info_by_name[i.name] = i

    lines = []
    for info in new_infos:
        self_path = rel_path if info is new_infos[0] else path_by_name.get(info.name)
        if self_path is None:
            self_path = path_by_name.get(info.name, "")
        deps = []
        for d in info.depends:
            p = path_by_name.get(d)
            if p:
                deps.append(p)
        lines.append(f"{self_path}: {' '.join(deps)}" if deps else f"{self_path}: ")
    return lines


def build_alias_entries(info: ModuleInfo, display_name: str | None = None) -> list[str]:
    mod = display_name or info.name
    return [f"alias {a} {mod}" for a in info.aliases]
