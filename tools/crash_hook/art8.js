'use strict';
function hx(p){ try { return p.isNull() ? 'null' : p.toString(); } catch(e){ return '?'; } }
var art = Process.findModuleByName('libart.so');
var syms = art.enumerateSymbols();
function sym(re){ var m = syms.filter(function(s){ return re.test(s.name); })[0]; return m ? m.address : null; }
var cnt = {HandleFault:0};
function tag(n, f){
  var a = sym(f);
  if (!a) { send({ev:'miss', n:n}); return; }
  Interceptor.attach(a, { onEnter: function(x){
    cnt[n]++;
    if (cnt[n] > 3) return;
    var o = {ev:'call', n:n, i:cnt[n],
             a0:hx(x[0]), a1:hx(x[1]), a2:hx(x[2]), a3:hx(x[3])};
    if (n === 'HandleFault') {
      try {
        var w = [];
        for (var i = 0; i < 8; i++) w.push(x[2].add(i*4).readU32());
        o.siw = w.map(function(v){ return '0x'+v.toString(16); });
        var uc = x[3], u = [];
        for (var j = 0; j < 40; j++) u.push(hx(uc.add(j*8).readPointer()));
        o.uc = u;
      } catch(e) { o.rderr = String(e).slice(0,120); }
    }
    send(o);
  }, onLeave: function(r){
    if (n === 'HandleFault' && cnt[n] <= 3) send({ev:'ret', i:cnt[n], v:hx(r)});
  }});
  send({ev:'ok', n:n, at:a.toString(), off:'0x'+a.subtract(art.base).toString(16)});
}
tag('HandleFault', /FaultManager11HandleFaultE/);
tag('GP', /GetMethodAndReturnPcAndSp/);
tag('Other', /HandleFaultByOtherHandlers/);
tag('IsGen', /IsInGeneratedCode/);
send({ev:'ready'});
