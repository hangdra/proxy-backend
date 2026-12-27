// Run the shipped scope, progress and summary controls with no HTTP requests.
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const page = fs.readFileSync(require('node:path').join(__dirname, '../index.html'), 'utf8');
const fields = {
  '#autoDetectBtn': {addEventListener() {}},
  '#autoDetectScope': {value: 'recent'},
  '#periodicCheckStatus': {}
};
const calls = [];
const context = vm.createContext({
  $: key => fields[key], dirty: false, confirm: () => false,
  api: async (url, args) => {
    if (args) calls.push(url);
    return {started: true, running: true, progress: {done: 2, total: 10}};
  },
  setTimeout() {}, clearTimeout() {}
});
vm.runInContext(page.slice(page.indexOf('let autoDetectTimer'), page.indexOf("$('#autoDetectBtn').addEventListener")) +
  page.slice(page.indexOf('function showPeriodicStatus'),page.indexOf('async function pollStatus')),context);
(async () => {
  await context.startAutoDetect();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(calls, ['/api/auto-rules/detect?scope=recent']);
  assert.match(fields['#autoDetectBtn'].textContent, /2\/10/);
  assert.equal(fields['#autoDetectScope'].disabled, true);
  context.setAutoDetectBusy(false);
  fields['#autoDetectScope'].value = 'all';
  await context.startAutoDetect();
  assert.equal(calls.length, 1);
  context.confirm = () => true;
  await context.startAutoDetect();
  assert.equal(calls[1], '/api/auto-rules/detect?scope=all');
  context.showPeriodicStatus({at: 123, checked: 0, switched: 0, skipped_reasons: {recently_checked: 18}});
  assert.match(fields['#periodicCheckStatus'].textContent, /18 条/);
  console.log('probe controls OK');
})().catch(error => {console.error(error);process.exitCode = 1;});
