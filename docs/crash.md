# 崩溃取证：游戏活不过载入（2026-12-10 21:50 北京，实测）

## 0. 一句话

**前面五个任务认定的「SIGBUS」不是真因，「内存/swap/分区不够」那条线整个是错的。**
真因写在游戏自己的 CrashSight 目录里，不在系统的 `/data/tombstones`。

---

## 1. tombstone 在哪（前几轮找错了地方）

```
/data/data/com.tencent.tmgp.supercell.clashofclans/app_crashSight/
    tomb_1796910222466.txt        CrashSight 的 tombstone（1338 B）
    reg_record.txt                同一份的寄存器副本（864 B）
    cs_bin_record.bin             上报记录：NATIVE_RQD_REPORT / rqd_rv 1.0 /
                                  appVersion 19.100.1.191000001 / userId / appPackage
    sys_log_*.txt  jni_log_*.txt  都是 0 字节
    mmkvlite_log_app_state.mmkv
```

系统那边：

- `/data/tombstones/` **不是空的**，有 `tombstone_00..09`（20:30~20:31），但
  `name: frida-android-h >>> /data/local/tmp/frida-server`，**全是 frida-server 自己崩的**，
  跟游戏无关。前面几轮从这里得出「没有崩溃记录」是找错了目录。
- `dumpsys dropbox` 里只有一条 `data_app_native_crash`（16:17:19，pid 17662，
  `signal 11 SIGSEGV / SEGV_MAPERR / fault addr 0x6f00000000`），是**更早的一次**，
  而且它的 x0~x28 和 20:31 那条 `system_app_native_crash`（com.android.settings）
  **逐寄存器相同**（连 `x7 = 0x306c655f72646970` 都一样）⇒ 这条 dropbox 记录本身可疑，
  别拿它当证据。

---

## 2. 21:43 那份 tombstone 的内容（逐字抄）

```
CrashSight NDK 4.3.3(998)
Build fingerprint: samsung/dreamqltezc/dreamqltechn:9/PPR1.180610.011/G9500ZCS6DUD1
Revision: 12    ABI: arm64
time: 2026-12-10 21:43:42
pid: 20685, tid: 21034, name: ThreadPoolSingl  >>> com.tencent.tmgp.supercell.clashofclans <<<
signal: 11 (SIGSEGV), code: 2 (SEGV_ACCERR) fault addr: 0x7950e13390
si_errno:0, si_errnoMsg:Success, sending pid:0, sending uid:0
    r6: 0x00000000d53bd040  r7: 0x306c655f72646970  r8: 0x0000007950e13390
    r9: 0x0000007950e13398  r10: 0x0000007950e11390
    sp: 0x0000007950e167e0  pc: 0x000000799a2d784c   pstate: 0x20000000
```

`cs_bin_record.bin` 里的 `launchTime = 1796910218336`（21:43:38.336），
tombstone 文件名里的 `1796910222466`（21:43:42.466）⇒ **这一次是启动后 4.13 秒就崩的**。

### 怎么读

| 证据 | 结论 |
| --- | --- |
| `signal 11 (SIGSEGV)`、`code 2 (SEGV_ACCERR)` | **访问权限错**，不是缺页（SEGV_MAPERR 才是没映射）。写一个已映射但只读/越界的页 |
| 线程名 `ThreadPoolSingl`（截断自 `ThreadPoolSingle…`） | 崩在**线程池工作线程**，不是主线程、不是渲染线程 |
| `r7 = 0x306c655f72646970` | 小端 ASCII = `pidr_el0`，ARM64 的系统寄存器名。这个字符串出现在寄存器里 ⇒ 崩在一段**解析/执行 ARM64 指令**的代码附近（UE4 的 JIT/反射/脚本，或 CrashSight 自己的符号化） |
| `r8 == fault addr`，`r9 = r8+8`，`r10 = r8 - 0x2000` | 正在按 `r8` 这块地址逐 8 字节走，`r10` 像是它的下界 |
| `sp = 0x7950e167e0`，`fault = 0x7950e13390` | fault 在 **sp 下方 0x3450 = 13392 字节**，同一块栈区里 |

⇒ **一条线程池工作线程把栈写爆了、踩到栈底的 guard page。**
不是「内存不够分配不出页」（那会是 SEGV_MAPERR 或者 OOM kill），
也不是 `/data` 分区满（那是 mmap 文件映射失败，同样是 MAPERR）。

---

## 3. 但：常见的死法**没有** tombstone（这条是新测出来的）

自己跑 `tools/probe_life.py` 做对照，两次裸启动（不带 frida）：

| tag | 活了多久 | logcat 里的死因 | CrashSight 有没有留 tombstone |
| --- | --- | --- | --- |
| `base1` | **11.3 s** | `Zygote: Process 22534 exited due to signal (7)` | **没有**（目录里还是 21:43 那一份） |
| `base2` | **6.9 s** | `Zygote: Process 23098 exited due to signal (7)`<br>`ActivityManager: … (pid 23098) has died: fore TOP` | **没有** |

两次都只多了 `jni_log_<新时间戳>.txt` / `sys_log_<新时间戳>.txt`（0 字节），
**tombstone 一个新文件都没有**。

⇒ 修正一条前面写错的结论：

> 「Zygote 那句 signal (7) 就是崩溃信号」——**只对了一半**。
> 系统看到的确实是 SIGBUS(7)，但 CrashSight 的 handler **一次都没为这些死亡写出 tombstone**。
> 21:43 那份 SIGSEGV 是**另一次、更少见的事件**（而且只发生在启动后 4.13 s，比常态死亡更早）。

所以现在的证据状态是：

- **有 tombstone 的那一次**：SIGSEGV / SEGV_ACCERR / `ThreadPoolSingl` / 栈溢出形状 / t=4.13 s。
- **常态死亡**：SIGBUS(7)，无 tombstone，t=6.9~11.3 s，**样本只有 2 个、方差很大**。
- 两条是不是同一条崩路，**还没证**。要证就得让 CrashSight 在常态死亡时也留下文件
  （或者用 `debuggerd -b <pid>` / `logcat -b crash` 去抓）。

### 已排除的方向（都实测过，别重走）

- **内存不缺**：MemTotal 3.4 GB、MemAvailable 1.6 GB、MemFree 550 MB。
- **swap 是有的**：`top` 里 `Swap: 2097148k total`。
  `/proc/swaps` 空 + `getprop | grep zram` 无输出 **不能**推出「这台机没开 zram」——
  三星 RAM Plus 不往 `/proc/swaps` 里写。
- **CPU 不缺**：`top` 765% idle。`load average 8.7` 是假象，D 状态的全是内核线程
  （`kworker` / `mdss_dsi_event` / `tee_irq_bh` / `mdss_fb0`），用户态没有一个卡住的。
- **`/data` 分区不满**：54 GB 总量、用了 14 GB、26%，剩 40 GB ⇒ mmap 分配不出页也排除了。
- **apk 没更新**：`base.apk` 972 MB，装于 11-21，不是 split apks。
- **重启无效**：18:42 和 21:28 各重启一次，之后照样死。清后台、清 frida、换启动方式都试过。
- `update/` 里没有 `.tmp` / `.part` / 零字节文件。

### 死亡时刻游戏在干什么（logcat 实测，base1）

```
21:50:11.648 AndroidFlutterBridgeImpl: Message buffer: ptr=…, size=1301
21:50:11.648 SupercellId: handleMessage: sign
21:50:12.301 AndroidFlutterBridgeImpl: Message buffer: ptr=…, size=38
21:50:12.301 SupercellId: handleMessage: acquireGuestAccountResult
21:50:12.641 InputDispatcher: channel '…GameAppTencent…' Consumer closed input channel
```

**死在 `SupercellId.acquireGuestAccountResult` 刚回来之后 0.34 秒。**
base2 死前最后一条是 `SupercellSocial: handleMessage: setPrivacyMode / setSocialProfile`。
⇒ 死亡点跟 **Supercell ID / Flutter bridge 的账号握手**在时间上贴得很紧，
这是一条前面几轮完全没看过的线索（下一步从这里查）。

---

## 4. 复现工具

`tools/probe_life.py`：force-stop → 唤醒解锁 → 拉起 → 每 0.35 s 查 pidof、每 1.2 s 抓一帧，
死了就停，最后落 `meta.json` + `logcat.txt`。**分类离线做**（OCR 贴着启动跑会拖慢启动本身）。

```sh
python3 tools/probe_life.py --tag base1 --dur 80              # 裸启动基线
python3 tools/probe_life.py --tag frida1 --frida              # 挂 frida 的对照
python3 tools/probe_life.py --tag warm1 --prewarm             # 先预热 page cache
```

注意 `am` / `wm` / `monkey` 走普通 `adb shell`，**不要套 `su -c`**（su 域里报
`Failed transaction` 但返回码 0，force-stop 会静默失效）。