/* LitPilot 正式页 —— 无框架、无构建，一个文件。
   界面上的每一行都来自 SSE 事件或该轮的 JSONL trace，所以刷新/回放
   能重建出同一屏：时间线是按 node 分组的执行过程，右栏是按字段对齐的产物。

   正式页是独立页面 /app（app.html）。开场页是 /（index.html），不带 JS：
   它上面的三张功能卡和开始按钮都是普通链接，直接带着 ?mode= 跳到这一页。
   所以这里不需要"开场页 → 正式页"的显隐切换，也不需要拦截点击。 */

const $ = (id) => document.getElementById(id);
const state = {
  runId: null, es: null, events: 0, step: 0, conclusion: "", followups: [],
  mode: "review", findItems: [], findPicked: new Set(), findSeq: 0,
  findData: null, findYear: 0, findSort: "rel", findHasPdf: false, findTop: false,
  findSources: new Set(["arXiv", "OpenAlex", "Crossref", "S2", "DOAJ"]), findCites: {},
  gateQueries: [], gateTimer: null,
  // 时间线：runLive = 这一轮正在跑（当前步骤实时展开）；opened = 用户手动展开/收起的步骤。
  runLive: false, opened: {},
};

/* 三种意图共用同一个输入框：换的是"按下按钮之后发生什么"，不是让用户去另一个页面。
   输入框里的内容不随模式清空——用户常常先写主题，发现想找具体论文再切标签。 */
const MODE_UI = {
  review: { label: "输入你想综述的主题，看看别人都做到了什么程度。", button: "运行", placeholder: "例如：检索增强生成中的片段切分策略对比" },
  find: { label: "想找哪篇论文？", button: "查找", placeholder: "论文题名、关键词、arXiv 编号（2005.11401）或 DOI 都行" },
  verify: { label: "要核对哪篇论文？", button: "核对", placeholder: "arXiv 编号（如 2005.11401），或切到下方粘贴正文" },
};

/* node -> 第几步。时间线按这个映射把事件归进对应步骤的分组里。
   memory 归第 2 步：召回发生在检索之前，语义上属于"准备检索"而不是"精读"。 */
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

/* ---------- 启动 ---------- */
async function refreshHealth() {
  try {
    const h = await (await fetch("/api/health")).json();
    const pill = $("healthPill");
    if (h.llm_ready) {
      pill.textContent = `模型就绪 · ${h.model}`;
      pill.className = "pill ok";
    } else {
      pill.textContent = "未配置 API key · 仅离线语料";
      pill.className = "pill warn";
    }
    return h;
  } catch {
    $("healthPill").textContent = "服务未连接";
    $("healthPill").className = "pill warn";
    return null;
  }
}

async function boot() {
  const h = await refreshHealth();
  if (h) $("mockToggle").checked = h.llm_ready ? h.default_mock : true;

  loadHistory();
  $("settingsBtn").onclick = openSettings;
  $("settingsClose").onclick = () => $("settingsDialog").close();
  $("setSave").onclick = saveSettings;
  $("setTest").onclick = testSettings;
  $("setClear").onclick = clearSettings;
  $("setKeyToggle").onclick = toggleKeyVisibility;
  // 点遮罩关掉对话框（<dialog> 原生不带这个行为，但用户都这么期待）
  $("settingsDialog").addEventListener("click", (e) => {
    if (e.target === $("settingsDialog")) $("settingsDialog").close();
  });
  $("runBtn").onclick = () => submit();
  $("history").onchange = (e) => e.target.value && replayRun(e.target.value);
  $("topic").addEventListener("keydown", (e) => { if (e.key === "Enter") submit(); });
  $("topic").addEventListener("input", () => scheduleIntentHint());
  $("modes").addEventListener("click", (e) => {
    const btn = e.target.closest(".mode");
    if (btn) setMode(btn.dataset.mode);
  });
  $("modeHint").onclick = () => { if ($("modeHint").dataset.mode) setMode($("modeHint").dataset.mode); };
  $("seedBtn").onclick = seedIntoReview;
  $("bibBtn").onclick = () => exportCitations("bib");
  $("risBtn").onclick = () => exportCitations("ris");
  $("findApply").onclick = applyFindFilter;
  $("findYear").onchange = applyFindFilter;
  $("findSort").onchange = applyFindFilter;
  $("findHasPdf").onchange = applyFindFilter;
  $("findTop").onchange = applyFindFilter;
  document.querySelectorAll("#findFilters input[data-src]").forEach((el) => {
    el.onchange = applyFindFilter;
  });
  $("followBtn").onclick = runFollow;
  $("followInput").addEventListener("keydown", (e) => { if (e.key === "Enter") runFollow(); });
  $("verifyBtn").onclick = () => startVerify();
  $("verifyArxiv").addEventListener("keydown", (e) => { if (e.key === "Enter") startVerify(); });
  $("gateGo").onclick = () => answerGate();
  $("gateSkip").onclick = () => answerGate(state.gateQueries);
  // 闸门面板平时住在输入区下方（gateHome），开闸时被搬进时间线的"步骤一"分组里；
  // 记住老家在哪，关闸/重置时搬回去，免得被时间线重建时一起清掉。
  state.gateHome = $("gatePanel").parentElement;

  /* 六个步骤先全部画出来（都是"未开始"）：清单是路线图，不该等点了运行才出现。 */
  renderStepGroups();

  /* 这一页可以从开场页带着意图进来（/app?mode=find），也可以被深链接回放（?replay=…）。
     两件事都由 URL 决定，刷新后仍然成立——不再需要"开场页 → 正式页"的状态切换。 */
  const params = new URLSearchParams(location.search);
  const want = params.get("mode");
  setMode(MODE_UI[want] ? want : "review");
  const replay = params.get("replay");
  if (replay) replayRun(replay);

  /* 指标旁的问号：点开看大白话说明，点别处或按 Esc 收起。 */
  document.querySelectorAll(".tip-btn").forEach((b) => {
    b.onclick = (e) => { e.stopPropagation(); showMetricTip(b); };
  });
  document.addEventListener("click", (e) => {
    if (!e.target.closest("#metricTip")) hideMetricTip();
  });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") hideMetricTip(); });
}

/* ---------- 模型设置：在界面里填 API Key ----------
   照市面上的通行做法做：齿轮入口、密码框 + 显示切换、只回显掩码、单独一个
   「测试连接」。保存走 POST /api/settings —— 后端写回 .env 并把配置热更新，
   所以填完立刻能用，不用重启进程，也不用再去双击「打开配置.bat」。 */

function settingsStatus(msg, isError) {
  const el = $("setStatus");
  el.hidden = false;
  el.textContent = msg;
  el.className = "settings-status " + (isError ? "error" : "ok");
}

function toggleKeyVisibility() {
  const input = $("setKey");
  const nowShown = input.type === "text";
  input.type = nowShown ? "password" : "text";
  $("setKeyToggle").textContent = nowShown ? "显示" : "隐藏";
}

function fillSettingsForm(s) {
  $("setKey").value = "";
  $("setKey").type = "password";
  $("setKeyToggle").textContent = "显示";
  $("setKey").placeholder = s.has_key ? `已配置 ${s.key_hint}（留空不修改）` : "sk-…";
  $("setBase").value = s.base_url || "https://api.deepseek.com";
  $("setModel").value = s.model || "deepseek-chat";
  $("setClear").hidden = !s.has_key;
}

async function openSettings() {
  const dlg = $("settingsDialog");
  $("setStatus").hidden = true;
  $("setSave").disabled = false;
  $("setTest").disabled = false;
  let s = {};
  try {
    s = await (await fetch("/api/settings")).json();
  } catch {
    settingsStatus("读不到当前设置：服务没连上。", true);
  }
  fillSettingsForm(s);
  $("settingsHint").textContent = s.mock_forced
    ? "当前被 LITPILOT_MOCK=1 强制为离线语料模式，填了 key 也不会联网。"
    : "保存后立即生效，不用重启程序。Key 只写进本机 .env，页面上只显示头尾。";
  if (s.editable === false) {
    $("setSave").disabled = true;
    $("setTest").disabled = true;
    settingsStatus("这是公网部署：只允许在运行服务的那台机器上改模型配置。", true);
  }
  dlg.showModal();
  $("setKey").focus();
}

async function saveSettings() {
  const body = {};
  const key = $("setKey").value.trim();
  const base = $("setBase").value.trim();
  const model = $("setModel").value.trim();
  if (key) body.api_key = key;
  if (base) body.base_url = base;
  if (model) body.model = model;
  // 留空 key 且地址/模型也没动：后端会回 400，这里先说清楚省一次请求
  if (!key && !base && !model) {
    settingsStatus("先填一个 API Key（或改一下地址/模型）再保存。", true);
    return;
  }

  settingsStatus("保存中…");
  let r, data;
  try {
    r = await fetch("/api/settings", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    data = await r.json();
  } catch (e) {
    return settingsStatus(`保存失败：${e.message}`, true);
  }
  if (!r.ok) return settingsStatus(data.detail || `HTTP ${r.status}`, true);

  // 有了可用的 key 就顺手把「离线语料」关掉——用户填 key 就是为了用真模型
  if (data.llm_ready) $("mockToggle").checked = false;
  await refreshHealth();
  fillSettingsForm(data);
  const msg = data.llm_ready
    ? `已保存，模型就绪 · ${data.model}${data.persisted === false ? "（写不进 .env，重启后会丢）" : ""}`
    : `已保存，但仍然没有可用的 key${data.note ? "：" + data.note : ""}`;
  settingsStatus(msg, !data.llm_ready);
}

async function testSettings() {
  // 只测"当前已保存的配置"：改了还没保存的值不参与，免得把测试结果记到别的配置头上
  $("setTest").disabled = true;
  settingsStatus("正在测试连接……（用 1 个 token 的 ping）");
  try {
    const r = await fetch("/api/settings/test", { method: "POST" });
    const d = await r.json();
    if (!r.ok) settingsStatus(d.detail || `HTTP ${r.status}`, true);
    else if (d.ok) settingsStatus(`连通正常 · ${d.model} · ${d.latency_ms} ms`, false);
    else settingsStatus(`连不通：${d.message}`, true);
  } catch (e) {
    settingsStatus(`测试失败：${e.message}`, true);
  } finally {
    $("setTest").disabled = false;
  }
}

async function clearSettings() {
  if (!confirm("清除已保存的 API Key？清除后会退回离线语料模式。")) return;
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
    settingsStatus("已清除 Key，现在只能用离线语料。", false);
  } catch (e) {
    settingsStatus(`清除失败：${e.message}`, true);
  }
}

/* ---------- 意图：写综述 / 找论文 / 核对论文 ---------- */
function setMode(mode) {
  if (!MODE_UI[mode]) return;
  state.mode = mode;
  document.querySelectorAll("#modes .mode").forEach((b) => {
    const on = b.dataset.mode === mode;
    b.classList.toggle("active", on);
    b.setAttribute("aria-selected", String(on));
  });
  const ui = MODE_UI[mode];
  $("askLabel").textContent = ui.label;
  $("runBtn").textContent = ui.button;
  // 输入框下方那句提示里的动词跟着按钮走：运行 / 查找 / 核对
  $("hintBtn").textContent = ui.button;
  $("topic").placeholder = ui.placeholder;
  $("modeHint").hidden = true;
  $("findBlock").hidden = mode !== "find" || !state.findItems.length;
  if (mode === "verify") $("verifyBlock").scrollIntoView({ behavior: "smooth", block: "start" });
}

function submit() {
  const q = $("topic").value.trim();
  if (!q) { $("topic").focus(); return; }
  if (state.mode === "find") return doFind(q);
  if (state.mode === "verify") {
    const aid = (q.match(/\b(\d{4}\.\d{4,5})\b/) || [])[1];
    if (aid) { $("verifyArxiv").value = aid; startVerify(); }
    else {
      $("verifyText").focus();
      $("verifyBlock").scrollIntoView({ behavior: "smooth", block: "start" });
      showVerifyStatus("粘贴正文到下面那个框里，点「核对」。", false);
    }
    return;
  }
  startRun(q);
}

/* 只给一句提示，不替用户切模式：手写主题的人被自动跳走会很恼火。 */
let intentTimer = null;
function scheduleIntentHint() {
  clearTimeout(intentTimer);
  intentTimer = setTimeout(async () => {
    const q = $("topic").value.trim();
    const hint = $("modeHint");
    if (q.length < 4 || state.mode !== "review") { hint.hidden = true; return; }
    try {
      const res = await fetch("/api/intent", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ query: q }),
      });
      if (!res.ok) return;
      const data = await res.json();
      if (data.hint && state.mode === "review") {
        hint.textContent = data.hint + "（点这里切过去）";
        hint.dataset.mode = "find";
        hint.hidden = false;
      } else hint.hidden = true;
    } catch { hint.hidden = true; }
  }, 450);
}

/* ---------- 找论文 ---------- */
async function doFind(query) {
  const seq = ++state.findSeq;
  $("findBlock").hidden = false;
  $("findList").innerHTML = "";
  $("findFoot").hidden = true;
  $("findNotes").hidden = true;
  const st = $("findStatus");
  st.hidden = false;
  st.className = "verify-status";
  st.textContent = "查找中…（arXiv 单次查询要十几秒，Crossref 会同时查）";

  let data;
  try {
    const res = await fetch("/api/find", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ query, limit: 10, mock: $("mockToggle").checked }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(err.detail || res.status);
    }
    data = await res.json();
  } catch (e) {
    if (seq !== state.findSeq) return;
    st.className = "verify-status error";
    st.textContent = `查找失败：${e.message}`;
    return;
  }
  if (seq !== state.findSeq) return;
  st.hidden = true;
  state.findItems = data.items || [];
  state.findPicked.clear();
  state.findCites = {};
  renderFind(data);
  $("findBlock").scrollIntoView({ behavior: "smooth", block: "start" });
}

function currentSources() {
  return new Set([...document.querySelectorAll("#findFilters input[data-src]")]
    .filter((el) => el.checked).map((el) => el.dataset.src));
}

/* 筛选和排序都在前端做：结果已经全在手里，回一次服务器只会更慢，
   还会让"我筛掉的"和"服务器重新排的"对不上。 */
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
  const shown = state.findItems
    .map((it, i) => ({ it, i }))
    .filter(({ it }) => {
      if (floor && (!it.year || it.year < floor)) return false;
      if (state.findHasPdf && !it.pdf_url) return false;
      // "只看 CCF-A" 依赖 venues.detect 认出的简称；认不出 venue 的论文会被筛掉——
      // 这是有意的：宁可少列，也不要让"没查到发表信息"混进"顶会"里。
      if (state.findTop && it.venue_tier !== "CCF-A") return false;
      const srcs = it.sources && it.sources.length ? it.sources : [it.source];
      return srcs.some((s) => state.findSources.has(s)) || srcs.includes("mock");
    });
  if (state.findSort === "year") shown.sort((a, b) => (b.it.year || 0) - (a.it.year || 0));
  else if (state.findSort === "cited") shown.sort((a, b) => (b.it.cited_by || 0) - (a.it.cited_by || 0));
  else if (state.findSort === "auth") shown.sort((a, b) => (b.it.authority || 0) - (a.it.authority || 0));
  return shown;
}

function renderFind(data) {
  state.findData = data;
  state.findItems = data.items || [];
  const list = $("findList");
  list.innerHTML = "";
  const shown = visibleFindItems();
  $("findFilters").hidden = !state.findItems.length;
  const floorNote = state.findItems.length && !shown.length ? "（当前筛选条件下没有结果）" : "";
  if (floorNote) {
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
      ? `<span class="vauth" title="${esc(it.authority_why || "档位、被引、年份三项加权")}">权威 ${it.authority}</span>`
      : "";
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
      if (it.cited_by > 0) {
        citeBtns.push(`<button class="mini find-cite" data-dir="cites">被引 ${esc(String(it.cited_by))}</button>`);
      }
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
      if (e.target.checked) state.findPicked.add(i);
      else state.findPicked.delete(i);
      updateFindFoot();
    });
    card.querySelectorAll(".find-cite").forEach((btn) => {
      btn.onclick = () => toggleCite(card, it, btn.dataset.dir);
    });
    card.querySelector(".find-code").onclick = () => toggleCode(card, it);
    list.appendChild(card);
  });
  $("findCount").textContent = shown.length === state.findItems.length
    ? `${shown.length} 篇` : `${shown.length} / ${state.findItems.length} 篇`;
  $("findRerank").textContent = data.rerank === "llm" ? "· 模型重排" : "· 关键词排序";
  if (data.notes && data.notes.length) {
    $("findNotes").textContent = data.notes.join("　");
    $("findNotes").hidden = false;
  } else {
    $("findNotes").hidden = true;
  }
  if (!state.findItems.length) {
    const st = $("findStatus");
    st.hidden = false;
    st.className = "verify-status error";
    st.textContent = "没有找到匹配的论文：换个说法，或直接给 arXiv 编号 / DOI。";
  }
  updateFindFoot();
}

/* 引文网络按需展开：不点就不请求，展开过的结果留在页面里，来回点不会重复打 OpenAlex。 */
async function toggleCite(card, it, direction) {
  const box = card.querySelector(".cite-list");
  const key = `${it.paper_id}|${direction}`;
  if (state.findCites[key]) {
    box.hidden = !box.hidden;
    return;
  }
  box.hidden = false;
  box.innerHTML = `<p class="muted">正在取${direction === "refs" ? "参考文献" : "被引"}…</p>`;
  try {
    const res = await fetch("/api/cite", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        doi: it.doi || "", openalex: it.openalex_id || "",
        direction, limit: 10,
      }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || res.status);
    if (data.error) {
      box.innerHTML = `<p class="muted">没取到：${esc(data.error)}</p>`;
      return;
    }
    if (!(data.items || []).length) {
      box.innerHTML = `<p class="muted">OpenAlex 上没有可展开的条目。</p>`;
      return;
    }
    const html = data.items.map((x) => `
      <p class="cite-row">${esc(x.title)}${x.year ? ` <span class="muted">(${esc(String(x.year))})</span>` : ""}
        ${x.doi ? `· <a href="https://doi.org/${esc(x.doi)}" target="_blank" rel="noopener">DOI</a>` : ""}
        ${x.cited_by ? `· 被引 ${esc(String(x.cited_by))}` : ""}</p>`).join("");
    state.findCites[key] = html;
    box.innerHTML = html;
  } catch (e) {
    box.innerHTML = `<p class="muted">取引文失败：${esc(e.message)}</p>`;
  }
}

/* 代码链接按需展开：GitHub 未登录只有 10 次/分钟，不点就不请求。 */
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
    box.innerHTML = `<p class="muted">找代码失败：${esc(e.message)}</p>`;
  }
}

function updateFindFoot() {
  const n = state.findPicked.size;
  $("findFoot").hidden = !state.findItems.length;
  $("findSelected").textContent = `已选 ${n} / ${state.findItems.length} 篇`;
  const btn = $("seedBtn");
  btn.disabled = n === 0;
  btn.textContent = n ? `用选中的 ${n} 篇写综述` : "用选中的论文写综述";
  $("bibBtn").disabled = n === 0;
  $("risBtn").disabled = n === 0;
}

/* ---------- 导出：BibTeX / RIS ----------
   都用页面已有字段拼，不额外请求；键名用「第一作者姓+年份+题名首词」，
   重复概率低到可以忽略，真撞了也是导入时改一下的事。 */
function bibKey(it) {
  const first = (it.authors || [])[0] || "anon";
  const surname = first.split(/\s+/).slice(-1)[0].replace(/[^A-Za-z]/g, "") || "anon";
  const word = (it.title || "").split(/\s+/)[0].replace(/[^A-Za-z0-9]/g, "") || "untitled";
  return `${surname}${it.year || ""}${word}`;
}

function bibEscape(s) {
  return String(s || "").replace(/([&%$#_{}])/g, "\\$1");
}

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
  const picked = [...state.findPicked].map((i) => state.findItems[i]).filter(Boolean);
  if (!picked.length) return;
  const topic = $("topic").value.trim() || "对比这些论文";
  setMode("review");
  startRun(topic, picked.map((p) => ({
    paper_id: p.paper_id, title: p.title, year: p.year, authors: p.authors,
    abstract: p.abstract, url: p.url, pdf_url: p.pdf_url, doi: p.doi,
  })));
}

/* ---------- 人机协同：检索词确认 ---------- */
function openGate(detail) {
  const rows = $("gateRows");
  rows.innerHTML = "";
  state.gateQueries = (detail.queries || []).slice();
  state.gateQueries.forEach((q) => {
    const row = document.createElement("div");
    row.className = "gate-row";
    const input = document.createElement("input");
    input.type = "text";
    input.value = q;
    input.spellcheck = false;
    row.appendChild(input);
    rows.appendChild(row);
  });
  $("gatePanel").hidden = false;
  // 面板出现在它发生的地方：时间线的"步骤一"分组里，而不是输入框下方
  const host = document.querySelector('.step-group[data-step="1"] .sg-events');
  if (host) host.appendChild($("gatePanel"));
  let left = Number(detail.timeout_s || 90);
  const tick = () => {
    $("gateCount").textContent = left > 0 ? `${left} 秒后自动继续` : "已超时，按原计划继续";
  };
  tick();
  if (state.gateTimer) clearInterval(state.gateTimer);
  state.gateTimer = setInterval(() => {
    left -= 1;
    tick();
    if (left <= 0) { clearInterval(state.gateTimer); state.gateTimer = null; }
  }, 1000);
}

function closeGate() {
  $("gatePanel").hidden = true;
  if (state.gateHome) state.gateHome.appendChild($("gatePanel"));
  if (state.gateTimer) { clearInterval(state.gateTimer); state.gateTimer = null; }
}

async function answerGate(queries) {
  const list = (queries && queries.length ? queries : [...$("gateRows").querySelectorAll("input")]
    .map((i) => i.value.trim()).filter(Boolean)).slice(0, 6);
  if (!list.length) { $("gateCount").textContent = "至少留一条检索词"; return; }
  closeGate();
  try {
    const r = await fetch(`/api/runs/${state.runId}/answer`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ queries: list }),
    });
    if (!r.ok) {
      const err = await r.json().catch(() => ({ detail: r.statusText }));
      pushEvent({ node: "planner", status: "warn", ts: new Date().toISOString(),
        title: `提交检索词失败：${err.detail || r.status}` });
    }
  } catch (e) {
    pushEvent({ node: "planner", status: "warn", ts: new Date().toISOString(),
      title: `提交检索词失败：${e.message}` });
  }
}

/* ---------- 运行 ---------- */
async function startRun(topic, seeds) {
  if (!topic) { $("topic").focus(); return; }
  $("topic").value = topic;
  const btn = $("runBtn");
  btn.disabled = true;
  btn.textContent = seeds && seeds.length ? "精读中…" : "运行中…";
  resetUI();
  state.runLive = true;
  if (seeds && seeds.length) {
    $("findBlock").hidden = true;
    pushEvent({ node: "planner", status: "info", ts: new Date().toISOString(),
      title: `从「找论文」带入 ${seeds.length} 篇，跳过主题检索`, decision: "你挑的就是这轮要读的" });
  }

  let res;
  try {
    res = await fetch("/api/runs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        topic,
        mock: $("mockToggle").checked,
        inject_fault: $("faultToggle").checked,
        seed: seeds && seeds.length ? seeds : undefined,
        confirm_queries: !(seeds && seeds.length) && $("hitlToggle").checked,
      }),
    });
  } catch (e) {
    return stopWith(`无法连接后端：${e.message}`);
  }
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: res.statusText }));
    return stopWith(`启动失败：${err.detail || res.status}`);
  }
  const data = await res.json();
  state.runId = data.run_id;
  listen(data.run_id);
}

function stopWith(msg) {
  // 这一类消息（连不上后端、额度用完）不属于六个步骤里的任何一步，直接挂在时间线末尾
  pushEvent({ node: "done", status: "error", title: msg, ts: new Date().toISOString(), ungrouped: true });
  finish();
}

function listen(runId) {
  if (state.es) state.es.close();
  const es = new EventSource(`/api/runs/${runId}/stream`);
  state.es = es;
  es.onmessage = (m) => {
    let ev;
    try { ev = JSON.parse(m.data); } catch { return; }
    pushEvent(ev);
    if (ev.detail && ev.detail.gate === "queries") openGate(ev.detail);
    if (ev.node === "done") {
      state.conclusion = ev.decision || "";
      es.close();
      loadResult(runId);
    }
  };
  es.addEventListener("end", () => es.close());
  es.onerror = () => { /* 浏览器会自动重连，SSE 心跳抖动不算失败 */ };
}

async function loadResult(runId) {
  try {
    const r = await fetch(`/api/runs/${runId}/result`);
    if (!r.ok) throw new Error("结果尚未落盘");
    const data = await r.json();
    if (data.status === "running") { setTimeout(() => loadResult(runId), 600); return; }
    renderResult(data);
  } catch (e) {
    pushEvent({ node: "done", status: "warn", title: `读取结果失败：${e.message}`, ungrouped: true });
  } finally {
    finish();
    loadHistory();
  }
}

function finish() {
  state.runLive = false;
  // 跑完之后回到默认样子：每一步只留第一行。用户手动展开过的步骤保持原样。
  markStep();
  document.querySelectorAll("#trace .step-group").forEach(refreshGroup);
  const btn = $("runBtn");
  btn.disabled = false;
  btn.textContent = (MODE_UI[state.mode] || MODE_UI.review).button;
  closeGate();
}

function resetUI() {
  closeGate();
  renderStepGroups();
  $("traceEmpty").hidden = true;
  $("tbody").innerHTML = "";
  $("tableBlock").hidden = true;
  $("judgeBlock").hidden = true;
  $("followup").hidden = true;
  $("foot").innerHTML = "";
  $("memory").innerHTML = '<li class="empty">运行中，读到的论文会写进记忆库。</li>';
  $("memCount").textContent = "0 条";
  ["mCcr", "mCoverage", "mField", "mLevels", "mFail"].forEach((id) => { $(id).textContent = "—"; });
  hideMetricTip();
  state.events = 0;
  state.step = 0;
  state.conclusion = "";
  state.opened = {};
}

/* ---------- 时间线：按步骤分组 ----------
   左栏原来的"执行步骤"清单并进了这里：六个步骤各成一组，默认只露第一行，
   其余折在「展开全部（剩 N 步）」后面。正在执行的那一步例外——它实时展开，
   走到下一步时自动折回，所以一轮跑完之后的样子和默认一样。 */
function pushEvent(ev) {
  const list = $("trace");
  const node = ev.node || "step";
  let step = STEP_OF[node] || state.step || 1;

  // Critic 会重跑 fetch/parse/extract/verify，"处理第 N 篇"也是 planner 节点——
  // trace 是纯时序的，回头的事件一律归入当前阶段，否则同一阶段会被拆散到两组。
  if (step < state.step) step = state.step;

  $("traceEmpty").hidden = true;

  if (ev.ungrouped) {
    list.appendChild(eventLi(ev, node));
    return;
  }
  if (!list.querySelector(".step-group")) renderStepGroups();

  if (step > state.step) {
    const prev = state.step;
    state.step = step;
    markStep();
    // 上一步从这里开始不再是"进行中"，折回一行
    const pg = list.querySelector(`.step-group[data-step="${prev}"]`);
    if (pg) refreshGroup(pg);
  }

  const group = list.querySelector(`.step-group[data-step="${step}"]`);
  const li = eventLi(ev, node);
  group.querySelector(".sg-events").appendChild(li);
  state.events += 1;
  refreshGroup(group);
  // 页面保持静态：新事件只往里填，不拖着页面往下走。正在看的步骤由用户自己定位。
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

/* 六个步骤先全部画出来（都是"未开始"）：清单本身就是一张路线图，不该等事件到了才出现。 */
function renderStepGroups() {
  const list = $("trace");
  list.innerHTML = "";
  for (let n = 1; n <= 6; n++) {
    const g = document.createElement("li");
    g.className = "step-group pending";
    g.dataset.step = String(n);
    g.innerHTML = `
      <div class="sg-head">
        <span class="n">${n}</span>
        <span class="sg-name">${STEP_NAME[n]}</span>
        <span class="sg-state">未开始</span>
        <button class="sg-toggle" hidden></button>
      </div>
      <ol class="sg-events"></ol>`;
    g.querySelector(".sg-toggle").onclick = () => {
      state.opened[n] = !groupIsOpen(g);
      refreshGroup(g);
    };
    list.appendChild(g);
  }
}

/* 展开与否：用户点过的听用户的；否则只有"正在执行的这一步"实时展开。 */
function groupIsOpen(g) {
  // 闸门开着的时候，步骤一必须保持展开，否则面板会被一起折进去
  if (g.querySelector('#gatePanel:not([hidden])')) return true;
  const n = Number(g.dataset.step);
  const manual = state.opened[n];
  if (manual != null) return manual;
  return state.runLive && n === state.step;
}

function refreshGroup(g) {
  const evs = g.querySelectorAll(".ev");
  evs.forEach((li, i) => li.classList.toggle("more", i > 0));
  const rest = Math.max(0, evs.length - 1);
  const open = groupIsOpen(g);
  g.classList.toggle("open", open);
  const btn = g.querySelector(".sg-toggle");
  btn.hidden = rest === 0;
  btn.textContent = open ? "收起" : `展开全部（剩 ${rest} 步）`;
  g.querySelector(".sg-state").textContent = evs.length ? `${evs.length} 步` : "未开始";
}

function markStep() {
  document.querySelectorAll("#trace .step-group").forEach((g) => {
    const n = Number(g.dataset.step);
    const reached = n <= state.step;
    g.classList.toggle("active", reached && state.runLive && n === state.step);
    g.classList.toggle("done", reached && !(state.runLive && n === state.step));
    g.classList.toggle("pending", !reached);
  });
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
    <div class="meta">${meta}</div>
  </div>`;
}

/* ---------- 指标说明（大白话） ---------- */
/* 面向第一次看到这五个词的人：先说这个数回答了什么问题，再说括号里的分数怎么读，
   最后提醒它高/低意味着什么。不堆术语。 */
const METRIC_TIPS = {
  ccr: {
    title: "引用可核对率",
    text: "表里的结论，有多少条能翻回原文、找到那句原话。A 级是逐字对上，B 级是同一段里几乎一样；只有这两级才算\"可核对\"。括号里的 15/16 才是真相：分母是全部结论，不会因为抽不出来就少算。",
  },
  coverage: {
    title: "结论覆盖",
    text: "这一轮读了几篇论文，其中几篇真的读出了结论。5/5 就是每篇都有产出；3/5 说明有 2 篇什么都没抽到——它们不会被悄悄从分母里删掉。",
  },
  field: {
    title: "字段完整率",
    text: "方法、数据集、指标三样都抽齐的论文占几成。分母是所有候选论文，没抽全的就算不完整。论文的数值大多藏在表格里，所以这一项通常最低。",
  },
  levels: {
    title: "证据等级",
    text: "每条结论的证据分四档：A 原句逐字找到；B 同一段里几乎一样；C 只核到摘要、或原句定位不到；D 根本没给出处。A、B 才能进结论，C、D 留在表里并标\"已排除\"。这里是各档的条数。",
  },
  fail: {
    title: "失败 / 重试",
    text: "左边是工具失败的次数（下载超时、解析失败、模型没响应……），右边是系统自动重试的次数。每一次失败都写在时间线里，不会被藏起来。不是 0 不代表结果不能用，但值得点开看看。",
  },
};

function showMetricTip(btn) {
  const tip = $("metricTip");
  if (!tip.hidden && tip.dataset.key === btn.dataset.tip) { hideMetricTip(); return; }
  const t = METRIC_TIPS[btn.dataset.tip];
  if (!t) return;
  tip.innerHTML = `<b>${esc(t.title)}</b>${esc(t.text)}`;
  tip.dataset.key = btn.dataset.tip;
  btn.closest(".kv-row").appendChild(tip);
  tip.hidden = false;
}

function hideMetricTip() {
  $("metricTip").hidden = true;
}

/* ---------- 结果：表 / 判断 / 记忆 / 页脚 ---------- */
function renderResult(data) {
  const m = data.metrics || {};
  const papers = data.papers || [];
  const fields = data.fields || [];
  const rows = data.table || [];

  /* 指标（右侧栏）。面板一直显示，跑之前是"—"，这样版式不会在结果出来时跳一下 */
  // CCR 必须带着分子/分母一起看：5 篇里只抽出 1 篇，也能是 100%。
  $("mCcr").textContent = `${Math.round((m.ccr || 0) * 100)}% (${m.claims_verified || 0}/${m.claims_total || 0})`;
  $("mCoverage").textContent = `${m.papers_with_claims || 0}/${m.papers_total || 0} 篇有结论`;
  $("mField").textContent = `${Math.round((m.field_completeness || 0) * 100)}%`;
  const dist = m.level_dist || {};
  $("mLevels").textContent = ["A", "B", "C", "D"].map((k) => `${k}${dist[k] || 0}`).join(" ");
  $("mFail").textContent = `${m.failures || 0} / ${m.extract_retries || 0}`;

  /* 对比表 */
  const byId = new Map(papers.map((p) => [p.paper_id, p]));
  $("tableBlock").hidden = rows.length === 0;
  $("tbody").innerHTML = rows.map((r) => {
    const p = byId.get(r.paper_id) || {};
    const metrics = (r.metrics || []).map((x) => `${x.name}=${x.value}`).join(" · ");
    const tags = [
      r.from_cache ? "缓存" : "",
      r.source === "abstract" ? "仅摘要" : "",
      r.used_in_conclusion ? "" : "已排除",
    ].filter(Boolean).join(" · ");
    const access = (p.url || "").includes("arxiv") ? "开放获取 (arXiv)" : (p.pdf_url ? "本地 PDF" : "—");
    const arxivId = ((p.url || "").match(/arxiv\.org\/abs\/([\d.]+)/i) || [])[1] || "";
    return `<tr class="${r.used_in_conclusion ? "" : "excluded"}" data-paper="${esc(r.paper_id)}">
      <td><div class="ptitle">${esc(r.title)}</div><div class="pmeta">${esc(tags)}</div></td>
      <td>${r.year || "—"}</td>
      <td>${esc(r.method || "未报告")}</td>
      <td>${esc(r.dataset || "未报告")}</td>
      <td>${esc(metrics || "未报告")}</td>
      <td><span class="badge ${r.worst_level}">${r.worst_level}</span></td>
      <td><span class="access">${esc(access)}</span>${
        arxivId ? `<button class="mini" data-verify="${esc(arxivId)}" title="核对这篇论文的数据来源">核对</button>` : ""
      }</td>
    </tr>`;
  }).join("");
  $("rowCounter").textContent = `${rows.length} 篇 · ${rows.filter((r) => r.used_in_conclusion).length} 篇进入结论`;

  const claimsById = new Map();
  (data.claims || []).forEach((c) => {
    if (!claimsById.has(c.paper_id)) claimsById.set(c.paper_id, []);
    claimsById.get(c.paper_id).push(c);
  });
  [...document.querySelectorAll("#tbody tr")].forEach((tr) => {
    tr.onclick = () => toggleRowDetail(tr, (claimsById.get(tr.dataset.paper) || []).map(toClaimView));
  });
  [...document.querySelectorAll("#tbody [data-verify]")].forEach((b) => {
    b.onclick = (e) => {
      e.stopPropagation();
      $("verifyBlock").scrollIntoView({ behavior: "smooth", block: "start" });
      startVerify(b.dataset.verify);
    };
  });

  if (state.conclusion || rows.length) {
    const usable = rows.filter((r) => r.used_in_conclusion).length;
    $("conclusion").hidden = false;
    $("conclusion").textContent = state.conclusion ||
      `${usable} 篇的结论能翻回原文；${rows.length - usable} 篇因证据不足被排除（表内保留，不静默丢弃）。`;
  }

  /* 研究判断 */
  const jd = data.judgement || {};
  const hasJudge = (jd.consensus || []).length || (jd.divergence || []).length || (jd.gaps || []).length;
  $("judgeBlock").hidden = !hasJudge;
  if (hasJudge) {
    fillList("jConsensus", jd.consensus);
    fillList("jDivergence", jd.divergence);
    fillList("jGaps", jd.gaps);
    const insp = jd.inspiration || [];
    $("inspireBlock").hidden = !insp.length;
    if (insp.length) fillList("jInspiration", insp);
    $("judgeSource").textContent = jd.source === "llm"
      ? "由模型基于对比表归纳（不得引用表外论文）"
      : "由规则从对比表统计得出";
    state.followups = jd.followups || [];
    renderFollowups();
  }

  /* 记忆库：本轮写入 + 同主题历史召回（召回只作背景，不进结论） */
  const mem = papers.map((p) => {
    const f = fields.find((x) => x.paper_id === p.paper_id) || {};
    return `<li><b>${esc(short(p.title, 26))}</b>
      <span class="meta">${p.year || "—"} · ${esc(short(f.method || "方法未报告", 18))}</span></li>`;
  });
  const recall = data.memory_recall || [];
  if (recall.length) {
    mem.push('<li class="muted">历史召回（仅作背景，不作证据）</li>');
    recall.forEach((e) => mem.push(
      `<li class="recalled"><b>${esc(short(e.title || "未命名", 24))}</b>
        <span class="meta">${e.year || "—"} · ${esc(short(e.method || "方法未报告", 16))}</span></li>`
    ));
  }
  $("memory").innerHTML = mem.length ? mem.join("") : '<li class="empty">这一轮没有可写入记忆的论文。</li>';
  $("memCount").textContent = recall.length
    ? `${fields.length} 条 · 召回 ${recall.length} 条`
    : `${fields.length} 条`;

  /* 页脚 */
  $("foot").innerHTML =
    `论文 ${m.papers_total || papers.length} 篇 · 记录 ${state.events} 步 · ` +
    `trace 已存 <span class="trace-path">data/runs/${esc(data.run_id)}.jsonl</span><br />` +
    `数据来自 arXiv 开放接口；取不到全文时依次回退到本地缓存、摘要。论文标题可点开看证据。`;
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
  return {
    text: c.text, quote: e.quote || "", level: e.level || "D", page: e.page,
    ratio: e.match_ratio, note: e.note || "", section: c.section || "",
  };
}

/* ---------- 下一步方向 ---------- */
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

/* ---------- 历史 / 回放 ---------- */
async function loadHistory() {
  try {
    const data = await (await fetch("/api/runs")).json();
    const sel = $("history");
    const keep = sel.value;
    sel.innerHTML = '<option value="">历史记录…</option>' +
      (data.runs || []).map((x) => `<option value="${x.run_id}">${x.run_id} · ${x.events} 步</option>`).join("");
    if (keep) sel.value = keep;
  } catch { /* 历史是附加功能 */ }
}

async function replayRun(runId) {
  resetUI();
  $("runBtn").disabled = true;
  $("runBtn").textContent = "回放中…";
  try {
    const tr = await (await fetch(`/api/runs/${runId}/trace`)).json();
    (tr.events || []).forEach((ev) => {
      pushEvent(ev);
      if (ev.node === "done") state.conclusion = ev.decision || "";
    });
    await loadResult(runId);
  } catch (e) {
    stopWith(`回放失败：${e.message}`);
  }
}

/* ---------- 论文核对 ---------- */
/* 判定标签与 workbuddy skill `paper-source-verifier` 一致，外加 SELF（本文自身数据）。
   "搜不到"只写"未检索到"，界面上不出现"造假/抄袭"这类词。 */
const VERDICT_LABEL = {
  VERIFIED: "已核实", MISMATCH: "数值不一致", MISATTRIBUTED: "归因错误",
  NOT_FOUND: "未检索到", UNVERIFIABLE: "无法验证", SUSPECT: "存疑待复核", SELF: "本文数据",
};

async function startVerify(prefill) {
  const arxiv = (prefill || $("verifyArxiv").value).trim();
  const text = $("verifyText").value.trim();
  if (!arxiv && !text) {
    showVerifyStatus("填一个 arXiv 编号，或粘贴论文正文。", true);
    return;
  }
  if (arxiv && text) {
    showVerifyStatus("arXiv 编号和粘贴文本只能选一个：清空其中一个再试。", true);
    return;
  }
  if (prefill) $("verifyArxiv").value = prefill;

  const btn = $("verifyBtn");
  btn.disabled = true;
  btn.textContent = "核对中…";
  $("verifySummary").hidden = true;
  $("verifyTableWrap").hidden = true;
  $("verifyActions").hidden = true;
  $("verifyHigh").hidden = true;
  showVerifyStatus("正在读取论文并建立声明清单……");

  let res;
  try {
    res = await fetch("/api/verify", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        arxiv: arxiv || null,
        text: text || null,
        mock: $("mockToggle").checked,
      }),
    });
  } catch (e) {
    return stopVerify(`无法连接后端：${e.message}`);
  }
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: res.statusText }));
    return stopVerify(`启动失败：${err.detail || res.status}`);
  }
  const data = await res.json();
  pollVerify(data.job_id, Date.now());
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
  showVerifyStatus(msg, true);
}

async function pollVerify(jobId, startedAt) {
  if (Date.now() - startedAt > 240000) {
    return stopVerify("核对超时（4 分钟）。可以先试一篇短一点的论文，或粘贴正文。");
  }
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
  if (data.status === "error") {
    return stopVerify(`核对失败：${data.error || "未知原因"}`);
  }
  const btn = $("verifyBtn");
  btn.disabled = false;
  btn.textContent = "核对";
  $("verifyStatus").hidden = true;
  renderVerify(data.report);
}

function renderVerify(rep) {
  if (!rep) return;
  const counts = rep.counts || {};
  const chips = Object.keys(VERDICT_LABEL)
    .filter((k) => counts[k])
    .map((k) => `<span class="vchip v-${k}">${VERDICT_LABEL[k]} ${counts[k]}</span>`)
    .join("");
  $("verifySummary").hidden = false;
  $("verifySummary").innerHTML =
    `<div class="vsrc">${esc(rep.source_title || "（未命名）")}${
      rep.source_url ? ` · <a href="${esc(rep.source_url)}" target="_blank" rel="noreferrer">来源页</a>` : ""
    }</div>
     <div class="vchips"><span class="vchip">共 ${rep.claims_total} 条</span>${chips}</div>`;

  $("verifyBody").innerHTML = (rep.claims || []).map((c) => {
    const ev = (c.evidence || []).filter((e) => e.url)
      .map((e) => `<a href="${esc(e.url)}" target="_blank" rel="noreferrer">${esc(e.channel || "证据")}</a>`)
      .join(" · ");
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

  const high = (rep.claims || []).filter((c) =>
    ["MISMATCH", "MISATTRIBUTED", "SUSPECT"].includes(c.verdict));
  if (high.length) {
    $("verifyHigh").hidden = false;
    $("verifyHigh").innerHTML = `<h3>需要作者处理（${high.length} 条）</h3><ul>` +
      high.map((c) => `<li><b>${esc(c.id)}</b> ${esc(VERDICT_LABEL[c.verdict])}：${esc(c.action || "请补充原始出处")}</li>`).join("") +
      "</ul>";
  }
  $("verifyActions").hidden = false;
  $("verifyReport").href = `/api/verify/${rep.id}/report.md`;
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
