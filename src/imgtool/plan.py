"""变更计划: 把用户意图 (加账户 / 开 SSH / 加驱动) 编译成文件级变更清单.

纯函数、无 IO — 所有需要的既有文件内容由调用方读出后传入 files dict,
便于单测, 执行 (debugfs 写入) 由 imgtool.apply 负责.
"""
from __future__ import annotations

import re
import secrets
import string
import time
from dataclasses import dataclass, field

from .crypt import sha512_crypt
from .inspect import SystemInfo, parse_passwd
from .kmod import ModuleInfo, build_alias_entries, read_modinfo

_USERNAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")


@dataclass
class ChangePlan:
    dirs_mkdir: list[str] = field(default_factory=list)
    files_put: dict[str, bytes] = field(default_factory=dict)       # 覆盖/新建
    files_append: dict[str, bytes] = field(default_factory=dict)    # 追加
    files_rm: list[str] = field(default_factory=list)               # 删除
    symlinks: dict[str, str] = field(default_factory=dict)          # path -> target
    chmod: dict[str, int] = field(default_factory=dict)             # path -> mode
    modules_dep: list[str] = field(default_factory=list)
    modules_alias: list[str] = field(default_factory=list)
    ko_payloads: list[tuple[str, str]] = field(default_factory=list)  # (镜像内相对路径, 本地路径)
    warnings: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.dirs_mkdir or self.files_put or self.files_append
                    or self.files_rm or self.symlinks or self.ko_payloads
                    or self.modules_dep)

    def merge(self, other: "ChangePlan") -> "ChangePlan":
        self.dirs_mkdir += [d for d in other.dirs_mkdir if d not in self.dirs_mkdir]
        self.files_put.update(other.files_put)
        self.files_append.update(other.files_append)
        self.files_rm += [x for x in other.files_rm if x not in self.files_rm]
        self.symlinks.update(other.symlinks)
        self.chmod.update(other.chmod)
        self.modules_dep += other.modules_dep
        self.modules_alias += other.modules_alias
        self.ko_payloads += other.ko_payloads
        self.warnings += other.warnings
        self.skipped += other.skipped
        return self


def _today_shadow_days() -> int:
    return int(time.time() // 86400)


def _gen_salt(n: int = 16) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(n))


_HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?$")


def validate_hostname(name: str) -> str:
    """RFC1123 主机名: 字母/数字/连字符, 首尾字母数字, ≤63. 非法 → ValueError."""
    n = (name or "").strip()
    if not n:
        raise ValueError("设备名称 (主机名) 不能为空")
    if len(n) > 63:
        raise ValueError(f"设备名称过长 (>{63}): {len(n)} 字符")
    if not _HOST_RE.match(n):
        raise ValueError(
            f"设备名称不合法: {n!r} (只允许字母/数字/连字符, 且不能以连字符开头/结尾)")
    return n


def build_hostname_plan(info: SystemInfo, hostname: str, *,
                        files: dict[str, bytes]) -> ChangePlan:
    """自定义设备名称 (主机名): /etc/hostname + /etc/hosts + OpenWrt UCI.

    主机名是挖矿软件常见的上报名来源 ($(hostname)).
    """
    name = validate_hostname(hostname)
    plan = ChangePlan()
    plan.files_put["/etc/hostname"] = (name + "\n").encode()

    # OpenWrt: 主机名由 procd/UCI 管, /etc/config/system 是权威
    if info.distro_id == "openwrt":
        text = files.get("/etc/config/system", b"").decode("utf-8", "replace")
        if re.search(r"option hostname '", text):
            text = re.sub(r"(option hostname ')[^']*(')",
                          lambda m: m.group(1) + name + m.group(2),
                          text, count=1)
        elif re.search(r"^config system\s*$", text, re.M):
            text = re.sub(r"^(config system\s*)$",
                          lambda m: m.group(1) + f"\n\toption hostname '{name}'",
                          text, count=1, flags=re.M)
        else:
            if text and not text.endswith("\n"):
                text += "\n"
            text += f"\nconfig system\n\toption hostname '{name}'\n"
        plan.files_put["/etc/config/system"] = text.encode()

    # /etc/hosts: 127.0.1.1 行换成新名, 没有则追加 (都没有则建文件)
    htext = files.get("/etc/hosts", b"").decode("utf-8", "replace")
    out: list[str] = []
    done = False
    for ln in htext.splitlines():
        s = ln.strip()
        if s and not s.startswith("#") and s.split()[0] == "127.0.1.1":
            parts = s.split()
            out.append(" ".join(["127.0.1.1", name] + parts[2:]))
            done = True
        else:
            out.append(ln)
    if not done:
        if out and out[-1].strip():
            out.append("")
        if not any(l.strip() for l in out):
            out = ["127.0.0.1 localhost"]
        out.append(f"127.0.1.1 {name}")
    plan.files_put["/etc/hosts"] = ("\n".join(out) + "\n").encode()

    if info.cloud_init:
        plan.warnings.append(
            "镜像含 cloud-init: 若启动时能拿到云数据源可能覆盖主机名 "
            "(裸 U 盘/直启动场景无影响); 已勾选『禁用 cloud-init』可彻底避免")
    return plan


def build_cloud_init_disable_plan(info: SystemInfo,
                                  files: dict[str, bytes] | None = None
                                  ) -> ChangePlan:
    """彻底禁用 cloud-init, 让镜像首启时不再被云初始化改动.

    做四件事 (覆盖主流 cloud-init 版本与上游都认的开关):
      1. /etc/cloud/cloud-init.disabled  ← 官方禁用标记 (文件存在即停)
      2. /etc/cloud/cloud.cfg.d/99-imgtool-disable.cfg  ← 关掉网络/主机名等模块
      3. systemctl disable cloud-init*.service/target (有 systemd 时)
      4. OpenRC(Alpine 等) rc-update del cloud-init
    不做禁用的后果: cloud-init 可能把已写好的静态 IP 改回 DHCP、覆盖主机名,
    → 矿机首启后 IP 变了/连不上, 且驱动安装脚本依赖网络也跟着失败。
    """
    plan = ChangePlan()
    files = files or {}

    if not info.cloud_init and not any(
            p in files for p in ("/etc/cloud", "/etc/cloud/cloud.cfg")):
        plan.skipped.append("镜像内未发现 cloud-init, 无需禁用")
        return plan

    plan.files_put["/etc/cloud/cloud-init.disabled"] = (
        b"disabled by imgtool: this OS image is not a cloud guest\n")

    # 关掉会动网络/主机名的模块 (datasource 拿不到数据时也少一层风险)
    cfg = (
        "# imgtool: 禁用 cloud-init 的网络与主机名管理\n"
        "network: {config: disabled}\n"
        "preserve_hostname: true\n"
        "manage_etc_hosts: false\n"
    )
    plan.files_put["/etc/cloud/cloud.cfg.d/99-imgtool-disable.cfg"] = cfg.encode()

    # systemd: 把 /dev/null 链到单元名上 = mask (比删 wants 链接更彻底)
    if info.init == "systemd":
        for unit in ("cloud-init.service", "cloud-init-local.service",
                     "cloud-config.service", "cloud-final.service",
                     "cloud-init.target"):
            plan.symlinks[f"/etc/systemd/system/{unit}"] = "/dev/null"
    elif info.init in ("openrc", "sysv"):
        # OpenRC/sysv: 删掉启动链接 (名字试两种常见写法)
        for name in ("cloud-init", "cloud-init-local", "cloud-config",
                     "cloud-final"):
            plan.files_rm.append(f"/etc/runlevels/default/{name}")
            plan.files_rm.append(f"/etc/rc2.d/S01{name}")

    plan.warnings.append(
        "已禁用 cloud-init (禁用标记 + 模块配置"
        + (" + mask systemd 单元" if info.init == "systemd" else "")
        + "): 首启不会再被云初始化改动网络/主机名")
    return plan


def build_account_plan(info: SystemInfo, username: str, password: str,
                       files: dict[str, bytes],
                       add_sudo: bool = True,
                       set_root_password: bool | None = None) -> ChangePlan:
    """生成"添加管理员账户"计划.

    files: 必须包含 /etc/passwd, /etc/shadow, /etc/group (调用方从镜像读出).
    username 为空且 set_root_password 为真 → 只给 root 设密码 (OpenWrt 场景).
    """
    plan = ChangePlan()

    passwd = files.get("/etc/passwd", b"").decode("utf-8", "replace")
    shadow = files.get("/etc/shadow", b"").decode("utf-8", "replace")
    group = files.get("/etc/group", b"").decode("utf-8", "replace")

    if not passwd:
        raise ValueError("镜像缺少 /etc/passwd, 无法创建账户")
    if not shadow:
        raise ValueError("镜像缺少 /etc/shadow, 无法设置密码 (无影子文件的老镜像不支持)")

    existing = dict(parse_passwd(passwd))

    # ---- root-only 模式 (OpenWrt 等: 只设 root 密码) 仅显式开启 ----
    want_root_pw = bool(set_root_password)
    if want_root_pw:
        if not password or len(password) < 4:
            raise ValueError("密码至少 4 位")
        h = sha512_crypt(password, salt=_gen_salt())
        lines = []
        found = False
        for line in shadow.splitlines():
            if line.startswith("root:"):
                parts = line.split(":")
                parts[1] = h
                parts[2] = str(_today_shadow_days())
                lines.append(":".join(parts))
                found = True
            else:
                lines.append(line)
        if not found:
            lines.append(f"root:{h}:{_today_shadow_days()}:0:99999:7:::")
        plan.files_put["/etc/shadow"] = ("\n".join(lines) + "\n").encode()
        plan.warnings.append("已为 root 设置密码")
        if not username:
            return plan

    # ---- 新用户 ----
    if not username:
        raise ValueError("用户名为空 (仅设 root 密码请显式指定 set_root_password=True)")
    if not _USERNAME_RE.match(username):
        raise ValueError(f"非法用户名: {username!r} (小写字母开头, 可含数字/_/-, ≤32)")
    if username in existing:
        # 镜像里已有同名用户: 不报错, 改为「重置该用户密码」(用户名/UID 保持镜像原状)
        h = sha512_crypt(password, salt=_gen_salt())
        days = _today_shadow_days()
        out_shadow = []
        found = False
        for line in shadow.splitlines():
            parts = line.split(":")
            if parts and parts[0] == username:
                parts[1] = h
                parts[2] = str(days)
                if len(parts) > 3:
                    parts[3] = "0"          # 清除最小改密间隔, 免得被锁
                out_shadow.append(":".join(parts))
                found = True
            else:
                out_shadow.append(line)
        if found:
            plan.files_put["/etc/shadow"] = ("\n".join(out_shadow) + "\n").encode()
            plan.warnings.append(
                f"用户 {username} 已存在于镜像: 已重置其密码 (其余属性保持不变)")
        else:
            # passwd 有、shadow 没有: 补一条 shadow 记录
            plan.files_append["/etc/shadow"] = (
                f"\n{username}:{h}:{days}:0:99999:7:::\n").encode()
            plan.warnings.append(
                f"用户 {username} 已存在于镜像且无 shadow 记录: 已补写密码")
        if add_sudo and info.has_sudo:
            _grant_sudo(plan, info, username)
        return plan
    if not password or len(password) < 4:
        raise ValueError("密码至少 4 位")

    uid = info.next_uid
    while uid in existing.values() and uid < 65000:
        uid += 1
    gid = uid

    h = sha512_crypt(password, salt=_gen_salt())
    days = _today_shadow_days()

    plan.files_append["/etc/passwd"] = (
        f"\n{username}:x:{uid}:{gid}:{username}:/home/{username}:{info.shell}\n"
    ).encode()
    plan.files_append["/etc/shadow"] = (
        f"\n{username}:{h}:{days}:0:99999:7:::\n"
    ).encode()

    # group: 主组 + 附加组
    group_lines = [l for l in group.splitlines() if l]
    primary_added = False
    out_group = []
    target_group = info.sudo_group if (add_sudo and info.has_sudo) else ""
    for line in group_lines:
        parts = line.split(":")
        if len(parts) >= 4 and parts[0] == str(gid):
            continue  # 避免撞组
        if len(parts) >= 4 and target_group and parts[0] == target_group:
            members = [m for m in parts[3].split(",") if m]
            if username not in members:
                members.append(username)
            parts[3] = ",".join(members)
            line = ":".join(parts)
        out_group.append(line)
    out_group.append(f"{username}:x:{gid}:")
    plan.files_append["/etc/group"] = ("\n".join(out_group) + "\n").encode()

    # sudoers
    if add_sudo and info.has_sudo:
        plan.files_put["/etc/sudoers.d/90-admin"] = f"{username} ALL=(ALL) NOPASSWD:ALL\n".encode()
        plan.chmod["/etc/sudoers.d/90-admin"] = 0o440
        plan.dirs_mkdir.append("/etc/sudoers.d")
    elif add_sudo and not info.has_sudo:
        plan.warnings.append("镜像未安装 sudo, 已跳过 sudoers 配置; 普通用户可正常登录")

    # home 目录 (目录本身也要建)
    plan.dirs_mkdir.append("/home")
    plan.dirs_mkdir.append(f"/home/{username}")

    return plan


def _grant_sudo(plan, info, username: str) -> None:
    """给已存在的用户补 sudo (免密) —— 新建用户路径与「已存在」路径共用."""
    if not info.has_sudo:
        plan.warnings.append(
            f"镜像未安装 sudo, 未给 {username} 配 sudo; 该用户仍可正常登录")
        return
    plan.dirs_mkdir.append("/etc/sudoers.d")
    path = f"/etc/sudoers.d/90-imgtool-{username}"
    plan.files_put[path] = f"{username} ALL=(ALL) NOPASSWD:ALL\n".encode()
    plan.chmod[path] = 0o440


def build_driver_plan(info: SystemInfo, kernel: str,
                      ko_files: list[str] | None = None,
                      firmware_files: list[str] | None = None,
                      existing_modules: set[str] | None = None,
                      existing_paths: dict[str, str] | None = None) -> ChangePlan:
    """生成"注入网卡驱动/固件"计划.

    kernel:          镜像内 /lib/modules 下的目标内核版本 (必需)
    ko_files:        本地 .ko 文件路径列表 (须与 kernel vermagic 匹配)
    firmware_files:  固件文件路径列表; 文件名中 "@" 表示子目录分隔
                     (如 "ath10k@QCA988X@firmware-5.bin" -> ath10k/QCA988X/firmware-5.bin)
    existing_modules: 镜像内已有模块显示名集合 (含 .ko)
    existing_paths:   name -> 镜像内路径 (用于解析依赖)
    """
    plan = ChangePlan()
    if not kernel:
        raise ValueError("未指定镜像内核版本 (kernel), 无法注入模块")
    ko_files = ko_files or []
    firmware_files = firmware_files or []
    existing_modules = existing_modules or set()
    existing_paths = dict(existing_paths or {})

    kver_prefix = f"lib/modules/{kernel}/"
    # 统一 existing_paths 为 kver 相对路径
    def kver_rel(p: str) -> str:
        return p[len(kver_prefix):] if p.startswith(kver_prefix) else p

    existing_paths = {n: kver_rel(p) for n, p in existing_paths.items()}

    payload: list[tuple[str, str]] = []
    new_infos: list[tuple[ModuleInfo, str, str]] = []   # (info, 显示名, kver相对路径)

    for path in ko_files:
        import os as _os
        base = _os.path.basename(path)
        display = base if base.endswith(".ko") else base + ".ko"
        if display in existing_modules:
            plan.skipped.append(f"{display}: 镜像已存在, 跳过")
            continue
        minfo = read_modinfo(path)
        vm_kver = minfo.vermagic.split()[0] if minfo.vermagic else ""
        if vm_kver != kernel:
            raise ValueError(
                f"vermagic 不匹配: {display} 编译于内核 {vm_kver or '?'} "
                f"镜像内核为 {kernel}; 请提供为该镜像内核编译的 .ko")
        payload.append((kver_prefix + display, path))
        new_infos.append((minfo, display, display))
        existing_paths[minfo.name] = display
        existing_paths[display[:-3]] = display

    # modules.dep / alias
    for minfo, display, krel in new_infos:
        deps = []
        for d in minfo.depends:
            p = existing_paths.get(d)
            if p:
                deps.append(p)
        plan.modules_dep.append(
            f"{krel}: {' '.join(deps)}" if deps else f"{krel}: ")
        for line in build_alias_entries(minfo, display[:-3]):
            plan.modules_alias.append(line)

    # 固件
    for path in firmware_files:
        import os as _os
        base = _os.path.basename(path)
        # "@" 分隔符 → 子目录
        parts = base.split("@")
        rel = "lib/firmware/" + "/".join(parts)
        payload.append((rel, path))
        # 保证父目录存在
        d = "/" + rel.rsplit("/", 1)[0]
        if d not in plan.dirs_mkdir:
            plan.dirs_mkdir.append(d)

    # 模块目录也确保存在
    d = "/lib/modules/" + kernel
    if d not in plan.dirs_mkdir:
        plan.dirs_mkdir.append(d)

    plan.ko_payloads = payload
    if not payload:
        plan.skipped.append("没有需要注入的驱动文件")
    return plan


# ---------------------------------------------------- drop-in 覆盖对账 (通用)
# 教训: 工具"只写文件、不管同目录已有文件"会**静默失效** ——
#   systemd/journald/netplan/apt/modprobe: 字母序**靠后**者生效
#   sshd:                                   **靠前**者生效 (正好相反!)
# 写进 drop-in 目录前必须对账, 否则"配了不生效、还查不出原因"。
DROPIN_DIRS: dict[str, str] = {
    "/etc/systemd/journald.conf.d": "last",
    "/usr/lib/systemd/journald.conf.d": "last",
    "/etc/netplan": "last",
    "/etc/apt/apt.conf.d": "last",
    "/etc/modprobe.d": "last",
    "/etc/sysctl.d": "last",
    "/etc/security/limits.d": "last",
    "/etc/systemd/system": "last",
    "/etc/ssh/sshd_config.d": "first",
}


def audit_dropin_order(plan, vol) -> list[str]:
    """检查 plan 写进 drop-in 目录的文件, 是否会被同目录**已有**文件覆盖。

    vol: 提供 listdir/read_file 的文件系统接口 (Ext4Volume 或测试桩)。
    只报告、不改 plan —— 由调用方决定报警还是纠正。
    """
    out: list[str] = []
    for d, rule in DROPIN_DIRS.items():
        ours = [p for p in plan.files_put if p.startswith(d + "/")]
        if not ours:
            continue
        try:
            existing = [f"{d}/{n}" for n in vol.listdir(d)]
        except (FileNotFoundError, IsADirectoryError, OSError):
            existing = []
        for o in ours:
            on = o.rsplit("/", 1)[-1]
            for e in existing:
                en = e.rsplit("/", 1)[-1]
                if en == on or not en.endswith(".conf"):
                    continue
                if (en > on) if rule == "last" else (en < on):
                    out.append(
                        f"{d}: 写的 {on} 会被已有的 {en} 覆盖 "
                        f"({'字母序靠后者生效' if rule == 'last' else 'sshd 首个值生效'})"
                        f" —— 改名, 或一并修改 {en}")
    return out


def build_ssh_plan(info: SystemInfo, ssh_enabled: bool, ssh_unit: str = "",
                   ensure_password_auth: bool = False,
                   sshd_config: bytes = b"") -> ChangePlan:
    """生成"开启 SSH"计划.

    info:      inspect_system 结果
    ssh_enabled: 当前是否已启用 (调用方判定 wants 链接存在)
    ssh_unit:  systemd unit 文件的镜像内绝对路径 (/lib/systemd/system/ssh.service)
    ensure_password_auth: 保证允许密码登录 (写 sshd_config.d drop-in)
    sshd_config: /etc/ssh/sshd_config 原文 (用于判断现状)
    """
    plan = ChangePlan()

    if not info.ssh_server:
        plan.warnings.append("镜像未检测到 SSH 服务端 (无 sshd/dropbear), 无法启用; "
                             "可在镜像内手动安装 openssh-server 后重试")
        return plan

    if info.ssh_server == "dropbear":
        if info.init == "procd":
            plan.skipped.append("OpenWrt/procd: dropbear 随镜像默认启用, 无需额外操作")
        else:
            plan.skipped.append("dropbear 已存在, 通常随镜像自动启动")
        return plan

    if info.init == "systemd":
        if not ssh_unit:
            plan.warnings.append("检测到 openssh 但找不到 systemd unit 文件路径")
            return plan
        if ssh_enabled:
            plan.skipped.append("SSH 服务已启用 (wants 链接存在)")
        else:
            unit_name = ssh_unit.rsplit("/", 1)[-1]
            target = f"/etc/systemd/system/multi-user.target.wants/{unit_name}"
            plan.symlinks[target] = ssh_unit
    elif info.init in ("sysv", "openrc"):
        # rc 链接: /etc/rc2.d/S01<name> -> ../init.d/<name>
        svc = "ssh" if info.ssh_server == "openssh" else "sshd"
        if info.init == "openrc":
            plan.symlinks[f"/etc/runlevels/default/{svc}"] = f"/etc/init.d/{svc}"
        else:
            plan.symlinks[f"/etc/rc2.d/S01{svc}"] = f"../init.d/{svc}"
        plan.skipped.append(f"{info.init}: 已创建 {svc} 启动链接")
    else:
        plan.warnings.append(f"未知 init 系统 ({info.init}), 请手动启用 SSH 服务")

    # 密码登录 drop-in (OpenSSH >= 7.3 支持 sshd_config.d; 主配置无 Include 则忽略)
    #
    # ★ 文件名必须用 **00-** 前缀, 不能用 90- ★
    #   sshd 的规则是"**第一个**出现的值生效" (和 systemd/journald 的
    #   "字母序靠后者生效"**正好相反**)。基础镜像常自带 10-lan.conf 之类,
    #   若我们的文件叫 90-imgtool.conf 就会排在它后面 → 被它盖掉, 静默失效。
    #   用 00- 前缀保证我们的值一定最先被读到。
    if ensure_password_auth and sshd_config is not None:
        conf = sshd_config.decode("utf-8", "replace")
        already_yes = bool(re.search(r"^\s*PasswordAuthentication\s+yes", conf, re.M))
        has_include = bool(re.search(r"^\s*Include\s+/etc/ssh/sshd_config\.d/", conf, re.M))
        if already_yes:
            plan.skipped.append("sshd_config 已允许密码登录")
        else:
            name = "00-imgtool.conf"
            plan.files_put["/etc/ssh/sshd_config.d/" + name] = (
                b"PasswordAuthentication yes\nKbdInteractiveAuthentication no\n"
            )
            plan.chmod["/etc/ssh/sshd_config.d/" + name] = 0o644
            plan.dirs_mkdir.append("/etc/ssh/sshd_config.d")
            # 若主配置在 Include **之前**就写了 PasswordAuthentication (非 yes),
            # 它会比 drop-in 先读到 → 必须就地注释掉, 否则 drop-in 白写。
            lines = conf.split("\n")
            inc = next((i for i, l in enumerate(lines)
                        if re.match(r"^\s*Include\s+/etc/ssh/sshd_config\.d/", l)), None)
            if inc is not None:
                hit = [i for i, l in enumerate(lines[:inc])
                       if re.match(r"^\s*PasswordAuthentication\s+", l)]
                if hit:
                    for i in hit:
                        lines[i] = "# imgtool: 注释掉 (sshd 首个值生效, 它会盖过 drop-in)  " + lines[i]
                    plan.files_put["/etc/ssh/sshd_config"] = "\n".join(lines).encode()
                    plan.chmod["/etc/ssh/sshd_config"] = 0o644
                    plan.skipped.append(
                        "sshd_config: 已注释掉 Include 之前的 PasswordAuthentication "
                        "(sshd 首个值生效, 不注释会盖掉 drop-in)")
            if conf and not has_include:
                # sshd 只读主配置里 Include 出现处; 顶部补 Include 使其生效
                plan.files_put["/etc/ssh/sshd_config"] = (
                    b"Include /etc/ssh/sshd_config.d/*.conf\n" + sshd_config
                )
                plan.chmod["/etc/ssh/sshd_config"] = 0o644
                plan.warnings.append("已在 sshd_config 顶部补 Include 行 (原文件无 Include)")

    return plan
