/* Actual Chromium pointer-event drag + fixture HTTP persistence (no upstream). */
const fs=require('node:fs'),os=require('node:os'),path=require('node:path'),assert=require('node:assert/strict');
const {spawn}=require('node:child_process');
const root=path.resolve(__dirname,'..'),wait=ms=>new Promise(r=>setTimeout(r,ms));
async function until(fn,note){for(let i=0;i<200;i++){const x=await fn();if(x)return x;await wait(50);}throw Error('Timeout: '+note);}
(async()=>{
 const profile=fs.mkdtempSync(path.join(os.tmpdir(),'proxy-manual-order-browser-'));
 const python=process.env.PYTHON||path.join(root,process.platform==='win32'?'runtime/python.exe':'.venv/bin/python');
 const long=process.argv.includes('--long');
 const backend=spawn(python,['-B','tests/test_manual_rule_order.py','--serve',...(long?['--long']:[])],{cwd:root,stdio:['pipe','pipe','pipe']});
 let stdout='',stderr='',chrome,ws;backend.stdout.on('data',x=>stdout+=x);backend.stderr.on('data',x=>stderr+=x);
 const errors=[];
 try{
  const base=await until(()=>{if(backend.exitCode!=null)throw Error(stderr);return (stdout.match(/fixture-url=(http:\/\/127\.0\.0\.1:\d+)/)||[])[1];},'fixture');
  const binary=[process.env.BROWSER_PATH,'/Applications/Google Chrome.app/Contents/MacOS/Google Chrome','/usr/bin/chromium','C:/Program Files/Google/Chrome/Application/chrome.exe'].find(x=>x&&fs.existsSync(x));
  assert(binary,'Chromium required');
  chrome=spawn(binary,['--headless=new','--disable-gpu','--no-first-run','--no-default-browser-check','--disable-background-networking','--disable-component-update','--disable-sync','--no-proxy-server','--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1','--remote-debugging-port=0','--user-data-dir='+profile,'about:blank'],{stdio:'ignore'});
  const port=await until(()=>{try{return fs.readFileSync(path.join(profile,'DevToolsActivePort'),'utf8').split(/\r?\n/)[0]}catch{}},'CDP port');
  const tab=(await(await fetch('http://127.0.0.1:'+port+'/json/list')).json()).find(t=>t.type==='page');
  ws=new WebSocket(tab.webSocketDebuggerUrl);
  await new Promise((r,j)=>{ws.onopen=r;ws.onerror=j});
  let seq=0,drag=null,loads=0;const pending=new Map();
  ws.onmessage=e=>{const d=JSON.parse(e.data);if(d.id&&pending.has(d.id)){const [r,j]=pending.get(d.id);pending.delete(d.id);d.error?j(Error(d.error.message)):r(d.result)}
    if(d.method==='Runtime.exceptionThrown')errors.push(d.params.exceptionDetails.exception?.description||d.params.exceptionDetails.text);
    if(d.method==='Input.dragIntercepted')drag=d.params.data;
    if(d.method==='Page.loadEventFired')loads++;};
  const cdp=(method,params={})=>new Promise((r,j)=>{pending.set(++seq,[r,j]);ws.send(JSON.stringify({id:seq,method,params}))});
  const js=async expression=>{const result=await cdp('Runtime.evaluate',{expression,awaitPromise:true,returnByValue:true});if(result.exceptionDetails)throw Error(result.exceptionDetails.text);return result.result.value;};
  const click=s=>js('document.querySelector('+JSON.stringify(s)+').click()');
  const cfg=async()=>await(await fetch(base+'/api/config')).json();
  const vals=c=>c.rules.filter(r=>!r.auto).map(r=>r.value.split('.')[0]);
  const ui=()=>js('[...document.querySelectorAll("#ruleList .card-title strong")].map(e=>e.textContent.split(".")[0])');
  const pick=idx=>click('#ruleList .card[data-i="'+idx+'"] [data-rule-pick]');
  const mainRule=i=>'#ruleList .card[data-i="'+i+'"]';
  await cdp('Runtime.enable');await cdp('Page.enable');
  await cdp('Emulation.setDeviceMetricsOverride',{width:1280,height:long?740:1400,deviceScaleFactor:1,mobile:false});
  await cdp('Page.navigate',{url:base});
  await until(()=>js('document.querySelectorAll("#ruleList [data-rule-drag]").length==='+ (long?45:5)),'initial rule layout');
  await click('[data-tab="rules"]');
  await js('document.querySelector("#ruleList").scrollIntoView({block:"start"})');
  const coords=async(sel,which='middle')=>{
    return await js('(()=>{const e=document.querySelector('+JSON.stringify(sel)+'),r=e.getBoundingClientRect(),which='+JSON.stringify(which)+';return {x:r.left+r.width/2,y:r.top+(which==="top"?4:which==="bottom"?r.height-4:r.height/2)}})()');
  };
  async function startDrag(index,body=false){
    const p=await coords(mainRule(index)+(body?' .card-body':' [data-rule-drag]'));
    await cdp('Input.dispatchMouseEvent',{type:'mouseMoved',x:p.x,y:p.y});
    await cdp('Input.dispatchMouseEvent',{type:'mousePressed',x:p.x,y:p.y,button:'left',buttons:1,clickCount:1});
    await cdp('Input.dispatchMouseEvent',{type:'mouseMoved',x:p.x+12,y:p.y+12,button:'left',buttons:1});
    await until(()=>js('manualRuleDrag?.started'),'pointer drag threshold');
    return true;
  }
  async function dropAt(index,data,which='top'){
    const p=await coords(mainRule(index),which);
    await cdp('Input.dispatchMouseEvent',{type:'mouseMoved',x:p.x,y:p.y,button:'left',buttons:1});
    await cdp('Input.dispatchMouseEvent',{type:'mouseReleased',x:p.x,y:p.y,button:'left',buttons:0,clickCount:1});
  }
  if(long){
    const start=await cfg(),original=vals(start);
    // Align first card below the two actual sticky bars.
    await js('window.scrollBy(0,-document.querySelector(".tabs").getBoundingClientRect().bottom-12)');
    await pick(2);await pick(5);
    await startDrag(5,true);
    const edgeX=(await coords(mainRule(5))).x;
    const metric=()=>js('({scroll:document.scrollingElement.scrollTop,top:document.querySelector("#ruleList > .card").getBoundingClientRect().top,bottom:[...document.querySelectorAll("#ruleList > .card")].at(-1).getBoundingClientRect().bottom,visibleTop:document.querySelector(".tabs").getBoundingClientRect().bottom,vh:innerHeight,boundary:manualRuleDrag?.boundary})');
    const before=await metric();
    const edgeDown={x:edgeX,y:before.vh-3};
    await cdp('Input.dispatchMouseEvent',{type:'mouseMoved',...edgeDown,button:'left',buttons:1});
    // No further pointermove: requestAnimationFrame must scroll independently.
    const down=await until(async()=>{const m=await metric();return m.bottom<=m.vh-5&&m;},'stationary bottom edge hold reaches last row');
    assert(down.scroll-before.scroll>before.vh*2,JSON.stringify({before,down}));
    assert.equal(down.boundary,43);
    await wait(180);assert(Math.abs((await metric()).scroll-down.scroll)<1,'must stop at list end');
    assert.equal((await cfg())._version,start._version,'must not save while held');
    await cdp('Input.dispatchMouseEvent',{type:'mouseReleased',...edgeDown,button:'left',buttons:0,clickCount:1});
    const moved=[...original.filter(x=>!['b','d'].includes(x)),'b','d'];
    await until(async()=>JSON.stringify(vals(await cfg()))===JSON.stringify(moved),'group dropped at final slot');
    await until(()=>js('!saving&&!manualRuleOrderBusy'),'bottom save acknowledged');
    const lastIdx=await js('Number([...document.querySelectorAll("#ruleList > .card")].at(-1).dataset.i)');
    await startDrag(lastIdx,true);
    const atBottom=await metric(),edgeUp={x:edgeX,y:atBottom.visibleTop+3};
    await cdp('Input.dispatchMouseEvent',{type:'mouseMoved',...edgeUp,button:'left',buttons:1});
    const up=await until(async()=>{const m=await metric();return m.top>=m.visibleTop+7&&m;},'stationary sticky-top hold reaches first row');
    assert(atBottom.scroll-up.scroll>up.vh*2,JSON.stringify({atBottom,up}));
    assert.equal(up.boundary,0);await wait(180);assert(Math.abs((await metric()).scroll-up.scroll)<1,'must stop at list start');
    await cdp('Input.dispatchMouseEvent',{type:'mouseReleased',...edgeUp,button:'left',buttons:0,clickCount:1});
    const first=['b','d',...moved.filter(x=>!['b','d'].includes(x))];
    await until(async()=>JSON.stringify(vals(await cfg()))===JSON.stringify(first),'group dropped at first slot');
    await until(()=>js('!saving&&!manualRuleOrderBusy'),'top save acknowledged');
    // Cancel a second long held drag: the RAF must stop and persistence stays unchanged.
    await startDrag(0,true);await cdp('Input.dispatchMouseEvent',{type:'mouseMoved',...edgeDown,button:'left',buttons:1});
    await until(async()=>((await metric()).scroll-up.scroll)>up.vh,'stationary second drag scrolls');
    await cdp('Input.dispatchKeyEvent',{type:'keyDown',key:'Escape',code:'Escape',windowsVirtualKeyCode:27});
    await cdp('Input.dispatchKeyEvent',{type:'keyUp',key:'Escape',code:'Escape',windowsVirtualKeyCode:27});
    const canceled=await metric();await wait(250);assert(Math.abs((await metric()).scroll-canceled.scroll)<1);
    await cdp('Input.dispatchMouseEvent',{type:'mouseReleased',...edgeDown,button:'left',buttons:0,clickCount:1});
    assert.deepEqual(vals(await cfg()),first);
    // Nested scrolling element (future responsive list): viewport edge
    // follows its own bounds, not the browser edge.
    await js('(()=>{const list=document.querySelector("#ruleList");list.style.maxHeight="400px";list.style.overflowY="auto";list.scrollIntoView({block:"start"});window.scrollBy(0,-document.querySelector(".tabs").getBoundingClientRect().bottom-12);list.scrollTop=0;})()');
    const nested=()=>js('(()=>{const list=document.querySelector("#ruleList"),r=list.getBoundingClientRect();return {scroll:list.scrollTop,top:r.top,bottom:r.bottom,height:r.height,last:[...list.querySelectorAll(".card")].at(-1).getBoundingClientRect().bottom,boundary:manualRuleDrag?.boundary}})()');
    const n0=await nested();
    await startDrag(0,true);
    const nEdge={x:edgeX,y:n0.bottom-3};
    await cdp('Input.dispatchMouseEvent',{type:'mouseMoved',...nEdge,button:'left',buttons:1});
    const n1=await until(async()=>{const m=await nested();return m.last<=m.bottom+1&&m;},'stationary inner scrollport reaches end');
    assert(n1.scroll>n0.height*2,JSON.stringify(n1));assert.equal(n1.boundary,43);
    await cdp('Input.dispatchMouseEvent',{type:'mouseReleased',...nEdge,button:'left',buttons:0,clickCount:1});
    await until(async()=>JSON.stringify(vals(await cfg()))===JSON.stringify(moved),'nested scroll group dropped at end');
    assert.deepEqual(errors,[]);
    console.log('PASS 45-row stationary edge holds:',Math.round(down.scroll-before.scroll),'px down;',Math.round(atBottom.scroll-up.scroll),'px up;',Math.round(n1.scroll),'px nested; cancel/no writes while held and persisted group.');
    return;
  }
  assert.deepEqual(await ui(),['a','b','c','d','e']);
  await pick(2);await pick(5);
  let data=await startDrag(5,true); // drag lower selected D; anchor must be B
  assert.equal(await js('document.querySelectorAll(".rule-drag-moving").length'),2);
  assert.match(await js('document.querySelector(".rule-drag-ghost").textContent'),/^b\.example.*2 条/);
  await dropAt(0,data);
  await until(async()=>JSON.stringify(vals(await cfg()))===JSON.stringify(['b','d','a','c','e']),'group persisted');
  await until(async()=>JSON.stringify(await ui())===JSON.stringify(['b','d','a','c','e']),'group rendered');
  assert.deepEqual(await js('[...document.querySelectorAll("#ruleList input:checked")].map(e=>e.closest(".card").querySelector("strong").textContent.split(".")[0])'),['b','d']);
  // Keyboard movement maintains selected order, and same auto slots.
  await until(()=>js('!manualRuleOrderBusy&&!saving'),'group save acknowledged');
  await js('document.querySelector('+JSON.stringify(mainRule(0)+' [data-rule-drag]')+').dispatchEvent(new KeyboardEvent("keydown",{key:"ArrowDown",bubbles:true}))');
  await until(async()=>JSON.stringify(vals(await cfg()))===JSON.stringify(['a','b','d','c','e']),'keyboard group');
  await until(async()=>JSON.stringify(await ui())===JSON.stringify(['a','b','d','c','e']),'keyboard rendered');
  await until(()=>js('!manualRuleOrderBusy&&!saving'),'keyboard save acknowledged');
  // Unselected handle moves a single row, not the still-selected pair.
  data=await startDrag(6);assert.equal(await js('document.querySelectorAll(".rule-drag-moving").length'),1);
  await dropAt(0,data);
  await until(async()=>JSON.stringify(vals(await cfg()))===JSON.stringify(['e','a','b','d','c']),'single drag');
  let after=await cfg();assert.equal(after.rules[1].value,'auto-one.example');assert.equal(after.rules[4].value,'auto-two.example');
  await until(async()=>JSON.stringify(await ui())===JSON.stringify(['e','a','b','d','c']),'single rendered');
  await until(()=>js('!manualRuleOrderBusy&&!saving'),'single save acknowledged');
  // Esc/cancel native drag does not change effective configuration.
  const beforeCancel=await cfg();
  data=await startDrag(6);
  const cancelAt=await coords(mainRule(6));
  await cdp('Input.dispatchKeyEvent',{type:'keyDown',key:'Escape',code:'Escape',windowsVirtualKeyCode:27});
  await cdp('Input.dispatchKeyEvent',{type:'keyUp',key:'Escape',code:'Escape',windowsVirtualKeyCode:27});
  await cdp('Input.dispatchMouseEvent',{type:'mouseReleased',x:cancelAt.x,y:cancelAt.y,button:'left',buttons:0,clickCount:1});
  await until(()=>js('!manualRuleDrag'),'cancel cleaned up');
  assert.equal((await cfg())._version,beforeCancel._version);
  // A competing client changes persisted order while native drag is open.
  data=await startDrag(0);const competing=await cfg();
  let res=await fetch(base+'/api/rules/manual-order',{method:'POST',headers:{'content-type':'application/json'},
    body:JSON.stringify({_version:competing._version,order:[6,2,3,5,0]})});
  assert(res.ok,await res.text());
  const expected=vals(await cfg());await dropAt(3,data);
  await until(async()=>JSON.stringify(await ui())===JSON.stringify(expected),'stale drag reloads authoritative order');
  assert.deepEqual(vals(await cfg()),expected);
  // Reload proves actual persisted ordering rather than optimistic DOM.
  const oldLoads=loads;await cdp('Page.reload');await until(()=>loads>oldLoads,'reload complete');
  await until(async()=>JSON.stringify(await ui())===JSON.stringify(expected),'persisted reload order');
  assert.deepEqual(await ui(),expected);
  await click('[data-tab="rules"]');await js('document.querySelector("#ruleList").scrollIntoView({block:"start"})');
  assert.equal(await js('document.querySelectorAll("#ruleList input:checked").length'),0);
  data=await startDrag(0);await dropAt(6,data,'bottom');
  const downward=[...expected.slice(1),expected[0]];
  await until(async()=>JSON.stringify(vals(await cfg()))===JSON.stringify(downward),'unselected downward drag');
  // Ordinary click on the card and checkbox interaction never save an order.
  await until(()=>js('!manualRuleOrderBusy&&!saving'),'downward save acknowledged');
  const unchanged=await cfg();
  const cp=await coords(mainRule(0)+' .card-body');
  await cdp('Input.dispatchMouseEvent',{type:'mousePressed',x:cp.x,y:cp.y,button:'left',buttons:1,clickCount:1});
  await cdp('Input.dispatchMouseEvent',{type:'mouseReleased',x:cp.x,y:cp.y,button:'left',buttons:0,clickCount:1});
  assert.equal(await js('!!manualRuleDrag'),false);
  const visibleOutbound=()=>js('[...document.querySelectorAll("#ruleList [data-act=outbound]")].filter(b=>b.offsetWidth).map(b=>b.closest(".card").dataset.i)');
  assert.deepEqual(await visibleOutbound(),['0']);
  await click(mainRule(0)+' strong');
  assert.deepEqual(await visibleOutbound(),[]);
  await pick(0);assert.equal(await js('document.querySelectorAll("#ruleList input:checked").length'),1);
  assert.equal((await cfg())._version,unchanged._version);
  // Touch pointer through the explicit handle leaves body swipe scrolling.
  await cdp('Emulation.setTouchEmulationEnabled',{enabled:true,maxTouchPoints:1});
  const tp=await coords(mainRule(0)+' [data-rule-drag]'),end=await coords(mainRule(6),'bottom');
  await cdp('Input.dispatchTouchEvent',{type:'touchStart',touchPoints:[tp]});
  await cdp('Input.dispatchTouchEvent',{type:'touchMove',touchPoints:[{x:tp.x,y:tp.y+12}]});
  await until(()=>js('manualRuleDrag?.started'),'touch pointer threshold');
  await cdp('Input.dispatchTouchEvent',{type:'touchMove',touchPoints:[end]});
  await cdp('Input.dispatchTouchEvent',{type:'touchEnd',touchPoints:[]});
  const touchOrder=[...downward.slice(1),downward[0]];
  await until(async()=>JSON.stringify(vals(await cfg()))===JSON.stringify(touchOrder),'touch handle persisted');
  await until(()=>js('!manualRuleOrderBusy&&!saving'),'touch saved');
  await js('document.querySelectorAll("#ruleList input:checked").forEach(e=>e.click())');
  await pick(0);await click(mainRule(2)+' .card-body');
  assert.deepEqual(await visibleOutbound(),['0','2']);
  await click(mainRule(2)+' [data-act=outbound]');
  assert(await js('document.querySelector("#f-sync").checked'));
  await js('document.querySelector("#f-batch-out").value="fixture-proxy";document.querySelector("#f-batch-out").onchange()');
  await js('document.querySelector("#f-group").value="原联动组"');
  const field=await coords('#f-group');
  const mouseAtGroup=(type,x,buttons)=>cdp('Input.dispatchMouseEvent',{type,x,y:field.y,button:'left',buttons,clickCount:1});
  await mouseAtGroup('mousePressed',field.x,1);
  await mouseAtGroup('mouseMoved',5,1);
  await mouseAtGroup('mouseReleased',5,0);
  assert(await js('!!document.querySelector("#f-group")'),'dragging out must keep the dialog open');
  assert(await js('(()=>{const e=document.querySelector("#f-group");return e.selectionStart===0 && e.selectionEnd===e.value.length})()'));
  await mouseAtGroup('mousePressed',5,1);
  await mouseAtGroup('mouseReleased',5,0);
  assert(await js('!document.querySelector("#f-group")'),'backdrop click closes the dialog');
  await click('#manualRuleOutboundBtn');
  await js('document.querySelector("#f-batch-out").value="fixture-proxy";document.querySelector("#f-batch-out").onchange()');
  await click('#f-idle');
  assert(!await js('document.querySelector("#f-sync").checked'));
  await js('document.querySelector("#f-group").value="办公"');
  await click('#modalRoot [data-ok]');
  await until(async()=>(await cfg()).rules.filter(r=>r.action_name==="办公"&&r.action_mode==="idle").length===2,'linked rules saved');
  assert.equal(await js('document.querySelectorAll("#ruleList .action.idle").length'),2);
  await pick(3);await pick(5);await click('#manualRuleOutboundBtn');
  await js('document.querySelector("#f-batch-out").value="fixture-proxy";document.querySelector("#f-batch-out").onchange()');
  await js('document.querySelector("#f-group").value="影音"');
  await click('#modalRoot [data-ok]');
  await until(async()=>(await cfg()).rules.filter(r=>r.action_name==="影音"&&r.action_mode==="sync").length===2,'sync saved');
  await click('[data-tab="settings"]');
  await js('document.querySelector("#actionIdleMinutes").value=17;document.querySelector("#actionIdleMinutes").dispatchEvent(new Event("change"))');
  await until(async()=>(await cfg()).action_idle_minutes===17,'idle time saved');
  await until(()=>js('!saving&&!dirty'),'settings saved');
  const downloads=fs.mkdtempSync(path.join(profile,'backup-'));
  await cdp('Browser.setDownloadBehavior',{behavior:'allow',downloadPath:downloads});
  await js('selectedNodes=new Set(["fixture-proxy"]);speedResults={"fixture-proxy":{ok:true,latency_ms:23}}');
  await click('#exportConfigBtn');
  const filename=await until(()=>fs.readdirSync(downloads).find(f=>f.endsWith('.json')),'settings download');
  const file=path.join(downloads,filename),backup=JSON.parse(fs.readFileSync(file,'utf8'));
  assert.equal(backup.version,2);
  assert.equal(backup.action_summary,'一致行动 2 条 · 同步更换 2 条');
  assert(!('web_password' in backup.config));
  assert.deepEqual(backup.config.rules,(await cfg()).rules);
  await js('cfg.rules.forEach(unlinkAction);cfg.action_idle_minutes=60;selectedNodes=null;speedResults={};markDirty();flushSave()');
  await until(async()=>!(await cfg()).rules.some(r=>r.action_group),'groups removed');
  await cdp('Page.setInterceptFileChooserDialog',{enabled:true});
  await click('#importConfigBtn');
  const {root:doc}=await cdp('DOM.getDocument');
  const {nodeId}=await cdp('DOM.querySelector',{nodeId:doc.nodeId,selector:'#importConfigFile'});
  await cdp('DOM.setFileInputFiles',{nodeId,files:[file]});
  await until(()=>js('document.querySelector("#modalRoot").textContent.includes("一致行动 2 条 · 同步更换 2 条")'),'import summary');
  await click('#modalRoot [data-ok]');
  await until(()=>js('!saving'),'import finished');
  assert.equal((await cfg()).action_idle_minutes,17,await js('document.querySelector("#toast").textContent'));
  assert.deepEqual((await cfg()).rules,backup.config.rules);
  await cdp('Page.reload',{ignoreCache:true});
  await until(()=>js('document.querySelectorAll("#ruleList .tag.action").length===4'),'import persisted');
  assert.equal(await js('document.querySelectorAll("#ruleList .tag.action.idle").length'),2);
  assert(await js('selectedNodes.has("fixture-proxy")&&speedResults["fixture-proxy"].latency_ms===23'));
  // Legacy config and credentials remain separate from history.
  await js('window.legacyBackup=buildConfigExportPayload({...cfg,smtp_password:"fixture-secret"},null,true)');
  assert.equal(await js('legacyBackup.version'),1);
  await js('handleConfigImportFile(new File([JSON.stringify(legacyBackup)],"legacy.json"))');
  assert.equal(await js('document.querySelector("#importSecrets").checked'),false);
  await click('#modalRoot [data-ok]');
  await until(()=>js('!saving'),'legacy import');
  assert.equal((await cfg()).smtp_password,'');
  await js('handleConfigImportFile(new File([JSON.stringify(legacyBackup)],"legacy.json"))');
  await click('#importSecrets');await click('#modalRoot [data-ok]');
  await until(()=>js('!saving'),'credentials import');
  assert.equal((await cfg()).smtp_password,'fixture-secret');
  assert.equal(await js('notificationRows([0,1].map(at=>({at,category:"custom_switch",rule:String(at)})))[0].count'),2);
  assert.deepEqual(errors,[]);console.log('PASS real Chromium pointer drag (card body and handle): noncontiguous selection, topmost anchor, single row, keyboard, stale conflict and persisted reload.');
 }finally{
  if(ws)ws.close();if(chrome)chrome.kill();backend.stdin.end('\n');
  await Promise.race([new Promise(r=>backend.exitCode!=null?r():backend.once('exit',r)),wait(3000)]);if(backend.exitCode==null)backend.kill();
  try{fs.rmSync(profile,{recursive:true,force:true,maxRetries:12,retryDelay:100})}catch{}
 }
})().catch(e=>{console.error(e);process.exitCode=1});
