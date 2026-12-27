#!/usr/bin/env python3
"""巡检配置读写：单一 JSON 文件，看板和巡检脚本共用。

时区处理：cron 每小时触发一次，脚本自己按北京时间判断"到点没"，
这样改配置不需要动 crontab，也不受美国夏令时切换影响。
"""
import json
import os
import sys
import tempfile

CONFIG_PATH = os.environ.get("COC_CONFIG") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "config.json")

DEFAULTS = {
    "backend": "ocr",           # 读数和判断的来源：ocr = 截图 + OCR，memory = /proc/<pid>/mem
    "schedule": ["09:00", "13:00", "18:00", "22:00"],   # 北京时间，HH:MM（只对 OCR 后端生效）
    "collect": True,            # 是否收资源
    "upgrade": True,            # 是否自动升级
    # 允许消耗的资源类型。默认只开前两种是给 OCR 后端留的保守值；
    # 内存后端按需在 config.json 里写成 ["gold","elixir","dark"]（见 config.example.json）
    "upgrade_kinds": ["gold", "elixir"],
    "max_price": 3_000_000,     # 单次升级价格上限（老键：跨币种一刀切；memory 后端用下面的分币种上限）
    "max_upgrades": 1,          # OCR 后端：每轮最多升几个
    "min_free_workers": 1,      # OCR 后端：至少留几个空闲工人（1 = 有工人就升）

    # 下面这些只对 memory 后端生效（coc_mem_auto）
    "max_targets": 5,           # 每轮最多试几个升级目标（硬上限；实际还受空闲工人数限制）
    "builders": 5,              # 工人总数（用来算空闲人数）
    "include_walls": False,     # 是否升城墙（默认不升）
    "include_bb": False,        # 是否包含夜世界建筑
    "currency": "any",         # 只升花这种货币的建筑（gold / elixir / dark / any）
    "build_max_h": 168,         # 施工超过这么多小时还没涨级 = 当作状态失效
    "mem_cooldown_h": 24,       # 内存目标成功后多少小时不再碰

    # 分币种的单次花费上限（宝石永远不在列表里，绝不参与）
    "max_cost_gold": 3_000_000,
    "max_cost_elixir": 6_000_000,
    "max_cost_dark": 100_000,
    # 先花哪种资源：圣水满仓会浪费，所以排第一；暗黑量少排第二（只够便宜档）
    "upgrade_currency_priority": ["elixir", "dark", "gold"],

    # ---- 一轮的开始 / 结束（「开机—干活—关机」闭环）----
    # 每轮冷启动游戏：不跑就拉起、等进村、断线框点重新载入。冷启动后地址必然失效，
    # 走完整定位（上一轮读数精确搜 → 画面读数当种子 → 结构兜底），所以单轮会从 50s
    # 涨到 3~5 分钟。
    "cold_start": True,
    "village_wait_s": 120,      # 冷启动后等进村的上限（画面判断，到点就放弃这一轮）
    "locate_stage_s": 180,      # 单级定位（精确 / 宽窗 / 结构兜底）的时限
    "locate_total_s": 300,      # 整轮定位的总时限，超了就放弃这一轮并写 alert
    "round_max_s": 900,         # 一轮的硬上限（看门狗）：到点也走收尾，绝不允许无限跑
    # 600s 实测装不下整条链：冷启动 48s + 重定位 45s + 采集 113s + 池扫 42s
    # + 建筑升级 60s 就已经过 300s，再加英雄段两次尝试（每次含确认等待约 80s）
    # 必然把研究挤掉。12-11 那轮 research=null 就是被硬砍，不是自行跳过。
    "close_game_after_run": True,   # meta 落盘之后杀掉游戏（省屏幕、降温度）
    "lock_screen_after_run": True,  # 关游戏之后锁屏

    # ---- 登录态巡检（coc_patrol_run.py --check-login）----
    # 游戏干完就关是常态，所以「没进程」不算异常；只在下面这几个时间点往后
    # login_check_window_min 分钟的窗口里，才把「游戏在跑但停在登录页/遮罩」当成问题报出来。
    # 必须和 crontab 里那几次巡检对齐（crontab 写的是 EST 19/23/5/9 点 = 北京 8/12/18/22）。
    "login_check_windows": ["08:00", "12:00", "18:00", "22:00"],
    "login_check_window_min": 30,
    # 登录龄预警：腾讯 MSDK 保存的 QQ 登录记录 pay_token 固定 6.5 天过期，到期后游戏冷启动会
    # 自己 logout() 退回「微信登录 / QQ 登录」首启页（反编译 libMSDKSystem.so 实证，见 coc_login_age.py）。
    # 登录龄（本次登录建立到现在）超过 login_warn_days 天，--check-login 就报 state=login_aging，
    # 一天只报一次，提醒到期前在手机上重登一次（重登后重新计时）。
    "login_warn_days": 5.5,
    # 到期退回登录页时自动走本机 QQ 一键登录与授权续期（用户 2026-12-27 已授权）。
    # 开启后到期前不再发 login_aging 人工提醒；仅在自动续期遇到密码/短信验证码/扫码/滑块
    # 或失败超时时停手并报警。
    "auto_relogin_qq": True,

    # 实验室 / 法术工厂里的「研究」（兵种 / 法术）——和「升级建筑本体」是两条路
    "research": True,                       # 是否自动研究
    "research_currency_priority": ["elixir", "dark", "gold"],
    "research_min_gap_min": 30,             # 实验室空着时，最快多少分钟查一次（防反复点手机）
    "research_max_pages": 8,                # 研究对象弹窗最多翻几页
    "research_max_h": 240,                  # 超过这么多小时还没动静 = 当作状态失效
    "research_alternate": True,             # 圣水/暗黑轮换着研究（实验室只有 1 个槽位）
}

KIND_CHOICES = ("gold", "elixir", "dark")
BACKEND_CHOICES = ("ocr", "memory")
CUR_CHOICES = ("gold", "elixir", "dark", "any")
COST_KEYS = (("village_wait_s", 10, 600),
             ("locate_stage_s", 5, 900),
             ("locate_total_s", 5, 1800),
             ("round_max_s", 0, 3600),
             ("max_cost_gold", 0, 50_000_000),
             ("max_cost_elixir", 0, 50_000_000),
             ("max_cost_dark", 0, 10_000_000),
             ("research_min_gap_min", 0, 1440),
             ("research_max_pages", 1, 20),
             ("research_max_h", 0, 720))


def _sanitize(d):
    out = dict(DEFAULTS)
    if not isinstance(d, dict):
        return out

    sched = d.get("schedule")
    if isinstance(sched, list):
        clean = []
        for s in sched:
            try:
                h, m = str(s).strip().split(":")
                h, m = int(h), int(m)
                if 0 <= h < 24 and 0 <= m < 60:
                    clean.append(f"{h:02d}:{m:02d}")
            except Exception:
                continue
        out["schedule"] = sorted(set(clean))

    for k in ("collect", "upgrade", "include_walls", "include_bb", "research",
              "research_alternate", "cold_start", "close_game_after_run",
              "lock_screen_after_run", "auto_relogin_qq"):
        if isinstance(d.get(k), bool):
            out[k] = d[k]

    bk = d.get("backend")
    if isinstance(bk, str) and bk.strip().lower() in BACKEND_CHOICES:
        out["backend"] = bk.strip().lower()

    kinds = d.get("upgrade_kinds")
    if isinstance(kinds, list):
        out["upgrade_kinds"] = [k for k in kinds if k in KIND_CHOICES]

    for k in ("upgrade_currency_priority", "research_currency_priority"):
        v = d.get(k)
        if isinstance(v, list):
            clean = [c for c in v if c in KIND_CHOICES]
            if clean:
                out[k] = clean

    for k, lo, hi in COST_KEYS + (("max_price", 0, 50_000_000),
                      ("max_upgrades", 0, 5),
                      ("min_free_workers", 0, 5),
                      ("max_targets", 0, 5),
                      ("builders", 0, 10),
                      ("build_max_h", 0, 720),
                      ("mem_cooldown_h", 0, 168),
                      ("login_check_window_min", 0, 240)):
        v = d.get(k)
        if isinstance(v, (int, float)) and lo <= v <= hi:
            out[k] = int(v)

    # 登录龄阈值是小数天（默认 5.5），上面那条循环会 int() 成 5，所以单独处理
    v = d.get("login_warn_days")
    if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v <= 30:
        out["login_warn_days"] = float(v)

    wins = d.get("login_check_windows")
    if isinstance(wins, list):
        clean = []
        for s in wins:
            try:
                hh, mm = str(s).strip().split(":")
                hh, mm = int(hh), int(mm)
                if 0 <= hh < 24 and 0 <= mm < 60:
                    clean.append(f"{hh:02d}:{mm:02d}")
            except Exception:
                continue
        out["login_check_windows"] = sorted(set(clean))

    cur = d.get("currency")
    if isinstance(cur, str) and cur.strip().lower() in CUR_CHOICES:
        out["currency"] = cur.strip().lower()
    return out


def load():
    try:
        with open(CONFIG_PATH) as f:
            raw = json.load(f)
    except Exception:
        return dict(DEFAULTS)
    cfg = _sanitize(raw)
    bk = raw.get("backend") if isinstance(raw, dict) else None
    if bk is not None and str(bk).strip().lower() not in BACKEND_CHOICES:
        # 非法值不静默吞掉：打印一条告警并按默认值（ocr）跑，免得看板点了半天没反应
        print(f"[config] backend={bk!r} 非法，只能是 {' / '.join(BACKEND_CHOICES)}；"
              f"已回退到 {cfg['backend']!r}", file=sys.stderr, flush=True)
    return cfg


def save(cfg):
    clean = _sanitize(cfg)
    d = os.path.dirname(CONFIG_PATH) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".coc_cfg_")
    with os.fdopen(fd, "w") as f:
        json.dump(clean, f, ensure_ascii=False, indent=1)
    os.replace(tmp, CONFIG_PATH)
    return clean


def due_now(cfg=None):
    """按北京时间判断当前分钟是否命中排期。"""
    import datetime
    cfg = cfg or load()
    try:
        from zoneinfo import ZoneInfo
        now = datetime.datetime.now(ZoneInfo("Asia/Shanghai"))
    except Exception:
        now = datetime.datetime.utcnow() + datetime.timedelta(hours=8)
    return now.strftime("%H:%M") in cfg.get("schedule", []), now
