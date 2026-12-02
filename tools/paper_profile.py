"""Conservative metadata classification; a type label is not an absence claim."""
import re

from schema import MissingReason

TYPES = {"empirical", "survey", "theory", "dataset", "unknown"}
BACKGROUND = {"survey", "theory"}


def classify(title, abstract=""):
    title = title.casefold()
    text = title + " " + abstract.casefold()
    if re.search(r"\b(survey|systematic review|literature review|narrative review|comprehensive review|meta-analysis)\b|\ba review\b|综述|述评", title) or re.search(r"\b(we review|this (review|survey)|in this review)\b", abstract, re.I):
        return "survey", "题名显示综述/文献回顾；待全文核对"
    if re.search(r"\b(position paper|perspective|theoretical|fermi paradox|conceptual framework)\b|理论探讨", title):
        return "theory", "题名显示观点或理论讨论；待全文核对"
    if re.search(r"\b(dataset|corpus|benchmark)\b", title) and re.search(r"introduc|releas|present|construct|curat|new", text):
        return "dataset", "元数据提示数据集/基准论文；待全文核对"
    if re.search(r"\b(we evaluate|we test|experiments show|outperform|experimental results|achieves?)\b", text):
        return "empirical", "摘要提示原创实验或评测；待全文核对"
    return "unknown", "仅凭元数据不能确认论文类型"


def classify_paper(paper):
    if paper.paper_type == "unknown":
        paper.paper_type, paper.type_reason = classify(paper.title, paper.abstract)
    return paper


def missing_reasons(field, paper=None):
    """These describe extraction limitations, never that authors did not report something."""
    reasons = {}
    original = [m for m in field.metrics if m.result_origin == "own_experiment"]
    values = {"dataset": field.dataset, "metrics": field.metrics, "method": field.method}
    for name, value in values.items():
        if value:
            continue
        if field.source == "abstract" and paper and paper.status.value == "parse_failed":
            code, message = "parse_failed", "全文解析未成功，当前退回摘要，无法完整抽取实验字段"
        elif field.source == "abstract":
            code, message = "abstract_only", "当前仅有摘要，信息不足以建立完整实验记录"
        elif field.paper_type in BACKGROUND and name in {"dataset", "metrics"}:
            code, message = "paper_type_background", "按综述/理论材料整理；尚未建立作者原创实验记录，不等于作者未报告"
        elif field.supplement_status == "failed":
            code, message = "targeted_failed", "定向补抽未成功，原抽取结果已保留，可回原文核对"
        elif field.supplement_status == "no_passages":
            code, message = "no_target_passages", "本轮未定位到适合补抽的实验/评测片段，仍需人工核对全文"
        elif field.supplement_status == "completed":
            code, message = "context_incomplete", "已针对相关片段补抽，仍未确认完整信息；不能据此断言作者未报告"
        else:
            code, message = "not_extracted", "本轮尚未抽取完整，不能据此认定论文未报告"
        reasons[name] = MissingReason(code=code, message=message)
    if field.metrics and not original and field.paper_type not in BACKGROUND:
        reasons["metrics"] = MissingReason(code="origin_unconfirmed", message="数值已抽取；引用数值或归属待确认单独统计，不计为字段缺失，也不进入作者实验的直接比较")
    field.missing_reasons = reasons
    from tools.attribution import confirmed_own, numbers
    field.complete = bool(field.method.strip() and field.dataset.strip()
                          and any(m.name.strip() and numbers(m.value) for m in field.metrics))
    field.experiment_ready = (field.complete and
        all(field.field_evidence.get(k) and field.field_evidence[k].status == "located" for k in ("method", "dataset"))
        and any(confirmed_own(m) for m in field.metrics))
    field.completeness_version = 3
