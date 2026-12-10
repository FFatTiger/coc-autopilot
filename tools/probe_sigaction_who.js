'use strict';
const t0 = Date.now();
const now = () => (Date.now() - t0) / 1000;
function where(p) {
    try { const m = Process.findModuleByAddress(p); return m ? (m.name + '+0x' + p.sub(m.base).toString(16)) : p.toString(); }
    catch (e) { return p.toString(); }
}
function install() {
    const a = Module.findExportByName('libc.so', 'sigaction');
    const b = Module.findExportByName('libc.so', '__sigaction');
    [['sigaction', a], ['__sigaction', b]].forEach(function (pr) {
        if (!pr[1]) return;
        Interceptor.attach(pr[1], {
            onEnter(args) {
                const sig = args[0].toInt32();
                const act = args[1];
                let handler = '', flags = '';
                try {
                    if (!act.isNull()) {
                        const h = act.readPointer();
                        handler = where(h);
                        flags = act.add(8).readU64().toString(16);
                    }
                } catch (e) { handler = 'err'; }
                if (act.isNull()) return;                 // 只关心「装」的，忽略「读旧的」
                send({ ev: 'SIGACT', fn: pr[0], sig: sig, handler: handler, flags: flags,
                       tid: Process.getCurrentThreadId(), t: +now().toFixed(3) });
            }
        });
    });
    send({ ev: 'HOOK', what: 'sigaction', t: +now().toFixed(3) });
}
install();
