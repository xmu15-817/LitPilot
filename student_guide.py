"""Concrete learning tasks derived from this run, without inventing conclusions."""
from datetime import date
import config


def guide(result):
    cutoff = date.today().year - config.RECENT_YEARS
    readings = [{"paper_id": p.paper_id, "title": p.title,
                 "role": "扩展主题背景（不替代原题证据）" if result.paper_scopes.get(p.paper_id, {}).get("role") == "background" else "基础候选（经典地位待导师确认）" if p.year and p.year < cutoff else "近年进展" if p.year else "年份待确认",
                 "task": "先读摘要与结论，写一句与研究问题的关系，再打开方法/结果页核对证据。"}
                for p in result.papers]
    actions = ["用一句话说明研究对象、研究任务和范围；避免只有“人工智能应用”这样的大题目。"]
    if not readings:
        failure = result.search_screening.get("failure_reason")
        if failure:
            actions = ["检索暂未取得材料。" + failure, "恢复连接后可使用原主题重试，或上传已确认相关的论文继续阅读。"]
        else:
            actions.append("当前检索条件下未找到材料，可调整年份范围或检索词，或上传已确认相关的论文继续阅读。")
    else:
        actions += [f"从本轮 {len(readings)} 篇中先选 {min(3, len(readings))} 篇，完成下方逐篇阅读任务。",
                    "逐项核对方法、数据集、指标的原文；缺失项保留原因，引用成果不能当作本文实验。",
                    "按研究路线整理已核对的材料，写清出处和限制；仍有疑问的内容先回原文核对，再决定是否用于写作。"]
    return {"research_question": result.research_brief.get("question") or result.topic,
            "readings": readings, "actions": actions,
            "outline": ["研究问题与范围：交代对象、任务、时间范围与材料来源。",
                        "研究路线：按方法或观点组织材料，说明每篇回应了什么问题。",
                        "证据与限制：分别报告原创实验、综述观点和不可直接比较的条件。",
                        "待验证问题：说明仍需补检索或请导师确认的内容，不宣称领域空白。"],
            "note": "按步骤整理阅读材料，回原文核对，并与导师讨论。引句定位和人工确认分别记录。"}
