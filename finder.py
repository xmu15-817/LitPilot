"""Finder — 意图分流 + 「找论文」模式。

这一层只回答一个问题：**用户想找的是哪几篇论文，为什么是这几篇**。
它和 ``executor`` 的分工是：

- find   ：多源召回（arXiv + Crossref + OpenAlex + Semantic Scholar）→ 去重合并 → 可解释重排，
  不写综述；

- review ：把 find 挑出来的论文（或主题检索的结果）送去精读、成表、核对、归纳；
- verify ：由 ``verifier`` 负责，这里只做一句规则判断。

**排序不靠"谁先返回"**：先本地 BM25 粗排，再让模型在 20 条候选里细排（`rerank.py`），
模型不可用时退回 BM25——每一步都能说出"为什么排在这里"，而不是一个黑箱分数。
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import re
import time
from contextvars import ContextVar

import perf
from datetime import date

import httpx

import config
import llm
import rerank as rerank_mod
import sources
import venues
from tools.relevance import Gate
from schema import Paper
from tools.base import ToolError
from tools.search_papers import _arxiv_query_string, _parse_atom, _query_arxiv

CROSSREF_URL = "https://api.crossref.org/works"
ARXIV_API = "https://export.arxiv.org/api/query"

# 查找结果缓存：arXiv 对共享出口的限流是按分钟计的，而演示时同一句 query 会被点
# 好几次。缓存让"再点一次"从 30 秒变成 30 毫秒，也让 429 不再毁掉整场演示。
FIND_CACHE_DIR = config.DATA_DIR / "cache" / "find"
FIND_CACHE_TTL_S = 6 * 3600
# 检索逻辑（源、排序、判重）一变，旧缓存就不再代表"现在的答案"。版本进 key，
# 免得改了代码之后还要手动删 data/cache —— 也免得演示时端出一份昨天的错误结果。
FIND_CACHE_VERSION = 8  # 核心主题筛选规则变化，旧结果不再复用

ARXIV_ID_RE = re.compile(r"(?:arxiv[:/\s]*)?\b(\d{4}\.\d{4,5})(?:v\d+)?\b", re.I)
DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s\"'<>]+)")

# 中文里"想找论文"的说法比英文散，逐条枚举比一个正则可靠；
# 顺序有意义：先认「核对」，再认「找」，最后才轮到「综述」。
_VERIFY_WORDS = ("核对", "核验", "验证一下", "查证", "对不对", "verify the numbers")
_FIND_WORDS = (
    "找", "搜", "查一下", "查查", "有没有", "哪些论文", "哪几篇", "推荐几篇",
    "find", "search", "look up", "papers about", "paper about",
)
_REVIEW_WORDS = ("综述", "梳理", "对比研究", "研究现状", "写一篇", "survey", "literature review")


def classify(text: str) -> str:
    """规则式意图判断：返回 find / review / verify。

    宁可判错也不要多花一次模型调用——判错了用户点一下标签页就换回来，
    而"每次输入都先问一次模型"在演示机上等于每秒烧钱。
    """
    t = (text or "").strip()
    if not t:
        return "review"
    low = t.lower()
    if any(w in t for w in _VERIFY_WORDS):
        return "verify"
    if any(w in t for w in _FIND_WORDS) or any(w in low for w in _FIND_WORDS):
        return "find"
    # 一整条 arXiv 编号 / DOI，多半是"把这篇给我"：找论文，而不是写综述
    if ARXIV_ID_RE.fullmatch(t.strip(" :：")) or DOI_RE.fullmatch(t.strip()):
        return "find"
    if any(w in t for w in _REVIEW_WORDS):
        return "review"
    # 带引号的题名、或明显的英文题名（Title Case），按"找这篇"处理
    if (t.startswith('"') and t.endswith('"')) or re.fullmatch(r"[A-Z][\w'’:,\- ]{20,}", t):
        return "find"
    # 中文题名：光看长度不够——「检索增强生成的切分策略对比」也很长，但那是主题。
    # 长句里再带"研究/系统/设计与实践"这类论文题名惯用语，才按"找这篇"处理。
    if sources.has_cjk(t) and len(t) >= 12 and any(
        w in t for w in ("研究", "系统", "设计与", "实践", "方法与", "框架", "实现", "初探", "应用")
    ):
        return "find"
    return "review"


def _norm_title(title: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fa5]+", "", (title or "").lower())


def _similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, _norm_title(a), _norm_title(b)).ratio()


def arxiv_id_of(text: str) -> str | None:
    m = ARXIV_ID_RE.search(text or "")
    return m.group(1) if m else None


def doi_of(text: str) -> str | None:
    m = DOI_RE.search(text or "")
    return m.group(1).rstrip(".,;)") if m else None


def _item(paper: Paper, *, source: str, score: float, why: str, doi: str = "") -> dict:
    return {
        "paper_id": paper.paper_id,
        "title": paper.title,
        "year": paper.year,
        "authors": paper.authors[:6],
        "venue": paper.venue,
        "comment": paper.comment,
        "abstract": (paper.abstract or "")[:5000],
        "url": paper.url,
        "pdf_url": paper.pdf_url,
        "doi": doi,
        "source": source,
        "sources": [source],
        "score": round(score, 3),
        "why": why,
    }


async def _arxiv_by_id(arxiv_id: str) -> list[dict]:
    params = {"id_list": arxiv_id, "max_results": "1"}
    async with httpx.AsyncClient(verify=config.HTTP_SSL_CONTEXT, timeout=config.HTTP_TIMEOUT_S) as client:
        r = await client.get(ARXIV_API, params=params)
    if r.status_code != 200:
        raise ToolError("find", f"arXiv HTTP {r.status_code}")
    papers = _parse_atom(r.text)
    if not papers:
        raise ToolError("find", f"arXiv 上没有找到 {arxiv_id}")
    return [_item(p, source="arXiv", score=1.0, why="按编号精确命中") for p in papers]


def _crossref_item(doc: dict, query: str) -> dict | None:
    title = (doc.get("title") or [""])[0].strip()
    if not title:
        return None
    doi = doc.get("DOI", "")
    issued = ((doc.get("issued") or {}).get("date-parts") or [[None]])[0]
    year = issued[0] if issued and isinstance(issued[0], int) else None
    authors = []
    for a in doc.get("author") or []:
        name = " ".join(x for x in (a.get("given"), a.get("family")) if x).strip()
        if name:
            authors.append(name)
    venue = (doc.get("container-title") or [""])[0].strip()
    sim = _similarity(title, query)
    return {
        "paper_id": doi or _norm_title(title)[:40],
        "title": title,
        "year": year,
        "authors": authors[:6],
        "venue": venue or "Crossref",
        "abstract": re.sub(r"<[^>]+>", " ", doc.get("abstract") or "")[:400],
        "url": doc.get("URL") or (f"https://doi.org/{doi}" if doi else ""),
        "pdf_url": "",
        "doi": doi,
        "source": "Crossref",
        "sources": ["Crossref"],
        "score": round(max(sim, 0.5), 3),
        "why": "Crossref 收录（题名相近）" if sim >= 0.6 else "Crossref 收录（题名不完全一致，需人工确认）",
    }


async def _crossref_by_doi(doi: str) -> list[dict]:
    """DOI 精确取：`works/{doi}` 是唯一正确的入口。

    用 `query.bibliographic=10.xxxx/yyy` 也能"返回结果"，但那是按字符串相近度匹配出来的
    别的东西——对 DOI 这种精确标识来说，那等于答非所问。
    """
    headers = {"User-Agent": "LitPilot/1.0 (paper finder; mailto:litpilot@example.com)"}
    try:
        async with httpx.AsyncClient(verify=config.HTTP_SSL_CONTEXT, timeout=config.HTTP_TIMEOUT_S, headers=headers) as client:
            r = await client.get(f"{CROSSREF_URL}/{doi}")
        if r.status_code != 200:
            return []
        doc = (r.json() or {}).get("message") or {}
    except Exception:  # noqa: BLE001 - 交给调用方决定是报错还是降级
        return []
    item = _crossref_item(doc, doc.get("title", [""])[0] if doc.get("title") else "")
    if item:
        item["why"] = "按 DOI 精确命中（Crossref）"
        item["score"] = 1.0
    return [item] if item else []


async def _crossref(query: str, limit: int) -> list[dict]:
    params = {
        "query.bibliographic": query,
        "rows": str(limit),
        "select": "DOI,title,author,issued,container-title,URL,abstract",
    }
    headers = {"User-Agent": "LitPilot/1.0 (paper finder; mailto:litpilot@example.com)"}
    try:
        async with httpx.AsyncClient(verify=config.HTTP_SSL_CONTEXT, timeout=config.HTTP_TIMEOUT_S, headers=headers) as client:
            r = await client.get(CROSSREF_URL, params=params)
        if r.status_code != 200:
            return []
        docs = ((r.json().get("message") or {}).get("items") or [])
    except Exception:  # noqa: BLE001 - Crossref 只是补充源，失败不该让整次查找归零
        return []
    out = []
    for doc in docs:
        item = _crossref_item(doc, query)
        if item:
            out.append(item)
    return out


def _dedupe_counted(items: list[dict]) -> tuple[list[dict], int]:
    kept: list[dict] = []
    merged = 0
    for item in items:
        norm = _norm_title(item["title"])
        dup = next(
            (k for k in kept
             if (item.get("doi") and (k.get("doi") or "").casefold() == item["doi"].casefold())
             or (item.get("paper_id") and k.get("paper_id") == item["paper_id"])
             or _norm_title(k["title"]) == norm or _similarity(k["title"], item["title"]) >= 0.94),
            None,
        )
        if dup is None:
            kept.append(item)
            continue
        sources.merge_extra(dup, item)
        if item.get("score", 0) > dup.get("score", 0):
            dup["score"] = item["score"]
        merged += 1
    return kept, merged


def _dedupe(items: list[dict]) -> list[dict]:
    """同一篇论文常同时出现在 arXiv 与 Crossref（会议版）。保留有 PDF 的那条，
    再把 DOI 补过去——去重不是删记录，是把两份元数据并成一条更完整的记录。"""
    return _dedupe_counted(items)[0]


_CLUSTER_STOP = {
    "the", "a", "an", "of", "for", "and", "or", "in", "on", "to", "with", "via",
    "using", "based", "from", "by", "at", "as", "is", "are", "its", "their", "this",
    "that", "these", "those", "over", "under", "between", "into", "towards", "toward",
    "we", "our", "can", "be", "do", "does", "not", "no", "more", "than", "study",
}


def _cluster(items: list[dict], threshold: float = 0.4) -> list[dict]:
    """按题名词重叠把结果粗分几组，让"这 10 条其实在谈三件事"一眼可见。

    相似度用"交集 ÷ 较短的那条"，而不是 Jaccard：长题名会把并集撑大，明明同主题
    也会因为多几个词被分到不同组。虚词先剔掉——"for / generation"这种词谁都有，
    留着会让两组不相干的工作因为一个通用词并到一起。分组是阅读导航，不是分类学。
    """
    groups: list[dict] = []
    for item in items:
        toks = {t for t in rerank_mod.tokenize(item.get("title") or "")
                if t not in _CLUSTER_STOP and len(t) > 2}
        best, best_s = None, 0.0
        for g in groups:
            center = g["center"]
            if not toks or not center:
                continue
            s = len(toks & center) / min(len(toks), len(center))
            if s > best_s:
                best, best_s = g, s
        if best is not None and best_s >= threshold:
            best["items"].append(item)
            best["tokens"] |= toks
        else:
            groups.append({"center": toks, "tokens": set(toks), "items": [item]})
    return groups


_LABEL_SKIP = {
    # 这些词几乎每篇论文题名里都有，用来当组名等于没给信息。
    "generation", "retrieval", "augmented", "model", "models", "approach", "method",
    "methods", "system", "systems", "paper", "learning", "large", "language", "based",
    "efficient", "effective", "towards", "analysis", "evaluation", "framework",
    "retrieval-augmented", "retrieval-augmented-generation", "augmented-generation",
}


def _group_label(group: dict) -> str:
    """组名取组内出现最多的实词（去掉通用词、纯数字、单字），没有就退回题名片段。"""
    counts: dict[str, int] = {}
    for it in group["items"]:
        for w in rerank_mod.tokenize(it.get("title") or ""):
            if len(w) >= 3 and not w.isdigit() and w not in _LABEL_SKIP:
                counts[w] = counts.get(w, 0) + 1
    if counts:
        return max(counts.items(), key=lambda kv: (kv[1], len(kv[0])))[0]
    return (group["items"][0].get("title") or "")[:18]


_ARXIV_GAP_S = 3.5
_ARXIV_LOCK = asyncio.Lock()
_ARXIV_LAST = 0.0


async def _arxiv_slot() -> None:
    """arXiv 明面上的限流是"每 3 秒 1 次"，实际对共享出口更严，超了直接 429。
    查找页会被反复点，所以在这里排队，而不是指望用户手慢。"""
    global _ARXIV_LAST
    async with _ARXIV_LOCK:
        import time as _t

        wait = _ARXIV_GAP_S - (_t.monotonic() - _ARXIV_LAST)
        if wait > 0:
            await asyncio.sleep(wait)
        _ARXIV_LAST = _t.monotonic()


async def _search_arxiv(query: str, limit: int) -> tuple[list[Paper], Exception | None]:
    """arXiv 偶发 429/超时。失败一次就重试一次，并把真实原因带回去——
    "没返回结果"和"被限流了"对用户是两种完全不同的处境。"""
    last: Exception | None = None
    for attempt in range(2):
        try:
            await _arxiv_slot()
            got = await _query_arxiv(query, limit)
            if not got and _arxiv_query_string(query) != query.strip():
                await _arxiv_slot()
                got = await _query_arxiv(query, limit, phrase=False)
            return got, None
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt == 0:
                await asyncio.sleep(4.0)
    return [], last


def _why(exc: Exception) -> str:
    if isinstance(exc, ToolError):
        return exc.reason
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


_TRANS_CACHE: dict[str, str] = {}
_TRANS_SYS = (
    "你是学术检索助手。把用户的检索需求（可能是中文、日文、韩文、俄文等）改写成适合 "
    "arXiv / OpenAlex / Semantic Scholar 的英文检索词：保留专有名词（模型名、方法名）原样，"
    "用空格分隔 3-8 个关键词，不要加引号、不要写句子。只输出 JSON：{\"q\": \"...\"}"
)
_LANG_NAMES = {"zh": "中文", "ja": "日文", "ko": "韩文", "ru": "俄文", "other": "非英文"}


def _language_of(text: str) -> str:
    """粗判输入语言——只用来决定"要不要先译成英文"，不做语言学意义上的识别。"""
    text = text or ""
    if any("\u3040" <= ch <= "\u30ff" for ch in text):
        return "ja"
    if any("\uac00" <= ch <= "\ud7af" for ch in text):
        return "ko"
    if any("\u0400" <= ch <= "\u04ff" for ch in text):
        return "ru"
    if sources.has_cjk(text):
        return "zh"
    if any(ord(ch) > 127 for ch in text):
        return "other"
    return "en"


async def _english_query(q: str, *, mock: bool) -> tuple[str, str]:
    """非英文 query → 英文检索词。返回 (给英文源用的 query, 给用户看的一句说明)。

    为什么值得多一次模型调用：arXiv/OpenAlex/S2 的检索是按英文词匹配的，中文（或日文、
    俄文）query 直接打过去几乎必然 0 命中——那不是"没有论文"，是"问错了语言"。译不出来
    就用原文，查找照常进行；这一步失败不该让整次查找失败。
    """
    lang = _language_of(q)
    if lang == "en" or mock or not llm.llm_ready():
        return q, ""
    key = q.lower()
    if key in _TRANS_CACHE:
        return _TRANS_CACHE[key], f"检索词按英文查（{_TRANS_CACHE[key]}）"
    try:
        data = await asyncio.wait_for(
            llm.chat_json(_TRANS_SYS, q, temperature=0.0, retries=0),
            timeout=config.FIND_LLM_TIMEOUT_S,
        )
    except asyncio.TimeoutError:
        return q, "检索词翻译超时，已按原文继续查找"
    except Exception:  # noqa: BLE001 - 翻译失败就按原文查
        return q, ""
    en = " ".join(str(data.get("q") or "").split())
    if not en or not en.isascii() or len(en) > 200:
        return q, ""
    _TRANS_CACHE[key] = en
    return en, f"检测到{_LANG_NAMES.get(lang, '非英文')}输入，检索词译成英文再查（{en}）"


def _cache_path(query: str, limit: int):
    key = hashlib.sha1(f"v{FIND_CACHE_VERSION}|{query}|{limit}".encode("utf-8")).hexdigest()
    return FIND_CACHE_DIR / f"{key}.json"


def _cache_get(query: str, limit: int) -> dict | None:
    path = _cache_path(query, limit)
    try:
        if not path.exists():
            return None
        at = path.stat().st_mtime
        if time.time() - at > FIND_CACHE_TTL_S:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        data["_at"] = at
        return data
    except Exception:  # noqa: BLE001 - 缓存坏了就当没有，不能因此让查找失败
        return None


def _cache_put(query: str, limit: int, data: dict) -> None:
    try:
        FIND_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        _cache_path(query, limit).write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )
    except OSError:
        pass


async def _llm_variants(query: str, *, mock: bool) -> list[str]:
    """让模型把主题改写成几条检索式——关键词对不上但主题相关的论文，靠这一层捞回来。"""
    if mock or not config.llm_ready():
        return []
    system = (
        "把用户的研究主题改写成 2 条英文检索式：覆盖同义词、上下位词和子领域，"
        "每条只写关键词（不要 AND/OR，不要引号）。只输出 JSON：{\"queries\": [\"...\", \"...\"]}"
    )
    try:
        data = await asyncio.wait_for(
            llm.chat_json(system, f"研究主题：{query}", temperature=0.3, retries=0),
            timeout=config.FIND_LLM_TIMEOUT_S,
        )
        out = [str(q).strip() for q in (data.get("queries") or []) if str(q).strip()]
        return out[:2]
    except Exception:  # noqa: BLE001 - 扩展是增强，失败就用原查询
        return []


async def _source_result(call, *, timeout: float | None = None, plain: bool = False):
    """把一个来源的排队/重试计入总预算；故障只影响该来源，取消照常向上传播。"""
    budget = config.FIND_SOURCE_TIMEOUT_S if timeout is None else timeout
    try:
        result = await asyncio.wait_for(call, timeout=budget)
        return (result, None) if plain else result
    except asyncio.TimeoutError:
        return [], ToolError("find", f"检索超过 {budget:g} 秒，已跳过该来源", retryable=True)
    except Exception as exc:  # noqa: BLE001 - 单个源失败仍保留其余结果
        return [], exc


async def _expanded_search(query: str, limit: int) -> tuple[list[dict], list[str]]:
    """与首轮召回并行；补充查询共享一轮预算，保留已返回的候选。"""
    if not config.llm_ready():
        return [], []
    deadline = asyncio.get_running_loop().time() + config.FIND_SOURCE_TIMEOUT_S
    try:
        variants = await perf.measured("query_expansion", asyncio.wait_for(_llm_variants(query, mock=False),
                                         timeout=config.FIND_SOURCE_TIMEOUT_S))
    except asyncio.TimeoutError:
        return [], ["模型扩展检索超时，已使用原查询的结果"]
    if not variants:
        return [], []
    remaining = max(0.001, deadline - asyncio.get_running_loop().time())
    results = await asyncio.gather(*(
        _reported_source(name, search(v, max(5, limit // 3)), timeout=remaining, phase="expanded")
        for v in variants
        for name, search in (("OpenAlex", sources.openalex_search), ("Europe PMC", sources.europepmc_search))
    ))
    extras = [item for items, _ in results for item in items]
    notes = []
    if extras:
        notes.append(f"模型把主题改写成 {len(variants)} 条检索式（{'；'.join(variants)}），"
                     f"额外补了 {len(extras)} 条候选")
    if any(err is not None for _, err in results):
        notes.append("部分扩展检索未完成，已保留返回的候选")
    return extras, notes


_PROGRESS = ContextVar("find_progress", default=None)
_FOCUS = ContextVar("find_focus", default=None)


def _publish(event):
    callback = _PROGRESS.get()
    if callback:
        callback(event)


async def _reported_source(source, call, *, timeout=None, plain=False, phase="primary"):
    rows, err = await perf.measured("database", _source_result(call, timeout=timeout, plain=plain),
                                    source=source, phase=phase)
    items = [_item(p, source="arXiv", score=0.9, why="arXiv 相关度") for p in rows] if source == "arXiv" and rows and isinstance(rows[0], Paper) else rows
    gate = _FOCUS.get()
    if gate:
        items = [item for item in items if not gate.reason(item["title"], item.get("abstract", ""))]
    _publish({"type": "source", "source": source, "phase": phase, "items": items,
              "error": _why(err) if err else ""})
    return rows, err


async def find(query: str, *, limit: int = 10, mock: bool = False, on_event=None) -> dict:
    token = _PROGRESS.set(on_event)
    focus_token = _FOCUS.set(None)
    try:
        with perf.scope(lambda row: _publish({"type": "timing", **row})) as timings:
            result = await _find(query, limit=limit, mock=mock)
            return {**result, "timings": list(timings.records)}
    finally:
        _PROGRESS.reset(token)
        _FOCUS.reset(focus_token)


async def _find(query: str, *, limit: int = 10, mock: bool = False) -> dict:
    q = (query or "").strip()
    if len(q) < 2:
        raise ToolError("find", "查询太短（至少 2 个字符）", retryable=False)
    if len(q) > 300:
        raise ToolError("find", "查询过长（>300 字）；请只给题名、关键词或编号", retryable=False)

    intent = classify(q)
    notes: list[str] = []

    if mock:
        import mockdata

        papers = mockdata.search(q, min(limit, 5))
        items = [_item(p, source="mock", score=1.0, why="离线语料命中（演示用，不是真实检索）")
                 for p in papers]
        return {"intent": intent, "query": q, "items": items, "notes": ["离线语料模式：结果来自演示语料，不代表真实检索能力"]}

    cached = _cache_get(q, limit)
    if cached is not None:
        age_min = max(1, int((time.time() - cached["_at"]) / 60))
        out = {k: v for k, v in cached.items() if not k.startswith("_")}
        out["notes"] = list(out.get("notes") or []) + [f"这是 {age_min} 分钟前的查找结果（同一句查询在 6 小时内不再重复打 arXiv）"]
        return out

    aid = arxiv_id_of(q) if len(q) <= 80 else None
    doi = doi_of(q)
    # 中文 query 直接打英文源几乎必然 0 命中：先译一次，中文源（DOAJ/Crossref）仍用原文。
    en_q, trans_note = (q, "") if aid or doi else await perf.measured("translation", _english_query(q, mock=mock))
    if trans_note:
        notes.append(trans_note)
    if not aid and not doi:
        _FOCUS.set(Gate([en_q], q))
    try:
        if aid:
            items, err = await _reported_source("arXiv", _arxiv_by_id(aid), plain=True)
            if err is not None:
                raise ToolError("find", f"arXiv：{_why(err)}", retryable=True)
        elif doi:
            items, err = await _reported_source("Crossref", _crossref_by_doi(doi), plain=True)
            if err is not None:
                raise ToolError("find", f"Crossref：{_why(err)}", retryable=True)
            if not items:
                raise ToolError("find", f"Crossref 上查不到 DOI {doi}")
        else:
            (arxiv_papers, arxiv_err), (cross, cross_err), (oa, oa_err), (s2, s2_err), (doaj, doaj_err), \
                (pmc, pmc_err), (pdb, pdb_err), (extras, extra_notes) = await asyncio.gather(
                _reported_source("arXiv", _search_arxiv(en_q, limit)),
                _reported_source("Crossref", _crossref(q, max(3, limit // 2)), plain=True),
                _reported_source("OpenAlex", sources.openalex_search(en_q, limit)),
                _reported_source("Semantic Scholar", sources.s2_search(en_q, max(3, limit // 2))),
                _reported_source("DOAJ", sources.doaj_search(q, max(3, limit // 2))),
                _reported_source("Europe PMC", sources.europepmc_search(en_q, max(3, limit // 2))),
                _reported_source("PubMed", sources.pubmed_search(en_q, max(3, limit // 2))),
                _expanded_search(q, limit),
            )
            notes.extend(extra_notes)
            if arxiv_err is not None and not (cross or oa or s2 or doaj or pmc or pdb or extras):
                raise ToolError("find", f"arXiv：{_why(arxiv_err)}；其余来源这次也没有结果")
            # 每个源失败都单独说清楚：用户看到的是"少了一个源"，而不是"这个主题没有论文"
            for name, err in (("arXiv", arxiv_err), ("Crossref", cross_err), ("OpenAlex", oa_err),
                              ("Semantic Scholar", s2_err), ("DOAJ", doaj_err),
                              ("Europe PMC", pmc_err), ("PubMed", pdb_err)):
                if err is not None:
                    notes.append(f"{name} 这次没返回结果（{_why(err)}）")
            # 检索层反思：某个源一条都没回，而别的源有五六条时，多半是这个词对它
            # 太窄（各源的索引和分词不一样），不是"这个主题没有论文"。放宽一次再查。
            counts = {"arXiv": len(arxiv_papers), "OpenAlex": len(oa), "Semantic Scholar": len(s2)}
            errs = {"arXiv": arxiv_err, "OpenAlex": oa_err, "Semantic Scholar": s2_err}
            others = len(cross) + len(doaj) + sum(counts.values())
            # 只对"没报错但一条没回"的源放宽重试：429/超时的源是"被挡在门外"，
            # 换更宽的词也一样进不去，多打一次只是多等几秒。
            weak = [name for name, n in counts.items() if n == 0 and errs[name] is None]
            words = en_q.split()
            if weak and others >= 5 and len(words) >= 4:
                broad = " ".join(words[:3])
                notes.append(
                    f"{'、'.join(weak)} 一条都没回（其余来源有 {others} 条），"
                    f"改用更宽的检索词「{broad}」重试了一次"
                )
                searches = {"arXiv": _search_arxiv, "OpenAlex": sources.openalex_search,
                            "Semantic Scholar": sources.s2_search}
                retried = await asyncio.gather(*(
                    _reported_source(name, searches[name](broad, max(3, limit // 2)),
                                     timeout=config.FIND_EXTRA_TIMEOUT_S, phase="broad")
                    for name in weak
                ))
                for name, (more, err) in zip(weak, retried):
                    if err is not None:
                        notes.append(f"{name} 放宽检索未完成（{_why(err)}）")
                    if not more:
                        continue
                    if name == "arXiv":
                        arxiv_papers = more
                    elif name == "OpenAlex":
                        oa = more
                    else:
                        s2 = more

            title_like = len(q) > 25 and not trans_note
            items = [
                _item(
                    p,
                    source="arXiv",
                    score=_similarity(p.title, en_q) if title_like else round(0.9 - rank * 0.01, 3),
                    why="题名与你的描述相近" if title_like else "arXiv 相关度",
                )
                for rank, p in enumerate(arxiv_papers)
            ]
            # Crossref 的返回顺序本身就是它的相关度序；这里按序降分保留该顺序，
            # 而不是用题名相似度重排——关键词查询和题名天然不像。
            for rank, item in enumerate(cross):
                item["score"] = round(max(0.05, 0.75 - rank * 0.04), 3)
                item["why"] += f"（Crossref 第 {rank + 1} 位）"
            # DOAJ 是中文 OA 期刊唯一的合法入口，但它没有"相关度"字段，只能按返回序降分。
            for rank, item in enumerate(doaj):
                item["score"] = round(max(0.05, 0.72 - rank * 0.04), 3)
            items += cross + oa + s2 + doaj + pmc + pdb + extras
    except ToolError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ToolError("find", f"{type(exc).__name__}: {exc}") from exc

    if not aid and not doi:
        gate = _FOCUS.get()
        relevant = [item for item in items if not gate.reason(item["title"], item.get("abstract", ""))]
        if len(relevant) < len(items):
            notes.append(f"核心主题约束筛除了 {len(items) - len(relevant)} 条偏题候选")
        items = relevant
    if not items:
        raise ToolError("find", "没有找到满足核心主题的论文；可细化研究对象，或直接给题名、arXiv 编号/DOI", retryable=True)

    items, merged = _dedupe_counted(items)
    if merged:
        notes.append(
            f"去重：合并了 {merged} 条重复条目（同一篇的预印本/会议版并成一条，DOI 与 PDF 互补）"
        )
    # venue 归一放在排序之前：卡片上那行 `NeurIPS 2021 · CCF-A` 是用户判断"值不值得读"
    # 的第一眼信息，四个源的三种写法必须收敛成同一种。
    for it in items:
        venues.annotate(it)
    # 按编号/DOI 精确取到的论文只有 arXiv/Crossref 的字段，没有引用数与 OpenAlex id，
    # 卡片上就展不开引文网络。用题名回查一次 OpenAlex 把这两样补上——只对"单篇"补，
    # 免得每次关键词查找都多打一次接口。
    if (aid or doi) and len(items) <= 3 and not any(i.get("openalex_id") for i in items):
        lead = items[0]
        try:
            found, _ = await _source_result(
                sources.openalex_search(lead["title"], 1), timeout=config.FIND_EXTRA_TIMEOUT_S,
            )
        except Exception:  # noqa: BLE001 - 补字段失败不影响查找本身
            found = []
        if found and _similarity(found[0]["title"], lead["title"]) >= 0.9:
            sources.merge_extra(lead, found[0])
    rerank_method = "bm25"
    rerank_note = ""
    # 题名几乎逐字命中时不需要重排：相似度 1.0 和 0.98 谁在前，本来就是噪声。
    # 中文 query 已译成英文，所以拿 en_q 比——拿原文比必然是 0。
    exact_title = bool(items) and _similarity(items[0]["title"], en_q) >= 0.9
    if exact_title:
        items.sort(key=lambda i: (-i["score"], i.get("year") or 0))
    else:
        items, rerank_method, rerank_note = await perf.measured("rerank", rerank_mod.rerank(
            en_q, items, mock=mock, top=limit,
        ))
    if rerank_note:
        notes.append(rerank_note)
    items = items[:limit]

    # 聚类只写进 notes，不改顺序：按主题分组能让人看清"这 10 条在谈三件事"，
    # 但重排才是"先读哪篇"的答案，两件事不能互相顶替。
    groups = _cluster(items)
    if len(groups) >= 2 and len(items) >= 4:
        parts = "、".join(f"{_group_label(g)} {len(g['items'])} 条" for g in groups)
        notes.append(f"聚类：这 {len(items)} 条按题名归成 {len(groups)} 组（{parts}）")

    if not any(i["pdf_url"] for i in items):
        notes.append("这批结果里没有可直接取全文的链接：写综述时这些论文会退化为只读摘要")
    out = {"intent": intent, "query": q, "items": items, "notes": notes,
           "rerank": rerank_method}
    # 只缓存"有结果"的查找：把"没找到"也缓存起来，会让一次临时故障在 6 小时内一直
    # 显示成"这个主题没有论文"——那是错误结论，不是快。
    _cache_put(q, limit, out)
    return out


def suggest(query: str) -> dict:
    """给前端的一句提示：输入看起来像"一篇具体论文"时，建议切到找论文模式。"""
    q = (query or "").strip()
    aid = arxiv_id_of(q)
    doi = doi_of(q)
    intent = classify(q)
    hint = ""
    if aid:
        hint = f"看起来是一篇 arXiv 论文（{aid}）——要切到「找论文」直接把这篇调出来吗？"
    elif doi:
        hint = "看起来是一个 DOI——要切到「找论文」按 DOI 精确查找吗？"
    elif intent == "find":
        hint = "看起来你想找具体的论文，而不是写综述——要切到「找论文」吗？"
    elif len(q) > 40 and not any(w in q for w in _REVIEW_WORDS):
        hint = "题名很长，如果你要找的是某一篇特定论文，切到「找论文」命中率更高。"
    return {"intent": intent, "arxiv_id": aid, "doi": doi, "hint": hint}
