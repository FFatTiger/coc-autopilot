#!/usr/bin/env python3
"""内存后端（config 里 backend = "memory"）：资源读数、收集判定、扣费验证全部读
`/proc/<pid>/mem`，只有「点哪里」还依赖画面（模板匹配标定镜头 + 面板守卫）。

为什么值得做：OCR 把「6,065,002」拆成三段拼、数字滚动时会认错一位，收取后的增量
只能按帧投票估算；内存里 gold/elixir/dark 是四个连续 uint32，一次 `dd | od` 约
70ms 读完，逐位精确。升级扣费验证可以做到「一分不差」，地址失效还能自己找回来。

对外接口与 coc_patrol2 保持一致，`coc_patrol_run.py` 只换 import 就能切换：

    read_res(img=None) / read_res_vote(n) / read_res_until(n, tries, gap)
    read_res_stable(prev, tag, tries)
    collect(img=None, dry=False) -> (before, after, ok, items)
    find_bubbles(img) -> [(kind, x, y, score)]       # 标定表算出的采集点
    read_workers(img) / read_star(img)               # 内存里还没定位，降级走 OCR
    upgrade_from_list(max_price, kinds, dry, items, res, w0)
    以及抓帧/进村/面板守卫这些 UI 原语（全部转调 coc_patrol2）

内存模式的额外依赖：设备 root（Magisk su）、adb、以及运行期状态文件
`coc_state.json`（资源地址，丢了会自己重新定位）。

手动用法:
  python3 coc_backend_mem.py read                # 读一次资源（地址没了会自动 locate）
  python3 coc_backend_mem.py locate              # 强制重定位（带时间上限）
  python3 coc_backend_mem.py cold                # 一轮开头：唤醒解锁 → 拉起 → 等进村
  python3 coc_backend_mem.py village             # 只判一下当前是什么画面
  python3 coc_backend_mem.py close               # 杀游戏并回读 pidof 确认
  python3 coc_backend_mem.py sleep               # 锁屏并回读 dumpsys 确认
  python3 coc_backend_mem.py power               # 打印 mWakefulness / Display Power
  python3 coc_backend_mem.py shutdown            # 收尾：关游戏 + 锁屏
  python3 coc_backend_mem.py calib               # 解一次镜头变换并打印
  python3 coc_backend_mem.py collect --dry       # 走一遍 17 个采集点，不点击
  python3 coc_backend_mem.py collect             # 真收一轮（点气泡 + dismiss）
"""
import base64
import json
import os
import re
import select
import subprocess
import sys
import time
from collections import Counter

import cv2
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import coc_patrol2 as _ocr
from coc_patrol2 import (sh, enter_village, collect_one, init_capture, close_capture,
                         panel_open, clear_panels, open_build_list, read_build_list,
                         read_workers as _ocr_read_workers, read_star as _ocr_read_star,
                         tap as _ocr_tap, log, PKG, ACT)

BACKEND = "memory"
SERIAL = _ocr.SERIAL


def _detect_serial():
    """问 adb 要唯一在线设备的 serial（可能有多个时返回空，交给 adb 自己报错）。"""
    try:
        out = subprocess.run(["adb", "devices"], capture_output=True, text=True,
                             timeout=15).stdout
    except Exception:
        return ""
    devs = []
    for line in out.splitlines()[1:]:
        f = line.split()
        if len(f) >= 2 and f[1] == "device":
            devs.append(f[0])
    return devs[0] if len(devs) == 1 else ""


if not SERIAL:
    # coc_patrol2 的 sh() / screencap 把 serial 写死进命令行（["adb", "-s", SERIAL, ...]）。
    # ANDROID_SERIAL 没设时会退化成 `adb -s ''` —— adb 回 "error: device '' not found"，
    # rc=1 但不抛异常。后果是面板守卫、点空地关面板、进村流程里的点击全部静默失效
    # （读数正常、点了没反应，这是最难查的一类）。这里把真 serial 回填给它。
    SERIAL = _detect_serial()
    _ocr.SERIAL = SERIAL

# 全屏弹层（「欢迎来到公共频道」「城镇广场」这类活动推广页）：会盖住村庄中间、
# 把背景压暗。内存读数不受影响（照样读），但工人/星星 OCR、建筑列表、采集点
# 全被挡住。它不在 coc_patrol2.classify() 认识的弹窗里，内存后端自己收一道。
PROMO_WORDS = ("前往查看", "公共频道", "城镇广场", "欢迎来到")
PROMO_CLOSE = (1938, 120)      # 弹层右上角的 X，和 coc_patrol2.AD_CLOSE 是同一个点
RELOAD_BTN = (1105, 926)       # 断线弹窗的「重新载入游戏」（UI 固定坐标，不随镜头变）

# 掉到登录页就得停手：QQ / 微信授权只能用户本人做，脚本绝不尝试自己登。
LOGIN_WORDS = ("QQ登录", "微信登录", "授权登录", "登录游戏", "切换账号",
               "游客登录", "实名认证", "同意并继续")

# coc_patrol2.grab() 里用到的模块级计数器 _mc_fail 只在一帧成功取回之后才会被赋值，
# minicap 起不来时第一次 grab 会抛 NameError。这里先把它补齐：内存后端不能因为
# 抓帧层的小毛病整轮崩掉（minicap 不行就退回 screencap），coc_patrol2 本身不动。
if not hasattr(_ocr, "_mc_fail"):
    _ocr._mc_fail = 0

STATE = os.path.join(HERE, "coc_state.json")          # 资源地址 + 最近一次读数（定位种子）
COLLECTORS = os.path.join(HERE, "collectors_mem.json")  # 17 个采集点 + dismiss（标定视角）
CALIB = os.path.join(HERE, "mem_calib.json")          # 当前镜头变换缓存
CALIB_TRUSTED = os.path.join(HERE, "mem_calib_trusted.json")  # 最近一次「可信」位姿（只记可信的）
ANCHORS = os.path.join(HERE, "coc_templates", "village_anchors.npz")  # 村庄锚点图（定缩放）

TRUST_MIN_MATCHES = 5     # 锚点/气泡交叉验证命中这么多个才算「可信」
NEAR_MAX_PX = 40.0        # 「近似可信」：与上次可信位姿的平移差上限（像素）
NEAR_MAX_DS = 0.02        # 「近似可信」：与上次可信位姿的缩放差上限
NEAR_MAX_AGE_S = 7200     # 可信位姿有效期：超过 2 小时就重新找，别让偏差一路累加

MARK = "__COC_MEM__"
PAGE = 4096
BLK = 8 << 20            # 重定位时每块读 8MB
DD_TIMEOUT = 8           # 手机端 timeout：读到未映射页会永久阻塞，必须让远端自己超时
SCAN_BUDGET = 300        # 没给 deadline 时的单次搜索预算（秒，兜底用）

# ---- 时间预算：这四项由 coc_config 覆盖（village_wait_s / locate_stage_s /
# locate_total_s / round_max_s），默认值和配置默认值一致。定位是最容易卡住的一步：
# 三级搜索（精确 → 宽窗 → 结构兜底）如果每一级都跑到底，实测能烧掉十分钟以上。
# 所以每级加时限、整轮再加一个总时限，到点就放弃这一轮，绝不无限跑。
VILLAGE_WAIT = 120       # 冷启动后等进村的上限
LOCATE_STAGE = 180       # 单级定位的墙钟上限
LOCATE_TOTAL = 300       # 整轮定位的上限
ROUND_MAX = 600          # 一轮的硬上限（给 coc_patrol_run 的看门狗用）

# 最近一次 relocate() 的结果（给 meta.json 看「为什么没定上位置」）
LOCATE_INFO = {}
_STEPS = []

# 地址这轮有没有过画面核对：True=刚定位时和画面读数对上了 / check_against_ocr 一致；
# False=这一轮里被判定失效（读数和画面对不上）。False 时不拿它的读数去刷种子。
_ADDR_OK = None
# 地址换过几次（重定位成功、标记失效都 +1）：一轮里前后读数要是跨了两次换址，增量不作数。
ADDR_EPOCH = 0
COLLECT_EPOCH = 0


def set_budgets(cfg=None):
    """把 config 里的时间预算应用到模块常量。返回生效的四元组（方便写日志）。"""
    global VILLAGE_WAIT, LOCATE_STAGE, LOCATE_TOTAL, ROUND_MAX
    cfg = cfg or {}
    for name in ("VILLAGE_WAIT", "LOCATE_STAGE", "LOCATE_TOTAL", "ROUND_MAX"):
        v = cfg.get(name.lower())
        if isinstance(v, (int, float)) and v > 0:
            globals()[name] = int(v)
    return dict(village_wait_s=VILLAGE_WAIT, locate_stage_s=LOCATE_STAGE,
                locate_total_s=LOCATE_TOTAL, round_max_s=ROUND_MAX)

# 重定位只扫这几类段：实测资源结构在 libc_malloc 里；其余段命中率低还费时间
SKIP_NAME = ("dalvik", "jit", "ashmem", "dev/", ".so", ".oat", ".vdex", ".art",
             "linker", "gralloc", "kgsl", "stack", "vectors", ".dex", ".apk")


# ---------------------------------------------------------------- adb 原语
def _adb(args, timeout=30, **kw):
    cmd = ["adb"] + (["-s", SERIAL] if SERIAL else []) + list(args)
    kw.setdefault("capture_output", True)
    return subprocess.run(cmd, timeout=timeout, **kw)


def _shx(cmd, timeout=20):
    """跑一条 adb shell（shell 用户，不走常驻 root shell）。

    ⚠ `am` / `wm` / `monkey` 绝对不能走常驻 root shell：su 域里调这几个会报
    「Failure calling service activity: Failed transaction (2147483646)」——
    命令返回码 0、看起来执行了，实际一件事都没做（force-stop 尤其致命：
    游戏一直挂着，屏幕亮一晚上）。实测只有 shell 用户才能正常 force-stop。
    读内存/点击（input）用 root shell 没问题，这两类继续走 shell()。
    """
    try:
        r = _adb(["shell", cmd], timeout=timeout, text=True)
        return (r.stdout or "").strip()
    except Exception as e:
        log(f"  adb shell 失败（{cmd[:40]}）：{type(e).__name__}: {e}")
        return ""


def find_pid():
    """游戏进程 pid。读不到抛 RuntimeError。"""
    out = _adb(["shell", f"ps -A | grep {PKG}"], timeout=20, text=True).stdout
    for line in out.splitlines():
        f = line.split()
        if len(f) > 1 and PKG in line:
            try:
                return int(f[1])
            except ValueError:
                continue
    raise RuntimeError("游戏进程没找到（没启动或已退出）")


class RootShell:
    """常驻 root shell：`adb shell` 里挂一个 `su -c 'sh'`，之后每条命令 ~70ms。

    绝对不要用 `adb exec-out su -c dd` 读内存：会往二进制里插字节（8192→8195），
    模式匹配全空。要么常驻 shell 里 `dd | od`，要么 dd 到手机文件再 pull。
    """

    def __init__(self, pid=None):
        self.p = None
        self.pid = pid
        self.open()

    def open(self):
        self.close()
        cmd = ["adb"] + (["-s", SERIAL] if SERIAL else []) + ["shell"]
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, bufsize=0)
        self.p.stdin.write(b"su -c 'sh'\n")
        self.p.stdin.flush()
        time.sleep(1.2)
        self.drain(0.4)
        if not self.pid:
            try:
                self.pid = find_pid()
            except RuntimeError:
                self.pid = None

    def close(self):
        if self.p:
            try:
                self.p.stdin.write(b"exit\nexit\n")
                self.p.stdin.flush()
            except Exception:
                pass
            try:
                self.p.terminate()
            except Exception:
                pass
            self.p = None

    def drain(self, t=0.3):
        out = b""
        end = time.time() + t
        while time.time() < end:
            r, _, _ = select.select([self.p.stdout], [], [], 0.02)
            if r:
                c = os.read(self.p.stdout.fileno(), 65536)
                if not c:
                    break
                out += c
        return out

    def run(self, cmd, timeout=8.0):
        if self.p is None:
            self.open()
        try:
            self.p.stdin.write(f"{cmd}; echo {MARK}\n".encode())
            self.p.stdin.flush()
        except Exception:
            self.open()
            self.p.stdin.write(f"{cmd}; echo {MARK}\n".encode())
            self.p.stdin.flush()
        buf = b""
        t0 = time.time()
        while MARK.encode() not in buf:
            r, _, _ = select.select([self.p.stdout], [], [], 0.05)
            if r:
                chunk = os.read(self.p.stdout.fileno(), 1 << 16)
                if not chunk:
                    break
                buf += chunk
            if time.time() - t0 > timeout:
                break
        s = buf.decode("utf-8", "replace").replace("\r", "")
        i = s.find(MARK)
        return s[:i] if i >= 0 else s

    # ---- 读内存 ----
    def read_words(self, addr, n=4):
        a = int(addr) & ~3
        out = self.run(f"dd if=/proc/{self.pid}/mem bs=4 skip={a // 4} count={n} "
                       f"2>/dev/null | od -An -tu4", timeout=6)
        nums = [int(x) for x in out.split() if x.isdigit()]
        return nums[:n] if len(nums) >= n else None

    def read_bytes(self, va, size):
        """读任意一段内存（base64 传回，32KB 约 80ms）。失败返回 b""

        dd 的 skip 以页为单位：先对齐页首，读回来再切掉页内偏移。
        绝对不要用 `dd | od` 读大块：od 会按字节插空格，二进制就废了。
        """
        if size <= 0:
            return b""
        page = int(va) & ~0xFFF
        delta = int(va) - page
        need = delta + int(size)
        out = self.run(f"dd if=/proc/{self.pid}/mem bs=4096 skip={page // 4096} "
                       f"count={(need + 4095) // 4096} 2>/dev/null | base64 -w0",
                       timeout=30)
        try:
            b = base64.b64decode("".join(out.split()))
        except Exception:
            return b""
        return b[delta:delta + size] if len(b) >= need else b[delta:]

    def alive(self):
        return self.pid and "YES" in self.run(f"test -d /proc/{self.pid} && echo YES", timeout=4)

    # ---- 输入 ----
    def tap(self, x, y, wait=0.38):
        self.run(f"input tap {int(x)} {int(y)}")
        if wait:
            time.sleep(wait)

    def key(self, code=4, wait=0.5):
        """按一个 Android 键（默认 4 = BACK）。"""
        self.run(f"input keyevent {int(code)}")
        if wait:
            time.sleep(wait)


_shell = None


def shell():
    global _shell
    if _shell is None or _shell.p is None:
        _shell = RootShell()
    return _shell


def close():
    """释放常驻 root shell（脚本收尾用）。"""
    global _shell
    if _shell is not None:
        _shell.close()
        _shell = None


# ---------------------------------------------------------------- 屏幕 / 前台
def power_state():
    """亮屏/熄屏状态：mWakefulness=Awake/Asleep/Dozing + Display Power: state=ON/OFF。"""
    txt = _shx('dumpsys power | grep -E "mWakefulness=|Display Power"', timeout=15)
    wake, disp = None, None
    for line in txt.splitlines():
        line = line.strip()
        if "mWakefulness=" in line and "Changing" not in line:
            wake = line.split("mWakefulness=", 1)[1].strip()
        if "Display Power" in line:
            disp = line.split("state=", 1)[1].strip() if "state=" in line else line
    return dict(wakefulness=wake, display=disp,
                awake=(wake == "Awake"), asleep=(wake in ("Asleep", "Dozing")),
                raw=" | ".join(l.strip() for l in txt.splitlines() if l.strip())[:200])


def awake():
    """屏幕是不是亮着（KEYCODE_SLEEP 之后 dumpsys 里是 Asleep/Dozing）。"""
    return power_state()["awake"]


def keyguard_shown():
    """锁屏还在不在。返回 True / False / None（这版 ROM 里看不到判据）。

    唤醒 ≠ 回到 App：实测设了 stayon 也会因为系统超时熄屏，唤醒后停在滑动锁屏上，
    那一帧上认什么都没用。所以锁屏必须单独判、单独解，不能靠“亮度够了”就以为回到村庄。
    """
    out = _shx("dumpsys window | grep -E "
               "'mShowingLockscreen=|mDreamingLockscreen=|isStatusBarKeyguard='",
               timeout=15).lower()
    # 实测这版 ROM 打的是 isStatusBarKeyguard=true/false（不是 isShown），
    # 两个都认，免得刷机/升级后默默退化成「永远判不出来」
    if ("isstatusbarkeyguard=true" in out or "isshown=true" in out
            or "mshowinglockscreen=true" in out or "mdreaminglockscreen=true" in out):
        return True
    if ("isstatusbarkeyguard=false" in out or "isshown=false" in out
            or "mshowinglockscreen=false" in out):
        return False
    return None


def wake_unlock():
    """点亮屏幕 + 解锁。返回 {awake, woke, keyguard, unlock, taps}。

    顺序：KEYCODE_WAKEUP → wm dismiss-keyguard → 还停在锁屏就上滑一次再来。
    上滑坐标取屏幕中下部（2220×1080）到中上部，速度要快（200ms），慢了会被当成长按。
    """
    s = shell()
    out = dict(woke=False, awake=False, keyguard=None, unlock=None, taps=0)
    if not awake():
        _shx("input keyevent KEYCODE_WAKEUP", timeout=15)
        out["woke"] = True
        time.sleep(1.0)
    out["awake"] = awake()
    if not out["awake"]:
        return out
    out["keyguard"] = keyguard_shown()
    for _ in range(2):
        # wm 走 shell 用户：root 域里调 wm 会 Failed transaction，锁屏根本解不开
        _shx("wm dismiss-keyguard", timeout=15)
        time.sleep(0.9)
        kg = keyguard_shown()
        out["keyguard"] = kg
        if kg is False or PKG in focus():
            break
        _shx("input swipe 1110 900 1110 300 200", timeout=15)   # 上滑解锁
        out["taps"] += 1
        time.sleep(0.9)
    out["unlock"] = (keyguard_shown() is not True)
    out["awake"] = awake()
    log(f"  屏幕 wake={out['woke']} awake={out['awake']} keyguard={out['keyguard']} "
        f"unlock={out['unlock']}")
    return out


def focus():
    """当前前台窗口。

    注意：dumpsys window 里 mCurrentFocus 会先打印一行 null 再打印真实值，
    用 -m1 会永远拿到 null，导致每轮都误判「游戏不在前台」而去拉起 App（会白等 40s）。
    """
    return shell().run("dumpsys window | grep mCurrentFocus= | tail -2")


def ensure_ready():
    """确保 屏幕亮 + 游戏在前台 + pid 有效。返回 (changed, [原因])。

    只做「补缺失的那一项」，不重启游戏（老接口，保留给不想冷启动的场景）。
    需要完整的「唤醒→解锁→拉起→等进村」时用 start_round()。
    """
    s = shell()
    reasons = []
    if not awake():
        s.run("input keyevent KEYCODE_WAKEUP")
        time.sleep(0.9)
        reasons.append("wakeup")
    if PKG not in focus():
        if keyguard_shown():
            wake_unlock()
            reasons.append("unlock")
        _shx(f"am start -n {PKG}/{ACT}", timeout=20)
        time.sleep(3.5)
        reasons.append("relaunch")
    if not s.alive():
        try:
            s.pid = find_pid()
        except RuntimeError as e:
            raise RuntimeError(f"游戏进程不在，也拉不起来：{e}")
        reasons.append("pid=%d" % s.pid)
    return bool(reasons), reasons


# ---------------------------------------------------------------- 一轮的开始 / 结束
def pid_of():
    """游戏进程还在不在（force-stop 之后要能确认它真的退了）。

    用 pidof 而不是 ps|grep：后者会把自己的 shell 和 grep 也算进去。
    """
    try:
        out = _adb(["shell", f"pidof {PKG}"], timeout=15, text=True).stdout.strip()
    except Exception:
        return None
    for tok in out.split():
        if tok.isdigit():
            return int(tok)
    return None


def login_page(joined):
    """画面里是不是登录 / 授权页。命中就不碰，直接放弃这一轮（QQ/微信只能用户本人登）。"""
    if not joined:
        return False
    if any(w in joined for w in LOGIN_WORDS):
        return True
    return "登录" in joined and ("QQ" in joined or "微信" in joined)


def _village_ok(tx):
    """比 coc_patrol2.classify 宽松一点的村庄判据（只给内存后端用，不动公共原语）。

    classify 要求「y<100 处有一个 ≥5 位的数字」——但 OCR 会把 3 270 907 拆成
    '3270' + '907'（实测 11-23 21:00 那轮就是这样），classify 于是判成 unknown，
    冷启动眼睁睁等满 120s 判失败，而画面明明就是干净村庄（fail.jpg 为证）。
    这里把右上角资源区那几段数字**按位置拼起来再数位数**，其余判据（底栏「建造/战斗」）
    和 classify 完全一致。

    资源区取 y<250（金币/圣水/暗黑是三行，y≈57/131/205）：原先只看到 y<100 那一行
    金币的数字，而金币那行恰好是活动高光/描边最花的一行，OCR 会认成 'SES 6E0' 这种乱码
    （实测 11-26 15:49 那轮，圣水那行明明读出了 7 位 '9889659' 在第 131 行，却没被看到），
    结果就是人在村里、底栏两字都在，还硬等超时。
    """
    if not tx:
        return False
    bottom = [t["t"] for t in tx if t["y"] > 940]
    if not any("建造" in t or "战斗" in t for t in bottom):
        return False
    digits = 0
    for t in tx:
        if t["y"] < 250 and 1600 <= t["x"] <= 2220:
            digits += len("".join(c for c in t["t"] if c.isdigit()))
    return digits >= 5


def village_probe(img=None):
    """画面里是什么。返回 (kind, joined_text)，kind ∈ village/loading/reconnect/login/
    ad/popup/quit_confirm/panel/unknown/noimg。

    判据直接用 coc_patrol2 的 classify（底栏「建造/战斗」+ 右上角 5 位数字 = 资源条），
    它已经在 OCR 后端跑了很久；这里只把它的结论翻译成「该等 / 该点 / 该放弃」。
    唯一的补充：classify 说 unknown/panel、但底栏和资源数字都在时，按 _village_ok 认成村庄
    （数字被 OCR 拆段的情况，见 _village_ok）。
    """
    if img is None:
        img = grab()
    if img is None:
        return "noimg", ""
    try:
        mean = float(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).mean())
    except Exception:
        mean = 0.0
    try:
        tx = _ocr.ocr_all(img)
    except Exception:
        tx = []
    joined = " ".join(t.get("t", "") for t in tx)
    if login_page(joined):
        return "login", joined
    if mean < 45 and not any(len(t.get("t", "")) >= 2 for t in tx):
        return "loading", joined          # 全黑的载入页：不浪费 OCR/点击，接着等
    kind = _ocr.classify(tx)
    if kind in ("unknown", "panel") and _village_ok(tx):
        kind = "village"
    return kind, joined


def screen_kind(img=None):
    """给「登录态巡检」用的统一画面判据（两个后端同名同签名）。

    返回 dict(kind, text, brightness)：
      kind ∈ village / loading / reconnect / login / ad / popup / quit_confirm / panel / unknown / noimg
    这里只读不点，也不做定位：检查登录态时绝不能去 relocate（那是巡检的活）。
    """
    if img is None:
        img = grab()
    bright = None
    if img is not None:
        try:
            bright = round(float(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).mean()), 1)
        except Exception:
            bright = None
    kind, joined = village_probe(img)
    return dict(kind=kind, text=joined, brightness=bright)


MAX_POPUPS = 10         # 一轮冷启动最多关 10 个弹窗（关完还有就认输，别死循环）
MAX_CLICKS = 40         # 一轮冷启动最多点 40 下（开宝箱那种整屏页四箱连开，要点几十下）


def _frame_diff(a, b):
    """两帧差多少（灰度平均绝对差）。判断「点这一下画面到底变没变」。"""
    if a is None or b is None or a.shape != b.shape:
        return 999.0
    try:
        return float(cv2.absdiff(cv2.cvtColor(a, cv2.COLOR_BGR2GRAY),
                                 cv2.cvtColor(b, cv2.COLOR_BGR2GRAY)).mean())
    except Exception:
        return 999.0


def _clicks_str(clicks):
    return "".join(f"({x},{y})" for x, y in clicks) or "无"


# ---------------- 镜头缩放 ----------------
# 为什么需要它：锚点表（coc_templates/village_anchors.npz）和采集点坐标都是在「全村视角」
# 下标定的，而游戏从 12-10 起冷启动不再自己回到那个视角——起来就是个放大约 2.5 倍的
# 局部视图，锚点匹配最高只有 0.5 出头（门槛 0.85），采集点全点空、位姿判不可信、
# 连带研究也不做。所以进村后必须主动把镜头拉到最远。
#
# 为什么用 sendevent：`input` 只支持单指做不了双指；minitouch/uiautomator2 的 pinch 属于
# 注入工具，腾讯 ACE 会查。sendevent 只是往 /dev/input/event2 写标准触摸事件，和真手指
# 的事件流一样，反作弊看不出区别。

PINCH_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools", "pinch.sh")
PINCH_REMOTE = "/data/local/tmp/pinch.sh"


def _ensure_pinch_sh():
    """把 tools/pinch.sh 推到设备上（每次都推，52 行的小文件，比比对内容省事）。

    返回设备侧路径；推不上去返回 None（调用方据此跳过缩放，不抛异常）。
    """
    if not os.path.exists(PINCH_SRC):
        return None
    try:
        _adb(["push", PINCH_SRC, PINCH_REMOTE], timeout=30)
        _shx(f"su -c 'chmod 755 {PINCH_REMOTE}'", timeout=15)
        return PINCH_REMOTE
    except Exception:
        return None


def zoom_out(max_tries=3, tol=6.0):
    """双指捏合把镜头拉到最远。返回 (捏合次数, 是否收敛)。

    收敛判据用整帧灰度差，但阈值要松（tol=6.0）：村庄里有云影、兵种巡逻、水面流动，
    就算镜头已经拉到头，整帧差分也不会接近 0。实测拉到头后仍在 3~5 之间。
    真拉到头的判据是「捏了不变化」而不是「画面完全静止」。
    捏 3 次定够：第一次就从放大视图回到全村，第二三次是确认。
    """
    st = _ensure_pinch_sh()
    if not st:
        return 0, False
    sw, sh = 2220, 1080
    prev = None
    n = 0
    for i in range(max_tries):
        try:
            # 起点靠外、终点靠内 = 两指收拢 = 拉远镜头（视野变大）。
            # 别搞反：张开是推近，写反了镜头一点不动。
            _shx(f"su -c 'sh {st} 480 280 1740 800 960 460 1260 620 {sw} {sh} 12'", timeout=30)
        except Exception:
            break
        n = i + 1
        time.sleep(0.9)
        try:
            cur = grab()
        except Exception:
            cur = None
        if cur is None:
            continue
        g = cv2.cvtColor(cur, cv2.COLOR_BGR2GRAY) if getattr(cur, "ndim", 2) == 3 else cur
        if prev is not None and cv2.absdiff(prev, g).mean() < tol:
            return n, True
        prev = g
    return n, False


def cold_start(wait=None, launch=True, fail_path=None, auto_relogin_qq=False):
    """一轮的开始：唤醒解锁 → 没跑就拉起 → 轮询等进村 → 关掉挡屏的弹窗/面板 → 镜头拉到最远。

    返回 dict(ok, mode, woke, unlocked, launched, pid, waited, via, steps, error,
              taps, last_kind, fail_screen, auto_relogin)

    为什么不等固定秒数：刚拉起的游戏 18~40s 才进村（看机器忙不忙），死等 25s 要么白等
    要么早读；这里按画面判（村庄锚点 / 资源条读得出来），进村就往下走，最多等
    VILLAGE_WAIT 秒，到点就交回失败——绝不能把一轮拖成无限长。

    挡屏的东西按「能不能认出关闭键」处理（判据全在 coc_patrol2.blocker）：
      白 ✕ / 红 ✕ / 对话框 ✕ → 点那个 ✕（只点右上角，绝不点「前往查看」「领取」）
      左侧竖面板           → 点空地收掉（点面板右沿之外的空地，点面板里等于没点）
      提示气泡             → 点一次空地，还在就不管了（它不挡按钮，只可能压住一个采集点）
      整屏压暗但认不出 ✕   → 依次试候选角点，点完看画面变没变，变了就停
    实测（19.100.1）：关掉「欢迎来到公共频道」之后，游戏会自己打开左侧部落信息面板、
    右下角再弹一个女王提示气泡，所以关完弹窗必须再收一次尾，否则进不了干净村庄。

    红线：掉到 QQ/微信 登录页就写 alert 退出，绝不自己登。
    """
    t0 = time.time()
    wait = float(wait or VILLAGE_WAIT)
    out = dict(ok=False, mode=None, woke=False, unlocked=None, launched=False,
               pid=None, waited=0.0, via=None, steps=[], error=None,
               taps=[], last_kind=None, fail_screen=None, auto_relogin=None)

    w = wake_unlock()
    out["woke"], out["unlocked"] = w.get("woke"), w.get("unlock")
    if not w.get("awake"):
        out["error"] = "screen_off（唤醒后屏幕仍是熄的）"
        return out

    pid = pid_of()
    if pid:
        # 进程还在（上一轮异常没关成、或用户自己开着）：只叫到前台，不重启、不等进村，
        # 地址可能还有效，省一次两三分钟的定位。
        out["mode"] = "warm"
        out["pid"] = pid
        shell().pid = pid
        if PKG not in focus():
            _shx(f"am start -n {PKG}/{ACT}", timeout=20)
            out["steps"].append("bring_to_front")
            time.sleep(3.0)
        # warm 模式如果恰好停在登录页，按 auto_relogin_qq 决定是否自动续期
        try:
            _wim = grab()
            _wk, _wj = village_probe(_wim)
        except Exception:
            _wk, _wj = None, ""
        if _wk == "login":
            if auto_relogin_qq:
                log(f"  ⚠ warm 模式画面在登录页，启动自动 QQ 续期：{_wj[:60]}")
                import coc_relogin_qq as _rq
                rr = _rq.run_relogin(ops=_rq.DeviceOps(mem=sys.modules[__name__], ocr_mod=_ocr),
                                     log_fn=log)
                out["auto_relogin"] = rr
                if not rr.get("ok"):
                    out["error"] = (f"login_page（自动 QQ 续期失败：{rr.get('reason')}，"
                                    "停手等人工处理）")
                    out["steps"].append("auto_relogin_failed")
                    return out
                out["steps"].append("auto_relogin_ok")
                time.sleep(2.0)
            else:
                out["error"] = "login_page（掉到登录/授权页，停手等人工处理）"
                out["steps"].append("login")
                return out
        # warm 也要捏镜头。上一轮收尾虽然关了游戏，但这一轮进程还在有三种情况：
        # 别的任务或用户手动拉起来过、上一轮异常没关成、上一轮中途点面板把镜头推近了。
        # 不捏的后果是锚点匹配最高只有 0.35（阈值 0.72），位姿判不可信，整轮只读不升。
        # 实测 12-11 第一轮：读数和地址全对，collected=0、upgrades=[]，纯空转。
        try:
            z_n, z_ok = zoom_out()
            out["steps"].append(f"zoom_out:{z_n}{'' if z_ok else '?'}")
        except Exception as e:
            out["steps"].append(f"zoom_out_err:{type(e).__name__}")
        out["ok"] = True
        out["via"] = "running"
        out["waited"] = round(time.time() - t0, 1)
        log(f"  游戏已在跑（pid {pid}），切到前台并捏镜头（{out['waited']}s）")
        return out

    out["mode"] = "cold"
    if not launch:
        out["error"] = "game_not_running"
        return out

    # 开打之前先看前台是谁：屏幕可能是亮的、锁屏也解了，前台却是别的 App。
    # 实测 12-10 05:00 是三星相机（竖屏全黑），后面 120s 全打在它身上，整轮作废。
    fg = focus()
    if PKG not in fg and not any(k in fg for k in
                                 ("launcher", "Launcher", "systemui", "SystemUI", "nexuslauncher")):
        log(f"  前台不是桌面（{fg.strip()[:70]}），先回桌面")
        _shx("input keyevent KEYCODE_HOME", timeout=15)
        out["steps"].append("home_first")
        time.sleep(1.5)

    log("  冷启动：拉起游戏")
    res = _shx(f"monkey -p {PKG} -c android.intent.category.LAUNCHER 1", timeout=25)
    out["launch_out"] = res[:120]
    out["launched"] = True
    out["steps"].append("launch")
    for _ in range(15):                      # 等进程起来，最多 15s
        time.sleep(1.0)
        pid = pid_of()
        if pid:
            break
    if not pid:
        out["error"] = "launch_failed（monkey 拉起后也没有进程）"
        return out
    out["pid"] = pid
    shell().pid = pid

    # 等它转到横屏再开始判断：刚拉起的十几秒里游戏还在闪屏/加载，画面可能还是竖屏，
    # 这时候发 HOME/BACK 会把启动打断——实测 12-10 05:32 连拉四次都没起来，
    # 监控里看到焦点在「游戏 → 桌面 → null」之间来回跳。
    t_land = time.time()
    while time.time() - t_land < 25:
        im0 = grab()
        if im0 is not None and im0.shape[1] > im0.shape[0]:
            break
        time.sleep(1.0)

    # 轮询等进村：画面说了算，最多 VILLAGE_WAIT 秒
    deadline = time.time() + wait
    reloads = 0
    pops = 0                     # 关掉的弹窗个数
    clicks = []                  # 点过的坐标（失败时写进 error / fail_screen，方便复盘）
    shade_idx = 0                # 「压暗但认不出 ✕」时按候选点依次试
    stuck = 0                    # 点了画面没变的连击数（连 2 次就换招：BACK）
    backs = 0                    # 已经 BACK 了几次（防止在同一个整屏页上越退越远）
    bubble_tried = False         # 气泡只点一次空地，之后不管它
    promo_tried = False          # 「压暗 + 推广文案」兜底只试一次
    center_taps = 0              # 「点击继续」类整屏页点过几次画面正中
    corner_taps = 0              # 「开宝箱/奖励结算」整屏页点过几次右下角
    corner_tapped = False        # 点过右下角后，那一页允许阶梯用 primary_btn 点确认框的「是」
    promo_tries = 0              # 全屏弹层兜底跑了几次（开宝箱那种要点好几轮）
    portrait_tries = 0           # 竖屏帧 = 前台不是游戏，回桌面重拉的次数
    relogin_tried = False        # 自动 QQ 续期每轮最多试一次，防死循环
    last_kind = None
    img = None
    while time.time() < deadline:
        img = grab()
        # 游戏永远是横屏（2220×1080）。拿到竖屏帧说明前台压根不是游戏（相机/桌面/锁屏），
        # 这种帧不能往判据里送（面板/OCR 会按 1080 宽去切，直接 IndexError/除零），
        # 也不能照着它算坐标去点（实测点在 (993,2064) 这种竖屏坐标上）。
        if img is not None and img.shape[0] > img.shape[1]:
            # 游戏自己在启动的那几秒也是竖屏（还在转横屏），这时候别去动它——
            # 重按 HOME / 重发 monkey 会把启动打断，反而一直起不来。
            if PKG in focus() or pid_of():
                time.sleep(2.0)
                continue
            if portrait_tries < 4:
                portrait_tries += 1
                log(f"  画面是竖屏（{img.shape[1]}×{img.shape[0]}）：前台不是游戏，回桌面重拉"
                    f"（第 {portrait_tries} 次）")
                _shx("input keyevent KEYCODE_HOME", timeout=15)
                time.sleep(1.5)
                if not pid_of():
                    _shx(f"monkey -p {PKG} -c android.intent.category.LAUNCHER 1", timeout=25)
                out["steps"].append("portrait_home")
                time.sleep(1.5)
                continue
            out["error"] = "not_landscape（一直是竖屏画面，前台不是游戏）"
            break
        kind, joined = village_probe(img)
        last_kind = kind
        if kind == "login":
            if auto_relogin_qq and not relogin_tried:
                relogin_tried = True
                out["steps"].append("login")
                log(f"  ⚠ 画面出现登录页，启动自动 QQ 续期：{joined[:80]}")
                import coc_relogin_qq as _rq
                rr = _rq.run_relogin(ops=_rq.DeviceOps(mem=sys.modules[__name__], ocr_mod=_ocr),
                                     log_fn=log)
                out["auto_relogin"] = rr
                if rr.get("ok"):
                    out["steps"].append("auto_relogin_ok")
                    deadline = time.time() + wait
                    time.sleep(2.0)
                    continue
                out["steps"].append("auto_relogin_failed")
                out["error"] = (f"login_page（自动 QQ 续期失败：{rr.get('reason')}，"
                                "停手等人工处理）")
                log(f"  ⛔ {out['error']}")
                break
            out["error"] = "login_page（掉到登录/授权页，停手等人工处理）"
            out["steps"].append("login")
            log(f"  ⚠ 画面出现登录页：{joined[:80]}")
            break
        # 「同意/不同意」协议框 与 「检查更新/检查到新版本」更新弹窗的停手判据。
        # 措辞按用户 2026-12-10 20:25 那条规则收窄：**除用户已明批的协议确认
        # （登录页「我已仔细阅读并同意」复选框、同一份协议的「同意」确认）和已登账号的
        # 授权按钮外，其余同意类按钮不代点**。更新弹窗也一样停手报警，不私自点大版本更新，
        # 但明确报 update_page（不再误报成 consent_page）。
        # 只在没有关闭键的帧上认（有的弹层角落也有两颗绿按钮，那种先按关闭键走）。
        if kind in ("unknown", "popup", "panel", "ad"):
            _cd = consent_dialog(img)
            if _cd and not frame_clean(img).get("key"):
                if _cd.get("kind") == "update":
                    out["error"] = ("update_page（检测到游戏版本更新弹窗：不自动点大版本更新，"
                                    "停手等用户决定）")
                    out["steps"].append("update")
                    log(f"  ⛔ 画面上是版本更新弹窗（{_cd.get('text', '')[:60]}）：停手等用户决定")
                else:
                    out["error"] = ("consent_page（同意/不同意协议框：只有用户已明批的协议确认可代点，"
                                    "其余一律停手）")
                    out["steps"].append("consent")
                    log("  ⛔ 画面上是「同意/不同意」协议框：这个只能本人点，停手")
                break
        if kind == "reconnect":
            if reloads >= 3:
                out["error"] = "reconnect_loop（连点 3 次重新载入还是断线）"
                break
            log(f"  断线弹窗，点「重新载入游戏」@{RELOAD_BTN}")
            shell().tap(*RELOAD_BTN, wait=1.5)
            reloads += 1
            out["steps"].append("reload")
            deadline = time.time() + wait        # 重载要重新计时（但总时长仍有看门狗）
            time.sleep(6.0)
            continue

        blk = _ocr.blocker(img, ignore=("bubble",) if bubble_tried else ())
        # 「压暗」的前提是村庄还在底下（遮罩盖住村庄）：整屏活动页/开箱页本身就暗
        # （实测亮度 72、草地 0），会被误当成「压暗 + 认不出 ✕」，于是在右上角
        # 连点 10 次（12-05 14:23 那轮就是这样把整轮烧光的）。没草地就不算压暗，
        # 交给下面「整屏页」那一段去处理。
        if blk and blk["kind"] == "shade" and play_green(img) < 0.05:
            blk = None
        if blk and blk["kind"] in ("white-x", "red-x", "color-x", "dialog", "shade"):
            if pops >= MAX_POPUPS or len(clicks) >= MAX_CLICKS:
                out["error"] = (f"popup_loop（关了 {pops} 个弹窗还没进村，"
                                f"最后画面 {last_kind}）")
                break
            if blk["kind"] == "shade":
                # 认不出 ✕：按候选点依次试，点完看画面变没变，变了就从头再判
                cands = _ocr.close_candidates(img)
                x, y, why = cands[min(shade_idx, len(cands) - 1)]
                shade_idx += 1
                log(f"  画面被压暗（暗区 {blk.get('dark_frac')}），试关弹窗点 {why} @({x},{y})")
                shell().tap(x, y, wait=1.5)
                clicks.append([x, y])
                pops += 1
                out["steps"].append(f"modal_tap(shade:{why})")
                after = grab()
                if _frame_diff(img, after) < 3.0:
                    log("    画面没变，换下一个候选点")
                else:
                    shade_idx = 0
                continue
            log(f"  关弹窗（{blk['kind']}）@({blk['x']},{blk['y']})")
            shell().tap(blk["x"], blk["y"], wait=1.5)
            clicks.append([blk["x"], blk["y"]])
            pops += 1
            out["steps"].append(f"popup_closed({blk['kind']})")
            # 点完看一眼画面变没变：点不动就说明这个落点对这一页是无效的
            # （2026-12-02 23:00 那轮：联赛公告页上「dialog」判据连着 6 次命中同一个点
            #  (1520,344)，点了等于没点，6 次用完就 popup_loop —— 整轮作废）。
            after = grab()
            if _frame_diff(img, after) < 3.0:
                stuck += 1
                log(f"    画面没变（连第 {stuck} 次），这个落点无效")
            else:
                stuck = 0
            if stuck >= 2:
                # 关不掉就别原地打转：整屏说明页一律 BACK（联赛公告页、活动页都是这条路）。
                if backs >= 3:
                    out["error"] = (f"back_loop（点了 {pops} 下关不掉、BACK 了 {backs} 次，"
                                    f"最后画面 {last_kind}）")
                    break
                log(f"  落点无效，按 BACK 退掉整屏页（第 {backs + 1} 次）")
                shell().key(4, wait=0.8)
                backs += 1
                stuck = 0
                out["steps"].append("back_modal")
                time.sleep(2.0)
            # 关完不睡觉，直接回循环头再判一帧：这一步就是在做「二次收尾」
            continue

        if blk and blk["kind"] == "sidebar":
            if len(clicks) >= MAX_CLICKS:
                out["error"] = (f"panel_stuck（左侧面板点了 {len(clicks)} 下还没收掉，"
                                f"最后画面 {last_kind}）")
                break
            log(f"  左侧面板开着（竖边 x={blk.get('edge')}），点空地收掉 @({blk['x']},{blk['y']})")
            shell().tap(blk["x"], blk["y"], wait=1.2)
            clicks.append([blk["x"], blk["y"]])
            out["steps"].append("panel_dismissed")
            continue

        if blk and blk["kind"] == "bubble":
            bubble_tried = True
            if len(clicks) < MAX_CLICKS:
                log(f"  有个提示气泡，点空地试探 @({blk['x']},{blk['y']})")
                shell().tap(blk["x"], blk["y"], wait=1.0)
                clicks.append([blk["x"], blk["y"]])
                out["steps"].append("bubble_dismissed")
                continue
            continue

        if kind == "popup" and any(w in joined for w in _ocr.POPUP_WORDS):
            # 「欢迎回来」「村庄被袭击」这类：文案对得上才点「确定」
            # （和 enter_village 同一条红线：绝不盲点确定，兜底只碰右上角的 ✕）
            if pops >= MAX_POPUPS or len(clicks) >= MAX_CLICKS:
                out["error"] = (f"popup_loop（关了 {pops} 个弹窗还没进村，"
                                f"最后画面 {last_kind}）")
                break
            b = _ocr.find_btn(_ocr.ocr_all(img), ("确定", "好的", "继续"))
            if b:
                log(f"  关欢迎弹窗 {b['t']!r} @({b['x']},{b['y']})")
                shell().tap(b["x"], b["y"], wait=1.5)
                clicks.append([b["x"], b["y"]])
                pops += 1
                out["steps"].append("popup_closed(welcome)")
                continue

        # 兜底：认不出形状、又不是村庄，就让阶梯试一次（只许点关闭键/主按钮）
        # （全屏活动页背景很亮时 modal_shade 不成立，只有这条能认出来）
        if (kind in ("ad", "popup", "unknown", "panel") and promo_tries < 8
                and len(clicks) < MAX_CLICKS and (not promo_tried or corner_tapped)):
            promo_tried = True
            promo_tries += 1
            try:
                # 进村阶段不许 BACK：游戏可能还在加载，BACK 会把它退到桌面。
                # 清不干净就把画面交回循环继续判（下一轮也许就是村庄了）
                # 进村阶段只许点关闭键：主按钮那一级留给下面的 popup 分支（要认文案），
                # 免得在加载画面上把进度条之类当成「确定」
                blk0 = clear_blocker(img, tries=2, note="cold_promo",
                                     allow=(("close_x", "primary_btn") if corner_tapped
                                            else ("close_x",)), evidence=False)
                after = blk0.get("img")
                if blk0.get("steps"):
                    out["steps"].extend("cold:" + s_ for s_ in blk0["steps"])
            except Exception:
                after = None
            if after is not None and _frame_diff(img, after) > 3.0:
                out["steps"].append("popup_closed(promo)")
                log("  关掉全屏弹层（阶梯：关闭键/主按钮），画面已变")
                continue

        # 开宝箱 / 奖励结算这类整屏页：没 ✕、没主按钮、没空地，BACK 也无效（不在返回栈里）。
        # 12-05 14:03 那轮就在「兵种大狂欢」开箱页上卡了 120s，village_timeout 整轮作废。
        # 两种出口都试：
        #   ① 右下角那颗「跳过」（点了弹「仍要跳过吗？」→ 框里绿色「是」= primary_btn）；
        #      那颗字太淡，OCR 认不出来（全图只认出「点击！」「普通」「3」），只能按位置试。
        #   ② 箱子上写着「点击！」，就连点画面正中——实测要 4 下左右才把箱子敲开，
        #      中途键位会变但箱子不动，所以不能因为「画面没变」就收手。
        h_, w_ = img.shape[:2]
        # 整屏页中间那颗大块主按钮（领奖励的「继续」、确认框的「是」）：直接点。
        # 这类页的主按钮常常直接贴在地板上、底下没有浅色卡片，普通判据认不出来，
        # 所以用 loose（只要求胶囊够大、落在画面中间）。
        if kind in ("ad", "popup", "unknown", "panel") and len(clicks) < MAX_CLICKS:
            b1 = primary_button(img, loose=True)
            if b1:
                log(f"  整屏页中间有大块主按钮（{b1['kind']}），点它 @({b1['x']},{b1['y']})")
                shell().tap(b1["x"], b1["y"], wait=1.5)
                clicks.append([b1["x"], b1["y"]])
                out["steps"].append("tap_primary")
                pops += 1
                center_taps = 0     # 换了一页，重新给「点击！」的连点额度
                continue

        if (kind in ("ad", "popup", "unknown", "panel") and corner_taps < 2
                and len(clicks) < MAX_CLICKS):
            corner_taps += 1
            corner_tapped = True
            log(f"  整屏页认不出关闭键，试右下角「跳过」那一带（第 {corner_taps} 下）")
            shell().tap(int(w_ * 0.92), int(h_ * 0.93), wait=1.4)
            clicks.append([int(w_ * 0.92), int(h_ * 0.93)])
            out["steps"].append("tap_corner")
            after = grab()
            if _frame_diff(img, after) < 3.0:
                log("    画面没变，这块不是「跳过」，试下一招")
                corner_taps = 2
            continue

        if (kind in ("ad", "popup", "unknown", "panel") and center_taps < 8
                and len(clicks) < MAX_CLICKS):
            center_taps += 1
            log(f"  整屏页连点画面正中（「点击！」类，第 {center_taps} 下）")
            shell().tap(w_ // 2, int(h_ * 0.52), wait=1.5)
            clicks.append([w_ // 2, int(h_ * 0.52)])
            out["steps"].append("tap_center")
            continue

        if kind == "village":
            time.sleep(0.8)                  # 进村那一两秒数字还在滚动，稳一下
            img2 = grab()
            kind2, _ = village_probe(img2)
            blk2 = _ocr.blocker(img2, ignore=("bubble",) if bubble_tried else ())
            if kind2 == "village" and blk2 is None:
                out["ok"] = True
                out["via"] = "village"
                out["steps"].append("village")
                img = img2
                # 镜头拉远再往下走：游戏冷启动不再回全村视角，不捏这一下，
                # 后面的锚点标定和采集点全部按错误尺度算，整轮白跑。
                try:
                    z_n, z_ok = zoom_out()
                    out["steps"].append(f"zoom_out:{z_n}{'' if z_ok else '?'}")
                    if z_n:
                        time.sleep(0.4)
                        # 不能写 `grab() or img`：grab() 返回 numpy 数组，`or` 会去求数组真值，
                        # 多于一个元素就抛 ValueError（每轮都会报一条假的 zoom_out_err）。
                        _im = grab()
                        if _im is not None:
                            img = _im
                except Exception as e:
                    out["steps"].append(f"zoom_out_err:{type(e).__name__}")
                break
            img = img2
            continue

        if time.time() >= deadline - 4:
            break
        time.sleep(2.0)

    out["taps"] = clicks
    out["last_kind"] = last_kind
    if not out["ok"] and not out["error"]:
        out["error"] = (f"village_timeout（{wait:.0f}s 内没进村，最后画面 {last_kind}，"
                        f"点过 {_clicks_str(clicks)}）")
    if not out["ok"]:
        # 留证据：失败这一帧存下来，下次出问题能对着图复盘（以前只有 meta.json，
        # 一张图都没有，只能靠猜）
        out["fail_screen"] = dict(kind=last_kind, taps=[list(c) for c in clicks],
                                  steps=list(out["steps"]))
        if fail_path:
            try:
                if img is not None:
                    os.makedirs(os.path.dirname(fail_path) or ".", exist_ok=True)
                    cv2.imwrite(fail_path, img)
                    out["fail_screen"]["path"] = os.path.basename(fail_path)
                    out["fail_screen"]["bright"] = round(
                        float(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).mean()), 1)
            except Exception as e:
                out["fail_screen"]["error"] = f"{type(e).__name__}: {e}"
    out["waited"] = round(time.time() - t0, 1)
    log(f"  冷启动 {'成功' if out['ok'] else '失败'} {out['waited']}s via={out['via']} "
        f"steps={'/'.join(out['steps'])} err={out['error']}")
    return out


def start_round(cold=True, wait=None, fail_path=None, auto_relogin_qq=False):
    """一轮开头的统一入口（取代老的 ensure_ready + enter_village 两步）。

    fail_path：进村失败时把最后一帧存到这里（调用方给 history/<id>/fail.jpg）。
    auto_relogin_qq：为 True 时，遇到登录页自动走本机 QQ 一键登录与授权续期（每轮最多 1 次）。
    """
    out = cold_start(wait=wait, launch=True, fail_path=fail_path,
                     auto_relogin_qq=auto_relogin_qq)
    if not out["ok"] and out.get("mode") == "cold" and not cold:
        out["error"] = out["error"] or "game_not_running"
    if out["ok"] and out.get("mode") == "cold":
        # 新进程 = 老地址一定失效。主动标记失效（保留 seed）比等 read_all 撞一遍快。
        invalidate("cold_start")
    return out


def close_game(timeout=12):
    """杀掉游戏，回读 pidof 确认真的退了。返回 dict(ok, pid, sec, out)。

    force-stop 必须走 shell 用户（_shx）：root 域里调 am 会 Failed transaction，
    看上去执行了实际什么也没做（实测游戏一直活着）。
    """
    t0 = time.time()
    out_s = _shx(f"am force-stop {PKG}", timeout=25)
    time.sleep(1.0)
    pid = pid_of()
    while pid and time.time() - t0 < timeout:
        time.sleep(1.0)
        pid = pid_of()
    out = dict(ok=not pid, pid=pid, sec=round(time.time() - t0, 1), out=out_s[:120])
    log(f"  关掉游戏 {'✓' if out['ok'] else '✗'}（{out['sec']}s，pid={pid}）")
    return out


def sleep_screen(tries=2):
    """锁屏：KEYCODE_SLEEP 之后读 dumpsys 确认 mWakefulness=Asleep。

    为什么要回读：stayon/svc power stayon true 这类设置会让「息屏」静默失效，
    不读一遍 dumpsys 就不知道屏幕其实还亮着（那就是白烧一晚上屏幕）。
    KEYCODE_SLEEP 不生效时用电源键 26 兜底。
    """
    t0 = time.time()
    st = power_state()
    for i in range(max(1, tries)):
        key = "KEYCODE_SLEEP" if i == 0 else "26"
        _shx(f"input keyevent {key}", timeout=15)
        time.sleep(1.4)
        st = power_state()
        if st["asleep"]:
            break
    ok = bool(st["asleep"])
    out = dict(ok=ok, wakefulness=st["wakefulness"], display=st["display"],
               sec=round(time.time() - t0, 1))
    log(f"  锁屏 {'✓' if ok else '✗'}（{out['wakefulness']} / Display {out['display']}）")
    return out


def shutdown(do_close=True, do_lock=True):
    """一轮干完之后的收尾：杀游戏 + 锁屏。任何一步失败都不抛异常，只写日志。

    调用时机很关键：必须在 meta.json 落盘之后（否则先杀游戏会导致截图/后读拿不到）。
    """
    out = dict(close=None, lock=None, ok=True)
    if do_close:
        try:
            out["close"] = close_game()
        except Exception as e:
            out["close"] = dict(ok=False, error=f"{type(e).__name__}: {e}")
        out["ok"] = out["ok"] and bool(out["close"].get("ok"))
    if do_lock:
        try:
            out["lock"] = sleep_screen()
        except Exception as e:
            out["lock"] = dict(ok=False, error=f"{type(e).__name__}: {e}")
        out["ok"] = out["ok"] and bool(out["lock"].get("ok"))
    return out


def screencap(path):
    """截一屏到本地（PNG）。失败返回 None。"""
    try:
        with open(path, "wb") as f:
            r = _adb(["exec-out", "screencap", "-p"], timeout=30, stdout=f,
                     capture_output=False)
        if getattr(r, "returncode", 0) != 0:
            return None
    except Exception:
        return None
    return path if os.path.exists(path) and os.path.getsize(path) > 0 else None


# ---------------------------------------------------------------- 状态文件
def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, STATE)


def load_calib():
    try:
        with open(CALIB) as f:
            return json.load(f)
    except Exception:
        return None


def save_calib(t):
    tmp = CALIB + ".tmp"
    with open(tmp, "w") as f:
        json.dump(t, f, indent=1)
    os.replace(tmp, CALIB)


def load_trusted():
    """最近一次可信位姿（只在判为可信时写，不会被低命中的结果污染）。"""
    try:
        with open(CALIB_TRUSTED) as f:
            return json.load(f)
    except Exception:
        return None


def save_trusted(t):
    tmp = CALIB_TRUSTED + ".tmp"
    with open(tmp, "w") as f:
        json.dump(t, f, indent=1)
    os.replace(tmp, CALIB_TRUSTED)


def load_collectors():
    with open(COLLECTORS) as f:
        return json.load(f)


# ---------------------------------------------------------------- 读数
def sane(a):
    """读数像不像一个真实资源结构（按 TH15 的仓库上限给一倍余量）。

    以前四个字段全放到 2 亿，等于不设防：实测一个假地址读出 gems=17,664（实际 349）、
    dark=8,750,336（暗黑上限 30 万，差 30 倍），因为 sane 放它过去，整轮升级点位全乱、
    研究 8 次全失败（2026-11-25 01:53 那轮，地址 0x6f00e5c128）。
    暗黑是最硬的判据：它上限最低、正常值最小，假结构基本过不了。
    """
    if not a:
        return False
    if not all(0 <= a[k] <= 30_000_000 for k in ("gems", "gold", "elixir")):
        return False
    if not 0 <= a["dark"] <= 600_000:
        return False
    if a["gold"] == 0 and a["elixir"] == 0:
        return False
    if a["gems"] > 100_000:
        return False
    # 0xFFFF 指纹：宝石和暗黑恰好都是 65535，是「读到了别的结构的填充值」的硬证据。
    # 2026-12-12 05:03 那轮画面全没读到、只拿上一轮 ±50% 宽窗定位，搜到 0x7c14e23f34，
    # 读出 g=1,507,359 e=2,097,153 d=65,535，sane 放它过去，接着两轮（05:00 / 09:00）
    # 全部资源判定 Δ=0、升级全部「没扣钱」作废。翻 559 条历史读数，只有这 2 轮 6 条出现
    # 65535，真值从没有过 ⇒ 这个指纹干净。
    if a["gems"] == 0xFFFF or a["dark"] == 0xFFFF:
        return False
    return True


def read_all(retries=1, allow_locate=True):
    """返回 {gems, gold, elixir, dark} 或 None。地址失效自动重定位。"""
    st = load_state()
    if not st.get("gold"):
        if not allow_locate:
            return None
        if not relocate():
            return None
        st = load_state()
    for i in range(retries + 1):
        s = shell()
        if not s.pid:
            try:
                s.pid = find_pid()
            except RuntimeError:
                return None
        if st.get("pid") and st["pid"] != s.pid:
            # 进程换了 = 地址一定失效，别拿旧地址瞎读（读到的可能是别人的数据）
            log(f"进程变了 {st['pid']} → {s.pid}，重新定位地址")
            if not allow_locate or not relocate():
                return None
            st = load_state()
            allow_locate = False
        base = st.get("gems_addr") or (st["gold"] - 4)
        nums = s.read_words(base, 4)
        if nums and len(nums) >= 4:
            v = dict(gems=nums[0], gold=nums[1], elixir=nums[2], dark=nums[3])
            if sane(v):
                return v
        if i < retries:
            time.sleep(0.2)
    if allow_locate and relocate():
        return read_all(retries=0, allow_locate=False)
    return None


def read_res(img=None):
    """读三项资源。img 参数只为和 OCR 后端保持函数签名一致（内存模式不看画面）。"""
    a = read_all()
    if not a:
        return {"gold": None, "elixir": None, "dark": None}
    return {"gold": a["gold"], "elixir": a["elixir"], "dark": a["dark"]}


def read_res_vote(n=3):
    """内存读数本身逐位精确，不需要投票：读一次，不合法就重试，最多 n 次。"""
    out = {"gold": None, "elixir": None, "dark": None}
    for _ in range(max(1, n)):
        a = read_all()
        if a:
            out = {"gold": a["gold"], "elixir": a["elixir"], "dark": a["dark"]}
            remember_sample(out)          # 顺手把种子刷成最新读数
            break
        time.sleep(0.2)
    log(f"内存读数 {out}（来源 mem）")
    return out


def read_res_until(n=3, tries=4, gap=1.2):
    best = {"gold": None, "elixir": None, "dark": None}
    for _ in range(max(1, tries)):
        r = read_res_vote(n)
        for k in best:
            if best[k] is None and r.get(k) is not None:
                best[k] = r[k]
        if best["gold"] is not None and best["elixir"] is not None:
            break
        time.sleep(gap)
    return best


def read_res_stable(prev=None, tag="_res", tries=3):
    """和 prev 比骤降 >20% 就再读几帧取最大 —— 内存读数不该骤降，骤降说明读到了脏地址。"""
    best = read_res_vote(2)
    if not prev:
        return best
    for _ in range(tries):
        bad = [k for k in best if prev.get(k) and
               (best[k] is None or best[k] < prev[k] * 0.8)]
        if not bad:
            break
        alt = read_res_vote(1)
        for k in bad:
            if alt.get(k) and (best[k] is None or alt[k] > best[k]):
                best[k] = alt[k]
        time.sleep(0.3)
    return best


def read_workers(img=None):
    """空闲/总工人在内存里还没定位（这是 UI 文本，不在资源结构里），降级走 OCR。"""
    if img is None:
        img = grab()
    a, b = _ocr_read_workers(img)
    log(f"工人数 {a}/{b}（来源 ocr，内存未定位）")
    return a, b


def read_star(img=None):
    """胜利之星是左下角五颗星的亮/暗，内存里也没定位，降级走 OCR 的图像判据。"""
    if img is None:
        img = grab()
    n = _ocr_read_star(img)
    log(f"胜利之星 {n}/5（来源 ocr，内存未定位）")
    return n


# ---------------------------------------------------------------- 抓帧
_ocr_grab = _ocr.grab          # 原来的抓帧：minicap 流，挂了它自己退 screencap


def grab(tag=None):
    """取一帧：minicap → screencap 兜底，两条都不行返回 None。

    minicap 偶尔起不来（上一次的守护进程没退干净、投影尺寸变了……），
    `coc_patrol2.grab()` 在这种情况下会直接抛异常。内存模式下把这一层接过来，
    面板守卫/调试截图用同一份画面，抓帧出一点毛病也不会把整轮带崩。
    """
    try:
        img = _ocr_grab(tag)
    except Exception as e:
        log(f"  minicap 抓帧失败，退 screencap：{type(e).__name__}: {e}")
        img = None
    if img is not None and getattr(img, "size", 0):
        return img
    p = f"/tmp/{tag or '_cur'}.png"
    try:
        with open(p, "wb") as f:
            _adb(["exec-out", "screencap", "-p"], timeout=30, stdout=f,
                 capture_output=False)
        img = cv2.imread(p)
    except Exception:
        return None
    return img if img is not None and img.size else None


# 内存模式下 coc_patrol2 内部（面板守卫、气泡检测、调试截图）也用这个抓帧函数
_ocr.grab = grab


def _sh(cmd, timeout=25):
    """接替 coc_patrol2.sh：它把 serial 写死进命令行（["adb", "-s", SERIAL, ...]）。

    SERIAL 为空（ANDROID_SERIAL 没设、只有一台设备）时会退化成 `adb -s '' shell ...`，
    adb 直接回 "error: device '' not found"，rc=1 但**不抛异常**。后果是面板守卫、
    点空地关面板、进村流程里的所有点击都静默失效（读数正常、点了没反应，最难查）。
    这里改成：有 serial 就带，没有就不带，交给 adb 自己挑唯一的设备。
    """
    return _adb(["shell", cmd], timeout=timeout)


_ocr.sh = _sh
sh = _sh          # 本模块自己的 sh 也换成带守卫的版本（coc_patrol_run 从这儿 import）


# ---------------------------------------------------------------- 重定位
def maps_raw(pid):
    """解析 /proc/<pid>/maps → [{start,end,size,perm,off,name}]（不过滤，按起始地址排序）。

    重定位和建筑池定位都要用同一份映射表，所以解析只在这里做一次。
    """
    out = []
    code = shell().run(f"cat /proc/{pid}/maps", timeout=20)
    for line in code.splitlines():
        m = re.match(r"([0-9a-f]+)-([0-9a-f]+)\s+(\S\S\S\S)\s+([0-9a-f]+)\s+\S+\s+\d+\s*(.*)",
                     line)
        if not m:
            continue
        start, end = int(m.group(1), 16), int(m.group(2), 16)
        out.append({"start": start, "end": end, "size": end - start,
                    "perm": m.group(3), "off": int(m.group(4), 16),
                    "name": m.group(5).strip()})
    out.sort(key=lambda r: r["start"])
    return out


def _segments(pid, min_mb=4):
    """重定位专用：只留「资源结构可能出现」的大块 rw-p 段，按大小降序。"""
    out = []
    for r in maps_raw(pid):
        if r["perm"] != "rw-p":
            continue
        name = r["name"]
        if not (name == "" or "libc_malloc" in name):
            continue
        if any(k in name for k in SKIP_NAME):
            continue
        if r["size"] < min_mb << 20:
            continue
        out.append(dict(start=r["start"], end=r["end"], size=r["size"], name=name))
    out.sort(key=lambda r: -r["size"])
    return out


def _pull_block(pid, addr, size, timeout=None):
    """读一段内存到本地。<关键> 必须带手机端 timeout，否则未映射页会把 adb 通道堵死。

    timeout 给了就把两条 adb 调用各自压到剩余时间以内：单块读卡住时最多拖掉
    几十秒，不会把整轮定位的预算吃光（实测 dd 碰到坏页会把整块拖到超时）。

    临时文件名带本进程 pid：两个进程同时扫内存时（手动跑 + cron 撞车），共用
    /data/local/tmp/_cocscan.bin 会让双方都 pull 到别人写了一半的块，候选全变成垃圾。
    """
    size = (size // PAGE) * PAGE or PAGE
    skip, cnt = addr // PAGE, size // PAGE
    tag = os.getpid()
    remote = f"/data/local/tmp/_cocscan_{tag}.bin"
    local = f"/tmp/_cocscan_{tag}.bin"
    sh_t = 25 if timeout is None else max(4, min(25, int(timeout)))
    pull_t = 60 if timeout is None else max(4, min(60, int(timeout)))
    cmd = (f"timeout {DD_TIMEOUT} dd if=/proc/{pid}/mem of={remote} bs={PAGE} "
           f"skip={skip} count={cnt} 2>/dev/null; chmod 666 {remote}")
    try:
        _adb(["shell", f"su -c {cmd!r}"], timeout=sh_t)
    except subprocess.TimeoutExpired:
        return b""
    try:
        r = _adb(["pull", remote, local], timeout=pull_t)
    except subprocess.TimeoutExpired:
        return b""
    if r.returncode != 0:
        return b""
    try:
        with open(local, "rb") as f:
            return f.read()
    except OSError:
        return b""


def _u32(d):
    n = len(d) // 4
    return np.frombuffer(d[:n * 4], dtype="<u4").astype(np.int64)


def _find_exact(d, vals):
    pat = np.array(vals, dtype=np.uint32).tobytes()
    out, i = [], d.find(pat)
    while i >= 0:
        out.append(i)
        i = d.find(pat, i + 1)
    return out


def _find_near(d, spec):
    """按「每项一个窗口」找候选：spec = [(参考值, 相对窗口) x 3]，参考值为 None 表示不约束。

    画面读到的值用 0.1% 的窗口（读数只有几秒旧，资源值不会漂），上一轮存下的值
    用 2%（中间可能被收取或升级改过）。窗口收紧是必要的：实测 2% 的宽窗口会把
    「elixir 比上限还高」的假结构放进来。
    """
    a = _u32(d)
    if len(a) < 8:
        return []
    lo, hi = [], []
    for v, tol in spec:
        if not v:
            lo.append(0)
            hi.append(200_000_000)
            continue
        w = max(2000, int(v * tol))
        lo.append(max(0, v - w))
        hi.append(v + w)
    c = ((a[0:-3] >= lo[0]) & (a[0:-3] <= hi[0])
         & (a[1:-2] >= lo[1]) & (a[1:-2] <= hi[1])
         & (a[2:-1] >= lo[2]) & (a[2:-1] <= hi[2]))
    return [int(i) * 4 for i in np.nonzero(c)[0]]


def _find_shape(d):
    """结构搜索：gems 很小、gold/elixir/dark 互不相等、dark 后两个 word 相等。

    约束刻意收紧，否则数据表（1000/3600 这类）会成片命中。
    """
    a = _u32(d)
    if len(a) < 16:
        return []
    n = len(a)
    m = n - 5
    gems, gold, elix = a[0:m], a[1:m + 1], a[2:m + 2]
    dark, t1, t2 = a[3:m + 3], a[4:m + 4], a[5:m + 5]
    c = ((gems <= 100_000)
         & (gold >= 10_000) & (gold <= 200_000_000)
         & (elix >= 10_000) & (elix <= 200_000_000)
         & (dark <= 20_000_000)
         & (gold != elix) & (elix != dark) & (gold != dark)
         & (t1 == t2) & (t1 >= 100) & (t1 <= 2_000_000)
         & (t1 != elix) & (t1 != dark)
         & ((gold % 100 != 0) | (elix % 100 != 0)))
    return [(int(i) + 1) * 4 for i in np.nonzero(c)[0]]   # 指向 gold


def _verify(pid, addr):
    """读 6 个 word（gems,gold,elixir,dark,tail1,tail2）确认候选地址。"""
    nums = shell().read_words(addr - 4, 6)
    if not nums or len(nums) < 6:
        return None
    return dict(gems=nums[0], gold=nums[1], elixir=nums[2], dark=nums[3],
                tail1=nums[4], tail2=nums[5])


def _score(v, spec):
    """结构分（6）+ 每项对得上 +3 + elixir 完全相等 +2。满分 17。"""
    s = 0
    if 0 <= v["gems"] < 100_000:
        s += 2
    if 10_000 <= v["gold"] <= 200_000_000 and 10_000 <= v["elixir"] <= 200_000_000:
        s += 2
    if v["tail1"] == v["tail2"] and 100 <= v["tail1"] <= 2_000_000:
        s += 2
    for k, (ref, tol) in zip(("gold", "elixir", "dark"), spec):
        if ref and abs(v[k] - ref) <= max(2000, int(ref * tol)):
            s += 3
    if spec[1][0] and v["elixir"] == spec[1][0]:
        s += 2
    return s


def hud_seed():
    """画面 OCR 的读数。哪一项读不出来就留 None（那一项宁可用上一轮的值）。

    单帧 OCR 会把前导位丢掉：实测 12-04 05:00 那轮，gold 真值约 100 万，
    read_res 把开头那个 “1” 漏掉了（token 量化后 x 间距断开），拼成 8816。
    这个数正好落在 RES_RANGE 里，于是被当成真值去定 0.5% 的窗口，
    _hud_agree 又对 gold 一票否决 —— 所有正确候选全被否，重定位烧完 300s 失败。
    相隔 1s 连拍三帧投票：真的值不会变，丢位的帧是少数，多数票能纠回来。
    """
    rows = None
    for _ in range(2):
        try:
            rows = [read_res_ocr_board() for _ in range(3)]
        except Exception:
            rows = None
        got = [r for r in (rows or []) if r]
        if got:
            break
        time.sleep(1.0)
    got = [r for r in (rows or []) if r]
    if not got:
        return None
    out = []
    for k in ("gold", "elixir", "dark"):
        vals = [r.get(k) for r in got
                if isinstance(r.get(k), int) and r.get(k) > 0]
        out.append(Counter(vals).most_common(1)[0][0] if vals else None)
    return tuple(out) if any(out) else None


def read_res_ocr_board():
    img = grab()
    if img is None:
        return None
    return _ocr.read_res(img)


def _seed_sane(seed):
    """上一轮读数能不能当种子用。

    地址一旦读错，存下来的「上一轮读数」就是垃圾（实测见过 393222 / 458759 / 458758
    这种 elixir 和 dark 差 1 的值），拿垃圾当种子去精确搜索只会越搜越偏 ——
    所以先按常识过一遍：金币有下限、圣水和暗黑不可能几乎相等、数量级要像资源。
    """
    if not seed or len(seed) < 3:
        return False
    g, e, k = seed[0], seed[1], seed[2]
    for x in (g, e, k):
        if not isinstance(x, (int, float)) or x < 0:
            return False
    if g < 1_000:                        # 这个号的金币是七位数，小于 1000 只能是垃圾
        return False
    if e > 30_000_000 or k > 600_000:
        return False                 # 暗黑上限按 TH15 的 30 万给一倍余量
    if e and k and abs(e - k) <= max(2_000, int(e * 0.01)):
        return False                     # 圣水和暗黑几乎相等：典型垃圾结构
    if k == 0xFFFF:
        return False                     # 暗黑恰好 0xFFFF：填充值指纹，见 sane()
    return True


def _confirm(pid, addr, tries=2, gap=1.2):
    """定位成功后再读两遍交叉验证：值必须稳定（每秒自然增长几个，1% 窗口够宽）。

    两次差得离谱说明地址其实不对（比如落在别的结构上），那就别写进 state。
    """
    prev = None
    for i in range(tries):
        nums = shell().read_words(addr - 4, 4)
        if not nums or len(nums) < 4:
            return None
        v = dict(gems=nums[0], gold=nums[1], elixir=nums[2], dark=nums[3])
        if not sane(v):
            return None
        if prev is not None:
            for k in ("gold", "elixir", "dark"):
                if abs(v[k] - prev[k]) > max(2_000, int(prev[k] * 0.01)):
                    return None
        prev = v
        if i + 1 < tries:
            time.sleep(gap)
    return prev


def _seed_spec(hud, sample, wide_fallback=False):
    """拼出搜索窗口：画面读到的用 0.5%，只有上一轮存下的用 2%，都没有就不约束。

    wide_fallback：画面缺这一项时，上一轮的数用 ±50% 而不是 2%。
    上一轮的数可能是十几个小时前的：挂机产出、自己花的钱都会让它大幅漂移。
    12-04 19:00 那轮就是这样挂的：画面 gold 没读出来，用上一轮的 557,330 ±2%
    （±11k），实际已经是 525,313（低 6%），真正的地址根本不在搜索窗口里，
    扫完 965MB 空手而归，整轮 348s 作废（fail.jpg 上写着 525,313）。
    宽窗只用在「画面缺项」的那一份 spec 上；纯上一轮那份还保持 2%。

    暗黑那项额外放宽：它只有五六位，OCR 会整位读错（实测真值 77,396 读成 177,396，
    差整整 100,000），而 gold/elixir 都是七位数、认得准。暗黑一旦被读错，exact3 和
    near 全部落空，整轮 300s 定位烧完还失败（2026-11-25 01:47 那轮就是这样挂的）。
    所以它跟上一轮差得离谱时干脆不拿来当锚，位置只靠 gold+elixir 定。
    """
    spec = []
    for i in range(3):
        ref, tol = (None, None)
        if hud and hud[i]:
            ref, tol = hud[i], 0.005
        elif sample and sample[i]:
            ref, tol = sample[i], (0.5 if wide_fallback else 0.02)
        if i == 2 and ref and sample and sample[i]:
            if abs(ref - sample[i]) > max(5000, int(sample[i] * 0.25)):
                ref, tol = None, None
        # 画面读到的 gold/elixir 只有上一轮的两成以下：可能是 OCR 丢了前导位，更可能是真的
        # 花了钱（用户手动升级就会这样）。以画面为准，不改用上一轮的数。
        # 2026-12-21 01:18 的教训：用户刚手动花掉一千万金币，画面 505,872 被当成丢位、换成
        # 上一轮的 1050 万 ±35% 去搜，搜到一个假结构（8,388,736 / 344,064 / 4），连错 5 轮。
        # 真丢了前导位（100 万读成 8816）也不怕：真地址还能靠「上一轮的数 ±50%」那条搜索
        # 窗口找到（见 relocate），收不收由 _screen_veto 拿画面的另外两项来判。
        if i in (0, 1) and ref and sample and sample[i] and ref < sample[i] * 0.2:
            log(f"  画面 {('gold', 'elixir')[i]} {ref} 远低于上一轮 {sample[i]}：以画面为准"
                f"（手动花了钱，或 OCR 丢了前导位）")
        # 金币/圣水是七位数、平时认得准，但也会整位多读一个 1：实测 11-26 15:58 那轮，
        # 真值 elixir 6,396,886 被读成 16,396,886，而 _hud_agree 对 gold/elixir 是
        # 「有参考就必须全中」的死条件——一个错锚把所有正确候选全否决，重定位白烧 300s。
        # 仓库容量就那么点，一轮不可能涨过 50%（再加 2M 绝对兜底），画面比上一轮高出这么多
        # 就是 OCR 读错。只管「高出去」这一边：画面比上一轮低很多是花了钱（2026-12-21 01:18
        # 用户手动花了 1000 万金币），这时候画面的数才是真的，不能丢。
        if i in (0, 1) and ref and sample and sample[i]:
            if ref - sample[i] > max(2000000, int(sample[i] * 0.5)):
                ref, tol = None, None
        spec.append((ref, tol))
    return spec


def _hud_agree(v, spec, min_keys=2):
    """候选值必须和参考读数对得上：对得上的项 >= min_keys。

    gold / elixir 是七位数，OCR 认得准，超窗就一票否决；
    dark 只有五六位、会整位读错，超窗只算「没对上」，不否决——否则 g/e 两项全中
    也会被一个读错的暗黑判死，整轮定位空转 300s（2026-11-25 01:47 实录）。
    """
    hit, strong, strong_ref = 0, 0, 0
    for k, (ref, tol) in zip(("gold", "elixir", "dark"), spec):
        if not ref:
            continue
        # 「一票否决」只给画面刚读到的紧窗口（0.5%）。宽窗（上一轮的数、丢位修复）
        # 算一个「对上」，但对不上也不否决：它不是当下的真值，不该拿去判死正确候选。
        tight = bool(tol) and tol <= 0.01
        if k in ("gold", "elixir") and tight:
            strong_ref += 1
        if abs(v[k] - ref) > max(2000, int(ref * tol)):
            if k in ("gold", "elixir") and tight:
                return False
            continue
        hit += 1
        if k in ("gold", "elixir") and tight:
            strong += 1
    if strong_ref and strong < strong_ref:
        return False             # gold/elixir 有一个参考值就必须全中，不能拿暗黑凑数
    return hit >= min_keys


def _checks_of(spec_check):
    """spec_check 允许是「单个 spec」或「一组 spec」，统一成 list[spec]。

    单个 spec 形如 [(值, 窗口) x3]；一组 spec 形如 [spec, spec]。
    """
    if not spec_check:
        return [[]]
    first = spec_check[0]
    if isinstance(first, (list, tuple)) and first and isinstance(first[0], (list, tuple)):
        return [list(c) for c in spec_check]
    return [list(spec_check)]


def _item_ok(k, x, r):
    """内存里这一项和画面读数算不算对得上。

    资源在定位这几十秒里只涨不跌，所以下界卡得很紧（金币/圣水比画面低 1000 以上就不认，
    暗黑低 300）；上界留出定位这段时间的挂机产出（暗黑涨得慢，只留 800 或 1%）。
    """
    if k == "dark":
        return (r - 300) <= x <= (r + max(800, int(r * 0.01)))
    return (r - 1000) <= x <= (r + max(8000, int(r * 0.0015)))


def _ocr_like(k, x, r):
    """画面读数 r 和内存值 x 是不是同一个数的不同读法（OCR 读错了一两位）。

    暗黑常多/少一位（29,316 → 293,161），金币/圣水会丢掉或多出最前面一两位
    （10,604,862 → 604,862；6,396,886 → 16,396,886）。只认这两种：改一个字符，或者
    短的那串是长的那串的尾巴、只差一两位。别的差法都算真对不上。
    """
    a, b = str(int(x)), str(int(r))
    if a == b:
        return True
    if len(a) > len(b):
        a, b = b, a
    if len(b) - len(a) > 2:
        return False
    if b.endswith(a):
        return True
    if len(a) == len(b):
        return sum(1 for p, q in zip(a, b) if p != q) == 1
    for i in range(len(b)):                 # 长的那串去掉任意一位 = 短的那串
        if b[:i] + b[i + 1:] == a:
            return True
    return False


def _screen_veto(v, hud):
    """候选和画面刚读到的数「一项都对不上」才否掉——不管它多像上一轮的读数。

    为什么要有这一刀：验收原来「画面那组、上一轮那组任一命中就收」，而上一轮的读数
    一旦是垃圾，假结构每轮都能靠它原样通过，还会把和它不一样的画面读数当成 OCR 读错
    （2026-12-21 连错 5 轮：g=8,388,736 e=344,064 d=4）。画面刚读的数是当下唯一的硬证据。

    为什么只否「一项都对不上」：画面读数自己也会错。2026-12-23 两轮定位，画面把
    10,604,862 读成 604,862、29,316 读成 293,161，真地址被「差两项就否」挡掉，烧满
    300s 失败。所以每一项先按 _ocr_like 容一位错，只要还有一项对得上就不否；收不收
    再由后面的窗口 + 结构分决定（上一轮那组窗口要过这刀才用得上，垃圾种子靠「一项都
    对不上」被挡在外面）。
    """
    if not hud:
        return None
    miss = [k for k, r in zip(("gold", "elixir", "dark"), hud)
            if r and not (_item_ok(k, v[k], r) or _ocr_like(k, v[k], r))]
    read = [1 for r in hud if r]
    if read and len(miss) == len(read):
        return "一项都对不上（%s）" % "、".join(miss)
    return None


def _struct(v):
    """结构分那一半（见 _score）：宝石数在正常范围、金币圣水在正常范围、两个尾巴相等。满分 6。"""
    return ((2 if 0 <= v["gems"] < 100_000 else 0)
            + (2 if 10_000 <= v["gold"] <= 200_000_000 and 10_000 <= v["elixir"] <= 200_000_000 else 0)
            + (2 if v["tail1"] == v["tail2"] and 100 <= v["tail1"] <= 2_000_000 else 0))


def _tight_hits(v, hud):
    """画面读到的项里，候选对得上的项数。"""
    if not hud:
        return 0
    return sum(1 for k, r in zip(("gold", "elixir", "dark"), hud) if r and _item_ok(k, v[k], r))


def _accept(v, hud, checks):
    """收不收这个候选。返回 (收不收, 没收的原因, 最高的分, 画面紧对几项)。

    两条路，都得先过 _screen_veto（和画面至少对上一项）：
      1. 有一组窗口对得上（_hud_agree）且总分 ≥ 9——原来的验收，没动。
      2. 画面读到的项里两项紧对（_tight_hits），且结构分满分——给「画面有一项读错了」
         留的路（12-04 金币读成 8,816、12-21 暗黑多一位、12-23 金币被切掉两位），另外两项
         分毫不差时证据足够。必须结构分满分：光要「两项对得上」的话，按画面搜出来的假候选
         天生就满足（2026-12-22 那版只看两项，等于不设防）。
    """
    veto = _screen_veto(v, hud)
    th = _tight_hits(v, hud)
    best = 0
    if veto:
        return False, "画面读数%s" % veto, best, th
    for chk in checks:
        s1 = _score(v, chk)
        best = max(best, s1)
        if _hud_agree(v, chk) and s1 >= 9:
            return True, None, best, th
    if th >= 2 and _struct(v) == 6:
        return True, None, best, th
    return False, None, best, th


def _scan(pid, specs, spec_check, min_mb=4, deadline=None, hud=None):
    """扫一遍内存，用所有搜索窗口同时匹配（省得每种模式各扫一遍，一次要一两分钟）。

    specs = [(mode, spec)]，列表顺序就是优先级。
    spec_check 是验收用的窗口，可以给一组（list of spec）：候选只要**对得上其中一组**
    就收。为什么要给多组：画面 OCR 偶尔会把某一项读错（实测真值 1,413,829 读成 62,811），
    拿单组窗口验收时所有正确候选都会被那个错值一票否决，整轮定位必然失败；
    再拿上一轮存下的读数做一组备用窗口，就能绕开一次误读。
    deadline（绝对时间戳）到了就停——这是防「一轮无限跑」的第一道闸。
    hud：画面刚读到的三项原始读数（没读过窗口的），给了就先过 _screen_veto 这一刀，
    过不了的不进后面的验收。
    """
    checks = _checks_of(spec_check)
    segs = _segments(pid, min_mb)
    total = sum(x["size"] for x in segs)
    log(f"  重定位 扫 {len(segs)} 段 / {total / 1048576:.0f}MB "
        f"模式 {[m for m, _ in specs]}")
    t0 = time.time()
    if deadline is None:
        deadline = t0 + SCAN_BUDGET
    budget = max(1.0, deadline - t0)
    for seg in segs:
        off = 0
        while off < seg["size"]:
            left = deadline - time.time()
            if left <= 0:
                log(f"  到时限（{budget:.0f}s），停止这一级搜索（扫到 {seg['start']:#x}）")
                return None
            sz = min(BLK, seg["size"] - off)
            d = _pull_block(pid, seg["start"] + off, sz, timeout=left)
            base = seg["start"] + off
            off += sz
            if not d:
                continue
            cands = []
            for mode, spec in specs:
                if mode == "exact3":
                    vals = [v for v, _t in spec]
                    if any(v is None for v in vals):
                        continue
                    hits = _find_exact(d, vals)
                elif mode == "near":
                    hits = _find_near(d, spec)
                else:
                    hits = _find_shape(d)
                for o in hits[:6]:
                    cands.append((base + o, mode))
            for addr, mode in cands:
                v = _verify(pid, addr)
                if not v:
                    continue
                if not sane(v):
                    continue        # gems/dark 不像真资源：假地址，直接丢
                ok, why, sc, th = _accept(v, hud, checks)
                log(f"    候选 {addr:#x} via={mode} score={sc:.0f} 画面紧对={th} "
                    f"g={v['gold']:,} e={v['elixir']:,} d={v['dark']:,}"
                    + ("" if ok else ("（否：%s）" % why if why else "（否）")))

                if ok:
                    v2 = _confirm(pid, addr)
                    if v2 is None:
                        log("      二次读数不稳，判为假地址，继续搜")
                        continue
                    return addr, mode, v2, time.time() - t0
            if time.time() > deadline:
                log(f"  到时限（{budget:.0f}s），停止这一级搜索")
                return None
    return None


def _relocate_plan(hud, sample):
    """这一轮怎么搜、怎么收：返回 (画面窗口, 验收用的几组窗口, 搜索用的几条)。

    搜索和验收分开写在这里，离线回放（tools/relocate_log_replay.py、
    tools/relocate_veto_selftest.py）直接调它，和生产用同一份逻辑。

    搜索用几条窗口同时扫（见 _scan），每条是 [(gold, 容差), (elixir, 容差), (dark, 容差)]：
      raw   画面读到什么就按什么搜，不看上一轮。上一轮的数只在「中间花过钱 / 收过资源」时
            才和画面不一样，但画面才是当下的事实——拿上一轮去改画面的读数，真地址就搜不到
            （12-22 23:47：圣水从 34 万涨到 450 万，被当成「多读一位」扔掉）。
      corr  对照上一轮修过的版本（_seed_spec）：画面某一项和上一轮差得离谱时，那一项不约束，
            另外两项照样把真地址搜出来（12-04 金币 1,088,16x 读成 8,816，那一轮拿 8,816
            当钥匙去搜，搜不到）。
      上一轮读数那组（三项各 2%）：游戏关着的时候资源不会变，所以开轮时真地址的读数就是
            上一轮收尾的读数。中间花过钱这条就搜不到，但它也不出假候选（三个数都要对上）。
    near 只带金币和圣水：暗黑最容易读错（多一位、少一位），带上它反而漏掉真地址。
    """
    raw = [(hud[i], 0.005) if hud and hud[i] else (None, None) for i in range(3)]
    corr = _seed_spec(hud, sample, wide_fallback=True)
    flat = lambda c: [(v, t) for v, t in c]                 # noqa: E731
    checks = [corr]
    if flat(raw) != flat(corr):
        checks.append(raw)
    sample_spec = _seed_spec(None, sample) if sample else None
    if sample_spec and flat(sample_spec) not in [flat(c) for c in checks]:
        checks.append(sample_spec)
    log(f"  窗口：画面 {hud} / 上一轮 {sample} → {flat(corr)}"
        + ("" if len(checks) == 1 else
           "（候选先过画面读数这一刀（容一位读错），再和任一组窗口对上就收）"))

    specs = []

    def add(mode, sp):
        if (mode, sp) not in specs:
            specs.append((mode, sp))

    for sp in (raw, corr):
        vals = [v for v, _t in sp]
        if all(vals):
            add("exact3", sp)
        if vals[0] or vals[1]:
            add("near", [sp[0], sp[1], (None, None)])
        elif any(vals):
            add("near", sp)              # 金币圣水都没读到：拿读到的暗红单独搜
    if sample and tuple(x or 0 for x in (hud or (None, None, None))) != sample:
        add("exact3", [(v, 0.02) for v in sample])
    # 画面某一项远低于上一轮：可能真花了钱，也可能 OCR 把开头读丢了（12-04）。两种都可能，
    # 所以再搜一条「不带这一项」的窗口；收不收仍然由 _accept 判（另外两项紧对 + 结构分满分才收）。
    for i in (0, 1):
        if hud and sample and hud[i] and sample[i] and hud[i] < sample[i] * 0.2:
            s2 = [(None, None) if j == i else (v, t) for j, (v, t) in enumerate(raw)]
            if sum(1 for v, _t in s2 if v) >= 2:      # 只剩一项约束的窗口太宽，不出这条
                add("near", s2)
    return corr, checks, specs


def relocate(budget=None, stage=None):
    """地址失效后重新定位，返回 True/False。成功时写回 coc_state.json。

    搜索窗口按项拼（见 _seed_spec）：
      画面 OCR 读到的项 → 0.1% 窗口（读数只差几秒，资源值不会自己漂）
      只有上一轮存下的项 → 2% 窗口（中间可能被收取/升级改过）
      哪一项都没有 → 不约束那一项，靠另外两项 + 结构分把关
    一次扫描里同时用 exact3 和 near（省时间），逐类搜索（shape）当最后手段，
    而且必须有样本值参与打分 —— 否则结构特征会成片命中数据表。

    时间预算（这是防「一轮无限跑」的主要一处）：
      stage 单级搜索（精确 / 宽窗 / 结构兜底）的时限，默认 LOCATE_STAGE = 180s
      budget 整轮定位的总时限，默认 LOCATE_TOTAL = 300s，到点直接返回 False
    三级搜索一级比一级贵，每级都跑到底实测能烧十分钟以上；到点宁可这一轮不干活，
    也不能把游戏挂着白烧屏幕。
    """
    t0 = time.time()
    global _ADDR_OK, ADDR_EPOCH
    stage = float(stage or LOCATE_STAGE)
    total_budget = float(budget or LOCATE_TOTAL)
    hard_end = t0 + total_budget

    def mark(ok, timed_out=False, why=None, addr=None):
        global LOCATE_INFO
        LOCATE_INFO = dict(ok=bool(ok), sec=round(time.time() - t0, 1),
                           budget_s=total_budget, stage_s=stage,
                           timed_out=bool(timed_out), why=why,
                           addr=(f"{addr:#x}" if addr else None),
                           steps=list(_STEPS))
        return bool(ok)

    def dl():
        return min(time.time() + stage, hard_end)

    def out_of_time(what):
        log(f"  {what}：整轮定位到时限（{total_budget:.0f}s），放弃这一轮")

    _STEPS.clear()
    try:
        pid = find_pid()
    except RuntimeError as e:
        log(f"重定位失败：{e}")
        return mark(False, why=f"no_pid: {e}")
    s = shell()
    s.pid = pid

    st = load_state()
    sample = tuple(st["sample"]) if st.get("sample") else None
    if sample and not _seed_sane(sample):
        log(f"  上一轮读数 {sample} 像垃圾（不满足合理性校验），不用它当种子")
        sample = None
    hud = hud_seed()
    if not hud or not hud[0] or not hud[1]:      # 关键两项没读到，等画面稳一点再读
        for _ in range(2):
            time.sleep(2.0)
            hud = hud_seed()
            if hud and hud[0] and hud[1]:
                break
    if not hud or not hud[0] or not hud[1]:
        # 画面一项都没读到：不给 ±50% 宽窗定位。
        # 没有独立证据时，±50% 的窗口宽到「三个数同一量级的任何结构」都能三项全中，
        # 而 _hud_agree 里宽窗不触发一票否决（它只认紧窗），于是假结构一路通过验收，
        # 存进 state 当种子，下一轮继续用它自证——2026-12-12 05:03 就是这么挂的：
        # 搜到 0x7c14e23f34 读出 g=1,507,359 e=2,097,153 d=65,535，连错两轮。
        # 这轮不定位，资源环节跳过，下一轮画面干净了再定位。
        log("  画面一项都没读到，不做宽窗定位（宽窗会把假结构验成真的），这轮跳过")
        return False
    spec, checks, specs = _relocate_plan(hud, sample)
    res = _scan(pid, specs, checks, min_mb=4, deadline=dl(), hud=hud) if specs else None
    _STEPS.append("exact/near>=4MB")
    if res is None and specs:
        if time.time() >= hard_end:
            out_of_time("第二级未开始")
            return mark(False, timed_out=True, why="stage1_exhausted")
        # 刚启动的游戏堆是新建的，资源结构常常落在小于 4MB 的小段里，
        # 第一遍（只扫 >=4MB）会漏；用同样的种子再扫一遍小段，比直接退到结构搜索稳。
        log("  第一遍没命中，扫小段再来一遍")
        res = _scan(pid, specs, checks, min_mb=1, deadline=dl(), hud=hud)
        _STEPS.append("exact/near>=1MB")
    if res is None:
        shape_seed = [(v, 0.02) if v else (None, None) for v in (sample or hud or ())]
        if len(shape_seed) == 3:
            if time.time() >= hard_end:
                out_of_time("结构兜底未开始")
                return mark(False, timed_out=True, why="stage2_exhausted")
            log("  逐类搜索兜底（带样本值打分）")
            res = _scan(pid, [("shape", shape_seed)], checks, min_mb=1, deadline=dl(),
                        hud=hud)
            _STEPS.append("shape>=1MB")
        else:
            log("  没有种子也没有画面读数，拒绝用结构搜索写地址（容易命中数据表）")
            _STEPS.append("shape_skipped（没有种子）")
    if res is None:
        to = time.time() >= hard_end
        log(f"重定位失败，用时 {time.time() - t0:.0f}s（上限 {total_budget:.0f}s）")
        return mark(False, timed_out=to, why="no_candidate")

    addr, why, v, dt = res
    # 能走到这儿说明这个地址和画面刚读的数对得上（至少差的那一项在读错的容许范围内）
    _ADDR_OK = True
    ADDR_EPOCH += 1
    save_state({"gold": addr, "elixir": addr + 4, "dark": addr + 8, "gems_addr": addr - 4,
                "sample": [v["gold"], v["elixir"], v["dark"]],
                "pid": pid, "located_at": int(time.time()), "located_via": why})
    log(f"重定位成功 {addr:#x} via={why}（{dt:.0f}s） "
        f"g={v['gold']:,} e={v['elixir']:,} d={v['dark']:,}")
    return mark(True, why=why, addr=addr)


def invalidate(reason="", drop_sample=False):
    """把地址标记为失效（默认保留 sample 当下一次的种子），下次读会自动重定位。

    drop_sample=True 连种子一起丢：用在「读数和画面对不上」——这时候存着的读数本身就是
    垃圾，留着它下一轮还会拿它当验收目标、把假结构原样收回来（2026-12-21 连错 5 轮）。
    """
    global _ADDR_OK, ADDR_EPOCH
    _ADDR_OK = False
    ADDR_EPOCH += 1
    st = load_state()
    if not st:
        return
    for k in ("gold", "elixir", "dark", "gems_addr"):
        st.pop(k, None)
    if drop_sample:
        st.pop("sample", None)
    st["invalidated_at"] = int(time.time())
    st["invalidated_reason"] = reason
    save_state(st)
    log(f"地址标记失效（{reason}），下一轮重新定位" + ("，种子也丢掉" if drop_sample else ""))


def check_against_ocr(vals=None):
    """拿画面读数交叉核对内存读数。

    返回 [] 表示一致，返回 [(项, 内存值, 画面值)] 表示不一致，None 表示画面读不出来。
    """
    hud = hud_seed()
    vals = vals or read_res()
    if not hud or not vals:
        return None
    bad, checked = [], 0
    for k, r in zip(("gold", "elixir", "dark"), hud):
        if not r:
            continue                       # 画面那项没读出来，没法比
        checked += 1
        v = vals.get(k)
        # 画面读错一位不算不一致（29,316 读成 293,161 这种），别因此把好地址判失效
        if v is None or (abs(v - r) > max(3000, int(r * 0.02)) and not _ocr_like(k, v, r)):
            bad.append((k, v, r))
    global _ADDR_OK
    if checked:
        _ADDR_OK = not bad         # 和画面一致才算过核对，之后才允许拿读数刷种子
    return bad if checked else None


def remember_sample(vals):
    """把最近一次可信读数存成下一轮重定位的种子（读到的值没变就不写盘）。"""
    if not isinstance(vals, dict):
        return
    st = load_state()
    if not st or not st.get("gold"):
        return
    if not all(isinstance(vals.get(k), int) for k in ("gold", "elixir", "dark")):
        return
    sample = [vals["gold"], vals["elixir"], vals["dark"]]
    pid = shell().pid or st.get("pid")
    if st.get("sample") == sample and st.get("pid") == pid:
        return
    if _ADDR_OK is False:
        return                      # 地址这轮没过画面核对：读数可能是垃圾，不拿它刷种子
    st["sample"] = sample
    st["pid"] = pid
    save_state(st)


# ---------------------------------------------------------------- 镜头变换
def _kind(k):
    return {"coin": "gold"}.get(k, k)


def _by_kind(det):
    out = {}
    for k, x, y in det:
        out.setdefault(k, []).append((float(x), float(y)))
    return {k: np.array(v, dtype=float) for k, v in out.items()}


def solve_transform(det, pairs, s_hint=None, tol=16.0):
    """从「检测到的气泡坐标」和「标定表里的同名点」反解缩放+平移。

    做法和 coc_calib 一样：先假设某个尺度 s，任取一个「检测点 ↔ 同类标定点」
    当锚点算出 (tx,ty)，再数这个变换下有多少气泡能对上（内点），取内点最多、
    残差最小的那组。不同尺度扫一遍就够，气泡是固定尺寸的 UI 元素。
    """
    det_by = _by_kind(det)
    cal_by = {k: np.array(v, float) for k, v in pairs.items() if v}
    if not det_by or not cal_by:
        return None
    scales = []
    if s_hint:
        lo, hi = max(0.60, s_hint - 0.10), min(2.60, s_hint + 0.10)
        scales += list(np.arange(lo, hi + 1e-9, 0.01))
    scales += list(np.arange(0.86, 1.20, 0.02))
    best = None
    for s in scales:
        # 候选平移：每个检测点配每个同类标定点（点数有限，够便宜）
        cands = []
        for k, D in det_by.items():
            C = cal_by.get(k)
            if C is None:
                continue
            for (dx, dy) in D[:8]:
                for (cx, cy) in C:
                    cands.append((dx - s * cx, dy - s * cy))
        for tx, ty in cands:
            n, err = 0, 0.0
            for k, D in det_by.items():
                C = cal_by.get(k)
                if C is None:
                    continue
                T = C * s + np.array([tx, ty])                      # (N,2)
                e = np.abs(T[None, :, :] - D[:, None, :]).max(axis=2).min(axis=1)
                hit = e <= tol
                n += int(hit.sum())
                err += float(e[hit].sum())
            key = (n, -(err / max(1, n)))
            if best is None or key > best[0]:
                best = (key, float(s), float(tx), float(ty))
    if not best or best[0][0] < 3:
        return None
    return dict(s=round(best[1], 4), tx=round(best[2], 2), ty=round(best[3], 2),
                matches=int(best[0][0]))


def refine(det, pairs, T, tol=16.0):
    """在匹配上的点对上做相似变换最小二乘，把 s 收敛到真值。"""
    cal_by = {k: np.array(v, float) for k, v in pairs.items() if v}
    P, Q = [], []
    for k, x, y in det:
        C = cal_by.get(k)
        if C is None:
            continue
        t = C * T["s"] + np.array([T["tx"], T["ty"]])
        e = np.abs(t - np.array([x, y], float)).max(axis=1)
        i = int(e.argmin())
        if e[i] <= tol:
            P.append(C[i])
            Q.append([x, y])
    if len(P) < 3:
        return None
    M, _ = cv2.estimateAffinePartial2D(np.float32(P).reshape(-1, 1, 2),
                                       np.float32(Q).reshape(-1, 1, 2), method=cv2.LMEDS)
    if M is None:
        return None
    # 第二轮起剔除残差大的点重拟合。为什么要这么做：气泡是按颜色分的（金/圣水/暗黑），
    # 而村庄里同时存在的「升级」「军队升级」「宝箱」这些气泡颜色也在同一色系，会被当成
    # 采集器气泡，再匹配到 pairs 里某个真实采集点上（它们不一定离得远），几颗脏点就能把
    # 相似变换拉偏几十到上百像素——表现就是升级阶段点什么都没命中，点到城墙/树上。
    Pv, Qv = np.float32(P), np.float32(Q)
    for _ in range(2):
        pred = cv2.transform(Pv.reshape(-1, 1, 2), M).reshape(-1, 2)
        r = np.abs(pred - Qv).max(axis=1)
        keep = r <= max(4.0, tol * 0.5)
        if keep.sum() < 3 or bool(keep.all()):
            break
        M2, _ = cv2.estimateAffinePartial2D(Pv[keep].reshape(-1, 1, 2),
                                           Qv[keep].reshape(-1, 1, 2), method=cv2.LMEDS)
        if M2 is None:
            break
        M = M2
        P, Q = [p for p, k in zip(P, keep) if k], [q for q, k in zip(Q, keep) if k]
        Pv, Qv = np.float32(P), np.float32(Q)
        if len(P) < 3:
            break
    s = float(np.hypot(M[0, 0], M[1, 0]))
    if not 0.6 <= s <= 2.6:
        return None
    return dict(s=round(s, 5), tx=round(float(M[0, 2]), 2), ty=round(float(M[1, 2]), 2),
                matches=len(P))


# ---------------------------------------------------------------- 锚点标定
def load_anchors():
    """读村庄锚点图（3 块静态建筑贴图 + 它们在标定视角下的中心）→ [(img, center)]"""
    z = np.load(ANCHORS)
    return [(z["a%d" % i], z["c%d" % i]) for i in range(len(z.files) // 2)]


def calibrate_anchors(img, s_hint=None):
    """用村庄里的静态建筑当锚点：一个锚点定（缩放+平移），其余锚点交叉验证。

    为什么需要它：气泡法要求「矿里有货、气泡在屏幕上」。矿空了、圣水满仓、
    或者弹层盖住采集器时，气泡就没了，整轮就没法换算坐标。锚点是常驻贴图，
    任何时刻都能匹配。
    """
    try:
        anchors = load_anchors()
    except Exception:
        return None
    if len(anchors) < 2:
        return None
    A, Ac = anchors[0]
    rest = anchors[1:]

    def scan(lo, hi, step):
        out = None
        s = lo
        while s <= hi + 1e-9:
            tp = cv2.resize(A, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
            H, W = tp.shape[:2]
            r = cv2.matchTemplate(img, tp, cv2.TM_CCOEFF_NORMED)
            _, mx, _, ml = cv2.minMaxLoc(r)
            if mx >= 0.72:            # 0.80 太严：活动装饰（南瓜/彩灯）盖到锚点边角就再也匹配不上
                ax, ay = ml[0] + W / 2.0, ml[1] + H / 2.0
                tx, ty = ax - s * Ac[0], ay - s * Ac[1]
                tot, n = mx, 1
                for (B, Bc) in rest:
                    tpb = cv2.resize(B, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
                    Hb, Wb = tpb.shape[:2]
                    px, py = s * Bc[0] + tx, s * Bc[1] + ty
                    R = 45
                    x0 = int(px - Wb / 2 - R)
                    y0 = int(py - Hb / 2 - R)
                    if (x0 < 0 or y0 < 0 or x0 + Wb + 2 * R > img.shape[1]
                            or y0 + Hb + 2 * R > img.shape[0]):
                        continue          # 这个锚点跑到画面外了，不是「全部锚点必须都在」
                    win = img[y0:y0 + Hb + 2 * R, x0:x0 + Wb + 2 * R]
                    rb = cv2.matchTemplate(win, tpb, cv2.TM_CCOEFF_NORMED)
                    mxb = float(rb.max())
                    if mxb < 0.55:        # 交叉验证也要有门槛，否则凑出来的定位看不出错
                        n = -1
                        break
                    tot += mxb
                    n += 1
                if n >= max(2, len(anchors) - 1):
                    sc = tot / n
                    if out is None or sc > out[0]:
                        out = (sc, s, tx, ty)
            s += step
        return out

    if s_hint:
        best = scan(max(0.80, s_hint - 0.07), min(1.30, s_hint + 0.07), 0.01)
        if not best or best[0] < 0.85:
            b2 = scan(0.84, 1.26, 0.03)
            if b2 and (not best or b2[0] > best[0]):
                best = b2
    else:
        best = scan(0.84, 1.26, 0.02)
    if best:
        b3 = scan(max(0.80, best[1] - 0.012), min(1.30, best[1] + 0.012), 0.003)
        if b3 and b3[0] >= best[0]:
            best = b3
    if not best:
        return None
    sc, ss, tx, ty = best
    return dict(s=round(ss, 5), tx=round(tx, 2), ty=round(ty, 2),
                matches=len(anchors), anchor_score=round(sc, 3))


# ---------------------------------------------------------------- 位姿验收（动手前核对一帧）
ANCHOR_R = 70          # 锚点局部搜索半径：位姿偏这么多以内还救得回来
ANCHOR_MIN = 0.55      # 单个锚点算「认出来」的最低分（扫描门槛 0.72，局部窗口里
                       # 只有它自己，误认概率低得多，可以松一点）
POSE_OK_SCORE = 0.62   # 两个以上锚点的平均分到这个数，「这一帧上位姿站得住」


def match_anchors(img, T, radius=ANCHOR_R, anchors=None):
    """把每块锚点贴图在 T 投影的位置附近做局部匹配 → [(标定坐标, 画面坐标, 分数)]

    为什么不做全图扫描：扫描要按缩放逐档跑几十次 resize+matchTemplate（1~3 秒），
    而这里只想回答两件事——「T 在这一帧上对不对」「差了多少」。±70px 的局部窗口就够，
    3 块锚点加起来 ~30ms。返回的画面坐标是贴图中心在画面上**真实**的位置。

    画面坐标取「贴图中心」而不是 matchTemplate 的左上角：模板是围绕锚点中心裁的
    （c0/c1/c2 存的就是中心），只有中心才对得上标定坐标。
    """
    if img is None:
        return []
    try:
        anchors = anchors if anchors is not None else load_anchors()
    except Exception:
        return []
    s = float(T.get("s") or 1.0)
    tx, ty = float(T.get("tx") or 0), float(T.get("ty") or 0)
    H, W = img.shape[:2]
    out = []
    for (A, Ac) in anchors:
        tp = cv2.resize(A, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
        th, tw = tp.shape[:2]
        if th <= 0 or tw <= 0 or th + 2 * radius > H or tw + 2 * radius > W:
            continue
        px, py = s * float(Ac[0]) + tx, s * float(Ac[1]) + ty
        x0 = int(round(px - tw / 2.0)) - radius
        y0 = int(round(py - th / 2.0)) - radius
        if x0 < 0 or y0 < 0 or x0 + tw + 2 * radius > W or y0 + th + 2 * radius > H:
            continue
        win = img[y0:y0 + th + 2 * radius, x0:x0 + tw + 2 * radius]
        r = cv2.matchTemplate(win, tp, cv2.TM_CCOEFF_NORMED)
        _, mx, _, ml = cv2.minMaxLoc(r)
        out.append((np.array([float(Ac[0]), float(Ac[1])]),
                    np.array([x0 + ml[0] + tw / 2.0, y0 + ml[1] + th / 2.0]),
                    float(mx)))
    return out


def _ls_pose(P, Q):
    """q = s*p + t 的最小二乘闭式解（只解缩放+平移，不解放转）"""
    pm, qm = P.mean(axis=0), Q.mean(axis=0)
    dp, dq = P - pm, Q - qm
    den = float((dp * dp).sum())
    if den < 1e-6:
        return None
    s = float((dp * dq).sum() / den)
    if not 0.5 <= s <= 2.8:
        return None
    return s, qm - s * pm


def fit_pose(pairs):
    """若干 (标定坐标, 画面坐标, 分数) → {s,tx,ty,n,rms}

    只解缩放+平移：村庄是等轴测投影，镜头不转画面，少一个自由度 3 个点也能稳住。
    剔一轮残差大的点（锚点贴图偶尔会被活动装饰/进度条盖掉一半，认出来但偏）。
    """
    P = np.float32([p for p, q, sc in pairs])
    Q = np.float32([q for p, q, sc in pairs])
    if len(P) < 2:
        return None
    st = None
    for _ in range(3):
        st = _ls_pose(P, Q)
        if st is None:
            return None
        s, t = st
        e = np.abs((P * s + t) - Q).max(axis=1)
        keep = e <= max(6.0, float(np.median(e)) * 2.5)
        if keep.all() or int(keep.sum()) < 3:
            break
        P, Q = P[keep], Q[keep]
    st = _ls_pose(P, Q)
    if st is None:
        return None
    s, t = st
    return dict(s=round(float(s), 5), tx=round(float(t[0]), 2), ty=round(float(t[1]), 2),
                n=int(len(P)), rms=round(float(np.abs((P * s + t) - Q).mean()), 2))


def refine_anchors(img, T, radius=ANCHOR_R, min_score=ANCHOR_MIN, min_n=2, rounds=2):
    """用锚点局部匹配把 T 纠正一遍 → 新 T（带 n_anchors/anchor_score/move_px）或 None

    这是「位姿验收」的本体。T 可能来自上一次标定甚至上一轮，而游戏随时会自己推镜头
    （开工把镜头推到那栋楼、进程被杀后重新进村从放大视图起步、从别的页面退回来平移几十
    像素）。锚点贴图认出来的真实位置和 T 预测的位置之差就是该补的平移量；几块锚点一起
    还能把缩放也校回来 —— 扫描是按 0.01 一档试的，±1% 的量化误差在 1500px 的村子上就是
    15px，够点到隔壁那堵墙。

    两轮：第一轮按 T.s 匹配、拟合出更准的 s；第二轮按新 s 重匹配再拟合，避免模板按错
    缩放匹配时峰值本身就偏。
    """
    cur = dict(T or {})
    if not cur:
        return None
    best = None
    for _ in range(max(1, rounds)):
        hit = [(p, q, sc) for (p, q, sc) in match_anchors(img, cur, radius=radius)
               if sc >= min_score]
        if len(hit) < min_n:
            return best
        F = fit_pose(hit)
        if not F or F["n"] < min_n:
            return best
        nxt = dict(cur)
        nxt.update(s=F["s"], tx=F["tx"], ty=F["ty"], n_anchors=F["n"],
                   anchor_score=round(float(np.mean([h[2] for h in hit])), 3),
                   anchor_rms=F["rms"])
        # 换了位姿之后，画面上的锚点会偏移多少（按锚点自己算，别拿屏幕中心凑）
        T0 = dict(T or nxt)
        move = 0.0
        for (p, _q, _sc) in hit:
            a = T0["s"] * p + np.array([T0["tx"], T0["ty"]])
            b = nxt["s"] * p + np.array([nxt["tx"], nxt["ty"]])
            move = max(move, float(np.abs(a - b).max()))
        nxt["move_px"] = round(move, 1)
        if best is not None and nxt["anchor_score"] < best["anchor_score"] - 0.03:
            break
        best = nxt
        cur = nxt
        if abs(nxt["s"] - float(T.get("s") or 0)) < 0.002 and move < 1.0:
            break
    return best


def pose_ok(T, min_n=2, min_score=POSE_OK_SCORE):
    """这个 T 是不是「按锚点验收过」的位姿"""
    return bool(T) and int((T or {}).get("n_anchors") or 0) >= min_n \
        and float((T or {}).get("anchor_score") or 0) >= min_score


def pose_trust(T):
    """这条位姿够不够「可信」——决定这一轮能不能点建筑（calibrate 的 T["trusted"]）

    口径和改动前**一条不差**，只认原来那两条路：
      ① 锚点/气泡口径下 matches >= 5（5 个以上独立对应点）；
      ② 3 块锚点全命中、平均分 >= 0.80（3 块本来就是「一块定位、两块交叉验证」，
         全中等于位姿被验过一遍）。
    via 加了 +fit 后缀（锚点局部精修）以后按 source_via 判，所以「原来能升的轮次」
    照样能升——改位置不等于放宽判据。
    「锚点局部精修过」**不**单独立一条可信路：那会把原来判不可信的轮次放行（判定变松）。
    精修只用在「动手前验一帧」（ensure_pose），那一层后面还有面板标题等级兜底。
    """
    if not T:
        return False
    via = str(T.get("source_via") or T.get("via") or "")
    if via in ("anchors", "anchors+bubbles", "bubbles") \
            and int(T.get("matches") or 0) >= TRUST_MIN_MATCHES:
        return True
    if via.startswith("anchors") and int(T.get("matches") or 0) >= 3 \
            and float(T.get("anchor_score") or 0) >= 0.80:
        return True
    return False


def save_pose(T, note=""):
    """验收过的位姿落盘（mem_calib / mem_calib_trusted），并打一行日志"""
    if not T:
        return T
    try:
        save_calib(dict(T))
        T["trusted"] = bool(pose_trust(T))
        if T["trusted"]:
            save_trusted(dict(T))
    except Exception as e:
        log(f"  位姿落盘失败 {e}")
    log(f"  位姿 %s s=%.4f tx=%.1f ty=%.1f 锚点=%s 分=%s 位移=%spx %s"
        % (T.get("via") or "-", T["s"], T["tx"], T["ty"], T.get("n_anchors"),
           T.get("anchor_score"), T.get("move_px"), note))
    return T


def ensure_pose(img=None, T=None, tag="", zoom=True, force=False, save=True):
    """动手之前确认「这一帧上的位姿是对的」→ (T, info)

    为什么每笔都要验：一轮里镜头会被游戏自己推走，而旧代码只在**轮开始时**标定一次，
    后面一直用它。19:00 那轮就是这么废掉两个空闲工人的——19:05:08 游戏进程变了
    （[池] 进程变了 → 19784），重新进村时镜头回到放大约 2.5 倍的局部视图，可 19:06 起的
    5 个候选还在用 19:02 的位姿点，两下偏移差 17px 都开同一个错误建筑（实际偏了几百像素，
    点开的是「城墙（12级）」）→ 5 个候选全 wrong_building，工人继续闲着。

    顺序：① 锚点验收现有 T（局部匹配，顺手纠正平移+缩放）
          ② 重新标定（锚点扫描 → 气泡 → 缓存）
          ③ 捏镜头把视角拉回全村再来一次
          ④ 都不行：ok=False，调用方不许点（宁可这轮不升，也不能乱点）

    返回 (T, info)；info.ok 表示「这一帧上的位姿已被锚点印证过」。
    """
    info = dict(tag=tag, ok=False, via=None, n=0, score=None, move_px=None,
                zoomed=False, force=bool(force))
    if img is None:
        try:
            img = grab()
        except Exception as e:
            log(f"  位姿验收抓帧失败 {e}")
            return (T, info)
    if img is None:
        return (T, info)

    def _accept(C, via, note=""):
        info.update(ok=True, via=via, n=int(C.get("n_anchors") or C.get("matches") or 0),
                    score=C.get("anchor_score"), move_px=C.get("move_px"))
        C = dict(C)
        C.pop("source_via", None)         # 这一档是「按这一帧验过」的，别再挂着上一段的路子名
        C["via"] = via
        C["at"] = int(time.time())
        if save:
            save_pose(C, note)
        return (C, info)

    cur = dict(T) if T else None
    # ① 现有位姿先在画面上核一遍
    if cur and not force:
        R = refine_anchors(img, cur)
        if R and pose_ok(R):
            return _accept(R, "verify", "(沿用，按锚点纠正)")
        if R:
            info.update(n=int(R.get("n_anchors") or 0), score=R.get("anchor_score"))
    # ② 重新标定
    T2 = calibrate(img, save=False)
    R = refine_anchors(img, T2) if T2 else None
    if R and pose_ok(R):
        return _accept(R, "%s+fit" % (T2.get("via") or "anchors"), "(重新标定)")
    if T2 and str(T2.get("via") or "").startswith("bubbles") and int(T2.get("matches") or 0) >= 4:
        # 锚点没认出来（可能被弹层挡住），但 4 个以上采集气泡对上了：先用着，
        # 真点偏了面板标题那道闸会拦住（title_level 必须等于内存等级）。
        info.update(ok=True, via="bubbles", n=int(T2.get("matches") or 0))
        return (T2, info)
    # ③ 捏镜头：视角可能被推到放大视图上，锚点和气泡都对不上
    if zoom:
        try:
            n, done = zoom_out(max_tries=2)
            info["zoomed"] = True
            img2 = grab()
            T3 = calibrate(img2, save=False)
            R3 = refine_anchors(img2, T3) if T3 else None
            if R3 and pose_ok(R3):
                return _accept(R3, "refit+zoom", "(捏镜头后重新标定)")
            if T3 and str(T3.get("via") or "").startswith("bubbles") and int(T3.get("matches") or 0) >= 4:
                info.update(ok=True, via="bubbles+zoom", n=int(T3.get("matches") or 0))
                return (T3, info)
        except Exception as e:
            log(f"  捏镜头失败 {type(e).__name__}: {e}")
    # ④ 认输：把最好的那个（可能还是旧的）交回去，但 ok=False
    best = R or cur
    if best:
        info.update(n=int(best.get("n_anchors") or 0), score=best.get("anchor_score"))
    log(f"  ⚠ 位姿验收没通过（tag={tag}）：这一帧上锚点对不上，不点建筑")
    return (best or T, info)

def calibrate(img=None, save=True):
    """每轮都标一次镜头：锚点定缩放+平移，气泡残差再收敛一次；都不行退回缓存。

    标定视角（collectors_mem.json 的坐标）是「刚启动进村」那一屏；游戏重启后
    镜头会回到这个视角，所以 identity 兜底也常常是对的，错了会在点击后由
    内存读数暴露出来（点了没涨）。

    顺序：锚点（不依赖气泡存在）→ 锚点局部精修（把扫描的 ±1% 量化误差收掉）
          → 气泡最小二乘细化 → 纯气泡法 → 缓存 → identity。

    save=False 不写 mem_calib.json / mem_calib_trusted.json：一轮里会为了「动手前
    核对位姿」多次试标定，试出来的缓存/identity 不该覆盖掉真正可信的那一份。
    """
    pairs = load_collectors()["pairs"]
    if img is None:
        img = grab()
    det = []
    if img is not None:
        try:
            det = [(_kind(k), int(x), int(y)) for (k, x, y, _sc) in _ocr.find_bubbles(img)]
        except Exception as e:
            log(f"  气泡检测失败 {e}")
    hint = (load_calib() or {}).get("s")
    T = None
    if img is not None:
        A = calibrate_anchors(img, s_hint=hint)
        if A:
            A["via"] = "anchors"
            if len(det) >= 4:
                R = refine(det, pairs, A, tol=14)
                if R and R["matches"] >= 4:
                    R["anchor_score"] = float(A.get("anchor_score") or 0)
                    R["via"] = "anchors+bubbles"
                    A = R
            # 扫描是一档一档试缩放的（细扫 0.003），峰值附近 ±0.01~0.02 的平台很平，
            # 而 1% 的缩放误差在 1500px 的村子上就是 15px —— 正好点到隔壁那堵墙。
            # 气泡细化是按「对上了就算」匹配的（tol=14），也会把位姿往回拽一点。
            # 所以**最后一步**一定用锚点做局部匹配再拟合一次：这是按像素峰值量的，
            # 缩放和平移都能再准一个量级（实测每轮能改 5~10px，够点到隔壁那堵墙上）。
            R0 = refine_anchors(img, A)
            if R0 and R0.get("n_anchors", 0) >= 2:
                # source_via 记的是精修之前那条路子：可信判定照旧按它走（锚点/气泡
                # 命中数的口径没变），不能因为名字加了 +fit 就把原来那条判据丢掉。
                R0["source_via"] = A.get("via") or "anchors"
                R0["via"] = "%s+fit" % R0["source_via"]
                R0["anchor_score"] = max(float(A.get("anchor_score") or 0),
                                         float(R0.get("anchor_score") or 0))
                A = R0
            T = A
    if T is None and det:
        T = solve_transform(det, pairs, s_hint=hint)
        if T:
            R = refine(det, pairs, T)
            if R and R["matches"] >= 3:
                R["via"] = "bubbles"
                T = R
            else:
                T["via"] = "bubbles-coarse"
            T["bubbles"] = len(det)
    if T is None:
        cached = load_calib()
        if cached and 0.6 <= cached.get("s", 0) <= 2.6:
            T = dict(cached)
            T["via"] = "cached"
        else:
            T = dict(s=1.0, tx=0.0, ty=0.0, matches=0, via="identity")
    T["at"] = int(time.time())
    # 可信度判定集中在这里出：调用方（研究）只看 T["trusted"]，不再自己各判各的。
    # 为什么多一档「近似可信」：一轮里升级完，游戏会把镜头推到刚开工那栋楼上，锚点贴图被
    # 进度条/气泡挡住大半，只剩 3 个能交叉验证 → 老规则直接判不可信，研究那一步就整步放弃
    # （实测连续 10 轮跳过，实验室空转了四天）。而这种推镜头的位移实测只有十来像素，
    # 只要和上次可信位姿差得少，拿它点实验室是安全的——点错了 open_lab_panel 还会用
    # 面板标题等级再验一次，不会一路错下去。
    trust = pose_trust(T)
    base_via = str(T.get("source_via") or T.get("via") or "")
    if not trust and int(T.get("matches") or 0) >= 3 and base_via.startswith("anchors"):
        lt = load_trusted()
        if (lt and 0.6 <= float(lt.get("s") or 0) <= 2.6
                and time.time() - int(lt.get("at") or 0) <= NEAR_MAX_AGE_S
                and abs(T["s"] - lt["s"]) <= NEAR_MAX_DS
                and abs(T["tx"] - lt["tx"]) <= NEAR_MAX_PX
                and abs(T["ty"] - lt["ty"]) <= NEAR_MAX_PX):
            T["via"] = "anchors+near"     # 近似可信：锚点命中少，但与上次可信位姿一致
            T["near_of"] = int(lt.get("at") or 0)
            trust = True
        else:
            log(f"  近似可信不成立：上次可信 s={lt.get('s') if lt else None} "
                f"tx={lt.get('tx') if lt else None} ty={lt.get('ty') if lt else None} "
                f"（差 ds={abs(T['s'] - lt['s']):.4f} dx={abs(T['tx'] - lt['tx']):.1f} "
                f"dy={abs(T['ty'] - lt['ty']):.1f}）" if lt else "  近似可信不成立：还没有可信位姿")
    T["trusted"] = bool(trust)
    if save:
        if trust:
            save_trusted(dict(T))
        save_calib(T)
    log(f"镜头 {T['via']} s={T['s']:.4f} tx={T['tx']:.1f} ty={T['ty']:.1f} "
        f"匹配={T.get('matches', 0)} 气泡={T.get('bubbles', 0)}")
    return T


def apply_t(pts, T):
    s, tx, ty = T["s"], T["tx"], T["ty"]
    return [(int(round(s * x + tx)), int(round(s * y + ty))) for (x, y) in pts]


# 可以安全点击的「村庄画面」范围：右边这根 HUD（资源条 / 商店 / 宝石）和底部那条底栏
# （战斗 / 建造 / 商店）都盖在世界上，点进去会开商城、礼包弹层甚至「联机模式」页
# （实测：镜头被推到实验室那一屏时，4 个采集点落在 HUD 里，一轮下来一个资源没收着，
#   还顺手开了两次礼包弹层、一次战斗页）。
PLAY_AREA = (40, 120, 1780, 880)


def collect_points(T=None, cal=None):
    """17 个采集点换算到当前画面：可见的返回 (kind,x,y)，出屏/落在 HUD 上的返回 (kind,x,y,'offscreen')。"""
    cal = cal or load_collectors()
    T = T or dict(s=1.0, tx=0.0, ty=0.0)
    ax0, ay0, ax1, ay1 = PLAY_AREA
    out = []
    for k in ("gold", "elixir", "dark"):
        for (x, y) in cal["pairs"][k]:
            px, py = apply_t([(x, y)], T)[0]
            if ax0 <= px <= ax1 and ay0 <= py <= ay1:
                out.append((k, px, py))
            else:
                out.append((k, px, py, "offscreen"))
    dis = apply_t([cal["dismiss"]], T)[0]
    return out, dis


def grassy_point(img, win=56, box=(40, 120, 1780, 640)):
    """画面里一块「干净的草地」（能当点空地用的点）→ (x, y) 或 None。

    判据只看颜色和纹理（绿草地 + 无边缘），不认具体是哪个按钮，所以 HUD 以后
    往哪一带加按钮都拦得住。
    """
    if img is None:
        return None
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    h, w = img.shape[:2]
    hh = win // 2
    bx0, by0, bx1, by1 = box
    best, best_score = None, -1.0
    for y in range(by0 + hh, min(h - hh - 1, by1 - hh), 16):
        for x in range(bx0 + hh, min(w - hh - 1, bx1 - hh), 16):
            q = hsv[y - hh:y + hh, x - hh:x + hh]
            green = ((q[:, :, 0] >= 35) & (q[:, :, 0] <= 85)
                     & (q[:, :, 1] > 90) & (q[:, :, 2] > 70))
            gm = float(green.mean())
            if gm < 0.95:
                continue
            g = gray[y - hh:y + hh, x - hh:x + hh]
            sd = float(g.std())
            if sd > 18:                  # 草地上有小草皮，但不能有明显的边/图标
                continue
            score = gm - sd / 200.0
            if score > best_score:
                best, best_score = (x, y), score
    return best


def safe_dismiss(img, dis, radius=140, win=56):
    """把 dismiss 落点挪到附近真正的草地上；找不到干净空地就返回 None（宁可不点）。

    为什么要这一步：dismiss 是标定视角里的一个固定点。游戏往那一带加了个按钮
    （实测 12-01 加了「部落对战联赛·报名」），这一点就点开了联赛公告页，公告页把
    后面所有升级点击全吞了（no_price / 没认到确认页），连续四轮 0 笔升级、三个工人干闲着。
    判据只看颜色和纹理（绿草地 + 无边缘），不认具体是哪个按钮，所以以后换成别的按钮也拦得住。
    """
    if img is None:
        return dis
    pt = grassy_point(img, win=win)
    return pt if pt is not None else (None if dis else dis)


# ---------------------------------------------------------------- 挡屏阶梯
# 「挡屏」= 画面上除了村庄还盖着别的东西：弹层、公告页、对话框、遮罩、建筑面板。
# 处理方式不按弹窗类型分支（「出现一种活动兼容一次」那种做法永远追不上活动节奏），
# 而是一条固定阶梯：每级都是「形状判据 + 一个动作」，走完一级就重新抓帧复判，
# 干净了就收手。新弹窗只要能被其中任何一级关掉，就自动过去了。
DIM_TH = 70.0          # 画面平均亮度低于这个 = 压暗/遮罩（夜景村庄靠草地占比豁免）
GRASS_OK = 0.25        # 采集区草地占比 >= 这个 = 村庄露在画面上
GRASS_DIM_OK = 0.30    # 压暗的帧里还有这么多草 = 只是夜景，不是遮罩
BLOCK_LOG = os.path.join(HERE, "logs")


def play_green(im, box=PLAY_AREA):
    """采集区里「草地绿」的占比——挡屏判据的底座：村庄在不在画面上。

    为什么不直接复用 coc_mem_research.is_village：它只看左上角一块（0~24% 宽），
    镜头推到地图角落时那块是石头/悬崖，实测 100+ 张干净村庄帧被判成非村庄
    （草地占比 0.217，卡在它 0.22 的门槛下面）。草地是满屏铺的，取采集区
    （点真的落在这一带）比取一角稳。
    """
    if im is None:
        return 0.0
    h, w = im.shape[:2]
    x0, y0, x1, y1 = box
    q = im[max(0, y0):min(h, y1), max(0, x0):min(w, x1)]
    if q.size == 0:
        return 0.0
    hsv = cv2.cvtColor(q, cv2.COLOR_BGR2HSV)
    return float(((hsv[:, :, 0] >= 35) & (hsv[:, :, 0] <= 85)
                  & (hsv[:, :, 1] > 60) & (hsv[:, :, 2] > 60)).mean())


def close_key(im):
    """阶梯①：形状认得出的关闭键（红 ✕ / 白 ✕ / 卡片标题栏上的红 ✕）→ dict 或 None

    判据本体都在 coc_patrol2（两个后端共用一份），这里补一遍「屏幕最右上角」：
    整屏页面/侧边列表面板的 ✕ 就贴在角上（实测「建筑和英雄」面板的 ✕ 在 (2183,41)，
    老 region 卡在 x<=1960 认不出来）。只取 0.93W 往后、0~12%H 那一小块——
    再往下就是世界里的红色建筑了（实测 (1898,308) 一块红橙建筑 + 白色窗户，
    放宽到 0.34H 就有 16 张干净村庄误报）。
    """
    if im is None:
        return None
    h, w = im.shape[:2]
    corner = (int(w * 0.93), 0, w, int(h * 0.12))
    for c in (_ocr.popup_x_red(im, region=corner, min_area=900),
              _ocr.popup_x_red(im),
              _ocr.popup_x_light(im),
              _ocr.popup_x_color(im)):
        if c:
            return dict(kind=c.get("kind"), x=int(c["x"]), y=int(c["y"]),
                        box=c.get("box"))
    cd = _ocr.centered_dialog(im)
    if cd and cd.get("how") == "red-x":
        return dict(kind="card-x", x=int(cd["x"]), y=int(cd["y"]), box=cd.get("box"))
    return None


def primary_button(im, allow_gold=True, loose=False):
    """阶梯②：屏幕中下部那块大块饱和主按钮（绿「确定/领取/开始」/ 金「确认」）→ dict 或 None

    用于「恭喜获得 宝箱×3」「首领，欢迎回来！」「正在升级中」这类没有 ✕ 或者 ✕ 认不出的
    卡片：它们唯一的出口就是卡片底部那颗亮色胶囊按钮。判据全是几何 + 颜色 + 纹理：
      ① 水平胶囊：宽 180~900、高 44~130、宽高比 1.8~7.0、填充率 >= 0.62（实心圆角）
      ② 落在中下带（x 12%~88%、y 35%~88%）——避开底栏两侧的「战斗」「建造」大金块（y>0.9H）
      ③ 绿：H 35~90 / S>=110 / V>=130；金：H 11~32 / S>=150 / V>=150
      ④ 必须压在一张浅色卡片上（四周浅色围边 >= 0.18）：草地也是饱和绿、也能连成一大片，
         实测两块草地（353×106、307×130）会直接命中①②③，加这一条就全拦住了；
         金色要求更严（>=0.30）：礼包/商城的价格按钮（¥30、¥88）压在花哨的活动图上，
         认成主按钮就会点进支付页——付费是要用户点头的事，绝不自动点。
      ⑤ 按钮内部要「平」：边缘点（Sobel>60）占比 <= 0.14，真按钮实测 0.08~0.10、草地 0.19
    """
    if im is None or im.shape[0] < 300:
        return None
    h, w = im.shape[:2]
    x0, x1 = int(w * 0.12), int(w * 0.88)
    # loose 用在整屏页上：那里的主按钮常常更靠下（贴地板），把下界放到 0.97。
    y0, y1 = int(h * 0.35), int(h * (0.97 if loose else 0.88))
    sub = im[y0:y1, x0:x1]
    hsv = cv2.cvtColor(sub, cv2.COLOR_BGR2HSV)
    hh, ss, vv = (hsv[:, :, i].astype(int) for i in range(3))
    masks = [("green", ((hh >= 35) & (hh <= 90) & (ss >= 110) & (vv >= 130)), 0.18)]
    if allow_gold:
        masks.append(("gold", ((hh >= 11) & (hh <= 32) & (ss >= 150) & (vv >= 150)), 0.30))
    best = None
    for kind, m, card_min in masks:
        m = cv2.morphologyEx(m.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
        n, _lab, stats, _c = cv2.connectedComponentsWithStats(m, 8)
        for k in range(1, n):
            bx, by, bw, bh, area = stats[k]
            if not (180 <= bw <= 900 and 44 <= bh <= 130):
                continue
            if not (1.8 <= bw / float(max(1, bh)) <= 7.0):
                continue
            if area / float(bw * bh) < 0.62:
                continue
            gx, gy = int(x0 + bx), int(y0 + by)
            if _on_light_card(im, gx, gy, bw, bh) < card_min:
                # loose：整屏页（开宝箱/领奖励）的主按钮常常直接摆在地板上、
                # 底下没有浅色卡片（实测「继续」那块绿胶囊 card=0.01）。
                # 这类页本来就不是村庄（没有草地、没有底栏按钮），只要胶囊够大、
                # 落在画面中间，就认。
                cx_ = (gx + bw / 2.0) / w
                if not (loose and bw >= 220 and 0.30 <= cx_ <= 0.70):
                    continue
            crop = im[gy:gy + bh, gx:gx + bw]
            g = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
            edge = float((np.abs(cv2.Sobel(g, cv2.CV_32F, 1, 0, 3)) > 60).mean())
            if edge > 0.14:
                continue
            cx, cy = int(x0 + bx + bw // 2), int(y0 + by + bh // 2)
            score = area
            if best is None or score > best["score"]:
                best = dict(kind="primary-" + kind, x=cx, y=cy, score=int(score),
                            box=[gx, gy, int(bw), int(bh)])
    return best


def _on_light_card(im, x, y, bw, bh, pad=18):
    """按钮四周一圈里「浅色卡片」占多少（≥0.3 才认为它压在一张卡片上）。"""
    h, w = im.shape[:2]
    x0, y0 = max(0, x - pad), max(0, y - pad)
    x1, y1 = min(w, x + bw + pad), min(h, y + bh + pad)
    ring = im[y0:y1, x0:x1].copy()
    ih, iw = y1 - y0, x1 - x0
    ring[max(0, y - y0):min(ih, y - y0 + bh), max(0, x - x0):min(iw, x - x0 + bw)] = 0
    hsv = cv2.cvtColor(ring, cv2.COLOR_BGR2HSV)
    light = (hsv[:, :, 1] < 80) & (hsv[:, :, 2] > 160)
    light[max(0, y - y0):min(ih, y - y0 + bh), max(0, x - x0):min(iw, x - x0 + bw)] = False
    return float(light.mean())


def center_light(im):
    """屏幕正中「浅色说明卡」占多大比例（全屏公告页/说明页的特征）。"""
    if im is None:
        return 0.0
    h, w = im.shape[:2]
    q = im[int(h * 0.24):int(h * 0.74), int(w * 0.30):int(w * 0.70)]
    if q.size == 0:
        return 0.0
    hsv = cv2.cvtColor(q, cv2.COLOR_BGR2HSV)
    return float(((hsv[:, :, 2] > 170) & (hsv[:, :, 1] < 70)).mean())


def frame_clean(im=None):
    """阶梯第 0 级：画面干净吗（干净就一个点击都不发）→ dict(clean, why, ...)

    四条同时成立才算干净，任何一条不成立都要往下走阶梯：
      ① 村庄露在画面上：采集区草地占比 >= GRASS_OK
      ② 没有建筑面板挡着底部（coc_mem_panel.read().open 为假）
      ③ 没有形状认得出的关闭键 / 居中大卡片（close_key 为 None）
      ④ 亮度 >= DIM_TH；压暗帧里草地 >= GRASS_DIM_OK 也算（夜景村庄本来整屏偏暗，
         实测 58.4 亮度、0.33 草地，是干净村庄；遮罩底下的村庄只剩 0.02~0.10 草地）
    """
    if im is None:
        im = grab()
    ev = dict(clean=False, why=[], grass=None, bright=None, panel=None, key=None,
              dialog=None)
    if im is None:
        ev["why"].append("no_frame")
        return ev
    ev["grass"] = round(play_green(im), 3)
    ev["bright"] = round(float(cv2.cvtColor(im, cv2.COLOR_BGR2GRAY).mean()), 1)
    try:
        import coc_mem_panel as _panel
        pan = _panel.read(im)
        ev["panel"] = bool(pan.get("open"))
        ev["panel_title"] = pan.get("title_level")
    except Exception as e:
        ev["panel"] = None
        ev["why"].append("panel_err:%s" % type(e).__name__)
    ev["key"] = close_key(im)
    # 居中大卡片（「恭喜获得」/「首领，欢迎回来！」）：它的卡片也会被 panel.read 当成
    # 「面板」（实测欢迎弹窗被当成 1 张底边 834 的卡），所以要单独认一下：
    # 弹窗里能点的是卡片自己的 ✕ 或绿「确定」，而点空地关不掉模态弹窗。
    ev["dialog"] = _ocr.centered_dialog(im)
    if ev["grass"] < GRASS_OK:
        ev["why"].append("village_covered")
    if ev["panel"] and not ev["dialog"]:
        ev["why"].append("panel_open")
    if ev["key"]:
        ev["why"].append("close_key")
    if ev["bright"] < DIM_TH and ev["grass"] < GRASS_DIM_OK:
        ev["why"].append("dim")
    ev["clean"] = not ev["why"]
    return ev


def page_like(im, ev=None):
    """阶梯③：整屏的说明页/公告页/商店页（不是村庄，且中间有米白说明卡或者画面偏亮）。

    这类页面点哪都没用（点右上角是空白、点中间可能进下一步广告），只有 BACK 能回村；
    而 BACK 在村庄会弹「确定退出游戏」，所以「是不是村庄」这一条必须由草地占比来判。
    """
    if im is None:
        return None
    ev = ev or frame_clean(im)
    if ev["grass"] >= GRASS_OK:
        return None
    cl = center_light(im)
    if cl >= 0.10 or (ev["bright"] or 0) >= DIM_TH:
        return dict(kind="page", center_light=round(cl, 3), bright=ev["bright"])
    return None


def login_like(im):
    """画面上是不是 QQ/微信 登录/授权页 → 命中的文案 或 None。

    红线：登录只能用户本人做，任何情况下都不代点、不代登。这里只做「否决」：
    认得出来就停手、写字留证据，绝不按 BACK 也不点按钮（BACK 会把游戏退到桌面）。
    """
    if im is None:
        return None
    try:
        h, w = im.shape[:2]
        tx = _ocr.ocr_all(im, (0, int(h * 0.30), w, int(h * 0.85)))
    except Exception:
        return None
    joined = " ".join(t["t"] for t in tx if t.get("c", 0) >= 0.5)
    if login_page(joined) or ("登录" in joined and ("QQ" in joined or "微信" in joined)):
        return joined[:120]
    return None


def reconnect_dialog(im):
    """阶梯之外的明确注记：断线框（要的是「重新载入游戏」，不是关掉）→ dict 或 None

    为什么单列：别的挡屏是「关掉就回村」，断线框是「重新连」，点 × 没有用、等也不会好。
    判据是文案（OCR 只在「压暗 + 村庄被盖住」这种帧上才跑一次，平时不花时间），
    绝不按亮度判——联赛公告页也压暗、亮度 67，按亮度判就会把它当断线框点「重新载入」，
    白等 45 秒把整轮升级吞掉（12-01 就是这么丢的）。
    """
    if im is None:
        return None
    try:
        h, w = im.shape[:2]
        tx = _ocr.ocr_all(im, (int(w * 0.20), int(h * 0.30), int(w * 0.80), int(h * 0.80)))
    except Exception:
        return None
    hit = [t for t in tx if any(k in t["t"] for k in _ocr.RECONNECT_WORDS)]
    if not hit:
        return None
    btn = _ocr.find_btn(tx, ("重新载入", "重新载入游戏", "重试", "好的"))
    if btn:
        return dict(kind="reconnect", x=int(btn["x"]), y=int(btn["y"]), text=btn["t"])
    return dict(kind="reconnect", x=RELOAD_BTN[0], y=RELOAD_BTN[1], text=hit[0]["t"])


UPDATE_WORDS = ("检查更新", "检查到新版本", "立即更新", "更新下载", "下载新版本", "版本过低")


def consent_dialog(im):
    """「同意 / 不同意」二选一协议框，或「检查更新 / 新版本」更新弹窗 → dict 或 None

    两者视觉形状相同（两块宽度接近、纵向对齐的实心绿胶囊并排在同一行，各自 >=180px）。
    只在命中该通用形状后才按需跑一次 OCR 区分文案：
      · 命中 UPDATE_WORDS → kind="update", what="update_dialog"（报 update_page）
      · 其余             → kind="consent", what="two_green_btn"（报 consent_page）
    两类都停手不代点，避免误签协议或私自点大版本更新。
    """
    if im is None or im.shape[0] < 300:
        return None
    h, w = im.shape[:2]
    hsv = cv2.cvtColor(im, cv2.COLOR_BGR2HSV)
    hh, ss, vv = (hsv[:, :, i].astype(int) for i in range(3))
    m = ((hh >= 35) & (hh <= 90) & (ss >= 110) & (vv >= 130)).astype(np.uint8)
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    n, _lab, stats, _c = cv2.connectedComponentsWithStats(m, 8)
    cands = []
    for k in range(1, n):
        bx, by, bw, bh, area = stats[k]
        if not (180 <= bw <= int(w * 0.45) and 44 <= bh <= 150):
            continue
        if area / float(bw * bh) < 0.60:
            continue
        cands.append((int(bx), int(by), int(bw), int(bh)))
    for a in range(len(cands)):
        for b in range(a + 1, len(cands)):
            ax, ay, aw, ah = cands[a]
            bx, by, bw, bh = cands[b]
            if abs((ay + ah / 2.0) - (by + bh / 2.0)) > 30:      # 得在同一行
                continue
            if not (0.6 <= aw / float(max(1, bw)) <= 1.6):        # 得差不多宽
                continue
            if ax > bx:
                ax, ay, aw, ah, bx, by, bw, bh = bx, by, bw, bh, ax, ay, aw, ah
            gap = bx - (ax + aw)
            if gap < 0 or gap > int(w * 0.25):
                continue
            res = dict(x=ax + aw // 2, y=ay + ah // 2,
                       x2=bx + bw // 2, y2=by + bh // 2,
                       what="two_green_btn", kind="consent")
            try:
                tx = _ocr.ocr_all(im)
                joined = " ".join(t["t"] for t in tx if t.get("c", 0) >= 0.5)
                if any(kw in joined for kw in UPDATE_WORDS):
                    res.update(what="update_dialog", kind="update", text=joined[:120])
            except Exception:
                pass
            return res
    return None


def blocker_plan(im, ev=None):
    """这一帧该走阶梯第几级 → dict(clean, step, action, x, y, why)

    阶① 关闭键（红 ✕ / 白 ✕ / 卡片 ✕）→ 点它
    阶① 画面上是 QQ/微信登录页 → 停手（login_veto）：登录只能用户本人做
    阶② 中下部大块饱和主按钮（恭喜获得/领取/开始/确认/重新载入游戏）→ 点它
    阶③ 居中卡片认不出 ✕ 也认不出主按钮 → 点卡片右上角（最后的手工兜底）
    阶④ 建筑面板开着 → 点空地：面板里的卡片就是「升级」「研究」「购买」，点卡片会误触
    阶⑤ 全屏说明页/公告页/商店页 → BACK
    阶⑥ 遮罩外空地（现找草地，不绑坐标）→ 点它
    阶⑦ 还没有回村 → 最后再 BACK 一次

    ev：已经算过的 frame_clean 结果（调用方刚算过就传进来，别算两遍）。
    """
    ev = ev or frame_clean(im)
    plan = dict(clean=ev["clean"], step="clean" if ev["clean"] else None,
                action=None, x=None, y=None, why=list(ev["why"]), ev=ev)
    if ev["clean"]:
        return plan
    k = ev.get("key")
    if k:
        plan.update(step="close_x", action="tap", x=k["x"], y=k["y"], kind=k.get("kind"))
        return plan
    pg = page_like(im, ev)
    if pg and login_like(im):
        plan.update(step="login_veto", action="none", kind="login")
        return plan
    cd = consent_dialog(im)
    if cd:
        if cd.get("kind") == "update":
            plan.update(step="update_veto", action="none", kind="update", ev_=cd)
        else:
            # 点「同意」= 替用户签协议，绝不代点；把它当登录页一样的停手级
            plan.update(step="consent_veto", action="none", kind="consent", ev_=cd)
        return plan
    pb = primary_button(im)
    if pb:
        plan.update(step="primary_btn", action="tap", x=pb["x"], y=pb["y"],
                    kind=pb["kind"])
        return plan
    if pg:
        plan.update(step="back_page", action="back", kind=pg["kind"],
                    why=plan["why"] + ["page(center_light=%s)" % pg["center_light"]])
        return plan
    cd = ev.get("dialog")
    if cd:
        plan.update(step="dialog_corner", action="tap", x=int(cd["x"]), y=int(cd["y"]),
                    kind="dialog")
        return plan
    if ev.get("panel"):
        pt = grassy_point(im)
        if pt:
            plan.update(step="tap_ground", action="tap", x=pt[0], y=pt[1], kind="panel")
            return plan
    pt = grassy_point(im)
    if pt:
        plan.update(step="tap_ground", action="tap", x=pt[0], y=pt[1], kind="mask")
        return plan
    plan.update(step="back_last", action="back")
    return plan


def clear_blocker(im=None, tries=6, note="", shot_dir=None, login_veto=True,
                  allow=None, evidence=True):
    """通用清挡屏：阶梯走最多 tries 级，回到干净村庄 → dict(ok, steps, ...)。

    返回 dict(ok, steps, tries, sec, img, alert, clean)
      ok     画面干净了（tries=0 表示一开始就干净，一个点击都没发）
      steps  依次做过的动作（clean/close_x/primary_btn/back_page/tap_ground/back_last/
             reconnect/login_veto）
    到次数上限还不干净：留图 logs/blocker_<时间戳>.jpg，写 alert=blocker_unresolved，
    绝不静默放过（静默过一次：4 轮 0 笔升级、3 个工人干闲着，事后才从 history 里翻出来）。
    掉到 QQ/微信 登录页：alert=login_page，一下都不点。

    allow：只允许走这几级（比如冷启动进村阶段只许 close_x / primary_btn，
    不许 BACK——那时游戏可能还在加载，BACK 会把它退到桌面）。
    evidence：清不干净时要不要留图 + 告警。冷启动阶段那是常态（加载画面本来就不是村庄），
    调用方自己会存 fail.jpg，所以那边传 False，别每轮往 logs 里堆废图。
    """
    t0 = time.time()
    steps, taps = [], []
    shot_dir = shot_dir or BLOCK_LOG
    i = 0
    if im is None:
        im = grab()
    for i in range(max(1, int(tries)) + 1):
        ev = frame_clean(im)
        if ev["clean"]:
            break
        # 游戏已经不在了（崩了/被杀了/掉到桌面）：这时 BACK 全打在桌面上，既没用
        # 又把「游戏没了」拖到阶梯走完才暴露（轮 20261211_004647：进村后游戏挂掉，
        # 还连按 6 次 BACK，最后才报 no_pid）。前台连看两次都不是游戏就直接收手。
        fo1 = focus() or ""
        if PKG not in fo1:
            time.sleep(0.6)
            fo2 = focus() or ""
            pid_now = ""
            try:
                pid_now = shell().run("pidof %s" % PKG).strip()
            except Exception:
                pass
            if PKG not in fo2 and not pid_now:
                log(f"  游戏已经不在了（前台={fo2.strip()[-60:] or 'none'}，pid={pid_now or 'none'}），不再按阶梯")
                steps.append("game_gone")
                return dict(ok=False, steps=steps, tries=i, alert="game_gone",
                            img=im, sec=round(time.time() - t0, 1), clean=ev, taps=taps)
        if login_veto:
            hit = login_like(im)
            if hit:
                log(f"  ⛔ 画面像登录/授权页（{hit}），停手不代登")
                steps.append("login_veto")
                return dict(ok=False, steps=steps, tries=i, alert="login_page",
                            img=im, sec=round(time.time() - t0, 1), clean=ev, taps=taps)
        # 断线框：一条写在阶梯之外的明确注记（要的是「重新载入」，不是关掉）。
        # 只在「压暗 + 村庄被盖住 + 认不出 ✕」这种帧上才跑 OCR，平时不花这份时间。
        if (ev["grass"] or 0) < GRASS_OK and not ev["key"]:
            rc = reconnect_dialog(im)
            if rc:
                log(f"  断线框（{rc.get('text')!r}）→ 点「重新载入游戏」@({rc['x']},{rc['y']})")
                shell().tap(rc["x"], rc["y"], wait=1.5)
                steps.append("reconnect")
                taps.append([rc["x"], rc["y"]])
                time.sleep(5.0)                 # 重连要几秒，别在加载动画上继续按
                im = grab()
                continue
        plan = blocker_plan(im, ev=ev)
        if plan["clean"]:
            break
        if plan["step"] == "login_veto":
            log("  ⛔ 画面是 QQ/微信 登录页，停手不代登（等用户本人处理）")
            steps.append("login_veto")
            return dict(ok=False, steps=steps, tries=i, alert="login_page",
                        img=im, sec=round(time.time() - t0, 1), clean=ev, taps=taps)
        if plan["step"] == "update_veto":
            log("  ⛔ 画面上是版本更新弹窗，停手（不自动点大版本更新，等用户决定）")
            steps.append("update_veto")
            return dict(ok=False, steps=steps, tries=i, alert="update_page",
                        img=im, sec=round(time.time() - t0, 1), clean=ev, taps=taps)
        if plan["step"] == "consent_veto":
            log("  ⛔ 画面上是「同意/不同意」协议框，停手（点同意要用户本人来）")
            steps.append("consent_veto")
            return dict(ok=False, steps=steps, tries=i, alert="consent_page",
                        img=im, sec=round(time.time() - t0, 1), clean=ev, taps=taps)
        if allow is not None and plan["step"] not in allow:
            # 这一级不在调用方允许的范围内：别再往下走，把画面留给调用方处理
            steps.append("skip:" + str(plan["step"]))
            break
        if i >= int(tries):
            break
        if plan["action"] == "tap":
            log(f"  挡屏 → {plan['step']}（{plan.get('kind')}）@{plan['x']},{plan['y']} {note}")
            shell().tap(plan["x"], plan["y"], wait=1.2)
            taps.append([plan["x"], plan["y"]])
        elif plan["action"] == "back":
            log(f"  挡屏 → {plan['step']}（BACK） {note}")
            shell().key(4, wait=1.2)
            taps.append(["BACK"])
        else:
            steps.append("stuck")
            break
        steps.append(plan["step"])
        im = grab()
    ev = frame_clean(im)
    out = dict(ok=bool(ev["clean"]), steps=steps, tries=i, taps=taps, img=im, clean=ev,
               sec=round(time.time() - t0, 1), alert=None)
    if not out["ok"] and evidence:
        out["alert"] = "blocker_unresolved"
        try:
            os.makedirs(shot_dir, exist_ok=True)
            p = os.path.join(shot_dir, "blocker_%s.jpg" % time.strftime("%Y%m%d-%H%M%S"))
            if im is not None:
                cv2.imwrite(p, im, [int(cv2.IMWRITE_JPEG_QUALITY), 82])
            out["shot"] = p
        except Exception as e:
            out["shot_err"] = "%s: %s" % (type(e).__name__, e)
        log(f"  ⚠ {int(tries)} 级阶梯走完画面还是没干净（{ev['why']}），留下证据 {out.get('shot')}")
    elif not out["ok"]:
        log(f"  （阶梯没清干净就收手：{ev['why']}，note={note}，不留证据）")
    else:
        log(f"  挡屏已清（{('/'.join(steps) or '本来就干净')}，{out['sec']}s） {note}")
    return out


def find_bubbles(img=None):
    """内存后端里「要收的地方」= 标定表里的 17 个采集点，不是看图找气泡。

    返回形状和 coc_patrol2.find_bubbles 一致 (kind, x, y, score)，kind 用
    gold/elixir/dark（OCR 那版用 coin/elixir/dark），出屏的点不返回。
    """
    T = calibrate(img if img is not None else grab())
    pts, _dis = collect_points(T)
    out = [(k, x, y, 1.0) for (k, x, y) in [p[:3] for p in pts if len(p) == 3]]
    log(f"采集点 {len(out)}/{len(pts)} 可见（按标定表 + 镜头变换）")
    return out


# ---------------------------------------------------------------- 进村 / 弹层
def dismiss_promo(img=None, tries=3):
    """关掉盖住村庄的全屏弹层，返回关完之后的画面（现在就是通用阶梯 clear_blocker）。

    以前这里是「压暗 + 命中推广文案（前往查看/公共频道/城镇广场/欢迎来到）」的一套
    文案判据 + 固定关闭点 (1938,120)：文案一换（联赛公告页、专属礼包、建筑和英雄）
    就整套失效，漏下去就是整轮点击全砸在弹层上。现在文案判据全部拆掉，改成阶梯，
    名字留着只是因为 enter_village / CLI 还在用。
    """
    out = clear_blocker(img, tries=max(1, tries), note="dismiss_promo")
    return out.get("img") if out.get("img") is not None else img


def enter_village(max_steps=25, warmup=16):
    """进村 + 再把挡屏清干净。

    coc_patrol2 的 classify() 靠底栏「建造/战斗」认村庄，被弹层盖住时也照样
    判成村庄，所以这里补一步：进村之后再走一遍阶梯。
    """
    img = _ocr.enter_village(max_steps=max_steps, warmup=warmup)
    if img is None:
        return None
    return dismiss_promo(img)


# ---------------------------------------------------------------- 收集
def collect(img=None, dry=False, cal=None, T=None):
    """走一遍 17 个采集点，逐点读内存判断有没有收到东西。

    返回 (before, after, ok, items)：items 是逐点的点击记录（含 offscreen 与 Δ），
    巡检入口直接写进 meta.json 给看板看。判据不是「画面变了」而是「这项资源涨了没有」，
    所以圣水满仓时不会误报成功，点空了也不会算成收到。

    T 可以传外面已经解好的镜头变换（巡检主循环刚算过，重复算一遍白花一秒多）。
    """
    t0 = time.time()
    if img is None:
        img = grab()
    before = read_res_vote(3)
    global COLLECT_EPOCH
    COLLECT_EPOCH = ADDR_EPOCH      # 收集中途地址又换过的话，前后读数不是同一个地址的
    log(f"内存读数 收取前 {before}")
    w = read_workers(img)
    star = read_star(img)
    T = T or calibrate(img)
    pts, dis = collect_points(T, cal)
    dis = safe_dismiss(img, dis)
    log(f"采集点 {len([p for p in pts if len(p) == 3])}/{len(pts)} 可见 | "
        f"dismiss {dis or '找不到干净空地（这一轮不点它）'}")
    items, ok = [], 0
    if dry:
        log("dry：只算点位不点击")
        for item in pts:
            if len(item) == 4:
                items.append({"type": item[0], "x": item[1], "y": item[2],
                              "skip": "offscreen"})
            else:
                items.append({"type": item[0], "x": item[1], "y": item[2], "delta": None})
    else:
        cur = read_all() or {"gems": 0, "gold": before["gold"],
                             "elixir": before["elixir"], "dark": before["dark"]}
        for i, item in enumerate(pts):
            if len(item) == 4:
                items.append({"type": item[0], "x": item[1], "y": item[2],
                              "skip": "offscreen"})
                continue
            k, x, y = item
            # 采集前瞄一眼画面干不干净：弹层/面板挡着的话这一下就点它身上了
            # （实测「专属礼包」在采集途中反复冒出来，一轮 12 个点全打空；
            #   上一个点没点到气泡而是点到建筑上时，面板底部的「升级」按钮就在采集点附近，
            #   不关掉的话下一手可能直接点在升级上，绕过所有上限校验）。
            # 判据和动作都来自阶梯（blocker_plan）：这里只多一件事——「点空地」这一级
            # 不做复判（点一下面板就没了，复判要再抓一帧，17 个采集点上白花 40 秒）。
            try:
                _im = grab()
                if _im is not None:
                    _plan = blocker_plan(_im)
                    if not _plan["clean"]:
                        if _plan["step"] == "login_veto":
                            log("  ⛔ 采集途中掉到 QQ/微信 登录页或协议框，停手")
                            break
                        if _plan["step"] == "tap_ground":
                            shell().tap(_plan["x"], _plan["y"], wait=0.35)
                        else:
                            _blk = clear_blocker(_im, tries=2, note="collect")
                            if _blk.get("alert") == "login_page":
                                log("  ⛔ 采集途中掉到 QQ/微信 登录页或协议框，停手")
                                break
            except Exception:
                pass
            shell().tap(x, y, wait=0.40)
            nxt = read_all() or cur
            d = nxt[k] - cur[k]
            if dis:
                shell().tap(*dis, wait=0.22)  # 没气泡时点到建筑 → 点的这一下把面板关掉
            if d > 0:
                ok += 1
            items.append({"type": k, "x": x, "y": y, "delta": d})
            log(f"  [{i + 1}/{len(pts)}] {k} ({x},{y}) Δ={d}")
            cur = nxt
            if time.time() - t0 > 240:
                log("时间到，停止收集")
                break
    after = read_res_vote(3)
    if not dry:                 # dry 一次点击都不发（面板守卫也会点空地，这里跳过）
        clear_panels()
    gain = {k: (after[k] - before[k]) if (after.get(k) is not None
                                         and before.get(k) is not None) else None
            for k in ("gold", "elixir", "dark")}
    log(f"内存读数 收取后 {after} | 收到 {ok}/{len([p for p in pts if len(p) == 3])} | 增量 {gain}")
    visible = len([p for p in pts if len(p) == 3])
    if ok == 0 and not any((v or 0) > 0 for v in gain.values()) and (dry or visible >= 5):
        # 一个点都没涨：要么矿真空，要么地址不准。用画面读数核一下。
        # dry 一轮一个点都不点、永远零增量，更要拿画面核一遍地址：2026-12-21 01:18
        # 那次 dry 验证轮就是这么把一个假地址（8,388,736 / 344,064 / 4）存成了种子，
        # 之后连错 5 轮。核对不上就把种子也丢掉，免得下一轮拿垃圾当验收目标。
        bad = check_against_ocr(after)
        if bad:
            log(f"⚠ 内存读数和画面读数不一致 {bad}，判定地址失效")
            invalidate("round_zero_gain_ocr_mismatch", drop_sample=True)
        elif bad == []:
            log("⚠ 一个点都没收到%s；读数与画面一致，地址没问题"
                % ("（dry 本来就不点）" if dry else "（矿可能是空的）"))
        else:
            log("⚠ 一个点都没收到；画面读数也用不上，没法核对地址")
    remember_sample(after)
    return before, after, ok, items


# ---------------------------------------------------------------- 升级
# 英雄不进内存建筑池（它们挂在 Hero Hall 下面，池里只有 Hero Hall 这个壳子），
# 所以 discover_upgrade_targets 永远选不到它们。但英雄升级**不占工人**——
# 工人的槽位只给建筑用，英雄花的是自己的恢复时间。钱紧、工人全忙的时候，
# 升英雄是唯一不浪费产能的花钱方式，而暗黑重油平时根本花不出去。
HERO_NAMES = ("野蛮人之王", "弓箭女皇", "大守护者", "皇家冠军", "小王子",
              "Barbarian King", "Archer Queen", "Grand Warden",
              "Royal Champion", "Minion Prince", "英雄大厅")


def hero_upgrade(res=None, dry=False, max_price=None):
    """从「建筑和英雄」列表里挑一个付得起的英雄升掉。

    走的是列表路径而不是内存池：池里没英雄。先把列表读出来筛出英雄，
    再把选中那一条交给 upgrade_from_list（它负责点击、确认、内存核对扣费）。
    没英雄可升（列表里没有 / 都买不起）就返回 None，顺手把面板收干净。
    """
    items = []
    # 工人必须在开列表之前读：列表面板会盖住右下角的「空闲/总数」，开了就读不到（
    # 实测返回 (None, None)，后面那条「工人全忙就跳过」的守卫等于没写）。
    wk = read_workers(grab())
    try:
        im = _ocr.open_build_list()
        if im is not None:
            items = _ocr.read_build_list(im) or []
    except Exception as e:
        log(f"  [hero] 读列表失败: {type(e).__name__}")

    def _close():
        try:
            _ocr.clear_panels()
        except Exception:
            pass

    # 英雄升级是占工人的（2024-10 TH17 起改的，以前不占）。工人全忙时点「升级」
    # 会弹「所有建筑工人都很忙！立刻完成建筑工人手上的一项工作…？」两个按钮
    # （宝石 / 建筑工人药水），那个弹窗还会被 upgrade_from_list 当成确认框误点，
    # 点完弹窗消失、外层判「已确认」，但暗黑一分没扣——12-11 那轮就是这么假的。
    # 所以先查工人，0 空闲就根本不点。
    if wk and wk[0] is not None and wk[0] <= 0:
        log(f"  [hero] 工人全忙（{wk[0]}/{wk[1]}），英雄升级要占工人，跳过")
        _close()
        return None

    heroes = [i for i in items if any(h in (i.get("name") or "") for h in HERO_NAMES)]
    if not heroes:
        log("  [hero] 列表里没有英雄条目")
        _close()
        return None

    res0 = res or read_res_vote(2)
    bal = {"gold": (res0 or {}).get("gold") or 0,
           "elixir": (res0 or {}).get("elixir") or 0,
           "dark": (res0 or {}).get("dark") or 0}
    pick = None
    for h in sorted(heroes, key=lambda i: i["price"]):
        if h["price"] > bal.get(h["kind"], 0) * 0.9:   # 留 10% 底，别花到见底
            continue
        if max_price and h["price"] > max_price:
            continue
        pick = h
        break
    if pick is None:
        log(f"  [hero] 都买不起：{[(h['name'], h['price'], h['kind']) for h in heroes]} | "
            f"余额 g={bal['gold']:,} e={bal['elixir']:,} d={bal['dark']:,}")
        _close()
        return None
    if dry:
        log(f"  [hero] dry：选中 {pick['name']} {pick['price']:,}（{pick['kind']}）")
        _close()
        return dict(ok=False, dry=True, name=pick.get("name"),
                    price=pick.get("price"), currency=pick.get("kind"))
    log(f"  [hero] 升 {pick['name']} {pick['price']:,}（{pick['kind']}）")
    # kinds 必须带上 dark：upgrade_from_list 默认只认 gold/elixir，
    # 不传它会把英雄（暗黑）当不合法候选过滤掉，日志里表现出来就是「候选 []」。
    return upgrade_from_list(items=[pick], res=res0, dry=False, max_price=max_price,
                             kinds=("gold", "elixir", "dark"))


def upgrade_from_list(max_price=None, kinds=("gold", "elixir"), dry=False,
                      items=None, res=None, w0=None):
    """挑一条付得起的升掉。签名和 OCR 那版一致，区别在「预算」和「有没有成功」都看内存。

    - 预算 = 内存读到的当前值（逐位精确），不用 OCR 投票；
    - dry=True 只挑不点，用来验证升级路径（会花钱，实测一律 dry）；
    - 真点的部分复用 coc_patrol2 的列表点击流程（面板守卫只有一份实现），
      点完再读内存核对扣款：扣到个位才算成功。
    """
    res0 = res if (res and res.get("gold")) else read_res_vote(3)
    if not res0 or res0.get("gold") is None:
        log("  读不到内存资源，放弃升级")
        return None
    w_start = w0 or read_workers(grab())
    if items is None:
        im = open_build_list()
        items = read_build_list(im) if im is not None else []
    if not items:
        log("  读不到建筑列表")
        clear_panels()
        return None

    budget = {"gold": res0.get("gold") or 0, "elixir": res0.get("elixir") or 0,
              "dark": res0.get("dark") or 0}
    pool = [i for i in items if i.get("kind") in kinds]
    pool.sort(key=lambda i: i["price"])
    log(f"  内存预算 g={budget['gold']:,} e={budget['elixir']:,} d={budget['dark']:,} | "
        f"候选 {[(i['name'], i['price'], i['kind']) for i in pool[:3]]}")
    picked = None
    for it in pool:
        if max_price and it["price"] > max_price:
            continue
        if it["price"] > budget.get(it["kind"], 0) * 0.9:
            continue
        picked = it
        break
    if picked is None:
        log("  没有付得起的项目")
        clear_panels()
        return None
    if dry:
        log(f"  dry：选中 {picked['name']} {picked['price']:,}（{picked['kind']}），不点击")
        clear_panels()
        return picked, w_start, w_start

    before = read_res_vote(2)
    got = _ocr.upgrade_from_list(max_price=max_price, kinds=kinds, dry=False,
                                 items=[picked], res=res0, w0=w_start)
    after = read_res_until(3, tries=4, gap=1.2)
    cur = after.get(picked["kind"]), before.get(picked["kind"])
    spent = (cur[1] - cur[0]) if (cur[0] is not None and cur[1] is not None) else None
    if spent is not None and spent >= picked["price"] * 0.9:
        log(f"  内存确认扣费 {picked['kind']} {spent:,}（报价 {picked['price']:,}）")
        w1 = read_workers(grab())
        remember_sample(after)
        out = dict(picked, paid={picked["kind"]: spent}, spent=spent, after=after)
        return out, w_start, w1
    log(f"  内存没看到扣费（spent={spent}，OCR 结果={bool(got)}），按失败处理")
    clear_panels()
    return None


# ---------------------------------------------------------------- CLI
def main():
    args = sys.argv[1:]
    cmd = args[0] if args else "read"
    t0 = time.time()
    try:
        if cmd == "read":
            print(json.dumps(read_all(), ensure_ascii=False))
        elif cmd == "locate":
            ok = relocate()
            print(json.dumps({"ok": ok, "info": LOCATE_INFO, "state": load_state()},
                             ensure_ascii=False))
            return 0 if ok else 1
        elif cmd == "cold":
            # 一轮开始：唤醒解锁 → 没跑就拉起 → 等进村
            print(json.dumps(start_round(), ensure_ascii=False))
        elif cmd == "close":
            print(json.dumps(close_game(), ensure_ascii=False))
        elif cmd == "sleep":
            print(json.dumps(sleep_screen(), ensure_ascii=False))
        elif cmd == "power":
            print(json.dumps(power_state(), ensure_ascii=False))
        elif cmd == "village":
            k, j = village_probe()
            print(json.dumps({"kind": k, "text": j[:120]}, ensure_ascii=False))
        elif cmd == "shutdown":
            print(json.dumps(shutdown(), ensure_ascii=False))
        elif cmd == "calib":
            img = grab()
            T = calibrate(img)
            pts, dis = collect_points(T)
            print(json.dumps({"T": T, "dismiss": dis,
                              "visible": len([p for p in pts if len(p) == 3]),
                              "total": len(pts), "pts": [p[:3] for p in pts if len(p) == 3]},
                             ensure_ascii=False))
        elif cmd == "promo":
            init_capture()
            dismiss_promo()
            print(json.dumps({"ok": True}, ensure_ascii=False))
        elif cmd == "collect":
            init_capture()
            dismiss_promo()
            before, after, ok, items = collect(dry="--dry" in args)
            print(json.dumps({"before": before, "after": after, "ok": ok,
                              "items": items, "dur_s": round(time.time() - t0, 1)},
                             ensure_ascii=False))
        elif cmd == "upgrade":
            print(json.dumps(upgrade_from_list(max_price=3_000_000,
                                               dry="--dry" in args or True),
                             ensure_ascii=False, default=str))
        else:
            print(__doc__)
            return 2
    finally:
        print(f"[{time.time() - t0:.1f}s]", file=sys.stderr)
        close_capture()
        close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
