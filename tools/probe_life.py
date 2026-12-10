#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测「游戏能活多久」的对照工具。

一轮 = force-stop → 唤醒解锁 → 拉起（monkey / am start，可带 frida spawn）→
每 0.35s 查一次 pidof、每 ~1.2s 抓一帧存盘，直到进程消失或到点。
帧全部存下来、**分类离线做**（OCR 在设备旁边跑会拖慢启动本身）。

用法：
  python3 tools/probe_life.py --tag base1                # 裸启动，不带 frida
  python3 tools/probe_life.py --tag frida1 --frida       # 挂 frida 的对照
  python3 tools/probe_life.py --tag warm1 --prewarm      # 先预热 page cache
  python3 tools/cap_life.py <outdir>                     # 离线给帧分类

产物：
  <outdir>/t<秒>.png        每一帧
  <outdir>/meta.json        活了多久、什么时候死、帧数
  <outdir>/logcat.txt       这一段 logcat
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time

PKG = "com.tencent.tmgp.supercell.clashofclans"
ACT = "com.tencent.tmgp.supercell.clashofclans/com.epicgames.ue4.SplashActivity"
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def adb(*args, timeout=60, binary=False):
    return subprocess.run(["adb"] + list(args), timeout=timeout,
                          capture_output=True, text=not binary)


def pidof():
    out = adb("shell", f"pidof {PKG}", timeout=20).stdout.strip()
    for tok in out.split():
        if tok.isdigit():
            return int(tok)
    return None


def sh(cmd, timeout=60):
    return adb("shell", cmd, timeout=timeout)


def wake_unlock():
    sh("input keyevent KEYCODE_WAKEUP", timeout=20)
    time.sleep(0.8)
    sh("wm dismiss-keyguard", timeout=20)
    time.sleep(0.4)
    sh("svc power stayon true", timeout=20)


def force_stop():
    sh(f"am force-stop {PKG}", timeout=30)          # am 走 shell 用户，不走 su
    for _ in range(30):
        if pidof() is None:
            return True
        time.sleep(0.3)
    return False


def prewarm(dur=None):
    """把大文件整份读一遍塞进 page cache。这台机的 dd 不认 bs=1M，得写 bs=1048576。"""
    cmds = []
    apk = sh(f"su -c 'pm path {PKG}'", timeout=30).stdout.strip()
    m = re.search(r"package:(\S+)", apk)
    if m:
        cmds.append(m.group(1))
    base = f"/data/data/{PKG}"
    for sub in ("update/events", "update/sc3d", "update/base-attachments"):
        p = sh(f"su -c 'du -s {base}/{sub} 2>/dev/null'", timeout=60).stdout.strip()
        if p:
            cmds.append(base + "/" + sub)
    t0 = time.time()
    for c in cmds:
        sh(f"su -c 'dd if={c} of=/dev/null bs=1048576 2>/dev/null'", timeout=dur or 600)
    return dict(cmds=cmds, seconds=round(time.time() - t0, 1))


def launch(mode):
    if mode == "monkey":
        sh(f"monkey -p {PKG} -c android.intent.category.LAUNCHER 1", timeout=40)
    elif mode == "am":
        sh(f"am start -n {PKG}/{ACT.split('/')[-1]}", timeout=40)
    else:
        raise SystemExit("bad launch mode " + mode)


def frida_spawn(script=None):
    """挂 frida 起。返回 (pid, proc) 或 (None, None)。"""
    import frida  # 只在 --frida 时才 import
    dev = frida.get_usb_device(timeout=15)
    pid = dev.spawn([PKG])
    sess = dev.attach(pid)
    if script:
        with open(script) as f:
            mod = sess.create_script(f.read())
            mod.load()
    dev.resume(pid)
    return pid, sess


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", required=True)
    ap.add_argument("--outdir", default=None)
    ap.add_argument("--launch", default="monkey", choices=["monkey", "am"])
    ap.add_argument("--frida", action="store_true")
    ap.add_argument("--script", default=os.path.join(HERE, "hook_g.js"))
    ap.add_argument("--no-frida-script", action="store_true",
                    help="挂 frida 但不加载抓包脚本（只测 frida 本身的影响）")
    ap.add_argument("--prewarm", action="store_true")
    ap.add_argument("--dur", type=float, default=90.0)
    ap.add_argument("--keep", action="store_true", help="启动前先不 force-stop")
    a = ap.parse_args()

    outdir = a.outdir or os.path.join("/tmp/probe", a.tag)
    os.makedirs(outdir, exist_ok=True)

    meta = dict(tag=a.tag, launch=a.launch, frida=a.frida, prewarm=a.prewarm,
                start=None, death=None, alive_s=None, frames=[], notes=[])

    if a.prewarm:
        meta["prewarm_info"] = prewarm()
        print("prewarm:", json.dumps(meta["prewarm_info"], ensure_ascii=False))

    if not a.keep:
        force_stop()
        time.sleep(1.5)
    wake_unlock()

    sh("logcat -c", timeout=20)
    sess = None
    if a.frida:
        try:
            pid, sess = frida_spawn(None if a.no_frida_script else a.script)
            meta["frida_pid"] = pid
        except Exception as e:
            meta["notes"].append(f"frida_spawn_failed: {type(e).__name__}: {e}")
            sess = None
    t0 = time.time()
    meta["start"] = t0
    if not a.frida:
        launch(a.launch)

    last_shot = 0.0
    idx = 0
    while True:
        el = time.time() - t0
        if el > a.dur:
            meta["death"] = "timeout"
            break
        p = pidof()
        if p is None and el > 1.5:
            meta["death"] = el
            break
        meta.setdefault("pids", {})[p] = el
        if el - last_shot >= 1.2:
            last_shot = el
            idx += 1
            pth = os.path.join(outdir, f"t{el:05.1f}.png")
            try:
                r = adb("exec-out", "screencap", "-p", timeout=40, binary=True)
                with open(pth, "wb") as f:
                    f.write(r.stdout or b"")
                if not r.stdout:
                    meta["frames"].append(dict(path=pth, t=round(el, 1), err="empty"))
                    continue
            except Exception as e:
                meta["notes"].append(f"shot@{el:.1f}: {type(e).__name__}: {e}")
            meta["frames"].append(dict(path=pth, t=round(el, 1)))
        time.sleep(0.35)

    # 等 ActivityManager 把「has died / exited due to signal」写进 buffer 再抓 logcat
    time.sleep(3.0)

    meta["alive_s"] = round((meta["death"] or 0) if isinstance(meta["death"], float)
                            else a.dur, 1)
    if isinstance(meta["death"], float):
        meta["alive_s"] = round(meta["death"], 1)

    try:
        lg = sh("logcat -d -v time", timeout=60).stdout
        with open(os.path.join(outdir, "logcat.txt"), "w") as f:
            f.write(lg)
        keep = [l for l in lg.splitlines()
                if re.search(r"signal|crash|died|Force finishing|ANR|Killing|Zygote|tombstone", l, re.I)]
        meta["logcat_hits"] = keep[-40:]
    except Exception as e:
        meta["notes"].append(f"logcat: {e}")

    if sess is not None:
        try:
            sess.detach()
        except Exception:
            pass

    with open(os.path.join(outdir, "meta.json"), "w") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    print(json.dumps(dict(tag=a.tag, alive_s=meta["alive_s"], death=meta["death"],
                          frames=len(meta["frames"]), outdir=outdir,
                          notes=meta["notes"], logcat_hits=meta.get("logcat_hits", [])[-15:]),
                     ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()