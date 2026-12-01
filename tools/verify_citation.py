"""Tool 6/6 — verify_citation. The only reason the product is credible.

Given a claim's quote, find it in the paper's full text and assign a level:

    A  found verbatim after normalization (whitespace, hyphenation, quotes)
    B  fuzzy match in the same page, ratio >= 0.95
    C  no full text, or the quote is not in it
    D  no quote at all (assigned by the caller; never appears in conclusions)

Normalization is deliberately conservative: it is allowed to fix typesetting, not
to fix meaning. Anything that survives only because we "cleaned it up" would be a
false A, which is worse than an honest C.
"""

from __future__ import annotations

import difflib
import re
import math

from schema import Evidence, EvidenceLevel, Paper, PaperStatus

FUZZY_THRESHOLD = 0.95


def normalize(text: str) -> str:
    if not text:
        return ""
    text = text.replace("\u00ad", "")          # soft hyphen
    text = text.replace("\ufb01", "fi").replace("\ufb02", "fl")
    text = text.replace("\u2019", "'").replace("\u2018", "'")
    text = text.replace("\u201c", '"').replace("\u201d", '"')
    text = text.replace("\u2013", "-").replace("\u2014", "-")
    text = re.sub(r"-\s*\n\s*", "", text)      # hyphen split across lines
    text = re.sub(r"\s+", " ", text)
    return text.strip().lower()


def _span_match(haystack: str, needle: str) -> tuple[float, int, int, bool]:
    """Match a single bounded span; distant fragments can never earn grade B."""
    if not needle:
        return 0.0, -1, -1, False
    idx = haystack.find(needle)
    if idx != -1:
        return 1.0, idx, idx + len(needle), True
    n = len(needle)
    slack = max(2, min(30, math.ceil(n * .05)))
    seeds = sorted(difflib.SequenceMatcher(None, needle, haystack, autojunk=False).get_matching_blocks(),
                   key=lambda block: block.size, reverse=True)[:8]
    starts = {max(0, block.b - block.a - slack) for block in seeds if block.size >= min(8, n)}
    best = (0.0, -1, -1, False)
    for start in starts:
        window = haystack[start:start + n + 3 * slack]
        blocks = [b for b in difflib.SequenceMatcher(None, needle, window, autojunk=False).get_matching_blocks() if b.size]
        if not blocks:
            continue
        lo, hi = blocks[0].b, blocks[-1].b + blocks[-1].size
        span = window[lo:hi]
        if abs(len(span) - n) > slack:
            continue
        if any(max(b.b - (a.b + a.size), b.a - (a.a + a.size)) > max(2, min(8, math.ceil(n * .02)))
               for a, b in zip(blocks, blocks[1:])):
            continue
        # Fuzzy matching must not silently change numbers or negate the statement.
        number = r"(?<!\w)[+-]?\d+(?:\.\d+)?(?:%|[eE][+-]?\d+)?"
        polarity = r"\b(?:not|no|never|without|cannot|can't|increase|decrease|higher|lower)\b|不|未|无"
        if re.findall(number, needle) != re.findall(number, span) or re.findall(polarity, needle) != re.findall(polarity, span):
            continue
        matched = sum(b.size for b in blocks)
        ratio = matched / max(n, len(span))
        if ratio > best[0]:
            best = (ratio, start + lo, start + hi, False)
    return best


def _best_match(haystack: str, needle: str) -> tuple[float, int, bool]:
    ratio, start, _, exact = _span_match(haystack, needle)
    return ratio, start, exact


def verify_citation(claim_evidence: Evidence, paper: Paper, pages: list[str] | None) -> Evidence:
    ev = claim_evidence.model_copy(deep=True)
    ev.level = EvidenceLevel.C
    ev.match_ratio = 0.0
    ev.page = ev.char_start = ev.char_end = None
    ev.matched_text = ""
    ev.matching_version = 2

    if paper.status != PaperStatus.FETCHED or not pages:
        ev.note = "未取到全文，仅能依据摘要 —— 不进入最终结论"
        return ev

    if not ev.quote.strip():
        ev.level = EvidenceLevel.D
        ev.note = "模型未提供引用句"
        return ev

    needle = normalize(ev.quote)
    best_ratio, best_page, best_offset, best_end, best_exact = 0.0, None, None, None, False

    for page_no, page_text in enumerate(pages, start=1):
        hay = normalize(page_text)
        ratio, offset, end, exact = _span_match(hay, needle)
        if exact or ratio > best_ratio:
            best_ratio, best_page, best_offset, best_end, best_exact = ratio, page_no, offset, end, exact
            ev.matched_text = hay[offset:end] if offset >= 0 else ""
        if exact:
            break

    ev.match_ratio = round(best_ratio, 4)
    ev.page = best_page
    if best_exact:
        ev.level = EvidenceLevel.A
        ev.char_start = best_offset
        ev.char_end = best_end
        ev.note = f"全文第 {best_page} 页逐字命中"
    elif best_ratio >= FUZZY_THRESHOLD:
        ev.level = EvidenceLevel.B
        ev.char_start = best_offset
        ev.char_end = best_end
        ev.note = f"第 {best_page} 页连续片段近似命中（相似度 {best_ratio:.3f}），需人工复核"
    else:
        ev.level = EvidenceLevel.C if ev.quote else EvidenceLevel.D
        ev.page = None
        ev.matched_text = ""
        ev.note = f"全文未定位到该引句（最高覆盖度 {best_ratio:.2f}）"
    return ev


def ccr(claims) -> tuple[float, int, int]:
    """Citation check rate: verified claims / total claims."""
    total = len(claims)
    if total == 0:
        return 0.0, 0, 0
    ok = sum(1 for c in claims if c.evidence and c.evidence.level in (EvidenceLevel.A, EvidenceLevel.B))
    return round(ok / total, 3), ok, total
