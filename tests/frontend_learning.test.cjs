const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');
const source = readFileSync(join(__dirname, '../web/app.js'), 'utf8');
const code = source.slice(source.indexOf('/* ---------- 学生阅读任务 ---------- */'), source.indexOf('/* ---------- 工具 ---------- */'));
const esc = (value) => String(value ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;');
const guide = { research_question: 'A precise question', actions: [], readings: [], outline: [], note: 'Check sources' };
function setup(fetch) {
  const nodes = new Map();
  const node = (id) => {
    if (!nodes.has(id)) nodes.set(id, { value: '', checked: false, hidden: false });
    return nodes.get(id);
  };
  const context = vm.createContext({ esc, $: node, fetch });
  vm.runInContext(code, context);
  return { context, node };
}
const response = (data) => ({ ok: true, json: async () => data });

test('student guidance escapes source and user text', () => {
  const { context } = setup();
  const html = context.studyGuideHtml({ ...guide, research_question: '<script>x</script>', actions: ['在导师复核区提交修订稿'],
    readings: [{ title: '<img>', role: '基础候选（经典地位待导师确认）', task: 'Read evidence' }] });
  assert.doesNotMatch(html, /<script>|<img>/);
  assert.match(html, /&lt;script&gt;/);
  assert.match(html, /经典地位待导师确认/);
  assert.doesNotMatch(html, /导师复核区/);
});

test('study guide ignores stale responses and only loads its own endpoint', async () => {
  let resolve;
  const calls = [];
  const env = setup((url) => {
    calls.push(url);
    return new Promise((done) => { resolve = done; });
  });
  const pending = env.context.loadStudyGuide({ run_id: 'old', papers: [] });
  vm.runInContext('learningSequence += 1', env.context);
  resolve(response(guide));
  await pending;
  assert.deepEqual(calls, ['/api/runs/old/study-guide']);
  assert.equal(env.node('studyGuideBody').innerHTML, undefined);
  assert.doesNotMatch(source, /reviewPanel|renderReviewEditor|submitReview|\/review\/export/);
});
