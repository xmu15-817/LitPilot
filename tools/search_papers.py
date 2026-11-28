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
import llm
import mockdata
from schema import Paper, PaperStatus
from tools.base import ToolError

ATOM = "{http://www.w3.org/2005/Atom}"
ARXIV_NS = "{http://arxiv.org/schemas/atom}"
ARXIV_URL = "https://export.arxiv.org/api/query"

# arXiv 偶发 5xx/超时，而 httpcore 的 ConnectError/ReadError 常常 str() 为空 ——
# 失败原因会显示成空白。所以：失败重试一次，错误信息至少带异常类型。
ARXIV_ATTEMPTS = 2

# bump when the query construction or ranking changes: cached results produced by
# the old rules must not be served as if they came from the new ones
CACHE_VERSION = 2


def _why(exc: Exception) -> str:
    """失败原因要能读：优先 ToolError.reason，其次异常文本，最后退回类型名。"""
    if isinstance(exc, ToolError):
        return exc.reason
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _cache_path(query: str) -> Path:
    # the year window is part of the key: changing RECENT_YEARS must change results,
    # otherwise the setting silently keeps serving papers outside the new window
    key = hashlib.sha1(
        f"v{CACHE_VERSION}|{query}|{config.PAPER_LIMIT}|{config.RECENT_YEARS}".encode()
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
    params = {
        "search_query": f"all:{_arxiv_query_string(query) if phrase else query.strip()}",
        "start": 0,
        "max_results": str(limit),
        "sortBy": "relevance",
        "sortOrder": "descending",
    }
    async with httpx.AsyncClient(timeout=config.HTTP_TIMEOUT_S) as client:
        r = await client.get(ARXIV_URL, params=params)
    if r.status_code != 200:
        raise ToolError("search_papers", f"arXiv HTTP {r.status_code}")
    return _parse_atom(r.text)


async def _arxiv_by_ids(ids: list[str]) -> list[Paper]:
    """按编号取元数据。联网检索常常只给一个 arXiv 链接，编号就在这里被"捞"回来。"""
    if not ids:
        return []
    params = {"id_list": ",".join(ids), "max_results": str(len(ids))}
    async with httpx.AsyncClient(timeout=config.HTTP_TIMEOUT_S) as client:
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
    tokens = _distinctive_tokens(queries)
    if not tokens:
        return papers, []
    kept, dropped = [], []
    for p in papers:
        blob = f"{p.title} {p.abstract or ''}".lower()
        (kept if any(t in blob for t in tokens) else dropped).append(p)
    return kept, dropped


async def search_papers(
    queries: list[str],
    *,
    limit: int | None = None,
    mock: bool = False,
) -> tuple[list[Paper], str]:
    """Returns (papers, source) where source is arxiv | cache | mock."""
    # limit=None → 用配置的默认值；正整数 → 上限；0 → 不设上限（下游已按 50 兜底）
    limit = config.PAPER_LIMIT if limit is None else max(0, limit)
    per_query = limit or 10          # 不限篇数时，每条查询仍要一个合理的抓取量
    take = limit or 50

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
                    # the phrase was too narrow: widen to the bag of words once
                    got = await _query_arxiv(q, per_query, phrase=False)
                return got
            except Exception as exc:  # noqa: BLE001
                last = exc
                if attempt + 1 < ARXIV_ATTEMPTS:
                    await asyncio.sleep(2.0 * (attempt + 1))
        assert last is not None
        raise last

    pending: list[tuple[str, Path]] = []
    for q in queries:
        cache_file = _cache_path(q)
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

    # 并发而不是串行：arXiv 单条查询 15–25 秒，三条串行就能吃掉一分钟，而它们
    # 彼此独立。3 条并发仍在对方限流容忍范围内；真被限流时有重试兜底。
    if pending:
        results = await asyncio.gather(
            *(_fetch_one(q) for q, _ in pending), return_exceptions=True
        )
        for (q, cache_file), res in zip(pending, results):
            if isinstance(res, BaseException):
                errors.append(f"{q}: {_why(res)}")
                continue
            if res:
                cache_file.write_text(
                    json.dumps([p.model_dump(mode="json") for p in res],
                               ensure_ascii=False, indent=1),
                    encoding="utf-8",
                )
            for p in res:
                collected.setdefault(p.paper_id, p)

    # 多源：arXiv 之外再问 OpenAlex（化学/医学/材料覆盖远好于 arXiv）与 DOAJ（中文 OA 期刊）。
    # 两边都是免费接口、不需要 key；失败只记一句原因，不影响 arXiv 的结果。
    extra_note = ""
    if not mock:
        try:
            import sources as _sources

            oa_items, oa_err = await _sources.openalex_search(" ".join(queries)[:300], max(limit, 10))
            for item in oa_items:
                paper = _as_paper(item)
                if paper:
                    collected.setdefault(paper.paper_id, paper)
            pmc_items, pmc_err = await _sources.europepmc_search(" ".join(queries)[:300], max(limit, 10))
            for item in pmc_items:
                paper = _as_paper(item)
                if paper:
                    collected.setdefault(paper.paper_id, paper)
            added = len(oa_items) + len(pmc_items)
            if added:
                extra_note = f"多源补了 {added} 篇候选"
                if oa_err is not None or pmc_err is not None:
                    extra_note += f"（{'OpenAlex 没回' if oa_err else ''}{'、' if oa_err and pmc_err else ''}{'EuropePMC 没回' if pmc_err else ''}）"
            elif oa_err is not None or pmc_err is not None:
                extra_note = f"多源这次没回（{_why(oa_err or pmc_err)}）"
        except Exception as exc:  # noqa: BLE001 - 多源是增强，不是必需
            extra_note = f"多源没用上（{_why(exc)}）"

    # 模型联网检索：和关键词检索并行没用——它要先知道搜什么，所以放在 arXiv 之后，
    # 只用来"补漏"（arXiv 关键词没命中、但网页上提到的论文）。失败不影响主流程。
    web_note = ""
    web_added = 0
    if config.llm_ready():
        try:
            extra, web_note = await _web_discovered(queries, per_query)
            for p in extra:
                if p.paper_id not in collected:
                    collected[p.paper_id] = p
                    web_added += 1
        except Exception as exc:  # noqa: BLE001 - 联网检索是增强，不是必需
            web_note = f"联网检索没用上（{_why(exc)}）"

    if not collected:
        raise ToolError("search_papers", "; ".join(errors) or "no results", retryable=True)

    min_year = date.today().year - config.RECENT_YEARS
    fresh = [p for p in collected.values() if p.year is None or p.year >= min_year]
    # No fallback to the unfiltered set: "近五年" is a promise the run makes in its
    # own trace, and quietly widening it to keep the table full breaks that promise.
    if not fresh:
        raise ToolError(
            "search_papers",
            f"近 {config.RECENT_YEARS} 年（{min_year} 起）没有检索到论文；不退回更早的文献",
            retryable=True,
        )

    # 相关性闸：arXiv 在"罕见词查不到"时会**丢掉那个词**，只用剩下的通用词去匹配。
    # 例如 delgocitinib synthesis 会退化成 synthesis，返回一堆图像/语音合成论文。
    # 所以每篇候选必须至少命中一个"有信息量"的查询词，否则不进精读。
    kept, dropped = _keep_relevant(fresh, queries)
    if dropped and not kept:
        names = "、".join(x.title[:36] for x in dropped[:3])
        raise ToolError(
            "search_papers",
            f"检索到的 {len(dropped)} 篇都和主题词无关（只在通用词上命中，如《{names}》），已全部剔除。"
            f"arXiv 对罕见术语/化合物名覆盖很差，可以换英文主题名，或直接在输入框旁「上传论文」把 PDF 带进来。",
            retryable=True,
        )
    fresh = kept

    papers = fresh[:take]
    source = "cache" if papers and all(p.fetched_from_cache for p in papers) else "arxiv"
    if extra_note and "补了" in extra_note:
        source = f"{source}+多源"
    if web_added:
        source = f"{source}+web（联网补 {web_added} 篇）"
    return papers, source
