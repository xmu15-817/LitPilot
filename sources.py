"""多源检索：OpenAlex / Semantic Scholar（arXiv 与 Crossref 在 `finder.py` 里）。

为什么单独一个文件：每个源的字段名、分页方式、限流脾气都不一样，混进 `finder.py`
会变成一坨 `if source == ...`。这里每个源只做两件事——把查询变成请求、把响应变成
和 `finder._item` 同构的 dict（额外带 `sources / cited_by / openalex_id / s2_id / oa_pdf`）。

两个函数都不抛异常：补充源失败只该让结果少一点，不该让整次查找归零。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from urllib.parse import quote

import httpx

import config

__all__ = [
    "OPENALEX_URL",
    "S2_URL",
    "DOAJ_URL",
    "UNPAYWALL_URL",
    "GITHUB_URL",
    "openalex_search",
    "s2_search",
    "doaj_search",
    "github_search",
    "openalex_work",
    "citations",
    "oa_pdf_for_doi",
    "merge_extra",
    "has_cjk",
]

OPENALEX_URL = "https://api.openalex.org/works"
S2_URL = "https://api.semanticscholar.org/graph/v1/paper/search"
DOAJ_URL = "https://doaj.org/api/search/articles"
UNPAYWALL_URL = "https://api.unpaywall.org/v2"
GITHUB_URL = "https://api.github.com/search/repositories"

UA = "LitPilot/1.0 (paper finder; mailto:litpilot@example.com)"
S2_API_KEY = os.getenv("S2_API_KEY", "").strip()
UNPAYWALL_EMAIL = os.getenv("LITPILOT_UNPAYWALL_EMAIL", "litpilot@example.com").strip()

_OPENALEX_GAP_S = 0.4
_OPENALEX_LOCK = asyncio.Lock()
_OPENALEX_LAST = 0.0

S2_FIELDS = "title,abstract,year,venue,authors,externalIds,citationCount,openAccessPdf,url"


async def _openalex_slot() -> None:
    """OpenAlex 的礼貌池是 10 次/秒；这里按 0.4 秒排队，避免连点把共享出口打出 429。"""
    global _OPENALEX_LAST
    async with _OPENALEX_LOCK:
        import time as _t

        wait = _OPENALEX_GAP_S - (_t.monotonic() - _OPENALEX_LAST)
        if wait > 0:
            await asyncio.sleep(wait)
        _OPENALEX_LAST = _t.monotonic()


def _abstract_from_inverted(index: dict | None) -> str:
    """OpenAlex 的摘要是"词 → 位置列表"。还原成正常句子，位置断了就补省略号。"""
    if not index:
        return ""
    pairs: list[tuple[int, str]] = []
    for word, positions in index.items():
        for pos in positions or []:
            if isinstance(pos, int):
                pairs.append((pos, word))
    if not pairs:
        return ""
    pairs.sort()
    out: list[str] = []
    last = -1
    for pos, word in pairs:
        if last >= 0 and pos != last + 1:
            out.append("…")
        out.append(word)
        last = pos
    return " ".join(out)


def _openalex_item(work: dict) -> dict | None:
    title = (work.get("title") or work.get("display_name") or "").strip()
    if not title:
        return None
    oa = (work.get("best_oa_location") or {}) if isinstance(work.get("best_oa_location"), dict) else {}
    oa_pdf = (oa.get("pdf_url") or "").strip()
    if not oa_pdf:
        for loc in work.get("locations") or []:
            if isinstance(loc, dict) and loc.get("pdf_url"):
                oa_pdf = loc["pdf_url"]
                break
    venue = ""
    primary = work.get("primary_location") or {}
    if isinstance(primary, dict) and isinstance(primary.get("source"), dict):
        venue = (primary["source"].get("display_name") or "").strip()
    doi = (work.get("doi") or "").replace("https://doi.org/", "").strip()
    oid = (work.get("id") or "").rsplit("/", 1)[-1]
    year = work.get("publication_year")
    return {
        "paper_id": doi or oid or re.sub(r"\W+", "-", title.lower())[:40],
        "title": title,
        "year": year if isinstance(year, int) else None,
        "authors": [
            ((a.get("author") or {}).get("display_name") or "").strip()
            for a in (work.get("authorships") or [])
            if isinstance(a, dict)
        ][:6],
        "venue": venue,
        "abstract": _abstract_from_inverted(work.get("abstract_inverted_index"))[:400],
        "url": work.get("doi") or (f"https://openalex.org/{oid}" if oid else ""),
        "pdf_url": oa_pdf,
        "doi": doi,
        "source": "OpenAlex",
        "score": 0.5,
        "why": "OpenAlex 收录",
        "cited_by": work.get("cited_by_count"),
        "openalex_id": oid,
        "sources": ["OpenAlex"],
        "oa_pdf": oa_pdf,
    }


EUROPEPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"


async def europepmc_search(query: str, limit: int) -> tuple[list[dict], Exception | None]:
    """Europe PMC：生物医学 + 药物化学覆盖好，免费、无 key。

    和 arXiv 互补：arXiv 上查不到的化合物名（如 delgocitinib），在这里一般能查到。
    """
    params = {
        "query": query,
        "format": "json",
        "pageSize": str(max(3, min(limit, 25))),
        "resultType": "core",
    }
    try:
        async with httpx.AsyncClient(timeout=config.HTTP_TIMEOUT_S) as client:
            r = await client.get(EUROPEPMC, params=params)
        if r.status_code != 200:
            raise RuntimeError(f"EuropePMC HTTP {r.status_code}")
        data = r.json()
    except Exception as exc:  # noqa: BLE001
        return [], exc

    items: list[dict] = []
    for rec in (data.get("resultList") or {}).get("result") or []:
        title = (rec.get("title") or "").strip().rstrip(".")
        if not title:
            continue
        doi = (rec.get("doi") or "").strip()
        year = rec.get("pubYear")
        journal = ((rec.get("journalInfo") or {}).get("journal") or {}).get("title") or ""
        items.append({
            "paper_id": doi or rec.get("id") or title[:40],
            "title": title,
            "year": int(year) if str(year).isdigit() else None,
            "authors": [a.strip() for a in (rec.get("authorString") or "").split(",") if a.strip()][:6],
            "venue": journal or (rec.get("bookOrReportDetails") or {}).get("publisher") or "",
            "abstract": (rec.get("abstractText") or "")[:400],
            "url": f"https://doi.org/{doi}" if doi else
                   f"https://europepmc.org/article/{rec.get('source', 'MED')}/{rec.get('id', '')}",
            "pdf_url": "", "doi": doi, "source": "EuropePMC", "score": 0.5,
        })
    return items, None


PUBMED_ESEARCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
PUBMED_ESUMMARY = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"


async def pubmed_search(query: str, limit: int) -> tuple[list[dict], Exception | None]:
    """PubMed：NCBI E-utilities，免 key（未配 key 时限 3 次/秒，这里只打两次）。

    Europe PMC 和 PubMed 都是医学/药学的主力库，但索引不同——PubMed 的 MeSH 主题词
    对"化合物名 + 适应症"这类检索更稳，所以两个都留着。
    """
    try:
        async with httpx.AsyncClient(timeout=config.HTTP_TIMEOUT_S) as client:
            r = await client.get(PUBMED_ESEARCH, params={
                "db": "pubmed", "term": query, "retmode": "json",
                "retmax": str(max(3, min(limit, 20))), "sort": "relevance",
            })
            if r.status_code != 200:
                raise RuntimeError(f"PubMed esearch HTTP {r.status_code}")
            ids = ((r.json().get("esearchresult") or {}).get("idlist") or [])[:limit]
            if not ids:
                return [], None
            await asyncio.sleep(0.35)  # 未配 key 的 3 次/秒限速
            r2 = await client.get(PUBMED_ESUMMARY, params={
                "db": "pubmed", "id": ",".join(ids), "retmode": "json",
            })
            if r2.status_code != 200:
                raise RuntimeError(f"PubMed esummary HTTP {r2.status_code}")
            data = (r2.json().get("result") or {})
    except Exception as exc:  # noqa: BLE001
        return [], exc

    items: list[dict] = []
    for pid in ids:
        rec = data.get(pid) or {}
        title = (rec.get("title") or "").strip().rstrip(".")
        if not title:
            continue
        doi = ""
        for aid in rec.get("articleids") or []:
            if (aid.get("idtype") or "") == "doi":
                doi = (aid.get("value") or "").strip()
        year = None
        pubdate = rec.get("pubdate") or ""
        if pubdate[:4].isdigit():
            year = int(pubdate[:4])
        items.append({
            "paper_id": doi or f"pmid-{pid}",
            "title": title,
            "year": year,
            "authors": [a.get("name", "").strip() for a in (rec.get("authors") or [])][:6],
            "venue": (rec.get("fulljournalname") or rec.get("source") or "").strip(),
            "abstract": "",
            "url": f"https://pubmed.ncbi.nlm.nih.gov/{pid}/",
            "pdf_url": "", "doi": doi, "source": "PubMed", "score": 0.5,
        })
    return items, None


async def openalex_search(query: str, limit: int) -> tuple[list[dict], Exception | None]:
    """OpenAlex：覆盖最广的免费源，还带引用数和开放全文链接。"""
    params = {
        "search": query,
        "per-page": str(max(1, min(limit, 25))),
        "mailto": UNPAYWALL_EMAIL,
        "select": "id,doi,title,publication_year,authorships,primary_location,"
                  "abstract_inverted_index,cited_by_count,best_oa_location,locations",
    }
    try:
        await _openalex_slot()
        async with httpx.AsyncClient(timeout=config.HTTP_TIMEOUT_S, headers={"User-Agent": UA}) as client:
            r = await client.get(OPENALEX_URL, params=params)
        if r.status_code != 200:
            return [], RuntimeError(f"OpenAlex HTTP {r.status_code}")
        works = ((r.json() or {}).get("results") or [])
        out = [it for it in (_openalex_item(w) for w in works if isinstance(w, dict)) if it]
        for rank, it in enumerate(out):
            it["score"] = round(max(0.1, 0.85 - rank * 0.03), 3)
            it["why"] = f"OpenAlex 相关度第 {rank + 1} 位"
        return out, None
    except Exception as exc:  # noqa: BLE001 - 补充源失败不该让查找失败
        return [], exc


def _s2_item(paper: dict) -> dict | None:
    title = (paper.get("title") or "").strip()
    if not title:
        return None
    ext = paper.get("externalIds") or {}
    doi = (ext.get("DOI") or "").strip()
    arxiv = (ext.get("ArXiv") or "").strip()
    oa = paper.get("openAccessPdf") or {}
    return {
        "paper_id": doi or arxiv or (paper.get("paperId") or "") or re.sub(r"\W+", "-", title.lower())[:40],
        "title": title,
        "year": paper.get("year") if isinstance(paper.get("year"), int) else None,
        "authors": [
            (a.get("name") or "").strip() for a in (paper.get("authors") or []) if isinstance(a, dict)
        ][:6],
        "venue": (paper.get("venue") or "").strip(),
        "abstract": (paper.get("abstract") or "")[:400],
        "url": paper.get("url") or (f"https://doi.org/{doi}" if doi else ""),
        "pdf_url": (oa.get("url") or "").strip() if isinstance(oa, dict) else "",
        "doi": doi,
        "arxiv_id": arxiv,
        "source": "S2",
        "score": 0.5,
        "why": "Semantic Scholar 收录",
        "cited_by": paper.get("citationCount"),
        "s2_id": paper.get("paperId") or "",
        "sources": ["S2"],
        "oa_pdf": (oa.get("url") or "").strip() if isinstance(oa, dict) else "",
    }


async def s2_search(query: str, limit: int) -> tuple[list[dict], Exception | None]:
    """Semantic Scholar：不加 key 时共享池限流很凶（常直接 429），所以只当补充源。"""
    params = {"query": query, "limit": str(max(1, min(limit, 20))), "fields": S2_FIELDS}
    headers = {"User-Agent": UA}
    if S2_API_KEY:
        headers["x-api-key"] = S2_API_KEY
    try:
        async with httpx.AsyncClient(timeout=config.HTTP_TIMEOUT_S, headers=headers) as client:
            r = await client.get(S2_URL, params=params)
        if r.status_code == 429:
            return [], RuntimeError("Semantic Scholar HTTP 429（共享池限流，未配置 S2_API_KEY）")
        if r.status_code != 200:
            return [], RuntimeError(f"Semantic Scholar HTTP {r.status_code}")
        papers = ((r.json() or {}).get("data") or [])
        out = [it for it in (_s2_item(p) for p in papers if isinstance(p, dict)) if it]
        for rank, it in enumerate(out):
            it["score"] = round(max(0.1, 0.8 - rank * 0.03), 3)
            it["why"] = f"Semantic Scholar 相关度第 {rank + 1} 位"
        return out, None
    except Exception as exc:  # noqa: BLE001
        return [], exc


async def openalex_work(doi: str = "", openalex_id: str = "") -> dict | None:
    """按 DOI 或 OpenAlex id 取单条 work（引文网络要用它的 referenced_works / id）。"""
    if not doi and not openalex_id:
        return None
    key = f"https://doi.org/{doi}" if doi else openalex_id
    params = {"mailto": UNPAYWALL_EMAIL}
    try:
        await _openalex_slot()
        async with httpx.AsyncClient(timeout=config.HTTP_TIMEOUT_S, headers={"User-Agent": UA}) as client:
            r = await client.get(f"{OPENALEX_URL}/{key}", params=params)
        if r.status_code != 200:
            return None
        work = r.json() or {}
        item = _openalex_item(work) or {}
        item["referenced_works"] = [w.rsplit("/", 1)[-1] for w in (work.get("referenced_works") or [])]
        item["cited_by_count"] = work.get("cited_by_count")
        return item
    except Exception:  # noqa: BLE001
        return None


async def _works_by_ids(ids: list[str], limit: int) -> list[dict]:
    if not ids:
        return []
    params = {
        "filter": "openalex_id:" + "|".join(ids[: max(1, min(limit, 25))]),
        "per-page": str(max(1, min(limit, 25))),
        "mailto": UNPAYWALL_EMAIL,
    }
    try:
        await _openalex_slot()
        async with httpx.AsyncClient(timeout=config.HTTP_TIMEOUT_S, headers={"User-Agent": UA}) as client:
            r = await client.get(OPENALEX_URL, params=params)
        if r.status_code != 200:
            return []
        works = ((r.json() or {}).get("results") or [])
        return [it for it in (_openalex_item(w) for w in works if isinstance(w, dict)) if it]
    except Exception:  # noqa: BLE001
        return []


async def citations(doi: str = "", openalex_id: str = "", direction: str = "refs",
                    limit: int = 12) -> tuple[list[dict], Exception | None]:
    """引文网络：`refs` = 它引用了谁（参考文献），`cites` = 谁引用了它（被引）。

    两个方向都从 OpenAlex 取，所以先拿 work 本体——没有 openalex id 就用 DOI 换。
    """
    try:
        work = await openalex_work(doi=doi, openalex_id=openalex_id)
        if not work:
            return [], RuntimeError("OpenAlex 上没有这条记录（没有 DOI / OpenAlex id 时无法展开引文网络）")
        oid = work.get("openalex_id") or openalex_id
        if direction == "refs":
            ids = list(work.get("referenced_works") or [])[: max(1, min(limit, 25))]
            items = await _works_by_ids(ids, limit)
            for it in items:
                it["why"] = "这篇论文引用的文献"
            return items[:limit], None
        if direction == "cites":
            params = {
                "filter": f"cites:{oid}",
                "per-page": str(max(1, min(limit, 25))),
                "sort": "cited_by_count:desc",
                "mailto": UNPAYWALL_EMAIL,
            }
            await _openalex_slot()
            async with httpx.AsyncClient(timeout=config.HTTP_TIMEOUT_S, headers={"User-Agent": UA}) as client:
                r = await client.get(OPENALEX_URL, params=params)
            if r.status_code != 200:
                return [], RuntimeError(f"OpenAlex HTTP {r.status_code}")
            works = ((r.json() or {}).get("results") or [])
            items = [it for it in (_openalex_item(w) for w in works if isinstance(w, dict)) if it]
            for it in items:
                it["why"] = "引用了这篇论文（按被引数排序）"
            return items[:limit], None
        return [], RuntimeError("direction 只能是 refs 或 cites")
    except Exception as exc:  # noqa: BLE001
        return [], exc


async def oa_pdf_for_doi(doi: str) -> str:
    """Unpaywall：Crossref 记录常常没有 PDF，但可能有合法的开放版本。

    只取 `best_oa_location.url_for_pdf`；没有就返回空串——不猜、不拼第三方镜像链接。
    """
    doi = (doi or "").strip()
    if not doi:
        return ""
    try:
        async with httpx.AsyncClient(timeout=config.HTTP_TIMEOUT_S, headers={"User-Agent": UA}) as client:
            r = await client.get(f"{UNPAYWALL_URL}/{doi}", params={"email": UNPAYWALL_EMAIL})
        if r.status_code != 200:
            return ""
        best = (r.json() or {}).get("best_oa_location") or {}
        return (best.get("url_for_pdf") or "").strip() if isinstance(best, dict) else ""
    except Exception:  # noqa: BLE001
        return ""


def has_cjk(text: str) -> bool:
    """句子里有没有汉字——用来判断"要不要走中文这条路"。"""
    return any("\u4e00" <= ch <= "\u9fff" for ch in text or "")


async def doaj_search(query: str, limit: int) -> tuple[list[dict], Exception | None]:
    """DOAJ：中文（和各国）开放获取期刊。免费、无 key、有 OA 全文链接。

    这是唯一能合法拿到的中文期刊元数据源，但**只覆盖开放获取期刊**——知网/万方的付费
    期刊不在里面。宁可少，也不去爬：爬取违反 ToS，演示当天被封就是零分。
    """
    q = (query or "").strip()
    if not q:
        return [], None
    try:
        async with httpx.AsyncClient(timeout=config.HTTP_TIMEOUT_S, headers={"User-Agent": UA}) as client:
            r = await client.get(
                f"{DOAJ_URL}/{quote(q, safe='')}",
                params={"pageSize": max(1, min(50, limit))},
            )
        if r.status_code != 200:
            return [], RuntimeError(f"DOAJ HTTP {r.status_code}")
        results = (r.json() or {}).get("results") or []
        items = [it for it in (_doaj_item(hit) for hit in results) if it]
        return items, None
    except Exception as exc:  # noqa: BLE001 - 一个源挂了不能拖垮整次查找
        return [], exc


def _doaj_item(hit: dict) -> dict | None:
    """DOAJ 的 bibjson → 与 OpenAlex 同构的 item。"""
    if not isinstance(hit, dict):
        return None
    bib = hit.get("bibjson") or {}
    title = (bib.get("title") or "").strip()
    if not title:
        return None
    journal = bib.get("journal") or {}
    venue = (journal.get("title") or "").strip() if isinstance(journal, dict) else ""
    doi = ""
    for ident in bib.get("identifier") or []:
        if isinstance(ident, dict) and (ident.get("type") or "").lower() == "doi":
            doi = (ident.get("id") or "").strip()
            break
    links = [str(link.get("url")).strip() for link in (bib.get("link") or [])
             if isinstance(link, dict) and link.get("url")]
    url = links[0] if links else (f"https://doi.org/{doi}" if doi else "")
    pdf = next((u for u in links if u.lower().split("?")[0].endswith(".pdf")), "")
    authors = [str(a.get("name")).strip() for a in (bib.get("author") or [])
               if isinstance(a, dict) and a.get("name")]
    try:
        year = int(str(bib.get("year") or "")[:4])
    except ValueError:
        year = 0
    abstract = (bib.get("abstract") or "").strip()
    if abstract:
        abstract = re.sub(r"<[^>]+>", " ", abstract)
        abstract = re.sub(r"\s+", " ", abstract).strip()[:400]
    zh = has_cjk(title) or has_cjk(venue)
    return {
        "paper_id": doi or title[:80],
        "title": title,
        "year": year,
        "authors": authors[:6],
        "venue": venue,
        "venue_lang": "zh" if zh else "",
        "abstract": abstract,
        "url": url,
        "pdf_url": pdf,
        "doi": doi,
        "openalex_id": "",
        "arxiv_id": "",
        "source": "DOAJ",
        "sources": ["DOAJ"],
        "score": 0.0,
        "why": "开放获取期刊（DOAJ）" if not zh else "中文开放获取期刊（DOAJ）",
        "cited_by": 0,
    }


def merge_extra(dst: dict, src: dict) -> None:
    """把补充源的字段并进已有条目：只补空字段、累积来源、取更大的被引数。"""
    for key in ("doi", "abstract", "venue", "url"):
        if not dst.get(key) and src.get(key):
            dst[key] = src[key]
    if not dst.get("venue_lang") and src.get("venue_lang"):
        dst["venue_lang"] = src["venue_lang"]
    for key in ("pdf_url", "oa_pdf"):
        if not dst.get(key) and src.get(key):
            dst[key] = src[key]
    if not dst.get("year") and src.get("year"):
        dst["year"] = src.get("year")
    if not dst.get("authors") and src.get("authors"):
        dst["authors"] = src.get("authors")
    for key in ("openalex_id", "s2_id", "arxiv_id"):
        if not dst.get(key) and src.get(key):
            dst[key] = src[key]
    a, b = dst.get("cited_by"), src.get("cited_by")
    if isinstance(b, int) and (not isinstance(a, int) or b > a):
        dst["cited_by"] = b
    merged = list(dst.get("sources") or [])
    for name in src.get("sources") or []:
        if name not in merged:
            merged.append(name)
    dst["sources"] = merged


# ------------------------------------------------------------------ GitHub 官方实现

GITHUB_CACHE_DIR = config.DATA_DIR / "cache" / "github"
GITHUB_CACHE_TTL_S = 7 * 24 * 3600

# 论文题名里的虚词对仓库搜索没有任何帮助，还会把命中率拉低。
_GITHUB_STOP = {
    "a", "an", "the", "of", "for", "with", "and", "to", "in", "on", "via", "using",
    "based", "towards", "from", "is", "are", "by", "at", "as", "into", "under",
}


def _github_query(title: str) -> str:
    """题名 → 仓库搜索词。GitHub 的搜索是"词与词都要出现"，整句题名必然 0 命中。"""
    words = [w for w in re.findall(r"[A-Za-z][A-Za-z0-9\-]{1,}", title or "")
             if w.lower() not in _GITHUB_STOP]
    return " ".join(words[:6])


def _keyword_hit(query: str, text: str) -> float:
    """查询词有多少落在仓库名/描述里——只做"是不是同一个东西"的粗筛，不做语义判断。

    按连字符再切一次：仓库名常写成 `retrieval-augmented-generation`，不切就整串比，
    一个词都对不上。
    """
    qs = {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9]*", query or "")}
    if not qs:
        return 0.0
    ts = {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9]*", text or "")}
    return len(qs & ts) / len(qs)


def _github_item(repo: dict) -> dict:
    name = (repo.get("full_name") or repo.get("name") or "").strip()
    desc = (repo.get("description") or "").strip()
    return {
        "repo": name,
        "url": (repo.get("html_url") or "").strip(),
        "stars": int(repo.get("stargazers_count") or 0),
        "description": desc[:200],
        "language": (repo.get("language") or "").strip(),
        "updated": str(repo.get("pushed_at") or repo.get("updated_at") or "")[:10],
        "why": "仓库名/描述与题名重合",
    }


async def github_search(title: str, *, limit: int = 3) -> tuple[list[dict], Exception | None]:
    """按论文题名找"官方实现"仓库。

    只做一件事：给出候选人自己判断的链接（仓库名、星数、最后提交）。不做"这是不是
    官方实现"的判定——从仓库元数据看不出这个，硬判就是编造。所以措辞一律是"可能相关"。
    未登录时 GitHub 搜索限 10 次/分钟，所以结果按题名缓存 7 天。
    """
    q = _github_query(title)
    if not q:
        return [], None

    key = hashlib.sha1(q.lower().encode("utf-8")).hexdigest()
    cache = GITHUB_CACHE_DIR / f"{key}.json"
    try:
        if cache.exists() and time.time() - cache.stat().st_mtime < GITHUB_CACHE_TTL_S:
            return json.loads(cache.read_text(encoding="utf-8")), None
    except Exception:  # noqa: BLE001 - 缓存坏了就当没有
        pass

    params = {"q": f"{q} in:name,description", "sort": "stars", "order": "desc", "per_page": 10}
    try:
        async with httpx.AsyncClient(timeout=config.HTTP_TIMEOUT_S, headers={
            "User-Agent": UA, "Accept": "application/vnd.github+json",
        }) as client:
            r = await client.get(GITHUB_URL, params=params)
        if r.status_code in (403, 429):
            return [], RuntimeError("GitHub 搜索被限流（未登录每小时 10 次）；稍后再试，或配 GITHUB_TOKEN")
        if r.status_code != 200:
            return [], RuntimeError(f"GitHub HTTP {r.status_code}")
        repos = ((r.json() or {}).get("items") or [])
    except Exception as exc:  # noqa: BLE001 - 找代码只是附加项，失败不能拖垮查找
        return [], exc

    scored: list[tuple[float, dict]] = []
    for repo in repos:
        if not isinstance(repo, dict):
            continue
        item = _github_item(repo)
        if not item["repo"] or not item["url"]:
            continue
        hit = _keyword_hit(q, f"{item['repo']} {item['description']}")
        if hit >= 0.4:
            scored.append((hit, item))
    scored.sort(key=lambda p: (-p[0], -p[1]["stars"]))
    items = []
    for hit, item in scored[:limit]:
        item["why"] = f"题名词命中 {int(hit * 100)}% · ★{item['stars']}"
        items.append(item)
    try:
        GITHUB_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return items, None
