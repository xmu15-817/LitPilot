"""编排层：Agent 的"大脑"。

流程：规划 → 检索 → 读全文 → 抽取 → 记忆 → 成表 → 自查 → 交付。
每一步都 yield 一个事件，前端把它们实时显示出来。

真实数据来源：arXiv（见 arxiv.py）。断网时自动降级：
  实时检索 → 本地缓存 → 演示数据；PDF → 摘要 → 标注"仅摘要"。
"""

import asyncio
import json
import os
from datetime import datetime
from pathlib import Path

from . import access, tools
from .llm import get_llm

RUNS = Path(__file__).resolve().parent.parent / "runs"
FAULT = os.environ.get("LITPILOT_DEMO_FAULT") == "1"   # 演示"自查-重试"时打开
OFFLINE = os.environ.get("LITPILOT_OFFLINE") == "1"   # 现场断网时打开


def _now() -> str:
    return datetime.now().strftime("%H:%M:%S")


class LitPilot:
    def __init__(self) -> None:
        self.llm = get_llm()
        self.memory: list[dict] = []
        self.topic = ""
        self.rows: list[dict] = []
        self.insight_data: dict = {}
        self.trace: list[dict] = []
        RUNS.mkdir(exist_ok=True)
        self.trace_file = RUNS / f"trace-{datetime.now():%Y%m%d-%H%M%S}.jsonl"

    def _log(self, event: dict) -> dict:
        event["time"] = _now()
        self.trace.append(event)
        with self.trace_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
        return event

    async def run(self, topic: str, choose=None, limit: int = 5):
        """choose 是一个可选的异步回调：收到 3 个方向后返回用户选择。

        不传 choose 时（评测脚本）跳过选择，按原主题继续。
        """
        topic = (topic or "").strip() or "retrieval augmented generation"
        yield self._log({"type": "start", "topic": topic, "model": self.llm.name})
        await asyncio.sleep(0.3)

        # 1. 规划
        plan = self.llm.plan(topic)
        yield self._log({"type": "plan", "items": plan})
        await asyncio.sleep(0.5)

        # 1.5 人机协同：把方向交给用户，选完再重排计划
        options = self.llm.directions(topic)
        if options:
            yield self._log({"type": "choice", "question": "接下来聚焦哪个方向？也可以自己写一个。",
                             "options": options})
            picked = None
            if choose is not None:
                try:
                    picked = await choose(options)
                except Exception:
                    picked = None
            picked = (picked or "").strip()
            if picked:
                focused = f"{topic}（聚焦：{picked}）"
                yield self._log({"type": "step", "n": 0, "title": "按选择调整计划",
                                 "detail": f"聚焦方向：{picked}"})
                plan = self.llm.plan(focused)
                topic = focused
                yield self._log({"type": "plan", "items": plan, "revised": True})
            else:
                yield self._log({"type": "step", "n": 0, "title": "未选择，按原主题继续",
                                 "detail": "评测或无人值守模式"})

        # 2. 检索（真实 arXiv）
        yield self._log({"type": "step", "n": 1, "title": "检索候选论文", "detail": "调用 arXiv 接口，按相关度排序"})
        found = tools.search_papers(topic, limit=max(1, min(20, limit)), offline=OFFLINE)
        source = found[0].get("source", "arxiv") if found else "none"
        label = {"arxiv": "arXiv 实时结果", "cache": "本地缓存（离线可用）", "demo": "演示数据（网络不可用）"}.get(source, source)
        yield self._log({
            "type": "tool", "name": "search_papers",
            "args": {"topic": topic, "limit": limit, "offline": OFFLINE},
            "result": {"source": label, "papers": [
                {"id": p["id"], "title": p["title"], "year": p.get("year"), "url": p.get("url")} for p in found
            ]},
        })
        await asyncio.sleep(0.6)

        # 3. 逐篇读全文 + 抽取
        rows = []
        for i, paper in enumerate(found, start=1):
            yield self._log({"type": "step", "n": 2, "title": f"精读第 {i} 篇", "detail": paper["title"][:70]})
            force = (FAULT and i == 3)          # 演示：第三篇故意失败
            doc = {"text": paper.get("abstract", ""), "source_level": "abstract", "note": "已跳过（演示故障）"} \
                if force else tools.fetch_paper(paper)
            parsed = tools.parse_sections(paper, doc)
            claims = tools.extract_claims(paper, parsed)
            self.memory.append({"kind": "paper", "id": paper["id"], "title": paper["title"], "claims": len(claims)})
            rows.append({
                "id": paper["id"], "title": paper["title"], "year": paper.get("year", ""),
                "url": paper.get("url", ""),
                "method": parsed["method"], "dataset": parsed["dataset"],
                "metric": parsed["metric"], "result": parsed["result"],
                "source_level": parsed["source_level"],
                "access": access.check(paper),
            })
            yield self._log({
                "type": "tool", "name": "fetch_paper + parse_sections",
                "args": {"paper": paper["id"], "pdf": paper.get("pdf", "")},
                "result": {"note": doc.get("note"), "source_level": parsed["source_level"],
                           "sections": parsed.get("sections", []), "claims": claims},
            })
            await asyncio.sleep(0.4)

        yield self._log({
            "type": "memory", "note": "把检索结果与论文要点写入长期记忆库",
            "size": len(self.memory),
            "items": [m.get("title", m.get("topic", "")) for m in self.memory][-5:],
        })
        await asyncio.sleep(0.4)

        # 4. 成表
        yield self._log({"type": "step", "n": 3, "title": "生成对比表", "detail": "汇总方法、数据集、指标与证据等级"})
        table_md, rows = tools.build_table(rows)
        yield self._log({"type": "table", "markdown": table_md, "rows": rows})
        await asyncio.sleep(0.6)

        # 5. 自查：证据不足的重新抓一次全文
        yield self._log({"type": "step", "n": 4, "title": "逐条核对出处", "detail": "检查每条结论是否有全文支撑"})
        weak = [r for r in rows if not tools.verify_citation(r)]
        if weak:
            names = "、".join(f"《{r['title'][:28]}》" for r in weak)
            yield self._log({"type": "critic", "level": "warn",
                             "message": f"{names} 只有摘要证据，重新抓全文", "issues": [r["id"] for r in weak]})
            await asyncio.sleep(0.5)
            yield self._log({"type": "step", "n": 5, "title": "触发重试", "detail": f"重新下载 {len(weak)} 篇的 PDF"})
            for r in weak:
                paper = next((p for p in found if p["id"] == r["id"]), {"id": r["id"], "abstract": ""})
                # 重试走真实路径：演示故障只发生在第一次抓取，重试必须能救回来
                doc = tools.fetch_paper(paper)
                if doc.get("source_level") == "fulltext":
                    parsed = tools.parse_sections(paper, doc)
                    r.update({k: parsed[k] for k in ("method", "dataset", "metric", "result")})
                    r["source_level"] = "fulltext"
                    self.memory.append({"kind": "repair", "id": r["id"], "note": "补充全文证据"})
                yield self._log({"type": "tool", "name": "fetch_paper(force=True)",
                                 "args": {"paper": r["id"]},
                                 "result": {"note": doc.get("note"), "source_level": r["source_level"]}})
                await asyncio.sleep(0.3)
            table_md, rows = tools.build_table(rows)
            yield self._log({"type": "table", "markdown": table_md, "rows": rows})
            remaining = [r for r in rows if not tools.verify_citation(r)]
            yield self._log({"type": "critic", "level": "ok" if not remaining else "warn",
                             "message": ("全部结论均可核对到全文出处" if not remaining
                                         else f"仍有 {len(remaining)} 篇只拿到摘要，已在表中标注")})
        else:
            yield self._log({"type": "critic", "level": "ok", "message": "全部结论均可核对到全文出处"})
        await asyncio.sleep(0.4)

        # 5.5 研究判断：共识 / 争议 / 空白
        yield self._log({"type": "step", "n": 6, "title": "归纳共识与空白",
                         "detail": "基于对比表生成研究判断"})
        insight = self.llm.insight(rows, topic)
        self.rows, self.insight_data = rows, insight
        yield self._log({"type": "insight", "data": insight})

        # 6. 交付
        full = sum(1 for r in rows if r["source_level"] == "fulltext")
        final = (f"## 结论\n\n围绕「{topic}」检索到 {len(rows)} 篇论文，其中 {full} 篇读到全文、"
                 f"{len(rows) - full} 篇仅有摘要。\n\n" + table_md +
                 "\n\n> 每条结论都带原文出处；证据不足的条目已标为“仅摘要”，不计入结论。")
        yield self._log({"type": "final", "markdown": final})
        yield self._log({"type": "done", "stats": {
            "papers": len(rows), "fulltext": full,
            "steps": len(self.trace), "trace_file": str(self.trace_file),
        }})
    # ---- 追问：使用本次已读论文与判断，不重新检索 ----
    def snapshot(self) -> dict:
        return {"topic": self.topic, "rows": self.rows, "insight": self.insight_data}

    def answer(self, question: str) -> str:
        return self.llm.ask(self.rows, self.insight_data, question)