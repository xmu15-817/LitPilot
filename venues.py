"""计算机领域的「发表在哪」：把五花八门的 venue 字符串收敛成简称与档次。

为什么需要它：arXiv/Crossref/OpenAlex 给的 venue 是三种写法——
`Advances in Neural Information Processing Systems 34`、`NeurIPS`、`Proc. NeurIPS`。
用户判断"这篇值不值得读"时，看的往往就是这一行；如果三种写法各显示各的，
他得自己在脑子里做归一化。这个模块只做一件事：认出来，然后统一写成 `NeurIPS`。

只收录计算机方向的会议/期刊（这是产品的垂直边界），认不出就原样返回，绝不猜。
"""

from __future__ import annotations

import math
import re
from datetime import datetime

# 别名 → (规范简称, 档次)。同一会议的不同写法都放进别名里，长短都认。
# 档次只标 CCF-A（本领域公认的顶会/顶刊）；其余留空，避免用"B/C"制造虚假精确。
_VENUES: list[tuple[tuple[str, ...], str, str]] = [
    # 机器学习
    (("neurips", "nips", "neural information processing systems"), "NeurIPS", "CCF-A"),
    (("icml", "international conference on machine learning"), "ICML", "CCF-A"),
    (("iclr", "international conference on learning representations"), "ICLR", "CCF-A"),
    (("jmlr", "journal of machine learning research"), "JMLR", "CCF-A"),
    (("tmlr", "transactions on machine learning research"), "TMLR", ""),
    (("pami", "pattern analysis and machine intelligence"), "TPAMI", "CCF-A"),
    # 自然语言处理
    (("acl", "annual meeting of the association for computational linguistics",
      "association for computational linguistics"), "ACL", "CCF-A"),
    (("emnlp", "empirical methods in natural language processing"), "EMNLP", "CCF-A"),
    (("naacl", "north american chapter of the association for computational linguistics"), "NAACL", ""),
    (("coling", "international conference on computational linguistics"), "COLING", ""),
    (("tacl", "transactions of the association for computational linguistics"), "TACL", ""),
    # 视觉
    (("cvpr", "computer vision and pattern recognition"), "CVPR", "CCF-A"),
    (("iccv", "international conference on computer vision"), "ICCV", "CCF-A"),
    (("eccv", "european conference on computer vision"), "ECCV", "CCF-A"),
    (("ijcv", "international journal of computer vision"), "IJCV", "CCF-A"),
    (("wacv", "winter conference on applications of computer vision"), "WACV", ""),
    (("bmvc", "british machine vision conference"), "BMVC", ""),
    # 人工智能 / 数据挖掘 / 检索
    (("aaai", "association for the advancement of artificial intelligence"), "AAAI", "CCF-A"),
    (("ijcai", "international joint conference on artificial intelligence"), "IJCAI", "CCF-A"),
    (("kdd", "knowledge discovery and data mining"), "KDD", "CCF-A"),
    (("sigir", "research and development in information retrieval"), "SIGIR", "CCF-A"),
    (("www", "the web conference", "world wide web conference"), "WWW", "CCF-A"),
    (("wsdm", "web search and data mining"), "WSDM", ""),
    (("cikm", "conference on information and knowledge management"), "CIKM", ""),
    (("recsys", "acm conference on recommender systems"), "RecSys", ""),
    # 系统 / 网络 / 安全
    (("osdi", "operating systems design and implementation"), "OSDI", "CCF-A"),
    (("sosp", "symposium on operating systems principles"), "SOSP", "CCF-A"),
    (("nsdi", "networked systems design and implementation"), "NSDI", "CCF-A"),
    (("sigcomm", "acm sigcomm"), "SIGCOMM", "CCF-A"),
    (("ccs", "computer and communications security"), "CCS", "CCF-A"),
    (("usenix security", "usenix security symposium"), "USENIX Security", "CCF-A"),
    (("ndss", "network and distributed system security"), "NDSS", ""),
    # 软件工程 / 程序语言
    (("icse", "international conference on software engineering"), "ICSE", "CCF-A"),
    (("fse", "foundations of software engineering", "esec/fse"), "FSE", "CCF-A"),
    (("ase", "automated software engineering"), "ASE", "CCF-A"),
    (("issta", "software testing and analysis"), "ISSTA", ""),
    (("pldi", "programming language design and implementation"), "PLDI", "CCF-A"),
    (("popl", "principles of programming languages"), "POPL", "CCF-A"),
    (("oopsla", "object-oriented programming systems languages"), "OOPSLA", "CCF-A"),
    (("tse", "transactions on software engineering"), "TSE", "CCF-A"),
    (("tosem", "transactions on software engineering and methodology"), "TOSEM", "CCF-A"),
    # 数据库
    (("vldb", "very large data bases"), "VLDB", "CCF-A"),
    (("sigmod", "management of data"), "SIGMOD", "CCF-A"),
    (("icde", "international conference on data engineering"), "ICDE", "CCF-A"),
    # 理论
    (("stoc", "symposium on theory of computing"), "STOC", "CCF-A"),
    (("focs", "foundations of computer science"), "FOCS", "CCF-A"),
    (("soda", "symposium on discrete algorithms"), "SODA", ""),
    # 机器人
    (("icra", "international conference on robotics and automation"), "ICRA", "CCF-A"),
    (("icassp", "acoustics, speech and signal processing"), "ICASSP", ""),
    (("interspeech", "conference of the international speech communication association"), "Interspeech", ""),
    (("iros", "intelligent robots and systems"), "IROS", ""),
    (("corl", "conference on robot learning"), "CoRL", ""),
    (("rss", "robotics: science and systems"), "RSS", ""),
    # 图形
    (("siggraph", "special interest group on computer graphics"), "SIGGRAPH", "CCF-A"),
    (("tog", "transactions on graphics"), "TOG", "CCF-A"),
]

# 中文期刊：CCF《推荐中文科技期刊目录》里的 A/B 类（计算机方向）。
# 档次写成 `CCF-A`/`CCF-B` 与英文会议同一套标签，但**别混用**——中文 A 类和英文 A 类
# 是两份目录、两个评价体系。条目上另带 `venue_lang="zh"`，卡片显示《刊名》以区分。
# 只收录能确定档次的；不确定的宁可不收（认不出就原样显示，不猜）。
_ZH_VENUES: list[tuple[tuple[str, ...], str, str]] = [
    (("计算机学报", "chinese journal of computers"), "计算机学报", "CCF-A"),
    (("软件学报", "journal of software"), "软件学报", "CCF-A"),
    (("计算机研究与发展", "journal of computer research and development"), "计算机研究与发展", "CCF-A"),
    (("自动化学报", "acta automatica sinica"), "自动化学报", "CCF-A"),
    (("电子学报", "acta electronica sinica"), "电子学报", "CCF-A"),
    (("中国科学:信息科学", "中国科学：信息科学", "scientia sinica informationis"), "中国科学:信息科学", "CCF-A"),
    (("通信学报", "journal on communications"), "通信学报", "CCF-B"),
    (("中文信息学报", "journal of chinese information processing"), "中文信息学报", "CCF-B"),
    (("小型微型计算机系统", "journal of chinese computer systems"), "小型微型计算机系统", "CCF-B"),
    (("计算机辅助设计与图形学学报", "journal of computer-aided design & computer graphics"),
     "计算机辅助设计与图形学学报", "CCF-B"),
    (("计算机科学", "computer science"), "计算机科学", "CCF-B"),
    (("电子与信息学报", "journal of electronics & information technology"), "电子与信息学报", "CCF-B"),
    (("中国图象图形学报", "journal of image and graphics"), "中国图象图形学报", "CCF-B"),
    (("模式识别与人工智能", "pattern recognition and artificial intelligence"), "模式识别与人工智能", "CCF-B"),
    (("计算机工程", "computer engineering"), "计算机工程", "CCF-B"),
]

# 预编译：每个别名一个带边界的正则。中文/缩写混在英文 venue 里时边界要放宽，
# 所以英文用 \b，含标点的写法（如 esec/fse）直接用子串。
_PATTERNS: list[tuple[re.Pattern[str], str, str]] = []
for _aliases, _short, _tier in _VENUES:
    for _a in _aliases:
        _pat = re.escape(_a) if not _a.isascii() or "/" in _a else r"\b" + re.escape(_a) + r"\b"
        _PATTERNS.append((re.compile(_pat, re.I), _short, _tier))

# 中文期刊名不做词边界判断（中文没有空格），直接子串命中；英文别名仍按词边界。
_ZH_PATTERNS: list[tuple[re.Pattern[str], str, str]] = []
for _aliases, _short, _tier in _ZH_VENUES:
    for _a in _aliases:
        _pat = re.escape(_a) if not _a.isascii() else r"\b" + re.escape(_a) + r"\b"
        _ZH_PATTERNS.append((re.compile(_pat, re.I), _short, _tier))

_YEAR_RE = re.compile(r"(19|20)\d{2}")


def detect(*texts: str | None) -> tuple[str, str] | None:
    """从若干段文本里认出 venue，返回 (简称, 档次)。认不出返回 None。

    只返回第一个命中：`Proceedings of the 2021 Conference on EMNLP` 同时含
    "conference on" 之类的噪声词，命中越多不代表越准，先到先得反而稳定。
    英文表先查、中文表后查——两边不会撞车（中文刊名不会包含英文会议缩写）。
    """
    for text in texts:
        if not text:
            continue
        for pat, short, tier in _PATTERNS:
            if pat.search(text):
                return short, tier
        for pat, short, tier in _ZH_PATTERNS:
            if pat.search(text):
                return short, tier
    return None


def is_chinese(name: str) -> bool:
    """刊名里有没有汉字——决定卡片上写《刊名》还是裸写。"""
    return any("\u4e00" <= ch <= "\u9fff" for ch in name or "")


def year_of(*texts: str | None) -> str:
    for text in texts:
        if not text:
            continue
        m = _YEAR_RE.search(text)
        if m:
            return m.group(0)
    return ""


def annotate(item: dict) -> dict:
    """给条目补 `venue_short` / `venue_tier`；认不出就留空，不改原 venue。

    原始 venue 保留在 `venue` 里，因为"我们认错了"时用户还能看到原文。
    中文刊名另外补 `venue_lang="zh"`，前端据此写成《软件学报》而不是裸名。
    """
    hit = detect(item.get("venue"), item.get("comment"), item.get("title"))
    if hit:
        item["venue_short"], item["venue_tier"] = hit[0], hit[1]
        if is_chinese(hit[0]):
            item["venue_lang"] = "zh"
    else:
        item.setdefault("venue_short", "")
        item.setdefault("venue_tier", "")
    if not item.get("venue_lang") and is_chinese(item.get("venue") or ""):
        item["venue_lang"] = "zh"
    item["authority"], item["authority_why"] = authority(item)
    return item


def authority(item: dict) -> tuple[int, str]:
    """"值不值得读"的一个粗排序分（0–100），**不做学术评价**。

    三样东西加权：发表档次、被引次数、年份。刻意不用影响因子——那是商业
    数据、不同领域不可比，而且能被操纵；宁可少一个维度，也不编一个看起来
    精确的分数。被引用同取对数：10 次和 100 次的差别，比 1000 次和 1010 次
    的差别更值得体现。
    """
    score = 0.0
    bits: list[str] = []
    tier = item.get("venue_tier") or ""
    if tier == "CCF-A":
        score += 45
        bits.append("CCF-A")
    elif tier == "CCF-B":
        score += 25
        bits.append("CCF-B")
    cited = int(item.get("cited_by") or 0)
    if cited > 0:
        score += min(30.0, 15.0 * math.log10(1 + cited))
        bits.append(f"被引 {cited / 1000:.1f}k" if cited >= 1000 else f"被引 {cited}")
    year = year_of(str(item.get("year") or ""))
    if year.isdigit():
        age = datetime.now().year - int(year)
        if age <= 1:
            score += 15
            bits.append(f"{year} 年")
        elif age <= 3:
            score += 10
            bits.append(f"{year} 年")
        elif age <= 6:
            score += 5
            bits.append(f"{year} 年")
    if item.get("pdf_url"):
        score += 5
        bits.append("有全文")
    return int(round(min(100.0, score))), " · ".join(bits)


def label(item: dict) -> str:
    """卡片上那一行：`NeurIPS 2021 · CCF-A`，缺什么就少写什么。"""
    short = item.get("venue_short") or ""
    tier = item.get("venue_tier") or ""
    year = item.get("year") or ""
    head = " ".join(x for x in (short, str(year)) if x) if short else (item.get("venue") or "")
    if tier and short:
        return f"{head} · {tier}" if head else tier
    return head
