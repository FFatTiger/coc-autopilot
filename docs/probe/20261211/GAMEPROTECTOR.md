# 为什么所有调试手段都失效：游戏跑在腾讯反外挂的 ptrace 之下

2026-12-11 01:20 用内核 ftrace 抓到（`signal_generate` + `sched_process_exit`），
原始抓取见同目录 `ftrace_signal_0120.txt`（38664 行）。

## 怎么抓的

perfetto 这台的版本没有 `--txt`，产物是 protobuf 解不开。**直接用 ftrace 的文本接口就行**：

```sh
T=/sys/kernel/debug/tracing
su -c "cd $T && echo 0 > tracing_on; echo > trace; \
       echo 1 > events/signal/signal_generate/enable; \
       echo 1 > events/sched/sched_process_exit/enable; \
       echo 1 > tracing_on"
# 拉起游戏、等它死，然后
su -c "cd $T && echo 0 > tracing_on; cat trace"
```

## 抓到了什么

一次 11 秒的启动（游戏 pid 6033）里，信号事件按时间排：

| 时刻(相对) | 事件 |
| --- | --- |
| t≈0.0 s | `signal_generate: sig=11 ... comm=ll.clashofclans pid=6033` ×2 —— 启动早期的 SIGSEGV，被自己处理掉了 |
| t≈0.5 s | **`GameProtector3-6118` 逐个线程发 `sig=19`（SIGSTOP）**：主线程、Jit thread pool、Signal Catcher、ReferenceQueueD、FinalizerDaemon、HeapTaskDaemon、Binder 线程、`ent.File.Trace`、`RenderThread`、`flutter-worker`……**每个线程都发了一遍** |
| 之后 | 每有一个线程被停住，就有一条 `sig=17`(SIGCHLD) 回到 `GameProtector3`（pid 6118）——**这是 ptrace 的典型特征**：tracer 收到 tracee 停止的通知 |
| t≈10.85 s | `sched_process_exit: comm=ll.clashofclans pid=6033` —— 主线程退组 |
| t≈10.96 s | `GameProtector3-6118 → sig=9 (SIGKILL) → pid=6033`，`res=0`（目标已经死了，杀了个空） |

**关键：整段里没有任何一条 SIGBUS/SIGSEGV/SIGABRT 打在 6033 上。** 它是被「退组」带走的，
而它当时正被 `GameProtector3` 用 ptrace 攥着。

## 结论（这条解释了之前一连串「为什么都失败」）

`GameProtector3` 是腾讯游戏的反外挂模块，**它用 ptrace 把游戏进程的每个线程都接管了**。

于是：

- **frida 抢不到信号** —— ptrace 级 tracer 比进程内的信号处理器更靠里，`Process.setExceptionHandler`、
  改写 `sigaction`、重装 handler 全都收不到，因为这些都在 tracee 里面，而 tracer 在外面。
- **CrashSight 写不出 tombstone** —— 同理，崩溃信号先被 tracer 看到。
- **`debuggerd -b` 报 `already traced by ...`** —— 不是我们抢，是**它**抢。
- **`/data/tombstones` 一直空** —— 系统 debuggerd 根本没机会介入。
- **Zygote 那句 `signal (7)` 是别的运行里的死法**，不是每次都是它；这一轮就是干净退组。

## 对后续的影响

1. **不要再指望在进程内做任何信号层的事**（frida / CrashSight / sigaction）。方向本身是错的。
2. 要让游戏活下来，得先让 `GameProtector` 不认为环境异常。Magisk 18.1 只有 `magiskhide`
   （`magisk --sqlite "SELECT * FROM settings"` → `magiskhide|value=1`），
   `hidelist` 里只有 `com.google.android.gms/.droidguard.DroidGuardService`，**游戏和 QQ 都不在**。
   试着 `INSERT INTO hidelist` 加进去，**没生效**（SELECT 后还是只有那条 gms）——这条没跑通，待查。
3. 真正能往下走的方向只有两个：
   - **把 root（或 Magisk）藏干净**，让 GameProtector 判定环境正常；
   - **或者在没有 root 的机器上跑**（但那样 frida 也用不了，协议抓包同样没法做）。
   两条都有代价，得用户拍。

## 2026-12-11 01:15~01:40 又试了一圈，全负

| 试的 | 结果 |
| --- | --- |
| **MagiskHide 修好了**（`--disable` 再 `--enable` 让它重读 DB，`--ls` 里游戏和 QQ 都在了） | **照样 4~6 s 死**。从游戏进程内部验证过隐藏确实生效：`/proc/<pid>/mounts` 里 magisk 0 条、`maps` 里 magisk/frida 0 条、`/system/bin/su` 不可见 ⇒ **root 可见性不是死因** |
| 分辨率降到 1280x720（`wm size`，注意不能套 `su -c`，会报 `Failed transaction`） | 4 s，更快 |
| 禁用三星 GOS / `com.enhance.gameservice`（已恢复） | 4 s |
| 断开 adb 后再启动 | 无法判定（`nohup` 那条 monkey 可能压根没跑） |
| frida 从 spawn 就 attach 并保持（抢在 GameProtector 前面当 tracer） | 6.5 s |
| 建第二个用户跑（`pm create-user`） | **三星禁止**，`Error: couldn't create User.` |

## 另一条：第一轮失败时的截图不是游戏

`history/20261210_050001/fail.jpg` 打开是**三星相机 App**（动态萌拍/照片/视频/延时拍摄）。
那轮的 `village_timeout` 不是游戏崩了，是**当时手机被人用着**。所以「12-10 18:00 开始坏」这个断点要打问号，
真正的最后成功仍是 `20261209_230002`（北京 12-10 12:00）。

## 新抓到的一份 tombstone

`app_crashSight/tomb_1796918745521.txt`（12-11 00:05:45，34796 字节，比之前那几份全）：
`signal 11 SIGSEGV / code 2 SEGV_ACCERR / fault addr 0x7c4009dfd0`，线程 `ThreadPoolSingl`，
`r7 = 0x7f7f7f7f7f7f7f7f`（INT64_MAX 形态的哨兵值），`r8 == fault addr`。
**这份里没有 backtrace 段和 maps 段**，只有寄存器 + 寄存器邻域内存，没解出有用字符串。
