"""apply: 把 ChangePlan 编译成 debugfs 脚本并执行, e2fsck 验证后写回原镜像.

实证结论 (debugfs 1.44.5 / 本机 tools/):
  - write 目标名不能含 "/" — 必须 cd 到父目录再写相对名; 已存在会报 already exists, 须先 rm
  - mkdir 支持绝对路径, 但父目录必须已存在 → 逐级生成
  - symlink <链接绝对路径> <目标>; 目标可以不存在 (悬空链接合法)
  - set_inode_field mode 需八进制且含类型位: 0100440 (裸 0440 会丢类型位 → e2fsck 报错)
  - 命令出错不中断脚本 (可容忍 rm/已存在 的报错)
  - debugfs/e2fsck 不支持分区偏移 → 必须切出分区到临时文件操作, 完成后写回原镜像
  - 流程: debugfs -w -f script → e2fsck -fy (修复 bitmap 计数) → e2fsck -fn (须 0)
"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field

from .plan import ChangePlan


@dataclass
class ApplyResult:
    ok: bool
    script: str = ""
    log: str = ""
    ck_final: int = -1
    warnings: list[str] = field(default_factory=list)


def _q(arg: str) -> str:
    """debugfs 参数含空格时加双引号 (实测 mkdir/cd/write/rm/symlink/sif 全支持)."""
    return f'"{arg}"' if " " in arg else arg


def _host_name(img_path: str) -> str:
    """镜像内路径 → host 临时文件名 (安全、无分隔符)."""
    return img_path.strip("/").replace("/", "__") or "root"


def _parent_chain(path: str) -> list[str]:
    """/a/b/c -> ['/a', '/a/b', '/a/b/c']"""
    parts = [p for p in path.strip("/").split("/") if p]
    out, cur = [], ""
    for p in parts:
        cur += "/" + p
        out.append(cur)
    return out


def build_debugfs_script(plan: ChangePlan, host_tmp: str,
                         existing: dict[str, bytes] | None = None,
                         existing_modes: dict[str, int] | None = None,
                         existing_dirs: set[str] | None = None,
                         write_files: bool = True):
    """生成 debugfs 脚本 + 宿主机文件映射.

    返回 (script_text, local_files: 镜像路径 -> 宿主机绝对路径).
    write_files=True 时把内容实际写入宿主机临时文件 (execute 阶段).
    """
    existing = existing or {}
    existing_modes = existing_modes or {}
    existing_dirs = existing_dirs or set()
    local: dict[str, str] = {}
    lines: list[str] = ["cd /"]

    # ---- 1. 目录: 展开父链, 去重, 按深度排序, 跳过已存在 ----
    want_dirs: set[str] = set(plan.dirs_mkdir)
    for p in list(plan.files_put) + list(plan.symlinks):
        parent = p.rsplit("/", 1)[0] or "/"
        for c in _parent_chain(parent):
            want_dirs.add(c)
    for p in plan.files_append:
        parent = p.rsplit("/", 1)[0] or "/"
        for c in _parent_chain(parent):
            want_dirs.add(c)
    expanded: set[str] = set()
    for d in want_dirs:
        for c in _parent_chain(d):
            expanded.add(c)
    for d in sorted(expanded, key=lambda x: (x.count("/"), x)):
        if d not in existing_dirs:
            lines.append(f"mkdir {_q(d)}")

    # ---- 1b. 删除 (禁用冲突配置: rm 旧文件) ----
    for path in sorted(set(plan.files_rm)):
        parent = path.rsplit("/", 1)[0] or "/"
        name = path.rsplit("/", 1)[-1]
        lines.append(f"cd {_q(parent)}")
        lines.append(f"rm {_q(name)}")

    # ---- 2. 符号链接 (symlink <绝对链接路径> <目标>) ----
    for link, target in sorted(plan.symlinks.items()):
        parent = link.rsplit("/", 1)[0]
        name = link.rsplit("/", 1)[-1]
        lines.append(f"cd {_q(parent)}")
        lines.append(f"rm {_q(name)}")         # 容忍不存在
        lines.append(f"symlink {_q(link)} {_q(target)}")
        local[link] = os.path.join(host_tmp, _host_name(link))

    # ---- 3. 文件: files_put (新建或覆盖) ----
    for path, content in sorted(plan.files_put.items()):
        parent = path.rsplit("/", 1)[0]
        name = path.rsplit("/", 1)[-1]
        hp = os.path.join(host_tmp, _host_name(path))
        local[path] = hp
        if write_files:
            os.makedirs(host_tmp, exist_ok=True)
            with open(hp, "wb") as f:
                f.write(content)
        lines.append(f"cd {_q(parent)}")
        lines.append(f"rm {_q(name)}")         # 覆盖场景
        lines.append(f"write {_q(hp)} {_q(name)}")
        mode = plan.chmod.get(path)
        if mode is not None:
            # set_inode_field mode 需含文件类型位且八进制字面量前导 0
            lines.append(f"set_inode_field {_q(name)} mode 0{0o100000 | mode:o}")

    # ---- 4. 追加文件 (须先读原内容拼接) ----
    for path, append_bytes in sorted(plan.files_append.items()):
        if path not in existing:
            raise ValueError(f"append 需要原文件内容, 但未提供 existing[{path!r}]")
        content = existing[path] + append_bytes
        if not existing[path].endswith(b"\n") and existing[path]:
            content = existing[path] + b"\n" + append_bytes
        parent = path.rsplit("/", 1)[0]
        name = path.rsplit("/", 1)[-1]
        hp = os.path.join(host_tmp, _host_name(path))
        local[path] = hp
        if write_files:
            os.makedirs(host_tmp, exist_ok=True)
            with open(hp, "wb") as f:
                f.write(content)
        lines.append(f"cd {_q(parent)}")
        lines.append(f"rm {_q(name)}")
        lines.append(f"write {_q(hp)} {_q(name)}")
        orig_mode = existing_modes.get(path)
        if orig_mode is not None:
            lines.append(
                f"set_inode_field {_q(name)} mode 0{0o100000 | orig_mode:o}")

    # ---- 5. 负载 (.ko / 固件): (镜像内相对路径, 本地源路径) ----
    for rel, src in plan.ko_payloads:
        img_path = "/" + rel.lstrip("/")
        parent = img_path.rsplit("/", 1)[0]
        name = img_path.rsplit("/", 1)[-1]
        local[img_path] = src          # 源文件已存在, 无需复制
        lines.append(f"cd {_q(parent)}")
        lines.append(f"rm {_q(name)}")
        lines.append(f"write {_q(src)} {_q(name)}")

    lines.append("cd /")
    return "\n".join(lines) + "\n", local


# ---------------- 执行 ----------------

def slice_partition(image_path: str, offset: int, size: int, dest: str,
                    tick=None):
    """从整盘镜像切出分区到 dest 文件. tick(done, total) 用于进度回调."""
    with open(image_path, "rb") as fi, open(dest, "wb") as fo:
        fi.seek(offset)
        remaining = size
        done = 0
        chunk = 32 * 1024 * 1024
        while remaining > 0:
            data = fi.read(min(chunk, remaining))
            if not data:
                raise IOError(f"镜像读取提前结束 (缺 {remaining} 字节)")
            fo.write(data)
            remaining -= len(data)
            done += len(data)
            if tick:
                tick(done, size)


def write_back(image_path: str, offset: int, src: str, tick=None) -> int:
    """把修改后的分区写回原镜像 —— **只写有差异的块**.

    原实现整分区无条件写回 (3.5GB)。但定制只改了几个文件, 绝大多数块没变,
    整写等于把 3.5GB 白白重写一遍 (SSD 还带来写放大)。
    现在按 4MB 粒度比对, 只回写不同的块 —— 典型可省 90%+ 的写入量。

    tick(done, total) 用于进度回调。返回实际写入字节数。
    """
    fsize = os.path.getsize(image_path)
    total = os.path.getsize(src)
    if offset + total > fsize:
        raise IOError("分区比镜像文件还大? 镜像可能已损坏")
    BLK = 4 * 1024 * 1024          # 比对/回写粒度 (越小越省写, 但调用更多)
    done = 0
    written = 0
    with open(src, "rb") as fi, open(image_path, "r+b") as fo:
        while True:
            new = fi.read(BLK)
            if not new:
                break
            fo.seek(offset + done)
            old = fo.read(len(new))
            if old != new:
                fo.seek(offset + done)
                fo.write(new)
                written += len(new)
            done += len(new)
            if tick:
                tick(done, total)
    return written


def _copy_sparse(src: str, dst: str, tick=None):
    """整盘复制 (按 32MB 块跳过全零块, 稀疏文件复制更快且落盘更省).

    tick(done, total) 用于进度回调。
    """
    BLK = 32 * 1024 * 1024
    zero = b"\x00" * BLK
    total = os.path.getsize(src)
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        done = 0
        while True:
            buf = fi.read(BLK)
            if not buf:
                break
            if buf == zero[:len(buf)]:
                fo.seek(len(buf), os.SEEK_CUR)     # 稀疏: 不写零块
            else:
                fo.write(buf)
            done += len(buf)
            if tick:
                tick(done, total)
        fo.truncate(total)


def _run_tools(work_img: str, script_path: str, tools_dir: str) -> tuple[str, int]:
    """执行 debugfs -w -f, 返回 (输出, 退出码). cwd 固定到 tools_dir (实证可靠)."""
    import subprocess
    exe = os.path.join(tools_dir, "debugfs.exe")
    if not os.path.exists(exe):
        exe = os.path.join(tools_dir, "debugfs")
    r = subprocess.run([exe, "-w", "-f", script_path, work_img],
                       capture_output=True, text=True, errors="replace",
                       cwd=tools_dir, timeout=300)
    return (r.stdout or "") + (r.stderr or ""), r.returncode


def attach_modules_meta(plan: ChangePlan, kver: str,
                        existing: dict[str, bytes]) -> None:
    """把 plan.modules_dep/alias 并入 files_append (或 files_put 若文件不存在).

    必须在 collect_existing / build_debugfs_script 之前调用.
    """
    if plan.modules_dep:
        path = f"/lib/modules/{kver}/modules.dep"
        payload = ("\n".join(plan.modules_dep) + "\n").encode()
        if path in existing:
            plan.files_append[path] = payload
        else:
            plan.files_put[path] = payload
    if plan.modules_alias:
        path = f"/lib/modules/{kver}/modules.alias"
        payload = ("\n".join(plan.modules_alias) + "\n").encode()
        if path in existing:
            plan.files_append[path] = payload
        else:
            plan.files_put[path] = payload


def collect_existing(vol, paths) -> tuple[dict[str, bytes], dict[str, int]]:
    """读出 plan 涉及的原文件内容与权限 (append/chmod 恢复用)."""
    existing: dict[str, bytes] = {}
    modes: dict[str, int] = {}
    for p in paths:
        try:
            node = vol.stat(p)
        except (FileNotFoundError, NotADirectoryError):
            continue
        if node.is_dir:
            continue
        existing[p] = vol.read_file(p)
        modes[p] = node.mode & 0o7777
    return existing, modes


def existing_dirs_of(vol, plan: ChangePlan) -> set[str]:
    """plan 涉及的父目录中已存在的集合."""
    want: set[str] = set(plan.dirs_mkdir)
    for p in list(plan.files_put) + list(plan.files_append) + list(plan.symlinks):
        parent = p.rsplit("/", 1)[0] or "/"
        parts = [x for x in parent.split("/") if x]
        cur = ""
        for x in parts:
            cur += "/" + x
            want.add(cur)
    for rel, _ in plan.ko_payloads:
        parent = ("/" + rel).rsplit("/", 1)[0]
        parts = [x for x in parent.split("/") if x]
        cur = ""
        for x in parts:
            cur += "/" + x
            want.add(cur)
    out = set()
    for d in want:
        if d == "/":
            out.add("/")
            continue
        try:
            if vol.isdir(d):
                out.add(d)
        except Exception:
            pass
    return out


def verify_slice(plan: ChangePlan, vol) -> list[str]:
    """写回前逐项读回校验 (debugfs 可能 rc=0 但没写成).

    vol: Ext4Volume (指向切片或写回后的镜像). 返回失败描述列表, 空 = 全部生效.
    """
    fails: list[str] = []

    for path, content in plan.files_put.items():
        try:
            got = vol.read_file(path)
        except (FileNotFoundError, NotADirectoryError, IsADirectoryError, OSError):
            fails.append(f"缺失: {path}")
            continue
        if got != content:
            fails.append(f"内容不符: {path}")
        want_mode = plan.chmod.get(path)
        if want_mode is not None:
            try:
                mode = vol.stat(path).mode & 0o7777
                if mode != want_mode:
                    fails.append(f"权限不符: {path} ({oct(mode)} != {oct(want_mode)})")
            except OSError:
                fails.append(f"权限不可读: {path}")

    for path, append in plan.files_append.items():
        try:
            got = vol.read_file(path)
        except (FileNotFoundError, IsADirectoryError, OSError):
            fails.append(f"缺失: {path}")
            continue
        for line in append.splitlines():
            if line and line not in got:
                fails.append(f"追加未生效: {path} (缺 {line[:40]!r})")
                break

    for path in plan.files_rm:
        try:
            if vol.exists(path):
                fails.append(f"应已删除但仍在: {path}")
        except OSError:
            pass

    for path in plan.dirs_mkdir:
        try:
            if not vol.isdir(path):
                fails.append(f"目录缺失: {path}")
        except OSError:
            fails.append(f"目录缺失: {path}")

    for link, target in plan.symlinks.items():
        try:
            got = vol.readlink(link)
        except (FileNotFoundError, OSError):
            fails.append(f"链接缺失: {link}")
            continue
        if got != target:
            fails.append(f"链接目标不符: {link} -> {got} (期望 {target})")

    for rel, src in plan.ko_payloads:
        img_path = "/" + rel.lstrip("/")
        try:
            got = vol.read_file(img_path)
        except (FileNotFoundError, IsADirectoryError, OSError):
            fails.append(f"负载缺失: {img_path}")
            continue
        with open(src, "rb") as f:
            want = f.read()
        if got != want:
            fails.append(f"负载内容不符: {img_path}")

    return fails


def execute(image_path: str, rootfs_offset: int, rootfs_size: int,
            plan: ChangePlan, tools_dir: str,
            work_dir: str, progress=None, out_path: str | None = None,
            backup: bool = False) -> ApplyResult:
    """切片 → debugfs 写入 → e2fsck 修复+验证 → 写回镜像.

    out_path: 输出镜像路径。
        - None  → 就地修改 image_path (旧行为)
        - 有值   → 先整盘复制到 out_path, 改副本; image_path 留给源文件不动
    backup: 就地模式下, 改之前把原镜像另存为 <名>.bak-<时间戳>。
    """
    from .ext4read import Ext4Volume

    def log(msg):
        if progress:
            progress(msg)

    def pct(label):
        """按 5% 粒度回报进度 (避免刷屏)."""
        state = {"last": -5}

        def _t(done, total):
            if not total:
                return
            p = int(done * 100 // total)
            if p >= state["last"] + 5 or done >= total:
                state["last"] = p
                log("%s %d%%" % (label, p))
        return _t

    # ---- 输出位置: 可另存到别处, 保护源镜像 ----
    src_path = image_path
    if out_path:
        out_abs = os.path.abspath(out_path)
        if out_abs == os.path.abspath(src_path):
            log("输出路径与源镜像相同, 将就地修改")
        else:
            os.makedirs(os.path.dirname(out_abs) or ".", exist_ok=True)
            log(f"复制源镜像 → {out_abs} "
                f"(约 {os.path.getsize(src_path) / 1024 / 1024:.0f} MB, 源镜像保持不动)")
            _copy_sparse(src_path, out_abs, tick=pct("复制源镜像"))
            image_path = out_abs
    elif backup:
        import time as _t
        bak = f"{src_path}.bak-{_t.strftime('%Y%m%d%H%M%S')}"
        log(f"就地模式: 先备份原镜像 → {bak}")
        _copy_sparse(src_path, bak, tick=pct("备份原镜像"))

    os.makedirs(work_dir, exist_ok=True)
    work = os.path.join(work_dir, "rootfs.work.img")
    script_path = os.path.join(work_dir, "customize.dbgscript")
    host_tmp = os.path.join(work_dir, "files")

    log(f"切片分区 (offset={rootfs_offset}, size={rootfs_size}) → {work}")
    slice_partition(image_path, rootfs_offset, rootfs_size, work,
                    tick=pct("切片分区"))

    vol = Ext4Volume(work)
    try:
        # modules.dep/alias 并入 (需要 kver: 从 payload 路径推导)
        kver = ""
        for rel, _ in plan.ko_payloads:
            parts = rel.split("/")
            if len(parts) >= 3 and parts[0] == "lib" and parts[1] == "modules":
                kver = parts[2]
                break
        if (plan.modules_dep or plan.modules_alias):
            if not kver:
                return ApplyResult(ok=False,
                                   warnings=["modules 元数据需要 kver, 但无法从负载推导"])
            probe = Ext4Volume(work)
            try:
                pre_existing: dict[str, bytes] = {}
                for mp in (f"/lib/modules/{kver}/modules.dep",
                           f"/lib/modules/{kver}/modules.alias"):
                    try:
                        pre_existing[mp] = probe.read_file(mp)
                    except (FileNotFoundError, IsADirectoryError, OSError):
                        pass
            finally:
                probe.close()
            attach_modules_meta(plan, kver, pre_existing)
        # 收集 existing: append 的目标 + chmod 相关
        need = set(plan.files_append)
        existing, modes = collect_existing(vol, need)
        # files_put 目标若已存在, 记录原 mode 供参考 (覆盖后用 plan.chmod)
        edirs = existing_dirs_of(vol, plan)
    finally:
        vol.close()

    script, local = build_debugfs_script(plan, host_tmp,
                                         existing=existing,
                                         existing_modes=modes,
                                         existing_dirs=edirs)
    with open(script_path, "w", encoding="utf-8") as f:
        f.write(script)
    log(f"生成 debugfs 脚本: {len(script.splitlines())} 行 → {script_path}")

    log("执行 debugfs -w ...")
    out, rc = _run_tools(work, script_path, tools_dir)
    log(out.strip()[-2000:] if out.strip() else "(debugfs 无输出)")

    log("e2fsck -fy 修复元数据计数 ...")
    out_ck, rc_ck = _run_fsck(work, tools_dir, fix=True)
    if rc_ck > 1:
        return ApplyResult(ok=False, script=script, log=out + out_ck,
                           ck_final=rc_ck,
                           warnings=["e2fsck -fy 报告无法自动修复的错误"])
    log("e2fsck -fn 最终验证 ...")
    out_final, rc_final = _run_fsck(work, tools_dir, fix=False)
    if rc_final != 0:
        vol.close()
        return ApplyResult(ok=False, script=script,
                           log=out + out_ck + out_final,
                           ck_final=rc_final,
                           warnings=["最终 e2fsck 验证未通过, 原镜像未被修改"])
    # 写回前逐项读回 (debugfs 出错时 rc 仍可能为 0 — 静默失败防护)
    vol_ro = Ext4Volume(work)
    try:
        fails = verify_slice(plan, vol_ro)
    finally:
        vol_ro.close()
    vol.close()
    if fails:
        return ApplyResult(ok=False, script=script,
                           log=out + out_ck + out_final,
                           ck_final=rc_final,
                           warnings=["变更未完全生效, 原镜像未被修改: " + "; ".join(fails)])
    log("变更逐项读回校验通过 ✓")
    log("写回原镜像 (只写有差异的块) ...")
    _part_sz = os.path.getsize(work)
    _n = write_back(image_path, rootfs_offset, work, tick=pct("写回镜像"))
    if _part_sz:
        log("写回完成: 实际写入 %.1f MB / 分区 %.1f MB (省 %.0f%%)" % (
            _n / 1048576, _part_sz / 1048576,
            (1 - _n / _part_sz) * 100))
    try:
        os.remove(work)
    except OSError:
        pass
    log("完成 ✓")
    return ApplyResult(ok=True, script=script,
                       log=out + out_ck + out_final, ck_final=0)


def _run_fsck(work_img: str, tools_dir: str, fix: bool) -> tuple[str, int]:
    import subprocess
    exe = os.path.join(tools_dir, "e2fsck.exe")
    if not os.path.exists(exe):
        exe = os.path.join(tools_dir, "e2fsck")
    args = [exe, "-fy" if fix else "-fn", work_img]
    r = subprocess.run(args, capture_output=True, text=True, errors="replace",
                       cwd=tools_dir, timeout=600)
    # e2fsck: 0=干净, 1=已修复(-fy 时视为成功), >=2 有未修复错误
    return (r.stdout or "") + (r.stderr or ""), r.returncode
