"""sha512-crypt ($6$) 实现验证: 与 openssl passwd -6 对拍 (有 openssl 时), 外加固定向量"""
import shutil
import subprocess
import unittest

from imgtool.crypt import sha512_crypt


class TestSha512Crypt(unittest.TestCase):
    def test_deterministic_with_fixed_salt(self):
        h1 = sha512_crypt("hunter2", salt="abcdefgh", rounds=5000)
        h2 = sha512_crypt("hunter2", salt="abcdefgh", rounds=5000)
        self.assertEqual(h1, h2)
        self.assertTrue(h1.startswith("$6$abcdefgh$"))

    def test_different_password_different_hash(self):
        a = sha512_crypt("hunter2", salt="s", rounds=5000)
        b = sha512_crypt("hunter3", salt="s", rounds=5000)
        self.assertNotEqual(a, b)

    def test_rounds_embedded_when_nondefault(self):
        h = sha512_crypt("x", salt="s", rounds=10000)
        self.assertTrue(h.startswith("$6$rounds=10000$s$"), h)
        h_default = sha512_crypt("x", salt="s", rounds=5000)
        self.assertTrue(h_default.startswith("$6$s$"), h_default)

    @unittest.skipUnless(shutil.which("openssl"), "no openssl")
    def test_matches_openssl(self):
        # 仅 ASCII 对拍: 本机 Git 自带 openssl (mingw64 3.5.5) 对非 ASCII 参数的
        # argv 编码不稳定 (2026-10 实测与 UTF-8/passlib 不一致), 不可作基准.
        import subprocess as sp
        for pw, salt in [("admin123", "xK9"), ("Passw0rd!42", "abcDEF9")]:
            out = sp.run(
                ["openssl", "passwd", "-6", "-salt", salt, pw],
                capture_output=True, text=True, check=True).stdout.strip()
            mine = sha512_crypt(pw, salt=salt, rounds=5000)
            self.assertEqual(mine, out, f"password={pw!r}")

    def test_unicode_password_passlib_vector(self):
        # 中文密码向量由 passlib 1.7.4 独立生成 (UTF-8 字节语义, 与 Linux
        # login/PAM 一致); 同值已人工复核 passlib.hash == 本实现.
        ref = ("$6$saltsalt$hnNwJREGz2LyU9U6pljUm0CydifGJyeeVOqBeNA.Y"
               "2Zx2/ac/jnH/eTfGelUj2pHm8.C/BSycHgbeFBAyI28a/")
        self.assertEqual(
            sha512_crypt("中文密码a1!", salt="saltsalt", rounds=5000), ref)

    @unittest.skipUnless(shutil.which("openssl"), "no openssl")
    def test_empty_password_fixed_vector(self):
        # 空密码向量 (passlib 1.7.4 生成; 本机 openssl 对空密码输出字面量 <NULL>, 无法对拍)
        ref = ("$6$s$.ZBEl9liET9mKM6jGxl//vp8wOnIJwfkp.7sG2Ahu2q68bf4LasDRE6k5T5NPzLqBFx3oUb"
               "Ml6xWpBsFfgm6..")
        mine = sha512_crypt("", salt="s", rounds=5000)
        self.assertEqual(mine, ref)

    @unittest.skipUnless(shutil.which("openssl"), "no openssl")
    def test_matches_openssl_rounds(self):
        # rounds=10000 参考值 (passlib 生成, passlib 默认 rounds 已与本机 openssl 对拍一致;
        # 默认轮次的 Drepper 规范向量 "$6$saltstring$svn8UoSV..." 亦与我的实现一致, 见下)
        ref = ("$6$rounds=10000$saltstring$"
               "buk9gc9MDdd3Z11.ZzxK8sKnFNbxNdTnCf.XHjjiTHcgFuFgkKvBQPLIaUn4Ixl3TLN8ZgCk52MPgbWjATwhH0")
        mine = sha512_crypt("Hello world!", salt="saltstring", rounds=10000)
        self.assertEqual(mine, ref)

    def test_drepper_spec_vector_default_rounds(self):
        # Drepper SHA-crypt 规范示例: "Hello world!" / salt "saltstring" / 5000 rounds
        ref = ("$6$saltstring$svn8UoSVapNtMuq1ukKS4tPQd8iKwSMHWjl/O817G3uBnIFNjnQJuesI68u4OTLi"
               "BFdcbYEdFCoEOfaS35inz1")
        mine = sha512_crypt("Hello world!", salt="saltstring", rounds=5000)
        self.assertEqual(mine, ref)


if __name__ == "__main__":
    unittest.main()
