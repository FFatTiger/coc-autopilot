#!/usr/bin/env python3
"""离线自测：验证部落冲突到期自动 QQ 续期模块（coc_relogin_qq.py），不碰手机。

跑法（项目目录下）：
  /home/claude/.venvs/u2venv/bin/python tools/relogin_qq_selftest.py

两部分：
  1. 真实抓帧识别与定位验证（若样本目录存在）：拿 2026-12-27 真机全流程 9 张截图
     验证每一步的页面识别、按钮/勾选框坐标、以及「绝不误触人工验证/退出」。
  2. Mock 状态机全路径验证：含 QQ 测试版 NotificationActivity 切栈绕过、一键登录、
     3 步授权、已登 QQ 直进授权、密码/验证码/扫码/滑块人工中止、超时/卡住中止。
"""
import os
import sys

import cv2
import numpy as np

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import coc_relogin_qq as rq  # noqa: E402

SAMPLE_DIR = os.environ.get(
    "COC_RELOGIN_SAMPLES",
    "/home/claude/.hob/assistants/hacker/work/qq_relogin_samples",
)

DUMPSYS_BETA = """
    * TaskRecord{d8c8a00 #1101 A=com.tencent.mobileqq U=0 StackId=377 sz=1}
      * Hist #0: ActivityRecord{7a69f3d u0 com.tencent.mobileqq/.activity.NotificationActivity t1101}
    * TaskRecord{ab864fe #1099 A=com.tencent.tmgp.supercell.clashofclans U=0 StackId=375 sz=4}
      * Hist #3: ActivityRecord{a5100dc u0 com.tencent.mobileqq/com.tencent.open.agent.PublicFragmentActivityForOpenSDK t1099}
      * Hist #0: ActivityRecord{ee57713 u0 com.tencent.tmgp.supercell.clashofclans/com.supercell.titan.tencent.GameAppTencent t1099}
"""

fails = []


def check(cond, msg):
    print(("  ✓ " if cond else "  ✗ ") + msg)
    if not cond:
        fails.append(msg)


def _blank(h, w, val=120):
    return np.full((h, w, 3), val, dtype=np.uint8)


class MockOps:
    """按预设帧序列驱动 run_relogin，不依赖真机和 OCR 模型。"""

    def __init__(self, frames, activities=DUMPSYS_BETA):
        # frames: list of dict(img, toks, focus, advance_on=("tap"|"move"|"any"))
        self.frames = list(frames)
        self.idx = 0
        self.t = 1000.0
        self.taps = []
        self.moves = []
        self._activities = activities

    def _cur(self):
        return self.frames[min(self.idx, len(self.frames) - 1)]

    def grab(self):
        return self._cur()["img"]

    def ocr(self, img):
        return self._cur()["toks"]

    def focus(self):
        return self._cur().get("focus", "")

    def activities(self):
        return self._cur().get("activities", self._activities)

    def tap(self, x, y):
        self.taps.append((self.idx, x, y))
        adv = self._cur().get("advance_on", "tap")
        if adv in ("tap", "any") and self.idx < len(self.frames) - 1:
            # 若同一页需要先点勾选框再点登录按钮，按 need_taps 控制何时翻页
            need = self._cur().get("need_taps", 1)
            done = sum(1 for i, _, _ in self.taps if i == self.idx)
            if done >= need:
                self.idx += 1

    def move_task_front(self, task_id, stack_id):
        self.moves.append((self.idx, task_id, stack_id))
        adv = self._cur().get("advance_on", "move")
        if adv in ("move", "any") and self.idx < len(self.frames) - 1:
            self.idx += 1

    def sleep(self, sec):
        self.t += float(sec)
        if self._cur().get("advance_on") == "sleep" and self.idx < len(self.frames) - 1:
            self.idx += 1

    def now(self):
        return self.t


def test_real_samples():
    print(f"\n[1] 真实抓帧识别与定位验证（{SAMPLE_DIR}）")
    if not os.path.isdir(SAMPLE_DIR):
        print("  (跳过：样本目录不存在)")
        return
    import coc_patrol2 as p

    def load(name):
        path = os.path.join(SAMPLE_DIR, name)
        im = cv2.imread(path)
        assert im is not None, f"读不到 {path}"
        toks = p.ocr_all(im)
        joined = " ".join(t["t"] for t in toks)
        return im, toks, joined

    # relogin_1.jpg: CoC 登录页
    im1, t1, j1 = load("relogin_1.jpg")
    check(rq._is_coc_login(j1) and rq.manual_hit(j1) is None, "relogin_1.jpg 识别为 CoC 登录页且无人工验证词")
    cx, cy, chk = rq.locate_coc_checkbox(im1, t1)
    qx, qy = rq.locate_coc_qq_btn(im1, t1)
    check(450 <= cx <= 530 and 680 <= cy <= 760 and chk is False,
          f"CoC 协议复选框定位=({cx},{cy}) checked={chk}")
    check(1250 <= qx <= 1500 and 560 <= qy <= 660, f"CoC QQ登录按钮定位=({qx},{qy})")

    # relogin_2.png: QQ 一键登录页
    im2, t2, j2 = load("relogin_2.png")
    check(rq._is_qq_oneclick(j2) and rq.manual_hit(j2) is None, "relogin_2.png 识别为 QQ 一键登录页且无人工验证词")
    (bx, by), (qcx, qcy, qchk) = rq.locate_qq_oneclick(im2, t2)
    check(400 <= bx <= 680 and 1150 <= by <= 1260, f"QQ 一键登录按钮定位=({bx},{by})")
    check(220 <= qcx <= 290 and 1310 <= qcy <= 1365 and qchk is False,
          f"QQ 协议圆圈定位=({qcx},{qcy}) checked={qchk}")

    # relogin_3~5.png: QQ 测试版弹窗
    for fn in ("relogin_3.png", "relogin_4.png", "relogin_5.png"):
        im, t, j = load(fn)
        check(rq._is_qq_beta_popup(j, "") and rq.manual_hit(j) is None, f"{fn} 识别为 QQ 测试版弹窗（不走退出）")

    # relogin_6~8.png: QQ 3 步授权页
    expect_oauth = [
        ("relogin_6.png", "同意", (420, 660), (1640, 1760)),
        ("relogin_7.png", "确认", (420, 660), (1640, 1760)),
        ("relogin_8.png", "同意", (420, 660), (1600, 1720)),
    ]
    for fn, exp_lbl, (xlo, xhi), (ylo, yhi) in expect_oauth:
        im, t, j = load(fn)
        focus = "mCurrentFocus=Window{x u0 com.tencent.mobileqq/com.tencent.open.agent.PublicFragmentActivityForOpenSDK}"
        check(rq._is_qq_oauth(j, focus) and rq.manual_hit(j) is None, f"{fn} 识别为 QQ OAuth 授权页")
        btn = rq.locate_oauth_confirm(im, t)
        check(btn is not None and btn[2] == exp_lbl and xlo <= btn[0] <= xhi and ylo <= btn[1] <= yhi,
              f"{fn} 确认按钮={btn}")

    # relogin_final.png: 回到游戏欢迎回来页
    imf, tf, jf = load("relogin_final.png")
    focus_coc = "mCurrentFocus=Window{x u0 com.tencent.tmgp.supercell.clashofclans/com.supercell.titan.tencent.GameAppTencent}"
    check(rq.is_back_in_game(imf, tf, focus_coc), "relogin_final.png 识别为已回到游戏（离开登录页）")


def test_parse_and_state_machine():
    print("\n[2] 解析器与 Mock 状态机全路径验证")

    # parse_coc_move_target
    check(rq.parse_coc_move_target(DUMPSYS_BETA) == (1099, 377), "dumpsys 正确解析出 (coc_task=1099, top_stack=377)")
    already_top = "* TaskRecord{ab864fe #1099 A=com.tencent.tmgp.supercell.clashofclans U=0 StackId=375 sz=4}"
    check(rq.parse_coc_move_target(already_top) is None, "CoC 已在顶层栈时返回 None")
    check(rq.parse_coc_move_target("") is None, "空 dumpsys 返回 None")

    land = _blank(1080, 2220, 120)
    port = _blank(2220, 1080, 40)

    coc_focus = "mCurrentFocus=Window{1 u0 com.tencent.tmgp.supercell.clashofclans/com.supercell.titan.tencent.GameAppTencent}"
    qq_login_focus = "mCurrentFocus=Window{2 u0 com.tencent.mobileqq/com.tencent.mobileqq.activity.LoginActivity}"
    qq_beta_focus = "mCurrentFocus=Window{3 u0 com.tencent.mobileqq/com.tencent.mobileqq.activity.NotificationActivity}"
    qq_oauth_focus = "mCurrentFocus=Window{4 u0 com.tencent.mobileqq/com.tencent.open.agent.PublicFragmentActivityForOpenSDK}"

    f_coc_login = dict(
        img=land, focus=coc_focus, need_taps=2,
        toks=[
            {"t": "微信登录", "x": 919, "y": 615, "c": 0.99},
            {"t": "QQ登录", "x": 1377, "y": 611, "c": 0.99},
            {"t": "我已经仔细阅读并同意《腾讯游戏许可及服务协议》", "x": 924, "y": 702, "c": 0.99},
        ],
    )
    f_qq_oneclick = dict(
        img=port, focus=qq_login_focus, need_taps=2,
        toks=[
            {"t": "Proxy", "x": 539, "y": 901, "c": 1.0},
            {"t": "一键登录", "x": 541, "y": 1206, "c": 1.0},
            {"t": "已阅读并同意服务协议和QQ隐私保护指引", "x": 567, "y": 1337, "c": 1.0},
        ],
    )
    f_qq_beta = dict(
        img=port, focus=qq_beta_focus, advance_on="move",
        toks=[
            {"t": "温馨提示", "x": 540, "y": 922, "c": 1.0},
            {"t": "你正在使用QQ测试版本，当前体验活动已", "x": 537, "y": 1007, "c": 1.0},
            {"t": "退出", "x": 538, "y": 1267, "c": 1.0},
            {"t": "同意", "x": 540, "y": 1698, "c": 1.0},
        ],
    )
    f_oauth1 = dict(
        img=port, focus=qq_oauth_focus,
        toks=[{"t": "部落冲突申请使用", "x": 330, "y": 855, "c": 1.0},
              {"t": "同意", "x": 540, "y": 1698, "c": 1.0},
              {"t": "切换账号", "x": 540, "y": 1828, "c": 1.0}],
    )
    f_oauth2 = dict(
        img=port, focus=qq_oauth_focus,
        toks=[{"t": "部落冲突申请使用", "x": 335, "y": 374, "c": 1.0},
              {"t": "确认", "x": 540, "y": 1704, "c": 1.0}],
    )
    f_oauth3 = dict(
        img=port, focus=qq_oauth_focus,
        toks=[{"t": "QQ申请使用", "x": 275, "y": 375, "c": 1.0},
              {"t": "同意", "x": 540, "y": 1653, "c": 1.0},
              {"t": "拒绝", "x": 540, "y": 1801, "c": 1.0}],
    )
    f_loading = dict(
        img=land, focus=coc_focus, advance_on="sleep",
        toks=[{"t": "部落冲突", "x": 1100, "y": 500, "c": 0.99},
              {"t": "正在下载", "x": 1100, "y": 900, "c": 0.99}],
    )
    f_welcome = dict(
        img=land, focus=coc_focus,
        toks=[{"t": "首领，欢迎回来！", "x": 1100, "y": 160, "c": 0.99},
              {"t": "收集", "x": 1100, "y": 800, "c": 0.99}],
    )

    # 2.1 完整路径（含一键登录 + 测试版弹窗切栈 + 3 步授权 + loading + 欢迎回来）
    ops1 = MockOps([f_coc_login, f_qq_oneclick, f_qq_beta, f_oauth1, f_oauth2, f_oauth3, f_loading, f_welcome])
    r1 = rq.run_relogin(ops=ops1, timeout=90, max_steps=12)
    check(r1["ok"] is True and r1["reason"] == "entered_game", f"完整路径成功：{r1['steps']}")
    check(ops1.moves == [(2, 1099, 377)], f"测试版弹窗走了 move_task_front 而非点退出：{ops1.moves}")
    check(not any(i == 2 for i, _, _ in ops1.taps), "测试版弹窗帧零点击（绝不点退出）")

    # 2.2 QQ 已登录直进授权路径
    ops2 = MockOps([f_coc_login, f_oauth1, f_welcome])
    r2 = rq.run_relogin(ops=ops2, timeout=90, max_steps=12)
    check(r2["ok"] is True and r2["actions"] == 3, f"已登 QQ 直进授权成功：actions={r2['actions']}")

    # 2.3 人工验证中止路径（密码 / 短信验证码 / 扫码 / 滑块）
    for name, txt in [
        ("密码输入", "请输入密码 忘记密码 登录"),
        ("短信验证码", "手机登录 获取验证码 短信验证"),
        ("扫码登录", "请使用手机QQ扫码登录"),
        ("滑块安全验证", "请完成安全验证 向右拖动滑块完成拼图"),
    ]:
        f_man = dict(img=port, focus=qq_login_focus, toks=[{"t": txt, "x": 540, "y": 900, "c": 1.0}])
        ops_m = MockOps([f_coc_login, f_man])
        rm = rq.run_relogin(ops=ops_m, timeout=90, max_steps=12)
        check(rm["ok"] is False and rm["reason"].startswith("manual_required:"),
              f"人工验证中止（{name}）：{rm['reason']}")
        check(not any(i == 1 for i, _, _ in ops_m.taps), f"人工验证页（{name}）零点击")

    # 2.4 测试版弹窗切栈失效 → 中止且不点退出
    f_beta_stuck = dict(f_qq_beta, advance_on="none")
    ops_bs = MockOps([f_beta_stuck])
    r_bs = rq.run_relogin(ops=ops_bs, timeout=90, max_steps=12)
    check(r_bs["ok"] is False and r_bs["reason"] == "qq_beta_popup_stuck" and len(ops_bs.taps) == 0,
          f"测试版弹窗卡死中止且零点击：{r_bs['reason']} moves={len(ops_bs.moves)}")

    # 2.5 超时中止
    f_wait_forever = dict(img=land, focus=coc_focus, advance_on="none",
                          toks=[{"t": "部落冲突", "x": 1100, "y": 500, "c": 0.99},
                                {"t": "正在下载", "x": 1100, "y": 900, "c": 0.99}])
    ops_to = MockOps([f_coc_login, f_wait_forever])
    r_to = rq.run_relogin(ops=ops_to, timeout=10, max_steps=12)
    check(r_to["ok"] is False and r_to["reason"] == "timeout", f"加载超时中止：{r_to['reason']} sec={r_to['sec']}")

    # 2.6 CoC 登录页点不动 → 卡死中止
    f_coc_stuck = dict(f_coc_login, advance_on="none")
    ops_cs = MockOps([f_coc_stuck])
    r_cs = rq.run_relogin(ops=ops_cs, timeout=90, max_steps=12)
    check(r_cs["ok"] is False and r_cs["reason"] == "coc_login_stuck", f"CoC 登录页卡死中止：{r_cs['reason']}")


if __name__ == "__main__":
    test_real_samples()
    test_parse_and_state_machine()
    print("\n%s" % ("全部通过" if not fails else "失败 %d 项：%s" % (len(fails), fails)))
    sys.exit(1 if fails else 0)
