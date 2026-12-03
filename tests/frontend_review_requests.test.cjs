const {test}=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const {readFileSync}=require('node:fs');
const {join}=require('node:path');
const Workbench=require('../web/workbench.js');
const source=readFileSync(join(__dirname,'../web/app.js'),'utf8');
const failure={ok:false,status:503,json:async()=>({detail:'暂时不可用'})};
const success={ok:true,json:async()=>({run_id:'new-a'})};

function setup(fetch,kind='gate') {
  const a={id:'a',runs:[]},b={id:'b',runs:[{runId:'run-b'}]},calls=[];let active=a;
  const elements=new Map();
  const element=id=>{
    if(!elements.has(id))elements.set(id,{hidden:false,disabled:false,value:id==='gateKeywords'?'custom keywords':'5',checked:false,
      focus(){},setCustomValidity(){},reportValidity(){return true;}});
    return elements.get(id);
  };
  const state={module:'review',sessionId:'a',runId:'run-a',runLive:true,sessions:{review:[a,b]},reviewStarts:new Map()};
  const context=vm.createContext({state,Date,Error,AbortSignal,Workbench,document:{querySelectorAll:()=>[]},
    $:element,fetch,window:{processingBudgetSeconds:()=>null},activeSession:()=>active,
    clearInterval(){},saveSessions(){},renderModules(){},renderRuns(){},stopStepClock(){},startStepClock(){},
    syncRunButtons(){},showView(){},resetStage(){},
    setSessionLive(s,runId,live,paused){s.live={runId,live,paused};},
    closeGate(){element('gatePanel').hidden=true;},
    pushEvent:e=>calls.push(['event',e]),notify:(...args)=>calls.push(['notify',...args]),
    stopWith:e=>calls.push(['stop',e]),listen:id=>calls.push(['listen',id]),
    whyFailed:e=>typeof e==='string'?e:e?.message,whyHttp:s=>'HTTP '+s,
  });
  const code=kind==='gate'?source.slice(source.indexOf('async function answerGate('),source.indexOf('/* ---------- 每个会话'))
    :source.slice(source.indexOf('async function startRun('),source.indexOf('function stopWith('));
  vm.runInContext(code,context);
  return {context,state,a,b,calls,element,switchSession(){active=b;state.sessionId='b';state.runId='run-b';}};
}

for(const [name,reply] of [['HTTP error',()=>Promise.resolve(failure)],['network error',()=>Promise.reject(Error('network down'))]]) {
  test(`failed query confirmation retains the direction panel and input after ${name}`,async()=>{
    const env=setup(reply);
    await env.context.answerGate();
    assert.equal(env.element('gatePanel').hidden,false);
    assert.equal(env.element('gateKeywords').value,'custom keywords');
    assert.equal(env.element('gateKeywords').disabled,false);
  });
}

test('a late confirmation failure cannot write into another session',async()=>{
  let release;const env=setup(()=>new Promise(r=>{release=r;}));
  const task=env.context.answerGate();env.switchSession();release(failure);await task;
  assert.equal(env.calls.length,0);
});

test('repeated confirmation clicks share one pending request',async()=>{
  let release,posts=0;const env=setup(()=>{posts++;return new Promise(r=>{release=r;});});
  const first=env.context.answerGate();const second=env.context.answerGate();
  assert.equal(posts,1);
  release(success);await Promise.all([first,second]);
  assert.equal(env.element('gatePanel').hidden,true);
});

test('a review start arriving after a session switch belongs to its original session',async()=>{
  let release;const env=setup(()=>new Promise(r=>{release=r;}),'start');
  const task=env.context.startRun('Topic A');env.switchSession();release(success);await task;
  assert.equal(env.a.runs[0]?.runId,'new-a');
  assert.equal(env.b.runs.length,1);assert.equal(env.state.runId,'run-b');
  assert.equal(env.calls.some(c=>c[0]==='listen'),false);
});

test('a late review start failure does not stop the newly selected session',async()=>{
  let release;const env=setup(()=>new Promise(r=>{release=r;}),'start');
  const task=env.context.startRun('Topic A');env.switchSession();release(failure);await task;
  assert.equal(env.calls.some(c=>c[0]==='stop'),false);
  assert.equal(env.state.runId,'run-b');
});

test('continuous review start clicks create one run and one history entry',async()=>{
  let release,posts=0;const env=setup(()=>{posts++;return new Promise(r=>{release=r;});},'start');
  const first=env.context.startRun('Topic A');const second=env.context.startRun('Topic A');
  assert.equal(posts,1);release(success);await Promise.all([first,second]);
  assert.equal(env.a.runs.length,1);
});

test('a failed review start releases the guard so the same session can retry',async()=>{
  let attempts=0;const env=setup(()=>++attempts===1?Promise.reject(Error('offline')):Promise.resolve(success),'start');
  await env.context.startRun('Topic A');
  assert.equal(env.state.reviewStarts.size,0);
  await env.context.startRun('Topic A');
  assert.equal(attempts,2);assert.equal(env.a.runs.length,1);
});

test('two sessions can start independently and receive responses out of order',async()=>{
  const replies=new Map();const env=setup((url,options)=>new Promise(r=>replies.set(JSON.parse(options.body).topic,r)),'start');
  const first=env.context.startRun('Topic A');env.switchSession();
  const second=env.context.startRun('Topic B');
  replies.get('Topic B')({ok:true,json:async()=>({run_id:'new-b'})});await second;
  replies.get('Topic A')(success);await first;
  assert.equal(env.a.runs[0].runId,'new-a');assert.equal(env.b.runs[0].runId,'new-b');
  assert.equal(env.state.runId,'new-b');
  assert.deepEqual(env.calls.filter(c=>c[0]==='listen'),[['listen','new-b']]);
  assert.equal(env.state.reviewStarts.size,0);
});
