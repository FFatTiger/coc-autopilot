import frida, time
dev = frida.get_device_manager().add_remote_device("127.0.0.1:27042")
ps = list(dev.enumerate_processes())
print(len(ps), "procs")
ok=fail=0
for p in ps[:40]:
    try:
        s=dev.attach(p.pid); s.detach(); ok+=1; r="OK"
    except Exception as e: r=type(e).__name__+" "+str(e); fail+=1
    if r!="OK": print("  FAIL", p.pid, p.name, r)
print("ok",ok,"fail",fail)
