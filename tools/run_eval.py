"""Versioned evaluation with paired no-Critic and ordinary one-prompt controls."""
import argparse
import asyncio
import json
from pathlib import Path
import sys
import time
import uuid

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.append(str(BASE / ".packages"))

import config
import executor
import evaluation
import llm
from schema import RunResult
from tools.eval_baselines import single_prompt
from trace import Trace

TASKS = json.loads((BASE / "evals/tasks.json").read_text(encoding="utf-8"))["tasks"]
_row = evaluation.score


async def run_one(task, mock=False, *, controls=False, timeout=900, output=None):
    run_id = f"eval-v2-{task['id']}-{uuid.uuid4().hex[:6]}"
    started = time.perf_counter()
    result, error, error_detail = None, "", ""
    tr = Trace(run_id)
    async def no_pause(_):
        return None
    tr.pause = no_pause
    try:
        result = await asyncio.wait_for(executor.execute(run_id, task["topic"], mock=mock, inject_fault=False,
                                                        trace=tr, capture_evaluation=controls), timeout=timeout)
    except Exception as exc:
        error = type(exc).__name__
        error_detail = str(exc)
        # execute joins its cancelled workers and saves a partial snapshot before
        # wait_for raises. Preserve that output, while keeping the failed status.
        path = config.RUNS_DIR / f"{run_id}.json"
        if path.exists():
            result = RunResult.model_validate_json(path.read_text(encoding="utf-8"))
            if isinstance(exc, asyncio.TimeoutError):
                result.processing_progress.update(interruption="timeout", message=f"评测超过 {timeout} 秒，已保留部分结果")
                path.write_text(result.model_dump_json(indent=2), encoding="utf-8")
        tr.emit("done", "评测已中断，已保留部分结果" if result else "评测未完成", status="error",
                detail={"error": error, "partial": result is not None})
    finally:
        tr.close()
        executor.drop_hold(run_id)
    full = evaluation.score(task, result, error)
    full["seconds"] = round(time.perf_counter() - started, 3)
    full["run_id"] = run_id
    full["error_detail"] = error_detail
    full["partial_result"] = bool(result and error)
    row = {"full": full}
    if result and not error and controls:
        before = result.evaluation.get("no_critic")
        if before:
            row["no_critic"] = evaluation.score(task, RunResult.model_validate(before))
            row["no_critic"]["control_note"] = "同一批论文、同一次首轮抽取，在执行 Critic 前保存的配对快照"
        if not mock and result.papers:
            try:
                baseline = await asyncio.wait_for(single_prompt(result), timeout=min(300, timeout))
                row["single_prompt"] = evaluation.score(task, baseline)
                (config.RUNS_DIR / f"{baseline.run_id}.json").write_text(baseline.model_dump_json(indent=2), encoding="utf-8")
            except Exception as exc:
                row["single_prompt"] = evaluation.score(task, None, type(exc).__name__)
    if output:
        (output / f"{task['id']}.json").write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"task": task["id"], "usable": full["usable_result"], "papers": full["papers"],
                      "claims": full["claims"], "located": full["claims_verified"], "seconds": full["seconds"], "error": error}), flush=True)
    return row


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--mock", action="store_true")
    ap.add_argument("--controls", action="store_true")
    ap.add_argument("--concurrency", type=int, default=2)
    ap.add_argument("--timeout", type=int, default=900)
    ap.add_argument("--output", type=Path)
    args = ap.parse_args()
    output = args.output or BASE / "evals/results" / ("v2-" + time.strftime("%Y%m%d-%H%M%S"))
    output.mkdir(parents=True, exist_ok=True)
    meta = {**evaluation.provenance(), "mock": args.mock, "controls": args.controls,
            "cache_condition": "真实网络与已有评测缓存混合，缓存命中逐轮记录，不宣称冷启动性能",
            "human_validation": "未完成独立人工标注，指标不表示语义正确率"}
    (output / "provenance.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    rows = await run_batch(TASKS[:args.limit], args.mock, controls=args.controls,
                           timeout=args.timeout, output=output, concurrency=args.concurrency)
    variants = {name: evaluation.aggregate([row.get(name, evaluation.score(TASKS[i], None, "control unavailable"))
                                          for i, row in enumerate(rows)])
                for name in ("full", "no_critic", "single_prompt") if name == "full" or args.controls}
    (output / "results.json").write_text(json.dumps({"provenance": meta, "variants": variants, "rows": rows}, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = ["# 最新版本配对评测", "", "人工正确率尚未标注；下列数字仅衡量产出和原文定位。", "",
             "| 流程 | 任务数 | 流程完成率 | 可用结果率 | 引句定位率 | 平均秒 | P95秒 |", "|---|---:|---:|---:|---:|---:|---:|"]
    for name, stats in variants.items():
        lines.append(f"| {name} | {stats['tasks']} | {stats['pipeline_completion_rate']:.1%} | {stats['usable_result_rate']:.1%} | {stats['microCcr']:.1%} | {stats['avgSeconds']} | {stats['p95Seconds']} |")
    lines += ["", "no_critic 使用同一次首轮结果快照；single_prompt 使用相同论文与同样的首轮文本预算，不进行定向补抽或 Critic。",
              "输出条数与任务耗时不同，不能仅以定位率判断流程优劣。失败任务保留在分母；全为背景材料时实验字段指标不适用。",
              "源码、模型、超时、缓存条件见 provenance.json；逐任务结果及失败原因见 results.json。"]
    (output / "report.md").write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps(variants), flush=True)


async def run_batch(tasks, mock=False, *, controls=False, timeout=900, output=None, concurrency=2):
    sem = asyncio.Semaphore(max(1, min(3, concurrency)))
    with llm.quota_scope() as quota:
        async def work(task):
            async with sem:
                if quota.error:
                    full = evaluation.score(task, None, "QuotaError")
                    full.update(error_detail=str(quota.error), skipped=True,
                                skip_reason="同批模型额度不足，未启动此任务", partial_result=False)
                    row = {"full": full}
                    if output:
                        (output / f"{task['id']}.json").write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8")
                    return row
                return await run_one(task, mock, controls=controls, timeout=timeout, output=output)
        return await asyncio.gather(*(work(task) for task in tasks))


if __name__ == "__main__":
    asyncio.run(main())
