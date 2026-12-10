#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一轮「拦住 CrashSight 的 sigaction、逼 debuggerd 落 tombstone」的启动（t-ap85）。

为什么要这么绕：CrashSight 抢了 SIGSEGV/SIGBUS 的处理器，但它对常态死亡不写 tombstone
（docs/crash.md §3）。frida 的 Process.setExceptionHandler 又会被它后来的注册盖掉。
把 sigaction 的注册请求直接拒掉，处理器就保持 bionic 装的 debuggerd 那个 → 崩了就有
/data/tombstones/tombstone_XX，带完整 backtrace + 线程名。

用法：
  python3 tools/tomb_round.py --outdir work/tomb1 [--dur 40]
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
HOST = os.environ.get("FRIDA_HOST", "192.168.31.67:27042")
HERE = os.path.dirname(os.path.abspath(__file__))


def adb(*args, timeout=90, binary=False):
    return subprocess.run(["adb", "-s", DEV] + list(args), timeout=timeout,
                          capture_output=True, text=not binary)


def sh(cmd, timeout=90):
    return adb("shell", cmd, timeout=timeout).stdout


def pidof():
    out = sh(f"pidof {PKG}", timeout=20).strip()
    for t in out.split():
        if t.isdigit():
            return int(t)
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--outdir", required=True)
    ap.add_argument("--dur", type=float, default=40.0)
    ap.add_argument("--js", default="hook_sigaction_hold.js")
    ap.add_argument("--no-spawn", action="store_true", help="用 monkey 起，frida 只做 spawn 替代（不稳，默认不用）")
    a = ap.parse_args()
    import frida

    outdir = os.path.abspath(a.outdir)
    os.makedirs(outdir, exist_ok=True)
    meta = dict(started=time.strftime("%Y-%m-%d %H:%M:%S"))

    before = set(sh("su -c 'ls /data/tombstones'").split())

    sh(f"am force-stop {PKG}")
    time.sleep(8)
    sh("input keyevent KEYCODE_WAKEUP")
    time.sleep(0.6)
    sh("wm dismiss-keyguard")
    sh("svc power stayon true")
    sh("logcat -c")
    # 清掉旧 tombstone？不清，只比较新增

    dev = frida.get_device_manager().add_remote_device(HOST)
    pid = dev.spawn([PKG])
    sess = dev.attach(pid)
    msgs = []
    js = sess.create_script(open(os.path.join(HERE, a.js)).read())

    def on_message(m, data):
        if m["type"] == "send":
            msgs.append(m["payload"])
            print(json.dumps(m["payload"], ensure_ascii=False)[:240], flush=True)
        else:
            print("MSG", str(m)[:200], flush=True)

    js.on("message", on_message)
    t0 = time.time()
    js.load()
    dev.resume(pid)
    print(f"spawned pid={pid} at +{time.time()-t0:.2f}s", flush=True)

    death = None
    seen = False
    while time.time() - t0 < a.dur:
        if sh(f"pidof {PKG}").strip():
            seen = True
        elif seen:
            death = time.time()
            break
        time.sleep(0.35)
    print(f"died at {death and round(death-t0,1)}s", flush=True)
    time.sleep(2.5)          # debuggerd 写完 tombstone 要一点时间

    after = sh("su -c 'ls /data/tombstones'").split()
    new = [x for x in after if x not in before]
    meta.update(pid=pid, life=round((death or time.time()) - t0, 1), new_tombs=new,
                msgs=msgs)
    print("new tombstones:", new, flush=True)

    if new:
        # 取最新的那个
        newest = max(new, key=lambda n: int(re.sub(r"\D", "", n) or 0))
        dst = os.path.join(outdir, newest + ".txt")
        raw = adb("shell", f"su -c 'cat /data/tombstones/{newest}'", binary=True, timeout=60)
        data = raw.stdout
        with open(dst, "wb") as f:
            f.write(data)
        txt = data.decode("utf-8", "replace")
        with open(os.path.join(outdir, "tomb_summary.txt"), "w") as f:
            f.write(txt)
        lines = txt.splitlines()
        head = [l for l in lines[:30]]
        print("\n".join(head), flush=True)
        meta["tomb"] = dst

    # 顺手拉一段 logcat
    log = sh("logcat -d -t 1500")
    with open(os.path.join(outdir, "logcat.txt"), "w") as f:
        f.write(log)
    with open(os.path.join(outdir, "meta.json"), "w") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
