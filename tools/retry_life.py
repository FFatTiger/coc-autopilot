#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""重试到「活过载入」为止的循环工具（t-62tv）。

为什么是重试不是修根因：裸启动死得早（t=6.9~11.3s，SIGBUS(7)），但偶有活长的记录，
根因（SupercellId.acquireGuestAccountResult 之后 0.86s）这一轮还没钉死，先靠重试把
「游戏活着」这个窗口抢出来，抢到就立刻转去抓包。

每一轮的顺序（顺序本身是变量，别随手改）：
  1. am force-stop + sleep 8         给系统喘气，别连着起
  2. 预热 page cache（dd，bs=1048576，这台机的 dd 不认 bs=1M）
  3. 杀吃内存的可疑后台（**绝不碰 droidvnc_ng / systemui / system_server**）
  4. 拉起，每 0.5s 查 pid，每 1.5s 截一帧
  5. 活过 --target 秒 = 这一轮「活着」，立刻退出循环
  6. 死了记活了多久 + 死因 + 末帧，进下一轮

判成功的口径是 **活过 target 秒**，不是「进村」：登录页也能让进程活很久，
所以「活着」只说明它过了载入期，进村还得靠后面的点击（那是 cap 流程的事）。
两者都写进 csv，别混成一个指标。

产物 <outdir>/：
  runs.csv        每轮一行（轮次/活了多久/死因/MemFree/预热/杀了几个/画面类型/末帧）
  rounds/rNN/     logcat.txt、帧 png、meta.json
  meta.json       整轮的汇总

用法：
  python3 tools/retry_life.py --rounds 8 --target 25
  python3 tools/retry_life.py --rounds 3 --no-prewarm --no-kill
"""
import argparse
import csv
import json
import os
import re
import subprocess
import sys
import time

PKG = "com.tencent.tmgp.supercell.clashofclans"
DEV = os.environ.get("COC_DEV", "988e50454434544d46")
SERIAL = ["-s", DEV]

# 杀后台的白名单：**这些一个都不能碰**
KILL_EXEMPT = ("net.christianbeier.droidvnc_ng", "com.android.systemui", "android",
               "com.sec.android.app.launcher", "com.tencent.tmgp.supercell.clashofclans")
KILL_LIST = ["com.tencent.mm",              # 微信：本来也是掉登录的，占内存大户
             "com.samsung.android.game.gos",  # GOS 会限频/降频，先踢掉
             "com.samsung.android.sm_cn",     # 三星智能管理器，会主动杀后台
             "com.samsung.faceservice",
             "com.sec.android.sdhms",
             "com.google.android.gms",        # 谨慎：会自己重启
             "com.tencent.qqlive"]


def adb(*args, timeout=60, binary=False):
    # 一律收 bytes 再自己解码：logcat 里有非法 utf-8 序列，text=True 会抛
    # UnicodeDecodeError 并把整轮日志丢掉（grab_tombstone 上真踩过一次）
    return subprocess.run(["adb"] + SERIAL + list(args), timeout=timeout,
                          capture_output=True, text=False)


def sh(cmd, timeout=60):
    r = adb("shell", cmd, timeout=timeout)
    out = r.stdout or ""
    return out.decode("utf-8", "replace") if isinstance(out, bytes) else out


def pidof():
    for tok in sh(f"pidof {PKG}", timeout=20).split():
        if tok.isdigit():
            return int(tok)
    return None


def memfree_mb():
    txt = sh("grep -E 'MemFree|MemAvailable' /proc/meminfo")
    d = {}
    for line in txt.splitlines():
        m = re.match(r"(\w+):\s+(\d+) kB", line)
        if m:
            d[m.group(1)] = int(int(m.group(2)) / 1024)
    return d.get("MemFree"), d.get("MemAvailable")


def wake_unlock():
    sh("input keyevent KEYCODE_WAKEUP", timeout=20)
    time.sleep(0.8)
    sh("wm dismiss-keyguard", timeout=20)
    time.sleep(0.4)
    sh("svc power stayon true", timeout=20)


def force_stop():
    sh(f"am force-stop {PKG}", timeout=30)      # am 走 shell 用户，不套 su
    for _ in range(30):
        if pidof() is None:
            return True
        time.sleep(0.3)
    # 兜底：进程卡死时 am 也可能无效
    sh(f"su -c 'kill -9 $(pidof {PKG})' 2>/dev/null", timeout=20)
    time.sleep(1.0)
    return pidof() is None


def apk_path():
    m = re.search(r"package:(\S+)", sh(f"pm path {PKG}", timeout=30))
    return m.group(1) if m else None


def prewarm(quiet=False):
    """把启动要塞进 page cache 的文件整份读一遍。dd 必须写 bs=1048576。"""
    base = f"/data/data/{PKG}"
    targets = []
    apk = apk_path()
    if apk:
        targets.append(apk)
    for sub in ("update/events", "update/sc3d.bak"):
        targets.append(f"{base}/{sub}")
    done, bytes_hint = [], []
    for p in targets:
        # 目录要用 tar 读（dd 读目录无效），文件用 dd
        isdir = sh(f"su -c '[ -d {p} ] && echo D'", timeout=20).strip() == "D"
        if isdir:
            cmd = f"su -c 'tar -cf /dev/null {p} 2>/dev/null'"
        else:
            cmd = f"su -c 'dd if={p} of=/dev/null bs=1048576 count=1000 2>/dev/null'"
        t0 = time.time()
        sh(cmd, timeout=900)
        done.append(f"{os.path.basename(p)}:{time.time() - t0:.1f}s")
    if not quiet:
        print("  预热:", ", ".join(done), flush=True)
    return done


def kill_bg():
    killed = []
    for p in KILL_LIST:
        if p in KILL_EXEMPT:
            continue
        before = sh(f"pidof {p}", timeout=20).strip()
        if not before:
            continue
        sh(f"am force-stop {p}", timeout=30)
        time.sleep(0.4)
        after = sh(f"pidof {p}", timeout=20).strip()
        killed.append(f"{p}:{'killed' if not after else 'still'}")
    return killed


def shot(path):
    r = adb("exec-out", "screencap", "-p", timeout=40, binary=True)
    data = r.stdout or b""
    if data:
        with open(path, "wb") as f:
            f.write(data)
        return len(data)
    return 0


def classify(path):
    """离线分类（贴着启动跑 OCR 会拖慢启动本身）：只在高亮时会调，慢一点没关系。"""
    try:
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        import cv2
        import coc_backend_mem as M
        img = cv2.imread(path)
        if img is None:
            return "noimg"
        kind, _ = M.village_probe(img)
        return kind
    except Exception as e:
        return f"err:{type(e).__name__}"


def death_reason(logcat_path):
    try:
        txt = open(logcat_path, errors="replace").read()
    except Exception:
        return ""
    hits = [l for l in txt.splitlines()
            if re.search(r"exited due to signal|has died|Fatal signal|SIGBUS|SIGSEGV|"
                         r"Force finishing|ANR in", l, re.I)]
    if not hits:
        return ""
    last = hits[-1]
    m = re.search(r"signal \((\d+)\)", last)
    if m:
        return "signal(%s)" % m.group(1)
    if "ANR" in last:
        return "anr"
    if "has died" in last:
        return "has_died"
    return last.strip()[-60:]


def one_round(outdir, idx, args):
    rdir = os.path.join(outdir, "rounds", f"r{idx:02d}")
    os.makedirs(rdir, exist_ok=True)
    rec = dict(round=idx, prewarm="", killed_n=0, memfree_mb=None, memavail_mb=None,
               alive_s=None, death="", kind_last=None, frames=0)
    t_start = time.time()

    force_stop()
    time.sleep(args.gap)

    if args.prewarm:
        t0 = time.time()
        rec["prewarm"] = ";".join(prewarm(quiet=True))
        rec["prewarm_s"] = round(time.time() - t0, 1)
    if args.kill:
        killed = kill_bg()
        rec["killed_n"] = len([k for k in killed if k.endswith("killed")])
        rec["killed"] = ";".join(killed)

    free, avail = memfree_mb()
    rec["memfree_mb"], rec["memavail_mb"] = free, avail

    wake_unlock()
    sh("logcat -c", timeout=20)
    t0 = time.time()
    sh(f"monkey -p {PKG} -c android.intent.category.LAUNCHER 1", timeout=40)

    last_shot = -99.0
    last_frame = None
    while True:
        el = time.time() - t0
        if el > args.target:
            rec["alive_s"] = round(el, 1)          # 活过 target = 这一轮「活着」
            rec["death"] = "alive_at_target"
            break
        if pidof() is None and el > 2.0:
            rec["alive_s"] = round(el, 1)
            break
        if el - last_shot >= 1.5:
            last_shot = el
            pth = os.path.join(rdir, f"t{el:05.1f}.png")
            if shot(pth):
                rec["frames"] += 1
                last_frame = pth
        time.sleep(0.5)

    time.sleep(2.5)                                # 等 ActivityManager 把死因写进 buffer
    lg = sh("logcat -d -v time", timeout=60)
    with open(os.path.join(rdir, "logcat.txt"), "w") as f:
        f.write(lg)
    if not rec["death"]:
        rec["death"] = death_reason(os.path.join(rdir, "logcat.txt")) or "gone"
    if last_frame:
        rec["kind_last"] = classify(last_frame)
        rec["last_frame"] = last_frame
    rec["sec"] = round(time.time() - t_start, 1)
    with open(os.path.join(rdir, "meta.json"), "w") as f:
        json.dump(rec, f, ensure_ascii=False, indent=1)
    return rec


COLS = ["round", "alive_s", "death", "memfree_mb", "memavail_mb", "prewarm",
        "prewarm_s", "killed_n", "killed", "kind_last", "frames", "sec", "last_frame"]


def append_csv(path, rec, header_written):
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLS, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow({k: rec.get(k) for k in COLS})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=8)
    ap.add_argument("--target", type=float, default=25.0, help="活过这么多秒算这一轮活着")
    ap.add_argument("--gap", type=float, default=8.0, help="force-stop 之后歇几秒")
    ap.add_argument("--outdir", default=None)
    ap.add_argument("--prewarm", dest="prewarm", action="store_true", default=True)
    ap.add_argument("--no-prewarm", dest="prewarm", action="store_false")
    ap.add_argument("--kill", dest="kill", action="store_true", default=True)
    ap.add_argument("--no-kill", dest="kill", action="store_false")
    a = ap.parse_args()

    outdir = a.outdir or "/tmp/probe/retry_%s" % time.strftime("%H%M%S")
    os.makedirs(outdir, exist_ok=True)
    csvp = os.path.join(outdir, "runs.csv")
    print(f"== retry_life rounds={a.rounds} target={a.target}s prewarm={a.prewarm} "
          f"kill={a.kill} outdir={outdir}", flush=True)

    winner = None
    for i in range(1, a.rounds + 1):
        rec = one_round(outdir, i, a)
        append_csv(csvp, rec, True)
        print(f"  r{i:02d} alive={rec['alive_s']}s death={rec['death']} "
              f"kind={rec['kind_last']} memfree={rec['memfree_mb']}MB "
              f"killed={rec['killed_n']} prewarm={rec.get('prewarm_s', '-')}s", flush=True)
        if rec["death"] == "alive_at_target":
            winner = rec
            break
    res = dict(outdir=outdir, rounds=a.rounds, target=a.target, winner=winner,
               csv=csvp, done=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    with open(os.path.join(outdir, "meta.json"), "w") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    print("== RESULT", json.dumps(res, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
