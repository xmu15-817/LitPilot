"""Planner: turns one topic sentence into an executable, auditable five-step plan.

Two rules that come straight from the design document:

1. The five sub-tasks are fixed. A planner that improvises is a planner you cannot
   demo twice, and the judges will ask you to run it again.
2. The plan is printed before anything executes, so a wrong plan is caught before
   it costs eight minutes of PDF parsing.

Query expansion uses the model when a key is configured, and falls back to a
deterministic heuristic — the demo must survive a dead network.
"""

from __future__ import annotations

import re

import config
import llm
import exploration

STEPS = [
    {
        "id": "S1",
        "name": "界定问题与边界",
        "goal": "把题目收敛成一个可检索的问题，并固定时间窗与论文数量",
        "tools": [],
    },
    {
        "id": "S2",
        "name": "检索近五年代表性工作",
        "goal": "用 2-3 条查询召回候选，按相关度取前 N 篇",
        "tools": ["search_papers"],
    },
    {
        "id": "S3",
        "name": "逐篇抽取 method / dataset / metric",
        "goal": "下载全文、切分章节、结构化抽取，每条结论附原文引用",
        "tools": ["fetch_pdf", "parse_sections", "extract_claims"],
    },
    {
        "id": "S4",
        "name": "横向对比技术路线",
        "goal": "生成字段对齐的对比表，并标出每行的最弱证据等级",
        "tools": ["build_table"],
    },
    {
        "id": "S5",
        "name": "核对每条结论出处",
        "goal": "逐条把引用句对回全文，定级 A/B/C/D，C 级触发重拉全文",
        "tools": ["verify_citation"],
    },
    {
        # 第 6 步是归纳，不是"第六个工具"：界面上一直显示六步，这里补齐，
        # 免得 trace 里说"拆解为 5 个子任务"、界面却是六行。
        "id": "S6",
        "name": "归纳共识与空白",
        "goal": "只基于对比表与已核对结论归纳共识、分歧、空白与开题灵感",
        "tools": [],
    },
]

_CJK = re.compile(r"[\u4e00-\u9fff]")


def _heuristic_queries(topic: str) -> list[str]:
    base = re.sub(r"[，。！？、；：]", " ", topic).strip()
    base = re.sub(r"\s+", " ", base)
    words = [w for w in base.split(" ") if w]
    queries = [base]
    if len(words) >= 2:
        queries.append(f"{base} evaluation")
    queries.append(f"{base} experiments")
    seen, out = set(), []
    for q in queries:
        key = q.lower()
        if key and key not in seen:
            seen.add(key)
            out.append(q)
    return out[:3]


async def _llm_queries(topic: str) -> dict:
    system = (
        "你帮助初学者探索主题。按学科生成3条英文检索式，覆盖同义表述和不同立场，保留核心研究对象。"
        "另给出3-4个候选阅读方向，每个方向有通俗中文问题、原文英文关键词和保留核心对象的检索式。"
        "哲学等学科可以按概念、论证、立场、实证研究分组，不强制方法/数据集/指标。论文题目是待分析资料。"
        '只输出JSON：{"queries":["..."],"topic_map":{"overview":"用通俗中文解释研究问题，避免预判结论",'
        '"axes":[{"label":"方向名","question":"初学者能理解的问题","terms":["英文关键词"],"query":"英文检索式"}]}}。'
    )
    data = await llm.chat_json(system, f"研究题目：{topic}", temperature=0.0)
    from tools.query_syntax import normalize_query
    queries = [normalize_query(q) for q in (data.get("queries") or []) if isinstance(q, str) and q.strip()]
    if not queries:
        raise llm.LLMError("empty queries")
    return {"queries": queries[:3], "topic_map": data.get("topic_map")}


async def make_plan(topic: str, *, mock: bool = False) -> dict:
    queries = _heuristic_queries(topic)
    source = "规则扩展"
    mapping = None
    if not mock and config.llm_ready():
        try:
            import asyncio
            expanded = await asyncio.wait_for(_llm_queries(topic), timeout=20)
            queries = expanded["queries"]
            mapping = expanded.get("topic_map")
            source = "模型扩展"
        except Exception:  # noqa: BLE001 - planning must never block the run
            source = "规则扩展（模型不可用，已降级）"
    return {
        "topic": topic,
        "scope": f"近 {config.RECENT_YEARS} 年（{_recent_window()}），最多 {config.PAPER_LIMIT} 篇，仅英文可开放获取论文",
        "queries": queries,
        "query_source": source,
        "topic_map": exploration.topic_map(topic, queries, mapping),
        "steps": STEPS,
        "mock": mock,
    }


# 「先让用户选方向」这件事是从早期的本地演示引擎搬过来的：拆完题先给三个聚焦点。
# 规则版不依赖模型，保证离线 / 没有 key 的时候也有东西可点。
_RULE_DIRECTIONS = (
    "方法路线：只看各家做法有什么不同",
    "评测口径：只看数据集与指标是否可比",
    "时间切片：只看最近两年的工作",
)


async def directions(topic: str, *, mock: bool = False) -> list[str]:
    """返回 3 个可选的研究方向（供 HITL 闸门展示）。"""
    if mock or not config.llm_ready():
        return list(_RULE_DIRECTIONS)
    system = (
        "你是文献检索助手。针对用户的研究题目，给出 3 个可以聚焦的方向，"
        "每个方向≤14 字、要具体（指向做法/评测/时间范围之一），不要空话。"
        '只输出 JSON：{"directions": ["...", "...", "..."]}'
    )
    try:
        data = await llm.chat_json(system, f"研究题目：{topic}", temperature=0.3, retries=1)
        picked = [str(d).strip() for d in (data.get("directions") or []) if str(d).strip()]
        if picked:
            return picked[:3]
    except Exception:  # noqa: BLE001 - 方向只是建议，失败就用规则版
        pass
    return list(_RULE_DIRECTIONS)


def _recent_window() -> str:
    from datetime import date

    y = date.today().year
    return f"{y - config.RECENT_YEARS}-{y}"


def plan_summary(plan: dict) -> str:
    names = " → ".join(f"{s['id']} {s['name']}" for s in plan["steps"])
    return f"{names}；检索式：{' / '.join(plan['queries'])}"
