#!/usr/bin/env python3
"""cap_hexdump.py —— 把一份抓包里每条有明文的帧整份 dump 成十六进制 + ASCII。

  cap_hexdump.py cap21.jsonl [输出文件]        # 不填输出文件就打到 stdout
  cap_hexdump.py cap21.jsonl --id 29499        # 只 dump 一个 msgID

给下一步用的：小消息（<300 字节）整份才几百字节，一眼能看出字段排布；
大消息（几万字节）dump 出来当参考资料。
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cap_frames as C


def dump(p, out, limit=None):
    n = len(p) if limit is None else min(len(p), limit)
    for i in range(0, n, 16):
        chunk = p[i:i + 16]
        asc = "".join(chr(c) if 32 <= c < 127 else "." for c in chunk)
        out.append("   %6d  %-47s  %s" % (i, " ".join("%02x" % c for c in chunk), asc))
    if n < len(p):
        out.append("   ...（还有 %d 字节，加 --all 看全部）" % (len(p) - n))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("capture")
    ap.add_argument("outfile", nargs="?")
    ap.add_argument("--id", type=int, help="只 dump 这个 msgID")
    ap.add_argument("--max", type=int, default=512,
                    help="每条最多 dump 多少字节，0=全部")
    ap.add_argument("--all", action="store_true", help="整份 dump，无视 --max")
    a = ap.parse_args()

    streams, gs = C.load(a.capture)
    lost = streams.pop(("LOST", ""), {})
    streams = C.attach(streams, gs)
    if lost:
        print("⚠ 这份抓包丢过字节：%s —— 切帧结果只当参考"
              % {k: v for k, v in lost.items()})

    limit = None if (a.all or a.max <= 0) else a.max
    out = []
    seen = set()
    for (tag, fd), info in sorted(streams.items(), key=lambda kv: str(kv[0])):
        if not isinstance(info, dict) or not info.get("frames"):
            continue
        for fr in info["frames"]:
            p = fr.get("plain")
            if not p or (a.id is not None and fr["id"] != a.id):
                continue
            if (fr["id"], len(p)) in seen:
                continue
            seen.add((fr["id"], len(p)))
            out.append("── msgID %d  len=%d  %s" % (
                fr["id"], fr["len"],
                "(空 payload)" if len(p) <= 16 else ""))
            dump(p, out, limit)
            out.append("")
    text = "\n".join(out)
    if a.outfile:
        with open(a.outfile, "w") as f:
            f.write(text + "\n")
        print("写了 %s（%d 条，%d 字节）" % (a.outfile, len(seen), len(text)))
    else:
        print(text)


if __name__ == "__main__":
    main()
