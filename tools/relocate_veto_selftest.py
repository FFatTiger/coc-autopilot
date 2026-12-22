"""重定位「画面否决」的自测：拿 2026-12-21/22 那几天连错 5 轮的读数合成一段内存，
看假结构是不是全被否掉、真地址是不是全被收下。不连手机，直接跑：

    python tools/relocate_veto_selftest.py

场景里的 hud / sample / 假结构数字都取自当时的日志。
"""
import os
import struct
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
os.chdir(HERE)
import coc_backend_mem as B
START = 0x10000000
BIG1, BIG2 = 0x7abcdef0, 0x7abcdef4
def struct_bytes(*vals):
    return b"".join(struct.pack("<I", v) for v in vals)

class FakeShell:
    def __init__(self, mem): self.mem = mem
    def read_words(self, addr, n):
        o = addr - START
        if o < 0 or o + 4 * n > len(self.mem): return None
        return list(struct.unpack_from("<%dI" % n, self.mem, o))

def run(name, hud, sample, structs, expect_at, want_reject):  # expect_at = 真结构 gold 的位置
    mem = bytearray(8192)
    pos = {200: None, 300: None, 400: None, 500: None}
    keys = [200, 300, 400, 500][:len(structs)]
    for off, vals in zip(keys, structs):
        mem[off:off + 24] = struct_bytes(*vals)
    B.shell = lambda: FakeShell(mem)
    B._segments = lambda pid, min_mb=4: [{"start": START, "size": len(mem)}]
    B._pull_block = lambda pid, addr, size, timeout=None: bytes(mem[addr - START: addr - START + size])
    spec = B._seed_spec(hud, sample, wide_fallback=True)
    checks = [spec]
    ss = B._seed_spec(None, sample) if sample else None
    if ss and [(v, t) for v, t in ss] != [(v, t) for v, t in spec]: checks.append(ss)
    specs = []
    if hud and all(hud): specs.append(("exact3", spec))
    if any(v for v, _t in spec): specs.append(("near", spec))
    if sample and tuple(x or 0 for x in (hud or (None, None, None))) != sample:
        specs.append(("exact3", [(v, 0.02) for v in sample]))
        wide = B._seed_spec(None, sample, wide_fallback=True)
        if any(v for v, _t in wide): specs.append(("near", wide))
    res = B._scan(1, specs, checks, min_mb=1, hud=hud)
    got = res[0] - START if res else None
    ok = (got == expect_at)
    print("%s %s → 收下 @%s（期望 @%s）" % ("✓" if ok else "✗", name, got, expect_at))
    for off, vals in zip(keys, structs):
        v = dict(gems=vals[0], gold=vals[1], elixir=vals[2], dark=vals[3])
        if off in want_reject:
            vt = B._screen_veto(v, hud)
            print("    假结构 @%d %s → 否决理由：%s" % (off, (vals[1], vals[2], vals[3]), vt or "【没否决！】"))
    return ok

G = (12, 8388736, 344064, 4, BIG1, BIG2)      # 假地址 A
GB = (1024, 7340034, 98564, 0, BIG1, BIG2)    # 假地址 B
T1 = (349, 505872, 3595, 15087, BIG1, BIG2)   # 真地址（起点那轮）
T2 = (349, 7356300, 4496200, 1522, BIG1, BIG2)
T3 = (349, 1008816, 2196143, 19194, BIG1, BIG2)
allok = True
allok &= run("起点 dry 轮（用户刚花了 1000 万，暗黑多读个 1）", (505872, 3595, 115087), (10505872, 363434, 15087), [G, T1], 304, {200})
allok &= run("12-22 12:00 第二次定位", (7356172, 4496074, 1522), (8388736, 344064, 4), [G, GB, T2], 404, {200, 300})
allok &= run("12-22 12:00 第一次定位", (6852072, 3991292, 23377), (8388736, 344064, 4), [G, (349, 6852100, 3991400, 23380, BIG1, BIG2)], 304, {200})
allok &= run("真丢前导位（100 万读成 8816）", (8816, 2196143, 19194), (1000000, 2180000, 19000), [G, T3], 304, {200})
allok &= run("圣水见底（结构分不够，靠画面两项）", (505872, 3595, 115087), (10505872, 363434, 15087), [G, (349, 505872, 3611, 15087, BIG1, BIG2)], 304, {200})
print("\n--- _screen_veto 单测 ---")
cases = [
 ((349, 8388736, 344064, 4), (505872, 3595, 115087), True, "三项全对不上"),
 ((349, 7340034, 98564, 0), (7356172, 4496074, 1522), True, "金币比画面低 1.6 万"),
 ((349, 505872, 3595, 15087), (505872, 3595, 115087), False, "暗黑读错一项"),
 ((349, 7356900, 4496400, 2500), (7356172, 4496074, 1522), False, "暗黑对不上但金币圣水对得上（只差一项）→ 放行"),
 ((349, 7356900, 98564, 2500), (7356172, 4496074, 1522), True, "圣水暗黑都对不上（差两项）→ 否"),
 ((349, 7356172, 4496074, 900), (7356172, 4496074, 1522), False, "暗黑比画面低 622（超过 300）算一项对不上，另两项对上 → 放行"),
 ((349, 7356900, 4496400, 1530), (7356172, 4496074, 1522), False, "三项都在容差里"),
 ((349, 505872, 3595, 15087), None, False, "没给画面读数"),
]
for v, hud, exp, why in cases:
    got = B._screen_veto(dict(zip(("gems", "gold", "elixir", "dark"), v)), hud) is not None
    print(("✓" if got == exp else "✗"), why, "→", "否决" if got else "放行")
    allok &= (got == exp)
print("\n全部通过" if allok else "\n有失败")
