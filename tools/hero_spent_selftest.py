#!/usr/bin/env python3
"""离线自测：验证英雄升级扣费记入 spent / upgrades，不误报 resource_dropped（不碰手机）。

复现 20261227_190002：同轮升了建筑 Cannon(16→17)（金币 150 万）+ 英雄野蛮人之王（暗黑 4.7 万），
原先 spent 漏算英雄扣费导致误报 resource_dropped_dark_-42190，且 rec["upgrades"] 被建筑升级覆盖。
"""
import os
import sys
import types

import numpy as np

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import coc_mem_auto as auto_mod  # noqa: E402

fails = []


def check(cond, msg):
    print(("  ✓ " if cond else "  ✗ ") + msg)
    if not cond:
        fails.append(msg)


def run_case(name, before, after_collect, up_ret, hero_ret, final_res, dry=False):
    orig_mem = auto_mod.mem
    orig_stale = auto_mod._login_stale
    orig_set_stale = auto_mod._set_login_stale
    orig_record_enter = auto_mod.login_age.record_after_enter
    orig_sleep = auto_mod.time.sleep

    cur_res = [dict(before)]
    fake_img = np.full((1080, 2220, 3), 120, dtype=np.uint8)

    fake_mem = types.SimpleNamespace(
        ADDR_EPOCH=1,
        COLLECT_EPOCH=1,
        start_round=lambda **kw: {"ok": True, "mode": "cold", "pid": 1234},
        grab=lambda: fake_img,
        clear_blocker=lambda im, **kw: {"ok": True, "img": fake_img, "steps": []},
        calibrate=lambda im: {"via": "anchors", "trusted": True, "s": 1.0, "tx": 0.0, "ty": 0.0, "matches": 16},
        collect_points=lambda T: ([], (100, 100)),
        safe_dismiss=lambda im, dis: dis,
        collect=lambda **kw: (cur_res.__setitem__(0, dict(after_collect)) or (before, after_collect, 5, [])),
        hero_upgrade=lambda **kw: hero_ret,
        read_res_vote=lambda n=2: dict(final_res),
        clear_panels=lambda: None,
        remember_sample=lambda *a, **kw: None,
        _adb=lambda *a, **kw: None,
    )

    class DummyAuto(auto_mod.MemAuto):
        def __init__(self):
            self.a = types.SimpleNamespace()
            self.cfg = {"research": False, "hero_upgrade": True, "max_cost_dark": 100000}
            self.ast = {}
            self.bstate = {"total": 5, "busy": 3, "idle": 2, "pending": [], "in_progress": []}
            self.n_cand_all = 1
            self.n_plan = 1
            self.cand_head = []
            self.rec = None
            self.read_calls = 0

        def log(self, msg):
            pass

        def read(self):
            self.read_calls += 1
            if self.read_calls == 1:
                return dict(before)
            if self.read_calls == 2:
                return dict(after_collect)
            return dict(final_res)

        def mem_targets(self, res, T):
            return [{"name": "Cannon(16→17)", "cost": 1500000, "_screen": [100.0, 200.0]}]

        def upgrade_targets(self, tg, dis, res, dry=False, T=None):
            if up_ret and up_ret.get("ok"):
                after_up = dict(res)
                for c, v in (up_ret.get("paid") or {}).items():
                    after_up[c] = after_up.get(c, 0) - v
                return up_ret, after_up
            return up_ret, res

        def idle_after_upgrade(self, n_ok, builders, alerts=None):
            return {"idle_after": max(0, 2 - n_ok)}

        def save_state(self):
            pass

        def close(self):
            pass

    auto_mod.mem = fake_mem
    auto_mod._login_stale = lambda: None
    auto_mod._set_login_stale = lambda on, note="": None
    auto_mod.login_age.record_after_enter = lambda *a, **kw: (None, "skip")
    auto_mod.time.sleep = lambda s: None
    try:
        a = DummyAuto()
        return a.run_round(run_dir=None, dry=dry, collect=True, upgrade=True)
    finally:
        auto_mod.mem = orig_mem
        auto_mod._login_stale = orig_stale
        auto_mod._set_login_stale = orig_set_stale
        auto_mod.login_age.record_after_enter = orig_record_enter
        auto_mod.time.sleep = orig_sleep


def main():
    before = {"gems": 349, "gold": 1412503, "elixir": 7342227, "dark": 48577}
    collected = {"gems": 349, "gold": 2548609, "elixir": 8625503, "dark": 53387}
    final_both = {"gems": 349, "gold": 1048609, "elixir": 8625503, "dark": 6387}
    up_ok = {
        "ok": True, "n_ok": 1, "target": "Cannon(16→17)", "price_panel": 1500000,
        "paid": {"gold": 1500000}, "match": True,
        "upgrades": [{"target": "Cannon(16→17)", "ok": True, "paid": {"gold": 1500000}}],
    }
    hero_ok = (
        {"name": "野蛮人之王", "price": 47000, "kind": "dark",
         "paid": {"dark": 47000}, "spent": 47000, "after": final_both},
        (1, 5), (0, 5),
    )

    print("[1] 20261227_190002 复现：建筑 + 英雄同轮升级")
    r1 = run_case("both", before, collected, up_ok, hero_ok, final_both)
    check(r1["spent"] == {"gold": 1500000, "dark": 47000}, f"spent 包含建筑和英雄：{r1['spent']}")
    check(not any("resource_dropped" in x for x in r1["alerts"]), f"不再误报 resource_dropped：{r1['alerts']}")
    check(len(r1["upgrades"]) == 2, f"upgrades 保留两笔（建筑+英雄）：{len(r1['upgrades'])}")
    check((r1.get("hero") or {}).get("ok") is True, f"hero 记录正常：{r1.get('hero')}")

    print("\n[2] 仅英雄升级（无建筑升级）")
    final_hero_only = {"gems": 349, "gold": 2548609, "elixir": 8625503, "dark": 6387}
    hero_only = (
        {"name": "野蛮人之王", "price": 47000, "kind": "dark",
         "paid": {"dark": 47000}, "spent": 47000, "after": final_hero_only},
        (1, 5), (0, 5),
    )
    r2 = run_case("hero_only", before, collected, None, hero_only, final_hero_only)
    check(r2["spent"] == {"dark": 47000}, f"spent 仅含英雄扣费：{r2['spent']}")
    check(not any("resource_dropped" in x for x in r2["alerts"]), f"无误报：{r2['alerts']}")
    check(len(r2["upgrades"]) == 1 and r2["upgrades"][0]["name"] == "野蛮人之王",
          f"upgrades 含英雄：{r2['upgrades']}")

    print("\n[3] dry 模式不把英雄当已成交/已扣费")
    hero_dry_tuple = ({"name": "野蛮人之王", "price": 47000, "kind": "dark"}, None, None)
    r3 = run_case("dry", before, before, None, hero_dry_tuple, before, dry=True)
    check((r3.get("hero") or {}).get("ok") is False and (r3.get("hero") or {}).get("dry") is True,
          f"dry hero 标记正确：{r3.get('hero')}")
    check(r3["upgrades"] == [] and r3["spent"] == {}, f"dry 不计 upgrades/spent：{r3['upgrades']} {r3['spent']}")

    print("\n[4] 未解释的真实暗黑暴跌仍然必须报警")
    r4 = run_case("real_drop", before, collected, up_ok, None, final_both)
    check("resource_dropped_dark_-42190" in r4["alerts"], f"真实异常照常报警：{r4['alerts']}")

    print("\n%s" % ("全部通过" if not fails else f"失败 {len(fails)} 项：{fails}"))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
