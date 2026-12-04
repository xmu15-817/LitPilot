/* Interaction adapters. Retrieval, streaming and extraction stay in app.js. */
const Workbench = (() => {
  const phases = ['检索', '解析', '抽取', '核对', '成表'];
  function phaseOf(node, event = {}) {
    if (node === 'planner' && event.detail?.paper_id) return null;
    if (node === 'memory' && /写入记忆/.test(event.title || '')) return 4;
    return {planner:0,search:0,memory:0,fetch:1,parse:1,extract:2,verify:3,critic:3,table:4,synth:4,done:4}[node] ?? null;
  }
  function timing(events, live, now = Date.now()) {
    const intervals = [], seen = new Set(); let waitingAt = null, lastAt = now, terminal = false;
    for (const ev of events) {
      if (ev.seq && seen.has(ev.seq)) continue;
      if (ev.seq) seen.add(ev.seq);
      const at = Date.parse(ev.ts) || ev.receivedAt || now, detail = ev.detail || {};
      lastAt = at;
      if (detail.gate === 'queries') waitingAt ??= at;
      else if (waitingAt !== null && (detail.gate_resolved === 'queries' || ev.node === 'done'
        || (ev.tool !== 'timing' && (detail.queries || detail.direction || detail.automatic)))) {
        intervals.push([waitingAt, Math.max(waitingAt, at)]); waitingAt = null;
      }
      terminal ||= ev.node === 'done';
    }
    const end = live && !terminal ? now : lastAt;
    const waiting = waitingAt !== null && live && !terminal;
    if (waitingAt !== null) intervals.push([waitingAt, Math.max(waitingAt, end)]);
    const seconds = (start, until = end) => {
      if (start == null || !Number.isFinite(until)) return 0;
      const excluded = intervals.reduce((sum,[a,b]) => sum + Math.max(0, Math.min(b,until)-Math.max(a,start)),0);
      return Math.max(0, (until-start-excluded)/1000);
    };
    return {waiting, end, seconds};
  }
  function processingBudget(demoMode, storedSeconds) {
    if (!demoMode) return null;
    const seconds = Number(storedSeconds);
    return Number.isInteger(seconds) && seconds >= 30 && seconds <= 3600 ? seconds : 225;
  }
  function summarize(events, live, now = Date.now()) {
    const clock = timing(events, live, now);
    const result = phases.map(label => ({label, first:null,last:null,papers:new Set(),warn:false,seen:false}));
    const seen = new Set(), pending = new Map(); let terminal = false, current = 0;
    for (const ev of events) {
      if (ev.seq && seen.has(ev.seq)) continue;
      if (ev.seq) seen.add(ev.seq);
      terminal ||= ev.node === 'done';
      const i = phaseOf(ev.node, ev); if (i === null) continue;
      if (ev.tool !== 'timing') current = i;
      const paperId = ev.detail?.paper_id;
      if (ev.detail?.partial) pending.clear();
      if (paperId && ev.tool !== 'timing') {
        if (ev.node === 'fetch' && ev.status === 'info') pending.set(paperId, 1);
        if (ev.node === 'extract' && ev.status === 'info') pending.set(paperId, 2);
        if (ev.node === 'critic' && ev.status === 'warn' && !ev.detail?.skipped_retry) pending.set(paperId, 3);
        if (['extract', 'verify'].includes(ev.node) && ['ok', 'warn', 'retry', 'error'].includes(ev.status) && !(ev.status === 'retry' && ev.detail?.reason)) pending.delete(paperId);
        if (ev.node === 'critic' && (['ok', 'error'].includes(ev.status) || ev.detail?.skipped_retry)) pending.delete(paperId);
        if (ev.node === 'fetch' && ev.status === 'error') pending.delete(paperId);
      }
      const p = result[i], at = Date.parse(ev.ts) || ev.receivedAt || now;
      p.seen = true; p.first = p.first === null ? at : Math.min(p.first, at); p.last = Math.max(p.last || at, at);
      if (ev.detail?.paper_id) p.papers.add(ev.detail.paper_id);
      for (const paper of Array.isArray(ev.detail?.papers) ? ev.detail.papers : []) if (paper.paper_id) p.papers.add(paper.paper_id);
      for (const row of Array.isArray(ev.detail?.rows) ? ev.detail.rows : []) if (row.paper_id) p.papers.add(row.paper_id);
      p.warn ||= ['error','warn'].includes(ev.status);
    }
    const activePhases = new Set([...pending.values(), current]);
    return result.map((p,i) => {
      const laterStarts = result.slice(i+1).filter(q => q.first !== null).map(q => q.first);
      const active = live && !terminal && activePhases.has(i);
      // Phase clocks exclude direction-selection waits, including replayed waits.
      const end = active ? now : Math.max(p.last ?? 0, laterStarts.length ? Math.min(...laterStarts) : 0);
      const seconds = p.first === null ? 0 : clock.seconds(p.first,end);
      return {label:p.label,count:p.papers.size,seconds,
        state:!p.seen ? 'pending' : active ? 'active' : p.warn ? 'warn' : 'done'};
    });
  }
  function matches(row, filters, year = new Date().getFullYear()) {
    return (!filters.grade || row.worst_level === 'A') && (!filters.located || !!row.used_in_conclusion)
      && (!filters.recent || (Number(row.year) >= year-4 && Number(row.year) <= year));
  }
  function csvCell(value) {
    let s = String(value ?? ''); if (/^[\s]*[=+@-]/.test(s)) s = "'" + s;
    return '"' + s.replace(/"/g,'""') + '"';
  }
  function parseGateQueries(text) {
    const seen=new Set();return String(text||'').split(/[;；\r\n]+/).map(q=>q.trim()).filter(q=>{
      const key=q.replace(/\s+/g,' ').toLowerCase();if(!key||seen.has(key))return false;seen.add(key);return true;
    });
  }
  function gateOptions(detail) {
    const axes=detail.topic_map?.axes||[];
    const labels=detail.directions?.length?detail.directions:axes.map(axis=>axis.label);
    return labels.map(label=>({label,...axes.find(axis=>String(axis.label).trim()===String(label).trim())}));
  }
  function reviewFailure(events, result) {
    if(result?.table?.length)return '';
    if(result?.search_screening?.failure_reason)return result.search_screening.failure_reason;
    if(!events.some(e=>e.node==='done'))return '';
    const search=events.findLast(e=>e.node==='search'&&e.tool==='search_papers');
    if(search?.detail?.source!=='failed')return '';
    return events.findLast(e=>e.node==='search'&&e.status==='error'&&e.detail?.reason)?.detail.reason||'检索未取得可用材料，请查看下方错误记录。';
  }
  function recoveryNotice(result, info) {
    const papers=[...new Map((result.papers||[]).map(p=>[p.paper_id,p])).values()];
    const fulltext=papers.filter(p=>p.status==='fetched').length;
    const known=!!result.processing_progress?.version;
    const ids=new Set(result.processing_progress?.completed_paper_ids||[]);
    const completed=known?papers.filter(p=>p.status==='fetched'&&ids.has(p.paper_id)).length:null;
    const pending=known?papers.length-completed:null;
    const records=papers.filter(p=>(result.fields||[]).some(f=>f.paper_id===p.paper_id)).length;
    const counts=`本轮论文 ${papers.length} 篇 · 全文已取得 ${fulltext} 篇 · `+(known
      ?`抽取完成 ${completed} 篇 · 待处理 ${pending} 篇`
      :`已有抽取记录 ${records} 篇 · 完成状态未知（历史记录）`);
    const raw=result.search_screening?.source_errors??result.coverage?.source_errors??[];
    const sources=[...new Set(raw.filter(s=>typeof s==='string'))].map(raw=>{
      const name=raw.match(/^([A-Za-z][A-Za-z0-9 ._-]{0,35}):/),http=raw.match(/\bHTTP\s*(\d{3})\b/i);
      const label=name?name[1]:'检索来源';
      const reason=/\b429\b/.test(raw)?'请求被限流（HTTP 429）'
        :/timeout|超时/i.test(raw)?'查询超时'
        :/\b403\b/.test(raw)?'访问受限（HTTP 403）'
        :http?`查询未成功（HTTP ${http[1]}）`:'查询未成功';
      return {name:label,reason};
    });
    let title='',reason=info.reason,severity='error';
    if(info.category==='network') {
      title=papers.length?'部分检索来源暂不可用':'检索来源暂不可用';
      severity=papers.length?'warning':'error';
      reason=papers.length?'部分文献库暂未返回结果，其他来源已取得论文。现有材料已保留，跨库检索覆盖可能不完整，可稍后按原条件重试。'
        :'本轮未取得可用论文，检索来源发生连接或请求错误。可稍后重试；扩大年份或主题无法直接解决连接问题。';
    }
    if(result.processing_progress?.partial) {
      title='任务已中断，已保留部分结果';severity='error';
      reason=result.processing_progress.message||'已保留取得的材料，尚未完成的内容需要继续处理。';
    }
    const processingNote=pending>0?`另有 ${pending} 篇待处理。全文取得成功不代表抽取完成；可继续处理待完成论文，复用已完成的成果。`:'';
    return {title,reason,severity,counts,sources,completed,pending,processingNote};
  }
  return {phases, phaseOf, timing, processingBudget, summarize, matches, csvCell, parseGateQueries, gateOptions, reviewFailure, recoveryNotice};
})();
if (typeof module !== 'undefined') module.exports = Workbench;

(() => {
  if (typeof document === 'undefined') return;
  const el = id => document.getElementById(id);
  const safe = s => String(s ?? '').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  let dialogQueue = Promise.resolve();
  const preference = key => { try { return localStorage.getItem(key); } catch { return null; } };
  const persist = (key,value) => { try { localStorage.setItem(key,value); return true; } catch { return false; } };
  window.processingBudgetSeconds = () => {
    return Workbench.processingBudget(!!el('faultToggle')?.checked, preference('litpilot.processingBudgetSeconds'));
  };
  window.notify = (message, options = {}) => {
    const region = el('toastRegion'); if (!region) return;
    const error=options.error ?? /失败|无法|不能|原因：/.test(String(message));
    const toast = document.createElement('div'); toast.className = `toast${error ? ' error' : ''}`;
    const text = document.createElement('span'); text.textContent = String(message); toast.append(text);
    if (options.undo) { const b = document.createElement('button'); b.className='btn btn--ghost btn--sm'; b.textContent='撤销'; b.onclick=()=>{toast.remove();options.undo();}; toast.append(b); }
    const close=document.createElement('button'); close.className='btn btn--ghost btn--sm'; close.textContent='×'; close.setAttribute('aria-label','关闭提示'); close.onclick=()=>toast.remove(); toast.append(close);
    region.append(toast); const timer=setTimeout(()=>toast.remove(),3000);
    toast.onmouseenter=()=>clearTimeout(timer); toast.onmouseleave=()=>setTimeout(()=>toast.remove(),3000);
  };
  function ask(message, initial) {
    const work = () => new Promise(resolve => {
      const textMode = initial !== undefined;
      const category = /^删除/.test(message) ? (/这组配置|API Key/.test(message)?'delete-connection':'delete-session') : /^结束/.test(message) ? 'end' : '';
      const key = category ? `litpilot.dialog.${category}` : '';
      if (!textMode && key && preference(key)==='skip') { resolve(true); return; }
      const dlg=el('actionDialog'), previous=document.activeElement;
      el('actionTitle').textContent=textMode ? '重命名会话' : '确认操作'; el('actionMessage').textContent=message;
      el('actionInputLabel').hidden=!textMode; el('actionInput').value=textMode ? initial : '';
      el('actionRememberLabel').hidden=textMode || !category; el('actionRemember').checked=false;
      el('actionAccept').textContent=textMode ? '保存' : '确认'; dlg.returnValue='cancel';
      const done=()=>{dlg.removeEventListener('close',done); const accepted=dlg.returnValue==='accept';
        if(accepted && key && el('actionRemember').checked)persist(key,'skip');
        resolve(textMode ? (accepted ? el('actionInput').value : null) : accepted);
        if(previous?.isConnected)previous.focus();};
      dlg.addEventListener('close',done); dlg.showModal();
      (textMode ? el('actionInput') : dlg.querySelector('[value="cancel"]')).focus();
    });
    const pending=dialogQueue.then(work); dialogQueue=pending.catch(()=>{}); return pending;
  }
  window.askConfirmation = message => ask(message);
  window.askText = (message,initial='') => ask(message,initial);

  document.addEventListener('DOMContentLoaded', () => {
    let events=[], result=null, snapshot=null, reviewIndex=-1, reviewEpoch=0, logPhase=null;
    let currentRun=null, startedAt=null, completedTitleTimer=null, lastLive=false, drawerReturn=null;
    let followLogs=true, renderedLogs=[], renderedPhase=null;
    const filters={grade:false,located:false,recent:false};
    const wrap=(name,after)=>{const base=window[name]; if(typeof base!=='function')return;
      window[name]=function(...args){const value=base.apply(this,args); if(value?.then)return value.then(v=>{after(...args);return v;});after(...args);return value;};};
    function drawer(open=true) {
      const pane=el('rightPane'); if(open&&!pane.classList.contains('open'))drawerReturn=document.activeElement;
      pane.classList.toggle('open',open); pane.inert=!open;
      if(open){pane.setAttribute('role','dialog');pane.setAttribute('aria-modal','true');}else{pane.removeAttribute('role');pane.removeAttribute('aria-modal');}
      el('drawerShade').hidden=!open; el('drawerToggle').setAttribute('aria-expanded',String(open));
      if(open)el('closeDrawer').focus(); else if(pane.contains(document.activeElement))(drawerReturn?.isConnected?drawerReturn:el('drawerToggle')).focus();
    }
    const SUN='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2.5v2M12 19.5v2M4.6 4.6l1.4 1.4M18 18l1.4 1.4M2.5 12h2M19.5 12h2M4.6 19.4L6 18M18 6l1.4-1.4"/></svg>';
    const MOON='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.8A8.5 8.5 0 1 1 11.2 3a6.5 6.5 0 0 0 9.8 9.8z"/></svg>';
    function updateTheme(){
      const dark=document.documentElement.dataset.theme==='dark';
      const label=dark?'月之亮面':'月之暗面';
      const themeItem=document.querySelector('#settingsMenu [data-act="theme"]');
      if(themeItem){
        themeItem.querySelector('svg')?.remove();
        themeItem.insertAdjacentHTML('afterbegin', dark?SUN:MOON);   // 暗面→太阳，亮面→月亮
      }
      if(el('menuThemeLabel'))el('menuThemeLabel').textContent=label;
      [el('themeToggle')].filter(Boolean).forEach(b=>{
        b.textContent=label;
        b.setAttribute('aria-label',`切换到${label}`);
      });
    }
    const toggleTheme=()=>{document.documentElement.dataset.theme=document.documentElement.dataset.theme==='dark'?'light':'dark';persist('litpilot.theme',document.documentElement.dataset.theme);updateTheme();};
    el('themeToggle').onclick=toggleTheme; updateTheme();
    el('demoBadge').onclick=()=>el('settingsBtn').click();
    // 结束任务留在输入框里（结束任务与暂停并排），不再搬去状态栏
    el('runBtn').classList.add('btn','btn--primary'); el('endBtn').classList.add('btn','btn--danger','btn--sm');
    el('drawerToggle').onclick=()=>drawer(!el('rightPane').classList.contains('open'));
    el('closeDrawer').onclick=()=>drawer(false);el('drawerShade').onclick=()=>drawer(false);
    el('railNext').onclick=()=>nextReview();
    document.querySelectorAll('[data-close]').forEach(b=>b.onclick=()=>el(b.dataset.close).close());
    el('shortcutHelp').onclick=()=>el('shortcutsDialog').showModal();
    // 设置菜单：模型与 API / 月之暗面·月之亮面 / 快捷键
    const settingsMenu=el('settingsMenu');
    function updateFaultMode(){
      const checked=el('faultToggle').checked;
      el('optFault').textContent=checked?'演示模式':'运行模式';
      el('optFault').title=checked?'演示模式按处理预算收尾，并模拟第3篇论文首次下载超时。':'运行模式不设整轮时间上限，单次下载和模型请求仍有超时保护。';
      el('optFault').setAttribute('aria-checked',String(checked));
      settingsMenu.querySelector('[data-act="budget"]').hidden=!checked;
    }
    el('faultToggle').checked=preference('litpilot.injectFault')==='true';
    updateFaultMode();
    el('faultToggle').addEventListener('change',()=>{
      updateFaultMode();
      if(!persist('litpilot.injectFault',String(el('faultToggle').checked))){
        notify('当前选择已应用，浏览器未能保存本次设置。',{error:true});
      }
    });
    const closeMenu=()=>{settingsMenu.hidden=true;el('settingsBtn').setAttribute('aria-expanded','false');};
    window.toggleSettingsMenu=()=>{settingsMenu.hidden=!settingsMenu.hidden;el('settingsBtn').setAttribute('aria-expanded',String(!settingsMenu.hidden));};
    settingsMenu.addEventListener('click',event=>{
      const item=event.target.closest('[data-act]'); if(!item)return;
      const act=item.dataset.act;
      // 主题是"点一下看看效果"的开关，切完菜单要留着，方便来回试；
      // 其余两项会打开别的弹窗，必须先把菜单收掉。
      if(!['theme','fault-mode'].includes(act))closeMenu();
      if(act==='models')el('settingsBtn').dispatchEvent(new CustomEvent('open-models'));
      if(act==='theme')toggleTheme();
      if(act==='fault-mode'){
        el('faultToggle').checked=!el('faultToggle').checked;
        el('faultToggle').dispatchEvent(new Event('change'));
      }
      if(act==='shortcuts')el('shortcutsDialog').showModal();
      if(act==='budget'){
        el('processingBudgetInput').value=window.processingBudgetSeconds();
        el('processingBudgetDialog').showModal();
      }
    });
    document.addEventListener('click',event=>{if(!event.target.closest('.settings-wrap'))closeMenu();});
    el('processingBudgetForm').addEventListener('submit',event=>{
      event.preventDefault();
      if(!el('processingBudgetForm').reportValidity())return;
      if(!persist('litpilot.processingBudgetSeconds',el('processingBudgetInput').value)){
        notify('浏览器未能保存设置，请检查浏览器存储权限。',{error:true});
        return;
      }
      el('processingBudgetDialog').close();
      notify(`演示模式处理预算已保存为 ${window.processingBudgetSeconds()} 秒，仅对新建的演示任务生效。`);
    });
    document.addEventListener('keydown',event=>{
      if(event.key==='Escape')closeMenu();
      if((event.ctrlKey||event.metaKey)&&event.key===','){event.preventDefault();window.toggleSettingsMenu();}
    });
    el('mobileSessions').onclick=()=>{const open=document.querySelector('.workspace').classList.toggle('sessions-open');el('mobileSessions').setAttribute('aria-expanded',String(open));};
    el('mobileTabs').querySelectorAll('[data-module]').forEach(b=>b.onclick=()=>{setModule(b.dataset.module); document.querySelector('.workspace').classList.remove('sessions-open');el('mobileSessions').setAttribute('aria-expanded','false');});
    el('mockToggle').addEventListener('change',updateBar);
    function showLogs(phase=null) {logPhase=logPhase===phase?null:phase;renderLogs(true);}
    function renderLogs(rebuild=false) {
      const list=el('logList'),viewport=el('logViewport');
      [...el('phaseProgress').children].forEach((b,i)=>b.setAttribute('aria-pressed',String(logPhase===i)));
      const selected=events.filter(e=>logPhase===null||Workbench.phaseOf(e.node,e)===logPhase),windowed=selected.slice(-1000);
      const previousTop=viewport.scrollTop;
      const append=!rebuild&&renderedPhase===logPhase&&renderedLogs.length<=windowed.length&&renderedLogs.every((e,i)=>e===windowed[i]);
      if(append){if(windowed.length)list.querySelector('.log-empty')?.remove();for(const ev of windowed.slice(renderedLogs.length))list.append(eventLi(ev,ev.node||'step'));}
      else list.replaceChildren(...windowed.map(ev=>eventLi(ev,ev.node||'step')));
      if(!windowed.length&&!list.children.length){const li=document.createElement('li');li.className='log-empty';li.textContent=events.length?'这一阶段还没有日志。':'任务开始后，检索、解析和核对记录会在这里实时显示。';list.append(li);}
      renderedLogs=windowed;renderedPhase=logPhase;
      el('logCount').textContent=events.length?`共 ${events.length} 条 · ${logPhase===null?'全部阶段':Workbench.phases[logPhase]} ${selected.length} 条${selected.length>1000?' · 展示最近1000条':''}`:'等待任务开始';
      const failure=Workbench.reviewFailure(events,result);el('logSummary').hidden=!failure;el('logSummary').textContent=failure;
      if(followLogs)viewport.scrollTop=viewport.scrollHeight;else if(append)viewport.scrollTop=previousTop;else viewport.scrollTop=0;
    }
    function syncFollow(){el('logFollow').setAttribute('aria-pressed',String(followLogs));el('logFollow').textContent=followLogs?'跟随最新':'继续跟随';}
    el('logFollow').onclick=()=>{followLogs=!followLogs;syncFollow();if(followLogs)el('logViewport').scrollTop=el('logViewport').scrollHeight;};
    el('logViewport').addEventListener('scroll',()=>{const v=el('logViewport');if(followLogs&&v.scrollHeight-v.clientHeight-v.scrollTop>48){followLogs=false;syncFollow();}});
    wrap('showView',()=>{updateTotal(Workbench.summarize(events,liveNow()));if(followLogs)requestAnimationFrame(()=>{if(!el('stepsCard').hidden)el('logViewport').scrollTop=el('logViewport').scrollHeight;});});
    // 页面开着过夜、SSE 早已断开时，state.runLive 可能还停在 true。
    // 两分钟内既无新事件也无服务端存活确认时，秒表停在最后一个事件上。
    const STALE_MS = 120000;
    function liveNow() {
      if (!state.runLive) return false;
      // Manual direction selection can legitimately wait longer than the stale limit.
      if (Workbench.timing(events,true).waiting) return true;
      const health = state.runHealth;
      if (health?.status === 'running' && health.runId === state.runId && Date.now()-health.checkedAt < STALE_MS) return true;
      const last = events.at(-1); if (!last) return true;
      const ts = Date.parse(last.ts) || last.receivedAt || 0;
      return !ts || (Date.now() - ts) < STALE_MS;
    }

    function updateProgress() {
      const phases=Workbench.summarize(events,liveNow());
      if(!el('phaseProgress').children.length) phases.forEach((p,i)=>{const b=document.createElement('button');b.className='phase';b.type='button';b.onclick=()=>showLogs(i);b.innerHTML=`<strong>${i+1} · ${p.label}</strong><small></small><small></small>`;el('phaseProgress').append(b);});
      const labels={pending:'未开始',active:'进行中',done:'已完成',warn:'含待处理项'};
      updateTotal(phases);
      phases.forEach((p,i)=>{const b=el('phaseProgress').children[i];b.dataset.state=p.state;b.setAttribute('aria-pressed',String(logPhase===i));b.setAttribute('aria-label',`${p.label}，${labels[p.state]}，${p.count}篇，点击${logPhase===i?'恢复全部日志':'查看此阶段日志'}`);b.title='阶段计时包含处理与重试，不计选择方向的等待。';b.querySelectorAll('small')[0].textContent=`${p.count} 篇 · ${labels[p.state]}`;b.querySelectorAll('small')[1].textContent=p.state==='pending'?'—':`历时 ${fmtSecs(p.seconds,true)}`;});
      return phases;
    }
    function updateTotal(phases) {
      const box = el('stepTotal'); if (!box) return;
      if (!events.length) { box.textContent = ''; box.dataset.state = ''; return; }
      const clock = Workbench.timing(events,liveNow());
      const total = Math.floor(clock.seconds(startedAt));
      const active = phases.filter(p => p.state === 'active').map(p => p.label).join('、');
      box.dataset.state = active ? 'active' : 'done';
      box.textContent = clock.waiting ? `（等待选择方向，计时暂停，已用 ${fmtSecs(total,true)}）` : active
        ? `（${active}中，已用 ${fmtSecs(total, true)}）`
        : `（共用时 ${fmtSecs(total, true)}）`;
    }

    function updateBar() {
      if(typeof state==='undefined')return;
      const active=state.runLive, phases=updateProgress();
      const phase=phases.find(p=>p.state==='active'); const last=events.at(-1);
      const failure=Workbench.reviewFailure(events,result);
      let label=active?(state.paused?'已暂停':(phase?.label||'准备')+'中…'):(last?.node==='done'?(last.status==='error'?'任务已中断':'任务已完成'):'准备开始');
      const finding=state.module==='find'&&!!state.findActive;
      if(state.module==='find')label=finding?'并行检索中…':state.findItems.length?'搜索已完成':'准备搜索';
      if(state.module==='verify')label=el('verifyBtn').disabled?'正在核对…':'论文核对';
      if(state.module==='chat')label=state.chatBusy?'正在回答…':'在线问 AI';
      if(!active&&state.module==='review'&&!el('streamState').hidden&&/已中断|连接异常|已取消/.test(el('streamState').textContent))label=el('streamState').textContent;
      if(active && !el('gatePanel').hidden)label='等待选择检索方向';
      if(!active&&state.module==='review'&&failure)label='检索失败 · 无可用材料';
      else if(!active&&state.module==='review'&&result?.recovery?.needs_attention)label=['network','fulltext','invalid_query'].includes(result.recovery.category)?'本轮存在缺口 · 已保留材料':'材料不足 · 可调整补搜';
      if(!active&&state.module==='review'&&result?.execution_budget?.partial)label='已收尾 · 部分材料待补充';
      if(!active&&state.module==='review'&&result?.processing_progress?.partial)label='已中断 · 已保留部分结果';
      el('runbarPhase').textContent=label;el('runbar').dataset.status=active?(state.paused?'paused':'running'):(last?.status==='error'||failure?'error':'idle');
      const seconds=Math.floor(Workbench.timing(events,liveNow()).seconds(startedAt));
      el('runbarTime').textContent=`${String(Math.floor(seconds/60)).padStart(2,'0')}:${String(seconds%60).padStart(2,'0')}`;
      el('demoBadge').hidden=!el('mockToggle').checked;
      el('runBtn').hidden=!['review','find'].includes(state.module);
      // 跑完之后「跟随最新」没有意义：同一位置换成「查看对比表与结论」
      if(el('logFollow'))el('logFollow').hidden=!active;
      if(el('toResults'))el('toResults').hidden=active||!result;
      const searching=active&&!state.paused&&phase?.label==='检索'&&el('gatePanel').hidden;
      el('runBtn').classList.toggle('is-loading',searching||finding);
      // Pausing remains available during retrieval; the second click pauses at the next checkpoint.
      if(searching){el('runBtn').textContent='暂停任务';el('runBtn').classList.add('is-pausing');el('runBtn').title='暂停任务（在下一个检查点生效）';}
      else if(active&&!el('gatePanel').hidden&&!state.paused){el('runBtn').textContent='暂停任务';el('runBtn').classList.add('is-pausing');}
      else if(finding)el('runBtn').textContent='检索中…';
      else if(state.module==='find')el('runBtn').textContent='查找';
      else {el('runBtn').classList.remove('is-pausing');el('runBtn').title='运行 / 暂停 / 继续';}
      // 以最终文案为准：显示「暂停任务」时用描边款，和实心的「运行任务」区分
      el('runBtn').classList.toggle('is-pausing', el('runBtn').textContent === '暂停任务');
      el('mobileTabs').querySelectorAll('[data-module]').forEach(b=>{if(b.dataset.module===state.module)b.setAttribute('aria-current','page');else b.removeAttribute('aria-current');});
      if(!active&&lastLive&&last?.node==='done'&&last.status!=='error') {
        const previous=document.title;document.title=failure?'检索失败 · LitPilot':'✓ 任务完成 · LitPilot';clearTimeout(completedTitleTimer);completedTitleTimer=setTimeout(()=>{document.title=previous;},3000);notify(failure?'本轮检索未取得可用材料，请查看运行日志':'本轮分析已完成',{error:!!failure});
      }
      lastLive=active;
    }
    wrap('pushEvent',ev=>{
      // 换了新一轮：上一轮的事件不能混进这次的计时里（否则会算出几十小时）
      if(ev.run_id && currentRun && ev.run_id!==currentRun){events.length=0;startedAt=null;}
      if(ev.run_id)currentRun=ev.run_id;
      if(ev.seq && events.some(e=>e.seq===ev.seq))return;
      const at=Date.parse(ev.ts)||Date.now();startedAt=startedAt===null?at:Math.min(startedAt,at);
      events.push({...ev,receivedAt:Date.now()});
      if(!el('gatePanel').hidden&&!Workbench.timing(events,state.runLive).waiting)closeGate();
      renderLogs();updateBar();
    });
    wrap('resetStage',()=>{events=[];logPhase=null;followLogs=true;syncFollow();currentRun=null;startedAt=null;snapshot=null;reviewIndex=-1;reviewEpoch++;result=null;el('paperDetails').hidden=true;el('runs').hidden=false;el('tableTools').hidden=true;renderLogs(true);updateBar();});
    wrap('syncRunButtons',updateBar); wrap('applySession',()=>{drawer(false);updateBar();});
    wrap('openGate',detail=>{
      const panel=el('gatePanel'),center=document.querySelector('main.center');
      center.insertBefore(panel,el('stage'));center.classList.add('gate-open');panel.classList.add('card');
      const map=detail.topic_map||{},options=Workbench.gateOptions(detail);
      el('gateTopicMap').innerHTML=`${map.overview?`<p>${safe(map.overview)}</p>`:''}${map.note?`<p class="hint">${safe(map.note)}</p>`:''}`;
      const dirs=el('gateDirs');dirs.hidden=!options.length;dirs.dataset.count=String(options.length);dirs.replaceChildren();
      options.forEach((axis,i)=>{
        const card=document.createElement('article');card.className='direction-card';
        const button=document.createElement('button');button.type='button';button.className='gate-dir';
        button.innerHTML=`<span class="direction-heading"><strong>${safe(axis.label)}</strong>${i===0?'<span class="direction-recommended">推荐</span>':''}</span><span class="direction-question">${safe(axis.question||`围绕「${axis.label}」组织检索，查找相关研究。`)}</span>${axis.terms?.length?`<span class="direction-terms">检索线索：${axis.terms.map(safe).join(' · ')}</span>`:''}<span class="direction-action"><span>选择这个方向 →</span>${Number.isInteger(axis.count)?`<span class="direction-count">本轮候选 ${axis.count} 篇${axis.count<2?' · 覆盖仍有限':''}</span>`:''}</span>`;
        button.onclick=()=>answerGate([],axis.label);card.append(button);
        if(axis.representatives?.length){const refs=document.createElement('div');refs.className='direction-references';refs.innerHTML='<span>代表材料</span>'+axis.representatives.map(p=>`<p>${/^https?:\/\//i.test(p.url||'')?`<a href="${safe(p.url)}" target="_blank" rel="noopener">${safe(p.title)}</a>`:safe(p.title)}${p.year?` · ${safe(p.year)}`:''}</p>`).join('');card.append(refs);}
        dirs.append(card);
      });
      if(state.gateSubmission?.runId===state.runId)panel.querySelectorAll('button').forEach(button=>{button.disabled=true;});
      updateBar();
    });
    wrap('closeGate',()=>{document.querySelector('main.center').classList.remove('gate-open');updateBar();});
    el('gateKeywords').addEventListener('input',()=>el('gateKeywords').setCustomValidity(''));
    el('gateKeywords').addEventListener('keydown',event=>{if((event.ctrlKey||event.metaKey)&&event.key==='Enter'){event.preventDefault();event.stopPropagation();answerGate();}});
    wrap('finish',()=>refreshHealth());
    function decorate(root) {
      const buttons=[...(root.matches?.('button')?[root]:[]),...root.querySelectorAll?.('button')||[]];
      buttons.forEach(b=>{if(b.matches('.module-head,.sg-head,.phase,.gate-dir,.session-item,.mod-toggle,.session-title,.s-name')||b.closest('#modules,#mobileTabs'))return;
        b.classList.add('btn');if(b.classList.contains('primary'))b.classList.add('btn--primary');else if(b.classList.contains('danger'))b.classList.add('btn--danger');else if(![...b.classList].some(c=>c.startsWith('btn--')))b.classList.add('btn--secondary');if(b.classList.contains('mini'))b.classList.add('btn--sm');});
      const badges=[...(root.matches?.('.badge')?[root]:[]),...root.querySelectorAll?.('.badge')||[]];
      const levels={A:['✓','逐字定位','引句与原文逐字定位；仍需人工核对语义、归属和实验条件。'],B:['≈','近似定位','引句与原文近似匹配；不表示已经人工确认。'],C:['◐','待全文定位','当前仅有摘要或不完整材料，需补充全文核对。'],D:['!','未定位','当前未找到支持此条结论的原文位置。']};
      badges.forEach(b=>{if(b.dataset.accessible)return;const grade=Object.keys(levels).find(k=>b.classList.contains(k));if(!grade)return;const [icon,label,note]=levels[grade];b.textContent=`${icon} ${grade} · ${label}`;b.title=note;b.dataset.accessible='true';});
    }
    decorate(document.documentElement);
    new MutationObserver(records=>{for(const r of records)for(const n of r.addedNodes)if(n.nodeType===1)decorate(n);}).observe(document.body,{childList:true,subtree:true});
    function applyFilters() {
      if(!result)return;let visible=0;
      document.querySelectorAll('#tbody tr[data-paper],#backgroundBody tr[data-paper],#scopeBody tr[data-paper]').forEach(tr=>{const row=result.table.find(r=>r.paper_id===tr.dataset.paper);tr.hidden=!row||!Workbench.matches(row,filters);if(!tr.hidden)visible++;});
      el('filteredCount').textContent=`显示 ${visible} / ${result.table.length} 篇`;
    }
    document.querySelectorAll('[data-table-filter]').forEach(b=>b.onclick=()=>{const key=b.dataset.tableFilter;filters[key]=!filters[key];b.setAttribute('aria-pressed',String(filters[key]));applyFilters();});
    el('exportComparison').onclick=()=>{if(!result)return;const rows=result.table.filter(r=>Workbench.matches(r,filters));
      const lines=[['论文','年份','方法 / 范围','数据集 / 分类','指标','引句定位等级','模式','原题','检索主题','补搜范围','材料角色'],...rows.map(r=>[r.title,r.year,r.method||r.review_scope,r.dataset||r.taxonomy,(r.metrics||[]).map(m=>`${m.name||m.metric||''}: ${m.value??''}`).join('; '),r.worst_level,result.mock?'离线演示':'实际检索',result.topic,result.search_topic||result.topic,r.scope_note||'原始检索',r.scope_role==='background'?'扩展主题背景':'原题材料'])];
      const blob=new Blob(['\uFEFF'+lines.map(r=>r.map(Workbench.csvCell).join(',')).join('\r\n')],{type:'text/csv;charset=utf-8'});const url=URL.createObjectURL(blob);const a=document.createElement('a');a.href=url;a.download='LitPilot-论文对比.csv';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);notify(`已导出 ${rows.length} 篇论文`);};
    wrap('renderResults',data=>{
      result=data;currentRun=data.run_id;el('tableTools').hidden=!(data.table||[]).length;el('resultsCard').dataset.demo=String(!!data.mock);
      document.querySelectorAll('#tbody tr[data-paper],#backgroundBody tr[data-paper],#scopeBody tr[data-paper]').forEach(tr=>{tr.tabIndex=0;tr.setAttribute('aria-selected','false');tr.onclick=()=>showPaper(tr.dataset.paper);tr.onkeydown=e=>{if(e.key==='Enter'&&e.target===tr){e.preventDefault();showPaper(tr.dataset.paper);}};});
      applyFilters();loadReview(data.run_id);renderLogs();updateBar();
    });
    async function loadReview(runId) {
      const epoch=++reviewEpoch;
      try {const r=await fetch(`/api/runs/${encodeURIComponent(runId)}/review`);if(!r.ok)throw Error('无法读取复核记录');const data=await r.json();if(epoch!==reviewEpoch||currentRun!==runId)return;
        snapshot=data;reviewIndex=-1;
      }catch(e){if(epoch===reviewEpoch)snapshot=null;}
    }
    function showPaper(id) {
      if(!result)return;const p=result.papers.find(p=>p.paper_id===id), row=result.table.find(r=>r.paper_id===id);if(!p||!row)return;
      document.querySelectorAll('#tbody tr[data-paper],#backgroundBody tr[data-paper],#scopeBody tr[data-paper]').forEach(tr=>tr.setAttribute('aria-selected',String(tr.dataset.paper===id)));
      const panel=el('paperDetails');panel.className='paper-details';panel.hidden=false;el('runs').hidden=true;
      panel.innerHTML=`<button type="button" class="btn btn--ghost btn--sm" data-back-runs>← 运行记录</button><h3>${safe(p.title)}</h3><p class="hint">${safe(row.year||'年份未知')} · 引句定位 ${safe(row.worst_level)}${result.mock?' · 离线演示':''}</p><p>${safe(row.method||row.key_findings||row.review_scope||'尚未抽取方法')}</p><p class="hint">选择下面的条目核对原文；机器定位与人工确认分别记录。</p>`;
      panel.querySelector('[data-back-runs]').onclick=()=>{panel.hidden=true;el('runs').hidden=false;};
      const items=(snapshot?.items||[]).filter(i=>i.paper_id===id);
      if(!items.length){const note=document.createElement('p');note.className='hint';note.textContent=snapshot?'这篇论文还没有可复核条目。':'正在读取复核条目，请稍后重试。';panel.append(note);}
      items.forEach(item=>{const b=document.createElement('button');b.className='btn btn--secondary review-item';b.style.whiteSpace='normal';b.textContent=`${item.review?.status==='approved'?'✓ 已确认':'○ 待核对'} · ${item.label}：${item.value}`;b.onclick=()=>openReview(snapshot.items.findIndex(i=>i.id===item.id));panel.append(b);});
      drawer();
    }
    function nextReview(direction=1) {
      if(!snapshot?.items?.length){notify('当前没有可复核记录');return;}
      const count=snapshot.items.length;
      const start=reviewIndex<0?(direction===1?-1:0):reviewIndex;
      for(let n=1;n<=count;n++){const i=(start+direction*n+count*2)%count;if(snapshot.items[i].review?.status!=='approved'){openReview(i);return;}}
      notify('本轮条目已经全部确认');
    }
    function openReview(index) {
      const item=snapshot?.items[index];if(!item)return;reviewIndex=index;
      const p=result.papers.find(p=>p.paper_id===item.paper_id), paperIndex=result.papers.indexOf(p);
      const panel=el('paperDetails');panel.hidden=false;panel.className='paper-details';el('runs').hidden=true;
      const pdf=p?.pdf_path&&item.page?`<a href="/api/runs/${encodeURIComponent(currentRun)}/papers/${paperIndex}/pdf#page=${Number(item.page)}" target="_blank" rel="noopener">打开原文第 ${Number(item.page)} 页 ↗</a>`:'';
      panel.innerHTML=`<button type="button" class="btn btn--ghost btn--sm" data-back-paper>← 论文详情</button><h3>${safe(item.title||p?.title||'论文证据')}</h3><p class="hint">${index+1} / ${snapshot.items.length} · ${safe(item.label)} · ${item.review?.status==='approved'?'已人工确认':'待人工确认'}</p><p>${safe(item.value)}</p><blockquote>${safe(item.quote||'暂未定位原文引句')}</blockquote>${pdf}<p class="hint">${item.machine_located?'机器已定位，仍需人工核对含义与归属。':'尚未定位，请先补充全文或重新抽取。'}</p><label>复核人（自行填写）<input type="text" id="reviewerName" maxlength="80" value="${safe(preference('litpilot.reviewer')||'')}" autocomplete="name" /></label><label><input type="checkbox" id="reviewLocation" />我已核对原文位置和引句</label><label><input type="checkbox" id="reviewMeaning" />我已核对结论含义与上下文</label>${item.kind==='metric'?'<label><input type="checkbox" id="reviewAttribution" />我已核对数值归属及评测条件</label>':''}<p class="hint">姓名为自填标识，系统不认证导师身份。</p><div class="review-actions"><button class="btn btn--secondary" data-approve>确认此条（a）</button><button class="btn btn--ghost" data-next>下一条（j）</button></div>`;
      panel.querySelector('[data-back-paper]').onclick=()=>showPaper(item.paper_id);panel.querySelector('[data-next]').onclick=()=>nextReview();
      const approve=panel.querySelector('[data-approve]');approve.disabled=!item.machine_located||!item.eligible||item.review?.status==='approved';approve.onclick=()=>approveReview();drawer();
    }
    async function approveReview() {
      const item=snapshot?.items[reviewIndex],panel=el('paperDetails'),btn=panel.querySelector('[data-approve]');if(!item||!btn||btn.disabled)return;
      const name=el('reviewerName')?.value.trim();const location=el('reviewLocation')?.checked,meaning=el('reviewMeaning')?.checked,attribution=el('reviewAttribution')?.checked||false;
      if(!name){notify('请填写复核人标识');el('reviewerName').focus();return;}
      if(!location||!meaning||(item.kind==='metric'&&!attribution)){notify('请阅读证据并勾选核对项目');return;}
      const runId=currentRun,index=reviewIndex,oldSnapshot=snapshot;btn.disabled=true;btn.classList.add('is-loading');persist('litpilot.reviewer',name);
      try{const r=await fetch(`/api/runs/${encodeURIComponent(runId)}/review`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target_id:item.id,fingerprint:item.fingerprint,revision:oldSnapshot.revision,action:'review',status:'approved',reviewer:name,note:'',proposed_text:'',semantic_checked:meaning,location_checked:location,attribution_checked:attribution})});
        const data=await r.json();if(currentRun!==runId)return;if(!r.ok){if(r.status===409)await loadReview(runId);throw Error(data.detail||'保存失败');}
        snapshot=data;openReview(index);notify('此条人工确认已保存', {undo:async()=>{try{const undo=await fetch(`/api/runs/${encodeURIComponent(runId)}/review`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target_id:item.id,fingerprint:item.fingerprint,revision:data.revision,action:'review',status:'pending',reviewer:name})});if(!undo.ok)throw Error('记录已变化，请刷新后重试');if(currentRun===runId){snapshot=await undo.json();openReview(index);}notify('已撤销人工确认');}catch(e){notify(e.message,{error:true});}}});
      }catch(e){notify(e.message,{error:true});if(btn.isConnected)btn.disabled=false;}finally{btn.classList.remove('is-loading');}
    }
    for(const name of ['deleteSession','deleteSelected']) {
      const base=window[name];window[name]=async function(...args){const before=Object.fromEntries(Object.entries(state.sessions).map(([k,v])=>[k,v.slice()]));await base(...args);
        const removed=Object.fromEntries(Object.entries(before).map(([k,v])=>[k,v.filter(s=>!state.sessions[k].some(x=>x.id===s.id))]));
        if(Object.values(removed).some(v=>v.length))notify('会话已删除',{undo:()=>{for(const [k,v]of Object.entries(removed)){state.sessions[k].push(...v.filter(s=>!state.sessions[k].some(x=>x.id===s.id)));}saveSessions();renderModules();notify('会话已恢复');}});
      };
    }
    /* ---------- 快捷键：可改（存在浏览器本地，不跟账号走） ---------- */
    const KEY_STORE = 'litpilot.keys.v1';
    const KEY_ACTIONS = [
      {id:'run',     label:'运行当前主题',   def:'Mod+Enter'},
      {id:'focus',   label:'聚焦输入框',     def:'Mod+K'},
      {id:'next',    label:'下一条复核',     def:'J'},
      {id:'prev',    label:'上一条复核',     def:'K'},
      {id:'approve', label:'提交当前人工确认', def:'A'},
      {id:'drawer',  label:'展开或收起详情', def:']'},
      {id:'help',    label:'显示快捷键面板', def:'?'},
    ];
    const DEFAULT_KEYS = Object.fromEntries(KEY_ACTIONS.map(a => [a.id, a.def]));
    function loadKeys() {
      try {
        const raw = JSON.parse(localStorage.getItem(KEY_STORE) || '{}') || {};
        const out = {...DEFAULT_KEYS};
        for (const a of KEY_ACTIONS) if (typeof raw[a.id] === 'string' && raw[a.id].trim()) out[a.id] = raw[a.id];
        return out;
      } catch { return {...DEFAULT_KEYS}; }
    }
    function saveKeys(map) { try { localStorage.setItem(KEY_STORE, JSON.stringify(map)); } catch {} }
    // 把一次 keydown 归一成 "Mod+Shift+K" 这样的串；字母统一大写，符号保持原样
    function keyName(e) {
      const parts = [];
      if (e.ctrlKey || e.metaKey) parts.push('Mod');
      if (e.altKey) parts.push('Alt');
      let key = e.key === ' ' ? 'Space' : e.key;
      const letter = /^[a-zA-Z]$/.test(key);
      if (e.shiftKey && (letter || key.length > 1)) parts.push('Shift');
      parts.push(letter ? key.toUpperCase() : key);
      return parts.join('+');
    }
    function prettyKey(name) {
      return String(name).split('+').map(p =>
        p === 'Mod' ? 'Ctrl / ⌘' : p === 'Space' ? '空格' : p).join(' + ');
    }
    let capturing = null;
    function renderShortcuts() {
      const map = loadKeys(), list = el('shortcutList'); if (!list) return;
      list.replaceChildren(...KEY_ACTIONS.map(a => {
        const row = document.createElement('div'); row.className = 'sc-row';
        const label = document.createElement('span'); label.className = 'sc-label'; label.textContent = a.label;
        const key = document.createElement('kbd'); key.className = 'sc-key';
        key.textContent = capturing === a.id ? '按下新键…' : prettyKey(map[a.id]);
        const btn = document.createElement('button');
        btn.type = 'button'; btn.className = 'btn btn--ghost btn--sm';
        btn.textContent = capturing === a.id ? '取消' : '更改';
        btn.onclick = () => { capturing = capturing === a.id ? null : a.id; renderShortcuts(); };
        row.append(label, key, btn);
        return row;
      }));
    }
    function runAction(id) {
      if (id === 'run') {
        (state.module === 'verify' ? el('verifyBtn') : state.module === 'chat' ? el('chatSend') : el('runBtn'))?.click();
        return;
      }
      if (id === 'focus') {
        (state.module === 'chat' ? el('chatInput') : state.module === 'verify' ? el('verifyText') : el('topic'))?.focus();
        return;
      }
      if (id === 'help') { el('shortcutsDialog').showModal(); return; }
      if (id === 'drawer') { drawer(!el('rightPane').classList.contains('open')); return; }
      if (state.module !== 'review') return;
      if (id === 'next') nextReview();
      else if (id === 'prev') nextReview(-1);
      else if (id === 'approve') approveReview();
    }
    if (el('shortcutsReset')) el('shortcutsReset').onclick = () => {
      saveKeys({...DEFAULT_KEYS}); capturing = null; renderShortcuts(); notify('快捷键已恢复默认');
    };
    if (el('shortcutsDialog')) el('shortcutsDialog').addEventListener('close', () => { capturing = null; renderShortcuts(); });
    renderShortcuts();

    document.addEventListener('keydown',e=>{
      const typing=e.target.matches('input,textarea,select,[contenteditable="true"]');const modal=document.querySelector('dialog[open]');
      if(capturing){
        e.preventDefault();e.stopPropagation();
        if(e.key==='Escape'){capturing=null;renderShortcuts();return;}
        const name=keyName(e),map=loadKeys();
        const clash=KEY_ACTIONS.find(a=>a.id!==capturing&&map[a.id]===name);
        if(clash){notify(`这个组合已经给了「${clash.label}」，换一个`,{error:true});return;}
        map[capturing]=name;saveKeys(map);capturing=null;renderShortcuts();notify('快捷键已更新');
        return;
      }
      if(e.key==='Tab'&&!modal&&el('rightPane').classList.contains('open')){
        const nodes=[...el('rightPane').querySelectorAll('button:not(:disabled),a[href],input:not(:disabled),textarea:not(:disabled),select:not(:disabled),[tabindex="0"]')].filter(n=>n.getClientRects().length);
        const first=nodes[0],last=nodes.at(-1);if(e.shiftKey&&document.activeElement===first){e.preventDefault();last?.focus();}else if(!e.shiftKey&&document.activeElement===last){e.preventDefault();first?.focus();}
      }
      const bound=KEY_ACTIONS.find(a=>loadKeys()[a.id]===keyName(e));
      if(e.key==='Escape'&&!modal){drawer(false);}
      if(!bound)return;
      // 运行/聚焦带修饰键，输入时也能用；其余是单键，打字和弹窗里必须让位
      if(bound.id==='run'||bound.id==='focus'){
        if(modal)return;
        e.preventDefault();runAction(bound.id);return;
      }
      if(modal||typing)return;
      e.preventDefault();runAction(bound.id);
    });
    // The original renderer clears its list before fetching. Insert the skeleton
    // after that synchronous part, and remove only this invocation's placeholder.
    let runsEpoch=0;const baseRuns=window.renderRuns;
    window.renderRuns=async function(...args){const epoch=++runsEpoch,runs=el('runs');const pending=baseRuns(...args);let skeleton;
      if(!runs.children.length){skeleton=document.createElement('div');skeleton.className='skeleton-card';skeleton.setAttribute('aria-label','正在载入运行记录');skeleton.innerHTML='<div class="skeleton"></div><div class="skeleton"></div><div class="skeleton"></div>';runs.append(skeleton);}
      runs.setAttribute('aria-busy','true');try{return await pending;}finally{skeleton?.remove();if(epoch===runsEpoch)runs.removeAttribute('aria-busy');}
    };
    renderLogs(true);updateBar();setInterval(updateBar,1000);
  });
})();
