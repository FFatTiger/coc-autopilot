// hook_proto.js —— 协议后端的取数钩子（hook_g.js 的放大版，专门给 coc_backend_proto 用）。
//
// 挂在两个地方：
//   1) libg.so+0x1C0DBD4  G(out=x0, data=x1, len=x2, nonce8=x3, ?=x4)
//      —— XSalsa20 的 XOR 段，收包解密时 OUT 是明文，发包加密时 IN 是明文。
//      data 前面恒垫 16 个 0，真数据从偏移 16 开始（见 docs/protocol.md §8）。
//   2) libc sendto/send + recvfrom/recv，只对 9339 那条 fd 记账（用来切帧、对方向）。
//
// 和 hook_g.js 的差别只有一个、但要命：**MAXPAYLOAD 从 20000 提到 300000**。
// 村庄数据装在大帧里（25195 = 75641 字节、25418 = 83437 字节），20000 的上限会把
// 它们整个跳过（hook_g.js 里 `len > MAXPAYLOAD` 直接记成 "len odd" 丢掉），
// 于是抓到的明文里只剩腾讯外围，村里一个数都没有。
//
// recv/recvfrom 的数据在 args[1]，不在返回值里（返回值只是字节数）。
// 这个游戏用 sendto/recvfrom，只 hook send/recv 只能抓到零星几条。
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

const CONNECTED = new Map();      // fd -> peer（connect 成功时才记）
const WANT_PORT = 9339;
const MAXPAYLOAD = 300000;        // 大帧要装得下
const G_OFF = 0x1C0DBD4;
let gCount = 0;
const MAXG = 20000;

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
                const fam = this.sa.readU16();       // sa_family 是小端
                // sa_port 不管 v4 还是 v6 都在偏移 2、都是大端。v6 那支以前写成
                // readU16()（本机小端），把 9339 读成 35620，端口过滤永远不命中。
                const port = (this.sa.add(2).readU8() << 8) | this.sa.add(3).readU8();
                let peer;
                if (fam === 2) {
                    peer = [this.sa.add(4).readU8(), this.sa.add(5).readU8(), this.sa.add(6).readU8(), this.sa.add(7).readU8()].join('.') + ':' + port;
                } else { peer = 'v6:' + port; }
                CONNECTED.set(this.fd, peer);
                send({ ev: 'CONNECT', fd: this.fd, peer: peer, port: port, want: port === WANT_PORT, t: +now().toFixed(4) });
            } catch (e) { }
        }
    });
}

function hookG() {
    const base = libgBase();
    if (!base) return false;
    Interceptor.attach(base.add(G_OFF), {
        onEnter(a) {
            this.len = a[2].toInt32();
            this.outp = a[0];
            const n8 = readPtr(a[3], 8);
            this.nonce = n8 ? hex(n8) : '';
            if (gCount >= MAXG) { this.skip = true; return; }
            gCount++;
            if (this.len <= 0 || this.len > MAXPAYLOAD) {
                this.rec = { ev: 'G', len: this.len, nonce: this.nonce, note: 'len 越界', t: +now().toFixed(4) };
                return;
            }
            const u8 = readPtr(a[1], this.len);
            this.rec = { ev: 'G', len: this.len, nonce: this.nonce, data: u8 ? b64(u8) : '', t: +now().toFixed(4) };
        },
        onLeave() {
            if (this.skip) { return; }
            if (!this.rec) return;
            if (this.rec.note) { send(this.rec); return; }
            const u8 = readPtr(this.outp, this.len);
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
            onEnter(a) { this.fd = a[0].toInt32(); this.bufp = a[1]; },
            onLeave(r) {
                const n = r.toInt32();
                const rec = { ev: 'RX', fd: this.fd, peer: peerOf(this.fd), n: n, t: +now().toFixed(4) };
                // n 一定 <= 调用方给的 len，所以读 n 字节永远安全
                if (n > 0 && n <= MAXPAYLOAD) {
                    const u8 = readPtr(this.bufp, n);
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