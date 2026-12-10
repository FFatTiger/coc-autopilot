#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""连着拉若干次，看哪一次能真的进到村庄，并且每一次死了记多久。

为什么要有这个：`probe_life.py` 一次只测一次，而实测寿命方差很大
（6.9 s / 11.3 s 都见过），一次跑不出结论。这个脚本把「反复试」做成正式的记录：
每一次单独记 存活秒数、死亡时画面判类、有没有留下新的 tombstone。

村庄判类分两步（贴着启动跑 OCR 太慢，会拖慢启动本身）：
  ① 便宜的粗筛：`coc_backend_mem.play_green()` 草地占比 >= GRASS_OK 才算候选
  ② 候选帧才跑 `coc_backend_mem.village_probe()` 出 kind + 画面文字
其余帧全部落盘，事后离线复判。

用法：
  python3 tools/probe_village.py --tag v1 --attempts 5
  python3 tools/probe_village.py --tag v2 --attempts 5 --restore-bak
  python3 tools/probe_village.py --tag v3 --attempts 5 --prewarm
"""
import argparse
import json
import os
import subprocess
import sys
import time

import cv2
import numpy as np

PKG = "com.tencent.tmgp.supercell.clashofclans"
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

DEV = ["adb"]
OUT = "/tmp/village"
LAUNCH_ACTIVITY = "com.tencent.ig.sgame.GameAppTencent"


def sh(*args, binary=False, timeout=120):
    p = subprocess.run(list(args), capture_output=True, timeout=timeout)
    if binary:
        return p.returncode, p.stdout
    return p.returncode, (p.stdout + p.stderr).decode("utf-8", "replace")


def adb_shell(cmd, timeout=120, binary=False):
    return sh(*DEV, "shell", cmd, binary=binary, timeout=timeout)


def adb_su(cmd, timeout=300):
    return sh(*DEV, "shell", "su -c", "'%s'" % cmd.replace("'", "'\\''"), timeout=timeout)


def alive():
    rc, out = adb_shell("pidof " + PKG)
    return out.strip() or None


def force_stop():
    adb_shell("am force-stop " + PKG)
    time.sleep(2.0)


def wake():
    adb_shell("input keyevent KEYCODE_WAKEUP")
    time.sleep(0.5)
    adb_shell("wm dismiss-keyguard")
    time.sleep(0.5)


def launch():
    adb_shell("monkey -p %s -c android.intent.category.LAUNCHER 1" % PKG)


def shot(path):
    rc, raw = adb_shell("screencap -p /sdcard/_pv.png && "
                        "cat /sdcard/_pv.png", binary=True, timeout=60)
    if rc == 0 and raw[:4] == b"\x89PNG":
        with open(path, "wb") as fh:
            fh.write(raw)
        return True
    return False


def tombstone_list():
    rc, out = adb_su("ls /data/data/%s/app_crashSight/" % PKG)
    if rc:
        return []
    return [t for t in out.split() if t.startswith("tomb_")]


def green_ratio(img):
    import coc_backend_mem as m
    small = cv2.resize(img, (540, 1110))
    box = tuple(int(v * 0.5) for v in m.PLAY_AREA)
    return m.play_green(small, box)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", default="v")
    ap.add_argument("--attempts", type=int, default=3)
    ap.add_argument("--dur", type=float, default=70.0, help="每次最多盯多久（秒）")
    ap.add_argument("--frida", action="store_true")
    ap.add_argument("--no-restart", action="store_true", help="第一次之后不 force-stop，直接再拉起")
    ap.add_argument("--restore-bak", action="store_true",
                    help="把 update/sc3d.bak、base-attachments.bak 的内容并回原目录（不覆盖已有）")
    ap.add_argument("--prewarm", action="store_true", help="先把 apk 和大文件读进 page cache")
    a = ap.parse_args()

    out = os.path.join(OUT, a.tag)
    os.makedirs(out, exist_ok=True)

    meta = {"tag": a.tag, "attempts": [], "notes": []}

    if a.restore_bak:
        meta["notes"].append("restore-bak 之前：")
        for d in ("sc3d", "base-attachments"):
            rc, o1 = adb_su("ls /data/data/%s/update/%s | wc -l" % (PKG, d))
            rc, o2 = adb_su("ls /data/data/%s/update/%s.bak | wc -l" % (PKG, d))
            meta["notes"].append("  %s=%s 个文件, %s.bak=%s 个文件"
                                 % (d, o1.strip(), d, o2.strip()))
            rc, o = adb_su("cp -n /data/data/%s/update/%s.bak/. /data/data/%s/update/%s/ "
                           "&& ls /data/data/%s/update/%s | wc -l"
                           % (PKG, d, PKG, d, PKG, d))
            meta["notes"].append("  cp -n 之后 %s=%s" % (d, o.strip()))
        meta["notes"].append("restore-bak 之后：")
        for l in meta["notes"][-4:]:
            print(l, flush=True)

    if a.prewarm:
        t0 = time.time()
        rc, o = adb_su("for f in /data/app/*/com.tencent.tmgp.supercell.clashofclans*/base.apk "
                       "/data/data/%s/update/assets.scdb "
                       "/data/data/%s/update/fingerprint.json; do "
                       "[ -f \"$f\" ] && dd if=$f of=/dev/null bs=1048576 2>/dev/null; done; "
                       "echo done" % (PKG, PKG))
        meta["notes"].append("prewarm %.1fs -> %s" % (time.time() - t0, o.strip()[:200]))
        print(meta["notes"][-1], flush=True)

    force_stop()
    wake()
    base_tomb = set(tombstone_list())

    for i in range(1, a.attempts + 1):
        pid = None
        frames = []
        rec = {"n": i, "frames": 0, "alive_s": None, "death_kind": None,
               "death_text": None, "village_s": None, "village_at": None,
               "loading_last": None, "err": None}
        t0 = time.time()
        launch()
        rec["launch_t"] = round(t0, 2)
        k = 0
        deadline = t0 + a.dur
        while time.time() < deadline:
            t = time.time() - t0
            if pid is None:
                pid = alive()
                if pid:
                    rec["pid"] = pid
            else:
                if not alive():
                    rec["alive_s"] = round(t, 1)
                    rec["death_at"] = round(time.time(), 2)
                    break
            if k % 2 == 0:                       # 每 2 拍抓一帧（screencap 本身要 ~1 s）
                p = os.path.join(out, "a%d_%05.1f.png" % (i, t))
                if shot(p):
                    frames.append((t, p))
                    rec["frames"] += 1
                    try:
                        img = cv2.imread(p)
                        if img is not None:
                            g = green_ratio(img)
                            rec["green"] = [round(t, 1), round(g, 3)]
                            if g >= 0.25:        # 便宜粗筛过了，才跑贵的 OCR
                                import coc_backend_mem as m
                                kind, txt = m.village_probe(img)
                                rec["kind_%05.1f" % t] = kind
                                rec["text_%05.1f" % t] = (txt or "")[:120]
                                if kind == "village":
                                    rec["village_s"] = round(t, 1)
                                    rec["village_at"] = p
                                    break
                            elif "正在载入" in (rec.get("last_text") or ""):
                                pass
                    except Exception as e:
                        rec["err"] = repr(e)[:160]
            k += 1
            time.sleep(0.4)

        # 死后的最后一帧 + 画面判类
        last = None
        for t, p in frames:
            img = cv2.imread(p)
            if img is None:
                continue
            import coc_backend_mem as m
            kind, txt = m.village_probe(img)
            if "正在载入" in (txt or "") or kind == "loading":
                last = (t, kind, (txt or "")[:80])
        if last and rec["alive_s"]:
            rec["loading_last"] = last
        if rec["alive_s"] is None and "village_s" not in rec:
            rec["alive_s"] = round(time.time() - t0, 1)

        now_tomb = set(tombstone_list())
        rec["new_tombstones"] = sorted(now_tomb - base_tomb)
        meta["attempts"].append(rec)
        print(json.dumps(rec, ensure_ascii=False), flush=True)

        if rec.get("village_s"):
            break
        if i < a.attempts:
            time.sleep(3.0)
            if not a.no_restart:
                force_stop()
            wake()
            base_tomb = set(tombstone_list())

    with open(os.path.join(out, "meta.json"), "w") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=2)
    print(json.dumps(meta, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()