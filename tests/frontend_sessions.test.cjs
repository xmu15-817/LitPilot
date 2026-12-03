const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');
const source = readFileSync(join(__dirname, '../web/app.js'), 'utf8');

for (const [action, paused] of [['pause', true], ['resume', false], ['cancel', false]]) {
  test(`late ${action} response belongs to its original session`, async () => {
    const a = { id: 'a', runs: [{ runId: 'run-a' }] };
    const b = { id: 'b', runs: [{ runId: 'run-b' }], live: { live: true } };
    let active = a, resolve;
    const pending = new Promise(r => { resolve = r; });
    const calls = [];
    const state = { module: 'review', sessionId: 'a', runId: 'run-a', runLive: true, paused: true };
    const context = vm.createContext({ state, Date,
      activeSession: () => active,
      sessionByRun: id => id === 'run-a' ? a : b,
      setSessionLive: (session, runId, live, isPaused) => { session.live = { runId, live, paused: isPaused }; },
      fetch: (url) => { calls.push(url); return pending; },
      askConfirmation: async () => true,
      syncRunButtons: () => { throw new Error('Late response updated the wrong interface'); },
      pushEvent: () => { throw new Error('Late response emitted into another session'); },
    });
    vm.runInContext(source.slice(source.indexOf('async function pauseRun()'), source.indexOf('async function loadResult(')), context);
    const operation = context[action === 'cancel' ? 'endRun' : action + 'Run']();
    active = b;
    Object.assign(state, { runId: 'run-b', sessionId: 'b', paused: true });
    resolve({ ok: true, status: 200, json: async () => ({}) });
    await operation;
    assert.equal(calls[0], `/api/runs/run-a/${action}`);
    assert.equal(a.live.runId, 'run-a');
    assert.equal(a.live.live, action !== 'cancel');
    assert.equal(a.live.paused, paused);
    assert.deepEqual(b.live, { live: true });
    assert.equal(state.paused, true);
  });
}

function replaySetup(fetchTrace) {
  const session = { id: 'a', runs: [{ runId: 'run-a' }], live: { live: true, runId: 'run-a' }, view: 'steps' };
  const state = { module: 'review', sessionId: 'a', runId: 'run-a', traceRunId: 'run-b', esRunId: 'run-b' };
  const calls = [];
  const context = vm.createContext({ state, Date, document: { querySelector: () => ({}) },
    activeSession: () => session,
    renderRuns() {},
    $: () => ({}),
    resetStage() { calls.push('reset'); state.traceRunId = null; },
    fetchTrace, fetchRun: async () => null,
    pushEvent: e => calls.push(e), openGate: e => calls.push(['gate', e]),
    markStep() {}, listen: id => { calls.push(['listen', id]); },
    showView() {}, showStage() {}, syncRunButtons() {}, startStepClock() {}, stopStepClock() {},
  });
  vm.runInContext(source.slice(source.indexOf('async function openReviewSession()'), source.indexOf('/* ---------- 论文核对 ---------- */')), context);
  return { context, state, calls };
}

test('returning to another running session rebuilds its trace and pending topic map', async () => {
  const event = { node: 'planner', ts: new Date().toISOString(), detail: { gate: 'queries', timeout_s: 90, queries: ['topic'], topic_map: { version: 1 } } };
  const env = replaySetup(async () => [event]);
  await env.context.openReviewSession();
  assert.ok(env.calls.includes('reset'));
  assert.equal(env.state.traceRunId, 'run-a');
  const gate = env.calls.find(x => Array.isArray(x) && x[0] === 'gate');
  assert.equal(gate[1].topic_map.version, 1);
  assert.ok(gate[1].timeout_s <= 90);
});

test('a trace response arriving after a session switch is ignored', async () => {
  let release;
  const env = replaySetup(() => new Promise(r => { release = r; }));
  const replay = env.context.openReviewSession();
  env.state.sessionId = 'b';
  env.state.runId = 'run-b';
  release([{ node: 'done', title: 'Old result' }]);
  await replay;
  assert.equal(env.calls.length, 1);
  assert.equal(env.calls[0], 'reset');
});

test('manual query gate survives reconnect without acquiring a countdown', async () => {
  const event = {node:'planner', ts:'2026-01-01T00:00:00Z', detail:{gate:'queries',timeout_s:null,queries:['topic']}};
  const env = replaySetup(async () => [event]);
  await env.context.openReviewSession();
  const gate = env.calls.find(x => Array.isArray(x) && x[0] === 'gate');
  assert.ok(gate);
  assert.equal(gate[1].timeout_s, null);
});

test('reconnect after confirmation does not reopen a resolved direction gate', async () => {
  const events=[{node:'planner',detail:{gate:'queries',timeout_s:null}},
    {node:'planner',detail:{gate_resolved:'queries',waited_s:60}}];
  const env=replaySetup(async()=>events);
  await env.context.openReviewSession();
  assert.equal(env.calls.some(x=>Array.isArray(x)&&x[0]==='gate'),false);
});
