#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在一次启动里连采几份 /proc/<pid>/maps，用来把 tombstone 里的 pc 反查到 so 上。

为什么需要：tombstone 只给地址不给模块名，进程一死 maps 就没了。而实测这台机上
游戏进程的加载布局是**可复现**的（三次崩溃 r17/r13/r16/r30/pc 逐位相同），
所以随便抓一次活着的 maps 就能反解历史 tombstone 的 pc。

用法：
  python3 tools/grab_maps.py --tag m1 --dur 20
  python3 tools/grab_maps.py --tag m1 --pcs 0x799a2d784c,0x7999f48bb8   # 顺便当场反解
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time

PKG = "com.tencent.tmgp.supercell.clashofclans"
DEV = os.environ.get("COC_DEV", "988e50454434544d46")
SERIAL = ["-s", DEV]


def adb(*args, timeout=60):
    return subprocess.run(["adb"] + SERIAL + list(args), timeout=timeout,
                          capture_output=True, text=False)


def sh(cmd, timeout=60):
    return (adb("shell", cmd, timeout=timeout).stdout or b"").decode("utf-8", "replace")


def su(cmd, timeout=60):
    return sh(f"su -c '{cmd}'", timeout=timeout)


def pidof():
    for tok in sh(f"pidof {PKG}", timeout=20).split():
        if tok.isdigit():
            return int(tok)
    return None


def resolve(maps_text, addr):
    """地址落在哪一段里，返回 (start, end, perms, name, file_offset_of_addr)。"""
    for line in maps_text.splitlines():
        m = re.match(r"([0-9a-f]+)-([0-9a-f]+)\s+(\S{4})\s+([0-9a-f]+)\s+\S+\s+\d+\s+(.*)$", line)
        if not m:
            continue
        a, b = int(m.group(1), 16), int(m.group(2), 16)
        if a <= addr < b:
            return dict(start=a, end=b, perms=m.group(3), off=int(m.group(4), 16),
                        name=m.group(5).strip(), delta=addr - a, foff=int(m.group(4), 16) + (addr - a))
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", default="maps")
    ap.add_argument("--outdir", default=None)
    ap.add_argument("--dur", type=float, default=20.0)
    ap.add_argument("--pcs", default="")
    a = ap.parse_args()
    outdir = a.outdir or f"/tmp/probe/{a.tag}"
    os.makedirs(outdir, exist_ok=True)

    sh(f"am force-stop {PKG}", timeout=30)
    time.sleep(6.0)
    sh("input keyevent KEYCODE_WAKEUP", timeout=20)
    sh("wm dismiss-keyguard", timeout=20)
    sh(f"monkey -p {PKG} -c android.intent.category.LAUNCHER 1", timeout=40)

    t0 = time.time()
    saved = []
    last = -9
    pid = None
    while time.time() - t0 < a.dur:
        el = time.time() - t0
        pid = pidof()
        if pid is None and el > 3:
            break
        if pid and el - last >= 1.0:
            last = el
            txt = su(f"cat /proc/{pid}/maps 2>/dev/null", timeout=40)
            if txt.strip():
                p = os.path.join(outdir, f"maps_t{el:04.1f}.txt")
                open(p, "w").write(txt)
                saved.append(p)
        time.sleep(0.5)

    meta = dict(tag=a.tag, pid=pid, alive_s=round(time.time() - t0, 1), maps=saved,
                resolved=[])
    if a.pcs and saved:
        txt = open(saved[-1]).read()
        for tok in a.pcs.split(","):
            addr = int(tok.strip(), 16)
            r = resolve(txt, addr)
            meta["resolved"].append(dict(pc=hex(addr), **(r or dict(miss=True))))
    json.dump(meta, open(os.path.join(outdir, "meta.json"), "w"), ensure_ascii=False, indent=1)
    print(json.dumps(meta, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
