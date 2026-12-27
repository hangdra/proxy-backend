// Exercise the shipped handlers without a browser or network.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const page = fs.readFileSync(require('node:path').join(__dirname, '../index.html'), 'utf8');
const handlers = [];
const requests = [];
let saves = 0;
const ctx = vm.createContext({
  document: {
    visibilityState: 'hidden', querySelector: () => true, querySelectorAll: () => [],
    addEventListener(event, fn) { if (event === 'visibilitychange') handlers.push(fn); }
  },
  dirty: true, saving: false, pollInFlight: null, notifOpen: false, nodeHealthGeneration: 0,
  trafficLoading: false, ruleTrafficLoading: false, ruleTrafficRows: null, trafficStats: {},
  autoSave() { saves++; }, $: () => ({}),
  api(url) { requests.push(url); return Promise.reject(new Error('offline')); }
});
function part(start, end) {
  const i = page.indexOf(start), j = page.indexOf(end, i);
  assert(i >= 0 && j > i);
  return page.slice(i, j);
}
for (const name of ['pollStatus', 'loadTrafficStats', 'loadRuleTraffic']) {
  vm.runInContext(part('async function '+name+'()', '\n}\n')+'\n}', ctx);
}
vm.runInContext(part("  document.addEventListener('visibilitychange',", '  setInterval(pollStatus'), ctx);
vm.runInContext(part("// 切到后台时立即落盘", "$('#trafficCollapseBtn')"), ctx);
(async () => {
  handlers.forEach(fn => fn());
  assert.equal(saves, 1);
  await Promise.all([ctx.pollStatus(), ctx.loadTrafficStats(), ctx.loadRuleTraffic()]);
  assert.deepEqual(requests, []);
  ctx.document.visibilityState = 'visible';
  handlers.forEach(fn => fn());
  await Promise.all([ctx.pollStatus(), ctx.loadTrafficStats(), ctx.loadRuleTraffic()]);
  assert.deepEqual(requests, ['/api/status', '/api/traffic-stats', '/api/rule-traffic']);
  assert.equal(saves, 1);
  console.log('Dashboard visibility and in-flight deduplication OK');
})().catch(err => { console.error(err); process.exitCode = 1; });
