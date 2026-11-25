"""工具层：Agent 的"手"。

每个函数只做一件小事，输入输出都是普通字典。
真实数据来自 arXiv；网络不通时自动退回本地缓存，最后才用演示数据。
"""

import io
import json
import re
from pathlib import Path

from . import arxiv

BASE = Path(__file__).resolve().parent.parent
DEMO = {p["id"]: p for p in json.loads((BASE / "data" / "papers.json").read_text(encoding="utf-8"))}
PDF_CACHE = BASE / "data" / "cache" / "pdf"
PDF_CACHE.mkdir(parents=True, exist_ok=True)

# 常见数据集与指标，用来从正文里"找证据"，比凭空猜可靠
# 数据集别名表：同一个数据集论文里有各种写法（NQ / Natural Questions / NQ-open）
DATASET_ALIASES = {
    "Natural Questions": ["natural questions", "nq-open", "nq"],
    "TriviaQA": ["triviaqa", "trivia qa"],
    "WebQuestions": ["webquestions", "web questions", "webq", "webqs"],
    "MS MARCO": ["ms marco", "msmarco", "ms-marco"],
    "BEIR": ["beir"],
    "SQuAD": ["squad", "squad2.0", "squad v2"],
    "MMLU": ["mmlu"],
    "PopQA": ["popqa", "pop qa"],
    "ARC": ["arc-challenge", "arc-easy", "arc"],
    "PubHealth": ["pubhealth", "pub health"],
    "HotpotQA": ["hotpotqa", "hotpot qa"],
    "2WikiMultihopQA": ["2wikimultihopqa", "2wiki-multihop", "2wiki"],
    "FEVER": ["fever"],
    "KILT": ["kilt"],
    "BioASQ": ["bioasq"],
    "CoQA": ["coqa"],
    "GSM8K": ["gsm8k"],
    "NarrativeQA": ["narrativeqa", "narrative qa"],
    "BoolQ": ["boolq", "bool q"],
    "SciFact": ["scifact"],
    "FiQA": ["fiqa"],
    "TREC-COVID": ["trec-covid", "trec covid", "treccovid"],
    "MuSiQue": ["musique"],
    "ASQA": ["asqa"],
    "ELI5": ["eli5"],
    "QAMPARI": ["qampari"],
    "StrategyQA": ["strategyqa", "strategy qa"],
    "CommonsenseQA": ["commonsenseqa", "commonsense qa"],
    "NFCorpus": ["nfcorpus", "nfc corpus"],
    "SCIDOCS": ["scidocs"],
    "ArguAna": ["arguana"],
    "Touché": ["touche"],
    "LoTTE": ["lotte"],
    "ToolBench": ["toolbench"],
    "WebArena": ["webarena"],
    "MMLU-Pro": ["mmlu-pro", "mmlu pro"],
    "Qasper": ["qasper"],
    "MultiFieldQA": ["multifieldqa", "multi-field qa"],
}
METRICS = ["accuracy", "F1", "EM", "exact match", "nDCG@10", "nDCG", "ROUGE", "BLEU",
           "perplexity", "pass@1", "recall@20", "MRR"]


def _pdf_text(data: bytes) -> str:
    """把 PDF 字节变成纯文本（只读前 10 页，够用且快）。"""
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    return "\n".join((page.extract_text() or "") for page in reader.pages[:10])


def search_papers(topic: str, limit: int = 5, offline: bool = False) -> list[dict]:
    """检索论文：arXiv 实时 → 缓存 → 本地演示数据（逐级降级）。"""
    try:
        return arxiv.search(topic, max_results=limit, offline=offline)
    except Exception as exc:
        print(f"[search_papers] arXiv 不可用，退回演示数据：{exc}")
    demo = []
    for pid, p in list(DEMO.items())[:limit]:
        demo.append({
            "id": pid, "title": p["title"], "abstract": p["abstract"],
            "authors": [p["authors"]], "year": str(p["year"]),
            "url": p.get("url", ""), "pdf": p.get("url", ""),
            "source": "demo",
        })
    return demo


def _download_pdf(paper: dict, force: bool = False) -> Path | None:
    """把 PDF 存到本地（表格抽取要用原文件，不能只有文本）。"""
    pid = re.sub(r"[^0-9A-Za-z.]", "_", paper.get("id", "unknown"))
    path = PDF_CACHE / f"{pid}.pdf"
    if path.exists() and not force:
        return path
    try:
        url = paper.get("pdf") or f"https://arxiv.org/pdf/{paper['id']}"
        path.write_bytes(arxiv._http_get(url, timeout=60))
        return path
    except Exception:
        return None


def fetch_paper(paper: dict, force: bool = False) -> dict:
    """抓正文：先看本地缓存，再下载 PDF 解析，失败就退回摘要。"""
    pid = re.sub(r"[^0-9A-Za-z.]", "_", paper.get("id", "unknown"))
    cache = PDF_CACHE / f"{pid}.txt"
    if cache.exists() and not force:
        return {"id": pid, "text": cache.read_text(encoding="utf-8"), "source_level": "fulltext",
                "note": "本地缓存", "pdf_path": str(PDF_CACHE / f"{pid}.pdf") if (PDF_CACHE / f"{pid}.pdf").exists() else None}

    if paper.get("source") == "demo" and pid in DEMO:
        p = DEMO[pid]
        text = "\n".join([p["abstract"], p["method"], p["dataset"], p["metric"], p["result"]])
        return {"id": pid, "text": text, "source_level": "fulltext", "note": "演示数据"}

    try:
        url = paper.get("pdf") or f"https://arxiv.org/pdf/{paper['id']}"
        data = arxiv._http_get(url, timeout=60)
        text = _pdf_text(data)
        if len(text) < 800:
            raise ValueError("PDF 里没抽到足够文字")
        cache.write_text(text, encoding="utf-8")
        pdf_path = PDF_CACHE / f"{pid}.pdf"
        pdf_path.write_bytes(data)
        return {"id": pid, "text": text, "source_level": "fulltext",
                "note": "现场下载", "pdf_path": str(pdf_path)}
    except Exception as exc:
        return {
            "id": pid,
            "text": paper.get("abstract", ""),
            "source_level": "abstract",
            "note": f"PDF 不可用（{type(exc).__name__}），先用摘要",
            "pdf_path": None,
        }


def _reflow(text: str) -> str:
    """把"每行一个词"的 PDF 文本拼回句子。

    很多 PDF 抽出来是 "We | present | a | methodology" 这种碎片，
    句子切分会完全失效，所以先拼回段落再处理。
    """
    out, buf = [], []
    for raw in text.split("\n"):
        s = raw.strip()
        if not s:
            if buf:
                out.append(" ".join(buf))
                buf = []
            continue
        buf.append(s)
        joined = " ".join(buf)
        if len(joined) > 100 or re.search(r"[.!?]\s*$", joined):
            out.append(joined)
            buf = []
    if buf:
        out.append(" ".join(buf))
    return "\n".join(out)


PROPOSE_KEYS = ["we propose", "we present", "we introduce", "we develop", "our approach",
                "this paper presents", "this paper proposes", "we design", "we build",
                "we survey", "we review", "in this paper"]
RESULT_KEYS = ["outperform", "improve", "achiev", "surpass", "better than", "reduc"]

# 只认"指标 + 数字"的组合，避免把正文里随便出现的 accuracy 当成本文指标
# 三种写法都常见："accuracy of 93%"、"93% accuracy"、"F1 of 42.3"（很多论文不带百分号）
_METRIC_NAMES = r"(accuracy|f1(?:-score)?|exact match|ndcg(?:@\d+)?|rouge(?:-[a-z]+)?|bleu|perplexity|pass@\d|mrr|recall@\d+)"
_SCORE = r"(\d{1,3}(?:\.\d+)?)\s?(%?)"
METRIC_RE = re.compile(r"\b" + _METRIC_NAMES + r"\b[^.\d]{0,30}?" + _SCORE, re.I)
METRIC_RE_REV = re.compile(_SCORE + r"[^.\d]{0,20}?\b" + _METRIC_NAMES + r"\b", re.I)

# 章节标题的常见写法（PDF 抽出来后经常带编号，比如 "3.1 Method"）
HEADINGS = {
    "abstract": ["abstract"],
    "methods": ["method", "methods", "approach", "methodology", "proposed method", "our method"],
    "experiments": ["experiment", "experiments", "experimental setup", "evaluation", "evaluations", "results"],
    "conclusion": ["conclusion", "conclusions", "discussion"],
}


def _clean_heading(line: str) -> str:
    """把 "3.1 Method:" 变成 "method"。"""
    s = re.sub(r"^[\s\d.、]+", "", line.strip().lower())
    s = re.sub(r"[^a-z&\s-]", "", s)
    return s.strip()


def split_sections(text: str, limit: int = 80000) -> dict:
    """把论文正文按章节切开。

    论文的数字几乎都写在 Experiments/Results 里，先把范围缩小再抽，
    比在全文里乱找准确得多——这是这一步的关键。
    """
    sections: dict[str, list[str]] = {"front": []}
    current = "front"
    for line in text[:limit].split("\n"):
        head = _clean_heading(line)
        matched = None
        if 0 < len(line.strip()) <= 60 and head:
            for name, hints in HEADINGS.items():
                if any(head == h or head.startswith(h + " ") or head == h + "s" for h in hints):
                    matched = name
                    break
        if matched:
            current = matched
            sections.setdefault(current, [])
        else:
            sections.setdefault(current, []).append(line)
    return {k: "\n".join(v) for k, v in sections.items() if "".join(v).strip()}


def _sentences(text: str) -> list[str]:
    return [" ".join(s.split()) for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]


def _pick(sents: list[str], keys: list[str], limit: int = 220) -> str | None:
    for s in sents:
        low = s.lower()
        if any(k in low for k in keys):
            return s[:limit]
    return None


def _find_dataset(sents: list[str]) -> str | None:
    """按别名匹配数据集名。

    用字母数字边界而不是 \b，否则 NQ 会命中 NQS，ARC 会命中 ARCHITECTURE。
    """
    for s in sents:
        low = s.lower()
        for canonical, aliases in DATASET_ALIASES.items():
            for alias in aliases:
                if re.search(r"(?<![a-z0-9])" + re.escape(alias) + r"(?![a-z0-9])", low):
                    return canonical
    return None


def _dataset_from_captions(text: str, window: int = 400) -> str | None:
    """在 "Table N" / "Figure N" 附近的文字里找数据集名（表注常写 "Results on NQ"）。"""
    for m in TABLE_CAP_RE.finditer(text):
        chunk = text[m.start(): m.start() + window]
        found = _find_dataset(_sentences(chunk))
        if found:
            return found
    return None


def _looks_like_score(value: str, pct: str) -> bool:
    """42.3 或 93% 才算分数；光秃秃的整数多半是章节号。"""
    return pct == "%" or "." in value


def _find_metric(sents: list[str]) -> str | None:
    for s in sents:
        m = METRIC_RE.search(s)
        if m and _looks_like_score(m.group(2), m.group(3)):
            name = m.group(1)
            name = name.upper() if len(name) <= 3 else name
            return f"{name} {m.group(2)}{'%' if m.group(3) else ''}"
    for s in sents:
        m = METRIC_RE_REV.search(s)
        if m and _looks_like_score(m.group(1), m.group(2)):
            name = m.group(3)
            name = name.upper() if len(name) <= 3 else name
            return f"{name} {m.group(1)}{'%' if m.group(2) else ''}"
    return None


METRIC_COLUMNS = {
    "f1": "F1", "exact match": "EM", "em": "EM", "accuracy": "Accuracy", "acc": "Accuracy",
    "rouge": "ROUGE", "bleu": "BLEU", "ndcg": "nDCG", "mrr": "MRR", "recall": "Recall",
}


TABLE_CAP_RE = re.compile(r"\btable\s+\d+\b", re.I)


def _metric_from_table_captions(text: str, window: int = 900) -> str | None:
    """三线表没有竖线，pdfplumber 认不出；改在 "Table 3" 附近的文字里找 "F1 42.3"。"""
    for m in TABLE_CAP_RE.finditer(text):
        chunk = text[m.start(): m.start() + window]
        value = _find_metric(_sentences(chunk))
        if value:
            return value
    return None


def _pdf_tables(pdf_path: str, max_pages: int = 10) -> list[list[list[str]]]:
    """把 PDF 里的表格读出来（这是纯文本抽取拿不到的部分）。"""
    import pdfplumber
    tables = []
    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages[:max_pages]:
            for table in page.extract_tables() or []:
                if table and len(table) >= 2:
                    tables.append(table)
    return tables


def _metric_from_tables(tables: list[list[list[str]]]) -> str | None:
    """在表格里找"指标列 + 最佳数值"。

    优先取标注 Ours/Our 的那一行，没有就取该列最大值。
    """
    for table in tables:
        header = [(c or "").strip().lower() for c in table[0]]
        for ci, head in enumerate(header):
            name = next((v for k, v in METRIC_COLUMNS.items() if k in head), None)
            if not name:
                continue
            ours, values = None, []
            for row in table[1:]:
                if ci >= len(row):
                    continue
                cell = (row[ci] or "").strip()
                m = re.match(r"^(\d{1,3}(?:\.\d+)?)$", cell)
                if not m:
                    continue
                value = float(m.group(1))
                values.append(value)
                first = (row[0] or "").lower()
                if "our" in first or "ours" in first or "this work" in first:
                    ours = value
            if values:
                best = ours if ours is not None else max(values)
                return f"{name} {best:g}"
    return None


def parse_sections(paper: dict, doc: dict) -> dict:
    """抽方法/数据集/指标/结论。

    顺序：先从摘要里拿"方法句"和"结论句"（摘要最干净），
    再到 Experiments 章节里找"数据集 + 指标数值"（数字都在那儿）。
    找不到就写"未抽取到"，绝不编。
    """
    raw = doc.get("text", "")
    text = _reflow(raw)                      # 句子抽取用"拼回去"的文本
    abstract = " ".join((paper.get("abstract") or "").split()) or text[:1500]
    abs_sents = _sentences(abstract)
    sections = split_sections(raw)           # 章节定位用原始文本（标题行没被拼掉）

    method_src = " ".join(sections.get("methods", "").split())[:4000] or abstract
    if sections.get("experiments"):
        exp_sents = _sentences(" ".join(sections["experiments"].split())[:30000])
    else:  # 没定位到章节：只用带实验味道的句子，避免把引言当实验
        keys = ["experiment", "evaluat", "benchmark", "results", "table", "we compare"]
        exp_sents = [s for s in _sentences(text[:60000]) if any(k in s.lower() for k in keys)][:200]

    method = (_pick(abs_sents, PROPOSE_KEYS)
              or _pick(_sentences(method_src), PROPOSE_KEYS)
              or (abs_sents[0][:220] if abs_sents else None)
              or "未抽取到（建议人工核对）")

    dataset = (_find_dataset(exp_sents)
               or _find_dataset(abs_sents)
               or _dataset_from_captions(text)
               or _dataset_from_captions(raw)
               or _find_dataset(_sentences(method_src))
               or _find_dataset([s for s in _sentences(text[:50000])
                                if any(k in s.lower() for k in
                                       ("evaluat", "experiment", "benchmark", "dataset", "we test", "results on"))])
               or "未抽取到")

    # 四层兜底：实验段 → 摘要 → 表格 → 全文（最后这层召回高但可能不准，故仍保留）
    metric = _find_metric(exp_sents) or _find_metric(abs_sents)

    if metric is None and doc.get("pdf_path"):
        try:
            metric = _metric_from_tables(_pdf_tables(doc["pdf_path"]))
            if metric:
                metric += "（表格）"
        except Exception:
            metric = None

    if metric is None:
        metric = _metric_from_table_captions(text) or _metric_from_table_captions(raw)
        if metric:
            metric += "（表注附近）"

    metric = metric or _find_metric(_sentences(text)) or "未报告具体数值"

    result = (_pick(abs_sents, RESULT_KEYS)
              or _pick(exp_sents, RESULT_KEYS)
              or (abs_sents[-1][:220] if abs_sents else None)
              or "未抽取到")

    return {
        "method": method,
        "dataset": dataset,
        "metric": metric,
        "result": result,
        "sections": [name for name in ("methods", "experiments") if name in sections],
        "source_level": doc.get("source_level", "abstract"),
    }


def extract_claims(paper: dict, parsed: dict) -> list[dict]:
    """把四块内容整理成带出处的结论条目。"""
    claims = []
    for field in ("method", "dataset", "metric", "result"):
        claims.append({
            "field": field,
            "value": parsed.get(field, ""),
            "source": f"{paper.get('id')}#{field}",
            "source_level": parsed.get("source_level", "abstract"),
        })
    return claims


def build_table(rows: list[dict]) -> tuple[str, list[dict]]:
    head = ["论文", "年份", "方法", "数据集", "指标", "证据", "获取"]
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for r in rows:
        lines.append("| {t} | {y} | {m} | {d} | {k} | {lv} | {ac} |".format(
            t=r["title"][:60], y=r.get("year", ""), m=r.get("method", "")[:60],
            d=r.get("dataset", ""), k=r.get("metric", ""),
            lv="全文" if r.get("source_level") == "fulltext" else "仅摘要",
            ac=(r.get("access") or {}).get("label", "-")))
    return "\n".join(lines), rows


def verify_citation(row: dict) -> bool:
    """这条结论有没有全文出处。"""
    return row.get("source_level") == "fulltext"