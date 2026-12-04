"""Executor + Critic: the loop that actually runs a review.

Order is fixed by the design document:

    plan -> search -> (fetch, parse, extract, verify) x N -> table -> critic -> table -> metrics

The Critic is not a second model call. It is a rule: *any claim that is not backed by
locatable full text gets its paper re-fetched and re-extracted once, and if it still
fails it is marked and excluded.* Making it a rule instead of an opinion is what lets
you state the failure rate in the report.
"""

from __future__ import annotations

import asyncio
import time
import copy
import hashlib
from pathlib import Path
from dataclasses import dataclass, field
from datetime import datetime

import config
import perf
import errors
import hitl
import llm
import memory
import mockdata
import planner
import synth
import exploration
import recovery
from schema import (
    Claim, EvidenceLevel, ExtractedField, Judgement, Metrics, Paper, PaperStatus, RunResult,
    TableRow,
)
from tools import build_rows, compare_paragraph, ccr, fetch_pdf, parse_sections
from tools import extract_claims, search_papers, verify_citation
from tools.base import ToolError
from tools.cell_evidence import verify_cells
from tools.extract_claims import _merge_supplement
from tools.comparisons import compare_metrics
from tools.paper_profile import missing_reasons
from tools.verify_citation import normalize
from trace import Trace

LEVELS = ["A", "B", "C", "D"]


@dataclass
class State:
    topic: str
    mock: bool
    inject_fault: bool
    review_mode: str = "overview"
    papers: list[Paper] = field(default_factory=list)
    pages: dict[str, list[str]] = field(default_factory=dict)
    sections: dict[str, list[dict]] = field(default_factory=dict)
    fields: dict[str, ExtractedField] = field(default_factory=dict)
    claims: dict[str, list[Claim]] = field(default_factory=dict)
    rows: list[TableRow] = field(default_factory=list)
    failures: int = 0
    retries: int = 0
    # 用户上传的论文 id：建表时给这些行打上"用户上传"的来源标记
    uploads: set[str] = field(default_factory=set)
    # 暂停闸门：set=正常跑，clear=用户点了「暂停任务」，执行流会在下一个检查点停住
    hold: asyncio.Event | None = None
    research_brief: dict = field(default_factory=dict)
    include_foundations: bool = False
    recent_years: int | None = None
    topic_map: dict = field(default_factory=dict)
    coverage: dict = field(default_factory=dict)
    unrecoverable_fetch: set[str] = field(default_factory=set)
    evaluation: dict = field(default_factory=dict)
    reused: set[str] = field(default_factory=set)
    paper_scopes: dict = field(default_factory=dict)
    scope_history: list = field(default_factory=list)
    search_failure: dict = field(default_factory=dict)
    requested_limit: int = 5
    search_topic: str = ""
    search_queries: list = field(default_factory=list)
    deadline: float | None = None
    budget_limits: list[str] = field(default_factory=list)
    budget_call_active: bool = False
    time_budget_s: float | None = None
    completed_papers: set[str] = field(default_factory=set)

    def all_claims(self) -> list[Claim]:
        ids = dict.fromkeys(p.paper_id for p in self.papers)
        return [c for pid in ids for c in self.claims.get(pid, [])]


# 每轮一个闸门。放在模块级是为了让 /api/runs/{id}/pause|resume 能按 run_id 找到它。
HOLDS: dict[str, asyncio.Event] = {}


def hold_for(run_id: str) -> asyncio.Event:
    ev = HOLDS.get(run_id)
    if ev is None:
        ev = asyncio.Event()
        ev.set()
        HOLDS[run_id] = ev
    return ev


def pause(run_id: str) -> bool:
    """暂停：清掉闸门。已经在跑的步骤会跑完这一段，然后在检查点停住。"""
    ev = HOLDS.get(run_id)
    if ev is None or not ev.is_set():
        return False
    ev.clear()
    return True


def resume(run_id: str) -> bool:
    ev = HOLDS.get(run_id)
    if ev is None or ev.is_set():
        return False
    ev.set()
    return True


def drop_hold(run_id: str) -> None:
    HOLDS.pop(run_id, None)


async def _hold_point(st: State, tr: Trace) -> None:
    """检查点：暂停时在这里停住，并让 trace 说明"是用户停的"。

    只在阶段边界上等，不在一次工具调用中间打断——半途中断会留下写了一半的 PDF/缓存，
    比多跑一步更糟。
    """
    llm.check_quota()
    hold = st.hold
    if hold is None or hold.is_set():
        return
    tr.emit("planner", "已暂停：等你点「继续任务」", status="wait",
            decision="暂停不消耗额度，已完成的中间结果都还在；点「结束任务」则保留 trace 直接收尾")
    waiting = time.monotonic()
    await hold.wait()
    if st.deadline is not None and not st.budget_call_active:
        st.deadline += time.monotonic() - waiting
    tr.emit("planner", "继续运行", status="info", decision="从暂停的那个检查点接着跑")


def _short(title: str, n: int = 46) -> str:
    return title if len(title) <= n else title[: n - 1] + "…"


async def _budget_call(st, tr, node, label, call, seconds, reserve=20):
    if st.time_budget_s is None:
        # Run mode keeps each tool's request timeout, without a whole-stage cutoff.
        return await call
    seconds *= max(1, st.time_budget_s / 225)
    task = asyncio.create_task(call)
    end = time.monotonic() + seconds
    previous_tick = time.monotonic()
    was_paused = False
    st.budget_call_active = True
    try:
        while True:
            now = time.monotonic()
            is_paused = st.hold is not None and not st.hold.is_set()
            if was_paused or is_paused:
                paused = now - previous_tick
                end += paused
                if st.deadline is not None:
                    st.deadline += paused
            previous_tick = now
            was_paused = is_paused
            remaining = min(end - now, st.deadline - now - reserve) if st.deadline is not None else end - now
            if remaining <= 0:
                raise asyncio.TimeoutError
            done, _ = await asyncio.wait({task}, timeout=min(.25, remaining))
            if done:
                return task.result()
    except asyncio.TimeoutError as exc:
        st.budget_limits.append(label)
        tr.emit(node, f"{label}达到时间预算，保留已有材料继续收尾", status="warn",
                detail={"time_budget_s": seconds, "partial": True})
        raise ToolError(label, "达到时间预算，部分材料仍待处理", retryable=False, code="time_budget") from exc
    finally:
        st.budget_call_active = False
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def _level_counts(claims: list[Claim]) -> dict[str, int]:
    d = {k: 0 for k in LEVELS}
    for c in claims:
        d[c.level.value] += 1
    return d


async def _first_pass_paper(st: State, tr: Trace, paper: Paper, index: int) -> None:
    """fetch -> parse -> extract -> verify for one paper. Failures degrade, never raise."""
    tag = _short(paper.title)
    fault = st.inject_fault and index == 2  # the third paper times out, once

    # 大 PDF 在慢网下可能下载几分钟，而超时只是"空闲"超时——先给一行可见的
    # "取全文中"，否则这段时间界面看起来像卡死。
    tr.emit("fetch", f"《{tag}》取全文中…（在线下载或读本地缓存）", tool="fetch_pdf", status="info",
            detail={"paper_id": paper.paper_id})
    try:
        await fetch_pdf(paper, mock=st.mock, fault=fault)
        tr.emit(
            "fetch", f"《{tag}》全文就绪", tool="fetch_pdf", status="ok",
            detail={
                "paper_id": paper.paper_id,
                "from_cache": paper.fetched_from_cache,
                "page_hint": "本地缓存" if paper.fetched_from_cache else "在线下载",
            },
        )
    except ToolError as exc:
        st.failures += 1
        paper.status = PaperStatus.SUMMARY_ONLY
        if not exc.retryable:
            st.unrecoverable_fetch.add(paper.paper_id)
        tr.emit(
            "fetch", f"《{tag}》{errors.explain(exc.reason)}", tool="fetch_pdf", status="error",
            detail={"paper_id": paper.paper_id, "reason": exc.reason,
                    "retryable": exc.retryable, "injected": fault},
            decision="保留摘要线索，标为 C 级；可恢复的下载失败进入复核",
        )
        await tr.pause(0.2)
        await _extract(st, tr, paper, index, from_abstract=True)
        return

    await tr.pause(0.15)
    await _parse_and_extract(st, tr, paper, index)


async def _parse_and_extract(st: State, tr: Trace, paper: Paper, index: int, *, retry: bool = False,
                             hint: str = "") -> None:
    tag = _short(paper.title)
    status = "retry" if retry else "ok"
    st.completed_papers.discard(paper.paper_id)
    try:
        parsed = await parse_sections(paper, mock=st.mock)
    except ToolError as exc:
        st.failures += 1
        paper.status = PaperStatus.PARSE_FAILED
        tr.emit(
            "parse", f"《{tag}》章节切分失败：{errors.explain(exc.reason)}", tool="parse_sections", status="error",
            detail={"paper_id": paper.paper_id, "reason": exc.reason},
            decision="降级：退回摘要抽取，该篇结论最高 C 级",
        )
        await _extract(st, tr, paper, index, from_abstract=True)
        return

    st.pages[paper.paper_id] = parsed["pages"]
    st.sections[paper.paper_id] = parsed["sections"]
    names = [s["name"] for s in parsed["sections"]]
    tr.emit(
        "parse", f"《{tag}》切出 {len(names)} 个章节 / 正文 {parsed['chars']} 字符",
        tool="parse_sections", status=status,
        detail={"paper_id": paper.paper_id, "pages": len(parsed["pages"]), "sections": names},
        decision="Method / Experiments / Results 优先送入抽取" if not retry else "重试：重新切分并抽取",
    )
    await tr.pause(0.15)
    await _extract(st, tr, paper, index, from_abstract=False, retry=retry, hint=hint)


async def _read_papers(st: State, tr: Trace) -> None:
    queue = asyncio.Queue()
    seen = set()
    for index, paper in enumerate(st.papers):
        if paper.paper_id in st.reused:
            tr.emit("extract", f"复用已完成抽取：《{_short(paper.title)}》", status="ok",
                    detail={"paper_id": paper.paper_id, "reused": True})
            continue
        if paper.paper_id not in seen:
            seen.add(paper.paper_id)
            queue.put_nowait((index, paper))
    async def worker():
        while not queue.empty():
            # No await between checking the queue and taking an item.
            index, paper = queue.get_nowait()
            await _hold_point(st, tr)
            tr.emit("planner", f"处理第 {index + 1}/{len(st.papers)} 篇：《{_short(paper.title, 40)}》",
                    status="info", detail={"paper_id": paper.paper_id})
            try:
                await _first_pass_paper(st, tr, paper, index)
            except Exception as exc:
                st.failures += 1
                st.claims.setdefault(paper.paper_id, [])
                tr.emit("extract", f"《{_short(paper.title)}》处理失败，继续其余论文", status="error",
                        detail={"paper_id": paper.paper_id, "reason": f"{type(exc).__name__}: {str(exc)[:240]}"})
    width = min(config.READ_CONCURRENCY, len(st.papers))
    tr.emit("extract", f"开始精读，最多同时处理 {width} 篇", status="info",
            detail={"concurrency": width, "papers": len(st.papers)})
    # TaskGroup cancels and joins sibling workers if the run is cancelled or fails.
    async with asyncio.TaskGroup() as tasks:
        for _ in range(width):
            tasks.create_task(worker())


async def _extract(st: State, tr: Trace, paper: Paper, index: int, *, from_abstract: bool,
                   retry: bool = False, hint: str = "") -> None:
    tag = _short(paper.title)
    sections = [] if from_abstract else st.sections.get(paper.paper_id, [])
    await _hold_point(st, tr)
    status = "retry" if retry else "ok"
    tr.emit("extract", f"《{tag}》开始抽取", status="info", detail={"paper_id": paper.paper_id})

    attempt = 0
    previous = st.fields.get(paper.paper_id)
    allow_supplement = previous is None or previous.supplement_status in {"not_needed", "abstract_only"}
    def save_initial(field, claims):
        if previous is None:
            st.fields[paper.paper_id] = field
            st.claims[paper.paper_id] = claims
    while True:
        try:
            field, claims, label = await perf.measured("extraction", extract_claims(
                paper, sections, mock=st.mock, from_abstract=from_abstract, hint=hint,
                pages=st.pages.get(paper.paper_id),
                allow_supplement=allow_supplement,
                on_initial=save_initial, time_scale=max(1, (st.time_budget_s or 225) / 225),
            ), paper_id=paper.paper_id, source="摘要线索" if from_abstract else "全文抽取")
            break
        except ToolError as exc:
            attempt += 1
            retries = config.MAX_EXTRACT_RETRY if st.mock else min(1, config.MAX_EXTRACT_RETRY)
            if not exc.retryable or attempt > retries:
                st.failures += 1
                tr.emit(
                    "extract", f"《{tag}》抽取失败：{errors.explain(exc.reason)}", tool="extract_claims", status="error",
                    detail={"paper_id": paper.paper_id, "reason": exc.reason, "attempts": attempt},
                    decision="该篇不产出结论，失败原因写入 trace",
                )
                st.claims.setdefault(paper.paper_id, [])
                return
            st.retries += 1
            tr.emit(
                "extract", f"《{tag}》抽取失败，第 {attempt} 次重试", tool="extract_claims", status="retry",
                detail={"paper_id": paper.paper_id, "reason": exc.reason},
            )
            await tr.pause(0.25)

    if previous and not allow_supplement:
        _merge_supplement(field, previous)
        field.supplement_status = previous.supplement_status
        field.targeted_passages = previous.targeted_passages
        field.supplement_gaps = previous.supplement_gaps
        missing_reasons(field)
    st.fields[paper.paper_id] = field
    st.claims[paper.paper_id] = claims
    tr.emit(
        "extract", f"《{tag}》抽取完成：{len(claims)} 条结论",
        tool="extract_claims", status=status,
        detail={
            "paper_id": paper.paper_id,
            "input": label,
            "method": field.method,
            "dataset": field.dataset,
            "metrics": [f"{m.name}={m.value}" for m in field.metrics],
            "complete": field.complete,
            "experiment_ready": field.experiment_ready,
            "completeness_version": field.completeness_version,
            "supplement_gaps": field.supplement_gaps,
            "paper_type": field.paper_type,
            "supplement_status": field.supplement_status,
            "targeted_passages": field.targeted_passages,
            "missing_reasons": {name: reason.model_dump() for name, reason in field.missing_reasons.items()},
        },
        decision="进入证据校验" if not retry else "重试结果进入证据校验",
    )
    await tr.pause(0.15)
    await _verify(st, tr, paper, retry=retry)


async def _verify(st: State, tr: Trace, paper: Paper, *, retry: bool = False) -> None:
    claims = st.claims.get(paper.paper_id, [])
    pages = st.pages.get(paper.paper_id)
    field = st.fields.get(paper.paper_id)
    if field:
        verify_cells(field, paper, pages)
    if not claims:
        st.completed_papers.discard(paper.paper_id)
        return
    for claim in claims:
        if claim.evidence:
            claim.evidence = verify_citation(claim.evidence, paper, pages)
    if paper.status == PaperStatus.FETCHED and field:
        st.completed_papers.add(paper.paper_id)

    counts = _level_counts(claims)
    bad = counts["C"] + counts["D"]
    tr.emit(
        "verify",
        f"《{_short(paper.title)}》{len(claims)} 条结论校验：A{counts['A']} / B{counts['B']} / C{counts['C']}",
        tool="verify_citation",
        status="retry" if retry else ("warn" if bad else "ok"),
        detail={
            "paper_id": paper.paper_id,
            "claims": [
                {
                    "claim_id": c.claim_id,
                    "text": c.text,
                    "quote": c.evidence.quote if c.evidence else "",
                    "level": c.level.value,
                    "page": c.evidence.page if c.evidence else None,
                    "ratio": c.evidence.match_ratio if c.evidence else 0,
                    "note": c.evidence.note if c.evidence else "",
                }
                for c in claims
            ],
        },
        decision="全部可核对" if not bad else f"{bad} 条不可核对，进入 Critic 复核",
    )
    await tr.pause(0.12)


def _build(st: State, tr: Trace, *, final: bool) -> None:
    st.rows = build_rows(st.papers, st.fields, st.claims)
    for row in st.rows:
        scope = st.paper_scopes.get(row.paper_id, {})
        row.scope_note = scope.get("label", "")
        if scope.get("role") == "background":
            row.scope_role = "background"
            row.used_in_conclusion = False
        if row.paper_id in st.uploads:
            row.origin = "用户上传"
    usable = sum(1 for r in st.rows if r.used_in_conclusion)
    tr.emit(
        "table",
        f"对比表{'重建' if final else '生成'}：{len(st.rows)} 行，{usable} 行进入结论",
        tool="build_table",
        status="ok" if usable else "warn",
        detail={
            "rows": [
                {
                    "paper_id": r.paper_id,
                    "title": _short(r.title, 30),
                    "method": r.method,
                    "dataset": r.dataset,
                    "metrics": [f"{m.name}={m.value}" for m in r.metrics],
                    "worst_level": r.worst_level.value,
                    "used_in_conclusion": r.used_in_conclusion,
                }
                for r in st.rows
            ]
        },
        decision="按论文年份降序排列，最弱证据等级随行显示",
    )


_TOPIC_KEYS: list[tuple[str, tuple[str, ...]]] = [
    ("检索增强", ("retrieval-augmented", "retrieval augmented", "rag", "检索增强", "外部知识")),
    ("长文本与切分", ("chunk", "long document", "长文档", "切分", "分块", "segment")),
    ("重排序", ("rerank", "re-rank", "重排", "排序", "ranking")),
    ("多模态", ("multimodal", "vision-language", "image", "多模态", "视觉")),
    ("对齐与偏好", ("alignment", "preference", "rlhf", "对齐", "偏好")),
    ("效率与压缩", ("compress", "quantiz", "distill", "加速", "压缩", "蒸馏")),
]


def _topic_groups(rows) -> list[dict]:
    """把这一轮的论文按主题粗分几组——只用来让读者看清"这 5 篇其实在谈三件事"，
    不参与任何结论。认不出的统一进"其他"，而不是硬塞进最像的那组。"""
    groups: dict[str, list[str]] = {}
    for r in rows:
        text = f"{r.title} {r.method or ''}".lower()
        label = next((name for name, keys in _TOPIC_KEYS if any(k in text for k in keys)), "其他")
        groups.setdefault(label, []).append(r.title)
    return [{"label": k, "papers": v} for k, v in groups.items()]


async def _critic(st: State, tr: Trace) -> None:
    """Re-check anything whose conclusions are not backed by locatable full text.

    The action now depends on *why* the claim is weak, because the old "re-fetch
    everything" was a no-op for the most common case:

    * summary_only / parse_failed -> the full text is the problem: re-download
      from the network (bypassing the cache, which may hold a truncated file),
      then parse + extract again.
    * fetched -> the text is here and the quote simply was not in it: downloading
      again would return the same bytes. Re-extract with a hint that says so.
    """
    suspects = []
    for i, paper in enumerate(st.papers):
        if paper.paper_id in st.reused:
            continue
        claims = st.claims.get(paper.paper_id, [])
        weak = [c for c in claims if c.level not in (EvidenceLevel.A, EvidenceLevel.B)]
        if weak or not claims:
            suspects.append((paper, weak, i))

    if not suspects:
        tr.emit("critic", "复核：所有结论均有可定位出处", status="ok",
                decision="无需重试，直接进入指标统计")
        await tr.pause(0.2)
        return

    for paper, weak, idx in suspects:
        tag = _short(paper.title)
        before = _level_counts(st.claims.get(paper.paper_id, []))
        original = copy.deepcopy(st.claims.get(paper.paper_id, []))
        before_weak = len(weak)
        needs_text = paper.status != PaperStatus.FETCHED

        if needs_text:
            if paper.paper_id in st.unrecoverable_fetch:
                tr.emit("critic", f"《{tag}》暂无可用全文入口，保留摘要线索", status="warn",
                        detail={"paper_id": paper.paper_id, "skipped_retry": True},
                        decision="取得新的开放全文地址或上传 PDF 后可重新分析")
                continue
            reason = "仅有摘要，无全文" if paper.status == PaperStatus.SUMMARY_ONLY else "全文解析失败"
            tr.emit(
                "critic", f"复核《{tag}》：{before_weak} 条结论证据不足（{reason}）",
                status="warn",
                detail={"paper_id": paper.paper_id, "weak_claims": before_weak, "reason": reason},
                decision="重拉全文（绕过缓存）→ 重解析 → 重抽取 → 重校验",
            )
            await tr.pause(0.25)
            st.retries += 1
            try:
                await fetch_pdf(paper, mock=st.mock, fault=False, force=True)
                tr.emit("fetch", f"《{tag}》重拉全文成功", tool="fetch_pdf", status="retry",
                        detail={"paper_id": paper.paper_id, "attempt": 2})
            except ToolError as exc:
                st.failures += 1
                tr.emit("fetch", f"《{tag}》重拉仍然失败：{errors.explain(exc.reason)}", tool="fetch_pdf", status="error",
                        detail={"paper_id": paper.paper_id, "reason": exc.reason},
                        decision="保持 C 级，不进入最终结论")
                continue
            await _parse_and_extract(st, tr, paper, idx, retry=True)
        else:
            tr.emit(
                "critic", f"复核《{tag}》：" + (f"{before_weak} 条结论的引句未能在全文中定位" if original else "首轮没有产出结论，重试抽取"),
                status="warn",
                detail={"paper_id": paper.paper_id, "weak_claims": before_weak,
                        "reason": "全文已在本地，问题在引句而不是下载"},
                decision="不重下（同一份 PDF 只会得到同样的结果），改为带提示重抽取",
            )
            await tr.pause(0.25)
            st.retries += 1
            await _parse_and_extract(
                st, tr, paper, idx, retry=True,
                hint=("上一次你给出的引句未能在正文中逐字定位。请重新抽取，"
                      "quote 必须从给定正文里整句复制，不要改写、不要跨段拼接；"
                      "找不到合适原句的结论请直接省略。"),
            )

        after = _level_counts(st.claims.get(paper.paper_id, []))
        after_weak = after["C"] + after["D"]
        before_ok, after_ok = before["A"] + before["B"], after["A"] + after["B"]
        removed = len({normalize(c.text) for c in original} - {normalize(c.text) for c in st.claims.get(paper.paper_id, [])})
        audit = {"paper_id": paper.paper_id, "before": before, "after": after,
                 "before_weak": before_weak, "after_weak": after_weak, "removed_claims": removed, "located_gain": after_ok - before_ok}
        st.evaluation.setdefault("critic_actions", []).append(audit)
        if after_ok > before_ok:
            tr.emit(
                "critic",
                f"复核获得新定位《{tag}》：可定位结论 {before_ok} 条 → {after_ok} 条",
                status="ok",
                detail=audit,
                decision=f"新增定位与内容变化分别记录；删除或改写 {removed} 条不计作原结论核验成功",
            )
        else:
            tr.emit(
                "critic", f"复核未新增定位《{tag}》：仍有 {after_weak} 条待核验，删除或改写 {removed} 条",
                status="error",
                detail=audit,
                decision="输出减少不能算核验成功；保留逐条证据等级与失败记录",
            )
        await tr.pause(0.2)


def _metrics(st: State, duration: float, tr: Trace | None = None,
             usage_bucket: dict | None = None) -> Metrics:
    all_claims = st.all_claims()
    rate, ok, total = ccr(all_claims)
    extracted = [f for f in st.fields.values()]
    from tools.quality_stats import quality_stats
    quality = quality_stats(st.papers, extracted)
    papers = len(st.papers)
    background = sum(1 for p in st.papers
                     if (st.fields[p.paper_id].paper_type if p.paper_id in st.fields else p.paper_type) in {"survey", "theory"})
    experimental = papers - background
    paused = tr.paused_s if tr else 0.0
    u = llm.usage_of(usage_bucket)
    return Metrics(
        ccr=rate,
        claims_total=total,
        claims_verified=ok,
        papers_with_claims=sum(1 for p in st.papers if st.claims.get(p.paper_id)),
        # Background material has its own fields. Failed experimental/unknown
        # candidates still count in the denominator; they are not silently dropped.
        **quality,
        level_dist=_level_counts(all_claims),
        extract_retries=st.retries,
        failures=st.failures,
        failures_visible=st.failures,  # every failure is emitted as its own trace event
        papers_total=papers,
        duration_s=round(max(0.0, duration - paused), 2),
        paused_s=round(paused, 2),
        llm_calls=u["calls"],
        backup_calls=u.get("backup_calls", 0),
        llm_tokens=u["tokens"],
        cost_usd=u["cost_usd"],
    )


def _result(run_id: str, st: State, plan: dict, metrics: Metrics, started: str,
            judgement: Judgement | None = None,
            memory_recall: list[dict] | None = None) -> RunResult:
    return recovery.finish(RunResult(
        run_id=run_id,
        topic=st.topic,
        mock=st.mock,
        plan=plan["steps"],
        papers=st.papers,
        fields=[st.fields[pid] for pid in dict.fromkeys(p.paper_id for p in st.papers) if pid in st.fields],
        claims=st.all_claims(),
        table=st.rows,
        judgement=judgement or Judgement(),
        memory_recall=memory_recall or [],
        metrics=metrics,
        started_at=started,
        finished_at=datetime.now().astimezone().isoformat(timespec="seconds"),
        comparisons=compare_metrics([row for row in st.rows if row.scope_role != "background"]),
        timings=list(perf.current().records) if perf.current() else [],
        review_mode=st.review_mode,
        research_brief=st.research_brief, include_foundations=st.include_foundations, evaluation=st.evaluation,
        search_screening=next((r for r in reversed(perf.current().records) if r["stage"] == "screening"), {}) if perf.current() else {},
        topic_map=st.topic_map, coverage=st.coverage,
        search_topic=st.search_topic or st.topic, search_queries=st.search_queries,
        recent_years=st.recent_years, requested_limit=st.requested_limit,
        paper_scopes=st.paper_scopes, scope_history=st.scope_history,
        execution_budget={"enabled": st.time_budget_s is not None,
                          "mode": "demo" if st.time_budget_s is not None else "run",
                          "limit_s": st.time_budget_s, "limited_stages": st.budget_limits,
                          "partial": bool(st.budget_limits)},
        processing_progress={"version": 1, "completed_paper_ids": sorted(st.completed_papers | st.reused)},
    ), st.search_failure)


async def execute(run_id: str, topic: str, **kwargs) -> RunResult:
    """跑一轮。外面这层只做一件事：给这一轮单独开一本用量账。

    以前是"每轮开头清空全局计数器"，一旦同进程里有 chat / 追问在跑，
    它们的花费就会被算进这一轮的成本——答辩时那个 $0.0x 就成了假数。
    """
    checkpoint = {}
    with llm.usage_scope() as bucket, perf.scope(), llm.quota_scope() as quota:
        llm.check_quota()
        task = asyncio.create_task(_execute(run_id, topic, usage_bucket=bucket,
                                            checkpoint=checkpoint, **kwargs))
        stopped = asyncio.create_task(quota.stopped.wait())
        try:
            await asyncio.wait({task, stopped}, return_when=asyncio.FIRST_COMPLETED)
            llm.check_quota()
            return await task
        except BaseException as exc:
            # Join all workers before taking the snapshot: no background writes
            # may race with the saved fields or keep billing after an interruption.
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if checkpoint:
                reason = "quota_exhausted" if quota.error else ("cancelled" if isinstance(exc, asyncio.CancelledError) else "failed")
                _save_partial(run_id, checkpoint, bucket, reason, str(quota.error or exc))
            if quota.error and not isinstance(exc, asyncio.CancelledError):
                raise quota.error from exc
            raise
        finally:
            stopped.cancel()
            await asyncio.gather(stopped, return_exceptions=True)
            if not kwargs.get("trace") and checkpoint:
                checkpoint["trace"].close()


def _save_partial(run_id, checkpoint, bucket, reason, message):
    """Save existing evidence without any network/LLM calls or invented summary."""
    st, tr = checkpoint["state"], checkpoint["trace"]
    _build(st, tr, final=False)
    note = message or "任务已中断，已保留取得的论文及抽取结果，尚未完成的内容需要继续处理。"
    result = _result(run_id, st, checkpoint.get("plan", {"steps": []}),
                     _metrics(st, time.perf_counter() - checkpoint["t0"], tr, bucket),
                     checkpoint["started"], Judgement(scope_note=note, gaps=[note]))
    result.processing_progress.update(partial=True, interruption=reason, message=note)
    path = config.RUNS_DIR / f"{run_id}.json"
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(result.model_dump_json(indent=2), encoding="utf-8")
    temporary.replace(path)
    tr.emit("checkpoint", "任务中断，已保存部分结果", status="warn",
            detail={"partial": True, "reason": reason, "papers": len(result.papers),
                    "fields": len(result.fields), "claims": len(result.claims)})


async def _execute(
    run_id: str,
    topic: str,
    *,
    usage_bucket: dict | None = None,
    mock: bool,
    inject_fault: bool,
    trace: Trace | None = None,
    seeds: list[Paper] | None = None,
    uploads: list[Paper] | None = None,
    limit: int | None = None,
    confirm_queries: bool = False,
    review_mode: str = "overview",
    research_brief: dict | None = None,
    include_foundations: bool = False,
    recent_years: int | None = None,
    capture_evaluation: bool = False,
    enable_critic: bool = True,
    previous: RunResult | None = None,
    adjustment: dict | None = None,
    query_override: list[str] | None = None,
    processing_budget_s: int | None = None,
    demo_mode: bool | None = None,
    checkpoint: dict | None = None,
) -> RunResult:
    started = datetime.now().astimezone().isoformat(timespec="seconds")
    t0 = time.perf_counter()
    tr = trace or Trace(run_id)
    recorder = perf.current()
    if recorder:
        def record_timing(row):
            node = {"download": "fetch", "fulltext_lookup": "fetch", "targeted_extraction": "extract", "extraction": "extract"}.get(row["stage"], "search")
            label = row.get("source") or row.get("paper_id") or row["stage"]
            tr.emit(node, f"耗时：{label} {row['seconds']:.2f} 秒", status="info",
                    tool="timing", detail=row)
        recorder.callback = record_timing
    uploads = list(uploads or [])
    # limit 的语义要精确：None = 默认 5 篇；0 = 不设上限（带进来多少读多少）；N = 取前 N 篇。
    # 不在这里偷偷改成 50 或 20——界面写「无上限」就得真的没有上限。
    if limit is None:
        cap: int | None = config.PAPER_LIMIT
    elif limit <= 0:
        cap = None
    else:
        cap = max(1, limit)
    demo_mode = inject_fault if demo_mode is None else demo_mode
    inject_fault = inject_fault and demo_mode
    st = State(topic=topic, mock=mock, inject_fault=inject_fault, hold=hold_for(run_id), review_mode=review_mode,
               uploads={p.paper_id for p in uploads}, research_brief=research_brief or {}, include_foundations=include_foundations, recent_years=recent_years)
    if checkpoint is not None:
        checkpoint.update(state=st, trace=tr, t0=t0, started=started)
    st.requested_limit = previous.requested_limit if previous else cap or 50
    st.time_budget_s = (config.REVIEW_TIME_BUDGET_S if processing_budget_s is None else processing_budget_s) if demo_mode else None
    st.deadline = time.monotonic() + st.time_budget_s if st.time_budget_s is not None else None

    async def bounded_search(*args, **kwargs):
        return await _budget_call(st, tr, "search", "文献检索", search_papers(*args, **kwargs), 30)
    st.search_topic = topic
    adjustment = adjustment or {}
    if previous:
        st.topic = previous.topic
        st.uploads.update(row.paper_id for row in previous.table if row.origin == "用户上传")
        st.paper_scopes = copy.deepcopy(previous.paper_scopes)
        st.scope_history = copy.deepcopy(previous.scope_history)
        st.fields = {f.paper_id: f.model_copy(deep=True) for f in previous.fields}
        for claim in previous.claims:
            st.claims.setdefault(claim.paper_id, []).append(claim.model_copy(deep=True))
        st.reused = {p.paper_id for p in previous.papers if p.status == PaperStatus.FETCHED and
                     p.paper_id in st.fields and st.claims.get(p.paper_id)}
        if previous.processing_progress.get("version"):
            st.reused.intersection_update(previous.processing_progress.get("completed_paper_ids", []))
        if not mock:
            for paper in previous.papers:
                if paper.paper_id not in st.reused:
                    continue
                path = Path(paper.pdf_path) if paper.pdf_path else None
                if not path or not path.is_file() or not paper.document_sha256 or hashlib.sha256(path.read_bytes()).hexdigest() != paper.document_sha256:
                    st.reused.discard(paper.paper_id)
                    st.fields.pop(paper.paper_id, None)
                    st.claims.pop(paper.paper_id, None)

    tr.emit("planner", f"开始：「{_short(topic, 40)}」", status="info",
            detail={"mode": "mock（离线演示语料）" if mock else "live（arXiv + DeepSeek）",
                    "llm": "ready" if config.llm_ready() else "missing key",
                    "inject_fault": "第 3 篇模拟下载超时（演示用，非真实网络故障）" if inject_fault else None})
    brief_text = "；".join(f"{key}：{value}" for key, value in st.research_brief.items() if value)
    reusable_queries = []
    if previous and adjustment.get("kind") != "topic":
        from tools.query_syntax import normalize_query
        for query in query_override or previous.search_queries:
            try:
                reusable_queries.append(normalize_query(query))
            except ValueError:
                continue
    if previous and reusable_queries:
        plan = {"queries": reusable_queries, "topic_map": copy.deepcopy(previous.topic_map),
                "steps": previous.plan or planner.STEPS, "query_source": "复用已有检索计划（用户确认调整）",
                "scope": f"近 {st.recent_years} 年" if st.recent_years else "不限年份"}
    else:
        plan = await planner.make_plan(topic + (f"；研究问题资料：{brief_text}" if brief_text and adjustment.get("kind") != "topic" else ""), mock=mock)
    if checkpoint is not None:
        checkpoint["plan"] = plan
    llm.check_quota()
    if query_override:
        plan["queries"] = query_override
        plan["query_source"] = "用户确认的补搜条件"
    st.search_queries = list(plan["queries"])
    plan["research_brief"] = st.research_brief
    st.topic_map = plan.get("topic_map") or exploration.topic_map(topic, plan["queries"])
    pool_limit = min(50, max(15, (cap or 15) * 3))
    candidate_pool = None
    candidate_source = ""
    if include_foundations:
        plan["scope"] = f"较早基础文献候选与近 {config.RECENT_YEARS} 年进展，经典地位须人工确认"
    # query_source 一定要露在标题里：拆题从模型降级到规则时，用户看到的检索词
    # 会明显变差（中文原句直接当检索式），这件事必须可见，不能只埋在 detail 里。
    # 步数直接从 plan 里数，不写死：以后加/减一步，trace 和界面不会各说各话。
    tr.emit("planner", f"拆解为 {len(plan['steps'])} 个子任务（检索词来源：{plan['query_source']}）",
            detail=plan, decision="串行执行；任一工具失败即降级，不中断整轮")
    await tr.pause(0.3)

    # 人机协同：先给三个可选方向，再让用户改检索词。
    # 方向错了，后面读得再仔细也是白读——这是整条链里唯一一处"用户比模型更清楚"的地方。
    if confirm_queries and not seeds:
        tr.emit("search", "先探索候选材料，建立主题地图", status="info")
        try:
            candidate_pool, candidate_source = await bounded_search(plan["queries"], mock=mock, limit=pool_limit,
                topic=topic, mode=review_mode, include_foundations=include_foundations, recent_years=st.recent_years)
            preview = exploration.coverage(st.topic_map, candidate_pool, cap)
            st.topic_map["axes"] = preview["routes"]
            st.topic_map["status"] = "metadata_grounded"
        except ToolError as exc:
            tr.emit("search", "主题探索暂未取得材料，可确认关键词后重试", status="warn", detail={"reason": exc.reason})
        options = [axis["label"] for axis in st.topic_map["axes"]]
        confirmation_timeout = hitl.TIMEOUT_S if demo_mode else None
        tr.emit(
            "planner",
            "暂停：先选方向，或直接改检索词",
            status="wait",
            detail={
                "gate": "queries",
                "queries": plan["queries"],
                "directions": options,
                "topic_map": st.topic_map,
                "timeout_s": confirmation_timeout,
            },
            decision="演示模式按倒计时继续" if demo_mode else "等待用户手动确认后继续检索",
        )
        waiting = time.monotonic()
        ans = await hitl.wait(run_id, {"queries": plan["queries"]}, timeout_s=confirmation_timeout)
        waited_s = time.monotonic() - waiting
        if st.deadline is not None:
            st.deadline += waited_s
        tr.emit("planner", "检索方向等待已结束，继续处理", status="ok",
                detail={"gate_resolved": "queries", "waited_s": round(waited_s, 3)})
        automatic_direction = ans is None and bool(options)
        if ans is None:
            if options:
                tr.emit("planner", "没等到确认，自动采用推荐方向", status="info",
                        detail={"direction": options[0], "automatic": True})
            ans = {"direction": options[0]} if options else {}
        direction = str(ans.get("direction") or "").strip()
        picked = [q.strip() for q in (ans.get("queries") or []) if str(q).strip()][:6]
        if direction:
            st.topic_map["selected_direction"] = direction
            # 选了方向：拿"主题 + 聚焦点"重排检索词。
            # 只有模型改写成功（英文检索式）才替换；规则模式会把中文方向原样拼进去，
            # arXiv 那边基本 0 命中，所以这时保留原检索词，只把方向记在这一轮里。
            axis = next((a for a in st.topic_map["axes"] if a["label"] == direction), None)
            focused_plan = ({"queries": [axis["query"], *plan["queries"][:2]], "query_source": "模型扩展（主题地图）"}
                            if axis else await planner.make_plan(f"{topic}（聚焦：{direction}）", mock=mock))
            used_llm = focused_plan["query_source"].startswith("模型扩展")
            if used_llm:
                plan["queries"] = focused_plan["queries"]
                candidate_pool = None
            plan["query_source"] = f"{focused_plan['query_source']}（按你选的方向）"
            plan["direction"] = direction
            tr.emit(
                "planner",
                f"{'按推荐方向自动' if automatic_direction else '按你选的方向'}重排检索词：{direction}",
                status="ok",
                detail={"direction": direction, "queries": plan["queries"]},
                decision=(
                    "只换检索方向，评价标准不变"
                    if used_llm
                    else "当前走规则扩展，拼不出英文检索式，保留原检索词；方向已记在这一轮里"
                ),
            )
            await tr.pause(0.2)
        elif picked:
            changed = picked != plan["queries"]
            if changed:
                candidate_pool = None
            plan["queries"] = picked
            tr.emit(
                "planner",
                f"检索词已{'按你的修改更新' if changed else '确认'}（{len(picked)} 条）",
                status="ok",
                detail={"queries": picked},
                decision="按确认后的检索词去 arXiv 检索",
            )
        else:
            tr.emit(
                "planner",
                "没等到确认，按原检索词继续",
                status="info",
                detail={"queries": plan["queries"]},
                decision=f"{int(hitl.TIMEOUT_S)} 秒内没有收到确认，不阻塞整轮",
            )
        await tr.pause(0.2)

    # 记忆召回：同主题的历史运行在这里被真正读一次，而不是只写不读。
    recall = memory.related(topic, limit=5, exclude_run=run_id)
    if recall:
        tr.emit(
            "memory", f"召回 {len(recall)} 条同主题历史记忆",
            status="info",
            detail={"recall": recall},
            decision="仅作为背景参考送入归纳，不作为本轮证据（本轮结论只认本轮核对过的引文）",
        )
        await tr.pause(0.2)

    seeded_total = len(seeds) if seeds else 0
    if previous and (adjustment.get("retry_fulltext") or adjustment.get("retry_pending")):
        papers, source = [], "仅重试已有论文全文"
    elif seeds:
        # 用户在「找论文」里已经挑过一轮：这里不再搜，直接精读他挑的这几篇。
        # 重搜会让"我选的"和"表里的"对不上，这比少一次检索更糟。
        # 前端已按相关度排好序，超出上限时截断的是尾巴。
        papers, source = (list(seeds)[:cap] if cap else list(seeds)), "seed（来自「找论文」的勾选）"
    else:
        try:
            await _hold_point(st, tr)
            # 检索这一侧仍给 50 的上限：外部源一次最多也就回这么多，再要也没有
            papers, source = (candidate_pool, candidate_source) if candidate_pool is not None else await bounded_search(plan["queries"], mock=mock, limit=pool_limit,
                                                 topic=topic, mode=review_mode,
                                                 include_foundations=include_foundations,
                                                 recent_years=st.recent_years,
                                                 **({"anchor_queries": previous.search_queries} if previous and adjustment.get("kind") == "keywords" and previous.search_queries else {}))
        except ToolError as exc:
            st.failures += 1
            st.search_failure = {"code": exc.code, "reason": exc.reason}
            recorder = perf.current()
            if recorder:
                previous_screening = next((r for r in reversed(recorder.records) if r["stage"] == "screening"), {})
                recorder.record("screening", 0, "error", source="检索",
                                candidates=previous_screening.get("candidates", 0),
                                kept=previous_screening.get("kept", 0), selected=0,
                                source_errors=[exc.reason],
                                failure_reason=errors.explain(exc.reason), failure_code=exc.code)
            tr.emit("search", f"检索失败：{errors.explain(exc.reason)}", tool="search_papers", status="error",
                    detail={"reason": exc.reason}, decision="本轮无候选，直接输出空结果与失败原因")
            papers, source = [], "failed"

    if uploads:
        papers = exploration.merge_candidates(uploads, papers)
    latest_screening = next((r for r in reversed(perf.current().records) if r["stage"] == "screening"), {}) if perf.current() else {}
    st.coverage = exploration.coverage(st.topic_map, papers, cap, latest_screening.get("source_errors"))
    if papers and not seeds and not (adjustment.get("retry_fulltext") or adjustment.get("retry_pending")):
        gaps = [r for r in st.coverage["routes"] if r["count"] < 2]
        extra_queries = list(dict.fromkeys(r["query"] for r in gaps if r["query"] not in plan["queries"]))[:2]
        if extra_queries:
            st.coverage["supplement_attempted"] = True
            st.coverage["supplement_queries"] = extra_queries
            tr.emit("search", "按覆盖缺口补充检索", status="info", detail={"queries": extra_queries, "routes": [r["label"] for r in gaps]})
            before = len(papers)
            try:
                extra, extra_source = await bounded_search(extra_queries, mock=mock, limit=pool_limit,
                    topic=topic, mode=review_mode, include_foundations=include_foundations,
                    recent_years=st.recent_years, anchor_queries=plan["queries"])
                papers = exploration.merge_candidates(papers, extra)
                source += "；覆盖补搜：" + extra_source
                supplement_error = ""
            except ToolError as exc:
                supplement_error = exc.reason
                tr.emit("search", "覆盖补搜暂未成功，继续阅读已有材料", status="warn", detail={"reason": exc.reason})
            supplement_screening = next((r for r in reversed(perf.current().records) if r["stage"] == "screening"), {}) if perf.current() else {}
            source_errors = list(dict.fromkeys([*st.coverage["source_errors"], *supplement_screening.get("source_errors", [])]))
            st.coverage = {**exploration.coverage(st.topic_map, papers, cap, source_errors),
                           "supplement_attempted": True, "supplement_queries": extra_queries,
                           "supplement_added": len(papers)-before, "supplement_error": supplement_error}
    st.topic_map["axes"] = st.coverage["routes"]
    if papers:
        st.topic_map["status"] = "metadata_grounded"
    if not seeds:
        papers = exploration.diverse_selection(papers, st.coverage, cap)
    st.coverage["selected_paper_ids"] = [p.paper_id for p in papers]
    tr.emit("search", "候选覆盖检查完成", status="info", detail={"topic_map": st.topic_map, "coverage": st.coverage})

    # 用户上传的论文排在最前面：他专门传了这篇，就该被读到，而不是被检索结果挤掉。
    if uploads:
        up_ids = {p.paper_id for p in uploads}
        papers = list(uploads) + [p for p in papers if p.paper_id not in up_ids]
        source = f"{source}+用户上传 {len(uploads)} 篇"

    if previous:
        from tools.relevance import Gate
        from tools.query_syntax import normalize_query
        original_queries = []
        root_queries = (previous.scope_history[0].get("before_queries", [])
                        if previous.scope_history else previous.search_queries)
        for q in root_queries:
            try:
                original_queries.append(normalize_query(q))
            except ValueError:
                pass
        gate = Gate(original_queries, previous.topic)
        old = [p.model_copy(deep=True) for p in previous.papers]
        for upload in uploads:
            if not upload.pdf_path:
                continue
            for prior in old:
                if prior.paper_id not in st.reused and len(exploration.merge_candidates([prior], [upload])) == 1:
                    prior.pdf_path = upload.pdf_path
                    prior.status = PaperStatus.PENDING
                    st.uploads.add(prior.paper_id)
                    break
        merged = exploration.merge_candidates(old, papers)
        old_ids = {p.paper_id for p in old}
        additions = [p for p in merged if p.paper_id not in old_ids][:adjustment.get("additional_limit", 3)]
        for paper in additions:
            background = topic != previous.topic and (not original_queries or bool(gate.reason(paper.title, paper.abstract)))
            st.paper_scopes[paper.paper_id] = {"kind": adjustment.get("kind", "retry"),
                "label": recovery.LABELS.get(adjustment.get("kind"), "补搜材料"),
                "role": "background" if background else "direct", "search_topic": topic,
                "recent_years": st.recent_years, "parent_run_id": previous.run_id}
        papers = old + additions
        st.scope_history.append({**adjustment, "parent_run_id": previous.run_id, "search_topic": topic,
            "original_topic": previous.topic, "before_queries": previous.search_queries,
            "queries": plan["queries"], "recent_years": st.recent_years,
            "added_count": len(additions), "added_paper_ids": [p.paper_id for p in additions],
            "retained_count": len(old), "reused_count": len(st.reused), "run_id": run_id})
        tr.emit("search", f"补搜新增 {len(additions)} 篇，保留 {len(old)} 篇，复用抽取 {len(st.reused)} 篇",
                detail={"adjustment": st.scope_history[-1]}, decision="原题保留；扩展主题中的背景材料单列，不作为原题结论")
    st.search_queries = list(plan["queries"])
    keep = len(papers) if cap is None or previous else max(cap, len(uploads or []))
    st.papers = papers[:keep]
    st.coverage["selected_paper_ids"] = [p.paper_id for p in st.papers]
    if perf.current():
        detail = {k: v for k, v in latest_screening.items() if k not in {"stage", "seconds", "status", "source", "candidates", "kept", "selected", "source_errors", "coverage_note"}}
        if st.papers:
            detail.pop("failure_reason", None)
        perf.current().record("screening", 0, "ok" if st.papers else "error", source="覆盖检查",
            candidates=st.coverage["candidate_count"], kept=st.coverage["candidate_count"], selected=len(st.papers),
            source_errors=st.coverage["source_errors"], coverage_note=st.coverage["note"], **detail)
    if uploads:
        head = f"共 {len(st.papers)} 篇（{source}）"
        decision = "用户上传的论文与检索结果一起进入后续步骤；表里会注明来源"
    elif seeds:
        if seeded_total > len(st.papers):
            head = f"使用你勾选的 {seeded_total} 篇中的前 {len(st.papers)} 篇（{source}）"
            decision = (f"跳过主题检索；你选了 {seeded_total} 篇，本轮上限 {len(st.papers)} 篇，"
                        f"按相关度取前 {len(st.papers)} 篇")
        else:
            head = f"使用你勾选的 {len(st.papers)} 篇论文（{source}）"
            decision = "跳过主题检索，直接精读勾选的论文"
    else:
        years = config.RECENT_YEARS if st.recent_years is None else st.recent_years
        window = "不按年份过滤" if years == 0 else f"近 {years} 年"
        head = f"检索到 {len(st.papers)} 篇候选（{source}，{window}）"
        decision = f"取前 {len(st.papers)} 篇进入抽取流程"
    tr.emit(
        "search", head,
        tool="search_papers", status="ok" if st.papers else "error",
        detail={
            "source": source,
            "queries": plan["queries"],
            "papers": [{"paper_id": p.paper_id, "title": p.title, "year": p.year} for p in st.papers],
        },
        decision=decision,
    )
    await tr.pause(0.3)

    try:
        await _budget_call(st, tr, "extract", "逐篇精读", _read_papers(st, tr), 140)
    except ToolError:
        st.failures += 1

    _build(st, tr, final=False)

    # Memory：这一轮读到的东西落成条目，下一次同主题运行可以召回（memory.related）。
    entries = memory.remember(run_id, st.topic, [p for p in st.papers if st.paper_scopes.get(p.paper_id, {}).get("role") != "background"], st.fields, st.claims, mock=st.mock)
    complete = sum(1 for e in entries if e["complete"])
    tr.emit(
        "memory",
        f"写入记忆：{len(entries)} 条论文要点已入长期记忆库",
        status="ok",
        detail={"entries": entries, "total": memory.count()},
        decision=f"其中 {complete} 条 method/dataset/metric 齐全；累计 {memory.count()} 条记忆",
    )
    await tr.pause(0.25)

    if capture_evaluation:
        first = _result(run_id, st, plan, _metrics(st, time.perf_counter() - t0, tr, usage_bucket), started)
        first.evaluation = {}
        st.evaluation["no_critic"] = first.model_dump(mode="json")
    if enable_critic:
        try:
            await _budget_call(st, tr, "critic", "补充复核", _critic(st, tr), 25)
        except ToolError:
            st.failures += 1
    _build(st, tr, final=True)

    # 聚类：5 篇论文往往在谈三四件不同的事。分组只是阅读导航，不参与结论与指标——
    # 说"这 5 篇是同一类工作"会掩盖分歧，说"分成三组"才诚实。
    await _hold_point(st, tr)
    groups = _topic_groups(st.rows)
    if len(groups) >= 2:
        parts = "、".join(f"{g['label']} {len(g['papers'])} 篇" for g in groups)
        tr.emit(
            "cluster",
            f"按方法聚成 {len(groups)} 组：{parts}",
            status="info",
            detail={"groups": groups},
            decision="聚类只做阅读导航，不改变任何结论、指标或排序",
        )
        await tr.pause(0.2)

    # Synth：把表归纳成共识 / 分歧 / 空白。这一步只归纳，不外推。
    await _hold_point(st, tr)
    tr.emit("synth", "整理本轮材料缺口、待验证问题与候选实验",
            status="info", decision="未抽取到不等于作者未报告；本轮材料不能证明领域研究空白")
    await tr.pause(0.2)
    direct_ids = {r.paper_id for r in st.rows if r.scope_role != "background"}
    direct_rows = [r for r in st.rows if r.scope_role != "background"]
    direct_claims = [c for c in st.all_claims() if c.paper_id in direct_ids]
    try:
        jd = await _budget_call(st, tr, "synth", "综合归纳",
                               synth.judgement(st.topic, direct_rows, direct_claims, mock=st.mock, history=recall),
                               15, reserve=0)
    except ToolError:
        jd = await synth.judgement(st.topic, direct_rows, direct_claims, mock=True, history=recall)
    if st.budget_limits:
        note = "本轮部分步骤达到时间预算，已保留现有抽取与证据，仍需补充处理：" + "、".join(dict.fromkeys(st.budget_limits))
        jd.scope_note = note + "。" + jd.scope_note
        jd.gaps.insert(0, note)
    tr.emit(
        "synth",
        f"研究判断已生成：共识 {len(jd.consensus)} 条 · 分歧 {len(jd.divergence)} 条 · "
        f"材料缺口 {len(jd.gaps)} 条 · 待验证问题 {len(jd.research_ideas)} 条",
        status="ok",
        detail=jd.model_dump(),
        decision="材料观察由规则生成；模型只提供有本轮论文依据、尚未验证的候选问题与实验",
    )
    await tr.pause(0.2)

    metrics = _metrics(st, time.perf_counter() - t0, tr, usage_bucket)
    tr.emit(
        "metrics",
        f"指标：CCR {metrics.ccr:.0%}（{metrics.claims_verified}/{metrics.claims_total}，"
        f"覆盖 {metrics.papers_with_claims}/{metrics.papers_total} 篇）"
        f"，字段完整率 {metrics.field_completeness:.0%}",
        status="ok",
        detail=metrics.model_dump(mode="json"),
        decision=(f"{metrics.failures} 次失败全部可见，{metrics.extract_retries} 次重试"
                  + (f"，本轮 {metrics.llm_calls} 次模型调用 / {metrics.llm_tokens} tokens"
                     f" / ${metrics.cost_usd:.4f}" if metrics.llm_calls else "，离线语料未调用模型")),
    )

    if metrics.backup_calls:
        tr.emit(
            "llm",
            f"备用端点顶上了 {metrics.backup_calls} 次",
            status="warn",
            detail={"backup_calls": metrics.backup_calls, "llm_calls": metrics.llm_calls},
            decision="主供应商这一轮失败过；结论来自备用模型，判断质量可能不同",
        )

    llm.check_quota()
    result = _result(run_id, st, plan, metrics, started, jd, recall)
    (config.RUNS_DIR / f"{run_id}.json").write_text(
        result.model_dump_json(indent=2), encoding="utf-8"
    )
    if previous:
        import reviewing
        try:
            reviewing.inherit(previous.run_id, result)
        except OSError as exc:
            tr.emit("review", "复核记录读取或保存失败，请在原轮次查看", status="warn", detail={"reason": str(exc)})
    tr.emit("done", "已保留当前结果，可继续补充处理" if st.budget_limits else "运行结束，可回放",
            status="warn" if st.budget_limits else "ok",
            detail={"duration_s": metrics.duration_s, "run_id": run_id, "partial": bool(st.budget_limits)},
            decision=compare_paragraph([r for r in st.rows if r.scope_role != "background"]))
    tr.close()
    return result
