# 追加停点：2026-12-11 01:10 北京（t-rryi 第四轮）—— `pm clear` 做了，但**没复现** 23:10 的成功

**一句话：备份 → `pm clear` → 立刻带钩子启动，这条路这次没走通。清完之后游戏照样
`11.1 / 11.2 s` 死（三次里一次 0.12 s 没起来），而且**一个字节都没下**（外部目录停在 1 MB），
也**没有 9339 连接**。协议页点不掉是这轮的拦路虎。**

---

## 0. 做了什么、结果如何

| 步 | 动作 | 结果 |
| --- | --- | --- |
| 1 | 还原 `/data/local/tmp/{frida-server,frida.log,frida16.log}.bak1201` | ✓ 三个都回来了；frida-server 进程是 `fs16`（pid 13667），27042 在监听 |
| 2 | `cp -a /data/data/<pkg> → /sdcard/coc_backup_1201/` | ✓ 100 MB（`du -sm` 前后都是 100） |
| 3 | `pm clear com.tencent.tmgp.supercell.clashofclans` | ✓ `/data/data` 回读 1 MB（空），外部 `/sdcard/Android/data/<pkg>` 一起没了 |
| 4 | 立刻带 `hook_w.js` 从 spawn 起抓（`--dur 150`） | ✗ 抓到的东西在 **t=2.117 s 就断了**（只 92 条 RX / 3 条 TX，0 条 W）；frida-server 本身没挂 |
| 5 | 用自动点击器（`work/py/drive2.py`）点协议页 | ✗ **点了没反应**：连续 5 次点 `(555,921)`，画面一直是协议页（帧逐字节相同 2008649 B），直到 11.5 s 进程死 |
| 6 | 纯启动三次测寿命 | **0.12 s（没起来）/ 11.13 s / 11.22 s**，外部目录始终 **1 MB**（说明压根没进下载阶段） |

## 1. 这轮的两个新事实

1. **`pm clear` 之后游戏不再下载资源了**。之前（外部目录被我改名那次）它 11 秒能下 156 MB；
   现在清空之后三次启动外部目录一直停在 1 MB —— 说明它卡在协议页/登录前，**没走到下载**。
   23:10 那次是「点掉协议页 → 登录页 → QQ 登录 → 才开始下」，所以**点不掉协议页 = 后面全没有**。
2. **协议页点不掉这件事，坐标不是唯一变量**。`input tap` 试了四种写法
   （`555 921` / `921 555` / `416 691` / `691 416`），没有一种稳定生效；
   `uiautomator dump` 显示这个对话框**不是原生控件**（整棵树只有一个 `android.view.View` 的
   SurfaceView，bounds `[0,0][1665,810]`），所以也没法按 text 找。
   历史记录里它在 00:18 那次是**点掉的**（`input tap 921 555`），所以不是绝对不行，是**不稳定**。

## 2. 结论

- **`pm clear` 这条退路这次不成立**（至少不是「清完就能进村」）。负结果，记下来。
- 目前所有配置下的死亡时间：**10.1 ~ 11.4 s**，与资源（外部 1 MB / 156 MB / 230 MB / 1318 MB）、
  内部 `update/`（在/不在）、校验文件（在/不在）、账户态（首次启动/已登录）**全都无关**。
- 唯一还没做的是 **ptrace**（`lldb-server`）。本机没有、设备也没有，需要单独取那个二进制。

## 3. 设备当前状态

- `pm clear` 之后：`/data/data` 空、外部目录 1 MB、prefs 全没了（首次启动态）。
- 备份在 `/sdcard/coc_backup_1201/com.tencent.tmgp.supercell.clashofclans`（100 MB），
  另外 `/sdcard/Android/data/<pkg>.bak.0041`（1318 MB 旧资源副本）也还在。
- 游戏已 `am force-stop`。


---

# 追加停点：2026-12-11 01:20 北京（t-rryi 第三轮）—— SIGBUS 跟资源无关，三条假设全部证伪

**一句话：把外部 1318 MB、内部 `update/`、以及 `update/` 里那三个校验文件分别移走再跑，
寿命一次都没变长（11.22 / 4.22 / 11.42 s）。所以「被截断的资源文件」这条不成立，
SIGBUS 是别的东西 mmap 越界。三个目录都已原样还原。**

---

## 0. 三组对照实测（每组都先 `mv` 改名、跑、再 `mv` 回来）

| 组 | 动了什么 | 寿命 | 备注 |
| --- | --- | --- | --- |
| A | `/sdcard/Android/data/<pkg>`（**1318 MB**，不是 543 MB —— 它自己长上去了）整目录改名 | **11.22 s** | 11 秒内自己重新下回 **156 MB**（说明带宽很足，下载不是瓶颈） |
| A' | 同上，连跑 3 轮攒资源 | 11.35 / 0.13（上一轮没退干净）/ **10.10 s**（外部已 230 MB） | 资源从 156→230 MB，寿命没变 |
| B | `/data/data/<pkg>/update`（90 MB）改名 | **4.22 s** | 反而更快死（要重建 update/），但它 4 秒内就把 `update/` 写回 2 MB |
| C | `update/{fingerprint.json, bundles-descriptor.json, assets.scdb}` 改名 | **11.42 s** | 「资源校验」这条也不成立 |

⇒ **结论：SIGBUS(7) 与「资源文件被截断」「资源校验」「update/ 里的包」都无关。**
三样东西现在都还原了（`update/` 90 MB，外部 532 MB，`bak.tryi` 残留 0 个）。

## 1. 另外两条负结果

- **`debuggerd -b <pid>` 不能用**：它和它自己拉的 `crash_dump64` 抢 ptrace
  （logcat: `failed to attach to thread …, already traced by … (debuggerd)`），拿不到栈。
- **SIGBUS 的处理器到底是谁**：`sigaction` 上看到 **t=2.19 装 `0x7c18000004`、t=4.94 换成
  `0x7c08000804`**（都在 `[anon:sigchain]` 那类区域，是 ART sigchain 的跳板，不是具体函数）。
  我在 t=4.94 那次**把 handler 改写成 SIG_DFL**（`act.writePointer(0)`），进程照样在 ~10.5 s 死、
  **依然没有 tombstone**。⇒ 要么它之后又装回去了，要么这次死根本不是这个 handler 处理的。

## 2. 下一步（只剩 ptrace 一条）

需要一个能在**内核层**看信号投递的调试器（应用内的 handler 会被 CrashSight/ART sigchain 截走）：
`lldb-server` 推到 `/data/local/tmp`，`gdbserver :5039 --attach <pid>`，`handle SIGBUS stop`，
命中后 `bt all` + `register read` + `image lookup -a $pc`。本机没有 lldb-server/gdbserver，
需要从 NDK 里单独取那一个二进制（1 GB 全下没必要）。

## 3. 设备当前状态

- `update/` 90 MB、外部 `/sdcard/Android/data/<pkg>` 532 MB、prefs 是「已登录」态，
  **没有残留的 `.bak.tryi`**；`/sdcard/Android/data/<pkg>.bak.0041` 是那 1318 MB 的旧副本，
  留着当退路（确认不要了可以删，能腾 1.3 GB）。
- 游戏已 `am force-stop`，无残留进程。
- 协议页坐标那条、frida 抢不到 SIGBUS 的三条，都记在下面这张坑表里了。

## 4. 坑表追加（本轮踩的）

| 坑 | 处理 |
| --- | --- |
| 横屏画面里「同意」键在 `(555,921)`，`input tap 555 921` 没反应 | 这台机 `input tap` 吃**竖屏原生空间**（x/y 互换）⇒ 写 `input tap 921 555`。判定：截图取 `(555,921)` 像素是绿 `(186,223,98)` 就是协议页 |
| 想用 `Process.setExceptionHandler` 接 SIGBUS | 接不到。三条都试过：直接设、每 1.2 s 重设、用 libc `sigaction` 读出 disposition 再每 0.8 s 写回 —— 全都不触发 |
| `Interceptor.replace` 包 `sigaction`（想让它装不上） | 脚本直接加载失败（0 条记录）。能用的是 `Interceptor.attach` + `onEnter` 里把 `act.writePointer(0)` 改成 SIG_DFL |
| `debuggerd -b <pid>` | 会和自己拉的 `crash_dump64` 抢 ptrace，拿不到栈 |
| 外部资源目录大小 | 以为 543 MB，实测 **1318 MB**（它自己会长），移走后 11 秒能再下 156 MB |


---

# 追加停点：2026-12-11 00:55 北京（t-rryi 第二轮）—— 会话密钥仍未拿到，但死因换了一只手

**一句话：账户态救回来了（9 个 prefs 全改名回去，游戏直接走「正在载入」、不再弹协议页），
但游戏仍然稳定 `10.5~10.8 s` 死；这次查清了它是 **SIGBUS(7)**（不是之前以为的 SIGSEGV），
Zygote 日志逐次记录、12 次一致。frida 收不到这个信号，用 libc `sigaction` 重装也抢不回来。**

---

## 0. 这一轮做了什么

1. **账户态救回来**：`shared_prefs/*.bak20261211` 9 个全部 `mv` 回原名（改名前整目录备份到
   `/data/data/<pkg>/shared_prefs.before_tryi_1130`，随时能回滚）。
   结果：拉起后**不再弹协议页**，直接「正在载入」。
2. **协议页坐标（有用的操作知识）**：横屏画面里「同意」键在 `(555,921)`，但这台机 `input tap`
   吃的是**竖屏原生空间**（x/y 互换）⇒ 正确命令是 `input tap 921 555`。
   判断依据：截图取 `(555,921)` 的像素是绿色 `(186,223,98)`。脚本见 `/tmp` 外的
   `t-rryi/work/py/drive.py`（本轮临时写的，没进仓库）。
3. **死因**：`logcat | grep "exited due to signal"` 连续 10 条全是
   **`Process <pid> exited due to signal (7)`** = SIGBUS。存活时间 12 次实测：
   `10.48 / 10.51 / 10.58 / 10.66 / 10.78 / 10.79 / 11.2 s`，**极稳**。
4. **不是 exit()**：钩 `exit/_exit/_Exit/abort`，12 次里只有 1 次在 `t=10.668` 抓到
   `abort()` 被**两个线程同时**调用（caller 在 libc 内 `libc.so+0x7c198`）。其余次一次都没抓。
5. **frida 抢不到 SIGBUS**（负结果，别再试）：
   - `Process.setExceptionHandler` 在 10.5 s 那次**一次也没收到**（只在 5.4 s 收到 ART 的空指针）；
   - 每 1.2 s 重装一次也没用；
   - 用 libc `sigaction(7, NULL, &old)` 读出当前 disposition 再每 0.8 s 写回去，
     脚本能装但**同样收不到**（`logs/sb2.jsonl` 里 0 条 EXC）。

## 1. 仍然成立的结论

- 三次不同状态（首次启动 / 还原账户态）都**没有一次 9339 连接**，所以登录握手一次都没发生。
- 本地资源那条 6 组固定 (key,nonce) 的结论不变（§12.2）。
- 「游戏活不过载入」和 t-ap85 的崩溃线是同一件事，现在多了两个硬信息：**信号是 SIGBUS(7)**、
  **frida 拦不住**。要往下走只能 ptrace（本机没有 lldb-server/gdbserver，NDK 也没装，
  要么下载 NDK，要么换一台有调试器的机器）。

## 2. 下一步建议

1. **优先**：把 SIGBUS 的 fault addr 拿出来。最快的路不是 frida 而是 **`/data/system/dropbox`
   里的 `data_app_native_crash`**（23:46/23:59 那两份就是 SIGSEGV 的）。但本轮 12 次运行
   **dropbox 里一条新的都没有**（CrashSight 吞了）——所以只剩 ptrace。
2. 或者：装 NDK 的 `lldb-server` 推到 `/data/local/tmp`，`adb shell su -c` 起，
   在崩溃前 attach（`process attach --pid`），崩溃时 `bt all`。这条路能绕开所有 in-process handler。
3. 拿到 fault addr 后再决定：如果是某个文件的 mmap 越界（教科书 SIGBUS），就去核那个文件的长度；
   如果是别的原因，再谈。


---

# 停点：2026-12-11 01:05 北京（t-rryi）——「对称密钥」这条线做到哪了

**一句话：加解密机制已经全部打穿并用真实数据验到逐字节相同（68/68），缺的只是**一次真会话**。
钩子 `tools/hook_w.js` 挂在 `libg.so+0x1C0DF9C` 上，x4 = 32 字节主密钥、x3 = 24 字节 nonce；
纯 Python（`tools/xsalsa.py`）复现的 keystream 和游戏**逐字节一样**。但游戏在这台设备上
`~10.6 s` 必死、**一次 9339 连接都没建立**，所以会话密钥还没取到 —— 只要游戏能活过「载入」
走到登录，再跑一条命令就能拿到。**

---

## 0. 本轮交付（都已 commit、有工具输出）

| 东西 | 状态 |
| --- | --- |
| `docs/protocol.md` **§3.1** | 静态钉死 `0x1C0DF9C` = XSalsa20 完整封装，`W(out=x0,data=x1,len=x2,nonce24=x3,key32=x4)` |
| `docs/protocol.md` **§12** | 动态验证 + 三个调用点 + 网络消息的判别法 + 卡在哪 |
| `tools/hook_w.js` | 钩 `0x1C0DF9C`，一条记录就带 key/nonce/data/out + 调用点；**已跑了 3 轮** |
| `tools/xsalsa.py` | 纯 Python XSalsa20/HSalsa20/Poly1305；`--selftest`：KAT（libsodium 96 字节）+ 20 组随机流全等 |
| `tools/coc_wire.py` | `encrypt/decrypt/macslot_ok/frame/split_frames`，协议版直接 import |
| `tools/wanalyze.py` | 拿 w-jsonl 逐条验 `out == in XOR xsalsa20(key,nonce,len)` |

**验证结论：68 条真实记录，68 OK / 0 MISMATCH。** 这是「模型对不对」的硬证据 ——
不是推的，是拿游戏自己算出来的输出比的。

## 1. 静态：密钥参数在哪儿（§3.1）

```
0x1c0df9c  W(out=x0, data=x1, len=x2, nonce24=x3, key32=x4)
             x0=sp(32B)  x1=nonce[0:16]  x2=x4(主密钥)  x3=sigma  w4=1  → bl 0x1c0d690   (HSalsa20)
             x3=nonce+0x10  x4=sp(子密钥)                              → bl 0x1c0dbd4   (Salsa20 XOR)
```

- `0x1C0DBD4`（老 hook 点）的 `x4` 是 **HSalsa20 子密钥**，不是主密钥 —— 这就是 §8 里
  「x3 几十次不变、keystream 却每次都不同」的原因：**不变的是 nonce 的后 8 字节**。
- 全库只有 3 个 `BL` 到 `0x1C0DF9C`：`0x1A8229C`（加密）、`0x1A82E70`（加密）、`0x1A82F78`（原地解密）。
  三者都是 `x4 = keyobj`、`x3 = keyobj + 0x20` ⇒ keyobj = `[32B key][24B nonce]`。
- 线上 `body[0:16] == keystream[16:32]`（MAC 槽是 0，游戏**不校验 Poly1305**）⇒ 免费的 key 真值判据。

## 2. 动态：这次拿到的 68 条是什么

全部是**本地资源解密/加密**（`in[0:16]` 不是全 0），6 组 `(key, nonce)`，
三次独立冷启动**逐字节相同** ⇒ 按资源文件固定的密钥表，**不是会话密钥**。

时间线（三次一致）：`0~9.5 s` 启动 → `9.4~9.9 s` 68 次资源解密 → `~10.6 s` 进程死。

## 3. 为什么没拿到会话密钥（下轮别再按旧假设）

- 交接里「登录阶段的 20100/20108 每次启动都会调用」**不成立**：`20100` 本身是**明文**（§3），
  而 9339 的连接**一次都没建立**（connect 钩子挂在 spawn 之前，不是漏挂）。
- 解密调用点 `0x1A82F78` **一次都没触发** ⇒ 游戏根本没收到过服务器消息。
- frida 的 `Process.setExceptionHandler` 能接住的只有 5.4 s 那批 ART 空指针（152 次，
  全在 `boot-framework.oat`，正常 NPE 路径）；**10 秒那次崩不走这条路**，
  和 t-ap85 的结论（`39107fc`：SIGBUS→SIGSEGV、CrashSight 吞 SIGSEGV）是同一个坎。

## 4. 下一步（按值钱程度）

1. **只要有一次真会话，拿 key 是 2 条命令**（详见 §12.4）：
   `cap_sock3.py --spawn --dur 60 --js hook_w.js` → `wanalyze.py`，
   挑 `in[0:16]` 全 0 的那几条，`coc_wire.py --key --nonce --body` 逐位对。
2. 游戏必须活过「载入」。这台机现在 `~10.6 s` 必死，读不到村 —— **这是唯一的阻塞**，
   和 t-ap85 的崩溃线是同一件事，不要重复造轮子。
3. 顺带得到的能力：本地资源用 6 组固定 (key,nonce) **可以离线解**（不影响村子协议，但能解包）。


---

# 停点：2026-12-11 00:15 北京（t-ap85）

**一句话：资源包下完了（281 → 543 MB，5 轮），但「资源没下完」这个假设被证伪 ——
SIGBUS 消失了、全部变成 SIGSEGV，游戏照样 11.2 s 死。真正卡住的是 CrashSight：
它接管了 SIGSEGV（`SigCgt` bit10 置位）然后**静默退出，不写任何 tombstone**。
常态死亡的真墓碑其实在 `/data/system/dropbox`（不是 `/data/tombstones`），但只有「CrashSight
装 handler 之前」的早死会落盘。本轮把账号状态重置回「首次启动」（隐私协议页），
每次启动 ~11 s 就被打死，对话框还没点完就崩，所以**没有拿到进村窗口**。

---

## 0. 本轮结论（按可信度排）

### 0.1 「资源包没下完」这条线，下完也进不去 —— 已证伪

循环 `tools/dl_loop.py`（force-stop → 8 s → 拉起 → 等死/25 s → 记三个数），实测 10 轮：

| 轮 | 寿命(s) | 外部 `/sdcard/Android/data/<pkg>` | 内部 `update/` | 死因 |
| --- | --- | --- | --- | --- |
| 1 | 11.1 | 411.6 MB（+68） | 75.0 MB | signal(11) |
| 2 | 11.6 | 502.4 MB（+91） | 75.0 MB | signal(11) |
| 3 | 11.2 | 502.5 MB | 75.0 MB | signal(11) |
| 4 | 11.2 | 502.6 MB | 78.4 MB（+3.4） | **signal(11)** |
| 5 | 11.2 | 542.8 MB（+41） | 78.4 MB | **signal(7)** |
| 6 | 11.3 | 542.8 MB | 78.4 MB | signal(11) |
| 7 | 11.5 | 542.9 MB | 78.4 MB | signal(11) |
| 8 | 11.4 | 543.0 MB | 78.5 MB | signal(11) |
| 9 | 11.4 | 543.1 MB | 80.1 MB | signal(11) |
| 10 | 1.1 | 543.1 MB | 80.1 MB | signal(11)（早死，见 0.3） |

- 外部目录 5 轮里从 281 → 543 MB（每轮 +40~90 MB），之后**完全平了**（每轮只涨 ~84 KB，
  是日志，不是下载）。内部 `update/` 全程 75 → 80 MB，涨得很慢。
- **下载平了、游戏还是 11.2 s 死**。按上一轮的口径（「SIGBUS 只在资源包不在时出现」），
  现在 SIGBUS 只在第 5 轮出现过一次，后面全是 SIGSEGV —— 资源已经不再是变量了。
- 原始数据：`docs/probe/20261211/dl_runs.csv`，每轮 logcat 在 `docs/probe/20261210/dl/rounds/`。

### 0.2 常态死亡的真墓碑在 dropbox，而且 CrashSight 把 SIGSEGV 吃掉了

两个之前几轮都没查的地方：

| 位置 | 结论 |
| --- | --- |
| `/data/tombstones/` | 空的（只有 frida-server 自己崩的）—— 这条前面几轮已经知道 |
| **`/data/system/dropbox/`** | **`data_app_native_crash@*.txt` + `SYSTEM_TOMBSTONE@*.txt.gz` 都有**，root 可读 |
| `/proc/<pid>/status` 的 `SigCgt` | 运行中是 `0x6400084fc`，**bit10 置位 = SIGSEGV 被捕获**（还有 SIGBUS/SIGILL/SIGTRAP/SIGABRT/SIGFPE），捕获者就是 CrashSight |

⇒ **常态 11 s 死亡不是「没有 tombstone」，是「信号被 CrashSight 接走、它只退出不落盘」。**
这解释了为什么 frida 的 `Process.setExceptionHandler`（load 在 2.0/3.5 s、以及每 200 ms 重装一次）
三次都**一条都没抓到**：我们注册的时候 CrashSight 还没/已经抢过，最后处理的是它。

### 0.3 dropbox 里那两份 crash 是「早死」，不是常态死亡

| 文件 | 时间 | 谁 | signal | 判读 |
| --- | --- | --- | --- | --- |
| `data_app_native_crash@1796917600637` | 23:46:40 | pid 22521，**1.5 s** | SIGSEGV/**SEGV_MAPERR**，pc = lr = `0x7c6958c7f4`（fault addr 同址） | 跳到了一个**没映射的地址**执行 —— 被调用函数指针是坏的 |
| `data_app_native_crash@1796918342706` | 23:59:02 | pid 32591（第 10 轮，**1.1 s**） | SIGSEGV/**SEGV_ACCERR**，pc = fault addr = `0x7d00000000`，backtrace 唯一一帧是 `[anon:cfi shadow:...]` | **CFI 影子内存 + 跳到 0x7d00000000** ⇒ 控制流完整性检查失败（`__cfi_slowpath` 路径） |

两份都带着上一轮那条 `r7 = 0x306c655f72646970`（ASCII `pidr_el0`）—— 那是 CrashSight
**寄存器名表**里的字符串，说明崩的时候它正在排寄存器 dump。原件见
`docs/probe/20261211/dropbox_crash_*.txt`。

⇒ 「早死（1~3 s）」和「常态死（11 s）」是两条不同的路：早死发生在 CrashSight 接管之前，
所以留下了墓碑；常态死被它吞掉。**要拿常态死的 pc，必须先让它抢不到 SIGSEGV。**

### 0.4 账号状态重置（本轮的唯一正向变化，可回滚）

把 Supercell ID 相关状态**改名**（不是删）之后，游戏回到了「首次启动」：

```
su -c 'mv /data/data/<pkg>/shared_prefs/<f> /data/data/<pkg>/shared_prefs/<f>.bak20261211'
# f = com.supercell.id.scid_plugin.ScidPlugin.xml, com.supercell.id.util.SharedDataStorage.xml,
#     scid_whitelist.xml, lastUserId.xml, CS_COMMON_VALUES.xml, KEYSTORE_SETTING.xml,
#     token_info_file.xml, storage.xml, device_info_file.xml
```

- 整份备份在 `/sdcard/coc_backup_20261211/state/`（shared_prefs + databases + files + save，6 MB）。
- 效果：启动后出现 **「用户与隐私相关协议指引」同意/不同意**（截图 `docs/probe/20261211/consent_again_20261211.png`），
  死前的最后一条日志从 `SupercellId: handleMessage: acquireGuestAccountResult` 变成
  `SupercellId: handleMessage: setRemoteConfig`，寿命从 11.2 s 变成 12.6~15.2 s（抖动）。
- **但是**：连续 7 帧截图逐字节相同（t=3.2 s 到 9.5 s），代点「同意」（795,870）之后画面没变，
  11 s 就死。⇒ 对话框还没点完就被打死，登录页/QQ 授权那几步**没走到**。
- 顺带把外部资源包也换掉了（见 §2），游戏立刻开始重下（一轮 +10 MB 到 `update/`）。

---

## 1. 本轮新增的工具（都跑过）

| 工具 | 干什么 | 验证 |
| --- | --- | --- |
| `tools/dl_loop.py` | 下载循环：每轮记寿命 + 两个 du，涨就继续、连续 5 轮不涨且短命就停，活过 25 s 立刻停 | 跑了 10 轮（表在 §0.1） |
| `tools/cap_round.py` | **先挂抓包再拉起**的一轮（截图带 ms 时间戳 + `shots_index.jsonl` 里记 wall clock） | 26 轮里跑过 2 次；截图会跟抓包抢带宽，需要配合 |
| `tools/village_run.py` | 进村采集：整段 0.5 s 一帧 + 抓包 + 可带「t 秒时点/按键」的动作计划 | 同上 |
| `tools/crash_maps.py` | 不挂 frida：活着时每 0.4 s 抄一次 `/proc/<pid>/maps`（留最后一份），死后读 dmesg 反解 pc | 跑通，**但这台机的 dmesg 不打 `segfault at` 行**，反解没用上 |
| `tools/tomb_round.py` | frida spawn + 一把**拒装** `sigaction(7/11)` 的脚本，逼 debuggerd 落墓碑 | 跑通：只拦到 2 次 `sig=7`，**SIGSEGV 没走 libc 的 sigaction**，没落墓碑 |
| `tools/hook_sigaction_hold.js` | `hook_sigaction.js` 的 60 s 版（不再 1.2 s 就 detach） | 同上 |
| `tools/hook_signal_rearm.js` | 每 200 ms 重装一次 `Process.setExceptionHandler`，抢最后一个注册位 | 跑通，**没抢到**（见 §0.2） |

另外修了 `tools/catch_signal.py` 两个 bug（都会让结论失真，值得记）：

1. spawn 模式下 `dev.resume()` 之后立刻 `pidof`，看到空就 `break` —— 每次都报 `alive 0.0s`。
   现在要「先见到进程消失才算死」。
2. 新增 `--load-delay`：resume 之后等 N 秒再 load 钩子（要晚于 CrashSight 装 handler）。

还有一条实测：**frida 的 `enumerate_processes()` 在这台机上列不出游戏进程**
（游戏跑着时 6 次枚举里 0 次命中，其他进程都在）。⇒ `cap_sock3.py` 的 **attach 模式不可用**，
只有 `--spawn` 行得通。这一点要写进技能，别再试 attach。

---

## 2. 本轮对设备的改动（全部可回滚）

| 改动 | 前 | 后 | 回滚 |
| --- | --- | --- | --- |
| SDID 相关 9 个 prefs | 原名 | `*.bak20261211` | `mv` 回来即可；整份备份在 `/sdcard/coc_backup_20261211/state/` |
| 外部资源包 | `cache/GameletSDK`（543 MB） | `cache/GameletSDK.bak20261211` | `mv` 回来 |
| `update/` | 80 MB | 90 MB（游戏自己重下的） | — |
| `config.json` / `libg.so` / PM2 / droidvnc | **没动** | — | — |
| `pm clear` | **没做** | — | — |

---

## 3. 下一步（按值钱程度排）

1. **把 SIGSEGV 从 CrashSight 手里抢回来**，这是拿到常态死亡 pc 的唯一路。三条可试：
   (a) 用 `NativeFunction` 自己调 `sigaction(11, ...)` 装一个 frida `NativeCallback`
   作为 handler、带 `SA_SIGINFO|SA_ONSTACK` + `sigaltstack`（栈溢出时普通 handler 会二次崩，
   这也可能正是 CrashSight 排不出 dump 的原因）；
   (b) hook `syscall` 拦 `__NR_rt_sigaction`（134）—— 上面实测 SIGSEGV 不走 libc 的 `sigaction`，
   大概率走的是裸 syscall；
   (c) 断了 CrashSight 的初始化（`app_crashSight/` 改名 / `crashrecord.xml`），让它不装 handler。
2. **进村窗口**：只要有一轮活过 20 s，立刻 `tools/cap_round.py`（`--spawn` 抓包 + 0.5 s 截图）
   —— 现在这套已经能整段对齐 wall clock，不用抢时间。
3. **宝石**：`read_all` 现在 gold/elixir/dark 走 proto、gems 走 mem 且说明来源，先别硬钉。

# 停点：2026-12-10 23:55 北京（t-wwc7）

**一句话：25195 里那四条记录的编码解开了。它不是 LEB128 —— 每段之间只移 6 位、最低位在流里
存了两次。但那四条属于静态容量表；真正的当前资源在紧跟着的第二张表（明文 71551 起），
金币/圣水/暗黑 = 559229 / 2041326 / 93003，和截图逐位相等，两次抓包也逐位相同。
设备侧这轮被 `pm clear` 打断过一次：它连 `/sdcard/Android/data` 一起清（594 MB 资源包），
这才是「清一次只能换一次进村」的真正机制。**

---

## 0. 本轮最硬的结论

### 0.1 25195 资源编码（详见 `docs/protocol.md` §10.5，工具 `tools/decode_res.py`）

```
g0=b0&0x7f, g1=b1&0x7f, ...
value = g0 + (g1<<6) + (g2<<13) + (g3<<20) + ...
      = (LEB128 累加值 + g0) // 2          # 等价写法
```

- **当前资源表在明文 71551**（capV3 是 71544，差 7 字节）：`[BE32 22]` + 22 条
  `[BE32 id][变长值]`。`3000001=559229 金币`、`3000002=2041326 圣水`、`3000003=93003 暗黑`。
- 用户交接里点名的那四条（明文 71405 起、`00 00 00 14` 之后那张，20 条）是**静态容量表**：
  13,000,000 / 11,000,000 / 200,000 / 3,960,000 / 1,600,000 / 6,000,000 / 1,800,000 …
  全是圆数，两份抓包逐位相同 ⇒ **不是当前资源**（§10.4 里「名字 +753/+786/+850 像资源
  但是静态」的三个数就在这里）。
- 三条证据逐位相等：我自己 OCR 的截图（559229/2041326/93003/349）、capV2（23:20）、
  capV3（23:29）。**已收取的资源不随时间变**，所以 23:15 的图和 23:20 的包本来就该一模一样
  —— 之前「差 6%」不是基准不同，是解码错了。

### 0.2 `pm clear` 会连外部资源包一起清掉 —— 「一次清换一次进村」的真机制

| 时间 | 动作 | `/data/data` | `/sdcard/Android/data` |
| --- | --- | --- | --- |
| 23:37（清前） | — | 228 MB / 431 文件 | **594 MB**（含 GameletSDK） |
| 23:40 | `pm clear` | **0** | **12 KB**（连带清空） |
| 23:43 | 三次启动后 | 3 MB（只写了 1.7 MB update/） | 12 KB |

⇒ 23:15 那次能进村，是因为 23:10 那次**活了 56 s，把 78 MB 资源解进了 `update/`**
（文件 mtime 集中在 23:14，216 个文件、78 MB，全部在 `update/` 下）。
资源包一旦被清，进程活不过 8~15 秒就崩，**没机会下完 594 MB，于是下一次启动还是起不来**。
这不是「磁盘里被写了毒」，是**资源被删了**。

- 23:14 那次写入清单（`work/dd_files_now.txt` 按 mtime 分桶）：`update/` 216 个（78 MB）、
  `app_tbs_64`/`app_x5webview` 一批 SDK 缓存、`files/ano_tmp/p_i7.dat`（562 KB，23:21）。
  **`update/` 之外没有任何值得怀疑的「进村就写坏」的文件** —— 这条线索到此为止。
- 清前的整份 `/data/data` 已留档：`/sdcard/coc_backup_20261210/dd_degraded/`（228 MB，431 文件，
  抽查 md5 一致）。**还原方法见 0.3。**

### 0.3 还原备份有一个坑（已解决）

```
su -c 'cp -a /sdcard/coc_backup_20261210/dd_degraded/<pkg>/. /data/data/<pkg>/'
su -c 'chown -R u0_a213:u0_a213 /data/data/<pkg>; restorecon -R /data/data/<pkg>'
su -c 'rm -rf /data/data/<pkg>/{code_cache,app_dex,app_tbs,app_tbs_64,app_midasodex,app_midaslib_*} /data/data/<pkg>/cache/*'
```

- 只做前两行 → 启动 **1.51 s 就 SIGSEGV（SEGV_MAPERR）**，主线程，`libc: Fatal signal 11`。
- 加上第三行（删掉还原回来的编译缓存）→ **12.07 s，SIGBUS(7)**，回到「没资源时的正常死法」。
  ⇒ 备份里的 `code_cache`/`app_dex`/`app_tbs*` 不能跨会话还原，**必须先删**。
- 现在设备上就是「还原 + 清过编译缓存」的状态。**交回时实测**：`/data/data` 84 MB
  （`update/` 75 MB）、`/sdcard/Android/data` 229 MB（`cache/` 223 MB —— 还原之后那次启动
  把 `update/` 里的资源又复制/解到了外部 cache，比清空后的 12 KB 强，但还不足以进村）。

### 0.4 今晚的寿命表（每次都是 `tools/run_inst.py` 同一次启动里连采帧 + maps）

| 会话 | 状态 | 活了 | 信号 | 最后画面 |
| --- | --- | --- | --- | --- |
| s0 23:38 | 清前（228 MB，资源在） | 15.6 s | 11 SIGSEGV | Supercell 闪屏（f_009.4） |
| clr1 23:41 | `pm clear` 后第 1 次（frida spawn） | ~8.2 s | — | 隐私协议页 |
| clr1b 23:41:52 | 清后第 2 次（点「同意」） | 11.0 s | **7 SIGBUS** | 点同意后 1 s 死 |
| dl1 23:43 | 清后第 3 次 | 12.4 s | 7 SIGBUS | — |
| restored 23:46 | 还原备份（没删编译缓存） | 1.5 s | 11 SEGV_MAPERR | — |
| restored2 23:47 | 还原 + 删编译缓存 | 12.1 s | 7 SIGBUS | — |

⇒ 「9 秒必死」的准确说法是 **8~15 秒必死，信号 7/11 都出现过**；
**SIGBUS(7) 只在「资源包不在」时出现**（mmap 到不存在的资源文件，教科书式 SIGBUS），
有资源时是 SIGSEGV(11)。这条把两个现象分开了。

### 0.4.1 崩在「正在载入」画面上（不是闪屏、不是协议页）

还原 + 删编译缓存之后又连开 3 次（`retry1/2/3`，间隔不等）：**12.4 / 11.2 / 11.4 秒**，
最后两帧 OCR 分别是
`《健康游戏忠告》 SUP ERC ELL …`（闪屏）和
`部落冲突 正在载入 在天鹰火炮的炮弹将要掉落的目标地点会出现一个瞄准标记。`
⇒ **死在载入村庄的那一段**，不是在启动器/协议页。配合「SIGBUS(7) 只在资源包不在时出现」，
最像是 mmap 到**没下完/被截断的资源包**（文件存在、长度不够 ⇒ 教科书式 SIGBUS）。
23:10 那次能活 56 s，是因为那时 `/data/data` 和 `/sdcard` 都是**全空的**
（协议页 → 登录 → 下载阶段，还没进入 mmap 资源的「载入」阶段）；
现在 `update/` 里有半套资源，一启动就直接进「载入」→ 11 秒崩。
**所以「清一次换一次进村」不是规律，是「完全空的时候能拖到下载阶段」的副作用。**

### 0.5 maps 反解：那三个旧 tombstone 的 pc 现在解不出来

`s0`（23:38，同一次开机）的 maps 里 `0x799a2d784c` 落在
`7800494000-7a00000000 ---p [anon:partition_alloc]` —— 是 **partition_alloc 的保留区（无权限）**，
不是代码段。而 `docs/crash.md` 里那三份 tombstone 是 **21:43~22:06、上一次开机** 抓的
（设备 23:04 重启过），**ASLR 布局不同，pc 不能跨开机复用**。
⇒ 要定崩点必须拿到**同一次开机、同一次会话**的 maps + tombstone；本轮 6 次启动
**一次新 tombstone 都没落**（`app_crashSight/` 空，`/data/tombstones/` 最新还是 23:14 那份 ping6 的）。
`tools/run_inst.py` 已经把「帧 + maps 每 2 s 一份 + logcat + 新 tombstone」绑在一次启动里，
下次只要有一份 tombstone 落盘就能当场解。

### 0.6 下一步（按值钱程度排）

1. **先让游戏能活过一次「资源下载/解包」**：现在设备是「还原 + 删编译缓存」，592 MB 外部资源包已经
   被清掉了、找不回来。可行的两条路：(a) 留着它反复启动，等某一次活够时间自己解包完
   （23:10 那次 56 s 解了 78 MB）；(b) 只还原 `/data/data/<pkg>/update/`（备份里有）。
   在活下来的那一次里**立刻**跑 `tools/run_inst.py --span ... --attach` 拿 25195 明文。
2. **资源字段可以直接接进后端了**：`tools/decode_res.py` 的 `vint()` +
   `find_tables()` 就是解析器，`read_res_25195(plain)` 一类函数照它写；
   `coc_backend_proto` 里资源那一格可以从「回退 mem」改成真读协议。
   **定位别写死偏移**：找 `[BE32 n][id 单调递增的 3000xxx 段]`，取 3000001/2/3 那三条；
   capV2 在 71551、capV3 在 71544（差 7 字节），以后还会漂。
3. **崩点**：等哪次落了 tombstone，用同一次会话的 `maps_*.txt.gz` 直接反解（`run_inst.py` 已经存好）。
4. 4000xxx 那三张表（71684 / 71793 / 74708）：小整数（持有量）、1~10 的等级、
   `n<<16` 的 16.16 定点数（坐标/尺寸）—— 建筑等级和位置从这里入手，比内存后端稳。

---

## 上一停点：2026-12-10 23:25 北京（t-62tv）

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
---

## 附：本轮末尾那次「syscall 层拒装 sigaction」实验没结论（诚实记录）

`tools/hook_sigaction_syscall.js` 把 libc 的 `syscall` 也 hook 了，拦 `__NR_rt_sigaction=134`
对 7/11 的注册。用 `tools/tomb_round.py --js hook_sigaction_syscall.js` 跑：

- 只看到两个 hook 装上了（`sigaction @ 0x7d0b10bc68`、`syscall @ 0x7d0b0fb510`），
  **一条 veto 日志都没有** ⇒ 常态死亡的那次注册连 `syscall` 导出都没走。
- 更糟：这一轮 spawn 出去的进程**根本没 resume 起来**——跑完 30 s 后 `pidof` 才看到 pid，
  `top` 显示 `TIME+ 0:00.00`、`%CPU 0.0`、镜像 72 MB，屏幕上是上一轮的残留帧
  （所有 screencap 逐字节相同，又是 2008649 B）。⇒ **`js.load()` 之后 `dev.resume()` 被这套
  syscall hook 拖住/阻塞了**，不是「游戏活了」。别再把这个当成「活过 25 s」。

⇒ 下一轮要么把 syscall hook 收窄（只在 `args[0]==134` 时才进 JS，现在已经是了，但
hooking `syscall` 本身代价就高），要么换成别的方式抢 SIGSEGV。设备已 `am force-stop` 收尾。

---

## t-rryi 追加：抢 SIGSEGV 处理器这条试过了，不行（2026-12-11 01:30）

想绕开 CrashSight、让 frida 接住载入期那次崩溃，做了两个探针（都在 `tools/`）：

| 探针 | 结论 |
| --- | --- |
| `tools/probe_sigaction_who.js` | **没有任何人通过 libc 的 `sigaction` 装 SIGSEGV(11) 的处理器**。能看到的是：t=2.53 s 一个线程给 3/4/5/6/7/8/16 装 handler（`0x7c18000004`），t=5.39 s 又换成 `0x7c08000804`；SIGPIPE(13) 被 1193 次设成 SIG_IGN。⇒ CrashSight 的 SIGSEGV 处理器是**裸 `rt_sigaction`** 装的，libc 层拦不到 |
| `tools/hook_w_takeover.js` | 每 1.5 s 重新 `Process.setExceptionHandler` 把处理器抢回来（后装者赢）。抢到了：t=5.43 s 接住 14 次 `access-violation`，但**跳过故障指令会破坏 ART 的隐式空检查**（`libart.so+0x53a754`、`boot-framework.oat+0x8ddd44`，addr=0x0/0x8/0x10），之后 **9.8 s 起进程彻底静默**（60 s 窗口里再没有任何 W、没有异常、没有网络） |

⇒ **放弃这条路。** 载入期那次死不是「信号被谁吞了」那么简单，跳过指令只会把 ART 状态搞坏。
下一轮要么等 t-ap85 把崩溃治了，要么换机器/换版本复现一次能进村的会话。

另外记一笔：`tools/probe_crash_locate.js` 显示 t=5.4 s 那批空指针**是正常的 NPE 路径**
（全在 `boot-framework.oat`/`libart.so`），不是崩溃点，别再把它当证据。
