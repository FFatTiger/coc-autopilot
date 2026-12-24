"""把生产日志里每一次重定位的候选拿出来，用现在的验收逻辑重判一遍。不连手机。

    python tools/relocate_log_replay.py [日志路径，默认 /tmp/coc_patrol_mem.log]

日志里每个候选都有当时的画面读数、上一轮读数和候选的三个值，但没记宝石数和结构尾巴：
历史上收下的候选，结构分从当时记的分里反推；别的候选（包括假地址）一律按结构分满分判，
它要是在这种情况下都过不了，就是稳稳被挡。
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
os.chdir(HERE)
import coc_backend_mem as B  # noqa: E402

CAND = re.compile(r"候选 (0x[0-9a-f]+) via=(\w+) score=(\d+) g=([\d,]+) e=([\d,]+) d=([\d,]+)(.*)$")
WIN = re.compile(r"窗口：画面 \(([^)]*)\) / 上一轮 \(([^)]*)\)")
OK = re.compile(r"重定位成功 (0x[0-9a-f]+)")


def tup(s):
    out = []
    for x in s.split(","):
        x = x.strip()
        out.append(int(x) if x.isdigit() else None)
    return tuple(out)


def parse(path):
    atts, cur = [], None
    for line in open(path, errors="replace"):
        m = WIN.search(line)
        if m:
            cur = dict(hud=tup(m.group(1)), sample=tup(m.group(2)), cands=[], hist=None)
            atts.append(cur)
            continue
        if cur is None:
            continue
        m = CAND.search(line)
        if m:
            tail = m.group(7)
            cur["cands"].append(dict(addr=m.group(1), mode=m.group(2), score=int(m.group(3)),
                                     gold=int(m.group(4).replace(",", "")),
                                     elixir=int(m.group(5).replace(",", "")),
                                     dark=int(m.group(6).replace(",", "")),
                                     hist_ok=(tail.strip() == "")))
            continue
        m = OK.search(line)
        if m:
            cur["hist"] = m.group(1)
    return atts


def checks_of(hud, sample):
    """验收用的几组窗口：和生产走同一份 _relocate_plan（日志静音）。"""
    B.log = lambda *a, **k: None
    return B._relocate_plan(hud, sample)[1]


def decide(c, hud, sample, struct):
    """现在的验收逻辑（直接调生产里的 _accept）；struct 是这个候选的结构分（0–6）。"""
    v = dict(gems=349 if struct >= 2 else 999_999, gold=c["gold"], elixir=c["elixir"],
             dark=c["dark"], tail1=4096 if struct >= 4 else 2, tail2=4096)
    ok, why, best, th = B._accept(v, hud, checks_of(hud, sample))
    return ok, why or "窗口/结构分不够"


# 历史上确认过是假地址 / 不更新的旧结构的读数（金币, 圣水, 暗黑）
GARBAGE = {(1507359, 2097153, 65535), (8388736, 344064, 4), (7340034, 98564, 0),
           (4144896, 98370, 0), (2895616, 3092224, 12032)}


def garbage(c):
    return (c["gold"], c["elixir"], c["dark"]) in GARBAGE


def real_struct(c, hud, sample):
    """当时日志里记的分 = 结构分 + 窗口命中分，反推这个候选真正的结构分。"""
    v = dict(gems=349, gold=c["gold"], elixir=c["elixir"], dark=c["dark"], tail1=4096, tail2=4096)
    nonstruct = max(B._score(v, chk) - 6 for chk in checks_of(hud, sample))
    return min(6, max(0, c["score"] - nonstruct)) if c["score"] else 6


def main():
    atts = parse(sys.argv[1] if len(sys.argv) > 1 else "/tmp/coc_patrol_mem.log")
    bad = 0
    n_true = n_garbage = n_fail = n_fixed = 0
    for i, a in enumerate(atts):
        hud, sample, cands = a["hud"], a["sample"], a["cands"]
        if not cands:
            continue
        # 假地址按结构分满分判（它要是在这种情况下都过不了，就是稳稳被挡）
        hi = [decide(c, hud, sample, 6)[0] for c in cands]
        hist = [c for c in cands if c["addr"] == a["hist"]]
        if not a["hist"] or not hist:
            n_fail += 1
            would = [c["addr"] for c, ok in zip(cands, hi) if ok]
            first = next(c for c, ok in zip(cands, hi) if ok) if would else None
            if would:
                n_fixed += 1
            print("历史上失败 #%d 画面 %s 上一轮 %s 候选 %d 个 → %s%s"
                  % (i, hud, sample, len(cands), "现在能收下 " + would[0] if would else "现在也收不下",
                     "（%s）" % str((first["gold"], first["elixir"], first["dark"])) if first else ""))
            continue
        h = hist[0]
        before = cands.index(h)
        if garbage(h):
            n_garbage += 1
            if hi[before]:
                bad += 1
                print("✗ #%d 历史上收下的假地址 %s %s 现在仍会被收下 画面 %s 上一轮 %s"
                      % (i, h["addr"], (h["gold"], h["elixir"], h["dark"]), hud, sample))
            else:
                print("✓ #%d 历史上收下的假地址 %s 现在被挡住" % (i, h["addr"]))
            continue
        n_true += 1
        st = real_struct(h, hud, sample)
        if not decide(h, hud, sample, st)[0]:
            bad += 1
            print("✗ #%d 历史上收下的真地址 %s %s 现在会漏掉（结构分 %d）%s 画面 %s 上一轮 %s"
                  % (i, h["addr"], (h["gold"], h["elixir"], h["dark"]), st,
                     decide(h, hud, sample, st)[1], hud, sample))
        elif any(hi[:before]):
            bad += 1
            print("✗ #%d 比真地址更靠前的候选现在会被收下 %s 画面 %s"
                  % (i, [(c["gold"], c["elixir"], c["dark"]) for c, ok in zip(cands, hi) if ok][:3], hud))
    print("重定位 %d 次：历史上收下真地址 %d 次、收下假地址 %d 次、失败 %d 次（其中现在能收下 %d 次）；问题 %d 处"
          % (len(atts), n_true, n_garbage, n_fail, n_fixed, bad))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
