#!/usr/bin/env python3
"""内存后端的一轮巡检：唤醒 → 进村 → 收资源 → 数工人 → 内存枚举升级目标 → 面板三级校验升级。

这是 config 里 backend = "memory" 时 coc_patrol_run.py 真正跑的东西。它和 OCR 后端的
区别不只是「数字从哪来」，更是「升级怎么保证不点错」：

  决策全部来自内存：资源值、增量、工人占用、建筑类型/等级/坐标、扣费验证。
  截图只做两件联锁的事：① 画面变暗 = 弹了模态框；② 锚点/气泡反解镜头缩放平移，
  把标定坐标映射到当前画面。三层面板校验（打开→标题等级→价格币种→确认页）保证
  每一次真实点击都对准了「这一栋的升级按钮」，任一试不过就关面板退出。

硬目标「别让工人闲着」：
  每轮先数空闲工人（按建筑池里的实际等级涨没涨判断，不靠冷却时间猜），
  每轮最多试 min(候选数, 空闲工人数, max_targets) 个目标，一个工人都没空就一个面板都不开。

用法（一般不用直接跑，走 coc_patrol_run.py --backend memory）:
  python3 coc_mem_auto.py --dry            # 只读不点，打印一轮计划
  python3 coc_mem_auto.py --plan           # 只打印内存枚举出的升级计划
  python3 coc_mem_auto.py                  # 真跑一轮（收资源 + 按需升级）
"""
import argparse
import datetime
import json
import os
import re
import sys
import time

import cv2

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import coc_backend_mem as mem
import coc_mem_buildings as bldlib
import coc_mem_panel as panel
import coc_login_age as login_age

STATE = os.path.join(HERE, "coc_auto_state.json")   # 施工跟踪 / 冷却 / 失败计数
LOGD = os.path.join(HERE, "logs")                   # 证据图（面板 / 确认页 / 扣费后）
LOGIN_STALE = os.path.join(HERE, "coc_login_stale.json")   # 掉登录页后留的标记（登录只能用户本人做）


def _login_stale():
    """上次掉登录页还留着的标记。

    为什么要它：登录态一失效，QQ/微信登录只能用户本人点，程序无论重试多少次都进不去。
    没有这个标记时，cron 每轮会白白拉起游戏、等 15 秒、再失败、再关掉——白烧电、白报警。
    超过 24 小时就自动失效（用户可能已经重登过，只是没跑过成功轮），让它自己重试一次。
    """
    try:
        d = json.load(open(LOGIN_STALE))
        ts = int(d.get("ts") or 0)
    except Exception:
        return None
    if not ts or time.time() - ts > 24 * 3600:
        return None
    return d


def _set_login_stale(on, note=""):
    if on:
        try:
            json.dump(dict(ts=int(time.time()), at=iso_now(), note=note),
                      open(LOGIN_STALE, "w"), ensure_ascii=False)
        except Exception:
            pass
    else:
        try:
            os.remove(LOGIN_STALE)
        except Exception:
            pass

DIM_TH = mem.DIM_TH     # 亮度判据只有一份（定义在 coc_backend_mem 的挡屏阶梯里）
RECONNECT = [1105, 926]  # 「重新载入游戏」（UI 固定坐标，不随镜头变）
JPG_MATCH_S = 240      # 回填时长时，确认页截图和这笔升级的时间戳最多差这么多秒

# ---------------------------------------------------------------- 能点哪里（2220×1080 横屏）
# 屏幕外过滤 + 「点得安全」判定。两个都要跟镜头无关：镜头拉远后村庄菱形会铺到画面四角，
# 但 HUD 永远在原处，所以「安全」不是「画面中间一个小框」，而是「不压在任何 HUD 控件上」。
PLAY_BOX = (8, 8, 2212, 1040)   # 上/左/右各留 8px，底部到 1040（再下面是系统手势条）

# HUD 控件实测范围（2026-12-11 逐块量过：资源条 / 商店 / 战争 / 底栏按钮）。
# 为什么不用原来的 230~1900 / 150~900：那个框是「画面正中间一块」，而全镜头下村庄四角
# 就在 150~900 之外——整屏候选全被标成 unsafe，排序降权后轮到它们时点下去就是贴着 HUD
# 的边点（实测：Gold Mine 屏 y=983 和 y=112，两边都是 unsafe）。真正危险的只有下面几块：
# 点进去会开商店/礼包/战斗页（实测过一轮开了两次礼包弹层）。
# 防误点不靠这个判定一道门，而靠三层面板校验：点完先看开的是不是「这一栋、这一级」
# 的面板（title_level == 内存等级），不对就换偏移重点，再不对就关面板放弃。
HUD_RECTS = (
    (0, 0, 200, 180),          # 左上角 大本营信息卡（等级/名字/进度条）
    (0, 180, 160, 350),        # 奖杯
    (0, 350, 210, 650),        # 部落 / 聊天 / 联赛按钮
    (0, 650, 240, 1080),       # 左下角 战斗 / 表情 / 主播
    (1800, 0, 2220, 250),      # 右上资源条 + 宝石/奖章加号
    (1980, 250, 2220, 1080),   # 右侧 免费 / 胜利之星 / 工人数 / 建造
    (300, 900, 730, 1080),     # 底栏 战斗日志 / 宝箱 / 礼包 / 箭头
    (1380, 900, 1900, 1080),   # 底栏 宝箱 / 星星 / 礼盒 / 征募
)
HUD_PAD = 12                   # 外扩：点在手势热区边上也算压到


def hud_hit(x, y, pad=HUD_PAD):
    """这个点是不是压在某个 HUD 控件上（含外扩 pad）"""
    for (x0, y0, x1, y1) in HUD_RECTS:
        if x0 - pad <= x <= x1 + pad and y0 - pad <= y <= y1 + pad:
            return True
    return False


def _price_sane(p):
    """面板读出来的升级价像不像真价。

    建筑/陷阱的升级价都是整千（1,200,000 / 800,000 / 240,000），OCR 却会把
    「1,200,000」读成「120006」、「1,900,000」读成「190006」——末位不是 000。
    这种价不能拿来比预算（120006 < 594545 会放行，实际 120 万根本买不起，
    点下去确认按钮是灰的、一分钱不扣，白花一分钟），也不能写进价格表。
    """
    try:
        v = int(p)
    except (TypeError, ValueError):
        return False
    return v >= 1000 and v % 1000 == 0


def iso_now():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def iso_of(ts):
    """epoch → 本地 ISO；拿不到就 None（页面靠 started_ts 算，ISO 只是给人看的）"""
    try:
        return datetime.datetime.fromtimestamp(float(ts)).astimezone().isoformat(
            timespec="seconds")
    except (TypeError, ValueError, OSError):
        return None


def parse_iso_ts(s):
    """ISO 字符串 → epoch（老记录里 last_round.ts 是 ISO，不是数字）"""
    if not s:
        return None
    try:
        return int(datetime.datetime.fromisoformat(str(s)).timestamp())
    except (TypeError, ValueError):
        return None


def jload(p, d=None):
    try:
        with open(p) as f:
            return json.load(f)
    except Exception:
        return d


def jsave(p, obj):
    tmp = p + ".tmp"
    # default=float：镜头解算出来的值可能是 numpy 标量，json 不认
    fd = open(tmp, "w")
    try:
        json.dump(obj, fd, ensure_ascii=False, indent=1, default=float)
    finally:
        fd.close()
    os.replace(tmp, p)


class MemAuto:
    """一轮巡检的执行者。一个进程用一个实例，run_round() 可重复调用。"""

    def __init__(self, cfg, args=None, quiet=False):
        self.cfg = cfg or {}
        self.a = args or argparse.Namespace()
        self.quiet = quiet
        # 时间预算（等进村 / 单级定位 / 整轮定位）先从 config 应用到后端模块，
        # 之后所有 relocate / 搜索都按它算，不另传参。
        self.budgets = mem.set_budgets(self.cfg)
        self.s = mem.shell()
        self.ast = jload(STATE, {}) or {}
        self.bld = bldlib.Buildings(s=self.s, log=None if quiet else mem.log)
        self.bstate = {}
        self.n_cand_all = 0
        self.n_plan = 0
        self.cand_head = []
        self.rec = None         # run_round 的进行中结果（超时也能拿来落盘）

    # ---------------- 参数（配置 + 命令行合一） ----------------
    def opt(self, name, default=None):
        v = getattr(self.a, name, None)
        if v is None:
            v = self.cfg.get(name, default)
        return v

    def log(self, msg):
        if not self.quiet:
            mem.log(msg)

    # ---------------- 币种 ----------------
    def caps(self):
        """每个币种的单次花费上限（config 里各管各的；max_price 是老配置的金币上限）"""
        gold = self.opt("max_cost_gold")
        if gold is None:
            gold = self.opt("max_price", 3_000_000)
        return {"gold": int(gold or 0),
                "elixir": int(self.opt("max_cost_elixir", 6_000_000) or 0),
                "dark": int(self.opt("max_cost_dark", 100_000) or 0)}

    def kinds(self):
        """允许花的币种（按优先级排：圣水满仓先花圣水，暗黑量少排第二，金币最后）"""
        ks = self.opt("upgrade_kinds") or ["gold"]
        cur = self.opt("currency")
        if cur and cur != "any":
            ks = [cur]                      # 老配置只写了 currency，就按它来
        prio = self.opt("upgrade_currency_priority") or ["elixir", "dark", "gold"]
        out = [k for k in prio if k in ks]
        return out + [k for k in ("gold", "elixir", "dark") if k in ks and k not in out]

    def cur_prio(self):
        return {c: i for i, c in enumerate(self.kinds())}

    # ---------------- 读数 ----------------
    def read(self, retries=2):
        """读一次四项资源；读不到返回 None（read_all 内部会尝试重定位）。"""
        return mem.read_all(retries=retries)

    def shot(self, path, quality=82):
        """存一张 JPEG 证据图（原始 PNG 4.6MB，JPEG 质量 82 约 250KB）。"""
        tmp = path.rsplit(".", 1)[0] + ".png"
        if not mem.screencap(tmp):
            return None
        try:
            im = cv2.imread(tmp)
            if im is not None:
                cv2.imwrite(path, im, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
                return path
        except Exception:
            return tmp
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return None

    def brightness(self, img):
        if img is None:
            return None
        return float(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).mean())

    # ---------------- 弹窗 ----------------
    # 挡屏处理全部走 mem.clear_blocker（阶梯在 coc_backend_mem 里）。这里只保留
    # 一个薄封装，方便别的模块照样用 self 的日志/异常处理。
    def clear_blocker(self, im=None, tries=6, note=""):
        try:
            return mem.clear_blocker(im, tries=tries, note=note)
        except Exception as e:
            self.log(f"  清挡屏失败 {type(e).__name__}: {e}")
            return dict(ok=False, steps=[], alert="blocker_error",
                        err="%s: %s" % (type(e).__name__, e))

    # ---------------- 在建（工人 / 实验室共用的记录视图） ----------------
    def _upgrade_view(self, k, v, now_lv, tnow, max_h):
        """一条在建记录 → 页面/日志要的字段（进度、剩余、时间是否近似）"""
        try:
            nm, lv, _pos = k.split("|")
            lv = int(float(lv))
        except Exception:
            nm, lv = v.get("type") or v.get("name") or k, None
        started = v.get("started_ts") or v.get("ts") or None
        try:
            started = int(float(started)) if started else None
        except (TypeError, ValueError):
            started = None
        dur_s = v.get("duration_s")
        try:
            dur_s = int(float(dur_s)) if dur_s else None
        except (TypeError, ValueError):
            dur_s = None
        age = (tnow - started) if started else None
        item = dict(
            key=k, type=nm, name=v.get("name") or nm,
            from_level=lv, to_level=v.get("target_level") or (lv + 1 if lv is not None else None),
            now_level=now_lv,
            started_ts=started, started_at=v.get("started_at") or iso_of(started),
            duration_s=dur_s, duration_text=v.get("duration_text"),
            duration_source=v.get("duration_source"),
            elapsed_s=int(age) if age is not None else None,
            age_h=round(age / 3600, 1) if age is not None else None,
            cost=v.get("paid") or {}, currency=v.get("currency"),
            price=v.get("price_panel"),
            estimated=bool(v.get("started_estimated") or v.get("duration_estimated")),
            expired=bool(age is not None and age > max_h),
        )
        if dur_s and age is not None:
            item["remaining_s"] = max(0, int(dur_s - age))
            item["progress"] = round(min(1.0, max(0.0, age / dur_s)), 3)
        else:
            item["remaining_s"] = None
            item["progress"] = None       # 时长未知 → 页面不画百分比，只显示已过时间
        return item

    def _duration_from_confirm_jpg(self, type_name, ts):
        """老记录补时长：找这笔升级当时存的确认页截图，把「升级时间」读出来。

        为什么不用「上一轮巡检时间」估：那一轮里其实就存了确认页截图（logs/up_*_confirm_*.jpg），
        上面的时长是真的，读它比估准。找不到截图就返回 None —— 页面显示「时长未知」。
        """
        import glob
        if not type_name or not ts:
            return None
        stem = str(type_name).replace(" ", "_")
        pats = [os.path.join(LOGD, "*_confirm_%s.jpg" % stem),
                os.path.join(LOGD, "*_confirm_%s_*.jpg" % stem)]
        best = None
        for p in [x for pat in pats for x in glob.glob(pat)]:
            m = re.search(r"(\d{8})-(\d{6})", os.path.basename(p))
            if not m:
                continue
            try:
                ft = int(datetime.datetime.strptime(m.group(1) + m.group(2),
                                                    "%Y%m%d%H%M%S").timestamp())
            except ValueError:
                continue
            d = abs(ft - int(ts))
            if d <= JPG_MATCH_S and (best is None or d < best[0]):
                best = (d, p)
        if not best:
            return None
        try:
            im = cv2.imread(best[1])
            d = panel.read_duration(im) if im is not None else {}
        except Exception as e:
            self.log(f"  [builders] 回填时长读图失败 {best[1]}: {e}")
            return None
        if not d.get("seconds"):
            return None
        return dict(seconds=d["seconds"], text=d.get("text"), jpg=os.path.basename(best[1]))

    def backfill_upgrades(self, up=None):
        """给老记录补齐「开始时间 / 总时长」。写回状态，只做一次。

        开始时间：`ts`（真升级那一刻写的）优先；真没有才用最近一轮巡检时间近似，并标 estimated。
        总时长：这条升级真跑过确认页的话，logs 里那张确认页截图上有真值，读出来。
                读不到就留 None，页面显示「时长未知（下一笔起精确）」——不编。
        """
        up = self.ast.get("mem_upgrades") or {} if up is None else up
        if not up:
            return 0
        last_round = parse_iso_ts((self.ast.get("last_round") or {}).get("ts"))
        n = 0
        for k, v in up.items():
            changed = False
            if not v.get("started_ts"):
                ts = v.get("ts") or last_round or int(time.time())
                v["started_ts"] = int(ts)
                v["started_at"] = iso_of(ts)
                v["started_estimated"] = not v.get("ts")   # 用巡检时间凑的才算近似
                changed = True
            if not v.get("type") or not v.get("from_level"):
                # 老记录没存类型/起始等级（早期版本只存了「Wizard Tower(9→10)」这个名字）
                m = re.match(r"^(.+?)\s*[（(]\s*(\d+)\s*(?:→|->)\s*(\d+)\s*[)）]",
                             str(v.get("name") or ""))
                if m:
                    v["type"] = v.get("type") or m.group(1).strip()
                    v["from_level"] = v.get("from_level") or int(m.group(2))
                    v["target_level"] = v.get("target_level") or int(m.group(3))
                    changed = True
            if not v.get("target_level"):
                try:
                    v["target_level"] = int(k.split("|")[1]) + 1
                except (IndexError, ValueError):
                    m = re.search(r"\((\d+)\s*[→\-]>?\s*(\d+)\)", str(v.get("name") or ""))
                    if m:
                        v["target_level"] = int(m.group(2))
                changed = True
            if not v.get("currency") and v.get("paid"):
                v["currency"] = next(iter(v["paid"]))
                changed = True
            if not v.get("duration_s"):
                got = self._duration_from_confirm_jpg(v.get("type") or k.split("|")[0],
                                                      v.get("started_ts"))
                if got:
                    v.update(duration_s=got["seconds"], duration_text=got.get("text"),
                             duration_source="confirm_jpg", duration_estimated=False,
                             backfill_jpg=got.get("jpg"))
                    changed = True
                    self.log(f"  [builders] {v.get('name') or k} 补到时长 "
                             f"{got.get('text')}（{got.get('seconds')}s，来自 {got.get('jpg')}）")
            if changed:
                n += 1
        r = self.ast.get("mem_research") or {}
        if r and not r.get("duration_s"):
            # 老研究记录只有 hours（确认页「升级时间」当时只读到了天/小时）
            try:
                hrs = float(r.get("hours") or 0)
            except (TypeError, ValueError):
                hrs = 0
            if hrs:
                r["duration_s"] = int(round(hrs * 3600))
                r["duration_source"] = "hours"
                r["duration_estimated"] = False
                if not r.get("started_ts"):
                    r["started_ts"] = int(float(r.get("ts") or time.time()))
                    r["started_at"] = iso_of(r["started_ts"])
                self.ast["mem_research"] = r
                n += 1
        if n:
            self.ast["mem_upgrades"] = up
            jsave(STATE, self.ast)
        return n

    def builders_state(self, prune=True):
        """数一下还有几个工人在施工 —— 硬目标「工人不闲着」靠这个判断。

        怎么数：mem_upgrades 里每一笔真升级都记了 (类型|等级|x,y)。升级完成时游戏会把
        那栋建筑的等级 +1，所以「状态里记着、而实例等级还是升级前的那个」= 还在施工。
        等级涨了 → 工人已经释放（顺手把这条从状态里清掉，不靠 24h 冷却去猜）。

        另外还有两个上界：
          build_max_h（默认 168h）超过这么久还没涨级 = 当作状态失效，不计入忙碌
          （用户手动取消了施工、或这一笔其实没扣钱时会出现）
        找不到实例（被拆了/坐标变了）→ 也算释放。

        状态迁移分两种，都写进 builds_done（页面上的历史明细读它）：
          done     等级真的涨了 → kind=done，记完成时间 + 实际耗时
          expired  超过 build_max_h 没动静 → kind=expired（「状态失效」，不是「已完成」）
        """
        total = int(self.opt("builders", 5) or 5)
        self.backfill_upgrades()
        up = self.ast.get("mem_upgrades") or {}
        if not up:
            return dict(total=total, busy=0, idle=total, pending=[], in_progress=[], done=0)
        try:
            rows = self.bld.snapshot()
        except Exception as e:
            self.log(f"  [builders] 读建筑池失败: {e}")
            rows = []
        cur = {(r["name"], r["x"], r["y"]): r["level"] for r in rows}
        max_h = float(self.opt("build_max_h", 168) or 168) * 3600
        tnow = time.time()
        busy, pending, done = 0, [], []
        for k, v in list(up.items()):
            try:
                nm, lv, pos = k.split("|")
                lv = int(float(lv))
                x, y = [float(s) for s in pos.split(",")]
            except Exception:
                done.append((k, v, "expired", None))
                continue
            now_lv = cur.get((nm, x, y)) if rows else None
            age = tnow - float(v.get("started_ts") or v.get("ts") or 0)
            if rows and now_lv is not None and now_lv > lv:
                done.append((k, v, "done", now_lv))      # 等级涨了 = 施工完成，工人已释放
            elif age > max_h:
                done.append((k, v, "expired", now_lv))   # 太久没动静：状态失效
            else:
                busy += 1
                pending.append(self._upgrade_view(k, v, now_lv, tnow, max_h))
        if prune and done:
            hist = self.ast.get("builds_done") or []
            for k, v, kind, now_lv in done:
                up.pop(k, None)
                view = self._upgrade_view(k, v, now_lv, tnow, max_h)
                hist.append(dict(
                    key=k, kind=kind, at=iso_now(), ts=int(tnow),
                    name=view.get("name"), type=view.get("type"),
                    from_level=view.get("from_level"), to_level=view.get("to_level"),
                    now_level=now_lv,
                    started_ts=view.get("started_ts"), started_at=view.get("started_at"),
                    duration_s=view.get("duration_s"), duration_text=view.get("duration_text"),
                    actual_s=view.get("elapsed_s"),
                    cost=view.get("cost"), currency=view.get("currency"),
                    estimated=view.get("estimated")))
            self.ast["mem_upgrades"] = up
            self.ast["builds_done"] = hist[-60:]
        idle = max(0, total - busy)
        return dict(total=total, busy=busy, idle=idle, pending=pending,
                    in_progress=pending, done=len(done),
                    expired=len([d for d in done if d[2] == "expired"]))

    # ---------------- 目标 ----------------
    def mem_targets(self, res=None, T=None):
        """用内存枚举出可升级目标，并算这一轮允许试几个（受空闲工人数约束）。"""
        a = self.a
        try:
            kinds = self.kinds()
            tg = bldlib.discover_upgrade_targets(
                self.bld, res=res, T=T, currency="any",
                max_cost_by_currency={c: self.caps()[c] for c in kinds},
                include_bb=bool(self.opt("include_bb", False)),
                include_walls=bool(self.opt("include_walls", True)),
                tap_dy=self.opt("tap_dy", None),
                allow_unknown_price=True, log=None if self.quiet else mem.log)
        except Exception as e:
            self.log(f"  [targets] 枚举失败: {type(e).__name__}: {e}")
            return []
        up = {}
        for k, v in (self.ast.get("mem_upgrades") or {}).items():
            up.setdefault(self._inst_of_key(k), v)      # 只按实例比，不认等级
        bad_tap = self._bad_tap_set()
        now = time.time()
        cd = float(self.opt("mem_cooldown_h", 24) or 24) * 3600
        out, retry = [], []
        prio = self.cur_prio()
        n_building = 0
        n_bad = 0
        for t in tg:
            if t["currency"] not in prio:
                continue
            key = "%s|%d|%.1f,%.1f" % (t["name"], t["level"], t["x"], t["y"])
            inst = self._inst_of_key(key)
            last = up.get(inst)
            if last:
                # 还在施工的（拿确认页记下的时长算，没到点）绝对不能再点。
                # 内存里施工中的建筑读的是「升完后的等级」，所以它会以新等级的候选身份
                # 重新出现；再点一次只会开一个没价格的面板白白放弃（no_price）。
                # 曾经 Dark Elixir Drill(7→8) 就是这么被重复点了——冷却 24h 早过了，
                # 但工程要 3 天，光靠冷却拦不住。
                el = now - (last.get("started_ts") or last.get("ts") or 0)
                dur = last.get("duration_s") or 0
                if dur and el < dur:
                    n_building += 1
                    continue
                if now - last.get("ts", 0) < last.get("cd", cd):
                    continue
            sx, sy = t["screen"]
            if not (PLAY_BOX[0] <= sx <= PLAY_BOX[2]
                    and PLAY_BOX[1] <= sy <= PLAY_BOX[3]):
                continue                      # 屏幕外（/ 到外边手势条上）的点不到
            safe = not hud_hit(sx, sy)
            item = dict(name="%s(%d→%d)" % (t["name"], t["level"], t["level"] + 1),
                        tap=t["calib"], currency=t["currency"],
                        cost=t["price"], _key=key, _safe=safe,
                        _level=t["level"], _type=t["name"], _dy=t.get("tap_dy"),
                        _world=[t["x"], t["y"]], _screen=t["screen"],
                        # 标定空间的投影点 + 这一类型的点击偏移：位姿一变（镜头被推走），
                        # 点击点要能按新位姿重算，不能拿轮开始时那份过期坐标去点
                        _calib0=[round(t["calib"][0] - float(t["tap_dx"] or 0), 1),
                                 round(t["calib"][1] - float(t["tap_dy"] or 0), 1)],
                        _off=[float(t["tap_dx"] or 0), float(t["tap_dy"] or 0)])
            if inst in bad_tap:
                # 点位黑名单不等于「这栋不能升」：这几轮它的点位确实没开对，但偏移阶梯
                # 和学到的偏移都在变。以前直接 continue，结果**唯一**买得起的圣水建筑
                # （三个 Gold Storage 13→14，2.8M 圣水）全被封着，工人闲着也不动手。
                # 现在降权到最后一档，只有正常候选喂不饱空闲工人时才拿出来试。
                item["_retry"] = True
                retry.append(item)
                n_bad += 1
            else:
                out.append(item)
        # 排序：点击点安全（绝不点 HUD 边上）→ **买得起**（这才是「别让工人闲着」
        # 的意思）→ 币种优先级（圣水满仓先花圣水）→ 价格已知 → 便宜的。
        # 以前第二个键是币种优先级、没有「买得起」这一档，结果有一轮 5 个名额全给了
        # 买不起的金币候选（迫击炮/电磁塔/法师塔/防空），买得起的圣水金矿/储金罐
        # 一个都没轮到 —— 有闲置工人却 0 笔升级就是这么来的。
        bal = {c: ((res or {}).get(c) or 0) for c in kinds}
        caps_all = self.caps()

        def _afford(x):
            """0 买得起 / 1 价未知（值得试）/ 2 肯定买不起或超上限"""
            p = x["cost"]
            if p is None or not _price_sane(p):
                return 1
            if caps_all.get(x["currency"]) and p > caps_all[x["currency"]]:
                return 2
            return 0 if p <= (bal.get(x["currency"]) or 0) else 2

        # 顺序：点击点安全（绝不点 HUD 上）→ 买得起 → 币种优先级 → 价格已知 → 便宜。
        # 「买得起」必须排在币种优先级前面：以前有一轮 5 个名额全给了买不起的金币候选，
        # 买得起的圣水金矿/储金罐排在后面一个都没轮到。
        def _rank(x):
            return (bool(x.get("_retry")), not x["_safe"], _afford(x),
                    prio.get(x["currency"], 9), x["cost"] is None, x["cost"] or 0)

        out.sort(key=_rank)
        bs = self.builders_state()
        # 内存里的 busy 是「按 mem_upgrades 记录推出来的」，跟游戏自己数的不是一回事：
        # 12-11 05:27 那轮推出来 busy=4 / idle=1，游戏右下角写的是 0/5，点完「确认」
        # 只弹一个「所有建筑工人都很忙！」——三个候选 × 每次 ~40s，白烧 2 分钟。
        # 所以只要 OCR 读出「空闲 0 / 总数 == 内存总数」，就按 0 算（这条路不靠推）。
        if bs.get("idle", 0) > 0:
            try:
                have, tot = mem.read_workers()
            except Exception:
                have = tot = None
            if have == 0 and tot and tot == bs.get("total"):
                self.log(f"  [targets] 内存推出来的空闲工人是 {bs['idle']}，但游戏右下角写着 "
                         f"0/{tot}：按 0 算（点确认只会弹「所有建筑工人都很忙」）")
                bs["idle_mem"] = bs["idle"]
                bs["idle"] = 0
                bs["why_hud"] = "hud_no_builder"
        # 点位黑名单里的实例：只拿来补「正常候选不够喂满空闲工人」的那个缺口，
        # 排在所有正常候选之后（_retry 是第一排序键）。
        if retry and bs["idle"] > len(out):
            retry.sort(key=_rank)
            add = retry[:max(0, bs["idle"] - len(out))]
            out.extend(add)
            out.sort(key=_rank)
            self.log(f"  [targets] 正常候选只有 {len(out) - len(add)} 个，不够 {bs['idle']} 个"
                     f"空闲工人：放开 {len(add)} 个点位黑名单实例重试（{', '.join(x['name'] for x in add)}）")
        elif n_bad:
            self.log(f"  [targets] 点位黑名单里的 {n_bad} 个实例这轮不用（正常候选已够喂满工人）")
        self.n_cand_all = len(out)          # 截断前的真实候选数（日志里要如实反映）
        if n_building:
            self.log(f"  [targets] 跳过 {n_building} 个还在施工的实例（内存读到的是升完等级）")
        self.bstate = bs
        # 每轮最多试「候选数」和「空闲工人数」里小的那个；
        # 一个工人都没空就一个面板都不用开（不开面板 = 不浪费点击 = 不发热）
        cap = min(len(out), bs["idle"])
        max_targets = int(self.opt("max_targets", 6) or 0)
        if max_targets:
            cap = min(cap, max_targets)
        self.n_plan = max(0, cap)
        self.cand_head = out[:5]            # 只有观测价值：工人全忙时也把候选记进日志
        if bs["idle"] <= 0:
            self.bstate["why_skip"] = bs.get("why_hud") or "no_idle_builder"
            return []
        self.bstate["why_skip"] = None
        # 多给几个备选：计划里总会有候选失败（点位点到隔壁建筑、价格读不出来），
        # 失败一个就少一个工人干活。执行侧按「成交数 >= n_plan」停，备选只是补位。
        spare = int(self.opt("mem_spare_targets", 3) or 0)
        take = min(len(out), cap + spare) if cap else 0
        return out[:take]

    # ---------------- 升级 ----------------
    def _shot_panel(self, name):
        os.makedirs(LOGD, exist_ok=True)
        base = os.path.join(LOGD, "up_%s_%s" % (
            datetime.datetime.now().strftime("%Y%m%d-%H%M%S"),
            name.replace(" ", "_")))
        return self.shot(base + ".jpg")

    def _bad_tap_set(self):
        """点位黑名单 → 实例集合（带过期）。

        mem_bad_tap 原来是「一串字符串、永不过期」。这些记录是旧版本攒下来的
        （那时候面板读不到价、点位偏移也不对），一直留在里面会把买得起的实例
        永久封死 —— 有一轮 16 条黑名单里就有金矿/储金罐/暗黑钻井，剩下的候选
        全是买不起的。改成 {实例: 加入时间}，超过 mem_bad_tap_days 天就放开重试；
        没有时间戳的旧记录一律放开（重新试一次，再失败会带着时间戳重新记上）。
        """
        days = float(self.opt("mem_bad_tap_days", 7) or 7)
        raw = self.ast.get("mem_bad_tap") or {}
        now = time.time()
        out, keep, dropped = set(), {}, 0
        items = raw.items() if isinstance(raw, dict) else [(k, 0) for k in raw]
        for k, ts in items:
            inst = self._inst_of_key(k)
            try:
                ts = float(ts or 0)
            except (TypeError, ValueError):
                ts = 0.0
            if ts and now - ts < days * 86400:
                out.add(inst)
                keep[inst] = ts
            else:
                dropped += 1
        if dropped:
            self.log(f"  [targets] 放开 {dropped} 个点位黑名单（超过 {days:.0f} 天或没有"
                     f"时间戳，重新试一次）")
        self.ast["mem_bad_tap"] = keep
        return out

    @staticmethod
    def _place(t, T):
        """按当前位姿把「建筑网格坐标」换算成点击点 → (x, y)

        为什么要重算：目标列表是轮开始时按当时的位姿投影出来的（t["_screen"]），
        而镜头在一轮里会被游戏自己推走。位姿一变，t["_screen"] 就是过期的坐标，
        拿它点下去落在哪栋楼上全看运气（19:00 那轮 5 个候选全点到城墙上）。
        """
        ox, oy = t.get("_off") or (0, 0)
        cx, cy = t.get("_calib0") or (0, 0)
        T = T or {}
        s = float(T.get("s") or 1.0)
        return (s * cx + float(T.get("tx") or 0) + ox,
                s * cy + float(T.get("ty") or 0) + oy)

    def _tap_ladder(self, t, T=None):
        """这一笔要试的点击偏移，按顺序 → [(dx, dy), ...]

        第一下永远是「学到过的偏移」，然后是原始投影点 (0,0)，再往上下左右补几条。
        为什么要阶梯：投影点落在建筑顶棱，矮的/瘦的建筑本体在下面几十像素处，
        同一个偏移对不同建筑（甚至同类型不同等级）都能落到隔壁 —— 实测 8 级法师塔
        要往下 45px 才点得中，28px 点到的是它前面那道墙。以前一次点不中就放弃，
        每轮都撞同一堵墙。

        学到的偏移按**标定空间**存（存的时候除过 s，用的时候乘回去）：
        镜头一缩放（实测 s 每轮在 0.96~1.03 之间跳），屏幕像素级的偏移就跟着失效，
        存在标定空间里才跟缩放无关。老记录是按 s≈1 存的，差的那几个百分点可以忽略。
        """
        inst = self._inst_of_key(t["_key"])
        max_try = int(self.opt("mem_tap_tries", 4) or 4)
        if max_try < 1:
            max_try = 1
        s = float((T or {}).get("s") or 1.0)
        cand = []
        for o in ((self.ast.get("mem_tap_off") or {}).get(inst),
                  (self.ast.get("mem_tap_off_type") or {}).get(t["_type"])):
            if isinstance(o, (list, tuple)) and len(o) == 2:
                cand.append((int(round(float(o[0]) * s)), int(round(float(o[1]) * s))))
        cand.append((0, 0))
        # 2D 阶梯：先沿建筑本体的竖向找（顶棱 → 楼身），再左右各补一格。
        # 一格 17px 是按「屏幕上一个建筑本体约 55px」定的，跳太大容易整栋跳过去。
        cand.extend([(0, 17), (0, 34), (0, -17), (-22, 34), (22, 34), (0, 51),
                     (-22, 17), (22, 17), (-22, -17), (22, -17)])
        out = []
        for o in cand:
            if o not in out:
                out.append(o)
        return out[:max_try]

    def _learn_tap_off(self, t, dx, dy, T=None):
        """这一笔是挪了偏移才点中的 → 记住，下一笔/下一轮第一下就用它"""
        if not dx and not dy:
            return
        s = float((T or {}).get("s") or 1.0) or 1.0
        cx, cy = int(round(dx / s)), int(round(dy / s))     # 存标定空间（与缩放无关）
        inst = self._inst_of_key(t["_key"])
        d = self.ast.setdefault("mem_tap_off", {})
        if d.get(inst) != [cx, cy]:
            d[inst] = [cx, cy]
            self.ast.setdefault("mem_tap_off_type", {})[t["_type"]] = [cx, cy]
            self.log("  [upgrade] %s 的点击偏移记成 (%+d,%+d)（标定空间，下一笔直接用）"
                     % (t["name"], cx, cy))

    @staticmethod
    def _inst_of_key(key):
        """'Gold Storage|12|54.0,78.0' → 'Gold Storage|54.0,78.0'

        为什么去掉等级：建筑一开工，内存里读到的等级就是「升完的等级」（12→13 时读成 13），
        同一个实例前后 key 就差一位，冷却和黑名单全对不上，升级中的建筑会被当成新候选
        反复点（点了只会「认不到确认页」，白烧一次点击和十几秒）。
        """
        p = str(key).split("|")
        return "%s|%s" % (p[0], p[2]) if len(p) == 3 else str(key)

    def _note_fail(self, t, why):
        fails = self.ast.setdefault("mem_fails", {})
        k = self._inst_of_key(t["_key"])
        fails[k] = fails.get(k, 0) + 1
        self.ast.setdefault("upgrade_fails", []).append(
            dict(target=t["name"], ok=False, why=why, at=iso_now()))
        self.ast["upgrade_fails"] = self.ast["upgrade_fails"][-20:]
        if fails[k] >= 2 and why in ("no_price", "no_charge"):
            bldlib.note_blocked(t["_type"], t["_level"], reason=why)
        if fails[k] >= 2 and (why.startswith("wrong_building")
                              or why in ("no_panel", "no_confirm_page")):
            # 点位问题：只封这一个实例，别把整个类型封掉。
            # 记时间戳，超过 mem_bad_tap_days 天放开重试（偏移阶梯也在变，
            # 永久封死等于把买得起的实例永远关在门外）。
            bt = self.ast.setdefault("mem_bad_tap", {})
            if isinstance(bt, list):                    # 旧格式
                bt = {self._inst_of_key(x): 0 for x in bt}
                self.ast["mem_bad_tap"] = bt
            if k not in bt:
                bt[k] = time.time()
                self.log(f"  [upgrade] {t['name']} 点位连续 2 次都没开对，实例加入 mem_bad_tap")

    def idle_after_upgrade(self, n_ok, builders, alerts=None):
        """升级做完后还剩几个空闲工人。

        idle_after 是验收「有闲置工人却不升级」的那个数，不能自己减出来：
        idle - n_ok 与 n_ok 永远对得上，等于没有验。所以升完复读一遍建筑池；
        两个数不一致就记 alert（说明有笔「成交」其实没占住工人）。

        复读用 builders_state(prune=False)：只读不清理状态，就算读岔了也不会把
        刚开的施工记录当成已完成删掉（下一次点击会重新点同一栋）。
        """
        builders = builders or {}
        idle0 = int(builders.get("idle") or 0)
        arith = max(0, idle0 - n_ok)
        idle_after, src, busy_after = arith, "arith", None
        if n_ok:
            try:
                bs2 = self.builders_state(prune=False)
                busy_after = int(bs2.get("busy") or 0)
                idle_after, src = int(bs2.get("idle") or 0), "reread"
                self.log(f"  [builders] 升级后复读建筑池：忙 {busy_after}/{bs2.get('total')}，"
                         f"空闲 {idle_after}（本轮成交 {n_ok} 笔，算术值 {arith}）")
                if idle_after != arith:
                    if alerts is not None:
                        alerts.append("idle_after_mismatch")
                    self.log(f"  [builders] ⚠ 复读空闲 {idle_after} ≠ 算术值 {arith}，"
                             f"以复读为准（有一笔「成交」没真占住工人）")
            except Exception as e:
                self.log(f"  [builders] 升级后复读失败，退回算术值 {arith}：{e}")
        return dict(idle_after=idle_after, idle_after_arith=arith,
                    idle_after_src=src, busy_after=busy_after)

    def _open_panel(self, t, x, y, offs, clear):
        """按偏移阶梯一档一档点，直到开出「这一栋、这一级」的面板 → dict

        返回 pan / p / im / hit_off / blocked：
          hit_off  开出正确面板时用的是哪个偏移（None = 没开出来）
          blocked  login_page（掉登录页，绝对不点）/ blocked（弹层清不掉）
        每一档都要重新看画面（可能弹了公告页/断线框），挡屏阶梯照常走。
        """
        pan, p, im, hit_off, blocked = None, None, None, None, None
        for _i, (dx, dy) in enumerate(offs):
            clear(0.45)                          # 先关掉可能开着的面板（落点不安全就不点）
            mem.shell().tap(int(round(x + dx)), int(round(y + dy)), wait=0.95)
            p = self._shot_panel("panel_%s" % t["_type"])
            im = cv2.imread(p) if p else None
            ev = mem.frame_clean(im) if im is not None else {"clean": True}
            if im is not None and not ev["clean"] and (
                    ev["key"] or (ev["grass"] or 0) < mem.GRASS_OK) and _i == 0:
                # 这一下开出来的是公告页/断线框/别的弹层：先按阶梯关掉，再换下一个目标试，
                # 别因为这一下放弃整轮。注意只认「关闭键或村庄被盖住」：本笔升级的面板开着时
                # 画面也是「不干净」，但那是正常业务流程（面板必须开着才能点升级）。
                blk = self.clear_blocker(im, tries=4, note="upgrade_tap_%s" % t["_type"])
                if blk.get("alert") == "login_page":
                    return dict(pan=pan, p=p, im=im, hit_off=None, blocked="login_page")
                self._note_fail(t, "blocked:%s" % (blk.get("steps") or "unresolved"))
                blocked = "blocked"
                continue
            if im is not None and not ev["clean"] and (
                    ev["key"] or (ev["grass"] or 0) < mem.GRASS_OK) and _i > 0:
                # 换了偏移之后画面还是不干净：别再点也别再清，这一笔直接放弃。
                # 继续点下去只会点到弹层上，还可能把 BACK 连按成「确定退出游戏？」
                self._note_fail(t, "blocked_after_offset(%+d,%+d)" % (dx, dy))
                return dict(pan=pan, p=p, im=im, hit_off=None, blocked="blocked")
            pan = panel.read(im) if im is not None else {"open": False}
            if pan.get("open") and pan.get("title_level") == t["_level"]:
                return dict(pan=pan, p=p, im=im, hit_off=(dx, dy), blocked=None)
            # 没开面板 / 开的是别的建筑：记下来，关掉面板，换下一个偏移
            if _i + 1 < len(offs):
                self.log("  [upgrade] %s 偏移(%+d,%+d)开出 %s，换下一个偏移"
                         % (t["name"], dx, dy,
                            ("%s级面板" % pan.get("title_level")) if pan.get("open")
                            else "空画面"))
                if pan.get("open"):
                    clear(0.5)
        return dict(pan=pan, p=p, im=im, hit_off=None, blocked=blocked)

    def upgrade_targets(self, tg, dis, res, dry=False, T=None):
        """点建筑 → 面板 → 点「升级」→ 确认页 → 点「确认」，每步都验，任一步不符就退出。

        四处硬闸（任何一处不过都不往下走）：
          ① 面板必须开，且标题等级 == 内存等级（否则是点到旁边的墙/别的建筑）
          ② 面板价格必须读出来，币种必须在允许列表里（金币/圣水/暗黑，宝石永远不在）
          ③ 价格 <= 该币种的单次上限（各币种分别设），且该币种库存够
          ④ 必须认到确认页的绿色「确认」按钮才点——认不到就关掉（工人不足/资源不足的弹窗）
        扣费以内存差值为准，和面板价格对不上就记 alert。
        dry=True 只走「读数 + 挑目标」，一次点击都不发。
        """
        rec = None
        tried = 0

        def _clear(w=0.6):
            """点一下空地关面板（落点找不到就跳过，绝不点 HUD）"""
            if dis:
                mem.shell().tap(*dis, wait=w)
        n_ok = 0
        oks = []
        attempts = []
        Tcur = T                   # 当前认为对的位姿：每笔动手前都按画面重新核一次
        pose_retry_done = False    # 一轮只允许「点偏了 → 重标 → 再来一遍」一次
        round_alert = None         # 位姿验收没过这类「整轮级」的事，别被后面成交的那笔盖掉
        idle_cap = self.n_plan or 0
        caps = self.caps()
        kinds = self.kinds()
        max_targets = int(self.opt("max_targets", 6) or 0)
        for t in tg:
            if max_targets and tried >= max_targets:
                break
            if idle_cap and n_ok >= idle_cap:
                break
            tried += 1
            if dry:
                rec = dict(target=t["name"], ok=False, why="dry", price=t.get("cost"),
                           currency=t.get("currency"), tap=[round(v, 1) for v in t["_screen"]],
                           safe=bool(t.get("_safe", True)))
                attempts.append(dict(target=t["name"], ok=False, why="dry"))
                self.log(f"  [upgrade] dry：候选 {t['name']} {t.get('cost')} "
                         f"{t.get('currency')} @{t['_screen']}，不点击")
                continue
            x, y = t["_screen"]
            # ★ 动手前先核对位姿：一轮里镜头会被游戏自己推走（开工把镜头推到那栋楼、
            #   进程被杀后重新进村从放大视图起步、从别的页面退回来平移几十像素）。
            #   旧代码只在轮开始标一次，之后一直用它 —— 19:00 那轮 19:05 游戏进程变了，
            #   19:06 起 5 个候选全用旧位姿点，结果全开成「城墙（12级）」，两个工人白闲着。
            T = Tcur
            pinfo = {}
            try:
                T2, pinfo = mem.ensure_pose(T=Tcur, tag="upgrade:%s" % t["_type"])
                if T2:
                    T = T2
            except Exception as e:
                self.log(f"  [upgrade] 位姿验收出错 {type(e).__name__}: {e}")
            if not (pinfo.get("ok") or (T or {}).get("n_anchors")):
                # 位姿在这一帧上对不上锚点：宁可这一轮不升，也不拿猜的坐标去点
                self.log("  [upgrade] ⚠ 位姿验收没通过，停止点建筑（剩下的候选都不试）")
                if rec is None:
                    rec = dict(target=t["name"], ok=False, why="pose_unverified")
                round_alert = "pose_unverified(%s)" % (pinfo.get("tag") or "")
                rec["alert"] = round_alert
                attempts.append(dict(target=t["name"], ok=False, why="pose_unverified"))
                break
            Tcur = T
            nx, ny = self._place(t, T)
            if max(abs(nx - x), abs(ny - y)) >= 4.0:
                if not (PLAY_BOX[0] <= nx <= PLAY_BOX[2] and PLAY_BOX[1] <= ny <= PLAY_BOX[3]):
                    self.log(f"  [upgrade] 按最新位姿 {t['name']} 的点位 ({nx:.0f},{ny:.0f})"
                             f" 出了可点区，跳过")
                    continue
                if hud_hit(nx, ny):
                    self.log(f"  [upgrade] 按最新位姿 {t['name']} 的点位 ({nx:.0f},{ny:.0f})"
                             f" 压在 HUD 上，跳过")
                    continue
                self.log("  [upgrade] 位姿按画面核过（%s s=%.4f 锚点分=%s），%s 的点击点 "
                         "重算 (%d,%d)→(%d,%d)"
                         % ((T or {}).get("via"), float((T or {}).get("s") or 0),
                            (T or {}).get("anchor_score"), t["name"], x, y, nx, ny))
            x, y = nx, ny
            t["_screen"] = [round(nx, 1), round(ny, 1)]
            price_cfg = t.get("cost")
            if price_cfg is not None and not _price_sane(price_cfg):
                # 价格表被 OCR 污染过（里面真有 190006 这种），读的时候也过滤一遍，
                # 不去改那个文件（运行时数据，没必要为了几条脏数据去动它）。
                self.log(f"  [upgrade] 价格表里 {t['name']} 的 {price_cfg} 不像真价，不采信")
                price_cfg = None
            # 点建筑 → 面板。点位一次点不中（没开面板 / 开出别的建筑）就**换一个偏移再点**，
            # 阶梯见 _tap_ladder：点到隔壁建筑不是「这笔没戏」，是这个偏移不对。
            # 每一档都要重新看画面（可能弹了公告页/断线框），挡屏阶梯照常走。
            offs = self._tap_ladder(t, T)
            hit = self._open_panel(t, x, y, offs, _clear)
            if (not hit.get("hit_off") and not hit.get("blocked")
                    and not pose_retry_done):
                # 阶梯全试完还是没开对：多半是刚才那几秒里镜头又被推走了（开工/弹页）。
                # 强制重标一次位姿，把点击点按新位姿挪过去，同一栋再来一遍 —— 以前这里
                # 直接就「wrong_building 放弃」，一轮 5 个候选全这么废掉。
                try:
                    T3, pi3 = mem.ensure_pose(T=T, tag="tap_retry:%s" % t["_type"],
                                              force=True)
                except Exception as e:
                    T3, pi3 = None, {}
                    self.log(f"  [upgrade] 重点前重标失败 {type(e).__name__}: {e}")
                if T3 and (pi3.get("ok") or T3.get("n_anchors")):
                    nx, ny = self._place(t, T3)
                    d2 = max(abs(nx - x), abs(ny - y))
                    if (d2 >= 6.0
                            and PLAY_BOX[0] <= nx <= PLAY_BOX[2]
                            and PLAY_BOX[1] <= ny <= PLAY_BOX[3] and not hud_hit(nx, ny)):
                        pose_retry_done = True
                        self.log("  [upgrade] %s 阶梯没点开对，重标后位置挪了 %.0fpx"
                                 "（%s s=%.4f）：(%d,%d)→(%d,%d)，再试一遍"
                                 % (t["name"], d2, T3.get("via"), float(T3.get("s") or 0),
                                    x, y, nx, ny))
                        T, x, y = T3, nx, ny
                        t["_screen"] = [round(nx, 1), round(ny, 1)]
                        offs = self._tap_ladder(t, T)
                        hit = self._open_panel(t, x, y, offs, _clear)
            pan, p, im = hit.get("pan"), hit.get("p"), hit.get("im")
            hit_off, blocked = hit.get("hit_off"), hit.get("blocked")
            if blocked == "login_page":
                self.log("  ⛔ 掉到登录页，本轮不再升级")
                self._note_fail(t, "login_page")
                break
            if blocked == "blocked":
                continue
            if hit_off and hit_off != (0, 0):
                self._learn_tap_off(t, hit_off[0], hit_off[1], T)
            pan = pan or {"open": False}
            why = None
            # 面板一开、标题等级对上，就把读到的价格写进价格表（source=panel_prod）。
            # 这一步是白捡的：即使这一笔因为超上限/币种不够没升，价格也算探到了。
            if (pan.get("open") and pan.get("title_level") == t["_level"]
                    and _price_sane(pan.get("price"))):
                try:
                    self.bld.record_price(
                        t["_type"], t["_level"], pan.get("currency") or "unknown",
                        pan["price"],
                        source="panel_prod_red" if pan.get("price_red") else "panel_prod")
                except Exception:
                    pass
            cur = pan.get("currency")
            price_pan = pan.get("price")
            # 面板价读成非整千（120006）时不信它：有价格表就按表里的价算预算，
            # 两边都没有就当「价不可信」跳过，别去点那个灰的确认按钮。
            price_eff = price_pan if _price_sane(price_pan) else (
                price_cfg if _price_sane(price_cfg) else None)
            # 面板读到的币种可能被卡片金边带偏（Gold Mine 的面板最容易被读成 gold）。
            # 价格表里 source=upgrade_delta 的币种是**实际扣费**记下来的真值：
            # 价格一模一样、币种不同时，按表里的币种判预算与上限，否则会出现
            # 「圣水还剩 410 万，却被金币余额 91 万挡住」这种假 insufficient
            # （实测 12-11 04:14：Gold Mine(14→15) 就是这么被放弃的）。
            tbl = self.bld.price(t["_type"], t["_level"]) or {}
            tcur = tbl.get("currency")
            cur_budget = cur
            if (price_eff is not None and tcur in kinds and tcur != cur
                    and str(tbl.get("source") or "") == "upgrade_delta"
                    and tbl.get("cost") == price_eff):
                cur_budget = tcur
                self.log(f"  [upgrade] {t['name']} 面板币种读成 {cur}，价格表里这次扣费"
                         f"记的是 {tcur}（价一样），按 {tcur} 算预算")
            if not pan.get("open"):
                why = "no_panel"
            elif pan.get("title_level") != t["_level"]:
                why = "wrong_building(title=%s want=%s)" % (pan.get("title_level"),
                                                            t["_level"])
            elif price_eff is None:
                why = "no_price" if price_pan is None else "price_suspect(%s)" % price_pan
            elif cur_budget not in kinds:
                why = "currency_%s" % cur_budget
            elif caps.get(cur_budget) and price_eff > caps[cur_budget]:
                why = "over_cap(%d>%d)" % (price_eff, caps[cur_budget])
            elif price_eff > (res.get(cur_budget) or 0):
                why = "insufficient(%d>%d %s)" % (price_eff,
                                                  res.get(cur_budget) or 0, cur_budget)
            if why:
                _clear(0.6)
                self._note_fail(t, why)
                self.log(f"  [upgrade] {t['name']} 放弃：{why}")
                rec = dict(target=t["name"], ok=False, why=why, panel=pan)
                attempts.append(dict(target=t["name"], ok=False, why=why))
                continue

            price = int(price_eff)
            panel_btn = pan["up_btn"]
            price_note = None
            if price_cfg is not None and price_cfg != price:
                price_note = "table=%d panel=%d" % (price_cfg, price)
            # 静态币种表和面板实测不一致时只记一笔（实测为准），不拦
            table_cur = bldlib.currency_of(t["_type"])
            # ③ 点「升级」→ 确认页
            mem.shell().tap(*panel_btn, wait=1.0)
            p2 = self._shot_panel("confirm_%s" % t["_type"])
            im2 = cv2.imread(p2) if p2 else None
            cf = panel.confirm_page(im2) if im2 is not None else {"open": False}
            # 确认页右下角就写着这栋升完要多久（「升级时间 2天1小时53分钟」）：
            # 这一笔的进度条全靠它，读不到就记 None（页面显示「时长未知」，不拿别的数凑）
            drec = panel.read_duration(im2) if (cf.get("open") and im2 is not None) else {}
            if not cf.get("open") or not cf.get("btn"):
                mem.shell().tap(*cf.get("close", (1926, 76)), wait=0.8)
                _clear(0.6)
                self._note_fail(t, "no_confirm_page")
                self.log(f"  [upgrade] {t['name']} 放弃：没认到确认页（可能工人不足/资源不足）")
                attempts.append(dict(target=t["name"], ok=False, why="no_confirm_page"))
                rec = dict(target=t["name"], ok=False, why="no_confirm_page",
                           attempts=attempts, panel_jpg=p, confirm_jpg=p2)
                # 这一栋认不到确认页（多半是在升级中、或者点到了旁边的建筑）不该让整轮收工，
                # 后面还有候选；同一实例连着两次认不到就进 mem_bad_tap 拉黑。
                continue
            before = self.read(retries=1) or res
            mem.shell().tap(*cf["btn"], wait=1.9)          # 点「确认」= 真正扣费
            after = self.read(retries=2) or before
            spent = {c: before[c] - after[c] for c in ("gold", "elixir", "dark")}
            paid = {c: v for c, v in spent.items() if v > 0}
            p3 = self._shot_panel("after_%s" % t["_type"])
            rec = dict(target=t["name"], ok=bool(paid), price_panel=price,
                       paid=paid, before=dict(before), after=dict(after),
                       currency_panel=cur, cost_cfg=price_cfg, caps=caps,
                       price_note=price_note, panel_jpg=p, confirm_jpg=p2,
                       after_jpg=p3, btn=panel_btn, confirm=cf["btn"],
                       from_level=t["_level"], target_level=t["_level"] + 1,
                       duration_s=drec.get("seconds"), duration_text=drec.get("text"))
            if not paid:
                _clear(0.6)
                self._note_fail(t, "no_charge")
                self.log(f"  [upgrade] {t['name']} 没扣钱（面板 {price}）")
                rec["attempts"] = attempts
                # 这里不能直接 return：前面可能已经成交过一两笔，一 return 就把
                # 整轮结果换成这笔失败，n_ok 归 0、花掉的钱记不上（12-03 19:00 那轮
                # 就是这样：Air Sweeper 花了 190 万，meta 里 upgrade=null，
                # 还因为“金币少了 78 万却没花费”报了假警）。继续下一个候选，
                # 由函数末尾的 if oks: 汇总。
                res = after or res
                continue
            # 扣费验证：扣的币种必须 == 面板币种，金额 == 面板价（允许 ±25 自然增长）
            got = paid.get(cur, 0)
            rec["match"] = abs(got - price) <= 25
            if not rec["match"]:
                rec["alert"] = "cost_mismatch(panel=%d paid=%d)" % (price, got)
            if set(paid) - {cur}:
                rec["alert"] = "wrong_currency_paid: %s" % paid
            if table_cur != cur:
                rec["table_currency"] = table_cur
            # 扣费核对通过 = 这一笔真的开工了：开始时间 + 面板读到的总时长一起落盘，
            # 页面上的进度条和倒计时就靠这两个数（游戏关着也能算，纯时间推算）
            started = int(time.time())
            self.ast.setdefault("mem_upgrades", {})[t["_key"]] = dict(
                ts=started, started_ts=started, started_at=iso_of(started),
                started_estimated=False,
                cd=float(self.opt("mem_cooldown_h", 24) or 24) * 3600,
                name=t["name"], type=t["_type"], key=t["_key"],
                from_level=t["_level"], target_level=t["_level"] + 1,
                paid=paid, cost_paid=sum(paid.values()) if paid else None,
                price_panel=price, currency=cur,
                duration_s=drec.get("seconds"), duration_text=drec.get("text"),
                duration_source=("confirm_panel" if drec.get("seconds") else None),
                duration_estimated=False)
            # 实测扣费就是真价 → 回填价格表（源=upgrade_delta）
            # 但「面板价和表里的价不一致」时不写表：那说明点开的可能是同等级的另一栋
            # （实测点加农炮会点到同格的隐形炸弹），写进去就把表污染了。
            # 币种以「实际扣的是哪种资源」为准：面板上的资源图标会被卡片金边带偏
            # （实测 12-11 04:14 那笔 Gold Mine 13→14，面板读成 gold，实际扣的是圣水，
            #   而价格表按面板币种写成了 gold 800000 → 之后拿金币余额去判它买不买得起，
            #   同一个错误又推着下一轮把它当金币候选排到前面）。
            trusted = self.bld.price_trusted(t["_type"], t["_level"])
            pay_cur = next(iter(paid)) if len(paid) == 1 else None
            paid_amt = (paid.get(pay_cur) if pay_cur else None) or paid.get(cur) or price
            if price_cfg is None or price_cfg == price or not trusted:
                self.bld.record_price(t["_type"], t["_level"], pay_cur or cur or "gold",
                                      paid_amt, source="upgrade_delta")
            else:
                rec["price_skipped"] = "table=%d panel=%d（不覆盖价格表）" % (price_cfg, price)
                self.log(f"  [upgrade] 面板价 {price} 与表里 {price_cfg} 不一致，不写价格表")
            _clear(0.3)
            self.log(f"  [upgrade] ✓ {t['name']} 扣 {paid}（面板 {price} {cur}，"
                     f"匹配 {rec['match']}）")
            rec["attempts"] = attempts
            oks.append(rec)
            n_ok += 1
            res = after                       # 下面「够不够」用扣完之后的数
            continue                          # 还有空工人就继续下一个目标
        if oks:
            total_paid = {}
            for r in oks:
                for c, v in (r.get("paid") or {}).items():
                    total_paid[c] = total_paid.get(c, 0) + v
            last = oks[-1]
            out = dict(last)
            out.update(ok=True, n_ok=n_ok, paid=total_paid, upgrades=oks,
                       match=all(r.get("match") for r in oks),
                       before=oks[0].get("before"), after=last.get("after"),
                       attempts=attempts)
            alerts = [r["alert"] for r in oks if r.get("alert")]
            if round_alert:
                alerts.append(round_alert)
            if alerts:
                out["alert"] = "; ".join(alerts)
            return out, res
        if rec is not None:
            rec["attempts"] = attempts
            if round_alert:
                rec["alert"] = round_alert
            return rec, res
        return None, res

    # ---------------- 研究 ----------------
    def run_research(self, res, dry=False):
        """实验室研究一步。节流：忙时只看状态不开面板；闲时节流 N 分钟查一次。

        为什么节流：cron 每 10 分钟一轮，而研究要占实验室好几个小时。忙的时候每轮都去
        开实验室面板 = 白点几十下（手机发烫），所以先用状态里的「在研究什么 + 多久」判断。
        """
        import coc_mem_research as research
        busy = research.Research(s=self.s, bld=self.bld, cfg=self.cfg,
                                 log=self.log).busy_reason()
        if busy and not dry:
            self.log(f"  [research] 实验室在忙：{busy}")
            return dict(busy=busy, skipped="researching")
        last = (self.ast.get("mem_research_check") or {}).get("ts", 0) or 0
        gap = float(self.opt("research_min_gap_min", 30) or 0) * 60
        if not dry and last and time.time() - last < gap:
            return dict(skipped="gap", next_in=int(gap - (time.time() - last)))
        self.ast["mem_research_check"] = dict(ts=int(time.time()), at=iso_now())
        try:
            return research.run(self, res, dry=dry)
        except Exception as e:
            self.log(f"  [research] 失败 {type(e).__name__}: {e}")
            return dict(alerts=["research_error:%s" % type(e).__name__])

    # ---------------- 一轮 ----------------
    def run_round(self, run_dir=None, dry=False, collect=True, upgrade=True):
        """跑一轮，返回写进 meta.json 的那份 dict（截图落到 run_dir）。"""
        t0 = time.time()
        rec = dict(id=os.path.basename(run_dir) if run_dir else None,
                   start=iso_now(), status="running", backend="memory", dry=dry,
                   sources=dict(res="mem", workers="ocr", star="ocr",
                                builders="mem", upgrade="mem-panel"),
                   before=None, after=None, gain=None, final=None,
                   bubbles=0, collected=0, items=[],
                   upgrade=None, upgrades=[], builders=None,
                   n_candidates=0, n_plan=0, candidates=[],
                   calib=None, alerts=[], duration=None, dur_s=None, error=None)
        alerts = rec["alerts"]
        self.rec = rec          # 边跑边挂在实例上：被看门狗切断时 main 还能落一份部分结果
        if run_dir:
            os.makedirs(run_dir, exist_ok=True)

        # 0) 上次掉过登录页且还没重登：直接跳过，不拉游戏（登录只能用户本人做）
        st = _login_stale()
        was_stale = st is not None      # 这一轮若进村了，就是「用户重登后的第一轮」：登录龄从这里重新起算
        if st and not dry:
            # 但别一竿子跳过 24 小时：用户可能已经重登了、游戏正开着。
            # 游戏在跑就矄一眼画面：不是登录页就清掉标记照常跑；
            # 游戏没跑才真跳过（拉起来就是为了看登录页，白烧电、白报警）。
            # 12-05 就撞过：用户重登后游戏开着停在村庄，那一轮还是被旧标记跳过了。
            try:
                pid_st = mem.find_pid()
            except Exception:
                pid_st = None
            if pid_st and not mem.login_like(mem.grab()):
                self.log("  ✓ 上次掉过登录页，但现在画面不是登录页（游戏在跑），清掉标记照常跑")
                _set_login_stale(False)
                st = None
            elif pid_st:
                self.log("  ⚠ 上次掉过登录页，画面还是登录页，这一轮跳过")
        if st and not dry:
            rec["status"] = "skipped_login"
            rec["error"] = "登录态失效，等用户本人重登（%s 那轮掉到登录页）" % st.get("at")
            rec["duration"] = rec["dur_s"] = round(time.time() - t0, 1)
            self.log(f"  ⚠ 上次（{st.get('at')}）掉到登录页还没重登，这一轮跳过")
            return rec

        # 1) 一轮开始：冷启动（唤醒 + 解锁 → 没跑就拉起 → 轮询等进村 → 关掉挡屏弹窗/面板）
        auto_relogin_qq = bool(self.opt("auto_relogin_qq", True)) and not dry
        cs = None
        try:
            cs = mem.start_round(
                cold=bool(self.opt("cold_start", True)),
                wait=self.opt("village_wait_s"),
                # 进村失败时把最后一帧落到 history/<id>/fail.jpg：以前失败轮只有 meta.json，
                # 一张图都没有，事后只能靠猜（那是哪一屏、弹窗长什么样全不知道）
                fail_path=os.path.join(run_dir, "fail.jpg") if run_dir else None,
                auto_relogin_qq=auto_relogin_qq)
        except Exception as e:
            rec["status"] = "failed"
            rec["error"] = f"冷启动异常: {type(e).__name__}: {e}"
            alerts.append("cold_start_error")
            rec["duration"] = rec["dur_s"] = round(time.time() - t0, 1)
            return rec
        rec["cold_start"] = cs
        if cs.get("auto_relogin"):
            rec["auto_relogin"] = cs["auto_relogin"]
        if not cs.get("ok"):
            err = cs.get("error") or "unknown"
            rec["status"] = "failed"
            rec["error"] = f"冷启动失败: {err}"
            # 失败时留证据：最后识别到的画面类型 + 点过的坐标（都在 cs 里，coc_patrol_run
            # 会把 cold_start 整块写进 meta；这里再提一份 fail_screen 方便直接看）
            if cs.get("fail_screen"):
                rec["fail_screen"] = cs["fail_screen"]
            alerts.append("login_page" if "login" in err
                          else "update_page" if "update" in err
                          else "consent_page" if "consent" in err
                          else "cold_start_failed")
            rr = cs.get("auto_relogin")
            if rr and not rr.get("ok"):
                alerts.append("auto_relogin_failed")
            if "login" in err:
                note = (f"auto_relogin_failed:{rr.get('reason')}"
                        if (rr and not rr.get("ok")) else err)
                _set_login_stale(True, note=note)
            self.log(f"  ⚠ {rec['error']}")
            rec["duration"] = rec["dur_s"] = round(time.time() - t0, 1)
            return rec
        _set_login_stale(False)         # 进村了 = 登录态正常，把标记清掉
        relogin_ok = bool((cs.get("auto_relogin") or {}).get("ok"))
        # 登录龄：这一轮是从登录页恢复的（用户重登或自动 QQ 续期成功），或者设备上 MSDK 的登录记录换了新的一次
        # → 记下本次登录的建立时间。任何失败都不影响本轮，只记一行日志。
        try:
            la, how = login_age.record_after_enter(
                was_stale or relogin_ok, rec.get("id"),
                run=lambda c, t: mem._adb(["shell", c], timeout=t),
                round_ts=t0)
            if la:
                self.log(f"  ✓ 登录龄：本次登录 {la['login_since_at'][:16].replace('T', ' ')} 建立（{how}），"
                         f"{la['expires_at_at'][:16].replace('T', ' ')} 到期")
        except Exception as e:
            self.log(f"  登录龄记录失败（不影响本轮）：{type(e).__name__}: {e}")

        # 2) 清挡屏：阶梯（关闭键 → 主按钮 → 全屏页 BACK → 点空地 → 兜底 BACK）
        #    干净就一个点击都不发；关不掉就留图 + alert，绝不静默放过。
        #    以前这里是「亮度<70 当模态框 → 点重新载入」+「只认红 ✕ 的推广弹层」两套，
        #    活动页一改版就漏，漏了整轮升级全打在弹层上。
        img = mem.grab()
        rec["brightness"] = round(self.brightness(img) or 0, 1) if img is not None else None
        if not dry:
            blk = mem.clear_blocker(img, tries=6, note="round_start")
            if blk.get("img") is not None:      # 注意别写成 `or`：帧是 numpy 数组，真值判定会炸
                img = blk["img"]
            rec["blocker"] = dict(ok=blk.get("ok"), steps=blk.get("steps"),
                                  tries=blk.get("tries"), sec=blk.get("sec"),
                                  shot=blk.get("shot"),
                                  why=(blk.get("clean") or {}).get("why"))
            rec["brightness"] = round(self.brightness(img) or 0, 1) if img is not None else None
            if blk.get("steps"):
                alerts.append("blocker_cleared")
            if not blk.get("ok"):
                alerts.append(blk.get("alert") or "blocker_unresolved")
                if blk.get("alert") == "login_page":
                    if auto_relogin_qq and not rec.get("auto_relogin"):
                        import coc_relogin_qq as _rq
                        self.log("  ⚠ 清挡屏遇到登录页，启动自动 QQ 续期")
                        rr = _rq.run_relogin(ops=_rq.DeviceOps(mem=mem), log_fn=self.log)
                        rec["auto_relogin"] = rr
                        if rr.get("ok"):
                            _set_login_stale(False)
                            try:
                                login_age.record_after_enter(
                                    True, rec.get("id"),
                                    run=lambda c, t: mem._adb(["shell", c], timeout=t),
                                    round_ts=t0)
                            except Exception:
                                pass
                            alerts.pop()        # 移除刚才压入的 login_page
                            img = mem.grab()
                            blk2 = mem.clear_blocker(img, tries=6, note="after_auto_relogin")
                            if blk2.get("img") is not None:
                                img = blk2["img"]
                            if not blk2.get("ok"):
                                alerts.append(blk2.get("alert") or "blocker_unresolved")
                        else:
                            alerts.append("auto_relogin_failed")
                            rec["status"] = "failed"
                            rec["error"] = f"自动 QQ 续期失败（{rr.get('reason')}），等人工处理"
                            _set_login_stale(True, note=f"auto_relogin_failed:{rr.get('reason')}")
                            rec["duration"] = rec["dur_s"] = round(time.time() - t0, 1)
                            return rec
                    else:
                        rec["status"] = "skipped_login"
                        rec["error"] = "掉到 QQ/微信 登录页，等用户本人重登"
                        _set_login_stale(True, note="blocker_login_page")
                        rec["duration"] = rec["dur_s"] = round(time.time() - t0, 1)
                        return rec
                if blk.get("alert") == "game_gone":
                    # 游戏进程没了（崩了/被系统杀了）：不是挡屏，再往 BACK/点击全打在桌面上
                    # （轮 20261211_004647 就是这样白按 6 次 BACK 才报 no_pid）
                    rec["status"] = "failed"
                    rec["error"] = "游戏中途退出（进程不在了），不是挡屏"
                    rec["duration"] = rec["dur_s"] = round(time.time() - t0, 1)
                    return rec
            if "reconnect" in (blk.get("steps") or []):
                # 重连后画面会重新加载，得重新进一次村（否则后面的标定/读数全落在加载页上）
                if mem.enter_village() is None:
                    rec["status"] = "failed"
                    rec["error"] = "断线重载后进村失败"
                    alerts.append("enter_village_failed")
                    rec["duration"] = rec["dur_s"] = round(time.time() - t0, 1)
                    return rec

        # 3) 读资源（地址失效会自己重定位）
        mem.LOCATE_INFO = {}            # 清一下，好知道这一轮里到底重定位过没有
        res = self.read()
        relocated = False
        if mem.LOCATE_INFO:
            # read_all 内部自己重定位了（冷启动后 pid 变了就是这条），也要记进 meta
            rec["relocate"] = dict(mem.LOCATE_INFO)
            relocated = True
        if res is None and not relocated:
            # 只有「read 里没试过定位」时才再试一次。已经试过并且失败的，
            # 原地重试一遍只是把等待翻倍（种子、画面、pid 一模一样）。
            ok_loc = mem.relocate()
            rec["relocate"] = dict(ok=ok_loc, **(mem.LOCATE_INFO or {}))
            relocated = True
            if not ok_loc and mem.LOCATE_INFO.get("timed_out"):
                alerts.append("locate_timeout")
            res = self.read()
            if res is not None:
                bad = mem.check_against_ocr(res)
                if bad:
                    # 定到的地址和画面对不上：不认这个地址，把画面读数存成种子，
                    # 下一轮从画面种子重新定位（否则会一直照着假结构往下算）
                    rec["hud_mismatch"] = bad
                    alerts.append("relocate_hud_mismatch")
                    mem.invalidate("round_hud_mismatch", drop_sample=True)
                    res = None
        if res is None:
            # 失败也要留一帧：以前定位失败只写 meta.json，事后想知道当时画面上是多少钱、
            # 卡在哪一屏都没证据（ 12-04 05:00 那轮就是这么黑的：HUD 把 100 万读成 8816，
            # 全靠推理倒推出来）。没图就没法定案。
            if run_dir:
                try:
                    self.shot(os.path.join(run_dir, "fail.jpg"))
                except Exception:
                    pass
            rec["status"] = "failed"
            rec["error"] = "memory_unreadable（地址定位失败）"
            alerts.append("memory_unreadable")
            rec["duration"] = rec["dur_s"] = round(time.time() - t0, 1)
            return rec
        rec["before"] = res
        res0 = dict(res)
        if run_dir:
            self.shot(os.path.join(run_dir, "before.jpg"))

        # 4) 镜头自校正（锚点 + 气泡残差）
        T = mem.calibrate(img)
        # 只有「缓存位姿没被锚点印证过」才用实验室贴图去修。实测 12-03 20:21 那轮
        # cached 位姿其实是对的（16 个锚点全命中），照样被贴图「修」成了
        # s=1.0265 tx=932（错到边上去了）—— 之后采集 0/4、5 个候选全点错建筑。
        if (T or {}).get("via") in ("cached", "identity") and int(T.get("matches") or 0) < 8:
            # 缓存标定在镜头被游戏自己推走之后是错的（采集点会整体偏 100px 以上）。
            # 用实验室贴图反解一次平移量，修好之后再往下走。
            try:
                import coc_mem_research as _rsch
                fixed = _rsch.fix_calib_from_template(self.bld, T, im=img)
            except Exception as e:
                fixed = None
                self.log(f"  [calib] 贴图修标定失败: {type(e).__name__}: {e}")
            if fixed:
                T = fixed
                rec["calib_fixed"] = fixed
                self.log("  [calib] 用实验室贴图修正镜头：s=%.4f tx=%.1f ty=%.1f（分数 %.2f）"
                         % (fixed["s"], fixed["tx"], fixed["ty"],
                            fixed.get("anchor_score") or 0))
        rec["calib"] = T
        if not T or T.get("via") in (None, "identity"):
            alerts.append("calib_identity")
        untrusted = bool(T) and not T.get("trusted")
        if untrusted:
            alerts.append("calib_untrusted")
            self.log("  ⚠ 镜头位姿不可信（via=%s 匹配=%s）：这一轮不点建筑，只读数"
                     % (T.get("via"), T.get("matches")))
        pts, dis = mem.collect_points(T)
        # 落点不能压在 HUD 按钮上：游戏在旧 dismiss 那一带加了「部落对战联赛·报名」，
        # 每笔升级前那下「先关面板」就点开了联赛公告页，升级全被吞（连 4 轮 0 笔）。
        dis = mem.safe_dismiss(img, dis)

        # 5) 收资源（dry 只列点位不点）
        if collect:
            b1, a1, ok, items = mem.collect(img=img, dry=dry, T=T)
            rec["items"] = items
            rec["collected"] = 0 if dry else ok
            rec["bubbles"] = len([p for p in pts if len(p) == 3])
            after_collect = self.read() or a1 or res
        else:
            rec["bubbles"] = len([p for p in pts if len(p) == 3])
            after_collect = res
        rec["after_collect"] = after_collect

        # 采集本身就是一次位姿验收：按这套坐标点下去，散布全图的好几个采集器都真的出货了，
        # 说明「缩放+平移」是对的。12-08 19:00 那轮就是这样——收了 104 万金币 + 112 万圣水，
        # 却因为锚点分数差一点点判成不可信，两个工人白闲一整轮。
        # 两个以上不同点位的采集器都出了货，才认；点错的话落点会跑到别的建筑上，读不出增量。
        if untrusted and not dry:
            hits = [it for it in (rec.get("items") or [])
                    if (it.get("delta") or 0) > 0 and not it.get("skip")]
            if len(hits) >= 2:
                T["trusted"] = True
                T["via"] = "%s+collect" % (T.get("via") or "anchors")
                try:
                    mem.save_trusted(dict(T))
                except Exception:
                    pass
                untrusted = False
                if "calib_untrusted" in alerts:
                    alerts.remove("calib_untrusted")
                self.log("  ✓ 位姿按采集验收通过：%d 个点位出货（%s），这一轮照常升级"
                         % (len(hits), " / ".join(
                             "%s +%d" % (it["type"], it["delta"]) for it in hits[:4])))

        # 6) 升级目标 + 工人状态（dry 也照常算，好让看板看到「为什么没升」）
        tg = []
        up = None
        if upgrade and untrusted:
            upgrade = False
            rec["n_plan"] = 0
            self.bstate = dict(self.bstate or {}, why_skip="calib_untrusted")
        if upgrade:
            tg = self.mem_targets(after_collect, T)
            bs = self.bstate or {}
            rec["builders"] = dict(
                total=bs.get("total"), busy=bs.get("busy"), idle=bs.get("idle"),
                skip=bs.get("why_skip"), freed=bs.get("done"),
                expired=bs.get("expired"),
                pending=[p.get("name") for p in (bs.get("pending") or [])],
                # 在建明细（开始时间 / 总时长 / 剩余 / 进度）—— 看板「正在升级」读它，
                # 同时也是每轮的历史快照，事后能对着 history/<id>/meta.json 复盘
                in_progress=bs.get("in_progress") or [])
            rec["n_candidates"] = self.n_cand_all
            rec["n_plan"] = self.n_plan
            shown = tg[:5] if tg else (self.cand_head or [])
            rec["candidates"] = [dict(name=t["name"], cost=t.get("cost"),
                                      safe=bool(t.get("_safe", True)),
                                      tap=[round(v, 1) for v in t["_screen"]])
                                 for t in shown]
            if not dry:
                up, after_collect = self.upgrade_targets(tg, dis, after_collect,
                                                        dry=False, T=T)
            elif tg:
                up, _ = self.upgrade_targets(tg, dis, after_collect, dry=True, T=T)
        rec["upgrade"] = up
        # 5.5) 英雄升级：英雄不在内存建筑池里（挂在 Hero Hall 下），mem_targets 选不到；
        # 走列表路径消费暗黑重油。注意 n_ok 不加：builders_state 只统计内存建筑池，
        # 算进建筑池的工人验收会把闲置判定搞岔。
        hu = None
        if upgrade and self.opt("hero_upgrade", True):
            try:
                hp = mem.hero_upgrade(res=after_collect, dry=dry,
                                      max_price=self.caps().get("dark") or None)
                if dry:
                    if isinstance(hp, dict):
                        rec["hero"] = hp
                    elif hp:
                        pick = hp[0] if isinstance(hp, tuple) else hp
                        if isinstance(pick, dict) and pick.get("name"):
                            rec["hero"] = dict(ok=False, dry=True,
                                               name=pick.get("name"),
                                               price=pick.get("price"),
                                               currency=pick.get("kind"))
                elif hp:
                    pick = hp[0] if isinstance(hp, tuple) else hp
                    if isinstance(pick, dict) and pick.get("name"):
                        h_cur = pick.get("kind") or pick.get("currency")
                        h_price = pick.get("price")
                        h_paid = dict(pick.get("paid") or {})
                        if not h_paid and h_cur and h_price:
                            h_paid = {h_cur: int(h_price)}
                        hu = dict(ok=True, name=pick.get("name"),
                                  price=h_price, currency=h_cur, paid=h_paid)
                        rec["hero"] = hu
                        after_collect = pick.get("after") or mem.read_res_vote(2) or after_collect
            except Exception as e:
                rec["hero"] = dict(ok=False, error=f"{type(e).__name__}: {e}")
                self.log(f"  [hero] 失败: {type(e).__name__}: {e}")
        upgrades_list = []
        if up and up.get("ok"):
            upgrades_list.extend(up.get("upgrades") or [up])
            # 带上 ok：coc_patrol_run 靠这一位判断「真升了」，丢了它 meta 里
            # upgrade 永远是 null（花了钱、看板还显示没升级，实测踩过）
            rec["upgrade"] = dict(ok=True, name=up.get("target"),
                                  price=up.get("price_panel"),
                                  paid=up.get("paid"), match=up.get("match"),
                                  n_ok=up.get("n_ok"))
        if hu and hu.get("ok"):
            upgrades_list.append(hu)
        rec["upgrades"] = upgrades_list
        n_ok = int((up or {}).get("n_ok") or (1 if (up or {}).get("ok") else 0))
        rec["n_ok"] = n_ok
        if rec.get("builders"):
            rec["builders"].update(self.idle_after_upgrade(n_ok, rec["builders"], alerts))

        # 6.5) 实验室研究（只有 1 个槽位，和工人的逻辑不同：不看工人数，看实验室忙不忙）
        rs = None
        if upgrade and self.opt("research", True):
            rs = self.run_research(after_collect, dry=dry)
            rec["research"] = rs
            rres = (rs or {}).get("result") or {}
            if rres.get("ok"):
                after_collect = rres.get("after") or after_collect

        # 7) 收尾读数 + 增量
        if not dry:
            time.sleep(1.0)
            mem.clear_panels()
            time.sleep(2.0)                 # 升级/收集后资源栏有高亮动画，读早了会拿到残值
        final = self.read() or after_collect
        if final.get("gold") is None and after_collect.get("gold") is not None:
            final = after_collect
            self.log("  最终读数为空，用上一读兜底")
        rec["after"] = after_collect
        rec["final"] = final
        rec["gain"] = {k: (final[k] - res0[k]) if (final.get(k) is not None
                                                   and res0.get(k) is not None) else None
                       for k in ("gold", "elixir", "dark")}
        rec["delta"] = rec["gain"]

        # 收集中途地址失效又重定位过：开头和结尾的读数来自两个地址，相减出来的「增量」
        # 没有意义，更不能拿去报「资源变少」（2026-12-22 12:00 那轮两个假地址相减，
        # 报了 gold -1,048,702）。这种情况增量一律记成「不作数」。
        if getattr(mem, "ADDR_EPOCH", 0) != getattr(mem, "COLLECT_EPOCH", 0):
            rec["gain"] = {k: None for k in ("gold", "elixir", "dark")}
            rec["delta"] = rec["gain"]
            rec["addr_changed_mid_round"] = True
            self.log("  收集中途换过地址：本轮增量不作数")

        # 硬报警：资源总量不该变少（除了升级 / 英雄升级 / 研究扣费）
        paid = dict((up or {}).get("paid", {}) if up else {})
        hero = rec.get("hero") or {}
        if hero.get("ok") and not dry:
            h_paid = hero.get("paid") or (
                {hero["currency"]: int(hero["price"])}
                if hero.get("currency") and hero.get("price") else {})
            for c, v in h_paid.items():
                paid[c] = paid.get(c, 0) + v
        rs_paid = ((rs or {}).get("result") or {}).get("paid") or {}
        for c, v in rs_paid.items():
            paid[c] = paid.get(c, 0) + v
        for k in ("gold", "elixir", "dark"):
            g = rec["gain"].get(k)
            if g is not None and g + (paid.get(k) or 0) < -1:
                alerts.append("resource_dropped_%s_%d" % (k, g))
        rec["spent"] = paid
        notes = []
        if (final.get("elixir") or 0) >= 11_000_000:
            notes.append("圣水 11,000,000 已满，圣水收集增量恒为 0")
        if (final.get("gold") or 0) >= 9_000_000:
            notes.append("金币接近/达到上限")
        rec["notes"] = notes

        # 8) 存种子 + 施工跟踪状态
        mem.remember_sample(final)
        self.ast["last_round"] = dict(ts=rec["start"], before=res0, after=after_collect,
                                      delta=rec["gain"], upgrade=up, alerts=alerts)
        jsave(STATE, self.ast)

        if run_dir:
            img2 = mem.grab()
            if img2 is not None:
                cv2.imwrite(os.path.join(run_dir, "after.jpg"), img2,
                            [int(cv2.IMWRITE_JPEG_QUALITY), 82])
        rec["status"] = "ok"
        rec["duration"] = round(time.time() - t0, 1)
        rec["dur_s"] = rec["duration"]
        rs_txt = ""
        if rs:
            if (rs.get("result") or {}).get("ok"):
                r0 = rs["result"]
                rs_txt = " | 研究 %s→%s级 %s" % (r0.get("name"), r0.get("target_level"),
                                                 r0.get("paid"))
            elif rs.get("busy"):
                rs_txt = " | 实验室在忙: %s" % rs["busy"]
            elif rs.get("picked"):
                rs_txt = " | 研究候选 %s %s %s" % (
                    (rs.get("picked") or {}).get("name") or "?",
                    (rs.get("picked") or {}).get("price"),
                    (rs.get("picked") or {}).get("currency"))
        self.log(f"一轮结束 {rec['duration']}s | 资源 {res0} → {final} | "
                 f"工人 {rec['builders']} | 升级 {n_ok} 笔 | 花费 {paid}{rs_txt}")
        return rec

    def close(self):
        try:
            self.bld.close()
        except Exception:
            pass
        mem.close()


# ---------------------------------------------------------------- CLI
def cfg_of(**kw):
    """命令行优先、其次 coc_config，最后落在这里的默认值。"""
    import coc_config
    cfg = coc_config.load()
    for k, v in kw.items():
        if v is not None:
            cfg[k] = v
    return cfg


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="只读不点")
    ap.add_argument("--plan", action="store_true", help="只打印升级计划，一次点击都不发")
    ap.add_argument("--no-collect", action="store_true")
    ap.add_argument("--no-upgrade", action="store_true")
    ap.add_argument("--max-targets", type=int, default=None)
    ap.add_argument("--max-cost", type=int, default=None)
    ap.add_argument("--currency", default=None)
    ap.add_argument("--builders", type=int, default=None)
    ap.add_argument("--include-bb", dest="include_bb", action="store_true", default=None)
    ap.add_argument("--no-walls", dest="include_walls", action="store_false", default=None)
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--backfill", action="store_true",
                    help="只给在建记录补「开始时间 / 总时长」，不开游戏、不点任何东西")
    a = ap.parse_args()
    cfg = cfg_of(max_targets=a.max_targets, max_cost=a.max_cost, currency=a.currency,
                 builders=a.builders, include_bb=a.include_bb,
                 include_walls=a.include_walls)
    auto = MemAuto(cfg, a, quiet=a.quiet)
    try:
        if a.backfill:
            n = auto.backfill_upgrades()
            print(json.dumps(dict(filled=n,
                                  mem_upgrades=auto.ast.get("mem_upgrades") or {}),
                             ensure_ascii=False, indent=1, default=float))
            return 0
        if a.plan:
            res = auto.read()
            img = mem.grab()
            T = mem.calibrate(img)
            tg = auto.mem_targets(res, T)
            rows = auto.bld.snapshot()
            print(json.dumps(dict(res=res, calib=T, pool=auto.bld.locate(),
                                  n_buildings=len(rows),
                                  builders=auto.bstate, n_candidates=auto.n_cand_all,
                                  n_plan=auto.n_plan, plan=tg),
                             ensure_ascii=False, indent=1, default=float))
            return 0
        rec = auto.run_round(dry=a.dry, collect=not a.no_collect,
                             upgrade=not a.no_upgrade)
        print(json.dumps(rec, ensure_ascii=False, default=float))
        return 0 if rec.get("status") == "ok" else 1
    finally:
        auto.close()


if __name__ == "__main__":
    sys.exit(main())
