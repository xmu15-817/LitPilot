"""Frozen data contracts.

Every module exchanges only these shapes. This file is the coordination point:
once it stops changing, backend / frontend / docs can work in parallel.
If you need a new field, add it here first, then implement it.
"""

from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field


class PaperStatus(str, Enum):
    PENDING = "pending"
    FETCHED = "fetched"          # full text available
    PARSE_FAILED = "parse_failed"  # downloaded but text extraction failed
    SUMMARY_ONLY = "summary_only"  # download failed -> abstract only


class EvidenceLevel(str, Enum):
    """Quotation location only; not semantic correctness or per-cell verification."""

    A = "A"  # quote found verbatim in full text (after normalization)
    B = "B"  # fuzzy match, same paragraph, ratio >= 0.95
    C = "C"  # abstract only / could not be located
    D = "D"  # no source at all -> never used in conclusions


ELIGIBLE_LEVELS = {EvidenceLevel.A, EvidenceLevel.B}
PaperType = Literal["empirical", "survey", "theory", "dataset", "unknown"]


class Paper(BaseModel):
    paper_id: str
    title: str
    year: int | None = None
    venue: str | None = None
    comment: str = ""          # arXiv 的 arxiv:comment，常写 "Accepted at NeurIPS 2023"
    authors: list[str] = Field(default_factory=list)
    abstract: str = ""
    url: str = ""
    pdf_url: str = ""
    pdf_path: str | None = None
    status: PaperStatus = PaperStatus.PENDING
    fetched_from_cache: bool = False
    document_sha256: str = ""
    doi: str = ""
    paper_type: PaperType = "unknown"
    type_reason: str = "类型尚未确认"
    relevance_note: str = ""
    search_score: float = 0.0


class CellEvidence(BaseModel):
    quote: str = ""
    section: str = ""
    table: str = ""  # extracted locator hint; the server does not infer table geometry
    page: int | None = None
    level: EvidenceLevel = EvidenceLevel.D
    status: Literal["unverified", "located", "mismatch"] = "unverified"
    match_ratio: float = 0.0
    note: str = "尚未核验"
    document_sha256: str = ""
    matched_text: str = ""


class OriginEvidence(BaseModel):
    role: Literal["method", "setup", "result", "caption", "source"]
    evidence: CellEvidence = Field(default_factory=CellEvidence)


class Metric(BaseModel):
    name: str
    value: str
    dataset: str = ""
    split: str = ""
    protocol: str = ""
    metric_definition: str = ""
    setting: str = ""
    unit: str = ""
    evidence: CellEvidence = Field(default_factory=CellEvidence)
    context_evidence: dict[str, CellEvidence] = Field(default_factory=dict)
    result_origin: Literal["own_experiment", "cited_work", "unknown"] = "unknown"
    cited_source: str = ""
    origin_evidence: CellEvidence = Field(default_factory=CellEvidence)
    result_model: str = ""  # exact subject label, not a translated method description
    proposed_origin: Literal["own_experiment", "cited_work", "unknown"] = "unknown"
    origin_chain: list[OriginEvidence] = Field(default_factory=list)
    origin_status: Literal["pending", "confirmed", "conflict"] = "pending"
    origin_note: str = "归属尚未核验"
    origin_version: int = 0
    numeric_quote_located: bool = False


class MissingReason(BaseModel):
    code: Literal["abstract_only", "paper_type_background", "context_incomplete", "no_target_passages",
                  "targeted_failed", "not_extracted", "origin_unconfirmed", "parse_failed", "extraction_failed"]
    message: str


class ExtractedField(BaseModel):
    """One row's worth of structured content, plus what it was derived from."""

    paper_id: str
    task: str = ""
    method: str = ""
    dataset: str = ""
    metrics: list[Metric] = Field(default_factory=list)
    baseline: str = ""
    limitation: str = ""
    source: str = "full_text"  # full_text | abstract
    complete: bool = False  # raw method + dataset + numeric observations present
    experiment_ready: bool = False  # independently located fields and attributed results
    completeness_version: int = 0
    field_evidence: dict[str, CellEvidence] = Field(default_factory=dict)
    paper_type: PaperType = "unknown"
    type_reason: str = "类型尚未确认"
    review_scope: str = ""
    taxonomy: str = ""
    key_findings: str = ""
    literature_datasets: list[str] = Field(default_factory=list)
    missing_reasons: dict[str, MissingReason] = Field(default_factory=dict)
    supplement_status: Literal["not_needed", "completed", "no_passages", "failed", "abstract_only"] = "not_needed"
    targeted_passages: list[dict] = Field(default_factory=list)
    supplement_gaps: list[dict] = Field(default_factory=list)
    extraction_chars: int = 0


class Evidence(BaseModel):
    evid_id: str
    paper_id: str
    claim_id: str
    quote: str
    level: EvidenceLevel
    page: int | None = None
    char_start: int | None = None
    char_end: int | None = None
    match_ratio: float = 0.0
    note: str = ""
    matched_text: str = ""
    matching_version: int = 0


class Claim(BaseModel):
    claim_id: str
    paper_id: str
    text: str
    section: str = ""
    evidence: Evidence | None = None

    @property
    def level(self) -> EvidenceLevel:
        return self.evidence.level if self.evidence else EvidenceLevel.D


class TableRow(BaseModel):
    """One comparison-table row.

    ``task`` / ``limitation`` / ``venue`` are carried through on purpose: the
    extraction step produces them, and an earlier version dropped them silently
    because this model did not declare them (pydantic ignores unknown kwargs).
    """

    paper_id: str
    title: str
    year: int | None = None
    venue: str | None = None
    task: str = ""
    method: str = ""
    dataset: str = ""
    metrics: list[Metric] = Field(default_factory=list)
    baseline: str = ""
    limitation: str = ""
    worst_level: EvidenceLevel = EvidenceLevel.D
    status: PaperStatus = PaperStatus.PENDING
    source: str = "full_text"
    origin: str = ""          # 空 = 检索所得；"用户上传" = 用户自己传的那篇
    used_in_conclusion: bool = False  # legacy claim-location eligibility; cells require their own evidence
    from_cache: bool = False
    scope_role: Literal["direct", "background"] = "direct"
    scope_note: str = ""
    field_evidence: dict[str, CellEvidence] = Field(default_factory=dict)
    paper_type: PaperType = "unknown"
    type_reason: str = "类型尚未确认"
    review_scope: str = ""
    taxonomy: str = ""
    key_findings: str = ""
    literature_datasets: list[str] = Field(default_factory=list)
    missing_reasons: dict[str, MissingReason] = Field(default_factory=dict)
    supplement_status: str = "not_needed"


class ComparisonCheck(BaseModel):
    paper_ids: list[str]
    metric: str
    status: Literal["needs_review", "not_comparable", "conditions_match"]
    reasons: list[str] = Field(default_factory=list)
    conditions: dict[str, list[str]] = Field(default_factory=dict)


class ResearchIdea(BaseModel):
    question: str
    experiment: str
    paper_ids: list[str]
    basis: str
    verification_steps: list[str]
    status: Literal["unverified"] = "unverified"


class Metrics(BaseModel):
    # CCR is claim-level: verified claims / total claims. It says nothing about
    # the papers that produced no claim at all (extraction failed), so
    # papers_with_claims / papers_total is reported next to it — a 100% CCR on
    # 2/5 papers must not read like a 100% CCR on the whole run.
    ccr: float = 0.0
    claims_total: int = 0
    claims_verified: int = 0
    papers_with_claims: int = 0
    # complete / papers_total (NOT complete / papers-that-produced-a-field):
    # a paper whose extraction failed is a missing row, not a neutral one.
    field_completeness: float = 0.0
    field_definition_version: int = 0  # 3 separates presence, location and attribution
    field_location_rate: float = 0.0
    experiment_ready_rate: float = 0.0
    metric_counts: dict[str, int] = Field(default_factory=dict)
    field_papers_total: int | None = None  # legacy reports did not distinguish background papers
    background_papers: int = 0
    level_dist: dict[str, int] = Field(default_factory=dict)
    extract_retries: int = 0
    failures: int = 0
    failures_visible: int = 0
    papers_total: int = 0
    duration_s: float = 0.0       # wall clock minus demo pauses
    paused_s: float = 0.0         # the beats added so the live trace stays readable
    # 这一轮花了多少钱。演示时被问"跑一次多少钱"就靠这三个数回答，
    # 别用拍脑袋的估算——LLM 调用次数、token 数、按官方价的美元数都是实测。
    llm_calls: int = 0
    # 其中有几次是走备用端点完成的（主供应商挂了才会 >0，见 llm.targets）。
    # 单独记，是因为"这一轮换了源"必须能从结果里看出来，而不是只活在日志里。
    backup_calls: int = 0
    llm_tokens: int = 0
    cost_usd: float = 0.0


class Judgement(BaseModel):
    """研究判断：从对比表归纳出来的三段话，不是第二个模型的自由发挥。

    每条都必须能落回表里的某几篇论文；生成失败的兜底规则写在 synth.py 里，
    source 字段说明这次是模型写的还是规则写的——演示时被问到要能立刻回答。
    """

    consensus: list[str] = Field(default_factory=list)
    divergence: list[str] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    followups: list[str] = Field(default_factory=list)
    # 开题灵感：比 followups 更具体一步——"拿这几篇的哪个空缺，做一个什么样的实验"。
    # 仍然受同一条纪律约束：只能从表里的论文与空白推出来，不能引入表外知识。
    inspiration: list[str] = Field(default_factory=list)
    source: str = "rule"  # rule | llm
    scope_note: str = "仅描述本轮材料；材料缺口不代表领域研究空白，候选方向尚未验证新颖性。"
    research_ideas: list[ResearchIdea] = Field(default_factory=list)
    scope_version: int = 0  # legacy reports have not passed the new scope boundary
    beginner_summary: dict = Field(default_factory=dict)


class RunResult(BaseModel):
    run_id: str
    topic: str
    mock: bool
    plan: list[dict] = Field(default_factory=list)
    papers: list[Paper] = Field(default_factory=list)
    fields: list[ExtractedField] = Field(default_factory=list)
    claims: list[Claim] = Field(default_factory=list)
    table: list[TableRow] = Field(default_factory=list)
    judgement: Judgement = Field(default_factory=Judgement)
    # 同主题历史运行里召回的记忆条目（只读展示，不参与结论生成）
    memory_recall: list[dict] = Field(default_factory=list)
    metrics: Metrics = Field(default_factory=Metrics)
    started_at: str = ""
    finished_at: str = ""
    timings: list[dict] = Field(default_factory=list)
    comparisons: list[ComparisonCheck] = Field(default_factory=list)
    search_screening: dict = Field(default_factory=dict)
    review_mode: Literal["overview", "empirical"] = "overview"
    research_brief: dict = Field(default_factory=dict)
    include_foundations: bool = False
    evaluation: dict = Field(default_factory=dict)
    topic_map: dict = Field(default_factory=dict)
    coverage: dict = Field(default_factory=dict)
    search_topic: str = ""
    search_queries: list[str] = Field(default_factory=list)
    recent_years: int | None = None
    requested_limit: int = 5
    recovery: dict = Field(default_factory=dict)
    scope_history: list[dict] = Field(default_factory=list)
    execution_budget: dict = Field(default_factory=dict)
    processing_progress: dict = Field(default_factory=dict)
    paper_scopes: dict[str, dict] = Field(default_factory=dict)


class TraceEvent(BaseModel):
    seq: int
    ts: str
    run_id: str
    node: str          # planner | search | fetch | parse | extract | table | critic | done
    tool: str = ""     # one of the six tool names, when applicable
    status: str = "ok"  # ok | warn | error | retry
    title: str = ""
    detail: dict = Field(default_factory=dict)
    decision: str = ""

# ---------- 论文核对（Paper Source Verifier） ----------
# 与 RunResult 分开：核对是"对外部来源的取证"，不产出综述结论。
# 判定标签沿用内部核对脚本的六个，外加 SELF（本文自身实验数据，不适用外部核对）。

class ClaimVerdict(str, Enum):
    VERIFIED = "VERIFIED"          # 来源可访问且原文含该数值，口径一致
    MISMATCH = "MISMATCH"          # 来源可访问，但数值/单位/年份对不上（超容差）
    MISATTRIBUTED = "MISATTRIBUTED"  # 来源存在，但其中并无该数据，或实际出自别处
    NOT_FOUND = "NOT_FOUND"        # 多轮检索没找到；只陈述检索范围，不等于"不存在"
    UNVERIFIABLE = "UNVERIFIABLE"  # 付费墙/仅摘要/来源描述模糊/链接失效
    SUSPECT = "SUSPECT"            # 明显异常（DOI 格式坏、卷期页不存在），待人工复核
    SELF = "SELF"                  # 本文自己的实验结果，不需要外部来源

VERDICT_LABELS = {
    "VERIFIED": "已核实",
    "MISMATCH": "数值不一致",
    "MISATTRIBUTED": "归因错误",
    "NOT_FOUND": "未检索到",
    "UNVERIFIABLE": "无法验证",
    "SUSPECT": "存疑待复核",
    "SELF": "本文数据",
}


class ClaimCheck(BaseModel):
    id: str
    quote: str                       # 原文逐字摘录，禁止改写
    location: str = ""
    numbers: list[str] = Field(default_factory=list)
    source_hint: str = ""
    claim_type: str = "statistic"    # statistic | dataset | reference | figure_table | background
    source_title: str = ""
    source_url: str = ""
    doi: str = ""
    arxiv: str = ""
    checks: dict[str, str] = Field(default_factory=dict)  # D1..D5 -> 结论
    verdict: ClaimVerdict = ClaimVerdict.UNVERIFIABLE
    confidence: str = "低"           # 高 / 中 / 低
    evidence: list[dict] = Field(default_factory=list)
    action: str = ""


class VerifyReport(BaseModel):
    id: str
    created_at: str = ""
    kind: str = "text"               # arxiv | text | run
    source_title: str = ""
    source_url: str = ""
    claims_total: int = 0
    counts: dict[str, int] = Field(default_factory=dict)
    claims: list[ClaimCheck] = Field(default_factory=list)
    log: list[dict] = Field(default_factory=list)   # 检索日志：渠道 / 检索式 / 结果 / 日期
    limits: list[str] = Field(default_factory=list)
