#!/usr/bin/env python3
"""从 hook_g.js 抓出来的 jsonl 里挑出明文。

用法:
  python3 tools/cap_grep.py cap.jsonl            # 列出所有含可读片段的 G 记录
  python3 tools/cap_grep.py cap.jsonl --min 24   # 可读片段至少 24 字节
  python3 tools/cap_grep.py cap.jsonl --show 3   # 连明文一起打出来

背景: hook_g.js 挂在 libg.so+0x1C0DBD4（XSalsa20 的 XOR 段），每条记录带
IN（喂进去的字节）和 OUT（吐出来的字节）。同一个函数两个方向都用：

  * 收包解密：IN = 收到的密文（前面垫 16 个 0），OUT = 明文
  * 发包加密：IN = 明文，OUT = 密文
  * 本地资源解密：IN/OUT 都没前导零，跟 socket 无关

判断方向的办法是拿去和 socket 流比对：IN（去掉前导零）能在 RX 流里原样找到
=> 这条是解密，OUT 才是明文。OUT 能在 TX 流里找到 => 这条是加密，IN 是明文。
两头都找不到 => 本地资源，跟协议无关。
"""
import argparse
import base64
import collections
import json
import re
import sys


def b64(s):
    try:
        return base64.b64decode(s)
    except Exception:
        return b""


def readable(buf, n):
    """返回 buf 里最长的可打印片段 (offset, bytes)，没有就 None。"""
    best = None
    for m in re.finditer(rb"[\x20-\x7e]{%d,}" % n, buf):
        if best is None or len(m.group()) > len(best.group()):
            best = m
    return (best.start(), best.group()) if best else None


def streams(recs, ev):
    """按 fd 把 send/recv 的字节拼回流。返回 {fd: bytes} 和拼在一起的整条。"""
    byfd = collections.defaultdict(list)
    for r in recs:
        if r.get("ev") == ev and r.get("b64"):
            byfd[r["fd"]].append(r)
    out = {}
    for fd, rs in byfd.items():
        out[fd] = b"".join(b64(r["b64"]) for r in sorted(rs, key=lambda r: r.get("t", 0)))
    return out, b"".join(out.values())


def leading_zeros(buf):
    for i, b in enumerate(buf):
        if b:
            return i
    return len(buf)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("jsonl")
    ap.add_argument("--min", type=int, default=16, help="可读片段最短多少字节")
    ap.add_argument("--show", type=int, default=0, help="打印前 N 条命中的明文")
    a = ap.parse_args()

    recs = [json.loads(l) for l in open(a.jsonl) if l.strip()]
    g = [r for r in recs if r.get("ev") == "G"]
    if not g:
        print("这份 jsonl 里没有 G 记录（要用 hook_g.js 抓）", file=sys.stderr)
        return 1

    _, rx = streams(recs, "RX")
    _, tx = streams(recs, "TX")

    dec = enc = local = 0
    shown = 0
    for r in g:
        d, o = b64(r.get("data", "")), b64(r.get("out", ""))
        if not d:
            continue
        z = leading_zeros(d)
        tail = d[z:]
        kind = "?"
        if rx and tail and rx.find(tail) >= 0:
            kind, plain = "解密", o
            dec += 1
        elif tx and o and tx.find(o) >= 0:
            kind, plain = "加密", d
            enc += 1
        else:
            kind, plain = "本地", None

        hit = readable(plain, a.min) if plain else readable(o, a.min) or readable(d, a.min)
        if not hit:
            continue
        off, frag = hit
        print("%-8s len=%-7d 前导零=%-3d 可读@%-6d %s" % (
            kind, r["len"], z, off, frag[:90].decode("latin1")))
        if shown < a.show:
            shown += 1
            print("    IN :", d[:64].hex())
            print("    OUT:", o[:64].hex())

    print("\n共 %d 条 G：解密 %d、加密 %d、其余（本地资源）%d"
          % (len(g), dec, enc, len(g) - dec - enc), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())