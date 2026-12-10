#!/usr/bin/env python3
"""把 libc send/recv 抓到的 jsonl 还原成 Clash of Clans 的帧表。

抓包脚本（hook_sock3.js + cap_sock3.py，见 tools/cap_sock3.py）在 socket 层记录
send/recv 的字节，但一次 send 既可能只是半帧、也可能粘着好几帧，所以必须先按
fd 把字节流拼回去，再切帧。这个工具做这件事，顺便打出每条帧的 message id、
长度和 body 摘要。

    python3 tools/proto_dump.py cap.jsonl                 # 帧表
    python3 tools/proto_dump.py cap.jsonl --hex 256       # 带前 N 字节 hex
    python3 tools/proto_dump.py cap.jsonl --id 10100      # 只看某个 message id
    python3 tools/proto_dump.py cap.jsonl --fd 209        # 只看某个 fd

jsonl 每行是一条 hook 记录：
    {"ev":"CONNECT","fd":N,"peer":"ip:port","n":...,"t":...}
    {"ev":"TX"|"RX","fd":N,"peer":...,"n":len,"b64":"...","t":...}
老版本用 "hex" 字段而不是 "b64"，两种都吃。

包头结构（4 次独立抓包、26/26 帧长度自洽验证过，见 docs/protocol.md）：

    offset 0  2B  message id   大端
    offset 2  3B  body 长度     大端，不含这 7 字节头
    offset 5  2B  未定含义      大端；绝大多数是 0
    offset 7   .. body

注意 sa_family 是小端、sa_port 是大端，抓包脚本里已经分别处理。
"""
import argparse
import base64
import binascii
import collections
import json
import sys

# 2016 年 clugh/coc-messages 里能对上号的 id；对不上的标 ?
KNOWN_IDS = {
    10100: "ClientHandshake",
    10101: "Login",
    10108: "KeepAlive",
    11202: "(2016 表里没有)",
    10366: "(2016 表里没有)",
    15057: "(2016 表里没有)",
    16203: "(2016 表里没有)",
    19756: "(2016 表里没有)",
    20100: "ServerHandshake",
    20108: "ServerKeepAlive",
    20553: "?", 21383: "?", 21941: "?", 22000: "?", 22767: "?",
    23654: "?", 23825: "?", 25195: "?", 25418: "?", 26638: "?",
    26883: "?", 27349: "?", 28288: "?", 29023: "?", 29275: "?",
    29499: "?", 29808: "?",
}

HEADER = 7


def payload_bytes(rec):
    """一条记录里的原始字节。n 是 hook 当时报告的 send/recv 长度。"""
    if rec.get("b64"):
        b = base64.b64decode(rec["b64"])
    elif rec.get("hex"):
        b = binascii.unhexlify(rec["hex"])
    else:
        return b""
    n = rec.get("n")
    if isinstance(n, int) and 0 <= n <= len(b):
        b = b[:n]          # MAXPAYLOAD 截断时 hook 会多记，裁回真实长度
    return b


def reassemble(records):
    """按 (fd, 方向) 拼字节流，保持第一次出现的顺序。"""
    streams = collections.OrderedDict()
    for rec in records:
        b = payload_bytes(rec)
        if not b:
            continue
        key = (rec["fd"], rec["ev"])
        st = streams.setdefault(key, {"buf": b"", "peer": rec.get("peer", ""), "events": 0})
        st["buf"] += b
        st["events"] += 1
    return streams


def split_frames(buf, max_body=4_000_000):
    """切帧。返回 (frames, trailing)；trailing 是没抓全的半截。"""
    frames = []
    i = 0
    while len(buf) - i >= HEADER:
        mid = int.from_bytes(buf[i:i + 2], "big")
        blen = int.from_bytes(buf[i + 2:i + 5], "big")
        unk = int.from_bytes(buf[i + 5:i + 7], "big")
        if blen > max_body or len(buf) - i - HEADER < blen:
            break
        frames.append({"off": i, "id": mid, "len": blen, "unk": unk,
                       "body": buf[i + HEADER:i + HEADER + blen]})
        i += HEADER + blen
    return frames, buf[i:]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("jsonl")
    ap.add_argument("--hex", type=int, default=0, metavar="N", help="每条 body 打 N 字节 hex")
    ap.add_argument("--id", type=int, help="只看这个 message id")
    ap.add_argument("--fd", type=int, help="只看这个 fd")
    ap.add_argument("--dir", choices=["TX", "RX"], help="只看一个方向")
    args = ap.parse_args()

    records = []
    bad = 0
    with open(args.jsonl) as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                bad += 1
                continue
            if rec.get("ev") in ("TX", "RX"):
                records.append(rec)

    streams = reassemble(records)
    if args.fd is not None:
        streams = {k: v for k, v in streams.items() if k[0] == args.fd}
    if args.dir is not None:
        streams = {k: v for k, v in streams.items() if k[1] == args.dir}

    print("%-22s %d records, %d streams, %d bad lines"
          % (args.jsonl, len(records), len(streams), bad))
    total_frames = 0
    id_seen = collections.Counter()

    for (fd, direction), st in streams.items():
        frames, trailing = split_frames(st["buf"])
        if not frames and not trailing:
            continue
        print("\n== fd %-5s %-2s -> %-24s %d recv  %d bytes  %d frames  %d trailing"
              % (fd, direction, st["peer"], st["events"], len(st["buf"]),
                 len(frames), len(trailing)))
        for fr in frames:
            if args.id is not None and fr["id"] != args.id:
                continue
            total_frames += 1
            id_seen[(direction, fr["id"])] += 1
            name = KNOWN_IDS.get(fr["id"], "?")
            extra = ""
            if args.hex:
                extra = "  " + fr["body"][:args.hex].hex()
            if len(fr["body"]) < fr["len"]:
                extra += "  [body 不完整]"
            print("   off=%-7d id=%-6d len=%-6d unk=%-3d %-24s%s"
                  % (fr["off"], fr["id"], fr["len"], fr["unk"], name, extra))
        if trailing:
            print("   -- 半截 %d 字节（抓包被切断），头 16 字节: %s"
                  % (len(trailing), trailing[:16].hex()))

    print("\n== message id 汇总 ==")
    print("%-4s %-8s %-6s %s" % ("dir", "id", "count", "name"))
    for (direction, mid), c in sorted(id_seen.items(), key=lambda kv: -kv[1]):
        print("%-4s %-8d %-6d %s" % (direction, mid, c, KNOWN_IDS.get(mid, "?")))
    return 0 if total_frames or streams else 1


if __name__ == "__main__":
    sys.exit(main())