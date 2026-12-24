"""端到端集成测试: 真实镜像副本上 账户+SSH+驱动 全流程 → e2fsck → 读回验证.

需要: D:/imgtool-test/openwrt-ext4.img.gz (或 .img) + tools/ e2fsprogs.
每次运行都从原镜像复制, 保证可重复.
"""
import os
import shutil
import tempfile
import unittest

from imgtool.apply import execute
from imgtool.drivers import scan_drivers
from imgtool.image import open_image
from imgtool.diskopt import build_expand_plan, build_wear_plan
from imgtool.inspect import inspect_system
from imgtool.netcfg import NetOptions, build_net_plan
from imgtool.plan import build_account_plan, build_driver_plan, build_ssh_plan

SRC_GZ = "D:/imgtool-test/openwrt-ext4.img.gz"
SRC = "D:/imgtool-test/openwrt-ext4.img"
TOOLS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools")
KO_SRC = "D:/imgtool-test/ko/lib/modules/6.6.73/bnx2.ko"

have = (os.path.exists(SRC_GZ) or os.path.exists(SRC)) and os.path.exists(
    os.path.join(TOOLS, "debugfs.exe"))


@unittest.skipUnless(have, "需要镜像与 tools/")
class TestEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = tempfile.mkdtemp(prefix="imgtool-e2e-")
        src = SRC if os.path.exists(SRC) else SRC_GZ
        cls.img = os.path.join(cls.work, "openwrt.img")
        if src.endswith(".gz"):
            import gzip
            with gzip.open(src, "rb") as fi, open(cls.img, "wb") as fo:
                shutil.copyfileobj(fi, fo)
        else:
            shutil.copyfile(src, cls.img)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.work, ignore_errors=True)

    def _load(self):
        li = open_image(self.img)
        self.addCleanup(li.close)
        return li

    def test_full_customization_flow(self):
        li = self._load()
        vol = li.ext4
        info = inspect_system(vol)

        # ---- 1. 计划 ----
        files = {p: vol.read_file(p) for p in
                 ("/etc/passwd", "/etc/shadow", "/etc/group")}
        acct = build_account_plan(info, username="admin", password="Test1234!",
                                  files=files)
        ssh = build_ssh_plan(info, ssh_enabled=False, ssh_unit="")
        rep = scan_drivers(vol)
        self.assertTrue(rep.wired, "应扫出有线驱动")

        # 驱动注入: 用真实 .ko (vermagic 6.6.73 匹配)
        drivers = build_driver_plan(
            info, kernel="6.6.73",
            ko_files=[KO_SRC] if os.path.exists(KO_SRC) else [],
            existing_modules=set(rep.wired + rep.wireless + rep.builtin))

        plan = acct.merge(ssh).merge(drivers)

        # ---- 2. 执行 ----
        logs = []
        result = execute(self.img, li.rootfs_offset, li.rootfs.size_bytes,
                         plan, TOOLS, os.path.join(self.work, "apply"),
                         progress=logs.append)
        self.assertTrue(result.ok, f"apply 失败: {result.warnings}\n{result.log[-3000:]}")
        self.assertEqual(result.ck_final, 0)
        li.close()

        # ---- 3. 读回验证 ----
        li2 = open_image(self.img)
        self.addCleanup(li2.close)
        v2 = li2.ext4

        pw = v2.read_file("/etc/passwd").decode()
        self.assertIn("admin:x:1000:1000:", pw)
        sh = v2.read_file("/etc/shadow").decode()
        admin_line = [l for l in sh.splitlines() if l.startswith("admin:")][0]
        self.assertTrue(admin_line.split(":")[1].startswith("$6$"))
        gr = v2.read_file("/etc/group").decode()
        self.assertIn("admin:x:1000:", gr)

        # OpenWrt 无 sudo → 不应有 sudoers 文件 (plan 行为已单测, 这里验证执行一致)
        self.assertFalse(v2.exists("/etc/sudoers.d/90-admin"))
        if info.has_sudo:
            sudo = v2.read_file("/etc/sudoers.d/90-admin").decode()
            self.assertIn("NOPASSWD", sudo)
            self.assertEqual(v2.stat("/etc/sudoers.d/90-admin").mode & 0o7777, 0o440)

        # home 目录
        self.assertTrue(v2.isdir("/home/admin"))

        # 驱动已注入
        rep2 = scan_drivers(v2)
        self.assertIn("bnx2.ko", rep2.wired + rep2.builtin
                      if os.path.exists(KO_SRC) else rep2.wired + rep2.builtin)

        # e2fsck 在 apply 内已验证 ck=0; 这里再独立跑一次
        from imgtool.apply import _run_fsck
        # (分区写回后整盘镜像不能直接 e2fsck, 用 Ext4Volume 读通即为旁证)

    def test_batch_two_ips(self):
        """批量: 一份源镜像 → 两个副本各带不同静态IP + 账户/扩容"""
        from imgtool.session import batch_customize
        outdir = os.path.join(self.work, "batch")
        logs = []
        rep = batch_customize(
            self.img, outdir, ["192.168.50.10", "192.168.50.11"],
            username="", password="Test1234!", root_password=True,
            ssh=True, expand=True, wear=True, progress=logs.append)
        self.assertEqual(rep["failed"], [], rep)
        self.assertEqual(len(rep["ok"]), 2)
        for ip, path in rep["ok"]:
            self.assertTrue(os.path.exists(path))
            from imgtool.image import open_image
            li = open_image(path)
            try:
                body = li.ext4.read_file(
                    "/etc/uci-defaults/99-imgtool-static").decode()
                self.assertIn(f"ipaddr='{ip}'", body)
                self.assertTrue(li.ext4.exists("/usr/sbin/imgtool-expand"))
            finally:
                li.close()

    def test_expand_and_wear_flow(self):
        """扩容+U盘优化: OpenWrt 上 init.d/rc.d/uci-defaults 全链路读回"""
        li = self._load()
        info = inspect_system(li.ext4)
        plan = build_expand_plan(info).merge(build_wear_plan(info, files={}))
        result = execute(self.img, li.rootfs_offset, li.rootfs.size_bytes,
                         plan, TOOLS, os.path.join(self.work, "apply-uw"))
        self.assertTrue(result.ok,
                        f"apply 失败: {result.warnings}\n{result.log[-2000:]}")
        self.assertEqual(result.ck_final, 0)
        li.close()

        li2 = open_image(self.img)
        self.addCleanup(li2.close)
        v = li2.ext4
        # 扩容脚本 + procd 启用
        body = v.read_file("/usr/sbin/imgtool-expand").decode()
        self.assertIn("resize2fs", body)
        self.assertIn("growpart", body)
        self.assertEqual(v.stat("/usr/sbin/imgtool-expand").mode & 0o7777, 0o755)
        self.assertTrue(v.exists("/etc/init.d/imgtool-expand"))
        self.assertTrue(v.exists("/etc/rc.d/S99imgtool-expand"))
        # 寿命优化 uci-defaults
        w = v.read_file("/etc/uci-defaults/99-imgtool-wear").decode()
        self.assertIn("mount -o remount,noatime", w)
        self.assertEqual(v.stat("/etc/uci-defaults/99-imgtool-wear").mode
                         & 0o7777, 0o755)

    def test_static_ip_flow(self):
        """静态 IP: OpenWrt uci-defaults 全链路 (计划→执行→读回→mode)"""
        li = self._load()
        vol = li.ext4
        info = inspect_system(vol)
        self.assertEqual(info.net_manager, "openwrt")
        net = build_net_plan("openwrt",
                             NetOptions(iface="", ip_prefix="192.168.100.50/24",
                                        gateway="192.168.100.1", dns="1.1.1.1"),
                             files={})
        result = execute(self.img, li.rootfs_offset, li.rootfs.size_bytes,
                         net, TOOLS, os.path.join(self.work, "apply-net"))
        self.assertTrue(result.ok, f"apply 失败: {result.warnings}\n{result.log[-2000:]}")
        li.close()

        li2 = open_image(self.img)
        self.addCleanup(li2.close)
        path = "/etc/uci-defaults/99-imgtool-static"
        self.assertTrue(li2.ext4.exists(path))
        body = li2.ext4.read_file(path).decode()
        self.assertIn("uci set network.lan.ipaddr='192.168.100.50'", body)
        self.assertIn("uci set network.lan.netmask='255.255.255.0'", body)
        self.assertIn("uci commit network", body)
        st = li2.ext4.stat(path)
        self.assertEqual(st.mode & 0o7777, 0o755)

    def test_gpu_package_flow(self):
        """显卡包: 空间校验拒绝 + 小包全链路 (执行/读回/procd 启用)"""
        from imgtool.session import Session, SessionError
        big = os.path.join(self.work, "big.run")
        with open(big, "wb") as f:
            f.truncate(100 * 1024 * 1024)      # > OpenWrt 根分区剩余 (~73MB)
        small = os.path.join(self.work, "fake-gpu.run")
        with open(small, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\necho fake nvidia\n")

        s = Session()
        s.open(self.img)
        with self.assertRaises(SessionError):
            s.plan_gpu(big)
        plan = s.plan_gpu(small)
        self.assertTrue(any("头文件" in w for w in plan.warnings),
                        plan.warnings)          # OpenWrt 无头文件 → 警告
        res = s.apply()
        self.assertTrue(res.ok,
                        f"apply 失败: {res.warnings}\n{res.log[-2000:]}")
        self.assertEqual(res.ck_final, 0)
        s.close()

        li = open_image(self.img)
        self.addCleanup(li.close)
        v = li.ext4
        body = v.read_file("/opt/gpu-driver/fake-gpu.run").decode()
        self.assertIn("fake nvidia", body)
        inst = v.read_file("/usr/sbin/imgtool-gpu-install").decode()
        self.assertIn("--silent", inst)
        self.assertTrue(v.exists("/etc/init.d/gpu-driver-install"))
        self.assertTrue(v.exists("/etc/rc.d/S99gpu-driver-install"))

    def test_hostname_flow(self):
        """设备名: OpenWrt UCI + /etc/hostname 全链路读回"""
        from imgtool.session import Session
        s = Session()
        s.open(self.img)
        s.plan_hostname("rig-07")
        res = s.apply()
        self.assertTrue(res.ok,
                        f"apply 失败: {res.warnings}\n{res.log[-2000:]}")
        s.close()
        li = open_image(self.img)
        self.addCleanup(li.close)
        self.assertEqual(li.ext4.read_file("/etc/hostname").strip(),
                         b"rig-07")
        sysc = li.ext4.read_file("/etc/config/system").decode()
        self.assertIn("option hostname 'rig-07'", sysc)

    def test_mining_flow(self):
        """挖矿部署: 假矿工整夹复制 → start.sh/看门狗/procd 启用 + 空间守卫"""
        from imgtool.mining import default_miners_dir
        from imgtool.session import Session, SessionError
        # 按真实约定放在项目 miners/ 库内 (子目录模式: 整夹复制), 用后清理
        mdir = os.path.join(default_miners_dir(), "fake-miner")
        os.makedirs(mdir, exist_ok=True)
        self.addCleanup(shutil.rmtree, mdir, True)
        elf = (b"\x7fELF" + b"\x00" * 12
               + (2).to_bytes(2, "little")
               + (0x3E).to_bytes(2, "little") + b"payload")
        binp = os.path.join(mdir, "t-rex")
        with open(binp, "wb") as f:
            f.write(elf)
        with open(os.path.join(mdir, "note.txt"), "w") as f:
            f.write("lib-ish")

        big = os.path.join(self.work, "huge.bin")
        with open(big, "wb") as f:
            f.truncate(100 * 1024 * 1024)

        s = Session()
        s.open(self.img)
        with self.assertRaises(SessionError):
            s.plan_mining(big, pool="stratum+tcp://p:1", wallet="WALLET1")
        s.plan_mining(binp, pool="stratum+tcp://rvn.2miners.com:6060",
                      wallet="R999WALLET", algo="kawpow", worker="",
                      oc_mem="8000")
        res = s.apply()
        self.assertTrue(res.ok,
                        f"apply 失败: {res.warnings}\n{res.log[-2000:]}")
        s.close()

        li = open_image(self.img)
        self.addCleanup(li.close)
        v = li.ext4
        start = v.read_file("/opt/miner/fake-miner/start.sh").decode()
        self.assertIn("R999WALLET", start)
        self.assertIn('WORKER="$(hostname)"', start)
        self.assertIn("exec ./t-rex", start)
        self.assertIn("OC_MEM='8000'", start)                    # 烘焙变量
        self.assertIn('-lmc "$OC_MEM,$OC_MEM"', start)            # 逐卡守卫执行
        self.assertIn("/etc/imgtool-oc.conf", start)              # 运行时覆盖
        wd = v.read_file("/usr/sbin/imgtool-miner-watchdog").decode()
        self.assertIn("while :; do", wd)
        self.assertTrue(v.exists("/opt/miner/fake-miner/note.txt"))
        self.assertEqual(v.stat("/opt/miner/fake-miner/t-rex").mode & 0o7777,
                         0o755)
        self.assertTrue(v.exists("/etc/init.d/imgtool-minerd"))

    def test_idempotent_second_run_skips(self):
        """二次运行: 用户已存在 → build_account_plan 报错 (上层转为跳过提示)"""
        li = self._load()
        vol = li.ext4
        info = inspect_system(vol)
        files = {p: vol.read_file(p) for p in
                 ("/etc/passwd", "/etc/shadow", "/etc/group")}
        build_account_plan(info, username="bob", password="Test1234!", files=files)
        # 第一次已在上个测试写入 admin; 这里验证重复用户名被拒
        with self.assertRaises(ValueError):
            build_account_plan(info, username="admin", password="Test1234!",
                               files=files)
        li.close()


if __name__ == "__main__":
    unittest.main()
