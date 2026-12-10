#!/usr/bin/env python3
"""XSalsa20 (+Poly1305) 纯 Python 实现 —— 让协议版不依赖 frida、也不依赖 libsodium。

CoC v19.100.1 的加解密（`libg.so+0x1C0DF9C`，见 docs/protocol.md §3.1）：

    S      = xsalsa20(key32, nonce24, bodyLen + 16)      # 计数器从 0 起（LE64）
    fields = (16×0x00 ‖ body) XOR S 去掉前 16 字节
    body   = S[16:32] ‖ (fields XOR S[32:])

`--selftest` 跑固定 KAT（来自 libsodium `crypto_stream_xsalsa20`，key=00..1f,
nonce=00..17），装了 libsodium 的机器上再顺手做 20 组随机交叉验证。
"""
import struct

SIGMA = b"expand 32-byte k"

def _rotl(v, c):
    return ((v << c) | (v >> (32 - c))) & 0xFFFFFFFF

def _rounds(x):
    x = list(x)
    for _ in range(10):
        # column round
        x[ 4] ^= _rotl((x[ 0] + x[12]) & 0xFFFFFFFF, 7)
        x[ 8] ^= _rotl((x[ 4] + x[ 0]) & 0xFFFFFFFF, 9)
        x[12] ^= _rotl((x[ 8] + x[ 4]) & 0xFFFFFFFF, 13)
        x[ 0] ^= _rotl((x[12] + x[ 8]) & 0xFFFFFFFF, 18)
        x[ 9] ^= _rotl((x[ 5] + x[ 1]) & 0xFFFFFFFF, 7)
        x[13] ^= _rotl((x[ 9] + x[ 5]) & 0xFFFFFFFF, 9)
        x[ 1] ^= _rotl((x[13] + x[ 9]) & 0xFFFFFFFF, 13)
        x[ 5] ^= _rotl((x[ 1] + x[13]) & 0xFFFFFFFF, 18)
        x[14] ^= _rotl((x[10] + x[ 6]) & 0xFFFFFFFF, 7)
        x[ 2] ^= _rotl((x[14] + x[10]) & 0xFFFFFFFF, 9)
        x[ 6] ^= _rotl((x[ 2] + x[14]) & 0xFFFFFFFF, 13)
        x[10] ^= _rotl((x[ 6] + x[ 2]) & 0xFFFFFFFF, 18)
        x[ 3] ^= _rotl((x[15] + x[11]) & 0xFFFFFFFF, 7)
        x[ 7] ^= _rotl((x[ 3] + x[15]) & 0xFFFFFFFF, 9)
        x[11] ^= _rotl((x[ 7] + x[ 3]) & 0xFFFFFFFF, 13)
        x[15] ^= _rotl((x[11] + x[ 7]) & 0xFFFFFFFF, 18)
        # row round
        x[ 1] ^= _rotl((x[ 0] + x[ 3]) & 0xFFFFFFFF, 7)
        x[ 2] ^= _rotl((x[ 1] + x[ 0]) & 0xFFFFFFFF, 9)
        x[ 3] ^= _rotl((x[ 2] + x[ 1]) & 0xFFFFFFFF, 13)
        x[ 0] ^= _rotl((x[ 3] + x[ 2]) & 0xFFFFFFFF, 18)
        x[ 6] ^= _rotl((x[ 5] + x[ 4]) & 0xFFFFFFFF, 7)
        x[ 7] ^= _rotl((x[ 6] + x[ 5]) & 0xFFFFFFFF, 9)
        x[ 4] ^= _rotl((x[ 7] + x[ 6]) & 0xFFFFFFFF, 13)
        x[ 5] ^= _rotl((x[ 4] + x[ 7]) & 0xFFFFFFFF, 18)
        x[11] ^= _rotl((x[10] + x[ 9]) & 0xFFFFFFFF, 7)
        x[ 8] ^= _rotl((x[11] + x[10]) & 0xFFFFFFFF, 9)
        x[ 9] ^= _rotl((x[ 8] + x[11]) & 0xFFFFFFFF, 13)
        x[10] ^= _rotl((x[ 9] + x[ 8]) & 0xFFFFFFFF, 18)
        x[12] ^= _rotl((x[15] + x[14]) & 0xFFFFFFFF, 7)
        x[13] ^= _rotl((x[12] + x[15]) & 0xFFFFFFFF, 9)
        x[14] ^= _rotl((x[13] + x[12]) & 0xFFFFFFFF, 13)
        x[15] ^= _rotl((x[14] + x[13]) & 0xFFFFFFFF, 18)
    return x

def _state(key, in16):
    """16 words: sigma0..3, k0..3, in0..3, k4..7  (nacl order)"""
    k = struct.unpack("<8I", key)
    n = struct.unpack("<4I", in16)
    s = struct.unpack("<4I", SIGMA)
    return [s[0], k[0], k[1], k[2], k[3], s[1], n[0], n[1],
            n[2], n[3], s[2], k[4], k[5], k[6], k[7], s[3]]

def salsa20_block(key, in16):
    """64-byte Salsa20 keystream block (with final feed-forward)."""
    x = _state(key, in16)
    y = _rounds(x)
    out = [(a + b) & 0xFFFFFFFF for a, b in zip(y, x)]
    return struct.pack("<16I", *out)

def core_salsa20(key, in16):
    """The stripped 20-round core WITHOUT feed-forward (what libg 0x1C0D690 does
    for the w4==0 path? -> nacl core adds feed-forward; kept for reference)."""
    y = _rounds(_state(key, in16))
    return struct.pack("<16I", *[v & 0xFFFFFFFF for v in y])

def hsalsa20(key, in16):
    """HSalsa20: 32-byte output, no feed-forward, picks x0,x5,x10,x15,x6,x7,x8,x9."""
    x = _state(key, in16)
    y = _rounds(x)
    return struct.pack("<8I", y[0], y[5], y[10], y[15], y[6], y[7], y[8], y[9])

def xsalsa20_stream(key, nonce24, length, ic=0):
    """XSalsa20 keystream, counter starts at `ic`, little-endian 64-bit counter."""
    if len(key) != 32: raise ValueError("key must be 32 bytes")
    if len(nonce24) != 24: raise ValueError("nonce must be 24 bytes")
    subkey = hsalsa20(key, nonce24[:16])
    n8 = nonce24[16:24]
    out = bytearray()
    ctr = ic
    while len(out) < length:
        blk = salsa20_block(subkey, n8 + struct.pack("<Q", ctr))
        out += blk
        ctr = (ctr + 1) & 0xFFFFFFFFFFFFFFFF
    return bytes(out[:length])

def xsalsa20_xor(data, key, nonce24, ic=0):
    ks = xsalsa20_stream(key, nonce24, len(data), ic)
    return bytes(a ^ b for a, b in zip(data, ks))

# ---- poly1305 (for completeness / possible MAC check) ----
def poly1305(msg, key32):
    r = int.from_bytes(key32[:16], "little") & 0x0FFFFFFC0FFFFFFC0FFFFFFC0FFFFFFF
    s = int.from_bytes(key32[16:32], "little")
    p = (1 << 130) - 5
    acc = 0
    for i in range(0, len(msg), 16):
        chunk = msg[i:i+16]
        n = int.from_bytes(chunk + b"\x01", "little")
        acc = ((acc + n) * r) % p
    return ((acc + s) & ((1 << 128) - 1)).to_bytes(16, "little")


KAT_KEY = bytes(range(32))
KAT_NONCE = bytes(range(24))
KAT_STREAM = bytes.fromhex("7cb660afdd9ec6468f57dd6d2433f93428fd82cd7386c5471a24d8ad2a525b6e5eff384fc7caa210bb3c8f3e688f4a9752a546df8c253fef17a2679455c7a1e183dbf5d545b0f502b98de0997a66ab432341689ff397dc4fbc1f27bd1a6197f5")


def selftest():
    ok = True
    got = xsalsa20_stream(KAT_KEY, KAT_NONCE, len(KAT_STREAM))
    if got != KAT_STREAM:
        ok = False
        print("[FAIL] KAT mismatch")
        print("  want", KAT_STREAM[:32].hex())
        print("  got ", got[:32].hex())
    else:
        print("[ok] KAT (libsodium crypto_stream_xsalsa20) %d/%d bytes"
              % (len(KAT_STREAM), len(KAT_STREAM)))
    try:
        import ctypes as C
        import os as _os
        lib = C.CDLL("libsodium.so.23")
        lib.sodium_init()
        lib.crypto_stream_xsalsa20.restype = C.c_int
        lib.crypto_stream_xsalsa20.argtypes = [C.c_char_p, C.c_ulonglong, C.c_char_p, C.c_char_p]
        bad = 0
        for t in range(20):
            k, n, ln = _os.urandom(32), _os.urandom(24), t * 41 + 1
            buf = C.create_string_buffer(4096)
            lib.crypto_stream_xsalsa20(buf, ln, n, k)
            bad += buf.raw[:ln] != xsalsa20_stream(k, n, ln)
        ok = ok and bad == 0
        print("[%s] libsodium 随机交叉验证 20 组，失配 %d" % ("ok" if bad == 0 else "FAIL", bad))
    except OSError:
        print("[--] 本机没有 libsodium.so.23，跳过交叉验证（KAT 已经够了）")
    return 0 if ok else 1


if __name__ == "__main__":
    import sys as _sys
    if "--selftest" in _sys.argv:
        _sys.exit(selftest())
    print(__doc__)
