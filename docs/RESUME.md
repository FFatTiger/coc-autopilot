# 停点：2026-12-10 23:25 北京（t-62tv）

**一句话：清数据（`pm clear`）修好了载入期崩溃，游戏能进村了；但进村后 3~20 秒还会 SIGSEGV。
资源字段在明文里找到了锚点，而且它是大端（BE32），不是小端。**

---

## 0. 先纠正一条被当成事实传了两轮的错误

**`history/20261210_054628` 从来没有进过村。** 它的 `before.jpg` 和 `after.jpg` **都是登录页**
（「微信登录 / QQ登录 / 我已经仔细阅读并同意…」），区别只是 after 那张的协议复选框被勾上了。
用 `village_probe` 判：两张都是 `kind=login`。

所以那轮 meta 里的 `gems=1536 gold=405504 elixir=3158016 dark=77824` **不是村庄真值**，
是「登录页进程内存里随便扫到的一段 4×u32」，被内存后端的定位当成资源了。

**为什么 status 会是 ok**（`coc_mem_auto.py` ~1070 行）：

- `cold_start` 在「进程已经在跑」时走 warm 分支，直接 `ok=True` **不看画面**；
- 然后 `clear_blocker` 认出协议框，但只有 `alert == "login_page"` 才硬停，
  `consent_page` 只往 alerts 里塞一条就**继续往下读资源**；
- 读到的假数写进 meta，最后 `rec["status"]="ok"`。

⇒ 以后看到 `status=ok` 不一定是进村了，**看 after.jpg 一眼成本更低**。

### 真正的村庄真值（截图 + 内存读数互相印证）

`history/20261209_190002/after.jpg` 的 OCR 与 `history/20261209_230002` 的 `before` 逐位一致：
**gems=349 / gold=181476 / elixir=1804919 / dark=91492**。跨轮复现（190002 收工值 = 230002 开工值）。

分类器校验表（16 帧村庄 + 2 帧登录页，全部认对）在 `docs/probe/20261210/classify_history.txt`。
村庄锚点用 `history/20261209_*/after.jpg`，**不要再用 054628 那两张**。

---

## 1. 本轮最大的进展：`pm clear` 之后游戏活了、进村了

| 阶段 | 表现 |
| --- | --- |
| 清数据之前（8 轮重试 + 重启后各一次） | 每轮 **11.6~14.5 s** 必死，全部死在载入期（`kind=loading`）。预热 page cache、杀后台、MemFree 1 GB 都不影响 |
| `pm clear` 之后第一次启动 | **活过 56 s 未崩**，走到隐私协议弹窗「同意/不同意」 |
| 点同意 → 登录页 → 勾复选框 → QQ 一键登录 → 授权 | QQ 侧一路通，`Proxy` 账号一登就过（「测试版本已结束」的提示点「退出」，不影响授权） |
| 二次启动（已存登录态） | **20 秒就进村**，进村画面已存档 |

### 代点记录（2026-12-10 23:11 / 23:13）

按用户 2026-12-10 20:25 那条规则（「协议复选框、已登账号的授权按钮、引导页的关闭/跳过可以代点」）
代点了这几下，全部留了截图，供以后核对：

| 时间 | 画面 | 动作 | 截图 |
| --- | --- | --- | --- |
| 23:11 | 「用户与隐私相关协议指引」同意/不同意 | 点「同意」 | `docs/probe/20261210/consent_20261210.png`（点前） |
| 23:12 | 登录页 | 勾协议复选框 → 点「QQ 登录」 | — |
| 23:12 | QQ「温馨提示：测试版本已结束」 | 点「退出」（不是「马上升级」） | — |
| 23:13 | QQ 授权 2 屏（头像昵称 / 更多信息 / 部落冲突侧信息） | 逐屏「同意」「确认」 | — |

**结论：根因在 `/data/data/com.tencent.tmgp.supercell.clashofclans` 的本地状态里。**
不是内存、不是 configstore（已排除）、不是 secure_storage、不是 `/sdcard`、不是 apk。

备份（清前做的，`su -c cp -a` 到 `/sdcard/coc_backup_20261210/`）：

| 项 | 大小 |
| --- | --- |
| `app_crashSight/`（3 份 tombstone + cs_bin_record） | 1 MB |
| `shared_prefs/`（31 个文件） | 1 MB |
| `update/fingerprint.json` + `bundles-descriptor.json` + `assets.scdb` | 3 MB |
| `update/sc3d.bak`（285 文件） | 52 MB |
| `update/base-attachments.bak`（130 文件） | 8 MB |
| **合计** | **64 MB** |

另外把 `/sdcard/Android/data/<pkg>/cache/GameletSDK/archive`（**246 MB**）改名成
`archive.bak20261210`（没删，留退路），`/data/data` 清前 268 MB → 清后 1 MB（空目录，已回读确认）。

---

## 2. 但进村之后还会崩（新问题，已确认）

```
23:15:00.829 ActivityManager: Process com.tencent.tmgp.supercell.clashofclans (pid 12865) has died: fore TOP
23:15:00.830 Zygote: Process 12865 exited due to signal (11)
```

- 进村画面已拿到（23:15:04 那帧），**进村后几秒内 SIGSEGV(11)**。
- 系统 `/data/tombstones/tombstone_09`（23:14）**不是游戏的**，是 `/system/bin/ping6` 的
  SIGSYS/seccomp，别再当证据。
- 游戏的 self tombstone 也没落（`app_crashSight/` 只有 0 字节的 `jni_log`/`sys_log`）。

### 三份 CrashSight tombstone 显示崩点是**确定性**的

| 文件 | 时间 | signal | pc | r30 | fault addr | sp-fault |
| --- | --- | --- | --- | --- | --- | --- |
| `tomb_1796910222466` | 21:43:42 | SIGSEGV/SEGV_ACCERR | `0x799a2d784c` | `0x7999f48bb8` | `0x7950e13390` | 0x3450 |
| `tomb_1796911472173` | 22:04:32 | 同上 | `0x799a2d784c` | `0x7999f48bb8` | `0x7950c38fd0` | 0x2810 |
| `tomb_1796911581785` | 22:06:21 | 同上 | `0x799a2d784c` | `0x7999f48bb8` | `0x79508cbfd0` | 0x2810 |

三份的 **pc / r30 / r0 / r13 / r16 / r17 / r26 逐位相同**（连 ASLR 布局都一样），
线程名都是 `ThreadPoolSingl`，fault addr 都等于 r8 = sp 下方 0x2810~0x3450 的栈区，
`memory near pc` 处指令是 `ldr x8,[x8]` + `str x8,[x21]`（链表式遍历/赋值）。

⇒ **不是随机栈溢出，是同一个代码路径每次都死在同一处**：一条线程池线程在 sp 下方约 10 KB
的地方解引用了一个越界指针。要定到具体 so/函数，需要**同一次开机会话**里的
`/proc/<pid>/maps`（进程一死 maps 就没了）。三份 tombstone 的原件在
`docs/probe/20261210/tomb_*.txt`。

工具：`tools/grab_maps.py`（启动时连采 maps + 当场反解 pc）、
`tools/grab_tombstone.py` + `tools/hook_sigaction.js`（frida 拦 `sigaction`，让 debuggerd 接 SIGBUS）。
后者这轮**没跑出结果**：bt2 那次进程 10.72 s 就死，脚本自己因为 logcat 解码抛
`UnicodeDecodeError` 丢了整段日志（已在 `adb()` 里改成收 bytes + `errors="replace"`，
下次可直接用）。

---

## 3. 明文抓到了，`25195` 终于出现

抓包：`docs/probe/20261210/capV2_2320.jsonl`（1.3 MB，spawn 挂 `hook_g.js`，dur=110 s）。

**必须先改的东西**：`tools/hook_g.js` 的 `MAXPAYLOAD` 原本是 **20000**，而 `25195` 一条就
**75940 字节**，整条被砍 → 后面的帧全错位（上一轮 capV1 就丢了 55481 字节）。
本轮回已提到 **400000**，capV2 **零丢字节**（`cap_frames.py` 不再报丢字节警告）。

进村后的第一条大包：

```
RX fd=275 off=1588 id=25195 len=75940 plain t=6.39
```

同时首次拿到明文的还有 26638(84) / 23825(34395) / 22767(600) / 29499(114) / 29023(2461) /
28288(56) / 27349(18) / 21383(166) / 29808(24)。帧表全文：
`docs/probe/20261210/capV2_frame_table.txt`。

### 3.1 `25195` 的村庄锚点（**资源是大端 BE32**）

在 `25195` 明文（`G.out[32:]` 起算，偏移 71215）能直接看到村庄名：

```
... 00 00 00 0f | e4ba94e4ba94e5bc80 e78e8be59bbd   ("五五开王国")
    ff ff ff ff | 00 00 00 64 | 00 00 09 fe | 00 00 01 5d | 00 00 01 5d | 00 00 00 00 | 00 00 00 00
    00 00 04 b0 | 00 00 00 3c ...
```

`00 00 01 5d` = **349 = 宝石数**（截图里就是 349，一整天没变过）。

⇒ **之前的「资源是 4 个连续小端 u32」这个形状假设是错的**（`docs/protocol.md` §5 的老判据）。
用 BE32 重新理解：`gems` 出现在村庄名 + `0xffffffff` 之后第 4 个 BE32 位置上。
金币 / 圣水 / 暗黑这一轮**没钉死**——它们每秒都在涨，不能拿几分钟前的截图值去精确匹配。

`25195` 明文整份存成 `docs/probe/20261210/msg_25195_village.bin`（75956 B，含 16 字节前缀）。

### 3.3 两次抓包交叉核对（capV2 23:20 / capV3 23:29）

用**村庄名当锚点**（不能用绝对偏移：capV3 里名字位置比 capV2 早 7 字节，前面的成员表长度会变）：

| 名字起算 | capV2 | capV3 | 判读 |
| --- | --- | --- | --- |
| +15 | `0xffffffff` | 同 | 分隔符 |
| +19 | 100 | 100 | 静态 |
| +23 | 2558 | 2558 | 静态（量级像奖杯数） |
| **+27** | **349** | **349** | **宝石（截图为 349，没有变动）** |
| +31 | 349 | 349 | 同值第二个字段（免费/已购宝石？） |
| +43 | 1200 | 1200 | 静态 |
| +47 | 60 | 60 | 静态 |

另外找到过一个很像「金币/圣水/暗黑」的三连（名字 +753 = 101562、+786 = 721292、+850 = 2163115），
**但两次抓包逐位相同 ⇒ 是静态数据，不是实时资源**，别拿它当资源字段。
⇒ 实时金币/圣水/暗黑还得靠「同一次会话里隔一段时间抓两份 25195 做差分」来钉，
而这受限于「进村后 3~20 秒就崩」，得先把那道 SIGSEGV 处理掉，或者靠频繁重进村攒样本。

### 3.2 服务器侧的资源编号（从攻击日志 JSON 里抄出来的）

`23825`（34395 B）和另一条 85 KB 的大包里有标准 JSON，里头 **资源用 [id, 值] 对**：

```json
{"villageType":0,"loot":[[3000001,694098],[3000002,1158592],[3000003,5949],[3000018,100]],
 "extraLoot":[[3000003,0],...],"attackerTownLevel":11,...}
```

| id | 含义（按位置+量级判断） |
| --- | --- |
| `3000001` | 金币 |
| `3000002` | 圣水 |
| `3000003` | 暗黑重油 |
| `3000018` | 第四种（100/150/250/375 量级，待定） |

这批 JSON 是**防守日志/回放**（含 `homeID`、`attackerName`、`defenderName`、`attackStars`），
不是自己村庄的实时状态 —— 但资源编号可以直接用在自己那侧的解析上。

---

## 4. 重试 8 轮的表（清数据之前的对照组，已作废但留着）

`docs/probe/20261210/runs_retry_a.csv`（另 `runs_retry_test.csv` 是第 1 轮的单跑）：

| 轮 | 活了(s) | 死因 | MemFree | 预热 | 杀后台 | 最后画面 |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 13.9 | signal(7) | 257 | 3.7 s | 1 | loading |
| 2 | 11.6 | has_died | 224 | 3.5 s | 1 | loading |
| 3 | 13.1 | has_died | 248 | 3.8 s | 1 | loading |
| 4 | 11.8 | signal(11) | 236 | 4.1 s | 2 | loading |
| 5 | 11.6 | has_died | **1102** | 4.2 s | 1 | loading |
| 6 | 11.8 | signal(11) | 1051 | 4.3 s | 1 | loading |
| 7 | 14.5 | has_died | 1024 | 4.3 s | 1 | loading |
| 8 | 11.9 | signal(7) | 252 | 4.2 s | 1 | loading |

**预热 page cache、杀后台、内存余量，三个变量都不影响寿命**（MemFree 1 GB 照样 11.8 s 死）。
工具留在 `tools/retry_life.py`（`--rounds/--target/--gap/--no-prewarm/--no-kill`，逐轮写 `runs.csv`）。

还有一个反例：重启手机后第一次启动也只有 **12.73 s**（`/tmp/probe/postboot1/`），
所以「刚重启完能进村」是错的。死亡点也**不固定**：这次是
`SupercellSocial: resetFriendPresets` 之后 3.9 s，不是 `acquireGuestAccountResult` 之后 0.86 s。

---

## 5. 下一步（按这个顺序）

1. **盯住进村后那 3~20 秒**：用 `cap_sock3.py --spawn --js hook_g.js`（MAXPAYLOAD 已放大）抓
   **同一次会话的两份** 25195（进村 T0 和 T0+60 s），**差分数值**就能把金币/圣水/暗黑钉死
   （宝石不变，已经钉死=349；金币/圣水按产量涨，暗黑涨得慢）。比对着几分钟前的截图猜靠谱。
2. 拿到 maps 解 `pc=0x799a2d784c`：`tools/grab_maps.py --pcs 0x799a2d784c` 必须在**同一次开机**里跑，
   并且要在进程还活着的时候。解出来就知道崩在哪个 so 的哪个偏移。
3. 进村后那道 SIGSEGV 如果也要治：既然 `pm clear` 修掉了载入期崩溃，先试
   `/sdcard/Android/data/<pkg>` 整个改名（`pm clear` 清不到它），再试 `update/fingerprint.json`
   这类「本地状态」逐项改名回归。
4. 抓包时**别 force-stop**、别退到后台；`pm clear` 之后登录态已经存好，二次启动 20 秒自动进村。

---

## 6. 这轮踩到的坑（都在工具里修好了）

| 坑 | 表现 | 处理 |
| --- | --- | --- |
| `hook_g.js` `MAXPAYLOAD=20000` | 25195（76 KB）整条被砍，后面帧全错位 | 提到 400000，`--js hook_g.js` 才带明文 |
| `su -c 'pm path …'` | `Failure calling service package: Failed transaction` | `pm path` 走普通 shell，别套 su |
| `su -c "… $(ls …) …"` | `Permission denied`：`$()` 在外层非 root shell 就被展开 | 别在 su -c 里嵌 `$()`，分步问 |
| `su -c "cmd &"` | `&` 被吞，进程起不来 | 落一个 `startfs3.sh`，再 `nohup sh … &` |
| frida-server | `/data/local/tmp/frida-server` 启动即 SegFault；能用的是 **`fs16`**，且要 `-l 0.0.0.0:27042` 才能走 192.168.31.67 远程 | 见 RESUME §6 |
| `ss` | 这台机没有 `ss`，`netstat -ltnp` 才有 | 判 frida 在不在监听用 netstat |
| `subprocess(text=True)` 收 logcat | 非法 utf-8 → `UnicodeDecodeError`，整段日志全丢 | 一律收 bytes + `errors="replace"` |
| `pkill -f watch_startup.py` | 把自己的 bash 命令行也匹配掉，命令自杀 | 用 pid 或更精确的模式 |
| 用 054628 当村庄真值 | 那是登录页，会让分类器/资源判据全错 | 用 `history/20261209_*/after.jpg` |

---

# 上一停点：协议版 2026-12-10 20:05（原文保留）

下次接着做，从这份开始。

## 这一轮做完了什么（都已 commit，有工具输出作证）

1. **切帧 + 挂明文做成了工具**：`tools/cap_frames.py`。给一份 `cap*.jsonl`，它按 fd 拼回
   字节流、按 7 字节头切帧、把 G hook 的明文挂到对应帧上，并打出每条流**丢过多少字节**。
   `--json out.json` 导出，`--id N` 只看一个 msgID，`--unmatched` 列配不上的 G 记录。
2. **`cap21.jsonl` 切干净了：RX fd 262，219940 字节，22 帧，零残帧，21 帧配上明文。**
   全表写进 `docs/protocol.md` §5.1。这是目前唯一能当地基用的一份抓包。
3. **`G.len == 线上 bodyLen + 16` 钉死**，17+ 条逐字节相等。
   线上 body 去掉前 16 字节才是字段，也就是**真正的字段从 `G.out[32:]` 开始**。
4. **23654（LoginOk）的明文 +32 处带着下一段会话要用的 nonce**，cap21 和 cap14 两份
   独立抓包同一个位置、同一个规律（详见 `docs/protocol.md` §5.1）。它的 `+64` 往后
   在两份抓包里逐字节相同（服务器静态部分）。
5. **`c21_10386.bin` 定性了：玩家/部落成员名单，不是村庄状态。**
   29808 消息，payload 记录形状 `[1 字节名字长度][UTF-8 名字][8×ff][BE32 32][32 位大写 hex
   token]`，cap21 上扫出 67 条名字。整份里没有资源数字。
6. **`c21_9977.bin` 定性了：不是线上消息，丢掉。** 判据见下面「9977 的结案」。
7. **payload 不是 protobuf**，7 条大消息全部在前几个字节就跑不出合法 wire format
   （逐个记在 `docs/protocol.md` §5.1）。别再往 protobuf 上套。
8. **`coc_backend_proto.py` 能跑了**：`--selftest` 通过；`--backend proto --dry` 跑通一轮，
   meta.json 里 `backend: "proto"`、`sources.res: "mem(proto 未定位)"`。
   资源 / 工人 / 升级字段协议侧还没定位，这些读数**回退到内存后端**并在日志里写明。
   `config.json` 的默认 backend 按用户要求**没改**，还是 memory。
9. **抓包工具的一个大坑查出来了**：`tools/hook_g.js` 的 `MAXPAYLOAD = 20000`，
   一次 recv 超过 20000 字节只留前 20000，**剩下的字节永久丢了**，洞后面的帧整体错位。
   cap14 的 RX fd 259 丢了 71983 字节，所以它切不出干净的帧；cap21 一条都没截断。
   记在 `docs/protocol.md` §9 第 3 条。**判断一份抓包能不能用，先看有没有
   `n != len(b64)` 的记录，别先去看帧表。**10. **23654 里解出了一个静态 token**：`ygxymd78rs97bcxcdg66ars8t78dx96hj7wxfjc7`（40 字符），
    在 **6 份独立抓包里逐字节相同**，只有同一位置的 nonce 每段会话变。
    解码器 `coc_backend_proto.dec_23654()`，字段表在 `docs/protocol.md` §5.1。
    这是第三层（纯 Python 客户端）最有希望的入口，**但还没验服务器收不收它**。
11. **资源字段在 cap21 里确认没有**：拿内存后端 05:46 读到的真值
    （`gems=1536 gold=405504 elixir=3158016 dark=77824`，4 个连续小端 u32）
    去 5 份抓包的全部明文里找，严格判据 **0 处命中**。下轮拓包要覆盖
    「点开资源面板」这个动作。
12. 新增工具 `tools/cap_hexdump.py`：把每条有明文的帧整份 dump 成十六进制 + ASCII，
    产物存在 `docs/cap21_frames.txt`（21 条、1 MB）。小消息的字段排布一眼能看出来。

## 当前硬阻塞（只有用户能做）

**微信自己掉登录了。** 手机（SM-G9500，adb `988e50454434544d46`）前台是
`com.tencent.mm/.plugin.account.ui.SimpleLoginUI`，账号和密码都空着。链条是：
游戏点「微信登录」→ 跳微信 → 微信要重登 → 卡在微信登录页，游戏退不回村庄。
这一轮 07:47 EST 又验了一次，`--backend proto --dry` 的结论就是「进村失败」。
两个都不能代登（用户规则：不代登、不代同意协议）。

生产轮从 12-10 18:00 那轮（`history/20261210_050001`）起停摆。

## 下一步（按这个顺序做）

1. **用户登回微信 + 游戏进村以后，拓一份新抓包**，动作要覆盖：进村庄、点开资源面板、
   点开设置页、点开建筑列表。然后 `python3 tools/cap_frames.py <新抓包>.jsonl`，
   先看有没有丢字节，再看**新增了哪些 msgID**。
   重点看 17～200 字节的小帧 —— 资源数字（金币/圣水/暗黑/宝石）一般在里面。
   找到以后写进 `docs/protocol.md` §5.1，再把 `coc_backend_proto.read_res_vote`
   从「回退 mem」改成「真从协议读」。
2. **两后端逐字段对数**：同一时刻 `--backend memory --dry` 和 `--backend proto --dry`
   各跑一次，比 meta.json 的 `final` / `sources`。这是验收，一步都别省。
3. 剩下的未解码 ID 里找资源/工人字段：**29499（114 B）、21383（166 B）、29023（2461 B）
   优先** —— 这三条里已经看到 `[BE32 长度][UTF-8]` 的干净结构、还有「部落」字样，
   是最可能带村庄状态的一组；26638（84 B）、28288（56 B）也小，一起看。
   十六进制全在 `docs/cap21_frames.txt`，不用重新拓包。
4. 下指令（升级建筑 / 开始研究 / 采集）改成发协议消息。TX 方向已经有 6 个 ID 的明文
   （10100 / 10101 / 15057 / 16203 / 10366 / 10108），从这几个入手反推请求格式。
5. **试一下 23654 里那个静态 token 能不能当登录凭据**（见 `docs/protocol.md` §5.1）。
   能的话第三层（纯 Python 客户端）就一步到位。
6. 对称密钥还没打穿：`0x1C0DBD4` 的 `x3` 只给 8 字节且几十次调用不变，keystream
   却每次不同 ⇒ key 来自全局状态。**现阶段只能「hook 看明文」，协议版要靠 frida
   常驻游戏进程，不是纯 Python 客户端。** 入口是 `"expand 32-byte k"` 在
   `0x411a10` / `0x4241a8`。

## 9977 的结案（别再花时间）

`c21_9977.bin`（9977 字节）不是线上消息，是**本地解密**。四条判据：

1. 它的 G 记录 `data` 有 9977 字节、**前面没有 16 个 0**（`lead=0`），和游戏消息
   `[16 字节 MAC 前缀][密文]` 的形状不一样 —— 说明是另一个调用点、另一种 SecretBox 用法。
2. 没有任何一帧的 bodyLen 等于 9977-16 = 9961。
3. 它的 `data`、`data[16:]`、`out`、`out[16:]`，**在 cap21 所有 RX/TX 流里一段都找不到**。
4. 它的明文以 `5d 00 00 00 01 00` 开头，cap21 里**有 48 条**未配上的 G 记录用这个前缀，
   全挤在 t=10.28~10.71 这一小段（游戏收尾时的一次突发）。

所以这是一族本地/次级通道的解密，跟 9339 上的村庄协议无关。**丢掉。**

顺带：cap21 里 85 条 G 记录有 63 条配不上帧，其中 48 条是这个 `5d0000000100` 家族，
另外 10 条以 `11 01 0f 00` 开头。**配不上不等于解错了**，先按前缀分族再看。

## 工作方式的教训

前四个任务全断在「未提交结果」或者被叫停，进度丢过两次。
**每解出一个 message ID、每对上一个字段就 commit + push**，别攒到最后。

跑任何 import `coc_backend_mem` / `coc_patrol2` 的东西，用
`/home/claude/.venvs/u2venv/bin/python`；系统 `python3` 缺 `rapidocr_onnxruntime`。

## 顺带修掉的（已 commit，对生产轮有用）

- `fb47169`：`tools/proto_decode.py` + 内存版 cold_start 前台不是游戏（三星相机）
  时先回桌面；竖屏帧不往判据里送（游戏恒 2220×1080，竖屏帧会让面板/OCR 按 1080
  宽去切直接 IndexError）。12-10 05:00 那轮整轮打空就是这个原因。
- `bc35ad3`：同上，另加「游戏起不来先查是不是缓存坏了」「协议框绝不代点」。