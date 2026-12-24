"""显卡驱动包预置: drivers/ 扫描 + NVIDIA .run 进镜像 + 首启自动安装.

RED: 先写测试.
- scan_packages: .run/.ko/固件 分类与版本解析
- build_gpu_plan: 包 + 安装脚本 + 四种 init 启用 + 缺依赖告警
- Ext4Volume.free_bytes: 与 dumpe2fs 独立对拍
- inspect: 内核头文件/编译工具探测
"""
import os
import shutil
import struct
import subprocess
import tempfile
import unittest

from imgtool.gpu import build_gpu_plan, scan_packages
from imgtool.inspect import SystemInfo, inspect_system


def _info(**kw):
    base = dict(distro_id="debian", init="systemd")
    base.update(kw)
    return SystemInfo(**base)


class TestScanPackages(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="imgtool-drv-")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _touch(self, name: str, size: int = 64):
        with open(os.path.join(self.dir, name), "wb") as f:
            f.write(b"0" * size)

    def test_classify_and_version(self):
        self._touch("NVIDIA-Linux-x86_64-610.57.04.run", 100)
        self._touch("nouveau-extra.ko", 32)
        self._touch("nvidia-modeset.ko.xz", 32)
        self._touch("brcmfmac43430-sdio.bin", 16)
        self._touch("README.txt", 8)
        os.mkdir(os.path.join(self.dir, "sub"))
        pkgs = scan_packages(self.dir)
        kinds = {p.name: p.kind for p in pkgs}
        self.assertEqual(kinds["NVIDIA-Linux-x86_64-610.57.04.run"], "nvidia-run")
        self.assertEqual(kinds["nouveau-extra.ko"], "module")
        self.assertEqual(kinds["nvidia-modeset.ko.xz"], "module")
        self.assertEqual(kinds["brcmfmac43430-sdio.bin"], "firmware")
        self.assertNotIn("README.txt", kinds)     # 非驱动文件不列出
        self.assertNotIn("sub", kinds)            # 子目录不列
        run = [p for p in pkgs if p.kind == "nvidia-run"][0]
        self.assertEqual(run.version, "610.57.04")
        self.assertEqual(run.size, 100)
        # nvidia-run 排最前
        self.assertEqual(pkgs[0].kind, "nvidia-run")

    def test_empty_dir(self):
        self.assertEqual(scan_packages(self.dir), [])

    def test_missing_dir(self):
        self.assertEqual(scan_packages(os.path.join(self.dir, "nope")), [])


class TestGpuPlan(unittest.TestCase):
    RUN = b"#!/bin/sh\n# fake nvidia run\n"

    def test_systemd_install_script_and_unit(self):
        plan = build_gpu_plan(_info(), run_name="NVIDIA-Linux-x86_64-610.57.04.run",
                              run_bytes=self.RUN, has_headers=True,
                              has_toolchain=True)
        pkg = "/opt/gpu-driver/NVIDIA-Linux-x86_64-610.57.04.run"
        self.assertEqual(plan.files_put[pkg], self.RUN)
        script = "/usr/sbin/imgtool-gpu-install"
        self.assertIn(script, plan.files_put)
        self.assertEqual(plan.chmod.get(script), 0o755)
        body = plan.files_put[script].decode()
        for kw in ("--silent", "uname -r", "linux-headers", "--dkms",
                   "imgtool-gpu-installed", "/opt/gpu-driver"):
            self.assertIn(kw, body)
        unit = "/etc/systemd/system/gpu-driver-install.service"
        self.assertIn(unit, plan.files_put)
        self.assertIn("ExecStart=/usr/sbin/imgtool-gpu-install",
                      plan.files_put[unit].decode())
        self.assertEqual(plan.symlinks.get(
            "/etc/systemd/system/multi-user.target.wants/gpu-driver-install.service"),
            unit)

    def test_procd_sysv_openrc(self):
        for init, link, tgt in (
                ("procd", "/etc/rc.d/S99gpu-driver-install",
                 "../init.d/gpu-driver-install"),
                ("sysv", "/etc/rc2.d/S99gpu-driver-install",
                 "../init.d/gpu-driver-install"),
                ("openrc", "/etc/runlevels/default/gpu-driver-install",
                 "/etc/init.d/gpu-driver-install")):
            plan = build_gpu_plan(_info(distro_id="openwrt", init=init),
                                  run_name="x.run", run_bytes=self.RUN,
                                  has_headers=True, has_toolchain=True)
            self.assertIn("/etc/init.d/gpu-driver-install", plan.files_put, init)
            self.assertEqual(plan.symlinks.get(link), tgt, init)

    def test_missing_deps_warned(self):
        plan = build_gpu_plan(_info(), run_name="x.run", run_bytes=self.RUN,
                              has_headers=False, has_toolchain=False)
        self.assertTrue(any("头文件" in w for w in plan.warnings), plan.warnings)
        self.assertTrue(any("gcc" in w or "make" in w for w in plan.warnings),
                        plan.warnings)

    def test_deps_ok_no_warn(self):
        plan = build_gpu_plan(_info(), run_name="x.run", run_bytes=self.RUN,
                              has_headers=True, has_toolchain=True)
        self.assertFalse(any("头文件" in w for w in plan.warnings), plan.warnings)

    def test_unknown_init_warns(self):
        plan = build_gpu_plan(_info(init="unknown"), run_name="x.run",
                              run_bytes=self.RUN, has_headers=True,
                              has_toolchain=True)
        self.assertTrue(any("init" in w for w in plan.warnings), plan.warnings)

    def test_no_run_raises(self):
        with self.assertRaises(ValueError):
            build_gpu_plan(_info(), run_name="", run_bytes=b"",
                           has_headers=True, has_toolchain=True)


class TestFreeBytes(unittest.TestCase):
    """Ext4Volume.free_bytes 与 dumpe2fs (e2fsprogs 独立实现) 对拍."""

    @classmethod
    def setUpClass(cls):
        cls.tools = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "tools")
        if not os.path.exists(os.path.join(cls.tools, "mke2fs.exe")):
            raise unittest.SkipTest("无 tools/mke2fs")
        cls.dir = tempfile.mkdtemp(prefix="imgtool-fb-")
        cls.img = os.path.join(cls.dir, "fs.img")
        with open(cls.img, "wb") as f:
            f.truncate(4 * 1024 * 1024)
        subprocess.run([os.path.join(cls.tools, "mke2fs.exe"), "-q", "-t",
                        "ext4", "-F", cls.img], check=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def test_matches_dumpe2fs(self):
        from imgtool.ext4read import Ext4Volume
        vol = Ext4Volume(self.img, offset=0)
        try:
            mine = vol.free_bytes
        finally:
            vol.close()
        r = subprocess.run([os.path.join(self.tools, "dumpe2fs.exe"), "-h",
                            self.img], capture_output=True, text=True)
        m = [l for l in r.stdout.splitlines() if l.startswith("Free blocks:")]
        self.assertTrue(m, r.stdout[:300])
        free_blocks = int(m[0].split(":")[1].strip())
        # 块大小从 dumpe2fs 取
        m2 = [l for l in r.stdout.splitlines() if l.startswith("Block size:")]
        block_size = int(m2[0].split(":")[1].strip())
        self.assertEqual(mine, free_blocks * block_size)


class VolStub:
    """inspect 依赖的最小只读卷桩 (listdir 返回直接子项名)."""

    def __init__(self, files=None, dirs=()):
        self.files = dict(files or {})
        self.dirs = set(dirs)

    def exists(self, p):
        return p in self.files or p in self.dirs

    def isdir(self, p):
        return p in self.dirs

    def listdir(self, p):
        if p not in self.dirs:
            raise FileNotFoundError(p)
        prefix = p.rstrip("/") + "/"
        out = set()
        for f in self.files:
            if f.startswith(prefix):
                out.add(f[len(prefix):].split("/")[0])
        for d in self.dirs:
            if d.startswith(prefix) and d.rstrip("/") != p.rstrip("/"):
                out.add(d[len(prefix):].split("/")[0])
        return sorted(out)

    def read_file(self, p):
        if p in self.files:
            return self.files[p]
        raise FileNotFoundError(p)


class TestInspectDeps(unittest.TestCase):
    def test_headers_and_toolchain_detected(self):
        vol = VolStub(files={
            "/usr/src/linux-headers-6.6.73/Makefile": b"x",
            "/usr/bin/gcc": b"", "/usr/bin/make": b""},
            dirs={"/usr/src", "/usr/src/linux-headers-6.6.73", "/usr/bin"})
        info = inspect_system(vol)
        self.assertTrue(info.has_kernel_headers)
        self.assertTrue(info.has_toolchain)

    def test_missing_deps(self):
        info = inspect_system(VolStub())
        self.assertFalse(info.has_kernel_headers)
        self.assertFalse(info.has_toolchain)


class TestAptOnlineMode(unittest.TestCase):
    """在线安装模式: .run 可空 + apt 驱动分支 + 换源文件."""

    def _script(self, **kw):
        plan = build_gpu_plan(_info(), has_headers=True, has_toolchain=True,
                              **kw)
        return plan, plan.files_put["/usr/sbin/imgtool-gpu-install"].decode()

    def test_apt_online_no_pkg(self):
        plan, body = self._script(apt_online=True)
        self.assertNotIn("/opt/gpu-driver/", "".join(plan.files_put.keys()))
        self.assertIn('pkg=""', body)                  # 空包 → apt 分支
        self.assertIn("nvidia-driver-550", body)
        self.assertIn("nvidia-driver-535", body)       # 版本回退链
        self.assertIn("modprobe nvidia", body)         # 同次开机生效
        self.assertTrue(any("在线安装" in w for w in plan.warnings))

    def test_run_mode_unchanged(self):
        plan, body = self._script(run_name="NVIDIA-Linux-x86_64-610.57.04.run",
                                  run_bytes=b"#!/bin/sh\n")
        self.assertIn("/opt/gpu-driver/NVIDIA-Linux-x86_64-610.57.04.run", body)
        self.assertIn("--silent --no-questions", body)


class TestFirstBootDownloadMode(unittest.TestCase):
    """镜像装不下 .run 时: 改为「首启下载」——不写包, 只记 URL, 首启拉取.

    背景: Ubuntu cloud 镜像根分区仅 ~2.5GB, 剩 ~298MB; NVIDIA .run 有 ~442MB。
    直接注入会失败; 但首启扩容后空间充足, 所以推迟到首启下载。
    """

    def _plan(self, **kw):
        return build_gpu_plan(_info(), has_headers=True, has_toolchain=True, **kw)

    def test_no_package_written_with_url(self):
        """有 run_name 但 run_bytes 为空 + 给了 url → 不写包 (关键!)"""
        plan = self._plan(run_name="NVIDIA-x.run", run_bytes=b"",
                          run_url="http://192.168.2.152:9999/NVIDIA-x.run")
        # 绝不能把包写进镜像 (镜像放不下)
        self.assertEqual([k for k in plan.files_put
                          if k.startswith("/opt/gpu-driver")], [])
        body = plan.files_put["/usr/sbin/imgtool-gpu-install"].decode()
        self.assertIn('pkg=""', body)                     # 空 → 走下载分支
        self.assertIn('pkg_url="http://192.168.2.152:9999/NVIDIA-x.run"', body)
        self.assertTrue(any("首启下载" in w for w in plan.warnings))

    def test_script_downloads_via_curl_or_wget(self):
        plan = self._plan(run_name="NVIDIA-x.run", run_bytes=b"",
                          run_url="http://10.0.0.5:1234/NVIDIA-x.run")
        body = plan.files_put["/usr/sbin/imgtool-gpu-install"].decode()
        self.assertIn("curl -fL", body)
        self.assertIn("wget -O", body)
        self.assertIn("/var/tmp/imgtool-gpu.run", body)   # 下载临时位置
        self.assertIn('if [ -s "$tmp_pkg" ]', body)       # 校验非空
        self.assertIn("--silent --no-questions", body)    # 仍走 .run 安装

    def test_prebuilt_still_wins_when_bytes_given(self):
        """给了 run_bytes → 走预置分支, 不受 url 影响."""
        plan = self._plan(run_name="NVIDIA-x.run", run_bytes=b"BINARY",
                          run_url="http://192.168.2.152:9999/NVIDIA-x.run")
        self.assertIn("/opt/gpu-driver/NVIDIA-x.run", plan.files_put)
        body = plan.files_put["/usr/sbin/imgtool-gpu-install"].decode()
        self.assertIn('pkg="/opt/gpu-driver/NVIDIA-x.run"', body)

    def test_script_is_valid_shell(self):
        """生成的安装脚本必须是语法合法的 sh (否则首启全废)."""
        import subprocess as _sp
        plan = self._plan(run_name="NVIDIA-x.run", run_bytes=b"",
                          run_url="http://192.168.2.152:9999/NVIDIA-x.run")
        body = plan.files_put["/usr/sbin/imgtool-gpu-install"].decode()
        d = tempfile.mkdtemp()
        p = os.path.join(d, "t.sh")
        with open(p, "w", newline="\n") as f:
            f.write(body)
        # 注意: Windows 上 PATH 里的 "bash" 可能是 WSL 的 stub, 它输出 GBK
        # 提示语, text=True 会按 UTF-8 解码失败。显式指定编码 + replace,
        # 并优先用 Git-Bash / MSYS 的 bash (它对 .sh 的 -n 检查才是我们要的)。
        bash = self._find_bash()
        r = _sp.run([bash, "-n", "t.sh"], capture_output=True,
                    encoding="utf-8", errors="replace", cwd=d)
        self.assertEqual(r.returncode, 0, r.stderr)

    @staticmethod
    def _find_bash():
        for c in (r"C:\Program Files\Git\bin\bash.exe",
                  r"C:\Program Files\Git\usr\bin\bash.exe",
                  "/usr/bin/bash"):
            if os.path.exists(c):
                return c
        return "bash"

    def test_script_has_no_control_chars(self):
        """生成脚本不得含控制字符.

        历史 bug: _INSTALL_SCRIPT 是非 raw 字符串, sed 反向引用写成 \1,
        Python 解析成八进制转义 chr(1) → 脚本静默损坏 (GRUB 那行丢参数)。
        """
        plan = self._plan(run_name="NVIDIA-x.run", run_bytes=b"",
                          run_url="http://192.168.2.152:9999/NVIDIA-x.run")
        body = plan.files_put["/usr/sbin/imgtool-gpu-install"].decode()
        bad = sorted({ord(c) for c in body
                      if ord(c) < 32 and c not in "\n\t\r"})
        self.assertEqual(bad, [], "脚本含控制字符: %s" % bad)
        # GRUB 反向引用必须是字面 \1 (保留原有内核参数)
        # GRUB 反向引用必须是字面 \1 (保留原有内核参数), 而不是控制字符
        self.assertIn('GRUB_CMDLINE_LINUX_DEFAULT="\\1 ', body)

    def test_multigpu_kernel_params(self):
        """8 卡老主板 (B75/H61) 的关键参数必须写入."""
        plan = self._plan(run_name="NVIDIA-x.run", run_bytes=b"",
                          run_url="http://192.168.2.152:9999/NVIDIA-x.run")
        body = plan.files_put["/usr/sbin/imgtool-gpu-install"].decode()
        # MMIO 重分配 —— 8 卡只认出几张的头号原因
        self.assertIn("pci=realloc=on", body)
        self.assertIn("pcie_aspm=off", body)
        self.assertIn("iommu=pt", body)
        # 老主板多卡共用 IRQ → 开 MSI
        self.assertIn("NVreg_EnableMSI=1", body)
        # 逐卡校验 (对比 PCI 卡数, 少了要明确告警)
        self.assertIn("lspci", body)
        self.assertIn("驱动只认出", body)
        # 逐卡列 PCI 地址 + 全卡持久模式
        self.assertIn("pci.bus_id", body)
        self.assertIn('-i "$_g" -pm 1', body)

    def test_no_source_at_all_rejected(self):
        with self.assertRaises(ValueError):
            self._plan(run_name="", run_bytes=b"", run_url="")


class TestFirstBootDownloadModeTail(unittest.TestCase):
    """沿用 TestAptOnlineMode 的 _script 夹具的其余用例."""

    def _script(self, **kw):
        plan = build_gpu_plan(_info(), has_headers=True, has_toolchain=True,
                              **kw)
        return plan, plan.files_put["/usr/sbin/imgtool-gpu-install"].decode()

    def test_no_run_no_apt_raises(self):
        with self.assertRaises(ValueError):
            build_gpu_plan(_info(), has_headers=True, has_toolchain=True)

    def test_apt_mirror_file(self):
        plan, body = self._script(apt_online=True,
                                  apt_mirror="mirrors.tuna.tsinghua.edu.cn")
        self.assertEqual(plan.files_put["/etc/imgtool-apt-mirror"],
                         b"mirrors.tuna.tsinghua.edu.cn\n")
        self.assertIn("imgtool-apt-mirror", body)      # 脚本会读取
        for bad in ("http://x", "a/b", ""):
            if not bad:
                continue
            with self.assertRaises(ValueError, msg=bad):
                build_gpu_plan(_info(), has_headers=True, has_toolchain=True,
                               apt_online=True, apt_mirror=bad)

    def test_script_dash_parse(self):
        import shutil as _sh
        dash = _sh.which("dash")
        if not dash:
            self.skipTest("无 dash")
        for kw in ({"apt_online": True}, {"run_name": "x.run",
                                          "run_bytes": b"y"}):
            plan = build_gpu_plan(_info(), has_headers=True,
                                  has_toolchain=True, **kw)
            body = plan.files_put["/usr/sbin/imgtool-gpu-install"].decode()
            with tempfile.NamedTemporaryFile(
                    "w", suffix=".sh", delete=False, newline="\n") as f:
                f.write(body)
                path = f.name
            try:
                r = subprocess.run([dash, "-n", path], capture_output=True,
                                   text=True)
                self.assertEqual(r.returncode, 0, r.stderr)
            finally:
                os.unlink(path)


class TestEnsureBuildDeps(unittest.TestCase):
    """ensure_build_deps 行为级: 假 apt-get 补装工具链 + 换源 (dash 真跑)."""

    @classmethod
    def setUpClass(cls):
        import shutil as _sh
        if not _sh.which("dash"):
            raise unittest.SkipTest("无 dash")
        from imgtool.gpu import _INSTALL_SCRIPT
        m = _INSTALL_SCRIPT.index("ensure_build_deps() {")
        end = _INSTALL_SCRIPT.index("\n}\n", m)
        cls.func = _INSTALL_SCRIPT[m:end + 3]

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="imgtool-apt-")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, env_extra, script):
        env = dict(os.environ)
        env.update(env_extra)
        p = os.path.join(self.dir, "t.sh")
        with open(p, "w", newline="\n") as f:
            f.write(script)
        return subprocess.run([shutil.which("dash"), p], capture_output=True,
                              text=True, timeout=30, env=env)

    def test_installs_when_missing_and_swaps_mirror(self):
        bindir = os.path.join(self.dir, "bin")
        os.makedirs(bindir)
        aptlog = os.path.join(self.dir, "apt.log").replace("\\", "/")
        # 假 apt-get: 记录参数; install 时"装好" make/gcc (放进 PATH)
        fake = os.path.join(bindir, "apt-get")
        bfwd = bindir.replace("\\", "/")
        # 假 root: apt install 时"创建"内核头目录 (Windows 建不了真 /usr/src)
        fake_root = os.path.join(self.dir, "root")
        frwd = fake_root.replace("\\", "/")
        kernel_rel = subprocess.run(
            ["uname", "-r"], capture_output=True, text=True).stdout.strip()
        hdr_rel = "usr/src/linux-headers-" + kernel_rel
        fake_body = (
            "#!/bin/sh\n"
            'echo "$@" >> "' + aptlog + '"\n'
            'if [ "$1" = install ]; then\n'
            "    { echo '#!/bin/sh'; echo 'echo make'; } > " + bfwd + "/make\n"
            "    { echo '#!/bin/sh'; echo 'echo gcc'; } > " + bfwd + "/gcc\n"
            "    chmod +x " + bfwd + "/make " + bfwd + "/gcc\n"
            '    mkdir -p "' + frwd + "/" + hdr_rel + '"\n'
            # libc6-dev 的产物: 脚本装完会校验 stdio.h 是否存在
            '    mkdir -p "' + frwd + '/usr/include"\n'
            '    : > "' + frwd + '/usr/include/stdio.h"\n'
            "fi\n"
            "exit 0\n")
        with open(fake, "w", newline="\n") as f:
            f.write(fake_body)
        srcdir = os.path.join(self.dir, "apt")
        os.makedirs(srcdir)
        with open(os.path.join(srcdir, "sources.list"), "w") as f:
            f.write("deb http://archive.ubuntu.com/ubuntu jammy main\n")
        mfile = os.path.join(self.dir, "mirror")
        with open(mfile, "w", newline="\n") as f:
            f.write("mirrors.tuna.tsinghua.edu.cn\n")
        env = {
            "PATH": bindir + os.pathsep + os.environ.get("PATH", ""),
            "IMGTOOL_APT_MIRROR_FILE": mfile.replace("\\", "/"),
            "IMGTOOL_APT_SOURCES": srcdir.replace("\\", "/"),
            "IMGTOOL_ROOT": fake_root.replace("\\", "/"),
        }
        script = ("elog() { echo \"$*\" >> \"$LOG\"; }\n" + self.func +
                  "\nLOG=%s/imgtool-gpu-test.log\n" % self.dir.replace("\\", "/") +
                  "ensure_build_deps; echo RC=$?\n")
        r = self._run(env, script)
        self.assertIn("RC=0", r.stdout, r.stdout + r.stderr)
        with open(aptlog, encoding="utf-8") as f:
            log = f.read()
        self.assertIn("update", log)
        self.assertIn("install -y --no-install-recommends make gcc", log)
        with open(os.path.join(srcdir, "sources.list"), encoding="utf-8") as f:
            body = f.read()
        self.assertIn("https://mirrors.tuna.tsinghua.edu.cn/ubuntu", body)
        self.assertNotIn("archive.ubuntu.com", body)

    def test_fails_without_apt(self):
        env = {"PATH": self.dir}        # 空 PATH: 无 apt-get/make/gcc
        script = ("elog() { echo \"$*\" >> \"$LOG\"; }\n" + self.func +
                  "\nLOG=%s/g.log\n" % self.dir.replace("\\", "/") +
                  "ensure_build_deps; echo RC=$?\n")
        r = self._run(env, script)
        self.assertIn("RC=1", r.stdout)


if __name__ == "__main__":
    unittest.main()
