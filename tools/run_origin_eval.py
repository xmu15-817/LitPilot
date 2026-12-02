"""Offline comparison against frozen regression labels, never human accuracy claims."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from schema import CellEvidence, ExtractedField, Metric, OriginEvidence, Paper, PaperStatus
from tools.cell_evidence import verify_cells
from tools.attribution import contains, numbers


def legacy_decision(metric, paper_type):
    """Frozen d655269 single-quote rule, including its known precision limitations."""
    text = metric.origin_evidence.quote
    own = re.search(r"\b(we|our|this study|this work)\b|本研究|我们", text, re.I)
    action = re.search(r"evaluat|experiment|achiev|test|measur|collect|train|result|propos|observ|report|\buse\b|实验|评测", text, re.I)
    cited = re.search(r"\bet al\b|reported by|according to|previous (study|work)|\[\d+\]", text, re.I)
    linked = any(contains(text, x) for x in (metric.name, metric.value, metric.dataset) if x)
    return "own_experiment" if (numbers(metric.value) and paper_type not in {"survey", "theory"}
        and metric.origin_evidence.status == "located" and own and action and not cited and linked) else "unknown"


def make_case(case):
    metric = Metric(name=case.get("name", "EM"), value=case.get("value", "80.1"),
                    dataset=case.get("dataset", "Natural Questions"), result_model=case.get("model", ""),
                    result_origin="own_experiment", evidence=CellEvidence(quote=case["quote"], table=case.get("table", "")),
                    origin_evidence=CellEvidence(quote=case.get("origin", ""), table=case.get("table", "")),
                    origin_chain=[OriginEvidence(role=x["role"], evidence=CellEvidence(quote=x["quote"])) for x in case.get("chain", [])])
    pages = case.get("pages", [case["quote"], case.get("origin", ""), *[x["quote"] for x in case.get("chain", [])]])
    paper = Paper(paper_id=case["id"], title="Regression excerpt", status=PaperStatus.FETCHED,
                  document_sha256=hashlib.sha256("\n".join(pages).encode()).hexdigest())
    field = ExtractedField(paper_id=paper.paper_id, paper_type=case.get("paper_type", "empirical"), metrics=[metric])
    return field, paper, pages


def evaluate(path=ROOT / "evals/origin_reference.json"):
    reference = json.loads(path.read_text(encoding="utf-8"))
    rows = []
    for case in reference["cases"]:
        field, paper, pages = make_case(case)
        verify_cells(field, paper, pages)
        metric = field.metrics[0]
        rows.append({"id": case["id"], "expected": case["expected"],
                     "before": legacy_decision(metric, field.paper_type), "after": metric.result_origin,
                     "status": metric.origin_status, "numeric_status": metric.evidence.status, "note": metric.origin_note})
    def summary(key):
        tp = sum(r[key] == r["expected"] == "own_experiment" for r in rows)
        fp = sum(r[key] == "own_experiment" and r["expected"] != "own_experiment" for r in rows)
        fn = sum(r[key] != "own_experiment" and r["expected"] == "own_experiment" for r in rows)
        return {"own_true_positive": tp, "own_false_positive": fp, "own_false_negative": fn,
                "own_precision": tp / (tp + fp) if tp + fp else None,
                "own_recall": tp / (tp + fn) if tp + fn else None,
                "pending": sum(r[key] == "unknown" for r in rows),
                "label_agreement": sum(r[key] == r["expected"] for r in rows) / len(rows)}
    return {"version": 3, "reference_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "scope": reference["scope"], "human_correctness": None,
            "before": summary("before"), "after": summary("after"), "cases": rows}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "evals/results/origin-reference-v3.json")
    args = parser.parse_args()
    report = evaluate()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes((json.dumps(report, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    print(json.dumps({k: report[k] for k in ("before", "after")}, ensure_ascii=False))
    sys.exit(0 if all(r["expected"] == r["after"] for r in report["cases"]) else 1)
