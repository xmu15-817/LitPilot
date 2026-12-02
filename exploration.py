"""Topic exploration and metadata coverage for choosing what to read."""
import re

from tools.relevance import contains
from tools.query_syntax import normalize_query


def topic_map(topic, queries, raw=None):
    raw = raw if isinstance(raw, dict) else {}
    axes = []
    for item in raw.get("axes", []) if isinstance(raw.get("axes"), list) else []:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "").strip()[:60]
        question = str(item.get("question") or "").strip()[:250]
        terms = [s.strip()[:80] for s in item.get("terms", []) if isinstance(s, str) and s.strip()][:8] if isinstance(item.get("terms"), list) else []
        try:
            query = normalize_query(item.get("query") or "")
        except ValueError:
            continue
        if label and question and terms and query:
            axes.append({"id": f"route-{len(axes)+1}", "label": label, "question": question, "terms": terms, "query": query})
        if len(axes) == 4:
            break
    if len(axes) < 2:
        base = queries[0] if queries else topic
        if re.search(r"决定论|道德责任|determinism|moral responsibility", topic, re.I):
            specs = [("概念与理论争论", "决定论成立时，人为什么仍应或不应承担责任？", ["compatibilism", "incompatibilism", "theory"], "compatibilism"),
                     ("普通人的责任判断", "人们在不同情境下怎样判断责任与责备？", ["judgment", "judgement", "experiment", "intuition"], "judgment"),
                     ("研究方法与分歧", "人们如何理解实验情境，哪些设计可能影响判断？", ["comprehension", "vignette", "method", "bias"], "comprehension")]
        else:
            specs = [("基本概念与范围", "这个主题研究什么问题，核心概念怎样定义？", ["survey", "review", "definition", "theory"], "review"),
                     ("主要路线与做法", "研究者采用了哪些做法，各自回应什么问题？", ["method", "approach", "framework", "experiment"], "approach"),
                     ("证据与争议", "研究采用什么证据，哪些结论存在不同解释？", ["evaluation", "limitation", "debate", "comparison"], "evaluation")]
        axes = [{"id": f"route-{i+1}", "label": label, "question": question, "terms": terms, "query": f"{base} {suffix}"}
                for i, (label, question, terms, suffix) in enumerate(specs)]
    return {"version": 1, "topic": topic, "overview": str(raw.get("overview") or f"先从不同角度探索「{topic}」，再选择要重点回答的问题。")[:500],
            "axes": axes, "status": "proposed", "note": "候选阅读方向会随检索材料修正，未覆盖的方向仍需补充检索。"}


def coverage(mapping, papers, requested, source_errors=None):
    routes = []
    for axis in mapping.get("axes", []):
        matched = [p for p in papers if any(contains((p.title + " " + p.abstract).casefold(), term.casefold()) for term in axis["terms"])]
        routes.append({**axis, "count": len(matched), "paper_ids": [p.paper_id for p in matched],
                       "representatives": [{"paper_id": p.paper_id, "title": p.title, "year": p.year, "url": p.url} for p in matched[:3]],
                       "status": "needs_more" if len(matched) < 2 else "represented"})
    return {"version": 1, "candidate_count": len(papers), "reading_limit": requested,
            "focused_direction": mapping.get("selected_direction", ""),
            "routes": routes, "source_errors": list(source_errors or []), "supplement_attempted": False,
            "note": "方向按题名和摘要中的线索分组，一篇可属于多个方向；数量反映当前材料覆盖。"}


def diverse_selection(papers, report, limit):
    if not limit or len(papers) <= limit:
        return list(papers)
    by_id = {p.paper_id: p for p in papers}
    selected = []
    # Round-robin representatives stop a single crowded route taking every slot.
    for route in sorted(report.get("routes", []), key=lambda r: (r["label"] != report.get("focused_direction"), r["count"])):
        for pid in route["paper_ids"]:
            if pid in by_id and pid not in selected:
                selected.append(pid)
                break
        if len(selected) == limit:
            break
    for paper in papers:
        if len(selected) == limit:
            break
        if paper.paper_id not in selected:
            selected.append(paper.paper_id)
    return [by_id[pid] for pid in selected]


def merge_candidates(first, second):
    out, ids, titles, dois = [], set(), set(), set()
    for paper in [*first, *second]:
        title = re.sub(r"\W+", "", paper.title.casefold())
        doi = re.sub(r'^https?://(?:dx\.)?doi.org/', '', paper.doi or (paper.paper_id if paper.paper_id.startswith('10.') else ''), flags=re.I).strip().casefold()
        if paper.paper_id in ids or title in titles or (doi and doi in dois):
            continue
        ids.add(paper.paper_id)
        titles.add(title)
        if doi:
            dois.add(doi)
        out.append(paper)
    return out
