#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一次启动的全量仪表：帧 + /proc/<pid>/maps 连采 + logcat + tombstone 归档 + 时间线。

为什么：进村窗口只有 3~20 秒，帧（要看画面）、maps（要解 tombstone 的 pc）、
抓包（要 25195 明文）三样必须在**同一次启动**里同时拿到，且都要带时间戳，
否则"同一时刻的截图和包"根本对不上。

用法：
  python3 tools/run_inst.py --tag r1                      # 裸启动
  python3 tools/run_inst.py --tag r2 --span r2/proto.jsonl --js hook_g.js --dur 90
                                                          # frida spawn 抓包 + 仪表
产物（work/inst/<tag>/）：
  timeline.json       pid / 存活 / 每帧 / 每份 maps / 死亡 / tomb 列表
  f_<t>.png           帧（t = 拉起后秒数）
  maps_<t>.txt.gz     /proc/<pid>/maps 快照
  logcat.txt          这一段 logcat
  tomb_*              归档的新 CrashSight tombstone
"""
import argparse
import gzip
import json
import os
import re
import subprocess
import sys
import time

PKG = "com.tencent.tmgp.supercell.clashofclans"
DEV = os.environ.get("COC_DEV", "988e50454434544d46")
SER = ["-s", DEV]
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
OUT = os.path.join(ROOT, "work", "inst")

# (frame 间隔, maps 间隔) 秒
FRAME_DT = 0.0
MAPS_DT = 2.0


def adb(*args, timeout=60):
    return subprocess.run(["adb"] + SER + list(args), timeout=timeout,
                          capture_output=True, text=False)


def sh(cmd, timeout=60):
    return (adb("shell", cmd, timeout=timeout).stdout or b"").decode("utf-8", "replace")


def su(cmd, timeout=120):
    return sh("su -c '%s'" % cmd, timeout=timeout)


def pidof():
    for tok in sh("pidof %s" % PKG, timeout=20).split():
        if tok.isdigit():
            return int(tok)
    return None


def wake():
    sh("input keyevent KEYCODE_WAKEUP", timeout=20)
    time.sleep(0.4)
    sh("wm dismiss-keyguard", timeout=20)
    time.sleep(0.4)


def force_stop():
    sh("am force-stop %s" % PKG, timeout=60)


def shot(path):
    p = adb("exec-out", "screencap -p", timeout=60)
    raw = p.stdout or b""
    if raw[:4] == b"\x89PNG":
        with open(path, "wb") as fh:
            fh.write(raw)
        return True
    return False


def dump_maps(pid, path):
    out = sh("su -c 'cat /proc/%d/maps'" % pid, timeout=60)
    if "rw-p" not in out and "r-xp" not in out:
        return None
    with gzip.open(path, "wb") as fh:
        fh.write(out.encode())
    return len(out)


def tomb_files():
    return su("ls -la /data/data/%s/app_crashSight/" % PKG).splitlines()


def tombstones():
    o = su("ls /data/data/%s/app_crashSight/ | grep tomb_" % PKG)
    return [x for x in o.split() if x.startswith("tomb_")]


def pull_tomb(name, dest):
    raw = adb("exec-out", "su -c 'cat /data/data/%s/app_crashSight/%s'" % (PKG, name),
              timeout=120).stdout or b""
    if raw:
        with open(dest, "wb") as fh:
            fh.write(raw)
    return len(raw)


def parse_tomb(path):
    txt = open(path, "rb").read().decode("utf-8", "replace")
    d = {}
    m = re.search(r"time: (\S+ \S+)", txt)
    if m:
        d["time"] = m.group(1)
    m = re.search(r"pid: (\d+), tid: (\d+), name: (\S*)", txt)
    if m:
        d["pid"], d["tid"], d["thread"] = int(m.group(1)), int(m.group(2)), m.group(3)
    m = re.search(r"signal: (\d+) \((\w+)\), code: (\d+) \(\w+\) fault addr: (0x[0-9a-f]+)", txt)
    if m:
        d["signal"], d["sig_name"], d["code"], d["fault"] = int(m.group(1)), m.group(2), int(m.group(3)), m.group(4)
    m = re.search(r"r30: (0x[0-9a-f]+)\s+sp: (0x[0-9a-f]+)\s+pc: (0x[0-9a-f]+)", txt)
    if m:
        d["r30"], d["sp"], d["pc"] = m.group(1), m.group(2), m.group(3)
    return d


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", required=True)
    ap.add_argument("--dur", type=float, default=90.0)
    ap.add_argument("--span", default=None, help="抓包输出 jsonl（会以 frida spawn 启动游戏）")
    ap.add_argument("--js", default="hook_g.js")
    ap.add_argument("--attach", action="store_true",
                    help="抓包改成「先 monkey 启动、再让 frida 追上去」，不用 spawn")
    ap.add_argument("--no-stop", action="store_true", help="不 force-stop，直接拉起")
    ap.add_argument("--maps-dt", type=float, default=MAPS_DT)
    ap.add_argument("--frame-dt", type=float, default=FRAME_DT)
    a = ap.parse_args()

    out = os.path.join(OUT, a.tag)
    os.makedirs(out, exist_ok=True)
    tl = dict(tag=a.tag, frames=[], maps=[], tombs_new=[], dur=a.dur, span=a.span)

    base_tombs = set(tombstones())
    tl["tombs_before"] = sorted(base_tombs)

    if not a.no_stop:
        force_stop()
    wake()

    cap_proc = None
    t0 = time.time()
    sh("logcat -c", timeout=30)
    if not a.span or a.attach:
        sh("monkey -p %s -c android.intent.category.LAUNCHER 1" % PKG, timeout=60)
    if a.span:
        cap_path = a.span if os.path.isabs(a.span) else os.path.join(out, a.span)
        argv = [sys.executable, os.path.join(HERE, "cap_sock3.py"), cap_path,
                "--dur", str(a.dur + 15), "--js", a.js]
        if not a.attach:
            argv.insert(3, "--spawn")
        cap_proc = subprocess.Popen(argv,
                                    stdout=open(os.path.join(out, "cap.log"), "wb"),
                                    stderr=subprocess.STDOUT)
    tl["launch_wall"] = round(t0, 2)
    tl["launch_iso"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t0))

    pid = None
    death = None
    next_maps = 0.0
    deadline = t0 + a.dur
    while time.time() < deadline:
        t = time.time() - t0
        if pid is None:
            pid = pidof()
            if pid:
                tl["pid"] = pid
                tl["pid_t"] = round(t, 2)
        else:
            if not pidof():
                death = round(t, 2)
                tl["alive_s"] = death
                tl["death_wall"] = round(time.time(), 2)
                break
        if t >= next_maps:
            if pid:
                p = os.path.join(out, "maps_%05.1f.txt.gz" % t)
                n = dump_maps(pid, p)
                if n:
                    tl["maps"].append([round(t, 2), p[len(out) + 1:], n])
            next_maps = t + a.maps_dt
        p = os.path.join(out, "f_%05.1f.png" % t)
        ts = time.time() - t0
        if shot(p):
            tl["frames"].append([round(ts, 2), os.path.basename(p), round(time.time(), 3)])
        else:
            try:
                os.unlink(p)
            except OSError:
                pass
        if a.frame_dt:
            time.sleep(a.frame_dt)

    if death is None and pid:
        tl["alive_s"] = round(time.time() - t0, 1)
        tl["death_kind"] = "still_alive_at_deadline"

    if cap_proc:
        try:
            cap_proc.wait(timeout=max(10, a.dur + 30))
        except subprocess.TimeoutExpired:
            cap_proc.kill()
        tl["cap_rc"] = cap_proc.returncode

    # logcat：这段窗口
    lc = adb("logcat", "-d", "-v", "threadtime", timeout=120).stdout or b""
    with open(os.path.join(out, "logcat.txt"), "wb") as fh:
        fh.write(lc)
    text = lc.decode("utf-8", "replace")
    hits = [l for l in text.splitlines()
            if PKG in l and ("died" in l or "has died" in l) or "exited due to signal" in l]
    tl["logcat_death"] = hits[-6:]

    # 新 tombstone
    for name in sorted(set(tombstones()) - base_tombs):
        dest = os.path.join(out, "tomb_" + name)
        n = pull_tomb(name, dest)
        d = parse_tomb(dest) if n else {}
        d["file"] = name
        tl["tombs_new"].append(d)
    # 没有新的就把现存的最近一份也解析出来对照
    tl["tombs_all"] = sorted(tombstones())

    with open(os.path.join(out, "timeline.json"), "w") as fh:
        json.dump(tl, fh, indent=1, ensure_ascii=False)
    brief = {k: tl[k] for k in ("pid", "alive_s", "death_kind", "logcat_death", "tombs_new") if k in tl}
    brief["frames"] = len(tl["frames"])
    brief["maps"] = len(tl["maps"])
    print(json.dumps(brief, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
