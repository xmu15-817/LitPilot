"""Conservative comparison checks: missing metadata never implies equivalence."""
from itertools import combinations
import re

from schema import ComparisonCheck
from tools.cell_evidence import CONDITIONS, CONDITION_LABELS


def _norm(value):
    return " ".join(value.casefold().split())


def shared_datasets(rows):
    if len(rows) < 2:
        return []
    sets, labels = [], {}
    for row in rows:
        values = {}
        for text in re.split(r"[,，、;；]", row.dataset):
            text = text.strip()
            if text and text not in ("未报告", "未抽取到", "未知"):
                values[_norm(text)] = text
        labels.update(values)
        sets.append(set(values))
    return [labels[key] for key in sorted(set.intersection(*sets))]


def compare_metrics(rows):
    checks = []
    for left, right in combinations(rows, 2):
        if left.paper_type in {"survey", "theory"} or right.paper_type in {"survey", "theory"}:
            continue
        for a in left.metrics:
            for b in right.metrics:
                if not a.name.strip() or _norm(a.name) != _norm(b.name):
                    continue
                missing, differences, conditions = [], [], {}
                if any(m.result_origin != "own_experiment" or m.origin_evidence.status != "located" for m in (a, b)):
                    missing.append("包含引用成果或归属未确认的数值，不纳入作者原创实验的直接比较")
                for name in CONDITIONS:
                    x, y = getattr(a, name).strip(), getattr(b, name).strip()
                    label = CONDITION_LABELS[name]
                    conditions[name] = [x, y]
                    if not x or not y:
                        missing.append(f"{label}未抽取完整")
                    elif _norm(x) != _norm(y):
                        differences.append(f"{label}的抽取值不同：{x} / {y}")
                    for metric in (a, b):
                        evidence = metric.context_evidence.get(name)
                        if getattr(metric, name) and (not evidence or evidence.status != "located"):
                            missing.append(f"{label}缺少已定位的独立原文")
                            break
                if a.evidence.status != "located" or b.evidence.status != "located":
                    missing.append("至少一个指标数值尚未完成原文定位")
                if differences:
                    status, reasons = "not_comparable", differences + missing
                elif missing:
                    status, reasons = "needs_review", missing
                else:
                    status, reasons = "conditions_match", ["已抽取条件一致，仍需人工确认实验语境；不自动得出优劣结论"]
                checks.append(ComparisonCheck(paper_ids=[left.paper_id, right.paper_id], metric=a.name,
                                              status=status, reasons=list(dict.fromkeys(reasons)),
                                              conditions=conditions))
    return checks


def comparison_summary(rows):
    checks = compare_metrics(rows)
    if not checks:
        return "本轮未形成跨论文的同名指标对；不能据此作数值优劣判断。"
    different = sum(c.status == "not_comparable" for c in checks)
    incomplete = sum(c.status == "needs_review" for c in checks)
    same = len(checks) - different - incomplete
    return (f"同名指标检查：{different} 组抽取条件不一致、{incomplete} 组条件或证据不完整、"
            f"{same} 组已抽取条件一致；所有跨论文数值比较仍需人工核对实验语境。")
