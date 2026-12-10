// 让 SIGBUS/SIGSEGV 落回 bionic 的 debuggerd 处理器，从而在 /data/tombstones 留下真 backtrace。
//
// 背景（docs/crash.md）：CrashSight 用 sigaction 抢了 SIGBUS/SIGSEGV 的处理器，
// 之后它的 handler 对 SIGBUS 一次都没写出 tombstone，我们只看到 Zygote 的 "exited due to signal (7)"，
// 拿不到 fault addr / 调用栈。
//
// 做法：hook libc 的 sigaction。对 SIGBUS(7)/SIGSEGV(11) 的注册请求直接「返回成功但不安装」，
// 处理器保持 bionic 在进程启动时装好的那个（debuggerd_signal_handler）→ 崩了就落 tombstone。
//
// 只在启动早期挂 1.2 秒（之后 detachAll）：一直挂着会加深栈，而栈正是要观察的东西。

'use strict';

const WANT = [7, 11];        // SIGBUS, SIGSEGV
const HOLD_MS = 60000;

function log(msg) {
    send({ tag: 'sigact', msg: msg });
}

function install() {
    const p = Module.findExportByName('libc.so', 'sigaction');
    if (p === null) {
        log('sigaction not found');
        return false;
    }
    log('sigaction @ ' + p);
    Interceptor.attach(p, {
        onEnter(args) {
            this.sig = args[0].toInt32();
            this.act = args[1];
        },
        onLeave(retval) {
            if (WANT.indexOf(this.sig) < 0) return;
            // 记录被拦下的 handler 地址，方便反查是谁在抢
            let h = null;
            try { h = this.act.readPointer(); } catch (e) { }
            log('veto sigaction sig=' + this.sig + ' act=' + this.act +
                ' handler=' + h + ' ret=' + retval);
            retval.replace(ptr(0));     // 当成功返回，不真装
        }
    });
    return true;
}

setImmediate(() => {
    if (install()) {
        log('hook installed, holding ' + HOLD_MS + 'ms');
    }
    setTimeout(() => {
        Interceptor.detachAll();
        log('detached all');
    }, HOLD_MS);
});
