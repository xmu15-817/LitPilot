"""Conservative, repeatable attribution from located, subject-linked prose.

This is a machine evidence decision, not human semantic verification. Table hints
alone are not row geometry. Citing a method is not borrowing its numeric results.
"""
import re

from tools.verify_citation import normalize

VERSION = 3
OWN = re.compile(r"\b(we|our|this study|this work|this paper)\b|本研究|我们", re.I)
ACTION = re.compile(r"evaluat|experiment|achiev|test|measur|collect|train|result|propos|present|introduc|develop|observ|report|\buse\b|rerun|reimplement|实验|评测", re.I)
RESULT = re.compile(r"achiev|obtain|scor|yield|report|reach|accuracy is|\b(?:EM|F1)\s+(?:is|of)\b|达到|取得", re.I)
BORROWED = re.compile(r"(?:results?|scores?|numbers?|values?).{0,65}(?:taken|copied|quoted|obtained|reported).{0,35}(?:from|by)|(?:according to|reported by)|\bet al\.?\s*(?:\[\d+\])?\s*(?:achiev|report)|\b[\w-]+\s*\[\d+\]\s*(?:achiev|report)|引用.{0,15}(?:数值|结果)", re.I)
RERUN = re.compile(r"\bwe\b.{0,60}(?:reimplement|re-run|rerun|reproduce|evaluat|train|test)|\bour reimplementation\b|我们.{0,25}(?:复现|重跑|评测)", re.I)
NEGATED = re.compile(r"\b(?:do not|did not|never|not|without)\b.{0,30}(?:evaluat|run|train|test|reimplement|reproduce|report|achiev|obtain)|未(?:进行|复现|评测)|没有.{0,10}(?:实验|评测)", re.I)


def contains(text, value):
    value = normalize(value)
    if not value:
        return False
    prefix = r"(?<![\w.])" if value[0].isalnum() or value[0] in "+-" else ""
    suffix = r"(?!\w|\.\d)" if value[-1].isalnum() else ""
    return re.search(prefix + re.escape(value) + suffix, normalize(text)) is not None


def numbers(value):
    return re.findall(r"(?<![\w.])[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?(?![\w.])", value)


def confirmed_own(metric):
    return (metric.origin_version == VERSION and metric.origin_status == "confirmed"
            and metric.result_origin == "own_experiment" and metric.evidence.status == "located")


def decide(metric, paper_type):
    # Preserve the hypothesis across repeated verification and supplementary merges.
    if metric.origin_version == 0 and metric.proposed_origin == "unknown":
        metric.proposed_origin = metric.result_origin
    metric.origin_version = VERSION
    metric.result_origin, metric.origin_status = "unknown", "pending"
    metric.origin_note = "保留已抽取数值；尚缺与该结果对象相连的归属依据"
    if paper_type in {"survey", "theory"} or not numbers(metric.value):
        return
    numeric = metric.evidence
    if numeric.status != "located":
        metric.origin_note = "数值引句尚未逐字对齐，先补充数值证据"
        return
    if NEGATED.search(numeric.quote):
        metric.origin_note = "数值引句含实验或报告的否定表述，保留待确认，不作为肯定实验结果"
        return
    located = [("legacy", metric.origin_evidence)] + [(x.role, x.evidence) for x in metric.origin_chain]
    located = [(role, ev) for role, ev in located if ev.status == "located"]
    ns = numbers(metric.value)
    def specific(text):
        return contains(text, metric.name) and all(contains(text, n) for n in ns)
    def subject(text):
        # A generic word, metric name or dataset alone cannot connect experiments.
        label = metric.result_model.strip()
        return (len(label) >= 3 and label.casefold() not in
                {"model", "baseline", "method", "our model", "模型", metric.name.casefold(), metric.dataset.casefold()}
                and contains(text, label))
    # An explicit borrowed-results statement wins over generic "we report".
    borrowed = [(role, ev) for role, ev in located
                if BORROWED.search(ev.quote) and (specific(ev.quote) or
                   (subject(ev.quote) and subject(numeric.quote) and role == "source"))]
    direct_borrowed = BORROWED.search(numeric.quote)
    rerun = [ev for _, ev in located if RERUN.search(ev.quote) and not NEGATED.search(ev.quote)
             and not BORROWED.search(ev.quote) and subject(ev.quote) and subject(numeric.quote)]
    if borrowed and rerun and not direct_borrowed:
        metric.origin_status = "conflict"
        metric.origin_note = "同一对象同时有本文重跑和引用数值的证据，保留冲突，需核对具体实验行"
        return
    if borrowed or direct_borrowed:
        metric.result_origin = "cited_work"
        metric.origin_status = "confirmed"
        metric.origin_note = "已定位明确引用数值的语句；不计为本文重跑的实验"
        return
    if metric.proposed_origin == "cited_work":
        metric.origin_note = "模型标注为引用数值，仍需补充明确的数值来源证据"
        return
    owned = []
    for role, ev in located:
        text = ev.quote
        if not OWN.search(text) or not ACTION.search(text) or NEGATED.search(text) or BORROWED.search(text):
            continue
        # "Smith et al. achieved ..." is about their result. A method citation
        # in an explicit rerun statement is allowed, but never proves a table row.
        if specific(text) and (not metric.result_model or (subject(text) and subject(numeric.quote))):
            owned.append(ev)
        elif subject(text) and subject(numeric.quote) and RESULT.search(numeric.quote):
            owned.append(ev)
    if owned:
        metric.result_origin, metric.origin_status = "own_experiment", "confirmed"
        metric.origin_note = "已定位作者实验陈述及同一结果对象的数值依据；解释与可比性仍需复核"
    elif any(ev.table for _, ev in located) or numeric.table:
        metric.origin_note = "已保留表号与数值；尚缺可信的模型行列对应或正文交叉说明，不凭表号确认归属"
