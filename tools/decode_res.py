#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""25195 里的「[BE32 id][变长数值]」表：定位 + 解码。

数值编码（2026-12-10 解出来，三条独立证据逐位相等，见 docs/protocol.md §10.5）：

    g0 = b[0] & 0x7f, g1 = b[1] & 0x7f, ...
    value = g0 + (g1 << 6) + (g2 << 13) + (g3 << 20) + ...

等价说法：按 LEB128（7 位一组、低位在前、最高位=继续）读出来的 v，再算
`value = (v + g0) // 2` —— g0 的最低位在流里被存了两次，所以「LSB-first 累加」
会得到 2*value - g0，差一点点，这就是之前一直对不上的原因。

用法：
  python3 tools/decode_res.py docs/probe/20261210/msg_25195_village.bin
  python3 tools/decode_res.py docs/probe/20261210/capV3_2329.jsonl      # 自动挑 25195 那条 G 记录
  python3 tools/decode_res.py <file> --space 4000      # 只看 4000xxx 那族 id
  python3 tools/decode_res.py <file> --raw             # 顺带打出原始字节
"""
import argparse
import base64
import json
import sys

# 服务器侧已知编号（docs/protocol.md §10.3，从攻击日志 JSON 抄的）
NAMES = {
    3000001: "gold(金币)",
    3000002: "elixir(圣水)",
    3000003: "dark(暗黑重油)",
    3000018: "3000018(第四种,量级 100~375)",
}


def vint(b, i):
    """返回 (value, nbytes)。b 从 i 开始。"""
    v = 0
    sh = 0
    n = 0
    while i + n < len(b):
        x = b[i + n]
        v += (x & 0x7f) << sh
        sh += 7
        n += 1
        if not (x & 0x80):
            break
    g0 = b[i] & 0x7f
    return (v + g0) // 2, n


def load_plain(path, want_len=None):
    raw = open(path, "rb").read()
    if raw[:1] == b"{":                       # 抓包 jsonl
        cands = []
        for line in raw.decode("utf-8", "replace").splitlines():
            try:
                r = json.loads(line)
            except Exception:
                continue
            if r.get("ev") == "G" and r.get("out"):
                cands.append((r.get("len") or 0, r))
        if want_len:
            near = [c for c in cands if abs(c[0] - want_len) <= 400]
            cands = near or cands
        cands.sort(key=lambda x: -x[0])
        if not cands:
            sys.exit("这份抓包里没有带 out 的 G 记录")
        r = cands[0][1]
        print("# 用 G 记录 len=%d nonce=%s t=%s dir=%s"
              % (r["len"], r.get("nonce"), r.get("t"), r.get("dir")))
        return base64.b64decode(r["out"])
    return raw


def find_tables(d, space_prefix=None, min_records=3):
    """扫出所有 [BE32 count][(BE32 id, vint)]* 结构。"""
    out = []
    n = len(d)
    i = 0
    while i + 8 < n:
        cnt = int.from_bytes(d[i:i + 4], "big")
        if 1 <= cnt <= 400:
            recs = []
            j = i + 4
            ok = True
            for _ in range(cnt):
                if j + 5 > n:
                    ok = False
                    break
                rid = int.from_bytes(d[j:j + 4], "big")
                if not (1000000 <= rid <= 9999999):
                    ok = False
                    break
                val, nb = vint(d, j + 4)
                recs.append((j, rid, val, nb))
                j += 4 + nb
            if ok and len(recs) == cnt:
                ids = [r[1] for r in recs]
                mono = all(ids[k] < ids[k + 1] for k in range(len(ids) - 1))
                if mono and cnt >= min_records:
                    out.append(dict(off=i, count=cnt, end=j, recs=recs))
                    i = j
                    continue
        i += 1
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("file")
    ap.add_argument("--space", default="3000", help="只显示这个 id 前缀，如 3000 / 4000；all=全部")
    ap.add_argument("--len", type=int, default=None, help="抓包里挑哪条 G 记录（按 len 近似）")
    ap.add_argument("--raw", action="store_true")
    ap.add_argument("--out", default=None, help="把 25195 明文存成文件")
    a = ap.parse_args()

    d = load_plain(a.file, a.len)
    if a.out:
        open(a.out, "wb").write(d)
        print("# 明文 %d 字节 -> %s" % (len(d), a.out))
    tabs = find_tables(d)
    print("# 明文 %d 字节，扫到 %d 张 [BE32 计数][BE32 id][vint 值] 表" % (len(d), len(tabs)))
    for t in tabs:
        pfx = str(t["recs"][0][1])[:4]
        if a.space != "all" and pfx != a.space:
            continue
        print("\n== 偏移 %d 起，%d 条，表止于 %d（id 前缀 %s）"
              % (t["off"], t["count"], t["end"], pfx))
        for off, rid, val, nb in t["recs"]:
            name = NAMES.get(rid, "")
            line = "  %6d  %-8d %10d  (%dB)" % (off, rid, val, nb)
            if name:
                line += "  " + name
            if a.raw:
                line += "  " + d[off + 4:off + 4 + nb].hex(" ")
            print(line)


if __name__ == "__main__":
    main()
