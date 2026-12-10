#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""25195（OwnHomeData）里除了资源表以外的东西：村庄 / 建筑 / 工人 / 升级剩余时间。

2026-12-11 离线解出来的结论（docs/protocol.md §11）：

  25195 明文 = [16B MAC 前缀][包头 ~61B][3 段 zlib 展开的 JSON][二进制尾段]
  第 1 段 JSON（明文偏移 77 起，zlib，展开 169KB）是**客户端 home 设置**：
  带着这个村的全部建筑（`buildings`）、陷阱、障碍、布置坐标、工人在谁手里
  （`worker_id`）、正在施工的两栋的剩余秒数（`const_t` / `const_t_end`）。
  ⇒ 工人数、建筑等级、升级剩余时间都不用解二进制，直接读这段 JSON。

用法：
  python3 tools/proto_home.py docs/probe/20261210/msg_25195_village.bin
  python3 tools/proto_home.py docs/probe/20261210/capV3_2329.jsonl        # 自动挑 25195
  python3 tools/proto_home.py <file> --dump-json /tmp/home.json           # 把 JSON 落盘
  python3 tools/proto_home.py <file> --buildings                         # 打全建筑表
"""
import argparse
import base64
import collections
import json
import sys
import zlib

# 这几个 id 是**结构证明**过的（不是猜的），见 §11.4
KNOWN = {
    1000015: "建筑工人小屋(boost_t_name=Builder Potion，5 座 ⇒ 5 个工人)",
    1000010: "城墙(300 座，单一类型，铺满四周)",
    1000033: "建筑大师基地城墙(120 座)",
    1000034: "建筑大师大本营(唯一，lvl 5)",
}
COLLECTOR_HINT = "带 res_time/tick_cnt ⇒ 采集器/矿（三族合计 7+7+3，正好是金矿/圣水收集器/暗黑钻井的座数）"


def load_plain(path, want_len=75956):
    raw = open(path, "rb").read()
    if raw[:1] != b"{":
        return raw
    cands = []
    for line in raw.decode("utf-8", "replace").splitlines():
        try:
            r = json.loads(line)
        except Exception:
            continue
        if r.get("ev") == "G" and r.get("out"):
            cands.append((r.get("len") or 0, r))
    if not cands:
        sys.exit("这份抓包里没有带 out 的 G 记录")
    near = [c for c in cands if abs(c[0] - want_len) <= 400]
    cands = near or cands
    cands.sort(key=lambda x: -x[0])
    r = cands[0][1]
    print("# 用 G 记录 len=%d t=%s dir=%s" % (r["len"], r.get("t"), r.get("dir")))
    return base64.b64decode(r["out"])


def zsegments(d, minout=1000):
    """把明文里所有能完整展开的 zlib 段找出来。"""
    out = []
    for off in range(0, len(d) - 2):
        if d[off] != 0x78 or d[off + 1] not in (0x01, 0x5E, 0x9C, 0xDA):
            continue
        if (d[off] * 256 + d[off + 1]) % 31:
            continue
        try:
            z = zlib.decompressobj(15)
            raw = z.decompress(d[off:], 1 << 24) + z.flush()
        except Exception:
            continue
        if z.eof and len(raw) >= minout:
            out.append((off, off + len(d[off:]) - len(z.unused_data), raw))
    return out


def home_json(d):
    """挑出带 buildings 的那段 JSON（客户端 home 设置）。"""
    for off, end, raw in zsegments(d):
        try:
            j = json.loads(raw)
        except Exception:
            continue
        if isinstance(j, dict) and "buildings" in j:
            return off, end, j
    return None, None, None


def header(d):
    """小包头：+32 游戏时钟偏差（ts - last_played）、+40 unix ts、+52 墙钟倒计时。

    §11.3：const_t = const_t_end - last_played，所以真正的剩余要用 ts 算。
    """
    return dict(clock_lag=int.from_bytes(d[32:36], "big"),
                ts=int.from_bytes(d[40:44], "big"),
                wall_countdown=int.from_bytes(d[52:56], "big"))


def anchor(d):
    """村庄锚点：名字 + 后面那串 BE32（§10.1）。返回 dict。"""
    name = "五五开王国".encode()
    i = d.find(name)
    if i < 4:
        return None
    n = i - 4
    ln = int.from_bytes(d[n:n + 4], "big")
    if ln != len(d[i:i + ln]):
        # 名字长度不是紧凑的（理论不会），退回按 UTF-8 长度算
        ln = len(d[i:i + 15])
    def u32(k):
        return int.from_bytes(d[i + k:i + k + 4], "big")
    return dict(name_at=i, name_len=ln, tail_ff=d[i + ln:i + ln + 4].hex(),
                xp_level=u32(ln + 4), f2=u32(ln + 8), gems=u32(ln + 12),
                gems2=u32(ln + 16), f5=u32(ln + 24), f6=u32(ln + 28),
                f7=u32(ln + 36))


def builders(j):
    """工人：总数 = 建筑工人小屋的座数；占用 = 带 worker_id 的在建建筑。"""
    b = j["buildings"]
    huts = [x for x in b if x.get("boost_t_name") == "Builder Potion" or x.get("data") == 1000015]
    hut_ids = {x["id"] for x in huts}
    busy = [x for x in b if "worker_id" in x]
    orphan = [x for x in busy if x["worker_id"] not in hut_ids]
    return dict(total=len(huts), busy=len(busy), free=len(huts) - len(busy),
                hut_ids=sorted(hut_ids), busy_detail=[
                    dict(data=x["data"], lvl=x.get("lvl"), x=x.get("x"), y=x.get("y"),
                         worker_id=x["worker_id"], const_t=x.get("const_t"),
                         const_t_end=x.get("const_t_end")) for x in busy],
                orphan_workers=len(orphan))


def bb_builders(j):
    """建筑大师基地：buildings2 里带 const_t 的栋数（那份 JSON 用别的键名，实测没有）。"""
    b2 = j.get("buildings2") or []
    return dict(total=len(b2), busy=sum(1 for x in b2 if "const_t" in x))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("file")
    ap.add_argument("--dump-json", default=None)
    ap.add_argument("--buildings", action="store_true")
    ap.add_argument("--segments", action="store_true")
    a = ap.parse_args()

    d = load_plain(a.file)
    print("# 明文 %d 字节" % len(d))

    segs = zsegments(d)
    print("\n== zlib 段 %d 个" % len(segs))
    for off, end, raw in segs:
        kind = ""
        try:
            j = json.loads(raw)
            kind = "JSON keys=%s" % (list(j.keys())[:4],)
        except Exception:
            kind = "非 JSON"
        print("  %6d..%-6d 压缩 %6d B → 展开 %7d B  %s" % (off, end, end - off, len(raw), kind))

    off, end, j = home_json(d)
    if j is None:
        sys.exit("这段明文里没有带 buildings 的 JSON 段")
    print("\n# home 设置段：明文偏移 %d（zlib），展开 %d 字节" % (off, len(json.dumps(j))))
    if a.dump_json:
        json.dump(j, open(a.dump_json, "w"), ensure_ascii=False)
        print("# 落盘 -> %s" % a.dump_json)

    an = anchor(d)
    hd = header(d)
    print("\n== 包头（§11.1）")
    print("  ts(+40)=%d  clock_lag(+32)=%d（= ts - last_played）  wall_countdown(+52)=%d"
          % (hd["ts"], hd["clock_lag"], hd["wall_countdown"]))
    print("\n== 村庄锚点（§10.1）")
    for k, v in an.items():
        print("  %-10s %s" % (k, v))

    bk = builders(j)
    print("\n== 工人")
    print("  总数 %d / 占用 %d / 空闲 %d  （画面 3/5）" % (bk["total"], bk["busy"], bk["free"]))
    print("  工人小屋顶的 id：%s" % bk["hut_ids"])
    for x in bk["busy_detail"]:
        end = x["const_t_end"] or 0
        print("   在建 data=%-9d lvl=%-3d (%d,%d) worker_id=%d const_t=%ss const_t_end=%s"
              % (x["data"], x["lvl"], x["x"], x["y"], x["worker_id"], x["const_t"], end))
        print("        真剩 const_t_end-ts = %+d 秒（%+.1f 分钟）%s"
              % (end - hd["ts"], (end - hd["ts"]) / 60.0,
                 "  ← 已过点，服务器还没结算" if end < hd["ts"] else ""))
    bb = bb_builders(j)
    print("  建筑大师基地 buildings2=%d 在建=%d" % (bb["total"], bb["busy"]))

    print("\n== 建筑类型分布（main village）")
    g = collections.defaultdict(list)
    for x in j["buildings"]:
        g[x["data"]].append(x)
    print("  总计 %d 栋，%d 种 data id" % (len(j["buildings"]), len(g)))
    for data in sorted(g):
        vs = g[data]
        lvls = sorted(x.get("lvl", -1) for x in vs)
        note = KNOWN.get(data, "")
        if not note and all("res_time" in x for x in vs):
            note = COLLECTOR_HINT
        print("  data=%-9d n=%-3d lvl=%s%s" % (data, len(vs), lvls if len(lvls) <= 8 else
                                               "%d..%d" % (lvls[0], lvls[-1]),
                                               ("  ← " + note) if note else ""))
    for k in ("obstacles", "traps", "decos", "vobjs", "buildings2", "obstacles2", "traps2"):
        v = j.get(k)
        if isinstance(v, list):
            print("  %-10s %d" % (k, len(v)))

    if a.buildings:
        print("\n== 全部建筑")
        for i, x in enumerate(j["buildings"]):
            print("  [%3d] %s" % (i, json.dumps(
                {k: x[k] for k in x if k in ("data", "lvl", "x", "y", "const_t",
                                             "const_t_end", "worker_id", "res_time")},
                ensure_ascii=False)))


if __name__ == "__main__":
    main()
