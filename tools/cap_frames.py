#!/usr/bin/env python3
"""把 cap_sock3 抓的 jsonl 拆成「一条一条消息」，并把 G hook 解密出来的明文挂上去。

帧头（钉死了，见 docs/protocol.md §4）：

    [BE16 msgID][BE24 bodyLen][2 字节未知]      共 7 字节

RX 方向线上跑的是**密文**，G hook 的 data 参数就是它（前面多 16 个 0）；
G 的 out 参数是明文，但 out 前面也多 16 字节 —— 那 16 字节是密钥流的前 16 字节，
不在消息里。所以：

    G.len == 线上 bodyLen + 16
    明文   == G.out[16:]
    密文   == G.data[16:] == 线上 body

这个脚本做的事：按 fd 拼回字节流 → 按 7 字节头切帧 → 用「长度对得上 + 顺序对得上」
把每条 G 记录挂到对应的那一帧上，然后打印/导出每一帧的明文。

用法:
  python3 tools/cap_frames.py cap21.jsonl                 # 摘要（每条一行）
  python3 tools/cap_frames.py cap21.jsonl --hex           # 每条附十六进制
  python3 tools/cap_frames.py cap21.jsonl --json out.json # 导出成 json
  python3 tools/cap_frames.py cap21.jsonl --id 29808      # 只看某个 msgID
"""
import argparse
import base64
import collections
import json
import os
import sys


def b64(s):
    return base64.b64decode(s) if s else b""


def lead_zeros(buf):
    n = 0
    for x in buf:
        if x:
            break
        n += 1
    return n


def split_frames(buf):
    """按 7 字节头切帧。切不动就停（后面可能有半条帧）。"""
    out = []
    i = 0
    n = len(buf)
    while i + 7 <= n:
        mid = int.from_bytes(buf[i:i + 2], "big")
        ln = int.from_bytes(buf[i + 2:i + 5], "big")
        unk = buf[i + 5:i + 7]
        if ln > 400000 or i + 7 + ln > n:
            break
        out.append({"off": i, "id": mid, "len": ln, "unk": unk.hex(),
                    "body": bytes(buf[i + 7:i + 7 + ln])})
        i += 7 + ln
    return out, i, n - i


def load(fn):
    """返回 {('RX'|'TX', fd): bytes} 和 G 记录列表。

    每条流还会记 `lost`：hook_g.js 里 MAXPAYLOAD = 20000，一次 recv 超过 20000
    字节就只留前 20000，剩下的字节**永久丢了**。记录里的 `n` 是真实长度，
    b64 解出来是实际抓到的长度，两者不等就是丢过字节。
    丢字节的那条流上，洞后面的帧会整体错位 —— 切帧结果不能当真的。
    """
    rx = collections.defaultdict(bytearray)
    tx = collections.defaultdict(bytearray)
    lost = collections.defaultdict(int)
    gs = []
    with open(fn) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            ev = r.get("ev")
            if ev in ("RX", "TX") and r.get("b64"):
                raw = b64(r["b64"])
                n = r.get("n")
                if isinstance(n, int) and n != len(raw):
                    lost[(ev, str(r.get("fd")))] += n - len(raw)
                (rx if ev == "RX" else tx)[str(r.get("fd"))].extend(raw)
            elif ev == "G":
                d = b64(r.get("data"))
                o = b64(r.get("out"))
                gs.append({"len": r.get("len"), "t": r.get("t"),
                           "nonce": r.get("nonce"), "lead": lead_zeros(d),
                           "data": d, "out": o, "slot": None})
    streams = {}
    for tag, d in (("RX", rx), ("TX", tx)):
        for fd, v in d.items():
            streams[(tag, fd)] = bytes(v)
    streams[("LOST", "")] = dict(lost)          # 每 (方向,fd) 丢了多少字节
    return streams, gs


def attach(frames, gs):
    """把 G 记录挂到帧上：先按 (长度+方向) 精确配，配不上的留空。

    一条 G 只挂一帧，一帧只挂一条 G。RX 帧配 data（线上是密文），
    TX 帧配 out（线上是明文）。
    """
    for tag, fd, buf in ((t, f, b) for (t, f), b in frames.items()
                         if t != "LOST" and isinstance(b, (bytes, bytearray))):
        fl, _i, tail = split_frames(buf)
        for fr in fl:
            want = fr["len"]
            for g in gs:
                if g["slot"] is not None:
                    continue
                if g["len"] != want + g["lead"]:
                    continue
                side = g["data"] if tag == "RX" else g["out"]
                body = side[g["lead"]:g["lead"] + want]
                if body != fr["body"]:
                    continue
                fr["g_len"] = g["len"]
                fr["g_t"] = g["t"]
                fr["g_nonce"] = g["nonce"]
                fr["plain"] = g["out"][g["lead"]:] if g["lead"] else g["out"]
                g["slot"] = (tag, fd, fr["off"], fr["id"])
                break
        for fr in fl:
            fr.setdefault("plain", None)
            fr.setdefault("g_len", None)
            fr.setdefault("g_t", None)
            fr.setdefault("g_nonce", None)
        frames[(tag, fd)] = {"frames": fl, "tail": tail, "total": len(buf)}
    return frames


def printable(bs):
    n = 0
    for x in bs:
        if x in (9, 10, 13) or 32 <= x < 127:
            n += 1
        elif n:
            break
    return n / max(1, len(bs))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("capture")
    ap.add_argument("--min", type=int, default=0, help="只看 body 大于这个长度的帧")
    ap.add_argument("--id", type=int, default=None, help="只看这个 msgID")
    ap.add_argument("--hex", action="store_true", help="每条附十六进制（前 128 字节）")
    ap.add_argument("--json", dest="out_json", default=None)
    ap.add_argument("--unmatched", action="store_true", help="连没配上的 G 记录一起列")
    a = ap.parse_args()

    streams, gs = load(a.capture)
    lost = streams.get(("LOST", ""), {})
    streams = attach(streams, gs)
    if lost:
        print("⚠ 这份抓包丢过字节（hook_g.js MAXPAYLOAD=20000，一次 recv 超 20000 就截断）：")
        for k, v in sorted(lost.items()):
            print("    %s fd=%s 丢了 %d 字节 —— 洞后面的帧会错位，切帧结果只当参考" % (k[0], k[1], v))
    rows = []
    n_plain = 0
    for (tag, fd), info in sorted(((k, v) for k, v in streams.items()
                                  if k[0] != "LOST"), key=lambda kv: -kv[1]["total"]):
        if info["total"] < 200:
            continue
        for fr in info["frames"]:
            if fr["len"] < a.min or (a.id is not None and fr["id"] != a.id):
                continue
            p = fr["plain"]
            if p is not None:
                n_plain += 1
            row = {"dir": tag, "fd": fd, "off": fr["off"], "id": fr["id"],
                   "len": fr["len"], "unk": fr["unk"], "g_len": fr["g_len"],
                   "g_t": fr["g_t"], "nonce": fr["g_nonce"],
                   "has_plain": p is not None,
                   "printable": round(printable(p), 3) if p else 0.0,
                   "head": (p[:64].hex() if p else fr["body"][:64].hex())}
            rows.append(row)
            print("%s fd=%-4s off=%-7d id=%-6d len=%-6d unk=%s %s %s" % (
                tag, fd, fr["off"], fr["id"], fr["len"], fr["unk"],
                ("plain t=%.2f nonce=%s" % (fr["g_t"], fr["g_nonce"])) if p else "密文(无 G)",
                row["head"]))
            if a.hex and p:
                print("      " + p[:128].hex(" "))
    print("\n共 %d 帧，其中 %d 帧配上了明文" % (len(rows), n_plain))
    if a.unmatched:
        rest = [g for g in gs if g["slot"] is None]
        print("没配上的 G 记录 %d 条（本地资源解密，不是线上消息）：" % len(rest))
        for g in rest:
            print("      len=%-6s lead=%d t=%.2f nonce=%s head=%s" % (
                g["len"], g["lead"], g["t"], g["nonce"],
                (g["out"][g["lead"]:g["lead"] + 32]).hex()))
    if a.out_json:
        with open(a.out_json, "w") as f:
            json.dump({"capture": a.capture, "frames": rows}, f, ensure_ascii=False, indent=1)
        print("写出 " + os.path.abspath(a.out_json))


if __name__ == "__main__":
    main()