"""预设保存/读取 (用户名+密码+全部定制项).

密码用 Windows DPAPI 加密 (绑定当前系统用户), 磁盘上不落明文.
RED: 先写测试.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

from imgtool.presets import (PresetError, delete_preset, load_preset,
                             preset_path, save_preset)


class TestPresets(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="imgtool-preset-")
        self.path = os.path.join(self.dir, "presets.json")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_roundtrip(self):
        save_preset({"username": "admin", "password": "S3cret!pw",
                     "expand_pct": 50, "iface": "eth0",
                     "ko_files": ["C:/m.ko"]}, path=self.path)
        out = load_preset(path=self.path)
        self.assertEqual(out["username"], "admin")
        self.assertEqual(out["password"], "S3cret!pw")
        self.assertEqual(out["expand_pct"], 50)
        self.assertEqual(out["ko_files"], ["C:/m.ko"])

    def test_no_plaintext_password_on_disk(self):
        save_preset({"username": "admin", "password": "S3cret!pw"},
                    path=self.path)
        raw = open(self.path, "rb").read()
        self.assertNotIn(b"S3cret!pw", raw)
        doc = json.loads(raw.decode())
        # 多槽结构: slots.<名>.<字段>
        slot = doc["slots"][doc["active"]]
        self.assertTrue(slot.get("protected"), "Windows 上应标记 DPAPI 加密")
        self.assertNotIn("password", slot)

    def test_missing_returns_none(self):
        self.assertIsNone(load_preset(path=os.path.join(self.dir, "none.json")))

    def test_corrupt_raises(self):
        with open(self.path, "w") as f:
            f.write("{ not json !!")
        with self.assertRaises(PresetError):
            load_preset(path=self.path)

    def test_delete(self):
        save_preset({"password": "x"}, path=self.path)
        self.assertTrue(delete_preset(path=self.path))
        self.assertIsNone(load_preset(path=self.path))
        self.assertFalse(delete_preset(path=self.path))

    @unittest.skipUnless(sys.platform == "win32", "DPAPI 为 Windows 专属")
    def test_dpapi_bound_to_user(self):
        """加密件必须真的不可读: 换解密路径/篡改密文应失败."""
        for attempt in range(3):            # 本机偶发文件锁 (全量并发时)
            try:
                save_preset({"password": "hunter22"}, path=self.path)
                break
            except PresetError:
                if attempt == 2:
                    raise
                import time as _t
                _t.sleep(0.7)
        doc = json.load(open(self.path, encoding="utf-8"))
        slot = doc["slots"][doc["active"]]
        enc = slot["password_enc"]
        self.assertNotIn("hunter22", enc)
        # 篡改密文 → PresetError
        slot["password_enc"] = enc[:-4] + "AAAA"
        json.dump(doc, open(self.path, "w", encoding="utf-8"))
        with self.assertRaises(PresetError):
            load_preset(path=self.path)

    def test_preset_path_default(self):
        p = preset_path()
        self.assertTrue(p.endswith("presets.json"))
        self.assertNotIn("SystemRoot", p)          # 不落 Windows 系统目录
        self.assertTrue(os.path.isabs(p))


class TestFullFieldCoverage(unittest.TestCase):
    """预设必须保存/还原**全部**定制项, 不只是账户密码.

    回归: `gui._apply_form` 曾把 sudo 写成了 `self.sudo` (变量名是 sudo_var),
    抛 AttributeError → 读预设时在账户之后中断, 后面的勾选框全部丢失
    (用户现象: 「预设只能存管理员账号密码」)。
    """

    def test_every_collected_field_is_resolvable(self):
        """_apply_form 里引用的每个属性都必须真实存在 (防改名漏改)."""
        import tkinter as tk
        try:
            root = tk.Tk(); root.withdraw()
        except Exception:
            self.skipTest("无图形环境")
        try:
            from imgtool.gui import App
            app = App()
            collected = app._collect_form()
            # 用一份「全字段」数据走 _apply_form, 不能抛异常
            payload = dict(collected)
            payload.update({
                "wear": True, "expand": True, "expand_pct": 80,
                "gpu_apt": True, "apt_mirror": "mirrors.tuna.tsinghua.edu.cn",
                "cloudinit_off": True, "out_path": "D:/o/x.img",
                "mine_enabled": True, "mine_wallet": "prl1TEST",
                "mine_oc_core": "180", "mine_oc_mem": "810",
                "monitor_enabled": True, "monitor_server": "192.168.2.152",
                "net_enabled": True, "ip": "192.168.2.12",
                "gateway": "192.168.2.1", "dns": "223.5.5.5",
                "hostname": "3070-12", "ssh_pw": False,
                "pkg_checked": ["C:/x/nvidia.run"],
                "ko_files": ["a.ko"], "fw_files": ["b.bin"],
                "username": "hhhq", "password": "pw123456", "sudo": False,
            })
            try:
                app._apply_form(payload)
            except AttributeError as e:
                self.fail(f"_apply_form 引用了不存在的控件属性: {e}")
            # 关键勾选项确实被还原
            self.assertTrue(app.wear_var.get())
            self.assertTrue(app.expand_var.get())
            self.assertEqual(app.expand_pct_var.get(), "80")
            self.assertTrue(app.gpu_apt_var.get())
            self.assertEqual(app.apt_mirror_var.get(),
                             "mirrors.tuna.tsinghua.edu.cn")
            self.assertTrue(app.mine_var.get())
            self.assertEqual(app.mine_wallet_var.get(), "prl1TEST")
            self.assertEqual(app.mine_oc_core_var.get(), "180")
            self.assertTrue(app.mon_var.get())
            self.assertEqual(app.mon_url_var.get(), "192.168.2.152")
            self.assertTrue(app.net_var.get())
            self.assertEqual(app.net_ip_var.get(), "192.168.2.12")
            self.assertEqual(app.net_hostname_var.get(), "3070-12")
            self.assertEqual(app.out_path_var.get(), "D:/o/x.img")
            self.assertFalse(app.ssh_pw_var.get())
            self.assertFalse(app.sudo_var.get())
            self.assertEqual(app.pkg_checked, {"C:/x/nvidia.run"})
            app.destroy(); root.destroy()
        finally:
            try:
                root.destroy()
            except Exception:
                pass

    def test_roundtrip_through_presets(self):
        """存→读→应用, 非账户字段必须原样回来."""
        import tkinter as tk
        try:
            root = tk.Tk(); root.withdraw()
        except Exception:
            self.skipTest("无图形环境")
        from imgtool.gui import App
        from imgtool import presets as _p
        app = App()
        try:
            app.wear_var.set(True)
            app.expand_var.set(True)
            app.expand_pct_var.set("75")
            app.mine_var.set(True)
            app.mine_wallet_var.set("prl1ROUNDTRIP")
            app.net_var.set(True)
            app.net_ip_var.set("192.168.2.99")
            app.out_path_var.set("D:/out/rt.img")
            saved = app._collect_form()

            tmp = os.path.join(tempfile.mkdtemp(), "p.json")
            _p.save_slot(saved, "往返", tmp)

            # 清空界面再读回
            app.wear_var.set(False); app.expand_var.set(False)
            app.mine_var.set(False); app.net_var.set(False)
            app.out_path_var.set("")
            app._apply_form(_p.load_slot("往返", tmp))

            self.assertTrue(app.wear_var.get())
            self.assertTrue(app.expand_var.get())
            self.assertEqual(app.expand_pct_var.get(), "75")
            self.assertTrue(app.mine_var.get())
            self.assertEqual(app.mine_wallet_var.get(), "prl1ROUNDTRIP")
            self.assertTrue(app.net_var.get())
            self.assertEqual(app.net_ip_var.get(), "192.168.2.99")
            self.assertEqual(app.out_path_var.get(), "D:/out/rt.img")
        finally:
            app.destroy(); root.destroy()


if __name__ == "__main__":
    unittest.main()
