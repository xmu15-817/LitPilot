"""Synth: 把对比表归纳成"共识 / 分歧 / 空白"，再给出三个下一步方向。

两条路，按顺序走：

1. 有模型（不是 mock 且配了 key）→ 让模型只基于表格与已核对结论写，
   提示词里明令"不得引用表外论文"，每条后面用（）注明依据的论文简称。
2. 没有模型 / 模型失败 / 输出不合规 → 规则生成（source 标 "rule"）。

规则版不是糊弄：它数的是表里的东西（哪些数据集重合、指标口径是否一致、
几篇字段不全、几篇被排除），这些数字本来就是答辩时要念的。
"""

from __future__ import annotations

import json
from collections import Counter

import config
import llm
from schema import Claim, EvidenceLevel, Judgement, TableRow

MAX_BULLETS = 3

SYSTEM = """你是文献综述助手，只根据用户给出的对比表与结论列表做归纳。
硬性要求：
1. 不得引入表外论文或外部知识；表里没写的不要编。
2. 每条结论不超过 60 个汉字，结尾用（）注明依据的论文简称，例如（Chunking）。
3. 只输出 JSON，字段固定：consensus / divergence / gaps / followups / inspiration，
   都是字符串数组。
4. consensus 写"多篇做法一致的地方"，divergence 写"做法或口径不一致的地方"，
   gaps 写"这些论文共同没做的事"，followups 写 3 个可以继续研究的方向（不带括号注）。
5. 证据不足（等级 C/D）的论文不能用来支撑 consensus，只能进 gaps。
6. inspiration 写 2-3 条"开题灵感"：每条是一个具体、能动手的实验设想，
   必须落在表里某篇的做法或某个空白上（例如"把 X 论文的切分粒度做成消融，
   补上它们都没报的 k 值敏感性"），40 字以内，不许写成"值得进一步研究"。"""


def _short(title: str, n: int = 22) -> str:
    title = (title or "").strip()
    return title if len(title) <= n else title[: n - 1] + "…"


def _norm(text: str) -> str:
    return "".join((text or "").lower().split())


def _overlap(a: str, b: str) -> bool:
    a, b = _norm(a), _norm(b)
    return bool(a and b and (a in b or b in a))


def _brief(rows: list[TableRow], claims: list[Claim]) -> str:
    lines = ["## 对比表（只用这些）"]
    for i, r in enumerate(rows, 1):
        metrics = "、".join(f"{m.name}={m.value}" for m in r.metrics) or "未报告"
        lines.append(
            f"{i}. {_short(r.title, 30)}（{r.year or '年份未知'}）"
            f"｜方法：{(r.method or '未报告')[:90]}"
            f"｜数据集：{(r.dataset or '未报告')[:50]}"
            f"｜指标：{metrics}"
            f"｜最弱证据：{r.worst_level.value}"
            f"｜{'已进入结论' if r.used_in_conclusion else '因证据不足被排除'}"
        )
    usable = [c for c in claims if c.level in (EvidenceLevel.A, EvidenceLevel.B)]
    if usable:
        lines.append("\n## 已核对结论（每条都能在原文找到）")
        for c in usable[:12]:
            lines.append(f"- {c.text[:80]}")
    weak = [c for c in claims if c.level not in (EvidenceLevel.A, EvidenceLevel.B)]
    if weak:
        lines.append("\n## 未能核对的结论（只能进空白，不能进共识）")
        for c in weak[:6]:
            lines.append(f"- {c.text[:80]}")
    return "\n".join(lines)


def _history_block(history: list[dict] | None) -> str:
    """Background from earlier runs on a相近 topic. Never evidence for this run."""
    if not history:
        return ""
    lines = ["\n## 同主题历史记忆（仅作背景，不得当作证据，不得据此写共识）"]
    for h in history[:5]:
        bits = [str(h.get("title", ""))[:60]]
        if h.get("year"):
            bits.append(str(h["year"]))
        if h.get("method"):
            bits.append(f"方法：{str(h['method'])[:60]}")
        if h.get("dataset"):
            bits.append(f"数据集：{str(h['dataset'])[:40]}")
        lines.append("- " + "｜".join(b for b in bits if b))
    return "\n".join(lines)


def _rules(topic: str, rows: list[TableRow], claims: list[Claim]) -> Judgement:
    usable = [r for r in rows if r.used_in_conclusion]
    excluded = [r for r in rows if not r.used_in_conclusion]
    consensus: list[str] = []
    divergence: list[str] = []
    gaps: list[str] = []

    # ---- 共识：数据集 / 指标有没有重复出现 ----
    datasets = [r.dataset for r in usable if r.dataset and r.dataset not in ("未报告", "未抽取到")]
    for ds, n in Counter(_norm(d) for d in datasets).most_common(1):
        if n >= 2 and ds:
            people = [r for r in usable if _norm(r.dataset) == ds]
            names = "、".join(_short(r.title, 16) for r in people[:3])
            consensus.append(f"{n} 篇论文都在同一数据集上评测，数字可以横向比（{names}）")
            break
    metric_names = Counter(m.name for r in usable for m in r.metrics)
    if metric_names:
        name, n = metric_names.most_common(1)[0]
        if n >= 2:
            consensus.append(f"{n} 篇论文都报告了 {name} 指标，是最直接的比较口径")
    if not consensus and usable:
        years = [r.year for r in usable if r.year]
        span = f"{min(years)}–{max(years)}" if years else "近几年"
        consensus.append(f"这批工作都围绕「{topic[:18]}」展开，时间跨度 {span}，属于同一研究脉络")

    # ---- 分歧：路线与口径 ----
    methods = [r.method for r in usable if r.method]
    if len(methods) >= 2:
        labels = "；".join(f"{_short(r.title, 14)} → {(r.method or '')[:14]}" for r in usable[:3])
        divergence.append(f"技术路线不统一，{len(set(methods))} 种做法并存：{labels}")
    if len(metric_names) >= 3:
        top = "、".join(k for k, _ in metric_names.most_common(3))
        divergence.append(f"评测口径分散（{top} 混用），跨论文的数字不能直接相减")
    if len(usable) >= 2 and len({r.year for r in usable if r.year}) >= 3:
        ys = sorted({r.year for r in usable if r.year})
        divergence.append(f"年份跨度 {ys[0]}–{ys[-1]}，早期与近期工作的评测设置并不可比")
    if not divergence:
        divergence.append("样本量太小，暂时看不出明确的分歧点（本轮只有可引用工作若干篇）")

    # ---- 空白：字段不全 / 被排除 / 共性局限 ----
    incomplete = [r for r in rows if not (r.method and r.dataset and r.metrics)]
    if incomplete:
        names = "、".join(_short(r.title, 14) for r in incomplete[:3])
        gaps.append(f"{len(incomplete)} 篇没有同时给全方法、数据集与指标，跨篇只能定性比较（{names}）")
    if excluded:
        names = "、".join(_short(r.title, 14) for r in excluded[:3])
        gaps.append(f"{len(excluded)} 篇因证据等级不足被排除在结论之外，需要人工复核原文（{names}）")
    weak_claims = [c for c in claims if c.level not in (EvidenceLevel.A, EvidenceLevel.B)]
    if weak_claims:
        gaps.append(f"{len(weak_claims)} 条结论只能核对到摘要或定位不到出处，属于本轮的证据空白")
    if not gaps:
        gaps.append("本轮没有发现明显的证据缺口，但这只说明这 5 篇内部自洽，不代表领域已无空白")

    follow: list[str] = []
    if datasets:
        follow.append(f"只收在 {datasets[0][:24]} 上做过实验的工作，把数字比到底")
    follow.append("限定最近两年的工作，看评测口径会不会收敛")
    if incomplete:
        follow.append("先把缺数据集/指标的论文剔除，再重跑一次对比")
    else:
        follow.append("加入人工复核环节，抽查被排除论文是否真的不可核对")

    # 开题灵感：比"下一步方向"再具体一层——指向一个能动手的小实验，
    # 而且必须落在本轮已经看见的东西上（缺的字段、只报了一个点的指标、被排除的论文）。
    inspire: list[str] = []
    if datasets and usable:
        # 数据集字段常是"NaturalQuestions, HotpotQA"这种列表，取第一个就够了；
        # 整串塞进句子里会变成"在 NaturalQuestions, Ho 上"这种断掉的半截词。
        first_ds = datasets[0].split(",")[0].split("、")[0].strip()[:20]
        inspire.append(f"在 {first_ds} 上做一次粒度/参数消融，补上它们只报单点的缺口")
    if incomplete:
        names = "、".join(_short(r.title, 12) for r in incomplete[:2])
        inspire.append(f"把 {names} 缺的数据集与指标补齐后重跑同一套对比，看结论会不会翻")
    if excluded:
        inspire.append(f"逐条复核被排除的 {len(excluded)} 篇：是方法确实弱，还是只是没报全")
    if weak_claims:
        inspire.append(f"把 {len(weak_claims)} 条弱证据结论回原文定位，标出'论文没写'与'我们没抽到'")
    if len(inspire) < 2:
        span = ""
        years = sorted({r.year for r in usable if r.year})
        if len(years) >= 2:
            span = f"（{years[0]}–{years[-1]}）"
        inspire.append(f"沿「{topic[:16]}」这条线{span}做一次年度切片，看指标口径是否在收敛")

    return Judgement(
        consensus=consensus[:MAX_BULLETS],
        divergence=divergence[:MAX_BULLETS],
        gaps=gaps[:MAX_BULLETS],
        followups=follow[:3],
        inspiration=inspire[:3],
        source="rule",
    )


async def judgement(topic: str, rows: list[TableRow], claims: list[Claim], *, mock: bool,
                    history: list[dict] | None = None) -> Judgement:
    if mock or not config.llm_ready() or not rows:
        return _rules(topic, rows, claims)

    try:
        user = f"研究题目：{topic}\n\n{_brief(rows, claims)}{_history_block(history)}"
        raw = await llm.chat_json(SYSTEM, user, retries=1)
        data = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        jd = _rules(topic, rows, claims)
        jd.source = "rule（模型调用失败，已降级）"
        return jd

    def pick(key: str, limit: int) -> list[str]:
        v = data.get(key)
        if not isinstance(v, list):
            return []
        out = [str(x).strip() for x in v if str(x).strip()]
        return out[:limit]

    jd = Judgement(
        consensus=pick("consensus", MAX_BULLETS),
        divergence=pick("divergence", MAX_BULLETS),
        gaps=pick("gaps", MAX_BULLETS),
        followups=pick("followups", 3),
        inspiration=pick("inspiration", 3),
        source="llm",
    )
    if not (jd.consensus or jd.divergence or jd.gaps):
        # 模型给了空壳就退回规则，别让界面出现三个空框
        fb = _rules(topic, rows, claims)
        fb.source = "rule（模型输出不完整，已降级）"
        return fb
    if not jd.followups:
        jd.followups = _rules(topic, rows, claims).followups
    if not jd.inspiration:
        jd.inspiration = _rules(topic, rows, claims).inspiration
    return jd
