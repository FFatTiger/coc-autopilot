#!/usr/bin/env python3
"""CoC 线上消息的加解密（XSalsa20，线上不带 MAC）—— 纯 Python，无原生依赖。

模型见 docs/protocol.md §3.1，由 tools/hook_w.js 的实测输出逐字节验证：

    S      = xsalsa20(key32, nonce24, bodyLen + 16)     # 计数器从 0 起（LE64）
    fields = (16×0x00 ‖ body) XOR S，去掉前 16 字节      # == body XOR S[16:]，再去掉 16 字节
    body   = S[16:32] ‖ (fields XOR S[32:])

用法：
    from coc_wire import encrypt, decrypt, macslot_ok, frame, split_frames
    fields, slot = decrypt(body, key, nonce)
    body = encrypt(fields, key, nonce)
"""
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import xsalsa                                                       # noqa: E402


def keystream(key, nonce24, body_len):
    return xsalsa.xsalsa20_stream(key, nonce24, body_len + 16)


def decrypt(body, key, nonce24):
    """线上 body → (fields, MAC 槽解密结果)。槽恒为 16 个 0、游戏不校验。"""
    if len(body) < 16:
        raise ValueError("body 比 16 字节还短")
    S = keystream(key, nonce24, len(body))
    full = bytes(a ^ b for a, b in zip(b"\x00" * 16 + body, S))[16:]
    return full[16:], full[:16]


def encrypt(fields, key, nonce24):
    """fields → 线上 body（前 16 字节是 keystream[16:32]，不是 MAC）。"""
    S = keystream(key, nonce24, 16 + len(fields))
    return S[16:32] + bytes(a ^ b for a, b in zip(fields, S[32:]))


def macslot_ok(body, key, nonce24):
    """body[0:16] == S[16:32] ⇒ 手上的 key+nonce 就是这条路用的那一对（免费的真值判据）。"""
    S = keystream(key, nonce24, len(body))
    return S[16:32] == body[:16]


def nonce_add(nonce24, delta):
    """把 24 字节 nonce 当小端整数加 delta（实测的递推方式见 protocol.md §11）。"""
    v = (int.from_bytes(nonce24, "little") + delta) & ((1 << 192) - 1)
    return v.to_bytes(24, "little")


def nonce_delta(a, b):
    return int.from_bytes(b, "little") - int.from_bytes(a, "little")


def frame(msg_id, body, unk=0):
    """[BE16 id][BE24 len][BE16 unk][body]"""
    return struct.pack(">H", msg_id) + len(body).to_bytes(3, "big") + struct.pack(">H", unk) + body


def split_frames(stream, skip_leading_zero=True):
    """拼好的字节流 → [(off, id, body, unk)]；尾部残帧不吐。"""
    i = 0
    if skip_leading_zero:
        while i + 7 <= len(stream) and stream[i:i + 7] == b"\x00" * 7:
            i += 7
    out = []
    while i + 7 <= len(stream):
        mid = struct.unpack_from(">H", stream, i)[0]
        blen = int.from_bytes(stream[i + 2:i + 5], "big")
        unk = struct.unpack_from(">H", stream, i + 5)[0]
        if blen > 400000 or i + 7 + blen > len(stream):
            break
        out.append((i, mid, stream[i + 7:i + 7 + blen], unk))
        i += 7 + blen
    return out


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="用给定的 key/nonce 解一条 body（十六进制）")
    ap.add_argument("--key", required=True, help="32 字节，hex")
    ap.add_argument("--nonce", required=True, help="24 字节，hex")
    ap.add_argument("--body", required=True, help="线上 body，hex")
    a = ap.parse_args()
    fields, slot = decrypt(bytes.fromhex(a.body), bytes.fromhex(a.key), bytes.fromhex(a.nonce))
    print("mac slot :", slot.hex(), "(要全 0 才对)")
    print("fields   :", fields.hex())
    print("ascii    :", "".join(chr(c) if 32 <= c < 127 else "." for c in fields[:200]))
