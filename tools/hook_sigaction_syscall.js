'use strict';
// 变异版 hook_sigaction.js：除了 libc 的 sigaction 导出，还把裸 syscall 那条路也堵上。
// 实测（t-ap85）：libc 的 sigaction 只拦到 2 次 sig=7，SIGSEGV(11) 从来没走这条路，
// 而运行中 /proc/<pid>/status 的 SigCgt bit10 是置位的 —— 说明有人用 rt_sigaction 系统调用
// （__NR_rt_sigaction = 134）装了 SIGSEGV 的 handler。目标：让它装不上，信号落回 bionic 的
// debuggerd handler，从而在 /data/tombstones 留下带 backtrace 的真墓碑。
//
// 只拦信号 7(SIGBUS)/11(SIGSEGV)，别的一律放过。

const WANT = [7, 11];
const NR_RT_SIGACTION = 134;
const HOLD_MS = 60000;

function log(m) { send({ tag: 'sigact', msg: m }); }

function hookSigaction() {
    const p = Module.findExportByName('libc.so', 'sigaction');
    if (p === null) { log('sigaction export not found'); return; }
    log('sigaction export @ ' + p);
    Interceptor.attach(p, {
        onEnter(args) { this.sig = args[0].toInt32(); },
        onLeave(retval) {
            if (WANT.indexOf(this.sig) < 0) return;
            log('veto sigaction export sig=' + this.sig);
            retval.replace(ptr(0));
        }
    });
}

function hookSyscall() {
    const p = Module.findExportByName('libc.so', 'syscall');
    if (p === null) { log('syscall export not found'); return; }
    log('syscall export @ ' + p);
    Interceptor.attach(p, {
        onEnter(args) {
            this.hit = false;
            try {
                if (args[0].toInt32() !== NR_RT_SIGACTION) return;
                // rt_sigaction(sig, act, oact, sigsetsize)
                const sig = args[1].toInt32();
                if (WANT.indexOf(sig) < 0) return;
                this.hit = true;
                log('veto syscall rt_sigaction sig=' + sig + ' act=' + args[2]);
            } catch (e) { }
        },
        onLeave(retval) {
            if (this.hit) retval.replace(ptr(0));    // 当成功返回，不真的装
        }
    });
}

setImmediate(() => {
    hookSigaction();
    hookSyscall();
    log('hooks installed, holding ' + HOLD_MS + 'ms');
    setTimeout(() => { Interceptor.detachAll(); log('detached all'); }, HOLD_MS);
});
