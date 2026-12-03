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

test('cited and unattributed values are clues and missing fields have explicit reasons', () => {
  const html = context.metricsHtml({ supplement_status: 'completed',
    missing_reasons: { metrics: { message: '只有引用成果，不等于作者未报告' } },
    metrics: [{ name: 'accuracy', value: '95', result_origin: 'cited_work', origin_version: 3, origin_status: 'confirmed', cited_source: '<Smith>', origin_evidence: { quote: 'Smith reports 95 accuracy.' } }] }, '');
  assert.match(html, /引用他人成果/);
  assert.match(html, /数值线索/);
  assert.match(html, /不参加作者原创实验的直接比较/);
  assert.match(html, /已完成一次定向补抽/);
  assert.match(html, /不等于作者未报告/);
  assert.match(html, /&lt;Smith&gt;/);
});

test('background material is separated from empirical and unknown papers', () => {
  assert.equal(context.isBackground({ paper_type: 'survey' }), true);
  assert.equal(context.isBackground({ paper_type: 'theory' }), true);
  assert.equal(context.isBackground({ paper_type: 'empirical' }), false);
  assert.equal(context.isBackground({}), false);
  assert.match(context.paperTypeHtml({ paper_type: 'unknown' }), /类型待确认/);
});

test('pending values remain visible and are not labelled as missing', () => {
  const html = context.metricsHtml({ metrics: [{ name: 'EM', value: '80.1', numeric_quote_located: true, result_origin: 'unknown' }] }, '');
  assert.match(html, /已抽取 1 条数值/);
  assert.match(html, /数值引句已定位 1 条/);
  assert.match(html, /待确认 1 条/);
  assert.doesNotMatch(html, /未建立原创实验指标/);
});

test('an old own label is pending and linked provenance is escaped', () => {
  const html = context.metricsHtml({ metrics: [{ name: 'EM', value: '80.1', result_origin: 'own_experiment',
    origin_chain: [{ role: 'setup', evidence: { quote: '<script>bad</script>' } }] }] }, '');
  assert.match(html, /归属确认 0 条/);
  assert.match(html, /实验设置/);
  assert.match(html, /&lt;script&gt;/);
  assert.doesNotMatch(html, /<script>/);
});

test('run counters distinguish new rates, historical definitions and not applicable', () => {
  const code = source.slice(source.indexOf('function metricsRows('), source.indexOf('function papersHtml('));
  vm.runInContext(code, context);
  const html = context.metricsRows({ field_definition_version: 3, field_completeness: 1,
    field_location_rate: 1, experiment_ready_rate: 0, field_papers_total: 1,
    metric_counts: { extracted: 19, located: 19, origin_confirmed: 0, cited: 0, pending: 19 } });
  assert.match(html, /字段填充率/);
  assert.match(html, /100% \/ 0%/);
  assert.match(html, /0 \/ 0 \/ 19/);
  assert.match(context.metricsRows({ field_completeness: .2 }), /旧口径/);
  assert.match(context.metricsRows({ field_definition_version: 3, field_papers_total: 0 }), /不适用/);
});

test('screening shows underfilled coverage and escapes exclusion reasons', () => {
  context.renderScreening({ candidates: 15, kept: 2, selected: 2, coverage_note: '不足 5 篇',
    excluded: [{ title: '<AGI>', reason: '缺少视觉分析研究对象' }], source_errors: ['arXiv 超时'] }, []);
  const html = nodes.get('searchScreening').innerHTML;
  assert.match(html, /15 篇候选 → 2 篇满足主题 → 2 篇入选/);
  assert.match(html, /不足 5 篇/);
  assert.match(html, /arXiv 超时/);
  assert.match(html, /&lt;AGI&gt;/);
  context.renderScreening({}, []);
  assert.equal(nodes.get('searchScreening').hidden, true);
});

test('result rendering routes survey rows to the background table with their own fields', () => {
  const resultCode = source.slice(source.indexOf('function renderResults('), source.indexOf('function fillList('));
  context.state = { events: 0 };
  context.document = { querySelectorAll: () => [] };
  context.renderStageTimings = () => {};
  context.showAsk = () => {};
  context.loadStudyGuide = () => {};
  vm.runInContext(resultCode, context);
  context.renderResults({ run_id: 'test', papers: [], table: [
    { paper_id: 's', title: 'Survey paper', paper_type: 'survey', review_scope: 'Scope marker', taxonomy: 'Taxonomy marker', key_findings: 'Finding marker', metrics: [], worst_level: 'D' },
    { paper_id: 'e', title: 'Experimental paper', paper_type: 'empirical', method: 'Method marker', metrics: [], worst_level: 'D' },
  ] });
  assert.match(nodes.get('backgroundBody').innerHTML, /Survey paper/);
  assert.match(nodes.get('backgroundBody').innerHTML, /Scope marker/);
  assert.match(nodes.get('backgroundBody').innerHTML, /Taxonomy marker/);
  assert.doesNotMatch(nodes.get('tbody').innerHTML, /Survey paper/);
  assert.match(nodes.get('tbody').innerHTML, /Experimental paper/);
  assert.equal(nodes.get('backgroundPanel').hidden, false);
});

test('empty results expose database failure and a successful next run clears it', () => {
  context.state = { events: 0, conclusion: true };
  context.renderResults({ run_id: 'failed', papers: [], table: [], search_screening: {
    candidates: 0, kept: 0, selected: 0, failure_reason: '网络连接失败，请重试', source_errors: ['OpenAlex: ConnectError']
  } });
  assert.match(nodes.get('experimentHint').textContent, /网络连接失败/);
  assert.match(nodes.get('conclusion').textContent, /检索未完成/);
  assert.doesNotMatch(nodes.get('conclusion').textContent, /0 篇论文的结论/);
  context.renderResults({ run_id: 'recovered', papers: [], table: [{ paper_id: 'a', title: 'Study', metrics: [], used_in_conclusion: true }] });
  assert.doesNotMatch(nodes.get('conclusion').textContent, /检索未完成|网络连接失败/);
});

test('expanded-topic material is separated and scope labels are escaped',()=>{
  context.renderResults({run_id:'scoped',topic:'原题',search_topic:'更宽主题',papers:[],scope_history:[{added_count:1,retained_count:1,reused_count:1}],table:[
    {paper_id:'a',title:'Original paper',paper_type:'empirical',method:'Original',metrics:[],worst_level:'A',used_in_conclusion:true},
    {paper_id:'b',title:'Background paper',paper_type:'empirical',method:'Background',metrics:[],worst_level:'A',scope_role:'background',scope_note:'<img src=x>',used_in_conclusion:false}
  ]});
  assert.doesNotMatch(nodes.get('tbody').innerHTML,/Background paper/);
  assert.match(nodes.get('scopeBody').innerHTML,/Background paper/);
  assert.match(nodes.get('scopeBody').innerHTML,/&lt;img src=x&gt;/);
  assert.equal(nodes.get('expandedScopePanel').hidden,false);
  assert.match(nodes.get('scopeSummary').textContent,/原题.*更宽主题/);
});

test('topic map links real materials, escapes text, and blocks unsafe URLs', () => {
  const html = context.topicMapHtml({ axes: [{ label: '<img>', question: 'How?', terms: ['test'], count: 1,
    representatives: [{ title: 'Source', url: 'javascript:alert(1)' }] }] });
  assert.match(html, /&lt;img&gt;/);
  assert.match(html, /覆盖仍有限/);
  assert.doesNotMatch(html, /javascript:|<img>/);
});

test('beginner comparison labels interpretation and opens its own PDF evidence', () => {
  const html = context.beginnerSummaryHtml({ version: 1, sections: { disagreements: [{ text: '<explanation>', kind: 'interpretation', claim_ids: ['c'] }] } },
    { run_id: 'r', papers: [{ paper_id: 'p', title: 'A paper', pdf_path: 'exists' }], claims: [{ claim_id: 'c', paper_id: 'p', text: 'Result', evidence: { quote: 'Real quote', page: 3 } }] });
  assert.match(html, /可能解释，待核对/);
  assert.match(html, /&lt;explanation&gt;/);
  assert.match(html, /Real quote/);
  assert.match(html, /\/api\/runs\/r\/papers\/0\/pdf#page=3/);
  assert.equal(context.beginnerSummaryHtml({}, {}), '');
});

test('compact reading layout preserves expanded text and separates background from route comparisons', () => {
  const html = context.beginnerSummaryHtml({ version: 1, sections: {
    concepts: [{ text: '概念：' + '概念说明'.repeat(50) + '保留末尾内容', claim_ids: ['a', 'b'] }],
    routes: [{ text: '研究发现', paper_ids: ['p', 'background'], claim_ids: ['a', 'b'] }]
  } }, { topic: '<topic>', run_id: 'r', table: [
    { paper_id: 'p', title: 'Original paper', task: 'Specific task', dataset: 'Data', limitation: 'Limited sample' },
    { paper_id: 'background', title: 'Excluded background', scope_role: 'background' }
  ], papers: [{ paper_id: 'p', title: 'Original paper' }], claims: [
    { claim_id: 'a', paper_id: 'p', evidence: { quote: 'First quote' } },
    { claim_id: 'b', paper_id: 'p', evidence: { quote: 'Second quote' } }
  ] });
  assert.match(html, /主题概览/);
  assert.match(html, /&lt;topic&gt;/);
  assert.match(html, /展开说明/);
  assert.match(html, /保留末尾内容/);
  assert.match(html, /依据 · 1 篇/);
  assert.match(html, /Specific task/);
  assert.match(html, /Limited sample/);
  assert.doesNotMatch(html, /Excluded background/);
});
