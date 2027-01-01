// Exercise the shipped view against a fake DOM and isolated HTTP fixture.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const vm = require('node:vm');
const s = fs.readFileSync(require('node:path').join(__dirname,'../index.html'),'utf8');
const state = s.slice(s.indexOf('let nodeHealth = null;'), s.indexOf('function nodeFilterOptions'));
const ui = s.slice(s.indexOf('let nodeHealthModal = null;'), s.indexOf('function renderNodes()'));
assert.match(s, /const ordered = orderedNodeEntries\(\)\.filter\(\(\{ ob \}\) => !nodeHealthInvalid\(ob.name\)/);
assert.match(s, /join\(''\) \+ invalidPanel/);
const els = new Map();
const element = id => {
  if (!els.has(id)) els.set(id, {innerHTML:'',dataset:{},isConnected:true,
    closest(){return this},getBoundingClientRect(){return {top:0}},offsetHeight:0,clientTop:0,
    classList:{add(){}},setAttribute(){},querySelectorAll(){ return []; },hasAttribute(){ return false; }, focus(){},
    addEventListener(k,f) { this[k] = f; }});
  return els.get(id);
};
const request = [];
const toast = [];
const candidates = [
  {id:'failed',name:'<failed>',failed_at:100,source:'history'},
  {id:'one-ok',name:'one-ok',failed_at:130,source:'live'}
];
let data = {candidates, invalid:[], task:{results:[]}};
let error = 0;
const server = http.createServer(async (req,res) => {
  assert.equal(req.url,'/api/node-health');
  const chunks=[];
  for await (const chunk of req) chunks.push(chunk);
  res.setHeader('Content-Type','application/json');
  if (error) { res.statusCode=error; return res.end(JSON.stringify({error:'fixture offline'})); }
  if (req.method === 'POST') {
    const body=JSON.parse(Buffer.concat(chunks).toString());
    request.push(body);
    if(body.action==='test') {
      data.task={running:true,done:0,total:body.ids.length,results:[]};
    } else if(body.action==='cancel') {
      data.task={...data.task,running:false,cancelled:true};
    } else if(body.action==='restore') {
      data.invalid=data.invalid.filter(r=>!body.ids.includes(r.id));
    }
  }
  res.end(JSON.stringify(data));
});
(async () => {
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  try {
    const base='http://127.0.0.1:'+server.address().port;
    const c=vm.createContext({nodeFilter:{groups:new Set()},cfg:{outbounds:[]},pickedNames:()=>[],dirty:false,saving:false,$:element,$$:()=>[],
      document:{activeElement:null},queueMicrotask:()=>{},setTimeout:()=>1,clearTimeout:()=>{},
      openModalShell(title,body,foot,wide,close) {
        assert.equal(title,'健康检测'); assert.match(body,/失败后没有成功记录|所选分组/);
        const mask=element('mask'); mask.onClose=close; return {mask};
      },
      renderNodes:()=>{},fmtRuleTime:n=>String(n),
      toast:(...args)=>toast.push(args), esc:value=>String(value??'').replace(/</g,'&lt;').replace(/>/g,'&gt;'),
      async api(path,opts){ const res=await fetch(base+path,opts);const body=await res.json();
        if(!res.ok) throw new Error(body.error);return body; }
    });
    const evalJs = v=>vm.runInContext(v,c);
    evalJs(state+ui+'\nopenNodeHealth()');
    await evalJs('refreshNodeHealth()');
    const run=element('[data-health-run]'), list=element('.node-health-content'), mask=element('mask');
    assert.equal(run.disabled,true);
    assert.match(list.innerHTML,/&lt;failed&gt;/);
    assert.match(list.innerHTML,/历史待核实/);
    assert.match(list.innerHTML,/新版实测/);
    assert.doesNotMatch(list.innerHTML,/<strong><failed>/);
    await evalJs("changeNodeHealth('test',[])"); assert.equal(request.length,0);
    mask.change({currentTarget:mask,target:{checked:true,hasAttribute:k=>k==='data-health-all'}});
    assert.equal(run.disabled,false);
    run.click();
    while (evalJs('nodeHealthBusy')) await new Promise(r=>setTimeout(r,5));
    assert.deepEqual(request[0],{action:'test',ids:['failed','one-ok']});
    assert.match(element('[data-health-status]').innerHTML,/检测中[\s\S]*0 \/ 2/);
    assert.equal(run.disabled,true);
    mask.onClose();
    assert.equal(request.length,1);
    evalJs('openNodeHealth()');
    await evalJs("changeNodeHealth('cancel')"); assert.match(element('[data-health-status]').innerHTML,/已取消/);
    assert.equal(evalJs("nodeHealthInvalid('<failed>')"),false);
    data={candidates:[],invalid:[{id:'failed',name:'<failed>'}],task:{running:false,total:2,done:2,results:[
      {id:'failed',name:'<failed>',status:'invalid'},
      {id:'one-ok',name:'one-ok',status:'healthy',results:[{url:'a.example',ms:12},{target:'b.example',ok:false,latency_ms:2500,error:'timeout'}]}
    ]}};
    await evalJs('refreshNodeHealth()');
    evalJs("setNodeHealthView(nodeHealthModal,'candidates')"); assert.match(list.innerHTML,/没有符合条件/);
    evalJs("setNodeHealthView(nodeHealthModal,'results')");
    assert.match(list.innerHTML,/有网站可达 · 保留/);
    assert.match(list.innerHTML,/12 ms/);
    assert.match(list.innerHTML,/b.example[\s\S]*timeout/);
    assert.doesNotMatch(list.innerHTML,/2500 ms/);
    assert.equal(evalJs("nodeHealthInvalid('one-ok')"),false);
    assert.match(evalJs('invalidNodePanel(nodeHealth.invalid)'),/<details[^>]*id="invalidNodePanel">/);
    assert.match(evalJs('invalidNodePanel(nodeHealth.invalid)'),/失效节点（1 个）/);
    element('#invalidNodePanel').open=true;
    assert.match(evalJs('invalidNodePanel(nodeHealth.invalid)'),/id="invalidNodePanel" open/);
    error=503;
    await evalJs('refreshNodeHealth()');
    assert.match(element('[data-health-status]').innerHTML,/fixture offline/);
    assert.equal(evalJs("nodeHealthInvalid('<failed>')"),true);
    error=0;
    await evalJs("changeNodeHealth('restore',['failed'])");
    assert.equal(evalJs('invalidNodePanel(nodeHealth.invalid)'),'');
    assert.match(toast.at(-1)[0],/已恢复节点/);
    mask.onClose();
    c.nodeFilter.groups=new Set(['1','2']);
    c.pickedNames=()=>['one-ok','another'];
    c.visibleTestableOutbounds=()=>c.pickedNames().map(name=>({name}));
    data={candidates,available:[{name:'another',id:'second',source:'group'}],invalid:[],task:{}};
    evalJs('openNodeHealth()');
    await evalJs('refreshNodeHealth()');
    assert.equal(evalJs('[...nodeHealthModal.picked].join()'),'one-ok,second');
    assert.doesNotMatch(list.innerHTML,/&lt;failed&gt;/);
    assert.match(list.innerHTML,/分组选择/);
    const boxes=['x','y'].map(invalidId=>({dataset:{invalidId},checked:false}));
    const all=element('[data-invalid-all]');
    all.matches=()=>true;
    c.$$=sel=>sel.endsWith(':checked') ? boxes.filter(b=>b.checked) : boxes;
    const events={};
    c.$=sel=>sel==='#nodeList'?{addEventListener:(key,fn)=>events[key]=fn}:element(sel);
    let deleted;
    c.batchDeleteNodes=names=>deleted=Array.from(names);
    evalJs("nodeHealth.invalid=[{name:'X',id:'x'},{name:'Y',id:'y'}]");
    const start=s.lastIndexOf("$('#nodeList').addEventListener('click'",s.indexOf('const restore = e.target.closest(\'[data-health-restore]'));
    evalJs(s.slice(start,s.indexOf('/* 延迟结果右侧',start)));
    all.checked=true;
    events.change({target:all});
    assert.match(evalJs('invalidNodePanel(nodeHealth.invalid)'),/删除所选失效节点（2）/);
    const click=()=>events.click({target:{closest:sel=>sel==='[data-invalid-delete]'}});
    click();
    assert.deepEqual(deleted,['X','Y']);
    boxes[0].checked=false;
    click();
    assert.deepEqual(deleted,['Y']);
  } finally { server.close(); }
})().catch(e=>{ console.error(e);process.exitCode=1; });
