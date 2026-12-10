#!/usr/bin/env python3
"""Analyse hook_w.js output: validate that pure-python XSalsa20 reproduces the
game's keystream bit-for-bit, and pin down the nonce sequence.

  wanalyze.py records.jsonl [--full]

For every W record (out, data, len, nonce24, key32) the hook gives us the inputs
AND the output of the stream cipher, so this is a self-contained proof:
    assert out == data XOR xsalsa20_stream(key, nonce, len)
"""
import base64
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import xsalsa


def b64d(s):
    if not s:
        return b""
    return base64.b64decode(s + "=" * (-len(s) % 4))


def main():
    path = sys.argv[1]
    full = "--full" in sys.argv
    recs = []
    for line in open(path):
        try:
            r = json.loads(line)
        except Exception:
            continue
        if r.get("ev") == "W":
            recs.append(r)
    print("W records:", len(recs))
    ok = bad = 0
    keys = {}
    for i, r in enumerate(recs):
        key = bytes.fromhex(r.get("key") or "")
        nonce = bytes.fromhex(r.get("nonce") or "")
        data = b64d(r.get("in"))
        out = b64d(r.get("out"))
        n = r.get("len", -1)
        if len(key) != 32 or len(nonce) != 24 or not data or not out:
            print("  [%3d] t=%-7s len=%-7s ret=%-10s SKIP (key=%d nonce=%d in=%d out=%d)"
                  % (i, r.get("t"), n, r.get("ret"), len(key), len(nonce), len(data), len(out)))
            continue
        keys.setdefault(key.hex(), []).append(i)
        s = xsalsa.xsalsa20_stream(key, nonce, n)
        got = bytes(a ^ b for a, b in zip(data, s))
        same = got == out
        ok += same
        bad += (not same)
        tag_ok = (s[16:32] == data[:16])  # 线上 body 前 16 字节 == keystream[16:32]（MAC 槽为 0）
        print("  [%3d] t=%-7s ret=%-9s len=%-6d nonce=%s key=%s…  xor=%s  macslot=%s  head=%s"
              % (i, r.get("t"), r.get("ret", ""), n, nonce.hex()[:16], key.hex()[:8],
                 "OK" if same else "MISMATCH", "OK" if tag_ok else "no",
                 out[16:32].hex() if len(out) >= 32 else out.hex()))
        if not same:
            for j in range(0, min(n, 64)):
                if got[j] != out[j]:
                    print("        first diff at byte", j, "expected", out[j:j + 8].hex(), "got", got[j:j + 8].hex())
                    break
        if full:
            print("        in  ", data[:64].hex())
            print("        out ", out[:64].hex())
    print("\n== xsalsa20 model: %d OK / %d MISMATCH ==" % (ok, bad))
    print("== distinct keys: %d ==" % len(keys))
    for k, idxs in keys.items():
        print("   key %s… uses=%d  records %s" % (k[:16], len(idxs), idxs[:10]))
    # nonce progression per key
    for k in keys:
        seq = [bytes.fromhex(r["nonce"]) for r in recs if r.get("key") == k and r.get("nonce")]
        print("\nkey %s… nonce sequence:" % k[:8])
        prev = None
        for i, nn in enumerate(seq[:40]):
            d = ""
            if prev is not None:
                a, b = int.from_bytes(prev, "big"), int.from_bytes(nn, "big")
                d = "  Δ=%d" % (b - a)
            print("   %2d  %s%s" % (i, nn.hex(), d))
            prev = nn


if __name__ == "__main__":
    main()
