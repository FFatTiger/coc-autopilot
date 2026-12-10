#!/usr/bin/env python3
"""协议后端（config 里 backend = "proto"）：数字从线上消息的明文里读，不读内存。

和 coc_backend_mem 的关系：**只换「数字从哪来」**，其余 UI 原语（抓帧、进村、点气泡、
面板守卫、升级面板）全部转调 coc_backend_mem，所以 coc_patrol_run.py 换一行 import 就能切。

    python3 coc_patrol_run.py --backend proto --dry     # 协议后端空跑一轮

现状（2026-12-10，19.100.1）：**只钉死了传输层和消息外壳，字段级还差得远**。
钉死的部分见 docs/protocol.md §2/§3/§5，这里是代码侧的事实：

1. 帧头 7 字节 = [BE16 msgID][BE24 bodyLen][2 字节未定]。按 fd 拼回字节流再切帧，
   一次 recv 可能只有半帧也可能粘着好几帧。
2. 线上一半是密文：`20100` ServerHandshake 之前的消息是明文，之后全部过 libg.so
   的加解密函数（hook 点 `libg.so + 0x1C0DBD4`）。所以**纯 Python 连 :9339 只能拿到密文**，
   要明文必须带上 G hook 的 dump（tools/hook_g.js + tools/cap_sock3.py 抓的 jsonl）。
3. 一条消息的明文 = `G.out[16:]`，其中前 16 字节是每条消息都不同的前缀（IV/MAC），
   真正的 payload = `G.out[32:]` = 线上 body 去掉那 16 字节。
   空消息（10108 / 20108）body 正好 16 字节 = 只有这个前缀、payload 长度 0，
   这条规律在 cap21 上 24/24 条消息全对（`G.len == bodyLen + 16`）。
4. payload 不是 protobuf（试过，走不动）。26883 的 payload 是
   `[BE32 长度][JSON 文本]`；29808 是 `[BE32 计数][BE32 ?][BE32 记录长]` 加一串
   `[1 字节名字长][UTF-8 名字][8 字节 ff][BE32 32][32 位大写 hex token]` 的记录。
   其余 ID 的字段级布局还没钉。

所以这个后端现在能做的：切帧、挂明文、认 ID、把 26883 的 JSON 和 29808 的名单读出来。
资源 / 工人 / 升级状态**还读不出来**，`read_res_vote()` 之类会退回内存后端并写明来源。

手动用法:
  python3 coc_backend_proto.py <cap.jsonl>            # 打印帧表 + 能解出来的东西
  python3 coc_backend_proto.py <cap.jsonl> --state    # 只打印解出来的状态（json）
  python3 coc_backend_proto.py --selftest             # 不接设备，跑一遍解码自检
"""
import base64
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "tools"))

import coc_backend_mem as _mem                          # noqa: E402
from coc_backend_mem import (sh, grab, enter_village, collect_one, init_capture,   # noqa: E402,F401
                             close_capture, panel_open, clear_panels, open_build_list,
                             read_build_list as _mem_read_build_list,
                             upgrade_from_list as _mem_upgrade_from_list,
                             read_workers as _mem_read_workers,
                             read_star as _mem_read_star,
                             log, PKG, ACT, pid_of, screen_kind)
import cap_frames                                       # noqa: E402  切帧 + 挂明文
import proto_home as _ph                                # noqa: E402  zlib 段 / home JSON / 包头

BACKEND = "proto"

# 抓包文件在哪：config 的 proto_capture > 环境变量 COC_PROTO_CAPTURE > 各 job 的 work 目录里最新的 cap*.jsonl
_JOBS_GLOB = "/home/claude/.hob/assistants/hacker/jobs"


# ------------------------------------------------------------ 消息外壳

def payload_of(body):
    """线上 body → payload。body 前 16 字节是每条消息都不同的前缀，不是字段。"""
    if body is None:
        return None
    return body[16:] if len(body) > 16 else b""


def split_frames(buf):
    """[BE16 id][BE24 len][2 未定] 切帧。返回 [(off, id, len, unk, body)]。"""
    out = []
    i = 0
    n = len(buf)
    while i + 7 <= n:
        mid = int.from_bytes(buf[i:i + 2], "big")
        ln = int.from_bytes(buf[i + 2:i + 5], "big")
        unk = buf[i + 5:i + 7]
        if ln > 400000 or i + 7 + ln > n:
            break
        out.append((i, mid, ln, unk, bytes(buf[i + 7:i + 7 + ln])))
        i += 7 + ln
    return out


# ------------------------------------------------------------ 已认出的消息

# ID → (方向, 名字/判断, 说明)。名字能对上 clugh/coc-messages 的写名字，对不上的写实测特征。
MESSAGES = {
    10100: ("C→S", "ClientHandshake", "明文 TLV"),
    10101: ("C→S", "Login", "曲线加密，719 字节"),
    10108: ("C→S", "KeepAlive", "0 字段，body 16 字节"),
    20100: ("S→C", "ServerHandshake", "明文，[BE32 24][sessionKey 24 字节]"),
    20108: ("S→C", "ServerKeepAlive", "0 字段，body 16 字节（明文全 0）"),
    23654: ("S→C", "疑似 LoginOk", "unk=1，1543 字节，换过一次 nonce"),
    23825: ("S→C", "战斗结果（含 townhallDestroyed/battleEnded/destructionPercentage）", "JSON，34395 字节"),
    25195: ("S→C", "未定（最大的一条，75637 字节，高熵）", "0x78 处像 zlib 但解不开"),
    25418: ("S→C", "战斗/回放配置（villageType/loot/units/...）", "JSON，83437 字节"),
    26883: ("S→C", "腾讯活动 JSON（和村子无关）", "[BE32 长度][JSON]，10651 字节"),
    29808: ("S→C", "玩家/部落成员名单", "记录：[1 字节名长][UTF-8 名][8×ff][BE32 32][32 hex token]"),
}


def dec_string(blob, off=0):
    """[BE32 长度][字节] —— 2016 那套 TLV 里的 STRING。"""
    if blob is None or off + 4 > len(blob):
        return None, off
    n = int.from_bytes(blob[off:off + 4], "big")
    if off + 4 + n > len(blob):
        return None, off
    return blob[off + 4:off + 4 + n], off + 4 + n


def dec_26883(blob):
    """[BE32 长度][JSON]。返回 (json 对象, 说明)。"""
    data, off = dec_string(blob, 0)
    if data is None:
        return None, "长度字段越界"
    try:
        return json.loads(data.decode("utf-8", "replace")), "json ok"
    except ValueError as e:
        return None, "json 解析失败 %s" % e


def dec_29808(blob):
    """成员名单：一条一条扫，凡是「名字 + 8×ff + BE32 32 + 32 位 hex」就算一条。"""
    out = []
    i = 0
    n = len(blob)
    while i < n - 1:
        ln = blob[i]
        if ln == 0 or i + 1 + ln + 12 > n:
            i += 1
            continue
        name = blob[i + 1:i + 1 + ln]
        try:
            nm = name.decode("utf-8")
        except UnicodeDecodeError:
            i += 1
            continue
        if not re.fullmatch(r"[\u3400-\u9fff\w丶·\- ]{1,24}", nm):
            i += 1
            continue
        j = i + 1 + ln
        gap = blob[j:j + 8]
        if gap != b"\xff" * 8:
            i += 1
            continue
        tk_len = int.from_bytes(blob[j + 8:j + 12], "big")
        tok = blob[j + 12:j + 12 + tk_len]
        if tk_len != 32 or not re.fullmatch(rb"[0-9A-F]{32}", tok):
            i += 1
            continue
        out.append({"name": nm, "token": tok.decode("ascii"),
                    "empty": gap == b"\xff" * 8, "off": i})
        i = j + 12 + tk_len
    return out


def dec_20100(body):
    """ServerHandshake：明文 [BE32 24][24 字节 sessionKey]。"""
    s, _ = dec_string(body, 0)
    return s


def dec_23654(plain):
    """23654（LoginOk）里已经钉死的字段。

    入参是**整份明文 G.out**（含开头 16 字节前缀），偏移按 G.out 算 ——
    和 docs/protocol.md 里的表一致。真正的字段从 +32 开始。

    已核实的排布（cap21 / cap14 两份独立抓包对过）：
      +32  8 字节  下一段会话要用的 nonce（不是这条消息自己的）
      +40  24 字节 密钥材料，每条消息不同
      +72  BE32 87 / +76 BE32        一对，两份抓包里逐字节相同 ⇒ 服务器静态值
      +80  BE32 87 / +84 BE32        同上，重复一遍
      +88  BE32 长度 L，+92 L 字节   ASCII token（实测 L=40），两份抓包相同
      +132 8 字节 ff                 填充（和 29808 记录里那个 8×ff 一样）
      +140 起                       若干 BE32 + 一个 [BE32 长度][ASCII] 环境名，
                                    实测是 "prod"

    还没解开的：+72/+80 那两个 87 到底是什么、+140 往后那堆 BE32 的含义。
    不知道就返回 None，不猜。
    """
    out = {}
    if len(plain) < 140:
        return out
    out["nonce_next"] = plain[32:40]
    out["key_material"] = plain[40:64]
    out["static_a"] = plain[72:80]
    out["static_b"] = plain[80:88]
    n = int.from_bytes(plain[88:92], "big")
    if 0 < n <= 256 and len(plain) >= 92 + n:
        tok = plain[92:92 + n]
        out["token"] = tok.decode("ascii", "replace")
        out["token_off"] = 92
        out["token_len"] = n
    else:
        out["token"] = None
    # 填充之后的第一个字符串：[BE32 长度][ASCII]
    i = 92 + (out.get("token_len") or 0)
    while i + 4 <= len(plain):
        ln = int.from_bytes(plain[i:i + 4], "big")
        if 0 < ln <= 64 and i + 4 + ln <= len(plain):
            s = plain[i + 4:i + 4 + ln]
            if all(32 <= c < 127 for c in s):
                out["env"] = s.decode("ascii")
                out["env_off"] = i + 4
                break
        i += 4
    out.setdefault("env", None)
    return out


# ------------------------------------------------------------ 抓包 → 状态

def newest_capture(top=8):
    """挑一份最有用的抓包：按「能挂上明文的帧数」排，并列再看 G 记录数和 mtime。

    光按 G 记录数排会挑错：实测 capA 有 154 条 G，但只有 2 条能挂到帧上
    （拓包中途错位），而 cap21 有 85 条 G、21 条能挂上。真正决定能不能用的是
    「挂上明文的帧数」，所以要真的切一遍帧。

    先按 G 行数粗排（便宜的逐行扫），再只对前 top 份做完整切帧，
    不然三十份抓包全切一遗太慢。都切不出明文就退回 G 最多的那份。
    """
    cands = []
    root = _JOBS_GLOB
    if not os.path.isdir(root):
        return None
    for job in sorted(os.listdir(root)):
        w = os.path.join(root, job, "work")
        if not os.path.isdir(w):
            continue
        for fn in os.listdir(w):
            if fn.startswith("cap") and fn.endswith(".jsonl"):
                cands.append(os.path.join(w, fn))
    if not cands:
        return None

    def gcount(p):
        try:
            n = 0
            with open(p, "rb") as f:
                for line in f:
                    if b'"G"' in line:
                        n += 1
            return n
        except OSError:
            return -1

    rough = sorted(cands, key=lambda p: (gcount(p), os.path.getmtime(p)),
                   reverse=True)
    best = None
    for p in rough[:max(1, top)]:
        try:
            streams, gs = cap_frames.load(p)
            streams.pop(("LOST", ""), None)
            streams = cap_frames.attach(streams, gs)
            nplain = sum(1 for info in streams.values()
                         if isinstance(info, dict)
                         for fr in info.get("frames", []) if fr.get("plain"))
        except Exception:
            nplain = -1
        key = (nplain, gcount(p), os.path.getmtime(p))
        if best is None or key > best[0]:
            best = (key, p)
    return best[1] if best else None


# ------------------------------------------------- 25195 资源表（2026-12-10 解出）
#
# 25195 明文里有**两张** [BE32 条数][BE32 资源id][变长数值]… 表：
#   · 容量表 —— 各资源上限，值是圆整数，两次抓包逐位相同（静态）
#   · 当前量表 —— 金币/圣水/暗黑的实时值
# 判据：当前量一定 <= 容量；两张都在时取「3000001 的值较小」的那张。
#
# 数值编码**不是** LEB128：最低位在流里存了两次，所以裸累加恒等于 2*value-g0。
#
#     g_k = b_k & 0x7f
#     value = g0 + (g1 << 6) + (g2 << 13) + (g3 << 20) + …
#           = (LEB128 裸累加值 + g0) // 2
#
# 证据：截图 OCR、capV2、capV3 三份逐位相等（金币 559229 / 圣水 2041326 /
# 暗黑 93003），见 docs/protocol.md §10.5。工具 tools/decode_res.py 是同一个算法。

RES_IDS = {3000001: "gold", 3000002: "elixir", 3000003: "dark"}

# gems 还没在 25195 里钉死：实测村庄名后面紧跟的一串 BE32 里有
#   [0xffffffff][100][2558][349][349][0][0][1200][60][0][1986]
# 两个 349 和截图上的宝石数一致，但只有一个样本，不敢当结论，所以先返回 None，
# 让调用方退回内存后端去读。等抓到第二份「截图 + 包同一时刻」的样本再钉。

def _res_vint(d, i):
    """25195 的变长整数，返回 (值, 占用字节数)。"""
    v = 0
    sh = 0
    n = 0
    while i + n < len(d):
        x = d[i + n]
        v += (x & 0x7f) << sh
        sh += 7
        n += 1
        if not (x & 0x80):
            break
    if n == 0:
        return 0, 0
    return (v + (d[i] & 0x7f)) // 2, n


def scan_res_tables(d, space=3000, min_records=3):
    """扫 [BE32 条数][BE32 id][变长值]* ，要求 id 递增且都落在 space 段里。"""
    out = []
    n = len(d)
    lo, hi = space * 1000, (space + 1) * 1000
    i = 0
    while i + 8 < n:
        cnt = int.from_bytes(d[i:i + 4], "big")
        if 1 <= cnt <= 400:
            recs = []
            j = i + 4
            ok = True
            for _ in range(cnt):
                if j + 5 > n:
                    ok = False
                    break
                rid = int.from_bytes(d[j:j + 4], "big")
                if not (lo <= rid < hi):
                    ok = False
                    break
                val, nb = _res_vint(d, j + 4)
                recs.append((rid, val))
                j += 4 + nb
            if ok and len(recs) == cnt and cnt >= min_records:
                ids = [r[0] for r in recs]
                if all(ids[k] < ids[k + 1] for k in range(len(ids) - 1)):
                    out.append({"off": i, "count": cnt, "end": j, "recs": recs})
                    i = j
                    continue
        i += 1
    return out


def res_from_plain(d):
    """从一条 25195 明文里读当前资源，返回 (dict, 失败原因)。"""
    tabs = [t for t in scan_res_tables(d) if dict(t["recs"]).get(3000001) is not None]
    if not tabs:
        return None, "没找到带 3000001 的表"
    tabs.sort(key=lambda t: dict(t["recs"]).get(3000001, 1 << 62))
    cur = dict(tabs[0]["recs"])
    got = {name: cur.get(rid) for rid, name in RES_IDS.items()}
    if got["gold"] is None or got["elixir"] is None or got["dark"] is None:
        return None, "当前量表里缺字段：%s" % got
    if len(tabs) > 1:
        cap = dict(tabs[-1]["recs"])
        for rid, name in RES_IDS.items():
            v, c = cur.get(rid), cap.get(rid)
            if v is not None and c is not None and v > c:
                return None, "%s=%d 超过上限 %d，表选错了" % (name, v, c)
    got["gems"] = None
    got["_table_off"] = tabs[0]["off"]
    got["_tables"] = len(tabs)
    got["_count"] = tabs[0]["count"]
    return got, None


def res_from_capture(cap=None, lo=65000, hi=90000):
    """从一份抓包里挑 25195 那条 G 记录读资源。取最后一条能解出来的。"""
    cap = cap or newest_capture()
    if not cap:
        return None, "没有抓包文件"
    best = None
    try:
        fh = open(cap, encoding="utf-8", errors="replace")
    except Exception as e:                       # noqa: BLE001
        return None, "打不开抓包 %s：%s" % (cap, e)
    with fh:
        for line in fh:
            if '"out"' not in line:
                continue
            try:
                r = json.loads(line)
            except Exception:                   # noqa: BLE001
                continue
            o = r.get("out")
            if not o:
                continue
            try:
                d = base64.b64decode(o)
            except Exception:                   # noqa: BLE001
                continue
            if not (lo <= len(d) <= hi):
                continue
            res, _why = res_from_plain(d)
            if res:
                res["_cap"] = os.path.basename(cap)
                res["_len"] = len(d)
                best = res
    if best:
        return best, None
    return None, "%s 里没有能解出资源的 25195" % os.path.basename(cap)


def read_res_proto():
    """协议侧读资源：金币/圣水/暗黑来自 25195 的资源表，宝石来自村庄锚点。"""
    r, why = res_from_capture()
    if not r:
        return None, why
    _RES_SRC.update({"gold": "proto", "elixir": "proto", "dark": "proto",
                     "at": r["_cap"], "off": r["_table_off"]})
    return r, None


# ------------------------------------------------ 村庄锚点 / home JSON
#
# 25195 的真身（2026-12-11 解出，见 docs/protocol.md §11）：
#
#   [16B MAC 前缀][包头 ~61B][3 段 zlib 展开的 JSON][二进制尾段]
#
# 第 1 段（明文偏移 ~77 起）是客户端 home 设置，**带着整个村庄**：
#   buildings[]（392 栋：data / lvl / x / y / l1x…l13x / res_time / const_t /
#   const_t_end / worker_id）、obstacles / traps / decos / vobjs，
#   建筑大师基地另在 buildings2。
# ⇒ 工人数、建筑等级、升级剩余时间全在这段 JSON 里，不用解二进制。
#
# 工人怎么算：数据 id 1000015 = 建筑工人小屋（每座带 boost_t_name=Builder Potion），
#   座数就是总工人数；带 worker_id 的建筑是正在施工的，worker_id 指向那座小屋。
#   空闲 = 总数 − 在施工数。实测 5 座小屋 / 2 栋在建 → 3 空闲，和画面「3/5」对上。

def anchor_of(d):
    """村庄锚点：[BE32 名字长度][UTF-8 名字][0xffffffff][xp][f2][gems][gems2]。

    gems 与 gems2 实测相等（349/349），拿它当校验位。见 §10.1。
    """
    i = 0
    fallback = None
    while True:
        i = d.find(b"\xff\xff\xff\xff", i)
        if i < 0:
            break
        for L in range(1, 25):
            p = i - L
            if p - 4 < 0:
                continue
            if int.from_bytes(d[p - 4:p], "big") != L:
                continue
            try:
                name = d[p:i].decode("utf-8")
            except UnicodeDecodeError:
                continue
            if not name or not name.isprintable():
                continue

            def u32(k):
                return int.from_bytes(d[k:k + 4], "big")

            xp, f2, gems, gems2 = u32(i + 4), u32(i + 8), u32(i + 12), u32(i + 16)
            if not (0 < xp <= 5000):
                continue
            cand = dict(name=name, name_at=p, xp_level=xp, f2=f2,
                        gems=gems, gems2=gems2, ff_at=i)
            if gems == gems2 and gems <= 10 ** 7:
                return cand
            fallback = fallback or cand
        i += 4
    return fallback


def _home_parse(d):
    """从一条 25195 明文里抽出 home JSON / 锚点 / 包头。"""
    off, _end, j = _ph.home_json(d)
    if j is None:
        return None
    b = j.get("buildings") or []
    huts = [x for x in b if x.get("data") == 1000015 or x.get("boost_t_name") == "Builder Potion"]
    hut_ids = {x.get("id") for x in huts}
    busy = [x for x in b if "worker_id" in x]
    hd = _ph.header(d)
    return dict(plain_len=len(d), json_off=off, ts=hd["ts"], clock_lag=hd["clock_lag"],
                anchor=anchor_of(d), home=j, buildings=b,
                workers=dict(total=len(huts), busy=len(busy),
                             free=len(huts) - len(busy),
                             orphan=sum(1 for x in busy if x.get("worker_id") not in hut_ids)),
                busy=busy)


_HOME_CACHE = {}


def home_from_capture(cap=None):
    """从抓包里挑一条 25195，抽出村庄 home 数据。结果按 (路径, 大小, mtime) 缓存。"""
    cap = cap or newest_capture()
    if not cap:
        return None, "没有抓包文件"
    try:
        st = os.stat(cap)
        key = (cap, st.st_size, int(st.st_mtime))
    except OSError as e:
        return None, "拿不到抓包属性：%s" % e
    if key in _HOME_CACHE:
        return _HOME_CACHE[key], None
    best = None
    try:
        fh = open(cap, encoding="utf-8", errors="replace")
    except OSError as e:
        return None, "打不开抓包 %s：%s" % (cap, e)
    with fh:
        for line in fh:
            if '"out"' not in line:
                continue
            try:
                r = json.loads(line)
            except Exception:                       # noqa: BLE001
                continue
            o = r.get("out")
            if not o:
                continue
            try:
                d = base64.b64decode(o)
            except Exception:                       # noqa: BLE001
                continue
            if not (65000 <= len(d) <= 90000):
                continue
            h = _home_parse(d)
            if h:
                h["_cap"] = os.path.basename(cap)
                best = h                              # 取最后一条（最新）
    if not best:
        return None, "%s 里没有带 buildings 的 25195" % os.path.basename(cap)
    _HOME_CACHE[key] = best
    return best, None


def read_home():
    """整份村庄数据（协议侧）。解不出返回 (None, 原因)。"""
    return home_from_capture()


def read_upgrades(h=None):
    """正在施工的建筑 + 真剩秒数。

    坑（§11.2）：`const_t` 是「上次存盘时刻的快照」，`const_t = const_t_end − last_played`，
    真剩要用**发包时刻 ts** 算：`remaining = const_t_end − ts`。而且服务器懒结算：
     `const_t_end` 已经过去但载荷还挂着 `worker_id` 的建筑是「已修完、还没确认」。
    """
    if h is None:
        h, _why = home_from_capture()
    if not h:
        return None
    ts = h["ts"]
    out = []
    for x in h["busy"]:
        end = x.get("const_t_end")
        out.append(dict(data=x.get("data"), lvl=x.get("lvl"), x=x.get("x"), y=x.get("y"),
                        worker_id=x.get("worker_id"),
                        const_t=x.get("const_t"), const_t_end=end,
                        remaining=(end - ts) if end else None,
                        done=(end is not None and end <= ts)))
    return out


class ProtoSession:
    """一份抓包 = 一个会话。load() 之后 messages 里是每条消息的明文。"""

    def __init__(self, capture=None):
        self.capture = capture
        self.messages = []          # [{dir,fd,off,id,len,unk,g_t,nonce,body,plain,payload}]
        self.loaded = False
        self.error = None

    def load(self, capture=None):
        cap = capture or self.capture or newest_capture()
        if not cap or not os.path.exists(cap):
            self.error = "没有抓包文件（config.proto_capture / COC_PROTO_CAPTURE / 自动找 %s）" % _JOBS_GLOB
            return self
        self.capture = cap
        streams, gs = cap_frames.load(cap)
        streams = cap_frames.attach(streams, gs)
        self.messages = []
        for (tag, fd), info in streams.items():
            if not isinstance(info, dict):
                continue
            for fr in info.get("frames", []):
                body = fr.get("plain")
                self.messages.append({
                    "dir": tag, "fd": fd, "off": fr["off"], "id": fr["id"],
                    "len": fr["len"], "unk": fr["unk"], "g_t": fr.get("g_t"),
                    "nonce": fr.get("g_nonce"),
                    "have_plain": body is not None,
                    "body": body,
                    "payload": payload_of(body) if body is not None else None,
                })
        self.messages.sort(key=lambda m: (m["g_t"] is None, m["g_t"] or 0, m["off"]))
        self.loaded = True
        return self

    def by_id(self, mid, latest=True):
        got = [m for m in self.messages if m["id"] == mid and m["payload"]]
        if not got:
            return None
        return got[-1] if latest else got[0]

    def state(self):
        """能读出来的都读出来；读不出来的字段留 None，别猜。"""
        st = {"capture": self.capture,
              "loaded": self.loaded, "error": self.error,
              "ids": sorted({m["id"] for m in self.messages}),
              "n_messages": len(self.messages),
              "n_plain": sum(1 for m in self.messages if m["have_plain"]),
              "resources": {"gems": None, "gold": None, "elixir": None, "dark": None},
              "workers": None, "star": None, "buildings": None, "research": None,
              "activity": None, "roster": None, "session_key": None}
        m = self.by_id(26883)
        if m:
            st["activity"], _why = dec_26883(m["payload"])
        m = self.by_id(29808)
        if m and m["len"] > 100:
            st["roster"] = dec_29808(m["payload"])
        m = self.by_id(20100)
        if m:
            st["session_key"] = dec_20100(m["body"]).hex() if m["body"] else None
        return st


_S = None


def session():
    global _S
    if _S is None:
        cfg = {}
        try:
            import coc_config
            cfg = coc_config.load() or {}
        except Exception:
            pass
        cap = os.environ.get("COC_PROTO_CAPTURE") or cfg.get("proto_capture") or None
        _S = ProtoSession(cap).load()
    return _S


# ------------------------------------------------------------ 对外读数接口
# 形状和 coc_backend_mem 一致；协议侧还读不出来的字段退回内存后端，并在日志里写明来源。

_RES_SRC = {}


def _fallback_res():
    a = _mem.read_all(retries=0, allow_locate=False)
    return a


def read_all(retries=1, allow_locate=True):
    """{gems, gold, elixir, dark}。金币/圣水/暗黑走资源表，宝石走村庄锚点。"""
    r, why = read_res_proto()
    if r:
        out = {"gold": r["gold"], "elixir": r["elixir"], "dark": r["dark"],
               "gems": None}
        h, _why2 = home_from_capture()
        an = (h or {}).get("anchor") or {}
        if an.get("gems") is not None:
            out["gems"] = an["gems"]
            _RES_SRC["gems"] = "proto(锚点)"
        else:
            try:                                 # 锚点没解出来才退回内存
                m = _mem.read_all(retries=retries, allow_locate=allow_locate)
                out["gems"] = (m or {}).get("gems")
                _RES_SRC["gems"] = "mem" if out["gems"] is not None else "缺失"
            except Exception as e:               # noqa: BLE001
                _RES_SRC["gems"] = "缺失(%s)" % e
        log("协议后端：金币/圣水/暗黑来自 25195（%s off=%s），宝石来自 %s"
            % (r["_cap"], r["_table_off"], _RES_SRC["gems"]))
        return out
    log("协议后端：25195 读不出资源（%s），全部退回内存" % why)
    _RES_SRC.update({"gold": "mem", "elixir": "mem", "dark": "mem", "gems": "mem"})
    return _mem.read_all(retries=retries, allow_locate=allow_locate)


def read_res(img=None):
    r = read_res_vote(1)
    return {"gold": r["gold"], "elixir": r["elixir"], "dark": r["dark"]}


def read_res_vote(n=3):
    r, why = read_res_proto()
    if r:
        _RES_SRC.update({"gold": "proto", "elixir": "proto", "dark": "proto"})
        return {"gold": r["gold"], "elixir": r["elixir"], "dark": r["dark"],
                "gems": None}
    log("协议后端：25195 读不出资源（%s），退回内存" % why)
    return _mem.read_res_vote(n)


def read_res_until(n=3, tries=4, gap=1.2):
    """同内存版口径：缺字段就多读几次，先读到的留着。走的是本模块的 read_res_vote。"""
    best = {"gold": None, "elixir": None, "dark": None}
    for _ in range(max(1, tries)):
        r = read_res_vote(n)
        for k in best:
            if best[k] is None and r.get(k) is not None:
                best[k] = r[k]
        if best["gold"] is not None and best["elixir"] is not None:
            break
        time.sleep(gap)
    return best


def read_res_stable(prev=None, tag="_res", tries=3):
    """同内存版口径：和 prev 比骤降 >20% 就再读几次取最大的。

    协议版的读数来自同一份抓包，理论上不该骤降；真骤降了要么抓包换了、要么
    服务端真的花掉了，所以只做「别比上次小太多」的兜底，不改语义。
    """
    best = read_res_vote(1)
    if not prev:
        return best
    for _ in range(tries):
        bad = [k for k in best if prev.get(k) and
               (best[k] is None or best[k] < prev[k] * 0.8)]
        if not bad:
            break
        time.sleep(0.3)
        alt = read_res_vote(1)
        for k in bad:
            if alt.get(k) and (best[k] is None or alt[k] > best[k]):
                best[k] = alt[k]
    return best


def read_workers(img=None):
    """空闲/总工人，返回 (free, total)。协议侧能读就不去 OCR。"""
    st = session().state()
    if st["workers"] is not None:
        return st["workers"]
    h, why = home_from_capture()
    w = (h or {}).get("workers")
    if w and w.get("total"):
        log("工人 %d/%d（来源 proto，%s，小屋 id %s）"
            % (w["free"], w["total"], h["_cap"], w.get("orphan")))
        return w["free"], w["total"]
    return _mem_read_workers(img)


def read_star(img=None):
    st = session().state()
    if st["star"] is not None:
        return st["star"]
    return _mem_read_star(img)


def read_build_list(im=None):
    st = session().state()
    if st["buildings"] is not None:
        return st["buildings"]
    return _mem_read_build_list(im)


def upgrade_from_list(*a, **kw):
    return _mem_upgrade_from_list(*a, **kw)


def set_budgets(cfg=None):
    if cfg and cfg.get("proto_capture"):
        global _S
        _S = None
    return _mem.set_budgets(cfg)


def load_state():
    return _mem.load_state()


def save_state(st):
    return _mem.save_state(st)


def shutdown(do_close=True, do_lock=True):
    return _mem.shutdown(do_close=do_close, do_lock=do_lock)


def sources():
    """给 meta.json 用：每个读数到底来自哪。"""
    if _RES_SRC.get("gold") == "proto":
        res = "proto(25195 off=%s, gems=%s)" % (_RES_SRC.get("off"), _RES_SRC.get("gems"))
    else:
        res = "mem(25195 未解出)"
    return {"res": res, "workers": "proto(25195 home JSON)", "star": "ocr",
            "builders": "mem", "upgrade": "mem-panel"}


# ------------------------------------------------------------ 手动入口

def _human(v):
    if isinstance(v, bytes):
        return v.hex()
    if isinstance(v, dict):
        return json.dumps(v, ensure_ascii=False)[:120]
    return v


def _mk_vint(value):
    """把值编成 25195 的变长格式（_res_vint 的逆运算，给自检造数据用）。

    正向：g_k = b_k & 0x7f，value = g0 + (g1<<6) + (g2<<13) + …
    反过来：令 r = value & 0x3f（g0 的最低位在流里存了两次，只能是 value mod 64），
    裸 LEB128 累加值 v = 2*value - r，再把 v 按 7 位一组、高位=继续 写出去。
    """
    r = value & 0x3f
    v = 2 * value - r
    gs = []
    while True:
        gs.append(v & 0x7f)
        v >>= 7
        if not v:
            break
    return bytes((g | (0x80 if k < len(gs) - 1 else 0)) for k, g in enumerate(gs))


def selftest():
    """不接设备、不接抓包也能跑：验证帧头切分和两个解码器。"""
    ok = True

    # 1) 帧头：手工造 3 帧
    buf = b""
    for mid, ln, body in ((10108, 16, b"\x00" * 16), (20108, 16, b"\x00" * 16),
                          (29808, 24, b"\xaa" * 8 + b"\x00" * 16)):
        buf += mid.to_bytes(2, "big") + ln.to_bytes(3, "big") + b"\x00\x00" + body
    fr = split_frames(buf)
    print("帧头自检: %d 帧 %s" % (len(fr), [(f[1], f[2]) for f in fr]))
    ok &= len(fr) == 3 and [f[1] for f in fr] == [10108, 20108, 29808]

    # 2) payload_of：body 前 16 字节是前缀
    body = b"\x11" * 16 + b"hello"
    print("payload 自检: %r" % payload_of(body))
    ok &= payload_of(body) == b"hello"

    # 3) 26883 的 [BE32 长度][JSON]
    payload = (7).to_bytes(4, "big") + b'{"a":1}'
    obj, why = dec_26883(payload)
    print("26883 自检: %s (%s)" % (obj, why))
    ok &= obj == {"a": 1}

    # 3b) 23654 的字段排布
    # 照 cap21 上 23654 的真实排布造一份：
    #   +32 nonce / +40..63 密钥材料 / +64..71 未识 / +72,80 两个静态对 /
    #   +88 长度 + token / +132 8×ff / 然后三个 BE32 再接 [BE32 4][prod]
    fake = (b"\x00" * 32 + b"\xaa" * 8 + b"\xbb" * 24 + b"\xcc" * 8
            + (87).to_bytes(4, "big") + b"\x01\xd5\xc6\xf7"
            + (87).to_bytes(4, "big") + b"\x01\xd5\xc6\xf7"
            + (40).to_bytes(4, "big") + b"X" * 40
            + b"\xff" * 8
            + (19).to_bytes(4, "big") + (100).to_bytes(4, "big")
            + (4925).to_bytes(4, "big")
            + (4).to_bytes(4, "big") + b"prod" + b"\x00" * 24)
    r = dec_23654(fake)
    print("23654 自检: nonce=%s token=%r env=%r"
          % (r["nonce_next"].hex(), r["token"], r["env"]))
    ok &= (r["nonce_next"] == b"\xaa" * 8 and r["env"] == "prod"
           and r["token"] == "X" * 40)

    # 4) 29808 的记录：[1 字节名长][名字][8×ff][BE32 32][32 hex]
    nm = "测试村".encode("utf-8")
    tok = b"C4AC6D108306C7D31F7DEADBEEF00000"
    assert len(tok) == 32, len(tok)
    blob = (b"\x00\x00\x00\x03\x00\x00\x00\x4e\x00\x00\x00\x24"
            + len(nm).to_bytes(1, "big") + nm
            + b"\xff" * 8 + (len(tok)).to_bytes(4, "big") + tok)
    ro = dec_29808(blob)
    print("29808 自检: %s" % ro)
    ok &= len(ro) == 1 and ro[0]["name"] == "测试村" and ro[0]["token"] == tok.decode()

    # 4b) 25195 资源表：手工造两张（容量 + 当前），验证「选较小那张」
    def _mk(cap, cur):
        recs = [(3000001, cap[0], cur[0]), (3000002, cap[1], cur[1]),
                (3000003, cap[2], cur[2])]
        out = b""
        for want in (0, 1):          # 0=容量表，1=当前量表
            body = b""
            for (rid, cval, vval) in recs:
                v = cval if want == 0 else vval
                body += rid.to_bytes(4, "big") + _mk_vint(v)
            out += (3).to_bytes(4, "big") + body
        return out

    blob2 = _mk((13000000, 11000000, 200000), (559229, 2041326, 93003))
    got, why = res_from_plain(blob2)
    print("25195 资源表自检: %s (%s)" % (got and {k: got[k] for k in ("gold", "elixir", "dark")}, why))
    ok &= bool(got) and got["gold"] == 559229 and got["elixir"] == 2041326 and got["dark"] == 93003

    # 5) 真实抓包（有就用，没有跳过）
    cap = newest_capture()
    if cap:
        s = ProtoSession(cap).load()
        st = s.state()
        print("抓包自检: %s  %d 条消息 / %d 条有明文  ids=%s" % (
            cap, st["n_messages"], st["n_plain"], st["ids"]))
        print("  activity=%s roster=%s" % (
            (len(json.dumps(st["activity"], ensure_ascii=False)) if st["activity"] else None),
            (len(st["roster"]) if st["roster"] else None)))
        if st["roster"]:
            print("  名单前 5：%s" % [r["name"] for r in st["roster"][:5]])
    else:
        print("抓包自检: 没找到 cap*.jsonl，跳过")
    print("自检 %s" % ("通过" if ok else "有失败项"))
    return ok


def main(argv):
    if argv and argv[0] == "--selftest":
        return 0 if selftest() else 1
    cap = argv[0] if argv else None
    s = ProtoSession(cap).load()
    if not s.loaded:
        print(s.error)
        return 1
    print("抓包：%s" % s.capture)
    print("%-4s %-5s %-9s %-6s %-7s %-5s %s" % ("方向", "fd", "off", "id", "len", "有明文", "判断"))
    for m in s.messages:
        d = MESSAGES.get(m["id"], ("?", "?", ""))
        print("%-4s %-5s %-9d %-6d %-7d %-5s %s %s" % (
            m["dir"], m["fd"], m["off"], m["id"], m["len"],
            "yes" if m["have_plain"] else "no", d[1], d[2]))
    st = s.state()
    print("\n消息 ID：%s" % st["ids"])
    if st["roster"]:
        print("名单 %d 条，前 10：%s" % (len(st["roster"]), [r["name"] for r in st["roster"][:10]]))
    if st["activity"]:
        print("活动 JSON 顶层键：%s" % list(st["activity"])[:12])
    print("资源/工人/升级：协议侧还没定位（read_res_vote 会退回内存后端）")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))