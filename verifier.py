"""论文数据核对（站点版）。

它回答的问题不是"这篇论文好不好"，而是"论文里这些带数字的声明，能不能翻回一个
真实存在、能打开、数值对得上的来源"。判定标签与工作流沿用内部核对脚本的约定
（剧本见 tools/papercheck/），这里只做三件事：

1. 把论文变成可核对的 claim 清单（正则初筛 + 模型挑拣，摘录一律取自正则命中的原句，
   模型只负责"选哪几条、算 external 还是 self"，所以 quote 不可能被编造）；
2. 逐条走 D1 存在性 / D2 可达性 / D3 数值 / D4 归因 / D5 时效；
3. 每条给一个判定标签、置信度和证据链接。

硬纪律（照抄 skill，不可改成"看起来更聪明"的版本）：
- 搜不到 ≠ 不存在：NOT_FOUND 只陈述检索范围与结果；
- 每条结论挂证据，没有证据就降级 UNVERIFIABLE；
- 摘录逐字，口径优先于数值；
- 只陈述"论文值 X、来源值 Y"，不作学术不端定性。
"""

from __future__ import annotations

import asyncio
import difflib
import json
import re
import uuid
from collections import Counter
from datetime import date, datetime
from urllib.parse import quote as urlquote

import httpx

import config
import llm
from schema import (
    VERDICT_LABELS,
    ClaimCheck,
    ClaimVerdict,
    Paper,
    PaperStatus,
    VerifyReport,
)
from tools.fetch_pdf import fetch_pdf
from tools.base import paper_cache_name
from tools.parse_sections import parse_sections
from tools.papercheck import extract_claims as claim_rules
from tools.papercheck import verify_doi

VERIFY_DIR = config.DATA_DIR / "verify"
JOBS: dict[str, dict] = {}

MAX_TEXT = 80_000          # 粘贴文本上限：再长就该走 PDF
MAX_CLAIMS = 12            # 一次核对最多 12 条，skill 要求"批量先报规模"，多则分批
MAX_NUMERIC_SOURCES = 3    # 最多为 3 个来源抓全文做数值核对，否则时间不可控
DOI_RE = re.compile(r"\b10\.\d{4,9}/[^\s\"'<>，。；）]+", re.I)
ARXIV_RE = re.compile(r"arxiv\.org/(?:abs|pdf)/(\d{4}\.\d{4,5})|arxiv[:\s]+(\d{4}\.\d{4,5})", re.I)
REFKEY_RE = re.compile(r"\[(\d{1,3})\]|\(([A-Z][A-Za-z]+(?:\s+et\s+al\.?)?,\s*(?:19|20)\d{2})\)")
ORG_RE = re.compile(
    r"(?:据|来自|引自|数据来源[:：]?)\s*([\u4e00-\u9fa5A-Za-z]{2,24}"
    r"(?:统计局|研究院|研究所|研究中心|委员会|管理局|基金会|协会|银行|大学|公司|组织))"
    r"|(国家统计局|中国信通院|世界银行|联合国|世界卫生组织|国家能源局|工业和信息化部|教育部"
    r"|World Bank|OECD|IMF|WHO|UNESCO|Eurostat)"
)

CLAIM_SYS = """你在做学术论文的数据来源核对（paper source verification）。
给定论文标题和若干"候选句"（每句都含数字或来源线索），你的任务只有两件：
1) 挑出最多 12 条最值得核对的声明。优先级从高到低：
   a. 引用他人/机构/数据集的具体数值（带 [n]、DOI、arXiv、机构名的句子）；
   b. 引用他人论文的关键结论性数字；
   c. 本文自己的实验结果（self，最多挑 3 条，用来确认自己没有夸大）；
   表格行、参考文献条目、纯模型名（T5、BART）不算声明，不要挑。
2) 给每条标 kind：external = 该数值/事实来自外部来源（他人论文、机构统计、数据集）；
   self = 本文自己实验得到的结果（不需要外部来源核对）。
source 里尽量给出可机器核对的线索：doi / arxiv / ref（引文编号，如 "12"）/ org（机构名）。
纪律：不要编造 DOI、编号、机构；不确定就留空字符串。quote 不要改写，直接引用给定编号。
只输出 JSON：{"picks":[{"id":"C001","kind":"external","source":{"doi":"","arxiv":"","ref":"","org":""},"why":"一句话"}]}"""

REF_SYS = """你在解析论文的参考文献列表。只依据给定文本，不要编造任何 DOI、题名或年份。
输出 JSON：{"refs":[{"key":"12","title":"...","year":"2020","doi":"","arxiv":""}]}
key 用引文编号（"12" 表示 [12]）；解析不出的字段留空字符串；不要输出文本以外的条目。"""


# ---------------------------------------------------------------- 任务管理

def start(*, kind: str, payload: dict, mock: bool = False) -> str:
    job_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-v" + uuid.uuid4().hex[:4]
    JOBS[job_id] = {"status": "running", "step": "排队", "report": None, "error": ""}
    # 任务引用必须留着：asyncio 只保留弱引用，不存的话任务可能在 await 点被 GC 掉，
    # 前端就会永远停在 running（官方文档明示的风险）。顺带也就有了取消能力。
    JOBS[job_id]["task"] = asyncio.create_task(_run(job_id, kind, payload, mock))
    return job_id


def cancel(job_id: str) -> bool:
    """取消一个还在跑的核对任务。已结束/不存在返回 False。"""
    job = JOBS.get(job_id)
    if not job or job["status"] != "running":
        return False
    task = job.get("task")
    if task is None or task.done():
        return False
    task.cancel()
    job["status"], job["step"] = "cancelled", "已取消"
    return True


def get(job_id: str) -> dict:
    job = JOBS.get(job_id)
    if not job:
        raise KeyError(job_id)
    out = {"status": job["status"], "step": job["step"], "error": job["error"]}
    if job["report"] is not None:
        out["report"] = job["report"].model_dump(mode="json")
    return out


async def _run(job_id: str, kind: str, payload: dict, mock: bool) -> None:
    job = JOBS[job_id]
    try:
        report = await _verify(job_id, kind, payload, mock, job)
        job["report"] = report
        VERIFY_DIR.mkdir(parents=True, exist_ok=True)
        (VERIFY_DIR / f"{job_id}.json").write_text(
            report.model_dump_json(indent=2), encoding="utf-8"
        )
        (VERIFY_DIR / f"{job_id}.md").write_text(report_md(report), encoding="utf-8")
        job["status"], job["step"] = "done", "完成"
    except asyncio.CancelledError:
        job["status"], job["step"] = "cancelled", "已取消"
        raise
    except Exception as exc:  # noqa: BLE001 - 失败必须给用户一句人话
        job["status"] = "error"
        job["error"] = f"{type(exc).__name__}: {exc}"
        job["step"] = "出错"


# ---------------------------------------------------------------- 主流程

async def _verify(job_id: str, kind: str, payload: dict, mock: bool, job: dict) -> VerifyReport:
    log: list[dict] = []

    job["step"] = "读取论文全文"
    title, url, text = await _resolve_source(kind, payload, mock)
    if len(text) < 200:
        raise ValueError("全文太短（<200 字），无法核对。可以粘贴正文，或换一篇有可复制文本的论文。")

    job["step"] = "建立声明清单"
    records = _candidates(text)
    if not records:
        raise ValueError("没有抽出带数字/引用的句子；这篇可能以图表为主，或文本抽取失败。")
    picks = await _pick_claims(title, records, mock, log)
    if not picks:
        raise ValueError("模型没有挑出可核对的声明（可改用粘贴文本再试）。")

    job["step"] = "解析参考文献"
    refs = await _parse_refs(title, text, mock, log)

    # 逐条核对是互相独立的（同一条声明不看别的声明），所以真正并行：
    # 以前是 for 里 await，信号量一次都没同时握住过 2 个，纯粹是写给自己看的。
    sem = asyncio.Semaphore(4)
    src_cache: dict[str, str | None] = {}

    async def one(i: int, rec: dict, pick: dict) -> ClaimCheck:
        claim, ckind, ref = _build_claim(rec, pick)
        async with sem:
            return await _verify_claim(claim, ckind, ref, refs, mock, log, src_cache)

    job["step"] = f"核对 {len(picks)} 条声明（并发 4）"
    checks = list(await asyncio.gather(
        *[one(i, rec, pick) for i, (rec, pick) in enumerate(picks, start=1)]
    ))

    counts = dict(Counter(c.verdict.value for c in checks))
    report = VerifyReport(
        id=job_id,
        created_at=datetime.now().strftime("%Y-%m-%d %H:%M"),
        kind=kind,
        source_title=title,
        source_url=url,
        claims_total=len(checks),
        counts=counts,
        claims=checks,
        log=log,
        limits=_limits(mock),
    )
    return report


async def _resolve_source(kind: str, payload: dict, mock: bool) -> tuple[str, str, str]:
    if kind == "text":
        text = (payload.get("text") or "").strip()
        if len(text) > MAX_TEXT:
            raise ValueError(f"文本过长（{len(text)} 字），上限 {MAX_TEXT}，请上传 PDF 或分批粘贴。")
        first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
        title = first if 0 < len(first) <= 60 and not first.endswith(("。", ".", "！", "?")) else "粘贴文本"
        return title, "", text

    if kind == "arxiv":
        aid = _arxiv_id(payload.get("arxiv") or "")
        if not aid:
            raise ValueError("没有识别出 arXiv 编号（形如 2005.11401 或 arxiv.org/abs/2005.11401）。")
        if mock:
            raise ValueError("离线语料模式不能按 arXiv 编号取全文（需要联网）。请粘贴正文，或关掉「离线语料」。")
        meta = await _arxiv_meta(aid)
        paper = Paper(paper_id=aid, title=(meta or {}).get("title") or f"arXiv:{aid}",
                      pdf_url=f"https://arxiv.org/pdf/{aid}", url=f"https://arxiv.org/abs/{aid}")
        return paper.title, paper.url, await _source_text_by_paper(paper)

    if kind == "run":
        run_id = str(payload.get("run_id") or "")
        idx = int(payload.get("paper_index") or 0)
        path = config.RUNS_DIR / f"{run_id}.json"
        if not path.exists():
            raise ValueError("这次运行的 result.json 不存在，无法取论文全文。")
        data = json.loads(path.read_text(encoding="utf-8"))
        papers = data.get("papers") or []
        if not 0 <= idx < len(papers):
            raise ValueError("论文序号越界。")
        paper = Paper.model_validate(papers[idx])
        return paper.title, paper.url, await _source_text_by_paper(paper)

    raise ValueError(f"未知的核对来源：{kind}")


async def _source_text_by_paper(paper: Paper) -> str:
    cached = config.TEXT_DIR / f"{paper_cache_name(paper.paper_id)}.txt"
    if cached.exists() and cached.stat().st_size > 500:
        return cached.read_text(encoding="utf-8")
    paper = await fetch_pdf(paper)
    parsed = await parse_sections(paper)
    return "\n\n".join(parsed["pages"])


# ---------------------------------------------------------------- 声明清单

UNIT_CHARS = set("％%万亿倍张块个条人年天小时秒美元元篇页")
MODEL_RE = re.compile(r"[A-Za-z][A-Za-z\-]*\d|\d[A-Za-z]")


def _meaningful_numbers(nums: list[str]) -> list[str]:
    """T5、GPT-2、BERT-base 这类编号不是「数据」；1~2 位裸数字在全文里也几乎必然命中，
    留着只会制造假 VERIFIED。只保留带单位/百分号，或 3 位以上、且不嵌在词里的数字。"""
    out: list[str] = []
    for raw in nums:
        t = (raw or "").strip()
        if not t:
            continue
        if MODEL_RE.search(t) and not any(ch in UNIT_CHARS for ch in t) \
                and not re.search(r"\d+(?:\.\d+)?\s*[KkMmBb]$", t):
            continue                      # T5 / GPT-2 / A100；100K、21M 是真数据
        digits = re.sub(r"\D", "", t)
        if not digits:
            continue
        if len(digits) <= 2 and not any(ch in UNIT_CHARS for ch in t):
            continue                      # 单个小数字，匹配没有证明力
        out.append(t)
    return out


def _looks_table_dump(quote: str) -> bool:
    """表格行被切句后会变成「REALM [20] 40.4 - / - 40.7 46.8」这种没有谓语的串。"""
    tokens = [t for t in re.split(r"\s+", quote.strip()) if t]
    if len(tokens) < 3:
        return False
    numeric = 0
    for t in tokens:
        t = t.strip("()[],.;:*†‡")
        if re.fullmatch(r"[-–—/]?[\d.,]+%?|[-–—/]", t):
            numeric += 1
    return numeric / len(tokens) > 0.5


def _candidates(text: str) -> list[dict]:
    """正则初筛。skill 明确要求自动抽取后人工/模型复核，不能直接当最终清单。"""
    recs = claim_rules.extract(text, min_numbers=1, context=0)
    tail = _refs_block(text)
    tail_norm = re.sub(r"\s+", " ", tail)
    kept: list[dict] = []
    for r in recs:
        r["numbers"] = _meaningful_numbers(r["numbers"])
        if not r["numbers"]:
            continue
        q = re.sub(r"\s+", " ", r["quote"]).strip()
        if len(q) < 12:
            continue
        if tail_norm and q in tail_norm:      # 参考文献条目不是「论文陈述」
            continue
        if _looks_table_dump(q):              # 表格行不是完整声明
            continue
        kept.append(r)
    kept.sort(key=lambda r: (not r["source_hint"], not r["numbers"], len(r["quote"])))
    return kept[:40]


def _rule_picks(records: list[dict]) -> list[tuple[dict, dict]]:
    picked: list[tuple[dict, dict]] = []
    for r in records:
        if not r["numbers"]:
            continue
        src = _hint_source(r["source_hint"])
        org = _org_in(r["quote"]) or src.get("org", "")
        if org:
            src["org"] = org
        kind = "external" if any(src.get(k) for k in ("doi", "arxiv", "ref", "org")) else "self"
        picked.append((r, {"kind": kind, "source": src, "why": "规则筛选"}))
    return picked


async def _pick_claims(title: str, records: list[dict], mock: bool, log: list[dict]) -> list[tuple[dict, dict]]:
    if mock or not llm.llm_ready():
        picked = _rule_picks(records)[:MAX_CLAIMS]
        log.append({"channel": "re", "query": "正则候选", "result": f"{len(records)} 句 → 取 {len(picked)} 条", "date": _today()})
        return picked

    lines = "\n".join(
        f'C{i:03d} | 数值={"/".join(r["numbers"]) or "无"} | 线索={r["source_hint"] or "无"} | {r["quote"][:220]}'
        for i, r in enumerate(records, start=1)
    )
    user = f"论文标题：{title}\n\n候选句：\n{lines}"
    data = await llm.chat_json(CLAIM_SYS, user, retries=1)
    by_index = {f"C{i:03d}": r for i, r in enumerate(records, start=1)}
    out: list[tuple[dict, dict]] = []
    for p in (data.get("picks") or [])[:MAX_CLAIMS]:
        rec = by_index.get(str(p.get("id", "")).upper())
        if rec:
            out.append((rec, p))
    # 模型常常挑一堆"本文自己的结果"——那不需要外部核对，留 3 条足够，其余名额让给外部声明
    external = [x for x in out if (x[1].get("kind") or "external") != "self"]
    selfs = [x for x in out if (x[1].get("kind") or "external") == "self"][:3]
    out = external[: MAX_CLAIMS - len(selfs)] + selfs
    # 模型挑得少时，用规则候选补足到 12 条：模型决定"优先看哪条"，不决定"只核几条"
    if len(out) < MAX_CLAIMS:
        seen = {id(r) for r, _ in out}
        for rec, pick in _rule_picks(records):
            if len(out) >= MAX_CLAIMS:
                break
            if id(rec) in seen:
                continue
            if pick["kind"] == "self" and sum(1 for _, p in out if p.get("kind") == "self") >= 3:
                continue
            out.append((rec, pick))
            seen.add(id(rec))
    log.append({"channel": "llm", "query": "挑选可核对声明", "result": f"{len(records)} 句 → 选 {len(out)} 条", "date": _today()})
    return out


def _hint_source(hint: str) -> dict:
    out: dict[str, str] = {}
    doi = DOI_RE.search(hint or "")
    if doi:
        out["doi"] = doi.group(0).rstrip(".,;)")
    arx = ARXIV_RE.search(hint or "")
    if arx:
        out["arxiv"] = arx.group(1) or arx.group(2)
    key = re.search(r"\[(\d{1,3})\]", hint or "")
    if key:
        out["ref"] = key.group(1)
    org = ORG_RE.search(hint or "")
    if org:
        out["org"] = org.group(1) or org.group(2)
    return out


def _build_claim(rec: dict, pick: dict) -> tuple[ClaimCheck, str, str]:
    src = pick.get("source") or {}
    claim = ClaimCheck(
        id=rec["id"],
        quote=rec["quote"],
        location=rec.get("location", ""),
        numbers=rec.get("numbers", []),
        source_hint=rec.get("source_hint", ""),
        claim_type=rec.get("claim_type", "statistic"),
        doi=str(src.get("doi") or ""),
        arxiv=str(src.get("arxiv") or ""),
    )
    kind = "self" if pick.get("kind") == "self" else "external"
    ref = str(src.get("ref") or "").strip("[] ") or ""
    org = str(src.get("org") or "")
    if not ref and org:
        claim.source_hint = f"{claim.source_hint}; {org}".strip("; ")
    return claim, kind, ref


async def _parse_refs(title: str, text: str, mock: bool, log: list[dict]) -> dict[str, dict]:
    block = _refs_block(text)
    refs: dict[str, dict] = {}
    # 先走正则：编号 + 整条（含换行）里找 DOI/arXiv，稳定且免费。
    refs = _refs_regex(block)
    # 条目够多时不再花一次模型调用；只有解析不出来才让模型补。
    if block and len(refs) < 3 and not mock and llm.llm_ready():
        try:
            data = await llm.chat_json(REF_SYS, f"论文标题：{title}\n\n参考文献原文：\n{block[:9000]}", retries=1)
            for item in data.get("refs") or []:
                key = str(item.get("key") or "").strip("[] ")
                if key and key not in refs:
                    refs[key] = item
        except Exception as exc:  # noqa: BLE001 - 解析失败不阻断，降级为正则结果
            log.append({"channel": "llm", "query": "解析参考文献", "result": f"失败：{type(exc).__name__}", "date": _today()})
    log.append({"channel": "parse", "query": "参考文献条目", "result": f"{len(refs)} 条", "date": _today()})
    return refs


def _refs_block(text: str) -> str:
    matches = list(re.finditer(r"(?im)^\s*(references|bibliography|参考文献)\s*$", text))
    if not matches:
        return ""
    return text[matches[-1].end():]


def _refs_regex(block: str) -> dict[str, dict]:
    """按 [n] / n. 切条目；PDF 抽出的条目常跨行，所以整条一起找编号。"""
    refs: dict[str, dict] = {}
    if not block:
        return refs
    parts = re.split(r"(?m)^\s*(?:\[(\d{1,3})\]|(\d{1,3})\.\s)", block)
    # re.split 带两个捕获组：偶数位是正文，奇数位/偶奇交替是编号
    i = 1
    while i + 1 < len(parts):
        key = parts[i] or parts[i + 1]
        body = parts[i + 2] if i + 2 < len(parts) else ""
        i += 3
        if not key:
            continue
        doi = DOI_RE.search(body)
        arx = ARXIV_RE.search(body)
        first = re.sub(r"\s+", " ", body).strip()
        refs[key] = {
            "key": key,
            "title": _clean_cited_title(_guess_ref_title(first)),
            "doi": doi.group(0).rstrip(".,;)") if doi else "",
            "arxiv": (arx.group(1) or arx.group(2)) if arx else "",
            "raw": first[:300],
        }
    return refs


def _guess_ref_title(first: str) -> str:
    """从「作者. 题名. 会议/期刊, 年.」里猜题名：去掉开头的作者段。"""
    s = first
    s = re.sub(r"^(?:[A-Z][A-Za-z'’\-]+(?:\s+[A-Z][A-Za-z'’\-]+)*,?\s+)+", "", s)
    s = re.sub(r"^[A-Z][A-Za-z'’\-]+(?:\s+(?:and|&)\s+[A-Z][A-Za-z'’\-]+)*\.?\s*", "", s)
    cut = re.split(r"\.\s+(?:In|Proceedings|arXiv|URL|http|Retrieved|Available)", s, maxsplit=1)[0]
    cut = re.split(r"\.\s+[A-Z][a-z]+ \d{4}", cut, maxsplit=1)[0]
    return re.sub(r"\s+", " ", cut).strip(" .")[:200]


def _clean_cited_title(raw: str) -> str:
    """PDF 里跨栏的条目会把「and Luke Zettlemoyer.」这种残段混进来，先剥掉再比。"""
    s = re.sub(r"\s+", " ", raw or "").strip(" .")
    s = re.sub(r"^(?:and|&)\s+[A-Z][A-Za-z'’\-]+(?:\s+[A-Z][A-Za-z'’\-]+){0,3}\.\s*", "", s)
    s = re.sub(r"^[a-z(\[,;]", "", s).strip()
    return s if len(s) >= 12 and any(c.isupper() for c in s) else ""


# ---------------------------------------------------------------- 逐条核对

TITLE_CACHE: dict[str, dict | None] = {}


def _norm(s: str) -> str:
    s = re.sub(r"[^0-9a-z\u4e00-\u9fa5]+", " ", (s or "").lower())
    return re.sub(r"\s+", " ", s).strip()


async def _crossref_lookup(query: str, hint: str = "") -> dict | None:
    """参考文献里常常只写了题名（作者还会跨行乱序）。用整条引文去 Crossref 反查 DOI。"""
    key = _norm(query)[:180]
    if not key:
        return None
    if key in TITLE_CACHE:
        return TITLE_CACHE[key]
    out: dict | None = None
    try:
        async with httpx.AsyncClient(verify=config.HTTP_SSL_CONTEXT, timeout=12.0, follow_redirects=True) as client:
            r = await client.get(
                "https://api.crossref.org/works",
                params={"query.bibliographic": query[:250], "rows": 1,
                        "select": "DOI,title,issued,container-title"},
                headers={"User-Agent": "LitPilot/1.0 (mailto:noreply@example.com)"},
            )
            if r.status_code == 200:
                items = ((r.json() or {}).get("message") or {}).get("items") or []
                if items:
                    it = items[0]
                    hit_title = ((it.get("title") or [""])[0] or "").strip()
                    if hit_title:
                        n_hit, n_q, n_hint = _norm(hit_title), _norm(query), _norm(hint)
                        ok = (n_hit and n_hit in n_q) or \
                             (n_hint and difflib.SequenceMatcher(None, n_hit, n_hint).ratio() >= 0.58)
                        if ok:
                            out = {
                                "doi": it.get("DOI") or "",
                                "title": hit_title,
                                "year": (((it.get("issued") or {}).get("date-parts") or [[None]])[0] or [None])[0],
                                "container": ((it.get("container-title") or [""])[0] or ""),
                            }
    except Exception:  # noqa: BLE001 - 反查失败就按"没有编号"处理
        out = None
    TITLE_CACHE[key] = out
    return out

async def _verify_claim(claim: ClaimCheck, kind: str, ref: str, refs: dict[str, dict],
                        mock: bool, log: list[dict],
                        src_cache: dict[str, str | None]) -> ClaimCheck:
    if kind == "self" and not claim.doi and not claim.arxiv:
        claim.verdict = ClaimVerdict.SELF
        claim.confidence = "高"
        claim.checks = {"D3": "本文自身实验数据，不需要外部来源", "D4": "不适用（非引用）",
                        "D5": "不适用"}
        claim.action = "无需处理：这是论文自己的实验结果"
        return claim

    entry = refs.get(ref, {}) if ref else {}
    if entry.get("title"):
        claim.source_title = entry["title"]

    doi = claim.doi or _first_doi(claim.source_hint) or (entry.get("doi") or "")
    arxiv = claim.arxiv or _first_arxiv(claim.source_hint) or (entry.get("arxiv") or "")

    if not doi and not arxiv:
        guess = claim.source_title or entry.get("title") or ""
        raw = entry.get("raw") or ""
        query = raw if len(raw) >= 25 else guess
        if len(query) >= 12:
            hit = await _crossref_lookup(query, guess)
            if hit:
                doi = hit["doi"]
                claim.source_title = hit.get("title") or guess
                log.append({"channel": "Crossref 题名检索", "query": query[:80],
                            "result": f"命中 {doi}", "date": _today()})
            else:
                log.append({"channel": "Crossref 题名检索", "query": query[:80],
                            "result": "未命中", "date": _today()})

    if not doi and not arxiv:
        org = _org_of(claim)
        if org:
            claim.source_title = org
            claim.checks["D1"] = f"只给出了机构线索（{org}），没有可机器解析的编号"
            claim.checks["D2"] = "未定位到具体发布页"
            claim.action = f"到 {org} 官网找到原始表格/公报，核对数值与口径后补上链接"
        else:
            tried = f"参考文献 [{ref}] 没有 DOI/arXiv，Crossref 也没按题名反查到" if ref else \
                "没有可机器解析的来源线索（DOI / arXiv / 可解析引文）"
            claim.checks["D1"] = tried
            claim.action = "补充原始出处（DOI 或 arXiv 编号）后再核对"
        claim.verdict = ClaimVerdict.UNVERIFIABLE
        claim.confidence = "低"
        return claim

    if doi:
        claim.doi = doi
        rec = await asyncio.to_thread(verify_doi.verify_one, doi, 12.0, None, mock)
        status = rec.get("status") or "NETWORK_ERROR"
        log.append({"channel": "doi.org + Crossref/DataCite", "query": doi,
                    "result": status, "date": _today()})
        claim.source_url = rec.get("resolved_url") or f"https://doi.org/{doi}"
        claim.evidence.append({"channel": "doi.org", "url": claim.source_url,
                               "note": f"DOI 核验状态 {status}"})
        if rec.get("title"):
            claim.source_title = rec["title"]
        meta_title = rec.get("title") or ""
        claim.checks["D5"] = f"元数据年份 {rec.get('year') or '未知'}；" + (
            "有撤稿/勘误关联，须人工确认" if rec.get("anomalies") else "无撤稿标记")

        if status == "INVALID_FORMAT":
            claim.checks["D1"] = "DOI 格式不合法"
            claim.verdict = ClaimVerdict.SUSPECT
            claim.confidence = "中"
            claim.action = "检查 DOI 是否抄错（可用 Crossref 检索题名反查）"
            return claim
        if status == "UNRESOLVED":
            claim.checks["D1"] = "doi.org 返回 404，且 Crossref/DataCite 均无元数据"
            claim.checks["D2"] = "无法打开"
            claim.verdict = ClaimVerdict.NOT_FOUND
            claim.confidence = "中"
            claim.action = "到期刊官网或机构库再确认一次；本次检索未找到，不等于来源不存在"
            return claim
        if status == "NETWORK_ERROR":
            claim.checks["D1"] = "本次网络请求失败，无法判断"
            claim.verdict = ClaimVerdict.UNVERIFIABLE
            claim.confidence = "低"
            claim.action = "稍后重试，或人工打开 DOI 链接"
            return claim

        claim.checks["D1"] = f"DOI 存在（{rec.get('source') or '元数据'}），题名：{meta_title[:80]}"
        claim.checks["D2"] = "可解析" + ("（仅元数据，正文需付费/登录）" if status == "METADATA_ONLY" else "")

        # 归因：引用条目写的题名与 DOI 实际题名差太多，说明可能挂错了文献。
        # PDF 抽出的条目经常把作者残段混进"题名"，所以只在两边都像题名时才判 MISATTRIBUTED。
        cited = _clean_cited_title(entry.get("title") or "")
        if cited and meta_title and len(cited.split()) >= 4:
            ratio = difflib.SequenceMatcher(None, cited.lower(), meta_title.lower()).ratio()
            if ratio < 0.45:
                claim.checks["D4"] = f"引用条目题名与 DOI 题名相似度仅 {ratio:.2f}，疑似挂错了文献"
                claim.verdict = ClaimVerdict.MISATTRIBUTED
                claim.confidence = "低"
                claim.action = "人工核对 [n] 与 DOI 是否指同一篇；本条只是提示，不作定性"
                return claim
            claim.checks["D4"] = f"题名一致度 {ratio:.2f}"

        claim.checks["D3"] = "只核到元数据；数值需原文全文（付费墙/未开放），未判定"
        claim.verdict = ClaimVerdict.UNVERIFIABLE
        claim.confidence = "中"
        claim.action = "来源存在；如需核对数值，请对照原文表/页"
        return claim

    # arXiv 来源：能拿到开放全文，就可以做 D3 数值一致性
    claim.arxiv = arxiv
    if mock:
        claim.checks["D1"] = "离线语料模式：不联网，未核验来源是否存在"
        claim.verdict = ClaimVerdict.UNVERIFIABLE
        claim.confidence = "低"
        claim.action = "关掉「离线语料」后重试"
        return claim
    meta = await _arxiv_meta(arxiv)
    log.append({"channel": "arXiv API", "query": arxiv,
                "result": "命中" if meta else "未命中/网络失败", "date": _today()})
    if not meta:
        claim.checks["D1"] = "没拿到 arXiv 元数据（编号可能有误，或网络没通），无法确认来源是否存在"
        claim.checks["D2"] = "未检索到"
        claim.verdict = ClaimVerdict.UNVERIFIABLE
        claim.confidence = "低"
        claim.action = "按编号到 arxiv.org 手动确认该文献是否存在"
        return claim

    claim.source_title = meta.get("title") or claim.source_title
    claim.source_url = f"https://arxiv.org/abs/{arxiv}"
    claim.evidence.append({"channel": "arXiv", "url": claim.source_url,
                           "note": f"{meta.get('title', '')[:80]} ({meta.get('year', '')})"})
    claim.checks["D1"] = f"arXiv 命中：{meta.get('title', '')[:80]}"
    claim.checks["D2"] = "开放全文可下载"
    claim.checks["D5"] = f"arXiv 版本 {arxiv}（预印本，可能已有正式发表版）"

    if arxiv not in src_cache:
        if len([v for v in src_cache.values() if v]) >= MAX_NUMERIC_SOURCES:
            src_cache[arxiv] = None
        else:
            try:
                src_cache[arxiv] = await _source_text_by_paper(
                    Paper(paper_id=arxiv, title=claim.source_title,
                          pdf_url=f"https://arxiv.org/pdf/{arxiv}")
                )
            except Exception as exc:  # noqa: BLE001
                log.append({"channel": "fetch_pdf", "query": arxiv,
                            "result": f"失败：{type(exc).__name__}", "date": _today()})
                src_cache[arxiv] = None
    text = src_cache.get(arxiv)
    if not text:
        claim.checks["D3"] = "未能取得来源全文，数值未复核"
        claim.verdict = ClaimVerdict.UNVERIFIABLE
        claim.confidence = "中"
        claim.action = "人工打开来源全文核对数值"
        return claim

    found, missing = _check_numbers(text, claim.numbers)
    claim.checks["D3"] = (f"来源全文中找到 {len(found)}/{len(claim.numbers)} 个数值"
                          + (f"；未找到：{', '.join(missing)}" if missing else ""))
    if missing:
        claim.verdict = ClaimVerdict.MISMATCH
        claim.confidence = "中"
        claim.action = f"来源全文中没有 {', '.join(missing)}；确认是转引、口径不同，还是数值有误"
        return claim
    claim.checks["D4"] = "数值出现在所引来源全文中"
    claim.verdict = ClaimVerdict.VERIFIED
    claim.confidence = "高"
    claim.action = ""
    return claim


def _first_doi(text: str) -> str:
    m = DOI_RE.search(text or "")
    return m.group(0).rstrip(".,;)") if m else ""


def _first_arxiv(text: str) -> str:
    m = ARXIV_RE.search(text or "")
    return (m.group(1) or m.group(2)) if m else ""


def _org_in(text: str) -> str:
    m = ORG_RE.search(text or "")
    return (m.group(1) or m.group(2) or "") if m else ""


def _org_of(claim: ClaimCheck) -> str:
    return _org_in(claim.quote) or _org_in(claim.source_hint)


def _squash(s: str) -> str:
    return re.sub(r"[\s,，]", "", s or "")


def _num_hit(hay: str, needle: str) -> bool:
    """数字是否作为**独立数值**出现（有边界），而不是嵌在更长的数里。

    "52.1" 命中 "52.14" / "152.1" 是子串匹配的典型误报：前者多一位小数，后者
    前面还有数字。所以要求前后都不能紧邻数字或小数点——这也顺带挡住了
    "50" 命中 "150"、"1" 命中版本号 "v1.2" 这类情况。
    """
    start = 0
    while True:
        i = hay.find(needle, start)
        if i < 0:
            return False
        before = hay[i - 1] if i > 0 else ""
        after = hay[i + len(needle)] if i + len(needle) < len(hay) else ""
        before_ok = not (before.isdigit() or (before == "." and i > 1 and hay[i - 2].isdigit()))
        after_ok = not (after.isdigit() or (after == "." and i + len(needle) + 1 < len(hay)
                                            and hay[i + len(needle) + 1].isdigit()))
        if before_ok and after_ok:
            return True
        start = i + 1


def _check_numbers(text: str, numbers: list[str]) -> tuple[list[str], list[str]]:
    """数值是否作为独立数值出现在来源全文中。

    这是"存在性 + 归因"的粗检：不判断口径（同比/累计/单位），所以只用来把
    "来源里根本没有这个数" 的条目挑出来；口径差异仍要人工看上下文。
    认定"出现"要求数字有边界（见 ``_num_hit``），否则 52.1 会被 52.14 顶替。
    """
    hay = _squash(text)
    found, missing = [], []
    for raw in numbers:
        t = _squash(raw).rstrip("%")
        forms = {t}
        if "." in t:
            head, tail = t.split(".", 1)
            forms |= {f"{head}.{tail.ljust(len(tail) + 1, '0')}"}
        for f in list(forms):
            forms |= {f + "%", f + "percent", f + "％"}
        if any(_num_hit(hay, f) for f in forms):
            found.append(raw)
        else:
            missing.append(raw)
    return found, missing


# ---------------------------------------------------------------- 工具

def _today() -> str:
    return date.today().strftime("%Y-%m-%d")


def _arxiv_id(raw: str) -> str:
    m = ARXIV_RE.search(raw or "")
    if m:
        return m.group(1) or m.group(2) or ""
    m = re.search(r"\b(\d{4}\.\d{4,5})\b", raw or "")
    return m.group(1) if m else ""


ARXIV_META_CACHE: dict[str, dict | None] = {}
_ARXIV_LAST = 0.0
_ARXIV_GAP_S = 3.0


async def _arxiv_meta(aid: str) -> dict | None:
    """arXiv API 有速率限制（约 1 次/3 秒），连发会被静默限流成空响应，所以排队 + 缓存。"""
    global _ARXIV_LAST
    if aid in ARXIV_META_CACHE:
        return ARXIV_META_CACHE[aid]
    wait = _ARXIV_GAP_S - (asyncio.get_running_loop().time() - _ARXIV_LAST)
    if wait > 0:
        await asyncio.sleep(wait)
    _ARXIV_LAST = asyncio.get_running_loop().time()
    url = f"http://export.arxiv.org/api/query?id_list={urlquote(aid)}"
    out: dict | None = None
    try:
        async with httpx.AsyncClient(verify=config.HTTP_SSL_CONTEXT, timeout=15, follow_redirects=True) as client:
            r = await client.get(url)
        if r.status_code == 200 and "<entry>" in r.text:
            entry = r.text.split("<entry>", 1)[1]
            title = re.search(r"<title>(.*?)</title>", entry, re.S)
            published = re.search(r"<published>(\d{4})", entry)
            out = {
                "title": re.sub(r"\s+", " ", title.group(1)).strip() if title else "",
                "year": published.group(1) if published else "",
            }
    except Exception:  # noqa: BLE001 - 网络失败返回 None，由上层标 UNVERIFIABLE
        out = None
    ARXIV_META_CACHE[aid] = out
    return out


def _limits(mock: bool) -> list[str]:
    out = [
        "只核对能机器解析的来源（DOI / arXiv / 引文编号）；没有线索的声明只能标「无法验证」。",
        "付费墙与仅摘要可见的来源不做数值判定，标「无法验证」并说明原因。",
        "「未检索到」只表示本次检索范围内没有找到，不等于来源不存在。",
        "本核对不构成对作者的学术不端认定，只陈述「论文值 X、来源值 Y」。",
        f"核对日期：{_today()}；结论可能随来源修订而变化。",
    ]
    if mock:
        out.insert(0, "本次为离线语料模式：未联网检索、未调用模型，判定不可作为证据。")
    return out


def report_md(report: VerifyReport) -> str:
    lines = [
        f"# 论文数据核对报告 · {report.id}",
        "",
        f"- 论文：{report.source_title or '（未命名）'}",
        f"- 来源：{report.source_url or '粘贴文本'}",
        f"- 核对时间：{report.created_at}",
        f"- 声明总数：{report.claims_total}",
        "",
        "## 判定汇总",
        "",
        "| 判定 | 含义 | 条数 |",
        "|---|---|---|",
    ]
    for key, n in report.counts.items():
        lines.append(f"| `{key}` | {VERDICT_LABELS.get(key, '')} | {n} |")
    lines += ["", "## 逐条明细", "",
              "| ID | 原文摘录 | 来源 | 判定 | 置信度 | 证据 |",
              "|---|---|---|---|---|---|"]
    for c in report.claims:
        ev = " ".join(f"[{e.get('channel') or 'link'}]({e.get('url')})" for e in c.evidence if e.get("url")) or "—"
        quote = c.quote.replace("|", "\\|")[:160]
        lines.append(f"| {c.id} | {quote} | {c.source_title or c.doi or c.arxiv or c.source_hint or '—'} "
                     f"| `{c.verdict.value}` | {c.confidence} | {ev} |")
    high = [c for c in report.claims if c.verdict.value in ("MISMATCH", "MISATTRIBUTED", "SUSPECT")]
    if high:
        lines += ["", "## 需要作者处理", ""]
        for c in high:
            lines.append(f"- **{c.id}** `{c.verdict.value}`：{c.action or '请补充/更正原始出处'}")
    lines += ["", "## 检索日志", "", "| 渠道 | 检索式 | 结果 | 日期 |", "|---|---|---|---|"]
    for item in report.log:
        lines.append(f"| {item.get('channel', '')} | {str(item.get('query', ''))[:80]} | "
                     f"{str(item.get('result', ''))[:120]} | {item.get('date', '')} |")
    lines += ["", "## 方法与局限", ""]
    lines += [f"- {x}" for x in report.limits]
    return "\n".join(lines)
