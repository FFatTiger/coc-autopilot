#!/usr/bin/env python3
"""Attach frida to the CoC process (or spawn it) and record the 9339 data socket.

Usage:
  cap_sock3.py OUT.jsonl [--dur 60] [--spawn] [--pkg PKG] [--port 9339]

--spawn launches the app first and waits until it opens the data socket, so a single
run covers the whole handshake.  Without --spawn it just attaches to whatever is
already running and records for --dur seconds.
"""
import argparse
import base64
import json
import os
import sys
import time

import frida

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = "com.tencent.tmgp.supercell.clashofclans"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--dur", type=float, default=60)
    ap.add_argument("--spawn", action="store_true")
    ap.add_argument("--pkg", default=PKG)
    ap.add_argument("--port", type=int, default=9339)
    ap.add_argument("--host", default=os.environ.get("FRIDA_HOST", "192.168.31.67:27042"))
    # hook_sock3.js 只抓密文；hook_g.js 在它基础上多挂 libg+0x1C0DBD4 拿明文。
    # 要明文就得换脚本，所以别写死。
    ap.add_argument("--js", default="hook_sock3.js")
    a = ap.parse_args()

    dev = frida.get_device_manager().add_remote_device(a.host)
    js = open(os.path.join(HERE, a.js)).read()

    pid = None
    if a.spawn:
        print("spawning", a.pkg, file=sys.stderr)
        pid = dev.spawn([a.pkg])
    else:
        pid = None
        for _ in range(60):                     # the app may still be starting
            cands = [p for p in dev.enumerate_processes()
                     if any(m in p.name.lower() for m in ("clashofclans", "com.tencent.tmgp"))]
            if cands:
                pid = cands[0].pid
                break
            time.sleep(1.0)
        if not pid:
            print("process not running; use --spawn", file=sys.stderr)
            sys.exit(2)
    print("pid", pid, file=sys.stderr)

    sess = dev.attach(pid)
    script = sess.create_script(js)
    script.load()

    fh = open(a.out, "w")
    t0 = time.time()
    nrec = 0
    data_sock = []

    def on_message(msg, data):
        nonlocal nrec
        if msg.get("type") != "send":
            print("MSG", msg, file=sys.stderr)
            return
        p = msg["payload"]
        p["t"] = round(time.time() - t0, 3)
        p["wall"] = round(time.time(), 3)
        fh.write(json.dumps(p) + "\n")
        fh.flush()
        nrec += 1
        if p.get("ev") == "CONNECT" and p.get("peer", "").endswith(":%d" % a.port):
            data_sock.append(p["fd"])
            print("data socket fd=%s peer=%s" % (p["fd"], p["peer"]), file=sys.stderr)

    script.on("message", on_message)
    script.post({"port": a.port})

    if a.spawn:
        dev.resume(pid)

    # wait for the data socket to appear, then record --dur
    deadline = time.time() + 240
    while not data_sock and time.time() < deadline:
        time.sleep(0.5)
    if not data_sock:
        print("no data socket within 240s", file=sys.stderr)
    t1 = time.time() + a.dur
    while time.time() < t1:
        time.sleep(0.5)

    try:
        script.unload()
        sess.detach()
    except Exception as e:
        print("detach:", e, file=sys.stderr)
    fh.close()
    print("events", nrec, "->", a.out, file=sys.stderr)


if __name__ == "__main__":
    main()