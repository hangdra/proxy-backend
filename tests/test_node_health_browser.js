
/* Real browser regression of the shipped page, using only a synthetic loopback API.
 * Run: node tests/test_node_health_browser.js [screenshot-directory]
 * Set BROWSER_PATH to override Chrome/Edge discovery. No running proxy is used.
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const http = require('node:http');
const {spawn} = require('node:child_process');
const page = fs.readFileSync(path.join(__dirname,'../index.html'));
const backendUrl = process.argv[2] === '--backend-url' ? process.argv[3] : '';
const browser = [process.env.BROWSER_PATH,
  'C:/Program Files/Google/Chrome/Application/chrome.exe',
  'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
  '/usr/bin/chromium','/usr/bin/google-chrome','/Applications/Google Chrome.app/Contents/MacOS/Google Chrome']
  .find(p=>p && fs.existsSync(p));
if (!browser) throw new Error('Set BROWSER_PATH to a local Chromium browser.');
const sleep = ms => new Promise(r=>setTimeout(r,ms));
async function until(fn, desc, timeout=10000) {
  const end=Date.now()+timeout;
  while(Date.now()<end) { const value=await fn(); if(value) return value; await sleep(80); }
  throw new Error('Timed out: '+desc);
}
const now = Math.floor(Date.now()/1000);
const kinds = ['日本 · 东京','香港','美国 · 洛杉矶','新加坡','德国 · 法兰克福','英国 · 伦敦'];
const candidates = Array.from({length:36},(_,i)=>({
  id:'candidate-'+i,
  name:(i===5?'节点名称超长示例_ABCDEFGHIJKLMNOPQRSTUVWXYZ_ABCDEFGHIJKLMNOPQRSTUVWXYZ_ABCDEFGHIJKLMNOPQRSTUVWXYZ':kinds[i%kinds.length]+' '+String(i+1).padStart(2,'0')+' 线路'),
  source:i%3===0?'history':'live', failed_at:now-(i+1)*3600
}));
const original = candidates.slice();
const invalid = [{id:'existing',name:'已失效示例',disabled_at:now-60,source:'live'}];
const cfg = {outbounds:[{name:'DIRECT',type:'direct'},...original.map((row,i)=>({
  name:row.name,type:['socks5','http','hysteria','singbox'][i%4],country:kinds[i%kinds.length].split(' · ')[0],region:kinds[i%kinds.length].split(' · ')[1]||'',
  server:'192.0.2.'+(i+1),port:443,group:1
})),{name:'已失效示例',type:'socks5',server:'192.0.2.250',port:80}], rules:[], group_names:{1:'测试分组'}, bypass_domains:[],
  proxy_listen:'127.0.0.1:0',web_listen:'127.0.0.1:0',final_outbound:'DIRECT'};
let task = {results:[],running:false,total:0,done:0,cancelled:false};
let unavailable = false;
const requests=[];
const server = http.createServer(async(req,res)=>{
  const url=new URL(req.url,'http://127.0.0.1');
  if(url.pathname==='/') {res.setHeader('Content-Type','text/html; charset=utf-8');return res.end(page);}
  res.setHeader('Content-Type','application/json');
  const json=(v,code=200)=>{res.statusCode=code;res.end(JSON.stringify(v));};
  if(url.pathname==='/api/config') return json(cfg);
  if(url.pathname==='/api/status') return json({running:false,proxy_listen:'fixture',connections:0,total_connections:0,uptime:'0s',node_health_invalid:invalid,
    failover_failed_nodes:[original[0].name],failover_failure_times:{[original[0].name]:[now-240,now-90]},managed_clients:{rule_proxy_nodes:8,singbox:{configured:72,warm_eligible:6,running:6,active:2,idle:4,idle_ttl_seconds:180},hysteria:{configured:2,warm_eligible:1,running:1,active:1,idle:0},test_tasks:2}});
  if(url.pathname==='/api/node-health') {
    if(unavailable) return json({error:'fixture offline'},503);
    if(req.method==='POST') {
      const chunks=[];for await(const chunk of req)chunks.push(chunk);
      const body=JSON.parse(Buffer.concat(chunks));requests.push(body);
      if(body.action==='test') task={running:true,total:body.ids.length,done:0,results:[],cancelled:false};
      else if(body.action==='cancel') task={...task,running:false,cancelled:true};
      else if(body.action==='restore') {
        for(const id of body.ids){const i=invalid.findIndex(x=>x.id===id);if(i>=0)invalid.splice(i,1);}
      } else return json({error:'invalid action'},400);
    }
    return json({candidates,invalid,task});
  }
  if(url.pathname==='/api/notifications')return json({items:[],unread:0});
  if(url.pathname.startsWith('/api/'))return json({});
  return json({},404);
});
let child,ws,profile;
(async()=>{
  if (!backendUrl) await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  const origin=backendUrl || 'http://127.0.0.1:'+server.address().port;
  profile=fs.mkdtempSync(path.join(os.tmpdir(),'proxy-health-browser-'));
  const shots=(backendUrl ? undefined : process.argv[2]) || fs.mkdtempSync(path.join(os.tmpdir(),'proxy-health-shots-'));
  fs.mkdirSync(shots,{recursive:true});
  child=spawn(browser,['--headless=new','--remote-debugging-port=0','--user-data-dir='+profile,
    '--no-first-run','--no-default-browser-check','--disable-background-networking','--disable-component-update','--disable-sync',
    '--no-proxy-server','--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1','about:blank'],{windowsHide:true,stdio:'ignore'});
  const active=await until(()=>{try{return fs.readFileSync(path.join(profile,'DevToolsActivePort'),'utf8').split(/\r?\n/)[0];}catch{}},'Chromium remote debugging',20000);
  const tabs=await(await fetch('http://127.0.0.1:'+active+'/json/list')).json();
  ws=new WebSocket(tabs.find(t=>t.type==='page').webSocketDebuggerUrl);
  await new Promise((resolve,reject)=>{ws.addEventListener('open',resolve,{once:true});ws.addEventListener('error',reject,{once:true});});
  let seq=0; const pending=new Map(),exceptions=[];
  ws.addEventListener('message',event=>{
    const data=JSON.parse(event.data);
    if(data.id&&pending.has(data.id)){const [resolve,reject]=pending.get(data.id);pending.delete(data.id);data.error?reject(new Error(data.error.message)):resolve(data.result);}
    if(data.method==='Runtime.exceptionThrown')exceptions.push(data.params.exceptionDetails.exception?.description||data.params.exceptionDetails.text);
  });
  const cdp=(method,params={})=>new Promise((resolve,reject)=>{const id=++seq;pending.set(id,[resolve,reject]);ws.send(JSON.stringify({id,method,params}));});
  const js=async expression=>{
    const r=await cdp('Runtime.evaluate',{expression,returnByValue:true,awaitPromise:true});
    if(r.exceptionDetails)throw new Error(r.exceptionDetails.exception?.description||r.exceptionDetails.text);
    return r.result.value;
  };
  const click=sel=>js('document.querySelector('+JSON.stringify(sel)+').click()');
  const input=(sel,value)=>js('(()=>{const e=document.querySelector('+JSON.stringify(sel)+');e.value='+JSON.stringify(value)+';e.dispatchEvent(new Event(e.tagName==="SELECT"?"change":"input",{bubbles:true}));})()');
  const text=sel=>js('document.querySelector('+JSON.stringify(sel)+')?.textContent||""');
  const count=sel=>js('document.querySelectorAll('+JSON.stringify(sel)+').length');
  const metrics=()=>js(`(()=>{const d=document.querySelector('.node-health-dialog'), w=document.querySelector('.node-health-table-wrap'),
    f=d.querySelector('.modal-foot'), cb=d.querySelector('[data-health-id]')||d.querySelector('[data-health-all]'), b=d.querySelector('.modal-body'),
    dr=d.getBoundingClientRect(), fr=f.getBoundingClientRect();return {viewport:[innerWidth,innerHeight],
    dialog:[Math.round(dr.width),Math.round(dr.height)],dialogOverflow:d.scrollWidth-d.clientWidth,
    bodyOverflow:b.scrollWidth-b.clientWidth,listOverflow:w.scrollWidth-w.clientWidth,listHeight:w.clientHeight,listScrollHeight:w.scrollHeight,
    footerBottom:Math.round(fr.bottom),checkboxWidth:Math.round(cb.getBoundingClientRect().width),count:w.querySelectorAll('tbody tr').length};})()`);
  const resize=(width,height)=>cdp('Emulation.setDeviceMetricsOverride',{width,height,deviceScaleFactor:1,mobile:false});
  const screenshot=async name=>{
    await sleep(180);
    const {data}=await cdp('Page.captureScreenshot',{format:'png',captureBeyondViewport:false});
    fs.writeFileSync(path.join(shots,name+'.png'),Buffer.from(data,'base64'));
  };
  await cdp('Runtime.enable');await cdp('Page.enable');await resize(1440,900);
  await cdp('Page.navigate',{url:origin});
  await until(()=>js('document.querySelectorAll("#nodeList .card").length>1'),'shipped initial page rendered');
  if (!backendUrl) {
    await until(()=>text('#managedRuntimeSummary').then(t=>t.includes('规则/默认代理节点 8')),'dynamic managed rule count rendered');
    await until(()=>js("!!document.querySelector('#nodeList .tag.failover')"),'failover tag');
    assert.equal(await text('#nodeList .tag.failover'),'自动切换失败 ×2');
    assert.equal(await js("Array.from(document.querySelectorAll('#nodeList .card')).at(-1).dataset.i"), '1');
    const point = await js(`(()=>{
      const tag = document.querySelector('#nodeList .tag.failover');
      tag.scrollIntoView({block:'center'});
      const r = tag.getBoundingClientRect();
      return {x:r.left+r.width/2,y:r.top+r.height/2};
    })()`);
    assert.equal(await text('#nodeList .failure-latest'), await js("fmtRuleTime(JSON.parse(document.querySelector('#nodeList .failure-info').dataset.failureTimes).at(-1))"));
    await cdp('Input.dispatchMouseEvent',{type:'mouseMoved',...point});
    assert.ok(await js("document.querySelector('#nodeList .failure-history').offsetHeight"));
    assert.match(await text('#nodeList .failure-history'),/第 1 次：.*分钟前.*\n第 2 次：.*分钟前/);
    assert.equal(await text('#invalidNodePanel .tag.fail'),'健康检测失效');
    const runtime=await text('#managedRuntimeSummary');
    assert.match(runtime,/子进程暖保留上限 7/);assert.match(runtime,/驻留 7\/74/);assert.match(runtime,/活跃 3/);assert.match(runtime,/空闲 4/);assert.match(runtime,/检测任务 2/);
    assert.match(await js("document.querySelector('#managedRuntimeSummary').title"),/活跃连接不受上限限制/);
    assert.equal(await js("(()=>{let e=document.querySelector('#managedRuntimeSummary');return e.scrollWidth<=e.clientWidth+1;})()"),true);
  }
  if (!backendUrl) {
    await js('selectedNodes=new Set([cfg.outbounds[31].name,cfg.outbounds[21].name]);renderNodes()');
    await click('#nodeHealthBtn');
    await until(()=>count('[data-health-id]:checked').then(n=>n===2),'inherit two checked nodes');
    assert.deepEqual(await js('[...document.querySelectorAll("[data-health-id]:checked")].map(e=>e.dataset.healthId)'),['candidate-20','candidate-30']);
    assert(await js('Math.abs(document.querySelector(".node-health-candidates .is-picked").getBoundingClientRect().top-document.querySelector(".node-health-candidates th").getBoundingClientRect().bottom)<2'));
    await click('[data-health-id="candidate-20"]');
    await js('refreshNodeHealth()');
    assert.equal(await count('[data-health-id]:checked'),1);
    await click('#modalRoot [data-close]');
  }
  await js('selectedNodes=new Set();renderNodes()');
  await click('#nodeHealthBtn');
  if (backendUrl) {
    await until(()=>count('.node-health-candidates tbody tr').then(n=>n===3),'three real API fixture candidates');
    await click('[data-health-all]');
    assert.equal(await text('[data-health-selected]'),'3');
    await click('[data-health-run]');
    await until(async()=>{await js('refreshNodeHealth()');return js('!nodeHealthBusy && nodeHealth?.task?.done===3 && !nodeHealth.task.running && nodeHealthModal.view==="results"');},'real HTTP handler finished all test fixtures',20000);
    const displayed=await text('.node-health-content');
    assert.match(displayed,/fixture-healthy/);assert.match(displayed,/已保留/);
    assert.match(displayed,/fixture-code1/);assert.match(displayed,/已失效/);
    assert.match(displayed,/fixture-port-conflict/);assert.match(displayed,/检测器端口冲突/);
    assert.match(displayed,/实际检测 0 个目标/);
    assert.match(displayed,/启动尝试 2 次/);
    assert.equal((displayed.match(/SOCKS5 request failed code=1/g)||[]).length,1);
    assert.equal(await js("Array.from(document.querySelectorAll('.node-health-site-value')).filter(el=>el.textContent==='未检测').length"),2);
    const payload=await (await fetch(backendUrl+'/api/node-health')).json();
    const byStatus=Object.fromEntries(payload.task.results.map(r=>[r.name,r]));
    assert.equal(byStatus['fixture-healthy'].status,'healthy');
    assert.equal(byStatus['fixture-code1'].status,'invalid');
    assert.equal(byStatus['fixture-code1'].tester.ready,true);
    assert.equal(byStatus['fixture-code1'].attempted_count,2);
    assert.equal(byStatus['fixture-port-conflict'].status,'unknown');
    assert(byStatus['fixture-port-conflict'].results.every(r=>r.attempted===false&&r.confirmed_failure===false));
    assert.equal(payload.invalid.length,1);
    await screenshot('real-backend-results');
    await click('[data-close]');await click('#invalidNodePanel summary');await click('#invalidNodePanel [data-health-restore]');
    await until(()=>count('#invalidNodePanel [data-health-restore]').then(n=>n===0),'real API restores sole invalid fixture');
    assert.deepEqual(exceptions,[]);
    console.log(JSON.stringify({integration:'actual HTTP handler + isolated transport fixtures',screenshots:shots,statuses:Object.fromEntries(Object.entries(byStatus).map(([name,row])=>[name,row.status]))},null,2));
    return;
  }
  await until(()=>count('.node-health-candidates tbody tr').then(n=>n===36),'36 synthetic candidates');
  const desktop=await metrics();
  assert(desktop.listScrollHeight>desktop.listHeight);assert(desktop.listOverflow<=1);assert(desktop.dialogOverflow<=1);
  assert(desktop.footerBottom<=900);assert(desktop.checkboxWidth>=12&&desktop.checkboxWidth<=24);
  await screenshot('health-desktop');
  await input('[data-health-filter]','history');
  assert.equal(await count('.node-health-candidates tbody tr'),12);
  await click('[data-health-all]');
  assert.equal(await text('[data-health-selected]'),'12');
  await input('[data-health-filter]','live');
  assert.equal(await count('.node-health-candidates tbody tr'),24);
  assert.match(await text('[data-health-list-meta]'),/12 个筛选外节点/);
  await click('[data-health-all]');
  assert.equal(await text('[data-health-selected]'),'36');
  await click('[data-health-clear-selection]');
  assert.equal(await text('[data-health-selected]'),'0');
  await input('[data-health-filter]','all');
  await input('[data-health-search]','东京');
  assert.equal(await count('.node-health-candidates tbody tr'),6);
  await input('[data-health-search]','not in fixture');
  assert.match(await text('.node-health-content'),/没有符合筛选条件/);
  await input('[data-health-search]','');
  await js("(()=>{const w=document.querySelector('.node-health-table-wrap');w.scrollTop=320; const e=document.querySelectorAll('[data-health-id]')[9]; e.focus({preventScroll:true});e.click();})()");
  assert.equal(await text('[data-health-selected]'),'1');
  assert.equal(await js("document.activeElement.dataset.healthId"),'candidate-9');
  assert.equal(await js("document.querySelector('.node-health-table-wrap').scrollTop"),320);
  await click('[data-health-clear-selection]');
  await js("document.querySelector('.node-health-table-wrap').scrollTop=0");
  await resize(390,844);
  const narrow=await metrics();
  assert(narrow.listOverflow<=1);assert(narrow.dialogOverflow<=1);assert(narrow.bodyOverflow<=1);assert(narrow.footerBottom<=844);
  await screenshot('health-mobile');
  await resize(1440,900);
  await click('[data-health-id="candidate-0"]');await click('[data-health-id="candidate-1"]');await click('[data-health-id="candidate-2"]');
  await click('[data-health-run]');
  await until(()=>js('nodeHealth?.task?.running && !nodeHealthBusy && nodeHealthModal.view==="results"'),'mock job started');
  assert.deepEqual(requests[0],{action:'test',ids:['candidate-0','candidate-1','candidate-2']});
  assert.match(await text('[data-health-status]'),/检测中/);
  await screenshot('health-running');
  task.done=3;task.running=false;task.results=[
    {id:original[0].id,name:original[0].name,status:'healthy',results:[{target:'https://youtube.com',ok:true,latency_ms:173},{target:'https://example.test',ok:false,confirmed_failure:true,error:'timeout',latency_ms:2500}]},
    {id:original[1].id,name:original[1].name,status:'invalid',results:[{target:'https://youtube.com',ok:false,attempted:true,confirmed_failure:true,error:'SOCKS5 request failed code=1'},{target:'https://example.test',ok:false,attempted:true,confirmed_failure:true,error:'SOCKS5 request failed code=1'}]},
    {id:original[2].id,name:original[2].name,status:'unknown',error_kind:'port_conflict',error:'检测器端口冲突，未启动',attempted_count:0,results:[{target:'https://very-long-fixture-host-name.example.test/a/very-long-path',ok:false,attempted:false,confirmed_failure:false,error:'FATAL: listen tcp 127.0.0.1:12806: address already in use'},{target:'https://youtube.com',ok:false,attempted:false,confirmed_failure:false,error:'FATAL: listen tcp 127.0.0.1:12806: address already in use'}]}
  ];
  candidates.splice(0,2);invalid.push({...original[1],disabled_at:now});
  await js('refreshNodeHealth()');
  assert.match(await text('.node-health-content'),/173 ms/);assert.match(await text('.node-health-content'),/检测器端口冲突/);
  assert.equal(await js("document.querySelectorAll('td .node-health-site-value').length"),6);
  assert.equal(await js("Array.from(document.querySelectorAll('.node-health-site-value')).filter(el=>el.textContent==='未检测').length"),2);
  assert.equal((await text('.node-health-content')).match(/FATAL: listen tcp/g).length,1);
  assert.equal((await text('.node-health-content')).match(/SOCKS5 request failed code=1/g).length,1);
  assert.match(await text('.node-health-content'),/所有测试目标实测连接失败/);
  assert(!/2500 ms/.test(await text('.node-health-content')));
  assert.equal(await count('.node-health-results tbody tr'),3);
  await screenshot('health-results');
  await click('[data-health-error-id="candidate-2"] summary'); await js("document.querySelector('[data-health-error-id=candidate-2]').scrollIntoView({block:'nearest'})");await screenshot('health-error-detail');
  await click('[data-health-error-id="candidate-2"] summary');
  await resize(390,844);const narrowResults=await metrics();assert(narrowResults.listOverflow<=1);assert(narrowResults.dialogOverflow<=1);
  await screenshot('health-results-mobile');
  await resize(1440,900);
  await click('[data-health-view="candidates"]');await click('[data-health-clear-selection]');
  await click('[data-health-id="candidate-2"]');await click('[data-health-run]');
  await until(()=>js('nodeHealth?.task?.running && !nodeHealthBusy'),'second mock start');
  await click('[data-close]');
  assert.equal(await requests.filter(r=>r.action==='cancel').length,0);
  await click('#nodeHealthBtn');await click('[data-health-cancel]');
  await until(()=>js('nodeHealth?.task?.cancelled && !nodeHealthBusy'),'mock cancel');
  assert.match(await text('[data-health-status]'),/已取消/);
  unavailable=true;
  await js('refreshNodeHealth()');assert.match(await text('[data-health-status]'),/fixture offline/);
  await screenshot('health-error');
  unavailable=false;await click('[data-health-refresh]');await until(()=>js('!nodeHealthModal.error'),'mock recover');
  await click('[data-close]');
  assert.equal(await js('document.activeElement.id'),'nodeHealthBtn');
  assert.equal(await js('document.querySelector("#invalidNodePanel").open'),false);
  await click('#invalidNodePanel summary');
  assert.equal(await count('#invalidNodePanel [data-health-restore]'),2);
  await click('#invalidNodePanel [data-health-restore="existing"]');
  await until(()=>count('#invalidNodePanel [data-health-restore]').then(n=>n===1),'mock restored');
  assert(requests.some(r=>r.action==='restore'&&r.ids.includes('existing')));
  candidates.splice(0,candidates.length);await click('#nodeHealthBtn');
  await js('refreshNodeHealth()');assert.match(await text('.node-health-content'),/没有符合条件/);
  assert.deepEqual(exceptions,[]);
  console.log(JSON.stringify({desktop,narrow,narrowResults,screenshots:shots,requests:requests.length},null,2));
})().catch(e=>{console.error(e);process.exitCode=1;}).finally(async()=>{
  if(ws)ws.close();if(child)child.kill();if(server.listening)server.close();
  // Remove only the browser's unique synthetic profile after it exits.
  await sleep(500); if(profile)try{ const actual=fs.realpathSync(profile), root=fs.realpathSync(os.tmpdir()); if(path.dirname(actual)===root && path.basename(actual).startsWith('proxy-health-browser-'))fs.rmSync(actual,{recursive:true,force:true,maxRetries:4,retryDelay:100}); }catch{}
});
