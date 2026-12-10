#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""catch_signal.py —— 抓游戏崩溃现场（原生回溯）。

前面几轮任务一直卡在「游戏 11 秒左右就死、没有任何 tombstone」上。
CrashSight 只给 SIGSEGV 那一次留了记录，常见的 SIGBUS 什么都没有。
这个脚本用 frida 的 Process.setExceptionHandler 在信号处理链的最前面
插一层，把出错地址 / 访存类型 / 线程名 / 原生回溯打出来，然后返回 false
让游戏按原来的方式继续崩 —— 行为不变，只是留下证据。

用法：
  python3 tools/catch_signal.py [--host 127.0.0.1:27042] [--dur 40]
                                [--delay 3] [--out /tmp/sig.jsonl]

--delay 是 resume 之后等多久再 load 脚本。要大于游戏装 CrashSight
handler 的时间，否则游戏自己的 handler 会盖掉 frida 的，我们就看不到了。
"""
import argparse
import json
import os
import subprocess
import sys
import time

PKG = "com.tencent.tmgp.supercell.clashofclans"
HERE = os.path.dirname(os.path.abspath(__file__))
JS = os.path.join(HERE, "hook_signal.js")


def sh(cmd, timeout=60):
    p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
    return p.stdout.strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=os.environ.get("FRIDA_HOST", "127.0.0.1:27042"))
    ap.add_argument("--dur", type=float, default=40.0)
    ap.add_argument("--delay", type=float, default=3.0)
    ap.add_argument("--out", default="/tmp/sig.jsonl")
    ap.add_argument("--load-delay", type=float, default=0.0,
                    help="resume 之后等多久再 load 脚本（要晚于 CrashSight 装 handler）")
    ap.add_argument("--attach", action="store_true",
                    help="用 monkey 原生拉起，等 --delay 秒后再挂 frida（启动路径和平时一致）")
    a = ap.parse_args()

    import frida

    sh("adb forward tcp:27042 tcp:27042")
    dev = frida.get_device_manager().add_remote_device(a.host)

    out = open(a.out, "w")

    def on_message(msg, data=None):
        if msg["type"] == "send":
            rec = msg["payload"]
            print("[%6.2fs] %s" % (time.time() - t0, json.dumps(rec, ensure_ascii=False)),
                  flush=True)
            out.write(json.dumps(rec, ensure_ascii=False) + "\n")
            out.flush()
        else:
            print("MSG", msg, flush=True)

    sh("adb shell 'am force-stop %s'" % PKG)
    time.sleep(2)
    sh("adb shell input keyevent KEYCODE_WAKEUP")
    time.sleep(0.5)
    sh("adb shell wm dismiss-keyguard")
    time.sleep(0.5)

    t0 = time.time()
    if a.attach:
        # 用 monkey 原生拉起（和平时一样的启动路径），再轮询 frida 自己的
        # 进程列表等它出现 —— 实测 adb pidof 先能看到，frida 要晚 5 秒左右
        # 才把这个进程列出来，早了 attach 会报 process not found。
        sh("adb shell 'monkey -p %s -c android.intent.category.LAUNCHER 1 >/dev/null 2>&1'" % PKG)
        pid = None
        deadline = time.time() + a.delay + 20
        while time.time() < deadline:
            for pr in dev.enumerate_processes():
                if pr.name == PKG:
                    pid = pr.pid
                    break
            if pid:
                break
            time.sleep(0.4)
        if pid is None:
            print("frida 一直没看到游戏进程", flush=True)
            return 1
        print("attaching pid=%d at +%.1fs" % (pid, time.time() - t0), flush=True)
        sess = dev.attach(pid)
    else:
        print("spawning %s" % PKG, flush=True)
        pid = dev.spawn([PKG])
        sess = dev.attach(pid)
        dev.resume(pid)
    if a.load_delay > 0:
        time.sleep(a.load_delay)
    script = sess.create_script(open(JS).read())
    script.on("message", on_message)
    script.load()
    print("script loaded at +%.1fs; watching %.0fs" % (time.time() - t0, a.dur), flush=True)

    last_alive = 0.0
    seen = False
    while time.time() - t0 < a.dur:
        alive = sh("adb shell 'pidof %s'" % PKG, timeout=10)
        if alive:
            seen = True
            last_alive = time.time() - t0
        else:
            if seen:
                break          # 见过之后再消失才是真死
            if time.time() - t0 > 8:   # 8 秒都还没出现，别等了
                break
        time.sleep(0.5)
    print("game alive %.1fs (measured from resume)" % last_alive, flush=True)

    try:
        script.unload()
        sess.detach()
    except Exception:
        pass
    out.close()
    print("wrote", a.out)


if __name__ == "__main__":
    main()