const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const source = readFileSync(join(__dirname, '../web/app.js'), 'utf8');
const helpers = source.slice(source.indexOf('const comparisonLabels ='), source.indexOf('/* ---------- 中栏：对比表与结论 ---------- */'));
const nodes = new Map();
const esc = (value) => String(value).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;');
const context = vm.createContext({ esc, $: (id) => { if (!nodes.has(id)) nodes.set(id, {}); return nodes.get(id); } });
vm.runInContext(helpers, context);

test('a metric has an independent quotation, page link and unverified context labels', () => {
  const html = context.metricEvidenceHtml({ name: 'EM', value: '80.1',
    evidence: { status: 'located', quote: 'We report 80.1 EM.', page: 2, table: 'Table 1', document_sha256: 'abc' } }, '/api/runs/run/papers/0/pdf');
  assert.match(html, /80\.1/);
  assert.match(html, /We report 80\.1 EM/);
  assert.match(html, /\/pdf#page=2/);
  assert.match(html, /语境待复核/);
  assert.match(html, /表号提示（未核验）/);
  assert.match(html, /数据划分/);
  assert.match(html, /尚未核验/);
});

test('legacy metric without evidence is never presented as verified', () => {
  const html = context.metricEvidenceHtml({ name: 'EM', value: '80.1' }, '');
  assert.match(html, /尚未核验/);
  assert.match(html, /页码未定位/);
  assert.doesNotMatch(html, /原文已定位·语境待复核/);
  assert.doesNotMatch(html, /href=/);
});

test('comparison limits expose missing conditions and do not announce a winner', () => {
  context.renderComparisons([{ metric: 'EM', paper_ids: ['a', 'b'], status: 'needs_review', reasons: ['评测协议未抽取完整'] }],
    [{ paper_id: 'a', title: 'Study A' }, { paper_id: 'b', title: 'Study B' }]);
  const html = nodes.get('comparability').innerHTML;
  assert.match(html, /Study A/);
  assert.match(html, /待复核/);
  assert.match(html, /评测协议未抽取完整/);
  assert.doesNotMatch(html, /优于|胜出|可以横向比/);
});

test('candidate questions display their basis and required verification steps', () => {
  const html = context.researchIdeasHtml([{ question: '统一条件后是否有差异？', basis: '仅本轮材料',
    paper_ids: ['a'], verification_steps: ['扩大检索', '回原文核验'] }], [{ paper_id: 'a', title: 'Study A' }]);
  assert.match(html, /待验证问题/);
  assert.match(html, /Study A/);
  assert.match(html, /扩大检索/);
  assert.match(html, /回原文核验/);
});

test('quotation, title and model text are HTML escaped', () => {
  const html = context.cellEvidenceHtml('<script>alert(1)</script>', { quote: '<img src=x onerror=alert(1)>', table: '<svg>' }, '');
  assert.doesNotMatch(html, /<script>|<img|<svg/);
  assert.match(html, /&lt;script&gt;/);
  assert.match(html, /&lt;img/);
});
