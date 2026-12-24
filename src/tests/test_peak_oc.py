"""PRL/QTC 币种预置 + PeakMiner 模板 + 超频 (nvidia-smi) 注入 start.sh.

RED: 先写测试.
"""
import unittest

from imgtool.mining import (COIN_ALGO, COIN_POOLS, TEMPLATES,
                            build_mining_plan, resolve_template,
                            start_script_body)


def _base(**kw):
    args = dict(miner_files={"/opt/miner/peakminer/peakminer": b"\x7fELF"},
                bin_dest="/opt/miner/peakminer/peakminer",
                destdir="/opt/miner/peakminer",
                pool="stratum+tcp://de.pearl.herominers.com:1200",
                wallet="prl1abc", algo="pearl", worker="", template="peakminer",
                watchdog=True, has_gpu=True)
    args.update(kw)
    from imgtool.inspect import SystemInfo
    return build_mining_plan(SystemInfo(distro_id="debian", init="systemd"),
                             **args)


class TestCoinPresets(unittest.TestCase):
    def test_prl_preset(self):
        self.assertEqual(COIN_ALGO["PRL (Pearl)"], "pearl")
        pools = COIN_POOLS["PRL (Pearl)"]
        # 默认 (第一项) = Kryptex 美国节点 SSL (2026-12 矿队现行);
        # 候选含港/日/新加坡与 HeroMiners
        self.assertIn("prl-us.kryptex.network", pools[0])
        self.assertTrue(pools[0].startswith("stratum+ssl://"))
        self.assertTrue(any("prl-sg" in p for p in pools))
        self.assertTrue(any("prl-hk" in p for p in pools))
        self.assertTrue(any("herominers" in p for p in pools))

    def test_qtc_preset(self):
        self.assertEqual(COIN_ALGO["QTC (Quantus)"], "quantus")
        pools = COIN_POOLS["QTC (Quantus)"]
        self.assertTrue(any("qtc.kryptex.network" in p for p in pools))
        # 默认 = 美国节点 SSL (2026-12 实机)
        self.assertIn("qtc-us.kryptex.network", pools[0])
        self.assertTrue(pools[0].startswith("stratum+ssl://"))

    def test_prl_first_coin(self):
        # PRL/QTC 置顶 (用户主力币种)
        self.assertEqual(next(iter(COIN_ALGO)), "PRL (Pearl)")


class TestPeakminerTemplate(unittest.TestCase):
    def test_kind_detection(self):
        self.assertEqual(resolve_template("auto", "peakminer"), "peakminer")
        self.assertEqual(resolve_template("auto", "PeakMiner"), "peakminer")

    def test_template_uses_coin_flag(self):
        body = start_script_body(
            pool="stratum+tcp://qtc.kryptex.network:7049", wallet="W",
            algo="quantus", worker="", template="peakminer",
            destdir="/opt/miner/peakminer", binname="peakminer")
        # PeakMiner 用 --url/--user (不是 xmrig 的 -o/-u); --api-port 让监控可查
        self.assertIn('--coin "$ALGO"', body)
        self.assertIn('--url "$POOL"', body)
        self.assertIn('--user "$MUSER"', body)
        self.assertIn("--api-port", body)
        self.assertIn("ALGO='quantus'", body)
        self.assertIn("exec ./peakminer", body)
        # 钱包/矿工名分隔符: PeakMiner 用 "/"
        self.assertIn('MUSER="$WALLET/$WORKER"', body)

    def test_bundled_peakminer_detected_in_plan(self):
        plan = _base()
        self.assertIn("/opt/miner/peakminer/peakminer", plan.files_put)


class TestOverclock(unittest.TestCase):
    def test_oc_block_present_before_exec(self):
        body = start_script_body(
            pool="p:1", wallet="W", algo="pearl", worker="",
            template="peakminer", destdir="/d", binname="peakminer",
            oc_core="1200", oc_mem="8500", oc_power="150")
        # 烘焙值以变量写入
        self.assertIn("OC_CORE='1200'", body)
        self.assertIn("OC_MEM='8500'", body)
        self.assertIn("OC_POWER='150'", body)
        # 运行时覆盖文件 (监控代理远程改参)
        self.assertIn("IMGTOOL_OC_CONF", body)
        self.assertIn("/etc/imgtool-oc.conf", body)
        self.assertIn("_cfg() { sed -n", body)   # 覆盖文件读取
        self.assertIn("_v=$(_cfg CORE)", body)
        # 模式变量 (默认: 核心偏移 / 显存锁频 / 功耗上限)
        self.assertIn("OC_CORE_MODE='offset'", body)
        self.assertIn("OC_MEM_MODE='lock'", body)
        self.assertIn("OC_POWER_MODE='limit'", body)
        # 全部走矿工原生参数 (PeakMiner 原生支持单卡)
        self.assertIn('_oc_fc="--gpu-core"', body)
        self.assertIn('_oc_fm="--gpu-lmem"', body)
        self.assertIn('_oc_fp="--gpu-power"', body)
        # 单卡覆盖展开函数存在
        self.assertIn("_oc_expand()", body)
        self.assertIn("GPU_CORE", body)
        # 不再用 nvidia-smi 做超频
        self.assertNotIn("nvidia-smi -i", body)
        self.assertNotIn("-lgc", body)
        # 超频拼接在启动矿工之前
        self.assertLess(body.index("_oc_fc"), body.index("exec ./peakminer"))

    def test_oc_empty_baked_but_gated(self):
        # 未烘焙超频: 变量为空 + 覆盖文件仍可由代理在运行时注入
        body = start_script_body(
            pool="p:1", wallet="W", algo="pearl", worker="",
            template="peakminer", destdir="/d", binname="peakminer")
        self.assertIn("OC_CORE=''", body)
        self.assertIn("OC_MEM=''", body)
        self.assertIn("OC_POWER=''", body)
        self.assertIn("/etc/imgtool-oc.conf", body)
        # 所有实际调用都有 -n 守卫
        self.assertIn('[ -n "$OC_CORE" ]', body)

    def test_oc_partial(self):
        body = start_script_body(
            pool="p:1", wallet="W", algo="pearl", worker="",
            template="peakminer", destdir="/d", binname="peakminer",
            oc_mem="8000")
        self.assertIn("OC_MEM='8000'", body)
        self.assertIn("OC_CORE=''", body)
        self.assertIn("OC_POWER=''", body)

    def test_oc_invalid_raises(self):
        for bad in (dict(oc_core="abc"), dict(oc_power="12.5"),
                    dict(oc_mem="8000x")):
            kw = dict(pool="p:1", wallet="W", algo="pearl", worker="",
                      template="peakminer", destdir="/d", binname="peakminer")
            kw.update(bad)
            with self.assertRaises(ValueError, msg=str(bad)):
                start_script_body(**kw)

    def test_oc_negative_core_allowed(self):
        # 降频(负值)也是合法锁频值
        body = start_script_body(
            pool="p:1", wallet="W", algo="pearl", worker="",
            template="peakminer", destdir="/d", binname="peakminer",
            oc_core="-200")
        self.assertIn("OC_CORE='-200'", body)

    def test_plan_passthrough(self):
        plan = _base(oc_core="1100", oc_mem="9000", oc_power="130")
        body = plan.files_put["/opt/miner/peakminer/start.sh"].decode()
        self.assertIn("OC_CORE='1100'", body)
        self.assertIn("OC_MEM='9000'", body)
        self.assertIn("OC_POWER='130'", body)


class TestOcModes(unittest.TestCase):
    """超频: 模式语义 + 单卡覆盖展开 (全部走矿工原生参数)."""

    def _body(self, cm="offset", mm="lock", pm="limit",
              c="150", m="810", p=""):
        return start_script_body(
            pool="p:1", wallet="W", algo="pearl", worker="",
            template="peakminer", destdir="/d", binname="peakminer",
            oc_core=c, oc_mem=m, oc_power=p,
            oc_core_mode=cm, oc_mem_mode=mm, oc_power_mode=pm)

    def test_default_flags(self):
        b = self._body(p="300")
        self.assertIn('_oc_fc="--gpu-core"', b)
        self.assertIn('_oc_fm="--gpu-lmem"', b)
        self.assertIn('_oc_fp="--gpu-power"', b)

    def test_core_fixed_uses_lcore(self):
        b = self._body(cm="fixed", c="1500")
        self.assertIn('fixed) _oc_fc="--gpu-lcore"', b)
        self.assertIn("OC_CORE_MODE='fixed'", b)

    def test_mem_offset_uses_gpu_mem(self):
        b = self._body(mm="offset", m="400")
        self.assertIn('offset) _oc_fm="--gpu-mem"', b)
        self.assertIn("OC_MEM_MODE='offset'", b)

    def test_off_mode_clears_flag(self):
        b = self._body(cm="off", mm="off", pm="off")
        self.assertIn('off)   _oc_fc=""', b)
        self.assertIn('off)    _oc_fm=""', b)
        self.assertIn('[ "$OC_POWER_MODE" != "off" ]', b)

    def test_per_gpu_override_supported(self):
        """单卡覆盖必须能展开成每卡列表."""
        b = self._body()
        self.assertIn("GPU_CORE=''", b)
        self.assertIn("GPU_MEM=''", b)
        self.assertIn("GPU_POWER=''", b)
        self.assertIn("_oc_expand()", b)
        # 展开时按卡数循环, 空槽用全局
        self.assertIn('cut -d, -f$((_i + 1))', b)
        self.assertIn('[ -z "$_v" ] && _v="$1"', b)

    def test_config_reads_gpu_lists(self):
        b = self._body()
        # 覆盖文件里 9 个键都要能读到 (含单卡列表)
        for k in ("CORE", "MEM", "POWER", "CORE_MODE", "MEM_MODE",
                  "POWER_MODE", "GPU_CORE", "GPU_MEM", "GPU_POWER"):
            self.assertIn("_v=$(_cfg %s)" % k, b)

    def test_invalid_mode_falls_back(self):
        b = self._body(cm="bogus", mm="bogus", pm="bogus")
        self.assertIn("OC_CORE_MODE='offset'", b)
        self.assertIn("OC_MEM_MODE='lock'", b)
        self.assertIn("OC_POWER_MODE='limit'", b)

    def test_bad_value_rejected(self):
        with self.assertRaises(ValueError):
            self._body(cm="offset", c="abc")

    def test_temp_protection_set(self):
        """过热保护必须设置, 且是 105°C (3070M 结温上限)。

        设太小 (如 85) 会在夏天正常挖矿时就误暂停 —— 实测满载已在 75°C 上下。
        """
        from imgtool.mining import TEMP_START_DEFAULT, TEMP_STOP_DEFAULT
        b = self._body()
        self.assertIn("--gpu-temp-stop 105", b)
        self.assertIn("--gpu-temp-start 95", b)
        self.assertEqual(TEMP_STOP_DEFAULT, 105)
        self.assertEqual(TEMP_START_DEFAULT, 95)

    def test_temp_stop_configurable(self):
        """过热保护温度可配置, 默认 105, 非法值拒绝."""
        from imgtool.mining import temp_stop_value

        def body(ts):
            return start_script_body(
                pool="p:1", wallet="W", algo="pearl", worker="",
                template="peakminer", destdir="/d", binname="peakminer",
                temp_stop=ts)

        self.assertIn("--gpu-temp-stop 105", body(""))      # 默认
        self.assertIn("--gpu-temp-stop 100 --gpu-temp-start 90", body("100"))
        self.assertIn("--gpu-temp-stop 110", body("110"))
        self.assertEqual(temp_stop_value("105"), 105)
        self.assertEqual(temp_stop_value(""), 105)
        self.assertEqual(temp_stop_value("105°C"), 105)
        for bad in ("abc", "200", "30", "0"):
            with self.assertRaises(ValueError):
                temp_stop_value(bad)

    def test_api_bound_to_localhost(self):
        """矿工 API 只听本地 —— 代理是本机读, 不需要暴露到局域网。"""
        b = self._body()
        self.assertIn("--api-port 127.0.0.1:4068", b)
        self.assertNotIn("--api-port 0.0.0.0:4068", b)

    def test_miner_output_redirected_to_log(self):
        """矿工输出必须重定向到 $LOG —— 丢了监控端就收不到实时日志.

        回归: 重写 start_script_body 时曾丢掉这个重定向, 矿工输出进了 journal,
        /var/lib/imgtool-logs/miner.log 不再增长, 监控端日志就此"停更"。
        """
        b = self._body()
        self.assertIn("LOG=${IMGTOOL_MINER_LOG:-/var/lib/imgtool-logs/miner.log}",
                      b)
        self.assertIn('exec ./peakminer $ARGS >> "$LOG" 2>&1', b)


class TestShellRuntime(unittest.TestCase):
    """生成的脚本在真实 POSIX shell 下可解析、可运行 (dash, 接近 busybox ash).

    无 nvidia-smi 的环境下 OC 块应优雅跳过; 看门狗循环应能拉起矿工.
    """

    @classmethod
    def setUpClass(cls):
        import shutil as _sh
        if not _sh.which("dash"):
            raise unittest.SkipTest("无 dash")
        import tempfile as _tf
        import os as _os
        from imgtool.mining import _WATCHDOG_BODY
        cls.dir = _tf.mkdtemp(prefix="imgtool-shell-")
        # 假矿工 (可执行 shell 脚本, 模拟跑一下就退出 → 供看门狗循环)
        cls.binpath = _os.path.join(cls.dir, "peakminer")
        with open(cls.binpath, "w", newline="\n") as f:
            f.write("#!/bin/sh\necho MINER-RAN $@\n")
        cls.start = start_script_body(
            pool="stratum+tcp://p:1", wallet="WAL", algo="pearl",
            worker="rig-01", template="peakminer",
            destdir=cls.dir.replace("\\", "/"),   # dash 要 POSIX 路径
            binname="peakminer",
            oc_core="1200", oc_mem="8500", oc_power="150")
        cls.start_path = _os.path.join(cls.dir, "start.sh")
        with open(cls.start_path, "w", newline="\n") as f:
            f.write(cls.start)
        cls.watchdog = _WATCHDOG_BODY.format(start=cls.start_path.replace("\\", "/"))
        cls.wd_path = _os.path.join(cls.dir, "watchdog.sh")
        with open(cls.wd_path, "w", newline="\n") as f:
            f.write(cls.watchdog)

    @classmethod
    def tearDownClass(cls):
        import shutil as _sh
        _sh.rmtree(cls.dir, ignore_errors=True)

    def _dash(self, *args, **kw):
        import os
        import subprocess
        # 生成的 start.sh 会把矿工输出重定向到 $LOG (默认 /var/lib/imgtool-logs,
        # 测试环境不可写) → 指到临时目录
        env = dict(kw.pop("env", None) or os.environ)
        env.setdefault("IMGTOOL_MINER_LOG",
                       os.path.join(self.dir, "miner.log").replace("\\", "/"))
        # 测试环境没有 nvidia-smi, 否则"等驱动门禁"会等满 15 分钟
        env.setdefault("IMGTOOL_SKIP_DRIVER_WAIT", "1")
        return subprocess.run(list(args), capture_output=True, text=True,
                              timeout=30, env=env, **kw)

    def test_scripts_parse(self):
        import shutil
        for f in (self.start_path, self.wd_path):
            r = self._dash(shutil.which("dash"), "-n", f)
            self.assertEqual(r.returncode, 0, f"{f}: {r.stderr}")

    def _log_text(self):
        """读 start.sh 重定向出来的矿工日志 (输出现在落文件, 不再进 stdout)."""
        import os
        p = os.path.join(self.dir, "miner.log")
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError:
            return ""

    def test_start_runs_miner_oc_skipped(self):
        import os
        import shutil
        p = os.path.join(self.dir, "miner.log")
        if os.path.exists(p):
            os.remove(p)
        r = self._dash(shutil.which("dash"), self.start_path)
        self.assertEqual(r.returncode, 0, r.stderr)
        # 矿工真的被执行, 且输出被重定向进了日志文件 (监控端靠它上报)
        self.assertIn("MINER-RAN", self._log_text())

    def test_oc_global_and_per_gpu_expansion(self):
        """行为级: 假 nvidia-smi (8卡) + 覆盖文件 → 展开成每卡列表.

        全局 核心150/显存810/功耗300; 覆盖 GPU2核心=100 / GPU5显存=900 /
        GPU0功耗=280 → 期望 --gpu-core 150,150,100,150,150,150,150,150 等。
        """
        import os
        import shutil
        import subprocess
        bindir = os.path.join(self.dir, "bin")
        os.makedirs(bindir, exist_ok=True)
        fake = os.path.join(bindir, "nvidia-smi")
        with open(fake, "w", newline="\n") as f:
            f.write("#!/bin/sh\n")
            f.write('case "$*" in *--query-gpu=index*) '
                    'for i in 0 1 2 3 4 5 6 7; do echo $i; done; exit 0;; esac\n')
            f.write("exit 0\n")
        os.chmod(fake, 0o755)
        conf = os.path.join(self.dir, "oc.conf").replace("\\", "/")
        with open(conf, "w", newline="\n") as f:
            f.write("CORE=150\nMEM=810\nPOWER=300\n"
                    "GPU_CORE=,,100\nGPU_MEM=,,,,,900\nGPU_POWER=280\n")
        env = dict(os.environ)
        env["PATH"] = bindir + os.pathsep + env.get("PATH", "")
        env["IMGTOOL_OC_CONF"] = conf
        # 输出重定向目标要可写 (默认 /var/lib/imgtool-logs 测试环境不存在)
        env["IMGTOOL_MINER_LOG"] = os.path.join(
            self.dir, "miner.log").replace("\\", "/")
        env["IMGTOOL_SKIP_DRIVER_WAIT"] = "1"
        r = subprocess.run([shutil.which("dash"), self.start_path],
                           capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = self._log_text()
        # 全局值来自覆盖文件 (150/810/300), 单卡槽位被替换
        self.assertIn("--gpu-core 150,150,100,150,150,150,150,150", out)
        self.assertIn("--gpu-lmem 810,810,810,810,810,900,810,810", out)
        self.assertIn("--gpu-power 280,280,280,280,280,280,280,280", out)

    def test_watchdog_relaunches(self):
        import os
        import shutil
        import subprocess
        import tempfile
        import time
        # 日志路径可用环境变量覆盖 (避免 MSYS /tmp 与 Windows 路径映射歧义)
        log = os.path.join(tempfile.gettempdir(),
                           "imgtool-miner-test.log").replace("\\", "/")
        if os.path.exists(log):
            os.remove(log)
        env = dict(os.environ, IMGTOOL_MINER_LOG=log,
                   IMGTOOL_SKIP_DRIVER_WAIT="1")
        p = subprocess.Popen([shutil.which("dash"), self.wd_path],
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, env=env)
        try:
            time.sleep(2.5)
        finally:
            p.kill()
            p.wait(timeout=10)
        self.assertTrue(os.path.exists(log), f"看门狗未产生日志: {log}")
        with open(log, encoding="utf-8", errors="replace") as f:
            content = f.read()
        self.assertIn("拉起矿工", content)
        self.assertIn("MINER-RAN", content)       # 第一轮已真实拉起
        self.assertIn("15s 后重启", content)       # 退出处理已走通, 在等下一轮


if __name__ == "__main__":
    unittest.main()
