"""「找论文」相关性评测：给一句话，看那篇论文排第几。

指标：
- top1：第一名就是期望的那篇；
- hit@5：前五名里出现；
- MRR@10：1/名次（没进前十记 0）——比 top1 更能反映"排序在变好还是在变坏"。

判定不看模型自述，只看三条硬证据：arXiv 编号、DOI、题名关键词全部命中。
期望值是人工写的（`evals/find_queries.json`），不是从检索结果里反推的。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / ".packages") not in sys.path:
    sys.path.append(str(ROOT / ".packages"))

import finder  # noqa: E402

TASKS = ROOT / "evals" / "find_queries.json"
RESULTS = ROOT / "evals" / "results"


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def hit(item: dict, expect: dict) -> bool:
    """一条结果是否就是期望的那篇。编号/DOI 精确比对，题名按关键词全命中。"""
    if expect.get("arxiv"):
        aid = expect["arxiv"].lower()
        blob = " ".join(str(item.get(k) or "") for k in ("paper_id", "arxiv_id", "url", "pdf_url")).lower()
        if aid in blob:
            return True
    if expect.get("doi"):
        doi = expect["doi"].lower()
        if (item.get("doi") or "").lower() == doi or doi in (item.get("url") or "").lower():
            return True
    tokens = expect.get("title") or []
    if tokens:
        title = _norm(item.get("title"))
        return all(_norm(t) in title for t in tokens)
    return False


async def run_one(q: dict, limit: int, mock: bool) -> dict:
    t0 = time.time()
    row = {"id": q["id"], "kind": q["kind"], "query": q["query"]}
    try:
        data = await finder.find(q["query"], limit=limit, mock=mock)
    except Exception as exc:  # noqa: BLE001 - 一条挂掉不该中断整轮
        row.update({"ok": False, "error": f"{type(exc).__name__}: {exc}", "seconds": round(time.time() - t0, 1)})
        return row
    items = data.get("items") or []
    rank = next((i + 1 for i, it in enumerate(items) if hit(it, q.get("expect") or {})), None)
    row.update({
        "ok": True,
        "hit": rank is not None,
        "found_rank": rank,
        "top1_title": (items[0].get("title") or "")[:90] if items else "",
        "n": len(items),
        "rerank": data.get("rerank", ""),
        "sources": sorted({s for it in items for s in (it.get("sources") or [])}),
        "seconds": round(time.time() - t0, 1),
        "notes": data.get("notes") or [],
    })
    return row


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--mock", action="store_true")
    ap.add_argument("--only", default="", help="只跑这些 id，逗号分隔（调试用）")
    args = ap.parse_args()

    tasks = json.loads(TASKS.read_text(encoding="utf-8"))["queries"]
    if args.only:
        keep = {x.strip() for x in args.only.split(",")}
        tasks = [t for t in tasks if t["id"] in keep]

    rows = []
    for q in tasks:
        row = await run_one(q, args.limit, args.mock)
        rows.append(row)
        state = "—" if not row.get("ok") else (f"#{row['found_rank']}" if row.get("found_rank") else "miss")
        print(f"{row['id']:>4} {row['kind']:<5} {state:<5} {row.get('seconds', 0):>5}s  {row['query'][:60]}", flush=True)

    done = [r for r in rows if r.get("ok")]
    hits = [r for r in done if r.get("found_rank")]
    top1 = sum(1 for r in hits if r["found_rank"] == 1)
    at5 = sum(1 for r in hits if r["found_rank"] <= 5)
    mrr = sum(1 / r["found_rank"] for r in hits if r["found_rank"] <= 10) / max(1, len(done))
    stats = {
        "queries": len(rows),
        "completed": len(done),
        "top1": top1,
        "top1_rate": round(top1 / max(1, len(done)), 3),
        "hit_at_5": at5,
        "hit_at_5_rate": round(at5 / max(1, len(done)), 3),
        "mrr_at_10": round(mrr, 3),
        "avg_seconds": round(sum(r.get("seconds", 0) for r in rows) / max(1, len(rows)), 1),
        "llm_reranked": sum(1 for r in rows if r.get("rerank") == "llm"),
        "mock": args.mock,
    }

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / f"find-{stamp}.json").write_text(
        json.dumps({"stats": stats, "rows": rows}, ensure_ascii=False, indent=2), encoding="utf-8")

    md = [
        f"# 找论文相关性评测 {stamp}", "",
        f"- 任务 {stats['queries']} 条（完成 {stats['completed']}），limit={args.limit}，mock={args.mock}",
        f"- **top1 {stats['top1']}/{stats['completed']}（{stats['top1_rate'] * 100:.0f}%）**，"
        f"hit@5 {stats['hit_at_5']}/{stats['completed']}（{stats['hit_at_5_rate'] * 100:.0f}%），"
        f"MRR@10 **{stats['mrr_at_10']:.3f}**",
        f"- 平均 {stats['avg_seconds']}s/条；其中 {stats['llm_reranked']} 条走了模型重排", "",
        "| 任务 | 类型 | 名次 | 耗时 | 查询 |", "|---|---|---|---|---|",
    ]
    for r in rows:
        rank = "—" if not r.get("ok") else (r.get("found_rank") or "miss")
        md.append(f"| {r['id']} | {r['kind']} | {rank} | {r.get('seconds', 0)}s | {r['query'][:60]} |")
    (RESULTS / f"find-{stamp}.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    print("\n" + json.dumps(stats, ensure_ascii=False, indent=2))
    print(f"写入 evals/results/find-{stamp}.json / .md")


if __name__ == "__main__":
    asyncio.run(main())
