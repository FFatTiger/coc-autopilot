'use strict';
const t0 = Date.now();
const now = () => (Date.now() - t0) / 1000;
let n = 0;
Process.setExceptionHandler(function (d) {
    n++;
    let where = '';
    try {
        const m = Process.findModuleByAddress(d.context.pc);
        where = m ? (m.name + '+0x' + d.context.pc.sub(m.base).toString(16)) : '?';
    } catch (e) {}
    let lrw = '';
    try {
        const ml = Process.findModuleByAddress(d.context.lr);
        lrw = ml ? (ml.name + '+0x' + d.context.lr.sub(ml.base).toString(16)) : d.context.lr.toString();
    } catch (e) {}
    send({ ev: 'CRASH', n: n, type: '' + d.type, pc: d.context.pc.toString(), where: where, lr: lrw,
           addr: (d.memory && d.memory.address) ? d.memory.address.toString() : '',
           tid: Process.getCurrentThreadId(), t: +now().toFixed(3) });
    return false;   // 交回给默认处理（进程照常死），只为了把崩点记下来
});
