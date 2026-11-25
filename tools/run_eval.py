# -*- coding: utf-8 -*-
"""跑评测集，产出可写进技术报告的数字 —— 跑的是真正的产品链路。

    python tools/run_eval.py --limit 6          # 前 6 条，先看链路通不通
    python tools/run_eval.py --limit 20         # 全量
    python tools/run_eval.py --mock --limit 3   # 离线冒烟：不联网、不调模型

为什么重写：旧版 import 的是 agent.core（本地旧引擎），它按正则抽字段、用
source_level=="fulltext" 当"引用可核对"，两个指标因此恒等，评出来的 100% 说明不了
任何事。这里直接调用 executor.execute，指标全部来自 A/B/C/D 逐条核对的结果：

    ccr              A/B 级结论 / 全部结论
    papers_with_claims / papers_total   有多少篇真的产出了结论（分母不缩水）
    field_completeness  method+dataset+metrics 齐全的篇数 / 候选篇数
"""
import argparse
import asyncio
import json
import os
import sys
import uuid
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.append(str(BASE / ".packages"))

import executor  # noqa: E402
from schema import EvidenceLevel  # noqa: E402

TASKS = json.loads((BASE / "evals" / "tasks.json").read_text(encoding="utf-8"))["tasks"]
OUT = BASE / "evals" / "results"
OUT.mkdir(exist_ok=True)


def _row(task: dict, result, error: str) -> dict:
    m = result.metrics if result else None
    papers = m.papers_total if m else 0
    fulltext = sum(1 for p in result.papers if p.status.value == "fetched") if result else 0
    ds_ok = mt_ok = 0
    if result:
        for f in result.fields:
            ds_ok += bool(f.dataset and f.dataset not in ("未抽取到", "未报告"))
            mt_ok += bool(f.metrics)
    weak = sum(
        1 for c in (result.claims if result else [])
        if c.level not in (EvidenceLevel.A, EvidenceLevel.B)
    )
    return {
        "id": task["id"], "topic": task["topic"], "level": task.get("level"),
        "papers": papers,
        "fulltext": fulltext,
        "fulltext_rate": round(fulltext / papers, 3) if papers else 0.0,
        "claims": m.claims_total if m else 0,
        "claims_verified": m.claims_verified if m else 0,
        "papers_with_claims": m.papers_with_claims if m else 0,
        "cite_rate": m.ccr if m else 0.0,
        "dataset_rate": round(ds_ok / papers, 3) if papers else 0.0,
        "metric_rate": round(mt_ok / papers, 3) if papers else 0.0,
        "field_completeness": m.field_completeness if m else 0.0,
        "weak_claims": weak,
        "retries": m.extract_retries if m else 0,
        "failures": m.failures if m else 0,
        "seconds": m.duration_s if m else 0.0,
        "paused_s": m.paused_s if m else 0.0,
        "llm_calls": m.llm_calls if m else 0,
        "cost_usd": m.cost_usd if m else 0.0,
        "ok": bool(papers) and not error,
        "error": error,
    }


async def run_one(task: dict, mock: bool) -> dict:
    run_id = f"eval-{task['id']}-{uuid.uuid4().hex[:6]}"
    error = ""
    result = None
    try:
        result = await executor.execute(
            run_id, task["topic"], mock=mock, inject_fault=False
        )
    except Exception as exc:  # 一条失败不影响整体统计
        error = f"{type(exc).__name__}: {exc}"
    if not error and not (result and result.papers):
        error = "没有检索到论文（原因见 trace 的 search 事件）"
    return _row(task, result, error)


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--mock", action="store_true", help="离线语料，不联网不调模型")
    ap.add_argument("--offline", action="store_true", help="只用已缓存的检索结果")
    args = ap.parse_args()
    if args.offline:
        os.environ["LITPILOT_OFFLINE"] = "1"

    picked = TASKS[: args.limit]
    results = []
    for i, task in enumerate(picked, 1):
        print(f"[{i}/{len(picked)}] {task['id']} {task['topic']}", flush=True)
        row = await run_one(task, args.mock)
        results.append(row)
        print(
            f"    论文 {row['papers']} | 全文 {row['fulltext']} | "
            f"CCR {row['cite_rate']:.0%}（{row['claims_verified']}/{row['claims']}，"
            f"覆盖 {row['papers_with_claims']}/{row['papers']}） | "
            f"字段 {row['field_completeness']:.0%} | {row['seconds']}s | "
            f"{'OK' if row['ok'] else row['error']}",
            flush=True,
        )

    ok = [r for r in results if r["ok"]]

    def avg(key: str) -> float:
        return round(sum(r[key] for r in ok) / len(ok), 3) if ok else 0.0

    total_claims = sum(r["claims"] for r in ok)
    total_verified = sum(r["claims_verified"] for r in ok)
    stats = {
        "generatedAt": datetime.now().isoformat(timespec="seconds"),
        "engine": "executor.execute (A/B/C/D claim-level)",
        "mock": bool(args.mock),
        "tasks": len(results),
        "completed": len(ok),
        "completionRate": round(len(ok) / len(results), 3) if results else 0,
        "avgCcr": avg("cite_rate"),
        "microCcr": round(total_verified / total_claims, 3) if total_claims else 0.0,
        "avgFieldCompleteness": avg("field_completeness"),
        "avgFulltextRate": avg("fulltext_rate"),
        "avgDatasetRate": avg("dataset_rate"),
        "avgMetricRate": avg("metric_rate"),
        "avgSeconds": round(sum(r["seconds"] for r in ok) / len(ok), 1) if ok else 0,
        "totalCostUsd": round(sum(r["cost_usd"] for r in ok), 4),
        "totalClaims": total_claims,
        "totalVerified": total_verified,
    }
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    (OUT / f"results-{stamp}.json").write_text(
        json.dumps({"stats": stats, "rows": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    (OUT / f"summary-{stamp}.md").write_text(
        "| 任务 | 主题 | 论文 | 全文 | CCR | 覆盖(有结论/候选) | 字段完整率 | 耗时(s) |\n"
        "|---|---|---|---|---|---|---|---|\n"
        + "\n".join(
            f"| {r['id']} | {r['topic'][:26]} | {r['papers']} | {r['fulltext']} | "
            f"{r['cite_rate']:.0%} | {r['papers_with_claims']}/{r['papers']} | "
            f"{r['field_completeness']:.0%} | {r['seconds']} |"
            for r in results
        )
        + "\n\n" + json.dumps(stats, ensure_ascii=False, indent=2),
        encoding="utf-8")
    print("\n=== 汇总 ===")
    print(json.dumps(stats, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
