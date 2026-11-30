"""文件上传：写综述里的「用户上传论文」和在线问AI里的「论文报告 / 补充文献」。

只做三件事：落盘、抽文本、猜元数据。判断"是不是论文"用可解释的规则（列出命中项），
不调用模型——上传要快，而且"为什么判成不是论文"必须能对用户说清楚。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import re
from pathlib import Path

import config
import llm

UPLOAD_DIR = config.DATA_DIR / "uploads"

MAX_PDF_BYTES = 30 * 1024 * 1024
MAX_TEXT_CHARS = 60_000
# OCR 只在前几页跑：扫描件通常正文就在开头，整本 OCR 会慢到不可用
OCR_MAX_PAGES = 6
OCR_TIMEOUT_S = 120

# 判定"像不像论文"用的结构标记。之前只有 11 个词、还要求命中 3 个，
# 中文期刊（摘要/关键词/参考文献只有 2-3 个）、IEEE 双栏（"Abstract—" 连写）、
# 只有前 10 页可读的排版都会误判成"不像论文"。这里把常见变体和中文标题补齐。
_PAPER_MARKERS = (
    "abstract", "introduction", "references", "related work", "conclusion",
    "methodology", "experiments", "results", "discussion", "acknowledg",
    "keywords", "doi", "arxiv", "et al", "figure", "table",
    "摘要", "引言", "参考文献", "关键词", "方法", "实验", "结论", "讨论", "致谢",
)
_SECTION_RE = re.compile(r"^\s*(?:\d+[\.\s]+)?(abstract|introduction|related work|method|"
                         r"experiment|results|conclusion|references)\s*$", re.I | re.M)


def _safe_ext(name: str) -> str:
    ext = Path(name or "").suffix.lower()
    return ext if ext in {".pdf", ".txt", ".md"} else ""


def _pdf_text(data: bytes, *, pages: int = 10) -> str:
    try:
        from pypdf import PdfReader
    except Exception:  # noqa: BLE001
        return ""
    try:
        reader = PdfReader(io.BytesIO(data))
        out: list[str] = []
        for page in reader.pages[:pages]:
            out.append(page.extract_text() or "")
            if sum(len(x) for x in out) > MAX_TEXT_CHARS:
                break
        return "\n".join(out)[:MAX_TEXT_CHARS]
    except Exception:  # noqa: BLE001 - 坏 PDF 就当抽不出文本
        return ""


def _plain_text(data: bytes) -> str:
    for enc in ("utf-8", "utf-16", "gbk", "latin-1"):
        try:
            return data.decode(enc)[:MAX_TEXT_CHARS]
        except UnicodeDecodeError:
            continue
    return ""


_OCR_ENGINE = None


def _ocr_pdf(data: bytes, *, pages: int = OCR_MAX_PAGES) -> str:
    """扫描件专用：把 PDF 页渲染成图，再用 RapidOCR 识别成文字。

    为什么是 RapidOCR：pip 装完就能用，模型随包自带、纯 CPU 推理、中英文都支持，
    不需要额外装 Tesseract/Paddle 这类系统级依赖（分发时最省事）。识别结果按行拼接，
    版面顺序按 OCR 给出的坐标从上到下、从左到右排，够模型读懂"这是不是一篇论文"。

    任何一步失败都返回空字符串——OCR 是兜底，不能让上传整体失败。
    """
    global _OCR_ENGINE
    try:
        import numpy as np
        import pypdfium2 as pdfium
        from rapidocr_onnxruntime import RapidOCR
    except Exception:  # noqa: BLE001 - 没装依赖就退回"没有文字层"
        return ""
    try:
        doc = pdfium.PdfDocument(data)
    except Exception:  # noqa: BLE001
        return ""
    try:
        if _OCR_ENGINE is None:
            _OCR_ENGINE = RapidOCR()
        lines: list[str] = []
        for i in range(min(pages, len(doc))):
            page = doc[i]
            bitmap = page.render(scale=2.0)  # 2x 渲染：太小 OCR 会丢字
            img = np.array(bitmap.to_pil().convert("RGB"))
            result, _ = _OCR_ENGINE(img)
            if not result:
                continue
            # result: [[box, text, score], ...]；box 是四点多边形
            rows = sorted(result, key=lambda r: (round(r[0][0][1] / 12), r[0][0][0]))
            for row in rows:
                txt = (row[1] or "").strip()
                if txt:
                    lines.append(txt)
            if sum(len(x) for x in lines) > MAX_TEXT_CHARS:
                break
        return "\n".join(lines)[:MAX_TEXT_CHARS]
    except Exception:  # noqa: BLE001
        return ""
    finally:
        try:
            doc.close()
        except Exception:  # noqa: BLE001
            pass


def _extract_text(data: bytes) -> tuple[str, str]:
    """取正文：先试 PDF 文字层，文字太少再 OCR。返回 (正文, 来源)。"""
    text = _pdf_text(data)
    if len(text.strip()) >= 300:
        return text, "pdf-text"
    ocr = _ocr_pdf(data)
    if len(ocr.strip()) > len(text.strip()):
        return ocr, "ocr"
    return text, "pdf-text"


def _guess_meta(text: str) -> tuple[str, list[str]]:
    """题名取开头最像题名的一行（没有句末标点、长度合适），作者取它下面那行。"""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    head = lines[:20]
    title = ""
    for ln in head:
        low = ln.lower()
        if low.startswith(("abstract", "摘要", "references", "参考文献", "arxiv")):
            continue
        # 期刊页眉、页码和出版信息不能作为题名（双栏 PDF 经常先抽到这些行）。
        if (re.search(r"\b(issn|isbn|doi|orcid|copyright)\b|©", ln, re.I)
                or re.match(r"^(?:\d+\s+)?page\s+\d+\s+of\s+\d+", ln, re.I)
                or re.fullmatch(r"[\d\s./-]+", ln)
                or re.match(r"^(received|accepted|published|vol\.?|volume|journal\s+of)\b", ln, re.I)):
            continue
        if not (8 <= len(ln) <= 220):
            continue
        if not title:
            title = ln                      # 先记住第一个候选，后面遇到更像的再覆盖
        if ln[-1] not in ".。,;；" and len(ln) >= 15:
            title = ln
            break
    authors: list[str] = []
    if title and title in lines:
        idx = lines.index(title)
        for ln in lines[idx + 1: idx + 3]:
            if 3 <= len(ln) <= 160 and re.search(r"[A-Za-z\u4e00-\u9fa5]", ln) \
                    and not ln.lower().startswith(("abstract", "摘要")):
                authors = [a.strip() for a in re.split(r"[,;，、]|\band\b", ln) if a.strip()][:8]
                break
    return title or (lines[0][:200] if lines else "未命名上传文件"), authors


def _paper_identifiers(text: str) -> tuple[str, str]:
    """只认首页的标识，避免把参考文献 DOI 当成上传论文自身。"""
    front = re.split(r"(?im)^\s*(?:references|bibliography|参考文献)\s*$", text, maxsplit=1)[0][:12000]
    doi = re.search(r"(?:\bdoi\s*[:：]\s*|https?://(?:dx\.)?doi\.org/)"
                    r"(10\.\d{4,9}/[^\s<>\"\u3002]+)", front, re.I)
    arxiv = re.search(r"(?:\barxiv\s*:\s*|arxiv\.org/(?:abs|pdf)/)"
                      r"(\d{4}\.\d{4,5})(?:v\d+)?", front, re.I)
    return (doi.group(1).rstrip(".,;)") if doi else "", arxiv.group(1) if arxiv else "")


def _paper_abstract(text: str) -> str:
    match = re.search(r"(?:\babstract\b|摘要)\s*[:：—–-]?\s*(.+?)"
                      r"(?=\n\s*(?:keywords\b|关键词|(?:1[.\s]+)?introduction\b|引言)|\Z)",
                      text[:12000], re.I | re.S)
    return re.sub(r"\s+", " ", match.group(1)).strip()[:800] if match else text[:400]


def _classify(text: str) -> tuple[bool, str]:
    """离线兜底的"像不像论文"判断（模型不可用时才走这里）。

    放松的方向是"宁可放过、不要错杀"：误杀一篇真论文的代价（用户没法用）远大于
    放过一份长文档（最多是多读一份 PDF）。所以规则从"必须命中 3 个标记"改成阶梯：
      * 有两个以上章节标题 → 是；
      * 正文够长（≥1200 字）且命中 1 个标记 → 是（长文里出现 abstract/references 几乎不可能是别的）；
      * 命中 2 个标记 → 是（中文期刊常见"摘要 + 参考文献"）。
    只有又短又没有任何结构标记时，才判否，并把"抽到多少字、命中什么"一并说明。
    """
    n = len(text)
    if n < 120:
        return False, f"抽出的正文只有 {n} 字——可能是扫描件（图片）或加密 PDF，没有文字层"
    low = text.lower()
    hits = [m for m in _PAPER_MARKERS if m in low]
    sections = len(_SECTION_RE.findall(text))
    if sections >= 2:
        return True, f"{sections} 个章节标题、{len(hits)} 个结构标记"
    if n >= 1200 and hits:
        return True, f"正文 {n} 字，命中「{hits[0]}」等 {len(hits)} 个结构标记"
    if len(hits) >= 2:
        return True, f"命中 {len(hits)} 个结构标记（{'、'.join(hits[:4])}）"
    return False, (f"正文 {n} 字，没找到章节标题，结构标记只有 "
                   f"{len(hits)} 个（{('、'.join(hits) or '无')}）——更像普通文档而不是论文")


_JUDGE_PROMPT = """你在判断一份 PDF 抽出来的文字是什么东西，并概括它研究什么。

只输出 JSON（不要解释、不要代码块）：
{"is_paper": true|false,
 "title": "题名，认不出就空字符串",
 "authors": ["第一作者", "…"],
 "year": 2021|null,
 "topic": "一句中文，≤40 字，说清研究对象 + 方法 + 任务",
 "reason": "一句中文，说明你凭什么这么判断"}

判定标准：
* 学术论文、预印本、学位论文、综述 → true（有摘要/方法/实验/参考文献之一即可）
* 说明书、合同、幻灯片讲义、小说、表格、空白扫描页 → false
* 文字残缺到读不出主题 → is_paper 按最可能的判断，reason 里写明"文字不完整"
"""


async def _describe(text: str, *, mock: bool, guess_title: str) -> dict:
    """让模型读正文，回答"是不是论文 + 讲什么"。

    规则判定只留作离线兜底：写得再细也会误杀中文期刊和双栏排版，而模型读一遍
    正文（哪怕被截断）就能同时给出题名、作者、年份和主题。
    """
    head = (text or "").strip()
    if not mock and len(head) >= 120 and config.llm_ready():
        try:
            out = await asyncio.wait_for(llm.chat_json(
                _JUDGE_PROMPT,
                f"以下是从 PDF 抽出的正文（可能被截断）：\n\n{head[:6000]}",
                temperature=0.1, retries=0,
            ), timeout=config.FIND_LLM_TIMEOUT_S)
            topic = str(out.get("topic") or "").strip()
            authors = [str(a).strip() for a in (out.get("authors") or []) if str(a).strip()][:6]
            year = out.get("year")
            return {
                "is_paper": bool(out.get("is_paper")),
                "title": str(out.get("title") or "").strip() or guess_title,
                "authors": authors,
                "year": int(year) if isinstance(year, (int, float)) and 1900 < int(year) < 2100 else None,
                "topic": topic,
                "reason": str(out.get("reason") or "").strip() or "模型判断这是一篇论文",
            }
        except Exception:  # noqa: BLE001 - 模型层任何问题都退回规则判断，不能让上传整体失败
            pass

    ok, why = _classify(text)
    return {
        "is_paper": ok,
        "title": guess_title,
        "authors": [],
        "year": None,
        "topic": guess_title,
        "reason": f"离线判断：{why}",
    }


async def save_paper(data: bytes, filename: str, *, force: bool = False,
                     mock: bool | None = None) -> dict:
    """保存一篇用户上传的论文，并让模型读正文判断"是不是论文 + 讲什么"。

    ``force=True`` 表示用户坚持"这就是论文"，跳过判定。
    """
    if not data.startswith(b"%PDF"):
        raise ValueError("这不是 PDF 文件（缺少 %PDF 头）")
    if len(data) > MAX_PDF_BYTES:
        raise ValueError("文件太大（上限 30 MB）")
    pid = "up-" + hashlib.sha1(data).hexdigest()[:10]
    text, extracted_by = await asyncio.wait_for(
        asyncio.to_thread(_extract_text, data), timeout=OCR_TIMEOUT_S,
    )
    guess_title, guess_authors = _guess_meta(text)
    doi, arxiv_id = _paper_identifiers(text)
    use_mock = config.DEFAULT_MOCK if mock is None else mock
    meta = await _describe(text, mock=use_mock, guess_title=guess_title)
    is_paper = meta["is_paper"]
    reason = meta["reason"]
    if force:
        is_paper = True
        reason = f"按你的判断当作论文处理（模型判断：{reason}）"
    title = meta["title"] or guess_title
    authors = meta["authors"] or guess_authors

    config.PDF_DIR.mkdir(parents=True, exist_ok=True)
    pdf_path = config.PDF_DIR / f"{pid}.pdf"
    pdf_path.write_bytes(data)
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    (UPLOAD_DIR / f"{pid}.txt").write_text(text, encoding="utf-8")

    return {
        "extracted_by": extracted_by,   # "pdf-text" 或 "ocr"
        "topic": meta.get("topic") or title,
        "is_paper": is_paper,
        "reason": reason,
        "paper": {
            "paper_id": pid,
            "title": title,
            "authors": authors,
            "venue": "用户上传",
            "year": meta.get("year"),
            "abstract": _paper_abstract(text),
            "url": f"https://doi.org/{doi}" if doi else (f"https://arxiv.org/abs/{arxiv_id}" if arxiv_id else ""),
            "pdf_url": "",
            "doi": doi,
            "pdf_path": str(pdf_path),
            "origin": "用户上传",
        },
        "is_paper": is_paper,
        "reason": reason,
        "chars": len(text),
        "filename": filename,
        "arxiv_id": arxiv_id,
    }


def save_material(data: bytes, filename: str, kind: str) -> dict:
    """保存一份聊天用的材料（论文报告 / 补充文献），抽出文本供提示词引用。"""
    if len(data) > MAX_PDF_BYTES:
        raise ValueError("文件太大（上限 30 MB）")
    ext = _safe_ext(filename)
    if not ext:
        raise ValueError("只支持 PDF / TXT / Markdown")
    if ext == ".pdf":
        if not data.startswith(b"%PDF"):
            raise ValueError("后缀是 .pdf 但内容不是 PDF")
        text = _pdf_text(data)
    else:
        text = _plain_text(data)
    if len(text.strip()) < 200:
        raise ValueError(f"抽出的正文太短（{len(text)} 字），可能扫描件或空文件")

    mid = hashlib.sha1(data).hexdigest()[:10]
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    (UPLOAD_DIR / f"chat-{mid}.txt").write_text(text, encoding="utf-8")
    return {
        "id": mid,
        "name": filename or "未命名文件",
        "kind": kind,          # report | ref
        "chars": len(text),
        "preview": re.sub(r"\s+", " ", text)[:120],
    }


def _safe_material_id(material_id: str) -> str:
    """附件 id 由客户端传进来，必须先白名单化，否则 `../` 能读出上传目录外的 txt。"""
    clean = re.sub(r"[^a-f0-9]", "", (material_id or "").strip().lower())
    return clean[:40]


def read_material(material_id: str) -> str:
    mid = _safe_material_id(material_id)
    if not mid:
        return ""
    path = UPLOAD_DIR / f"chat-{mid}.txt"
    # 兜底再确认一次解析结果没跳出上传目录（符号链接/Windows 路径差异都能挡住）
    try:
        path.resolve().relative_to(UPLOAD_DIR.resolve())
    except ValueError:
        return ""
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8")[:MAX_TEXT_CHARS]
