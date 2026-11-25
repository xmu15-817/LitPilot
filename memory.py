"""Memory: 把"这一轮读到的东西"压缩成可复用的条目，落盘到 data/memory/。

设计文档里的四模块是 Planner / Executor / Memory / Critic。前两个已经在
planner.py / executor.py，Critic 是 executor 里的规则；Memory 原来只是
"结果 JSON 顺便存着"，这里把它做成一件真正的事：

    每篇论文 → 一条记忆（标题 / 年份 / 任务 / 方法 / 数据集 / 指标）
    整轮     → data/memory/{run_id}.json（可被下一次同主题运行召回）

召回只做关键词重叠打分，不引进向量库——这是刻意的：评审问"为什么不用向量库"，
答案是跨篇比较需要的是字段级对齐，检索相似度解决不了，记忆召回用词面重叠够了。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import config
from schema import Claim, ExtractedField, Paper

MEM_DIR: Path = config.DATA_DIR / "memory"
MEM_DIR.mkdir(parents=True, exist_ok=True)

# 中文题目的关键词切分：够用即可，不追求分词器的准确率
_STOP = set("的了与和在是及或对中上下为以研究分析基于一种方法")
_TOKEN = re.compile(r"[a-zA-Z][a-zA-Z\-]{2,}|[\u4e00-\u9fa5]{2,}")


def _tokens(text: str) -> set[str]:
    out: set[str] = set()
    for t in _TOKEN.findall(text or ""):
        t = t.lower()
        if t in _STOP or len(t) < 2:
            continue
        out.add(t)
    return out


def entries_for(
    papers: list[Paper], fields: dict[str, ExtractedField], claims: dict[str, list[Claim]]
) -> list[dict]:
    """本轮要写进记忆的条目（一篇一条）。"""
    out: list[dict] = []
    for p in papers:
        f = fields.get(p.paper_id)
        n_claims = len(claims.get(p.paper_id, []))
        out.append(
            {
                "paper_id": p.paper_id,
                "title": p.title,
                "year": p.year,
                "status": p.status.value,
                "task": (f.task if f else "")[:160],
                "method": (f.method if f else "")[:160],
                "dataset": (f.dataset if f else "")[:120],
                "metrics": [f"{m.name}={m.value}" for m in (f.metrics if f else [])][:6],
                "claims": n_claims,
                "complete": bool(f and f.complete),
            }
        )
    return out


def remember(run_id: str, topic: str, papers: list[Paper],
             fields: dict[str, ExtractedField], claims: dict[str, list[Claim]],
             mock: bool = False) -> list[dict]:
    """写一条记忆记录。文件名用 run_id，天然幂等（同一轮重跑覆盖）。

    mock 标记要落盘：离线语料写进去的记忆不能在下一次真实运行时被召回，
    否则界面会把 mock 论文当成"历史研究"展示。
    """
    entries = entries_for(papers, fields, claims)
    payload = {"run_id": run_id, "topic": topic, "mock": bool(mock), "entries": entries}
    (MEM_DIR / f"{run_id}.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return entries


def count() -> int:
    """累计记忆条数（跨所有运行）——给界面显示，别写成假的。"""
    total = 0
    for p in MEM_DIR.glob("*.json"):
        try:
            total += len(json.loads(p.read_text(encoding="utf-8")).get("entries", []))
        except Exception:
            continue
    return total


def load(run_id: str) -> list[dict]:
    p = MEM_DIR / f"{run_id}.json"
    if not p.exists():
        return []
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("entries", [])
    except Exception:
        return []


def related(topic: str, limit: int = 5, exclude_run: str | None = None,
            include_mock: bool = False) -> list[dict]:
    """按词面重叠召回历史记忆。分数相同就按年份新→旧，不做玄学排序。

    默认跳过 mock 运行写下的条目：那不是真实文献，召回到真实运行里会变成假背景。
    """
    want = _tokens(topic)
    if not want:
        return []
    scored: list[tuple[float, str, dict]] = []
    for p in MEM_DIR.glob("*.json"):
        if exclude_run and p.stem == exclude_run:
            continue
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not include_mock and doc.get("mock"):
            continue
        hay = _tokens(doc.get("topic", ""))
        for e in doc.get("entries", []):
            hay_e = hay | _tokens(e.get("title", "")) | _tokens(e.get("method", ""))
            hit = len(want & hay_e)
            if hit:
                scored.append((hit / len(want), doc.get("run_id", ""), e))
    scored.sort(key=lambda x: (x[0], x[2].get("year") or 0), reverse=True)
    return [e for _, _, e in scored[:limit]]
