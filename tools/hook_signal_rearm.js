'use strict';
// 抓 CPU 异常（SIGSEGV / SIGBUS / SIGFPE / SIGILL）的现场：
// 出错地址、访存类型、线程号、以及出错点的原生回溯。
// 返回 false 表示"我看见了，但按原来的处理方式继续"，
// 所以游戏该崩还是崩 —— 只是这次我们留下了记录。
//
// 注意：本脚本要在游戏装好自己的信号处理函数之后再 load，
// 否则 CrashSight 的 handler 会盖掉 frida 的。

var MAX_REPORT = Number.MAX_SAFE_INTEGER;
var seen = 0;

function safe(fn, fallback) {
  try { return fn(); } catch (e) { return fallback; }
}

function H(details) {
  seen++;
  var rec = {
    n: seen,
    type: details.type,
    name: details.name,
    address: safe(function () { return details.address.toString(); }, null),
    memoryOperation: safe(function () { return details.memory.operation; }, null),
    memoryAddress: safe(function () { return details.memory.address.toString(); }, null),
    threadId: safe(function () { return details.ownerThread.id; }, null),
    threadName: safe(function () { return details.ownerThread.name; }, null),
    depth: safe(function () { return details.depth; }, null),
    pc: safe(function () { return details.context.pc.toString(); }, null),
    sp: safe(function () { return details.context.sp.toString(); }, null)
  };

  var bt = [];
  bt = safe(function () {
    return Thread.backtrace(details.context, Backtracer.ACCURATE)
      .map(DebugSymbol.fromAddress).map(String);
  }, null);
  if (bt === null) {
    bt = safe(function () {
      return Thread.backtrace(details.context, Backtracer.FUZZY)
        .map(DebugSymbol.fromAddress).map(String);
    }, ['<backtrace failed>']);
  }
  rec.bt = bt.slice(0, 40);
  rec.btTotal = bt.length;

  if (seen <= MAX_REPORT) send({ ev: 'sig', data: rec });
  return false;   // 不改变原有行为
}

// 每 200ms 重装一次：保证我们的 handler 始终是最后注册的那个
// （CrashSight 在启动后某个时刻才 sigaction，只装一次会被它盖掉）
var rearms = 0;
function rearm() {
  try { Process.setExceptionHandler(H); rearms++; } catch (e) { }
}
rearm();
setInterval(rearm, 200);
send({ ev: 'ready', pid: Process.id, rearmed: rearms });