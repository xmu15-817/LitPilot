const {test}=require('node:test');
const assert=require('node:assert/strict');
const {readFileSync}=require('node:fs');
const {join}=require('node:path');
const vm=require('node:vm');
const {timing,processingBudget,summarize,matches,csvCell,parseGateQueries,gateOptions,reviewFailure}=require('../web/workbench.js');

test('stored budgets apply only in demonstration mode and survive switching back',()=>{
  assert.equal(processingBudget(true,'450'),450);
  assert.equal(processingBudget(false,'450'),null);
  assert.equal(processingBudget(false,null),null);
  assert.equal(processingBudget(true,'450'),450);
  for(const invalid of [null,'',0,'-1','1.5','3601','bad'])assert.equal(processingBudget(true,invalid),225);
  assert.equal(processingBudget(true,'30'),30);
  assert.equal(processingBudget(true,'3600'),3600);
});

test('the stale-stream safeguard preserves a long manual wait but stops an abandoned task clock',()=>{
  const source=readFileSync(join(__dirname,'../web/workbench.js'),'utf8');
  const clockSource=source.slice(source.indexOf('const STALE_MS ='),source.indexOf('    function updateProgress()'));
  const now=Date.parse('2026-12-04T10:00:00Z'),old=new Date(now-600000).toISOString();
  const context=vm.createContext({state:{runLive:true},events:[{node:'search',ts:old}],Date:class extends Date {static now(){return now;}},Workbench:{timing}});
  vm.runInContext(clockSource,context);
  assert.equal(context.liveNow(),false);
  context.state.runId='active-run';
  context.state.runHealth={runId:'active-run',checkedAt:now,status:'running'};
  assert.equal(context.liveNow(),true,'a successful task-status check keeps a quiet task clock running');
  context.state.runHealth={runId:'other-run',checkedAt:now,status:'running'};
  assert.equal(context.liveNow(),false,'health from another run must not affect this clock');
  context.state.runHealth=null;
  context.events.push({node:'planner',ts:old,detail:{gate:'queries',timeout_s:null}});
  assert.equal(context.liveNow(),true);
  context.events.push({node:'planner',ts:old,detail:{gate_resolved:'queries'}});
  assert.equal(context.liveNow(),false);
  context.events.push({node:'search',ts:new Date(now-1000).toISOString()});
  assert.equal(context.liveNow(),true);
  context.state.runLive=false;
  assert.equal(context.liveNow(),false);
});

test('direction selection freezes total and phase clocks across replay, then resumes without counting the wait',()=>{
  const base=Date.parse('2026-12-04T00:00:00Z');
  const event=(seq,node,seconds,detail={})=>({seq,node,ts:new Date(base+seconds*1000).toISOString(),detail});
  const events=[event(1,'planner',0),event(2,'planner',5,{gate:'queries',timeout_s:null})];
  for(const seconds of [6,60,600]) {
    assert.equal(timing([...events,events[1]],true,base+seconds*1000).seconds(base),5);
    assert.equal(summarize(events,true,base+seconds*1000)[0].seconds,5);
  }
  events.push(event(3,'planner',65,{gate_resolved:'queries',waited_s:60}));
  assert.equal(timing(events,true,base+68000).waiting,false);
  assert.equal(timing(events,true,base+68000).seconds(base),8);
  events.push(event(4,'fetch',70,{paper_id:'a'}),event(5,'done',80));
  assert.equal(timing(events,false,base+90000).seconds(base),20);
  assert.equal(summarize(events,false,base+90000)[0].seconds,10);
  assert.deepEqual(summarize(events,false,base+90000),summarize(events,false,base+900000));
});

test('historical gates resume on query confirmation or automatic direction and cancelled waits stop at completion',()=>{
  const base=Date.parse('2026-12-04T00:00:00Z');
  const event=(seconds,detail={},node='planner')=>({node,ts:new Date(base+seconds*1000).toISOString(),detail});
  const start=[event(0),event(4,{gate:'queries'})];
  for(const detail of [{queries:['q']},{direction:'技术',automatic:true}]) {
    assert.equal(timing([...start,event(34,detail)],true,base+40000).seconds(base),10);
  }
  assert.equal(timing([...start,event(34,{},'done')],false,base+999000).seconds(base),4);
  // Timing events and failed answer requests must leave the selection wait open.
  const unrelated=[...start,{...event(10,{queries:['q']}),tool:'timing'},event(11)];
  assert.equal(timing(unrelated,true,base+40000).waiting,true);
  assert.equal(timing(unrelated,true,base+40000).seconds(base),4);
});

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

test('critic after a draft table becomes active and parallel paper work remains visible',()=>{
  const start=Date.parse('2026-12-03T10:00:00Z');
  const event=(node,seconds,status='ok',paper_id)=>({node,status,ts:new Date(start+seconds*1000).toISOString(),detail:{paper_id}});
  const events=[event('table',0),event('critic',1,'warn','a')];
  let phases=summarize(events,true,start+4000);
  assert.equal(phases[3].state,'active');assert.equal(phases[4].state,'done');
  events.push(event('fetch',4,'info','b'),event('extract',5,'info','a'));
  phases=summarize(events,true,start+6000);
  assert.equal(phases[1].state,'active');assert.equal(phases[2].state,'active');
  events.push(event('extract',7,'ok','a'),event('verify',8,'ok','a'),event('extract',9,'info','b'));
  phases=summarize(events,true,start+10000);
  assert.equal(phases[1].state,'done');assert.equal(phases[2].state,'active');
  events.push(event('done',11));
  assert.ok(summarize(events,true,start+12000).every(p=>p.state!=='active'));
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
