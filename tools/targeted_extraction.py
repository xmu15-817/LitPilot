"""Pick bounded, page-aware passages anywhere in the document, including late tables."""
import re

_TARGET = re.compile(r"dataset|data set|benchmark|experiment|evaluat|results?|table\s*\d|accuracy|precision|recall|\bf1\b|\bauc\b|\bmap\b|p.value|heterozygosity|\bfst\b|材料与方法|数据集|实验|评测|结果|准确率|表\s*\d", re.I)
_REVIEW = re.compile(r"taxonomy|categor|classification|systematic|literature search|reviewed|coverage|framework|综述|分类|检索范围|纳入", re.I)


def passages(pages, sections, initial_context, *, background=False, budget=14000):
    source = [(i, text) for i, text in enumerate(pages or [], 1)]
    if not source:
        source = [(s.get("page", 1), s.get("text", "")) for s in sections if s.get("name") != "References"]
    candidates = []
    seen = set()
    pattern = _REVIEW if background else _TARGET
    for page, text in source:
        if re.match(r"\s*(?:references|bibliography|参考文献)\s*\n", text, re.I) and not re.search(r"\btable\s*\d|\bresults\b", text, re.I):
            continue
        for match in pattern.finditer(text):
            start = max(0, match.start() - 350)
            start = max(0, (start // 700) * 700)
            block = text[start:start + 1800]
            key = (page, start)
            if key in seen or len(block.strip()) < 40:
                continue
            seen.add(key)
            if block[:100] in initial_context and block[-100:] in initial_context:
                continue
            score = len(pattern.findall(block)) + min(6, len(re.findall(r"\d+\.\d+", block)))
            if re.search(r"\bwe (evaluate|test|report|use|propose)|\bour (experiment|result|dataset)", block, re.I):
                score += 5
            candidates.append({"page": page, "offset": start, "text": block, "score": score})
    candidates.sort(key=lambda p: (-p["score"], p["page"], p["offset"]))
    first, extra, used_pages = [], [], set()
    for candidate in candidates:
        if candidate["page"] not in used_pages:
            first.append(candidate)
            used_pages.add(candidate["page"])
        else:
            extra.append(candidate)
    selected, used = [], 0
    for candidate in first + extra:
        if len(selected) >= 8 or used >= budget:
            break
        body = candidate["text"][:budget-used]
        selected.append({**candidate, "text": body})
        used += len(body)
    context = "\n\n".join(f'<passage page="{p["page"]}" offset="{p["offset"]}">\n{p["text"]}\n</passage>' for p in selected)
    audit = [{"page": p["page"], "offset": p["offset"], "chars": len(p["text"])} for p in selected]
    return context, audit
