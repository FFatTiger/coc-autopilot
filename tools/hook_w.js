// hook W = libg.so+0x1C0DF9C: XSalsa20 的完整封装
//   W(out=x0, data=x1, len=x2, nonce24=x3, key32=x4)
// 静态反汇编（2026-12-10）/home/.../t-rryi/work/logs/G_full.txt:
//   0x1c0df9c: x3=sigma, x0=buf, x1=nonce[0:16], x2=key(x4), w4=1 → bl 0x1c0d690 (HSalsa20)
//   0x1c0dfdc: x3=x19+0x10 (nonce[16:24]), x4=buf (subkey) → bl 0x1c0dbd4 (Salsa20 XOR)
// ⇒ x4 是 32 字节主密钥，x3 是 24 字节 nonce。G 的 x3 只是 nonce 的后 8 字节。
// 顺带抓 socket（sendto/recvfrom），用来把明文和线上字节对上。
'use strict';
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

const CONNECTED = new Map();
const WANT_PORT = 9339;
const MAXPAYLOAD = 400000;
const W_OFF = 0x1C0DF9C;
const MAXW = 900;
let wCount = 0;

function peerOf(fd) { return CONNECTED.get(fd) || ''; }
function libgBase() { const m = Process.findModuleByName('libg.so'); return m ? m.base : null; }

function hookConnect() {
    const addr = Module.findExportByName('libc.so', 'connect');
    if (!addr) return;
    Interceptor.attach(addr, {
        onEnter(a) { this.fd = a[0].toInt32(); this.sa = a[1]; },
        onLeave(r) {
            if (r.toInt32() !== 0) return;
            try {
                const fam = this.sa.readU16();
                let peer = '';
                if (fam === 2) {
                    peer = [this.sa.add(4).readU8(), this.sa.add(5).readU8(), this.sa.add(6).readU8(), this.sa.add(7).readU8()].join('.')
                        + ':' + (((this.sa.add(2).readU8() << 8) | this.sa.add(3).readU8()));
                } else { peer = 'v6:' + this.sa.add(2).readU16(); }
                CONNECTED.set(this.fd, peer);
                if (peer.endsWith(':' + WANT_PORT)) send({ ev: 'CONNECT', fd: this.fd, peer: peer, want: true, t: +now().toFixed(4) });
            } catch (e) { }
        }
    });
}

function hookW(base) {
    const addr = base.add(W_OFF);
    Interceptor.attach(addr, {
        onEnter(a) {
            const rec = { ev: 'W', t: +now().toFixed(4) };
            this.len = a[2].toInt32();
            this.outp = a[0];
            this.dp = a[1];
            this.skip = false;
            // return address → 哪个调用点（0x1a8229c 加密 / 0x1a82e70 加密 / 0x1a82f78 解密）
            try { rec.ret = this.returnAddress.sub(base).toString(16); } catch (e) { rec.ret = ''; }
            const k = readPtr(a[4], 32);
            const n = readPtr(a[3], 24);
            rec.key = k ? hex(k) : '';
            rec.nonce = n ? hex(n) : '';
            rec.len = this.len;
            if (wCount >= MAXW) { this.skip = true; send(rec); return; }
            wCount++;
            if (this.len < 0 || this.len > MAXPAYLOAD) { rec.note = 'len odd'; send(rec); this.skip = true; return; }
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
    send({ ev: 'HOOK', what: 'W@0x' + W_OFF.toString(16), t: +now().toFixed(4) });
}

function hookIo() {
    ['sendto', 'send'].forEach(function (name) {
        const addr = Module.findExportByName('libc.so', name);
        if (!addr) return;
        const isSend = name === 'send';
        Interceptor.attach(addr, {
            onEnter(a) {
                this.fd = a[isSend ? 2 : 0].toInt32();
                const n = a[isSend ? 3 : 2].toInt32();
                this.n = n;
                this.buf = (n > 0 && n <= MAXPAYLOAD) ? readPtr(a[1], n) : null;
            },
            onLeave() {
                const rec = { ev: 'TX', fd: this.fd, peer: peerOf(this.fd), n: this.n, t: +now().toFixed(4) };
                if (this.buf) rec.b64 = b64(this.buf);
                send(rec);
            }
        });
    });
    ['recvfrom', 'recv'].forEach(function (name) {
        const addr = Module.findExportByName('libc.so', name);
        if (!addr) return;
        Interceptor.attach(addr, {
            onEnter(a) { this.fd = a[0].toInt32(); this.bufp = a[1]; },
            onLeave(r) {
                const n = r.toInt32();
                const rec = { ev: 'RX', fd: this.fd, peer: peerOf(this.fd), n: n, t: +now().toFixed(4) };
                if (n > 0) {
                    const u8 = readPtr(this.bufp, Math.min(n, MAXPAYLOAD));
                    rec.b64 = u8 ? b64(u8) : '';
                }
                send(rec);
            }
        });
    });
    send({ ev: 'HOOK', what: 'io', t: +now().toFixed(4) });
}

function install() {
    hookConnect();
    let tries = 0;
    const iv = setInterval(function () {
        tries++;
        const base = libgBase();
        if (base) { clearInterval(iv); hookW(base); hookIo(); }
        else if (tries > 240) { clearInterval(iv); send({ ev: 'ERR', msg: 'libg.so not loaded' }); }
    }, 250);
}
install();
send({ ev: 'READY', pid: Process.id, t: +now().toFixed(4) });
