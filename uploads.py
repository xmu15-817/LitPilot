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
    """判断是不是论文，并给出可展示的理由。

    放松的方向是"宁可放过、不要错杀"：误杀一篇真论文的代价（用户没法用）远大于
    放过一份长文档（最多是多读一份 PDF）。所以规则从"必须命中 3 个标记"改成阶梯：
      * 有两个以上章节标题 → 是；
      * 正文够长（≥1200 字）且命中 1 个标记 → 是（长文里出现 abstract/references 几乎不可能是别的）；
      * 命中 2 个标记 → 是（中文期刊常见"摘要 + 参考文献"）。
    只有又短又没有任何结构标记时，才判否，并把"抽到多少字、命中什么"一并说明。
    """
    n = len(text)
    if n < 200:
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


def save_paper(data: bytes, filename: str, *, force: bool = False) -> dict:
    """保存一篇用户上传的论文。返回 Paper 字段 + 判定结果。

    ``force=True`` 表示用户看过判定理由后仍然坚持"这是论文"，跳过启发式检查——
    自动判定再准也会有误杀，得留一个人工放行的出口。
    """
    if not data.startswith(b"%PDF"):
        raise ValueError("这不是 PDF 文件（缺少 %PDF 头）")
    if len(data) > MAX_PDF_BYTES:
        raise ValueError("文件太大（上限 30 MB）")
    pid = "up-" + hashlib.sha1(data).hexdigest()[:10]
    text = _pdf_text(data)
    title, authors = _guess_meta(text)
    is_paper, reason = _classify(text)
    if force:
        is_paper, reason = True, f"按你的判断当作论文处理（自动判定：{reason}）"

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
