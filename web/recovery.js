/* Explicit scope changes: preview -> confirmation -> incremental follow-up run. */
document.addEventListener('DOMContentLoaded',()=>{
  const el=id=>document.getElementById(id);
  const safe=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  let data=null,info=null,epoch=0,busy=false,choice=null;
  const labels={time_budget:'本轮已收尾，部分材料待补充',network:'数据库连接异常',no_results:'当前条件没有找到候选',year_window:'当前年份范围内材料不足',filtered_out:'候选未通过原题相关性筛选',fulltext:'部分相关论文未取得全文',invalid_query:'检索式格式需要调整',too_few:'相关材料数量不足',complete:'本轮材料已更新'};
  const yearsText=n=>Number(n)===0?'不限年份':`近 ${n??5} 年`;
  const wrap=(name,after)=>{const base=window[name];window[name]=function(...args){const value=base.apply(this,args);after(...args);return value;};};
  const panel=el('recoveryPanel'),content=el('recoveryContent'),toggle=el('recoveryToggle');
  const center=document.querySelector('main.center');
  function setExpanded(expanded){
    content.hidden=!expanded;
    toggle.setAttribute('aria-expanded',String(expanded));
    toggle.textContent=expanded?'收起':'展开';
    center.classList.toggle('recovery-open',!panel.hidden&&expanded);
  }
  toggle.addEventListener('click',()=>setExpanded(content.hidden));
  el('retryPending').addEventListener('click',()=>submit('pending',{}));
  function hide(){panel.hidden=true;center.classList.remove('recovery-open');}
  function reset(){epoch++;data=null;info=null;choice=null;hide();setExpanded(true);}
  wrap('resetStage',reset);wrap('applySession',reset);wrap('syncRunButtons',()=>{if(state.runLive)hide();});
  wrap('renderResults',result=>load(result));
  async function load(result){
    const ticket=++epoch;data=result;info=result.recovery?.version?result.recovery:null;choice=null;
    if(!info){try{const r=await fetch(`/api/runs/${encodeURIComponent(result.run_id)}/recovery`);if(r.ok){const value=await r.json();if(ticket!==epoch)return;info=value;}}catch{}}
    if(info&&result.execution_budget?.partial)info={...info,category:'time_budget',needs_attention:true,reason:'本轮达到时间预算，已保留当前材料。可按原条件继续处理，复用已经完成的论文抽取。'};
    if(ticket!==epoch||state.module!=='review'||state.runId!==result.run_id)return;
    el('retryPending').disabled=!info?.can_supplement;
    if(!info || (!info.needs_attention&&!(result.scope_history||[]).length)){hide();return;}
    if(localStorage.getItem(`litpilot.recovery.finished.${result.run_id}`)==='1'){hide();return;}
    render();
  }
  function render(){
    if(!data||!info)return;const p=info.proposals||{},network=['network','fulltext','invalid_query','time_budget'].includes(info.category);
    const notice=Workbench.recoveryNotice(data,info);
    panel.hidden=false;setExpanded(!content.hidden);
    panel.dataset.severity=notice.severity;
    el('recoveryTitle').textContent=notice.title||labels[info.category]||'调整条件后继续补搜';
    const years=data.recent_years??5,last=(data.scope_history||[]).at(-1);
    content.innerHTML=`<p class="recovery-reason">${safe(notice.reason)}</p><p class="recovery-counts">${safe(notice.counts)}</p>${notice.sources.length?`<ul class="recovery-sources" aria-label="未成功返回的检索来源">${notice.sources.map(s=>`<li><strong>${safe(s.name)}</strong>：${safe(s.reason)}</li>`).join('')}</ul>`:''}${notice.processingNote?`<p class="recovery-processing">${safe(notice.processingNote)}</p>`:''}<p class="hint">原题：${safe(data.topic)} · 当前检索：${safe(data.search_topic||data.topic)} · ${safe(yearsText(years))} · 已补搜 ${info.attempt||0}/${info.max_attempts||3} 轮</p>${last?`<p class="scope-summary">本轮新增 ${last.added_count} 篇，保留 ${last.retained_count} 篇，复用抽取 ${last.reused_count} 篇；背景材料 ${info.background_count||0} 篇。</p>`:''}
      ${info.can_supplement?`<div class="recovery-actions">${notice.pending>0?'<button class="btn btn--secondary" data-pending type="button">继续处理待完成论文</button>':''}<button class="btn btn--secondary" data-retry type="button">${info.category==='fulltext'?'重试全文获取':'按原条件重试'}</button><button class="btn btn--secondary" data-upload type="button">上传已确认相关的 PDF</button></div>${network?'<details class="recovery-alternatives"><summary>查看范围调整选项</summary>':''}<div class="recovery-cards"><button type="button" class="recovery-choice" data-kind="years" ${Number(years)===0?'disabled':''}><strong>扩大年份</strong><span>${safe(yearsText(years))} → ${safe(yearsText(p.years))}，保留研究主题。</span></button><button type="button" class="recovery-choice" data-kind="keywords"><strong>扩展关键词</strong><span>检查同义词与英文表达，确认新增检索式。</span></button><button type="button" class="recovery-choice" data-kind="topic"><strong>扩大主题</strong><span>${p.topic?`建议：${safe(p.topic)}`:'填写你希望扩大到的研究主题'}；背景材料单列。</span></button></div>${network?'</details>':''}<div id="recoveryEditor" class="recovery-editor" hidden></div>`:'<p class="recovery-limit">已连续补搜三轮，请先阅读现有材料，上传相关 PDF 后重新组织研究，或新建一个研究问题。</p>'}
      <p class="hint">${safe(info.scope_note)} 每次补搜最多新增 3 篇；已完成抽取的论文会复用，失败论文可以重试。</p><button class="btn btn--ghost" data-finish type="button">用现有材料结束本轮调整</button>`;
    content.querySelectorAll('[data-kind]').forEach(b=>b.onclick=()=>edit(b.dataset.kind));
    content.querySelector('[data-retry]')?.addEventListener('click',()=>submit('retry',{}));
    content.querySelector('[data-pending]')?.addEventListener('click',()=>submit('pending',{}));
    content.querySelector('[data-upload]')?.addEventListener('click',()=>{el('uploadBtn').click();notify('上传完成后，点“按原条件重试”或“重试全文获取”，保留已有论文一起处理。');});
    content.querySelector('[data-finish]').onclick=()=>{localStorage.setItem(`litpilot.recovery.finished.${data.run_id}`,'1');hide();notify('已保留当前材料，可继续查看结果和日志。');};
  }
  function edit(kind){
    choice=kind;const box=el('recoveryEditor'),p=info.proposals||{};box.hidden=false;
    el('recoveryContent').querySelectorAll('[data-kind]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.kind===kind)));
    if(kind==='years'){const values=[...new Set([p.years,0])];box.innerHTML=`<label for="recoveryYears">选择新的年份范围</label><select id="recoveryYears">${values.map(n=>`<option value="${Number(n)}">${safe(yearsText(n))}</option>`).join('')}</select><p class="hint">研究主题保持「${safe(data.topic)}」，只改变检索年份。</p>`;}
    if(kind==='keywords')box.innerHTML=`<label for="recoveryQueries">确认扩展后的检索式（每行一条，最多6条）</label><textarea id="recoveryQueries" rows="3" maxlength="12000">${safe((p.queries||[]).join('\n'))}</textarea><p class="hint">新增词线索：${safe((p.terms||[]).join(' · ')||'可以填写同义词或英文表述')}。仍按原题筛选，不把只命中宽泛词的材料凑入结果。</p>`;
    if(kind==='topic')box.innerHTML=`<label for="recoveryTopic">更宽的主题（请先核对改动）</label><input id="recoveryTopic" maxlength="200" value="${safe(p.topic||'')}" placeholder="填写更宽但仍相关的研究主题" /><p class="hint">原题：${safe(data.topic)}。更宽主题的新增材料先检查与原题的关系，未满足原题约束的单列为背景。</p>`;
    const button=document.createElement('button');button.className='btn btn--secondary';button.textContent='确认调整并补搜';button.onclick=()=>{const body={};if(kind==='years')body.recent_years=Number(el('recoveryYears').value);if(kind==='topic'){body.topic=el('recoveryTopic').value.trim();if(!body.topic){notify('请填写更宽的主题');el('recoveryTopic').focus();return;}}if(kind==='keywords'){body.queries=Workbench.parseGateQueries(el('recoveryQueries').value);if(!body.queries.length||body.queries.length>6){notify('请填写1至6条完整检索式');return;}}submit(kind,body);};box.append(button);
  }
  async function submit(kind,changes){
    if(busy||!data||!info?.can_supplement)return;const parent=data,owner=activeSession(),sessionId=state.sessionId;
    const difference=kind==='years'?`${yearsText(parent.recent_years??5)} → ${yearsText(changes.recent_years)}`:kind==='topic'?`主题「${parent.search_topic||parent.topic}」→「${changes.topic}」`:kind==='keywords'?`检索式更新为：\n${changes.queries.join('\n')}`:kind==='pending'?'保留本轮候选，只处理待完成的论文，复用已完成抽取。':'条件不变，重试本轮失败步骤。';
    busy=true;
    try{
      const confirmation=kind==='pending'?`继续处理待完成论文？\n原题：${parent.topic}\n${difference}\n本次不新增候选论文。`:`确认补搜？\n原题：${parent.topic}\n${difference}\n保留已有 ${parent.papers.length} 篇，最多新增3篇，已完成抽取的论文会复用。\n扩展主题中的背景材料单列；不会自动继续扩大范围。`;
      if(!await askConfirmation(confirmation))return;
      if(!state.sessions.review.includes(owner))return;
      const body={kind,...changes,additional_limit:3,demo_mode:el('faultToggle').checked,processing_budget_s:window.processingBudgetSeconds?.(),uploads:(owner.uploads||[]).map(u=>u.paper)};
      const key=`litpilot.recovery.pending.${parent.run_id}`,signature=JSON.stringify(body);let previous;
      try{previous=JSON.parse(localStorage.getItem(key)||'null');}catch{}
      body.request_id=previous?.signature===signature?previous.request_id:crypto.randomUUID();
      localStorage.setItem(key,JSON.stringify({signature,request_id:body.request_id}));
      el('recoveryContent').querySelectorAll('button').forEach(b=>b.disabled=true);
      el('retryPending').disabled=true;
      const r=await fetch(`/api/runs/${encodeURIComponent(parent.run_id)}/supplement`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
      const response=await r.json();if(!r.ok){if(r.status<500)localStorage.removeItem(key);throw Error(response.detail||'补搜启动失败');}
      localStorage.removeItem(key);owner.runs=owner.runs||[];
      if(!owner.runs.some(r=>r.runId===response.run_id))owner.runs.unshift({runId:response.run_id,at:Date.now(),topic:parent.topic,parentRunId:parent.run_id});
      owner.view='steps';owner.runId=response.run_id;setSessionLive(owner,response.run_id,true,false);saveSessions();renderModules();
      if(state.module!=='review'||state.sessionId!==sessionId||state.runId!==parent.run_id)return;
      resetStage();state.runId=response.run_id;state.runLive=true;state.paused=false;showView('steps');startStepClock();syncRunButtons();renderRuns();listen(response.run_id);
    }catch(e){notify(e.message,{error:true});if(data?.run_id===parent.run_id)render();}
    finally{busy=false;el('retryPending').disabled=!info?.can_supplement;}
  }
});
