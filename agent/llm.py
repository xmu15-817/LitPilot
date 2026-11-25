"""模型层：负责"想"的部分。

有 API Key 就调用 DeepSeek；没有 Key、断网、或者调用失败，
自动退回本地模板，保证演示不会因为模型挂掉而崩。

Key 填在哪：项目根目录的 .env 文件，一行：
    DEEPSEEK_API_KEY=sk-xxxx
（双击 打开配置.bat 就能编辑它）
"""

import json
import os
import re
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
API_URL = "https://api.deepseek.com/chat/completions"
MODEL = "deepseek-chat"


def _read_key() -> str:
    """先用环境变量，其次读 .env 文件。"""
    key = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
    if key:
        return key
    env_file = BASE / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line.startswith("DEEPSEEK_API_KEY"):
                return line.split("=", 1)[-1].strip().strip('"').strip("'")
    return ""


def _parse_json(text: str) -> dict:
    """模型有时会包着代码块标记，这里统一拆出来。"""
    text = text.strip()
    text = re.sub(r"^```(?:json)?", "", text).strip()
    text = re.sub(r"```$", "", text).strip()
    try:
        return json.loads(text)
    except Exception:
        match = re.search(r"\{.*\}", text, re.S)
        if match:
            return json.loads(match.group(0))
        raise


class MockLLM:
    """本地模板：不联网也能跑，用于兜底。"""

    name = "本地模板（未配置 Key）"

    def plan(self, topic: str) -> list[str]:
        t = topic.strip() or "检索增强生成"
        return [
            f"界定「{t}」的核心问题与边界",
            f"检索「{t}」近五年的代表性工作",
            "逐篇抽取方法、数据集与评价指标",
            f"横向对比「{t}」的技术路线差异",
            "逐条核对结论是否有原文出处",
        ]

    def critique(self, rows: list[dict]) -> list[str]:
        issues = []
        for i, r in enumerate(rows, start=1):
            if r.get("source_level") != "fulltext":
                issues.append(f"第 {i} 行《{r['title']}》只有摘要证据，需要重新拉取全文再核对")
        return issues

    def ask(self, rows: list[dict], insight: dict, question: str) -> str:
        """没有模型时的追问：只把表里相关的行摘出来，不编。"""
        hits = [r for r in rows if any(k in r["title"].lower() for k in question.lower().split())]
        if not hits:
            return ("未配置模型，无法生成分析。下面是对比表的原始内容，供你人工查看：\n"
                    + "\n".join(f"- {r['title']}（{r.get('year')}）：{r.get('method')}｜{r.get('dataset')}｜{r.get('metric')}"
                                for r in rows))
        return "未配置模型。与你问题相关的论文：\n" + "\n".join(
            f"- 《{r['title']}》：{r.get('method')}｜{r.get('dataset')}｜{r.get('metric')}" for r in hits)

    def directions(self, topic: str) -> list[str]:
        """没有模型时的方向候选：给三个通用的深入角度。"""
        return ["方法对比", "评测与基准", "应用与落地"]

    def insight(self, rows: list[dict], topic: str = "") -> dict:
        """没有模型时的研究判断：只根据表里的字段做最保守的归纳。"""
        datasets = [r.get("dataset") for r in rows if r.get("dataset") not in (None, "", "未抽取到")]
        metrics = [r.get("metric") for r in rows if r.get("metric") not in (None, "", "未报告具体数值")]
        consensus = []
        if datasets:
            consensus.append({"point": f"这批工作在 {datasets[0]} 等基准上评测", "evidence": []})
        if metrics:
            consensus.append({"point": "多数工作报告了指标数值，但口径不完全一致", "evidence": []})
        return {
            "consensus": consensus or [{"point": "这批论文的共性结论需要人工阅读后归纳", "evidence": []}],
            "disagreements": [{"point": "未配置模型，无法自动比对结论冲突", "evidence": []}],
            "gaps": [{"point": "未配置模型，无法自动生成研究空白", "basis": "需要 LLM 参与"}],
        }


class DeepSeekLLM(MockLLM):
    """真模型：规划与自查都交给它，失败自动退回模板。"""

    def __init__(self) -> None:
        self.key = _read_key()
        self.name = "DeepSeek（真模型）" if self.key else MockLLM.name
        self.last_error = ""

    def _chat(self, system: str, user: str, timeout: int = 45, json_mode: bool = True) -> str:
        payload = {
            "model": MODEL,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": 0.3,
        }
        if json_mode:  # 追问返回自然语言，不能强加 JSON 模式
            payload["response_format"] = {"type": "json_object"}
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(API_URL, data=body, headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.key}",
        })
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data["choices"][0]["message"]["content"]

    def plan(self, topic: str) -> list[str]:
        if not self.key:
            return super().plan(topic)
        try:
            text = self._chat(
                "你是文献综述助手的规划模块。只输出 JSON，不要解释。",
                f"研究主题：{topic}\n"
                "请拆成 5 个有先后依赖的子任务，每个不超过 30 字，覆盖：界定问题、检索、抽取、对比、核对。\n"
                '输出格式：{"subquestions": ["...", "...", "...", "...", "..."]}',
            )
            items = _parse_json(text).get("subquestions", [])
            items = [str(x).strip() for x in items if str(x).strip()]
            return items[:6] or super().plan(topic)
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            self.name = "本地模板（模型调用失败）"
            return super().plan(topic)

    def ask(self, rows: list[dict], insight: dict, question: str) -> str:
        """基于本次已读论文回答追问；没有依据就直说没有。"""
        if not self.key:
            return super().ask(rows, insight, question)
        try:
            brief = "\n".join(
                f"{i}. 《{r['title']}》({r.get('year')})｜方法:{r.get('method')}｜数据集:{r.get('dataset')}"
                f"｜指标:{r.get('metric')}｜证据:{'全文' if r.get('source_level') == 'fulltext' else '仅摘要'}"
                for i, r in enumerate(rows, start=1))
            insight_text = json.dumps(insight or {}, ensure_ascii=False)[:1500]
            return self._chat(
                "你是严谨的文献综述作者。只能用给定论文作答，引用时用《标题片段》标注。"
                "如果这些论文没有覆盖问题，就明确说“检索到的论文未覆盖这一点”，不要编造。回答控制在 150 字内。",
                f"本次已读论文：\n{brief}\n\n已有的研究判断（JSON）：{insight_text}\n\n"
                f"用户追问：{question}",
                json_mode=False,
            ).strip()
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            return super().ask(rows, insight, question)

    def directions(self, topic: str) -> list[str]:
        """给 3 个可以深入的方向，供用户中途选择。"""
        if not self.key:
            return super().directions(topic)
        try:
            text = self._chat(
                "你是研究助理。只输出 JSON，不要解释。",
                f"研究主题：{topic}\n请给出 3 个可以深入的具体研究方向，"
                "要有区分度（分别侧重方法、评测、应用或某个具体子问题），每条不超过 18 个字。\n"
                '输出格式：{"directions": ["...", "...", "..."]}',
            )
            items = _parse_json(text).get("directions", [])
            items = [str(x).strip() for x in items if str(x).strip()]
            return items[:3] or super().directions(topic)
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            return super().directions(topic)

    def insight(self, rows: list[dict], topic: str = "") -> dict:
        """研究判断：共识 / 争议 / 空白。失败一律退回模板，不编。"""
        if not self.key:
            return super().insight(rows, topic)
        try:
            brief = "\n".join(
                f"{i}. {r['title'][:70]} | 年份{r.get('year')} | 方法:{str(r.get('method'))[:60]} "
                f"| 数据集:{r.get('dataset')} | 指标:{r.get('metric')}"
                for i, r in enumerate(rows, start=1))
            text = self._chat(
                "你是严谨的文献综述作者。只输出 JSON，不要解释。不许编造论文里没有的内容。",
                f"研究主题：{topic}\n下面是已抽取的论文信息（每行一篇）：\n{brief}\n\n"
                "请只基于以上信息，输出三部分：\n"
                "1) consensus：2-3 条这批工作较一致的结论；\n"
                "2) disagreements：1-2 条结论互相矛盾或口径不一致之处，没有就给空数组；\n"
                "3) gaps：1-2 条尚未被覆盖的研究空白，必须说明依据。\n"
                '格式：{"consensus":[{"point":"...","evidence":["论文标题片段"]}],'
                '"disagreements":[{"point":"...","evidence":["..."]}],'
                '"gaps":[{"gap":"...","basis":"..."}]}',
            )
            data = _parse_json(text)
            for k in ("consensus", "disagreements", "gaps"):
                data.setdefault(k, [])
            return data
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            return super().insight(rows, topic)

    def critique(self, rows: list[dict]) -> list[str]:
        if not self.key:
            return super().critique(rows)
        try:
            brief = "\n".join(
                f"{i}. {r['title'][:60]} | 证据: {r.get('source_level')}" for i, r in enumerate(rows, start=1)
            )
            text = self._chat(
                "你是严谨的审稿人。只输出 JSON，不要解释。",
                "下面是文献对比表的每一行，以及它有没有全文证据。\n"
                f"{brief}\n"
                "请找出证据不足（source_level 不是 fulltext）的行，用一句话指出问题。\n"
                '输出格式：{"issues": ["第 2 行《标题》只有摘要，需要核对全文"]}；全部合格就输出 {"issues": []}',
            )
            issues = _parse_json(text).get("issues", [])
            return [str(x).strip() for x in issues if str(x).strip()]
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            return super().critique(rows)


def get_llm() -> MockLLM:
    """有 Key 返回真模型，没有返回模板。"""
    return DeepSeekLLM()