"""arXiv 检索客户端（只用标准库，方便在任何电脑上跑）。

这一个文件就是"让 Agent 真能查到论文"的地方：
  search("retrieval augmented generation")
  -> [{"id": "2005.11401", "title": "...", "abstract": "...", "pdf": "...", ...}, ...]

三个设计要点（答辩时会被问）：
1. 中文主题会被翻成英文再查——arXiv 只认英文；
2. 查过的结果写进 data/cache/search/，断网也能演示；
3. 出错不崩，交给上层去降级。
"""

import hashlib
import json
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

API = "https://export.arxiv.org/api/query"
NS = {"a": "http://www.w3.org/2005/Atom"}
BASE = Path(__file__).resolve().parent.parent
CACHE = BASE / "data" / "cache" / "search"

# 常见中文主题 -> 英文检索词（不够就自己往下加）
ZH2EN = [
    ("检索增强生成", "retrieval augmented generation"),
    ("大语言模型", "large language model"),
    ("大模型", "large language model"),
    ("多智能体", "multi agent"),
    ("智能体", "agent"),
    ("强化学习", "reinforcement learning"),
    ("扩散模型", "diffusion model"),
    ("目标检测", "object detection"),
    ("图像分割", "image segmentation"),
    ("知识图谱", "knowledge graph"),
    ("问答", "question answering"),
    ("文本摘要", "text summarization"),
    ("推荐系统", "recommender system"),
    ("代码生成", "code generation"),
    ("对齐", "alignment"),
    ("知识蒸馏", "knowledge distillation"),
    ("提示工程", "prompt engineering"),
    ("思维链", "chain of thought"),
    ("长上下文", "long context"),
    ("检索", "retrieval"),
    ("向量数据库", "vector database"),
    ("嵌入", "embedding"),
    ("微调", "fine tuning"),
    ("幻觉", "hallucination"),
    ("评测", "evaluation"),
    ("多模态", "multimodal"),
    ("语音识别", "speech recognition"),
    ("机器翻译", "machine translation"),
    ("图神经网络", "graph neural network"),
    ("联邦学习", "federated learning"),
    ("因果推断", "causal inference"),
    ("可解释性", "interpretability"),
]


def normalize_query(topic: str) -> str:
    """把用户输入（可能含中文）变成 arXiv 能懂的英文查询。"""
    topic = (topic or "").strip()
    english = re.findall(r"[A-Za-z][A-Za-z0-9\-\.]{1,}", topic)
    mapped = [en for zh, en in ZH2EN if zh in topic]
    words = list(dict.fromkeys(mapped + english))
    return " ".join(words).strip()


# arXiv 官方建议请求间隔 3 秒，太频繁会被限流
_LAST_CALL = 0.0
MIN_INTERVAL = 3.0


def _throttle() -> None:
    """保证两次请求之间至少隔 3 秒。"""
    global _LAST_CALL
    wait = MIN_INTERVAL - (time.time() - _LAST_CALL)
    if wait > 0:
        time.sleep(wait)
    _LAST_CALL = time.time()


def _http_get(url: str, timeout: int = 25) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "LitPilot/0.2 (student project)"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _parse_atom(xml_bytes: bytes) -> list[dict]:
    root = ET.fromstring(xml_bytes)
    items = []
    for entry in root.findall("a:entry", NS):
        raw_id = (entry.findtext("a:id", default="", namespaces=NS) or "").strip()
        aid = raw_id.rsplit("/abs/", 1)[-1]
        aid = re.sub(r"v\d+$", "", aid)
        title = " ".join((entry.findtext("a:title", default="", namespaces=NS) or "").split())
        summary = " ".join((entry.findtext("a:summary", default="", namespaces=NS) or "").split())
        published = entry.findtext("a:published", default="", namespaces=NS) or ""
        authors = [a.findtext("a:name", default="", namespaces=NS) for a in entry.findall("a:author", NS)]
        pdf = ""
        for link in entry.findall("a:link", NS):
            if link.get("title") == "pdf":
                pdf = link.get("href", "")
        doi = (entry.findtext("{http://arxiv.org/schemas/atom}doi", default="") or "").strip()
        items.append({
            "id": aid,
            "doi": doi,
            "title": title,
            "abstract": summary,
            "authors": [a for a in authors if a],
            "year": published[:4],
            "published": published,
            "url": f"https://arxiv.org/abs/{aid}",
            "pdf": pdf or f"https://arxiv.org/pdf/{aid}",
        })
    return items


def search(topic: str, max_results: int = 5, offline: bool = False) -> list[dict]:
    """检索论文。offline=True 时只读缓存（现场断网用）。"""
    query = normalize_query(topic)
    if not query:
        raise ValueError("主题里没有可用的关键词（中文主题请补充英文，如 RAG）")

    CACHE.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha1(query.encode("utf-8")).hexdigest()[:16]
    cache_file = CACHE / f"{key}.json"

    def load_cache():
        if cache_file.exists():
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            for it in data["items"]:
                it["source"] = "cache"
            return data["items"]
        return None

    if offline:
        cached = load_cache()
        if cached is None:
            raise RuntimeError("离线模式且没有缓存")
        return cached

    # 两种写法：整句短语最准；短语查不到再退回"每个词都要出现"
    words = [w for w in query.split() if len(w) > 2]
    forms = [f'all:"{query}"', " AND ".join(f"all:{w}" for w in words) or f"all:{query}"]

    def _fetch(search_query: str) -> list[dict]:
        _throttle()
        params = {
            "search_query": search_query,
            "start": "0",
            "max_results": str(max_results),
            "sortBy": "relevance",
            "sortOrder": "descending",
        }
        return _parse_atom(_http_get(API + "?" + urllib.parse.urlencode(params)))

    last_err = None
    for form in forms:
        try:
            items = _fetch(form)
        except Exception as exc:  # 网络抖一下，换下一种写法
            last_err = exc
            time.sleep(1.0)
            continue
        if not items:
            last_err = RuntimeError("检索到 0 篇")
            continue
        for it in items:
            it["source"] = "arxiv"
        cache_file.write_text(
            json.dumps({"query": query, "ts": time.time(), "items": items}, ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
        return items

    cached = load_cache()
    if cached is not None:
        return cached
    raise RuntimeError(f"arXiv 检索失败：{last_err}")
