"""找论文的"可解释重排"：BM25 粗排 → 大模型细排（可选）。

为什么不直接把候选丢给模型排：候选可能 40 条，一次塞进去既贵又容易漏；先用 BM25
把候选压到 20 条（这一步是纯本地计算、零成本、可复现），再让模型只做"读一遍、定顺序"。
模型失败、没 key、离线模式，都退回 BM25 顺序——查找不会因为重排挂了而失败。
"""

from __future__ import annotations

import asyncio
import json
import math
import re

import config
import llm

__all__ = ["bm25_order", "tokenize", "rerank"]

_K1 = 1.5
_B = 0.75
_CJK = re.compile(r"[\u4e00-\u9fa5]")
_WORD = re.compile(r"[a-z0-9][a-z0-9\-\.]*")

# jieba 是可选的：装了就用真实分词，没装就用 bigram 兜底。用 bigram 的代价是
# 「检索增强生成」会被切成「检索/索增/增强/强生/生成」——多了两个噪声词，但 BM25 的
# idf 会把它们压下去；真正吃亏的是"检索增强"和"索增强生"这种跨词命中，很少见。
# 所以这里不强制依赖：装不上 jieba 的机器也要能跑（比赛现场重装依赖是风险）。
try:  # pragma: no cover - 取决于环境有没有装
    import jieba  # type: ignore

    jieba.setLogLevel(60)  # 关掉"Building prefix dict"那行启动日志
    _HAS_JIEBA = True
except Exception:  # noqa: BLE001
    jieba = None  # type: ignore
    _HAS_JIEBA = False


def tokenize(text: str) -> list[str]:
    text = (text or "").lower()
    toks = _WORD.findall(text)
    cjk = "".join(_CJK.findall(text))
    if not cjk:
        return toks
    if _HAS_JIEBA:
        # 只对汉字串分词，英文部分仍走上面的正则——jieba 会把 "rag" 也切进来，
        # 和英文词表混在一起反而难对齐。
        toks += [w for w in jieba.lcut(cjk) if w.strip()]
        return toks
    toks += [cjk[i:i + 2] for i in range(len(cjk) - 1)]
    return toks


def _doc_text(item: dict) -> str:
    return " ".join(str(x or "") for x in (item.get("title"), item.get("abstract"), item.get("venue")))


def bm25_order(query: str, items: list[dict]) -> list[tuple[int, float]]:
    """返回 [(原下标, 分数)]，按分数降序。纯本地，没有网络也没有模型。"""
    docs = [tokenize(_doc_text(it)) for it in items]
    q = tokenize(query)
    if not docs or not q:
        return [(i, 0.0) for i in range(len(items))]
    n = len(docs)
    avgdl = sum(len(d) for d in docs) / max(1, n)
    df: dict[str, int] = {}
    for d in docs:
        for t in set(d):
            df[t] = df.get(t, 0) + 1
    scored: list[tuple[int, float]] = []
    for idx, d in enumerate(docs):
        tf: dict[str, int] = {}
        for t in d:
            tf[t] = tf.get(t, 0) + 1
        score = 0.0
        for t in q:
            if t not in tf:
                continue
            idf = math.log(1 + (n - df.get(t, 0) + 0.5) / (df.get(t, 0) + 0.5))
            denom = tf[t] + _K1 * (1 - _B + _B * len(d) / max(1.0, avgdl))
            score += idf * tf[t] * (_K1 + 1) / denom
        # 题名命中比摘要命中更重要：同分时把题名里的词单独加权
        title_toks = set(tokenize(str(items[idx].get("title") or "")))
        score += 0.6 * sum(1 for t in q if t in title_toks)
        scored.append((idx, score))
    scored.sort(key=lambda x: -x[1])
    return scored


_SYS = (
    "你是文献检索的排序助手。给你一句用户查询和一批候选论文（编号、标题、年份、摘要片段），"
    "请按「这篇论文是否真的回应用户的检索意图」从高到低排序。\n"
    "只输出 JSON：{\"order\":[{\"n\":1,\"why\":\"为什么排这里（12 字以内）\"}]}。\n"
    "规则：n 必须是候选列表里出现过的编号，不得编造；按相关度降序；最多 10 条；"
    "明显不相关的不要放进 order；不要输出 JSON 以外的内容。"
)


def _candidates_block(items: list[dict]) -> str:
    lines = []
    for i, it in enumerate(items, 1):
        lines.append(
            f"[{i}] {it.get('title')} ({it.get('year') or '年份未知'}) "
            f"| {it.get('venue') or '来源未知'} | {(it.get('abstract') or '')[:260]}"
        )
    return "\n".join(lines)


async def rerank(query: str, items: list[dict], *, mock: bool = False, top: int | None = None,
                 max_candidates: int = 20) -> tuple[list[dict], str, str]:
    """返回 (排序后的 items, 用的方法, 给用户看的说明)。

    方法取值：`bm25`（本地粗排）、`llm`（模型细排）。任何一步失败都退回 bm25，
    并在说明里写清为什么——"重排没生效"是可以被看见的状态，不是静默降级。
    """
    top = top or len(items)
    if not items:
        return [], "bm25", ""
    order = bm25_order(query, items)
    ranked = [items[i] for i, _ in order]
    if mock:
        return ranked[:top], "bm25", "离线模式：按关键词相关度排序，未调用模型"
    if len(ranked) <= 2:
        return ranked[:top], "bm25", ""
    if not llm.llm_ready():
        return ranked[:top], "bm25", "没有配置模型 Key：按关键词相关度排序"
    # 精确命中（单篇/DOI）时排序没有意义，不要为一条结果付一次模型调用
    if len(items) == 1:
        return ranked[:top], "bm25", ""

    cand = ranked[:max_candidates]
    try:
        data = await asyncio.wait_for(llm.chat_json(
            _SYS,
            f"用户查询：{query}\n\n候选论文：\n{_candidates_block(cand)}",
            temperature=0.1,
            retries=0,
        ), timeout=config.FIND_LLM_TIMEOUT_S)
        order_raw = data.get("order") if isinstance(data, dict) else None
        if not isinstance(order_raw, list):
            return ranked[:top], "bm25", "模型返回的排序格式不对，已退回关键词排序"
        picked: list[int] = []
        whys: dict[int, str] = {}
        for entry in order_raw:
            if isinstance(entry, dict):
                n = entry.get("n")
                try:
                    n = int(n)
                except (TypeError, ValueError):
                    continue
            else:
                try:
                    n = int(entry)
                except (TypeError, ValueError):
                    continue
                entry = {}
            if 1 <= n <= len(cand) and n not in picked:
                picked.append(n)
                why = str(entry.get("why") or "").strip()[:40]
                if why:
                    whys[n] = why
        if not picked:
            return ranked[:top], "bm25", "模型没有给出有效排序，已退回关键词排序"
        head = []
        for rank, n in enumerate(picked):
            it = dict(cand[n - 1])
            why = whys.get(n, "")
            it["why"] = f"模型重排第 {rank + 1} 位" + (f"：{why}" if why else "")
            it["score"] = round(1.0 - rank * 0.02, 3)
            head.append(it)
        tail = [it for i, it in enumerate(cand, 1) if i not in picked]
        rest = ranked[len(cand):]
        return (head + tail + rest)[:top], "llm", ""
    except Exception as exc:  # noqa: BLE001 - 重排是增强，不是必需
        return ranked[:top], "bm25", f"模型重排没成功（{type(exc).__name__}），已退回关键词排序"
