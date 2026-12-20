#!/bin/bash
# 部落冲突跑轮失败监听 v2：每 30 分钟看一眼 history 里最新一轮，失败/告警才出声。
# 相对 v1 只多一件事：掉登录期间不再静默——每天出声一次「已掉登录 N 天」，等你重登。
#   v1 的洞：status==skipped_login 直接 exit 0（设计是「掉登录那轮报过一次就不重复」），
#   结果 2026-12-18 掉登录后第一次没看到就永远没声，挂了三天才发现。
#
# 判定逻辑（全部按 history 里的 meta.json，不看手机）：
#   最新一轮是 skipped_login / failed+login_page  = 还在掉登录：
#       从最新一轮往前数连续的掉登录轮次，最早那轮 = 首次掉登录；
#       「<首次掉登录轮次> <北京日期>」记在 login_remind.txt，同一个自然日只出声一次，
#       换了一次掉登录（首次轮次变了）立刻再出一次。文案一行：
#         部落冲突已掉登录 N 天（自 X 北京时间），等你重登     （N 按 24 小时向上取整，不满一天报小时）
#       skipped_login 本身没有别的信息，出完这行就结束；failed+login_page 的新轮次照旧走下面的失败报告
#       （那份报告本身就是当天的提醒，顺手把当天记成已提醒，别同一天再重复一行）。
#   其他失败 / 告警：和 v1 一样只报新轮次。
# 用轮询而不是「跑完 +15 分」：Hob 定时按 Asia/Shanghai 算，系统 crontab 按 EST 算，对时刻容易被时差坑掉。
# 状态文件都在本任务目录（$PWD）：last_seen.txt（最新已报轮次）、login_remind.txt（掉登录提醒去重）。
# 调试/回放：HIST=别的 history 目录  NOW=时间戳秒  STATE_DIR=别的目录  LOG=别的日志  都能用环境变量覆盖。
STATE_DIR=${STATE_DIR:-$PWD}
HIST=${HIST:-/home/claude/Documents/program/coc-autopilot/history}
LOG=${LOG:-/tmp/coc_patrol_mem.log}
STATE="$STATE_DIR/last_seen.txt"
REMIND="$STATE_DIR/login_remind.txt"
NOW=${NOW:-$(date +%s)}

mkdir -p "$STATE_DIR"
cd "$HIST" 2>/dev/null || exit 0
LATEST=$(ls -1d 2026* 2>/dev/null | sort | tail -1)
[ -z "$LATEST" ] && exit 0

# 这一轮还在跑（目录刚建、meta.json 还没落盘）：什么都不做，更不要吞掉状态。
if [ ! -f "$HIST/$LATEST/meta.json" ]; then
  AGE=$(( NOW - $(stat -c %Y "$HIST/$LATEST" 2>/dev/null || echo "$NOW") ))
  [ "$AGE" -lt 1200 ] && exit 0
fi

# 第一次运行还没有状态：只记下现状，不报警（这时候看到的都是早就有的东西）。
if [ ! -f "$STATE" ]; then
  echo "$LATEST" > "$STATE"
  exit 0
fi
SEEN=$(cat "$STATE" 2>/dev/null)
NEW=0; [ "$LATEST" != "$SEEN" ] && NEW=1

exec python3 - "$HIST" "$LATEST" "$NEW" "$STATE" "$REMIND" "$LOG" "$NOW" <<'PY'
import datetime
import json
import math
import os
import sys

hist, latest, new, state_path, remind_path, log, now = (
    sys.argv[1], sys.argv[2], sys.argv[3] == "1", sys.argv[4], sys.argv[5], sys.argv[6], int(sys.argv[7]))
try:
    from zoneinfo import ZoneInfo
    BJ, EST = ZoneInfo("Asia/Shanghai"), ZoneInfo("America/New_York")
except Exception:
    BJ = EST = datetime.timezone.utc


def bj_str(ts):
    return datetime.datetime.fromtimestamp(int(ts), BJ).strftime("%Y-%m-%d %H:%M")


def load(rid):
    try:
        with open(os.path.join(hist, rid, "meta.json")) as f:
            return json.load(f)
    except Exception:
        return None


def is_logout_round(m):
    """掉登录的两种轮次：failed+login_page（亲眼看到登录页）/ skipped_login（标记还在、故意不拉游戏）。"""
    if not m:
        return False
    if m.get("status") == "skipped_login":
        return True
    return m.get("status") not in (None, "ok") and "login_page" in (m.get("alerts") or [])


def round_ts(rid, m):
    """轮次开始时间：meta.start 是带时区的 ISO；没有就按目录名当系统时区（EST）。"""
    s = (m or {}).get("start")
    if s:
        try:
            return int(datetime.datetime.fromisoformat(s).timestamp())
        except Exception:
            pass
    try:
        return int(datetime.datetime.strptime(rid[:15], "%Y%m%d_%H%M%S").replace(tzinfo=EST).timestamp())
    except Exception:
        return now


def read(p):
    try:
        return open(p).read().strip()
    except Exception:
        return ""


def write(p, s):
    with open(p, "w") as f:
        f.write(s + "\n")


def first_logout_round():
    """从最新一轮往前数连续的掉登录轮次，最早的那个 = 首次掉登录。"""
    ids = sorted(d for d in os.listdir(hist) if d[:4].isdigit() and os.path.isdir(os.path.join(hist, d)))
    first = None
    for rid in reversed(ids[-400:]):
        if not is_logout_round(load(rid)):
            break
        first = rid
    return first or latest


meta = load(latest)
if meta is None:
    # 新轮次没有 meta.json 且目录已建超过 20 分钟：进程可能中途死掉
    if new:
        write(state_path, latest)
        print("轮次 %s 没有 meta.json——进程可能中途死掉，日志尾部见下" % latest)
        try:
            print("\n".join(open(log, errors="replace").read().splitlines()[-25:]))
        except Exception:
            pass
    sys.exit(0)

status = meta.get("status")
alerts = meta.get("alerts") or []
logout = is_logout_round(meta)

if logout:
    first = first_logout_round()
    key = "%s %s" % (first, datetime.datetime.fromtimestamp(now, BJ).strftime("%Y-%m-%d"))
    reminded = read(remind_path) == key
    age_s = max(0, now - round_ts(first, load(first)))
    n = ("%d 小时" % max(1, age_s // 3600)) if age_s < 86400 else ("%d 天" % math.ceil(age_s / 86400.0))
    line = "部落冲突已掉登录 %s（自 %s 北京时间），等你重登" % (n, bj_str(round_ts(first, load(first))))
    if status == "skipped_login":
        if reminded:
            sys.exit(0)                      # 今天已经提醒过，静默
        write(remind_path, key)
        print(line)
        sys.exit(0)
    # failed + login_page：新轮次走下面的失败报告（顺手把今天记成已提醒）；老轮次按天提醒
    if new:
        write(remind_path, key)
    else:
        if reminded:
            sys.exit(0)
        write(remind_path, key)
        print(line)
        sys.exit(0)

if not new:
    sys.exit(0)
write(state_path, latest)

cs = meta.get("cold_start") or {}
rel = meta.get("relocate") or {}
sd = meta.get("shutdown") or {}
bad = []
if status != "ok":
    bad.append("状态 %s" % status)
if alerts:
    bad.append("告警 " + ",".join(map(str, alerts)))
if cs and cs.get("ok") is False:
    bad.append("冷启动失败")
if rel and rel.get("ok") is False:
    bad.append("定位失败")
if sd and sd.get("ok") is False:
    bad.append("收尾没做完（游戏可能还开着、屏幕没锁）")
if not bad:
    sys.exit(0)

print("轮次 %s 出问题了：%s（用时 %ss）" % (latest, "；".join(bad), meta.get("dur_s")))
if meta.get("error"):
    print("错误: %s" % meta["error"])
if logout:
    print("掉到 QQ/微信 登录页：只能用户本人重登，脚本不代登；重登前每天提醒一次")
if cs and cs.get("ok") is False:
    print("冷启动: %s | steps=%s | 最后画面=%s" % (cs.get("error"), "/".join(cs.get("steps") or []), cs.get("last_kind")))
if rel and rel.get("ok") is False:
    print("定位: %s | 用时 %ss | 步骤=%s" % (rel.get("why"), rel.get("sec"), ",".join(rel.get("steps") or [])))
if sd and sd.get("ok") is False:
    print("收尾: 关游戏=%s 锁屏=%s" % ((sd.get("close") or {}).get("ok"), (sd.get("lock") or {}).get("ok")))
res = meta.get("final") or {}
if res:
    print("资源读数: %s" % json.dumps(res, ensure_ascii=False))
print("历史目录: /home/claude/Documents/program/coc-autopilot/history/%s/（失败帧 fail.jpg）" % latest)
print("--- 日志尾部 ---")
try:
    print("\n".join(open(log, errors="replace").read().splitlines()[-22:]))
except Exception as e:
    print("读日志失败: %s" % e)
PY
