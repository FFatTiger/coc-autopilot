#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CoC 协议明文解码器。

输入一个 .bin（G 钩子 dump 出来的某一条消息明文），输出它的结构。
不联网、不依赖 frida，纯离线，可以反复跑。

用法：
  proto_decode.py FILE                 # 带注释的 hexdump
  proto_decode.py FILE --strings       # 只列能读懂的字符串（带偏移）
  proto_decode.py FILE --fields        # 按「长度前缀 + 定长整数」猜结构，逐字段列出来
  proto_decode.py FILE --records N     # 找 N 字节对齐的重复记录，逐条打差异
  proto_decode.py FILE --proto         # 当 protobuf 解一遍（解不动就报多少能解）
  proto_decode.py FILE --range 0x20:0x200

背景（见 docs/protocol.md）：
  * G 钩子 out 缓冲区 = 16 字节随机前缀 + 真正的消息体。
    --skip 16 可以只看消息体；多数消息前缀就是 16 字节，
    但 --fields 会自己报出它认为的「结构起点」。
  * 消息体里大量出现「BE u32 长度 + 内容」和「BE u32 计数 + N 条记录」。
  * 0xffffffff 普遍是 -1（空值占位），不是数据。
"""
import argparse
import re
import struct
import sys

FF = b"\xff"


# ---------------------------------------------------------------- hexdump

def hexdump(buf, base=0, lo=0, hi=None, notes=None):
    hi = len(buf) if hi is None else min(hi, len(buf))
    notes = notes or {}
    out = []
    for off in range(lo, hi, 16):
        chunk = buf[off:off + 16]
        hx = " ".join("%02x" % b for b in chunk)
        asc = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        tag = notes.get(off, "")
        out.append("%08x  %-47s  |%s|  %s" % (base + off, hx, asc, tag))
    return "\n".join(out)


# ---------------------------------------------------------------- strings

CJK = re.compile(rb"(?:[\xe0-\xef][\x80-\xbf][\x80-\xbf]|[\x20-\x7e]){3,}")


def find_strings(buf, minlen=3):
    """返回 [(offset, text)]：UTF-8 中文串和可打印 ASCII 串。"""
    res = []
    for m in CJK.finditer(buf):
        s = m.group(0)
        try:
            t = s.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if len(t) >= minlen and any(ord(c) > 127 for c in t):
            res.append((m.start(), t))
    # 上面已经带 ASCII，这里不再重复
    # 纯 ASCII 词
    for m in re.finditer(rb"[ -~]{4,}", buf):
        res.append((m.start(), m.group(0).decode()))
    res.sort()
    seen, ded = set(), []
    for off, t in res:
        k = (off, t)
        if k in seen:
            continue
        seen.add(k)
        ded.append((off, t))
    return ded


# ---------------------------------------------------------------- varint

def read_varint(buf, i):
    v = 0
    sh = 0
    while i < len(buf):
        b = buf[i]
        i += 1
        v |= (b & 0x7F) << sh
        if not (b & 0x80):
            return v, i
        sh += 7
        if sh > 63:
            return None, i
    return None, i


# ---------------------------------------------------------------- protobuf

WIRE = {0: "varint", 1: "64bit", 2: "bytes", 5: "32bit"}


def proto_decode(buf, depth=0, maxdepth=4):
    """尽量当 protobuf 解；返回 (行列表,  consumed, failed_at)。"""
    lines = []
    i = 0
    n = 0
    while i < len(buf):
        tag, j = read_varint(buf, i)
        if tag is None or tag == 0:
            break
        field, wt = tag >> 3, tag & 7
        if wt not in WIRE or field == 0:
            break
        if wt == 0:
            v, k = read_varint(buf, j)
            if v is None:
                break
            lines.append("%sfield %d varint = %d (0x%x)" % ("  " * depth, field, v, v))
            i = k
        elif wt == 1:
            if j + 8 > len(buf):
                break
            lines.append("%sfield %d 64bit = %s" % ("  " * depth, field,
                           buf[j:j + 8].hex()))
            i = j + 8
        elif wt == 5:
            if j + 4 > len(buf):
                break
            lines.append("%sfield %d 32bit = %s" % ("  " * depth, field,
                           buf[j:j + 4].hex()))
            i = j + 4
        else:  # wt == 2
            ln, k = read_varint(buf, j)
            if ln is None or k + ln > len(buf) or ln > 1 << 24:
                break
            body = buf[k:k + ln]
            kind = ""
            try:
                t = body.decode("utf-8")
                if t.isprintable() and t:
                    kind = " str=%r" % t
            except UnicodeDecodeError:
                pass
            lines.append("%sfield %d bytes[%d] = %s%s" %
                         ("  " * depth, field, ln, body[:32].hex(), kind))
            if depth < maxdepth and ln > 1:
                sub, consumed, _ = proto_decode(body, depth + 1, maxdepth)
                ok = len(sub)
                if ok >= 2 and consumed >= len(body) - 2:
                    lines.extend(sub)
                elif ok:
                    lines.extend("  " * (depth + 1) + "(partial pb)" for _ in ())
            i = k + ln
        n += 1
        if n > 4000:
            break
    return lines, i, (i < len(buf))


# ---------------------------------------------------------------- fields

def guess_fields(buf, start):
    """从 start 开始，按「BE u32 长度 + 内容」/「BE u32 + 4 字节」走一遍。

    只认两种能自洽的模式，走不通就停，把停在哪报出来。
    """
    out = []
    i = start
    n = len(buf)
    while i + 4 <= n:
        ln = struct.unpack(">I", buf[i:i + 4])[0]
        if ln == 0xFFFFFFFF:
            out.append((i, "i32 -1", ""))
            i += 4
            continue
        if 0 < ln <= 64 and i + 4 + ln <= n:
            body = buf[i + 4:i + 4 + ln]
            try:
                t = body.decode("utf-8")
                if t.isprintable() and t:
                    out.append((i, "str[%d]" % ln, t))
                    i += 4 + ln
                    continue
            except UnicodeDecodeError:
                pass
            out.append((i, "bytes[%d]" % ln, body.hex()))
            i += 4 + ln
            continue
        if ln < 0x10000:
            out.append((i, "u32 %d" % ln, ""))
            i += 4
            continue
        out.append((i, "?? %08x" % ln, buf[i:i + 8].hex()))
        break
    return out


# ---------------------------------------------------------------- records

def find_records(buf, size, start):
    """从 start 起按 size 切，返回 (公共前缀长度, [(idx, bytes)])。"""
    recs = [buf[start + k * size:start + (k + 1) * size]
            for k in range((len(buf) - start) // size)]
    recs = [r for r in recs if len(r) == size]
    if not recs:
        return 0, []
    common = 0
    for b in range(size):
        vals = {r[b] for r in recs}
        if len(vals) == 1:
            common = b + 1
        else:
            break
    return common, list(enumerate(recs))


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("file")
    ap.add_argument("--skip", type=int, default=0,
                    help="跳过开头 N 字节（G 钩子的随机前缀通常是 16）")
    ap.add_argument("--range", default=None, help="0x20:0x200")
    ap.add_argument("--strings", action="store_true")
    ap.add_argument("--fields", action="store_true")
    ap.add_argument("--records", type=int, default=0)
    ap.add_argument("--rstart", type=int, default=0)
    ap.add_argument("--proto", action="store_true")
    ap.add_argument("--all", action="store_true", help="以上全跑")
    a = ap.parse_args()

    buf = open(a.file, "rb").read()
    lo, hi = 0, len(buf)
    if a.range:
        p = a.range.split(":")
        lo = int(p[0], 0)
        if len(p) > 1:
            hi = int(p[1], 0)

    sys.stderr.write("%s  %d bytes  (显示 %d:%d)\n" % (a.file, len(buf), lo, hi))

    if a.all or a.strings:
        print("== strings ==")
        for off, t in find_strings(buf):
            print("%8x  %s" % (off, t))

    if a.all or a.fields:
        print("== fields (从 0 起猜) ==")
        for off, kind, val in guess_fields(buf, 0)[:200]:
            print("%8x  %-12s %s" % (off, kind, val))

    if a.all or a.proto:
        print("== protobuf 尝试 ==")
        lines, consumed, incomplete = proto_decode(buf)
        print("解出 %d 个字段，走到 %d/%d" % (len(lines), consumed, len(buf)))
        for l in lines[:200]:
            print(l)

    if a.records:
        common, recs = find_records(buf, a.records, a.rstart)
        print("== records size=%d start=%d : %d 条，公共前缀 %d 字节 ==" %
              (a.records, a.rstart, len(recs), common))
        for idx, r in recs[:64]:
            print("%4d  %s  |%s|" % (idx, r.hex(),
                  "".join(chr(b) if 32 <= b < 127 else "." for b in r)))

    if not (a.all or a.strings or a.fields or a.proto or a.records):
        print(hexdump(buf, lo=lo, hi=hi))


if __name__ == "__main__":
    main()