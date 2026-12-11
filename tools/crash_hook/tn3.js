'use strict';
var seen = {};
['pthread_setname_np','prctl'].forEach(function(fn){
  var f = Module.findExportByName(null, fn);
  if (!f) { send({ev:'miss', fn:fn}); return; }
  Interceptor.attach(f, { onEnter: function (x) {
    var nm = null;
    try { nm = (fn === 'prctl') ? (x[2].isNull() ? null : x[2].readUtf8String())
                                : x[1].readUtf8String(); } catch(e){}
    if (nm && !seen[nm]) { seen[nm] = 1; send({ev:'name', fn:fn, name:nm}); }
  }});
});
send({ev:'installed'});
