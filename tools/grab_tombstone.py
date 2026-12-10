#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓「真 backtrace」：让 debuggerd 接手 SIGBUS，拿 /data/tombstones 里那份。

思路（docs/crash.md §3 的结论）：CrashSight 抢了 SIGBUS/SIGSEGV 的处理器，系统 debuggerd
就再也看不到这次崩溃。用 frida 在启动早期 hook sigaction，对 SIGBUS/SIGSEGV 的注册
直接返回 0、不装（tools/hook_sigaction.js），崩溃就回到 bionic 默认 handler。

同时在崩溃前把 /proc/<pid>/maps 存下来 —— 进程一死 maps 就没了，没有 maps 就算拿到
tombstone 也没法把 pc 反查到 so 上。

产物 <outdir>/：
  maps_t*.txt        崩前每秒一份 maps（只留最后 3 份）
  tombstone*.txt     新落下的 tombstone（完整拉回来）
  logcat.txt         这一段 logcat
  frida.txt          frida 脚本的 send()
  meta.json          pid / 活了多久 / 死因 / 新文件列表

用法：
  python3 tools/grab_tombstone.py --tag bt1
  python3 tools/grab_tombstone.py --tag bt1 --no-hook     # 对照：不拦 sigaction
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
SERIAL = ["-s", DEV]
HERE = os.path.dirname(os.path.abspath(__file__))
TOMBDIR = "/data/tombstones"
CSDIR = f"/data/data/{PKG}/app_crashSight"


def adb(*args, timeout=90, binary=False):
    # 一律收 bytes 再自己按 utf-8/replace 解：logcat 里有非法序列，
    # text=True 会在 _translate_newlines 上抛 UnicodeDecodeError（bt2 就是这么丢的整段 logcat）
    return subprocess.run(["adb"] + SERIAL + list(args), timeout=timeout,
                          capture_output=True, text=False)


def sh(cmd, timeout=90):
    r = adb("shell", cmd, timeout=timeout)
    out = r.stdout or b""
    return out.decode("utf-8", "replace") if isinstance(out, bytes) else out


def su(cmd, timeout=90):
    return sh(f"su -c '{cmd}'", timeout=timeout)


def pidof():
    for tok in sh(f"pidof {PKG}", timeout=20).split():
        if tok.isdigit():
            return int(tok)
    return None


def _listening():
    """谁能监听 27042 —— frida-server 在这台机上叫 fs16（被改过名），别按进程名找。"""
    out = su("netstat -ltnp 2>/dev/null | grep 27042", timeout=30)
    m = re.search(r"\d+/(\S+)", out)
    return m.group(1) if m else None


def ensure_frida_server():
    """frida-server 起来了吗。按端口判，不按进程名判。没起就后台起，等它监听。"""
    who = _listening()
    if who:
        return "running:" + who
    # 注意：/data/local/tmp/frida-server 这份会 SegFault（启动即崩），能用的是 fs16。
    # 也不能直接 `su -c "... &"`（& 被吞），要落一个脚本再 nohup。
    su('nohup sh /data/local/tmp/startfs2.sh >/data/local/tmp/fs3.log 2>&1 &', timeout=20)
    for _ in range(30):
        time.sleep(0.5)
        who = _listening()
        if who:
            time.sleep(0.8)
            return "started:" + who
    return "failed"


def tomb_list():
    out = su(f"ls -la {TOMBDIR} 2>/dev/null", timeout=30)
    return [l.split()[-1] for l in out.splitlines() if l.strip() and not l.startswith("total")]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", default="bt%d" % (int(time.time()) % 10000))
    ap.add_argument("--outdir", default=None)
    ap.add_argument("--dur", type=float, default=60.0)
    ap.add_argument("--hook", dest="hook", action="store_true", default=True)
    ap.add_argument("--no-hook", dest="hook", action="store_false")
    ap.add_argument("--maps-every", type=float, default=1.0)
    a = ap.parse_args()

    outdir = a.outdir or f"/tmp/probe/{a.tag}"
    os.makedirs(outdir, exist_ok=True)
    meta = dict(tag=a.tag, hook=a.hook, outdir=outdir, notes=[])

    meta["frida_server"] = ensure_frida_server()
    print("frida-server:", meta["frida_server"], flush=True)
    if meta["frida_server"] == "failed":
        meta["notes"].append("frida_server_failed")
        json.dump(meta, open(os.path.join(outdir, "meta.json"), "w"), indent=1)
        print(json.dumps(meta, ensure_ascii=False))
        return

    before_tomb = tomb_list()
    before_cs = su(f"ls {CSDIR} 2>/dev/null", timeout=30).split()
    meta["tomb_before"] = before_tomb
    sh(f"am force-stop {PKG}", timeout=30)
    time.sleep(6.0)
    su(f"rm -f /data/local/tmp/_bt.err", timeout=20)
    sh("logcat -c", timeout=20)

    import frida
    dev = frida.get_usb_device(timeout=20)
    pid = dev.spawn([PKG])
    meta["pid"] = pid
    print("spawned pid", pid, flush=True)

    frida_log = []
    if a.hook:
        src = open(os.path.join(HERE, "hook_sigaction.js")).read()
        session = dev.attach(pid)
        script = session.create_script(src)

        def on_msg(msg, data):
            frida_log.append(msg)
            p = msg.get("payload") if isinstance(msg, dict) else None
            if p:
                print("  frida:", p, flush=True)

        script.on("message", on_msg)
        script.load()
        meta["script_loaded"] = True

    t0 = time.time()
    dev.resume(pid)

    maps_files = []
    last_maps = -99
    death = None

    def alive(p):
        # frida spawn 出来的进程在 resume 初期 pidof 抓不到（名字还没定），直接用 pid 判。
        # 看 /proc/<pid>/stat 的第 3 个字段（状态），Z 就是僵尸 = 已经死了。
        st = su(f"cat /proc/{p}/stat 2>/dev/null", timeout=20).strip()
        if not st:
            return False
        try:
            return st.rsplit(")", 1)[1].split()[0] != "Z"
        except IndexError:
            return False

    while time.time() - t0 < a.dur:
        el = time.time() - t0
        if not alive(pid):
            death = round(el, 2)
            break
        p = pid
        if el - last_maps >= a.maps_every:
            last_maps = el
            m = su(f"cat /proc/{p}/maps 2>/dev/null", timeout=40)
            if m.strip():
                pth = os.path.join(outdir, f"maps_t{el:04.1f}.txt")
                open(pth, "w").write(m)
                maps_files.append(pth)
                # 只留最后 3 份
                while len(maps_files) > 3:
                    try:
                        os.remove(maps_files.pop(0))
                    except OSError:
                        pass
        time.sleep(0.4)
    meta["alive_s"] = death or round(time.time() - t0, 2)
    meta["death"] = "gone" if death else "alive_at_dur"
    print("alive:", meta["alive_s"], "death:", meta["death"], flush=True)

    time.sleep(3.0)
    lg = sh("logcat -d -v time", timeout=90)
    open(os.path.join(outdir, "logcat.txt"), "w").write(lg)

    after_tomb = tomb_list()
    after_cs = su(f"ls {CSDIR} 2>/dev/null", timeout=30).split()
    new_tomb = [x for x in after_tomb if x not in before_tomb]
    new_cs = [x for x in after_cs if x not in before_cs]
    meta["tomb_new"] = new_tomb
    meta["cs_new"] = new_cs

    # 把新 tombstone 拉回来（系统那份 + CrashSight 那份）
    pulled = []
    for name in new_tomb:
        body = su(f"cat {TOMBDIR}/{name}", timeout=60)
        pth = os.path.join(outdir, "tombstone_" + name)
        open(pth, "w").write(body)
        pulled.append(pth)
    for name in new_cs:
        if not name.endswith(".txt"):
            continue
        body = su(f"cat {CSDIR}/{name}", timeout=60)
        pth = os.path.join(outdir, "cs_" + name)
        open(pth, "w").write(body)
        pulled.append(pth)
    meta["pulled"] = pulled
    meta["maps"] = maps_files
    meta["logcat_hits"] = [l for l in lg.splitlines()
                           if re.search(r"exited due to signal|has died|Fatal signal|"
                                        r"tombstone|SIGBUS|SIGSEGV|DEBUG", l, re.I)][-30:]

    if frida_log:
        with open(os.path.join(outdir, "frida.txt"), "w") as f:
            for m in frida_log:
                f.write(json.dumps(m, ensure_ascii=False) + "\n")

    json.dump(meta, open(os.path.join(outdir, "meta.json"), "w"), ensure_ascii=False, indent=1)
    print(json.dumps(meta, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
