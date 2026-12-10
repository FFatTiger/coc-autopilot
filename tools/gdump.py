#!/usr/bin/env python3
"""gdump.py —— 把一个 cap*.jsonl 里的 G 记录全 dump 成 bin，并写一份 index.json。

  gdump.py cap21.jsonl OUTDIR

index.json 每条： idx / t / len / nonce / dir（G 的 data 有 16 个前导 0 → encrypt，
data 高熵 → decrypt）/ out 文件 / data 文件 / 前 8 字节。
"""
import base64
import json
import os
import sys


def main():
    src, outdir = sys.argv[1], sys.argv[2]
    os.makedirs(outdir, exist_ok=True)
    idx = []
    for k, line in enumerate(open(src)):
        d = json.loads(line)
        if d.get("ev") != "G":
            continue
        out = base64.b64decode(d["out"]) if d.get("out") else b""
        dat = base64.b64decode(d["data"]) if d.get("data") else b""
        nz = sum(1 for b in dat if b == 0)
        lead = 0
        for b in dat:
            if b == 0:
                lead += 1
            else:
                break
        rec = dict(idx=k, t=d.get("t"), len=d.get("len"), nonce=d.get("nonce"),
                   leadzero=lead,
                   dir=("enc" if lead >= 16 else "dec"),
                   out="%s/g%03d_%d_out.bin" % (outdir, k, d.get("len", 0)),
                   data="%s/g%03d_%d_data.bin" % (outdir, k, d.get("len", 0)),
                   out8=out[:8].hex(), data8=dat[:8].hex())
        open(rec["out"], "wb").write(out)
        open(rec["data"], "wb").write(dat)
        idx.append(rec)
    json.dump(idx, open(os.path.join(outdir, "index.json"), "w"), indent=1)
    for r in idx:
        print("%3d t=%6.2f len=%6d %-3s lead=%2d out8=%s data8=%s"
              % (r["idx"], r["t"] or 0, r["len"], r["dir"], r["leadzero"],
                 r["out8"], r["data8"]))


if __name__ == "__main__":
    main()