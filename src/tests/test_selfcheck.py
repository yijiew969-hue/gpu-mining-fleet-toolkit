"""产物自检 (selfcheck): 用"真实的坏镜像内容"当用例.

这些用例直接取自工具曾产出的坏镜像 (ubuntu-...-customized.img),
确保自检能拦住同类问题, 不再出门。
"""
import unittest

from imgtool.selfcheck import (check_fstab, check_journald, check_netplan,
                               check_start_script, check_files, summarize)


def _levels(res):
    return {lv for lv, _ in res}


class TestStartScript(unittest.TestCase):
    def test_peakminer_wrong_flags_caught(self):
        # 工具曾经的写法: xmrig 风格 -o/-u (PeakMiner 不认)
        body = ('#!/bin/sh\nPOOL=p\nMUSER=m\n'
                'cd /opt/miner/peakminer\nexec ./peakminer '
                '--coin "$ALGO" -o "$POOL" -u "$MUSER"\n')
        res = check_start_script(body, "peakminer")
        self.assertIn("error", _levels(res))
        self.assertTrue(any("-o" in m or "--url" in m for _, m in res))

    def test_peakminer_correct_ok(self):
        body = ('#!/bin/sh\nARGS="--coin $ALGO --url $POOL --user $MUSER"\n'
                '[ -n "$OC_CORE" ] && ARGS="$ARGS --gpu-core $OC_CORE"\n'
                'exec ./peakminer $ARGS\n')
        res = check_start_script(body, "peakminer")
        self.assertNotIn("error", _levels(res))

    def test_lgc_absolute_lock_caught(self):
        # 历史 bug: 把"核心偏移"当"绝对锁频"用
        body = ('#!/bin/sh\nexec ./peakminer --url p --user u\n'
                'nvidia-smi -i 0 -lgc 150,150\n')
        res = check_start_script(body, "peakminer")
        self.assertIn("error", _levels(res))

    def test_unreplaced_placeholder_caught(self):
        res = check_start_script("exec ./miner --url {pool}\n", "peakminer")
        self.assertIn("error", _levels(res))

    def test_no_exec_caught(self):
        res = check_start_script("#!/bin/sh\necho hi\n", "peakminer")
        self.assertIn("error", _levels(res))


class TestNetplan(unittest.TestCase):
    def test_hardcoded_eth0_warned(self):
        y = ('network:\n  version: 2\n  ethernets:\n    imgtool-eth:\n'
             '      match:\n        name: "eth0"\n      dhcp4: false\n')
        res = check_netplan(y)
        self.assertIn("warn", _levels(res))

    def test_bad_dns_caught(self):
        # 曾出现 114.114.11 (截断)
        y = ('network:\n  version: 2\n  ethernets:\n    e:\n'
             '      match:\n        name: "en*"\n'
             '      nameservers:\n        addresses:\n          - 114.114.11\n')
        res = check_netplan(y)
        self.assertIn("error", _levels(res))

    def test_wildcard_ok(self):
        y = ('network:\n  version: 2\n  ethernets:\n    e:\n'
             '      match:\n        name: "en*,eth*"\n      dhcp4: false\n'
             '      nameservers:\n        addresses:\n          - 223.5.5.5\n')
        res = check_netplan(y)
        self.assertNotIn("error", _levels(res))
        self.assertNotIn("warn", _levels(res))


class TestJournaldFstab(unittest.TestCase):
    def test_volatile_warned(self):
        self.assertIn("warn", _levels(check_journald("[Journal]\nStorage=volatile\n")))

    def test_persistent_ok(self):
        self.assertNotIn("warn", _levels(
            check_journald("[Journal]\nStorage=persistent\nSystemMaxUse=96M\n")))

    def test_small_tmp_warned(self):
        res = check_fstab("LABEL=x / ext4 noatime 0 1\n"
                          "tmpfs /tmp tmpfs defaults,size=64M 0 0\n")
        self.assertIn("warn", _levels(res))

    def test_var_log_tmpfs_warned(self):
        res = check_fstab("tmpfs /var/log tmpfs defaults,size=32M 0 0\n")
        self.assertIn("warn", _levels(res))

    def test_big_tmp_ok(self):
        res = check_fstab("tmpfs /tmp tmpfs defaults,size=1G 0 0\n")
        self.assertNotIn("warn", _levels(res))


class TestSummary(unittest.TestCase):
    def test_check_files_dispatch(self):
        files = {
            "/opt/miner/peakminer/start.sh":
                "exec ./peakminer --coin $ALGO -o $POOL -u $MUSER\n",
            "/etc/systemd/journald.conf": "[Journal]\nStorage=volatile\n",
        }
        res = check_files(files)
        e, w = summarize(res)
        self.assertGreaterEqual(e, 1)     # 模板错
        self.assertGreaterEqual(w, 1)     # journald


if __name__ == "__main__":
    unittest.main()
