"""Explain shortfalls and propose explicit, bounded follow-up searches."""
import re

from tools.query_syntax import normalize_query

MAX_ATTEMPTS = 3
LABELS = {"retry": "原条件重试", "years": "扩大年份补充", "keywords": "扩展关键词补充", "topic": "扩展主题补充", "pending": "处理待完成论文"}


def wider_topic(topic):
    replacements = [("行人意图预测", "交通参与者行为预测"), ("行人行为预测", "交通参与者行为预测"),
                    ("智能驾驶", "智能交通"), ("自动驾驶", "智能交通"), ("片段切分与重排序", "检索增强生成"),
                    ("片段切分", "检索增强生成")]
    for source, target in replacements:
        if source in topic:
            return target if target in topic else topic.replace(source, target)
    for marker in ("中的", "中", "：", ":"):
        if marker in topic:
            parent = topic.split(marker)[0].strip()
            if len(parent) >= 3:
                return parent
    return ""  # Unknown parent concepts must be supplied and confirmed by the user.


def proposals(result):
    years = result.recent_years if result.recent_years is not None else 5
    expanded = 10 if 0 < years < 10 else min(100, years + 10) if 0 < years < 100 else 0
    terms = []
    for axis in result.topic_map.get("axes", []):
        for term in axis.get("terms", []):
            if isinstance(term, str) and term.strip() and term not in terms:
                terms.append(term)
    extra = [str(axis.get("query", "")) for axis in result.topic_map.get("axes", [])]
    queries = []
    for q in [*result.search_queries, *extra]:
        try:
            clean = normalize_query(q)
        except ValueError:
            continue
        if clean not in queries:
            queries.append(clean)
    if len(queries) <= len(result.search_queries) and terms:
        aliases = " OR ".join('"' + t.replace('"', '') + '"' for t in terms[:8])
        queries.append('(' + aliases + ')')
    return {"years": expanded, "queries": queries[:6], "terms": terms[:12], "topic": wider_topic(result.search_topic or result.topic)}


def assess(result, failure=None):
    failure = failure or {}
    screening = result.search_screening
    direct = [p for p in result.papers if result.paper_scopes.get(p.paper_id, {}).get("role") != "background"]
    full = [p for p in direct if p.status.value == "fetched"]
    reason = failure.get("reason") or screening.get("failure_reason", "")
    category = failure.get("code", "") or screening.get("failure_code", "")
    if not category and reason:
        category = "filtered_out" if re.search("筛|剔除|无关", reason) else "network" if re.search("HTTP|超时|连接|timeout", reason, re.I) else "no_results"
    if result.execution_budget.get("partial"):
        category = "time_budget"
        reason = "本轮达到时间预算，已保留当前材料。可按原条件继续处理，复用已经完成的论文抽取。"
    elif direct and len(full) < len(direct):
        category = "fulltext"
        reason = f"已找到 {len(direct)} 篇相关论文，其中 {len(direct)-len(full)} 篇当前未取得可用全文；可重试下载或上传 PDF。扩大主题不能解决全文权限问题。"
    elif category == "network" or (not category and screening.get("source_errors")):
        category = "network"
        reason = "部分数据库连接失败，当前覆盖不完整。可按原条件重试，已有材料保留。 " + reason
    elif category and not direct:
        pass
    elif len(direct) < (result.requested_limit or 5):
        category = "too_few" if direct else "no_results"
        reason = f"当前相关材料 {len(direct)} 篇，目标 {result.requested_limit or 5} 篇；保留已有成果，可确认调整条件后补搜。"
    else:
        category, reason = "complete", "当前材料数量达到本轮目标；仍需逐项核对证据。"
    attempts = len(result.scope_history)
    return {"version": 1, "category": category, "reason": reason, "needs_attention": category != "complete",
            "current_count": len(direct), "fulltext_count": len(full), "background_count": len(result.papers)-len(direct),
            "requested": result.requested_limit, "attempt": attempts, "max_attempts": MAX_ATTEMPTS,
            "can_supplement": attempts < MAX_ATTEMPTS, "proposals": proposals(result),
            "scope_note": "保留原题与旧结果；更宽主题新增的背景材料单列，不据此替代原题结论。",
            "added_count": result.scope_history[-1].get("added_count", 0) if attempts else 0}


def finish(result, failure=None):
    result.recovery = assess(result, failure)
    if result.scope_history:
        last = result.scope_history[-1]
        note = f"本轮补搜：{LABELS[last['kind']]}，新增 {last.get('added_count', 0)} 篇，复用 {last.get('reused_count', 0)} 篇。原题：{result.topic}；本轮检索主题：{result.search_topic}。扩展范围材料不自动代表原题证据。"
        result.judgement.scope_note = (result.judgement.scope_note + " " + note).strip()
    return result
