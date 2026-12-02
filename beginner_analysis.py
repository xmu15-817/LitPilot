"""Evidence-linked explanations for a first reading of a topic."""
from schema import EvidenceLevel

SECTIONS = ("overview", "concepts", "routes", "synthesis", "disagreements", "reading_order")


def build(topic, rows, claims, raw=None):
    located = {c.claim_id: c for c in claims if c.evidence and
               c.level in {EvidenceLevel.A, EvidenceLevel.B} and c.evidence.matching_version >= 2}
    by_paper = {}
    for claim in located.values():
        by_paper.setdefault(claim.paper_id, []).append(claim)
    result = {"version": 1, "source": "evidence_outline", "sections": {k: [] for k in SECTIONS},
              "note": "以下为本轮材料的阅读解释与机器归纳，点开依据可核对原文。"}
    sections = result["sections"]
    if not located:
        result["note"] = "本轮尚无可定位的结论，取得原文证据后再生成主题解释与比较。"
        return result
    if len(by_paper) < 2:
        result["note"] += " 当前只有一篇材料具备可定位的结论，补充材料后再进行跨论文比较。"
    def block(text, refs, kind="observation"):
        return {"text": text, "claim_ids": refs, "paper_ids": list(dict.fromkeys(located[r].paper_id for r in refs)), "kind": kind}
    first = next(iter(located.values()))
    sections["overview"] = [block(f"围绕「{topic}」，可先从这条已定位的材料观察开始理解：{first.text}", [first.claim_id])]
    for row in rows:
        support = by_paper.get(row.paper_id, [])
        if not support:
            continue
        refs = [support[0].claim_id]
        sections["routes"].append(block(f"《{row.title}》给出的切入点是：{support[0].text}", refs))
        sections["reading_order"].append(block(f"先读《{row.title}》的摘要，再读下方引句及上下文，记录它对研究问题的回答。", refs, "reading"))
    if len(by_paper) >= 2:
        pair = [v[0] for v in list(by_paper.values())[:2]]
        sections["synthesis"] = [block(f"本轮材料分别提供了两条观察：{pair[0].text}；{pair[1].text}。可围绕它们回答的问题组织综述。", [c.claim_id for c in pair])]
        sections["disagreements"] = [block("比较这些观察时，先核对研究对象、概念定义与研究设计。当前证据不足以直接判断它们是否互相矛盾，需结合引句上下文继续阅读。", [c.claim_id for c in pair], "interpretation")]
    raw = raw if isinstance(raw, dict) else {}
    accepted = 0
    for key in SECTIONS:
        entries = raw.get(key)
        if not isinstance(entries, list):
            continue
        parsed = []
        for entry in entries[:4]:
            if not isinstance(entry, dict) or not isinstance(entry.get("text"), str):
                continue
            text = entry["text"].strip()[:1000]
            refs = entry.get("claim_ids")
            if not text or not isinstance(refs, list) or not refs or not all(isinstance(r, str) and r in located for r in refs):
                continue
            if key in {"synthesis", "disagreements"} and len({located[r].paper_id for r in refs}) < 2:
                continue
            # Reject unbounded novelty and automatic performance claims.
            if any(word in text for word in ("首次", "填补空白", "整个领域", "所有研究", "显著优于", "必然导致")):
                continue
            kind = "interpretation" if key == "disagreements" or entry.get("kind") == "interpretation" else "reading" if key == "reading_order" else "observation"
            parsed.append(block(text, list(dict.fromkeys(refs))[:8], kind))
        if parsed:
            sections[key] = parsed
            accepted += len(parsed)
    if accepted:
        result["source"] = "model_with_located_references"
    return result


def evidence_prompt(claims):
    return [{"claim_id": c.claim_id, "paper_id": c.paper_id, "text": c.text,
             "quote": c.evidence.quote, "page": c.evidence.page}
            for c in claims if c.evidence and c.level in {EvidenceLevel.A, EvidenceLevel.B}
            and c.evidence.matching_version >= 2][:40]
