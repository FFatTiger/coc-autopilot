#!/usr/bin/env python3
"""部落冲突巡检：唯一的生产入口。读数后端由 config 的 backend 决定（--backend 可临时覆盖）。

两种后端对外接口一致，差别只在「数字从哪来、升级怎么验」：

- backend = "ocr"    截图 + OCR + 模板匹配，模块 coc_patrol2。每轮 force-stop 重开游戏进村。
- backend = "memory" 读 /proc/<pid>/mem，模块 coc_backend_mem（需要 root）。
                     一轮由 coc_mem_auto 执行：收资源、数工人、内存枚举建筑、
                     三层面板校验升级。不重开游戏（靠常驻进程保活、地址才长期有效）。
- backend = "proto"  读 G hook 拓下来的协议报文，模块 coc_backend_proto。
                     **只换了「数字从哪来」**，UI 动作、升级校验、收尾全部还是
                     coc_backend_mem 那一套。资源/工人字段在协议侧还没定位到，
                     这些读数会回退到内存后端并在日志里写明来源。

安全边界（两种后端一样）：
- 只点收集气泡（内存后端是标定表里的采集点）和「升级」按钮，不盲点坐标；
- 花的币种由 upgrade_kinds 决定（默认 gold / elixir / dark 三种都开）；宝石永远不花；
- 单次花费上限按币种分别设（max_cost_gold / max_cost_elixir / max_cost_dark），
  面板上的币种必须在这个白名单里才点确认；每轮最多 max_upgrades 笔、最多试 max_targets 个目标；
- 实验室研究（兵种 / 法术）走 coc_mem_research：只占实验室那 1 个槽位、不占工人；
  大本营 / 城堡 / 英雄建筑 / 实验室与法术工厂的**建筑本体升级**仍然禁止；
- 任何面板认不出就用 BACK + 点空地退出，不做猜测性点击。

每轮记录落在 history/<时间戳>/：meta.json + before.jpg + after.jpg，看板读的就是它。

用法:
  python3 coc_patrol_run.py                        # 真跑一轮（后端按 config）
  python3 coc_patrol_run.py --backend memory       # 强制内存后端跑一轮
  python3 coc_patrol_run.py --dry                  # 只读不点：读数、采集点、升级候选、可研究对象
  python3 coc_patrol_run.py --if-due               # 给 cron 用，没到点就静默退出（仅 OCR 后端）
  python3 coc_patrol_run.py --backend memory --dry # 内存后端空跑一轮（迁代码/验证用）
  python3 coc_patrol_run.py --backend proto --dry  # 协议后端空跑一轮（资源字段未定位，会回退到 mem）
  python3 coc_patrol_run.py --check-login          # 只查登录态：没进程就静默退出，
                                                   # 只在「应该跑」的窗口里把登录页/遮罩当问题报；
                                                   # 另外算登录龄（游戏没开也算）：本次登录超过
                                                   # login_warn_days 天就报 login_aging，一天一次
"""
import argparse
import fcntl
import json
import os
import shutil
import signal
import sys
import time

import cv2

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import coc_config
import coc_login_age as login_age

# cron 那行是 `flock -n /tmp/coc_patrol.lock python ...`，手动跑也要抢同一把锁。
LOCK_PATH = "/tmp/coc_patrol.lock"
_lock_fd = None


class RoundTimeout(BaseException):
    """一轮超时（看门狗）。继承 BaseException 是故意的：后端里到处是 except Exception，
    继承 Exception 会被它们吞掉，超时就冒不到收尾那一步了。"""


def _on_alarm(signum, frame):
    raise RoundTimeout("一轮超过硬上限，看门狗强制收尾")


def take_lock(path=LOCK_PATH, probe=False):
    """抢一轮的排他锁。返回 (ok, 说明)。抢不到就打印跳过并退出 0。

    probe=True 只探一下有没有人在跑（拿到就立刻放手，不占着）——登录态巡检用它：
    巡检正在冷启动/定位时地址必然失效，这时候检查内存只会错报。

    为什么用 POSIX 记录锁（fcntl.lockf）而不只是 flock：cron 的外层 flock(1) 会把
    锁 fd 传给子进程，子进程再用 flock 抢同一个文件会**自己撞自己**（实测 EWOULDBLOCK），
    那就变成每次 cron 都跳过一轮。lockf 和 flock 是两套互不相干的锁，不会打架；
    外层 flock 继续负责 cron 之间的互斥，lockf 负责「手动跑 vs cron vs 登录态巡检」互斥。
    """
    global _lock_fd
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o666)
    except OSError as e:
        return True, f"锁文件开不了（{e}），不阻塞"
    try:
        fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        pe = "?"
        try:
            pe = open(path).read().strip() or "?"
        except OSError:
            pass
        os.close(fd)
        return False, f"另一轮在跑，跳过（pid {pe}）"
    if probe:
        os.close(fd)                     # 探测：立刻放手，绝挡住下一轮 cron
        return True, "没人在跑"
    # 锁拿到了：把自己的 pid 写进去当提示（不写任何别的信息）
    try:
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
    except OSError:
        pass
    _lock_fd = fd
    return True, "锁已拿到"


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="部落冲突巡检（生产入口）")
    ap.add_argument("--backend", choices=("ocr", "memory", "proto"), default=None,
                    help="临时覆盖 config 里的 backend")
    ap.add_argument("--dry", action="store_true", help="只读不点")
    ap.add_argument("--if-due", dest="if_due", action="store_true",
                    help="没到 schedule 里的点就静默退出（OCR 后端用）")
    ap.add_argument("--no-collect", dest="no_collect", action="store_true")
    ap.add_argument("--no-upgrade", dest="no_upgrade", action="store_true")
    # 下面这几个只对内存后端有意义，不填就按 config
    ap.add_argument("--max-targets", type=int, default=None, help="每轮最多试几个升级目标")
    ap.add_argument("--max-cost", type=int, default=None, help="单次升级价格上限")
    ap.add_argument("--currency", default=None, help="只升这个货币的建筑（默认 gold）")
    ap.add_argument("--builders", type=int, default=None, help="工人总数（默认 5）")
    ap.add_argument("--include-bb", dest="include_bb", action="store_true", default=None,
                    help="包含夜世界建筑")
    ap.add_argument("--no-walls", dest="include_walls", action="store_false", default=None,
                    help="不升城墙")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--check-login", dest="check_login", action="store_true",
                    help="只查登录态，不干活：游戏关着就静默退出，只在应该跑的窗口内"
                         "把「在跑却停在登录页/遮罩」当问题报（给每 30 分钟的 routine 用）")
    return ap.parse_args(argv)


ARGS = parse_args()
CFG0 = coc_config.load()
BACKEND = ARGS.backend or CFG0.get("backend", "ocr")

# 后端只在这一处分叉：两边导出同名函数，下面的流程一个字都不用改。
_mem = None                                    # memory 后端模块本体（收尾/冷启动要用）
if BACKEND in ("memory", "proto"):
    import coc_backend_mem as _mem
    from coc_backend_mem import (sh, grab, enter_village, read_res_vote, read_workers,
                                 read_star, find_bubbles, collect_one, init_capture,
                                 close_capture, panel_open, clear_panels, open_build_list,
                                 read_build_list, upgrade_from_list, read_res_until, log,
                                 PKG, ACT, pid_of, screen_kind)
    _mem.set_budgets(CFG0)
if BACKEND == "proto":
    # proto 后端 = 把上面这批函数换成 coc_backend_proto 的同名实现。
    # 后者内部：协议里解得出来的就用协议，解不出来的（资源、工人）回退到 coc_backend_mem。
    # proto 没自己写的名字（enter_village / find_bubbles / panel_open 这些 UI 动作）
    # 直接沿用内存后端的，所以这里逐个 getattr 回退，缺一个名字就报错。
    import coc_backend_proto as _proto
    for _name in ("sh", "grab", "enter_village", "read_res_vote", "read_workers",
                  "read_star", "find_bubbles", "collect_one", "init_capture",
                  "close_capture", "panel_open", "clear_panels", "open_build_list",
                  "read_build_list", "upgrade_from_list", "read_res_until", "log",
                  "PKG", "ACT", "pid_of", "screen_kind"):
        if not hasattr(_proto, _name):
            setattr(_proto, _name, getattr(_mem, _name))
        globals()[_name] = getattr(_proto, _name)
    _proto.set_budgets(CFG0)
elif BACKEND == "memory":
    pass
else:
    from coc_patrol2 import (sh, grab, enter_village, read_res_vote, read_workers, read_star,
                             find_bubbles, collect_one, init_capture, close_capture, panel_open,
                             clear_panels, open_build_list, read_build_list, upgrade_from_list,
                             read_res_until, log, PKG, ACT, pid_of, screen_kind)

# 每项读数的来源，写进 meta.json 给看板看
if BACKEND == "proto":
    SOURCES = _proto.sources()
elif BACKEND == "memory":
    SOURCES = {"res": "mem", "workers": "ocr", "star": "ocr",
               "builders": "mem", "upgrade": "mem-panel"}
else:
    SOURCES = {"res": "ocr", "workers": "ocr", "star": "ocr"}

HIST = os.environ.get("COC_HISTORY") or os.path.join(HERE, "history")
KEEP_DAYS = 30          # 历史保留天数，截图每轮约 1.4MB，30 天 × 4 轮 ≈ 170MB


def shot(img, path):
    """存盘快照，JPEG 质量 82 控制在 200KB 以内。"""
    if img is None:
        return False
    try:
        cv2.imwrite(path, img, [int(cv2.IMWRITE_JPEG_QUALITY), 82])
        return True
    except Exception:
        return False


def prune(days=KEEP_DAYS):
    """删掉超过保留期的历史目录。"""
    if not os.path.isdir(HIST):
        return 0
    cutoff = time.time() - days * 86400
    n = 0
    for name in os.listdir(HIST):
        d = os.path.join(HIST, name)
        if not os.path.isdir(d):
            continue
        try:
            if os.path.getmtime(d) < cutoff:
                shutil.rmtree(d, ignore_errors=True)
                n += 1
        except Exception:
            pass
    if n:
        log(f"清理旧记录 {n} 条（保留 {days} 天）")
    return n


def write_meta(run_dir, meta):
    # dur_s 是给外部消费方（看板/脚本）用的字段名；duration 是老字段，两个都写，值一样
    if meta.get("dur_s") is None and meta.get("duration") is not None:
        meta["dur_s"] = meta["duration"]
    try:
        with open(os.path.join(run_dir, "meta.json"), "w") as f:
            json.dump(meta, f, ensure_ascii=False, indent=1, default=float)
    except Exception as e:
        log(f"写 meta 失败 {e}")


def _sh_out(cmd, timeout=20):
    """跑一条 adb shell，只要 stdout 文本。

    两个后端的 sh() 返回的 stdout 一个是 str（coc_patrol2 用了 text=True）、
    一个是 bytes（coc_backend_mem 的 _adb 没给 text），这里统一成 str，
    否则后面 `in` / `split()` 一碰就 TypeError。
    """
    try:
        r = sh(cmd, timeout=timeout)
        out = getattr(r, "stdout", "") or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        return out.strip()
    except Exception:
        return ""


def game_pid():
    """游戏进程还在不在（收尾时确认它真的退了）。"""
    for tok in _sh_out(f"pidof {PKG}").split():
        if tok.isdigit():
            return int(tok)
    return None


# ---------------------------------------------------------------- 登录态巡检
# 一轮干完就 force-stop + 锁屏，所以「没进程」是常态，不是异常。
# 判据（与 routine 无关，只在这里实现一份）：
#   no_process               → 静默退出（退出码 0，一行都不输出）
#   round_running            → 巡检正在跑，不插手（冷启动后地址必然失效，检查只会错报）
#   not_foreground           → 游戏进程在但不在前台（熄屏/用户切走了），不报
#   login_page               → **任何时间都报**：游戏在跑却停在登录/授权页 = 有人动过手机
#   reconnect / dim_overlay  → 只在「应该跑」的窗口内报（窗内说明这一轮可能卡住了）
#   no_state / addr_stale    → 只在窗口内报（地址失效是巡检自己的事，冷启动后本来就会失效）
#   login_aging              → 游戏没开也算：本次登录超过 login_warn_days 天（MSDK 的 pay_token 固定
#                               6.5 天过期，到期游戏冷启动会自己退回登录页），一天只报一次；
#                               已经确认掉登录（coc_login_stale.json 在）就不报，交给「已掉登录 N 天」那条
LOGIN_WORDS = ("QQ登录", "微信登录", "用户协议", "隐私政策", "同意并继续",
               "实名认证", "切换账号", "授权登录", "登录游戏", "游客登录")
DIM_OVERLAY = 60.0        # 画面平均亮度低于这个 = 有遮罩 / 没画面


def beijing_now():
    """北京时间。cron 写在系统时区（EST），窗口判断必须换算成北京。"""
    import datetime
    try:
        from zoneinfo import ZoneInfo
        return datetime.datetime.now(ZoneInfo("Asia/Shanghai"))
    except Exception:
        return datetime.datetime.utcnow() + datetime.timedelta(hours=8)


def login_window(cfg, now=None):
    """(是否在应该跑的窗口内, 窗口说明)。窗口 = login_check_windows 每个点往后 N 分钟。"""
    now = now or beijing_now()
    cur = now.hour * 60 + now.minute
    span = int(cfg.get("login_check_window_min", 30) or 0)
    hits = []
    if span > 0:
        for item in cfg.get("login_check_windows") or []:
            try:
                hh, mm = str(item).split(":")
                start = int(hh) * 60 + int(mm)
            except Exception:
                continue
            if start <= cur < start + span:
                hits.append(item)
    txt = now.strftime("%Y-%m-%d %H:%M")
    return bool(hits), txt + ("（窗口 " + "/".join(hits) + "）" if hits else "（不在窗口）")


def login_hit(text):
    """文本里有没有登录 / 授权页的特征词。宁可漏报也别用泛词（游戏里也有含「登录」的提示）。"""
    if not text:
        return None
    for w in LOGIN_WORDS:
        if w in text:
            return w
    if "登录" in text and ("QQ" in text or "微信" in text):
        return "登录+QQ/微信"
    return None


def _emit(out, t0):
    out["sec"] = round(time.time() - t0, 1)
    print(json.dumps(out, ensure_ascii=False), flush=True)


STALE_PATH = os.path.join(HERE, "coc_login_stale.json")   # 掉登录页后留的标记（coc_mem_auto 写）


def _logout_known():
    """某一轮已经亲眼看到登录页、且还没恢复：掉登录这件事已经被「已掉登录 N 天」那条提醒接管，
    登录龄预警不用再凑一份。标记 48 小时内有效（每轮重检到登录页都会重写）。"""
    try:
        ts = int(json.load(open(STALE_PATH)).get("ts") or 0)
        return bool(ts) and time.time() - ts < 48 * 3600
    except Exception:
        return False


def _aging_summary(info):
    return {k: info.get(k) for k in ("known", "login_since_at", "age_days", "expires_at_at",
                                     "expires_source", "days_left", "warn_days", "warn")}


def _quiet_exit(out, aging, t0, silent, cfg=None):
    """「本来不用管」的出口：游戏没开（silent，连 JSON 都不打）或只是不报警的 JSON。
    到这儿先看登录龄到没到预警线——开启 auto_relogin_qq 时到期会自动续期，不再提前报警；
    否则到线就改报 login_aging（一天一次）。"""
    if aging and login_age.should_warn(aging) and not _logout_known():
        if cfg and cfg.get("auto_relogin_qq"):
            out["login_age"] = _aging_summary(aging)
        else:
            login_age.mark_warned(aging)
            prev = out.get("state")
            out.update(state="login_aging", alert=True, login_age=_aging_summary(aging),
                       detail=login_age.describe(aging)
                              + (f"（当时画面状态 {prev}）" if prev and prev not in ("ok", None) else ""))
            _emit(out, t0)
            return 1
    if silent:
        return 0
    _emit(out, t0)
    return 0


def check_login(cfg):
    """登录态巡检（--check-login）。返回退出码：0 = 不用管，1 = 需要人看。

    只读不写：不动游戏、不点任何东西、不做定位，也不改 coc_state.json。
    （登录龄会回写 coc_login_age.json，那是它自己的状态文件；设备上只 cat 一个数据库文件，
    只取时间戳列，token 不 select、不打印。）
    """
    t0 = time.time()
    in_win, win_txt = login_window(cfg)
    out = dict(ts=time.strftime("%Y-%m-%dT%H:%M:%S%z"), beijing=win_txt,
               window=in_win, alert=False, state="ok", detail="", backend=BACKEND)

    # 1) 巡检正在跑就退出：这时候它刚冷启动/正在定位，内存里读什么都是假的
    got, why = take_lock(probe=True)
    if not got:
        out.update(state="round_running",
                   detail="巡检正在跑（/tmp/coc_patrol.lock 被占），这会儿地址正在重定位，不插手")
        _emit(out, t0)
        return 0

    # 1.5) 登录龄（游戏没开也算得出来）：先算好放着，只在「本来不用管」的出口处决定要不要出声
    try:
        aging = login_age.evaluate(
            cfg, run=(lambda c, t: _mem._adb(["shell", c], timeout=t)) if _mem is not None else None)
    except Exception as e:
        aging = None
        out["login_age_error"] = f"{type(e).__name__}: {e}"

    # 2) 没进程 = 常态（每轮干完就关了），静默退出，连 JSON 都不打
    try:
        pid = pid_of()
    except Exception:
        pid = None
    if not pid:
        return _quiet_exit(out, aging, t0, silent=True, cfg=cfg)
    out["pid"] = pid

    focus = _sh_out("dumpsys window | grep mCurrentFocus= | tail -2")
    out["focus"] = (focus.replace("\n", " ")[:120] or None)
    if PKG not in focus:
        out.update(state="not_foreground",
                   detail="进程在但不在前台（熄屏或用户切走了），不看画面")
        return _quiet_exit(out, aging, t0, silent=False, cfg=cfg)

    # 3) 画面：登录页 / 断线遮罩 / 村庄（用后端同名原语，两边判据一致）
    shot = {}
    try:
        shot = screen_kind() or {}
    except Exception as e:
        out["screen_error"] = f"{type(e).__name__}: {e}"
    kind = shot.get("kind")
    text = shot.get("text") or ""
    bright = shot.get("brightness")
    out.update(kind=kind, brightness=bright)
    if text:
        out["text"] = text[:300]

    hit = login_hit(text)
    if kind == "login" or hit:
        out.update(state="login_page", alert=True,
                   detail=f"画面命中登录/授权特征「{hit or 'login'}」，要用户本人登录，脚本不代登")
        _emit(out, t0)
        return 1
    if kind == "reconnect":
        out.update(state="reconnect", alert=in_win,
                   detail="断线弹窗（还在吗／重新载入游戏）"
                          + ("，窗口内要看" if in_win else "，窗口外不报"))
        if in_win:
            _emit(out, t0)
            return 1
        return _quiet_exit(out, aging, t0, silent=False, cfg=cfg)
    if bright is not None and bright < DIM_OVERLAY:
        out.update(state="dim_overlay", alert=in_win,
                   detail=f"画面很暗（{bright}），可能是遮罩"
                          + ("，窗口内要看" if in_win else "，窗口外不报"))
        if in_win:
            _emit(out, t0)
            return 1
        return _quiet_exit(out, aging, t0, silent=False, cfg=cfg)

    # 4) 内存地址：只有内存后端有这回事，失效只在窗口内算问题
    if BACKEND in ("memory", "proto") and _mem is not None:
        st = _mem.load_state() or {}
        if not st.get("gold"):
            out.update(state="no_state", alert=in_win,
                       detail="coc_state.json 里没有资源地址（冷启动后还没定位）"
                              + ("，窗口内要看" if in_win else "，窗口外不报"))
            if in_win:
                _emit(out, t0)
                return 1
            return _quiet_exit(out, aging, t0, silent=False, cfg=cfg)
        vals = None
        try:
            vals = _mem.read_all(retries=0, allow_locate=False)
        except Exception as e:
            out["read_error"] = f"{type(e).__name__}: {e}"
        if not vals:
            out.update(state="addr_stale", alert=in_win,
                       detail="当前地址读不出合法资源（pid 变了或地址失效）"
                              + ("，窗口内要看" if in_win else "，窗口外不报"))
            if in_win:
                _emit(out, t0)
                return 1
            return _quiet_exit(out, aging, t0, silent=False, cfg=cfg)
        out["vals"] = vals

    out.update(state="ok",
               detail="游戏在村庄，读数正常" if out.get("vals") else "画面正常（游戏在村庄）")
    return _quiet_exit(out, aging, t0, silent=False, cfg=cfg)


def shutdown_round(cfg):
    """一轮干完之后的收尾：杀游戏 + 锁屏。两个开关在 config 里，默认都开。

    调用时机：必须在 meta.json 落盘之后（先杀游戏会导致后面的截图/后读拿不到数据）。
    不管这一轮成功、失败还是被看门狗切断，都走这里。
    """
    out = dict(ok=True)
    if BACKEND in ("memory", "proto") and _mem is not None:
        try:
            return _mem.shutdown(do_close=bool(cfg.get("close_game_after_run", True)),
                                 do_lock=bool(cfg.get("lock_screen_after_run", True)))
        except Exception as e:
            log(f"收尾异常（走通用实现）：{type(e).__name__}: {e}")
    if cfg.get("close_game_after_run", True):
        t0 = time.time()
        _sh_out(f"am force-stop {PKG}", 25)
        time.sleep(1.0)
        pid = game_pid()
        while pid and time.time() - t0 < 12:
            time.sleep(1.0)
            pid = game_pid()
        out["close"] = dict(ok=not pid, pid=pid, sec=round(time.time() - t0, 1))
        out["ok"] = out["ok"] and not pid
        log(f"  关掉游戏 {'✓' if not pid else '✗'}（{out['close']['sec']}s，pid={pid}）")
    if cfg.get("lock_screen_after_run", True):
        t0 = time.time()
        st = ""
        for key in ("KEYCODE_SLEEP", "26"):
            _sh_out(f"input keyevent {key}", 15)
            time.sleep(1.4)
            st = _sh_out('dumpsys power | grep -E "mWakefulness=|Display Power"')
            if "mWakefulness=Asleep" in st or "mWakefulness=Dozing" in st:
                break
        ok = "mWakefulness=Asleep" in st or "mWakefulness=Dozing" in st
        out["lock"] = dict(ok=ok, sec=round(time.time() - t0, 1),
                           raw=" | ".join(x.strip() for x in st.splitlines() if x.strip())[:160])
        out["ok"] = out["ok"] and ok
        log(f"  锁屏 {'✓' if ok else '✗'}（{out['lock']['raw']}）")
    return out


# ---------------------------------------------------------------- 内存后端
def run_memory(cfg, run_dir, meta):
    """内存后端一轮：交给 coc_mem_auto 跑，回来补齐看板要的通用字段。

    超时/报错也要把「已经跑出来的部分」落进 meta：为能看出卡在哪一步
    （是冷启动、定位还是采集），不能只留一句 timeout。
    """
    from coc_mem_auto import MemAuto

    auto = MemAuto(cfg, ARGS, quiet=ARGS.quiet)
    rec, err = None, None
    try:
        rec = auto.run_round(run_dir=run_dir, dry=ARGS.dry,
                             collect=cfg["collect"] and not ARGS.no_collect,
                             upgrade=cfg["upgrade"] and not ARGS.no_upgrade)
    except BaseException as e:              # 含看门狗抛的 RoundTimeout（BaseException）
        err = e
    finally:
        auto.close()
    if rec is None:
        rec = dict(getattr(auto, "rec", None) or {})
        rec["status"] = "timeout" if type(err).__name__ == "RoundTimeout" else "error"
        rec["error"] = f"{type(err).__name__}: {err}"
        meta["partial"] = True            # 标记：这份 meta 是中途被切断的
    meta.update({k: rec.get(k) for k in
                 ("before", "after", "final", "gain", "delta", "collected", "bubbles",
                  "builders", "n_candidates", "n_plan", "research", "spent", "hero",
                  "candidates", "calib", "brightness", "ensure", "notes", "n_ok",
                  "cold_start", "auto_relogin", "fail_screen", "blocker", "dur_s")
                 if rec.get(k) is not None})
    # 看板的「可升级项」读的是 items（OCR 后端填的是建筑列表行），内存后端这里换成
    # 内存枚举出来的候选：名字里带「当前级→下一级」，价格没有就留 None（看板显示 —）。
    meta["items"] = [dict(name=c.get("name"), price=c.get("cost"),
                         kind=c.get("currency") or "gold")
                     for c in (rec.get("candidates") or [])]
    meta["collect_items"] = rec.get("items") or []
    # 升级结果分三种：真升了 / dry 只挑不点 / 试了没成。看板只认「真升了」，
    # 所以 dry 的候选单独放 dry_upgrade，别让看板把候选显示成已升级。
    up = rec.get("upgrade") or {}
    hero = rec.get("hero") or {}
    if up.get("ok"):
        meta["upgrade"] = up
        meta["upgrades"] = rec.get("upgrades") or [up]
    elif hero.get("ok"):
        meta["upgrade"] = hero
        meta["upgrades"] = rec.get("upgrades") or [hero]
    elif up.get("why") == "dry":
        meta["dry_upgrade"] = dict(name=up.get("target"), price=up.get("price"))
        meta["dry_candidates"] = [a.get("target") for a in (up.get("attempts") or [])]
    elif up:
        meta["upgrade_fail"] = dict(name=up.get("target"), why=up.get("why"))
    meta["alerts"] = rec.get("alerts") or []
    meta["status"] = rec.get("status") or "error"
    if rec.get("error"):
        meta["error"] = rec["error"]
    if rec.get("blocker"):
        # 每轮开头的清挡屏记录（阶梯走了哪几级 / 关不掉时的证据图 / 为什么判被挡）。
        # 看板只看 alerts 里的 blocker_* 也能发现，这份明细给事后复盘用。
        meta["blocker"] = rec["blocker"]
    if rec.get("relocate"):
        meta["relocate"] = rec["relocate"]

    # 工人/星星的内存读数还没定位（是 UI 文本），补一次 OCR 给看板卡片用。
    # 内存的 builders 更准（按等级是否上涨判断在施工），两个都给看板。
    # 超时/报错时不补：这时候 adb / 抓帧很可能已经不正常，别再往里加一条可能挂住的调用。
    try:
        if err is not None:
            raise RuntimeError("skipped on error")
        img = grab()
        w = read_workers(img)
        meta["workers"] = list(w)
        meta["star"] = read_star(img)
    except Exception as e:
        if err is None:
            meta.setdefault("alerts", []).append(f"ocr_workers_failed: {type(e).__name__}")
    meta.setdefault("alerts", [])
    if err is not None:
        raise err                         # 交给 main：超时→写 alert + 走收尾
    return 0 if meta.get("status") == "ok" else 1


# ---------------------------------------------------------------- OCR 后端
def run_ocr(cfg, run_dir, meta):
    """OCR 后端一轮：原巡检流程（截图识别 + 列表升级），一并写同一份 meta。"""
    init_capture()
    t0 = time.time()
    try:
        sh("input keyevent KEYCODE_WAKEUP")
        time.sleep(2)
        sh(f"am force-stop {PKG}")
        time.sleep(1)
        sh(f"am start -n {PKG}/{ACT}")
        img = enter_village()
        if img is None:
            log("进村失败，放弃本轮")
            meta["status"] = "failed"
            meta["error"] = "进村失败"
            return 1
        time.sleep(4.0)                     # 进村后数字还在滚动，读早了会拿到上一屏的残值
        shot(img, os.path.join(run_dir, "before.jpg"))

        before = read_res_vote(3)
        for _ in range(3):                  # 数字没读全就再等一轮
            if before.get("gold") and before.get("elixir") and before.get("dark") is not None:
                break
            time.sleep(1.5)
            before = read_res_vote(3)
        log(f"收取前 {before}")
        meta["before"] = before

        bubbles = find_bubbles(img) if cfg["collect"] else []
        for _ in range(3):
            if bubbles or not cfg["collect"]:
                break
            time.sleep(2.0)
            bubbles = find_bubbles(grab())
        log(f"气泡 {len(bubbles)} 个" + ("" if cfg["collect"] else "（已关闭收集）"))

        ok = 0
        for i, (kind, x, y, _sc) in enumerate(bubbles):
            if ARGS.dry:                     # --dry：不点击，只把目标列出来
                log(f"  [{i+1}/{len(bubbles)}] {kind} ({x},{y}) dry，不点击")
                continue
            if time.time() - t0 > 240:
                log(f"时间到，停在 {i}/{len(bubbles)}")
                break
            st, _shot = collect_one(x, y)
            if st in ("direct", "collect"):
                ok += 1
            log(f"  [{i+1}/{len(bubbles)}] {kind} ({x},{y}) {st}")

        clear_panels()
        time.sleep(3.0)                     # 收集后有金色高亮动画，OCR 会认成乱码，等它结束
        after = read_res_until(3, tries=4, gap=1.2)
        w = read_workers(grab())
        star = read_star(grab())
        gain = {k: (after[k] - before[k]) if after.get(k) is not None and before.get(k) is not None else None
                for k in ("gold", "elixir", "dark")}
        log(f"收取后 {after} | 成功 {ok}/{len(bubbles)} | 收益 {gain}")
        log(f"建筑工人 {w} | 胜利之星 {star}")
        meta.update({"after": after, "gain": gain, "delta": gain, "workers": list(w),
                     "star": star, "bubbles": len(bubbles), "collected": ok})

        bl = open_build_list()
        if bl is not None:
            items = read_build_list(bl)
            log(f"可升级 {len(items)} 项: " +
                "; ".join(f"{i['name']}({i['price']:,},{i['kind']})" for i in items))
            meta["items"] = items
            free_w = w[0] if w[0] is not None else 0   # (空闲, 总数)，不要再减
            rounds = cfg["max_upgrades"] if cfg["upgrade"] else 0
            if free_w >= cfg["min_free_workers"] and items and rounds > 0:
                for _n in range(rounds):
                    # 列表已经开着，把读到的 items 直接传进去，避免重复点锤子把它关掉
                    up = upgrade_from_list(max_price=cfg["max_price"],
                                           kinds=tuple(cfg["upgrade_kinds"]),
                                           items=items if _n == 0 else None,
                                           res=after if _n == 0 else None,   # 用收集后已读到的值，避免再读一次拿到空
                                           w0=w if _n == 0 else None,
                                           dry=ARGS.dry)
                    log(f"升级结果 {up[0] if up else None}")
                    if not up:
                        break
                    if ARGS.dry:                      # 只挑不点：记下候选，别当成真升过
                        meta["dry_upgrade"] = {"name": up[0]["name"], "price": up[0]["price"],
                                               "kind": up[0]["kind"]}
                        break
                    meta["upgrades"].append({"name": up[0]["name"], "price": up[0]["price"],
                                             "kind": up[0]["kind"]})
                    meta["upgrade"] = meta["upgrades"][-1]
                    free_w -= 1
                    if free_w < cfg["min_free_workers"]:
                        break
            else:
                log(f"跳过升级 空闲工人={free_w} 允许升级={rounds}（需 ≥{cfg['min_free_workers']}）")
            time.sleep(1.0)
            clear_panels()
            time.sleep(2.5)                 # 同上：升级后资源栏也有高亮
            final_img = grab()
            shot(final_img, os.path.join(run_dir, "after.jpg"))
            final = read_res_vote(3)
            if final.get("gold") is None and after.get("gold") is not None:
                final = after                 # 面板没关干净时读数会全空，退回收取后的值
                log("最终读数为空，用收取后的值兜底")
            log(f"最终 {final} | 工人 {read_workers(final_img)} | 星星 {read_star(final_img)}")
            meta["final"] = final
        meta["status"] = "ok"
        return 0
    except Exception as e:
        meta["status"] = "error"
        meta["error"] = f"{type(e).__name__}: {e}"
        log(f"异常 {meta['error']}")
        return 1
    finally:
        # 这里只收抓帧；杀游戏 + 锁屏统一交给 main() 的 shutdown_round()：
        # 必须在 meta.json 落盘之后做，否则最后的截图/读数拿不到。
        close_capture()


# ---------------------------------------------------------------- 主流程
def main():
    cfg = coc_config.load()
    if ARGS.backend:
        cfg["backend"] = ARGS.backend
    # 命令行覆盖配置（只对内存后端有意义，OCR 后端读不到这些键也不受影响）
    for cli, key in (("max_targets", "max_targets"), ("max_cost", "max_price"),
                     ("currency", "currency"), ("builders", "builders"),
                     ("include_bb", "include_bb"), ("include_walls", "include_walls")):
        v = getattr(ARGS, cli, None)
        if v is not None:
            cfg[key] = v
    dry = ARGS.dry

    if ARGS.check_login:              # 登录态巡检：不进目录、不抢锁（自己探一下就放手）
        return check_login(cfg)

    # 抢锁：手动跑和 cron 跑共用同一把锁，抢不到就干净退出（不进目录、不碰手机）
    got, why = take_lock()
    if not got:
        print(why, flush=True)
        return 0

    if ARGS.if_due and BACKEND not in ("memory", "proto"):
        ok, now = coc_config.due_now(cfg)
        if not ok:
            return 0                       # 没到点，静默退出（cron 每小时叫一次）
        log(f"到点执行 {now:%Y-%m-%d %H:%M} (北京时间)")

    if BACKEND in ("memory", "proto") and _mem is not None:
        _mem.set_budgets(cfg)

    run_id = time.strftime("%Y%m%d_%H%M%S")
    run_dir = os.path.join(HIST, run_id)
    os.makedirs(run_dir, exist_ok=True)
    meta = {"id": run_id, "start": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "status": "running", "backend": BACKEND, "dry": dry, "sources": SOURCES,
            "before": None, "after": None, "gain": None, "final": None,
            "workers": None, "star": None, "bubbles": 0, "collected": 0,
            "items": [], "upgrade": None, "upgrades": [], "dry_upgrade": None,
            "builders": None, "alerts": [], "duration": None, "dur_s": None,
            "error": None, "config": cfg}
    t0 = time.time()
    rc = 1

    # 看门狗：一轮超过 round_max_s 就抛 RoundTimeout，强制走「落盘 + 收尾」。
    # 定位那三级搜索是唯一能把一轮拖到十几分钟的地方（不拦就是游戏挂一晚白烧屏幕）。
    limit = int(cfg.get("round_max_s") or 0)
    armed = False
    if limit > 0:
        signal.signal(signal.SIGALRM, _on_alarm)
        signal.setitimer(signal.ITIMER_REAL, limit)
        armed = True
    try:
        try:
            if BACKEND == "memory":
                rc = run_memory(cfg, run_dir, meta)
            else:
                rc = run_ocr(cfg, run_dir, meta)
        except RoundTimeout as e:
            meta["status"] = "timeout"
            meta["alerts"].append(f"round_timeout_{limit}s")
            meta["error"] = f"{e}（{limit}s）"
            log(f"⚠ 看门狗：{meta['error']}，马上落盘并收尾")
            rc = 1
    finally:
        if armed:
            signal.setitimer(signal.ITIMER_REAL, 0)   # 先撤熔断，再写盘
            signal.signal(signal.SIGALRM, signal.SIG_DFL)
        meta["duration"] = round(time.time() - t0, 1)
        meta["dur_s"] = meta["duration"]
        meta["end"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        write_meta(run_dir, meta)          # 先落盘：截图/读数/升级证据都在这里了
        log(f"用时 {meta['duration']}s，记录 {run_id}（{BACKEND} 后端）")
        # 再收尾：关游戏 + 锁屏（先杀游戏就拿不到上面的东西了）。
        # 这一段无论上面成功/失败/超时都要跑到，否则游戏就白挂一晚。
        try:
            meta["shutdown"] = shutdown_round(cfg)
        except Exception as e:
            meta["shutdown"] = dict(ok=False, error=f"{type(e).__name__}: {e}")
            log(f"收尾失败 {meta['shutdown']['error']}")
        finally:
            write_meta(run_dir, meta)      # 把收尾结果补进 meta
        prune()
    return rc


if __name__ == "__main__":
    sys.exit(main())
