"""按 vaddr 点名 libart.so 里的符号（自己解析 .symtab，不依赖 readelf）。
libart.so 不在就 adb pull 一份。用法: python symq.py 0x19FBB8 0x52E84C"""
import struct, sys, os, subprocess, bisect
SER = "988e50454434544d46"
HERE = os.path.dirname(os.path.abspath(__file__))
P = os.path.join(HERE, "libart.so")
if not os.path.exists(P):
    subprocess.run(["adb", "-s", SER, "pull", "/system/lib64/libart.so", P],
                   capture_output=True, timeout=300)
f = open(P, "rb").read()
e_shoff, = struct.unpack_from("<Q", f, 0x28)
e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<HHH", f, 0x3A)
secs = []
for i in range(e_shnum):
    o = e_shoff + i * e_shentsize
    name, typ, flags, addr, off, size, link, info, align, entsize = struct.unpack_from("<IIQQQQIIQQ", f, o)
    secs.append(dict(name=name, addr=addr, off=off, size=size, link=link))
strtab = secs[e_shstrndx]
S = f[strtab["off"]:strtab["off"] + strtab["size"]]
def nm(x):
    return S[x:S.index(b"\0", x)].decode()
for s in secs:
    s["nm"] = nm(s["name"])
symtab = [s for s in secs if s["nm"] == ".symtab"][0]
strs = secs[symtab["link"]]
T = f[strs["off"]:strs["off"] + strs["size"]]
def sn(x):
    return T[x:T.index(b"\0", x)].decode(errors="replace")
syms = []
for i in range(symtab["size"] // 24):
    nmo, info, other, shndx, value, size = struct.unpack_from("<IBBHQQ", f, symtab["off"] + i * 24)
    if (info & 0xF) == 2 and size:
        syms.append((value, size, sn(nmo)))
syms.sort()
starts = [s[0] for s in syms]
print("函数符号数", len(syms))
for a in sys.argv[1:]:
    v = int(a, 16)
    i = bisect.bisect_right(starts, v) - 1
    hit = None
    while i >= 0:
        v0, s0, n0 = syms[i]
        if v0 <= v < v0 + s0:
            hit = (n0, s0, hex(v - v0)); break
        i -= 1
    print(hex(v), "->", hit)
