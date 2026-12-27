#!/usr/bin/env python3
"""离线回放：验证「掉登录期间每天提醒一次」和「登录龄到期预警」两件事，不碰手机。

跑法（项目目录下）：
  python3 tools/routine_check_replay.py            # 全部
  python3 tools/routine_check_replay.py --check-login   # 只跑 --check-login 那段（要 cv2，用 u2venv 的 python）

三块：
  1. 拿真实 history 回放 tools/routine_check_new.sh：12-18 掉登录那串轮次，按不同「现在」时刻跑，
     该出声的出声、同一天第二次静默、跨天再出声；ok 轮次和别的失败轮次跟 v1 行为一致。
  2. coc_login_age.evaluate / should_warn 的边界：刚好到阈值、差一秒不到、跨天去重、换登录重置、
     设备库读到的精确到期、设备库和状态文件不是同一次登录时回写。
  3. coc_patrol_run.check_login 的接线：游戏没开 + 登录龄到线 → login_aging（rc 1），同天第二次静默。
"""
import datetime
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import contextlib

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import coc_login_age as la  # noqa: E402

CHECK = os.path.join(HERE, "tools", "routine_check_new.sh")
V1 = "/home/claude/.hob/assistants/hacker/routines/rt-w0vn4j/check_new.sh"
REAL_HIST = os.path.join(HERE, "history")
BJ = datetime.timezone(datetime.timedelta(hours=8))
DAY = 86400
fails = []


def check(cond, msg):
    print(("  ✓ " if cond else "  ✗ ") + msg)
    if not cond:
        fails.append(msg)


def ts(y, m, d, hh, mm=0, ss=0, tz=BJ):
    return int(datetime.datetime(y, m, d, hh, mm, ss, tzinfo=tz).timestamp())


def run_check(hist, state_dir, now, log="/dev/null"):
    r = subprocess.run(["bash", CHECK], cwd=state_dir, capture_output=True, text=True,
                       env=dict(os.environ, HIST=hist, STATE_DIR=state_dir, NOW=str(now), LOG=log))
    return r.returncode, r.stdout.strip(), r.stderr.strip()


# ---------------------------------------------------------------- 1. 真实 history 回放
def part1():
    print("\n[1] 真实 history 回放 routine_check_new.sh")
    tmp = tempfile.mkdtemp(prefix="coc_replay_")
    src = os.path.join(tmp, "src")
    hist = os.path.join(tmp, "history")
    st = os.path.join(tmp, "state")
    for d in (src, hist, st):
        os.makedirs(d)
    # 只拷 meta.json（Hacker 12-20 的验证轮是重登之后的，回放「还没重登」的时刻得去掉）
    for rid in sorted(os.listdir(REAL_HIST)):
        f = os.path.join(REAL_HIST, rid, "meta.json")
        if rid.startswith("2026") and rid <= "20261220_090002" and os.path.exists(f):
            os.makedirs(os.path.join(src, rid))
            shutil.copy(f, os.path.join(src, rid, "meta.json"))

    # 用临时 history 目录逐步「长出」轮次：每一步只放到 upto 为止
    def stage(upto):
        shutil.rmtree(hist, ignore_errors=True)
        os.makedirs(hist)
        last = None
        for rid in sorted(os.listdir(src)):
            if rid <= upto:
                shutil.copytree(os.path.join(src, rid), os.path.join(hist, rid))
                last = rid
        return last

    # 第一次运行：只记现状，不出声
    stage("20261217_090002")
    rc, out, err = run_check(hist, st, ts(2026, 12, 17, 21, 30))
    check(rc == 0 and out == "", "第一次运行只记现状：" + repr(out))
    check(open(os.path.join(st, "last_seen.txt")).read().strip() == "20261217_090002", "last_seen 记成最新 ok 轮")

    # ok 轮次：永远静默
    stage("20261217_190002")   # 这轮是 failed+login_page，先借目录；换成一份真实 ok 轮的 meta 测静默
    ok_meta = json.load(open(os.path.join(src, "20261217_090002", "meta.json")))
    ok_meta["id"] = "20261217_190002"
    json.dump(ok_meta, open(os.path.join(hist, "20261217_190002", "meta.json"), "w"))
    rc, out, err = run_check(hist, st, ts(2026, 12, 17, 21, 30))
    check(rc == 0 and out == "", "新的 ok 轮次：静默")
    open(os.path.join(st, "last_seen.txt"), "w").write("20261217_090002\n")

    # 12-17 19:00 EST（北京 12-18 08:00）掉登录页，30 分钟后检查：出失败报告（和 v1 一样）+ 标记当天已提醒
    shutil.copy(os.path.join(src, "20261217_190002", "meta.json"), os.path.join(hist, "20261217_190002", "meta.json"))
    rc, out, err = run_check(hist, st, ts(2026, 12, 18, 8, 30))
    first_line = out.splitlines()[0] if out else ""
    check(rc == 0 and first_line.startswith("轮次 20261217_190002 出问题了：状态 failed；告警 login_page"),
          "掉登录页那一轮：失败报告照旧 → " + first_line)
    check("掉到 QQ/微信 登录页" in out, "失败报告里点明只能本人重登")
    remind = open(os.path.join(st, "login_remind.txt")).read().strip()
    check(remind == "20261217_190002 2026-12-18", "login_remind 记成「首次掉登录轮次 + 北京日期」→ " + remind)
    rc, out, err = run_check(hist, st, ts(2026, 12, 18, 9, 0))
    check(rc == 0 and out == "", "同一轮再看一次（非新轮次、当天已提醒）：静默")

    # 之后每轮 skipped_login：同一天静默，跨天出一声
    stage("20261217_230002")
    rc, out, err = run_check(hist, st, ts(2026, 12, 18, 12, 30))
    check(rc == 0 and out == "", "同一天的新 skipped_login 轮次：静默（当天已经报过）")
    rc, out, err = run_check(hist, st, ts(2026, 12, 19, 0, 10))
    check(out == "部落冲突已掉登录 16 小时（自 2026-12-18 08:00 北京时间），等你重登",
          "跨到北京 12-19 00:10（16 小时）：每天一声，不满一天报小时 → " + repr(out))
    rc, out, err = run_check(hist, st, ts(2026, 12, 19, 0, 40))
    check(rc == 0 and out == "", "跨天后第二次：静默")
    stage("20261218_190002")
    rc, out, err = run_check(hist, st, ts(2026, 12, 19, 12, 0))
    check(rc == 0 and out == "", "北京 12-19 又来了新的 skipped_login 轮次：静默（当天已报）")
    rc, out, err = run_check(hist, st, ts(2026, 12, 20, 0, 20))
    check(out == "部落冲突已掉登录 2 天（自 2026-12-18 08:00 北京时间），等你重登", "北京 12-20：2 天 → " + repr(out))
    stage("20261220_090002")
    rc, out, err = run_check(hist, st, ts(2026, 12, 21, 1, 0))
    check(out == "部落冲突已掉登录 3 天（自 2026-12-18 08:00 北京时间），等你重登",
          "北京 12-21 01:00（Hacker 要求的「现在会报 3 天」）→ " + repr(out))
    rc, out, err = run_check(hist, st, ts(2026, 12, 21, 1, 30))
    check(rc == 0 and out == "", "再跑一次：静默")

    # 换了一次掉登录（中间重登过又掉了）：首次轮次变了，同一天也立刻再出声
    # 12-18 23:00 EST 那轮是 failed+login_page，用它当第二次掉登录的首次轮次
    for rid in ("20261218_090002", "20261218_190002"):
        m = json.load(open(os.path.join(hist, rid, "meta.json")))
        m.update(status="ok", alerts=[], error=None)
        json.dump(m, open(os.path.join(hist, rid, "meta.json"), "w"))
    rc, out, err = run_check(hist, st, ts(2026, 12, 21, 2, 0))
    check(out == "部落冲突已掉登录 2 天（自 2026-12-19 12:00 北京时间），等你重登",
          "中间重登过又掉（首次轮次变成 20261218_230002 = 北京 12-19 12:00）：同一北京日也立刻出声 → " + repr(out))

    # 别的失败（memory_unreadable）：输出和 v1 完全一致
    if os.path.exists(V1):
        tmp2 = tempfile.mkdtemp(prefix="coc_replay_v1_")
        h2 = os.path.join(tmp2, "history")
        s2 = os.path.join(tmp2, "state")
        os.makedirs(h2)
        os.makedirs(s2)
        for rid in sorted(os.listdir(REAL_HIST)):
            f = os.path.join(REAL_HIST, rid, "meta.json")
            if rid <= "20261214_090002" and os.path.exists(f):
                os.makedirs(os.path.join(h2, rid))
                shutil.copy(f, os.path.join(h2, rid, "meta.json"))
        open(os.path.join(s2, "last_seen.txt"), "w").write("20261214_050002\n")
        v1mod = os.path.join(tmp2, "v1.sh")
        src = open(V1).read().replace("HIST=/home/claude/Documents/program/coc-autopilot/history", "HIST=" + h2)
        open(v1mod, "w").write(src)
        r1 = subprocess.run(["bash", v1mod], cwd=s2, capture_output=True, text=True)
        open(os.path.join(s2, "last_seen.txt"), "w").write("20261214_050002\n")
        r2 = subprocess.run(["bash", CHECK], cwd=s2, capture_output=True, text=True,
                            env=dict(os.environ, HIST=h2, STATE_DIR=s2, LOG="/dev/null"))
        o1 = [l for l in r1.stdout.splitlines() if l.startswith("轮次 20261214_090002")]
        o2 = [l for l in r2.stdout.splitlines() if l.startswith("轮次 20261214_090002")]
        check(o1 and o1 == o2, "非登录失败轮次（memory_unreadable）：v2 的报告行和 v1 一致 → " + repr(o2))
    shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- 2. 登录龄边界
def part2():
    print("\n[2] coc_login_age 边界")
    st = os.path.join(tempfile.mkdtemp(prefix="coc_la_"), "coc_login_age.json")
    cfg = {"login_warn_days": 5.5}
    T = ts(2026, 12, 21, 0, 51, 56)   # 和设备库 pay_token_expire − 6.5 天对齐（基线 00:52:11 是文件 mtime，差 15 秒）
    info = la.evaluate(cfg, run=False, path=st, now=T)
    check(not info["known"] and not info["warn"], "没有状态文件也没有设备记录：known=False，不报警")
    la.mark_login(T, "manual", None, 1798347116, path=st)
    info = la.evaluate(cfg, run=False, path=st, now=T)
    check(info["known"] and info["login_since"] == T and info["age_days"] == 0.0 and not info["warn"], "建立当刻：0 天，不报警")
    check(info["expires_at"] == 1798347116 and info["expires_at_at"] == "2026-12-27T12:51:56+08:00", "到期时刻 = 基线给的精确值")
    info = la.evaluate(cfg, run=False, path=st, now=T + int(5.5 * DAY) - 1)
    check(not info["warn"], "5.5 天差 1 秒：不报")
    t_hit = T + int(5.5 * DAY)
    info = la.evaluate(cfg, run=False, path=st, now=t_hit)
    check(info["warn"] and info["age_days"] == 5.5 and la.should_warn(info, t_hit), "刚好 5.5 天：报（且今天还没报过）")
    la.mark_warned(info, now=t_hit, path=st)
    check(not la.should_warn(la.evaluate(cfg, run=False, path=st, now=t_hit + 3600), t_hit + 3600), "同一天第二次：不再报")
    nxt = ts(2026, 12, 27, 0, 20)       # 北京第二天 00:20
    info2 = la.evaluate(cfg, run=False, path=st, now=nxt)
    check(info2["warn"] and la.should_warn(info2, nxt), "跨到北京第二天：再报一次（" + info2["login_since_at"] + "）")
    check("已 6.0 天" in la.describe(info2) and "约 12 小时后" in la.describe(info2), "文案：" + la.describe(info2))
    info3 = la.evaluate(cfg, run=False, path=st, now=T + int(6.5 * DAY) + 60)
    check(info3["warn"] and info3["days_left"] <= 0 and "过期" in la.describe(info3), "超过 6.5 天：已过期文案 → " + la.describe(info3))
    # 配置阈值生效
    info4 = la.evaluate({"login_warn_days": 6.0}, run=False, path=st, now=T + int(5.5 * DAY) + 10)
    check(not info4["warn"], "阈值改成 6.0：5.5 天不报")
    info5 = la.evaluate({}, run=False, path=st, now=T + int(5.5 * DAY) + 10)
    check(info5["warn"] and info5["warn_days"] == 5.5, "没配：默认 5.5")

    # 设备库：构造一个和 WEGAMEDB2 同表结构的库，只放时间戳和假 token，序列化成字节喂进去
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE qq_login_info (open_id NVARCHAR(128) UNIQUE NOT NULL, access_token_expire REAL, "
                "access_token VARCHAR(256), pay_token VARCHAR(256), pay_token_expire REAL, create_at TIMESTAMP, update_at TIMESTAMP)")
    T2 = ts(2026, 12, 25, 10, 0, 0)
    con.execute("INSERT INTO qq_login_info VALUES (?,?,?,?,?,?,?)",
                ("FAKEOPENID" * 3, float(T2 + 89 * DAY), "FAKE" * 16, "FAKE" * 16, float(T2 + 561600), T2 * 1000, "2026-12-25 10:00:00"))
    data = con.serialize()
    con.close()
    fake_run = lambda cmd, timeout: data
    dev = la.read_device(fake_run)
    check(dev == dict(platform="qq", login_since=T2, expires_at=T2 + 561600, access_token_expire=T2 + 89 * DAY,
                      last_login_at=T2),
          "read_device 只取时间戳列；登录建立时间 = pay_token_expire − 6.5 天 → " + json.dumps(dev))
    # create_at 每次冷启动自动登录都会被改写（01:17 实测），到期不变 → 必须认成同一次登录，登录龄不能归零
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE qq_login_info (open_id NVARCHAR(128) UNIQUE NOT NULL, access_token_expire REAL, "
                "access_token VARCHAR(256), pay_token VARCHAR(256), pay_token_expire REAL, create_at TIMESTAMP, update_at TIMESTAMP)")
    con.execute("INSERT INTO qq_login_info VALUES (?,?,?,?,?,?,?)",
                ("FAKEOPENID" * 3, float(T2 + 89 * DAY), "FAKE" * 16, "FAKE" * 16, float(T2 + 561600), (T2 + 5 * DAY) * 1000, "x"))
    data_bumped = con.serialize()
    con.close()
    dev2 = la.read_device(lambda c, t: data_bumped)
    check(dev2["login_since"] == T2 and dev2["last_login_at"] == T2 + 5 * DAY,
          "create_at 被自动登录改到 5 天后：登录建立时间仍是 T2（按到期倒推）→ " + json.dumps(dev2))
    info9 = la.evaluate(cfg, run=lambda c, t: data_bumped, path=st, now=T2 + int(5.6 * DAY))
    check(info9["warn"] and info9["age_days"] == 5.6 and info9["days_left"] == 0.9, "第 5.6 天（剩 0.9 天）：报 → " + json.dumps({k: info9[k] for k in ("age_days", "days_left", "warn")}))
    rec, how = la.record_after_enter(False, "x", run=lambda c, t: data_bumped, path=st, round_ts=T2 + 5 * DAY)
    check(rec is None and how == "same", "create_at 变了但到期没变：同一次登录，不重写状态文件")
    check(not any("FAKE" in str(v) for v in dev.values()), "token 不在返回值里")
    info6 = la.evaluate(cfg, run=fake_run, path=st, now=T2 + int(6.49 * DAY))
    check(info6["login_since"] == T2 and info6["expires_source"] == "device" and info6["warn"], "设备库里的新登录覆盖状态文件：登录龄按设备算，6.49 天 → 报")
    saved = json.load(open(st))
    check(saved["login_since"] == T2 and saved["source"] == "device" and saved["last_warn_day"] is None,
          "回写状态文件：source=device、去重清空（新登录能再报）")
    info7 = la.evaluate(cfg, run=fake_run, path=st, now=T2 + int(6.49 * DAY) + 60)
    check(info7["login_since"] == T2 and json.load(open(st))["updated_at"] == saved["updated_at"], "同一次登录再读：不重复回写")
    info8 = la.evaluate(cfg, run=lambda c, t: b"", path=st, now=T2 + int(6.49 * DAY) + 120)
    check(info8["login_since"] == T2 and info8["expires_source"] == "device" and info8["warn"], "设备读不到：退回状态文件里记的那次登录（含精确到期）")
    # 从登录页恢复进村那一轮：设备读不到就按轮开始时间记
    rec, how = la.record_after_enter(True, "20261227_050002", run=lambda c, t: b"", path=st, round_ts=T2 + 10 * DAY)
    check(how == "round" and rec["source"] == "round" and rec["expires_at"] == T2 + 10 * DAY + 561600, "record_after_enter 设备读不到：按轮时间记，到期 +6.5 天")
    rec, how = la.record_after_enter(True, "x", run=fake_run, path=st, round_ts=T2 + 11 * DAY)
    check(how == "device" and rec["login_since"] == T2, "record_after_enter 设备读得到且和记录不同：以设备为准")
    rec, how = la.record_after_enter(True, "x", run=fake_run, path=st, round_ts=T2 + 12 * DAY)
    check(rec is None and how == "same", "同一次登录：不重写")
    rec, how = la.record_after_enter(False, "x", run=lambda c, t: b"", path=st)
    check(rec is None and how is None, "本来就没掉登录、设备也读不到：不动")


# ---------------------------------------------------------------- 3. --check-login 接线
def part3():
    print("\n[3] coc_patrol_run.check_login 接线（游戏没开）")
    st = os.path.join(tempfile.mkdtemp(prefix="coc_cl_"), "coc_login_age.json")
    os.environ["COC_LOGIN_AGE"] = st
    sys.argv = ["coc_patrol_run.py", "--check-login", "--backend", "memory"]
    import coc_patrol_run as pr
    pr.login_age.STATE_PATH = st
    T = ts(2026, 12, 21, 0, 51, 56)   # 和设备库 pay_token_expire − 6.5 天对齐（基线 00:52:11 是文件 mtime，差 15 秒）
    pr.login_age.mark_login(T, "manual", None, 1798347116, path=st)
    pr.pid_of = lambda: None                       # 游戏没开
    pr.take_lock = lambda probe=False: (True, "")  # 离线回放不受真机正在跑轮的锁影响
    pr.login_age.read_device = lambda run=None, timeout=15: None   # 离线
    cfg = dict(pr.CFG0, login_warn_days=5.5, auto_relogin_qq=False)
    fake_now = [T + int(5.4 * DAY)]

    # 时间拨到 fake_now：登录龄模块和入口里的「现在」都从这里取
    la.beijing_now = lambda: datetime.datetime.fromtimestamp(fake_now[0], BJ)
    pr.beijing_now = lambda: datetime.datetime.fromtimestamp(fake_now[0], BJ)
    la.time.time = lambda: fake_now[0]

    def run():
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = pr.check_login(cfg)
        return rc, buf.getvalue().strip()

    rc, out = run()
    check(rc == 0 and out == "", "5.4 天（没到线）：和以前一样静默、rc 0")
    fake_now[0] = T + int(5.5 * DAY)
    rc, out = run()
    j = json.loads(out) if out else {}
    check(rc == 1 and j.get("state") == "login_aging" and j.get("alert") is True, "刚好 5.5 天：login_aging，rc 1 → " + out[:120])
    check(j.get("login_age", {}).get("age_days") == 5.5 and j.get("login_age", {}).get("days_left") == 1.0, "JSON 里带登录龄/剩余天数")
    rc, out = run()
    check(rc == 0 and out == "", "同一天第二次：静默")
    fake_now[0] = ts(2026, 12, 27, 0, 20)       # 北京第二天 00:20，登录龄 6.1 天
    rc, out = run()
    j = json.loads(out) if out else {}
    check(rc == 1 and j.get("state") == "login_aging", "跨天：再报一次 → " + (out[:80] if out else repr(out)))
    # 已确认掉登录（coc_login_stale.json 在）：login_aging 让位给「已掉登录 N 天」那条
    with open(pr.STALE_PATH, "w") as f:
        json.dump(dict(ts=fake_now[0], at="x", note="login_page"), f)
    fake_now[0] = ts(2026, 12, 28, 0, 20)
    try:
        rc, out = run()
    finally:
        os.remove(pr.STALE_PATH)
    check(rc == 0 and out == "", "已确认掉登录（stale 标记在）：不再报 login_aging")
    # 开启 auto_relogin_qq：到期前自动续期，--check-login 不再因 login_aging 报警
    cfg_auto = dict(pr.CFG0, login_warn_days=5.5, auto_relogin_qq=True)
    fake_now[0] = ts(2026, 12, 29, 0, 20)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc_auto = pr.check_login(cfg_auto)
    check(rc_auto == 0 and buf.getvalue().strip() == "", "auto_relogin_qq=True 时到期前静默（不报 login_aging）")
    del os.environ["COC_LOGIN_AGE"]


if __name__ == "__main__":
    only3 = "--check-login" in sys.argv
    if not only3:
        part1()
        part2()
    part3()
    print("\n%s" % ("全部通过" if not fails else "失败 %d 项：%s" % (len(fails), fails)))
    sys.exit(1 if fails else 0)
