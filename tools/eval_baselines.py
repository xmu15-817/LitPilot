"""Ordinary batch prompt over the same fixed paper snippets as the workflow."""
import json
import time

import config
import llm
from schema import RunResult, Metrics
from tools.build_table import build_rows
from tools.cell_evidence import verify_cells
from tools.extract_claims import SYSTEM, _build_context, _to_models
from tools.parse_sections import parse_sections
from tools.verify_citation import verify_citation


async def single_prompt(result):
    started = time.perf_counter()
    blocks, pages = [], {}
    for paper in result.papers:
        try:
            parsed = await parse_sections(paper)
            pages[paper.paper_id] = parsed["pages"]
            context, _ = _build_context(parsed["sections"], config.EXTRACT_CHAR_BUDGET)
        except Exception:
            context = paper.abstract
        blocks.append({"paper_id": paper.paper_id, "title": paper.title, "text": context})
    with llm.usage_scope() as usage:
        raw = await llm.chat_json(SYSTEM + '\n本次是一次普通批量问答。每篇最多两条 claims。输出 {"papers":[{"paper_id":"输入id", "extraction":{上述抽取结构}}]}。',
                                  json.dumps(blocks, ensure_ascii=False), retries=0, temperature=0.0)
        entries = raw.get("papers", []) if isinstance(raw, dict) else []
        by_id = {entry["paper_id"]: entry.get("extraction", {}) for entry in entries
                 if isinstance(entry, dict) and isinstance(entry.get("paper_id"), str)}
        fields, claims = {}, {}
        for paper in result.papers:
            field, found = _to_models(paper, by_id.get(paper.paper_id, {}), "full_text" if paper.paper_id in pages else "abstract")
            verify_cells(field, paper, pages.get(paper.paper_id))
            for claim in found:
                claim.evidence = verify_citation(claim.evidence, paper, pages.get(paper.paper_id))
            fields[paper.paper_id], claims[paper.paper_id] = field, found
        u = llm.usage_of(usage)
    return RunResult(run_id=result.run_id + "-single", topic=result.topic, mock=False, papers=result.papers,
                     fields=list(fields.values()), claims=[c for found in claims.values() for c in found],
                     table=build_rows(result.papers, fields, claims),
                     metrics=Metrics(papers_total=len(result.papers), duration_s=time.perf_counter() - started,
                                     llm_calls=u["calls"], cost_usd=u["cost_usd"]))
