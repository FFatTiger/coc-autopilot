#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""清数据之后盯着第一次启动：定期截图 + 分类 + 记录进程是否还活着。

下载阶段（几百 MB）**不能判失败**：这里只观察，不点、不重启（除了进程死了以后
按 --relaunch 重新拉起）。到登录页/村庄就停下，交给下一步。

用法：
  python3 tools/watch_startup.py --tag clean1 --dur 900 --every 10
产物：<outdir>/t<秒>.png、<outdir>/watch.csv、<outdir>/watch.log
"""
import argparse
import csv
import json
import os
import subprocess
import sys
import time

PKG = "com.tencent.tmgp.supercell.clashofclans"
DEV = os.environ.get("COC_DEV", "988e50454434544d46")
SERIAL = ["-s", DEV]
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def adb(*args, timeout=60):
    return subprocess.run(["adb"] + SERIAL + list(args), timeout=timeout,
                          capture_output=True, text=False)


def sh(cmd, timeout=60):
    return (adb("shell", cmd, timeout=timeout).stdout or b"").decode("utf-8", "replace")


def pidof():
    for tok in sh(f"pidof {PKG}", timeout=20).split():
        if tok.isdigit():
            return int(tok)
    return None


def shot(path):
    data = (adb("exec-out", "screencap", "-p", timeout=60).stdout or b"")
    if data:
        open(path, "wb").write(data)
        return True
    return False


def classify(path):
    try:
        sys.path.insert(0, ROOT)
        import cv2
        import coc_backend_mem as M
        img = cv2.imread(path)
        if img is None:
            return "noimg"
        kind, txt = M.village_probe(img)
        return kind
    except Exception as e:
        return "err:" + type(e).__name__


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", default="watch")
    ap.add_argument("--outdir", default=None)
    ap.add_argument("--dur", type=float, default=900)
    ap.add_argument("--every", type=float, default=10)
    ap.add_argument("--relaunch", action="store_true", default=True)
    ap.add_argument("--no-relaunch", dest="relaunch", action="store_false")
    a = ap.parse_args()

    outdir = a.outdir or f"/tmp/probe/{a.tag}"
    os.makedirs(outdir, exist_ok=True)
    csvp = os.path.join(outdir, "watch.csv")
    lg = open(os.path.join(outdir, "watch.log"), "a")

    def log(s):
        line = f"[{time.strftime('%H:%M:%S')}] {s}"
        print(line, flush=True)
        lg.write(line + "\n")
        lg.flush()

    sh("input keyevent KEYCODE_WAKEUP", timeout=20)
    sh("wm dismiss-keyguard", timeout=20)
    sh("svc power stayon true", timeout=20)

    t0 = time.time()
    n = 0
    deaths = 0
    rows = []
    while time.time() - t0 < a.dur:
        el = time.time() - t0
        p = pidof()
        if p is None:
            deaths += 1
            log(f"进程没了（第 {deaths} 次），重新拉起")
            sh(f"monkey -p {PKG} -c android.intent.category.LAUNCHER 1", timeout=40)
            time.sleep(6)
            continue
        n += 1
        pth = os.path.join(outdir, f"t{el:05.1f}.png")
        ok = shot(pth)
        kind = classify(pth) if ok else "noshot"
        rows.append(dict(t=round(el, 1), pid=p, kind=kind, png=os.path.basename(pth) if ok else ""))
        log(f"t={el:6.1f}s pid={p} kind={kind}")
        if kind in ("village", "login"):
            log(f"到 {kind} 了，停观察")
            break
        time.sleep(a.every)

    with open(csvp, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["t", "pid", "kind", "png"])
        w.writeheader()
        for r in rows:
            w.writerow(r)
    json.dump(dict(tag=a.tag, outdir=outdir, rows=rows, deaths=deaths),
              open(os.path.join(outdir, "meta.json"), "w"), ensure_ascii=False, indent=1)
    log(f"结束，帧 {len(rows)}，进程死 {deaths} 次")


if __name__ == "__main__":
    main()
