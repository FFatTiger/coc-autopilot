# 崩溃取证 2 —— NULL 解引用，钉到指令级（t-kc1x，2026-12-11/12）

接手 `docs/crash.md`。crash.md 里那批 tombstone 是 **ThreadPoolSingl 线程**上的 `SEGV_ACCERR`（栈/权限那一类），
本文这条是 **Mainloop 线程**上的 `SEGV_MAPERR`，两者不是同一个崩，别混。
结论先行：**崩点是一次没判空的 NULL 解引用，偏移 0xac4；根因是「某个子系统还没起来，取它的指针拿到 NULL 就用了」。**
不是内存不够，不是资源没下完，也不是建筑池没遍历到。

工具链：libg.so 无 java，全程 capstone 5.0.9 + 手写 ELF/eh_frame 解析；
`.eh_frame` 直接走 CIE/FDE（offset `0x563618`，size `0x3d9514`，2 个 CIE，`fde_enc=0x1b`），
落在 `.text`（`0x93cb30 ≤ pc < 0x2054810`）的 FDE 共 **92,696** 条，中位函数长 **72 字节**。
8 个帧的 PC 全部 `ok=True` 命中某条 FDE，函数边界按这张表定。

---

## 0. 一句话

```
Mainloop 线程，一次逐对象 update 的虚调用链走到最深一层，
调了一个「取全局状态块」的访问器 0x15ef418，它返回 NULL；
调用方没判空，直接 ldr w24, [x0, #0xac4]，fault addr = 0 + 0xac4 = 0xac4。
```

---

## 1. 崩点（硬事实）

来源：logcat 的 `DEBUG` 段（tombstone 里没有 backtrace），pid 19492 / tid 19562，线程名 **Mainloop**。

```
signal 11 (SIGSEGV), code 1 (SEGV_MAPERR), fault addr 0xac4
x0 = 0x0
```

| 帧 | PC（libg.so） | 函数范围 | 大小 |
|---|---|---|---|
| #00 | `0x1253374` | `[0x1253294, 0x125371c)` | 0x488 |
| #01 | `0x1262fb4` | `[0x1262e00, 0x1262fdc)` | 0x1dc |
| #02 | `0x1256580` | `[0x125653c, 0x12565f0)` | 0xb4 |
| #03 | `0x1259620` | `[0x1259434, 0x1259734)` | 0x300 |
| #04 | `0x942834` | `[0x942394, 0x942970)` | 0x5dc |
| #05 | `0x1b64b34` | `[0x1b64a10, 0x1b64e34)` | 0x424 |
| #06 | `0x1b63d64` | `[0x1b635dc, 0x1b6405c)` | 0xa80 |
| #07 | `0x1b66f30` | `[0x1b66ef4, 0x1b66f68)` | 0x74 |
| #08/#09 | libc | `__pthread_start` / `__start_thread` | — |

**file offset == vaddr 对 `.text` 成立**，已用三个点验证：`0x15ef418`、`0x1253294`、`0x942394`。

### frame #00 的尾部（崩在这里）

```
0x1253350  mov  w1, #1
0x1253354  ldr  x8, [x8, #0x408]
0x1253358  ldr  x0, [x8]
0x125335c  ldr  x8, [x0]
0x1253360  ldr  x8, [x8, #0x80]
0x1253364  blr  x8                              ; 虚调用
0x1253368  cmp  w0, #1, lsl #12                 ; 与 0x1000 比
0x125336c  b.lt #0x1253398                      ; < 0x1000 走另一条
0x1253370  bl   #0x15ef418                      ; ← 取一个对象，返回 0
0x1253374  ldr  w24, [x0, #0xac4]               ; ← 崩。x0=0，0xac4=2756
0x1253378  mov  w22, #0x800
```

frame #00 前半段的性质（`strx.py` 解析 adrp+add 得到）：
`"JP"`（`0x3c1965`）、`"KR"`（`0x3ace9e`）两个串比较（`bl #0x1b5483c`），
以及 `font/CCBackBeat-Light_5.ttf`、`font/Supercell-Magic_5.ttf`、`font/ClashRoyaleZH-Regular.ttf`、
`FALLBACK_JAPANESE_FONT` / `FALLBACK_KOREAN_FONT` / `FALLBACK_ARABIC_FONT`、`button_green`、`glow`、`TextValue`、
`D_PROSPECTOR_GP_AD_TITLE`、`CITY_TOOLTIP`、`IN_RECALL`、`CE_ROLE_LEADER`。
**⇒ 这个函数在按语言/地区（JP/KR/AR fallback）挑字体和文案表。**

---

## 2. `0x15ef418` 是什么

- **28 字节的叶子函数**（FDE `[0x15ef418, 0x15ef434)`，`isStart=True`）。
- **静态 `bl` 调用点约 600 个**（全 `.text` 扫 `0x94000000`/`0x14000000` 打到的目标统计），
  是这份 so 里最热的访问器之一。样例：`0x94216c`、`0x942174`、`0x942520`、`0x942c3c`、`0x9547ac`、
  `0x97c6a0`、`0x99826c`、`0xa3934c`、`0xae34ec`、`0xb57b30`、`0xb5b1b4` …
- **不在任何 vtable 里**（`.rela.dyn` 里没有 addend == `0x15ef418`），所以不是虚函数，是普通 getter。
- **调用方的固定形态**：`bl #0x15ef418` 之后立刻用固定偏移读字段。统计「bl 的下一条指令」，
  头部是 18×`mov x20,x0`、13×`mov x1,x19`、10×`ldrb w8,[x0,#0xa61]`、10×`mov x19,x0`、
  9×`ldrb w8,[x0,#0x3a8]`、8×`bl #0x15d636c`、8×`mov x21,x0`。
  出现过的偏移：`0x305`（另一处 `bl #0x15ef3fc`）、`0x378`、`0x398`、`0x3a8`、`0x3d6`、`0x487`、
  `0x6c9`、`0xa44`、`0xa61`、`0xac4`。
- **邻居 `0x15ef3fc`** 也是同形态（frame #02 里 `bl #0x15ef3fc; ldrb w8,[x0,#0x305]`）。
  两个 28 字节的函数紧挨着，偏移表一模一样。

**推断（写明是推断）**：`0x15ef418` = **「拿引擎那块固定布局的大状态块的指针」**，
块没建出来时返回 NULL。偏移 0xac4/0xa44 是块里的字，0x305/0x378/0x3a8/… 是块里的字节标志。
frame #00 假定它一定非空 —— 这就是「资源没好就用」的形态。

**没能钉死的地方（如实说）**：capstone 5.0.9 解不动它的函数体 ——
`0x15ef418` 只解出 `subs x1, x21, x18, lsr #16`，`+4` 处字 `0xD6BFE6C6` 判 INVALID；
往后 `0x15ef3c4..0x15ef450` 这一片按线性扫读起来像一张重复的表，不像代码。
所以它的语义是**从调用方形态反推的**，不是从反汇编读出来的。要真正钉死，得换反编译器（装 JRE 跑 jadx）
或者在 frida 里把它的返回值 dump 出来看 vtable。

### frida 实测（两次独立运行，各 4 条记录）

`Interceptor.attach(base+0x15ef418)`，看 x0..x4 和返回值：

| # | x0 | x1 | x2 | x3 | x4 | 返回地址 | 返回 |
|---|---|---|---|---|---|---|---|
| 1 | `0x7c826c8220` | `0x7c7f6a6730` | `0x2976` | `0xffffffff94e5409d` | `0x2fec1613000000` | base+`0x942524` | **0** |
| 2 | `0x7c5ec1b080` | `0x7c6017d150` | `0x2976` | 同上 | 同上 | base+`0xbbb52c` | **0** |
| 3 | `0x7c5ec1b280` | `0x20` | `0x2976` | 同上 | 同上 | base+`0xc0c870` | **0** |
| 4 | **`0x4000`** | `0x1` | `0x0` | `0x4b` | `0x7c61359080` | **base+`0x1253374`** | **0** |

第 4 条的返回地址 `0x1253374` **正好是 frame #00 的崩溃 PC** —— 抓到了现场那次调用。
**8/8 次调用全部返回 0**：这个访问器在这次启动里**从来没成功过**。
所以不是「偶发的时序窗口」，是「那个块从头到尾就没建」。

---

## 3. `[x19+0x70]` 是什么 —— 并纠正交接里的一条

frame #01（函数 `[0x1262e00, 0x1262fdc)`）尾部：

```
0x1262f28  adrp x1,#0x3c7000 ; add x1,x1,#0xe47    → "sc/k2_ui.sc"
0x1262f38  bl   #0x1b53eb0
0x1262f3c  ldr  x2, [x19, #0x70]                    ; x19 的成员，当参数传出去
0x1262f48  bl   #0x12ca8ec
0x1262f68  ldr  x0, [x19, #0x70]
0x1262f70  add  x2, sp,#0x18 ; add x3, sp,#8
0x1262f74  ldr  x1, [x1, #0x4c8]
0x1262f7c  bl   #0x12c67f8                          ; 出参：结果写到 [sp+0x10]
0x1262f80  ldr  x20, [sp, #0x10]
0x1262f84  cbz  x20, #0x1262fb0
0x1262f88  add  x1, x20, #8 ; mov x0, #-1
0x1262f8c  bl   #0x2050810
0x1262f90  cbnz x0, #0x1262fb0
0x1262f94  ldr  x8, [x20] ; ldr x8, [x8, #0x10] ; blr x8
0x1262f98  bl   #0x2054890                           ; operator delete
0x1262fb0  ldr  x0, [x19, #0x70]                     ; 同一个成员，再取一次
0x1262fb4  bl   #0x1253294                            ; ← 进 frame #00 的函数
0x1262fb8  ldr  x0, [x19, #0x70]
0x1262fbc  bl   #0x12c6a1c
0x1262fc0  str  w24, [x19, #0x7c]                     ; 写一个 float（前面设过 1.0f）
```

**关键纠正**：交接说「`[x19+0x70]` 是 NULL」。
从反汇编看，**`[x19+0x70]` 是 frame #01 那个对象的子对象指针，被当参数传给 frame #00 的函数**，
而 frame #00 在崩之前**没有解引用过 x0**（只读了全局 `0x225e0c0`、做了 `"JP"`/`"KR"` 串比较）。
真正为 NULL 的是 **`bl #0x15ef418` 的返回值**，不是 `[x19+0x70]`。
（`[x19+0x70]` 自己是不是 NULL，这次崩不出来证明；它在 0x1262fb0 和 0x1262fb8 被连取两次，
说明它是这条路径上反复用的东西。）

### frame #01 的角色

它开头是「只跑一次」守卫（`bl #0x12530a4` + `tbz w0,#0`）然后：
`mov w0,#0xd0; bl #0x20548a0`（分配，vtable `0x205b250`）、
`mov w0,#0xc0; bl #0x20548a0`（分配，vtable `0x205b270`），
把两个子对象存进 `[x20+8]` / `[x20+0x10]`，并写 `[x22+0x60] = 0x3f800000`（1.0f），
清零 0x28/0x2c/0x30/0x50/0x90/0xa0/0xa2/0xb0。

**它也是虚函数**：`0x1262e00` 是 vtable `0x20ff4b8`（21 槽）的 **slot 12**。
frame #02 的 `0x125653c` 是 vtable `0x20fdf18`（18 槽）的 **slot 10**。
frame #04 的 `0x942394` 是 vtable `0x205a498`（44 槽）的 **slot 5**（`0x205a4c0`，全 so 只此一处）。
⇒ **三帧是三个不同类的虚函数**，串成一条链。

---

## 4. 每帧在干什么（全部按反汇编定，不是猜）

| 帧 | 角色 | 依据 |
|---|---|---|
| #00 `0x1253294` | 按语言/地区挑字体文案，末尾取状态块 | `"JP"`/`"KR"` 串比较、3 个 ttf 路径、3 个 FALLBACK_*_FONT |
| #01 `0x1262e00` | 某类的初始化/收尾虚函数（slot 12），持有子对象指针 `[+0x70]` | once 守卫 + 两次 0xd0/0xc0 分配 + 尾部的三连调用 |
| #02 `0x125653c` | **计时器/补间步进**：`this->[0x20]->[0x1c] -= dt`，负数夹到 0 | 入参是 float s0；`fcmp s0, #0.0`；`b.le` 后夹 1.0 |
| #03 `0x1259434` | **逐帧计时**：`this->[0xc0] -= dt`（夹 0），`this->[0xa0] += (double)dt` | 完全同形的 dt 累加；串 `CheckTosOnLoadingScreen` 在此函数内 |
| #04 `0x942394` | **逐对象 update**（vtable slot 5） | 开头读 0x178/0x179/0x17a 三个字节标志 + 闸门 `0x284` |
| #05 `0x1b64a10` | 帧调度：取 `x19->[0x10]` 这个对象，**虚调用它的 slot 5** | `ldr x8,[x0]` / `ldr x8,[x8,#0x28]`（0x28/8=5）/ `blr x8`，带两个 float |
| #06 `0x1b635dc` | Android 原生主循环/帧派发 | 函数内引用 AndroidMain.cpp 的串 |
| #07 `0x1b66ef4` | std::function 调用包装 | 74 字节，`ldr/mov/bl` 形态 |
| #08/#09 | libc 线程入口 | `__pthread_start` / `__start_thread` |

自底向上读：**Android 主循环（#06）→ 派发任务（#05）→ 逐对象 update（#04）→ 计时器（#03）→ 计时器（#02）→ 某类虚函数（#01）→ 字体/文案初始化（#00）→ 崩**。

---

## 5. 三个问题的答复

### Q1 `0x15ef418` 是什么、为什么返回 NULL

见 §2。**它是「取引擎全局状态块」的访问器，不是 getXxx 返回 this，也不是 getInstance 的单例指针；
它返回的那块固定布局大对象在这次启动里一次都没建出来**（8/8 次返回 0）。
frame #00 假定它非空 → 崩。**谁该初始化它**：从 §6 的 logcat 证据看，指向 **SDK/存储层起来之前**的那一段，
不是渲染或资源下载那条线。

### Q2 `[x19+0x70]` 是什么、为什么是 NULL

它是 frame #01 那个对象（vtable `0x20ff4b8` 的类）在偏移 0x70 上的**子对象指针**，
被当参数一路传给 `0x1253294` / `0x12c6a1c`。**崩不是因为它 NULL** —— 见 §3 的纠正。
真正的前置条件是 §2 那个状态块。

### Q3 0x250 那个池是不是建筑池 —— **不是**（这条也纠正交接）

交接说 frame #05 里的 `add x24, x24, #0x250` 是「步长 0x250 = 建筑池 stride」。实际反汇编：

```
0x1b64af8  bl   #0x1b3e4c0
0x1b64afc  adrp x24, #0x2271000
0x1b64b00  add  x24, x24, #0x250        ; ← adrp+add 求一个全局变量的地址 = 0x2271250
0x1b64b04  tbz  w21, #0, #0x1b64b20
0x1b64b08  ldr  x0, [x24]              ; 从那个全局取指针
```

**是 `adrp`+`add` 算地址，不是循环步长**，0x250 这个数值是巧合。
frame #05 里 `0x250` 只出现这一次（grep `f05.txt` 全表命中 1 行）。

再补一条硬证据：内存版建筑池的 vtable 是 `libg+0x214BBD8`（`coc_mem_buildings.py`：STRIDE=0x250，
549 对象 = 392 主页 + 157 夜世界）。我把那张 vtable 整条读出来 —— **74 个连续代码槽，
地址全在 `0xbfcfe0..0x16bfc34`，`0x942394` 不在里面**。
⇒ **frame #04 被更新的对象不是建筑类的对象。这条崩不在「遍历建筑池」的路上。**
所以修复方向不是「等建筑加载完」，是「等 §2 那个状态块建出来」。

### Q4 `"JP"` / `"KR"` / `sc/k2_ui.sc` 说明 frame #00 在做什么

按语言/地区查表 + 挑字体：`"JP"`、`"KR"` 两个 2 字节串经 `bl #0x1b5483c` 做映射查表，
再配 `FALLBACK_JAPANESE_FONT` / `FALLBACK_KOREAN_FONT` / `FALLBACK_ARABIC_FONT` 与三个 ttf 路径。
`sc/k2_ui.sc` 出现在 frame #01（`0x1262f28`），**是 frame #01 的串，不是 frame #00 的** ——
frame #00 里全是字体/文案串，没有场景文件。所以 frame #00 = **字体与文案表的初始化**，
不是「加载 UI 场景」。

---

## 6. 为什么没初始化 —— 启动期的前置条件

同一时段（pid 19492 / tid 19562）logcat 里挤着这些：

```
SharedPreferencesImpl: Attempt to read preferences file .../shared_prefs/scid_whitelist.xml without permission
SharedPreferencesImpl: Attempt to read preferences file .../shared_prefs/msdk_setting.xml without permission
SharedPreferencesImpl: Attempt to read preferences file .../shared_prefs/hotfix.xml without permission
SharedPreferencesImpl: Couldn't rename file .../shared_prefs/xxx.xml to backup file .../xxx.xml.bak
SQLiteOpenHelper: Couldn't open WEGAMEDB2 for writing (will try read-only):
  SQLiteCantOpenDatabaseException: unknown error (code 1806 SQLITE_CANTOPEN_EACCES[1806])
UMSDK JNI_OnLoad for MSDK init
msdk_jni_helper.cpp, SetJavaVM
```

腾讯 MSDK（UMSDK）那一套在起，**存储层（SharedPreferences + WEGAMEDB2）拿不到权限**：
三个 xml `without permission`、备份文件 rename 失败、SQLite `EACCES 1806` 只能只读打开。

**假设（写成假设，没钉死）**：MSDK/存储层没拿到权限 → 某个引擎级状态块（§2 那个）没建 →
主循环走到依赖它的字体/文案初始化时拿到 NULL → 4 秒左右崩。
这条跟前面几轮的结果是一致的：**`pm clear` 没复现、一个字节没下也照死、CrashSight 把信号吞了** ——
说明**跟资源下载无关、跟内存无关**，是**启动期状态/权限**。

---

## 7. 下一步该动哪里（按性价比排）

1. **钉死 `0x15ef418` 的语义**（最值钱，直接回答问题 1）。两条路：
   - 装 JRE 跑 jadx（`apt-cache policy openjdk-17-jre-headless` 有候选），反编译后搜 `0xac4` / `2756`；
   - 或者在 frida 里等它**第一次返回非 0**（如果有），dump `[ret]` 的 vtable 头 8 槽认类。
     这次 8/8 全是 0，说明它压根没成功过 —— 那就要往前找「谁建这个块」，
     办法是 hook frame #01（`0x1262e00`）看它构造时写了什么。
2. **查权限那条线**：`SQLITE_CANTOPEN_EACCES 1806` 和三个 `without permission` 是不是每次都在？
   如果是，试着在 `am start` 之前把 `/data/data/<pkg>/shared_prefs` 的属主/SELinux 标签修一次再启动，
   看崩不崩。**这是本轮唯一可能一改就好的点。**
3. **别再去追建筑池和协议层**：§5 Q3 已经证明这条崩跟建筑池无关，
   `coc_backend_proto.py` 那条线（等 session key 解 20108/25418）是另一件事，别指望它解释这个崩。
4. 保留 `docs/crash.md` 不动，两条崩线分开记。

---

## 8. 复核清单（怎么验的）

- `.text` 的 file offset == vaddr：`0x15ef418`、`0x1253294`、`0x942394` 三点验证。
- 8 帧的函数范围：eh_frame FDE 表（`fdes.pkl`）逐帧 `ok=True`。
- `bl` 目标算术：`0x1253370` 处的字 `0x940e702a` → imm26 `0xe702a` → 目标 `0x15ef418`，手算对过。
- vtable 归属：全部经 `.rela.dyn`（R_AARCH64_RELATIVE，138,155 条）解析，**不是读裸文件字节**
  （`.data.rel.ro` 的裸偏移读出来全是 0，单一 addr→off 的 delta 全局不成立）。
- frida：两次独立 spawn 运行，`0x15ef418` 共 8 次调用全部返回 0；其中一次返回地址 = base+`0x1253374`，
  与 frame #00 的崩溃 PC 完全对上。libg.so 基址每次不同（ASLR）：`0x7c61254000`、`0x7c6194c000` …，
  模块大小 36,343,808 B。
- 工具：`work/w.py <起addr> <止addr>`（capstone）、`work/strx.py`（adrp+add 解串）、
  `work/vt.py`（vtable）、`work/fde.py`/`fde2.py`/`f3.py`（eh_frame）、`work/probe_getter.js`（frida 探针）。
  注意 scratch 目录里别把脚本命名成 `dis.py`（会盖掉标准库 `dis`），现成的是 `diswin.py`。
---

## 9. chown 之后：崩点**挪了**（12月11日 02:35 复测）

Hacker 在 02:2x 执行了 `su -c 'chown -R 10213:10213 /data/data/com.tencent.tmgp.supercell.clashofclans'`
（整棵树 805 个文件原来是 `root:sdcard_rw drwxrwx--x`，游戏 uid `10213`/`u0_a213` 不在 `sdcard_rw` 组里，
只有 other 位的 `--x`）。改前改后各跑 4 轮实测，结果**不是同一个崩了**。

### 9.1 改前 vs 改后（同一台机、同一套脚本、只看数字）

| 指标 | chown 前（pid 19492，02:03） | chown 后（pid 24983/26683，02:34–02:35） |
|---|---|---|
| 裸启动存活 | **4 s**（frida 下 3.6–3.9 s） | **9.5–11.0 s**（run2 10.93、run4 9.49、probe2 10.7、probe3 11.0） |
| 死法 | `Fatal signal 11 (SIGSEGV), code 1 (SEGV_MAPERR), fault addr 0xac4` | `Zygote: Process <pid> exited due to signal (7)` = **SIGBUS** |
| backtrace | logcat `DEBUG` 段有完整 8 帧（本文 §1） | **没有** —— 全文 0 条 `F libc` / `F DEBUG`，`logcat -b crash` 也是空 |
| tombstone | 新增（`/data/tombstones/tombstone_05..09`，02:03–02:04） | **0 个新的**，目录里最新还是 02:23 的 |
| `SQLITE_CANTOPEN_EACCES 1806` | 21 条（02:03–02:23） | **0 条** |
| `shared_prefs … without permission` | 3 条（scid_whitelist / msdk_setting / hotfix） | **0 条** |
| `bl 0x15ef418` 调用次数（frida 计数） | 4 次，**4/4 返回 0**（其中一次返回地址 = base+0x1253374） | 11,182 次，**只有 3 次返回 NULL**（见 §9.2 的纠正） |
| `0x1253294`（frame #00 函数入口）调用次数 | 有（崩在里面） | 2 次，**0 次 NULL** |

### 9.2 结论：`0xac4` 那条是**权限失败的下游产物**，不是独立的根因

chown 后同一条路**还在走**，但基本不返回 NULL 了（11,182 次里 3 次，见下面纠正）。
chown 前它每轮都被调、每次都返回 0、然后 `0x1253294` 没判空就 `[x0,#0xac4]` 挂掉。
NULL 从「每次都」变成「千分之三」—— 说明「状态块拿到 NULL」是 **MSDK/UMSDK 那层文件权限没到位**的下游后果：
`WEGAMEDB2` 打不开（EACCES 1806）→ 三个 `shared_prefs` 读不到 → 引擎级的固定布局状态块建不起来 →
访问器返回 0 → 崩。权限修好，块建起来了，NULL 就不再是常态。

所以 §7 第 2 条（权限那条线，「本轮唯一可能一改就好的点」）**被验证为对的方向**，
但它不是终点：修好之后露出的是**另一个、更靠后的死法**。

**一处纠正（9.1 表）**：原来写「`0x15ef418` 和 `0x1253294` 各 0 次」，那是**探针本身没装上**
—— 那一轮 tick 消息一条都没收到，进程只活了 1.4 s。改成逐偏移计数、并且用 IIFE 捕获循环
变量（`var i` 在闭包里会指向最终值）之后复量，才是上表两行。规则：**「0 次」这种结论要换个
偏移复核一次再写**，否则闭包 bug 和真相长得一模一样。

### 9.3 新崩点还没钉到 —— 卡在哪

新崩点是 SIGBUS(7)，而：

- logcat 里**没有** `F libc` 那行，也没有 `F DEBUG` 的 backtrace 块（0 条）；
- `/data/tombstones/` 没有新文件（最新仍是 02:23），`/data/system/dropbox` 里也没有新的 `data_app_native_crash`；
- `dmesg` 被 wl_android_priv_cmd / ss_platform_log 刷满了，抓不到崩溃现场；
- frida 的 `Process.setExceptionHandler` 在 chown 前的运行里能收到大量 `access-violation`
  （tid 27746，addr `0x731b1598` / `0x731b1d44` / `0x731b1a38`，`memory: "Error"`），
  但进程照活 10.7 s —— 那些是可恢复的探测性访问，**最后那一枪不是它们**；
  chown 后的运行里 `exc=0`，一枪都没收到。
- `/data` 用了 28%（56 GB 里剩 40 GB），**不是磁盘满**导致的 SIGBUS。

⇒ **取新崩点要换工具**，logcat 这条路在 SIGBUS 上是断的。见 §7。

### 9.4 顺带纠正一条：jadx 对这条线没用

§7 原来写「装 JRE 跑 jadx，反编译后搜 `0xac4`」。实测装出来才发现：
**jadx 反编译的是 DEX（Java/Kotlin），而 `0x15ef418` 在 libg.so 里，是 native ARM64**。
jadx 帮不上这个崩。真正该装的是 native 反汇编器。

同时用 GNU 侧交叉验证了 capstone 的老问题：
`sudo apt-get install -y binutils-aarch64-linux-gnu` 装好后
`aarch64-linux-gnu-objdump -d --start-address=0x15ef3f0 --stop-address=0x15ef440 libg.so`
在 `0x15ef41c` 处同样报 `.inst 0xd6bfe6c6 ; undefined` —— 和 capstone 5.0.9 **判得一样**。
并且本地 `libg.so` 与机上 `/data/app/…/lib/arm64/libg.so` 的 **md5 完全相同**
（`da83423170b035ac63aa0cfc35d056f8`，35,915,760 B），排掉「本地副本过期」。
所以 `0x15ef418` 的函数体（`0x15ef3c4..0x15ef450`）**在文件里就是数据形状**，
两个独立解码器都不认 —— 它的语义只能从调用方形态推（§2），不能从反汇编读。

### 9.5 更新后的下一步

1. **换 native 反汇编/反编译工具**：`radare2` 或 `ghidra`（`apt-cache policy` 都有候选），
   目标是把 `0x15ef418` 那段的真身解出来；或者干脆放弃它，直接钩 frame #01（`0x1262e00`）
   看构造期写了什么，找出「谁建状态块」。
2. **取 SIGBUS 的现场**：logcat 断了，改走 ptrace / NDK `lldb-server` 推到 `/data/local/tmp`
   （`docs/RESUME.md` t-rryi 那条线原本就指向这里），或者给主线程装 `sigaction` 再 arm 一次。
3. **把 chown 固化进启动脚本**：它把存活从 4 s 提到 9.5–11 s，
   并且让 EACCES 归零 —— 每一轮 `probe_life.py` 之前应该先 chown 一次，否则每次都在量旧崩。
4. 建筑池 / 协议层继续不追（§5 Q3）。

### 9.6 这一节怎么验的

- 4 轮独立冷启动（`am force-stop` → `logcat -c -b all` → `monkey` 启动 → 0.3 s 轮询 `pidof`），
  存活时间：10.93 s / 9.49 s / 10.7 s / 11.0 s。
- 每轮 `logcat -d -b all` 落盘：`work/sys1/lc_after_chown2.txt`（564,402 B）、`lc_r3.txt`、`lc_r4.txt`。
- `grep -c "F  *libc\|F  *DEBUG\|Fatal\|tombstone"` 在 chown 后的日志里 = 0；
  改前那份 `lc_full.txt` 里第 1861/1874/1887/2239 行分别是 Fatal signal 11、F DEBUG 头、`#00 pc 0x1253374`、`exited due to signal (11)`。
- frida 计数探针 `work/probe3.js`：`0x15ef418` 计 0 次、`0x1253294` 计 0 次、异常 0 次，每 1.5 s 打一个 tick 确认脚本活着。
- md5 对比确认本地 libg.so 与机上同一份。

## 10. 新崩点的现场：来源换了 —— CrashSight 的 tombstone

### 10.1 logcat 和 frida 都拿不到，真正的现场在 App 自己的目录里

`F/libc`、`F DEBUG`、`/data/tombstones/`、`logcat -b crash` 四条路全空（§9 已记）。
现场一直在这里没被翻到：

```
/data/data/com.tencent.tmgp.supercell.clashofclans/app_crashSight/
  tomb_1796950297592.txt      33,644 B   ← 完整现场（寄存器 + 内存 dump）
  reg_record.txt                 864 B   ← 最新 tomb 的路径 + 寄存器
  cs_bin_record.bin             406 B
```

写它的是 **Supercell 自己的 CrashSight NDK 4.3.3(998)**（文件头第一行）。
它有寄存器、有 `si_code`、有 `fault addr`、有 20 多个寄存器的邻域内存 ——
**唯独没有栈回溯**。这就是「有现场、没有调用链」的原因：CrashSight 自己装了
SIGSEGV handler，**先于** frida 和 libc 拿到信号，所以 logcat 那两条路一直是空的。

### 10.2 十二个 tombstone，形状完全一致

| 字段 | 值 |
|---|---|
| signal | **11 (SIGSEGV)** |
| **si_code** | **2 = `SEGV_ACCERR`**（`si_errno: 0`） |
| 线程 | **`ThreadPoolSingl`**（名字被截断，"ThreadPoolSingle…"），tid 每轮不同 |
| **pc** | **`0x7c88cee84c` —— 12 个文件一字不差** |
| fault addr | 每轮不同：`0x7c3a805390` / `0x7c3e411390` / `0x7c3fc08380` / `0x7c4009dfd0` … |
| fault addr == | **`r8`** |

12 轮采样时间 08:45:41 → 08:51:59，pid 9933 → 18403。

### 10.3 三条结论

**(a) `si_code = 2 (SEGV_ACCERR)`，不是 `MAPERR`。** 页在、但权限不对
（写只读页，或跳到不可执行的页）。所以这不是「指针指向没映射的地方」那一类，
排除了 §5–§8 里「对象没建出来」的直接解释 —— 至少对这一枪不是。

**(b) 崩点确实挪了。** chown 前：`Mainloop` 线程、`SEGV_MAPERR @0xac4`、
`libg+0x1253374`（`ldr w24,[x0,#0xac4]`，x0=0）。chown 后：`ThreadPoolSingl` 线程、
`SEGV_ACCERR`、pc 固定。**§9 那句「崩点换了」在这里被坐实**，而且是换了线程、
换了 si_code、换了访存类型。

**(c) 崩点是确定性的，不是竞态。** pc 在 12 轮里一字不差；变的只有 fault addr
（堆地址）和 tid。所以有确定的代码路径，值得反汇编。

### 10.4 frida 那条路为什么收不到

`Process.setExceptionHandler` 装了 4 次、跑了 4 轮，**收到 0 条**。
唯一一次收到是另一版脚本（同时用 `sigaction` 装了 11 和 7）：152 条
`access-violation`，全在 tid 14826，地址 `0x731b1598` / `0x731b1d44` /
`0x731b1a38` / `0x731b216c` —— 那批是可恢复的，不是致命的一枪。
**CrashSight 的 handler 排在 frida 前面**，所以 frida 基本看不到致命信号。

### 10.5 工具现状（决定下一轮走哪条）

- 设备上**没有** `strace` / `gdbserver` / `lldb-server`，只有 `debuggerd`。
- 主机**没有** NDK（`/opt/android-ndk`、`~/Android/Sdk/ndk*` 都没有）。
- ⇒ ptrace 那条路要先自己推一个 aarch64 二进制上去；
  **更便宜的是直接从 tombstone 的 pc 反推**。

### 10.6 下一步（一件）

在**无 frida**的一轮里，同时抓 `/proc/<pid>/maps` 里 `libg.so` 的基址和当轮
tombstone，算 `pc − base`。拿到 libg 内的偏移后，用已经写好的
`sk/scripts/so_dissect.py` 反汇编那一条，才能说出「哪个对象、哪一层」。
（`pc − base` 目前没算出来：tombstone 只在部分轮次出现，而 frida 轮次不出 tombstone ——
两件事要在同一轮里同时成立，还没做到。）

## 11 崩点点名：在 ART 里，不在 libg.so 里

前面 §5–§10 一直把新崩点当 libg 的 native 崩来推。这节把它点死：**崩点在 `libart.so`**。

### 11.1 怎么点名的

1. **先排除 libg。** CrashSight tombstone 的 `memory near pc:` 段给出 pc 处 16 字节
   `08 01 40 f9 a8 02 00 f9 08 33 40 39 a8 02 00 35`（ASCII 列 `..@......3@9...5` 交叉验证过字节序是**原样**、非小端转置）。
   拿这 16 字节在 libg.so 全文件搜：**0 命中**。再按 PT_LOAD 逐段 off→vaddr 换算搜（libg 七个段，
   只有第一段 off==vaddr，其余 `vaddr = off + 0x4000` 之类）：**仍 0 命中**。
   ⇒ 不在 libg.so。
2. **再排除应用自带的 35 个 .so**（libapp / libflutter / libtersafe / libPxKit3 …）与 **base.odex**：全 0 命中。
3. **再查系统库**：libandroid_runtime / libbinder / libc / libutils 都 0，**`libart.so` 命中 1 处 @ 文件偏移 `0x50784C`**。
4. **换算 vaddr**：libart 首个 PT_LOAD 是 `off=0x0, vaddr=0x27000, flags=RX`，
   所以 `vaddr = fileoff + 0x27000` ⇒ **`0x52E84C`**。
5. **反推基址自洽**：tombstone 里 libart 的 r-xp 起点 = `0x7c887E7000`；
   `0x7c887E7000 + 0x50784C = 0x7C88CEE84C`，与 12 个 tombstone 一字不差的 `pc: 0x0000007c88cee84c` **精确相等**。
   ⇒ libart 基址在本机是确定的，崩点可复现、可反汇编。

### 11.2 崩点是哪个函数

`.symtab` 在（12181 个定义符号，未被 strip）。0x52E84C 上方最近的符号：

```
000000000052e7e4  00000000000001c8  T  art::FaultManager::GetMethodAndReturnPcAndSp(
                                         siginfo*, void*, art::ArtMethod**,
                                         unsigned long*, unsigned long*)
```

`pc − 函数入口 = 0x68`，函数体 `[0x52E7E4, 0x52E9AC)`。

崩溃那几条（capstone）：

```
0x52e818: ldr  x8, [x20, #0x1b0]     ; x20 = 第 3 个 void* 参数
0x52e824: str  x8, [x22]
0x52e830: cbnz w9,  #0x52e894        ; 全局标志（gFaultManagerHappened 一类）
0x52e834: cbz  x8,  #0x52e868        ; ← 这里有显式判空
0x52e838: ldr  x9,  [x20, #0xb0]
0x52e83c: sub  x10, x8, #2, lsl #12  ; x10 = x8 - 0x2000
0x52e840: add  x11, x20, #0xb8
0x52e844: cmp  x9,  x10
0x52e848: csel x8, x11, x8, eq      ; 哨兵改写
0x52e84c: ldr  x8,  [x8]            <<< 崩
0x52e850: str  x8,  [x21]
```

### 11.3 结论

* **`si_code = 2 (SEGV_ACCERR)`，不是空指针。** `0x52e834` 的 `cbz x8` 已经过了（x8 非 0），
  但 `[x8]` 读下去给 ACCERR ⇒ 指针非空、**页在但权限不对**。§5–§8 那条「空指针 / 对象没建出来」的推断
  在这个崩点上作废。
* **崩在 ART 的 fault manager 里**，也就是 **ART 自己处理 SIGSEGV 的那段代码**。
  链条是 `FaultManager::HandleFault`（`0x19F5F0`，size `0x3FC`）→ `GetMethodAndReturnPcAndSp`。
  ⇒ 这是**次生/嵌套崩溃**：第一枪（游戏真正的 native 崩）先被 ART 的 handler 接走，
  handler 在取 method / pc / sp 的过程中自己又崩了。CrashSight 记下的是后者。
* **所以前几轮一直盯着 libg.so 找「那个空指针对象」是找错了库。** 崩点挪动（Mainloop → ThreadPoolSingl、
  MAPERR → ACCERR）不是「病根换了」，是**换了个库、换了条路径**。
* 线程名 `ThreadPoolSingl` 是 Linux `comm` 15 字符上限的截断，不是线程池的完整名字。

### 11.4 对下一步的影响

* 继续拿 capstone 啃 libg 的性价比下降了 —— 崩点根本不在那儿。
* 要找根因，得看 **ART handler 之前的那一枪**：`HandleFault` 的入参 `siginfo*` 里带着原始 fault 的地址和 si_code。
  tombstone 没有栈回溯，但可以把 `siginfo*`（x1）指向的内容 dump 出来读。
* libart **有 `.symtab`**，这是这台机上唯一能直接点名函数的库；libg.so 是 strip 的，只能靠 `.eh_frame` + 字符串锚点。

## 12 第一枪：钩住 `FaultManager::HandleFault`，把 siginfo 和调用链读出来

### 12.1 为什么钩 ART 的 handler，而不是等 frida 的异常处理器

CrashSight 的 handler 排在 frida 前面，所以 `Process.setExceptionHandler` 那几轮收到 **0 个**致命信号
（只有最早一版收到 152 个可恢复的 access-violation）。要看**原始那一枪**，得钩 ART 自己的 handler 入口。

* 符号 `_ZN3art12FaultManager10HandleFaultEiP7siginfoPv` = `art::FaultManager::HandleFault(int, siginfo_t*, void*)`
* libart vaddr **`0x19F5F0`**，size `0x3FC`（1020 B）；libart base `0x7c887e7000`，运行时地址 `0x7c8895f5f0`
* 换算关系（§11 用过同一条）：**运行时 = base + vaddr − `0x27000`**，`0x27000` 是 libart 第一个 PT_LOAD 的 vaddr
* libart 有 `.symtab`（9257 个函数符号），所以每个地址都能直接点名 —— 这台机上只有它能这么干

### 12.2 siginfo 的实测值：每次都一样

一轮里 `HandleFault` 被调用 **152 次**，全在**同一个 tid**，每次读出来的字段：

| 字段 | 偏移 | 实测 |
| --- | --- | --- |
| `si_signo` | 0 | `0xb` = 11（SIGSEGV） |
| `si_errno` | 4 | `0` |
| `si_code` | 8 | **`1` = SEGV_MAPERR** |
| `si_addr` | 16 | **`0x0`** |

`onLeave` 的返回值：**152 次全是 `1`（true）= ART 接住了**。

两条结论：

* **第一枪是读空指针**：地址 0 那一页**没映射**（MAPERR），不是权限不对。
* **ART 每次都恢复了** ⇒ 这 152 次是**可恢复的隐式判空**（implicit null check），**不是病**。
  §11.4 留的那个问题「第一枪到底是隐式判空还是真故障」——**是隐式判空**。

### 12.3 它跟 tombstone 那一枪不是同一枪

tombstone 写的是 `code: 2 (SEGV_ACCERR)`、`fault addr: 0x7c3a805390`（堆地址，等于 r8）。
frida 这 152 次是 `code 1 (MAPERR)`、`addr 0x0`。**两类 fault，两个不同事件**：

* **MAPERR @ 0 ×152**：生成代码里的隐式判空落空 → ART 恢复。对应 §1–§8 那条「空对象 / 没建出来」的推断。
* **ACCERR @ 堆地址 ×1**：致命的那一枪，CrashSight 记下来的就是它，也就是 §10–§11 点名的崩点。

⇒ 「崩点挪了」不是病根换了，是**换了 fault 种类**。两类互相解释不了对方：
MAPERR@0 说明「页不在」，ACCERR 说明「页在但权限不对」，**修的东西不是同一件**。

### 12.4 用 `lr` 点名调用链（本轮新证据）

tombstone 的 `r30`（lr）= `0x7c8895fbb8` → vaddr `0x19FBB8`，查 libart `.symtab` 落在
`art::FaultManager::IsInGeneratedCode(siginfo_t*, bool*)`（size 1972）里，偏移 `0x1CC`。
配上 pc 在 `GetMethodAndReturnPcAndSp` + `0x68`，链条齐了：

```
FaultManager::HandleFault(sig, siginfo*, ucontext*)      ← 钩到了；152 次/轮，全部 return true
 └─ FaultManager::IsInGeneratedCode(siginfo*, bool*)     ← lr 指回这里（0x19FBB8）
     └─ GetMethodAndReturnPcAndSp(...)                    ← pc 在这里面 +0x68
         └─ ldr x8,[x8]  →  SEGV_ACCERR @ 堆地址         ← 致命
```

⇒ **ART 是在「解释第一枪」的路上自己崩的**：它要先判断这枪是不是发生在 JIT/AOT 代码里，
这一步必须取 method / pc / sp；取的过程里读到一块**页在、权限不对**的堆内存。
所以 tombstone 记的是**次生崩溃**，真正的病因在更早、在 ART 之外。

### 12.5 线程全名：没拿到，但把路子钉死了

* `comm` 上限 15 字符 + NUL ⇒ `ThreadPoolSingl` 必是截断，读 `/proc/<pid>/task/*/status` 永远读不到全名。
* 改成钩设置点：`pthread_setname_np` + `prctl(PR_SET_NAME)`。一轮抓到 **225 个**线程名，
  里面有 28 字符的（`OperationQueue.ThreadProcess`、`OperationQueue.ThreadManager`）
  ⇒ **完整字符串确实传给了内核，只是 comm 截断** —— 要全名就得钩设置点，不能读 `/proc`。
* 但这一轮 225 个名字里**没有一个含 `ThreadPool`**；而且 `ThreadPoolSingl` / `ThreadPoolSingleton`
  这两个字面量在 app 的 35 个 `.so`、`/system/lib64/*.so`、`/apex/com.android.art/lib64/*.so` 里
  **一个都搜不到**（libg.so 里只有裸的 `ThreadPool`）。
* ⇒ 指向「这条线程是崩溃当下才建的、名字不来自任何已加载库的字符串字面量」。**未证实**，
  下一步换钩子（`art::Thread::SetName`）或直接读 `art::Thread` 对象里的 `std::string`。

### 12.6 下一步（按性价比）

1. **看 `[x20+0x1b0]` 指向的那块内存的页权限**（x20 = `ucontext_t*`，即 `HandleFault` 的第三个参数）。
   `cbz x8` 过了 ⇒ x8 非空；ACCERR ⇒ 页在但不可读/不可写。读出 `si_addr` 落在哪个 VMA、那个 VMA 的 flag，
   就能说清是「写只读页」还是「读没权限的页」——这是把 ACCERR 归类的唯一一步。
2. 把 152 次隐式判空里**第一次**的那次的 `ucontext` 里的 pc 取出来，看是不是在 libg 的生成代码里
   —— 如果是，那才是「对象没建出来」的第一现场，也才轮到 libg 的 FDE 表上场。
3. libg.so 的 `.eh_frame` / `fdes.pkl` 在 12月11日清理里没了，要用得重新拉；**先做 1 和 2，再决定要不要拉**。

### 12.7 复核清单

* 工具都收进 `tools/crash_hook/`：`art8.js`（HandleFault + siginfo 逐字 + ucontext 逐字）、
  `art9.js`（全量计数不截断）、`tn3.js`（`pthread_setname_np` / `prctl` 抓线程全名）；
  跑法 `python tools/crash_hook/rany.py art9.js 12`（或 `rdist.py art9.js` 出分布）。
  `symq.py <vaddr>...` 自己解析 libart 的 `.symtab`（9257 个函数符号）按 vaddr 二分点名，libart.so 缺失会自己 pull。
* 152 这个数字在两轮里复现（一轮走 frida 异常处理器、一轮走本轮钩子），tid 不同、次数相同。
* 符号点名三条都对上：`0x19FBB8` → `IsInGeneratedCode` +`0x1CC`、`0x19F5F0` → `HandleFault` +`0x0`、
  `0x52E84C` → `GetMethodAndReturnPcAndSp` +`0x68`。
