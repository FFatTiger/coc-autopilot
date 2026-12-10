#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""进村窗口里的「同刻图 + 包」采集（t-ap85）。

一次运行 = 冷启动 + 抓包 + 后台截图（带毫秒时间戳 + wall clock 索引）+ 可选动作计划。

为什么这么排：
  - 抓包必须是 spawn（cap_sock3 --spawn）才能覆盖到进村那一刻的 25195；attach 会漏掉开头。
  - 截图不能「看到村庄再截」——反应过来就晚了，所以整段 0.5s 一张，事后按 wall clock 配对。
  - 图名带毫秒 + shots_index.jsonl 里记 wall，抓包记录里也有 wall，两边能对上。

用法：
  # 只抓图和包（进村窗口里什么都不点）
  python3 tools/village_run.py --outdir docs/probe/20261210/capV4 --dur 90

  # 带动作计划（t 是启动后的秒）
  python3 tools/village_run.py --outdir docs/probe/20261210/capV5 --dur 120 \
      --plan '[{"t":22,"act":"shot","name":"village"},
               {"t":24,"act":"tap","xy":[2060,276],"name":"gem_shop"},
               {"t":27,"act":"shot","name":"gem_shop"},
               {"t":29,"act":"key","key":"BACK"},
               {"t":50,"act":"shot","name":"after20s"}]'

  # 抓包已经起好了，只补截图（attach 到已有进程）
  python3 tools/village_run.py --outdir ... --no-cap

产物 <outdir>/：
  shots/<tag>_<HHMMSSmmm>.png    每张图（tag = f 普通帧 / v 命名帧）
  shots_index.jsonl              {file, wall, t_rel, tag}
  cap.jsonl                      抓包（cap_sock3.py 写的）
  cap.log                        抓包进程的 stderr
  meta.json                      寿命、死因、是否 survived
"""
import argparse
import json
import os
import subprocess
import sys
import threading
import time

PKG = "com.tencent.tmgp.supercell.clashofclans"
DEV = os.environ.get("COC_DEV", "988e50454434544d46")
HERE = os.path.dirname(os.path.abspath(__file__))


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


def wake_unlock():
    sh("input keyevent KEYCODE_WAKEUP", timeout=20)
    time.sleep(0.6)
    sh("wm dismiss-keyguard", timeout=20)
    time.sleep(0.3)
    sh("svc power stayon true", timeout=20)


def force_stop():
    sh(f"am force-stop {PKG}", timeout=40)
    for _ in range(40):
        if pidof() is None:
            return True
        time.sleep(0.25)
    return False


def shot(path):
    r = adb("exec-out", "screencap", "-p", timeout=45, binary=True)
    if r.returncode == 0 and len(r.stdout) > 20000:
        with open(path, "wb") as f:
            f.write(r.stdout)
        return True
    return False


def stamp():
    t = time.time()
    ms = int((t - int(t)) * 1000)
    return time.strftime("%H%M%S", time.localtime(t)) + f"{ms:03d}", t


class Shotter(threading.Thread):
    def __init__(self, dirpath, index_fh, interval=0.5, t0=None):
        super().__init__(daemon=True)
        self.dirpath = dirpath
        self.index_fh = index_fh
        self.interval = interval
        self.t0 = t0 or time.time()
        self.stop_flag = threading.Event()
        self.n = 0

    def _one(self, tag):
        s, wall = stamp()
        p = os.path.join(self.dirpath, f"{tag}_{s}.png")
        try:
            ok = shot(p)
        except Exception as e:
            print("shot err", e, file=sys.stderr)
            return None
        if not ok:
            return None
        self.n += 1
        rel = round(wall - self.t0, 3)
        self.index_fh.write(json.dumps(dict(file=p, wall=wall, t_rel=rel, tag=tag)) + "\n")
        self.index_fh.flush()
        return p

    def run(self):
        while not self.stop_flag.is_set():
            self._one("f")
            self.stop_flag.wait(self.interval)

    def stop(self):
        self.stop_flag.set()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--outdir", required=True)
    ap.add_argument("--dur", type=float, default=90.0)
    ap.add_argument("--cap", type=float, default=180.0, help="抓包进程自己的持续时间")
    ap.add_argument("--no-cap", action="store_true")
    ap.add_argument("--mode", default="spawn", choices=["spawn", "attach"])
    ap.add_argument("--attach-at", type=float, default=9.0)
    ap.add_argument("--js", default="hook_g.js")
    ap.add_argument("--interval", type=float, default=0.5)
    ap.add_argument("--plan", default="")
    ap.add_argument("--gap", type=float, default=8.0)
    ap.add_argument("--keep-running", action="store_true", help="到 --dur 也不 force-stop")
    a = ap.parse_args()

    outdir = os.path.abspath(a.outdir)
    sdir = os.path.join(outdir, "shots")
    os.makedirs(sdir, exist_ok=True)
    idx_fh = open(os.path.join(outdir, "shots_index.jsonl"), "w")
    plan = sorted(json.loads(a.plan), key=lambda x: x["t"]) if a.plan else []
    meta = dict(outdir=outdir, mode=a.mode, plan=plan, started=time.strftime("%Y-%m-%d %H:%M:%S"))

    caplog = None
    if not a.no_cap:
        capjsonl = os.path.join(outdir, "cap.jsonl")
        args = [sys.executable, os.path.join(HERE, "cap_sock3.py"), capjsonl,
                "--dur", str(a.cap), "--js", a.js]
        if a.mode == "spawn":
            args.append("--spawn")
            # spawn 模式：cap_sock3 自己拉起游戏，我们不碰
            caplog = open(os.path.join(outdir, "cap.log"), "w")
            t0 = time.time()
            proc = subprocess.Popen(args, stdout=caplog, stderr=subprocess.STDOUT)
            print("cap spawn started", flush=True)
            while time.time() - t0 < 40 and pidof() is None:
                time.sleep(0.3)
        else:
            # attach 模式：先自己拉起，到 --attach-at 再起抓包
            force_stop()
            time.sleep(a.gap)
            wake_unlock()
            sh("logcat -c", timeout=30)
            subprocess.Popen(["adb", "-s", DEV, "shell",
                              f"monkey -p {PKG} -c android.intent.category.LAUNCHER 1"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            t0 = time.time()
            while time.time() - t0 < 2 and pidof() is None:
                time.sleep(0.2)
            while time.time() - t0 < a.attach_at:
                if pidof() is None:
                    break
                time.sleep(0.2)
            caplog = open(os.path.join(outdir, "cap.log"), "w")
            proc = subprocess.Popen(args, stdout=caplog, stderr=subprocess.STDOUT)
            print("cap attach started", flush=True)
    else:
        force_stop()
        time.sleep(a.gap)
        wake_unlock()
        t0 = time.time()
        subprocess.Popen(["adb", "-s", DEV, "shell",
                          f"monkey -p {PKG} -c android.intent.category.LAUNCHER 1"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    st = Shotter(sdir, idx_fh, interval=a.interval, t0=t0)
    st.start()

    # 主循环：盯进程 + 执行计划
    death = None
    pi = 0
    seen_pid = None
    while time.time() - t0 < a.dur:
        rel = time.time() - t0
        pid = pidof()
        if pid:
            seen_pid = pid
        elif seen_pid is not None:
            death = time.time()
            print(f"died at {rel:.1f}s", flush=True)
            break
        while pi < len(plan) and plan[pi]["t"] <= rel:
            it = plan[pi]
            pi += 1
            act = it.get("act")
            tag = it.get("name", f"{act}{int(it['t'])}")
            if act == "tap":
                x, y = it["xy"]
                sh(f"input tap {x} {y}", timeout=30)
                print(f"tap {x},{y} @{rel:.1f}s ({tag})", flush=True)
            elif act == "key":
                sh(f"input keyevent {it['key']}", timeout=30)
                print(f"key {it['key']} @{rel:.1f}s ({tag})", flush=True)
            elif act == "swipe":
                x1, y1, x2, y2 = it["xy"]
                sh(f"input swipe {x1} {y1} {x2} {y2} {it.get('ms',300)}", timeout=30)
            if act in ("tap", "key", "shot", "swipe"):
                time.sleep(it.get("settle", 0.8))
                st._one(tag)
            else:
                st._one(tag)
        time.sleep(0.3)

    life = round((death or time.time()) - t0, 1)
    meta.update(life=life, died=bool(death), survived=(death is None),
                shots=st.n, seen_pid=seen_pid)
    if death is None and not a.keep_running:
        pass
    st.stop()
    time.sleep(1.0)
    if not a.no_cap and caplog:
        try:
            proc.terminate()
        except Exception:
            pass
    idx_fh.close()
    with open(os.path.join(outdir, "meta.json"), "w") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    print(f"done life={life}s shots={st.n} -> {outdir}", flush=True)


if __name__ == "__main__":
    main()
