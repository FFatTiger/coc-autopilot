import subprocess, time, frida, sys
PKG="com.tencent.tmgp.supercell.clashofclans"; SER="988e50454434544d46"
import os; W=os.path.dirname(os.path.abspath(__file__))
js=sys.argv[1]; T=float(sys.argv[2]) if len(sys.argv)>2 else 14
subprocess.run(['adb','-s',SER,'shell','am','force-stop',PKG],capture_output=True,timeout=60); time.sleep(1)
dev=frida.get_usb_device(timeout=20); pid=dev.spawn([PKG]); sess=dev.attach(pid)
mod=sess.create_script(open(W+'/'+js).read()); out=[]
mod.on('message',lambda m,d: out.append(m))
mod.load(); dev.resume(pid)
t0=time.time()
while time.time()-t0<T:
    time.sleep(0.2)
    if not subprocess.run(['adb','-s',SER,'shell','pidof',PKG],capture_output=True,timeout=90).stdout.decode().strip() and time.time()-t0>4: break
print('存活 %.2f s 消息 %d'%(time.time()-t0,len(out)))
for m in out:
    p=m.get('payload') if m.get('type')=='send' else m
    import json; s=json.dumps(p,ensure_ascii=False)
    print('  ', s[:700])
