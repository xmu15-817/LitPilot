"""获取可行性：这篇论文到底能不能下到。

三种结果，说清楚：
- 开放获取（arXiv）：arXiv 上的论文本身就有 PDF
- 开放获取（OpenAlex）/ 需校内订阅：有 DOI 时查 OpenAlex 的开放获取状态
- 未知：查不到就写查不到，不假装能下

不假装能下——查不到就写查不到。
"""

import json
import os
import time
import urllib.parse
import urllib.error
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
CACHE = BASE / "data" / "cache" / "access"
CACHE.mkdir(parents=True, exist_ok=True)

API = "https://api.openalex.org/works/doi:{doi}"


def _looks_like_arxiv(paper: dict) -> bool:
    pid = str(paper.get("id", ""))
    return paper.get("source") in ("arxiv", "cache") and bool(pid[:2].isdigit())


def check(paper: dict, timeout: int = 8) -> dict:
    """返回 {label, url, kind}；kind ∈ oa / paywalled / unknown。

    数据源用 OpenAlex（无需注册、国内可直连）：
    /works/doi:xxx 里带 open_access.is_oa 与 oa_url。
    """
    if _looks_like_arxiv(paper):
        return {"label": "开放获取（arXiv）", "url": paper.get("url", ""), "kind": "oa"}

    doi = (paper.get("doi") or "").strip().lower()
    if not doi:
        return {"label": "未知（无 DOI）", "url": "", "kind": "unknown"}

    cache_file = CACHE / (doi.replace("/", "_").replace(":", "_") + ".json")
    if cache_file.exists():
        try:
            return json.loads(cache_file.read_text(encoding="utf-8"))
        except Exception:
            pass

    try:
        url = API.format(doi=urllib.parse.quote(doi, safe="/"))
        req = urllib.request.Request(url, headers={"User-Agent": "LitPilot/0.3 (student project; mailto:litpilot@xmu.edu.cn)"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        oa = data.get("open_access") or {}
        if oa.get("is_oa"):
            best = data.get("best_oa_location") or {}
            result = {"label": "开放获取（OpenAlex）", "url": oa.get("oa_url") or best.get("pdf_url") or best.get("landing_page_url") or "",
                      "kind": "oa"}
        else:
            result = {"label": "需校内订阅", "url": "", "kind": "paywalled"}
    except urllib.error.HTTPError as exc:
        result = {"label": "未知（OpenAlex 未收录）" if exc.code == 404 else f"查询失败（HTTP {exc.code}）",
                  "url": "", "kind": "unknown"}
    except Exception:
        result = {"label": "查询失败（网络）", "url": "", "kind": "unknown"}

    if result["kind"] != "unknown":  # 失败不写缓存，下次还会重试
        try:
            cache_file.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
    return result