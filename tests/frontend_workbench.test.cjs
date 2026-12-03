const {test}=require('node:test');
const assert=require('node:assert/strict');
const {readFileSync}=require('node:fs');
const {join}=require('node:path');
const {summarize,matches,csvCell,parseGateQueries,gateOptions,reviewFailure}=require('../web/workbench.js');

test('a finished trace with failed search is a failure, while a recovered search with results remains successful',()=>{
  const events=[{node:'search',tool:'search_papers',status:'error',detail:{reason:'21篇候选被筛除'}},{node:'search',tool:'search_papers',status:'error',detail:{source:'failed',papers:[]}},{node:'done',status:'ok'}];
  assert.equal(reviewFailure(events,null),'21篇候选被筛除');
  assert.equal(reviewFailure(events,{table:[],search_screening:{failure_reason:'筛选失败'}}),'筛选失败');
  assert.equal(reviewFailure(events,{table:[{paper_id:'a'}]}),'');
  assert.equal(reviewFailure([...events.slice(0,-1),{node:'search',tool:'search_papers',status:'ok',detail:{source:'OpenAlex',papers:[{}]}},events.at(-1)],null),'');
  assert.equal(reviewFailure(events.slice(0,-1),null),'');
});

test('custom keywords accept Chinese semicolons and newlines, preserve query phrases and detect over-limit input',()=>{
  assert.deepEqual(parseGateQueries('  自动驾驶 行人检测； motion planning\nMotion   Planning ; 安全性, 可靠性\r\n'),['自动驾驶 行人检测','motion planning','安全性, 可靠性']);
  assert.deepEqual(parseGateQueries(' ;；\n '),[]);
  assert.equal(parseGateQueries('1;2;3;4;5;6;7').length,7);
});
test('direction descriptions follow labels rather than array position and unmatched directions do not inherit another explanation',()=>{
  const options=gateOptions({directions:['安全性','伦理','技术'],topic_map:{axes:[{label:'技术',question:'感知与控制',terms:['perception']},{label:'安全性',question:'如何验证可靠性',count:3}]}});
  assert.equal(options[0].question,'如何验证可靠性');assert.equal(options[1].question,undefined);assert.equal(options[2].question,'感知与控制');
});

test('parallel paper events count unique papers, deduplicate SSE replay and keep forward progress',()=>{
  const base=Date.parse('2026-12-02T10:00:00Z');
  const event=(seq,node,seconds,paper)=>({seq,node,ts:new Date(base+seconds*1000).toISOString(),status:'ok',detail:{paper_id:paper}});
  const events=[event(1,'search',0),event(2,'parse',2,'a'),event(3,'extract',3,'a'),event(4,'parse',4,'b'),event(5,'extract',5,'b'),event(6,'verify',6,'a')];
  const phases=summarize([...events,events[2]],true,base+9000);
  assert.equal(phases[1].count,2);assert.equal(phases[2].count,2);assert.equal(phases[3].state,'active');assert.equal(phases[3].seconds,3);assert.equal(phases[4].state,'pending');
  assert.doesNotThrow(()=>summarize([...events,{node:'extract',detail:{papers:3}}],true));
});
test('live phase clock advances between parallel tool completions and freezes on replay',()=>{
  const start=Date.parse('2026-12-03T01:12:15Z');
  const event=(seq,node,offset,details={})=>({seq,node,ts:new Date(start+offset*1000).toISOString(),...details});
  const events=[event(1,'planner',0),event(2,'search',4,{tool:'timing',title:'耗时：OpenAlex 4 秒'})];
  assert.equal(summarize(events,true,start+9000)[0].seconds,9);
  events.push(event(3,'search',10,{tool:'timing',title:'耗时：arXiv 10 秒'}));
  assert.equal(summarize(events,true,start+11000)[0].seconds,11);
  events.push(event(4,'fetch',12),event(5,'done',15));
  assert.equal(summarize(events,true,start+60000)[0].seconds,12);
  assert.deepEqual(summarize(events,false,start+60000),summarize(events,false,start+120000));
});
test('completed progress stops wall clock and preserves warnings',()=>{
  const events=[{node:'extract',status:'warn',ts:'2026-12-02T10:00:00Z'},{node:'done',status:'ok',ts:'2026-12-02T10:00:05Z'}];
  assert.equal(summarize(events,false,Date.now())[2].state,'warn');assert.equal(summarize(events,false,Date.now())[2].seconds,5);
  assert.ok(summarize(events,true).every(p=>p.state!=='active'));
});
test('worker progress and memory writes do not extend retrieval into the reading phase',()=>{
  const start=Date.parse('2026-12-03T10:00:00Z');
  const event=(node,seconds,extra={})=>({node,ts:new Date(start+seconds*1000).toISOString(),...extra});
  const events=[event('planner',0),event('search',5),event('fetch',10),
    event('extract',20),event('planner',30,{detail:{paper_id:'second'}}),
    event('fetch',31),event('verify',50),event('table',55),
    event('memory',56,{title:'写入记忆：2 条论文要点已入长期记忆库'}),event('done',60)];
  const phases=summarize(events,false,start+100000);
  assert.equal(phases[0].seconds,10);
  assert.ok(phases[1].seconds>0);
  assert.ok(phases[2].seconds>0);
  assert.equal(phases[4].seconds,5);
});
test('table filters intersect and recent five years exclude unknown and future publication dates',()=>{
  const row={worst_level:'A',used_in_conclusion:true,year:2022};
  assert.equal(matches(row,{grade:true,located:true,recent:true},2026),true);
  for(const changed of [{worst_level:'B'},{used_in_conclusion:false},{year:2021},{year:null},{year:2027}])assert.equal(matches({...row,...changed},{grade:true,located:true,recent:true},2026),false);
});
test('CSV export escapes quotes, line breaks and spreadsheet formulas',()=>{
  assert.equal(csvCell('a,"b"\nc'),'"a,""b""\nc"');assert.equal(csvCell('=HYPERLINK("x")'),'"\'=HYPERLINK(""x"")"');assert.equal(csvCell(null),'""');
});
test('page IDs remain unique and equal the reviewed DOM contract',()=>{
  const html=readFileSync(join(__dirname,'../web/app.html'),'utf8');const ids=[...html.matchAll(/id="([A-Za-z0-9_-]+)"/g)].map(m=>m[1]);
  assert.equal(new Set(ids).size,ids.length);assert.deepEqual(ids.sort(),JSON.parse(readFileSync(join(__dirname,'fixtures/app_ids.json'),'utf8')));
  for(const id of ['runBtn','endBtn','trace','runs','phaseProgress','rightPane'])assert.ok(ids.includes(id));
});
