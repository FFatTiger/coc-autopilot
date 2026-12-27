#!/usr/bin/env python3
"""部落冲突国服 QQ 登录态到期自动续期模块。

背景：腾讯 MSDK 保存的 QQ pay_token 固定 6.5 天过期，到期后游戏冷启动会自己 logout()
退回「微信登录 / QQ 登录」首启页（见 coc_login_age.py）。
用户已授权：到期退回登录页时，自动勾选协议并走本机 QQ 一键登录与授权续期；
但遇到密码、短信验证码、扫码、滑块/安全验证或超步数/超时仍未回到游戏时，立即停手报警，
绝不盲目重试。

已知真机流程（2026-12-27 SM-G9500 实录）：
  1. CoC 登录页（横屏 2220×1080）：勾选左下浅色协议复选框 → 点「QQ登录」。
  2. QQ LoginActivity（竖屏 1080×2220）：若 QQ 未保持登录，勾选下方协议圆圈 → 点蓝色「一键登录」。
  3. QQ 9.0.90 测试版弹窗：会在独立 Task/Stack 弹出 NotificationActivity（「体验活动已结束…退出」），
     挡住 CoC Task 里的 PublicFragmentActivityForOpenSDK；按 BACK/点外部无效，点「退出」会杀掉 QQ。
     正确绕过：解析 dumpsys activity activities，用非 root shell 执行
     `am stack move-task <coc_task_id> <top_stack_id> true` 把授权页拉回顶层。
  4. QQ OAuth 授权页（PublicFragmentActivityForOpenSDK，最多 3 步）：依次点「同意」/「确认」/「同意」。
  5. 自动切回 GameAppTencent，加载后进村（可能带「首领，欢迎回来！」弹窗，交回冷启动/清挡屏处理）。
"""
import re
import time

import cv2
import numpy as np

PKG = "com.tencent.tmgp.supercell.clashofclans"
QQ_PKG = "com.tencent.mobileqq"

# 一旦命中任何需要人工验证的字样，立刻中止，绝不乱点
MANUAL_WORDS = (
    "输入密码", "忘记密码", "账号密码登录", "找回密码", "密码登录",
    "短信验证", "获取验证码", "输入验证码", "短信登录", "手机验证码",
    "扫码登录", "扫描二维码", "二维码登录", "扫码验证",
    "滑动验证", "滑块", "拼图", "安全验证", "向右拖动", "拖动下方滑块",
    "请完成安全验证", "人脸验证", "图形验证码",
)

# QQ OAuth 授权页允许点击的确认按钮（精确匹配优先）
OAUTH_EXACT_BTNS = ("同意", "确认", "允许", "授权并登录", "同意并登录")
OAUTH_EXCLUDE = ("取消", "拒绝", "不同意", "切换", "退出", "协议", "指引", "隐私", "创建")

# 用于识别已回到游戏且不再是登录页的关键词
IN_GAME_HINTS = ("欢迎回来", "建造", "战斗", "收集", "商店", "进攻", "布阵", "村庄")
LOADING_HINTS = ("正在下载", "正在载入", "加载中", "正在连接")


def manual_hit(joined):
    """文本里是否出现需要人工介入的验证字样；命中返回该词，否则 None。"""
    if not joined:
        return None
    for w in MANUAL_WORDS:
        if w in joined:
            return w
    return None


def parse_coc_move_target(activities_txt):
    """解析 `dumpsys activity activities`，找把 CoC Task 拉到顶层所需的 (coc_task_id, top_stack_id)。

    示例片段：
      * TaskRecord{d8c8a00 #1101 A=com.tencent.mobileqq U=0 StackId=377 sz=1}
      * TaskRecord{ab864fe #1099 A=com.tencent.tmgp.supercell.clashofclans U=0 StackId=375 sz=4}
    返回 (1099, 377)；若找不到或 CoC 已在顶层栈里，返回 None。
    """
    if not activities_txt:
        return None
    pat = re.compile(r"TaskRecord\{[^}]*#(\d+)\s+A=([^\s}]+)[^}]*StackId=(\d+)")
    top_stack = None
    top_pkg = None
    coc_task = None
    coc_stack = None
    for m in pat.finditer(activities_txt):
        tid, aff, sid = int(m.group(1)), m.group(2), int(m.group(3))
        if top_stack is None:
            top_stack = sid
            top_pkg = aff
        if PKG in aff and coc_task is None:
            coc_task = tid
            coc_stack = sid
    if coc_task is None or top_stack is None:
        return None
    if coc_stack == top_stack and PKG in (top_pkg or ""):
        return None
    return coc_task, top_stack


def _is_coc_login(joined):
    if not joined:
        return False
    return "QQ登录" in joined or ("QQ" in joined and "微信登录" in joined)


def _is_qq_beta_popup(joined, focus_str):
    if "NotificationActivity" in (focus_str or ""):
        return True
    return bool(joined and "测试版本" in joined and "体验活动" in joined and "退出" in joined)


def _is_qq_oneclick(joined):
    return bool(joined and "一键登录" in joined)


def _is_qq_oauth(joined, focus_str):
    if _is_coc_login(joined) or _is_qq_oneclick(joined) or _is_qq_beta_popup(joined, focus_str):
        return False
    f = focus_str or ""
    if "PublicFragmentActivityForOpenSDK" in f or "AgentActivity" in f:
        return True
    return bool(joined and ("申请使用" in joined or "授权登录" in joined))


def locate_coc_checkbox(img, toks):
    """定位 CoC 登录页左下协议勾选框，返回 (cx, cy, checked)。

    用「已经仔细阅读 / 许可及服务协议」文字的 y 定位搜索带，在左侧找浅米色方块
    （低饱和高亮）；方块内出现绿色像素则视为已勾选。
    """
    h, w = img.shape[:2]
    ag = [t for t in (toks or []) if "已经仔细阅读" in t.get("t", "") or "许可及服务协议" in t.get("t", "")]
    ay = int(ag[0]["y"]) if ag else int(h * 0.65)
    y1 = max(0, ay - int(h * 0.05))
    y2 = min(h, ay + int(h * 0.075))
    x1 = max(0, int(w * 0.18))
    x2 = min(w, int(w * 0.26))
    roi = img[y1:y2, x1:x2]
    if roi.size > 0:
        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        beige = (hsv[:, :, 2] > 160) & (hsv[:, :, 1] < 50)
        green = (hsv[:, :, 0] > 35) & (hsv[:, :, 0] < 85) & (hsv[:, :, 1] > 80) & (hsv[:, :, 2] > 80)
        ys, xs = np.where(beige)
        if len(xs) > 500:
            return int(x1 + xs.mean()), int(y1 + ys.mean()), bool(int(green.sum()) > 120)
    return int(w * 0.219), int(h * 0.668), False


def locate_coc_qq_btn(img, toks):
    """定位 CoC 登录页「QQ登录」按钮中心 (x, y)。"""
    h, w = img.shape[:2]
    qq = [t for t in (toks or []) if "QQ" in t.get("t", "") and "登录" in t.get("t", "")]
    if qq:
        return int(qq[0]["x"]), int(qq[0]["y"])
    # OCR 偶尔把 QQ 和 登录 拆开
    qq_only = [t for t in (toks or []) if t.get("t", "").strip().upper() == "QQ" and t.get("x", 0) > w * 0.45]
    if qq_only:
        return int(qq_only[0]["x"]) + 40, int(qq_only[0]["y"])
    return int(w * 0.620), int(h * 0.566)


def locate_qq_oneclick(img, toks):
    """定位 QQ 一键登录页的「一键登录」按钮与下方协议勾选圆圈。

    返回 ((btn_x, btn_y), (chk_x, chk_y, checked))。
    """
    h, w = img.shape[:2]
    btn = [t for t in (toks or []) if "一键登录" in t.get("t", "")]
    if btn:
        bx, by = int(btn[0]["x"]), int(btn[0]["y"])
    else:
        # 兜底：找页面中部的蓝色长条按钮
        b, g, r = img[:, :, 0], img[:, :, 1], img[:, :, 2]
        blue = (b > 180) & (r < 60) & (g > 80)
        ys, xs = np.where(blue)
        if len(xs) > 10000:
            bx, by = int(xs.mean()), int(ys.mean())
        else:
            bx, by = int(w * 0.50), int(h * 0.543)

    ag = [t for t in (toks or []) if "已阅读" in t.get("t", "") or "服务协议" in t.get("t", "")]
    ay = int(ag[0]["y"]) if ag else by + int(h * 0.060)
    y1 = max(0, ay - int(h * 0.015))
    y2 = min(h, ay + int(h * 0.015))
    x1 = max(0, int(w * 0.18))
    x2 = min(w, int(w * 0.265))
    roi = img[y1:y2, x1:x2]
    cx, cy, checked = int(w * 0.238), ay, False
    if roi.size > 0:
        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        ring = gray > 60
        blue_chk = (roi[:, :, 0] > 170) & (roi[:, :, 2] < 70)
        ys, xs = np.where(ring)
        if len(xs) > 20:
            cx, cy = int(x1 + xs.mean()), int(y1 + ys.mean())
        checked = bool(int(blue_chk.sum()) > 120)
    return (bx, by), (cx, cy, checked)


def locate_oauth_confirm(img, toks):
    """定位 QQ OAuth 授权页的确认/同意按钮，返回 (x, y, label) 或 None。"""
    h = img.shape[0]
    min_y = int(h * 0.45)
    exact = [t for t in (toks or [])
             if t.get("y", 0) >= min_y and t.get("t", "").strip() in OAUTH_EXACT_BTNS]
    if exact:
        exact.sort(key=lambda t: t.get("y", 0))
        b = exact[-1]
        return int(b["x"]), int(b["y"]), b["t"].strip()
    fuzzy = []
    for t in (toks or []):
        txt = t.get("t", "").strip()
        if t.get("y", 0) < min_y or not txt or len(txt) > 8:
            continue
        if any(ex in txt for ex in OAUTH_EXCLUDE):
            continue
        if any(ok in txt for ok in ("同意", "确认", "授权")):
            fuzzy.append(t)
    if fuzzy:
        fuzzy.sort(key=lambda t: t.get("y", 0))
        b = fuzzy[-1]
        return int(b["x"]), int(b["y"]), b["t"].strip()
    return None


def is_back_in_game(img, toks, focus_str):
    """是否已经回到部落冲突并且离开了登录页（进入村庄或游戏内弹窗，而非加载黑屏）。"""
    joined = " ".join(t.get("t", "") for t in (toks or []))
    if _is_coc_login(joined) or _is_qq_oneclick(joined) or _is_qq_oauth(joined, focus_str) or _is_qq_beta_popup(joined, focus_str):
        return False
    f = focus_str or ""
    if f and "GameAppTencent" not in f:
        return False
    if img is None or img.shape[1] <= img.shape[0]:
        return False
    if any(w in joined for w in LOADING_HINTS):
        return False
    try:
        mean = float(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).mean())
    except Exception:
        mean = 0.0
    if mean < 45 and not any(len(t.get("t", "")) >= 2 for t in (toks or [])):
        return False
    if any(w in joined for w in IN_GAME_HINTS):
        return True
    # 右上角出现 ≥5 位资源数字也说明已进村
    digits = sum(len("".join(c for c in t.get("t", "") if c.isdigit()))
                 for t in (toks or []) if t.get("y", 0) < 260 and t.get("x", 0) >= 1600)
    if digits >= 5:
        return True
    return False


class DeviceOps:
    """真机操作封装：挂接 coc_backend_mem 与 coc_patrol2；离线测试可传 mock ops 替换。"""

    def __init__(self, mem=None, ocr_mod=None):
        if mem is None:
            import coc_backend_mem as mem
        if ocr_mod is None:
            import coc_patrol2 as ocr_mod
        self.mem = mem
        self.ocr_mod = ocr_mod

    def grab(self):
        # 竖屏授权页用 adb exec-out screencap 直接抓，避免旧缓存或横屏假设
        raw = self.mem._adb(["exec-out", "screencap", "-p"], timeout=20).stdout
        if not raw:
            return None
        return cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)

    def ocr(self, img):
        return self.ocr_mod.ocr_all(img)

    def tap(self, x, y):
        self.mem._shx(f"input tap {int(x)} {int(y)}", timeout=15)

    def focus(self):
        return self.mem._shx("dumpsys window | grep mCurrentFocus= | tail -2", timeout=15)

    def activities(self):
        return self.mem._shx("dumpsys activity activities | grep -E 'Hist #|Run #|TaskRecord' | head -30",
                             timeout=15)

    def move_task_front(self, task_id, stack_id):
        # 必须走非 root 的 shell 用户（_shx）：root 域里调 am 会 Failed transaction
        return self.mem._shx(f"am stack move-task {int(task_id)} {int(stack_id)} true", timeout=15)

    def sleep(self, sec):
        time.sleep(sec)

    def now(self):
        return time.time()


def run_relogin(ops=None, timeout=90, max_steps=12, log_fn=None):
    """执行一次有界的 QQ 自动重登与授权续期。

    返回 dict(ok, reason, steps, actions, sec, focus, text)：
      - ok=True：已回到 GameAppTencent 且离开登录页（村庄或欢迎回来弹窗）
      - ok=False：命中人工验证 / 卡住 / 超步数 / 超时，调用方应写 coc_login_stale.json 并停手
    """
    ops = ops or DeviceOps()
    log = log_fn or (lambda msg: None)
    t0 = ops.now()
    deadline = t0 + float(timeout)
    steps = []
    actions = 0
    coc_login_tries = 0
    qq_oneclick_tries = 0
    beta_move_tries = 0
    last_focus = ""
    last_text = ""

    def finish(ok, reason):
        return dict(
            ok=ok,
            reason=reason,
            steps=steps,
            actions=actions,
            sec=round(max(0.0, ops.now() - t0), 1),
            focus=last_focus.replace("\n", " ").strip()[:160],
            text=last_text[:240],
        )

    while ops.now() < deadline:
        img = ops.grab()
        last_focus = ops.focus() or ""
        if img is None:
            ops.sleep(1.5)
            continue
        try:
            toks = ops.ocr(img) or []
        except Exception:
            toks = []
        joined = " ".join(t.get("t", "") for t in toks)
        last_text = joined

        # 0) 人工验证红线：密码 / 短信验证码 / 扫码 / 滑块，立刻停手
        mhit = manual_hit(joined)
        if mhit:
            steps.append(f"abort:manual:{mhit}")
            log(f"  ⛔ QQ 自动续期中止：出现人工验证「{mhit}」")
            return finish(False, f"manual_required:{mhit}")

        # 1) QQ 测试版弹窗（独立 Task 挡在授权页上面）：切 CoC Task 到顶层，绝不点「退出」
        if _is_qq_beta_popup(joined, last_focus):
            if beta_move_tries >= 2:
                steps.append("abort:qq_beta_stuck")
                log("  ⛔ QQ 测试版弹窗切栈 2 次仍未绕开，停手")
                return finish(False, "qq_beta_popup_stuck")
            if actions >= max_steps:
                return finish(False, "max_steps")
            acts = ops.activities() or ""
            target = parse_coc_move_target(acts)
            if not target:
                steps.append("abort:qq_beta_no_task")
                log("  ⛔ QQ 测试版弹窗无法解析 CoC Task，停手")
                return finish(False, "qq_beta_popup_no_task")
            tid, sid = target
            log(f"  QQ 测试版弹窗挡屏 → am stack move-task {tid} {sid} true")
            ops.move_task_front(tid, sid)
            beta_move_tries += 1
            actions += 1
            steps.append(f"move_task:{tid}->{sid}")
            ops.sleep(1.5)
            continue

        # 2) QQ 一键登录页
        if _is_qq_oneclick(joined):
            if qq_oneclick_tries >= 2:
                steps.append("abort:qq_oneclick_stuck")
                log("  ⛔ QQ 一键登录点了 2 次仍停在原页，停手")
                return finish(False, "qq_oneclick_stuck")
            if actions >= max_steps:
                return finish(False, "max_steps")
            (bx, by), (cx, cy, checked) = locate_qq_oneclick(img, toks)
            if not checked and qq_oneclick_tries == 0:
                log(f"  QQ 一键登录：勾选协议 @({cx},{cy})")
                ops.tap(cx, cy)
                actions += 1
                steps.append(f"qq_check:({cx},{cy})")
                ops.sleep(0.8)
            if actions >= max_steps:
                return finish(False, "max_steps")
            log(f"  QQ 一键登录：点「一键登录」@({bx},{by})")
            ops.tap(bx, by)
            qq_oneclick_tries += 1
            actions += 1
            steps.append(f"qq_oneclick:({bx},{by})")
            ops.sleep(2.5)
            continue

        # 3) QQ OAuth 授权页（可能连续 1~3 页：头像昵称 → VIP/会员 → 游戏资料）
        if _is_qq_oauth(joined, last_focus):
            btn = locate_oauth_confirm(img, toks)
            if btn:
                if actions >= max_steps:
                    return finish(False, "max_steps")
                bx, by, label = btn
                log(f"  QQ 授权页：点「{label}」@({bx},{by})")
                ops.tap(bx, by)
                actions += 1
                steps.append(f"oauth:{label}:({bx},{by})")
                ops.sleep(2.5)
                continue
            ops.sleep(1.5)
            continue

        # 4) CoC 登录页（横屏：勾选协议 + 点「QQ登录」）
        if _is_coc_login(joined):
            if coc_login_tries >= 2:
                steps.append("abort:coc_login_stuck")
                log("  ⛔ CoC 登录页点 QQ 登录 2 次仍未跳走，停手")
                return finish(False, "coc_login_stuck")
            if actions >= max_steps:
                return finish(False, "max_steps")
            cx, cy, checked = locate_coc_checkbox(img, toks)
            qx, qy = locate_coc_qq_btn(img, toks)
            if not checked and coc_login_tries == 0:
                log(f"  CoC 登录页：勾选协议 @({cx},{cy})")
                ops.tap(cx, cy)
                actions += 1
                steps.append(f"coc_check:({cx},{cy})")
                ops.sleep(0.8)
            if actions >= max_steps:
                return finish(False, "max_steps")
            log(f"  CoC 登录页：点「QQ登录」@({qx},{qy})")
            ops.tap(qx, qy)
            coc_login_tries += 1
            actions += 1
            steps.append(f"coc_qq:({qx},{qy})")
            ops.sleep(2.5)
            continue

        # 5) 已经回到游戏并离开登录页（进村或欢迎回来弹窗）
        if actions > 0 and is_back_in_game(img, toks, last_focus):
            steps.append("entered_game")
            log(f"  ✓ QQ 自动续期完成，已回到游戏（{actions} 步，{ops.now() - t0:.1f}s）")
            return finish(True, "entered_game")

        # 过渡/加载帧（AssistActivity / AgentActivity / 游戏正在下载）
        ops.sleep(1.5)

    steps.append("abort:timeout")
    log(f"  ⛔ QQ 自动续期超时（{timeout}s，已执行 {actions} 步），停手")
    return finish(False, "timeout")
