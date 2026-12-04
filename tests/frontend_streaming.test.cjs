/* Exercise the shipped UI controllers with network and EventSource substitutes. */
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');
const source = readFileSync(join(__dirname, '../web/app.js'), 'utf8');
const findCode = source.slice(source.indexOf('const findStarts = new Map();'), source.indexOf('\nfunction currentSources()'));
const reviewCode = source.slice(source.indexOf('function listen(runId) {'), source.indexOf('\n/* 跑着的时候'));
const paper = (id) => ({ paper_id: id, title: id, doi: '' });
const response = (data, status = 200) => ({ ok: status === 200, status, json: async () => data });
const tick = () => new Promise((resolve) => setImmediate(resolve));

test('an interrupted review with a saved result loads the material and labels it partial', async () => {
  const env = setup(() => response({status:'interrupted',has_result:true,message:'模型额度不足，已保留部分结果'}));
  env.context.listen('run');
  await tick();
  assert.equal(env.calls.filter(c=>c[0]==='result').length,1);
  assert.equal(env.calls.filter(c=>c[0]==='gone').length,0);
  assert.match(env.nodes.get('streamState').textContent,/已中断.*部分结果/);
  assert.match(env.nodes.get('streamState').title,/额度不足/);
  assert.equal(env.state.runLive,false);
});

function setup(fetch) {
  const nodes = new Map();
  const session = { id: 'session' };
  const state = { sessionId: session.id, module: 'find', findSeq: 0, findItems: [], findPicked: new Set(), findCites: {}, runLive: true, runId: 'run' };
  const streams = [];
  const calls = [];
  const timers = new Map();
  let timerId = 0;
  class EventSource {
    constructor(url) { this.url = url; this.listeners = {}; streams.push(this); }
    close() { this.closed = true; }
    addEventListener(name, callback) { this.listeners[name] = callback; }
    send(data) { this.onmessage({ data: JSON.stringify(data) }); }
  }
  const context = vm.createContext({
    console, state, Map, Set, EventSource, AbortSignal,
    $: (id) => { if (!nodes.has(id)) nodes.set(id, { value: '20', checked: false }); return nodes.get(id); },
    activeSession: () => session,
    saveSessions() {}, renderModules() {}, renderStageTimings() {},
    resetFindStage() { state.findItems = []; },
    renderFind(data) { state.findItems = data.items; calls.push(['render', data]); },
    fetch: async (...args) => { calls.push(['fetch', ...args]); return fetch(...args); },
    setTimeout(fn) { timers.set(++timerId, fn); return timerId; },
    clearTimeout(id) { timers.delete(id); },
    whyHttp: (status) => String(status), whyFailed: (error) => error.message,
    pushEvent(event) { calls.push(['event', event]); }, openGate() {},
    async loadResult(id) { state.runLive = false; calls.push(['result', id]); },
    runGone(id, reason) { state.runLive = false; if (state.es) state.es.close(); calls.push(['gone', reason]); },
  });
  vm.runInContext(findCode + '\n' + reviewCode, context);
  return { context, state, streams, nodes, session, calls, timers };
}

test('continuous clicks share one start request and one subscription', async () => {
  let release;
  const pending = new Promise((resolve) => { release = resolve; });
  const env = setup((url) => url === '/api/find/tasks' ? pending : response({ task_id: 'job', cursor: 0, status: 'running', items: [] }));
  const first = env.context.doFind('same query');
  await env.context.doFind('same query');
  release(response({ task_id: 'job', cursor: 0, status: 'running', items: [] }));
  await first;
  await tick();
  assert.equal(env.calls.filter((c) => c[0] === 'fetch' && c[1] === '/api/find/tasks').length, 1);
  assert.equal(env.streams.length, 1);
  env.state.findActive.close();
});

test('incremental and final snapshots keep selected papers attached to their identity', async () => {
  const env = setup(() => response({ task_id: 'job', cursor: 0, status: 'running', items: [] }));
  env.context.attachFindTask('job', env.session, 'key', 0);
  await tick();
  env.streams[0].send({ task_id: 'job', cursor: 1, status: 'running', items: [paper('first')], sources_completed: ['OpenAlex'] });
  env.state.findPicked.add(0);
  env.streams[0].send({ task_id: 'job', cursor: 2, status: 'done', items: [paper('second'), paper('first')] });
  assert.equal(env.state.findItems.length, 2);
  assert.deepEqual([...env.state.findPicked], [1]);
  assert.match(env.nodes.get('findStatus').textContent, /已经完成/);
  assert.equal(env.streams[0].closed, true);
  assert.equal(env.state.findActive, null);
});

test('outdated snapshots and callbacks after session switches cannot overwrite newer results', async () => {
  const env = setup(() => response({ task_id: 'job', cursor: 0, status: 'running', items: [] }));
  env.context.attachFindTask('job', env.session, 'key', 0);
  await tick();
  const stream = env.streams[0];
  stream.send({ cursor: 3, status: 'running', items: [paper('new')] });
  stream.send({ cursor: 2, status: 'running', items: [paper('old')] });
  assert.equal(env.state.findItems[0].paper_id, 'new');
  env.state.findSeq += 1;
  stream.send({ cursor: 4, status: 'done', items: [paper('wrong session')] });
  assert.equal(env.state.findItems[0].paper_id, 'new');
  env.state.findActive.close();
});

test('search recovery reports a missing task as interrupted and retains results', async () => {
  const env = setup(() => response({}, 404));
  env.state.findItems = [paper('retained')];
  env.context.attachFindTask('job', env.session, null, 0);
  await tick();
  assert.match(env.nodes.get('findStatus').textContent, /已中断/);
  assert.equal(env.state.findItems.length, 1);
  assert.equal(env.state.findActive, null);
});

test('a finished review is loaded after reconnect even when the final SSE event was missed', async () => {
  const env = setup(() => response({ status: 'done' }));
  env.state.module = 'review';
  env.context.listen('run');
  await tick();
  assert.equal(env.calls.filter((c) => c[0] === 'result').length, 1);
  assert.match(env.nodes.get('streamState').textContent, /已经完成/);
  assert.equal(env.streams[0].closed, true);
});

test('running and interrupted reviews have explicit recovery messages', async () => {
  let status = { status: 'running' };
  const env = setup(() => response(status));
  env.state.module = 'review';
  env.context.listen('run');
  await tick();
  assert.match(env.nodes.get('streamState').textContent, /仍在运行/);
  assert.equal(env.state.runHealth.runId,'run');
  assert.equal(env.state.runHealth.status,'running');
  assert.ok(env.state.runHealth.checkedAt>0);
  status = { status: 'interrupted', message: '已中断：服务重启' };
  env.streams[0].onerror();
  await tick();
  assert.equal(env.calls.filter((c) => c[0] === 'gone').length, 1);
  assert.match(env.calls.find((c) => c[0] === 'gone')[1], /已中断/);
});
