"""在线问 AI：把"这个工具怎么用"和"我这几个会话到底跑出了什么"喂给模型。

这里只做三件事：拼系统提示、把选中会话的**真实结果**压成上下文、调模型。
不缓存、不落盘——聊天记录只存在浏览器里（用户自己的会话）。
"""

from __future__ import annotations

import json
from typing import Iterable

import config
import reviewing
from tools.cell_evidence import metric_summary
from tools.comparisons import comparison_summary
from schema import EvidenceLevel, RunResult

MAX_CONTEXT_CHARS = 12000
MAX_RUNS = 8

# 前置文档：模型不知道这个产品是什么，全靠这一段。写得具体一点，
# 让"怎么用 / 三个功能区能干什么 / 指标什么意思"都能答得出来。
BRIEF = """\
你是 LitPilot 的使用助手。LitPilot 是一个中文的文献综述工作台，本地运行（默认 http://127.0.0.1:8000）。
它只有一条链路：拆题 → 检索 → 逐篇精读 → 横向对比 → 逐条核对 → 归纳共识与空白。

三个功能区（左侧栏）：
1) 写综述：输入研究主题，跑一轮后得到「对比表 + 一句话结论 + 下一步方向 + 研究判断」。
   表里每篇论文会标证据等级：A=全文里逐字找到；B=全文里有但需推断；C=只有摘要或二手；
   D=没核到。只有 A/B 级能进结论，C/D 只进"空白"和"局限"。
   六步：界定问题与边界、检索近五年代表工作、逐篇精读并抽取字段、横向对比成表、
   逐条核对出处、归纳共识与空白。跑之前可选方向或改检索词（90 秒超时自动放行），
   跑的时候可以暂停/继续、结束任务。
2) 找论文：多源合并（arXiv / OpenAlex / Semantic Scholar / DOAJ / Crossref / 模型联网补漏），
   去重后按相关度排序，能按题目直接找，也能只给 arXiv 编号或 DOI；勾选几篇可直接带进"写综述"精读。
3) 核对论文：拿一篇论文，把带数字的声明逐条翻回来源，回答"这个数能不能追到一个真实存在、
   能打开、数对得上的来源"。判定：VERIFIED / MISMATCH / MISATTRIBUTED / NOT_FOUND /
   UNVERIFIABLE / SUSPECT / SELF。它只陈述事实，不作学术不端定性；"搜不到"不等于"不存在"。

其他要点：
- 设置：左下角「模型设置」，可以按 API Key 分组管理模型列表、测试连接、保存后立即生效。
- 离线语料模式：不调用模型、不联网，用内置样例跑通全流程，适合演示。
- 指标：CCR 仅代表引句可定位比例，不是结论正确率；字段完整率仅表示已抽取字段齐全。
- 单元格未核验的数字不得当作已证实数值。即使原文定位成功，数值对象与实验语境仍须复核。
- 同名数据集/指标不代表数值可比较；检查划分、协议、定义、量纲和训练/推理设置。
- 研究方向是待验证假设；本轮材料缺口不等于领域空白，未抽取到不等于作者未报告。
- 数据都落在 data/（runs 是每轮的 JSON/JSONL，可回放）。

回答规则：
- 中文，简洁，先给结论再给依据；不超过 200 字，除非用户明确要求展开。
- 只依据上面的产品说明和用户选中的会话上下文回答；两者都没有的，直接说"这个我不知道/没跑过"，
  不要编造功能、指标或论文。
- 用户问"怎么用"时，按界面位置（左栏 / 中栏 / 右栏）给操作步骤。
- 不要假称自己执行了操作；你只能回答问题。\
"""


def _fmt_row(i: int, row) -> str:
    metrics = "、".join(metric_summary(m) for m in row.metrics) or "未抽取到"
    return (
        f"{i}. {row.title}（{row.year or '年份未知'}）"
        f"｜类型：{row.paper_type}（{row.type_reason}）"
        f"｜方法：{row.method or '未抽取到'}"
        f"｜作者实验数据集：{row.dataset or '未抽取到'}"
        f"｜指标：{metrics}"
        f"｜综述范围：{row.review_scope}｜分类框架：{row.taxonomy}｜观点：{row.key_findings}"
        f"｜缺失原因：{'；'.join(r.message for r in row.missing_reasons.values())}"
        f"｜最弱证据：{row.worst_level.value}"
    )


def _safe_run_id(run_id: str) -> str:
    """run_id 来自前端（勾选的会话），拼进路径前必须白名单化。"""
    cleaned = "".join(ch for ch in (run_id or "") if ch.isalnum() or ch in "-_")
    return cleaned[:64]


def _run_summary(run_id: str) -> str:
    run_id = _safe_run_id(run_id)
    if not run_id:
        return "- （会话里没有有效的 run_id，跳过）"
    """把一轮运行压成"表 + 结论"，和追问用的是同一套取舍：只放这一轮真正跑出来的东西。"""
    path = config.RUNS_DIR / f"{run_id}.json"
    if not path.exists():
        return f"- （{run_id} 的结果文件不在磁盘上，跳过）"
    try:
        data = RunResult.model_validate_json(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 坏文件不该让整次对话失败
        return f"- （{run_id} 的结果文件读不出来，跳过）"
    lines = [f"- 主题：{data.topic}（{data.started_at}）", reviewing.context_note(run_id)]
    lines.append("本轮材料不代表完整领域；" + comparison_summary(data.table))
    if data.table:
        lines.append("  对比表：")
        lines += [f"  {_fmt_row(i, r)}" for i, r in enumerate(data.table, 1)]
    usable = [c for c in data.claims if c.level in (EvidenceLevel.A, EvidenceLevel.B)]
    if usable:
        lines.append("  引句可定位的结论（语义尚未核验）：")
        lines += [f"  · {c.text[:90]}" for c in usable[:8]]
    if data.judgement:
        jd = data.judgement
        if jd.scope_version >= 1:
            lines.append(jd.scope_note)
            if jd.consensus:
                lines.append("  本轮材料观察：" + "；".join(x[:60] for x in jd.consensus[:3]))
            if jd.gaps:
                lines.append("  本轮材料缺口：" + "；".join(x[:60] for x in jd.gaps[:3]))
        else:
            lines.append("  历史报告未完成范围校验，旧研究判断不作为已核验材料使用。")
    if data.metrics:
        m = data.metrics
        definition = "字段填充率" if m.field_definition_version >= 3 else "实验字段完整率（旧口径）"
        lines.append(f"  指标：CCR {m.ccr:.0%}、{definition} {m.field_completeness:.0%}、"
                     f"论文 {m.papers_total} 篇、结论 {m.claims_total} 条")
    return "\n".join(lines)


def build_context(contexts: Iterable[dict]) -> tuple[str, list[str]]:
    """把用户勾选的会话压成上下文。返回 (正文, 实际用到的会话标题)。"""
    if not contexts:
        return "", []
    parts: list[str] = []
    used: list[str] = []
    for ctx in contexts:
        if len(parts) >= MAX_RUNS:
            break
        module = str(ctx.get("module") or "")
        title = str(ctx.get("title") or "未命名会话")
        head = f"### [{module}] {title}"
        body: list[str] = []
        run_ids = [str(r) for r in (ctx.get("runIds") or []) if r][:3]
        for rid in run_ids:
            body.append(_run_summary(rid))
        if ctx.get("topic"):
            body.insert(0, f"主题：{ctx['topic']}")
        if ctx.get("note"):
            body.append(f"备注：{ctx['note']}")
        if ctx.get("report"):
            body.append(f"核对报告：{json.dumps(ctx['report'], ensure_ascii=False)[:600]}")
        if not body:
            body.append("（这个会话还没有跑出结果）")
        parts.append(head + "\n" + "\n".join(body))
        used.append(title)
    text = "\n\n".join(parts)[:MAX_CONTEXT_CHARS]
    return text, used


AUDIT_RULES = """\

用户上传了一份**已经写完的论文报告**，要求你审阅并给出修改意见。必须遵守：
1. 逐条核验报告里的每一个数据、每一条结论的出处——除非那是报告自己的实验得出的结论。
2. 可用的出处只有三种：报告里标注的文献、你手上的会话上下文、以及「补充参考材料」里的内容。
3. 核不到出处的，明确写「核不到出处」，并说明缺什么（缺 DOI / 缺原文 / 材料里没有这条）；
   绝对不许编造来源、数字或页码。
4. 如果报告的说法与来源冲突，必须指出冲突：报告写 X，来源 Y 写的是什么。
5. 最后给修改意见，分「必须改 / 建议改 / 存疑」三档，每条都写清依据。
6. 先给一段总体判断，再分条列；不要假装自己下载过论文或查过数据库。\
"""


def build_materials(attachments: list[dict]) -> tuple[str, list[str], bool]:
    """把聊天里上传的材料读出来。返回 (正文, 用到的文件名, 是否含待审报告)。"""
    if not attachments:
        return "", [], False
    import uploads  # 延迟导入：chat 模块本身不依赖存储

    parts: list[str] = []
    used: list[str] = []
    has_report = False
    for a in attachments[:6]:
        name = str(a.get("name") or "未命名文件")
        kind = "report" if a.get("kind") == "report" else "ref"
        text = uploads.read_material(str(a.get("id") or ""))
        if not text:
            continue
        if kind == "report":
            has_report = True
        label = "待审的论文报告" if kind == "report" else "补充参考材料"
        parts.append(f"### {label}：{name}\n{text[:18000]}")
        used.append(name)
    return "\n\n".join(parts)[:40000], used, has_report


def system_prompt(context_text: str, material_text: str = "", has_report: bool = False) -> str:
    prompt = BRIEF
    if material_text:
        prompt += "\n\n下面是用户这次上传的材料（原文摘录）：\n" + material_text
    if has_report:
        prompt += AUDIT_RULES
    if context_text:
        prompt += ("\n\n下面是用户勾选的会话上下文（真实运行结果，回答时优先引用它们）：\n"
                   + context_text)
    else:
        prompt += "\n\n用户这次没有选任何会话作为上下文。"
    return prompt

