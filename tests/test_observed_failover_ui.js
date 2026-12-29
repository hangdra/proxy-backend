// Run with Node: execute the shipped filter rendering against a local DOM fixture.
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const src = fs.readFileSync(require('node:path').join(__dirname,'../index.html'),'utf8');
const section = src.slice(src.indexOf('const nodeFilter ='), src.indexOf('function clearNodeFilter'));
const els = {}, nodes = Array.from({length:15},(_,i)=>({name:'n'+i,group:1,country:i%2?'US':'JP'}));
nodes.push({name:'other',group:2,country:'US'}, {name:'DIRECT',type:'direct',group:1,country:'本地'});
const c = {cfg:{outbounds:nodes}, $: id=>els[id]||=( {} ), nodeGroup:o=>o.group,
  nodeGroupName:o=>'G'+o.group,nodeLocField:(o,k)=>o[k]||'未定位',esc:s=>s,
  isDirectOutbound:o=>o.type==='direct', flagEmoji:()=>''};
vm.runInNewContext(section+";failoverFailedNames=new Set(['n0','n1','n2','n3','n4','n5','other']);renderNodeFilter()",c);
assert.match(els['#groupFilterChips'].innerHTML,/G1<b>6\/15 · 40%/);
assert.match(els['#groupFilterChips'].innerHTML,/G2<b>1\/1 · 100%/);
assert.match(els['#countryFilterChips'].innerHTML,/US<b>4\/8 · 50%/);
assert.match(els['#countryFilterChips'].innerHTML,/JP<b>3\/8 · 37.5%/);
assert.match(els['#countryFilterChips'].innerHTML,/本地<b>1<\/b>/);
assert.doesNotMatch(els['#countryFilterChips'].innerHTML,/本地<b>[^<]*(?:%|\/)/);
vm.runInNewContext("failoverFailedNames.delete('n0');renderNodeFilter()",c);
assert.match(els['#groupFilterChips'].innerHTML,/G1<b>5\/15 · 33.3%/);

const order = src.slice(src.indexOf('function orderedNodeEntries()'),src.indexOf('let nodeHealthModal ='));
Object.assign(c,{nodeRuleCounts:()=>new Map([['n1',10]]),nodePerf:()=>({speed:1,latency:2,failed:false}),
  fmtRuleTime:String,fmtRelativeTime:()=> '2 分钟前'});
vm.runInNewContext(order,c);
assert.equal(vm.runInNewContext('orderedNodeEntries().at(-6).ob.name',c),'n1');
assert.match(vm.runInNewContext('failureTag([1,2])',c),/自动切换失败 ×2<\/span><span class="failure-latest">2</);
assert.doesNotMatch(vm.runInNewContext('failureTag([])',c),/failure-latest/);
assert.match(vm.runInNewContext('failureTitle([1,2])',c),/第 1 次：2 分钟前.*\n第 2 次：2 分钟前/);
assert.match(vm.runInNewContext('failureTag([1,2],true)',c),/降级失效 ×2/);
assert.doesNotMatch(vm.runInNewContext('failureTag([1])',c),/×1/);
