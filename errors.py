"""把"代码报错"翻译成"人话"。

前端不该看到 `RuntimeError: ... HTTP 429`、`EOF marker not found`、`Expecting value: line 1`
这种东西——用户要的是"发生了什么 + 我该怎么办"。所有面向前端的错误都过一遍 explain()。

约定：
* 已经是中文解释的 detail（业务里手写的那种）原样返回，不重复加工；
* 能识别的原因 → `原因：…；建议：…`；
* 认不出来的 → 给一句兜底解释，并把原始信息压成一行括号附在末尾，方便截图反馈。
"""

from __future__ import annotations

import re

# (正则, 原因, 建议)
_RULES: list[tuple[str, str, str]] = [
    (r"429|rate.?limit|too many requests",
     "上游服务在限流：同一出口请求太密集，被暂时挡住了",
     "等 1-2 分钟再试；频繁受限可去申请该服务的免费 API Key（如 S2_API_KEY）"),
    (r"401|403|unauthori[sz]ed|invalid.{0,10}(api.?)?key|authentication",
     "模型/数据服务拒绝了这个 API Key（无效或无权限）",
     "到「模型设置」里重新填一次 Key，确认复制完整、没有空格"),
    (r"402|insufficient|balance|quota|billing",
     "账户余额或额度不足",
     "到模型服务商后台充值，或换一个有额度的 Key"),
    (r"timeout|timed out|readtimeout|connecttimeout",
     "等待对方响应超时（网络慢或对方繁忙）",
     "稍等重试；长时间如此可降低「最多 N 篇」的数量"),
    (r"connection|connecterror|network is unreachable|name or service|failed to fetch|"
     r"name resolution|ssl|certificate",
     "网络连不上对方服务",
     "检查本机网络/代理是否可用，然后重试"),
    (r"\b50[0234]\b|bad gateway|service unavailable|gateway time",
     "上游服务临时故障",
     "过一会儿重试；连续失败的话换用备用模型"),
    (r"jsondecodeerror|expecting value|unterminated string|invalid json",
     "模型返回的内容不是合法 JSON（多半是被截断或掺了多余文字）",
     "重试一次；反复出现就把这个问题反馈出来"),
    (r"pypdf|eof marker|pdf|not a pdf|stream has ended",
     "PDF 读不出来（文件损坏、加密，或是扫描件没有文字层）",
     "换一份文字版 PDF；扫描件需要先做 OCR"),
    (r"filenotfound|no such file|enoent|不存在",
     "要找的文件不存在（可能已被清理或还没生成）",
     "重新跑一轮；如果是旧链接，说明那轮的结果已经不在了"),
    (r"permission denied|errno 13|read-only|只读",
     "没有写入权限（目录只读，或部署环境不允许写盘）",
     "确认 data/ 目录可写；云部署要给数据卷留挂载点"),
    (r"toomany|too many open files|memoryerror|out of memory",
     "资源被占满（文件句柄或内存）",
     "关掉多余进程后重试"),
]

_CJK = re.compile(r"[\u4e00-\u9fff]")


def looks_human(text: str) -> bool:
    """已经是中文解释的，就别再包一层"原因："；含堆栈/异常名的除外。"""
    if not text:
        return False
    if re.search(r"traceback|\bexception\b|^\s*\w*error\b", text, re.I):
        return False
    return bool(_CJK.search(text))


def _short(text: str, limit: int = 90) -> str:
    flat = re.sub(r"\s+", " ", (text or "").strip())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def explain(text: object, *, status: int | None = None) -> str:
    """把任意错误文本/异常翻成一句给用户看的中文。"""
    raw = "" if text is None else str(text)
    if looks_human(raw):
        return raw
    low = raw.lower()

    if "traceback (most recent call last)" in low:
        return ("原因：程序内部出错了（不是你的操作问题）；建议：重试一次，"
                "仍然失败请把终端日志发给我们")

    for pattern, reason, hint in _RULES:
        if reason is None or hint is None:
            continue          # 占位规则不能直接产出文案，否则会变成"原因：None"
        if re.search(pattern, low):
            return f"原因：{reason}；建议：{hint}"

    m = re.search(r"HTTP (\d{3})", raw)
    if m:
        code = int(m.group(1))
        if code == 404:
            return "原因：对方服务没有这个资源（链接失效或接口改版）；建议：换一种检索词再试"
        return f"原因：对方服务返回了 HTTP {code}；建议：稍后重试，或换一个来源"

    if status == 404:
        return "原因：请求的东西不存在；建议：刷新页面后重试"
    if status and 500 <= status < 600:
        return "原因：服务端内部故障；建议：重试一次，仍然失败请看终端日志"

    return f"原因：这一步没成功（技术信息：{_short(raw) or '无'}）；建议：重试一次，反复失败请反馈"
