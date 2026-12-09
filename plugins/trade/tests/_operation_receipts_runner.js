// Execute the actual shipped browser polling code without a network or credentials.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require.resolve('../operation_receipts.js'), 'utf8');
const db = new Map(), requests = [];
const id = 'opaque-42';
function page(state, events) {
  const rows = [], timers = [];
  const ctx = {window: {}, document: {getElementById: () => ({appendChild: x => rows.push(x)}), createElement: () => ({})},
    sessionStorage: {getItem: k => db.get(k), setItem: (k, v) => db.set(k, v)},
    setTimeout: cb => timers.push(cb), fetch: async (url, opts) => {
      requests.push([url, opts.method]);
      return {ok: true, json: async () => ({operation_id: id, state, events})};
    }};
  vm.runInNewContext(source, ctx);
  return {rows, timers, watch: ctx.window.tradeReceipts.watch};
}
(async () => {
  const first = page('running', [{placed: 1, total: 2, confirm_label: 'Accepted volume', accepted_volume: '0.20'}]);
  first.watch(id); first.watch(id);
  await new Promise(setImmediate);
  assert.match(first.rows[0].textContent, /running.*1\/2.*Accepted volume: 0.20.*do not resubmit/);
  assert.equal(first.timers.length, 1);
  const restored = page('complete', []);
  await new Promise(setImmediate);
  assert.match(restored.rows[0].textContent, /opaque-42: complete/);
  assert.equal(restored.timers.length, 0);
  assert.deepEqual(requests, Array(2).fill(['/api/operations/' + id, 'GET']));
  console.log('browser receipt: running → reload → complete, GET only');
})().catch(err => {console.error(err); process.exit(1);});
