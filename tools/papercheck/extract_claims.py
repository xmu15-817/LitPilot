#!/usr/bin/env python3
"""
extract_claims.py - 从论文纯文本中抽取「数据声明」候选句，生成 claims.json / CSV。

用途：paper-source-verifier Step 1 的辅助工具。
重要：输出是**候选清单**，必须人工通读补漏后才能作为最终 Claim Ledger。
      自动抽取会漏掉「见表 3」「同上」「如前文所述」等隐性引用，
      也会把纯年份、公式编号误判为数据。

用法：
    python extract_claims.py paper.txt
    python extract_claims.py paper.txt --out claims.json
    python extract_claims.py paper.txt --format csv --out claims.csv
    python extract_claims.py --text "根据国家统计局2023年数据，GDP增长5.2%[1]。" --out claims.json
    python extract_claims.py paper.txt --min-numbers 1 --context 1

依赖：仅 Python 标准库（3.8+）。PDF 请先转成带页码的纯文本：
    pdftotext -layout paper.pdf paper.txt
"""

import argparse
import csv
import json
import re
import sys
from pathlib import Path

if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


# ---------- 文本读取 ----------

def read_input(path=None, text=None):
    if text is not None:
        return text, "<inline>"
    if path is None:
        raise ValueError("需要提供输入文件路径或 --text")
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"文件不存在: {p}")
    raw = p.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
        try:
            return raw.decode(enc), str(p)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), str(p)


# ---------- 分句 ----------

# 保护小数/千分位中的点，只在「空白或行尾前的句点」处断句
_SENT_SPLIT = re.compile(
    r"(?<=[。！？；!?;])\s*|(?<=\.)\s+(?=[A-Z\u4e00-\u9fff\"'（(])|[\r\n]+"
)
_ABBREV = re.compile(r"\b(?:et al|etc|Fig|Figs|Table|Tab|No|Vol|pp|cf|e\.g|i\.e|vs|Dr|Prof)\.$", re.I)


_REF_ENTRY_RE = re.compile(r"^\s*(?:\[\d+\]|【\d+】)\s*\S")


def split_sentences(text):
    """按行切分；以 [n] 开头的参考文献整行保留，避免被作者名后的句点拆散。"""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if _REF_ENTRY_RE.match(line):
            out.append(line)
            continue
        buf = ""
        for part in _SENT_SPLIT.split(line):
            if not part:
                continue
            piece = part.strip()
            if not piece:
                continue
            buf = (buf + " " + piece).strip() if buf else piece
            if _ABBREV.search(buf):
                continue
            out.append(buf)
            buf = ""
        if buf:
            out.append(buf)
    return out


# ---------- 数值与来源线索 ----------

# 单位后缀按长度降序排列，保证「个百分点」「亿元」优先于「%」「亿」
_UNIT_SUFFIX = (
    r"(?:个百分点|basis points|万人|亿人|人次|千人|万元|亿元|美元|公斤|平方米|"
    r"million|billion|trillion|公里|公顷|百分点|bps|bp|kg|km|"
    r"%|％|‰|万|亿|千|人|个|元|吨|米|倍)"
)
_NUMBER_RE = re.compile(
    r"(?<![\d.])"  # 只挡「前面还是数字」，允许中文紧邻数字（如 增长5.2%）
    r"(?:[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?|[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)"
    r"(?:\s*" + _UNIT_SUFFIX + r")?"
    r"(?![\d.])"
)

_YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
# 日期/编号类噪声：整段先剔除，避免被切成多个数字
_DATE_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}[-/年]\d{1,2}[-/月]\d{1,2}日?(?!\d)")
_REFNO_RE = re.compile(r"\[\d+(?:\s*[-–,]\s*\d+)*\]|【\d+】")
_VERSION_RE = re.compile(r"\bv\d+(?:\.\d+)+\b", re.I)
_PAGENO_RE = re.compile(r"^\s*(?:第\s*\d+\s*页|Page\s*\d+|[-—]+\s*\d+\s*[-—]+)\s*$", re.I)
_HEADING_RE = re.compile(r"^\s*\d+(?:\.\d+)*\s*[\u4e00-\u9fffA-Za-z][^\d]{0,40}$")
_URL_RE = re.compile(r"(?:https?://|www\.)\S+")

# 来源线索：引用标号、作者年、中文引导词、URL/DOI、表图注、脚注
_SOURCE_PATTERNS = [
    (r"\[\d+(?:\s*[-–,]\s*\d+)*\]", "citation_number"),
    (r"【\d+】", "citation_number"),
    (r"\([^)]{0,60}(?:19|20)\d{2}[a-z]?\)", "author_year"),
    (r"（[^）]{0,60}(?:19|20)\d{2}[a-z]?）", "author_year"),
    (r"[（(]\s*\d{1,3}\s*[)）]", "footnote_marker"),
    (r"(?:根据|依据|据|按照|引自|转引自|参见|见|来源于|数据来源|资料来源|来源[：:]|数据来自|摘自|据.{0,12}(?:统计|报告|调查|公布|发布|数据显示))", "source_phrase"),
    (r"(?:https?://|www\.)[^\s，。；、）)】\]「」\"'，,;]+", "url"),
    (r"\b10\.\d{4,9}/\S+", "doi"),
    (r"DOI\s*[:：]", "doi_marker"),
    (r"(?:见表|见表\s*\d+|如图|见图|图\s*\d+|表\s*\d+|附表|附图)", "table_figure_ref"),
    (r"(?:作者整理|作者计算|根据.{0,20}整理|自行测算|笔者整理)", "author_calculated"),
    (r"(?:N\s*=\s*\d+|n\s*=\s*\d+|样本量|样本数)", "sample_size"),
]

_COMPILED_SOURCES = [(re.compile(p, re.I), tag) for p, tag in _SOURCE_PATTERNS]

# 明显的非数据噪声（公式编号、章节号、纯页码、参考文献条目序号）
_NOISE_RE = re.compile(
    r"^\s*(?:doi|DOI|http|www\.|ISBN|ISSN|收稿日期|基金项目|作者简介|通讯作者|参考文献|References|Bibliography)\b|^\s*\[\d+\]\s*$"
)


def extract_numbers(sentence):
    # 先屏蔽日期、引用标号、版本号、页码范围，避免把编号误当成数据
    masked = _DATE_RE.sub(" ", sentence)
    masked = _REFNO_RE.sub(" ", masked)
    masked = _VERSION_RE.sub(" ", masked)
    masked = re.sub(r"(?:https?://|doi\.org/|DOI\s*[:：]\s*)\S+", " ", masked)  # URL / DOI 链接
    masked = re.sub(r"\b10\.\d{4,9}/\S+", " ", masked)  # 裸 DOI
    masked = re.sub(r"(?<!\d)\d{2,4}\s*[-–]\s*\d{2,4}(?!\d)", " ", masked)  # 页码范围 112-130
    masked = re.sub(r"\b(?:19|20)\d{2}\b", " ", masked)  # 纯年份
    masked = re.sub(r"\b\d{1,3}\(\d{1,3}\)", " ", masked)  # 卷(期)号 35(4)
    found = []
    for m in _NUMBER_RE.finditer(masked):
        tok = m.group().strip()
        if not tok:
            continue
        # 剥掉纯 4 位年份（单独出现时通常是时间而非数据）
        if _YEAR_RE.fullmatch(tok):
            continue
        # 纯整数且不带单位、且位于句首（章节号/表号）时跳过
        found.append(tok)
    # 去重保序
    seen, out = set(), []
    for n in found:
        if n not in seen:
            seen.add(n)
            out.append(n)
    return out


def extract_source_hints(sentence):
    hints = []
    for regex, tag in _COMPILED_SOURCES:
        for m in regex.finditer(sentence):
            hints.append({"tag": tag, "text": m.group().strip()})
    # 去重
    seen, out = set(), []
    for h in hints:
        key = (h["tag"], h["text"])
        if key not in seen:
            seen.add(key)
            out.append(h)
    return out


def guess_type(sentence, hints):
    tags = {h["tag"] for h in hints}
    if "author_calculated" in tags:
        return "author_calculated"
    if any(t in tags for t in ("table_figure_ref", "sample_size")):
        return "figure_table"
    if any(t in tags for t in ("url", "doi", "doi_marker")):
        return "dataset_or_reference"
    if any(t in tags for t in ("citation_number", "author_year", "footnote_marker")):
        return "reference"
    if any(t in tags for t in ("source_phrase",)):
        return "statistic"
    return "background"


def guess_location(sentence, index, page_markers):
    """尽力猜测页码：文本中形如 '--- 第 3 页 ---' 或 '[Page 3]' 的标记。"""
    return page_markers.get(index, "")


def build_page_markers(text):
    marks = {}
    for m in re.finditer(r"(?:\[?\s*(?:Page|第)\s*(\d+)\s*(?:页)?\s*\]?|---\s*(\d+)\s*---)", text, re.I):
        marks[len(marks)] = m.group(1) or m.group(2)
    return marks


# ---------- 主流程 ----------

def extract(text, min_numbers=1, context=0):
    sentences = split_sentences(text)
    page_markers = build_page_markers(text)
    records = []
    for i, sent in enumerate(sentences):
        if _NOISE_RE.search(sent) or _PAGENO_RE.search(sent) or _HEADING_RE.search(sent):
            continue
        numbers = extract_numbers(sent)
        hints = extract_source_hints(sent)
        has_year = bool(_YEAR_RE.search(sent))
        # 候选条件：含数字，或含来源线索，或含年份+来源性词汇
        if len(numbers) < min_numbers and not hints:
            continue
        if not numbers and not (hints and has_year):
            continue
        rec = {
            "id": f"C{len(records) + 1:03d}",
            "quote": sent,
            "location": guess_location(sent, i, page_markers) or f"sentence#{i + 1}",
            "numbers": numbers,
            "years": _YEAR_RE.findall(sent),
            "source_hint": "; ".join(sorted({h["text"] for h in hints})),
            "hint_tags": sorted({h["tag"] for h in hints}),
            "claim_type": guess_type(sent, hints),
            "_sentence_index": i,
        }
        records.append(rec)
    if context:
        for rec in records:
            i = rec["_sentence_index"]
            lo, hi = max(0, i - context), min(len(sentences), i + context + 1)
            rec["context"] = " ".join(sentences[lo:hi])
    for rec in records:
        rec.pop("_sentence_index", None)
    return records


def summarize(records):
    by_type, by_tag = {}, {}
    for r in records:
        by_type[r["claim_type"]] = by_type.get(r["claim_type"], 0) + 1
        for t in r["hint_tags"]:
            by_tag[t] = by_tag.get(t, 0) + 1
    return {
        "total_claims": len(records),
        "with_numbers": sum(1 for r in records if r["numbers"]),
        "with_source_hint": sum(1 for r in records if r["source_hint"]),
        "without_source_hint": sum(1 for r in records if not r["source_hint"]),
        "by_claim_type": by_type,
        "by_hint_tag": by_tag,
    }


def write_csv(records, path):
    fields = ["id", "quote", "location", "numbers", "years", "source_hint", "hint_tags", "claim_type"]
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in records:
            row = dict(r)
            for k in ("numbers", "years", "hint_tags"):
                row[k] = "; ".join(row.get(k, []))
            row.pop("context", None)
            w.writerow({k: row.get(k, "") for k in fields})


def main():
    ap = argparse.ArgumentParser(description="抽取论文中的数据声明候选句（结果需人工复核）")
    ap.add_argument("input", nargs="?", help="纯文本文件路径（.txt/.md）")
    ap.add_argument("--text", help="直接传入文本字符串")
    ap.add_argument("--out", help="输出文件路径；不指定则输出到 stdout")
    ap.add_argument("--format", choices=("json", "csv"), default="json")
    ap.add_argument("--min-numbers", type=int, default=1, help="最少数值个数，默认 1")
    ap.add_argument("--context", type=int, default=0, help="附带前后 N 句上下文，默认 0")
    ap.add_argument("--summary-only", action="store_true", help="只输出统计摘要")
    args = ap.parse_args()

    try:
        text, src = read_input(args.input, args.text)
    except (ValueError, FileNotFoundError) as e:
        print(f"[错误] {e}", file=sys.stderr)
        return 2

    records = extract(text, min_numbers=args.min_numbers, context=args.context)
    summary = summarize(records)
    summary["source"] = src
    summary["warning"] = "候选清单：必须人工通读补漏，勿直接作为最终 Claim Ledger"

    if args.summary_only:
        payload = json.dumps(summary, ensure_ascii=False, indent=2)
        if args.out:
            Path(args.out).write_text(payload, encoding="utf-8")
            print(f"已写入 {args.out}")
        else:
            print(payload)
        return 0

    if args.format == "csv":
        if not args.out:
            print("[错误] CSV 格式需要 --out 指定输出文件", file=sys.stderr)
            return 2
        write_csv(records, args.out)
        print(f"已写入 {args.out}（{len(records)} 条）")
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    payload = json.dumps({"summary": summary, "claims": records}, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(payload, encoding="utf-8")
        print(f"已写入 {args.out}（{len(records)} 条）")
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
