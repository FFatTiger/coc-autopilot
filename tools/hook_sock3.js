// Capture the CoC data socket with FULL payloads (base64) and correct sockaddr decoding.
// Fixes over hook_sock2.js:
//   * AF_INET/AF_INET6 port read big-endian (hook_sock2 read it little-endian -> garbage ports)
//   * sockaddr for sendto/recvfrom is read in onLeave (the kernel only fills it during the call)
//   * NULL sockaddr (connect(fd, NULL, 0) / sendto(..., NULL, 0)) no longer yields "fam?"
//   * the whole buffer is base64'd into the record, so the python driver does not have to
//     cope with an ArrayBuffer it silently drops on the floor
//   * only traffic on the target port (default 9339) is kept, which kills the noise
'use strict';

var WANT_PORT = (typeof PORT !== 'undefined' && PORT) ? PORT : 9339;
var MAXPAYLOAD = 60000;          // per-event payload cap, bytes
var PEER = {};                   // fd -> "ip:port"
var KEEP = {};                   // fd -> true once the peer matches WANT_PORT

function hexs(b) {
    var s = '';
    for (var i = 0; i < b.length; i++) { var h = b[i].toString(16); s += h.length < 2 ? '0' + h : h; }
    return s;
}

// frida 16's QuickJS runtime has no btoa(), so encode by hand
var B64CH = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
function b64(b) {
    var s = '', i = 0;
    for (; i + 2 < b.length; i += 3) {
        var n = (b[i] << 16) | (b[i + 1] << 8) | b[i + 2];
        s += B64CH[(n >> 18) & 63] + B64CH[(n >> 12) & 63] + B64CH[(n >> 6) & 63] + B64CH[n & 63];
    }
    var rem = b.length - i;
    if (rem === 1) {
        var m = b[i] << 16;
        s += B64CH[(m >> 18) & 63] + B64CH[(m >> 12) & 63] + '==';
    } else if (rem === 2) {
        var m2 = (b[i] << 16) | (b[i + 1] << 8);
        s += B64CH[(m2 >> 18) & 63] + B64CH[(m2 >> 12) & 63] + B64CH[(m2 >> 6) & 63] + '=';
    }
    return s;
}

function u16be(p) { return (p.readU8() << 8) | p.add(1).readU8(); }
function u16le(p) { return p.readU8() | (p.add(1).readU8() << 8); }

// sa_family is a *native* u16 (little-endian on arm64/x86); sa_port is *network* order.
// hook_sock2 read the family big-endian, which turned AF_INET(2) into 512 and AF_INET6(10)
// into 2560 - every peer came out as "fam512"/"fam2560" and the port filter never matched.
function peerOf(sa) {
    if (sa.isNull()) return null;
    try {
        var fam = u16le(sa);
        if (fam === 1) return 'unix';
        if (fam === 2) {
            var port = u16be(sa.add(2));
            return sa.add(4).readU8() + '.' + sa.add(5).readU8() + '.' +
                   sa.add(6).readU8() + '.' + sa.add(7).readU8() + ':' + port;
        }
        if (fam === 10) {
            var port6 = u16be(sa.add(2));
            var ip = [];
            for (var i = 0; i < 16; i++) ip.push(sa.add(8 + i).readU8().toString(16).padStart(2, '0'));
            return '[' + ip.join('') + ']:' + port6;
        }
        return 'fam' + fam;
    } catch (e) { return 'err:' + e; }
}

function portOf(peer) {
    if (!peer) return -1;
    var i = peer.lastIndexOf(':');
    return i < 0 ? -1 : parseInt(peer.slice(i + 1), 10);
}

['connect', 'send', 'sendto', 'recv', 'recvfrom'].forEach(function (name) {
    var addr = Module.findExportByName('libc.so', name);
    if (!addr) { send({ ev: 'warn', msg: 'no export ' + name }); return; }
    Interceptor.attach(addr, {
        onEnter: function (args) {
            this.fn = name;
            this.fd = args[0].toInt32();
            this.buf = args[1];
            this.len = args[2].toInt32();
            // connect(fd, sa, len)      -> sa = args[1]
            // sendto(fd, buf, n, fl, sa, slen)  -> sa = args[4]
            // recvfrom(fd, buf, n, fl, sa, slen) -> sa = args[4]
            this.sa = (name === 'connect') ? args[1] : (name === 'sendto' || name === 'recvfrom' ? args[4] : null);
        },
        onLeave: function (retval) {
            var n = retval.toInt32();
            var peer = null;
            if (this.sa) { try { peer = peerOf(this.sa); } catch (e) { peer = 'err:' + e; } }
            if (this.fn === 'connect') {
                if (peer) {
                    PEER[this.fd] = peer;
                    if (portOf(peer) === WANT_PORT) KEEP[this.fd] = true;
                }
                send({ ev: 'CONNECT', fd: this.fd, peer: peer, n: n });
                return;
            }
            if (!KEEP[this.fd]) return;                 // not the data socket yet
            var rec = { ev: (this.fn[0] === 's') ? 'TX' : 'RX', fd: this.fd, peer: PEER[this.fd] };
            rec.n = n;
            if (n <= 0) { rec.note = 'n=' + n; send(rec); return; }   // -1 / EINTR: never touch buf
            var take = Math.min(n, MAXPAYLOAD);
            try {
                rec.b64 = b64(new Uint8Array(this.buf.readByteArray(take)));
                if (n > take) rec.clipped = n - take;
                send(rec);
            } catch (e) { rec.err = '' + e; send(rec); }
        }
    });
    send({ ev: 'hooked', name: name, addr: addr.toString() });
});
// the driver may narrow the target port after load:  script.post({port: N})
recv(function (m) {
    if (m && m.port) {
        WANT_PORT = m.port;
        send({ ev: 'port', wantPort: WANT_PORT });
    }
});
send({ ev: 'info', pid: Process.id, wantPort: WANT_PORT });