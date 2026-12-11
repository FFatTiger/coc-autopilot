import subprocess, time, frida, sys, collections
PKG="com.tencent.tmgp.supercell.clashofclans"; SER="988e50454434544d46"
import os; W=os.path.dirname(os.path.abspath(__file__))
js=sys.argv[1]
subprocess.run(['adb','-s',SER,'shell','am','force-stop',PKG],capture_output=True,timeout=60); time.sleep(1)
dev=frida.get_usb_device(timeout=20); pid=dev.spawn([PKG]); sess=dev.attach(pid)
mod=sess.create_script(open(W+'/'+js).read()); out=[]
mod.on('message',lambda m,d: out.append(m.get('payload') if m.get('type')=='send' else m))
mod.load(); dev.resume(pid)
t0=time.time()
while time.time()-t0<25:
    time.sleep(0.2)
    if not subprocess.run(['adb','-s',SER,'shell','pidof',PKG],capture_output=True,timeout=90).stdout.decode().strip() and time.time()-t0>4: break
print('存活 %.2f s 消息 %d'%(time.time()-t0,len(out)))
cs=collections.Counter(); rets=collections.Counter(); tids=collections.Counter(); first=[]
for m in out:
    if not isinstance(m,dict): continue
    if m.get('ev')=='c':
        cs[(m['code'],m['addr'])]+=1; tids[m['tid']]+=1
        if len(first)<6: first.append(m)
    elif m.get('ev')=='r': rets[m['v']]+=1
for m in out[:2]: print('  ',m)
print('  (code,addr) 分布:', dict(cs))
print('  返回值分布:', dict(rets))
print('  tid 分布:', dict(tids))
print('  线程名:')

