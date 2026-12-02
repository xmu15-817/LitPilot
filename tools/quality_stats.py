"""Presence, quotation location and experiment attribution have separate denominators."""
from tools.attribution import confirmed_own, numbers, contains


def quality_stats(papers, fields):
    by_id = {f.paper_id: f for f in fields}
    eligible = [p for p in papers if
                (by_id[p.paper_id].paper_type if p.paper_id in by_id else p.paper_type) not in {"survey", "theory"}]
    selected = [by_id[p.paper_id] for p in eligible if p.paper_id in by_id]
    observations = [m for f in selected for m in f.metrics if m.name.strip() and numbers(m.value)]
    def present(f):
        return bool(f.method.strip() and f.dataset.strip() and any(m.name.strip() and numbers(m.value) for m in f.metrics))
    def located(f):
        return (present(f) and all(f.field_evidence.get(k) and f.field_evidence[k].status == "located" for k in ("method", "dataset"))
                and any(m.evidence.status == "located" and numbers(m.value) for m in f.metrics))
    n = len(eligible)
    counts = {"extracted": len(observations),
              "located": sum(m.evidence.level.value == "A" and all(contains(m.evidence.quote, n) for n in numbers(m.value)) for m in observations),
              "aligned": sum(m.evidence.status == "located" for m in observations),
              "origin_confirmed": sum(confirmed_own(m) for m in observations),
              "cited": sum(m.origin_version == 3 and m.origin_status == "confirmed" and m.result_origin == "cited_work" for m in observations),
              "pending": sum(not confirmed_own(m) and not (m.origin_version == 3 and m.origin_status == "confirmed" and m.result_origin == "cited_work") for m in observations)}
    return {"field_definition_version": 3, "field_papers_total": n,
            "background_papers": len(papers) - n,
            "field_completeness": sum(present(f) for f in selected) / n if n else 0.0,
            "field_location_rate": sum(located(f) for f in selected) / n if n else 0.0,
            "experiment_ready_rate": sum(located(f) and any(confirmed_own(m) for m in f.metrics) for f in selected) / n if n else 0.0,
            "metric_counts": counts}
