import subprocess, time, frida, sys
PKG="com.tencent.tmgp.supercell.clashofclans"; SER="988e50454434544d46"
import os; W=os.path.dirname(os.path.abspath(__file__))
subprocess.run(['adb','-s',SER,'shell','am','force-stop',PKG],capture_output=True,timeout=60); time.sleep(1)
dev=frida.get_usb_device(timeout=20); pid=dev.spawn([PKG]); sess=dev.attach(pid)
mod=sess.create_script(open(W+'/tn3.js').read()); out=[]
mod.on('message',lambda m,d: out.append(m.get('payload') if m.get('type')=='send' else m))
mod.load(); dev.resume(pid)
t0=time.time()
while time.time()-t0<14:
    time.sleep(0.2)
    if not subprocess.run(['adb','-s',SER,'shell','pidof',PKG],capture_output=True,timeout=90).stdout.decode().strip() and time.time()-t0>4: break
names=[m['name'] for m in out if isinstance(m,dict) and m.get('ev')=='name']
print('存活 %.2f s，线程名 %d 个'%(time.time()-t0,len(names)))
print('含 ThreadPool/pool 的:')
for n in names:
    if 'hread' in n or 'ool' in n: print('   %r  (len=%d)'%(n,len(n)))
