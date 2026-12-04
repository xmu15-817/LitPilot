"""Tool 5/6 — build_table.

Deterministic, no model call. Lays the extracted fields side by side and attaches
the worst evidence level on that paper, because a comparison table is only worth
reading if the weak cell is visible next to the strong ones.

A row whose worst level is C or D may still be shown — it is marked as "未进入结论"
rather than hidden. Hiding it is what a chat assistant does; showing it is what a
research assistant does.
"""

from __future__ import annotations

from schema import (
    Claim, EvidenceLevel, ExtractedField, MissingReason, Paper, PaperStatus, TableRow,
)
from tools.comparisons import comparison_summary, shared_datasets

LEVEL_ORDER = [EvidenceLevel.A, EvidenceLevel.B, EvidenceLevel.C, EvidenceLevel.D]


def worst_level(claims: list[Claim]) -> EvidenceLevel:
    if not claims:
        return EvidenceLevel.D
    return max((c.level for c in claims), key=LEVEL_ORDER.index, default=EvidenceLevel.D)


def build_rows(
    papers: list[Paper],
    fields: dict[str, ExtractedField],
    claims: dict[str, list[Claim]],
) -> list[TableRow]:
    rows: list[TableRow] = []
    for paper in papers:
        field = fields.get(paper.paper_id)
        paper_claims = claims.get(paper.paper_id, [])
        # 没有任何结论 = 没有任何证据：按契约标 D（无出处），不借 C 的"仅摘要"语义
        # 把它抬高一级——抽取全失败的轮次不该在表里看起来像"核过摘要"。
        level = worst_level(paper_claims) if paper_claims else EvidenceLevel.D
        rows.append(
            TableRow(
                paper_id=paper.paper_id,
                title=paper.title,
                year=paper.year,
                venue=paper.venue,
                status=paper.status,
                task=field.task if field else "",
                method=field.method if field else "",
                dataset=field.dataset if field else "",
                metrics=list(field.metrics) if field else [],
                baseline=field.baseline if field else "",
                limitation=field.limitation if field else "",
                worst_level=level,
                source=field.source if field else "none",
                used_in_conclusion=level in (EvidenceLevel.A, EvidenceLevel.B),
                from_cache=paper.fetched_from_cache,
                field_evidence=dict(field.field_evidence) if field else {},
                paper_type=field.paper_type if field else paper.paper_type,
                type_reason=field.type_reason if field else paper.type_reason,
                review_scope=field.review_scope if field else "",
                taxonomy=field.taxonomy if field else "",
                key_findings=field.key_findings if field else "",
                literature_datasets=list(field.literature_datasets) if field else [],
                missing_reasons=dict(field.missing_reasons) if field else {
                    name: MissingReason(code="extraction_failed", message="本轮未生成抽取记录，请查看执行步骤中的失败原因并核对原文")
                    for name in ("method", "dataset", "metrics")},
                supplement_status=field.supplement_status if field else "not_needed",
            )
        )
    return rows


def compare_paragraph(rows: list[TableRow]) -> str:
    """The one paragraph a human would actually read. Deterministic, no model."""
    usable = [r for r in rows if r.used_in_conclusion]
    if not usable:
        return "本轮没有达到可引用等级的证据，无法生成对比结论。详见 trace 中的失败与降级记录。"
    methods = "；".join(f"{r.method}（{r.year}，{r.worst_level.value} 级）" for r in usable if r.method)
    datasets = shared_datasets(usable)
    return (
        f"本轮 {len(usable)} 篇论文的结论引句可定位（不代表结论语义已核验），抽取的方法包括：{methods}。"
        f"这些论文全部共同列出的数据集：{'、'.join(datasets[:6]) if datasets else '未识别到共同项'}。"
        f"{comparison_summary(rows)}"
        f"另有 {len(rows) - len(usable)} 篇因证据等级不足未进入结论。"
    )
