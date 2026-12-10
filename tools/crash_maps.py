#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""不挂 frida，靠「活着时连续抄 /proc/<pid>/maps + 死后读内核 dmesg」定位崩点（t-ap85）。

为什么这么干：
  - CrashSight 抢了 SIGSEGV 处理器又不写 tombstone；
  - frida 的 setExceptionHandler 会被它后来的注册盖掉（实测 3 次都没抓到）；
  - 但内核在进程因信号死亡时会往 dmesg 打一行 `segfault at <addr> ip <pc> sp <sp> error <n>`，
    root 能读。pc 配上**同一次会话**的 maps，就能算出落在哪个 so 的哪个偏移。

用法：
  python3 tools/crash_maps.py --outdir work/maps1 [--dur 25] [--interval 0.4]

产物：
  maps_last.txt        死前最后一份 maps
  maps_final.txt       死后最后一次成功读到的（通常就是最后一份）
  threads.txt          /proc/<pid>/task 列表（线程名）
  dmesg.txt            内核日志尾部
  verdict.txt          解析结果：pc → 模块+偏移、fault addr 落点
  meta.json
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


def parse_maps(text):
    out = []
    for line in text.splitlines():
        m = re.match(r"([0-9a-f]+)-([0-9a-f]+)\s+(\S+)\s+([0-9a-f]+)\s+\S+\s+\d+\s+(.*)$", line)
        if not m:
            continue
        a, b, perms, off, name = m.groups()
        out.append((int(a, 16), int(b, 16), perms, int(off, 16), name.strip()))
    return out


def resolve(maps, addr):
    for a, b, perms, off, name in maps:
        if a <= addr < b:
            delta = addr - a
            file_off = off + delta
            return dict(module=name or "[anon]", perms=perms, base=a,
                        delta=delta, file_off=file_off,
                        hex_off=hex(file_off))
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--outdir", required=True)
    ap.add_argument("--dur", type=float, default=25.0)
    ap.add_argument("--interval", type=float, default=0.4)
    ap.add_argument("--gap", type=float, default=8.0)
    a = ap.parse_args()
    outdir = os.path.abspath(a.outdir)
    os.makedirs(outdir, exist_ok=True)
    meta = dict(started=time.strftime("%Y-%m-%d %H:%M:%S"))

    sh(f"am force-stop {PKG}")
    time.sleep(a.gap)
    sh("input keyevent KEYCODE_WAKEUP")
    time.sleep(0.6)
    sh("wm dismiss-keyguard")
    sh("svc power stayon true")
    sh("logcat -c")
    t_dmesg0 = time.time()

    t0 = time.time()
    subprocess.Popen(["adb", "-s", DEV, "shell",
                      f"monkey -p {PKG} -c android.intent.category.LAUNCHER 1"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    last = None
    lastt = None
    pid = None
    seen = False
    death = None
    while time.time() - t0 < a.dur:
        p = pidof()
        if p:
            seen = True
            if p != pid:
                pid = p
            m = sh(f"su -c 'cat /proc/{pid}/maps'", timeout=40)
            if m and len(m) > 500:
                last = m
                lastt = round(time.time() - t0, 2)
        elif seen:
            death = time.time()
            break
        time.sleep(a.interval)

    life = round((death or time.time()) - t0, 1)
    print(f"life={life}s pid={pid} last maps at +{lastt}s", flush=True)
    if last:
        open(os.path.join(outdir, "maps_last.txt"), "w").write(last)
    thr = sh(f"su -c 'ls /proc/{pid}/task 2>/dev/null' ") if pid else ""
    time.sleep(1.0)
    thr = sh(f"su -c 'for t in /proc/{pid}/task/*; do echo -n \"$t \"; cat $t/comm 2>/dev/null; done'") if pid else ""
    open(os.path.join(outdir, "threads.txt"), "w").write(thr or "")

    dm = sh("su -c 'dmesg'", timeout=90)
    open(os.path.join(outdir, "dmesg.txt"), "w").write(dm)
    log = sh("logcat -d -t 1200", timeout=90)
    open(os.path.join(outdir, "logcat.txt"), "w").write(log)

    # 从 dmesg 里找与本次崩有关的行
    cand = [l for l in dm.splitlines()
            if re.search(r"segfault|send sig|signal 11|fault addr|abort|clash", l, re.I)]
    cand = cand[-25:]

    maps = parse_maps(last) if last else []
    verdict = []
    for line in cand:
        verdict.append(line)
        m = re.search(r"segfault at ([0-9a-f]+) ip ([0-9a-f]+) sp ([0-9a-f]+) error (\d+)", line)
        if m and maps:
            fa, ip, sp, err = m.groups()
            for tag, v in (("fault", int(fa, 16)), ("pc", int(ip, 16)), ("sp", int(sp, 16))):
                r = resolve(maps, v)
                if r:
                    verdict.append(f"    {tag} {hex(v)} -> {r['module']} +{r['hex_off']} "
                                   f"(file_off={hex(r['file_off'])}, perms={r['perms']})")
                else:
                    verdict.append(f"    {tag} {hex(v)} -> 不在任何映射里")
            verdict.append(f"    error={err} (bit0=present, bit1=write, bit2=user)")

    meta.update(pid=pid, life=life, maps_at=lastt, dmesg_hits=cand)
    open(os.path.join(outdir, "verdict.txt"), "w").write("\n".join(verdict))
    with open(os.path.join(outdir, "meta.json"), "w") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    print("\n".join(verdict[-14:]) if verdict else "(dmesg 里没有相关行)", flush=True)


if __name__ == "__main__":
    main()
