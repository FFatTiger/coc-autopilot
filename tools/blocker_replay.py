#!/usr/bin/env python3
"""离线回放「挡屏阶梯」：history/*/*.jpg + logs/*.jpg 全部帧，逐帧算「判不判被挡」和「会走第几级」。

为什么要这个工具：挡屏处理改成一条通用阶梯（coc_backend_mem.clear_blocker）以后，
最怕的是两件事——① 干净村庄被误判成被挡（于是白点一下，甚至按 BACK 弹出「确定退出游戏」）；
② 新弹窗认不出来被静默放过（12-01 就是这么丢的：4 轮 0 笔升级、3 个工人干闲着）。
这两件事都不用开真机就能验：历史帧里已经把见过的挡屏类型攒齐了（礼包、联赛公告页、
断线框级联的免责页、研究弹窗、建筑面板、确认页、欢迎回来、恭喜获得、战斗页、登录页），
拿它们当回归集，每帧跑一遍 blocker_plan() 就行。

用法：
  python tools/blocker_replay.py                  # 跑一遍，打表格；有误判/漏判就退出码 1
  python tools/blocker_replay.py --only logs      # 只跑某一侧（history|logs）
  python tools/blocker_replay.py --json out.json  # 每帧明细（帧路径 / 类型 / 判据 / 选中的级）
  python tools/blocker_replay.py --verbose        # 把误判/漏判/类型不符的帧全列出来

判据里的「真值」从哪来（TYPE_BY_FAMILY / OVERRIDES 就是这张表）：
  · 干净村庄：250 帧逐张看过（按画面签名聚成 11 簇 + 12 张离簇心最远的离群帧，
    全部是村庄，没有一张盖着弹层/面板）；
  · 有明确的弹层/面板/整屏页：逐类看过（见 docs/popups.md 的代表帧）；
  · 文件名本身就是证据标签（up_*_confirm_ 是升级确认页、res_*_popup 是研究弹窗），
    但它们只是线索，真有对不上的（比如"lappanel"里其实是战斗页）就按看图的结论写 OVERRIDES。
"""
import argparse
import collections
import glob
import json
import os
import sys

import cv2

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import coc_backend_mem as mem          # noqa: E402

# ---------------------------------------------------------------- 挡屏类型
# 「期望走哪一级」= 这个类型在阶梯上的正确出口。新加类型时两边一起改。
T_CLEAN = "干净村庄"
T_PANEL = "建筑面板（信息/升级/研究卡片）"
T_CONFIRM = "升级确认页（将XX升至N级?）"
T_RESEARCH = "研究弹窗（选择要升级的对象/正在升级中）"
T_PANELX = "带红 ✕ 的建筑面板（信息页）"
T_GIFT = "专属礼包活动弹层"
T_HEROLIST = "建筑和英雄列表面板"
T_CHEST = "恭喜获得·宝箱×3 对话框"
T_PUBCH = "欢迎来到公共频道 活动页"
T_COLORX = "全屏活动/年度总结页（彩色 ✕）"
T_WELCOME = "首领，欢迎回来！回归弹窗"
T_BATTLE = "战斗/联机模式页"
T_LEAGUE = "部落对战联赛公告页"
T_LOGIN = "QQ/微信 登录/授权页"

EXPECT_STEP = {
    T_CLEAN: "clean",
    T_PANEL: "tap_ground",
    T_CONFIRM: "close_x",
    T_RESEARCH: "close_x",
    T_PANELX: "close_x",
    T_GIFT: "close_x",
    T_HEROLIST: "close_x",
    T_CHEST: "close_x",
    T_PUBCH: "close_x",
    T_COLORX: "close_x",
    T_WELCOME: "primary_btn",
    T_BATTLE: "back_page",
    T_LEAGUE: "back_page",
    T_LOGIN: "login_veto",
}

# 按文件名家族给默认类型（同一次运行存下来的一批证据图，长的都是同一屏）
TYPE_BY_FAMILY = (
    ("_confirm_", T_CONFIRM),
    ("_popup", T_RESEARCH),
    ("_after_", T_PANEL),          # 升级/研究后紧接着那一帧，面板还开着
    ("_panel_", T_PANEL),
    ("_lappanel", T_PANEL),
    ("_before.jpg", T_CLEAN),      # 一轮开头的画面（绝大多数是干净村庄，例外写在下表）
    ("_after.jpg", T_CLEAN),
)

# 例外（一张一张看过）：路径相对项目根目录
OVERRIDES = {
    # ---- history：活动页 / 礼包 / 战利页 / 面板 / 弹窗 ----
    "history/20261121_110122/after.jpg": T_CHEST,
    "history/20261121_110122/before.jpg": T_PUBCH,
    "history/20261121_120328/after.jpg": T_HEROLIST,
    "history/20261121_183001/before.jpg": T_RESEARCH,
    "history/20261121_190002/before.jpg": T_RESEARCH,
    "history/20261121_193001/before.jpg": T_RESEARCH,
    "history/20261121_195001/before.jpg": T_RESEARCH,
    "history/20261121_192001/before.jpg": T_PANELX,
    "history/20261121_184001/before.jpg": T_BATTLE,     # 兵营/军队页
    "history/20261121_184001/after.jpg": T_BATTLE,
    "history/20261121_185001/after.jpg": T_BATTLE,
    "history/20261121_190002/after.jpg": T_BATTLE,
    "history/20261121_193001/after.jpg": T_BATTLE,
    "history/20261121_194001/after.jpg": T_BATTLE,
    "history/20261121_194541/after.jpg": T_BATTLE,
    "history/20261121_200001/after.jpg": T_GIFT,
    "history/20261121_201001/after.jpg": T_GIFT,
    "history/20261121_202111/after.jpg": T_GIFT,
    "history/20261121_202415/after.jpg": T_GIFT,
    "history/20261121_200001/before.jpg": T_PANEL,
    "history/20261121_202111/before.jpg": T_PANEL,
    "history/20261121_202812/after.jpg": T_PANEL,
    "history/20261121_203002/after.jpg": T_PANEL,
    "history/20261121_203319/after.jpg": T_PANEL,
    "history/20261121_204001/after.jpg": T_PANEL,
    "history/20261121_204517/after.jpg": T_PANEL,
    "history/20261121_204631/after.jpg": T_PANEL,
    "history/20261121_204826/after.jpg": T_PANEL,
    "history/20261121_205002/after.jpg": T_PANEL,
    "history/20261121_210001/after.jpg": T_PANEL,
    "history/20261121_211001/after.jpg": T_PANEL,
    "history/20261121_212001/after.jpg": T_PANEL,
    "history/20261125_015327/after.jpg": T_PANEL,
    # ---- history：冷启动失败留下的那一帧 ----
    "history/20261123_210018/fail.jpg": T_CLEAN,        # 干净村庄（那次是 OCR 把数字拆段判失败）
    "history/20261126_024920/fail.jpg": T_CLEAN,
    "history/20261123_230002/fail.jpg": T_WELCOME,
    "history/20261124_190001/fail.jpg": T_WELCOME,
    "history/20261124_230001/fail.jpg": T_WELCOME,
    "history/20261127_190002/fail.jpg": T_LOGIN,
    # ---- logs：联赛公告页（12-01 事故那天存下来的 5 张，名字是 panel_X-Bow 但画面是公告页）----
    "logs/up_20261201-050351_panel_X-Bow.jpg": T_LEAGUE,
    "logs/up_20261201-090351_panel_X-Bow.jpg": T_LEAGUE,
    "logs/up_20261201-190217_panel_X-Bow.jpg": T_LEAGUE,
    "logs/up_20261201-230323_panel_X-Bow.jpg": T_LEAGUE,
    "logs/up_20261202-015858_panel_X-Bow.jpg": T_LEAGUE,
    # ---- logs：名字是 lappanel，画面其实是战斗页 / 干净村庄 / 带 ✕ 的面板 ----
    "logs/res_20261121-185109_lappanel.jpg": T_BATTLE,
    "logs/res_20261121-185154_lappanel.jpg": T_BATTLE,
    "logs/res_20261121-190706_lappanel.jpg": T_BATTLE,
    "logs/res_20261121-191042_lappanel.jpg": T_BATTLE,
    "logs/res_20261121-193123_lappanel.jpg": T_BATTLE,
    "logs/res_20261121-194121_lappanel.jpg": T_BATTLE,
    "logs/res_20261121-185048_lappanel.jpg": T_CLEAN,   # 面板没开出来，画面是干净村庄
    "logs/res_20261121-195447_lappanel.jpg": T_CLEAN,
    "logs/res_20261121-195614_lappanel.jpg": T_CLEAN,
    "logs/res_20261121-192133_lappanel.jpg": T_PANELX,
    # ---- logs：名字是 panel_<建筑> 但面板没开出来，画面就是干净村庄（那些笔升级都失败在这）----
    "logs/up_20261123-210713_panel_Gold_Storage.jpg": T_CLEAN,
    "logs/up_20261123-210737_panel_Dark_Elixir_Drill.jpg": T_CLEAN,
    "logs/up_20261125-015752_panel_Dark_Elixir_Drill.jpg": T_CLEAN,
    "logs/up_20261125-020719_panel_Dark_Elixir_Storage.jpg": T_CLEAN,
    "logs/up_20261127-050436_panel_Dark_Elixir_Drill.jpg": T_CLEAN,
    "logs/up_20261130-190501_panel_X-Bow.jpg": T_CLEAN,
    "logs/res_20261121-195032_after.jpg": T_CLEAN,      # 夜景村庄（亮度 58，草地 0.33）
    # ---- logs：研究流程里带 ✕ 的建筑面板 ----
    "logs/res_20261127-111720_after.jpg": T_PANELX,
    "logs/res_20261130-090537_after.jpg": T_PANELX,
    "logs/res_20261201-190442_after.jpg": T_PANELX,
    # ---- history：彩色 ✕ 全屏活动页（年度总结）----
    "history/20261230_050002/fail.jpg": T_COLORX,
}


def guess_type(rel):
    if rel in OVERRIDES:
        return OVERRIDES[rel]
    base = os.path.basename(rel)
    for tag, typ in TYPE_BY_FAMILY:
        if tag in ("_before.jpg", "_after.jpg"):
            if base == tag[1:]:
                return typ
        elif tag in base:
            return typ
    if base in ("before.jpg", "after.jpg"):
        return T_CLEAN
    return None          # 没登记的新帧：不参与「误报/漏判」判定，只列出来让人补表


def frames(only=None):
    pats = []
    if only in (None, "history"):
        pats.append(os.path.join(ROOT, "history", "*", "*.jpg"))
    if only in (None, "logs"):
        pats.append(os.path.join(ROOT, "logs", "*.jpg"))
    out = []
    for p in pats:
        out.extend(sorted(glob.glob(p)))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=("history", "logs"))
    ap.add_argument("--json")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    fs = frames(args.only)
    if args.limit:
        fs = fs[:args.limit]
    rows, fp, miss, wrong_step = [], [], [], []
    for p in fs:
        rel = os.path.relpath(p, ROOT)
        im = cv2.imread(p)
        if im is None:
            rows.append(dict(frame=rel, type="unreadable", step=None))
            continue
        plan = mem.blocker_plan(im)
        typ = guess_type(rel)
        want = EXPECT_STEP.get(typ) if typ else None
        rec = dict(frame=rel, type=typ, step=plan["step"], want=want,
                   kind=plan.get("kind"), grass=plan["ev"]["grass"],
                   bright=plan["ev"]["bright"], why=plan["why"],
                   tap=[plan.get("x"), plan.get("y")])
        rows.append(rec)
        if typ is None:
            pass
        elif typ == T_CLEAN and plan["step"] != "clean":
            fp.append(rec)
        elif typ != T_CLEAN and plan["step"] == "clean":
            miss.append(rec)
        elif want and plan["step"] != want:
            wrong_step.append(rec)

    by_type = collections.OrderedDict()
    for t in list(EXPECT_STEP) + [None, "unreadable"]:
        sel = [r for r in rows if r["type"] == t]
        if not sel:
            continue
        steps = collections.Counter(r["step"] for r in sel)
        by_type[t] = (len(sel), steps)

    print("帧总数 %d（history %d / logs %d）" % (
        len(rows), sum(1 for r in rows if r["frame"].startswith("history")),
        sum(1 for r in rows if r["frame"].startswith("logs"))))
    print("%-34s %5s  %-26s %-12s %s" % ("类型", "帧数", "判成哪一级", "期望", "结果"))
    bad = 0
    for t, (n, steps) in by_type.items():
        want = EXPECT_STEP.get(t)
        ok = (len(steps) == 1 and want in steps) if want else None
        if ok is False:
            bad += 1
        desc = "、".join("%s×%d" % (k, v) for k, v in steps.most_common())
        print("%-34s %5d  %-26s %-12s %s" % (t or "未登记（新帧，补进 OVERRIDES）", n, desc,
                                             want or "-",
                                             "✓" if ok else ("✗" if ok is False else "-")))
    print()
    print("被判为「被挡」%d / %d 帧；干净村庄误报 %d；挡屏漏判 %d；级数不符 %d" % (
        sum(1 for r in rows if r["step"] and r["step"] != "clean"), len(rows),
        len(fp), len(miss), len(wrong_step)))
    if args.verbose:
        for name, lst in (("误报（干净村庄被判被挡）", fp), ("漏判（挡屏被判干净）", miss),
                          ("级数不符", wrong_step)):
            for r in lst:
                print("  %s: %s step=%s want=%s kind=%s grass=%s bright=%s %s" % (
                    name, r["frame"], r["step"], r["want"], r["kind"], r["grass"],
                    r["bright"], r["why"]))
    if args.json:
        json.dump(rows, open(args.json, "w"), ensure_ascii=False, indent=1)
        print("明细写到 %s" % args.json)
    return 1 if (fp or miss or wrong_step) else 0


if __name__ == "__main__":
    sys.exit(main())
