"""Complete the paired no-Critic branch and regenerate equal-output-budget comparisons."""
import argparse
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import config
import evaluation
import llm
import synth
from schema import RunResult


claim_budget = evaluation.claim_budget


async def finalize(folder, complete_synthesis=False):
    folder = Path(folder)
    report = json.loads((folder / "results.json").read_text(encoding="utf-8"))
    sem = asyncio.Semaphore(2)
    async def finish(row):
        async with sem:
            run_id = row["full"]["run_id"]
            path = config.RUNS_DIR / f"{run_id}.json"
            if not path.exists():
                return row
            full = RunResult.model_validate_json(path.read_text(encoding="utf-8"))
            task = {"id": row["full"]["id"], "topic": full.topic}
            prefix = full.evaluation.get("no_critic")
            variants = {"full": full}
            if prefix:
                before = RunResult.model_validate(prefix)
                row["no_critic_snapshot"] = row.get("no_critic_snapshot", row.get("no_critic"))
                completed_path = config.RUNS_DIR / f"{run_id}-no-critic.json"
                if completed_path.exists():
                    before = RunResult.model_validate_json(completed_path.read_text(encoding="utf-8"))
                elif complete_synthesis:
                    started = time.perf_counter()
                    with llm.usage_scope() as usage:
                        before.judgement = await asyncio.wait_for(synth.judgement(before.topic, before.table, before.claims,
                                                                                 mock=before.mock, history=full.memory_recall), timeout=180)
                        extra = llm.usage_of(usage)
                    before.metrics.duration_s += time.perf_counter() - started
                    before.metrics.llm_calls += extra["calls"]
                    before.metrics.cost_usd += extra["cost_usd"]
                    before.run_id = run_id + "-no-critic"
                    before.evaluation = {"control_note": "共享同次检索与首轮抽取，关闭 Critic 后实际执行最终归纳；首轮耗时与成本沿用快照，归纳部分实测。"}
                    before.finished_at = datetime.now(timezone.utc).isoformat()
                    completed_path.write_text(before.model_dump_json(indent=2), encoding="utf-8")
                variants["no_critic"] = before
            single = config.RUNS_DIR / f"{run_id}-single.json"
            if single.exists():
                variants["single_prompt"] = RunResult.model_validate_json(single.read_text(encoding="utf-8"))
            row["matched_claim_budget"] = {}
            for name, result in variants.items():
                scored = evaluation.score(task, result)
                if name == "full":
                    scored["seconds"] = row["full"]["seconds"]
                    scored["run_id"] = run_id
                row[name] = scored
                row["matched_claim_budget"][name] = evaluation.score(task, claim_budget(result))
            (folder / f"{task['id']}.json").write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps({"completed_control": task["id"]}), flush=True)
            return row
    rows = await asyncio.gather(*(finish(row) for row in report["rows"]))
    variants, matched = {}, {}
    for name in ("full", "no_critic", "single_prompt"):
        variants[name] = evaluation.aggregate([row.get(name) or evaluation.score({"id": str(i), "topic": "missing"}, None, "missing") for i, row in enumerate(rows)])
        matched[name] = evaluation.aggregate([row.get("matched_claim_budget", {}).get(name) or row.get(name) or
                                             evaluation.score({"id": str(i), "topic": "missing"}, None, "missing") for i, row in enumerate(rows)])
    report.update(rows=rows, variants=variants, matched_claim_budget=matched)
    report["final_audit"] = {**evaluation.provenance(), "note": "运行后补记依赖；期间未更换依赖。机器定位不代表语义正确，人工标注仍待完成。"}
    (folder / "results.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = ["# 本地真实任务配对评测", "", "20 条主题任务；人工正确率未标注。所有数字只衡量运行产出与引句定位。", "",
             "| 流程 | 任务 | 流程完成率 | 有定位结论的任务 | 引句定位率 | 平均秒 | P95秒 |", "|---|---:|---:|---:|---:|---:|---:|"]
    for name, stats in variants.items():
        lines.append(f"| {name} | {stats['tasks']} | {stats['pipeline_completion_rate']:.1%} | {stats['usable_result_rate']:.1%} | {stats['microCcr']:.1%} | {stats['avgSeconds']:.1f} | {stats['p95Seconds']:.1f} |")
    lines += ["", "## 相同每篇结论数量的定位比较", "", "预先按输出顺序取每篇前两条，不按核验等级挑选。单次问答本身要求每篇最多两条，完整流程通常生成更多结论。", "",
              "| 流程 | 每篇上限 | 定位率 | 有定位结论的任务 |", "|---|---:|---:|---:|"]
    for name, stats in matched.items():
        lines.append(f"| {name} | 2 | {stats['microCcr']:.1%} | {stats['usable_result_rate']:.1%} |")
    lines += ["", "## 解释边界", "",
              "- no_critic 共享相同的检索、下载、首轮抽取前缀，随后关闭 Critic 并实际执行最终归纳；前缀耗时和成本沿用实测快照。不是重新独立抽取的一轮。",
              "- single_prompt 是同一模型、同批论文、同样每篇文本预算的一次结构化批量问答，仍用同一核验器评分；不代表所有聊天产品。",
              "- 每篇前两条的比较只统一输出条数；完整流程消耗更多模型调用，不能据此宣称全方面更优。",
              "- 失败和无可用结果任务保留在总体分母；全为背景材料时实验字段指标不适用。",
              "- 字段齐全仅说明抽取记录完整；作者归属或独立证据不足时保留缺失，不制造指标。",
              "- 部分全文下载或解析未成功；本次环境缺少 fonttools，出现 CFF 字体提示。记录该环境限制，不把结果作为纯算法精度或冷启动性能。",
              "- 这不是独立人工正确率或真实学生试用结果。人工盲评包单独生成，两位复核者完成并处理分歧后才统计抽样正确率。",
              "- 仓库只收录代码与评测统计；PDF、人工批注和盲评原文包保留在本机。源码哈希、模型、时间、超时和依赖见 results.json/provenance.json。"]
    (folder / "report.md").write_text("\n".join(lines), encoding="utf-8")
    return variants


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    parser.add_argument("--complete-synthesis", action="store_true")
    args = parser.parse_args()
    asyncio.run(finalize(args.folder, args.complete_synthesis))
