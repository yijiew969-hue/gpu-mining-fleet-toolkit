"""sha512-crypt ($6$) 纯 Python 实现 (glibc 兼容, 与 openssl passwd -6 对拍).

算法依据 Ulrich Drepper 的 SHA-crypt 规范; 编码为 crypt 系 little-endian base64。
"""
from __future__ import annotations

import hashlib

_HASH64 = "./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"

# 最终摘要的字节转置表 (sha512-crypt 专用)
_TRANSPOSE_512 = (
    42, 21, 0, 1, 43, 22, 23, 2, 44, 45, 24, 3, 4, 46, 25, 26,
    5, 47, 48, 27, 6, 7, 49, 28, 29, 8, 50, 51, 30, 9, 10, 52,
    31, 32, 11, 53, 54, 33, 12, 13, 55, 34, 35, 14, 56, 57, 36, 15,
    16, 58, 37, 38, 17, 59, 60, 39, 18, 19, 61, 40, 41, 20, 62, 63,
)


def _repeat(data: bytes, n: int) -> bytes:
    if n <= 0:
        return b""
    return (data * (n // len(data) + 1))[:n]


def _b64_encode_little(source: bytes) -> str:
    """crypt 系 base64 (小端位序, 无填充)."""
    out = []
    it = iter(source)
    chunks, tail = divmod(len(source), 3)
    for _ in range(chunks):
        v1 = next(it)
        v2 = next(it)
        v3 = next(it)
        out.append(_HASH64[v1 & 0x3F])
        out.append(_HASH64[((v2 & 0x0F) << 2) | (v1 >> 6)])
        out.append(_HASH64[((v3 & 0x03) << 4) | (v2 >> 4)])
        out.append(_HASH64[v3 >> 2])
    if tail == 1:
        v1 = next(it)
        out.append(_HASH64[v1 & 0x3F])
        out.append(_HASH64[v1 >> 6])
    elif tail == 2:
        v1 = next(it)
        v2 = next(it)
        out.append(_HASH64[v1 & 0x3F])
        out.append(_HASH64[((v2 & 0x0F) << 2) | (v1 >> 6)])
        out.append(_HASH64[v2 >> 4])
    return "".join(out)


def sha512_crypt(password: str, salt: str, rounds: int = 5000) -> str:
    """返回 glibc 风格 $6$ 哈希串.

    password: 明文 (按 UTF-8 编码)
    salt:     1..16 字符 (超出截断, 含 $ 需自行避免)
    rounds:   1000..999999999; 5000 为默认且省略前缀
    """
    pwd = password.encode("utf-8")
    if b"\x00" in pwd:
        raise ValueError("password contains NUL")
    salt = salt.encode("ascii", "replace")[:16]
    if not salt:
        raise ValueError("empty salt")
    if not (1000 <= rounds <= 999999999):
        raise ValueError("rounds out of range")
    if b"$" in salt:
        raise ValueError("salt contains $")

    sha = hashlib.sha512

    # digest B
    db = sha(pwd + salt + pwd).digest()

    # digest A
    a = sha(pwd + salt)
    a.update(_repeat(db, len(pwd)))
    i = len(pwd)
    while i:
        a.update(db if i & 1 else pwd)
        i >>= 1
    da = a.digest()

    # digest P / S
    dp = _repeat(sha(pwd * len(pwd)).digest(), len(pwd))
    ds = sha(salt * (16 + da[0])).digest()[:len(salt)]

    # digest C: rounds 轮
    dc = da
    i = 0
    while i < rounds:
        ctx = sha(dp if i & 1 else dc)
        if i % 3:
            ctx.update(ds)
        if i % 7:
            ctx.update(dp)
        ctx.update(dc if i & 1 else dp)
        dc = ctx.digest()
        i += 1

    transposed = bytes(dc[off] for off in _TRANSPOSE_512)
    checksum = _b64_encode_little(transposed)

    if rounds == 5000:
        return f"$6${salt.decode('ascii')}${checksum}"
    return f"$6$rounds={rounds}${salt.decode('ascii')}${checksum}"
