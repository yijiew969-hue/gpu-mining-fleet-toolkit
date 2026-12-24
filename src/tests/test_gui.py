"""GUI 冒烟测试: 窗口能建起来、fixture 数据能填充、不进 mainloop."""
import os
import unittest

SRC = "D:/imgtool-test/openwrt-ext4.img"
have = os.path.exists(SRC)


class TestGUISmoke(unittest.TestCase):
    def test_app_builds(self):
        from imgtool.gui import App
        app = App()
        try:
            app.update_idletasks()
            # 基本控件存在
            self.assertTrue(hasattr(app, "apply_btn"))
            self.assertTrue(hasattr(app, "drv_tree"))
            self.assertEqual(app.title(), "Linux 镜像定制工坊")
            # 计划描述纯函数
            from imgtool.plan import ChangePlan
            p = ChangePlan()
            p.dirs_mkdir = ["/home/admin"]
            p.files_put["/etc/x"] = b"y"
            p.symlinks["/a/b"] = "/c/d"
            p.ko_payloads = [("lib/modules/1/m.ko", "C:/m.ko")]
            p.files_rm = ["/etc/old.yaml"]
            lines = App._describe_plan(p)
            self.assertEqual(len(lines), 5)
            self.assertTrue(any("mkdir" in x for x in lines))
            self.assertTrue(any("注入" in x for x in lines))
            self.assertTrue(any("禁用" in x for x in lines))
            # 新增可选项控件
            for attr in ("net_hostname_var", "mine_var", "mine_bin_var",
                         "mine_pool_var", "mine_wallet_var",
                         "mine_watchdog_var", "mine_oc_core_var",
                         "mine_oc_mem_var", "mine_oc_power_var",
                         "_mining_bins"):
                self.assertTrue(hasattr(app, attr), attr)
            for attr in ("net_var", "net_ip_var", "expand_var", "wear_var",
                         "expand_pct_var", "preset_status",
                         "batch_btn", "slot_var", "slot_combo", "bottom_slot_combo",
                         "drv_pkg_tree", "refresh_pkg_btn", "pkg_checked"):
                self.assertTrue(hasattr(app, attr), attr)
            self.assertIsInstance(app._scanned_pkgs, list)
            # 批量对话框能建能关
            dlg = app.open_batch_dialog()
            try:
                dlg.update_idletasks()
                for attr in ("b_subnet_var", "b_start_var", "b_count_var",
                             "b_prefix_var", "b_host_var"):
                    self.assertTrue(hasattr(dlg, attr), attr)
            finally:
                dlg.destroy()
        finally:
            app.destroy()

    @unittest.skipUnless(have, "需要镜像夹具")
    def test_open_done_fills_ui(self):
        from imgtool.gui import App
        app = App()
        try:
            app.session.open(SRC)
            info = app.session.info
            app._open_done(info)          # 直接调用填充逻辑 (跳过线程)
            ov = app.ov_text.get("1.0", "end")
            self.assertIn("openwrt", ov)
            self.assertTrue(app.drv_tree.get_children())   # 驱动表非空
            self.assertTrue(app.catalog_tree.get_children())
            self.assertEqual(str(app.apply_btn["state"]), "normal")
        finally:
            app.session.close()
            app.destroy()


if __name__ == "__main__":
    unittest.main()
