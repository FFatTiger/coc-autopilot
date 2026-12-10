// hook G = libg.so+0x1C0DBD4：XSalsa20 的 XOR 循环 (out, data, len, nonce8*, x4)
// onEnter 抓 data（明文或密文），onLeave 抓 out。和 sendto/recvfrom 按时间对齐。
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
const MAXPAYLOAD = 400000;   // 25195 一条就 76KB；20000 会把整条砍掉，洞后面的帧全错位（protocol.md §9 第3条）
const G_OFF = 0x1C0DBD4;
const MAXG = 4000;
let gCount = 0;

function peerOf(fd) { return CONNECTED.get(fd) || ''; }
function libgBase() {
    const m = Process.findModuleByName('libg.so');
    return m ? m.base : null;
}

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
                if (peer.endsWith(':' + WANT_PORT)) send({ ev: 'CONNECT', fd: this.fd, peer: peer, want: true, t: +(now()).toFixed(4) });
            } catch (e) { }
        }
    });
}

function hookG() {
    const base = libgBase();
    if (!base) return false;
    const addr = base.add(G_OFF);
    Interceptor.attach(addr, {
        onEnter(a) {
            this.len = a[2].toInt32();
            this.outp = a[0];
            const n8 = readPtr(a[3], 8);
            this.nonce = n8 ? hex(n8) : '';
            this.dp = a[1];
            if (gCount >= MAXG) { this.skip = true; return; }
            gCount++;
            if (this.len <= 0 || this.len > MAXPAYLOAD) { this.rec = { ev: 'G', len: this.len, nonce: this.nonce, note: 'len odd', t: +now().toFixed(4) }; return; }
            const u8 = readPtr(this.dp, this.len);
            this.rec = { ev: 'G', len: this.len, nonce: this.nonce, dir: 'IN', data: u8 ? b64(u8) : '', t: +now().toFixed(4) };
        },
        onLeave() {
            if (this.skip) return;
            if (this.len <= 0 || this.len > MAXPAYLOAD) { this.rec.note = 'skip'; send(this.rec); return; }
            const u8 = readPtr(this.outp, this.len);
            this.rec.dir = 'OUT';
            this.rec.out = u8 ? b64(u8) : '';
            send(this.rec);
        }
    });
    send({ ev: 'HOOK', what: 'G@0x' + G_OFF.toString(16), t: +now().toFixed(4) });
    return true;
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
            onEnter(a) {
                // recv(fd, buf, len, flags) / recvfrom(fd, buf, len, flags, sa, salen)
                // 数据在 args[1]，不在返回值里 —— 返回值只是字节数
                this.fd = a[0].toInt32();
                this.bufp = a[1];
            },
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
        if (hookG()) { clearInterval(iv); hookIo(); }
        else if (tries > 120) { clearInterval(iv); send({ ev: 'ERR', msg: 'libg.so not loaded' }); }
    }, 250);
}
install();
send({ ev: 'READY', pid: Process.id, t: +now().toFixed(4) });
