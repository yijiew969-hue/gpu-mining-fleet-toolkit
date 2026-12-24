"""系统探测测试: OpenWrt 真实夹具 + 合成桩覆盖 Debian/systemd 场景."""
import unittest

from imgtool.inspect import inspect_system, parse_os_release, parse_passwd

have = __import__("os").path.exists("D:/imgtool-test/1.img")


class TestParsers(unittest.TestCase):
    def test_parse_os_release_quoted(self):
        d = parse_os_release('ID=ubuntu\nPRETTY_NAME="Ubuntu 24.04 LTS"\nVERSION_ID="24.04"\n')
        self.assertEqual(d["ID"], "ubuntu")
        self.assertEqual(d["PRETTY_NAME"], "Ubuntu 24.04 LTS")

    def test_parse_os_release_single_quote(self):
        d = parse_os_release("DISTRIB_ID='Ubuntu'\nID='debian'\n")
        self.assertEqual(d["ID"], "debian")

    def test_parse_passwd(self):
        text = "root:x:0:0:root:/root:/bin/bash\ndaemon:x:1:1::/usr/sbin:/usr/sbin/nologin\nadmin:x:1000:1000::/home/admin:/bin/bash\n"
        users = parse_passwd(text)
        self.assertEqual(users, [("root", 0), ("daemon", 1), ("admin", 1000)])


class FakeVol:
    def __init__(self, files: dict, dirs: set = None):
        self.files = {k: (v if isinstance(v, bytes) else v.encode())
                      for k, v in files.items()}
        self.dirs = dirs or set()

    def exists(self, p):
        return p in self.files or p in self.dirs or self.isdir(p)

    def isdir(self, p):
        pre = p.rstrip("/") + "/"
        return p in self.dirs or any(k.startswith(pre) for k in self.files)

    def listdir(self, p):
        pre = p.rstrip("/") + "/"
        out = set()
        for k in list(self.files) + list(self.dirs):
            if k.startswith(pre):
                out.add(k[len(pre):].split("/")[0])
        return sorted(out)

    def read_file(self, p):
        if p not in self.files:
            raise FileNotFoundError(p)
        return self.files[p]


class TestInspectSynthetic(unittest.TestCase):
    def _debian(self):
        return FakeVol({
            "/etc/os-release": 'ID=debian\nPRETTY_NAME="Debian GNU/Linux 12 (bookworm)"\nVERSION_ID="12"\n',
            "/usr/lib/systemd/systemd": b"\x7fELF",
            "/lib/systemd/system/ssh.service": b"[Unit]\n",
            "/etc/systemd/system/multi-user.target.wants/ssh.service": b"",  # 有链接=已启用
            "/usr/sbin/sshd": b"\x7fELF",
            "/usr/bin/sudo": b"\x7fELF",
            "/etc/group": "root:x:0:\nsudo:x:27:admin\nwheel:x:10:alice\n",
            "/etc/passwd": "root:x:0:0:root:/root:/bin/bash\nalice:x:1000:1000::/home/alice:/bin/bash\n",
            "/bin/bash": b"\x7fELF",
            "/usr/sbin/useradd": b"\x7fELF",
        }, dirs={"/etc/init.d"})

    def test_debian_systemd_detected(self):
        info = inspect_system(self._debian())
        self.assertEqual(info.distro_id, "debian")
        self.assertEqual(info.init, "systemd")
        self.assertEqual(info.ssh_server, "openssh")
        self.assertEqual(info.sshd_unit, "ssh.service")
        self.assertTrue(info.has_sudo)
        self.assertEqual(info.sudo_group, "sudo")   # sudo 优先于 wheel
        self.assertEqual(info.shell, "/bin/bash")
        self.assertEqual(info.next_uid, 1001)       # alice 占了 1000
        self.assertTrue(info.has_useradd)
        self.assertIn("已启用", info.ssh_enabled_hint)

    def test_ubuntu_rhel_unit_name_sshd(self):
        vol = self._debian()
        del vol.files["/lib/systemd/system/ssh.service"]
        vol.files["/lib/systemd/system/sshd.service"] = b"[Unit]\n"
        info = inspect_system(vol)
        self.assertEqual(info.sshd_unit, "sshd.service")

    def test_no_ssh_server(self):
        vol = FakeVol({
            "/etc/os-release": 'ID=debian\n',
            "/usr/lib/systemd/systemd": b"\x7fELF",
            "/etc/passwd": "root:x:0:0:root:/root:/bin/bash\n",
        }, dirs={"/etc/init.d"})
        info = inspect_system(vol)
        self.assertEqual(info.ssh_server, "")
        self.assertIn("未检测到", info.ssh_enabled_hint)

    def test_systemd_present_but_ssh_disabled(self):
        vol = self._debian()
        del vol.files["/etc/systemd/system/multi-user.target.wants/ssh.service"]
        info = inspect_system(vol)
        self.assertIn("未启用", info.ssh_enabled_hint)

    def test_alpine_openrc(self):
        vol = FakeVol({
            "/etc/alpine-release": "3.19.1\n",
            "/sbin/openrc-run": b"\x7fELF",
            "/etc/init.d/sshd": b"#!/sbin/openrc-run\n",
            "/usr/sbin/dropbear": b"\x7fELF",
            "/etc/passwd": "root:x:0:0:root:/root:/bin/ash\n",
            "/bin/ash": b"\x7fELF",
        })
        info = inspect_system(vol)
        self.assertEqual(info.distro_id, "alpine")
        self.assertEqual(info.init, "openrc")
        self.assertEqual(info.shell, "/bin/ash")

    def test_cloud_init_note(self):
        vol = self._debian()
        vol.dirs.add("/etc/cloud")
        info = inspect_system(vol)
        self.assertTrue(info.cloud_init)
        self.assertTrue(any("cloud-init" in n for n in info.notes))


@unittest.skipUnless(have, "需要 OpenWrt 夹具")
class TestInspectOpenWrt(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from imgtool.ext4read import Ext4Volume
        cls.vol = Ext4Volume("D:/imgtool-test/1.img")
        cls.info = inspect_system(cls.vol)

    def test_openwrt_detected(self):
        self.assertEqual(self.info.distro_id, "openwrt")

    def test_procd_init(self):
        self.assertEqual(self.info.init, "procd")

    def test_dropbear(self):
        self.assertEqual(self.info.ssh_server, "dropbear")

    def test_no_sudo(self):
        self.assertFalse(self.info.has_sudo)

    def test_shell_ash(self):
        self.assertEqual(self.info.shell, "/bin/ash")

    def test_root_only_uid(self):
        # OpenWrt 系统账户 uid 都 <1000 或 65534(nobody); 1000+ 应无占用
        users = dict(self.info.existing_users)
        high = [u for _, u in self.info.existing_users if 1000 <= u < 65000]
        self.assertEqual(high, [])
        self.assertIn("root", users)
        self.assertEqual(self.info.next_uid, 1000)

    def test_passwd_root_exists(self):
        names = [n for n, _ in self.info.existing_users]
        self.assertIn("root", names)


if __name__ == "__main__":
    unittest.main()
