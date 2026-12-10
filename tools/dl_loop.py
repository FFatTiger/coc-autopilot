#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""资源包下载循环（t-ap85）——反复拉起游戏，让它每次多下一点资源。

一轮的顺序：
  1. am force-stop + --gap 秒（默认 8）给系统喘气
  2. 唤醒解锁
  3. monkey 拉起（Popen，立刻开始计时 + 每 0.3s 查 pidof）
  4. 进程消失 → 记寿命；到 --cap 秒还没死 → 记寿命 = cap（存活）
  5. 量两个 du：/sdcard/Android/data/<pkg>（外部资源包）、/data/data/<pkg>/update
  6. 存这一段的 logcat（前 3 轮全存，之后只存命长的/异常的）

停的条件（先满足哪个就停哪个）：
  - 某一轮活过 --target 秒（默认 25）→ survived，**进程留着不死**，等外部接手
  - 累计增长之后连续 --stall-n 轮（默认 5）既不涨也短命 → stalled
  - 到 --rounds 上限

产物 <outdir>/：
  dl_runs.csv      轮次/开始时刻/寿命/外部 MB/update MB/增长/logcat 摘要
  rounds/rNN/      logcat.txt（可留）、shots/*.png（带 ms 时间戳，--shots 时）
  state.json       每轮覆写，外部可以直接读进度

用法：
  python3 tools/dl_loop.py --rounds 40 --target 25
  python3 tools/dl_loop.py --rounds 40 --target 25 --outdir docs/probe/20261210/dl
"""
import argparse
import csv
import json
import os
import subprocess
import sys
import threading
import time

PKG = "com.tencent.tmgp.supercell.clashofclans"
DEV = os.environ.get("COC_DEV", "988e50454434544d46")
EXT = f"/sdcard/Android/data/{PKG}"
INT = f"/data/data/{PKG}"
UPD = f"{INT}/update"
HERE = os.path.dirname(os.path.abspath(__file__))

# 下载相关的关键词：卡住时要把这些从 logcat 里捞出来
DL_KW = ("download", "Download", "DOWNLOAD", "sc3d", "assets.scdb", "fingerprint",
         "cdn", "CDN", "http://", "https://", "IOError", "IOException", "ENOSPC",
         "No space", "truncat", "corrupt", "CRC", "unzip", "extract")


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


def du_kb():
    """一次 su 拿两个数：外部目录 / 内部 update 目录（KB）。"""
    out = sh(f'su -c "du -sk {EXT} {UPD} 2>/dev/null"', timeout=120)
    ext = upd = None
    for line in out.splitlines():
        p = line.split()
        if len(p) != 2:
            continue
        try:
            kb = int(p[0])
        except ValueError:
            continue
        if p[1].rstrip("/") == EXT.rstrip("/"):
            ext = kb
        elif p[1].rstrip("/") == UPD.rstrip("/"):
            upd = kb
    return ext, upd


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


def launch_bg():
    """monkey 拉起，非阻塞；返回 Popen。"""
    return subprocess.Popen(
        ["adb", "-s", DEV, "shell",
         f"monkey -p {PKG} -c android.intent.category.LAUNCHER 1"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def shot(path):
    r = adb("exec-out", "screencap", "-p", timeout=40, binary=True)
    if r.returncode == 0 and len(r.stdout) > 20000:
        with open(path, "wb") as f:
            f.write(r.stdout)
        return True
    return False


def msname(prefix, dirpath, ext=".png"):
    t = time.time()
    lt = time.localtime(t)
    ms = int((t - int(t)) * 1000)
    name = f"{prefix}{time.strftime('%H%M%S', lt)}{ms:03d}{ext}"
    return os.path.join(dirpath, name)


class Shotter(threading.Thread):
    """后台截图，文件名带毫秒时间戳。"""

    def __init__(self, dirpath, interval=0.5, prefix="f"):
        super().__init__(daemon=True)
        self.dirpath = dirpath
        self.interval = interval
        self.prefix = prefix
        self.stop_flag = threading.Event()
        self.n = 0
        os.makedirs(dirpath, exist_ok=True)

    def run(self):
        while not self.stop_flag.is_set():
            p = msname(self.prefix, self.dirpath)
            try:
                if shot(p):
                    self.n += 1
            except Exception as e:
                print("shot err", e, file=sys.stderr)
            self.stop_flag.wait(self.interval)

    def stop(self):
        self.stop_flag.set()


def grep_logcat(text, kws=DL_KW, maxlines=40):
    hits = []
    for line in text.splitlines():
        if any(k in line for k in kws):
            hits.append(line.strip()[:220])
            if len(hits) >= maxlines:
                break
    return hits


def run_round(i, args, outdir):
    rdir = os.path.join(outdir, "rounds", f"r{i:02d}")
    os.makedirs(rdir, exist_ok=True)
    rec = dict(round=i, t_start=time.strftime("%H:%M:%S"), wall_start=round(time.time(), 1))

    force_stop()
    time.sleep(args.gap)
    wake_unlock()
    sh("logcat -c", timeout=30)

    t0 = time.time()
    p = launch_bg()
    shots = None
    if args.shots:
        shots = Shotter(rdir, interval=args.shot_interval)
        shots.start()

    death = None
    peak_pid = None
    while time.time() - t0 < args.cap:
        try:
            pid = pidof()
        except subprocess.TimeoutExpired:
            pid = None
        if pid:
            peak_pid = pid
            if death is not None:          # 死了又被拉起（极少见），当成新的一段
                death = None
        else:
            if peak_pid is not None:
                death = time.time()
                break
        time.sleep(0.3)
    try:
        p.wait(timeout=5)
    except Exception:
        pass

    life = round((death or time.time()) - t0, 1)
    rec.update(life=life, pid=peak_pid,
               survived=bool(death is None and life >= args.cap - 0.5),
               died=bool(death is not None))

    # logcat 尾部（死后再等 0.3s 让系统把那句 Zygote/AM 写进去）
    time.sleep(0.4)
    log = sh("logcat -d -t 800", timeout=90)
    sig = ""
    for line in log.splitlines():
        if "exited due to signal" in line or "has died" in line or "Fatal signal" in line:
            sig = line.strip()[-160:]
    rec["death_line"] = sig
    hits = grep_logcat(log)
    rec["log_hits"] = hits[:6]

    if shots:
        shots.stop()
        time.sleep(0.7)
        rec["shots"] = shots.n
    if args.keep_logs or life >= 15 or i <= 3:
        with open(os.path.join(rdir, "logcat.txt"), "w") as f:
            f.write(log)
    if shots and shots.n == 0:
        pass

    ext, upd = du_kb()
    rec.update(ext_kb=ext, upd_kb=upd,
               ext_mb=round(ext / 1024, 1) if ext else None,
               upd_mb=round(upd / 1024, 1) if upd else None)
    with open(os.path.join(rdir, "meta.json"), "w") as f:
        json.dump(rec, f, ensure_ascii=False, indent=1)
    return rec


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=40)
    ap.add_argument("--target", type=float, default=25.0, help="活过这么多秒就算 survived")
    ap.add_argument("--cap", type=float, default=60.0, help="单轮最多观察多少秒")
    ap.add_argument("--gap", type=float, default=8.0, help="force-stop 之后等多久再拉起")
    ap.add_argument("--stall-n", type=int, default=5)
    ap.add_argument("--outdir", default=os.path.join(HERE, "..", "docs", "probe", "20261210", "dl"))
    ap.add_argument("--shots", action="store_true", help="每轮后台截图（带 ms 时间戳）")
    ap.add_argument("--shot-interval", type=float, default=0.5)
    ap.add_argument("--keep-logs", action="store_true")
    ap.add_argument("--start-at", type=int, default=1)
    a = ap.parse_args()

    outdir = os.path.abspath(a.outdir)
    os.makedirs(outdir, exist_ok=True)
    csv_path = os.path.join(outdir, "dl_runs.csv")
    new = not os.path.exists(csv_path)
    fh = open(csv_path, "a", newline="")
    w = csv.writer(fh)
    if new:
        w.writerow(["round", "t_start", "life_s", "survived", "ext_mb", "upd_mb",
                    "ext_kb", "upd_kb", "d_ext_kb", "d_upd_kb", "death_line", "log_hits"])
        fh.flush()

    prev = None          # 上一轮 (ext_kb, upd_kb)
    stall = 0
    reason = "rounds"
    ext, upd = du_kb()
    print(f"[start] ext={ext/1024:.1f}MB upd={(upd or 0)/1024:.1f}MB", flush=True)

    for i in range(a.start_at, a.rounds + 1):
        rec = run_round(i, a, outdir)
        d_ext = (rec["ext_kb"] - prev[0]) if (prev and rec["ext_kb"]) else None
        d_upd = (rec["upd_kb"] - prev[1]) if (prev and rec["upd_kb"]) else None
        # 阈值 2 MB：每轮几百 KB 的涨是 log/缓存噪声，不算「还在下载」
        grew = bool((d_ext or 0) > 2048 or (d_upd or 0) > 2048)
        w.writerow([rec["round"], rec["t_start"], rec["life"], rec["survived"],
                    rec["ext_mb"], rec["upd_mb"], rec["ext_kb"], rec["upd_kb"],
                    d_ext, d_upd, rec.get("death_line", ""), " | ".join(rec.get("log_hits", []))[:400]])
        fh.flush()
        if rec["ext_kb"] and rec["upd_kb"]:
            prev = (rec["ext_kb"], rec["upd_kb"])

        state = dict(round=i, last=rec, stall=stall, reason=reason,
                     updated=time.strftime("%Y-%m-%d %H:%M:%S"))
        with open(os.path.join(outdir, "state.json"), "w") as f:
            json.dump(state, f, ensure_ascii=False, indent=1)

        print(f"[r{i:02d}] life={rec['life']:5.1f}s  ext={rec['ext_mb']}MB ({'+' if grew else '='}"
              f"{d_ext})  upd={rec['upd_mb']}MB ({'+' if (d_upd or 0) > 0 else '='}{d_upd})  "
              f"{rec.get('death_line','')[:60]}", flush=True)

        if rec["life"] >= a.target:
            reason = "survived"
            print(f"[STOP] r{i:02d} 活过 {a.target}s（{rec['life']}s），进程留着", flush=True)
            break

        if grew:
            stall = 0
        elif rec["life"] < 15:
            stall += 1
            if stall >= a.stall_n:
                reason = "stalled"
                print(f"[STOP] 连续 {stall} 轮不涨且短命 → 下载卡住", flush=True)
                break
        else:
            stall = 0

    with open(os.path.join(outdir, "state.json"), "w") as f:
        json.dump(dict(round=i, reason=reason, stall=stall,
                       updated=time.strftime("%Y-%m-%d %H:%M:%S"),
                       last_exit=i), f, ensure_ascii=False, indent=1)
    fh.close()
    print(f"[done] reason={reason} at round {i}", flush=True)


if __name__ == "__main__":
    main()
