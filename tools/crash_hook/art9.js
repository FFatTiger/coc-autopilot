'use strict';
var m = Process.findModuleByName('libart.so');
var a = m.enumerateSymbols().filter(function(s){ return /FaultManager11HandleFaultE/.test(s.name); })[0].address;
send({ev:'hook', sym:a.toString(), base:m.base.toString()});
Interceptor.attach(a, { onEnter: function (x) {
  var si = x[2];
  send({ev:'c', tid:Process.getCurrentThreadId(),
        signo:si.add(0).readS32(), code:si.add(8).readS32(),
        addr:si.add(16).readPointer().toString()});
}, onLeave: function (r) { send({ev:'r', v:r.toString()}); }});
