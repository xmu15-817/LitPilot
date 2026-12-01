"""Locate cell-specific quotations; never promote quote location into semantic truth."""
import re

from schema import CellEvidence, Evidence, EvidenceLevel, ExtractedField, Paper
from tools.verify_citation import normalize, verify_citation

CONDITIONS = ("dataset", "split", "protocol", "metric_definition", "setting", "unit")
CONDITION_LABELS = {"dataset": "数据集", "split": "数据划分", "protocol": "评测协议",
                    "metric_definition": "指标定义", "setting": "训练/推理设置", "unit": "单位/量纲"}


def _contains(text, value):
    value = normalize(value)
    if not value:
        return False
    prefix = r"(?<![\w.])" if value[0].isalnum() or value[0] in "+-" else ""
    suffix = r"(?!\w|\.\d)" if value[-1].isalnum() else ""
    return re.search(prefix + re.escape(value) + suffix, normalize(text)) is not None


def locate(evidence: CellEvidence, paper: Paper, pages, *, required=()) -> CellEvidence:
    cell = evidence.model_copy(deep=True)
    # Pages, levels and document identities provided by a model/client are never trusted.
    cell.page = None
    cell.status = "unverified"
    cell.document_sha256 = paper.document_sha256
    located = verify_citation(Evidence(evid_id="cell", paper_id=paper.paper_id, claim_id="cell",
                                      quote=cell.quote, level=EvidenceLevel.D), paper, pages)
    cell.level, cell.match_ratio, cell.note = located.level, located.match_ratio, located.note
    if located.level != EvidenceLevel.A:
        cell.note += "；该单元格尚未完成逐字定位"
        return cell
    cell.page = located.page
    missing = [value for value in required if value and not _contains(cell.quote, value)]
    if missing:
        cell.status = "mismatch"
        cell.note = ("引句可定位，尚未逐字对齐的项：" + "、".join(missing)
                     + "；可能涉及指标别名或数值格式，须人工复核，不能据此判定数值错误")
        return cell
    cell.status = "located"
    cell.note = "该单元格引句已逐字定位；含义、对象及实验语境仍需人工复核"
    return cell


def verify_cells(field: ExtractedField, paper: Paper, pages) -> None:
    for name in ("task", "method", "dataset", "baseline", "limitation"):
        raw = field.field_evidence.get(name, CellEvidence())
        field.field_evidence[name] = locate(raw, paper, pages)
    for metric in field.metrics:
        numbers = re.findall(r"(?<![\w.])[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?(?![\w.])", metric.value)
        required = [metric.name, *numbers] if numbers else [metric.name, metric.value]
        metric.evidence = locate(metric.evidence, paper, pages, required=required)
        for name in CONDITIONS:
            evidence = metric.context_evidence.get(name, CellEvidence())
            metric.context_evidence[name] = locate(evidence, paper, pages,
                                                  required=[getattr(metric, name)])
            if not getattr(metric, name):
                metric.context_evidence[name].status = "unverified"
                metric.context_evidence[name].note = "本轮未抽取到该条件，不等于论文未报告"


def metric_summary(metric) -> str:
    label = "数值引句已定位，语境待复核" if metric.evidence.status == "located" else "尚未核验"
    return f"{metric.name}={metric.value}（{label}）"
