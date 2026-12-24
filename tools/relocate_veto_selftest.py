"""重定位「画面否决」的自测：拿 2026-12-21/22 那几天连错 5 轮的读数合成一段内存，
看假结构是不是全被否掉、真地址是不是全被收下。不连手机，直接跑：

    python tools/relocate_veto_selftest.py

场景里的 hud / sample / 假结构数字都取自当时的日志。
"""
import os
import struct
import sys
import contextlib
import io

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
    _spec, checks, specs = B._relocate_plan(hud, sample)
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

G = (349, 8388736, 344064, 4, 4096, 4096)      # 垃圾读数 A（给它满分结构，看最坏情况）
GB = (349, 7340034, 98564, 0, 4096, 4096)    # 垃圾读数 B
T1 = (349, 10505872, 363434, 15087, 4096, 4096)   # 真地址（12-21 起点：上一轮的数原样没动）
T2 = (349, 7356172, 4496074, 24577, 4096, 4096)   # 真地址（12-22 12:00）
T3 = (349, 1088162, 427516, 71505, 4096, 4096)    # 真地址（12-04：金币画面读成 8,816）
allok = True
F23 = [(349, g, e, d, 4096, 4096) for g, e, d in [            # 12-23 那轮搜到的假结构（日志实录）
    (7530688, 103936, 33555), (6440775, 140288, 25929), (6476032, 140288, 25102), (8413184, 196608, 33123),
    (10496256, 237600, 33044), (5397121, 86801, 32897), (8388692, 114704, 33032), (6307840, 208896, 33347)]]
TRUE23 = (349, 10604862, 165847, 29316, 4096, 4096)
# 场景：(说明, 画面读数, 上一轮读数, [内存里的结构，最后一个是真地址], 期望收下哪个（按 gold 值认）)
SCENES = [
    ("12-23 画面被读坏：金币切掉两位、暗黑多个尾巴", (604862, 165847, 293161), (10604862, 165847, 29316), F23 + [TRUE23], 10604862),
    ("12-23 画面读对了", (10604862, 165847, 29316), (10604862, 165847, 29316), F23 + [TRUE23], 10604862),
    ("12-22 12:00 种子是垃圾、暗黑读错", (7356172, 4496074, 1522), (8388736, 344064, 4), [G, GB, T2], 7356172),
    ("12-21 起点：种子是好的、画面三项全坏", (505872, 3595, 115087), (10505872, 363434, 15087), [G, T1], 10505872),
    ("12-12：位标志被当资源", (1385113, 1415375, None), (1385113, 1415375, 58010),
     [(349, 1507359, 2097153, 65535, 4096, 4096), (349, 1385113, 1415375, 58010, 4096, 4096)], 1385113),
    ("12-04：金币读成 8,816，上一轮之间花过钱", (8816, 427516, 71505), (997687, 466720, 74484),
     [G, T3], 1088162),
    ("暗黑多个尾巴、上一轮之间花过钱（12-05 那轮搜不到）", (3915747, 6417626, 179956), (4553191, 7417626, 84163),
     [G, (349, 3915747, 6417626, 17995, 4096, 4096)], 3915747),
    ("只有真地址、画面全对", (7356172, 4496074, 24577), (7356172, 4496074, 24577), [T2], 7356172),
]


def run(name, hud, sample, structs, expect_gold, want_reject=()):
    mem = bytearray(8192)
    pos = [200, 300, 400, 500, 600, 700, 800, 900, 1000, 1100, 1200, 1300][:len(structs)]
    for off, vals in zip(pos, structs):
        mem[off:off + 24] = struct_bytes(*vals)
    B.shell = lambda: FakeShell(mem)
    B._segments = lambda pid, min_mb=4: [{"start": START, "size": len(mem)}]
    B._pull_block = lambda pid, addr, size, timeout=None: bytes(mem[addr - START:addr - START + size])
    _spec, checks, specs = B._relocate_plan(hud, sample)
    res = B._scan(1, specs, checks, min_mb=1, hud=hud)
    got = res[0] - START - 4 if res else None          # _scan 返回的是 gold 字段地址 = 结构起点 + 4
    trues = [o for o, v in zip(pos, structs) if v[1] == expect_gold]
    ok = got in trues
    print("%s %s → 收下 gold=%s（期望 %s）" % ("✓" if ok else "✗", name, structs[pos.index(got)][1] if got in pos else None, expect_gold))
    if not ok:
        for o, v in zip(pos, structs):
            print("      @%d %s" % (o, (v[1], v[2], v[3])))
    return ok


B.log = lambda *a, **k: None          # 生产日志不往测试输出里混
for sc in SCENES:
    allok &= run(*sc)
if True:
    print("\n--- _screen_veto / _ocr_like 单测 ---")
    cases = [
        ((349, 8388736, 344064, 4), (505872, 3595, 115087), True, "三项全对不上"),
        ((349, 7340034, 98564, 0), (7356172, 4496074, 1522), True, "金币差一万六、圣水暗黑也对不上"),
        ((349, 505872, 3595, 15087), (505872, 3595, 115087), False, "暗黑读错一项"),
        ((349, 10604862, 165847, 29316), (604862, 165847, 293161), False, "金币切掉两位 + 暗黑多个尾巴"),
        ((349, 505872, 3595, 15087), None, False, "没给画面读数"),
    ]
    for v, hud, exp, why in cases:
        got = B._screen_veto(dict(zip(("gems", "gold", "elixir", "dark"), v)), hud) is not None
        print(("✓" if got == exp else "✗"), why, "→", "否决" if got else "放行")
        allok &= (got == exp)
    for a_, b_, exp, why in [(10604862, 604862, True, "10,604,862 → 604,862"), (6396886, 16396886, True, "6,396,886 → 16,396,886"),
                             (29316, 293161, True, "29,316 → 293,161"), (717271, 1121, False, "717,271 → 1,121（差太多）"),
                             (4496074, 655542, False, "4,245,339 与 655,542"), (8388736, 7356172, False, "两个不相干的数")]:
        got = B._ocr_like("gold", a_, b_)
        print(("✓" if got == exp else "✗"), "_ocr_like", why, "→", "算同一个数" if got else "算不同数")
        allok &= (got == exp)
print("\n全部通过" if allok else "\n有失败")
