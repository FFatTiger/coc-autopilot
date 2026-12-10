import frida, subprocess, time
def sh(c): return subprocess.run(c, shell=True, capture_output=True, text=True).stdout.strip()
dev = frida.get_device_manager().add_remote_device("127.0.0.1:27042")
sh("adb shell 'am force-stop com.tencent.tmgp.supercell.clashofclans'"); time.sleep(2)
sh("adb shell 'monkey -p com.tencent.tmgp.supercell.clashofclans -c android.intent.category.LAUNCHER 1 >/dev/null 2>&1'")
t0=time.time()
pid=None
while time.time()-t0 < 25:
    for pr in dev.enumerate_processes():
        if pr.name=="com.tencent.tmgp.supercell.clashofclans": pid=pr.pid
    if pid: break
    time.sleep(0.2)
print("attach at +%.1f pid=%s" % (time.time()-t0, pid), flush=True)
if not pid: raise SystemExit("no pid")
s=None
for k in range(40):
    try:
        s=dev.attach(pid); print("attach ok at +%.1f try=%d" % (time.time()-t0,k), flush=True); break
    except Exception as e:
        if time.time()-t0 > 25: print("attach gave up", e, flush=True); break
        time.sleep(0.25)
if s is None: raise SystemExit(1)
sc=s.create_script(open('/tmp/val.js').read())
sc.on('message', lambda m,d=None: print("+%.1f %s" % (time.time()-t0, m), flush=True))
sc.load()
print("loaded at +%.1f" % (time.time()-t0), flush=True)
while time.time()-t0 < 30:
    if not sh("adb shell 'pidof com.tencent.tmgp.supercell.clashofclans'"):
        print("dead at +%.1f" % (time.time()-t0), flush=True); break
    time.sleep(0.4)
try: sc.unload(); s.detach()
except Exception: pass
