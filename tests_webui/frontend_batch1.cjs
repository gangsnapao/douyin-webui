// DOM contract test using Node VM; does not claim browser/layout verification.
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const path = require('node:path');
const nodes = new Map();
const timerDelays = [];
const testConsole = {error() {}, log: console.log};
function node(selector) {
  if (!nodes.has(selector)) nodes.set(selector, {
    innerHTML: '', textContent: '', classList: {toggle() {}, remove() {}, add() {}},
    setAttribute() {}, querySelector() { return node(selector + '/child'); }
  });
  return nodes.get(selector);
}
const context = vm.createContext({
  document: {querySelector: node, querySelectorAll: () => [], hidden: false},
  window: {confirm: () => true}, URLSearchParams, console: testConsole,
  clearTimeout() {}, setTimeout(_callback, delay) { timerDelays.push(delay); return timerDelays.length; },
});
let source = fs.readFileSync(path.join(__dirname, '../web/app.js'), 'utf8');
source = source.replace(/init\(\);\s*$/, '');
vm.runInContext(source, context);
vm.runInContext(`
  state.completedOpen = true;
  state.historyPage = 4;
  const requests = [];
  api = async (url, options) => {
    requests.push(url);
    if (url === '/api/tasks/batch') return {results: [{}], errors: [{id: 'missing', error: '不存在'}]};
    if (url.includes('status=active')) return {tasks: [{id: 'old-active', status: 'running'}], has_next: false};
    return {tasks: [{id: 'history-100', status: 'failed'}], pages: 5, total: 124,
      summary: {total: 125, history: 124, running: 1, queued: 0}};
  };
`, context);
(async () => {
  await vm.runInContext('refreshTasks()', context);
  assert.match(node('#active-task-list').innerHTML, /old-active/);
  assert.match(node('#completed-task-list').innerHTML, /history-100/);
  assert.match(node('#history-page').textContent, /4 \/ 5/);
  assert.match(node('#tasks-summary').innerHTML, /125/);
  assert.equal(node('#nav-active-count').textContent, '1');
  assert.equal(vm.runInContext('requests.some(url => url.includes("page=4"))', context), true);
  vm.runInContext(`state.selected = new Set(['history-100', 'missing'])`, context);
  await vm.runInContext(`batchTasks('delete')`, context);
  assert.match(node('#batch-results').textContent, /history-100: 操作成功/);
  assert.match(node('#batch-results').textContent, /missing: 不存在/);
  vm.runInContext('var refreshRequests = []', context);
  vm.runInContext(`api = () => new Promise(resolve => refreshRequests.push(resolve));`, context);
  const firstSubscriptions = vm.runInContext('refreshSubscriptions()', context);
  const secondSubscriptions = vm.runInContext('refreshSubscriptions()', context);
  assert.equal(vm.runInContext('refreshRequests.length', context), 1);
  vm.runInContext('refreshRequests.shift()({subscriptions: [{id: "S-new", nickname: "new", enabled: true, interval_minutes: 60}]})', context);
  await Promise.resolve();
  assert.equal(vm.runInContext('refreshRequests.length', context), 1);
  vm.runInContext('refreshRequests.shift()({subscriptions: [{id: "S-latest", nickname: "latest", enabled: true, interval_minutes: 60}]})', context);
  await Promise.all([firstSubscriptions, secondSubscriptions]);
  assert.equal(vm.runInContext('state.subscriptions[0].id', context), 'S-latest');
  timerDelays.length = 0;
  vm.runInContext('api = async () => ({subscriptions: []}); document.hidden = false', context);
  await vm.runInContext('refreshSubscriptions()', context);
  assert.equal(timerDelays[timerDelays.length - 1], 30000);
  timerDelays.length = 0;
  vm.runInContext('document.hidden = true', context);
  await vm.runInContext('refreshSubscriptions()', context);
  assert.equal(timerDelays[timerDelays.length - 1], 60000);
  timerDelays.length = 0;
  vm.runInContext(`api = async () => { throw new Error('subscriptions offline'); }; state.subscriptionRefreshFailures = 0; document.hidden = false`, context);
  for (const expected of [30000, 60000, 120000, 120000]) {
    await vm.runInContext('refreshSubscriptions()', context);
    assert.equal(timerDelays[timerDelays.length - 1], expected);
  }
  assert.equal(vm.runInContext('state.subscriptionRefreshFailures', context), 3);
  timerDelays.length = 0;
  vm.runInContext(`api = async () => ({subscriptions: []});`, context);
  await vm.runInContext('refreshSubscriptions()', context);
  assert.equal(vm.runInContext('state.subscriptionRefreshFailures', context), 0);
  assert.equal(timerDelays[timerDelays.length - 1], 30000);
  timerDelays.length = 0;
  vm.runInContext(`api = async () => ({insecure: true, engine: {ok: true}, cookie: {valid: true, count: 1}, data_warnings: []}); document.hidden = false`, context);
  await vm.runInContext('refreshHealth()', context);
  assert.equal(timerDelays[timerDelays.length - 1], 30000);
  timerDelays.length = 0;
  vm.runInContext('document.hidden = true', context);
  await vm.runInContext('refreshHealth()', context);
  assert.equal(timerDelays[timerDelays.length - 1], 60000);
  timerDelays.length = 0;
  vm.runInContext(`api = async () => { throw new Error('offline'); }; state.healthRefreshFailures = 0; document.hidden = false`, context);
  for (const expected of [30000, 60000, 120000, 120000]) {
    await vm.runInContext('refreshHealth()', context);
    assert.equal(timerDelays[timerDelays.length - 1], expected);
  }
  assert.equal(vm.runInContext('state.healthRefreshFailures', context), 3);
  timerDelays.length = 0;
  vm.runInContext(`api = async () => ({insecure: true, engine: {ok: true}, cookie: {valid: true, count: 1}, data_warnings: []});`, context);
  await vm.runInContext('refreshHealth()', context);
  assert.equal(vm.runInContext('state.healthRefreshFailures', context), 0);
  assert.equal(timerDelays[timerDelays.length - 1], 30000);
  vm.runInContext('var healthRequests = []', context);
  vm.runInContext(`api = () => new Promise(resolve => healthRequests.push(resolve));`, context);
  const firstHealth = vm.runInContext('refreshHealth()', context);
  const secondHealth = vm.runInContext('refreshHealth()', context);
  assert.equal(vm.runInContext('healthRequests.length', context), 1);
  vm.runInContext('healthRequests.shift()({insecure: true, engine: {ok: true, version: "old"}, cookie: {valid: true, count: 1}, data_warnings: []})', context);
  await Promise.resolve();
  assert.equal(vm.runInContext('healthRequests.length', context), 1);
  vm.runInContext('healthRequests.shift()({insecure: true, engine: {ok: true, version: "latest"}, cookie: {valid: true, count: 2}, data_warnings: []})', context);
  await Promise.all([firstHealth, secondHealth]);
  assert.equal(vm.runInContext('state.health.engine.version', context), 'latest');
  assert.equal(vm.runInContext('state.health.cookie.count', context), 2);
  timerDelays.length = 0;
  vm.runInContext(`api = async () => { throw new Error('offline'); }; state.taskRefreshFailures = 0; state.summary = {running: 1, queued: 0}; state.currentPage = 'tasks'; document.hidden = false;`, context);
  const backoff = [5000, 10000, 20000, 40000, 60000];
  for (const expected of backoff) {
    await vm.runInContext('refreshTasks()', context);
    assert.equal(timerDelays[timerDelays.length - 1], expected);
  }
  assert.equal(vm.runInContext('state.taskRefreshFailures', context), 5);
  timerDelays.length = 0;
  vm.runInContext('state.taskRefreshFailures = 1; document.hidden = true', context);
  await vm.runInContext('refreshTasks()', context);
  assert.equal(timerDelays[timerDelays.length - 1], 30000);
  timerDelays.length = 0;
  vm.runInContext(`api = async (url) => url.includes('status=active') ? {tasks: [{id: 'active', status: 'running'}], has_next: false} : {tasks: [], pages: 1, total: 0, summary: {total: 1, history: 0, running: 1, queued: 0}}; document.hidden = false;`, context);
  await vm.runInContext('refreshTasks()', context);
  assert.equal(vm.runInContext('state.taskRefreshFailures', context), 0);
  assert.equal(timerDelays[timerDelays.length - 1], 2500);
  console.log('Frontend VM contract checks passed (pagination, old active task, global totals, partial batch result, subscription refresh coalescing, task and health polling backoff).');
})().catch(error => { console.error(error); process.exitCode = 1; });
