/* Actual Chromium + isolated rule traffic HTTP API; no production services. */
const fs=require('node:fs'),os=require('node:os'),path=require('node:path'),assert=require('node:assert/strict');
const net=require('node:net'),{spawn}=require('node:child_process');
const root=path.resolve(__dirname,'..'), wait=ms=>new Promise(r=>setTimeout(r,ms));
async function until(fn,note){for(let i=0;i<250;i++){const x=await fn();if(x)return x;await wait(80);}throw Error('Timeout: '+note);}
(async()=>{
 const profile=fs.mkdtempSync(path.join(os.tmpdir(),'proxy-rule-browser-'));
 let chrome,ws,server;const exceptions=[];
 try{
 server=spawn(process.env.PYTHON||(process.platform==='win32'?path.join(root,'runtime','python.exe'):'python3'),['-B','tests/test_rule_traffic.py','--serve'],{cwd:root,stdio:['pipe','pipe','pipe'],windowsHide:true});
 let buf='',err='';server.stdout.on('data',s=>buf+=s);server.stderr.on('data',s=>err+=s);
 const match=await until(()=>{if(server.exitCode!=null)throw Error(err);return buf.match(/fixture-url=(http:\/\/127\.0\.0\.1:\d+) proxy=(\d+)/)},'fixture startup');
 const base=match[1],proxyPort=Number(match[2]);
 const chromium=[process.env.BROWSER_PATH,'/Applications/Google Chrome.app/Contents/MacOS/Google Chrome','C:/Program Files/Google/Chrome/Application/chrome.exe','/usr/bin/chromium'].find(p=>p&&fs.existsSync(p));
 assert(chromium,'Chrome/Chromium required');
 chrome=spawn(chromium,['--headless=new','--disable-gpu','--no-first-run','--no-default-browser-check','--disable-background-networking','--disable-component-update','--disable-sync','--no-proxy-server','--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1','--remote-debugging-port=0','--user-data-dir='+profile,'about:blank'],{windowsHide:true,stdio:'ignore'});
 const port=await until(()=>{try{return fs.readFileSync(path.join(profile,'DevToolsActivePort'),'utf8').split(/\r?\n/)[0]}catch{}},'Chromium CDP');
 const tabs=await(await fetch('http://127.0.0.1:'+port+'/json/list')).json();
 ws=new WebSocket(tabs.find(t=>t.type==='page').webSocketDebuggerUrl);
 await new Promise((resolve,reject)=>{ws.onopen=resolve;ws.onerror=reject});
 let seq=0;const pending=new Map();
 ws.onmessage=e=>{const d=JSON.parse(e.data);if(d.id&&pending.has(d.id)){const [resolve,reject]=pending.get(d.id);pending.delete(d.id);d.error?reject(Error(d.error.message)):resolve(d.result)}if(d.method==='Runtime.exceptionThrown')exceptions.push(d.params.exceptionDetails.text)};
 const cdp=(method,params={})=>new Promise((r,j)=>{pending.set(++seq,[r,j]);ws.send(JSON.stringify({id:seq,method,params}))});
 const js=async expression=>{const r=await cdp('Runtime.evaluate',{expression,awaitPromise:true,returnByValue:true});if(r.exceptionDetails)throw Error(r.exceptionDetails.exception?.description||r.exceptionDetails.text);return r.result.value};
 const value=(id,f)=>js('document.querySelector('+JSON.stringify('[data-rule-traffic-id="'+id+'"] [data-rule-byte="'+f+'"]')+').textContent');
 await cdp('Runtime.enable');await cdp('Page.enable');await cdp('Page.navigate',{url:base});
 await until(()=>js('document.querySelectorAll("#ruleList .card").length===2'),'actual initial render');
 await js('document.querySelector(".tab[data-tab=rules]").click()');
 await until(()=>value('manual','rx').then(x=>x==='300 B'),'fetch stats in rule tab');
 assert.equal(await value('manual','rx7'),'200 B');assert.equal(await value('manual','tx'),'500 B');assert.equal(await value('manual','tx7'),'500 B');
 assert.equal(await value('auto','rx'),'301 B');assert.equal(await value('auto-direct','rx'),'303 B');assert.equal(await value('direct','rx'),'0 B');
 await js('window.testCard=document.querySelector(\'[data-rule-traffic-id="manual"]\').closest(".card"); window.testCheck=testCard.querySelector("input");testCheck.click()');
 // Send actual local proxy CONNECT data; stats must update without replacing or unchecking cards.
 await new Promise((resolve,reject)=>{
  const c=net.connect(proxyPort,'127.0.0.1');let all=Buffer.alloc(0), sent=false;
  c.setTimeout(5000,()=>{c.destroy();reject(Error('proxy timeout'))});c.on('error',reject);
  c.on('connect',()=>c.write('CONNECT manual.fixture:443 HTTP/1.1\r\nHost: manual.fixture\r\n\r\n'));
  c.on('data',d=>{all=Buffer.concat([all,d]);if(!sent&&all.includes(Buffer.from('\r\n\r\n'))){assert.match(all.toString(),/200/);sent=true;all=Buffer.alloc(0);c.write('hello')} else if(sent&&all.includes(Buffer.from('response'))){c.end();resolve()}});
 });
 await js('loadRuleTraffic()');await until(()=>value('manual','rx').then(x=>x==='308 B'),'forwarding updates view');
 assert.equal(await value('manual','tx'),'505 B');assert.equal(await value('manual','rx7'),'208 B');
 assert(await js('testCard.isConnected&&testCheck.checked&&testCard===document.querySelector(\'[data-rule-traffic-id="manual"]\').closest(".card")'));
 assert.match(await js('document.querySelector("#ruleTrafficNotice").textContent'),/北京时间今日及前 6 个自然日/);
 assert.deepEqual(exceptions,[]);
 console.log('PASS Chromium actual rule cards: cumulative/7-day, manual/auto/direct, actual CONNECT update, card and checkbox preserved');
 } finally{
 if(ws)ws.close();if(chrome)chrome.kill();
 if(server){server.stdin.end('\n');await Promise.race([new Promise(r=>server.once('exit',r)),wait(2500)]);if(server.exitCode==null)server.kill()}
 // This freshly created profile only; no existing Chrome user data touched.
 try{fs.rmSync(profile,{recursive:true,force:true,maxRetries:8,retryDelay:100})}catch{}
 }
})().catch(e=>{console.error(e);process.exitCode=1});
