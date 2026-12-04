/* LitPilot 工作台 —— 无框架、无构建，一个文件。

   三栏：左=模块与会话（写综述/找论文/核对论文各一行，展开是各自的会话）；
        中=输入卡 + 阶段卡（执行步骤 ↔ 对比表与结论 / 找论文结果）；
        右=本轮详情（第 n 轮运行 → 指标 / 抽取 / 召回）。

   会话存在 localStorage 里，每个模块各自一份，主题、论文、结果互不干扰。
   所有运行数据仍然来自后端的 SSE 与 /api/runs/{id}/result —— 会话只负责"把它们归到哪一格"。
*/

const $ = (id) => document.getElementById(id);

/* ---------- 常量 ---------- */
const MODE_UI = {
  review: { label: "输入你想综述的主题，看看别人都做到了什么程度。", button: "运行任务", placeholder: "例如：检索增强生成中的片段切分策略对比" },
  find: { label: "想找哪篇论文？", button: "查找", placeholder: "论文题名、关键词、arXiv 编号（2005.11401）或 DOI 都行" },
  verify: { label: "要核对哪篇论文？", button: "核对", placeholder: "arXiv 编号（如 2005.11401），或切到下方粘贴正文" },
};

const MODULE_UI = {
  review: { name: "写综述", hint: "一个主题换一张可核对的对比表" },
  find: { name: "找论文", hint: "题名 / 关键词 / 编号，先定下读哪几篇" },
  verify: { name: "核对论文", hint: "论文里的数字能不能翻回来源" },
  chat: { name: "在线问AI", hint: "问用法、问指标，或让它读你选中的会话" },
};

const MODULE_ICON = {
  review: '<svg class="module-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 10h18M9 10v10M3 15h6"/></svg>',
  find: '<svg class="module-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="6.5"/><path d="M16 16l4.5 4.5"/></svg>',
  verify: '<svg class="module-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l7 3v5.5c0 4.4-3 7.6-7 9.5-4-1.9-7-5.1-7-9.5V6l7-3z"/><path d="M9 12l2.2 2.2L15.5 10"/></svg>',
  chat: '<svg class="module-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a8 8 0 0 1-8 8H7l-4 3v-5.2A8 8 0 0 1 3 12a8 8 0 0 1 8-8h2a8 8 0 0 1 8 8z"/><path d="M8.5 11h7M8.5 14.5h4"/></svg>',
};

// 左栏的四种模块，顺序固定（和落地页一致：找论文在前，写综述在后）
const MODULE_ORDER = ["find", "review", "verify", "chat"];

const STEP_OF = {
  planner: 1, search: 2, memory: 2,
  fetch: 3, parse: 3, extract: 3, verify: 3,
  table: 4, critic: 5, cluster: 6,
  synth: 6, metrics: 6, done: 6,
};
const STEP_NAME = {
  1: "界定问题与边界", 2: "检索近五年代表工作", 3: "逐篇精读并抽取字段",
  4: "横向对比成表", 5: "逐条核对出处", 6: "归纳共识与空白",
};
const NODE_LABEL = {
  planner: "PLAN", search: "SEARCH", fetch: "FETCH", parse: "PARSE",
  extract: "EXTRACT", verify: "VERIFY", table: "TABLE", critic: "CRITIC",
  memory: "MEMORY", synth: "SYNTH", metrics: "METRIC", done: "DONE",
  cluster: "CLUSTER", llm: "LLM",
};

const STORE_KEY = "litpilot.sessions.v1";
// 第一次打开（一个会话都没有）时给一个能直接点运行的示例主题；
// 之后新建的会话一律留空——那是用户自己要写的。
const DEMO_TOPIC = "面向长文档的检索增强生成中片段切分与重排序的对比研究";

const state = {
  module: "review",
  sessionId: null,
  sessions: null,

  view: "steps",          // 中栏（写综述）：steps | results
  runId: null, es: null, events: 0, step: 0, conclusion: "", followups: [],
  runLive: false, opened: {}, runCache: new Map(), esRunId: null, traceRunId: null,
  reviewStarts: new Map(), runHealth: null,

  findItems: [], findPicked: new Set(), findSeq: 0, findData: null,
  findYear: 0, findSort: "rel", findHasPdf: false, findTop: false,
  findSources: new Set(["arXiv", "OpenAlex", "Crossref", "S2", "DOAJ", "EuropePMC", "PubMed"]), findCites: {},

  gateQueries: [], gateTimer: null, gateSubmission: null,
  // 左栏的临时界面状态（不落盘）：搜索词、批量模式、选中集合、是否展开已归档
  ui: { q: {}, searching: {}, batch: {}, sel: {}, arch: {} },
  // 每一步的首/末事件时间，用来在步骤名后显示用时
  stepTimes: {}, stepClock: null,
  paused: false,
  chatDefaultModel: "",
  chatBusy: false, chatAbort: null, chatBusySession: null,
  // 追问：按 run_id 存问答对，切换会话/轮次不会串
  asks: new Map(), resultRunId: null,
  verifyJobId: null,
};

/* ---------- 会话存储 ---------- */
function loadSessions() {
  try {
    const raw = localStorage.getItem(STORE_KEY);
    if (raw) {
      const data = JSON.parse(raw);
      return {
        review: data.review || [], find: data.find || [],
        verify: data.verify || [], chat: data.chat || [],
      };
    }
  } catch { /* 坏数据就当没有 */ }
  return { review: [], find: [], verify: [], chat: [] };
}

function saveSessions() {
  try { localStorage.setItem(STORE_KEY, JSON.stringify(state.sessions)); } catch { /* 隐私模式忽略 */ }
}

function sessionsOf(module) {
  if (!state.sessions[module]) state.sessions[module] = [];
  return state.sessions[module];
}

function activeSession() {
  const list = sessionsOf(state.module);
  return list.find((s) => s.id === state.sessionId) || null;
}

function newId() {
  return Date.now().toString(36) + Math.random().toString(36).slice(2, 6);
}

function sessionTitle(module, payload) {
  if (module === "review") return payload.topic || "新会话";
  if (module === "find") return payload.query || "新会话";
  return payload.arxiv || "粘贴正文";
}

function createSession(module) {
  const s = { id: newId(), module, at: Date.now(), title: "新会话", view: "steps", mock: false };
  if (module === "review") { s.topic = ""; s.runs = []; s.uploads = []; }
  if (module === "find") { s.query = ""; s.items = []; s.rerank = ""; s.notes = []; }
  if (module === "verify") { s.arxiv = ""; s.text = ""; s.report = null; }
  if (module === "chat") {
    s.title = "新对话";
    s.messages = [];
    s.attach = [];        // 勾选的其他会话 id，最多 5 个
    s.report = null;      // 待审的论文报告（一个）
    s.refs = [];          // 补充文献（可多个）
    s.chatModel = "";     // 空 = 跟随全局默认模型
    s.effort = "medium";
  }
  sessionsOf(module).unshift(s);
  saveSessions();
  return s;
}

/* ---------- 左栏渲染 ---------- */
function sessionMatches(s, q) {
  if (!q) return true;
  const blob = [s.title, s.topic, s.query, s.arxiv].filter(Boolean).join(" ").toLowerCase();
  return blob.includes(q.toLowerCase());
}

function sessionRow(key, s, checked) {
  const active = state.module === key && s.id === state.sessionId;
  if (state.ui.batch[key]) {
    return `<label class="session pick${checked ? " sel" : ""}">
      <input type="checkbox" data-pick="${s.id}" data-mod="${key}" ${checked ? "checked" : ""} />
      <span class="session-title">${esc(s.title)}</span>
    </label>`;
  }
  return `<div class="session${active ? " active" : ""}" data-session="${s.id}" data-mod="${key}"
       role="button" tabindex="0" title="${esc(s.title)}">
    <span class="session-title">${esc(s.title)}</span>
    <button class="session-act" type="button" data-rename="${s.id}" data-mod="${key}" title="重命名">✎</button>
    <button class="session-act" type="button" data-del="${s.id}" data-mod="${key}" title="删除">×</button>
  </div>`;
}

function moduleHtml(key) {
  const meta = MODULE_UI[key];
  const all = sessionsOf(key);
  const archived = all.filter((s) => s.archived);
  const alive = all.filter((s) => !s.archived);
  const q = (state.ui.q[key] || "").trim();
  const rows = alive.filter((s) => sessionMatches(s, q));
  const active = state.module === key;
  const open = !!state.openModules[key];
  const batch = !!state.ui.batch[key];
  const sel = state.ui.sel[key] || new Set();
  const showArch = !!state.ui.arch[key];
  return `<section class="module${active ? " active" : ""}${open ? " open" : ""}${batch ? " batch" : ""}" data-module="${key}">
    <button class="module-head" data-module="${key}" role="tab" aria-selected="${active}">
      ${MODULE_ICON[key]}
      <span class="module-name">${meta.name}</span>
      <span class="module-count">${alive.length ? alive.length + " 个会话" : ""}</span>
      <span class="chev">▶</span>
    </button>
    <div class="sessions" ${open ? "" : "hidden"}>
      <div class="module-tools">
        <button class="mtool${state.ui.searching[key] ? " on" : ""}" type="button" data-search="${key}" title="搜索会话名">🔍</button>
        <button class="mtool${batch ? " on" : ""}" type="button" data-batch="${key}" title="批量操作（归档 / 删除）">☑</button>
        ${q ? `<span class="mtool-q">“${esc(q)}”</span>` : ""}
      </div>
      ${state.ui.searching[key] ? `<input class="session-search" data-q="${key}" value="${esc(q)}" placeholder="按会话名搜索…" />` : ""}
      ${batch ? `<div class="batch-bar">
          <span>已选 <b>${sel.size}</b> 个</span>
          <button class="mini" type="button" data-archive-sel="${key}">归档</button>
          <button class="mini danger" type="button" data-del-sel="${key}">删除</button>
          <button class="mini" type="button" data-cancel-batch="${key}">取消</button>
        </div>` : ""}
      ${rows.map((s) => sessionRow(key, s, sel.has(s.id))).join("")
        || `<p class="sessions-empty">${q ? "没有匹配的会话" : "还没有会话，点下面新建。"}</p>`}
      <button class="session-new" type="button" data-new="${key}">＋ 新建${key === "chat" ? "对话" : "会话"}</button>
      ${archived.length ? `<button class="archive-toggle" type="button" data-arch="${key}">已归档（${archived.length}）${showArch ? " ▲" : " ▼"}</button>` : ""}
      ${showArch ? archived.map((s) => `<div class="session archived" data-session="${s.id}" data-mod="${key}">
          <span class="session-title">${esc(s.title)}</span>
          <button class="session-act" type="button" data-restore="${s.id}" data-mod="${key}" title="恢复到列表">↩</button>
          <button class="session-act" type="button" data-del="${s.id}" data-mod="${key}" title="彻底删除">×</button>
        </div>`).join("") : ""}
    </div>
  </section>`;
}

function renderModules() {
  $("modules").innerHTML = MODULE_ORDER.map((key) => (MODULE_UI[key] ? moduleHtml(key) : "")).join("");
}

/* 左栏的点击全部走委托：重渲染后不用重新绑定，逻辑也只有一处 */
async function onModulesClick(e) {
  const act = e.target.closest("[data-rename],[data-del],[data-restore],[data-search],[data-batch],[data-arch],[data-archive-sel],[data-del-sel],[data-cancel-batch],[data-new]");
  if (act) {
    const d = act.dataset;
    if (d.rename) return renameSession(d.mod, d.rename);
    if (d.del) return deleteSession(d.mod, d.del);
    if (d.restore) return restoreSession(d.mod, d.restore);
    if (d.search) { state.ui.searching[d.search] = !state.ui.searching[d.search]; return renderModules(); }
    if (d.batch) { toggleBatch(d.batch); return; }
    if (d.arch) { state.ui.arch[d.arch] = !state.ui.arch[d.arch]; return renderModules(); }
    if (d.archiveSel) return archiveSelected(d.archiveSel);
    if (d.delSel) return deleteSelected(d.delSel);
    if (d.cancelBatch) { toggleBatch(d.cancelBatch); return; }
    if (d.new) return newSessionFor(d.new);
  }
  const row = e.target.closest(".session[data-session]");
  if (row) openSession(row.dataset.mod, row.dataset.session);
  const head = e.target.closest(".module-head");
  if (head) {
    const key = head.dataset.module;
    state.openModules[key] = !state.openModules[key];
    if (state.openModules[key]) setModule(key);
    renderModules();
  }
}

function onModulesChange(e) {
  const id = e.target.dataset.pick;
  if (!id) return;
  const mod = e.target.dataset.mod;
  const set = state.ui.sel[mod] || (state.ui.sel[mod] = new Set());
  if (e.target.checked) set.add(id); else set.delete(id);
  renderModules();
}

function onModulesInput(e) {
  const key = e.target.dataset.q;
  if (!key) return;
  state.ui.q[key] = e.target.value;
  renderModules();
  const el = document.querySelector(`[data-q="${key}"]`);
  if (el) { el.focus(); el.setSelectionRange(el.value.length, el.value.length); }
}

function toggleBatch(module) {
  state.ui.batch[module] = !state.ui.batch[module];
  state.ui.sel[module] = new Set();
  renderModules();
}

function newSessionFor(module) {
  const s = createSession(module);
  state.openModules[module] = true;
  state.module = module;
  state.sessionId = s.id;
  // 新会话没有任何结果：把"正在看哪一轮"一并重置，否则右栏还挂着上一个会话的那一轮，
  // 看起来像"新建了但界面没刷新"。
  state.runId = null;
  state.runLive = false;
  state.resultRunId = null;
  renderModules();
  applySession();
  if (module === "review") {
    resetStage();
    renderRuns();
    showStage("steps");
  }
}

function openSession(module, id) {
  state.module = module;
  state.sessionId = id;
  state.openModules[module] = true;
  renderModules();
  applySession();
}

async function renameSession(module, id) {
  const s = sessionsOf(module).find((x) => x.id === id);
  if (!s) return;
  const next = await askText("重命名这个会话：", s.title || "");
  if (next === null) return;
  const title = next.trim().slice(0, 60);
  if (!title) return;
  s.title = title;
  if (module === "review" && !s.runs?.length) s.topic = title;
  saveSessions();
  renderModules();
  if (state.module === module && state.sessionId === id) applySession();
}

async function deleteSession(module, id) {
  const s = sessionsOf(module).find((x) => x.id === id);
  if (!s) return;
  if (!await askConfirmation(`删除「${s.title || "未命名"}」？会从列表移除，可在提示中撤销。`)) return;
  state.sessions[module] = sessionsOf(module).filter((x) => x.id !== id);
  if (state.module === module && state.sessionId === id) {
    const next = sessionsOf(module)[0];
    state.sessionId = next ? next.id : "";
    if (!next) {
      const fresh = createSession(module);
      state.sessionId = fresh.id;
    }
  }
  saveSessions();
  renderModules();
  if (state.module === module) applySession();
}

function restoreSession(module, id) {
  const s = sessionsOf(module).find((x) => x.id === id);
  if (!s) return;
  s.archived = false;
  delete s.archivedAt;
  saveSessions();
  renderModules();
}

function archiveSelected(module) {
  const sel = state.ui.sel[module] || new Set();
  if (!sel.size) return;
  sessionsOf(module).forEach((s) => {
    if (sel.has(s.id)) { s.archived = true; s.archivedAt = Date.now(); }
  });
  saveSessions();
  toggleBatch(module);
}

async function deleteSelected(module) {
  const sel = state.ui.sel[module] || new Set();
  if (!sel.size) return;
  if (!await askConfirmation(`删除选中的 ${sel.size} 个会话？会从列表移除，可在提示中撤销。`)) return;
  state.sessions[module] = sessionsOf(module).filter((s) => !sel.has(s.id));
  if (state.module === module && !sessionsOf(module).some((s) => s.id === state.sessionId)) {
    const next = sessionsOf(module)[0];
    state.sessionId = next ? next.id : createSession(module).id;
  }
  saveSessions();
  toggleBatch(module);
  if (state.module === module) applySession();
}

/* ---------- 阶段区（中栏） ---------- */
function showStage(which) {
  $("stepsCard").hidden = which !== "steps";
  $("resultsCard").hidden = which !== "results";
  $("findBlock").hidden = which !== "find";
  $("stage").hidden = which === "none";
}

function hasRuns() {
  const s = activeSession();
  return !!(s && s.runs && s.runs.length);
}

function showView(view) {
  state.view = view;
  const s = activeSession();
  if (s && state.module === "review") { s.view = view; saveSessions(); }
  if (state.module !== "review") return;
  showStage(view === "results" ? "results" : "steps");
  $("toResults").hidden = view !== "steps" || !hasRuns();
}

/* 切换模块：保证该模块至少有一个会话，然后按会话内容重画中栏 */
function setModule(module) {
  if (!MODULE_UI[module]) return;
  state.module = module;
  state.openModules = { review: false, find: false, verify: false, chat: false };
  state.openModules[module] = true;
  const list = sessionsOf(module);
  if (!list.length) {
    const s = createSession(module);
    if (module === "review") { s.topic = DEMO_TOPIC; s.title = DEMO_TOPIC; saveSessions(); }
    state.sessionId = s.id;
  } else if (!list.some((s) => s.id === state.sessionId)) {
    state.sessionId = list[0].id;
  }
  renderModules();
  applySession();
}


/* 把当前会话的内容铺到三栏里 */
function applySession() {
  if (state.findActive) { state.findActive.close(); state.findActive = null; }
  state.findSeq += 1;
  const s = activeSession();
  $("mockToggle").checked = !!s?.mock;
  const module = state.module;
  const chatting = module === "chat";
  // 聊天时把工作区收成两列（左栏 + 对话），右栏直接让出空间
  document.querySelector(".workspace").classList.toggle("chat-mode", chatting);
  $("chatPane").hidden = !chatting;
  // 「找论文」只要输入框、篇数、上传；下载超时/确认检索词/运行提示都属于写综述
  const finding = module === "find";
  if (module !== "review") stopStepClock();   // 计时只属于写综述界面
  $("reviewOpts").hidden = finding;
  // 「最多 N 篇 + 近 N 年」挪到底行，同样只在写综述时出现
  if ($("reviewScope")) $("reviewScope").hidden = module !== "review" || chatting;
  $("findOpts").hidden = !finding;
  $("similarBtn").hidden = !finding;
  if ($("seedHint")) {
    const pend = state.module === "review" && activeSession() && activeSession().pendingSeeds;
    if (pend && pend.length) alertSeedHint(activeSession());
    else $("seedHint").hidden = true;
  }
  $("askRow").classList.toggle("find-mode", finding);
  $("askCard").hidden = module === "verify" || chatting;
  $("stage").hidden = chatting;
  $("verifyBlock").hidden = module !== "verify" || chatting;
  $("rightPane").hidden = module !== "review" || chatting;
  // 右栏只在写综述时存在：其余模块把那一列也收掉，否则右侧会留一条 328px 的空带
  document.querySelector(".workspace").classList.toggle("no-right", module !== "review");
  $("streamState").hidden = true;

  if (chatting) {
    renderChat();
    return;
  }
  if (module === "review") {
    // 离开上一个会话的实时流：它属于那个会话，回来时按 trace 续上，不会互相串台
    const prev = state.runId;
    hydrateLiveFrom(s);
    if (prev && prev !== state.runId && state.es) { state.es.close(); state.es = null; state.esRunId = null; }
    
    $("askLabel").textContent = MODE_UI.review.label;
    // runBtn 的文案由 syncRunButtons 决定（运行 / 暂停任务 / 继续任务），这里不能写死
    $("topic").placeholder = MODE_UI.review.placeholder;
    $("topic").value = s ? s.topic || "" : "";
    if (s && Number.isFinite(s.recentYears)) $("yearSel").value = String(s.recentYears);
    renderUploads();
    openReviewSession();
  } else if (module === "find") {
    $("endBtn").hidden = true;      // 结束任务只属于写综述，别在找论文里误伤那一轮
    $("askLabel").textContent = MODE_UI.find.label;
    $("runBtn").textContent = MODE_UI.find.button;
    $("topic").placeholder = MODE_UI.find.placeholder;
    $("topic").value = s ? s.query || "" : "";
    state.findPicked = new Set();
    state.findCites = {};
    if (s && s.items && s.items.length) {
      renderFind({ items: s.items, rerank: s.rerank || "bm25", notes: s.notes || [], timings: s.timings || [] });
    } else {
      resetFindStage();
    }
    showStage("find");
    if (s && s.findTaskId) attachFindTask(s.findTaskId, s, null, state.findSeq);
  } else {
    $("endBtn").hidden = true;
    $("verifyArxiv").value = s ? s.arxiv || "" : "";
    $("verifyText").value = s ? s.text || "" : "";
    $("verifyBtn").disabled = false;
    $("verifyBtn").textContent = "核对";
    if (s && s.report) renderVerify(s.report);
    else resetVerify();
    showStage("none");
  }
}

/* ---------- 启动 ---------- */
async function refreshHealth() {
  try {
    const h = await (await fetch("/api/health")).json();
    const pill = $("healthPill");
    if (h.llm_ready) {
      pill.textContent = `已配置模型 · ${h.model}`;
      pill.className = "pill ok";
    } else {
      pill.textContent = "未配置 API key · 仅离线语料";
      pill.className = "pill warn";
    }
    // 状态标和「模型设置」在同一行，放不下时靠省略号收尾，完整信息留在 title 里
    pill.title = `${pill.textContent} · 点这里打开模型设置`;
    return h;
  } catch {
    $("healthPill").textContent = "服务未连接";
    $("healthPill").className = "pill warn";
    return null;
  }
}

/* ---------- 错误翻译：前端只显示"原因 + 怎么办"，不显示代码报错 ---------- */
function whyFailed(e, what) {
  const msg = String((e && e.message) || e || "").trim();
  if (/abort|cancel/i.test(msg)) return "已取消。";
  if (/failed to fetch|load failed|networkerror|network request failed/i.test(msg)) {
    return "原因：连不上后端（服务可能已停止或端口被占用）；建议：确认 start.bat 窗口还开着，再刷新页面重试";
  }
  if (/timeout|timed out/i.test(msg)) {
    return "原因：等太久了（网络慢或对方繁忙）；建议：稍后重试";
  }
  if (/^\d{3}$/.test(msg) || /^HTTP \d{3}$/.test(msg)) {
    return whyHttp(Number(msg.replace("HTTP ", "")));
  }
  return what ? `原因：${what}没成功（${msg}）；建议：重试一次，反复失败请反馈` : msg;
}

function whyHttp(status) {
  if (status === 404) return "原因：这个内容不存在（可能已被清理）；建议：刷新页面后重试";
  if (status === 402) return "原因：额度不足；建议：到模型后台充值或换一个 Key";
  if (status === 429) return "原因：请求太频繁被限流；建议：等 1-2 分钟再试";
  if (status >= 500) return `原因：服务端出了点问题（HTTP ${status}）；建议：重试一次，仍失败请把终端日志发来`;
  return `原因：请求没被接受（HTTP ${status}）；建议：检查输入后重试`;
}

/* ---------- 找论文：上传 PDF，匹配原论文并查找相关工作 ---------- */
async function findSimilar(file, force) {
  if (state.findActive) { state.findActive.close(); state.findActive = null; }
  const seq = ++state.findSeq;
  const s = activeSession();
  if (s) delete s.findTaskId;
  const st = $("findStatus");
  st.hidden = false;
  st.className = "verify-status";
  st.textContent = `正在读取《${file.name}》的题名与标识，匹配原论文并查找相关工作…`;
  const limit = Number($("findLimit").value) || 20;
  const mock = $("mockToggle").checked;
  let d;
  try {
    const r = await fetch(
      `/api/find/similar?limit=${limit}&mock=${mock}&force=${force ? 1 : 0}&filename=${encodeURIComponent(file.name)}`,
      { method: "POST", body: file },
    );
    d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || whyHttp(r.status));
  } catch (e) {
    if (seq !== state.findSeq) return;
    // 自动判定可能误杀：把理由说清楚，再给一次"就是要当论文用"的机会
    const msg = String(e.message || "");
    if (msg.includes("不像一篇论文") && await askConfirmation(`${msg}\n\n仍然按论文处理吗？`)) {
      await findSimilar(file, true);
      return;
    }
    st.textContent = msg.includes("原因：") ? msg : whyFailed(e, "读取这篇论文");
    st.className = "verify-status error";
    return;
  }
  if (seq !== state.findSeq) return;
  state.findPicked.clear();
  state.findCites = {};
  if (s) {
    s.query = d.topic;
    s.title = d.topic;
    s.items = d.items || [];
    s.rerank = d.rerank || "bm25";
    s.notes = d.notes || [];
    saveSessions();
  }
  $("topic").value = d.topic;
  renderFind(d);
  showStage("find");
  const how = d.extracted_by === "ocr" ? "（扫描件，已用 OCR 识别）" : "";
  st.textContent = d.matched
    ? `已匹配原论文，结果共 ${(d.items || []).length} 篇${how}`
    : `已读取上传论文，在线记录尚未匹配；结果共 ${(d.items || []).length} 篇${how}`;
}

/* ---------- 写综述：上传本地论文 ---------- */
function renderUploads() {
  const s = activeSession();
  const box = $("uploadList");
  const list = (s && s.uploads) || [];
  if (!list.length) { box.hidden = true; box.innerHTML = ""; return; }
  box.hidden = false;
  box.innerHTML = list.map((u) => `
    <span class="chat-chip upload" title="${esc(u.reason || "")}">
      <span>${esc(u.paper.title)}${u.paper.authors?.length ? " · " + esc(u.paper.authors[0]) : ""}</span>
      <button type="button" data-del-upload="${esc(u.paper.paper_id)}" title="移除">×</button>
    </span>`).join("");
}

async function uploadReviewFiles(files) {
  const s = activeSession();
  if (!s || state.module !== "review") return;
  s.uploads = s.uploads || [];
  for (const file of files) {
    if (s.uploads.length >= 5) {
      pushEvent({ node: "planner", status: "warn", ts: new Date().toISOString(),
        title: "最多上传 5 篇论文", ungrouped: true });
      break;
    }
    try {
      const r = await fetch(`/api/upload/paper?filename=${encodeURIComponent(file.name)}`,
        { method: "POST", body: file });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d.detail || whyHttp(r.status));
      if (!d.is_paper) {
        // 识别结果认为不是论文：告知，并且不加入本轮分析
        pushEvent({ node: "planner", status: "warn", ts: new Date().toISOString(),
          title: `《${d.filename}》没有当成论文：${d.reason}`, ungrouped: true,
          decision: "这篇不参与本轮分析；换一篇有摘要/参考文献的 PDF 再试" });
        continue;
      }
      s.uploads.push(d);
      pushEvent({ node: "planner", status: "ok", ts: new Date().toISOString(),
        title: `已加入《${d.paper.title}》（${d.reason}）`, ungrouped: true,
        decision: "与检索到的论文一起进入后续步骤；对比表里会注明「用户上传」" });
    } catch (e) {
      pushEvent({ node: "planner", status: "warn", ts: new Date().toISOString(),
        title: whyFailed(e, `上传《${file.name}》`), ungrouped: true });
    }
  }
  saveSessions();
  renderUploads();
}

/* ---------- 在线问AI ---------- */
let chatModelsLoaded = false;

async function loadChatModels(force = false) {
  // force=true：全局模型刚被切换过，"跟随全局默认"那一项的模型名要重取
  if (chatModelsLoaded && !force) return;
  chatModelsLoaded = true;
  let data = {};
  try { data = await (await fetch("/api/models")).json(); } catch { return; }
  const def = data.current || "";
  state.chatDefaultModel = def;
  const groups = [];
  // 「跟随全局默认」只作为下拉里的一个分组出现；不点开时，闭合的控件显示的是
  // 那个具体的模型名——否则用户永远看不出来自己实际在用哪个模型。
  if (def) {
    groups.push(`<optgroup label="跟随全局默认"><option value="">${esc(def)}</option></optgroup>`);
  }
  for (const g of data.groups || []) {
    const models = g.models || [];
    if (!models.length) continue;
    groups.push(`<optgroup label="${esc(g.label)}">`
      + models.map((m) => `<option value="${esc(m)}">${esc(m)}</option>`).join("")
      + `</optgroup>`);
  }
  $("chatModel").innerHTML = groups.join("") || '<option value="">（还没有可用模型）</option>';
  // 选项是异步拿到的：填好之后再回填一次当前值，闭合时显示的才是模型名
  const cur = activeSession();
  if (cur) $("chatModel").value = cur.chatModel || "";
}

function renderChat() {
  const s = activeSession();
  if (!s) return;
  loadChatModels();
  const log = $("chatLog");
  const msgs = s.messages || [];
  // 思考中：占位气泡就放在"下一句 AI 回答"的位置，秒数在这里跳，
  // 不占用发送键（发送键只负责"结束"）。
  const thinking = (state.chatBusy && state.chatBusySession === s.id)
    ? `<div class="msg assistant thinking">
         <div class="msg-role">LitPilot AI</div>
         <div class="msg-body">思考中… <span id="thinkSecs">0</span> 秒</div>
       </div>`
    : "";
  log.innerHTML = (msgs.length
    ? msgs.map((m) => `
      <div class="msg ${m.role}${m.error ? " error" : ""}">
        <div class="msg-role">${m.role === "user" ? "你" : "LitPilot AI"}</div>
        <div class="msg-body">${esc(m.content).replace(/\n/g, "<br />")}</div>
        ${m.ms || m.tokens
          ? `<div class="msg-meta">${m.ms ? `用时 ${(m.ms / 1000).toFixed(1)} 秒` : ""}${
              m.tokens ? `${m.ms ? " · " : ""}${m.tokens} tokens` : ""}</div>`
          : ""}
      </div>`).join("")
    : `<div class="chat-empty">
        <b>可以这样问：</b><br />
        · 这个工具怎么用？三个功能区分别做什么？<br />
        · 引用可核对率（CCR）是怎么算的？<br />
        · 选中左侧「写综述」的会话后，让它总结那一轮跑出了什么。
      </div>`) + thinking;
  log.scrollTop = log.scrollHeight;
  $("chatModel").value = s.chatModel || "";
  $("chatEffort").value = s.effort || "medium";
  $("effortWrap").dataset.level = s.effort || "medium";
  chatChips();
}

/* 上传/勾选的东西都贴在「＋」右边：会话数、待审报告、补充文献各一个 chip */
function chatChips() {
  const s = activeSession();
  const box = $("chatFiles");
  if (!s || !box) return;
  const items = [];
  const n = (s.attach || []).length;
  if (n) {
    items.push(`<span class="chat-chip" data-open-attach="1" title="点开管理附加会话">
      <span>会话 ${n}</span><button type="button" data-del-attach="1" title="清空">×</button></span>`);
  }
  if (s.report) {
    items.push(`<span class="chat-chip report"><span>待审报告：${esc(s.report.name)}</span>
      <button type="button" data-del-file="report" title="移除">×</button></span>`);
  }
  (s.refs || []).forEach((x) => {
    items.push(`<span class="chat-chip"><span>参考：${esc(x.name)}</span>
      <button type="button" data-del-file="${esc(x.id)}" title="移除">×</button></span>`);
  });
  // 本会话累计用量：成本可见性，和「推理强度」是一套东西
  if (s.chatTokens) {
    items.push(`<span class="chat-chip tokens" title="本会话累计消耗（按官方价估算）">
      ≈ ${s.chatTokens.toLocaleString()} tokens${s.chatCost ? ` · $${s.chatCost.toFixed(4)}` : ""}</span>`);
  }
  box.innerHTML = items.join("");
}

/* 把一个会话压成"服务端能看懂的小卡片"：只传 id 和必要信息，
   真正的表格/结论由服务端按 run_id 从 data/runs 读，保证和磁盘一致。 */
function sessionContext(id) {
  for (const m of ["review", "find", "verify"]) {
    const s = sessionsOf(m).find((x) => x.id === id);
    if (!s) continue;
    if (m === "review") {
      return {
        module: "写综述", title: s.title, topic: s.topic,
        runIds: (s.runs || []).map((r) => r.runId).slice(0, 3),
      };
    }
    if (m === "find") {
      return {
        module: "找论文", title: s.title, topic: s.query,
        note: (s.items || []).slice(0, 6).map((i) => i.title).join("；") || "还没有检索结果",
      };
    }
    const rep = s.report;
    return {
      module: "核对论文", title: s.title, topic: s.arxiv || "粘贴正文",
      note: s.arxiv ? `arXiv:${s.arxiv}` : "",
      report: rep ? {
        verdicts: rep.counts || {},
        claims: (rep.claims || []).slice(0, 6).map((c) => ({
          verdict: c.verdict, quote: String(c.quote || "").slice(0, 80),
        })),
      } : null,
    };
  }
  return null;
}

async function sendChat() {
  const s = activeSession();
  if (!s) return;
  if (state.chatBusy) return stopChat();
  const text = $("chatInput").value.trim();
  if (!text) { $("chatInput").focus(); return; }
  s.messages = s.messages || [];
  s.messages.push({ role: "user", content: text, at: Date.now() });
  if (s.messages.length === 1 && (!s.title || s.title === "新对话") && text.length <= 30) s.title = text;
  $("chatInput").value = "";
  saveSessions();
  renderModules();
  renderChat();

  const btn = $("chatSend");
  state.chatBusy = true;
  state.chatBusySession = s.id;
  state.chatAbort = new AbortController();
  const t0 = Date.now();
  btn.textContent = "结束";
  // 秒数显示在对话里的占位气泡上（就是下一句回答的位置），按钮只负责结束
  const ticker = setInterval(() => {
    const el = document.getElementById("thinkSecs");
    if (el) el.textContent = String(Math.round((Date.now() - t0) / 1000));
  }, 500);
  renderChat();

  const attachments = [];
  if (s.report) attachments.push({ id: s.report.id, name: s.report.name, kind: "report" });
  (s.refs || []).forEach((x) => attachments.push({ id: x.id, name: x.name, kind: "ref" }));
  const contexts = (s.attach || []).map(sessionContext).filter(Boolean);

  try {
    const r = await fetch("/api/chat", {
      method: "POST", headers: { "Content-Type": "application/json" },
      signal: state.chatAbort.signal,
      body: JSON.stringify({
        messages: s.messages.map((m) => ({ role: m.role, content: m.content })),
        contexts, attachments, model: s.chatModel || "", effort: s.effort || "medium",
      }),
    });
    const d = await r.json().catch(() => ({}));
    // 每次回答都带用量：会话级的 tokens 累加，成本可见性和"推理强度"是配套的
    if (r.ok && d.usage && d.usage.tokens) {
      s.chatTokens = (s.chatTokens || 0) + d.usage.tokens;
      s.chatCost = (s.chatCost || 0) + (d.usage.cost_usd || 0);
    }
    s.messages.push({
      role: "assistant",
      content: r.ok ? d.answer : (d.detail || whyHttp(r.status)),
      at: Date.now(), ms: Date.now() - t0, error: !r.ok,
      tokens: r.ok && d.usage ? d.usage.tokens : 0,
    });
  } catch (e) {
    const aborted = e.name === "AbortError";
    s.messages.push({
      role: "assistant",
      content: aborted ? "已结束这次回答（你点的）。" : whyFailed(e, "发送"),
      at: Date.now(), ms: Date.now() - t0, error: true,
    });
  } finally {
    clearInterval(ticker);
    state.chatBusy = false;
    state.chatBusySession = null;
    state.chatAbort = null;
    btn.textContent = "发送";
    saveSessions();
    renderChat();
  }
}

function stopChat() {
  if (state.chatAbort) state.chatAbort.abort();
}

async function uploadChat(kind, file) {
  const r = await fetch(`/api/chat/upload?kind=${kind}&filename=${encodeURIComponent(file.name)}`,
    { method: "POST", body: file });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.detail || whyHttp(r.status));
  return d;
}

async function onReportPicked(e) {
  const file = e.target.files && e.target.files[0];
  e.target.value = "";
  if (!file) return;
  const s = activeSession();
  if (!s) return;
  try {
    s.report = await uploadChat("report", file);
    saveSessions();
    renderChat();
  } catch (err) {
    notify(whyFailed(err, "上传"));
  }
}

async function onRefsPicked(e) {
  const files = [...(e.target.files || [])];
  e.target.value = "";
  const s = activeSession();
  if (!s || !files.length) return;
  s.refs = s.refs || [];
  for (const f of files) {
    if (s.refs.length >= 5) break;
    try {
      s.refs.push(await uploadChat("ref", f));
    } catch (err) {
      notify(whyFailed(err, `上传《${f.name}》`));
    }
  }
  saveSessions();
  renderChat();
}

function openAttach() {
  const s = activeSession();
  if (!s) return;
  const chosen = new Set(s.attach || []);
  const rows = [];
  for (const m of ["review", "find", "verify"]) {
    for (const x of sessionsOf(m)) {
      if (x.archived) continue;
      const done = m === "review" ? (x.runs || []).length : (m === "find" ? (x.items || []).length : !!x.report);
      rows.push(`<label class="attach-row${done ? "" : " empty"}">
        <input type="checkbox" data-att="${x.id}" ${chosen.has(x.id) ? "checked" : ""} ${done ? "" : "disabled"} />
        <span class="attach-mod">${MODULE_UI[m].name}</span>
        <span class="attach-title">${esc(x.title || "未命名")}${done ? "" : "（还没有结果）"}</span>
      </label>`);
    }
  }
  $("attachList").innerHTML = rows.join("") || '<p class="hint">还没有可附加的会话。</p>';
  $("attachDialog").showModal();
}

function saveAttach() {
  const s = activeSession();
  if (!s) return;
  const picked = [...$("attachList").querySelectorAll("input[data-att]:checked")].map((i) => i.dataset.att);
  if (picked.length > 5) { notify("最多选 5 个会话。"); return; }
  s.attach = picked;
  saveSessions();
  $("attachDialog").close();
  renderChat();
}

async function boot() {
  state.sessions = loadSessions();
  state.openModules = { review: true };

  await refreshHealth();
  $("mockToggle").addEventListener("change", () => {
    const session = activeSession();
    if (session) { session.mock = $("mockToggle").checked; saveSessions(); }
  });

  // 左栏：搜索 / 批量 / 重命名 / 归档，全部走事件委托
  $("modules").addEventListener("click", onModulesClick);
  $("modules").addEventListener("change", onModulesChange);
  $("modules").addEventListener("input", onModulesInput);

  // 在线问AI
  $("chatSend").onclick = sendChat;
  $("chatInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendChat(); }
  });
  $("chatPlus").onclick = (e) => {
    e.stopPropagation();
    $("plusMenu").hidden = !$("plusMenu").hidden;
  };
  $("plusMenu").addEventListener("click", (e) => {
    const b = e.target.closest("[data-plus]");
    if (!b) return;
    $("plusMenu").hidden = true;
    const kind = b.dataset.plus;
    if (kind === "attach") openAttach();
    else if (kind === "report") $("reportFile").click();
    else if (kind === "ref") $("refFiles").click();
  });
  document.addEventListener("click", (e) => {
    if (!e.target.closest(".chat-add")) $("plusMenu").hidden = true;
  });
  $("attachClose").onclick = () => $("attachDialog").close();
  $("attachSave").onclick = saveAttach;
  $("reportFile").onchange = onReportPicked;
  $("refFiles").onchange = onRefsPicked;
  $("chatFiles").addEventListener("click", (e) => {
    const s = activeSession();
    if (!s) return;
    if (e.target.closest("[data-open-attach]")) { openAttach(); return; }
    if (e.target.closest("[data-del-attach]")) {
      s.attach = [];
      saveSessions();
      renderChat();
      return;
    }
    const del = e.target.closest("[data-del-file]");
    if (!del) return;
    const id = del.dataset.delFile;
    if (id === "report") s.report = null;
    else s.refs = (s.refs || []).filter((x) => x.id !== id);
    saveSessions();
    renderChat();
  });
  $("chatModel").onchange = () => {
    const s = activeSession();
    if (s) { s.chatModel = $("chatModel").value; saveSessions(); }
  };
  $("chatEffort").onchange = () => {
    const s = activeSession();
    if (s) { s.effort = $("chatEffort").value; saveSessions(); }
    $("effortWrap").dataset.level = $("chatEffort").value;
  };

  // 写综述：上传本地论文
  $("uploadBtn").onclick = () => $("uploadFiles").click();
  // 找论文：输入框里的「查找相似论文」
  $("similarBtn").onclick = () => $("findUploadFiles").click();
  $("findUploadFiles").onchange = async (e) => {
    const file = (e.target.files || [])[0];
    e.target.value = "";
    if (file) await findSimilar(file);
  };
  const savedLimit = localStorage.getItem("litpilot.limit");
  if (savedLimit) $("limitSel").value = savedLimit;
  const savedYears = localStorage.getItem("litpilot.years");
  if (savedYears !== null) $("yearSel").value = savedYears;
  $("yearSel").onchange = () => {
    localStorage.setItem("litpilot.years", $("yearSel").value);
    const s = activeSession();
    if (s && state.module === "review") { s.recentYears = Number($("yearSel").value); saveSessions(); }
  };
  $("limitSel").onchange = () => {
    localStorage.setItem("litpilot.limit", $("limitSel").value);
    // 带入的论文还没跑：改上限就把提示里的"取前几篇"同步刷新
    if (state.module === "review" && activeSession() && activeSession().pendingSeeds) {
      alertSeedHint(activeSession());
    }
  };
  $("uploadFiles").onchange = async (e) => {
    const files = [...(e.target.files || [])];
    e.target.value = "";
    if (files.length) await uploadReviewFiles(files);
  };
  $("uploadList").addEventListener("click", (e) => {
    const del = e.target.closest("[data-del-upload]");
    const s = activeSession();
    if (!del || !s) return;
    s.uploads = (s.uploads || []).filter((u) => u.paper.paper_id !== del.dataset.delUpload);
    saveSessions();
    renderUploads();
  });

  $("runBtn").onclick = () => {
    // 没跑：点它开跑；跑着：点它暂停/继续（结束任务在旁边的「结束任务」按钮上）
    if (!state.runLive) return submit();
    return state.paused ? resumeRun() : pauseRun();
  };
  $("endBtn").onclick = () => endRun();
  $("verifyCancel").onclick = () => cancelVerify();
  $("topic").addEventListener("keydown", (e) => { if (e.key === "Enter") submit(); });
  $("topic").addEventListener("input", markSessionDirty);

  // 左栏的点击/勾选/输入都在 boot 顶部统一绑到 onModulesClick / onModulesChange / onModulesInput，
  // 这里不要再绑第二套——两套委托同时挂在 #modules 上，会把模块展开状态toggle 两次（等于没反应）。

  $("toSteps").onclick = () => showView("steps");
  $("toResults").onclick = () => showView("results");

  $("selectAllBtn").onclick = toggleSelectAll;
  $("seedBtn").onclick = seedIntoReview;
  $("bibBtn").onclick = () => exportCitations("bib");
  $("risBtn").onclick = () => exportCitations("ris");
  $("findApply").onclick = applyFindFilter;
  $("findYear").onchange = applyFindFilter;
  $("findSort").onchange = applyFindFilter;
  $("findHasPdf").onchange = applyFindFilter;
  $("findTop").onchange = applyFindFilter;
  document.querySelectorAll("#findFilters input[data-src]").forEach((el) => { el.onchange = applyFindFilter; });
  $("followBtn").onclick = runFollow;
  $("followInput").addEventListener("keydown", (e) => { if (e.key === "Enter") runFollow(); });
  $("askBtn").onclick = askQuestion;
  $("askInput").addEventListener("keydown", (e) => { if (e.key === "Enter") askQuestion(); });
  $("verifyBtn").onclick = () => startVerify();
  $("verifyArxiv").addEventListener("keydown", (e) => { if (e.key === "Enter") startVerify(); });
  $("gateGo").onclick = () => answerGate();
  $("gateSkip").onclick = () => answerGate(state.gateQueries);
  state.gateHome = $("gatePanel").parentElement;

  // 右栏：展开某一轮 / 点指标问号
  $("runs").addEventListener("click", (e) => {
    const tip = e.target.closest(".tip-btn");
    if (tip) { e.stopPropagation(); showMetricTip(tip); return; }
    const head = e.target.closest(".run-head");
    if (head) {
      head.closest(".run").classList.toggle("open");
      selectRun(head.closest(".run").dataset.run);
    }
  });
  document.addEventListener("click", (e) => { if (!e.target.closest("#metricTip")) hideMetricTip(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") hideMetricTip(); });

  // 模型设置
  $("settingsBtn").onclick = () => (window.toggleSettingsMenu ? window.toggleSettingsMenu() : openSettings("models"));
  document.getElementById("settingsBtn").addEventListener("open-models", () => openSettings("models"));
  $("settingsClose").onclick = () => $("settingsDialog").close();
  $("tabModels").onclick = () => switchSettingsTab("models");
  $("tabApi").onclick = () => switchSettingsTab("api");
  $("settingsBannerGo").onclick = () => switchSettingsTab("api");
  // 底栏那个状态标只是指示灯：不可点击，也不抢键盘焦点
  $("setSave").onclick = saveSettings;
  $("setTest").onclick = testSettings;
  $("setClear").onclick = clearSettings;
  $("setKeyToggle").onclick = toggleKeyVisibility;
  // 设置面板：Esc 和右上角 ✕ 都能关，点遮罩不关。
  // 遮罩曾经也能关，但输入框紧贴边缘，手一滑就把填到一半的 key 关没了。
  // 所以这里不拦 cancel（Esc 走原生关闭），也不给遮罩绑点击。

  // 从开场页带过来的意图：/app?mode=find
  const params = new URLSearchParams(location.search);
  // 合法模块以 MODULE_UI 为准：MODE_UI 只描述输入框文案，里面没有 chat，
  // 拿它做校验会把 ?mode=chat 静默退回「写综述」——点了「在线问AI」却停在别处。
  const want = params.get("mode");
  setModule(MODULE_UI[want] ? want : "review");

  // 深链接回放某一轮：/app?replay=<run_id>（归到"写综述"的一个临时会话里）
  const replay = params.get("replay");
  if (replay) replayIntoSession(replay);
}

/* ---------- 会话操作 ---------- */


/* 输入框改动时把标题同步到会话上（标题就是主题 / 查询本身） */
function markSessionDirty() {
  const s = activeSession();
  if (!s) return;
  const v = $("topic").value.trim();
  if (state.module === "review") s.topic = v;
  else if (state.module === "find") s.query = v;
  s.title = sessionTitle(state.module, s);
  saveSessions();
  const row = document.querySelector(`.session[data-session="${s.id}"] .session-title`);
  if (row) row.textContent = s.title;
}

function submit() {
  const q = $("topic").value.trim();
  if (!q) { $("topic").focus(); return; }
  if (state.module === "find") return doFind(q);
  if (state.module === "verify") return;   // 核对模式的输入在它自己的卡片里
  startRun(q);
}

/* ---------- 找论文 ---------- */
function resetFindStage() {
  $("findList").innerHTML = "";
  $("findActions").hidden = true;
  $("findNotes").hidden = true;
  $("findFilters").hidden = true;
  $("findStatus").hidden = true;
  $("findCount").textContent = "0 篇";
  $("findRerank").textContent = "";
  state.findItems = [];
  renderStageTimings("findTimings", []);
}

const findStarts = new Map();

async function doFind(query) {
  const request = { query: query.trim(), limit: Number($("findLimit").value) || 20, mock: $("mockToggle").checked };
  const key = JSON.stringify({ ...request, query: request.query.replace(/\s+/g, " ").toLowerCase() });
  if (state.findActive && state.findActive.key === key && state.findActive.sessionId === state.sessionId) return;
  if (state.findActive) state.findActive.close();
  const seq = ++state.findSeq;
  const session = activeSession();
  if (session) { session.query = query; session.title = query; saveSessions(); renderModules(); }
  resetFindStage();
  state.findPicked.clear();
  const st = $("findStatus");
  st.hidden = false;
  st.className = "verify-status";
  st.textContent = "正在并行搜索，文献库返回后立即显示结果…";
  state.findActive = { key, sessionId: state.sessionId, close() {} };
  try {
    if (!findStarts.has(key)) {
      const pending = fetch("/api/find/tasks", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(request),
      }).then(async (response) => {
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || whyHttp(response.status));
        return data;
      }).finally(() => findStarts.delete(key));
      findStarts.set(key, pending);
    }
    const data = await findStarts.get(key);
    if (seq !== state.findSeq || activeSession() !== session) return;
    if (session) { session.findTaskId = data.task_id; saveSessions(); }
    attachFindTask(data.task_id, session, key, seq, data);
  } catch (error) {
    if (seq !== state.findSeq || activeSession() !== session) return;
    state.findActive = null;
    st.textContent = whyFailed(error, "检索");
    st.className = "verify-status error";
  }
}

function attachFindTask(taskId, session, key, seq, initial) {
  if (state.findActive) state.findActive.close();
  let es = null, timer = null, checking = false, failures = 0, closed = false, cursor = 0;
  const st = $("findStatus");
  const current = () => !closed && seq === state.findSeq && state.module === "find" && activeSession() === session;
  const close = () => { closed = true; if (es) es.close(); clearTimeout(timer); };
  const terminal = () => {
    close();
    if (state.findActive && state.findActive.taskId === taskId) state.findActive = null;
    if (session) { delete session.findTaskId; saveSessions(); }
  };
  const apply = (data) => {
    if (!current() || (data.cursor || 0) < cursor) return;
    cursor = Math.max(cursor, data.cursor || 0);
    const selected = [...state.findPicked].map((i) => state.findItems[i]).filter(Boolean);
    state.findPicked = new Set((data.items || []).flatMap((item, i) => selected.some((old) =>
      old.paper_id === item.paper_id || (old.doi && old.doi === item.doi) || old.title === item.title) ? [i] : []));
    state.findCites = {};
    if ((data.items || []).length || data.status !== "running") renderFind(data);
    else renderStageTimings("findTimings", data.timings || []);
    if (session) {
      session.items = data.items || []; session.rerank = data.rerank;
      session.notes = data.notes || []; session.timings = data.timings || []; saveSessions();
    }
    st.hidden = false;
    st.className = "verify-status";
    if (data.status === "running") {
      st.textContent = `仍在搜索 · 已完成 ${(data.sources_completed || []).length} 个来源查询，已展示 ${(data.items || []).length} 篇；其余结果会陆续补上`;
    } else if (data.status === "done") {
      st.textContent = `搜索已经完成，共 ${(data.items || []).length} 篇`;
      terminal();
    } else {
      st.className = "verify-status error";
      st.textContent = `搜索${data.status === "failed" ? "失败" : "已中断"}：${data.error || "请重新搜索"}；已返回的论文保留在列表中`;
      terminal();
    }
  };
  const schedule = () => { clearTimeout(timer); if (current()) timer = setTimeout(check, 4000); };
  const check = async () => {
    if (!current() || checking) return;
    checking = true;
    try {
      const response = await fetch(`/api/find/tasks/${taskId}`, { signal: AbortSignal.timeout(5000), cache: "no-store" });
      if (!current()) return;
      if (response.status === 404) {
        st.hidden = false; st.className = "verify-status error";
        st.textContent = "搜索已中断或记录已过期，请重新搜索；已返回的论文仍然保留";
        terminal(); return;
      }
      if (!response.ok) throw new Error(whyHttp(response.status));
      failures = 0;
      apply(await response.json());
    } catch (error) {
      if (!current()) return;
      failures += 1;
      st.hidden = false;
      st.textContent = "连接断开，暂时无法确认搜索状态；正在检查连接…";
      if (failures >= 5) {
        st.textContent = "连接持续不可用，无法确认搜索状态；刷新页面后可恢复查看，已返回的论文保留";
        close(); state.findActive = null; return;
      }
    } finally { checking = false; schedule(); }
  };
  state.findActive = { taskId, key, sessionId: state.sessionId, close };
  if (initial) apply(initial);
  if (!current()) return;
  es = new EventSource(`/api/find/tasks/${taskId}/stream?after=${cursor}`);
  es.onmessage = (event) => { try { apply(JSON.parse(event.data)); } catch (error) { console.error(error); } };
  es.onopen = () => { if (current()) check(); };
  es.onerror = () => { if (current()) check(); else es.close(); };
  es.addEventListener("end", () => { es.close(); if (current()) check(); });
  check();
}

function currentSources() {
  return new Set([...document.querySelectorAll("#findFilters input[data-src]")]
    .filter((el) => el.checked).map((el) => el.dataset.src));
}

function applyFindFilter() {
  state.findYear = Number($("findYear").value || 0);
  state.findSort = $("findSort").value;
  state.findHasPdf = $("findHasPdf").checked;
  state.findTop = $("findTop").checked;
  state.findSources = currentSources();
  if (state.findData) renderFind(state.findData);
}

function visibleFindItems() {
  const floor = state.findYear ? new Date().getFullYear() - state.findYear : 0;
  const shown = state.findItems.map((it, i) => ({ it, i })).filter(({ it }) => {
    if (floor && (!it.year || it.year < floor)) return false;
    if (state.findHasPdf && !it.pdf_url && !it.pdf_path) return false;
    if (state.findTop && it.venue_tier !== "CCF-A") return false;
    const srcs = it.sources && it.sources.length ? it.sources : [it.source];
    return srcs.some((s) => state.findSources.has(s)) || srcs.includes("mock") || srcs.includes("用户上传");
  });
  if (state.findSort === "year") shown.sort((a, b) => (b.it.year || 0) - (a.it.year || 0));
  else if (state.findSort === "cited") shown.sort((a, b) => (b.it.cited_by || 0) - (a.it.cited_by || 0));
  else if (state.findSort === "auth") shown.sort((a, b) => (b.it.authority || 0) - (a.it.authority || 0));
  return shown;
}

function renderStageTimings(id, rows) {
  const node = $(id);
  node.hidden = !rows.length;
  node.textContent = "";
  if (!rows.length) return;
  const summary = document.createElement("summary");
  summary.textContent = "分阶段耗时";
  node.appendChild(summary);
  const names = { translation: "翻译", query_expansion: "模型扩词", database: "数据库查询", rerank: "模型排序", download: "全文下载", fulltext_lookup: "开放全文定位", extraction: "单篇处理（包含补证）", web_search: "模型联网补搜", targeted_extraction: "定向补抽", screening: "相关性筛选" };
  for (const row of rows) {
    const line = document.createElement("p");
    line.className = "hint";
    const label = row.stage === "rerank" && row.method === "bm25" ? "关键词排序" : (names[row.stage] || row.stage);
    line.textContent = `${label}${row.source ? " · " + row.source : ""}${row.paper_id ? " · " + row.paper_id : ""}：${Number(row.seconds).toFixed(2)} 秒${row.cached ? "（缓存）" : ""}${row.status !== "ok" ? "（" + row.status + "）" : ""}`;
    node.appendChild(line);
  }
}

function renderFind(data) {
  state.findData = data;
  state.findItems = data.items || [];
  // 以筛选条上的勾选为准：新加的来源（Europe PMC / PubMed）只要勾着就得显示
  if (!$("findFilters").hidden) state.findSources = currentSources();
  const list = $("findList");
  list.innerHTML = "";
  const shown = visibleFindItems();
  $("findFilters").hidden = !state.findItems.length;
  if (!shown.length) {
    const p = document.createElement("p");
    p.className = "hint";
    p.textContent = state.findTop
      ? "当前筛选条件下没有结果：「只看 CCF-A」只保留能认出会议/期刊的论文，arXiv 预印本多数没有这项信息。取消这个勾选再看一次。"
      : "当前筛选条件下没有结果：把「只要可下全文」或年份放宽一点。";
    list.appendChild(p);
  }
  shown.forEach(({ it, i }) => {
    const card = document.createElement("div");
    card.className = "find-card";
    const srcs = (it.sources && it.sources.length ? it.sources : [it.source]).filter(Boolean);
    const venueLine = it.venue_short
      ? `<span class="vname">${it.venue_lang === "zh" ? "《" + esc(it.venue_short) + "》" : esc(it.venue_short)}</span>${it.venue_tier ? `<span class="vtier">${esc(it.venue_tier)}</span>` : ""}`
      : (it.venue === "arXiv" ? `<span class="vpre">arXiv 预印本</span>` : esc(it.venue || ""));
    const authBadge = it.authority
      ? `<span class="vauth" title="${esc(it.authority_why || "档位、被引、年份三项加权")}">权威 ${it.authority}</span>` : "";
    const meta = [it.year ? esc(String(it.year)) : "", venueLine, authBadge,
      esc((it.authors || []).slice(0, 3).join(", "))].filter(Boolean).join(" · ");
    const links = [
      it.url ? `<a href="${esc(it.url)}" target="_blank" rel="noopener">原文</a>` : "",
      it.pdf_url ? `<a href="${esc(it.pdf_url)}" target="_blank" rel="noopener">PDF</a>` : "",
      it.doi ? `<a href="https://doi.org/${esc(it.doi)}" target="_blank" rel="noopener">DOI</a>` : "",
    ].filter(Boolean).join(" ");
    const citeBtns = [];
    if (it.doi || it.openalex_id) {
      citeBtns.push(`<button class="mini find-cite" data-dir="refs">参考文献</button>`);
      if (it.cited_by > 0) citeBtns.push(`<button class="mini find-cite" data-dir="cites">被引 ${esc(String(it.cited_by))}</button>`);
    }
    card.innerHTML = `
      <label class="find-pick"><input type="checkbox" data-i="${i}" /></label>
      <div class="find-main">
        <h3>${esc(it.title)}</h3>
        <p class="find-meta">${meta}</p>
        <p class="find-why">${esc(it.why || "")}${srcs.length ? ` · ${esc(srcs.join(" + "))}` : ""}</p>
        ${it.abstract ? `<p class="find-abs">${esc(it.abstract)}</p>` : ""}
        <p class="find-links">${links}${citeBtns.length ? " " + citeBtns.join(" ") : ""} <button class="mini find-code">代码</button></p>
        <div class="cite-list" hidden></div>
        <div class="code-list" hidden></div>
      </div>`;
    const box = card.querySelector("input");
    box.checked = state.findPicked.has(i);
    box.addEventListener("change", (e) => {
      if (e.target.checked) state.findPicked.add(i); else state.findPicked.delete(i);
      updateFindFoot();
    });
    card.querySelectorAll(".find-cite").forEach((btn) => { btn.onclick = () => toggleCite(card, it, btn.dataset.dir); });
    card.querySelector(".find-code").onclick = () => toggleCode(card, it);
    list.appendChild(card);
  });
  $("findCount").textContent = shown.length === state.findItems.length
    ? `${shown.length} 篇` : `${shown.length} / ${state.findItems.length} 篇`;
  $("findRerank").textContent = data.rerank === "pending" ? (data.status === "running" ? "· 结果陆续返回中" : "· 已保留部分结果") : (data.rerank === "llm" ? "· 模型重排" : "· 关键词排序");
  renderStageTimings("findTimings", data.timings || []);
  if (data.notes && data.notes.length) {
    $("findNotes").textContent = data.notes.join("　");
    $("findNotes").hidden = false;
  } else $("findNotes").hidden = true;
  if (!state.findItems.length) {
    const st = $("findStatus");
    st.hidden = false;
    st.className = "verify-status error";
    st.textContent = "没有找到匹配的论文：换个说法，或直接给 arXiv 编号 / DOI。";
  }
  updateFindFoot();
}

async function toggleCite(card, it, direction) {
  const box = card.querySelector(".cite-list");
  const key = `${it.paper_id}|${direction}`;
  if (state.findCites[key]) { box.hidden = !box.hidden; return; }
  box.hidden = false;
  box.innerHTML = `<p class="muted">正在取${direction === "refs" ? "参考文献" : "被引"}…</p>`;
  try {
    const res = await fetch("/api/cite", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ doi: it.doi || "", openalex: it.openalex_id || "", direction, limit: 10 }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || res.status);
    if (data.error) { box.innerHTML = `<p class="muted">没取到：${esc(data.error)}</p>`; return; }
    if (!(data.items || []).length) { box.innerHTML = `<p class="muted">OpenAlex 上没有可展开的条目。</p>`; return; }
    const html = data.items.map((x) => `
      <p class="cite-row">${esc(x.title)}${x.year ? ` <span class="muted">(${esc(String(x.year))})</span>` : ""}
        ${x.doi ? `· <a href="https://doi.org/${esc(x.doi)}" target="_blank" rel="noopener">DOI</a>` : ""}
        ${x.cited_by ? `· 被引 ${esc(String(x.cited_by))}` : ""}</p>`).join("");
    state.findCites[key] = html;
    box.innerHTML = html;
  } catch (e) {
    box.innerHTML = `<p class="muted">${esc(whyFailed(e, "取引文"))}</p>`;
  }
}

async function toggleCode(card, it) {
  const box = card.querySelector(".code-list");
  if (box.dataset.loaded === "1") { box.hidden = !box.hidden; return; }
  box.hidden = false;
  box.innerHTML = `<p class="muted">正在找代码仓库…</p>`;
  try {
    const res = await fetch("/api/code", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title: it.title, limit: 3 }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || res.status);
    if (data.error) { box.innerHTML = `<p class="muted">没取到：${esc(data.error)}</p>`; return; }
    if (!(data.items || []).length) {
      box.innerHTML = `<p class="muted">GitHub 上没有足够相近的仓库（按题名词匹配，不是语义判断）。</p>`;
      return;
    }
    box.dataset.loaded = "1";
    box.innerHTML = `<p class="muted">可能相关的仓库（不是"官方实现"认证）：</p>` +
      data.items.map((x) => `
        <p class="cite-row"><a href="${esc(x.url)}" target="_blank" rel="noopener">${esc(x.repo)}</a>
          <span class="muted">★${esc(String(x.stars || 0))}${x.language ? ` · ${esc(x.language)}` : ""}${x.updated ? ` · 更新 ${esc(x.updated)}` : ""}</span>
          ${x.description ? `<br /><span class="muted">${esc(x.description)}</span>` : ""}</p>`).join("");
  } catch (e) {
    box.innerHTML = `<p class="muted">${esc(whyFailed(e, "找代码"))}</p>`;
  }
}

function updateFindFoot() {
  const n = state.findPicked.size;
  $("findActions").hidden = !state.findItems.length;
  $("findSelected").textContent = `已选 ${n} / ${state.findItems.length} 篇`;
  const btn = $("seedBtn");
  btn.disabled = n === 0;
  btn.textContent = n ? `用选中的 ${n} 篇写综述` : "用选中的论文写综述";
  $("bibBtn").disabled = n === 0;
  $("risBtn").disabled = n === 0;
  // 全选按钮的文案跟当前"是否已经全选"走
  const shown = visibleFindItems().map((x) => x.i);
  const allPicked = shown.length > 0 && shown.every((i) => state.findPicked.has(i));
  $("selectAllBtn").textContent = allPicked ? "取消全选" : "全选";
}

/* 全选/取消全选：只作用于当前筛选下可见的那些论文 */
function toggleSelectAll() {
  const shown = visibleFindItems().map((x) => x.i);
  const allPicked = shown.length > 0 && shown.every((i) => state.findPicked.has(i));
  shown.forEach((i) => (allPicked ? state.findPicked.delete(i) : state.findPicked.add(i)));
  if (state.findData) renderFind(state.findData);
  else updateFindFoot();
}

/* ---------- 导出 BibTeX / RIS ---------- */
function bibKey(it) {
  const first = (it.authors || [])[0] || "anon";
  const surname = first.split(/\s+/).slice(-1)[0].replace(/[^A-Za-z]/g, "") || "anon";
  const word = (it.title || "").split(/\s+/)[0].replace(/[^A-Za-z0-9]/g, "") || "untitled";
  return `${surname}${it.year || ""}${word}`;
}
function bibEscape(s) { return String(s || "").replace(/([&%$#_{}])/g, "\\$1"); }
function bibEntry(it) {
  const venue = it.venue || "";
  const isConf = it.source === "Crossref" || it.source === "S2" ? !!venue : false;
  const kind = isConf ? "inproceedings" : "article";
  const fields = [
    `  title = {${bibEscape(it.title)}}`,
    `  author = {${(it.authors || []).map(bibEscape).join(" and ")}}`,
    it.year ? `  year = {${it.year}}` : "",
    venue ? `  ${isConf ? "booktitle" : "journal"} = {${bibEscape(venue)}}` : "",
    it.doi ? `  doi = {${bibEscape(it.doi)}}` : "",
    it.url ? `  url = {${bibEscape(it.url)}}` : "",
    `  note = {经 LitPilot 检索收录；判定为「${bibEscape(it.why || "")}」}`,
  ].filter(Boolean);
  return `@${kind}{${bibKey(it)},\n${fields.join(",\n")}\n}`;
}
function risEntries(items) {
  const out = [];
  items.forEach((it) => {
    out.push("TY  - JOUR");
    out.push(`TI  - ${it.title || ""}`);
    (it.authors || []).forEach((a) => out.push(`AU  - ${a}`));
    if (it.year) out.push(`PY  - ${it.year}`);
    if (it.venue) out.push(`JO  - ${it.venue}`);
    if (it.doi) out.push(`DO  - ${it.doi}`);
    if (it.url) out.push(`UR  - ${it.url}`);
    out.push("ER  - ");
    out.push("");
  });
  return out.join("\n");
}
function exportCitations(kind) {
  const picked = [...state.findPicked].map((i) => state.findItems[i]).filter(Boolean);
  if (!picked.length) return;
  const text = kind === "bib" ? picked.map(bibEntry).join("\n\n") + "\n" : risEntries(picked);
  const blob = new Blob([text], { type: "text/plain;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = kind === "bib" ? "litpilot.bib" : "litpilot.ris";
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(a.href);
}

function seedIntoReview() {
  // 相关度从高到低排：后面若设了「最多 N 篇」，被截断的是尾巴而不是随便哪几篇
  const picked = [...state.findPicked].map((i) => state.findItems[i]).filter(Boolean)
    .sort((a, b) => (b.score || 0) - (a.score || 0));
  if (!picked.length) return;
  const findS = activeSession();
  const topic = (findS && findS.title) || $("topic").value.trim() || "对比这些论文";
  const s = createSession("review");
  s.topic = topic;
  s.title = topic;               // 会话名和「找论文」那边保持一致，方便对照
  s.pendingSeeds = picked.map((p) => ({
    paper_id: p.paper_id, title: p.title, year: p.year, authors: p.authors,
    abstract: p.abstract, url: p.url, pdf_url: p.pdf_url, doi: p.doi,
  }));
  state.module = "review";
  state.sessionId = s.id;
  $("limitSel").value = "0";     // 带入的论文默认不设上限，由用户决定读几篇
  saveSessions();
  renderModules();
  applySession();
  $("topic").value = topic;
  alertSeedHint(s);
  $("topic").focus();
}

/* 「找论文」带入后给一句话提示：带了几篇、最多几篇生效、要手动点运行 */
function alertSeedHint(s) {
  const hint = $("seedHint");
  if (!hint) return;
  const n = (s.pendingSeeds || []).length;
  const cap = Number($("limitSel").value);
  hint.hidden = false;
  hint.textContent = cap > 0 && n > cap
    ? `已从「找论文」带入 ${n} 篇（会话「${s.title}」）：最多 ${cap} 篇生效，按相关度取前 ${cap} 篇。点「运行」开始。`
    : `已从「找论文」带入 ${n} 篇（会话「${s.title}」）：最多${cap > 0 ? ` ${cap} 篇` : "不限"}，点「运行」开始。`;
}

/* ---------- 人机协同：先选方向，或改检索词 ---------- */
function openGate(detail) {
  $("gateTopicMap").innerHTML = topicMapHtml(detail.topic_map || {});
  if ($("gatePanel").hidden) $("gateKeywords").value = "";
  $("gateKeywords").setCustomValidity("");
  state.gateQueries = (detail.queries || []).slice();

  // 三个可选方向：点一下就直接按它重排检索词（不用再按「继续」）
  const dirs = $("gateDirs");
  dirs.innerHTML = "";
  const options = detail.directions || [];
  dirs.hidden = !options.length;
  options.forEach((text) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "gate-dir";
    btn.textContent = text;
    btn.onclick = () => answerGate([], text);
    dirs.appendChild(btn);
  });

  $("gatePanel").hidden = false;
  const submitting = state.gateSubmission?.runId === state.runId;
  $("gateKeywords").disabled = submitting;
  document.querySelectorAll("#gatePanel button").forEach(button => { button.disabled = submitting; });
  if (state.gateTimer) { clearInterval(state.gateTimer); state.gateTimer = null; }
  if (detail.timeout_s === null) {
    $("gateCount").textContent = "等待你确认后继续";
    return;
  }
  let left = Number(detail.timeout_s || 90);
  const tick = () => { $("gateCount").textContent = left > 0 ? `${left} 秒后自动采用推荐方向` : "已自动采用推荐方向"; };
  tick();
  if (state.gateTimer) clearInterval(state.gateTimer);
  state.gateTimer = setInterval(() => {
    left -= 1; tick();
    if (left <= 0) { clearInterval(state.gateTimer); state.gateTimer = null; }
  }, 1000);
}

function closeGate() {
  $("gatePanel").hidden = true;
  $("gateDirs").hidden = true;
  $("gateDirs").innerHTML = "";
  if (state.gateHome) state.gateHome.appendChild($("gatePanel"));
  if (state.gateTimer) { clearInterval(state.gateTimer); state.gateTimer = null; }
}

async function answerGate(queries, direction) {
  const runId = state.runId, sessionId = state.sessionId;
  if (!runId || state.gateSubmission?.runId === runId) return;
  const current = () => state.module === "review" && state.sessionId === sessionId && state.runId === runId;
  const dir = (direction || "").trim();
  const input = $("gateKeywords");
  const list = dir ? [] : (queries && queries.length ? queries : Workbench.parseGateQueries(input.value));
  if (!dir && (!list.length || list.length > 6)) {
    input.setCustomValidity(list.length ? "最多填写 6 组关键词，请合并或删减后再开始。" : "请填写关键词，或直接选择上面的方向。");
    input.reportValidity(); input.focus(); return;
  }
  input.setCustomValidity("");
  const submission = { runId };
  state.gateSubmission = submission;
  const controls = [...document.querySelectorAll("#gatePanel button"), input];
  const disabled = controls.map(control => control.disabled);
  controls.forEach(control => { control.disabled = true; });
  try {
    const r = await fetch(`/api/runs/${runId}/answer`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ queries: list, direction: dir }),
      signal: AbortSignal.timeout(15000),
    });
    if (!r.ok) {
      const err = await r.json().catch(() => ({ detail: r.statusText }));
      throw Error(whyFailed(err.detail, "提交运行") || whyHttp(r.status));
    }
    if (current()) closeGate();
  } catch (e) {
    if (!current() || $("gatePanel").hidden) return;
    const message = `提交失败：${e.message}。可保留当前关键词重试。`;
    pushEvent({ node: "planner", status: "warn", ts: new Date().toISOString(), title: message });
    if (typeof notify === "function") notify(message, {error: true});
  } finally {
    if (state.gateSubmission === submission) {
      state.gateSubmission = null;
      if (current()) controls.forEach((control, index) => { control.disabled = disabled[index]; });
    }
  }
}

/* ---------- 每个会话各自的运行状态 ----------
   会话 A 在跑，切到 B 开始另一轮，是两件互不相干的事：
   live 状态存在会话对象上（s.live），state.* 只是"当前正在看的那一个"的镜像。 */
function sessionByRun(runId) {
  if (!runId) return null;
  for (const m of ["review"]) {
    const hit = sessionsOf(m).find((s) => (s.runs || []).some((r) => r.runId === runId));
    if (hit) return hit;
  }
  return null;
}

function setSessionLive(s, runId, live, paused) {
  if (!s) return;
  s.live = { runId, live: !!live, paused: !!paused };
  saveSessions();
}

function hydrateLiveFrom(s) {
  const live = s && s.live && s.live.live ? s.live : null;
  state.runId = live ? live.runId : null;
  state.runLive = !!live;
  state.paused = !!(live && live.paused);
}

/* ---------- 运行 ---------- */
async function startRun(topic, seeds) {
  if (!topic) { $("topic").focus(); return; }
  const s = activeSession();
  const sessionId = state.sessionId;
  if (state.reviewStarts.has(sessionId)) return;
  const pending = {};
  state.reviewStarts.set(sessionId, pending);
  let createdRunId = null;
  const current = () => state.module === "review" && state.sessionId === sessionId && activeSession() === s
    && (state.runId === null || state.runId === createdRunId);
  try {
    // 「找论文」带入的论文：用户点运行时才真正开跑，这里把它接上
    if ((!seeds || !seeds.length) && s && s.pendingSeeds && s.pendingSeeds.length) {
      seeds = s.pendingSeeds;
    }
    if (s) { s.topic = topic; s.title = topic; s.mock = $("mockToggle").checked; saveSessions(); renderModules(); }
    $("topic").value = topic;

    state.stepTimes = {};
    stopStepClock();
    state.paused = false;
    $("streamState").hidden = true;
    resetStage();
    state.runId = null;
    showView("steps");
    state.runLive = true;
    startStepClock();
    syncRunButtons();

    if (seeds && seeds.length) {
      pushEvent({ node: "planner", status: "info", ts: new Date().toISOString(),
        title: `从「找论文」带入 ${seeds.length} 篇，跳过主题检索`, decision: "你挑的就是这轮要读的" });
    }

    let res;
    try {
      res = await fetch("/api/runs", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          topic,
          processing_budget_s: window.processingBudgetSeconds?.(),
          demo_mode: $("faultToggle").checked,
          mock: $("mockToggle").checked,
          inject_fault: $("faultToggle").checked,
          // 近 N 年：0 = 不按年份过滤
          recent_years: Number($("yearSel").value),
          seed: seeds && seeds.length ? seeds : undefined,
          // 用户上传的论文：和检索结果一起进入分析，表格里会标「用户上传」
          uploads: (s?.uploads || []).map((u) => u.paper),
          // 每轮最多读几篇：0 = 不设上限（找到几篇用几篇，后端按 50 兜底）
          limit: Number($("limitSel").value),
          confirm_queries: true,
        }),
      });
    } catch (e) { if (current()) stopWith(`无法连接后端：${e.message}`); return; }
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      if (current()) stopWith(whyFailed(err.detail, "启动运行") || whyHttp(res.status));
      return;
    }
    const data = await res.json();
    createdRunId = data.run_id;
    // 这一轮已经带上去了，清掉待运行的标记，避免下次误带旧论文
    if (s?.pendingSeeds && s.pendingSeeds === seeds) {
      s.pendingSeeds = null;
      saveSessions();
      const hint = $("seedHint");
      if (current() && hint) hint.hidden = true;
    }

    // 始终写回发起请求的会话，用户此时可能已经切换到其他会话。
    const sess = s;
    if (sess) {
      sess.runs = sess.runs || [];
      if (!sess.runs.some(run => run.runId === data.run_id)) sess.runs.unshift({ runId: data.run_id, at: Date.now(), topic });
      sess.runId = data.run_id;
      sess.view = "steps";
      setSessionLive(sess, data.run_id, true, false);   // 这一轮属于这个会话
      saveSessions();
      renderModules();
    }
    if (!current()) return;
    state.runId = data.run_id;
    renderRuns();
    listen(data.run_id);
  } catch (error) {
    if (current()) stopWith(whyFailed(error, "启动运行") || "启动运行失败");
  } finally {
    if (state.reviewStarts.get(sessionId) === pending) state.reviewStarts.delete(sessionId);
    if (current()) syncRunButtons();
  }
}

function stopWith(msg) {
  pushEvent({ node: "done", status: "error", title: msg, ts: new Date().toISOString(), ungrouped: true });
  finish(state.runId);
}

function listen(runId) {
  state.traceRunId = runId;
  if (state.es) state.es.close();
  const es = new EventSource(`/api/runs/${runId}/stream?after=${state.traceSeq || 0}`);
  state.es = es;
  state.esRunId = runId;
  let timer = null, checking = false, failures = 0, ended = false;
  const current = () => state.runId === runId && state.es === es;
  const close = () => { clearTimeout(timer); es.close(); };
  const schedule = () => { clearTimeout(timer); if (current() && state.runLive) timer = setTimeout(check, 5000); };
  const check = async () => {
    if (!current() || checking) return;
    checking = true;
    const el = $("streamState");
    try {
      const response = await fetch(`/api/runs/${runId}/status`, { signal: AbortSignal.timeout(5000), cache: "no-store" });
      if (!current()) return;
      if (response.status === 404) { close(); runGone(runId, "任务已中断或记录已清理，可重新运行。"); return; }
      if (!response.ok) throw new Error(whyHttp(response.status));
      const status = await response.json();
      if (!current()) return;
      failures = 0;
      state.runHealth = { runId, status: status.status, checkedAt: Date.now() };
      if (status.status === "done" || status.has_result) {
        close();
        await loadResult(runId);
        if (state.runId === runId) {
          el.hidden = false;
          el.textContent = status.has_result ? "已中断 · 已保留部分结果" : "已经完成";
          el.title = status.message || "任务已经完成";
        }
      } else if (status.status === "running") {
        el.hidden = true;          // 运行中不额外挂提示条
        el.textContent = "仍在运行";
        el.title = "任务仍在运行，已恢复状态检查，后续事件会继续补上";
        if (ended) { close(); listen(runId); }
      } else {
        close(); runGone(runId, status.message || "任务已中断，可重新运行。");
      }
    } catch (error) {
      if (!current()) return;
      failures += 1;
      el.hidden = false;
      el.textContent = "检查连接中";
      el.title = "连接断开，暂时无法确认任务状态，正在检查连接…";
      if (failures >= 5) {
        close(); runGone(runId, "连接持续不可用，无法确认任务状态；刷新页面后可恢复查看，已有事件保留。");
      }
    } finally { checking = false; schedule(); }
  };
  es.onopen = () => { if (current()) check(); };
  es.onmessage = (message) => {
    if (!current()) return;
    let event;
    try { event = JSON.parse(message.data); } catch { return; }
    pushEvent(event);
    if (event.detail && event.detail.gate === "queries") openGate(event.detail);
    if (event.node === "done") {
      state.conclusion = event.decision || "";
      ended = true; close();
      const owner = sessionByRun(runId);
      if (owner) setSessionLive(owner, runId, false, false);
      check();
    }
  };
  es.addEventListener("end", () => { if (current()) { ended = true; es.close(); check(); } });
  es.onerror = () => { if (current() && state.runLive) check(); else close(); };
  check();
}

/* 跑着的时候：主按钮在「暂停任务 / 继续任务」之间切换，旁边多一个「结束任务」。
   跑完：主按钮回到「运行」，结束按钮收起。 */
function syncRunButtons() {
  const btn = $("runBtn");
  const end = $("endBtn");
  if (state.module === "review" && state.reviewStarts.has(state.sessionId)) {
    btn.disabled = true; btn.textContent = "正在启动…"; end.hidden = true;
    return;
  }
  if (!state.runLive) {
    btn.disabled = false;
    btn.textContent = MODE_UI[state.module] ? MODE_UI[state.module].button : "运行";
    end.hidden = true;
    return;
  }
  btn.disabled = false;
  btn.textContent = state.paused ? "继续任务" : "暂停任务";
  end.hidden = false;
}

async function pauseRun() {
  if (!state.runId) return;
  const runId = state.runId, owner = sessionByRun(runId);
  try {
    const r = await fetch(`/api/runs/${runId}/pause`, { method: "POST" });
    if (r.status === 404) { runGone(runId, "服务端已经没有这一轮了，可重新运行。"); return; }
    const d = await r.json().catch(() => ({}));
    if (r.ok) setSessionLive(owner, runId, true, true);
    if (state.runId !== runId || activeSession()?.id !== owner?.id) return;
    if (!r.ok) {
      pushEvent({ node: "planner", status: "warn", ts: new Date().toISOString(),
        title: whyFailed(d.detail, "暂停") });
      return;
    }
    state.paused = true;
    syncRunButtons();
  } catch (e) {
    if (state.runId !== runId || activeSession()?.id !== owner?.id) return;
    pushEvent({ node: "planner", status: "warn", ts: new Date().toISOString(),
      title: `暂停失败：${e.message}` });
  }
}

async function resumeRun() {
  if (!state.runId) return;
  const runId = state.runId, owner = sessionByRun(runId);
  try {
    const r = await fetch(`/api/runs/${runId}/resume`, { method: "POST" });
    if (r.status === 404) { runGone(runId, "服务端已经没有这一轮了，可重新运行。"); return; }
    const d = await r.json().catch(() => ({}));
    if (r.ok) setSessionLive(owner, runId, true, false);
    if (state.runId !== runId || activeSession()?.id !== owner?.id) return;
    if (!r.ok) {
      pushEvent({ node: "planner", status: "warn", ts: new Date().toISOString(),
        title: whyFailed(d.detail, "继续") });
      return;
    }
    state.paused = false;
    syncRunButtons();
  } catch (e) {
    if (state.runId !== runId || activeSession()?.id !== owner?.id) return;
    pushEvent({ node: "planner", status: "warn", ts: new Date().toISOString(),
      title: `继续失败：${e.message}` });
  }
}

async function endRun() {
  if (!state.runId) return;
  const runId = state.runId;
  // 只允许取消"当前会话正在看的那一轮"：否则在别的模块/会话里点结束，
  // 会去取消另一个会话正在跑的任务（用户看到的就是"取消一个，别的也停了"）。
  const s = activeSession();
  if (state.module !== "review" || !s || !(s.runs || []).some((r) => r.runId === state.runId)) {
    pushEvent({ node: "done", status: "warn", ts: new Date().toISOString(),
      title: "当前界面没有在跑的任务：结束任务只对「写综述」里这一轮的运行生效。",
      ungrouped: true });
    return;
  }
  if (!await askConfirmation("结束这一轮？已经跑出来的事件会留在 trace 里，可以回放。")) return;
  try {
    const r = await fetch(`/api/runs/${runId}/cancel`, { method: "POST" });
    if (r.status === 404) { runGone(runId, "服务端已经没有这一轮了，可重新运行。"); return; }
    if (r.ok) setSessionLive(s, runId, false, false);
    if (state.runId !== runId || activeSession()?.id !== s.id) return;
    if (!r.ok) {
      const err = await r.json().catch(() => ({ detail: r.statusText }));
      pushEvent({ node: "done", status: "warn", ts: new Date().toISOString(),
        title: whyFailed(err.detail, "结束任务"), ungrouped: true });
      return;
    }
    state.paused = false;
    syncRunButtons();
  } catch (e) {
    if (state.runId !== runId || activeSession()?.id !== s.id) return;
    pushEvent({ node: "done", status: "warn", ts: new Date().toISOString(),
      title: `结束失败：${e.message}`, ungrouped: true });
  }
}

async function loadResult(runId, attempt = 0) {
  let complete = false;
  try {
    const r = await fetch(`/api/runs/${runId}/result`);
    if (!r.ok) throw new Error("结果尚未落盘");
    const data = await r.json();
    if (data.status === "running") {
      if (attempt < 5) setTimeout(() => { if (state.runId === runId) loadResult(runId, attempt + 1); }, 600);
      else if (state.runId === runId) listen(runId);
      return;
    }
    if (state.runId !== runId) return;
    complete = true;
    state.runCache.set(runId, data);
    renderRuns();
    renderResults(data);
    showView("results");
  } catch (e) {
    complete = true;
    pushEvent({ node: "done", status: "warn", title: `读取结果失败：${e.message}`, ungrouped: true });
  } finally {
    if (complete && state.runId === runId) finish();
  }
}

function finish(runId) {
  const target = runId || state.runId;
  const owner = sessionByRun(target);
  if (owner) setSessionLive(owner, target, false, false);   // 只结束它自己那一轮
  if (state.runId !== target) return;                        // 不是当前在看的，就只改账不改界面
  state.runLive = false;
  state.paused = false;
  stopStepClock();
  markStep();
  syncRunButtons();
  $("streamState").hidden = true;
  closeGate();
}

/**
 * 这一轮在服务端已经不存在（重启/被终止）：把前端从"运行中"里拔出来。
 * 不这样的话，暂停/继续会一直 404，界面看起来像卡死。
 */
function runGone(runId, reason) {
  const owner = sessionByRun(runId);
  if (owner) setSessionLive(owner, runId, false, false);
  if (state.runId !== runId) return;
  if (state.es) { state.es.close(); state.es = null; }
  state.runLive = false;
  state.paused = false;
  stopStepClock();
  markStep();
  syncRunButtons();
  const el = $("streamState");
  if (el) {
    el.hidden = false;
    el.textContent = reason.includes("取消") ? "已取消" : reason.includes("连接") ? "连接异常" : "已中断";
    el.title = reason;
  }
  pushEvent({ node: "planner", status: "warn", ts: new Date().toISOString(),
    title: reason, ungrouped: true });
}

function resetStage() {
  state.runHealth = null;
  state.traceRunId = null;
  state.traceSeq = 0;
  closeGate();
  stopStepClock();
  state.stepTimes = {};
  renderStepGroups();
  $("tbody").innerHTML = "";
  learningSequence += 1;
  $("studyGuide").hidden = true;
  $("backgroundBody").innerHTML = "";
  $("scopeBody").innerHTML = "";
  $("expandedScopePanel").hidden = true;
  $("scopeSummary").hidden = true;
  $("backgroundPanel").hidden = true;
  $("searchScreening").hidden = true;
  $("conclusion").hidden = true;
  $("judgeBlock").hidden = true;
  $("followup").hidden = true;
  $("inspireBlock").hidden = true;
  $("askBox").hidden = true;
  $("qaList").innerHTML = "";
  $("askInput").value = "";
  askStatus("");
  state.resultRunId = null;
  $("foot").innerHTML = "";
  state.events = 0;
  state.step = 0;
  state.conclusion = "";
  state.opened = {};
}

/* ---------- 执行步骤（每步默认收起） ---------- */
function pushEvent(ev) {
  if (ev.seq) {
    if (ev.seq <= (state.traceSeq || 0)) return;
    state.traceSeq = ev.seq;
  }
  const list = $("trace");
  const node = ev.node || "step";
  let step = STEP_OF[node] || state.step || 1;
  if (step < state.step) step = state.step;   // Critic 会回跑前几步，别把同一阶段拆成两组

  // 记这一步的首/末事件时间：用来在步骤名后面显示"已用 x 秒 / 用时 x 秒"。
  // 跑的时候用收到的时间（毫秒精度）；回放旧 trace 才退回事件里的 ts（只到秒）。
  const at = state.runLive ? Date.now() : (Date.parse(ev.ts || "") || Date.now());
  const rec = state.stepTimes[step] || (state.stepTimes[step] = { first: at, last: at });
  rec.first = Math.min(rec.first, at);
  rec.last = Math.max(rec.last, at);

  if (ev.ungrouped) { list.appendChild(eventLi(ev, node)); return; }
  if (!list.querySelector(".step-group")) renderStepGroups();

  if (step > state.step) {
    const prev = state.step;
    state.step = step;
    markStep();
    const pg = list.querySelector(`.step-group[data-step="${prev}"]`);
    if (pg) refreshGroup(pg);
  }

  const group = list.querySelector(`.step-group[data-step="${step}"]`);
  group.querySelector(".sg-events").appendChild(eventLi(ev, node));
  state.events += 1;
  refreshGroup(group);
}

function eventLi(ev, node) {
  const li = document.createElement("li");
  li.className = `ev ${ev.status || "info"}`;
  const time = (ev.ts || "").slice(11, 19) || new Date().toTimeString().slice(0, 8);
  const tool = ev.tool ? `<div class="tool">调用工具 <code>${esc(ev.tool)}</code></div>` : "";
  const decision = ev.decision ? `<div class="decision">${esc(ev.decision)}</div>` : "";
  const claims = ev.detail && ev.detail.claims;
  const details = claims && claims.length
    ? `<details><summary>查看证据（${claims.length} 条结论）</summary><div class="claims">${claims.map(claimHtml).join("")}</div></details>`
    : "";
  li.innerHTML = `
    <time>${esc(time)}</time>
    <div class="body">
      <div class="line"><span class="node-chip">${NODE_LABEL[node] || node}</span>${esc(ev.title || "")}</div>
      ${tool}${decision}${details}
    </div>`;
  return li;
}

/* 六步全部先画出来（都是"未开始"），但都收起：点标题才展开，执行时也不自动展开。 */
function renderStepGroups() {
  const list = $("trace");
  list.innerHTML = "";
  for (let n = 1; n <= 6; n++) {
    const g = document.createElement("li");
    g.className = "step-group pending";
    g.dataset.step = String(n);
    g.innerHTML = `
      <button class="sg-head" type="button" aria-expanded="false">
        <span class="n">${n}</span>
        <span class="sg-name">${STEP_NAME[n]}</span>
        <span class="sg-time"></span>
        <span class="sg-state">未开始</span>
        <span class="sg-chev">▶</span>
      </button>
      <ol class="sg-events"></ol>`;
    g.querySelector(".sg-head").onclick = () => {
      state.opened[n] = !g.classList.contains("open");
      refreshGroup(g);
    };
    list.appendChild(g);
  }
}

function groupIsOpen(g) {
  return !!state.opened[Number(g.dataset.step)];
}

function fmtSecs(secs, precise) {
  const s = Math.max(0, secs);
  // 1 秒以上一律取整：实时跳动的小数没有意义，结束后也不该留一位小数
  if (s < 1) return precise ? `${s.toFixed(1)} 秒` : `${Math.round(s)} 秒`;
  const total = Math.round(s);
  if (total < 60) return `${total} 秒`;
  const m = Math.floor(total / 60);
  return `${m} 分 ${total % 60} 秒`;
}

/* 步骤名后面的用时：跑着写"执行中，已用"，跑完写"已完成，用时"。
   没开始的步骤不写——写「0 秒」会让人以为它瞬间跑完了。 */
function updateStepTime(g) {
  const n = Number(g.dataset.step);
  const rec = state.stepTimes[n];
  const el = g.querySelector(".sg-time");
  if (!el) return;
  if (!rec) { el.textContent = ""; return; }
  const running = g.classList.contains("active");
  const done = g.classList.contains("done");
  if (!running && !done) { el.textContent = ""; return; }
  let end;
  if (running) {
    end = Date.now();                       // 跑着：按墙上时钟走
  } else {
    // 跑完：用它之后那一步的第一条事件当边界——否则本步最后一条事件到下一步开始
    // 之间的消耗（比如等工具返回）会被算丢，看起来像 "0 秒"
    const next = state.stepTimes[n + 1];
    end = next ? next.first : rec.last;
  }
  const secs = Math.max(0, (end - rec.first) / 1000);
  el.textContent = running
    ? `（执行中，已用 ${fmtSecs(secs, false)}）`
    : `（已完成，用时 ${fmtSecs(secs, true)}）`;
}

function refreshGroup(g) {
  const evs = g.querySelectorAll(".ev");
  const open = groupIsOpen(g);
  g.classList.toggle("open", open);
  g.querySelector(".sg-head").setAttribute("aria-expanded", String(open));
  g.querySelector(".sg-state").textContent = evs.length ? `${evs.length} 条` : "未开始";
  updateStepTime(g);
}

function markStep() {
  document.querySelectorAll("#trace .step-group").forEach((g) => {
    const n = Number(g.dataset.step);
    const reached = n <= state.step;
    g.classList.toggle("active", reached && state.runLive && n === state.step);
    g.classList.toggle("done", reached && !(state.runLive && n === state.step));
    g.classList.toggle("pending", !reached);
    refreshGroup(g);
  });
}

/* 跑着的时候每秒把"已用 x 秒"往上走一格 */
function startStepClock() {
  stopStepClock();
  state.stepClock = setInterval(() => {
    const g = document.querySelector("#trace .step-group.active");
    if (g) updateStepTime(g);
  }, 1000);
}

function stopStepClock() {
  if (state.stepClock) { clearInterval(state.stepClock); state.stepClock = null; }
}

function claimHtml(c) {
  const lv = c.level || "D";
  const meta = [
    `<span class="badge ${lv}">${lv} 级</span>`,
    c.section ? `<span>章节 ${esc(c.section)}</span>` : "",
    c.page ? `<span>第 ${c.page} 页</span>` : "",
    c.ratio ? `<span>覆盖度 ${Number(c.ratio).toFixed(3)}</span>` : "",
    c.note ? `<span>${esc(c.note)}</span>` : "",
  ].filter(Boolean).join("");
  return `<div class="claim lv-${lv}">
    <div class="ct">${esc(c.text || "")}</div>
    ${c.quote ? `<blockquote>${esc(c.quote)}</blockquote>` : ""}
      ${c.matched_text ? `<p class="hint">实际定位的连续片段（格式已归一化）：</p><blockquote>${esc(c.matched_text)}</blockquote>` : ""}
    <div class="meta">${meta}</div>
  </div>`;
}

/* ---------- 指标说明 ---------- */
const METRIC_TIPS = {
  ccr: { title: "引用可核对率", text: "表里的结论，有多少条能翻回原文、找到那句原话。A 级是逐字对上，B 级是同一段里几乎一样；只有这两级才算\"引句可定位\"；这不是结论正确率，也不代表表格中的每个数字均已核验。括号里的 15/16 才是真相：分母是全部结论，不会因为抽不出来就少算。" },
  coverage: { title: "结论覆盖", text: "这一轮读了几篇论文，其中几篇真的读出了结论。5/5 就是每篇都有产出；3/5 说明有 2 篇什么都没抽到——它们不会被悄悄从分母里删掉。" },
  field: { title: "字段填充与证据状态", text: "字段填充率：同时有方法、数据集和数值记录的论文比例，归属待确认也算已抽取。字段定位率：上述字段各有已定位原文。实验就绪率还要求数值的作者实验归属依据通过机器检查。数值分别统计已抽取、已定位、作者实验归属确认、引用数值及待确认。综述/理论材料不计入实验分母；抽取失败保留在分母。归属检查不代表人工确认或可以直接比较。旧报告保留原口径，不回填为新版指标。" },
  levels: { title: "证据等级", text: "每条结论的证据分四档：A 原句逐字找到；B 同一段里几乎一样；C 只核到摘要、或原句定位不到；D 根本没给出处。A、B 才能进结论，C、D 留在表里并标\"已排除\"。这里是各档的条数。" },
  fail: { title: "失败 / 重试", text: "左边是工具失败的次数（下载超时、解析失败、模型没响应……），右边是系统自动重试的次数。每一次失败都写在执行步骤里，不会被藏起来。" },
};

function showMetricTip(btn) {
  const tip = $("metricTip");
  if (!tip.hidden && tip.dataset.key === btn.dataset.tip) { hideMetricTip(); return; }
  const t = METRIC_TIPS[btn.dataset.tip];
  if (!t) return;
  tip.innerHTML = `<b>${esc(t.title)}</b>${esc(t.text)}`;
  tip.dataset.key = btn.dataset.tip;
  tip.hidden = false;
}

function hideMetricTip() { $("metricTip").hidden = true; }

/* ---------- 右栏：本轮详情 ---------- */
function relTime(ts) {
  if (!ts) return "";
  const diff = Math.max(0, Date.now() - ts);
  const m = Math.floor(diff / 60000);
  if (m < 1) return "刚刚";
  if (m < 60) return `${m} 分钟前`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h} 小时前`;
  return `${Math.floor(h / 24)} 天前`;
}

async function fetchTrace(runId) {
  try {
    const r = await fetch(`/api/runs/${runId}/trace`);
    if (!r.ok) return [];
    const d = await r.json();
    return d.events || [];
  } catch {
    return [];
  }
}

async function fetchRun(runId) {
  if (state.runCache.has(runId)) return state.runCache.get(runId);
  try {
    const r = await fetch(`/api/runs/${runId}/result`);
    if (!r.ok) return null;
    const d = await r.json();
    if (d.status === "running") return null;
    state.runCache.set(runId, d);
    return d;
  } catch { return null; }
}

function metricsRows(m) {
  return `
    <div class="kv-row"><dt>引用可核对率<button class="tip-btn" data-tip="ccr">?</button></dt><dd>${Math.round((m.ccr || 0) * 100)}% (${m.claims_verified || 0}/${m.claims_total || 0})</dd></div>
    <div class="kv-row"><dt>结论覆盖<button class="tip-btn" data-tip="coverage">?</button></dt><dd>${m.papers_with_claims || 0}/${m.papers_total || 0} 篇</dd></div>
    <div class="kv-row"><dt>${m.field_definition_version >= 3 ? "字段填充率" : "实验字段完整率（旧口径）"}<button class="tip-btn" data-tip="field">?</button></dt><dd>${m.field_papers_total === 0 ? "不适用" : `${Math.round((m.field_completeness || 0) * 100)}%`}</dd></div>
    ${m.field_definition_version >= 3 ? `<div class="kv-row"><dt>字段定位 / 实验就绪</dt><dd>${m.field_papers_total === 0 ? "不适用" : `${Math.round((m.field_location_rate || 0) * 100)}% / ${Math.round((m.experiment_ready_rate || 0) * 100)}%`}</dd></div>
    <div class="kv-row"><dt>数值：已抽取 / 已定位</dt><dd>${m.metric_counts?.extracted || 0} / ${m.metric_counts?.located || 0}</dd></div>
    <div class="kv-row"><dt>作者实验归属 / 引用 / 待确认</dt><dd>${m.metric_counts?.origin_confirmed || 0} / ${m.metric_counts?.cited || 0} / ${m.metric_counts?.pending || 0}</dd></div>` : ""}
    ${m.background_papers ? `<div class="kv-row"><dt>综述 / 理论材料</dt><dd>${m.background_papers} 篇（单独整理）</dd></div>` : ""}
    <div class="kv-row"><dt>证据等级<button class="tip-btn" data-tip="levels">?</button></dt><dd>${["A", "B", "C", "D"].map((k) => k + ((m.level_dist || {})[k] || 0)).join(" ")}</dd></div>
    <div class="kv-row"><dt>失败 / 重试<button class="tip-btn" data-tip="fail">?</button></dt><dd>${m.failures || 0} / ${m.extract_retries || 0}</dd></div>`;
}

function papersHtml(data) {
  const fields = new Map((data.fields || []).map((f) => [f.paper_id, f]));
  return (data.papers || []).map((p) => {
    const f = fields.get(p.paper_id) || {};
    return `<div class="paper-line">${esc(short(p.title, 30))}<span class="y">${p.year || "—"}</span>
      <span class="m">${esc(short(f.method || "方法未报告", 26))}</span></div>`;
  }).join("") || '<p class="runs-empty">这一轮没有读到论文。</p>';
}

function recallHtml(data) {
  const items = data.memory_recall || [];
  if (!items.length) return '<p class="runs-empty">这次没有从历史记忆里召回到同主题论文。</p>';
  return items.map((e) => `<div class="paper-line">${esc(short(e.title || "未命名", 30))}<span class="y">${e.year || "—"}</span>
    <span class="m">${esc(short(e.method || "方法未报告", 26))}</span></div>`).join("");
}

function runHtml(run, index, total, data) {
  const m = (data && data.metrics) || {};
  const papers = (data && data.papers) || [];
  const recall = (data && data.memory_recall) || [];
  const open = index === 0 ? " open" : "";
  return `
  <div class="run${open}${run.runId === state.runId ? " current" : ""}" data-run="${esc(run.runId)}">
    <button class="run-head" type="button">
      <b>第 ${total - index} 轮运行</b>
      <span class="run-when">${esc(relTime(run.at))}</span>
      <span class="run-chev">▶</span>
    </button>
    <div class="run-body">
      <details class="run-sec" ${index === 0 ? "open" : ""}>
        <summary>本轮指标<span class="n">${m.claims_total || 0} 条结论</span></summary>
        <div class="body"><dl class="kv">${data ? metricsRows(m) : '<p class="runs-empty">结果还没落盘。</p>'}</dl></div>
      </details>
      <details class="run-sec">
        <summary>本轮抽取<span class="n">${papers.length} 篇</span></summary>
        <div class="body">${data ? papersHtml(data) : '<p class="runs-empty">读取中…</p>'}</div>
      </details>
      <details class="run-sec">
        <summary>本轮召回<span class="n">${recall.length} 篇</span></summary>
        <div class="body">${data ? recallHtml(data) : '<p class="runs-empty">读取中…</p>'}</div>
      </details>
    </div>
  </div>`;
}

/* 点右栏某一轮：中栏切到那一轮——步骤从 trace 回放，结果从 result 读 */
async function selectRun(runId) {
  const s = activeSession();
  if (!s || !runId) return;
  if (state.runId === runId && document.querySelector("#trace .step-group")) return;
  s.runId = runId;
  saveSessions();
  state.runId = runId;
  resetStage();
  const events = await fetchTrace(runId);
  events.forEach((ev) => pushEvent(ev));
  const finished = events.some((e) => e.node === "done");
  state.runLive = !finished;
  if (!finished && (!state.es || state.esRunId !== runId)) listen(runId);
  markStep();
  const data = await fetchRun(runId);
  if (data) {
    renderResults(data);
    showView("results");
  } else {
    showView("steps");
  }
  renderRuns();
}

async function renderRuns() {
  const box = $("runs");
  const s = activeSession();
  if (!s || !s.runs || !s.runs.length) {
    box.innerHTML = '<p class="runs-empty">还没有运行记录。左边新建会话、跑一轮之后，这里会出现「第 1 轮运行」。</p>';
    return;
  }
  const runs = s.runs;
  const data = await Promise.all(runs.map((r) => fetchRun(r.runId)));
  box.innerHTML = runs.map((r, i) => runHtml(r, i, runs.length, data[i])).join("");
}

const comparisonLabels = { dataset: "数据集", split: "数据划分", protocol: "评测协议", metric_definition: "指标定义", setting: "训练/推理设置", unit: "单位/量纲" };

function topicMapHtml(mapping) {
  if (!(mapping.axes || []).length) return "";
  return `<p>${esc(mapping.overview || "")}</p><div class="topic-routes">` + mapping.axes.map((axis) =>
    `<article><strong>${esc(axis.label)}</strong><p>${esc(axis.question)}</p><p class="hint">检索线索：${(axis.terms || []).map(esc).join(" · ")}</p>
    ${(axis.representatives || []).map((p) => `<p>${/^https?:\/\//i.test(p.url || "") ? `<a href="${esc(p.url)}" target="_blank" rel="noopener">${esc(p.title)}</a>` : esc(p.title)}${p.year ? ` (${esc(p.year)})` : ""}</p>`).join("")}
    ${Number.isInteger(axis.count) ? `<p class="hint">本轮候选 ${axis.count} 篇${axis.count < 2 ? "，覆盖仍有限" : ""}</p>` : ""}</article>`).join("") + `</div><p class="hint">${esc(mapping.note || "候选方向，随材料修正。")}${mapping.selected_direction ? ` 本轮聚焦：${esc(mapping.selected_direction)}` : ""}</p>`;
}

function coverageHtml(report) {
  if (!report.version) return "";
  return `<summary>检索覆盖与补搜</summary><p>候选池 ${report.candidate_count || 0} 篇，选入精读 ${(report.selected_paper_ids || []).length} 篇。</p>
    ${(report.routes || []).map((r) => `<p>${esc(r.label)}：${r.count || 0} 篇${r.count < 2 ? "，建议继续补充" : ""}</p>`).join("")}
    ${report.supplement_attempted ? `<p>已进行一次覆盖补搜，新增 ${report.supplement_added || 0} 篇候选。</p>` : ""}
    ${report.supplement_error ? `<p>补搜提示：${esc(report.supplement_error)}</p>` : ""}
    ${(report.source_errors || []).map((e) => `<p class="hint">来源提示：${esc(e)}</p>`).join("")}<p class="hint">${esc(report.note || "")}</p>`;
}

function beginnerSummaryHtml(summary, data) {
  if (!summary?.version && !data.topic && !(data.table || []).length) return "";
  summary = summary?.version ? summary : { sections: {}, note: "按本轮论文整理，展开依据可查看引句与页码。" };
  const claims = new Map((data.claims || []).map((c) => [c.claim_id, c]));
  const papers = new Map((data.papers || []).map((p, i) => [p.paper_id, { ...p, index: i }]));
  const rows = new Map((data.table || []).filter(r => r.scope_role !== "background").map(r => [r.paper_id, r]));
  const sections = summary.sections || {};
  const excerpt = (value, limit = 100) => {
    const text = String(value || "尚未提供");
    if (text.length <= limit) return `<p>${esc(text)}</p>`;
    const sentence = text.slice(0, limit).search(/[。！？]/);
    const end = sentence >= 0 ? sentence + 1 : limit;
    return `<p>${esc(text.slice(0, end))}</p><details class="analysis-more"><summary>展开说明</summary><p>${esc(text.slice(end))}</p></details>`;
  };
  const proof = (ids) => (ids || []).map((id) => {
    const c = claims.get(id), p = c && papers.get(c.paper_id), ev = c?.evidence;
    if (!c || !p || !ev) return "";
    const url = p.pdf_path && Number.isInteger(ev.page) && ev.page > 0 ? `/api/runs/${encodeURIComponent(data.run_id)}/papers/${p.index}/pdf#page=${ev.page}` : "";
    return `<div class="analysis-source"><strong>${esc(p.title)}</strong><span class="analysis-state">原文引句 · ${Number.isInteger(ev.page) && ev.page > 0 ? `第 ${ev.page} 页` : "页码待定位"}</span><p>${esc(c.text)}</p><blockquote>${esc(ev.quote || "")}</blockquote>${url ? `<a href="${url}" target="_blank" rel="noopener">打开原文第 ${ev.page} 页</a>` : ""}</div>`;
  }).join("");
  const evidence = (ids) => {
    const refs = [...new Set(ids || [])].filter(id => claims.get(id)?.evidence && papers.has(claims.get(id).paper_id));
    const count = new Set(refs.map(id => claims.get(id).paper_id)).size;
    return refs.length ? `<details class="analysis-evidence"><summary>依据 · ${count} 篇</summary>${proof(refs)}</details>` : '<span class="analysis-state">暂无可定位依据</span>';
  };
  const blocks = (items = [], concepts = false) => items.map(b => {
    const text = String(b.text || "");
    const separator = concepts ? text.search(/[：:]/) : -1;
    const named = separator > 0 && separator <= 30;
    return `<article class="analysis-item"><div class="analysis-item-head">${named ? `<h4>${esc(text.slice(0, separator))}</h4>` : ""}<span class="analysis-state">${b.kind === "interpretation" ? "可能解释，待核对" : b.kind === "reading" ? "阅读建议" : "机器归纳"}</span></div>${excerpt(named ? text.slice(separator + 1) : text, concepts ? 85 : 140)}${evidence(b.claim_ids)}</article>`;
  }).join("");
  const routes = sections.routes?.length ? sections.routes : [...rows.values()].map(row => ({
    text: row.key_findings || row.method || row.review_scope || "尚未整理研究发现",
    paper_ids: [row.paper_id],
    claim_ids: (data.claims || []).filter(c => c.paper_id === row.paper_id && ["A", "B"].includes(c.level)).map(c => c.claim_id)
  }));
  const routeRows = routes.map(route => {
    const ids = [...new Set([...(route.paper_ids || []), ...(route.claim_ids || []).map(id => claims.get(id)?.paper_id)])];
    const related = ids.map(id => rows.get(id)).filter(Boolean);
    if (!related.length) return "";
    return `<tr><th scope="row">${related.map(row => `<strong>${esc(row.title)}</strong>${excerpt(row.method || row.review_scope || "研究路线待确认", 70)}`).join("")}</th><td>${excerpt(related.map(row => row.task || row.review_scope || "研究问题待确认").join("；"), 90)}</td><td>${excerpt(related.map(row => row.dataset || row.taxonomy || row.review_scope || "材料信息待补充").join("；"), 90)}</td><td><span class="analysis-state">机器归纳</span>${excerpt(route.text, 100)}${evidence(route.claim_ids)}</td><td>${excerpt(related.map(row => row.limitation || "限制条件尚待核对原文").join("；"), 90)}</td></tr>`;
  }).join("");
  const finding = sections.synthesis?.[0] || sections.overview?.[0];
  const gaps = data.judgement?.gaps || [];
  return `<section class="analysis-brief"><h3>主题概览</h3><div class="analysis-brief-grid"><article><h4>研究问题</h4>${excerpt(data.research_brief?.question || data.topic, 100)}</article><article><h4>本轮主要发现</h4><span class="analysis-state">机器归纳</span>${excerpt(finding?.text || "本轮尚无足够材料形成综合发现", 110)}${evidence(finding?.claim_ids)}</article><article><h4>材料限制</h4>${excerpt(gaps[0] || summary.note || "本轮材料覆盖与实验条件仍需核对", 110)}</article></div></section>
    ${sections.concepts?.length ? `<section class="analysis-section"><h3>关键概念</h3><div class="analysis-concepts">${blocks(sections.concepts, true)}</div></section>` : ""}
    ${routeRows ? `<section class="analysis-section"><h3>研究路线对比</h3><div class="analysis-routes-scroll" role="region" aria-label="研究路线对比" tabindex="0"><table class="analysis-routes"><thead><tr><th>研究路线 / 论文</th><th>研究什么</th><th>使用什么材料</th><th>得到什么发现</th><th>有什么限制</th></tr></thead><tbody>${routeRows}</tbody></table></div></section>` : ""}
    ` + [["overview", "主题解释"], ["synthesis", "本轮综合结论"], ["disagreements", "分歧与可能解释"]].map(([key, title]) =>
      sections[key]?.length ? key === "overview"
        ? `<details class="analysis-reading"><summary>${title}</summary>${blocks(sections[key])}</details>`
        : `<section class="analysis-section"><h3>${title}</h3>${blocks(sections[key])}</section>` : ""
    ).join("") + (sections.reading_order?.length ? `<details class="analysis-reading"><summary>建议阅读顺序</summary>${blocks(sections.reading_order)}</details>` : "");
}

function cellEvidenceHtml(value, evidence, pdfUrl, extra = "") {
  const ev = evidence || {};
  const status = ev.status === "located" ? "原文已定位·语境待复核" : ev.status === "mismatch" ? "引句尚未对齐·待复核" : "尚未核验";
  const page = Number.isInteger(ev.page) && ev.page > 0 ? ev.page : null;
  const link = pdfUrl && page ? `<a href="${esc(pdfUrl)}#page=${page}" target="_blank" rel="noopener">打开本轮 PDF 第 ${page} 页</a>` : "";
  return `<details class="cell-proof"><summary>${esc(value || "未抽取到")} <span class="cell-state">${esc(status)}</span></summary>
    <div class="cell-source"><p>${esc(ev.note || "本轮尚无该单元格的独立核验记录；不等于论文未报告。")}</p>
    ${ev.quote ? `<blockquote>${esc(ev.quote)}</blockquote>` : '<p class="muted">未保存该单元格的原文引句。</p>'}
    ${ev.matched_text ? `<p class="hint">实际定位的连续片段：</p><blockquote>${esc(ev.matched_text)}</blockquote>` : ""}
    <p>${page ? `PDF 第 ${page} 页` : "页码未定位"}${ev.section ? ` · 章节提示：${esc(ev.section)}` : ""}${ev.table ? ` · 表号提示（未核验）：${esc(ev.table)}` : ""}</p>
    ${ev.document_sha256 ? `<p class="muted">PDF SHA-256：${esc(ev.document_sha256)}</p>` : ""}
    ${link}${extra}</div></details>`;
}

function metricEvidenceHtml(metric, pdfUrl) {
  const context = Object.entries(comparisonLabels).map(([key, label]) => {
    const value = metric[key] || "未抽取到";
    return `<div class="metric-condition"><strong>${label}</strong>${cellEvidenceHtml(value, (metric.context_evidence || {})[key], pdfUrl)}</div>`;
  }).join("");
  const origin = metric.origin_version >= 3 && metric.origin_status === "confirmed"
    ? ({ own_experiment: "作者实验·归属依据已确认（机器）", cited_work: "引用他人成果" }[metric.result_origin] || "归属待确认") : "归属待确认";
  const roles = { method: "方法来源", setup: "实验设置", result: "结果对象", caption: "表注", source: "数值来源" };
  const chain = (metric.origin_chain || []).map((item) => `<div>${esc(roles[item.role] || "归属片段")}${cellEvidenceHtml("查看原文", item.evidence, pdfUrl)}</div>`).join("");
  return `<div class="metric-origin">${esc(origin)}</div>` + cellEvidenceHtml(`${metric.name}=${metric.value || "未抽取到"}`, metric.evidence, pdfUrl,
    `<p class="hint">必须核对该数值对应的模型、数据集和表格行列，逐字定位不代表解释正确。</p>
    ${metric.cited_source ? `<p>引用来源（待复核）：${esc(metric.cited_source)}</p>` : ""}
    <p>${esc(metric.origin_note || "旧记录未通过新版归属核验。")}</p>
    <div>结果归属依据${cellEvidenceHtml(origin, metric.origin_evidence, pdfUrl)}${chain}</div>${context}`);
}

function isBackground(row) { return ["survey", "theory"].includes(row.paper_type); }

function paperTypeHtml(row) {
  const label = { empirical: "实验研究", survey: "综述", theory: "理论 / 观点", dataset: "数据集 / 基准", unknown: "类型待确认" }[row.paper_type] || "类型待确认";
  return `<span class="paper-type" title="${esc(row.type_reason || '类型尚未确认')}">${label}</span>`;
}

function missingFieldHtml(row, name) {
  const reason = (row.missing_reasons || {})[name];
  const supplements = { completed: "已完成一次定向补抽", no_passages: "未找到新的补抽片段", failed: "补抽失败，保留首轮结果", abstract_only: "仅摘要" };
  return `<div class="missing-field"><strong>${name === "metrics" ? "未建立原创实验指标" : "尚未抽取完整"}</strong>
    <p>${esc(reason?.message || "本轮未抽取到完整信息，不等于作者未报告。")}</p>
    ${supplements[row.supplement_status] ? `<p>${esc(supplements[row.supplement_status])}</p>` : ""}</div>`;
}

function metricsHtml(row, pdfUrl) {
  const all = row.metrics || [];
  if (!all.length) return missingFieldHtml(row, "metrics");
  const own = all.filter((m) => m.result_origin === "own_experiment" && m.origin_version >= 3 && m.origin_status === "confirmed");
  const other = all.filter((m) => !own.includes(m));
  const cited = other.filter((m) => m.result_origin === "cited_work" && m.origin_version >= 3 && m.origin_status === "confirmed").length;
  const reason = row.missing_reasons?.metrics?.message;
  return `<p class="hint">已抽取 ${all.length} 条数值，数值引句已定位 ${all.filter((m) => m.numeric_quote_located === true).length} 条；作者实验归属确认 ${own.length} 条，引用 ${cited} 条，待确认 ${other.length - cited} 条。</p>` +
    own.map((m) => metricEvidenceHtml(m, pdfUrl)).join("") +
    (other.length ? `<details class="cell-proof metric-clues"><summary>引用或归属待确认的数值线索（${other.length}）</summary>
    <p class="hint">不参加作者原创实验的直接比较。${esc(reason || "已有数值，待确认不计为字段缺失。")}${row.supplement_status === "completed" ? "已完成一次定向补抽。" : ""}</p>${other.map((m) => metricEvidenceHtml(m, pdfUrl)).join("")}</details>` : "");
}

function renderScreening(screening, rows) {
  const box = $("searchScreening");
  box.hidden = !Number.isInteger(screening.candidates);
  if (box.hidden) return;
  box.innerHTML = `<summary>检索覆盖：${screening.candidates} 篇候选 → ${screening.kept} 篇满足主题 → ${screening.selected ?? rows.length} 篇入选</summary>
    <p class="hint">先检查核心研究对象，再统一排序；相关论文不足时保留较少结果。类型与相关性基于题名/摘要，仍需全文复核。</p>
    ${screening.coverage_note ? `<p>${esc(screening.coverage_note)}</p>` : ""}
    ${(screening.source_errors || []).map((s) => `<p class="hint">${esc(s)}</p>`).join("")}
    ${(screening.excluded || []).map((p) => `<p>${esc(p.title)}：${esc(p.reason)}</p>`).join("")}`;
}

function renderComparisons(checks, papers) {
  const box = $("comparability");
  const names = new Map(papers.map((p) => [p.paper_id, p.title]));
  const labels = { needs_review: "条件或证据不完整，待复核", not_comparable: "抽取条件存在差异，不宜直接比较", conditions_match: "抽取条件一致，仍须人工确认" };
  box.innerHTML = `<summary>跨论文可比性检查（${checks.length} 组）</summary>` + (checks.length ? checks.map((check) =>
    `<section class="comparison-check"><strong>${esc(check.metric)} · ${esc(labels[check.status] || "待复核")}</strong>
    <p>${(check.paper_ids || []).map((id) => esc(names.get(id) || id)).join(" ↔ ")}</p>
    <ul>${(check.reasons || []).map((reason) => `<li>${esc(reason)}</li>`).join("")}</ul></section>`).join("")
    : '<p class="hint">尚未形成跨论文的同名指标对或历史记录缺少检查结果；不能据此直接作数值比较。</p>');
}

function researchIdeasHtml(ideas, papers) {
  const names = new Map(papers.map((p) => [p.paper_id, p.title]));
  return ideas.map((idea) => `<li><strong>待验证问题：${esc(idea.question)}</strong>
    <p>${esc(idea.basis)}</p><p>对应材料：${(idea.paper_ids || []).map((id) => esc(names.get(id) || id)).join("；")}</p>
    <p>验证前需完成：</p><ul>${(idea.verification_steps || []).map((step) => `<li>${esc(step)}</li>`).join("")}</ul></li>`).join("");
}

/* ---------- 中栏：对比表与结论 ---------- */
function renderResults(data) {
  const intro = beginnerSummaryHtml(data.judgement?.beginner_summary, data);
  $("beginnerOverview").hidden = !intro;
  $("beginnerOverview").innerHTML = intro;
  $("topicMapResults").hidden = !data.topic_map?.version;
  $("topicMapResults").innerHTML = `<summary>主题地图与代表材料</summary>${topicMapHtml(data.topic_map || {})}`;
  $("coverageResults").hidden = !data.coverage?.version;
  $("coverageResults").innerHTML = coverageHtml(data.coverage || {});
  renderStageTimings("reviewTimings", data.timings || []);
  const m = data.metrics || {};
  const papers = data.papers || [];
  const rows = data.table || [];
  const byId = new Map(papers.map((p) => [p.paper_id, p]));

  const renderRow = (r) => {
    const p = byId.get(r.paper_id) || {};
    const index = papers.findIndex((paper) => paper.paper_id === r.paper_id);
    const pdfUrl = p.pdf_path && index >= 0 ? `/api/runs/${encodeURIComponent(data.run_id)}/papers/${index}/pdf` : "";
    const metrics = metricsHtml(r, pdfUrl);
    const fieldEvidence = r.field_evidence || {};
    const locatedMetrics = (r.metrics || []).filter((x) => x.evidence && x.evidence.status === "located").length;
    const tags = [r.from_cache ? "缓存" : "", r.source === "abstract" ? "仅摘要" : "",
      r.used_in_conclusion ? "" : "已排除"].filter(Boolean).join(" · ");
    const access = r.origin === "用户上传"
      ? "用户上传"
      : (p.url || "").includes("arxiv") ? "开放获取 (arXiv)" : (p.pdf_url ? "本地 PDF" : "—");
    const arxivId = ((p.url || "").match(/arxiv\.org\/abs\/([\d.]+)/i) || [])[1] || "";
    return `<tr class="${r.used_in_conclusion ? "" : "excluded"}" data-paper="${esc(r.paper_id)}">
      <td><div class="ptitle">${esc(r.title)}</div>${paperTypeHtml(r)}${r.scope_note ? `<p class="scope-tag">${esc(r.scope_note)}${r.scope_role === "background" ? " · 背景材料" : ""}</p>` : ""}<div class="pmeta">${esc(tags)}</div></td>
      <td>${r.year || "—"}</td>
      ${isBackground(r) ? `<td>${cellEvidenceHtml(r.review_scope, fieldEvidence.review_scope, pdfUrl)}</td>
      <td>${cellEvidenceHtml(r.taxonomy, fieldEvidence.taxonomy, pdfUrl)}</td>
      <td>${cellEvidenceHtml(r.key_findings || r.method, r.key_findings ? fieldEvidence.key_findings : fieldEvidence.method, pdfUrl)}
      ${(r.literature_datasets || []).length ? `<p>文中提及的数据集（他人研究线索）：${esc(r.literature_datasets.join("、"))}</p>` : ""}
      ${(r.metrics || []).length ? metrics : ""}</td>` :
      `<td>${r.method ? cellEvidenceHtml(r.method, fieldEvidence.method, pdfUrl) : missingFieldHtml(r, "method")}</td>
      <td>${r.dataset ? cellEvidenceHtml(r.dataset, fieldEvidence.dataset, pdfUrl) : missingFieldHtml(r, "dataset")}</td>
      <td>${metrics}</td>`}
      <td><span class="badge ${r.worst_level}" title="仅表示结论引句的定位等级，不代表结论语义或整行数值已核验">引句 ${r.worst_level}</span><p class="hint">${locatedMetrics}/${(r.metrics || []).length} 个数值原文已定位</p></td>
      <td><span class="access">${esc(access)}</span>${
        arxivId ? `<button class="mini" data-verify="${esc(arxivId)}" title="核对这篇论文的数据来源">核对</button>` : ""
      }</td>
    </tr>`;
  };
  const expanded = rows.filter((r) => r.scope_role === "background");
  const direct = rows.filter((r) => r.scope_role !== "background");
  const experiments = direct.filter((r) => !isBackground(r));
  const background = direct.filter(isBackground);
  $("scopeBody").innerHTML = expanded.map(renderRow).join("");
  $("expandedScopePanel").hidden = !expanded.length;
  $("expandedScopeCount").textContent = `${expanded.length} 篇`;
  const scope = (data.scope_history || []).at(-1);
  $("scopeSummary").hidden = !scope;
  $("scopeSummary").textContent = scope ? `原题：${data.topic}；本轮检索：${data.search_topic || data.topic}；新增 ${scope.added_count} 篇，保留 ${scope.retained_count} 篇，复用抽取 ${scope.reused_count} 篇。扩展主题背景材料单列，不据此替代原题结论。` : "";
  $("tbody").innerHTML = experiments.map(renderRow).join("");
  $("backgroundBody").innerHTML = background.map(renderRow).join("");
  $("backgroundPanel").hidden = !background.length;
  $("backgroundCount").textContent = `${background.length} 篇`;
  const searchFailure = data.search_screening?.failure_reason || "";
  $("experimentHint").textContent = experiments.length ? `实验 / 数据集 / 类型待确认材料 ${experiments.length} 篇；数值归属与评测条件须逐项核对。` : searchFailure || (background.length ? "相关综述与理论材料见下方背景材料表。" : "当前条件下未找到材料，可调整年份范围或检索词后重试。");
  $("table").hidden = !experiments.length;
  renderScreening(data.search_screening || {}, rows);
  $("rowCounter").textContent = `${rows.length} 篇 · ${rows.filter((r) => r.used_in_conclusion).length} 篇引句可定位`;
  const completedIds = new Set(data.processing_progress?.version
    ? data.processing_progress.completed_paper_ids || []
    : (data.fields || []).filter(f => (data.claims || []).some(c => c.paper_id === f.paper_id)).map(f => f.paper_id));
  const completedCount = papers.filter(p => p.status === "fetched" && completedIds.has(p.paper_id)).length;
  const pendingCount = papers.length - completedCount;
  $("processingProgress").hidden = !papers.length;
  $("completionCounts").textContent = `候选 ${papers.length} 篇 · 抽取完成 ${completedCount} 篇 · 待处理 ${pendingCount} 篇`;
  $("retryPending").hidden = !pendingCount;
  renderComparisons(data.comparisons || [], papers);
  document.querySelectorAll("#tbody .cell-proof, #backgroundBody .cell-proof, #scopeBody .cell-proof").forEach((detail) => {
    detail.addEventListener("click", (event) => event.stopPropagation());
  });

  const claimsById = new Map();
  (data.claims || []).forEach((c) => {
    if (!claimsById.has(c.paper_id)) claimsById.set(c.paper_id, []);
    claimsById.get(c.paper_id).push(c);
  });
  [...document.querySelectorAll("#tbody tr, #backgroundBody tr, #scopeBody tr")].forEach((tr) => {
    tr.onclick = () => toggleRowDetail(tr, (claimsById.get(tr.dataset.paper) || []).map(toClaimView));
  });
  [...document.querySelectorAll("#tbody [data-verify], #backgroundBody [data-verify], #scopeBody [data-verify]")].forEach((b) => {
    b.onclick = (e) => {
      e.stopPropagation();
      // 从对比表的行点「核对」：开一个核对会话，切到核对模块再看结果
      const s = createSession("verify");
      s.arxiv = b.dataset.verify;
      s.title = b.dataset.verify;
      saveSessions();
      state.module = "verify";
      state.sessionId = s.id;
      state.openModules = { review: false, find: false, verify: true };
      renderModules();
      applySession();
      startVerify(b.dataset.verify);
    };
  });

  if (searchFailure && !rows.length) {
    $("conclusion").hidden = false;
    $("conclusion").textContent = `检索未完成。${searchFailure}`;
  } else if (state.conclusion || rows.length) {
    const usable = rows.filter((r) => r.used_in_conclusion).length;
    $("conclusion").hidden = false;
    $("conclusion").textContent = `本轮 ${usable} 篇论文的结论引句可定位，${rows.length - usable} 篇仍有定位缺口。单元格需分别查看证据；定位成功不代表结论语义或实验可比性已经核验。`;
  }

  const jd = data.judgement || {};
  const hasJudge = (jd.consensus || []).length || (jd.divergence || []).length || (jd.gaps || []).length;
  $("judgeBlock").hidden = !hasJudge;
  if (hasJudge) {
    const scoped = jd.scope_version >= 1;
    const legacy = ["历史报告未完成本轮范围校验，请重新分析后查看材料观察与候选方向。"];
    fillList("jConsensus", scoped ? jd.consensus : legacy);
    fillList("jDivergence", scoped ? jd.divergence : legacy);
    fillList("jGaps", scoped ? jd.gaps : legacy);
    const ideas = scoped ? (jd.research_ideas || []) : [];
    $("researchScope").textContent = jd.scope_note || "本轮材料不代表整个领域；缺失字段不等于作者未报告。";
    $("hypothesisBlock").hidden = !ideas.length;
    $("jHypotheses").innerHTML = researchIdeasHtml(ideas, papers);
    const insp = scoped ? (jd.inspiration || []) : [];
    $("inspireBlock").hidden = !insp.length;
    if (insp.length) fillList("jInspiration", insp);
    $("judgeSource").textContent = jd.source === "rule+llm_ideas" ? "本轮观察由规则整理，候选问题由模型提出；未验证新颖性" : "本轮材料观察与待验证方向";
    state.followups = scoped ? (jd.followups || []) : [];
    renderFollowups();
  } else {
    $("followup").hidden = true;
  }

  $("foot").innerHTML =
    `论文 ${m.papers_total || papers.length} 篇 · 记录 ${state.events} 条事件 · ` +
    `trace 已存 <span class="trace-path">data/runs/${esc(data.run_id)}.jsonl</span><br />` +
    `以本轮保存的材料和逐项证据为准；旧记录缺少单元格证据时显示尚未核验。`;

  // 这一轮的追问框（只针对这份结果）
  showAsk(data.run_id);
  loadStudyGuide(data);
}

function fillList(id, items) {
  $(id).innerHTML = (items || []).map((t) => `<li>${esc(t)}</li>`).join("")
    || '<li class="muted">本轮没有足够材料得出这一项。</li>';
}

function toggleRowDetail(tr, claims) {
  const next = tr.nextElementSibling;
  if (next && next.classList.contains("detail-row")) { next.remove(); return; }
  const row = document.createElement("tr");
  row.className = "detail-row";
  row.innerHTML = `<td colspan="7"><div class="claims">${
    claims.length ? claims.map(claimHtml).join("") : '<span class="muted">这篇没有产出可核对的结论。</span>'
  }</div></td>`;
  tr.after(row);
}

function toClaimView(c) {
  const e = c.evidence || {};
  return { text: c.text, quote: e.quote || "", level: e.level || "D", page: e.page,
    ratio: e.match_ratio, note: e.note || "", section: c.section || "", matched_text: e.matched_text || "" };
}

function renderFollowups() {
  const chips = state.followups || [];
  if (!chips.length) { $("followup").hidden = true; return; }
  $("followup").hidden = false;
  $("followChips").innerHTML = chips.map((t) => `<button class="chip">${esc(t)}</button>`).join("");
  [...document.querySelectorAll("#followChips .chip")].forEach((b, i) => {
    b.onclick = () => startRun(chips[i]);
  });
}

function runFollow() {
  const v = $("followInput").value.trim();
  if (v) startRun(v);
}

/* ---------- 追问（原来在旧链路 /api/ask） ---------- */
function askStatus(msg, isError) {
  const el = $("askStatus");
  el.hidden = !msg;
  el.textContent = msg || "";
  el.className = "ask-status" + (isError ? " error" : "");
}

function renderAsk() {
  const list = state.asks.get(state.resultRunId) || [];
  $("qaList").innerHTML = list.map((x) => `
    <div class="qa-item">
      <div class="qa-q">${esc(x.q)}</div>
      <div class="qa-a">${esc(x.a)}</div>
    </div>`).join("");
}

function showAsk(runId) {
  state.resultRunId = runId;
  $("askBox").hidden = false;
  $("askInput").value = "";
  askStatus("");
  renderAsk();
}

async function askQuestion() {
  const q = $("askInput").value.trim();
  if (!q) { $("askInput").focus(); return; }
  if (!state.resultRunId) { askStatus("这一轮还没有结果，跑完再问。", true); return; }
  const btn = $("askBtn");
  btn.disabled = true;
  askStatus("正在根据本轮材料回答……");
  try {
    const r = await fetch("/api/ask", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ run_id: state.resultRunId, question: q }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) { askStatus(d.detail || whyHttp(r.status), true); return; }
    const list = state.asks.get(state.resultRunId) || [];
    list.push({ q, a: d.answer });
    state.asks.set(state.resultRunId, list);
    $("askInput").value = "";
    askStatus("");
    renderAsk();
  } catch (e) {
    askStatus(`提问失败：${e.message}`, true);
  } finally {
    btn.disabled = false;
  }
}

/* ---------- 深链接回放 ---------- */
async function replayIntoSession(runId) {
  const s = createSession("review");
  s.topic = `回放 ${runId}`;
  s.title = `回放 ${runId}`;
  s.runs = [{ runId, at: Date.now(), topic: s.topic }];
  s.view = "results";
  state.module = "review";
  state.sessionId = s.id;
  saveSessions();
  renderModules();
  applySession();
}

async function openReviewSession() {
  const s = activeSession();
  renderRuns();
  if (!s || !s.runs || !s.runs.length) {
    // 断开可能正在跑的实时流：它的进度属于另一个会话，不能漏到这个空界面里
    if (state.es) { state.es.close(); state.es = null; }
    state.esRunId = null;
    state.runLive = false;
    resetStage();
    state.runId = null;          // 看的是空会话：和"哪一轮"解绑，切回来才会重建
    showStage("steps");
    $("toSteps").hidden = false;
    syncRunButtons();            // 切到空会话："运行"，且不显示结束任务
    stopStepClock();
    return;
  }
  const own = s.live && s.live.live && s.runs.some((r) => r.runId === s.live.runId) ? s.live.runId : null;
  const wanted = own
    || (s.runId && s.runs.some((r) => r.runId === s.runId) ? s.runId : s.runs[0].runId);
  const runId = wanted;
  // 换会话/换轮次（或者刚才被空会话清过）才重建；同一轮正在跑的不要动，否则会丢实时事件
  if (state.traceRunId !== runId || !document.querySelector("#trace .step-group")) {
    resetStage();
    state.runId = runId;
    state.traceRunId = runId;
    const events = await fetchTrace(runId);
    if (state.module !== "review" || state.sessionId !== s.id || state.runId !== runId) return;
    events.forEach((ev) => pushEvent(ev));
    const finished = events.some((e) => e.node === "done");
    state.runLive = !finished;
    let pendingGate = null;
    for (const ev of events) {
      if (ev.detail?.gate === "queries") pendingGate = ev;
      else if (ev.detail?.gate_resolved === "queries" || ev.detail?.queries || ev.detail?.direction || ev.node === "done") pendingGate = null;
    }
    if (!finished && pendingGate) {
      if (pendingGate.detail.timeout_s === null) openGate(pendingGate.detail);
      else {
        const remaining = Math.ceil(Number(pendingGate.detail.timeout_s || 90) - (Date.now() - Date.parse(pendingGate.ts)) / 1000);
        if (remaining > 0) openGate({ ...pendingGate.detail, timeout_s: remaining });
      }
    }
    markStep();
    if (!finished && (!state.es || state.esRunId !== runId)) listen(runId);
  }
  const data = await fetchRun(runId);
  if (state.module !== "review" || state.sessionId !== s.id || state.runId !== runId) return;
  if (data) renderResults(data);
  showView(s.view === "results" ? "results" : "steps");
  $("toResults").hidden = !data;
  if (!data) showStage("steps");
  // 关键：切回正在跑的会话时，按钮要显示"暂停任务/继续任务 + 结束任务"，
  // 而不是被 applySession 里的模板重置成"运行"
  syncRunButtons();
  // 秒表同理：切回来要接着走，否则"已用 x 秒"会停在离开时那一刻
  if (state.runLive) startStepClock(); else stopStepClock();
}

/* ---------- 论文核对 ---------- */
const VERDICT_LABEL = {
  VERIFIED: "已核实", MISMATCH: "数值不一致", MISATTRIBUTED: "归因错误",
  NOT_FOUND: "未检索到", UNVERIFIABLE: "无法验证", SUSPECT: "存疑待复核", SELF: "本文数据",
};

function resetVerify() {
  $("verifyStatus").hidden = true;
  $("verifySummary").hidden = true;
  $("verifyTableWrap").hidden = true;
  $("verifyActions").hidden = true;
  $("verifyHigh").hidden = true;
  $("verifyBody").innerHTML = "";
}

async function startVerify(prefill) {
  const arxiv = (prefill || $("verifyArxiv").value).trim();
  const text = $("verifyText").value.trim();
  if (!arxiv && !text) { showVerifyStatus("填一个 arXiv 编号，或粘贴论文正文。", true); return; }
  if (arxiv && text) { showVerifyStatus("arXiv 编号和粘贴文本只能选一个：清空其中一个再试。", true); return; }
  if (prefill) { $("verifyArxiv").value = prefill; }

  // 开一个核对会话，结果记在它下面
  const s = activeSession() || createSession("verify");
  s.arxiv = arxiv;
  s.text = text;
  s.title = arxiv || "粘贴正文";
  saveSessions();
  renderModules();

  const btn = $("verifyBtn");
  btn.disabled = true;
  btn.textContent = "核对中…";
  $("verifyCancel").hidden = false;
  resetVerify();
  showVerifyStatus("正在读取论文并建立声明清单……");

  let res;
  try {
    res = await fetch("/api/verify", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ arxiv: arxiv || null, text: text || null, mock: $("mockToggle").checked }),
    });
  } catch (e) { return stopVerify(`无法连接后端：${e.message}`); }
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: res.statusText }));
    return stopVerify(whyFailed(err.detail, "启动核对") || whyHttp(res.status));
  }
  const data = await res.json();
  state.verifyJobId = data.job_id;
  pollVerify(data.job_id, Date.now());
}

async function cancelVerify() {
  if (!state.verifyJobId) return;
  try {
    await fetch(`/api/verify/${state.verifyJobId}/cancel`, { method: "POST" });
  } catch { /* 取消失败就让轮询自己收尾 */ }
  $("verifyCancel").hidden = true;
  const btn = $("verifyBtn");
  btn.disabled = false;
  btn.textContent = "核对";
  showVerifyStatus("已取消（报告未生成）", true);
  $("verifyStatus").hidden = false;
}

function showVerifyStatus(msg, isError) {
  const el = $("verifyStatus");
  el.hidden = false;
  el.textContent = msg;
  el.className = "verify-status" + (isError ? " error" : "");
}

function stopVerify(msg) {
  const btn = $("verifyBtn");
  btn.disabled = false;
  btn.textContent = "核对";
  $("verifyCancel").hidden = true;
  showVerifyStatus(msg, true);
}

async function pollVerify(jobId, startedAt) {
  if (Date.now() - startedAt > 240000) return stopVerify("核对超时（4 分钟）。可以先试一篇短一点的论文，或粘贴正文。");
  let data;
  try {
    const r = await fetch(`/api/verify/${jobId}`);
    data = await r.json();
  } catch {
    setTimeout(() => pollVerify(jobId, startedAt), 1500);
    return;
  }
  if (data.status === "running") {
    showVerifyStatus(`核对中：${data.step || "处理中"}……`);
    setTimeout(() => pollVerify(jobId, startedAt), 1200);
    return;
  }
  if (data.status === "error") return stopVerify(`核对失败：${data.error || "未知原因"}`);
  if (data.status === "cancelled") return stopVerify("已取消（报告未生成）");
  const btn = $("verifyBtn");
  btn.disabled = false;
  btn.textContent = "核对";
  $("verifyCancel").hidden = true;
  $("verifyStatus").hidden = true;
  const s = activeSession();
  if (s) { s.report = data.report; saveSessions(); }
  renderVerify(data.report);
}

function renderVerify(rep) {
  if (!rep) return;
  const counts = rep.counts || {};
  const chips = Object.keys(VERDICT_LABEL).filter((k) => counts[k])
    .map((k) => `<span class="vchip v-${k}">${VERDICT_LABEL[k]} ${counts[k]}</span>`).join("");
  $("verifySummary").hidden = false;
  $("verifySummary").innerHTML =
    `<div class="vsrc">${esc(rep.source_title || "（未命名）")}${
      rep.source_url ? ` · <a href="${esc(rep.source_url)}" target="_blank" rel="noreferrer">来源页</a>` : ""
    }</div>
     <div class="vchips"><span class="vchip">共 ${rep.claims_total} 条</span>${chips}</div>`;

  $("verifyBody").innerHTML = (rep.claims || []).map((c) => {
    const ev = (c.evidence || []).filter((e) => e.url)
      .map((e) => `<a href="${esc(e.url)}" target="_blank" rel="noreferrer">${esc(e.channel || "证据")}</a>`).join(" · ");
    const basis = Object.entries(c.checks || {})
      .map(([d, v]) => `<div class="dcheck"><b>${esc(d)}</b> ${esc(v)}</div>`).join("");
    return `<tr>
      <td>${esc(c.id)}</td>
      <td><div class="vquote">${esc(short(c.quote, 180))}</div></td>
      <td>${esc(short(c.source_title || c.doi || c.arxiv || c.source_hint || "—", 60))}</td>
      <td><span class="vtag v-${esc(c.verdict)}">${esc(VERDICT_LABEL[c.verdict] || c.verdict)}</span></td>
      <td>${esc(c.confidence || "—")}</td>
      <td>${basis}${ev ? `<div class="dcheck">${ev}</div>` : ""}</td>
    </tr>`;
  }).join("");
  $("verifyTableWrap").hidden = false;

  const high = (rep.claims || []).filter((c) => ["MISMATCH", "MISATTRIBUTED", "SUSPECT"].includes(c.verdict));
  if (high.length) {
    $("verifyHigh").hidden = false;
    $("verifyHigh").innerHTML = `<h3>需要作者处理（${high.length} 条）</h3><ul>` +
      high.map((c) => `<li><b>${esc(c.id)}</b> ${esc(VERDICT_LABEL[c.verdict])}：${esc(c.action || "请补充原始出处")}</li>`).join("") +
      "</ul>";
  }
  $("verifyActions").hidden = false;
  $("verifyReport").href = `/api/verify/${rep.id}/report.md`;
}

/* ---------- 模型设置 ---------- */
function switchSettingsTab(tab) {
  $("tabModels").classList.toggle("active", tab === "models");
  $("tabApi").classList.toggle("active", tab === "api");
  $("tabModels").setAttribute("aria-selected", String(tab === "models"));
  $("tabApi").setAttribute("aria-selected", String(tab === "api"));
  $("paneModels").hidden = tab !== "models";
  $("paneApi").hidden = tab !== "api";
  if (tab === "models") loadModels();
}

/* 提醒条与设置同页：未配置时黄色并给一个「去配置」，配好后变绿显示当前模型 */
function updateSettingsBanner(s) {
  const box = $("settingsBanner");
  const text = $("settingsBannerText");
  const go = $("settingsBannerGo");
  if (!s || !s.has_key) {
    box.hidden = false;
    box.classList.remove("ok");
    text.textContent = "还没有配置 API Key，现在只能跑离线语料。填一个 key 并保存后，模型名会自动出现在「模型列表」里。";
    go.hidden = false;
    return;
  }
  box.hidden = false;
  box.classList.add("ok");
  text.textContent = `已配置模型 · ${s.model}${s.key_hint ? `（${s.key_hint}）` : ""}`;
  go.hidden = true;
}

async function openSettings(tab) {
  $("setStatus").hidden = true;
  const dlg = $("settingsDialog");
  let s = {};
  try { s = await (await fetch("/api/settings")).json(); } catch { }
  fillSettingsForm(s);
  updateSettingsBanner(s);
  $("settingsHint").textContent = s.mock_forced
    ? "当前被 LITPILOT_MOCK=1 强制为离线语料模式，填了 key 也不会联网。"
    : "保存后立即生效，不用重启程序。Key 只写进本机 .env，页面上只显示头尾。";
  if (s.editable === false) {
    $("setSave").disabled = true;
    $("setTest").disabled = true;
    settingsStatus("这是公网部署：只允许在运行服务的那台机器上改模型配置。", true);
  } else {
    $("setSave").disabled = false;
    $("setTest").disabled = false;
  }
  switchSettingsTab(tab || "models");
  dlg.showModal();
}

function fillSettingsForm(s) {
  // 保存完 / 每次打开都是空表单：当前配置只在上面的绿色提醒条里显示。
  // 之前会把已保存的地址回填进来，容易被当成"还没保存的编辑内容"。
  $("setKey").value = "";
  setKeyRevealed(false);
  $("setKey").placeholder = "sk-…";
  $("setBase").value = "";
  $("setClear").hidden = !(s && s.has_key);
}

/* 模型列表：按接入方（一个 API Key / base_url 一组）收起，点开看这组下的模型。
   分隔只用横线，不做卡片——一屏里动辄几十个模型，边框会显得很吵。 */
async function loadModels() {
  const list = $("modelList");
  list.innerHTML = '<p class="model-empty-hint">正在读取模型列表……</p>';
  $("modelEmpty").hidden = true;
  let data = { groups: [], provider_error: "" };
  try { data = await (await fetch("/api/models")).json(); } catch { }
  let legacy = false;
  let groups = data.groups;
  if (!Array.isArray(groups)) {
    // 旧后端只返回平铺的 items。前端新、后端旧（没重启）时会出现这种组合，
    // 直接当空列表会让人以为"没配置成功"，所以折成一组照样显示，并提示重启。
    legacy = true;
    const items = data.items || [];
    groups = items.length ? [{
      id: data.current || "current",
      label: "当前配置",
      base_url: "",
      models: items.map((x) => x.id),
      model: data.current || "",
      key_hint: "",
      active: true,
      legacy: true,
    }] : [];
  }
  if (!groups.length) {
    list.innerHTML = "";
    $("modelEmpty").hidden = false;
    return;
  }
  $("modelEmpty").hidden = true;
  list.innerHTML = groups.map((g) => {
    const models = (g.models || []).length ? g.models : [g.model].filter(Boolean);
    const rows = models.map((m) => `
      <button class="model-row${m === data.current && g.active ? " current" : ""}" type="button"
              data-conn="${esc(g.id)}" data-model="${esc(m)}">
        <span class="mid">${esc(m)}</span>
        ${m === data.current && g.active ? '<span class="tag">当前</span>' : ""}
      </button>`).join("") || '<p class="model-empty-hint">这组还没有记录到模型。</p>';
    const delBtn = g.legacy ? "" :
      `<button class="mini danger" type="button" data-del-conn="${esc(g.id)}" title="删除这组配置（连同 key）">删除</button>`;
    return `
      <div class="conn${g.active ? " active" : ""}" data-conn="${esc(g.id)}">
        <div class="conn-head">
          <button class="conn-toggle" type="button" data-toggle="${esc(g.id)}">
            <span class="chev">▶</span>
            <span class="conn-name">${esc(g.label)}</span>
            <span class="conn-meta">${models.length} 个模型${g.active ? " · 当前" : ""}${g.key_hint ? ` · ${esc(g.key_hint)}` : ""}</span>
          </button>
          ${delBtn}
        </div>
        <div class="conn-models"${g.active ? "" : " hidden"}>${rows}</div>
      </div>`;
  }).join("");

  [...list.querySelectorAll("[data-toggle]")].forEach((btn) => {
    btn.onclick = () => {
      const box = btn.closest(".conn");
      const body = box.querySelector(".conn-models");
      body.hidden = !body.hidden;
      box.classList.toggle("open", !body.hidden);
    };
  });
  [...list.querySelectorAll(".model-row")].forEach((btn) => {
    btn.onclick = () => useModel(btn.dataset.conn, btn.dataset.model);
  });
  [...list.querySelectorAll("[data-del-conn]")].forEach((btn) => {
    btn.onclick = () => deleteConnection(btn.dataset.delConn);
  });
  if (legacy) {
    const p = document.createElement("p");
    p.className = "model-empty-hint";
    p.textContent = "注意：后台还是旧版本（返回的是平铺列表，没有按 key 分组）。重启一次 LitPilot 后这里会按接入方分组，删除按钮也会生效。";
    list.appendChild(p);
  }
  if (data.provider_error) {
    const p = document.createElement("p");
    p.className = "model-empty-hint";
    p.textContent = `供应商模型列表没取到：${data.provider_error}（不影响已有记录）`;
    list.appendChild(p);
  }
}

async function useModel(connId, model) {
  try {
    const r = await fetch("/api/settings/use", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: connId, model }),
    });
    const d = await r.json();
    if (!r.ok) return settingsStatus(d.detail || `HTTP ${r.status}`, true);
    settingsStatus(`已切换到 ${model}`, false);
    updateSettingsBanner(d);
    await refreshHealth();
    await loadChatModels(true);   // 在线问AI 的「跟随全局默认」跟着改
    if (state.module === "chat") renderChat();
    loadModels();
  } catch (e) {
    settingsStatus(`切换失败：${e.message}`, true);
  }
}

async function deleteConnection(connId) {
  const label = (document.querySelector(`.conn[data-conn="${CSS.escape(connId)}"] .conn-name`) || {}).textContent || connId;
  if (!await askConfirmation(`删除「${label}」这组配置？它会连同这组的 API Key 一起删掉。`)) return;
  try {
    const r = await fetch("/api/settings/delete", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: connId }),
    });
    const d = await r.json();
    if (!r.ok) return settingsStatus(d.detail || `HTTP ${r.status}`, true);
    settingsStatus(`已删除「${label}」`, false);
    await refreshHealth();
    updateSettingsBanner(d);
    loadModels();
  } catch (e) {
    settingsStatus(`删除失败：${e.message}`, true);
  }
}

function settingsStatus(msg, isError) {
  const el = $("setStatus");
  el.hidden = false;
  el.textContent = msg;
  el.className = "settings-status " + (isError ? "error" : "ok");
}

const EYE_ON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3.6-6.5 10-6.5S22 12 22 12s-3.6 6.5-10 6.5S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg>';
const EYE_OFF = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M3 3l18 18"/><path d="M10.6 6.1A10.4 10.4 0 0 1 12 6c6.4 0 10 6 10 6a17 17 0 0 1-3.2 3.7"/><path d="M6.1 8.3A17.4 17.4 0 0 0 2 12s3.6 6 10 6a10 10 0 0 0 3.6-.6"/><path d="M9.9 9.9a3 3 0 0 0 4.2 4.2"/></svg>';

/* 只留眼睛：睁眼 = 明文可见，闭眼 = 已隐藏（按钮文字会破坏这个形态，统一走这个函数） */
function setKeyRevealed(shown) {
  const input = $("setKey");
  const btn = $("setKeyToggle");
  if (!input || !btn) return;
  input.type = shown ? "text" : "password";
  btn.innerHTML = shown ? EYE_ON : EYE_OFF;
  btn.classList.toggle("on", shown);
  const label = shown ? "隐藏 Key" : "显示 Key";
  btn.setAttribute("aria-label", label);
  btn.title = label;
}

function toggleKeyVisibility() {
  setKeyRevealed($("setKey").type !== "text");
}

async function saveSettings() {
  const body = {};
  const key = $("setKey").value.trim();
  const base = $("setBase").value.trim();
  if (key) body.api_key = key;
  if (base) body.base_url = base;
  if (!key && !base) { settingsStatus("先填一个 API Key（或改一下 URL 地址）再保存。", true); return; }

  settingsStatus("保存中…");
  let r, data;
  try {
    r = await fetch("/api/settings", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    data = await r.json();
  } catch (e) { return settingsStatus(`保存失败：${e.message}`, true); }
  if (!r.ok) return settingsStatus(data.detail || `HTTP ${r.status}`, true);

  if (data.llm_ready) $("mockToggle").checked = false;
  await refreshHealth();
  fillSettingsForm(data);   // 保存后把两个输入框彻底清空（含占位符里的"已配置…"）
  $("setBase").value = "";
  updateSettingsBanner(data);
  const msg = data.llm_ready
    ? `已保存，模型就绪 · ${data.model}${data.persisted === false ? "（写不进 .env，重启后会丢）" : ""}`
    : `已保存，但仍然没有可用的 key${data.note ? "：" + data.note : ""}`;
  settingsStatus(msg, !data.llm_ready);
  await loadChatModels(true);    // 新接入的模型也要出现在在线问AI 的下拉里
  switchSettingsTab("models");   // 保存完直接回到模型列表，能看到刚接入的模型
}

async function testSettings() {
  // 测的是**表单里这组值**（没填的项由后端回落到已保存配置）：刚粘完 key 就能测，
  // 不用先保存。这一步不落盘，所以成功后还要点「保存」。
  // 模型名不用填：换了一家供应商时，后端会问它的 /models 取第一个可用模型来 ping。
  const key = $("setKey").value.trim();
  const body = { base_url: $("setBase").value.trim() };
  if (key) body.api_key = key;
  $("setTest").disabled = true;
  settingsStatus("正在测试连接……（用 1 个 token 的 ping 测表单里这组配置）");
  try {
    const r = await fetch("/api/settings/test", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const d = await r.json();
    if (!r.ok) settingsStatus(d.detail || `HTTP ${r.status}`, true);
    else if (d.ok) {
      // 测试只验证、不落盘；说清楚"下一步点保存"，用户就不会以为已经在用了
      settingsStatus(
        `连通正常 · ${d.model} · ${d.latency_ms} ms${key ? " —— 现在点「保存并启用」即可生效" : ""}`,
        false,
      );
      $("setSave").focus();
    } else settingsStatus(`连不通：${d.message}`, true);
  } catch (e) {
    settingsStatus(`测试失败：${e.message}`, true);
  } finally {
    $("setTest").disabled = false;
  }
}

async function clearSettings() {
  if (!await askConfirmation("清除已保存的 API Key？清除后会退回离线语料模式。")) return;
  try {
    const r = await fetch("/api/settings", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ clear_key: true }),
    });
    const d = await r.json();
    if (!r.ok) return settingsStatus(d.detail || `HTTP ${r.status}`, true);
    $("mockToggle").checked = true;
    await refreshHealth();
    fillSettingsForm(d);
    updateSettingsBanner(d);
    settingsStatus("已清除 Key，现在只能用离线语料。", false);
    switchSettingsTab("models");
  } catch (e) {
    settingsStatus(`清除失败：${e.message}`, true);
  }
}

/* ---------- 学生阅读任务 ---------- */
let learningSequence = 0;


function studyGuideHtml(guide) {
  return `<p><strong>本轮研究问题：</strong>${esc(guide.research_question)}</p>
    <ol>${guide.actions.filter((action) => !/导师复核区|已确认材料导出|项尚未确认/.test(action)).map((action) => `<li>${esc(action)}</li>`).join("")}</ol>
    <details><summary>逐篇阅读任务（基础候选与近年进展）</summary>${guide.readings.map((paper) =>
      `<p><strong>${esc(paper.title)}</strong> · ${esc(paper.role)}<br>${esc(paper.task)}</p>`).join("")}</details>
    <details><summary>用已核对材料组织综述</summary><ol>${guide.outline.map((item) => `<li>${esc(item)}</li>`).join("")}</ol></details>
    <p class="hint">${esc(guide.note)}</p>`;
}

async function loadStudyGuide(data) {
  const sequence = ++learningSequence;
  $("studyGuide").hidden = false;
  $("studyGuideBody").textContent = "正在整理本轮阅读任务…";
  try {
    const response = await fetch(`/api/runs/${encodeURIComponent(data.run_id)}/study-guide`);
    if (!response.ok) throw new Error("阅读任务读取失败");
    const guide = await response.json();
    if (sequence !== learningSequence) return;
    $("studyGuideBody").innerHTML = studyGuideHtml(guide);
  } catch (error) {
    if (sequence !== learningSequence) return;
    $("studyGuideBody").textContent = "阅读任务暂不可用，请刷新本轮结果。";
  }
}

/* ---------- 工具 ---------- */
function short(s, n) {
  s = String(s || "");
  return s.length <= n ? s : s.slice(0, n - 1) + "…";
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[ch]));
}

boot();

/* 诊断包入口已从界面移除；接口仍在（/api/diagnostics?run_id=…），报错时可直接取 */

