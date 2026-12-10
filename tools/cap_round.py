#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一轮「先挂抓包、再拉起」的进村采集（t-ap85）。

和 village_run.py 的区别：抓包进程**先**起来（frida 已经连好、在等进程出现），
然后再拉起游戏，所以能从 t≈0 覆盖整段，不用抢时间。截图在同一轮里跑，
frame 名带毫秒时间戳，index 里记 wall clock，能和抓包记录里的 wall 直接配对。

用法：
  python3 tools/cap_round.py --outdir work/capX [--dur 25] [--gap 8] [--shot-interval 1.0]

产物：
  cap.jsonl / cap.log        抓包
  shots/f_<HHMMSSmmm>.png    帧
  shots_index.jsonl          {file, wall, t_rel}
  meta.json                  寿命 / 死因 / 帧数 / 抓包行数
"""
import argparse
import json
import os
import subprocess
import sys
import time

PKG = "com.tencent.tmgp.supercell.clashofclans"
DEV = os.environ.get("COC_DEV", "988e50454434544d46")
HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable


def adb(*args, timeout=90, binary=False):
    return subprocess.run(["adb", "-s", DEV] + list(args), timeout=timeout,
                          capture_output=True, text=not binary)


def sh(cmd, timeout=90):
    return adb("shell", cmd, timeout=timeout).stdout


def pidof():
    out = sh(f"pidof {PKG}", timeout=20).strip()
    for tok in out.split():
        if tok.isdigit():
            return int(tok)
    return None


def force_stop():
    sh(f"am force-stop {PKG}", timeout=40)
    for _ in range(40):
        if pidof() is None:
            return
        time.sleep(0.25)


def stamp():
    t = time.time()
    ms = int((t - int(t)) * 1000)
    return time.strftime("%H%M%S", time.localtime(t)) + f"{ms:03d}", t


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--outdir", required=True)
    ap.add_argument("--dur", type=float, default=25.0)
    ap.add_argument("--gap", type=float, default=8.0)
    ap.add_argument("--cap-dur", type=float, default=90.0)
    ap.add_argument("--js", default="hook_g.js")
    ap.add_argument("--shot-interval", type=float, default=1.0)
    ap.add_argument("--no-cap", action="store_true")
    ap.add_argument("--settle", type=float, default=3.0, help="抓包进程起来后等多久再拉起")
    a = ap.parse_args()

    outdir = os.path.abspath(a.outdir)
    sdir = os.path.join(outdir, "shots")
    os.makedirs(sdir, exist_ok=True)
    idx = open(os.path.join(outdir, "shots_index.jsonl"), "w")
    meta = dict(outdir=outdir, started=time.strftime("%Y-%m-%d %H:%M:%S"), dur=a.dur)

    force_stop()
    time.sleep(a.gap)
    sh("input keyevent KEYCODE_WAKEUP", timeout=20)
    time.sleep(0.6)
    sh("wm dismiss-keyguard", timeout=20)
    sh("svc power stayon true", timeout=20)
    sh("logcat -c", timeout=30)

    proc = None
    caplog = None
    if not a.no_cap:
        caplog = open(os.path.join(outdir, "cap.log"), "w")
        proc = subprocess.Popen(
            [PY, os.path.join(HERE, "cap_sock3.py"), os.path.join(outdir, "cap.jsonl"),
             "--dur", str(a.cap_dur), "--js", a.js],
            stdout=caplog, stderr=subprocess.STDOUT)
        print("cap process up, waiting for pid...", flush=True)
        time.sleep(a.settle)

    t0 = time.time()
    subprocess.Popen(["adb", "-s", DEV, "shell",
                      f"monkey -p {PKG} -c android.intent.category.LAUNCHER 1"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    death = None
    seen = None
    nshot = 0
    next_shot = 0.0
    while time.time() - t0 < a.dur:
        pid = pidof()
        rel = time.time() - t0
        if pid:
            seen = pid
        elif seen is not None:
            death = time.time()
            print(f"died at {rel:.1f}s", flush=True)
            break
        if rel >= next_shot:
            s, wall = stamp()
            p = os.path.join(sdir, f"f_{s}.png")
            r = adb("exec-out", "screencap", "-p", timeout=45, binary=True)
            if r.returncode == 0 and len(r.stdout) > 20000:
                with open(p, "wb") as f:
                    f.write(r.stdout)
                nshot += 1
                idx.write(json.dumps(dict(file=p, wall=wall, t_rel=round(wall - t0, 3))) + "\n")
                idx.flush()
            next_shot = (time.time() - t0) + a.shot_interval
        time.sleep(0.2)

    life = round((death or time.time()) - t0, 1)
    time.sleep(0.5)
    log = sh("logcat -d -t 600", timeout=90)
    last = [l.strip() for l in log.splitlines()
            if ("SupercellId" in l or "SupercellSocial" in l or "Fatal" in l
                or "exited due to signal" in l)]
    meta.update(life=life, died=bool(death), shots=nshot, pid=seen, tail=last[-8:])
    if proc:
        time.sleep(0.3)
        proc.terminate()
        time.sleep(0.5)
    idx.close()
    with open(os.path.join(outdir, "meta.json"), "w") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    print(f"life={life}s shots={nshot} pid={seen}", flush=True)


if __name__ == "__main__":
    main()
