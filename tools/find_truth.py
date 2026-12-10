#!/usr/bin/env python3
"""在已有抓包的明文里找「村庄资源真值」的 u32 形状。

真值来自 history/20261209_190002/after.jpg 的截图 OCR + 同一时刻内存后端读数，
两者逐位一致（见 docs/RESUME.md「真值修正」）。四个值：
    349 / 181476 / 1804919 / 91492   （宝石/金币/圣水/暗黑）
并且 20261209_230002 的 before 也是这一组，跨轮复现。
"""
import base64, glob, itertools, json, struct, sys, os

TRUE = dict(gems=349, gold=181476, elixir=1804919, dark=91492)


def b64(s):
    return base64.b64decode(s) if s else b""


def blobs(path):
    """从 hook_g 的 jsonl 里取出所有明文块（out 去前 16 字节；data 也留一份备查）。"""
    out = []
    for line in open(path, "r", errors="replace"):
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except Exception:
            continue
        if r.get("ev") != "G":
            continue
        o = b64(r.get("out", ""))
        d = b64(r.get("data", ""))
        if len(o) > 16:
            out.append(("out16", o[16:], r))
        if len(o) > 0:
            out.append(("out", o, r))
        if len(d) > 16:
            out.append(("data16", d[16:], r))
    return out


def scan(buf, pat, label, hits, path, meta):
    start = 0
    while True:
        i = buf.find(pat, start)
        if i < 0:
            return
        hits.append(dict(file=os.path.basename(path), kind=label, off=i,
                         blen=len(buf), msg=r_id(meta)))
        start = i + 1


def r_id(r):
    return r.get("id") or r.get("tag") or ""


def main(paths):
    le = lambda n: struct.pack("<I", n)
    pats = []
    # 单个值
    for k, v in TRUE.items():
        pats.append((le(v), f"u32le:{k}={v}"))
    # 相邻两值（任意顺序）
    for a, b in itertools.permutations(TRUE.items(), 2):
        pats.append((le(a[1]) + le(b[1]), f"pair:{a[0]}+{b[0]}"))
    # 全四个（两种顺序）
    order1 = ["gems", "gold", "elixir", "dark"]
    pats.append((b"".join(le(TRUE[k]) for k in order1), "quad:gems,res3"))
    order2 = ["gold", "elixir", "dark", "gems"]
    pats.append((b"".join(le(TRUE[k]) for k in order2), "quad:res3,gems"))

    total = 0
    for p in paths:
        bs = blobs(p)
        if not bs:
            continue
        total += 1
        for kind, buf, r in bs:
            if kind not in ("out16", "data16"):
                continue
            for pat, label in pats:
                i = buf.find(pat)
                while i >= 0:
                    print(f"HIT {os.path.basename(p):14s} {kind:7s} {label:24s} off={i:6d} "
                          f"blen={len(buf):6d} id={str(r.get('id') or r.get('mid') or '')[:12]}")
                    i = buf.find(pat, i + 1)
    print(f"\n扫了 {total} 份有 G 记录的抓包；真值={TRUE}")


if __name__ == "__main__":
    main(sys.argv[1:])
