#!/usr/bin/env python3
"""cap_proto.py —— 用 hook_proto.js 抓一段协议会话，存成 jsonl。

  cap_proto.py OUT.jsonl [--spawn] [--dur 30] [--host 192.168.31.67:27042]

--spawn 走 frida spawn（attach 抢不过游戏启动）；不加就挂到已经在跑的进程上。

这个游戏起来以后 10~12 秒会自己退出，而且**不是每次都走到解密那一步**：抓到的
RX/TX 一堆、G 一条都没有（cap15 就是这样，213972 字节全在 fd 267 上，明文为零）。
所以这里等的是「G 记录出现」而不是「socket 连上」——等到就开始录，等不到就退出
交给调用方重试。进程一死就收工，写一条 ev:"DEAD" 方便复盘。
"""
import argparse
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
    ap.add_argument("--dur", type=float, default=30)
    ap.add_argument("--wait", type=float, default=90)
    ap.add_argument("--spawn", action="store_true")
    ap.add_argument("--pkg", default=PKG)
    ap.add_argument("--port", type=int, default=9339)
    ap.add_argument("--host", default=os.environ.get("FRIDA_HOST", "192.168.31.67:27042"))
    a = ap.parse_args()

    dev = frida.get_device_manager().add_remote_device(a.host)
    js = open(os.path.join(HERE, "hook_proto.js")).read()

    pid = None
    if a.spawn:
        print("spawning", a.pkg, file=sys.stderr)
        pid = dev.spawn([a.pkg])
    else:
        for _ in range(60):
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
    st = dict(nrec=0, nbytes=0, socks=[], g=0, dead=False, last_t=0.0)

    def on_message(msg, data):
        if msg.get("type") != "send":
            print("MSG", msg, file=sys.stderr)
            return
        p = msg["payload"]
        p["t"] = round(time.time() - t0, 3)
        st["last_t"] = p["t"]
        fh.write(json.dumps(p) + "\n")
        fh.flush()
        st["nrec"] += 1
        st["nbytes"] += len(p.get("b64") or "") + len(p.get("out") or "") + len(p.get("data") or "")
        if p.get("ev") == "CONNECT" and p.get("port") == a.port:
            st["socks"].append(p["fd"])
            print("data socket fd=%s peer=%s" % (p["fd"], p["peer"]), file=sys.stderr)
        elif p.get("ev") == "G" and p.get("data"):
            st["g"] += 1
        elif p.get("ev") == "ERR":
            print("ERR", p, file=sys.stderr)

    script.on("message", on_message)
    script.post({"port": a.port})
    if a.spawn:
        dev.resume(pid)

    def alive():
        try:
            return any(p.pid == pid for p in dev.enumerate_processes())
        except Exception:
            return True

    # 等「有明文可解」：G 记录出现，或者数据 socket 连上并且已经有 G（二者取先）
    deadline = time.time() + a.wait
    while time.time() < deadline:
        if st["g"] > 0 or st["socks"]:
            break
        if not alive():
            print("process gone before any traffic (t=%.1f)" % st["last_t"], file=sys.stderr)
            break
        time.sleep(0.4)

    t1 = time.time() + a.dur
    while time.time() < t1:
        time.sleep(0.4)
        if not alive():
            print("process gone at t=%.1f" % st["last_t"], file=sys.stderr)
            fh.write(json.dumps({"ev": "DEAD", "t": round(time.time() - t0, 3)}) + "\n")
            fh.flush()
            st["dead"] = True
            break

    try:
        script.unload()
        sess.detach()
    except Exception as e:
        print("detach:", e, file=sys.stderr)
    fh.close()
    print("events %d  bytes %d  G %d  socks %s -> %s"
          % (st["nrec"], st["nbytes"], st["g"], st["socks"], a.out), file=sys.stderr)
    # 退出码：0 = 有 G 明文；3 = 一条 G 都没有（调用方据此重试）
    sys.exit(0 if st["g"] else 3)


if __name__ == "__main__":
    main()