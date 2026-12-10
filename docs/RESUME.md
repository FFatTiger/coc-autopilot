# 协议版：停在哪了（2026-12-10 19:01 北京，用户说先停）

下次接着做，从这份开始。

## 当前硬阻塞（只有用户能做）

**微信自己掉登录了。** 手机（SM-G9500，adb `988e50454434544d46`）前台是
`com.tencent.mm/.plugin.account.ui.SimpleLoginUI`，微信号/QQ号/邮箱登录页，
账号和密码都空着。链条是：游戏点「微信登录」→ 跳微信 → 微信要重登 → 卡在微信
登录页，所以游戏一直退不回村庄。

**要先登微信，再登游戏。** 两个都不能代登（用户规则：不代登、不代同意协议）。

生产轮因此从 12-10 18:00 那轮（`history/20261210_050001`）起停摆：
12-09 那几轮 status 都是 ok，12-10 05:00 EST 那轮 `village_timeout`，
之后任务试的 6 轮 5 败 1 成。

## 协议侧已经拿到的（可用，别重做）

- 数据通道裸 TCP :9339，7 字节大端包头，明文 hook 点 `libg.so + 0x1C0DBD4`。
  详见 `docs/protocol.md` §1/§2/§8。
- `tools/proto_decode.py`：离线解 .bin 明文，不用 frida，可反复跑。
- 已 dump 的帧在 `/home/claude/.hob/assistants/hacker/jobs/t-pnbx/work/` 和
  `t-l3cw/work/`：`c21_83453.bin`(83KB)、`c21_34411.bin`(34KB)、
  `c21_75653.bin`(75KB)、`c21_9977.bin`、`c21_10386.bin`、`c21_10667.bin`。
- **已定性**：83453 / 34411 里的 JSON 顶层键是 `villageType`/`loot`/`units`/
  `defender_heroes`/`availableLoot`/`cc_units`/`stats`，另一类是
  `townhallDestroyed`/`battleEnded`/`destructionPercentage`/`battleTime`——
  是**战斗与回放配置**，不是自己的村庄状态。10667 是腾讯活动 JSON，无关。
- **下一步该解的**：`c21_9977.bin` 和 `c21_10386.bin`，这两个没有 JSON、是纯
  二进制，才是「自己村庄状态」的候选。要找出金币/圣水/暗黑/宝石四个数、工人
  空闲数、建筑升级状态与剩余时间、研究状态各在哪个偏移、什么编码。
  注意别当 protobuf 解（前 9 字节就卡），用 `--fields --records`。
- 75653 那帧前面是高熵、只有一处解不开的 `{"`，怀疑压缩过，单独看一眼。

## 还没做的

1. `coc_backend_proto.py`（项目根目录，和 `coc_backend_mem.py` 同级）——骨架都没起。
   接口跟内存版对齐，`--backend proto` 能切、`--backend memory` 照旧。
   `config.json` 默认 backend 先别改。
2. 同一时刻两后端各读一次、逐字段对数——这是验收，一步都别省。
3. 下指令（升级建筑 / 开始研究 / 采集）改成发协议消息。
4. 对称密钥还没打穿：`0x1C0DBD4` 的 `x3` 只给 8 字节且几十次调用不变，keystream
   却每次不同 ⇒ key 来自全局状态。**所以现阶段只能「hook 看明文」，协议版要靠
   frida 常驻游戏进程，不是纯 Python 客户端。** 打穿它才是第三层（游戏完全不开）
   的前提，入口是 `"expand 32-byte k"` 在 `0x411a10` / `0x4241a8`。

## 工作方式的教训

前三个任务（t-j4e4 两轮、t-pnbx、t-l3cw）全断在「未提交结果」或者被叫停，
进度丢过两次。**每解出一个 message ID、每对上一个字段就 commit + push**，
别攒到最后。

## 顺带修掉的（已 commit，对生产轮有用）

- `fb47169`：`tools/proto_decode.py` + 内存版 cold_start 前台不是游戏（三星相机）
  时先回桌面；竖屏帧不往判据里送（游戏恒 2220×1080，竖屏帧会让面板/OCR 按 1080
  宽去切直接 IndexError）。12-10 05:00 那轮整轮打空就是这个原因。
- `bc35ad3`：同上，另加「游戏起不来先查是不是缓存坏了」「协议框绝不代点」。
