"""Explicit focus constraints plus multi-keyword matching before relevance ranking."""
import math
import re
from tools.query_syntax import parse, render, matches

GENERIC = set("all abs not synthesis learning model models method methods based using via new deep neural network networks analysis study studies approach system systems data results survey review benchmark evaluation generation efficient towards toward large language languages training framework performance application applications artificial intelligence machine experiment experiments empirical comparative research for the and with on of to in a an".split())
AI = re.compile(r"\b(ai|artificial intelligence|machine learning|deep learning|neural|llms?|computer vision|reinforcement learning|transformers?|cnn|gnn|rnn|lstm|svm|random forests?|videomae|foundation models?|large (?:language|vision|multimodal) models?|conversational (?:\w+ ){0,4}agents?)\b|人工智能|深度学习|机器学习", re.I)
FOCUS_FAMILIES = [
    (r"visual analytics|visual analysis|visual data analysis|可视分析|视觉分析",
     ("visual analytics", "visual analysis", "visual data analysis", "image analysis", "可视分析", "视觉分析")),
    (r"image classification|图像分类", ("image classification", "visual classification", "图像分类")),
    (r"object detection|目标检测", ("object detection", "object detector", "目标检测")),
    (r"retrieval.augmented generation|检索增强生成", ("retrieval augmented generation", "retrieval-augmented generation", "rag", "检索增强生成")),
]


def tokens(text):
    return [t for t in re.findall(r"[a-z][a-z0-9-]{2,}", text.casefold()) if t not in GENERIC]


def contains(text, term):
    if re.search(r"[\u4e00-\u9fff]", term):
        return term in text
    return re.search(r"(?<!\w)" + re.escape(term) + r"(?:s)?(?!\w)", text) is not None


class Gate:
    def __init__(self, queries, topic=""):
        self.queries = queries
        structured = any(re.search(r'\b(?:AND|OR|NOT)\b|[()]', q) for q in queries)
        self.boolean = [parse(q) for q in queries] if structured else []
        intent = " ".join([topic, *queries]).casefold()
        focus_text = topic.casefold() if structured else intent
        self.focus = [aliases for pattern, aliases in FOCUS_FAMILIES if re.search(pattern, focus_text)]
        self.allow_bibliometric = bool(re.search(r"bibliometric|scientometric|文献计量|科学计量", intent))
        # A bare AI query is broad. When a specific task is present, AI alone cannot satisfy it.
        self.require_ai = bool(AI.search(intent)) and bool(self.focus) and not any("rag" in aliases for aliases in self.focus)
        self.cores = [set(tokens(q)) for q in queries if tokens(q)]
        self.common = set.intersection(*self.cores) if self.cores else set()
        self.qualifiers = self.common - {word for aliases in self.focus for term in aliases for word in tokens(term)}

    def reason(self, title, abstract):
        text = (title + " " + (abstract or "")).casefold()
        bibliometric = re.search(r"bibliometric|scientometric|文献计量|科学计量|based on literature", title, re.I)
        bibliometric = bibliometric or re.search(r"\b(bibliometric|scientometric|citespace|vosviewer)\b|文献计量|科学计量", abstract or "", re.I)
        if self.focus and not self.allow_bibliometric and bibliometric:
            return "主题是技术应用，候选主要研究文献计量，不能仅凭提及主题词入选"
        for aliases in self.focus:
            if not any(contains(text, term) for term in aliases):
                return "未同时命中核心研究对象：" + " / ".join(aliases[:3])
        if self.require_ai and not AI.search(text):
            return "命中研究对象，但题名/摘要未体现 AI 方法关联"
        if self.boolean:
            if not any(matches(tree, text, contains, GENERIC) is not False for tree in self.boolean):
                return "未满足检索式中的核心概念组合（同义表述按OR匹配）"
            return ""
        if self.focus:
            if self.qualifiers and not all(contains(text, term) for term in self.qualifiers):
                return "缺少共同保留的主题限定词：" + "、".join(sorted(self.qualifiers))
            return ""
        if not self.cores:
            return ""
        if self.common and not all(contains(text, term) for term in self.common):
            return "缺少各检索式共同保留的核心主题词：" + "、".join(sorted(self.common))
        if not any(sum(contains(text, term) for term in core) >= max(1, math.ceil(len(core) * 2 / 3)) for core in self.cores):
            return "只匹配了零散词，未满足核心主题组合"
        return ""


def conjunctive_query(query):
    if re.search(r'\b(?:AND|OR|NOT)\b|[()]', query):
        return render(parse(query), arxiv=True)
    if ":" in query:
        return query.strip()
    gate = Gate([query])
    if gate.focus:
        groups = ["(" + " OR ".join(f'all:"{t}"' for t in aliases if t.isascii()) + ")" for aliases in gate.focus]
        if gate.require_ai:
            groups.append('(all:"artificial intelligence" OR all:"machine learning" OR all:"deep learning" OR all:neural OR all:transformer OR all:"large language model")')
        groups.extend(f'all:"{term}"' for term in sorted(gate.qualifiers))
        return " AND ".join(groups)
    words = re.findall(r"[A-Za-z0-9][A-Za-z0-9-]*", query)
    return " AND ".join(f'all:"{word}"' for word in words if word.lower() not in {"and", "or", "not"})
