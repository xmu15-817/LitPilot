"""Versioned evaluation: execution, useful output and human review stay separate."""
from datetime import datetime, timezone
import hashlib
import math
from pathlib import Path
import subprocess
import platform
from importlib.metadata import PackageNotFoundError, version

import config

VERSION = 3


def score(task, result, error=""):
    if result and result.processing_progress.get("partial") and not error:
        error = result.processing_progress.get("interruption") or "interrupted"
    papers = len(result.papers) if result else 0
    claims = result.claims if result else []
    fields = result.fields if result else []
    located = sum(c.level.value in {"A", "B"} and c.evidence.matching_version >= 2 for c in claims)
    by_id = {f.paper_id: f for f in fields}
    backgrounds = sum((by_id[p.paper_id].paper_type if p.paper_id in by_id else p.paper_type) in {"survey", "theory"}
                      for p in result.papers) if result else 0
    experimental = papers - backgrounds
    no_experiments = None if papers and backgrounds == papers else 0.0
    from tools.attribution import confirmed_own
    from tools.quality_stats import quality_stats
    quality = quality_stats(result.papers if result else [], fields)
    own = [m for f in fields if f.paper_type not in {"survey", "theory"} for m in f.metrics if confirmed_own(m)]
    grounded = own
    usable = bool(papers and located and not error)
    m = result.metrics if result else None
    return {
        "id": task["id"], "topic": task["topic"], "level": task.get("level"),
        "papers": papers, "fulltext": sum(p.status.value == "fetched" for p in result.papers) if result else 0,
        "claims": len(claims), "claims_verified": located,
        "cite_rate": located / len(claims) if claims else 0,
        "papers_with_claims": sum(any(c.paper_id == p.paper_id for c in claims) for p in result.papers) if result else 0,
        "papers_with_located_claims": len({c.paper_id for c in claims if c.level.value in {"A", "B"} and c.evidence.matching_version >= 2}),
        "dataset_rate": sum(bool(f.dataset) for f in fields if f.paper_type not in {"survey", "theory"}) / experimental if experimental else no_experiments,
        "metric_rate": sum(any(confirmed_own(x) for x in f.metrics)
                           for f in fields if f.paper_type not in {"survey", "theory"}) / experimental if experimental else no_experiments,
        "own_metric_count": len(own), "grounded_own_metric_count": len(grounded),
        "indirect_metric_count": sum(not confirmed_own(x) for f in fields for x in f.metrics),
        "field_completeness": quality["field_completeness"] if experimental else no_experiments,
        "field_location_rate": quality["field_location_rate"] if experimental else no_experiments,
        "experiment_ready_rate": quality["experiment_ready_rate"] if experimental else no_experiments,
        "metric_counts": quality["metric_counts"],
        "experimental_papers": experimental, "background_papers": backgrounds,
        "weak_claims": len(claims) - located,
        "retries": m.extract_retries if m else 0, "failures": m.failures if m else 0,
        "seconds": m.duration_s if m else 0, "paused_s": m.paused_s if m else 0,
        "llm_calls": m.llm_calls if m else 0, "cost_usd": m.cost_usd if m else 0,
        "pipeline_completed": bool(result and not error), "search_succeeded": bool(papers),
        "usable_result": usable, "ok": usable, "error": error,
        "human_correctness": None, "human_status": "pending_independent_review",
        "metric_definition_version": VERSION,
        "paper_ids": [p.paper_id for p in result.papers] if result else [],
        "cached_papers": sum(p.fetched_from_cache for p in result.papers) if result else 0,
        "source_errors": result.search_screening.get("source_errors", []) if result else [],
    }


def aggregate(rows):
    def mean(key):
        values = [r[key] for r in rows if r.get(key) is not None]
        return round(sum(values) / len(values), 4) if values else None
    times = sorted(r.get("seconds", 0) for r in rows)
    def percentile(p):
        return times[max(0, math.ceil(len(times) * p) - 1)] if times else None
    claims = sum(r["claims"] for r in rows)
    return {"metric_definition_version": VERSION, "tasks": len(rows),
            "pipeline_completion_rate": sum(r["pipeline_completed"] for r in rows) / len(rows) if rows else 0,
            "usable_result_rate": sum(r["usable_result"] for r in rows) / len(rows) if rows else 0,
            "microCcr": sum(r["claims_verified"] for r in rows) / claims if claims else 0,
            "avgFieldCompleteness": mean("field_completeness"), "avgMetricRate": mean("metric_rate"),
            "avgFieldLocationRate": mean("field_location_rate"), "avgExperimentReadyRate": mean("experiment_ready_rate"),
            "metric_counts": {k: sum(r.get("metric_counts", {}).get(k, 0) for r in rows)
                              for k in ("extracted", "located", "origin_confirmed", "cited", "pending")},
            "avgSeconds": mean("seconds"), "p50Seconds": percentile(.5), "p95Seconds": percentile(.95),
            "totalCostUsd": sum(r["cost_usd"] for r in rows),
            "human_correctness": None, "human_status": "pending_independent_review",
            "denominator_note": "失败任务保留在总体分母；全为背景材料时实验字段指标不适用。人工正确率未标注时不计算。"}


def claim_budget(result, maximum=2):
    result = result.model_copy(deep=True)
    counts, claims = {}, []
    for claim in result.claims:
        count = counts.get(claim.paper_id, 0)
        if count < maximum:
            claims.append(claim)
            counts[claim.paper_id] = count + 1
    result.claims = claims
    return result


def manual_summary(packets, key):
    from collections import defaultdict
    counts = defaultdict(lambda: {"reviewed": 0, "correct": 0, "pending": 0, "disagreements": 0})
    for packet in packets:
        bucket = counts[key[packet["packet_id"]]["variant"]]
        ratings = packet.get("ratings", [])
        people = {r.get("reviewer") for r in ratings if r.get("reviewer") and isinstance(r.get("correct"), bool)}
        if len(people) < 2:
            bucket["pending"] += 1
            continue
        labels = {r["correct"] for r in ratings if r.get("reviewer") in people and isinstance(r.get("correct"), bool)}
        if len(labels) > 1:
            bucket["disagreements"] += 1
            answer = packet.get("adjudicated_correct")
            if not isinstance(answer, bool):
                bucket["pending"] += 1
                continue
        else:
            answer = labels.pop()
        bucket["reviewed"] += 1
        bucket["correct"] += answer
    return {name: {**value, "correctness_on_reviewed_subset": value["correct"] / value["reviewed"] if value["reviewed"] else None,
                   "note": "仅为已独立复核的抽样子集；姓名由填写者声明，系统未验证身份或独立性。"} for name, value in counts.items()}


def provenance(root=None):
    root = Path(root or config.ROOT)
    def git(*args):
        try:
            return subprocess.check_output(["git", "-C", str(root), *args], stderr=subprocess.DEVNULL, text=True).strip()
        except (OSError, subprocess.CalledProcessError):
            return "unknown"
    digest = hashlib.sha256()
    names = sorted(set(git("ls-files").splitlines()) | set(git("ls-files", "--others", "--exclude-standard").splitlines()))
    for name in names:
        path = root / name
        if path.is_file() and path.suffix in {".py", ".js", ".html", ".css", ".cjs"} and not set(path.parts) & {"data", ".venv", ".packages"}:
            digest.update(name.encode())
            digest.update(path.read_bytes())
    packages = {}
    for name in ("pypdf", "fonttools", "httpx", "fastapi", "pydantic"):
        try:
            packages[name] = version(name)
        except PackageNotFoundError:
            packages[name] = "not installed"
    return {"generated_at": datetime.now(timezone.utc).isoformat(), "git_commit": git("rev-parse", "HEAD"),
            "working_tree_dirty": bool(git("status", "--porcelain")), "source_sha256": digest.hexdigest(),
            "model": config.DEEPSEEK_MODEL, "backup_model": config.DEEPSEEK_BACKUP_MODEL,
            "paper_limit": config.PAPER_LIMIT, "recent_years": config.RECENT_YEARS,
            "extract_char_budget": config.EXTRACT_CHAR_BUDGET,
            "timeouts": {"search": config.SEARCH_TIMEOUT_S, "model": config.LLM_TIMEOUT_S,
                         "download": config.FETCH_TIMEOUT_S, "parse": config.PARSE_TIMEOUT_S},
            "metric_definition_version": VERSION, "python": platform.python_version(), "packages": packages}
