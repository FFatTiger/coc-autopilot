"""离线模拟：冷启动卡在「联赛公告页」那一帧时，新的 stuck→BACK 是否会接管。

场景取自 history/20261202_230002/fail.jpg：画面是整屏公告页，
village_probe 判 unknown、老的形状判据 _ocr.blocker 误报 dialog @(1520,344)。
点同一个点画面不变，旧代码会连点 6 次然后 popup_loop；新代码应该在连 2 次
没变化之后按 BACK，并且 BACK 之后立刻进村。

不改设备、不拉游戏，全部用假实现。跑法：
    /home/claude/.venvs/u2venv/bin/python tools/coldstart_stuck_sim.py
"""
import os, sys, types
import cv2

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import coc_backend_mem as B

FAIL = "history/20261202_230002/fail.jpg"
cwl = cv2.imread(FAIL)
assert cwl is not None, FAIL
village = cv2.resize(cwl, (2220, 1080))          # 只是占位，靠 state 区分

state = {"on_page": True, "taps": [], "keys": [], "n_grab": 0}


class FakeShell:
    pid = None

    def tap(self, x, y, wait=0):
        state["taps"].append((x, y))

    def key(self, code=4, wait=0):
        state["keys"].append(code)
        if code == 4:                     # BACK：整屏公告页退掉
            state["on_page"] = False

    def __getattr__(self, name):
        return lambda *a, **k: None


def fake_grab():
    state["n_grab"] += 1
    return cwl if state["on_page"] else village


def fake_probe(im):
    return ("unknown", "部落对战联赛 在8个部落组成的小组中…") if state["on_page"] else ("village", "村庄")


def fake_blocker(im, ignore=()):
    # 老判据在这一页上的真实返回值（误报）：点它等于没点
    return {"kind": "dialog", "x": 1520, "y": 344} if state["on_page"] else None


class FakeOcr:
    blocker = staticmethod(fake_blocker)
    def __getattr__(self, n):
        return lambda *a, **k: None


pid_calls = {"n": 0}


def fake_pid_of():
    pid_calls["n"] += 1
    return None if pid_calls["n"] == 1 else 28882       # 第一次没有进程 → 走冷启动


B.wake_unlock = lambda: {"awake": True, "woke": True, "unlock": True}
B.pid_of = fake_pid_of
B.grab = fake_grab
B.shell = lambda *a, **k: FakeShell()
B.village_probe = fake_probe
B._ocr = FakeOcr()
B._shx = lambda *a, **k: ""
B.focus = lambda: B.PKG
B.log = lambda *a, **k: print(*a)
B.time.sleep = lambda *a, **k: None
B.VILLAGE_WAIT = 120

out = B.cold_start(wait=60)
print("---")
print("ok      :", out["ok"], "via:", out.get("via"))
print("steps   :", out["steps"])
print("error   :", out["error"])
print("tap 次数 :", len(state["taps"]), state["taps"][:4])
print("BACK 次数:", len(state["keys"]))

same_point = len(set(state["taps"])) <= 1
bad = (out["error"] or "").startswith("popup_loop") or (len(state["taps"]) > 3 and same_point)
print("结论    :", "FAIL 还在原地打转" if bad else "PASS 坏落点被识别、已 BACK 进村")
sys.exit(1 if bad else 0)
