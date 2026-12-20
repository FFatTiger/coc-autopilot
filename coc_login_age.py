#!/usr/bin/env python3
"""登录龄：本次登录是什么时候建立的、还剩多久会掉。

为什么要有它（2026-12-21 事故后反编译 + 实测得出）：
  腾讯 MSDK 每次冷启动都会拿本地保存的登录记录和当前时间比，过期就主动 logout()，
  游戏退回首启的「微信登录 / QQ 登录」页，脚本不会也不能代登——于是整个托管静默挂住。
    - 记录在设备 /data/data/<pkg>/databases/WEGAMEDB2 的 qq_login_info 表；
      pay_token_expire = 登录时刻 + 561,600 秒（正好 6.5 天），access_token_expire = +89 天。
    - libMSDKSystem.so 冷启动 auto_login 的检查（0x11505c）：now >= access_token_expire
      → eFlag_QQ_AccessTokenExpired(1006)；否则 isCheckPayToken（MSDK 远程开关，本包开着）且
      now >= pay_token_expire → eFlag_QQ_PayTokenExpired(1007) → SetLoginStateToOpensdk("", "")
      → QQSdk.setLoginState → Tencent.logout() → removeSession。
  所以有效期卡在 pay_token 的 6.5 天上，和 access_token 的 89 天无关。每次重登重新计时。
  微信登录对应 wx_login_info.refresh_token_expire（按表结构预留，没实测）。
  ⚠ 库里的 create_at 不是「登录建立时间」：每次冷启动自动登录成功都会把它改写成当前时刻
  （2026-12-21 01:17 实测：create_at 00:51→01:17，pay_token_expire 一动不动）。稳定的锚只有
  pay_token_expire，所以「登录建立时间」= pay_token_expire − 6.5 天，预警按「距到期还剩多久」算。

能做什么、不能做什么：
  - 只读。读项目里的状态文件 coc_login_age.json + 读设备上那份 SQLite。
    读 SQLite 只取时间戳列，token 列一律不 select、不打印、不落盘，整个库只在内存里解析。
    不点任何东西、不碰登录页。
  - 「本次登录什么时候建立」优先用设备库里的 pay_token_expire − 6.5 天（精确到秒，不受自动登录影响）；
    拿不到再退回状态文件里记的那一轮的时间（从登录页恢复进村的那一轮，见 coc_mem_auto.run_round）。
"""
import datetime
import json
import os
import sqlite3
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = "com.tencent.tmgp.supercell.clashofclans"
DB_PATH = f"/data/data/{PKG}/databases/WEGAMEDB2"
STATE_PATH = os.environ.get("COC_LOGIN_AGE") or os.path.join(HERE, "coc_login_age.json")

LOGIN_LIFETIME_S = 561_600        # 6.5 天：QQ 登录 pay_token 的有效期（实测 + 反编译）
ACCESS_TOKEN_LIFETIME_S = 7_689_600   # 89 天：access_token 的有效期，不卡这个
DEFAULT_WARN_DAYS = 5.5           # 登录龄超过这么多天就预警（config login_warn_days 可改）


def _tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("Asia/Shanghai")
    except Exception:
        return datetime.timezone(datetime.timedelta(hours=8))


def beijing_now():
    return datetime.datetime.now(_tz())


def iso_bj(ts):
    return datetime.datetime.fromtimestamp(int(ts), _tz()).strftime("%Y-%m-%dT%H:%M:%S+08:00")


def bj_day(ts=None):
    """北京日期 YYYY-MM-DD（去重按这个算：同一个自然日只出一次声）。"""
    return (beijing_now() if ts is None else datetime.datetime.fromtimestamp(int(ts), _tz())).strftime("%Y-%m-%d")


# ---------------------------------------------------------------- 状态文件
def load(path=None):
    try:
        with open(path or STATE_PATH) as f:
            d = json.load(f)
        return d if isinstance(d, dict) and d.get("login_since") else None
    except Exception:
        return None


def save(d, path=None):
    p = path or STATE_PATH
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def mark_login(ts, source, round_id=None, expires_at=None, path=None):
    """记下「本次登录是这一刻建立的」。换了登录（ts 变了）就把预警去重清掉，让新的一轮能再报。

    source: device = 设备库里读到的精确时间；round = 从登录页恢复进村的那一轮（按轮开始时间算）；
            manual = 人手写进去的基线。
    expires_at: 精确到期时刻（设备库里有就有），没有就按 6.5 天算。
    """
    exp = int(expires_at) if expires_at else int(ts) + LOGIN_LIFETIME_S
    d = dict(login_since=int(ts), login_since_at=iso_bj(ts), source=source, round=round_id,
             expires_at=exp, expires_at_at=iso_bj(exp),
             expires_source="device" if expires_at else "nominal",
             last_warn_day=None, updated_at=int(time.time()))
    save(d, path)
    return d


# ---------------------------------------------------------------- 读设备上的登录记录
def _default_run(cmd, timeout):
    """默认的 adb 调用：adb shell <cmd>，返回 stdout 字节。走 shell 用户 + su -c cat，只读文件。

    序列号：COC_SERIAL / ANDROID_SERIAL 环境变量，或者已经导入了的 coc_backend_mem.SERIAL。
    故意不在这里 import coc_backend_mem——它拖着一堆 cv2/numpy，光导入就十几秒。
    """
    serial = os.environ.get("COC_SERIAL") or os.environ.get("ANDROID_SERIAL") or None
    if not serial:
        m = sys.modules.get("coc_backend_mem")
        serial = getattr(m, "SERIAL", None) if m else None
    argv = ["adb"] + (["-s", serial] if serial else []) + ["shell", cmd]
    r = subprocess.run(argv, capture_output=True, timeout=timeout)
    return r.stdout or b""


def _num(v):
    try:
        if v is None or v == "":
            return None
        return float(str(v))
    except Exception:
        return None


def read_device(run=None, timeout=15):
    """读设备 MSDK 库里最新一条登录记录的时间戳。只返回时间，不返回任何 token。

    返回 dict(platform, login_since, expires_at, access_token_expire) 或 None（读不到 / 没记录）。
    库文件只经 adb 读进内存（sqlite3 deserialize），不落盘；token 列根本不 select。
    """
    run = run or _default_run
    try:
        out = run(f"su -c 'cat {DB_PATH}'", timeout)
    except Exception:
        return None
    data = getattr(out, "stdout", out)
    if isinstance(data, str):
        data = data.encode("utf-8", "surrogateescape")
    if not data or not data.startswith(b"SQLite format 3\x00"):
        return None
    rows = []
    con = sqlite3.connect(":memory:")
    try:
        con.deserialize(bytes(data))
        for table, exp_col, plat in (("qq_login_info", "pay_token_expire", "qq"),
                                     ("wx_login_info", "refresh_token_expire", "wx")):
            try:
                cur = con.execute(f"select create_at, access_token_expire, {exp_col} from {table}")
            except Exception:
                continue
            for create_at, at_exp, exp in cur:
                ca = _num(create_at)
                if not ca:
                    continue
                ca = int(ca / 1000) if ca > 1e11 else int(ca)      # 库里存的是毫秒
                e = _num(exp) or None
                e = int(e) if e else None
                if plat == "qq" and e:
                    since = e - LOGIN_LIFETIME_S          # QQ：到期时刻才是稳定的锚（create_at 每次自动登录都会改）
                else:
                    since = ca
                rows.append(dict(platform=plat, login_since=since, expires_at=e,
                                 access_token_expire=int(_num(at_exp) or 0) or None,
                                 last_login_at=ca))     # create_at：最近一次（自动）登录成功的时刻
    except Exception:
        return None
    finally:
        con.close()
    if not rows:
        return None
    rows.sort(key=lambda r: r["login_since"])       # 两种登录方式都可能有记录，取最近建立的那条
    return rows[-1]


# ---------------------------------------------------------------- 算登录龄
def evaluate(cfg=None, run=None, path=None, now=None, save_state=True):
    """登录龄 + 到期预警判断。纯只读（最多把设备读到的精确时间回写进状态文件）。

    返回 dict：known / login_since / login_since_at / age_days / expires_at / expires_at_at /
    expires_source / days_left / warn_days / warn / state。
    """
    cfg = cfg or {}
    now = int(now or time.time())
    warn_days = float(cfg.get("login_warn_days", DEFAULT_WARN_DAYS) or DEFAULT_WARN_DAYS)
    st = load(path)
    dev = None
    if run is False:                   # 测试用：run=False 明确跳过设备
        dev = None
    else:
        dev = read_device(run)
    if dev and dev.get("login_since"):
        # 设备库是精确值：和状态文件里记的不是同一次登录（差 60 秒以上）就以设备为准回写
        if st is None or abs(int(st.get("login_since") or 0) - dev["login_since"]) > 60:
            st = mark_login(dev["login_since"], "device", None, dev.get("expires_at"), path) \
                if save_state else \
                dict(login_since=dev["login_since"], login_since_at=iso_bj(dev["login_since"]), source="device",
                     expires_at=dev.get("expires_at") or dev["login_since"] + LOGIN_LIFETIME_S,
                     expires_source="device" if dev.get("expires_at") else "nominal", last_warn_day=None)
        login_since = dev["login_since"]
        expires_at = dev.get("expires_at") or dev["login_since"] + LOGIN_LIFETIME_S
        expires_source = "device" if dev.get("expires_at") else "nominal"
    elif st:
        login_since = int(st["login_since"])
        expires_at = int(st.get("expires_at") or login_since + LOGIN_LIFETIME_S)
        expires_source = st.get("expires_source") or "nominal"
    else:
        return dict(known=False, warn=False, warn_days=warn_days, state=None,
                    detail="登录建立时间未知：状态文件和设备上的 MSDK 登录记录都没读到")
    age_days = (now - login_since) / 86400.0
    days_left = (expires_at - now) / 86400.0
    # 预警线：登录龄 ≥ warn_days 天。有效期固定 6.5 天，等价于「距到期 ≤ 6.5 − warn_days 天」（默认剩 1 天）。
    # 按到期算而不是按登录龄算，是因为库里的 create_at 每次自动登录都会被改写成当前时刻，登录龄会假性归零。
    left_days = LOGIN_LIFETIME_S / 86400.0 - warn_days
    return dict(known=True, state=st, login_since=login_since, login_since_at=iso_bj(login_since),
                age_days=round(age_days, 2), expires_at=expires_at, expires_at_at=iso_bj(expires_at),
                expires_source=expires_source, days_left=round(days_left, 2),
                warn_days=warn_days, warn_left_days=round(left_days, 3),
                warn=bool(days_left <= left_days))


def record_after_enter(was_stale, round_id=None, run=None, path=None, round_ts=None):
    """进村成功后调用（coc_mem_auto.run_round）：记下「本次登录」的建立时间。

    设备库读得到 → 以库里的到期时刻为准（换了一次登录到期时刻就变），和状态文件里的不是同一次
    登录（差 60 秒以上）才写；读不到、但这一轮是从登录页恢复的 → 按本轮开始时间记
    （source=round，到期按 6.5 天算）。
    返回 (状态或 None, 怎么得的: device / round / same / None)。
    """
    dev = read_device(run)
    st = load(path)
    if dev and dev.get("login_since"):
        if st is None or abs(int(st.get("login_since") or 0) - dev["login_since"]) > 60:
            return mark_login(dev["login_since"], "device", round_id, dev.get("expires_at"), path), "device"
        return None, "same"
    if was_stale and round_ts:
        return mark_login(int(round_ts), "round", round_id, None, path), "round"
    return None, None


def should_warn(info, now=None):
    """到线了且今天（北京日期）还没报过。"""
    if not info or not info.get("warn"):
        return False
    st = info.get("state") or {}
    return st.get("last_warn_day") != bj_day(now)


def mark_warned(info, now=None, path=None):
    st = info.setdefault("state", {}) if info else None
    if st is None:
        return
    st["last_warn_day"] = bj_day(now)
    st["warned_at"] = iso_bj(int(now or time.time()))
    save(st, path)


def describe(info):
    """给 routine / 人看的一句话。"""
    if not info or not info.get("known"):
        return (info or {}).get("detail") or "登录龄未知"
    left = info["days_left"]
    if left <= 0:
        tail = f"已于 {info['expires_at_at'][:16].replace('T', ' ')} 过期，游戏下次冷启动会退回登录页"
    else:
        tail = (f"约 {left * 24:.0f} 小时后（{info['expires_at_at'][:16].replace('T', ' ')}）到期，"
                f"到期后游戏冷启动会自己退回登录页")
    return (f"QQ 登录态已 {info['age_days']:.1f} 天（{info['login_since_at'][:16].replace('T', ' ')} 建立，"
            f"有效期固定 6.5 天），{tail}；到期前在手机上重登一次可重新计时")


if __name__ == "__main__":
    import sys
    # python3 coc_login_age.py              读设备库 + 状态文件，打一行登录龄
    # python3 coc_login_age.py --no-device  只看状态文件
    print(json.dumps(evaluate(run=False if "--no-device" in sys.argv else None),
                     ensure_ascii=False, default=str))
