/* Real shipped page + isolated HTTP API, headless Chromium, no upstream connections. */
const fs=require('node:fs'),os=require('node:os'),path=require('node:path'),assert=require('node:assert/strict');
const {spawn}=require('node:child_process');
const root=path.resolve(__dirname,'..');
const wait=ms=>new Promise(r=>setTimeout(r,ms));
async function until(fn,note){for(let i=0;i<300;i++){const x=await fn();if(x)return x;await wait(80);}throw Error('Timeout: '+note);}
(async()=>{
 const p=fs.mkdtempSync(path.join(os.tmpdir(),'proxy-transfer-browser-'));
 const python=process.env.PYTHON || (process.platform==='win32'?path.join(root,'runtime','python.exe'):'python3');
 const server=spawn(python,['-B','tests/test_node_transfer.py','--serve'],{cwd:root,windowsHide:true,stdio:['pipe','pipe','pipe'],env:{...process.env,PYTHONUTF8:'1'}});
 let buf='',err=''; server.stdout.on('data',s=>buf+=s);server.stderr.on('data',s=>err+=s);
 let chrome,ws;const errors=[];
 try{
 const base=await until(()=>{if(server.exitCode!=null)throw Error(err);return (buf.match(/fixture-url=(http:\/\/127\.0\.0\.1:\d+)/)||[])[1]},'fixture startup');
 const chromium=[process.env.BROWSER_PATH,'C:/Program Files/Google/Chrome/Application/chrome.exe','C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe','/usr/bin/chromium','/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'].find(x=>x&&fs.existsSync(x));
 assert(chromium,'set BROWSER_PATH');
 chrome=spawn(chromium,['--headless=new','--disable-gpu','--no-first-run','--no-default-browser-check','--disable-background-networking','--disable-component-update','--disable-sync','--no-proxy-server','--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1','--remote-debugging-port=0','--user-data-dir='+p,'about:blank'],{windowsHide:true,stdio:'ignore'});
 const port=await until(()=>{try{return fs.readFileSync(path.join(p,'DevToolsActivePort'),'utf8').split(/\r?\n/)[0]}catch{}},'Chromium CDP');
 const tabs=await(await fetch('http://127.0.0.1:'+port+'/json/list')).json();
 ws=new WebSocket(tabs.find(t=>t.type==='page').webSocketDebuggerUrl);
 await new Promise((resolve,reject)=>{ws.onopen=resolve;ws.onerror=reject});
 let id=0;const pending=new Map();
 ws.onmessage=evt=>{const z=JSON.parse(evt.data);if(z.id&&pending.has(z.id)){const [r,j]=pending.get(z.id);pending.delete(z.id);z.error?j(Error(z.error.message)):r(z.result)}if(z.method==='Runtime.exceptionThrown')errors.push(z.params.exceptionDetails.exception?.description||z.params.exceptionDetails.text)};
 const cdp=(method,params={})=>new Promise((r,j)=>{pending.set(++id,[r,j]);ws.send(JSON.stringify({id,method,params}))});
 const js=async expression=>{const r=await cdp('Runtime.evaluate',{expression,awaitPromise:true,returnByValue:true});if(r.exceptionDetails)throw Error(r.exceptionDetails.exception?.description||r.exceptionDetails.text);return r.result.value};
 const click=s=>js('document.querySelector('+JSON.stringify(s)+').click()');
 const set=(s,v)=>js('(()=>{const e=document.querySelector('+JSON.stringify(s)+');e.value='+JSON.stringify(v)+';e.dispatchEvent(new Event(e.tagName==="SELECT"?"change":"input",{bubbles:true}))})()');
 const val=s=>js('document.querySelector('+JSON.stringify(s)+').value');
 const cfg=async()=>await(await fetch(base+'/api/config')).json();
 await cdp('Runtime.enable');await cdp('Page.enable');
 const downloads=path.join(p,'exports');fs.mkdirSync(downloads);
 await cdp('Browser.setDownloadBehavior',{behavior:'allow',downloadPath:downloads});
 await cdp('Page.navigate',{url:base});
 await until(()=>js('document.querySelectorAll("[data-pick]").length===3'),'source page');
 await click('[data-pick="outside-no"]');await click('#exportNodesBtn');
 await until(()=>js('!!document.querySelector("#exportList .export-row")'),'export modal');
 assert.deepEqual(await js('[...document.querySelectorAll("#exportList label")].map(e=>[e.querySelector(".export-name").textContent,e.querySelector("input").checked])'),[['outside-a',true],['outside-b',true],['outside-no',false]]);
 assert.equal(await js('document.querySelector("#exportIncludeGroups").checked'),false);
 await click('#exportDownloadBtn');
 const generic=await until(()=>fs.readdirSync(downloads).find(f=>f.endsWith('.json')),'standard download');
 assert.deepEqual(JSON.parse(fs.readFileSync(path.join(downloads,generic),'utf8')).map(n=>n.tag),['outside-a','outside-b']);
 await until(()=>js('!document.querySelector("#exportList")'),'standard download closed');await click('#exportNodesBtn');
 await click('#exportIncludeGroups');await click('#exportDownloadBtn');
 const file=await until(()=>fs.readdirSync(downloads).find(f=>{try{return f.endsWith('.json')&&JSON.parse(fs.readFileSync(path.join(downloads,f),'utf8')).format==='proxyconsole.nodes'}catch{return false}}),'grouped download');
 const bundle=fs.readFileSync(path.join(downloads,file),'utf8');
 const doc=JSON.parse(bundle);
 assert.deepEqual(doc.group_names,{'4':'媒体','7':'工作'});assert.equal(doc.nodes.length,2);
 await until(()=>js('!document.querySelector("#exportList")'),'grouped download closed');
 await click('[data-pick="outside-a"]');await click('[data-pick="outside-b"]');await click('#exportNodesBtn');
 assert.equal(await js('document.querySelectorAll("#exportList input:checked").length'),0);
 assert.equal(await js('document.querySelector("#exportDownloadBtn").disabled'),true);
 await click('.modal-foot [data-close]');
 // Replace ONLY the fixture via its own API to simulate another installed instance.
 let before=await cfg();
 before.outbounds=[{name:'DIRECT',type:'direct',group:1},{name:'already',type:'http',server:'127.0.0.1',port:11678,group:4}];
 before.group_names={'4':'不可覆盖','6':'媒体'};
 let res=await fetch(base+'/api/config',{method:'PUT',headers:{'content-type':'application/json'},body:JSON.stringify(before)});
 assert(res.ok,await res.text());
 await cdp('Page.reload');await until(()=>js('!!document.querySelector(\'[data-pick="already"]\')'),'target page');
 async function parse(txt){await click('#importNodesBtn');await until(()=>js('!!document.querySelector("#importText")'),'open import');await set('#importText',txt);await click('#importParseBtn');await until(()=>js('document.querySelectorAll(".import-row").length>0 && !document.querySelector("#importParseBtn").disabled'),'preview');}
 const close=()=>click('.modal-foot [data-close]');
 await parse(bundle);assert.equal(await js("document.querySelector('#importGrouping').hidden"),true);
 await click('#importConfirmBtn');
 let after=await until(async()=>{let c=await cfg();return c.outbounds.length===4&&c},'group-aware save');
 assert.equal(after.outbounds.find(o=>o.name==='outside-a').group,6);
 assert.equal(after.outbounds.find(o=>o.name==='outside-b').group,7);
 assert.equal(after.group_names['4'],'不可覆盖');assert.equal(after.group_names['7'],'工作');
 await parse(bundle);assert.equal(await js("document.querySelector('#importConfirmBtn').disabled"),true);await close();
 await parse('socks5://127.0.0.1:15153#plain-one\nsocks5://127.0.0.1:15154#plain-two');
 assert.equal(await val('#importTargetGroup'),'new');assert.match(await val('#importNewGroupName'),/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/);
 await click('.import-check[data-idx="1"]');await set('#importNewGroupName','新日期组');await click('#importConfirmBtn');
 after=await until(async()=>{const c=await cfg();return c.outbounds.length===5&&c},'plain node -> new unused group');
 assert.equal(after.group_names['2'],'新日期组');assert.equal(after.outbounds.find(x=>x.name==='plain-one').group,2);
 await parse('socks5://127.0.0.1:15154#plain-two');await set('#importTargetGroup','7');await click('#importConfirmBtn');
 after=await until(async()=>{const c=await cfg();return c.outbounds.length===6&&c},'plain -> existing group');
 assert.equal(after.outbounds.find(x=>x.name==='plain-two').group,7);
 await parse('socks5://127.0.0.1:15155#never-added');await set('#importNewGroupName','不要保留');await close();
 assert.deepEqual((await cfg()).group_names,after.group_names);
 await click('#batchGroupBtn');await until(()=>js('!!document.querySelector(\'[data-group="7"]\')'),'batch group settings');
 assert.match(await js('document.querySelector(\'[data-group="7"]\').textContent'),/7 · 工作/);
 assert.deepEqual(errors,[]);console.log('PASS Chromium: default selection/order, grouped file download, cross-config roundtrip, collision preservation, duplicate skip, new/edit/existing groups, cancel, named group buttons.');
 }finally{
 if(ws)ws.close();if(chrome)chrome.kill();server.stdin.end('\n');
 await Promise.race([new Promise(r=>{if(server.exitCode!=null)r();else server.once('exit',r)}),wait(3000)]);if(server.exitCode==null)server.kill();
 // Remove only the freshly created browser profile, never application directories.
 try{fs.rmSync(p,{recursive:true,force:true,maxRetries:12,retryDelay:100})}catch{}
 }
})().catch(e=>{console.error(e);process.exitCode=1});
