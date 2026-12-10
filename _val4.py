import frida, subprocess, time, collections
def sh(c): return subprocess.run(c, shell=True, capture_output=True, text=True).stdout.strip()
dev = frida.get_device_manager().add_remote_device("127.0.0.1:27042")
sh("adb shell 'am force-stop com.tencent.tmgp.supercell.clashofclans'"); time.sleep(2)
sh("adb shell 'monkey -p com.tencent.tmgp.supercell.clashofclans -c android.intent.category.LAUNCHER 1 >/dev/null 2>&1'")
t0=time.time(); errs=collections.Counter(); sess=None
while time.time()-t0 < 22:
    pid=None
    for pr in dev.enumerate_processes():
        if pr.name=="com.tencent.tmgp.supercell.clashofclans": pid=pr.pid
    if pid:
        try:
            sess=dev.attach(pid)
            print("ATTACH OK at +%.1f pid=%d" % (time.time()-t0, pid), flush=True); break
        except Exception as e:
            errs[(pid, type(e).__name__)] += 1
    time.sleep(0.2)
else:
    print("gave up", dict(errs), flush=True)
if sess:
    sc=sess.create_script(open('/tmp/val.js').read())
    sc.on('message', lambda m,d=None: print("+%.1f %s" % (time.time()-t0, m), flush=True))
    sc.load(); print("loaded +%.1f" % (time.time()-t0), flush=True)
    while time.time()-t0 < 40:
        if not sh("adb shell 'pidof com.tencent.tmgp.supercell.clashofclans'"):
            print("dead +%.1f" % (time.time()-t0), flush=True); break
        time.sleep(0.4)
    try: sc.unload(); sess.detach()
    except Exception: pass
