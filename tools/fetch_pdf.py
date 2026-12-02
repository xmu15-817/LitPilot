"""Tool 2/6 — fetch_pdf.

Downloads the PDF into the local cache. A failure here is not fatal: the paper
degrades to ``summary_only`` and the critic is expected to catch it later. That
degradation path is the point of the demo, so never swallow the reason.

``fault=True`` simulates the network timeout that the design document’s demo
walks through (third paper). It is a demo switch, not a test hack: the retry that
follows is real code. The raised reason says so explicitly, so a trace reader
never mistakes a staged fault for a real network failure.

``force=True`` re-downloads and overwrites the cached file. The critic uses it
when parsing failed: keeping a truncated PDF on disk would make every retry fail
on the same bytes.
"""

from __future__ import annotations

from pathlib import Path
import asyncio
import re

import httpx

import config
import perf
import mockdata
from schema import Paper, PaperStatus
from tools.base import ToolError, paper_cache_name

MIN_PDF_BYTES = 20_000
PDF_MAGIC = b"%PDF"


def _cached_pdf_is_usable(path) -> bool:
    """Size alone is a weak check: a truncated download passes it and then breaks
    parsing forever. Verify the magic bytes too."""
    try:
        if path.stat().st_size < MIN_PDF_BYTES:
            return False
        with path.open("rb") as fh:
            return fh.read(len(PDF_MAGIC)) == PDF_MAGIC
    except OSError:
        return False


async def fetch_pdf(paper: Paper, *, mock: bool = False, fault: bool = False,
                    force: bool = False) -> Paper:
    return await perf.measured("download", _fetch_pdf(paper, mock=mock, fault=fault, force=force),
                               paper_id=paper.paper_id)


async def _fetch_pdf(paper: Paper, *, mock=False, fault=False, force=False) -> Paper:
    if fault:
        raise ToolError(
            "fetch_pdf",
            f"下载超时（演示注入的故障，超过 {config.FETCH_TIMEOUT_S:.0f}s 上限）",
        )

    # 用户上传的论文：本地已经有文件，直接用它，不走缓存大小校验也不走网络
    if paper.pdf_path and Path(paper.pdf_path).exists():
        with open(paper.pdf_path, "rb") as fh:
            if fh.read(len(PDF_MAGIC)) == PDF_MAGIC:
                paper.status = PaperStatus.FETCHED
                paper.fetched_from_cache = True
                return paper

    if mock:
        paper.status = PaperStatus.FETCHED
        paper.pdf_path = None
        return paper

    dest = config.PDF_DIR / f"{paper_cache_name(paper.paper_id)}.pdf"
    if not force and dest.exists() and _cached_pdf_is_usable(dest):
        paper.pdf_path = str(dest)
        paper.status = PaperStatus.FETCHED
        paper.fetched_from_cache = True
        return paper

    if not paper.pdf_url:
        doi = paper.doi or (paper.paper_id if re.match(r"^10\.\d{4,9}/", paper.paper_id) else "")
        if doi:
            from sources import oa_pdf_for_doi
            try:
                paper.pdf_url = await perf.measured("fulltext_lookup", asyncio.wait_for(
                    oa_pdf_for_doi(doi), timeout=config.FULLTEXT_LOOKUP_TIMEOUT_S), paper_id=paper.paper_id, source="开放全文定位")
            except asyncio.TimeoutError:
                raise ToolError("fetch_pdf", "开放全文定位超时，可稍后重试") from None
    if not paper.pdf_url:
        raise ToolError("fetch_pdf", "没有 pdf_url", retryable=False)

    try:
        async with httpx.AsyncClient(
            verify=config.HTTP_SSL_CONTEXT,
            timeout=config.FETCH_TIMEOUT_S, follow_redirects=True
        ) as client:
            r = await client.get(paper.pdf_url)
    except httpx.TimeoutException as exc:
        raise ToolError("fetch_pdf", f"下载超时：{exc}") from exc
    except Exception as exc:  # noqa: BLE001
        raise ToolError("fetch_pdf", f"下载失败：{type(exc).__name__}: {exc}") from exc

    if r.status_code != 200:
        raise ToolError("fetch_pdf", f"HTTP {r.status_code}", retryable=r.status_code not in {400, 401, 403, 404, 410, 418})
    body = r.content
    if len(body) < MIN_PDF_BYTES:
        raise ToolError("fetch_pdf", f"文件过小（{len(body)}B），可能不是 PDF")
    if not body.startswith(PDF_MAGIC):
        raise ToolError("fetch_pdf", "返回内容不是 PDF")

    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(body)
    except OSError as exc:
        raise ToolError("fetch_pdf", f"PDF 缓存写入失败：{exc}", retryable=False) from exc
    paper.pdf_path = str(dest)
    paper.status = PaperStatus.FETCHED
    paper.fetched_from_cache = False
    return paper


def cache_summary() -> dict:
    """For the UI footer: what is already on disk."""
    if not config.PDF_DIR.exists():
        return {"pdfs": 0, "mb": 0.0}
    files = list(config.PDF_DIR.glob("*.pdf"))
    return {
        "pdfs": len(files),
        "mb": round(sum(f.stat().st_size for f in files) / 1e6, 1),
        "mock_papers": len(mockdata.PAPERS),
    }
