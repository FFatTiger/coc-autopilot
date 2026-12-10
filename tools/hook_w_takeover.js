'use strict';
// 目标：CrashSight 用裸 syscall 装了 SIGSEGV 处理器（libc sigaction 里看不到），
// 把 frida 的处理器盖掉了。这里每隔 1.5 s 重新装一次 frida 的处理器（后装者赢），
// 崩溃时跳过故障指令，让游戏多活几秒，只为走到 9339 登录。
const t0 = Date.now();
const now = () => (Date.now() - t0) / 1000;
const B64 = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
function b64(u8) {
    let s = '';
    for (let i = 0; i < u8.length; i += 3) {
        const a = u8[i], b = u8[i + 1], c = u8[i + 2];
        const has1 = (i + 1) < u8.length, has2 = (i + 2) < u8.length;
        s += B64[a >> 2] + B64[((a << 4) | ((b || 0) >> 4)) & 63];
        s += has1 ? B64[((b << 2) | ((c || 0) >> 6)) & 63] : '=';
        s += has2 ? B64[c & 63] : '=';
    }
    return s;
}
function hex(u8) { let s = ''; for (let i = 0; i < u8.length; i++) { const h = u8[i].toString(16); s += h.length < 2 ? '0' + h : h; } return s; }
function readPtr(p, n) { try { const ab = Memory.readByteArray(p, n); return ab ? new Uint8Array(ab) : null; } catch (e) { return null; } }
const W_OFF = 0x1C0DF9C, MAXPAYLOAD = 400000, MAXW = 1200;
let wCount = 0, skipCount = 0, excCount = 0;
const MAXSKIP = 12;

function handler(d) {
    excCount++;
    let where = '';
    try {
        const m = Process.findModuleByAddress(d.context.pc);
        where = m ? (m.name + '+0x' + d.context.pc.sub(m.base).toString(16)) : d.context.pc.toString();
    } catch (e) { }
    const canSkip = skipCount < MAXSKIP;
    if (canSkip) skipCount++;
    if (excCount < 60) {
        send({ ev: 'EXC', n: excCount, type: '' + d.type, where: where,
               addr: (d.memory && d.memory.address) ? d.memory.address.toString() : '',
               skip: canSkip, t: +now().toFixed(3) });
    }
    if (canSkip) { try { d.context.pc = d.context.pc.add(4); return true; } catch (e) { } }
    return false;
}

function hookW(base) {
    Interceptor.attach(base.add(W_OFF), {
        onEnter(a) {
            const rec = { ev: 'W', t: +now().toFixed(3) };
            this.len = a[2].toInt32(); this.outp = a[0]; this.dp = a[1]; this.skip = false;
            try { rec.ret = this.returnAddress.sub(base).toString(16); } catch (e) { rec.ret = ''; }
            const k = readPtr(a[4], 32), n = readPtr(a[3], 24);
            rec.key = k ? hex(k) : ''; rec.nonce = n ? hex(n) : ''; rec.len = this.len;
            if (wCount >= MAXW) { this.skip = true; send(rec); return; }
            wCount++;
            if (this.len < 0 || this.len > MAXPAYLOAD) { this.skip = true; send(rec); return; }
            const u8 = readPtr(this.dp, this.len);
            rec.in = u8 ? b64(u8) : '';
            this.rec = rec;
        },
        onLeave() {
            if (this.skip || !this.rec) return;
            const u8 = readPtr(this.outp, this.len);
            this.rec.out = u8 ? b64(u8) : '';
            send(this.rec);
        }
    });
}

function install() {
    Process.setExceptionHandler(handler);
    setInterval(function () { Process.setExceptionHandler(handler); }, 1500);   // 抢回来
    let tries = 0;
    const iv = setInterval(function () {
        tries++;
        const base = Process.findModuleByName('libg.so');
        if (base) { clearInterval(iv); hookW(base.base); send({ ev: 'HOOK', what: 'W+takeover', t: +now().toFixed(3) }); }
        else if (tries > 240) { clearInterval(iv); send({ ev: 'ERR', msg: 'libg not loaded' }); }
    }, 250);
}
install();
