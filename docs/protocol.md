# Clash of Clans 通信协议（逆向进度）

> 状态：**第 1 层（包头 + 明文边界 + 消息表）已经用实测数据钉死**；**明文已经在运行时拿到了**（§8）；第 2 层（对称密钥怎么来的、能不能离线复算）还没打穿。
> 本文只写**有抓包或反汇编佐证**的结论，猜测单独标出来。凭据只记形状，不记值。

对应工具：

| 工具 | 用途 |
| --- | --- |
| `tools/hook_sock3.js` | frida 脚本，hook libc `connect` / `send` / `recv`，按 fd 记录对端和字节 |
| `tools/hook_g.js` | 在上面基础上加 hook **libg.so+0x1C0DBD4**（XSalsa20 的 XOR 段），直接抓明文；recv 的 payload 要从 `args[1]` 读，不在返回值里 |
| `tools/cap_sock3.py` | 驱动上面的脚本，`--spawn` 冷启动游戏，等 9339 连上后录一段时间，输出 jsonl |
| `tools/proto_dump.py` | 把 jsonl 按 fd 拼回字节流、切帧、打出帧表 |
| `tools/cap_grep.py` | 从 `hook_g.js` 的 jsonl 里挑出明文，并判断每条是解密还是加密 |

抓一份数据、看帧表、挑明文：

```sh
python3 tools/cap_sock3.py /tmp/cap.jsonl --spawn --dur 60 --script hook_g.js
python3 tools/proto_dump.py /tmp/cap.jsonl --hex 48
python3 tools/cap_grep.py /tmp/cap.jsonl --min 20
```

---

## 1. 传输层：一条明文 TCP，端口 9339

**游戏数据通道是一条裸 TCP，不是 TLS。** 6 次独立抓包里，连到 `:9339` 的 fd 上 `send`/`recv` 的字节，第一个字节永远不是 `0x16`（TLS handshake record），也没有 ClientHello；而同一个进程的 443 端口 fd 上能看到标准 TLS ClientHello（腾讯 SDK / 公告用的另一条通道）。

| 抓包 | fd | 对端 | 结果 |
| --- | --- | --- | --- |
| sock4 | 263 | `43.192.165.178:9339` | 有流量 |
| sock5 | 276 | `69.231.129.67:9339` | 有流量，21 帧全部长度自洽 |
| sock6 | 267 | `69.231.130.218:9339` | 有流量 |
| cap3 | 269/266 | `161.189.18.101:9339` | 有流量（payload 因为脚本 bug 是空的，见 §7） |
| **cap4** | **209** | **`52.82.22.33:9339`** | **完整 payload，本文主要证据** |
| — | — | `161.189.24.248:9339` | 另一次抓包见过 |

对端 IP 每次登录都不一样（腾讯云 / AWS 混着），**fd 号也不固定**，工具里都别写死。

包体是密文：抓到的字节里 ASCII 片段极少。这一点在 socket 层是必然的 —— 明文只在 libg.so 的加解密函数进出口才有，`send`/`recv` 看到的就是密文。**不要再指望在 socket 层挖出明文。**

---

## 2. 包头：7 字节

```
偏移  长度  含义
0     2     message id      大端
2     3     body 长度        大端，不含这 7 字节头
5     2     未定含义         大端；实测 26 帧里 24 帧是 0
7     ..    body
```

### 验证方式

一次 `recv` 拿到的既可能是半帧也可能粘着好几帧，所以**必须先按 fd 把字节流拼回去再切帧**。拼回去以后逐帧校验「头里声明的长度」和「字节流里真实剩下的长度」是否吻合。

- **cap4（完整 payload）**：fd 209 上 TX 4555 字节切出 **9 帧**、RX 234364 字节切出 **18 帧**，`7 + Σlen` 与流长严格相等，**零残帧**（末尾另有 24888 字节是抓包被切断的半截，不是切错）。
- **sock5**：21 帧，其中包含跨多次 recv 聚合的帧，例如
  `75638 = 4157+4164+5552+12492+15268+4164+4164+25677`、`83437 = 65536+17901`。
  声明长度全部等于真实字节数。
- 4 次独立抓包（不同服务器、不同 fd、不同版本会话）**没有一次切错**。

### 关于 bytes[5:7]

不是序号：TX 侧同一条连接上 9 帧里 8 帧是 0，只有 10101 是 12；如果是序号应该逐帧递增。
实测只出现过三个值：

| 值 | 出现在 |
| --- | --- |
| `0` | 24 / 26 帧 |
| `12` | TX 10101（Login） |
| `1` | RX 23654 |

2016 年的参考实现（`coc-proxy-csharp` 的 `ClientCrypto.cs` / `ServerCrypto.cs`）把这两个字节读出来叫 `unknown`，原样传给解码器，没有语义。
**当前版本它至少和消息类型有关**（10101 和 23654 各拿了一个非 0 值），但具体含义还没证出来 —— 见 §7。

---

## 3. 加密封装边界

用 2016 年 `coc-proxy-csharp` 作为参照（它把整套算法写得很清楚），加上本次抓包的实测：

| 消息 | 方向 | 封装 | 证据 |
| --- | --- | --- | --- |
| `10100` ClientHandshake | C→S | **明文** | body 112 字节能直接读出 TLV：`00000003 / 00000014 / 00000013 / 00000064 / 00000064 / 00000028` 后接一段 41 字符 hex 串、`00000004 / 00000022 / ffffffff` 后接一段 33 字符 hex 串 |
| `20100` ServerHandshake | S→C | **明文** | body 28 字节 = `00000018`（长度 24）+ 24 字节，正好是 2016 定义里 `ServerHandshake { STRING sessionKey }` 的 STRING 编码。如果是密文，明文只有 12 字节，装不下 |
| `10101` Login | C→S | 曲线加密（见下） | 719 字节 |
| 其余全部 | 双向 | SecretBox（XSalsa20-Poly1305） | 见下 |

**空消息 = 16 字节 body**，这是封装开销的直接实测：

- `10108` KeepAlive（2016 定义里 0 个字段）→ body 正好 **16 字节**
- `11202`、`19756` 同样 0 字段 → 各 16 字节
- `20108` ServerKeepAlive（0 字段）→ 16 字节

XSalsa20-Poly1305 的 Poly1305 tag 正好 16 字节，且 2016 参考实现是
`SecretBox.Create(pt, nonce, key).Skip(16)` —— **线上跑的是去掉前 16 字节 MAC 前缀的形式，解密时要补回 16 个 0 字节**。
所以：**明文长度 = body 长度 − 16**（10101 除外）。

### 2016 参考实现的完整算法（`coc-proxy-csharp`，未在本版本逐条验证）

服务端公钥（2016）：私钥 `1891d401fadb51d25d3a9174d472a9f691a45b974285d47729c45c6538070d85`，
对应公钥 `01c98c143a840d92ee656996dad5af41de5d1b8ebb289081368b5cfda9bd4a30`。

`10101` Login：

```
clientKeyPair = GenerateKeyPair()                                  # 临时密钥对
nonce         = Hash(clientKeyPair.pub ‖ serverPub, 24)            # GenericHash.Hash 截断到 24
ct            = PublicKeyBox.Create(sessionKey ‖ clientNonce ‖ loginPayload,
                                    nonce, clientKeyPair.priv, serverPub)
wire          = clientKeyPair.pub(32) ‖ ct
```

`20103` / `20104`（LoginFailed / LoginOk）：

```
nonce = Hash(serverNonce ‖ clientPub ‖ serverPub, 24)
pt    = PublicKeyBox.Open(ct, nonce, clientPriv, serverPub)
      → serverNonce = pt[0:24], sharedKey = pt[24:56], payload = pt[56:]
```

其余消息：

```
nonce = Increment(Increment(nonce))                                # 每条消息 +2
plain = SecretBox.Open(16×0x00 ‖ ct, nonce, sharedKey)
```

**当前版本（19.100.1）还没有验证这套流程** —— 见 §7，这是第 2 层的主要工作。

---

## 4. 一次登录的完整时序（cap4 实测）

同一条 fd 209，按 `send`/`recv` 的真实先后：

| t (s) | 方向 | 字节 | 帧 |
| --- | --- | --- | --- |
| 4.771 | C→S | 119 | `10100` ClientHandshake，len 112，明文 |
| 4.824 | S→C | 7 | `20100` 的**头**（`4e84 00001c 0000`）单独一个 recv |
| 4.825 | S→C | 28 | `20100` 的**body**，明文，含 24 字节 sessionKey |
| 4.826 | C→S | 726 | `10101` Login，len 719，unk=12 |
| 4.889 | S→C | 7+1539 | `23654` len 1539，unk=1 |
| 4.958 起 | S→C | 大流量 | `25195`(75640)、`23825`(34395)、`26883`(10651)、`25418`(83437) … |
| 4.984 起 | C→S | | `15057`(432)、`16203`(250)、`10366`(2862) |
| 10.2 起 | C→S | | `16203`(69)、`19756`(16)、`10108`(16)、`11202`(16) |
| 10.3 起 | S→C | | `20553`(20)、`21383`(166)、`21941`(26)、`22000`(17)、`29275`(74) |

**头和 body 会分在两次 recv 里**（4.824 / 4.825），所以按 fd 拼接不是可选项，是必须的。

注意 `23654` 出现在 `10101` 之后 63 ms、且是登录成功后第一条服务端消息 —— 它**很可能就是 LoginOk 的等价物**，但没有明文可证，标为待确认。

---

## 5. 消息 ID 表

能对上 2016 年 `clugh/coc-messages`（104 个 JSON、72 个带 messageId、范围 10100–25892）的：

| ID | 名字 | 字段数 | 状态 |
| --- | --- | --- | --- |
| 10100 | ClientHandshake | 8 | 已对上，明文 |
| 10101 | Login | 25 | 已对上，前两个字段是 `userId` (LONG) / `userToken` (STRING) |
| 10108 | KeepAlive | 0 | 已对上，实测 16 字节 |
| 20100 | ServerHandshake | 1（`sessionKey` STRING） | 已对上，明文，实测 28 字节 |
| 20108 | ServerKeepAlive | 0 | 已对上 |

2016 表里**没有**、但在 19.100.1 上实测出现的：

| 方向 | ID | body 长度 | 备注 |
| --- | --- | --- | --- |
| C→S | 10366 | 2862 | 登录后客户端第一大包 |
| C→S | 11202 | 16 | 空消息 |
| C→S | 15057 | 432 | |
| C→S | 16203 | 250 / 69 | 同一连接出现两次，长度不同 |
| C→S | 19756 | 16 | 空消息 |
| S→C | 20553 | 20 | |
| S→C | 21383 | 166 | |
| S→C | 21941 | 26 | |
| S→C | 22000 | 17 | |
| S→C | 22767 | 600 | |
| S→C | 23654 | 1539 | unk=1，疑似 LoginOk |
| S→C | 23825 | 34395 | |
| S→C | 25195 | 75640 | |
| S→C | 25418 | 83437 | |
| S→C | 26638 | 84 | |
| S→C | 26883 | 10651 | |
| S→C | 27349 | 18 | |
| S→C | 28288 | 56 | |
| S→C | 29023 | 2461 | |
| S→C | 29275 | 74 | |
| S→C | 29499 | 114 | |
| S→C | 29808 | 24 | |

**按名字对是对不上的**：libg.so 里的消息名是小写驼峰（`login` / `attackNPC`），跟 `clugh/coc-messages` 的 PascalCase 不是一套。要继续扩表，用**字节特征**对，不要用名字对。

---

## 6. 登录凭据

`10101` Login 的前两个字段是 `userId` (LONG) 和 `userToken` (STRING) —— 这就是重连要复用的东西。
它们在 10101 的密文里，**没解出来之前拿不到值**。设备上能看到的候选凭据（只记形状）：

| 文件 | 键 | 形状 |
| --- | --- | --- |
| `lastUserId.xml` | `806a617467`（即 `atga`） | 32 位 hex |
| `CS_COMMON_VALUES.xml` | `cs_cached_uuid_key` | 36 字符 UUID |
| `CS_COMMON_VALUES.xml` | `cs_last_app_version_code` | `191000001` |
| `device_info_file.xml` | `build_model` | `SM-G9500` |
| `msdk_setting.xml` | `LastOpenId` / `matId` / `UUID` / `IMEI` | b64 64 / 72 / 72 / 72（键本身是 hex 编码） |
| `msdk_setting.xml` | `deviceInfo` | b64 1078 |
| `tgpa.xml` | `install_sign` | 32 字符 |
| `tgpa.xml` | `UID` / `XID` | b64 64 |
| `KEYSTORE_SETTING.xml` | `PREF_KEY_AES` / `PREF_KEY_IV` | b64 373 / 25 字符 |
| `scid.xml`、`SharedDataStorage.xml` | — | androidx 加密 prefs，读不出明文 |

**「能不能拿旧凭据直接重连」还没有结论** —— 需要先解开 10101 才知道服务器认的是哪一个。

---

## 7. 还没解决的

1. **对称密钥怎么来的**。2016 的实现是 LoginOk 里带 `sharedKey`（32 字节）+ `serverNonce`（24 字节），但当前版本抓包里 `10101` 之后第一条服务端消息是 `23654`（unk=1、1539 字节），不是 20104。要么 ID 变了，要么流程变了。
   解密密钥的线索：`20100` 明文里那 24 字节（2016 里叫 `sessionKey`）到底是被当成 nonce 还是 key，没证。
   **第 8 节已经把明文本身拿到了**（hook `0x1C0DBD4`），所以这一条现在只影响「能不能离线自己算」，不影响「能不能看到明文」——后者已经解决。
2. **`bytes[5:7]` 的含义**。只有 10101=12、23654=1 两个非零样本，样本太少。
3. **消息表只覆盖了一次登录**。没做「进部落 / 打一场 / 采集」这些动作对应的 ID。
4. **凭据复用性**未验证（依赖第 1 条）。

### 第 2 层已经在路上的线索

libg.so 是 stripped aarch64，`crypto_box` / `sodium` / `nacl` 这些符号名全没了，只能靠常量定位：

- `"expand 32-byte k"`（HSalsa20 的 sigma 常量）在文件里两处：`0x411a10`、`0x4241a8`。
- 扫 .text 里所有 `ADRP` 指令、算出它解析到的页、再看后面 4 字节有没有配对的 `ADD Xd, Xd, #imm12`，命中 5 处：
  `0x01C0DCF8`、`0x01C0DDB0`、`0x01C0DFC4`（指向 `0x4241a8`），`0x01E535B0`、`0x01E53980`（指向 `0x411a10`）。
- 反汇编 `0x01C0DCE8`–`0x01C0DD04`：

  ```
  ldr  x2, [sp, #0x18]     ; 32 字节 key
  add  x0, sp, #0x30       ; 64 字节输出缓冲
  sub  x1, x29, #0x10      ; 16 字节输入
  adrp x3, #0x424000
  add  x3, x3, #0x1a8      ; sigma
  mov  w4, wzr
  bl   #0x1c0d690
  ```

  紧接着用 `eor v0.16b, v1.16b, v0.16b` 把 64 字节结果和 `[x20]` 逐 16 字节异或 —— 这是 Salsa20/XSalsa20 的流密码 XOR 段。
- **`0x1C0D690` 就是 Salsa20 core**：函数体开头 `mov w15, #0x14`（20 轮），从 `[x3]` / `[x3,#8]` 读 sigma，`[x1]` 读 16 字节输入，`[x2]`+`[x2,#8]`+`[x2,#0x10]`+`[x2,#0x18]` 读 32 字节 key，`[x0]` 写 64 字节输出。
  **这是当前唯一确定的、可以下 frida hook 的加解密函数地址**：hook 它的入口就能看到 32 字节 key 和 16 字节输入，出口看到 64 字节 keystream。

下一步就 hook `0x1C0D690`（以及 `0x1E535B0` 所在的那份拷贝），拿 key/nonce，再把 `10101` 之后的帧一条条解开。

---

## 8. 明文已经拿到了：libg.so + 0x1C0DBD4

上面 §7 说的「唯一确定的 hook 点」是 Salsa20 core，但 hook 它只能拿到 64 字节一段一段的 keystream，还要自己把 key/nonce 对上号才能还原成明文。**更省事、也更可靠的做法是直接 hook 它的调用者**——那个把 keystream 和数据异或起来的函数。

### 函数本体

`libg.so + 0x1C0DBD4`（aarch64，vaddr == 文件偏移）。函数序言：

```
0x01c0dbd4  sub   sp, sp, #0xe0
0x01c0dbd8  stp   x29, x30, [sp, #0x80]
...
0x01c0dbf4  stp   x0, x4, [sp, #0x10]
0x01c0dbf8  cbz   x2, ->0x1c0dee8          ; len==0 直接返回
0x01c0dbfc  ldr   x8, [x3]                 ; 从 x3 指向的地方读 8 字节
0x01c0dc00  mov   x21, x2                  ; len
0x01c0dc04  mov   x20, x1                  ; 数据指针
0x01c0dc0c  stp   x8, xzr, [x29, #-0x10]   ; in[0:8] = *x3, in[8:16] = 0
```

循环体每轮 `add x24, x24, #0x40`（输出指针 +64）、`add x25, x25, #1`（块号 +1），并且把 `in[8:16]` 当**小端 64 位计数器**、从最低字节开始带进位往上加；`in[0:8]` 在循环外只写一次。

所以签名是：

```
G(out = x0, data = x1, len = x2, nonce8 = x3, ?= x4)
    in[0:8]   = *(u64 *)x3        整个调用期间不变
    in[8:16]  = 块号（LE64，从 0 开始）
    输出      = data 逐 64 字节块与 keystream 异或后写进 out
```

**注意 `x3` 只给出 8 字节**，而同一组调用里这 8 字节可以一直不变（实测 `60f3d9be027122fb` 在几十次调用里纹丝不动），但每次的 keystream 都不一样 —— 说明**真正的密钥不在这个参数里**，G 是从别处（全局/对象状态）取 key 的。这也是为什么光 hook `0x1C0D690` 不够、光看 `x3` 也不够。

### 实测：这个函数两个方向都在用

用 `tools/hook_g.js` 抓（cap8 / cap14 两次独立冷启动），每次登录能抓到几十条。拿抓到的字节去和 socket 流比对就能分清方向：

* `data`（去掉前导零）能在 **RX 流**里原样找到 ⇒ 这条是**解密**，`out` 才是明文；
* `out` 能在 **TX 流**里找到 ⇒ 这条是**加密**，`data` 是明文；
* 两头都找不到 ⇒ 跟协议无关，是**本地资源解密**。

cap14 实测：79 条 G 里 **17 条是网络解密**，其余 62 条是本地资源。

解出来的明文长这样（`tools/cap_grep.py` 的输出）：

```
解密  len=1559   可读@931   http://a.app.qq.com/o/simple.jsp?pkgname=com.tencent.tmgp.supercell.clashofclans
解密  len=616    可读@560   e96326cc-0e7c-4afd-8b70-5d655144e2c5
解密  len=10667  可读@36    {"r":[{"s":1,"sid":103174,"t":1788974714,"dc":1,"it":[{"id":3000002,"cnt":8100}]},...
本地  len=3562   可读@129   anm_aq_th19_26_ig_attack1_dl_opt.glb
本地  len=3400   可读@1222  hero_hit_projectile_magic_elec_02.ogg
本地  len=266    可读@55    {"schema_version":6,"backend":"OpenGLES3","device_name":"Adreno (TM) 540",...}
```

**结论：明文确实在 libg.so 的 `0x1C0DBD4` 进出口，不在 socket 层。** 游戏协议里既有 protobuf/TLV 那样的二进制消息，也有直接塞 JSON 的消息（上面 `10667` 那条就是）。

### 两条要记住的字节约定

1. **`data` 前面垫了 16 个 0**（实测前导零恒为 16，个别 32/35）。因为 `out[0:16] = keystream[0:16] XOR 0`，调用方并不关心这 16 字节，**真正的数据从偏移 16 开始**。写解密器时要跟着垫、也要跟着跳过。
2. **明文自身还有一层长度前缀**。`len=10667` 那条在 cap8 和 cap14 两次独立抓包里都成立：偏移 32..35 的 `00 00 29 87` 按大端读出 `10631`，正好等于 `10667 - 36`，也就是它后面剩下的字节数。也就是说 G 吐出来的明文不是裸 payload，而是 `[16 字节][16 字节][大端长度][正文]` 这种带框的结构。

### 复现踩到的坑

* **`recv` / `recvfrom` 的数据在 `args[1]`，不在返回值里。** 返回值只是字节数。之前一直写成 `readPtr(retval, n)`，于是 RX 记录的 `b64` 全是空字符串，白抓了好几次。
* **这个游戏用 `sendto`/`recvfrom`，不是 `send`/`recv`。** 只 hook 后者只能抓到零星几条。
* **`Memory.readByteArray` 返回的是 `ArrayBuffer`**，没有 `.length`，要先 `new Uint8Array(ab)` 再用。
* **游戏起来以后大约 10–12 秒就会自己退出**（`ps` 里进程消失、回到桌面），而且**不是每次都走到解密那一步**：连抓三次里有两次一条 G 都没触发。抓这个函数要**多跑几次、挑有货的那次**，别看到空结果就下结论。

### 切帧规则的第 5、6 次复验

cap11（fd 269，151443 字节）和 cap14（fd 259，147938 字节）都切出了干净的帧：

```
fd 269:  id=20100 len=28   unk=0     <- ServerHandshake，明文 sessionKey
         id=23654 len=1548 unk=1
         id=25195 len=75645 unk=0
         （尾部 74177 字节是抓包截断，不是错帧）
```

`23654 → unk=1` 再次出现，和 §2 的直方图一致。**另外：per-fd 重组以后开头可能有一截全零**（cap11 是 24 字节），切帧前先跳过前导零，否则会以为帧头是 `id=0 len=0`。

---

## 9. 抓包工具本身的坑（已经修了，别再踩）

1. **`sa_family` 是小端，`sa_port` 是大端**，两者字节序不一样，不要「统一」。按大端读 family 会把 `AF_INET`(2) 读成 512、`AF_INET6`(10) 读成 2560，于是 9339 的端口过滤永远不命中，每条记录都印成 `fam512`。
2. **frida 16 的 QuickJS runtime 里没有 `btoa` / `atob`**。之前所有记录都带 `"err": "ReferenceError: 'btoa' is not defined"`，payload 全是空的。脚本里现在用手写的 base64 编码表。

另外：**这个游戏用 `am start` / `monkey` 拉起来以后 10–15 秒就会自己死掉**（logcat `am_proc_died`，无 FATAL、无 tombstone、内存充足），attach 模式经常抢不过它。抓包要用 `cap_sock3.py --spawn`。