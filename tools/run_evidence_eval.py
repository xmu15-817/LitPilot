"""Evaluate a predeclared synthetic reference; no models or network."""
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from schema import Evidence, EvidenceLevel, Paper, PaperStatus
from tools.verify_citation import verify_citation


def evaluate():
    reference = json.loads((ROOT / "evals/evidence_reference.json").read_text(encoding="utf-8"))
    paper = Paper(paper_id="synthetic", title="Synthetic reference", status=PaperStatus.FETCHED)
    results = []
    for case in reference["cases"]:
        pages = case.get("pages") or [case["parts"][0] + case["gap_text"] * case["gap_repeat"] + case["parts"][1]]
        found = verify_citation(Evidence(evid_id=case["id"], paper_id="synthetic", claim_id="c", quote=case["quote"], level=EvidenceLevel.D), paper, pages)
        results.append({"id": case["id"], "expected": case["expected"], "actual": found.level.value,
                        "pass": found.level.value == case["expected"] and (not case.get("page") or found.page == case["page"])})
    return {"kind": reference["kind"], "note": reference["note"], "passed": sum(r["pass"] for r in results), "total": len(results), "cases": results}


if __name__ == "__main__":
    report = evaluate()
    output = ROOT / "evals/results/evidence-reference-v2.json"
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))
    raise SystemExit(0 if report["passed"] == report["total"] else 1)
