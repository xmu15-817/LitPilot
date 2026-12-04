"""FastAPI surface.

Four endpoints carry the whole product story:

    POST /api/runs                 start a run, return its id immediately
    GET  /api/runs/{id}/stream     SSE — replay from JSONL, then live events
    GET  /api/runs/{id}/result     final table + metrics + every claim
    GET  /api/tools                the six tools, for the UI's tool legend

The SSE endpoint replays the JSONL file before switching to the live queue. That is
what makes "刷新页面不丢进度" true instead of a promise: the file is the source of
truth, the queue is only a convenience.
"""

from __future__ import annotations

import asyncio
import json
import re
import traceback
import uuid
import hashlib
from pathlib import Path
from typing import Literal
from datetime import datetime
from urllib.parse import parse_qs, urlencode

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.responses import HTMLResponse, JSONResponse, Response

import config
import errors
import chat
import diag
import executor
import finder
import search_jobs
import hitl
import llm
import sources
import venues
import uploads
import verifier
import reviewing
import student_guide
import recovery
from executor import execute
from schema import EvidenceLevel, Paper, RunResult
from tools.base import TOOL_SPECS, ToolError
from tools.cell_evidence import metric_summary
from tools.comparisons import comparison_summary
from trace import Trace, list_runs

diag.setup_logging()
log = diag.log

app = FastAPI(
    title="LitPilot", version="1.0")

# 所有面向前端的报错都在这里过一遍人话翻译：前端只显示"原因 + 怎么办"，
# 不显示异常类名、堆栈、英文原文（认不出来的会附一行技术信息，方便反馈）。
@app.exception_handler(StarletteHTTPException)
async def _http_error(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
    detail = exc.detail
    if isinstance(detail, str):
        detail = errors.explain(detail, status=exc.status_code)
    return JSONResponse(status_code=exc.status_code, content={"detail": detail})


@app.exception_handler(Exception)
async def _unhandled_error(request: Request, exc: Exception) -> JSONResponse:
    """未预期异常：给人话 + 编号，真实堆栈进日志。

    只显示"服务端内部故障"等于没说——上一版的 `chat_json(max_tokens=...)` 就是这样
    藏了半小时。编号让用户能直接把日志里那一段发过来。
    """
    ref = uuid.uuid4().hex[:6]
    try:
        log.exception("未处理异常 %s %s（编号 %s）", request.method, request.url.path, ref)
    except Exception:  # noqa: BLE001 - 日志写不进去也不能再抛
        traceback.print_exc()
    return JSONResponse(
        status_code=500,
        content={"detail": errors.explain(exc, status=500) + f"（错误编号 {ref}，详见 logs/litpilot.log）",
                 "error_id": ref},
    )

RUNS: dict[str, dict] = {}

# 额度和并发只存在进程内存里：单进程单容器部署时它就是真话，重启即清零也正好
# 符合"演示当天重新开始"的预期。多 worker 部署会让它失效——所以 Dockerfile 里
# 只跑一个 uvicorn 进程，这是刻意选择，不是省事。
_BUDGET = {"day": "", "used": 0}


def _spend_one() -> None:
    day = datetime.now().strftime("%Y-%m-%d")
    if _BUDGET["day"] != day:
        _BUDGET["day"], _BUDGET["used"] = day, 0
    _BUDGET["used"] += 1


def _budget_left() -> int:
    day = datetime.now().strftime("%Y-%m-%d")
    used = _BUDGET["used"] if _BUDGET["day"] == day else 0
    return max(0, config.RUN_BUDGET - used)


class ShareGate:
    """可选访问口令：`?k=<口令>` 首访写 cookie，之后所有请求（含 SSE）自动带上。

    Why not HTTP Basic auth: EventSource cannot send custom headers, and a cookie is
    the one credential the browser attaches to a streaming request by itself.
    """

    def __init__(self, app) -> None:  # noqa: A002 - ASGI signature
        self.app = app

    async def __call__(self, scope, receive, send):
        token = config.SHARE_TOKEN
        if scope["type"] != "http" or not token:
            await self.app(scope, receive, send)
            return
        # /api/health 不设口令：托管平台（Render/Fly）用它做存活探针，
        # 探针带不了我们发的 cookie，设了口令就永远是 401、平台判定容器不健康。
        # 它只暴露"有没有配 key、今天还剩几次额度"，不暴露任何内容。
        if scope["path"] == "/api/health":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        if f"litpilot_k={token}" in headers.get("cookie", ""):
            await self.app(scope, receive, send)
            return
        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        if query.get("k", [""])[0] == token:
            rest = [(k, v) for k, vs in query.items() if k != "k" for v in vs]
            target = scope["path"] + (f"?{urlencode(rest)}" if rest else "")
            resp = Response(status_code=303, headers={"Location": target})
            resp.set_cookie("litpilot_k", token, max_age=7 * 24 * 3600, httponly=True, samesite="lax")
            await resp(scope, receive, send)
            return
        if scope["path"].startswith("/api/"):
            resp = JSONResponse({"detail": "需要访问口令：在链接后加 ?k=<口令>"}, status_code=401)
        else:
            resp = HTMLResponse(
                "<h3>LitPilot</h3><p>需要访问口令：在链接后加 <code>?k=&lt;口令&gt;</code></p>",
                status_code=401,
            )
        await resp(scope, receive, send)


app.add_middleware(ShareGate)


class SeedPaper(BaseModel):
    """用户在「找论文」里勾选后带进综述的论文。字段是可选的：前端只保证 title 与 url。"""

    paper_id: str = ""
    title: str
    year: int | None = None
    authors: list[str] = []
    abstract: str = ""
    url: str = ""
    pdf_url: str = ""
    doi: str = ""
    venue: str = ""
    pdf_path: str | None = None
    origin: str = ""


class ResearchBrief(BaseModel):
    object: str = Field(default="", max_length=200)
    task: str = Field(default="", max_length=200)
    boundaries: str = Field(default="", max_length=300)
    question: str = Field(default="", max_length=300)


class RunRequest(BaseModel):
    demo_mode: bool | None = None
    processing_budget_s: int | None = Field(default=None, ge=30, le=3600)
    topic: str
    mock: bool | None = None
    inject_fault: bool | None = None
    seed: list[SeedPaper] | None = None
    uploads: list[SeedPaper] | None = None
    limit: int | None = None
    confirm_queries: bool = False
    review_mode: Literal["overview", "empirical"] = "overview"
    research_brief: ResearchBrief = Field(default_factory=ResearchBrief)
    include_foundations: bool = False
    recent_years: int | None = Field(default=None, ge=0, le=100)


class ReviewRequest(BaseModel):
    target_id: str = Field(max_length=300)
    fingerprint: str = Field(min_length=64, max_length=64)
    revision: int = Field(ge=0)
    action: Literal["review", "revise"] = "review"
    status: Literal["pending", "approved", "needs_revision", "rejected"] = "pending"
    reviewer: str = Field(default="", max_length=80)
    note: str = Field(default="", max_length=2000)
    proposed_text: str = Field(default="", max_length=4000)
    semantic_checked: bool = False
    location_checked: bool = False
    attribution_checked: bool = False
    manual_quote: str = Field(default="", max_length=1200)
    manual_origin_quote: str = Field(default="", max_length=1200)
    manual_conditions_note: str = Field(default="", max_length=1000)


class SupplementRequest(BaseModel):
    demo_mode: bool | None = None
    processing_budget_s: int | None = Field(default=None, ge=30, le=3600)
    kind: Literal["retry", "years", "keywords", "topic", "pending"]
    recent_years: int | None = Field(default=None, ge=0, le=100)
    queries: list[str] = Field(default_factory=list, max_length=6)
    topic: str = Field(default="", max_length=200)
    additional_limit: int = Field(default=3, ge=1, le=5)
    request_id: str = Field(min_length=8, max_length=80)
    uploads: list[SeedPaper] = Field(default_factory=list, max_length=10)


SUPPLEMENT_STARTS: dict[str, dict] = {}


class AnswerRequest(BaseModel):
    """人机协同闸门的答复：三条检索词（可增删改，最多 6 条），或选一个方向。"""

    queries: list[str] = []
    direction: str = ""


class AskRequest(BaseModel):
    """就某一轮的结果追问。"""

    run_id: str
    question: str


class FindRequest(BaseModel):
    query: str
    limit: int = 10
    mock: bool | None = None


class CiteRequest(BaseModel):
    """引文网络查询：给 DOI 或 OpenAlex id 之一。"""

    doi: str = ""
    openalex: str = ""
    direction: str = "refs"
    limit: int = 12


class CodeRequest(BaseModel):
    """按题名找代码仓库（GitHub）。"""

    title: str
    limit: int = 3


async def _seed_to_paper(seed: SeedPaper, index: int) -> Paper:
    """把前端勾选的条目还原成 Paper。

    ``paper_id`` 决定缓存文件名，所以不能空：没给就用 url 里的 arXiv 编号，
    再不行用序号占位——占位符不会命中任何缓存，等于强制重新下载，这是对的。

    没有 PDF 但给了 DOI 时问一次 Unpaywall：Crossref 记录常常"有 DOI、没全文"，
    而作者自存/机构库的开放版本往往就在那里。拿不到就返回空，不拼第三方镜像链接。
    """
    pid = seed.paper_id.strip()
    if not pid:
        pid = finder.arxiv_id_of(seed.url) or finder.arxiv_id_of(seed.title) or f"seed-{index + 1}"
    pdf = seed.pdf_url or (f"https://arxiv.org/pdf/{pid}.pdf" if finder.arxiv_id_of(pid) else "")
    # 上传论文从「找论文」带入时，按服务端生成的 id 找本地 PDF。
    # 不采用客户端传来的任意文件路径。
    local_pdf = config.PDF_DIR / f"{pid}.pdf" if re.fullmatch(r"up-[a-f0-9]{10}", pid) else None
    local_path = str(local_pdf) if local_pdf and local_pdf.is_file() else None
    if not pdf and not local_path and seed.doi.strip():
        pdf = await sources.oa_pdf_for_doi(seed.doi.strip())
    return Paper(
        paper_id=pid,
        title=seed.title.strip(),
        year=seed.year,
        authors=[a for a in seed.authors if a][:6],
        abstract=seed.abstract,
        url=seed.url,
        pdf_url=pdf,
        pdf_path=local_path,
    )


def _sse(event: dict) -> str:
    return f"id: {event.get('seq', 0)}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"


_RUN_ID_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,63}$")


def _safe_run_id(run_id: str) -> str:
    """Reject anything that could walk out of RUNS_DIR.

    FastAPI decodes ``%5C`` in a path parameter, and on Windows ``..\\..\\x`` is a
    valid relative path — validating here keeps the file reads inside the runs dir.
    """
    if not _RUN_ID_RE.match(run_id) or ".." in run_id:
        raise HTTPException(status_code=400, detail="非法的 run_id")
    return run_id


@app.get("/api/health")
async def health() -> dict:
    return {
        "ok": True,
        "llm_ready": config.llm_ready(),
        "model": config.DEEPSEEK_MODEL,
        "default_mock": config.DEFAULT_MOCK,
        "papers_per_run": config.PAPER_LIMIT,
        "recent_years": config.RECENT_YEARS,
        "runs": sum(1 for _ in config.RUNS_DIR.glob("*.jsonl")),
        "budget_left": _budget_left(),
        "budget_total": config.RUN_BUDGET,
        "max_concurrent": config.MAX_CONCURRENT,
    }


@app.get("/api/tools")
async def tools() -> dict:
    return {"tools": TOOL_SPECS, "names": [t["name"] for t in TOOL_SPECS]}


# ---------------------------------------------------------------- 模型设置（界面填 key）

class SettingsRequest(BaseModel):
    """「模型设置」的保存请求：字段都可选，只传要改的那几项。"""

    api_key: str | None = None
    base_url: str | None = None
    model: str | None = None
    clear_key: bool = False


class TestRequest(BaseModel):
    """「测试连接」可以直接带上表单里还没保存的值。字段空着就用已保存的。"""

    api_key: str | None = None
    base_url: str | None = None
    model: str | None = None


def _is_local(request: Request) -> bool:
    host = (request.client.host if request.client else "") or ""
    return host in ("127.0.0.1", "::1")


def _settings_writable(request: Request) -> bool:
    """公网部署（设了访问口令）时，只允许本机改模型配置。

    这不是洁癖：base_url 一旦能被远程改，别人把它指向自己的服务器，下一次真实
    运行就会把这里的 key 发过去——那属于提权，不是便利。本地开发不受影响。
    """
    return _is_local(request) or not config.SHARE_TOKEN


@app.get("/api/settings")
async def read_settings(request: Request) -> dict:
    """给设置面板读当前状态。永远不回显完整 key，只给头尾。"""
    state = config.llm_settings()
    state["editable"] = _settings_writable(request)
    state["share_token"] = bool(config.SHARE_TOKEN)
    return state


@app.post("/api/settings")
async def save_settings(req: SettingsRequest, request: Request) -> dict:
    """保存并**当场生效**：写回 .env（下次启动仍然有效）+ 热更新进程内配置。

    所以不需要重启程序，也不需要再去双击「打开配置.bat」。
    """
    if not _settings_writable(request):
        raise HTTPException(
            status_code=403,
            detail="公网部署下只允许在本机修改模型配置（防止 API 地址被指向第三方以窃取 key）。",
        )
    updates: dict[str, str] = {}
    clean: dict[str, str] = {}
    # 先收养当前生效配置，免得下面一覆盖就把它从列表里弄丢
    config.adopt_active_connection()
    if req.clear_key:
        updates["DEEPSEEK_API_KEY"] = ""
        clean["api_key"] = ""
    elif req.api_key is not None:
        key = req.api_key.strip()
        if key:
            if not key.isascii():
                raise HTTPException(status_code=400, detail="key 里有非 ASCII 字符，可能是把占位符一起粘了进来")
            if len(key) < 8:
                raise HTTPException(status_code=400, detail="这串太短，不像一个 key")
        updates["DEEPSEEK_API_KEY"] = key
        clean["api_key"] = key
    if req.base_url is not None:
        # 用户常把整条 endpoint 粘进来；这里收敛成 base_url，否则调用时会拼成
        # .../chat/completions/chat/completions
        base = config.normalize_base_url(req.base_url)
        if base:
            if not base.startswith(("http://", "https://")):
                raise HTTPException(status_code=400, detail="URL 地址必须以 http:// 或 https:// 开头")
            updates["DEEPSEEK_BASE_URL"] = base
            clean["base_url"] = base
    if req.model is not None:
        model = req.model.strip()
        if model:
            updates["DEEPSEEK_MODEL"] = model
            clean["model"] = model
    old_base = config.normalize_base_url(config.DEEPSEEK_BASE_URL)
    new_base = clean.get("base_url")
    changing_provider = bool(new_base) and new_base != old_base

    if changing_provider and not clean.get("api_key"):
        # 换了一家供应商却没给 key：旧 key 对这家一定无效，与其存一条注定 401 的配置，
        # 不如当面说清楚。
        raise HTTPException(status_code=400, detail="换了 URL 地址就要同时填这家的 API Key（不同供应商的 key 不通用）")

    # 模型名的确定顺序：显式指定 > 这家以前选过的 > 向供应商要列表取第一个。
    # 关键点：**同一家供应商重新保存（比如只换 key）不能重置你选过的模型**——
    # 以前这里无条件取 ids[0]，于是"再保存一次"会把你选的 glm-5.3-flashx 悄悄换回 glm-4.5。
    if not clean.get("model") and changing_provider:
        remembered = (config.find_connection(new_base) or {}).get("model") or ""
        if remembered:
            clean["model"] = remembered
            updates["DEEPSEEK_MODEL"] = remembered
        else:
            try:
                ids = await llm.list_models(
                    api_key=clean.get("api_key") or config.DEEPSEEK_API_KEY,
                    base_url=new_base,
                )
            except llm.LLMError:
                ids = []
            if ids:
                updates["DEEPSEEK_MODEL"] = ids[0]
                clean["model"] = ids[0]
            else:
                raise HTTPException(
                    status_code=400,
                    detail="没能从这家拉到模型列表（key 可能无效，或该地址不支持 /models）。先点「测试连接」确认，再保存。",
                )
    elif not clean.get("model") and not config.DEEPSEEK_MODEL:
        # 极端情况：这家一条记录都没有，当前也没有模型名
        try:
            ids = await llm.list_models(
                api_key=clean.get("api_key") or config.DEEPSEEK_API_KEY,
                base_url=new_base or old_base,
            )
        except llm.LLMError:
            ids = []
        if ids:
            updates["DEEPSEEK_MODEL"] = ids[0]
            clean["model"] = ids[0]
    if not updates:
        raise HTTPException(status_code=400, detail="没有要保存的内容")

    persisted, note = True, ""
    try:
        config.write_env(updates)
    except OSError as exc:  # 只读卷 / 镜像层：本次运行仍然生效，但要说清楚重启会丢
        persisted, note = False, f"写不进 .env（{exc}），重启后会丢"
    config.apply_llm_settings(**clean)
    # 存进「模型列表」：下次直接选，不用重新填 key（这是"配置一次，反复切换"的关键）
    config.remember_model(config.DEEPSEEK_MODEL)
    if "base_url" in clean or "api_key" in clean or "model" in clean:
        config.upsert_connection(
            base_url=config.DEEPSEEK_BASE_URL,
            api_key=config.DEEPSEEK_API_KEY,
            model=config.DEEPSEEK_MODEL,
        )
    state = config.llm_settings()
    state["editable"] = True
    return {"ok": True, "persisted": persisted, "note": note, **state}


class ConnectionRequest(BaseModel):
    """对某一组连接（一个 key/base_url）的操作。id 就是它的 base_url。"""

    id: str
    model: str | None = None


@app.post("/api/settings/use")
async def use_connection(req: ConnectionRequest, request: Request) -> dict:
    """切到某一组连接（可指定组内模型）。"""
    if not _settings_writable(request):
        raise HTTPException(status_code=403, detail="公网部署下只允许在本机切换模型。")
    conn = config.activate_connection(req.id, (req.model or "").strip() or None)
    if conn is None:
        raise HTTPException(status_code=404, detail="这组配置不存在（可能已被删除）")
    config.remember_model(config.DEEPSEEK_MODEL)
    state = config.llm_settings()
    state["editable"] = True
    return {"ok": True, **state}


@app.post("/api/settings/delete")
async def delete_connection(req: ConnectionRequest, request: Request) -> dict:
    """删掉一组连接（连同它的 key）。删的是当前生效那组时，会退回离线语料。"""
    if not _settings_writable(request):
        raise HTTPException(status_code=403, detail="公网部署下只允许在本机删除模型配置。")
    if not config.delete_connection(req.id):
        raise HTTPException(status_code=404, detail="这组配置不存在")
    state = config.llm_settings()
    state["editable"] = True
    return {"ok": True, **state}


@app.get("/api/models")
async def models() -> dict:
    """「模型列表」：按 API Key（也就是 base_url）分组返回。

    一组 = 一个接入方（bigmodel / deepseek / …），组里是它下面可用的模型。
    组内模型来自两处：本地记下的（保存过的、上次从供应商拉到的）＋ 当前这组实时拉到的
    `/models`。非当前组不联网，直接用本地记录——它们的 key 可能已经不可用了。
    """
    groups: list[dict] = []
    active_base = config.DEEPSEEK_BASE_URL
    active = bool(config.DEEPSEEK_API_KEY)
    # 老版本的配置还没进连接表时，先收养一次（下次保存别的 provider 就不会顶掉它）
    config.adopt_active_connection()
    for c in config.connections():
        groups.append({
            "id": c["id"],
            "label": c["label"],
            "base_url": c["base_url"],
            "models": list(c["models"]),
            "model": c["model"],
            "key_hint": c["key"][:6] + "…" + c["key"][-4:] if len(c["key"]) > 12 else "",
            "active": active and c["base_url"] == active_base,
        })
    # .env 里手填过 key、但还没落进连接表：也作为一组显示
    if active and not any(g["active"] for g in groups):
        groups.insert(0, {
            "id": active_base,
            "label": config.label_from_base_url(active_base),
            "base_url": active_base,
            "models": [config.DEEPSEEK_MODEL],
            "model": config.DEEPSEEK_MODEL,
            "key_hint": config.masked_key(),
            "active": True,
        })

    provider_error = ""
    for g in groups:
        if not g["active"]:
            continue
        try:
            live = await llm.list_models(api_key=config.DEEPSEEK_API_KEY, base_url=active_base)
            merged = list(dict.fromkeys([config.DEEPSEEK_MODEL] + g["models"] + live))
            g["models"] = merged
            config.remember_models(active_base, live)
        except llm.LLMError as exc:
            provider_error = str(exc)
    return {"groups": groups, "current": config.DEEPSEEK_MODEL, "provider_error": provider_error}


@app.post("/api/settings/test")
async def test_settings(request: Request, req: TestRequest | None = None) -> dict:
    """「测试连接」：用 1 个 token 的 ping 验证 key / 地址 / 模型能不能用。

    拿表单里的值测（没填的项回落到已保存配置），所以"刚粘完 key 就点测试"也能用；
    这一步不落盘——想生效还得点「保存」。
    """
    if not _settings_writable(request):
        raise HTTPException(status_code=403, detail="公网部署下只允许在本机测试连接。")
    try:
        return {"ok": True, **await llm.probe(
            api_key=(req.api_key if req else None),
            base_url=(req.base_url if req else None),
            model=(req.model if req else None),
        )}
    except llm.LLMError as exc:
        return {"ok": False, "message": str(exc)}


@app.post("/api/intent")
async def intent(req: FindRequest) -> dict:
    """便宜的意图判断：不调模型、不计额度。前端用它给一句提示，不强制切模式。"""
    return finder.suggest(req.query)


@app.post("/api/find")
async def find(req: FindRequest) -> dict:
    """找论文：四源召回 + 去重合并 + BM25/模型重排。不写综述；重排只在需要时才调模型。"""
    limit = max(1, min(50, req.limit))
    mock = config.DEFAULT_MOCK if req.mock is None else req.mock
    try:
        return await search_jobs.find(req.query, limit=limit, mock=mock)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ToolError as exc:
        raise HTTPException(status_code=502, detail=exc.reason) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc


@app.post("/api/find/tasks")
async def start_find(req: FindRequest) -> dict:
    try:
        return search_jobs.start(req.query, req.limit,
                                 config.DEFAULT_MOCK if req.mock is None else req.mock).snapshot()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc


def _find_job(task_id):
    job = search_jobs.JOBS.get(task_id)
    if job is None:
        raise HTTPException(status_code=404, detail="搜索已中断或任务记录已过期，请重新搜索")
    return job


@app.get("/api/find/tasks/{task_id}")
async def find_status(task_id: str) -> dict:
    return _find_job(task_id).snapshot()


@app.get("/api/find/tasks/{task_id}/stream")
async def find_stream(task_id: str, request: Request, after: int = 0):
    job = _find_job(task_id)
    try:
        cursor = max(0, after, int(request.headers.get("last-event-id", "0")))
    except ValueError:
        cursor = max(0, after)

    async def gen():
        async for event in search_jobs.events(job, cursor):
            if event is None:
                yield ": keep-alive\n\n"
            else:
                yield f"id: {event['cursor']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
        yield "event: end\ndata: {}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/cite")
async def cite(req: CiteRequest) -> dict:
    """引文网络：refs = 这篇引用了谁，cites = 谁引用了它。只读、不消耗额度。"""
    direction = req.direction if req.direction in ("refs", "cites") else "refs"
    items, err = await sources.citations(
        doi=req.doi.strip(), openalex_id=req.openalex.strip(),
        direction=direction, limit=max(1, min(25, req.limit)),
    )
    return {
        "direction": direction,
        "items": items,
        "error": f"{type(err).__name__}: {err}" if err else "",
    }


@app.post("/api/code")
async def code(req: CodeRequest) -> dict:
    """按题名找"可能相关的代码仓库"。只给线索，不判定是不是官方实现。"""
    items, err = await sources.github_search(req.title.strip(), limit=max(1, min(5, req.limit)))
    return {
        "items": items,
        "error": f"{type(err).__name__}: {err}" if err else "",
    }


@app.post("/api/runs")
async def create_run(req: RunRequest) -> dict:
    return await _start_run(req)


async def _start_run(req: RunRequest, previous: RunResult | None = None, adjustment: dict | None = None) -> dict:
    topic = req.topic.strip()
    if not topic:
        raise HTTPException(status_code=400, detail="topic 不能为空")
    if len(topic) > 200:
        raise HTTPException(status_code=400, detail="topic 过长（>200 字）")

    mock = config.DEFAULT_MOCK if req.mock is None else req.mock
    inject = mock if req.inject_fault is None else req.inject_fault
    demo_mode = inject if req.demo_mode is None else req.demo_mode
    inject = inject and demo_mode
    # 读几篇由这一轮的 limit 决定，这里只是防异常请求的安全阀（不是产品限制）。
    if req.seed is not None and len(req.seed) > config.SEED_LIMIT:
        raise HTTPException(
            status_code=400,
            detail=f"一次最多带 {config.SEED_LIMIT} 篇论文进综述（安全阀，正常勾选远不到这个数）",
        )
    seeds = [await _seed_to_paper(s, i) for i, s in enumerate(req.seed or []) if s.title.strip()]
    # 用户上传的论文：pdf_path 已经指向本地文件，fetch_pdf 会直接读它
    # Paper 没有 origin 字段（上传标记只挂在表格行 TableRow 上）；多塞的这个
    # kwarg 会被 pydantic 静默丢掉，读代码的人却以为上传标记生效了。
    up = [Paper(**s.model_dump(exclude={"origin"})) for s in (req.uploads or [])]
    if not mock and not config.llm_ready():
        raise HTTPException(
            status_code=400,
            detail="未配置 DEEPSEEK_API_KEY，无法运行真实模式。请在 .env 中填入 key，或勾选 mock 模式。",
        )

    running = sum(1 for e in RUNS.values() if not e["done"])
    if running >= config.MAX_CONCURRENT:
        raise HTTPException(
            status_code=429,
            detail=f"已有 {running} 个任务在运行（上限 {config.MAX_CONCURRENT}）。等它跑完再点，否则两个任务互相抢带宽，更容易触发下载超时。",
        )
    left = _budget_left()
    if left <= 0:
        raise HTTPException(
            status_code=429,
            detail=f"今天的运行额度已用完（{config.RUN_BUDGET} 次）。这是防止公网链接被转发后烧掉 API 额度的闸，明天自动恢复。",
        )
    _spend_one()

    run_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    tr = Trace(run_id)
    RUNS[run_id] = {"trace": tr, "done": False, "topic": topic, "mock": mock,
                    "seeded": len(seeds)}

    async def runner() -> None:
        entry = RUNS[run_id]
        log.info("run %s 开始 topic=%r mock=%s papers=%s", run_id, topic, mock, req.limit)
        try:
            await execute(run_id, topic, mock=mock, inject_fault=inject, trace=tr,
                          demo_mode=demo_mode,
                          seeds=seeds or None, uploads=up or None,
                          limit=(0 if req.limit == 0 else max(1, min(20, req.limit or config.PAPER_LIMIT))),
                          confirm_queries=req.confirm_queries, review_mode=req.review_mode,
                          research_brief=req.research_brief.model_dump(), include_foundations=req.include_foundations,
                          processing_budget_s=req.processing_budget_s,
                          recent_years=req.recent_years,
                          **({"previous": previous, "adjustment": adjustment,
                              "query_override": adjustment.get("queries") or None} if previous else {}))
            log.info("run %s 正常结束", run_id)
        except asyncio.CancelledError:
            # 用户点了取消：不是故障，但在 trace 里要留一行，回放时能看出这轮为什么断在这
            log.warning("run %s 被取消", run_id)
            tr.emit("done", "已取消（你点的，不是出错）", status="warn",
                    detail={"cancelled": True}, decision="已产生的事件保留，可回放")
            tr.close()
            raise
        except llm.QuotaError as exc:
            log.warning("run %s 模型额度不足，停止调用并保留已有材料", run_id)
            tr.emit("done", str(exc), status="error",
                    detail={"error": "quota_exhausted", "partial": True},
                    decision="已保留取得的论文及抽取结果；请充值或更换模型配置后重新运行")
            tr.close()
        except Exception as exc:  # noqa: BLE001 - the run must end with a visible reason
            # 失败要留下现场：日志 + 诊断包，用户不用去翻目录
            log.exception("run %s 异常终止", run_id)
            try:
                bundle = diag.build_bundle(run_id)
                uploaded = diag.upload(bundle)
                detail = {"error": repr(exc), "diagnostics": str(bundle), "upload": uploaded}
            except Exception:  # noqa: BLE001 - 打包失败不能再盖住原始错误
                log.exception("诊断包生成失败 run=%s", run_id)
                detail = {"error": repr(exc), "diagnostics": ""}
            tr.emit("done", f"运行异常终止：{type(exc).__name__}: {exc}", status="error",
                    detail=detail, decision="诊断包已保存，可导出复现")
            tr.close()
        finally:
            executor.drop_hold(run_id)
            entry["done"] = True

    RUNS[run_id]["task"] = asyncio.create_task(runner())
    return {"run_id": run_id, "mock": mock, "inject_fault": inject, "topic": topic}


@app.get("/api/runs/{run_id}/recovery")
async def recovery_options(run_id: str) -> dict:
    result = _review_call(reviewing.report, _safe_run_id(run_id))
    return {"run_id": run_id, **(result.recovery or recovery.assess(result))}


@app.post("/api/runs/{run_id}/supplement")
async def supplement_run(run_id: str, req: SupplementRequest) -> dict:
    from tools.query_syntax import normalize_query
    previous = _review_call(reviewing.report, _safe_run_id(run_id))
    info = previous.recovery or recovery.assess(previous)
    if len(previous.scope_history) >= recovery.MAX_ATTEMPTS:
        raise HTTPException(409, "本题已连续补搜3轮，请先阅读当前材料，上传确认相关的PDF，或新建研究问题。")
    topic = previous.search_topic or previous.topic
    years = previous.recent_years if previous.recent_years is not None else config.RECENT_YEARS
    adjustment = {"kind": req.kind, "additional_limit": req.additional_limit, "original_topic": previous.topic,
                  "before_topic": topic, "before_years": years, "request_id": req.request_id}
    if req.kind == "years":
        if req.recent_years is None or years == 0 or (req.recent_years != 0 and req.recent_years <= years):
            raise HTTPException(400, "请选择比当前更宽的年份范围；0表示不限制年份。")
        years = req.recent_years
    elif req.kind == "topic":
        topic = req.topic.strip()
        if not topic or topic == (previous.search_topic or previous.topic):
            raise HTTPException(400, "请填写并确认一个不同的更宽主题。")
    elif req.kind == "keywords":
        if not req.queries:
            raise HTTPException(400, "请先填写并确认扩展后的检索词。")
        try:
            adjustment["queries"] = list(dict.fromkeys(normalize_query(q) for q in req.queries))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    if req.kind == "retry" and info["category"] == "fulltext":
        adjustment["retry_fulltext"] = True
    if req.kind == "pending":
        adjustment["retry_pending"] = True
    key = run_id + ':' + req.request_id
    signature = hashlib.sha256(json.dumps(req.model_dump(), sort_keys=True).encode()).hexdigest()
    if key in SUPPLEMENT_STARTS:
        old = SUPPLEMENT_STARTS[key]
        if old["signature"] != signature:
            raise HTTPException(409, "同一请求标识对应的条件发生变化，请重新提交。")
        return old["response"]
    # Repeated clicks with identical active conditions share the same run.
    pending_key = run_id + ':active:' + hashlib.sha256(json.dumps({k:v for k,v in req.model_dump().items() if k!='request_id'},sort_keys=True).encode()).hexdigest()
    pending = SUPPLEMENT_STARTS.get(pending_key)
    if pending and not RUNS.get(pending['response']['run_id'], {}).get('done', True):
        SUPPLEMENT_STARTS[key] = {"signature": signature, "response": pending['response']}
        return pending['response']
    response = await _start_run(RunRequest(topic=topic, mock=previous.mock, inject_fault=False,
        limit=min(20, max(previous.requested_limit, len(previous.papers)+req.additional_limit)),
        recent_years=years, confirm_queries=False, review_mode=previous.review_mode,
        research_brief=previous.research_brief, include_foundations=previous.include_foundations,
        uploads=req.uploads, processing_budget_s=req.processing_budget_s, demo_mode=req.demo_mode), previous, adjustment)
    SUPPLEMENT_STARTS[key] = SUPPLEMENT_STARTS[pending_key] = {"signature": signature, "response": response}
    return response


@app.post("/api/runs/{run_id}/pause")
async def pause_run(run_id: str) -> dict:
    """暂停：当前这一小段跑完后停在下一个检查点（不打断工具调用，免得留下半截缓存）。"""
    run_id = _safe_run_id(run_id)
    entry = RUNS.get(run_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="run 不存在")
    if entry.get("done"):
        raise HTTPException(status_code=409, detail="这一轮已经结束了")
    if not executor.pause(run_id):
        raise HTTPException(status_code=409, detail="这一轮已经在暂停中")
    entry["paused"] = True
    return {"ok": True, "paused": True}


@app.post("/api/runs/{run_id}/resume")
async def resume_run(run_id: str) -> dict:
    """继续：放行闸门，从暂停的那个检查点接着跑。"""
    run_id = _safe_run_id(run_id)
    entry = RUNS.get(run_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="run 不存在")
    if entry.get("done"):
        raise HTTPException(status_code=409, detail="这一轮已经结束了")
    if not executor.resume(run_id):
        raise HTTPException(status_code=409, detail="这一轮没有在暂停")
    entry["paused"] = False
    return {"ok": True, "paused": False}


@app.post("/api/runs/{run_id}/cancel")
async def cancel_run(run_id: str) -> dict:
    """取消一轮还在跑的综述。

    顺序有意义：先把可能正在等待的"选方向/改检索词"闸门放行，再取消任务——
    否则那个协程会一直挂在 asyncio.Event 上，取消信号也进不去。
    """
    run_id = _safe_run_id(run_id)
    entry = RUNS.get(run_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="run 不存在")
    if entry.get("done"):
        raise HTTPException(status_code=409, detail="这一轮已经结束了")
    # 暂停中的 run 也要能结束：先把闸门放行，否则协程停在 wait 上，取消信号进不去
    executor.resume(run_id)
    hitl.cancel(run_id)
    task = entry.get("task")
    if task is None or task.done():
        raise HTTPException(status_code=409, detail="任务已经不在运行")
    task.cancel()
    return {"ok": True, "cancelled": True}


@app.post("/api/runs/{run_id}/answer")
async def answer_run(run_id: str, req: AnswerRequest) -> dict:
    """人机协同闸门的答复：改过的检索词，或选中的一个方向。"""
    run_id = _safe_run_id(run_id)
    entry = RUNS.get(run_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="run 不存在")
    if entry.get("done"):
        raise HTTPException(status_code=409, detail="这一轮已经跑完了")
    queries = [q.strip()[:120] for q in req.queries if q.strip()][:6]
    direction = req.direction.strip()[:60]
    if not queries and not direction:
        raise HTTPException(
            status_code=400,
            detail="至少选一个方向或留一条检索词；想用原来的就直接点「跳过，用原计划」",
        )
    if not hitl.answer(run_id, {"queries": queries, "direction": direction}):
        raise HTTPException(
            status_code=409,
            detail="这一步不在等待确认（可能已超时，已按原计划继续）",
        )
    return {"ok": True, "queries": queries, "direction": direction}


@app.get("/api/runs/{run_id}/stream")
async def stream(run_id: str, request: Request, after: int = 0) -> StreamingResponse:
    run_id = _safe_run_id(run_id)
    entry = RUNS.get(run_id)
    if entry is None and not (config.RUNS_DIR / f"{run_id}.jsonl").exists():
        raise HTTPException(status_code=404, detail="run 不存在")

    async def gen():
        try:
            seen = max(0, after, int(request.headers.get("last-event-id", "0")))
        except ValueError:
            seen = max(0, after)
        tr = entry["trace"] if entry else None
        queue = tr.subscribe() if tr else None
        try:
            for ev in _replay(run_id):
                if ev.get("seq", 0) > seen:
                    seen = ev["seq"]
                    yield _sse(ev)
            if entry is None:
                yield "event: end\ndata: {}\n\n"
                return
            while True:
                if entry["done"] and seen >= tr.seq:
                    break  # already finished and we have caught up — no 20s wait
                try:
                    ev = await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    if entry["done"]:
                        break
                    yield ": keep-alive\n\n"
                    continue
                if ev.get("seq", 0) <= seen:
                    continue
                seen = ev["seq"]
                yield _sse(ev)
                if ev.get("node") == "done":
                    break
        finally:
            if tr:
                tr.unsubscribe(queue)
        yield "event: end\ndata: {}\n\n"

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


@app.get("/api/runs/{run_id}/status")
async def run_status(run_id: str) -> dict:
    run_id = _safe_run_id(run_id)
    if (config.RUNS_DIR / f"{run_id}.json").exists():
        saved = json.loads((config.RUNS_DIR / f"{run_id}.json").read_text(encoding="utf-8"))
        progress = saved.get("processing_progress", {})
        if progress.get("partial"):
            return {"run_id": run_id, "status": "interrupted", "has_result": True,
                    "message": progress.get("message") or "任务已中断，已保留部分结果"}
        return {"run_id": run_id, "status": "done", "message": "已经完成"}
    entry = RUNS.get(run_id)
    if entry and not entry["done"]:
        return {"run_id": run_id, "status": "running", "message": "仍在运行"}
    events = _replay(run_id)
    if not entry and not events:
        raise HTTPException(status_code=404, detail="任务不存在或记录已清理")
    terminal = next((e for e in reversed(events) if e.get("node") == "done"), None)
    if terminal and terminal.get("detail", {}).get("cancelled"):
        return {"run_id": run_id, "status": "cancelled", "message": "已取消"}
    if terminal and terminal.get("status") == "error":
        return {"run_id": run_id, "status": "failed", "message": terminal.get("title") or "任务失败"}
    return {"run_id": run_id, "status": "interrupted", "message": "已中断：服务重启或任务已终止"}


def _replay(run_id: str) -> list[dict]:
    path = config.RUNS_DIR / f"{_safe_run_id(run_id)}.jsonl"
    out: list[dict] = []
    if not path.exists():
        return out
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


@app.get("/api/runs/{run_id}/result")
async def result(run_id: str) -> dict:
    run_id = _safe_run_id(run_id)
    path = config.RUNS_DIR / f"{run_id}.json"
    if not path.exists():
        entry = RUNS.get(run_id)
        if entry and not entry["done"]:
            return {"status": "running", "run_id": run_id, "events": len(_replay(run_id))}
        raise HTTPException(status_code=404, detail="结果文件不存在")
    data = RunResult.model_validate_json(path.read_text(encoding="utf-8"))
    return {"status": "done", **data.model_dump(mode="json")}


def _review_call(fn, *args):
    try:
        return fn(*args)
    except reviewing.ReviewError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@app.get("/api/runs/{run_id}/review")
async def review_snapshot(run_id: str):
    return _review_call(reviewing.snapshot, _safe_run_id(run_id))


@app.post("/api/runs/{run_id}/review")
async def review_save(run_id: str, req: ReviewRequest):
    run_id = _safe_run_id(run_id)
    data = req.model_dump()
    try:
        data["verified_manual_evidence"] = await reviewing.verify_manual(run_id, data)
    except reviewing.ReviewError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    return _review_call(reviewing.save, run_id, data)


@app.get("/api/runs/{run_id}/review/export.md")
async def review_export(run_id: str):
    content = _review_call(reviewing.writing_export, _safe_run_id(run_id))
    return Response(content, media_type="text/markdown; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="reviewed-materials.md"'})


@app.get("/api/runs/{run_id}/study-guide")
async def study_guide(run_id: str):
    run_id = _safe_run_id(run_id)
    report = _review_call(reviewing.report, run_id)
    return student_guide.guide(report)


@app.get("/api/runs/{run_id}/papers/{index}/pdf")
async def evidence_pdf(run_id: str, index: int):
    run_id = _safe_run_id(run_id)
    result_path = config.RUNS_DIR / f"{run_id}.json"
    if not result_path.is_file():
        raise HTTPException(status_code=404, detail="结果记录不存在")
    report = RunResult.model_validate_json(result_path.read_text(encoding="utf-8"))
    if not 0 <= index < len(report.papers):
        raise HTTPException(status_code=404, detail="论文序号不存在")
    paper = report.papers[index]
    if not paper.pdf_path:
        raise HTTPException(status_code=404, detail="本轮没有保存可打开的 PDF，请查看引句或重新获取全文")
    path = Path(paper.pdf_path).resolve()
    try:
        path.relative_to(config.PDF_DIR.resolve())
    except ValueError:
        raise HTTPException(status_code=404, detail="PDF 不在本项目缓存中") from None
    if not path.is_file():
        raise HTTPException(status_code=404, detail="本轮 PDF 已被清理")
    if paper.document_sha256:
        def digest():
            with path.open("rb") as source:
                return hashlib.file_digest(source, "sha256").hexdigest()
        if await asyncio.to_thread(digest) != paper.document_sha256:
            raise HTTPException(status_code=409, detail="PDF 内容与本轮核验版本不同，请重新分析")
    return FileResponse(path, media_type="application/pdf", content_disposition_type="inline")


@app.get("/api/runs")
async def runs() -> dict:
    return {"runs": list_runs()}


def ask_context(result: RunResult, claim_limit: int = 12) -> str:
    """把这一轮的对比表与已核对结论压成给模型的材料。

    只放本轮看过的东西：桌子上的表格 + A/B 级结论 + 被排除的弱证据。
    追问的答案如果越出这份材料，就是编造，所以材料边界要写死。
    """
    direct = [row for row in result.table if row.scope_role != "background"]
    background_ids = {row.paper_id for row in result.table if row.scope_role == "background"}
    claims = [claim for claim in result.claims if claim.paper_id not in background_ids]
    lines = [f"研究主题：{result.topic}", reviewing.context_note(result.run_id), "本轮材料不代表领域完整；未抽取到不等于作者未报告。",
             comparison_summary(direct), "", "## 对比表（原题材料）"]
    for i, row in enumerate(direct, 1):
        metrics = "、".join(metric_summary(m) for m in row.metrics) or "未抽取到"
        tail = "" if row.used_in_conclusion else "（因证据不足未进入结论）"
        lines.append(
            f"{i}. {row.title}（{row.year or '年份未知'}）"
            f"｜类型：{row.paper_type}（{row.type_reason}）"
            f"｜方法：{row.method or '未抽取到'}"
            f"｜作者实验数据集：{row.dataset or '未抽取到'}"
            f"｜指标：{metrics}"
            f"｜综述范围：{row.review_scope}｜分类框架：{row.taxonomy}｜观点：{row.key_findings}"
            f"｜他人数据集线索：{', '.join(row.literature_datasets)}"
            f"｜缺失原因：{'；'.join(reason.message for reason in row.missing_reasons.values())}"
            f"｜最弱证据：{row.worst_level.value}{tail}"
        )
    usable = [c for c in claims if c.level in (EvidenceLevel.A, EvidenceLevel.B)]
    if usable:
        lines.append("\n## 引句已定位的结论（结论语义尚未核验，不能直接断言正确）")
        for c in usable[:claim_limit]:
            lines.append(f"- {c.text[:100]}")
    weak = [c for c in claims if c.level not in (EvidenceLevel.A, EvidenceLevel.B)]
    if weak:
        lines.append("\n## 未核对的结论（只能当线索，不能当证据）")
        for c in weak[:6]:
            lines.append(f"- {c.text[:80]}")
    return "\n".join(lines)


@app.post("/api/ask")
async def ask(req: AskRequest) -> dict:
    """就某一轮的结果追问。

    只把这一轮的表和结论交给模型，并明令"材料里没有就说没有"——追问最容易变成
    自由发挥，所以边界写在提示词里，而不是靠模型自觉。
    """
    run_id = _safe_run_id(req.run_id)
    question = req.question.strip()
    if not question:
        raise HTTPException(status_code=400, detail="问题不能为空")
    if len(question) > 200:
        raise HTTPException(status_code=400, detail="问题太长了（>200 字）")
    path = config.RUNS_DIR / f"{run_id}.json"
    if not path.exists():
        raise HTTPException(status_code=404, detail="这一轮的结果还没落盘")
    data = RunResult.model_validate_json(path.read_text(encoding="utf-8"))
    if not data.table:
        raise HTTPException(status_code=400, detail="这一轮没有对比表，没什么可追问的")
    if not config.llm_ready():
        raise HTTPException(status_code=400, detail="追问需要模型：当前是离线语料模式，配上 API Key 后再问。")

    # 追问 = 带着这一轮上下文的 chat：同一条提示词、同一份上下文组装、同一本账。
    # 对比表与已核对结论放进 note，保证模型看到的是完整的本轮材料，而不是摘要。
    answer, _used, _mat, _audited, usage = await _chat_reply(
        contexts=[{"module": "review", "title": f"「{data.topic}」这一轮",
                   "runIds": [run_id], "note": ask_context(data)}],
        attachments=[],
        messages=[{"role": "user", "content": question}],
        effort="low",
        model=None,
    )
    answer = (answer or "").strip()
    if not answer:
        raise HTTPException(status_code=502, detail="模型返回了空答案，换个问法再试")
    return {"answer": answer, "papers": len(data.table), "usage": usage}


@app.get("/api/runs/{run_id}/trace")
async def trace(run_id: str) -> dict:
    return {"events": _replay(_safe_run_id(run_id))}


def _page(name: str) -> FileResponse:
    """发一份前端页面，并让它每次都回源确认（no-cache ≠ 不缓存）。

    前端现在是两个真页面：``/`` 是开场页，``/app`` 是正式页/工作台。各自有一份
    HTML 和自己的顶栏，所以不再需要"同一个 DOM 靠 CSS 显隐切换"那一套。
    """
    resp = FileResponse(config.WEB_DIR / name)
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/")
async def index() -> FileResponse:
    """开场页：项目定位 + 三个功能入口 + 右上角「安装客户端」。"""
    return _page("index.html")


@app.get("/app")
async def workbench() -> FileResponse:
    """正式页：写综述 / 找论文 / 核对论文三种模式共用的工作台。

    可以带 ``?mode=review|find|verify`` 直接从开场页跳进来，也可以带
    ``?replay=<run_id>`` 回放某一轮。
    """
    return _page("app.html")


# ---------------------------------------------------------------- 论文核对

class ChatMessage(BaseModel):
    role: str
    content: str


class ChatAttachment(BaseModel):
    """聊天里上传的材料：id 指向 data/uploads/chat-<id>.txt。"""

    id: str
    name: str = ""
    kind: str = "ref"          # report = 要审的论文报告；ref = 补充参考材料


class ChatRequest(BaseModel):
    """在线问 AI 的一次发送：messages 是这段对话，contexts 是勾选的会话。"""

    messages: list[ChatMessage] = []
    contexts: list[dict] = []
    attachments: list[ChatAttachment] = []
    model: str = ""
    effort: str = "medium"


@app.post("/api/upload/paper")
async def upload_paper(request: Request, filename: str = "upload.pdf",
                       force: bool = False) -> dict:
    """写综述里的「上传论文」：存进本地 PDF 目录，抽文本、猜题名作者、判断像不像论文。

    用原始 body 而不是 multipart：少一个 python-multipart 依赖，前端也只是一次 fetch。
    """
    data = await request.body()
    if not data:
        raise HTTPException(status_code=400, detail="空文件")
    try:
        return await uploads.save_paper(data, filename, force=force)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/chat/upload")
async def chat_upload(request: Request, filename: str = "upload.pdf", kind: str = "ref") -> dict:
    """在线问AI 的材料上传：kind=report 是待审报告，kind=ref 是补充参考材料。"""
    data = await request.body()
    if not data:
        raise HTTPException(status_code=400, detail="空文件")
    kind = "report" if kind == "report" else "ref"
    try:
        return uploads.save_material(data, filename, kind)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _chat_reply(*, contexts, attachments, messages, effort, model):
    """一个入口装上下文、问模型、记账。chat 和「追问」都走这里。

    以前追问是另一条链路（/api/ask + 自己拼提示词），两套提示词两套上下文，
    回答口径会不一致；现在只留这一条，/api/ask 只是个兼容别名。
    """
    context_text, used = chat.build_context(contexts or [])
    material_text, mat_used, has_report = chat.build_materials(attachments or [])
    msgs = [
        {"role": (m.get("role") if m.get("role") in ("user", "assistant") else "user"),
         "content": str(m.get("content") or "")[:4000]}
        for m in (messages or [])[-12:]
    ]
    temperature = {"low": 0.2, "medium": 0.5, "high": 0.8}.get(effort, 0.5)
    with llm.usage_scope() as bucket:
        try:
            answer = await llm.chat_text(
                chat.system_prompt(context_text, material_text, has_report), msgs,
                temperature=temperature,
                max_tokens=1600 if (effort == "high" or has_report) else 900,
                model=(model or None),
            )
        except llm.LLMError as exc:
            raise HTTPException(status_code=502, detail=f"模型没回答上来：{exc}") from exc
    return answer, used, mat_used, has_report, llm.usage_of(bucket)


@app.post("/api/chat")
async def chat_ask(req: ChatRequest) -> dict:
    """在线问 AI：产品说明 + 用户勾选的会话上下文 → 一段中文回答。

    上下文由服务端按 run_id 读真实结果（不是让浏览器把整份 JSON 传上来），
    所以回答里引用的表格/指标一定和磁盘上那一轮一致。
    """
    if not req.messages:
        raise HTTPException(status_code=400, detail="说点什么再发送")
    if not config.llm_ready():
        raise HTTPException(
            status_code=400,
            detail="在线问 AI 需要模型：先在「模型设置」里填 API Key；离线语料模式不调用模型。",
        )
    answer, used, mat_used, has_report, usage = await _chat_reply(
        contexts=req.contexts,
        attachments=[a.model_dump() for a in req.attachments],
        messages=[m.model_dump() for m in req.messages],
        effort=req.effort,
        model=req.model,
    )
    return {"answer": answer, "used": used, "materials": mat_used,
            "audited": has_report, "usage": usage}


@app.post("/api/find/similar")
async def find_similar(request: Request, filename: str = "upload.pdf",
                       limit: int = 20, mock: bool | None = None,
                       force: bool = False) -> dict:
    """上传 PDF：优先匹配自身标识，原论文置顶，同时按题名查找相关工作。"""
    data = await request.body()
    if not data:
        raise HTTPException(status_code=400, detail="空文件")
    use_mock = config.DEFAULT_MOCK if mock is None else mock
    try:
        info = await asyncio.wait_for(
            uploads.save_paper(data, filename, force=force, mock=use_mock),
            timeout=uploads.OCR_TIMEOUT_S + config.FIND_LLM_TIMEOUT_S + 1,
        )
    except asyncio.TimeoutError as exc:
        raise HTTPException(status_code=408, detail="PDF 读取超时，请换用带文字层的 PDF") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not info["is_paper"]:
        raise HTTPException(status_code=400, detail=f"这不像一篇论文：{info['reason']}")

    paper = info["paper"]
    topic = paper["title"].strip()[:300]
    limit = max(1, min(50, limit))

    async def match_original():
        if use_mock:
            return [], None
        if paper.get("doi"):
            return await finder._source_result(finder._crossref_by_doi(paper["doi"]), plain=True)
        if info.get("arxiv_id"):
            return await finder._source_result(finder._arxiv_by_id(info["arxiv_id"]), plain=True)
        return [], None

    match, related = await asyncio.gather(
        match_original(), search_jobs.find(topic, limit=limit, mock=use_mock), return_exceptions=True,
    )
    matched = False
    uploaded = {**paper, "source": "用户上传", "sources": ["用户上传"], "score": 1.0,
                "why": "已读取上传 PDF，尚未匹配到在线记录"}
    notes = []
    if not isinstance(match, Exception):
        records, err = match
        if records:
            sources.merge_extra(uploaded, records[0])
            uploaded["title"] = records[0]["title"]
            matched = True
        elif err is not None:
            notes.append(f"原论文在线匹配未完成（{finder._why(err)}），已保留上传文件")
    if isinstance(related, Exception):
        notes.append(f"相关论文检索未完成（{finder._why(related)}），已保留上传文件")
        result = {"intent": "find", "query": topic, "items": [], "rerank": "bm25", "notes": []}
    else:
        result = related
    others = []
    for candidate in result["items"]:
        same_doi = bool(uploaded.get("doi")) and uploaded["doi"].lower() == (candidate.get("doi") or "").lower()
        same_title = finder._norm_title(uploaded["title"]) == finder._norm_title(candidate["title"])
        if not use_mock and (same_doi or same_title):
            sources.merge_extra(uploaded, candidate)
            matched = True
        else:
            others.append(candidate)
    if matched:
        uploaded["why"] = "已匹配上传 PDF 对应的在线论文记录"
    venues.annotate(uploaded)
    result["items"] = finder._dedupe([uploaded, *others])[:limit]
    result["notes"] = [*result.get("notes", []), *notes,
                       "首条为上传的论文，其余为按题名检索的相关工作；在线匹配状态见首条说明"]
    return {**result, "topic": topic, "paper": paper, "matched": matched, "extracted_by": info.get("extracted_by")}


class VerifyRequest(BaseModel):
    arxiv: str | None = None
    text: str | None = None
    run_id: str | None = None
    paper_index: int | None = None
    mock: bool | None = None


@app.post("/api/verify")
async def create_verify(req: VerifyRequest) -> dict:
    """起一个核对任务。三种入口选其一：arXiv 编号 / 粘贴文本 / 某轮运行里的论文。

    与综述运行共用额度闸，但并发上限单独放宽到 2：核对只读不写，抢占的只是网络。
    """
    given = [k for k in ("arxiv", "text", "run_id") if getattr(req, k)]
    if len(given) != 1:
        raise HTTPException(status_code=400, detail="arxiv / text / run_id 必须且只能给一个")
    kind = given[0]
    mock = config.DEFAULT_MOCK if req.mock is None else req.mock
    if not mock and not config.llm_ready():
        raise HTTPException(status_code=400, detail="核对需要模型抽取声明；请先配置 key，或勾选「离线语料」。")
    if _budget_left() <= 0:
        raise HTTPException(status_code=429, detail="今天的额度已用完，明天自动恢复。")
    running = sum(1 for j in verifier.JOBS.values() if j["status"] == "running")
    if running >= 2:
        raise HTTPException(status_code=429, detail="已有 2 个核对任务在跑，等一个结束再试。")
    _spend_one()

    payload = {k: getattr(req, k) for k in ("arxiv", "text", "run_id", "paper_index")}
    job_id = verifier.start(kind=kind, payload=payload, mock=mock)
    return {"job_id": job_id, "mock": mock, "kind": kind}


@app.post("/api/verify/{job_id}/cancel")
async def cancel_verify(job_id: str) -> dict:
    """取消一个还在跑的核对任务。"""
    job_id = _safe_run_id(job_id)
    if not verifier.cancel(job_id):
        raise HTTPException(status_code=409, detail="这个核对任务已经结束或不在运行")
    return {"ok": True}


@app.get("/api/verify/{job_id}")
async def verify_state(job_id: str) -> dict:
    job_id = _safe_run_id(job_id)
    try:
        return verifier.get(job_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="核对任务不存在（进程重启后旧任务不可查）") from None


@app.get("/api/verify/{job_id}/report.md")
async def verify_report(job_id: str) -> Response:
    job_id = _safe_run_id(job_id)
    path = config.DATA_DIR / "verify" / f"{job_id}.md"
    if not path.exists():
        raise HTTPException(status_code=404, detail="报告还没生成")
    return Response(path.read_text(encoding="utf-8"), media_type="text/markdown; charset=utf-8")


@app.get("/api/diagnostics")
def diagnostics(run_id: str = "") -> FileResponse:
    """导出诊断包：env + 日志尾部 + 这一轮的 json/jsonl（不含 Key）。"""
    bundle = diag.build_bundle(_safe_run_id(run_id) if run_id else None)
    return FileResponse(bundle, media_type="application/zip", filename=bundle.name)


@app.post("/api/diagnostics/upload")
def diagnostics_upload(run_id: str = "") -> dict:
    """先保存在本地，再按配置尝试上传；没配地址就如实返回本地路径。"""
    bundle = diag.build_bundle(_safe_run_id(run_id) if run_id else None)
    result = diag.upload(bundle)
    result["bundle"] = str(bundle)
    return result


@app.get("/download/litpilot.zip")
async def download() -> FileResponse:
    """客户端包：只有运行所需的文件（不含 docs / tests / evals / .env）。

    打开页右上角的「安装客户端」就是它。打包规则在 zipbundle.py 里，内容按源码
    mtime 缓存，所以同一份源码只会压一次。
    """
    from zipbundle import build_zip

    path = build_zip()
    return FileResponse(
        path, media_type="application/zip", filename="litpilot.zip",
    )


class NoCacheStaticFiles(StaticFiles):
    """静态资源总是让浏览器拿 ETag 回来对一遍（no-cache ≠ 不缓存）。

    前端是"改完刷新就要看到"的开发节奏，而这批文件又小（<60KB），
    协商缓存的代价可以忽略；被旧 CSS/JS 坑一次的代价更大。
    """

    def file_response(self, full_path, stat_result, scope, status_code=200):
        resp = super().file_response(full_path, stat_result, scope, status_code)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


app.mount("/web", NoCacheStaticFiles(directory=str(config.WEB_DIR)), name="web")
