"""Tool 1/6 — search_papers.

Real path: arXiv Atom API (no key, no rate-limit headache), Semantic Scholar as a
keyword-enrichment fallback. Every successful response is cached by query, so a
network failure degrades to cache instead of killing the run.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path

import httpx

import config
import perf
import llm
import mockdata
from schema import Paper, PaperStatus
from tools.base import ToolError
from tools.relevance import Gate, conjunctive_query
from tools.paper_profile import classify_paper
import rerank as ranker

ATOM = "{http://www.w3.org/2005/Atom}"
ARXIV_NS = "{http://arxiv.org/schemas/atom}"
ARXIV_URL = "https://export.arxiv.org/api/query"

# arXiv 偶发 5xx/超时，而 httpcore 的 ConnectError/ReadError 常常 str() 为空 ——
# 失败原因会显示成空白。所以：失败重试一次，错误信息至少带异常类型。
ARXIV_ATTEMPTS = 2


async def _resilient_source(call):
    """Retry transient provider failures once within the caller's total budget."""
    budget = config.SEARCH_TIMEOUT_S
    for attempt in range(2):
        try:
            result = await asyncio.wait_for(call(), timeout=budget * 0.45)
            if result[0] or result[1] is None:
                return result
            error = result[1]
        except (httpx.TransportError, asyncio.TimeoutError) as exc:
            error = exc
        transient = isinstance(error, (httpx.TransportError, asyncio.TimeoutError)) or bool(
            re.search(r"HTTP (502|503|504)\b", str(error)))
        if not transient or attempt:
            return [], error
        await asyncio.sleep(min(0.3, budget * 0.05))


async def _crossref_fallback(query, limit):
    # Share the existing Crossref metadata conversion with the paper finder.
    from finder import CROSSREF_URL, _crossref_item
    async with httpx.AsyncClient(verify=config.HTTP_SSL_CONTEXT, timeout=config.HTTP_TIMEOUT_S) as client:
        response = await client.get(CROSSREF_URL, params={"query.bibliographic": query, "rows": min(limit, 50)},
                                    headers={"User-Agent": "LitPilot/1.0 (literature search)"})
    if response.status_code != 200:
        return [], RuntimeError(f"Crossref HTTP {response.status_code}")
    docs = (response.json().get("message") or {}).get("items") or []
    return [item for doc in docs if (item := _crossref_item(doc, query))], None

# bump when the query construction or ranking changes: cached results produced by
# the old rules must not be served as if they came from the new ones
CACHE_VERSION = 4


def _why(exc: Exception) -> str:
    """失败原因要能读：优先 ToolError.reason，其次异常文本，最后退回类型名。"""
    if isinstance(exc, ToolError):
        return exc.reason
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _cache_path(query: str, fetch_limit: int | None = None,
                recent_years: int | None = None) -> Path:
    # the year window is part of the key: changing it must change results,
    # otherwise the setting silently keeps serving papers outside the new window
    years = config.RECENT_YEARS if recent_years is None else recent_years
    key = hashlib.sha1(
        f"v{CACHE_VERSION}|{query}|{fetch_limit or config.PAPER_LIMIT}|{years}".encode()
    ).hexdigest()[:16]
    return config.SEARCH_DIR / f"{key}.json"


def _parse_atom(xml_text: str) -> list[Paper]:
    root = ET.fromstring(xml_text)
    out: list[Paper] = []
    for entry in root.findall(f"{ATOM}entry"):
        raw_id = (entry.findtext(f"{ATOM}id") or "").strip()
        m = re.search(r"abs/([0-9]+\.[0-9]+)", raw_id)
        if not m:
            continue
        arxiv_id = m.group(1)
        published = entry.findtext(f"{ATOM}published") or ""
        year = int(published[:4]) if published[:4].isdigit() else None
        title = re.sub(r"\s+", " ", entry.findtext(f"{ATOM}title") or "").strip()
        abstract = re.sub(r"\s+", " ", entry.findtext(f"{ATOM}summary") or "").strip()
        authors = [
            (a.findtext(f"{ATOM}name") or "").strip()
            for a in entry.findall(f"{ATOM}author")
        ]
        pdf_url = ""
        for link in entry.findall(f"{ATOM}link"):
            if link.get("title") == "pdf" or link.get("type") == "application/pdf":
                pdf_url = link.get("href", "")
        # journal_ref 与 comment 是 arXiv 自己的"发表信息"字段：
        # `journal_ref: NeurIPS 2023` / `comment: Accepted at ICML 2024 (oral)`。
        # 它们比 venue 字符串更适合判断"发在哪"，所以单独带出来，不塞进 venue。
        journal_ref = re.sub(r"\s+", " ", entry.findtext(f"{ARXIV_NS}journal_ref") or "").strip()
        comment = re.sub(r"\s+", " ", entry.findtext(f"{ARXIV_NS}comment") or "").strip()
        out.append(
            Paper(
                paper_id=arxiv_id,
                title=title,
                year=year,
                venue=journal_ref or "arXiv",
                comment=comment,
                authors=[a for a in authors if a],
                abstract=abstract,
                url=f"https://arxiv.org/abs/{arxiv_id}",
                pdf_url=pdf_url or f"https://arxiv.org/pdf/{arxiv_id}.pdf",
                status=PaperStatus.PENDING,
            )
        )
    return out


def _arxiv_query_string(query: str) -> str:
    """Wrap a multi-word query in quotes so arXiv matches the phrase, not the bag of words.

    Unquoted ``all:retrieval augmented generation`` returns AR-RAG (image generation),
    wearable fact-checking and other papers that merely contain "retrieval" or
    "augmentation"; the quoted phrase returns actual RAG papers.  Queries that are
    already quoted or use a field prefix (``ti:``, ``abs:``, ``cat:``) are left alone.
    """
    q = query.strip()
    if not q or q.startswith('"') or ":" in q:
        return q
    return f'"{q}"' if len(q.split()) >= 2 else q


async def _query_arxiv(query: str, limit: int, *, phrase: bool = True) -> list[Paper]:
    structured = bool(re.search(r'\b(?:AND|OR|NOT)\b|[()]|[A-Za-z_]+:', query))
    params = {
        "search_query": f"all:{_arxiv_query_string(query)}" if phrase and not structured else conjunctive_query(query),
        "start": 0,
        "max_results": str(limit),
        "sortBy": "relevance",
        "sortOrder": "descending",
    }
    async with httpx.AsyncClient(verify=config.HTTP_SSL_CONTEXT, timeout=config.HTTP_TIMEOUT_S) as client:
        r = await client.get(ARXIV_URL, params=params)
    if r.status_code != 200:
        raise ToolError("search_papers", f"arXiv HTTP {r.status_code}")
    return _parse_atom(r.text)


async def _arxiv_by_ids(ids: list[str]) -> list[Paper]:
    """按编号取元数据。联网检索常常只给一个 arXiv 链接，编号就在这里被"捞"回来。"""
    if not ids:
        return []
    params = {"id_list": ",".join(ids), "max_results": str(len(ids))}
    async with httpx.AsyncClient(verify=config.HTTP_SSL_CONTEXT, timeout=config.HTTP_TIMEOUT_S) as client:
        r = await client.get(ARXIV_URL, params=params)
    if r.status_code != 200:
        raise ToolError("search_papers", f"arXiv id_list HTTP {r.status_code}")
    return _parse_atom(r.text)


_ARXIV_ID_RE = re.compile(r"\b(\d{4}\.\d{4,5})(?:v\d+)?\b")

# 这些词单独出现说明不了任何问题（"synthesis"/"learning" 之类的通用词），
# 相关性只看其余的"有信息量"的词。
_GENERIC = {
    "synthesis", "learning", "model", "models", "method", "methods", "based", "using",
    "via", "new", "deep", "neural", "network", "networks", "analysis", "study", "studies",
    "approach", "system", "systems", "data", "results", "survey", "review", "benchmark",
    "evaluation", "generation", "efficient", "towards", "toward", "large", "language",
    "languages", "training", "framework", "performance", "application", "applications",
}


def _distinctive_tokens(queries: list[str]) -> list[str]:
    """从检索词里挑出真正能区分主题的词（去掉通用学术词与短词）。"""
    out: list[str] = []
    for q in queries:
        for tok in re.findall(r"[A-Za-z][A-Za-z0-9\-]{3,}", q):
            low = tok.lower()
            if low in _GENERIC or low in out:
                continue
            out.append(low)
    return out[:12]


def _ids_from_web(hits: list[dict]) -> list[str]:
    """从网页结果里捞 arXiv 编号（URL / 标题 / 摘要里都可能出现）。"""
    found: list[str] = []
    for h in hits:
        blob = " ".join(str(h.get(k) or "") for k in ("url", "title", "snippet"))
        for m in _ARXIV_ID_RE.finditer(blob):
            if m.group(1) not in found:
                found.append(m.group(1))
    return found[:8]


async def _web_discovered(queries: list[str], limit: int) -> tuple[list[Paper], str]:
    """让模型联网搜一轮，把搜到的 arXiv 编号换成真实论文元数据。

    为什么不直接把网页当论文：后续 fetch_pdf 要的是 PDF，博客页面喂进去只会多一次失败。
    所以联网检索在这里的角色是"补充候选编号"，最终仍然从 arXiv 拿权威元数据。
    """
    if not config.llm_ready():
        return [], ""
    hits = await llm.web_search(" ".join(queries)[:200], limit=6)
    ids = _ids_from_web(hits)
    if not ids:
        return [], f"联网检索给了 {len(hits)} 条网页，但里面没有可直接取用的 arXiv 编号"
    papers = await _arxiv_by_ids(ids)
    note = f"联网检索补到 {len(papers)} 篇候选（来自 {len(hits)} 条网页）"
    return papers[:limit], note


_PAPER_KEYS = {"paper_id", "title", "year", "authors", "venue", "abstract", "url", "pdf_url", "doi"}


def _as_paper(item: dict) -> Paper | None:
    """把 OpenAlex / DOAJ 那种"字典条目"转成 Paper，字段不认识就丢掉。"""
    if not isinstance(item, dict):
        return None
    data = {k: item[k] for k in _PAPER_KEYS if k in item and item[k] not in (None, "", [])}
    if not str(data.get("title") or "").strip():
        return None
    data.setdefault("paper_id", re.sub(r"\W+", "-", str(data["title"]).lower())[:40])
    try:
        return Paper(**data)
    except Exception:  # noqa: BLE001 - 单条脏数据不该拖垮整次检索
        return None


def _keep_relevant(papers: list[Paper], queries: list[str]) -> tuple[list[Paper], list[Paper]]:
    """按"有信息量的查询词"过滤候选：arXiv 会把查不到的罕见词丢掉，只剩通用词匹配。

    返回 (保留, 剔除)。查询里没有可用词时不做过滤（不要凭空拦掉搜索）。
    """
    gate = Gate(queries)
    kept, dropped = [], []
    for paper in papers:
        reason = gate.reason(paper.title, paper.abstract)
        paper.relevance_note = reason or "题名/摘要满足核心主题约束"
        (dropped if reason else kept).append(paper)
    return kept, dropped



async def search_papers(
    queries: list[str],
    *,
    limit: int | None = None,
    mock: bool = False,
    topic: str = "",
    mode: str = "overview",
    recent_years: int | None = None,
    include_foundations: bool = False,
    anchor_queries: list[str] | None = None,
) -> tuple[list[Paper], str]:
    """Returns (papers, source) where source is arxiv | cache | mock."""
    from tools.query_syntax import normalize_query
    try:
        queries = [normalize_query(q) for q in queries]
    except ValueError as exc:
        raise ToolError("search_papers", str(exc), retryable=False, code="invalid_query") from exc
    # limit=None → 用配置的默认值；正整数 → 上限；0 → 不设上限（下游已按 50 兜底）
    limit = config.PAPER_LIMIT if limit is None else max(0, limit)
    per_query = min(50, max(15, (limit or 10) * 3))          # 不限篇数时，每条查询仍要一个合理的抓取量
    take = limit or 50

    # 年份窗：None=配置默认，0=不过滤，N=近 N 年。缓存 key 和过滤都用它。
    years_for_cache = config.RECENT_YEARS if recent_years is None else max(0, recent_years)

    if mock:
        return mockdata.search(" ".join(queries), limit), "mock"

    collected: dict[str, Paper] = {}
    errors: list[str] = []
    cache_hit = False

    async def _fetch_one(q: str) -> list[Paper]:
        """单条查询：失败重试一次。arXiv 偶发 5xx/超时，重试比让整轮归零划算。"""
        last: Exception | None = None
        for attempt in range(ARXIV_ATTEMPTS):
            try:
                got = await _query_arxiv(q, per_query)
                if not got and _arxiv_query_string(q) != q.strip():
                    # Widen aliases while retaining conjunctions between core concepts.
                    got = await _query_arxiv(q, per_query, phrase=False)
                return got
            except Exception as exc:  # noqa: BLE001
                last = exc
                if re.search(r"HTTP (400|401|403|404|429)\b", _why(exc)):
                    raise
                if attempt + 1 < ARXIV_ATTEMPTS:
                    await asyncio.sleep(2.0 * (attempt + 1))
        assert last is not None
        raise last

    pending: list[tuple[str, Path]] = []
    for q in queries:
        cache_file = _cache_path(q, per_query, years_for_cache)
        if cache_file.exists():
            try:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                for p in cached:
                    paper = Paper(**p)
                    paper.fetched_from_cache = True
                    collected.setdefault(paper.paper_id, paper)
                cache_hit = True
                continue
            except Exception:
                pass
        pending.append((q, cache_file))

    # 检索词在进入工具前已确定：arXiv、多源和模型联网补漏可以同时启动。
    # 每条任务的预算覆盖内部重试及多次请求，避免串行叠加 HTTP/LLM 超时。
    import sources as _sources

    async def _bounded(call):
        try:
            return await asyncio.wait_for(call, timeout=config.SEARCH_TIMEOUT_S)
        except asyncio.TimeoutError:
            return ToolError("search_papers", f"检索超过 {config.SEARCH_TIMEOUT_S:g} 秒，已跳过")
        except Exception as exc:  # noqa: BLE001 - 单个来源故障不影响其余候选
            return exc

    # Repeating three variants in one provider query diluted the core object.
    query = queries[0] if queries else topic
    pmc_query = re.sub(r"\ball:", "", conjunctive_query(query)) or query
    calls = [_fetch_one(q) for q, _ in pending]
    calls.extend([
        _resilient_source(lambda: _sources.openalex_search(query, per_query)),
        _resilient_source(lambda: _sources.europepmc_search(pmc_query, per_query)),
    ])
    use_web = config.llm_ready()
    if use_web:
        calls.append(_web_discovered(queries, per_query))
    labels = [f"arXiv: {q}" for q, _ in pending] + ["OpenAlex", "Europe PMC"]
    if use_web:
        labels.append("模型联网补搜")
    results = await asyncio.gather(*(
        perf.measured("web_search" if label == "模型联网补搜" else "database",
                      _bounded(call), source=label)
        for label, call in zip(labels, calls)
    ))

    for (q, cache_file), res in zip(pending, results[:len(pending)]):
        if isinstance(res, Exception):
            errors.append(f"arXiv {q}: {_why(res)}")
            continue
        if res:
            try:
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                cache_file.write_text(
                    json.dumps([p.model_dump(mode="json") for p in res],
                               ensure_ascii=False, indent=1), encoding="utf-8",
                )
            except OSError as exc:
                errors.append(f"检索缓存写入失败：{_why(exc)}")
        for p in res:
            collected.setdefault(p.paper_id, p)

    added = 0
    for name, res in zip(("OpenAlex", "EuropePMC"), results[len(pending):len(pending) + 2]):
        if isinstance(res, Exception):
            errors.append(f"{name}: {_why(res)}")
            continue
        items, err = res
        if err is not None:
            errors.append(f"{name}: {_why(err)}")
        for item in items:
            paper = _as_paper(item)
            if paper:
                collected.setdefault(paper.paper_id, paper)
                added += 1
    extra_note = f"多源补了 {added} 篇候选" if added else ""

    web_note = ""
    web_added = 0
    if use_web:
        res = results[-1]
        if isinstance(res, Exception):
            web_note = f"联网检索没用上（{_why(res)}）"
        else:
            extra, web_note = res
            for p in extra:
                if p.paper_id not in collected:
                    collected[p.paper_id] = p
                    web_added += 1

    fallback_used = False
    if not collected and errors:
        fallback = await perf.measured("database", _bounded(_resilient_source(
            lambda: _crossref_fallback(query, per_query))), source="Crossref 备用检索")
        if isinstance(fallback, Exception):
            errors.append(f"Crossref: {_why(fallback)}")
        else:
            items, error = fallback
            if error:
                errors.append(f"Crossref: {_why(error)}")
            for item in items:
                paper = _as_paper(item)
                if paper:
                    collected.setdefault(paper.paper_id, paper)
                    fallback_used = True
            if items:
                extra_note = "Crossref 备用来源补了候选"

    if not collected:
        raise ToolError("search_papers", "; ".join(errors) or "no results", retryable=True,
                        code="network" if errors else "no_results", details={"source_errors": errors})

    years = years_for_cache
    min_year = 0 if years == 0 else date.today().year - years
    fresh = [p for p in collected.values() if include_foundations or p.year is None or p.year >= min_year]
    # No fallback to the unfiltered set: "近五年" is a promise the run makes in its
    # own trace, and quietly widening it to keep the table full breaks that promise.
    if not fresh:
        raise ToolError(
            "search_papers",
            f"近 {years} 年（{min_year} 起）没有检索到论文；不退回更早的文献" if years else "没有检索到论文；不退回更早的文献",
            retryable=True,
            code="year_window", details={"candidates": len(collected), "recent_years": years},
        )

    # 相关性闸：arXiv 在"罕见词查不到"时会**丢掉那个词**，只用剩下的通用词去匹配。
    # 例如 delgocitinib synthesis 会退化成 synthesis，返回一堆图像/语音合成论文。
    # 每篇候选先满足核心研究对象/主题组合，再统一排序后进入精读。
    anchors = []
    for q in anchor_queries or []:
        try:
            anchors.append(normalize_query(q))
        except ValueError:
            continue
    gate = Gate(anchors or queries, topic)
    kept, dropped = [], []
    for paper in fresh:
        reason = gate.reason(paper.title, paper.abstract)
        paper.relevance_note = reason or "题名/摘要满足核心主题约束"
        (dropped if reason else kept).append(paper)
    recorder = perf.current()
    screening = {"candidates": len(fresh), "kept": len(kept), "mode": mode,
                 "excluded": [{"paper_id": p.paper_id, "title": p.title, "reason": p.relevance_note} for p in dropped]}
    if dropped and not kept:
        if recorder:
            recorder.record("screening", 0, "error", source="相关性筛选", **screening, selected=0, source_errors=errors)
        names = "、".join(x.title[:36] for x in dropped[:3])
        raise ToolError(
            "search_papers",
            f"检索到 {len(dropped)} 篇候选，但题名/摘要未满足当前核心主题约束（如《{names}》），已全部筛除。"
            "请核对核心研究对象与同义词，扩大数据库或引文检索，也可上传已确认相关的论文；不使用偏题材料补足篇数。",
            retryable=True, code="filtered_out", details=screening,
        )
    fresh = kept

    unique, seen = [], set()
    for paper in fresh:
        key = re.sub(r"\W+", "", paper.title.casefold())
        if key in seen:
            continue
        seen.add(key)
        unique.append(classify_paper(paper))
    order = ranker.bm25_order(" ".join(queries), [p.model_dump() for p in unique])
    ranked = [unique[i] for i, _ in order]
    for i, score in order:
        unique[i].search_score = round(score, 4)
    if mode == "empirical":
        priority = {"empirical": 0, "dataset": 0, "unknown": 1, "survey": 2, "theory": 2}
        ranked.sort(key=lambda p: priority[p.paper_type])
    if include_foundations:
        older = [p for p in ranked if p.year and p.year < min_year]
        recent = [p for p in ranked if not p.year or p.year >= min_year]
        foundations = older[:min(2, max(1, take // 3))]
        papers = recent[:take - len(foundations)] + foundations
        for p in foundations:
            p.relevance_note += "；较早的基础候选，是否具有经典地位须人工确认"
    else:
        papers = ranked[:take]
    if recorder:
        recorder.record("screening", 0, "ok", source="相关性筛选", **screening,
                        selected=len(papers), requested=take, source_errors=errors,
                        coverage_note=f"符合当前约束的论文不足 {take} 篇，保留 {len(papers)} 篇，不用偏题材料补足" if len(papers) < take else "")
    source = "cache" if papers and all(p.fetched_from_cache for p in papers) else "Crossref" if fallback_used else "arxiv"
    if extra_note and "补了" in extra_note:
        source = f"{source}+多源"
    if web_added:
        source = f"{source}+web（联网补 {web_added} 篇）"
    notes = errors + ([web_note] if web_note else [])
    notes.append(f"候选 {len(fresh) + len(dropped)} 篇，核心主题筛除 {len(dropped)} 篇，统一排序后选入 {len(papers)} 篇")
    if len(papers) < take:
        notes.append(f"符合当前约束的论文不足 {take} 篇，保留 {len(papers)} 篇，不用偏题材料补足；来源失败时覆盖可能不完整")
    if notes:
        source += "；" + "；".join(notes)
    return papers, source
