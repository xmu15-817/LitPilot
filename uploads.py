"""文件上传：写综述里的「用户上传论文」和在线问AI里的「论文报告 / 补充文献」。

只做三件事：落盘、抽文本、猜元数据。判断"是不是论文"用可解释的规则（列出命中项），
不调用模型——上传要快，而且"为什么判成不是论文"必须能对用户说清楚。
"""

from __future__ import annotations

import hashlib
import io
import re
from pathlib import Path

import config

UPLOAD_DIR = config.DATA_DIR / "uploads"

MAX_PDF_BYTES = 30 * 1024 * 1024
MAX_TEXT_CHARS = 60_000

_PAPER_MARKERS = ("abstract", "introduction", "references", "related work", "conclusion",
                  "摘要", "引言", "参考文献", "关键词", "方法", "实验")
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


def _guess_meta(text: str) -> tuple[str, list[str]]:
    """题名取开头最像题名的一行（没有句末标点、长度合适），作者取它下面那行。"""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    head = lines[:8]
    title = ""
    for ln in head:
        low = ln.lower()
        if low.startswith(("abstract", "摘要", "references", "参考文献", "arxiv")):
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


def _classify(text: str) -> tuple[bool, str]:
    """判断是不是论文，并给出可展示的理由。"""
    if len(text) < 400:
        return False, f"抽出的正文只有 {len(text)} 字，太短，判断不了是一篇论文"
    low = text.lower()
    hits = [m for m in _PAPER_MARKERS if m in low]
    sections = len(_SECTION_RE.findall(text))
    if sections >= 2 or len(hits) >= 3:
        detail = f"命中 {len(hits)} 个论文结构标记" + (f"、{sections} 个章节标题" if sections else "")
        return True, detail
    return False, f"只命中 {len(hits)} 个论文结构标记（{('、'.join(hits) or '无')}），不像一篇论文"


def save_paper(data: bytes, filename: str) -> dict:
    """保存一篇用户上传的论文。返回 Paper 字段 + 判定结果。"""
    if not data.startswith(b"%PDF"):
        raise ValueError("这不是 PDF 文件（缺少 %PDF 头）")
    if len(data) > MAX_PDF_BYTES:
        raise ValueError("文件太大（上限 30 MB）")
    pid = "up-" + hashlib.sha1(data).hexdigest()[:10]
    text = _pdf_text(data)
    title, authors = _guess_meta(text)
    is_paper, reason = _classify(text)

    config.PDF_DIR.mkdir(parents=True, exist_ok=True)
    pdf_path = config.PDF_DIR / f"{pid}.pdf"
    pdf_path.write_bytes(data)
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    (UPLOAD_DIR / f"{pid}.txt").write_text(text, encoding="utf-8")

    return {
        "paper": {
            "paper_id": pid,
            "title": title,
            "year": None,
            "authors": authors,
            "venue": "用户上传",
            "abstract": text[:400],
            "url": "",
            "pdf_url": "",
            "doi": "",
            "pdf_path": str(pdf_path),
            "origin": "用户上传",
        },
        "is_paper": is_paper,
        "reason": reason,
        "chars": len(text),
        "filename": filename,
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
