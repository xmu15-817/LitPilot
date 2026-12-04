const {test}=require('node:test');
const assert=require('node:assert/strict');
const {recoveryNotice}=require('../web/workbench.js');

const sample=()=>({papers:Array.from({length:5},(_,i)=>({paper_id:String(i),status:'fetched'})),
  processing_progress:{version:1,completed_paper_ids:['0','1','2','2','unknown']},
  search_screening:{source_errors:['OpenAlex: RuntimeError: OpenAlex HTTP 429','EuropePMC: TimeoutError']}});

test('partial source failure is a warning and separates full text from completed extraction',()=>{
  const notice=recoveryNotice(sample(),{category:'network'});
  assert.equal(notice.severity,'warning');
  assert.equal(notice.title,'部分检索来源暂不可用');
  assert.match(notice.counts,/全文已取得 5 篇 · 抽取完成 3 篇 · 待处理 2 篇/);
  assert.equal(notice.pending,2);
  assert.match(notice.processingNote,/全文取得成功不代表抽取完成/);
  assert.deepEqual(notice.sources,[{name:'OpenAlex',reason:'请求被限流（HTTP 429）'},{name:'EuropePMC',reason:'查询超时'}]);
});

test('no papers with source failures remains an error with a distinct explanation',()=>{
  const notice=recoveryNotice({papers:[]},{category:'network'});
  assert.equal(notice.severity,'error');
  assert.equal(notice.title,'检索来源暂不可用');
  assert.match(notice.reason,/本轮未取得可用论文/);
  assert.doesNotMatch(notice.reason,/其他来源已取得/);
});

test('completed papers do not acquire a false pending reminder and records are deduplicated',()=>{
  const data=sample();data.papers.push(data.papers[0]);
  data.processing_progress.completed_paper_ids=['0','1','2','3','4'];
  const notice=recoveryNotice(data,{category:'network'});
  assert.equal(notice.pending,0);assert.equal(notice.processingNote,'');
  assert.match(notice.counts,/本轮论文 5 篇/);
});

test('legacy fields are reported as records without inventing a completion state',()=>{
  const data=sample();delete data.processing_progress;
  data.fields=[{paper_id:'0'},{paper_id:'1'},{paper_id:'1'}];
  const notice=recoveryNotice(data,{category:'network'});
  assert.equal(notice.completed,null);assert.equal(notice.pending,null);
  assert.match(notice.counts,/已有抽取记录 2 篇 · 完成状态未知/);
  assert.doesNotMatch(notice.counts,/抽取完成/);
});

test('quota interruption keeps error severity even with papers and omits upstream payload details',()=>{
  const data=sample();data.processing_progress.partial=true;
  data.processing_progress.message='模型额度不足，已保留部分结果';
  data.search_screening.source_errors=['OpenAlex: RuntimeError: HTTP 429 token=do-not-show','OpenAlex: RuntimeError: HTTP 429 token=do-not-show'];
  const notice=recoveryNotice(data,{category:'network'});
  assert.equal(notice.severity,'error');
  assert.equal(notice.title,'任务已中断，已保留部分结果');
  assert.match(notice.reason,/模型额度不足/);
  assert.equal(notice.sources.length,1);
  assert.doesNotMatch(JSON.stringify(notice),/do-not-show/);
});
