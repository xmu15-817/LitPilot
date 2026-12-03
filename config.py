"""LitPilot runtime configuration.

Everything that a demo must be able to change without touching code lives here.
Values come from environment (.env) with safe defaults so the app always boots.
"""

from __future__ import annotations

import json
import os
import ssl
from pathlib import Path

import certifi
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
ENV_PATH = ROOT / ".env"


def _http_ssl_context() -> ssl.SSLContext:
    """证书只加载一次，避免 Windows 上并发请求逐个同步加载而阻塞超时。"""
    if os.environ.get("SSL_CERT_FILE"):
        return ssl.create_default_context(cafile=os.environ["SSL_CERT_FILE"])
    if os.environ.get("SSL_CERT_DIR"):
        return ssl.create_default_context(capath=os.environ["SSL_CERT_DIR"])
    return ssl.create_default_context(cafile=certifi.where())


HTTP_SSL_CONTEXT = _http_ssl_context()

# ---------------------------------------------------------------- paths
# LITPILOT_DATA points data/ somewhere else (a mounted volume, a tmpfs). On Fly.io
# that is what keeps traces across redeploys; on Hugging Face Spaces the filesystem
# is ephemeral and this stays unset.
_DATA_ENV = os.getenv("LITPILOT_DATA", "").strip()
DATA_DIR = Path(_DATA_ENV).expanduser() if _DATA_ENV else ROOT / "data"
CACHE_DIR = DATA_DIR / "cache"
PDF_DIR = CACHE_DIR / "pdf"
SEARCH_DIR = CACHE_DIR / "search"
TEXT_DIR = CACHE_DIR / "text"
RUNS_DIR = DATA_DIR / "runs"
WEB_DIR = ROOT / "web"

for _p in (DATA_DIR, CACHE_DIR, PDF_DIR, SEARCH_DIR, TEXT_DIR, RUNS_DIR):
    _p.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------- model
# 占位符或含非 ASCII 字符的 key 一律视为未配置：start.bat 首次运行会把 .env.example
# 复制成 .env，里面的 `sk-在这里填你的key` 是中文——不拦住的话，每次模型调用都死在
# HTTP 头编码上（'ascii' codec can't encode），而页面还挂着"模型就绪"的绿标。
# 宁可进离线语料，也不假装在线。
_RAW_KEY = os.getenv("DEEPSEEK_API_KEY", "").strip()
DEEPSEEK_API_KEY = _RAW_KEY if _RAW_KEY.isascii() else ""
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/")
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")
LLM_TIMEOUT_S = float(os.getenv("LITPILOT_LLM_TIMEOUT", "90"))
LLM_TEMPERATURE = float(os.getenv("LITPILOT_LLM_TEMPERATURE", "0.2"))

# ---------------------------------------------------------------- pipeline
PAPER_LIMIT = int(os.getenv("LITPILOT_PAPER_LIMIT", "5"))
# 「找论文」一次最多带多少篇进来：这只是安全阀（防误传整库），
# 真正读几篇由本轮的「最多 N 篇」决定，0 表示不设上限。
SEED_LIMIT = int(os.getenv("LITPILOT_SEED_LIMIT", "200"))
RECENT_YEARS = int(os.getenv("LITPILOT_RECENT_YEARS", "5"))
# how much of a paper we hand to the extraction model, in characters
EXTRACT_CHAR_BUDGET = int(os.getenv("LITPILOT_EXTRACT_CHARS", "14000"))
HTTP_TIMEOUT_S = float(os.getenv("LITPILOT_HTTP_TIMEOUT", "30"))
# 找论文的交互预算覆盖排队、重试和多次 HTTP 请求，而非单次 socket 超时。
FIND_SOURCE_TIMEOUT_S = max(0.1, float(os.getenv("LITPILOT_FIND_SOURCE_TIMEOUT", "12")))
FIND_LLM_TIMEOUT_S = max(0.1, float(os.getenv("LITPILOT_FIND_LLM_TIMEOUT", "6")))
FIND_EXTRA_TIMEOUT_S = max(0.1, float(os.getenv("LITPILOT_FIND_EXTRA_TIMEOUT", "4")))
# 写综述：arXiv、多源和模型联网补漏共用同一轮并发预算。
SEARCH_TIMEOUT_S = max(0.1, float(os.getenv("LITPILOT_SEARCH_TIMEOUT", "20")))
FETCH_TIMEOUT_S = float(os.getenv("LITPILOT_FETCH_TIMEOUT", "25"))
# PDF 解析是同步的、纯 CPU 的，而且对畸形 PDF 没有上界（实测有一份 86 页的
# arXiv PDF 让 pypdf 一直转）。不给它加墙钟上限，一份坏 PDF 就能把整轮拖死，
# 而且是静默的：trace 停在上一句，用户只看到"卡住了"。
PARSE_TIMEOUT_S = float(os.getenv("LITPILOT_PARSE_TIMEOUT", "90"))
MAX_EXTRACT_RETRY = int(os.getenv("LITPILOT_MAX_EXTRACT_RETRY", "2"))
READ_CONCURRENCY = max(1, min(4, int(os.getenv("LITPILOT_READ_CONCURRENCY", "2"))))
REVIEW_TIME_BUDGET_S = max(1.0, min(225.0, float(os.getenv("LITPILOT_REVIEW_TIME_BUDGET", "225"))))
EXTRACTION_TIMEOUT_S = max(0.1, float(os.getenv("LITPILOT_EXTRACTION_TIMEOUT", "45")))
SUPPLEMENT_TIMEOUT_S = max(0.1, float(os.getenv("LITPILOT_SUPPLEMENT_TIMEOUT", "15")))
FULLTEXT_LOOKUP_TIMEOUT_S = max(0.1, float(os.getenv("LITPILOT_FULLTEXT_LOOKUP_TIMEOUT", "4")))

# Offline / no-key mode: the whole trace pipeline still runs.
# Without a key, mock is the only honest default — a run that cannot call a model
# should not pretend to be a live run.
_MOCK_ENV = os.getenv("LITPILOT_MOCK", "").strip().lower()
DEFAULT_MOCK = _MOCK_ENV in ("1", "true", "yes") if _MOCK_ENV else not DEEPSEEK_API_KEY

# 分享口令：设了就要求 ?k=<口令>（首访写 cookie）。本地演示留空；
# 开公网隧道时必须设——否则任何人拿到链接都能烧你的 API 额度。
SHARE_TOKEN = os.getenv("LITPILOT_SHARE_TOKEN", "").strip()

# 诊断包上传地址（可选）：运行失败时把 zip POST 到这个地址（multipart, 字段名 file）。
# 留空则只保存在 data/diagnostics/ 并在日志里给出路径——不假装传上去了。
DIAG_UPLOAD_URL = os.getenv("LITPILOT_DIAG_UPLOAD_URL", "").strip()

# 公网部署的额度闸。链接一旦被转发，任何人都能点"运行"，每一次真实运行都在花
# 你的 DeepSeek 额度：所以进程内按天计数，超了就 429 而不是默默烧钱。
# 演示前几天可以调大；比赛当天建议 ≥30（一天几十次足够反复彩排）。
RUN_BUDGET = int(os.getenv("LITPILOT_RUN_BUDGET", "40"))
# 免费档只有 2 vCPU，同时跑两个真实任务（每个 60s+）会互相拖慢并触发 fetch 超时。
# 并发上限：会话之间要能各跑各的，默认给 3（可用 LITPILOT_MAX_CONCURRENT 覆盖）。
# 原先默认 1，导致在 B 会话点运行时被 A 挡住，看起来像"任务互相干扰"。
MAX_CONCURRENT = int(os.getenv("LITPILOT_MAX_CONCURRENT", "3"))

# 备用模型端点（可选）。主供应商连不上/5xx/超时时，llm.chat_json 会自动再试一次这套配置，
# 失败原因会写进 trace。留空 = 没有备用（此时宁可降级到规则抽取，也不假装还在调模型）。
# 任何 OpenAI 兼容端点都行（含本地 ollama：http://127.0.0.1:11434/v1，key 填 ollama）。
DEEPSEEK_BACKUP_BASE_URL = os.getenv("DEEPSEEK_BACKUP_BASE_URL", "").strip().rstrip("/")
_RAW_BACKUP_KEY = os.getenv("DEEPSEEK_BACKUP_API_KEY", "").strip()
DEEPSEEK_BACKUP_API_KEY = _RAW_BACKUP_KEY if _RAW_BACKUP_KEY.isascii() else ""
DEEPSEEK_BACKUP_MODEL = os.getenv("DEEPSEEK_BACKUP_MODEL", DEEPSEEK_MODEL).strip() or DEEPSEEK_MODEL
BACKUP_READY = bool(DEEPSEEK_BACKUP_BASE_URL and DEEPSEEK_BACKUP_API_KEY)


def llm_ready() -> bool:
    """True when a real model call is possible (primary or backup endpoint)."""
    return bool(DEEPSEEK_API_KEY or BACKUP_READY)


# ---------------------------------------------------------------- 模型列表
# 界面上的「模型列表」＝ 本地记住的模型（填过 key 并保存过的）＋ 供应商 /models 返回的。
# 本地这份落盘在 .env 的 LITPILOT_MODELS 里，所以换个进程启动也还在，不用重新配。

_RAW_MODELS = os.getenv("LITPILOT_MODELS", "").strip()
KNOWN_MODELS: list[str] = [m.strip() for m in _RAW_MODELS.split(",") if m.strip()]


def known_models() -> list[str]:
    """已配置过的模型名。

    刻意不把"默认模型"硬塞进去：还没配 key 的时候列表就该是空的——界面上给的是
    「模型列表为空，先去 API 配置接入一个模型」，而不是一个点了也没用的假选项。
    真的配好 key（.env 里有）时，当前模型要出现在列表里。
    """
    out = [m for m in KNOWN_MODELS if m]
    if DEEPSEEK_API_KEY and DEEPSEEK_MODEL not in out:
        out.insert(0, DEEPSEEK_MODEL)
    return out


def remember_model(model: str) -> None:
    """把这次保存的模型名写进列表，下次直接在「模型列表」里选，不用重填 key。"""
    name = (model or "").strip()
    if not name or name in KNOWN_MODELS:
        return
    KNOWN_MODELS.append(name)
    try:
        write_env({"LITPILOT_MODELS": ",".join(KNOWN_MODELS)})
    except OSError:
        pass  # 只读卷：本次进程内仍然记得


# ---------------------------------------------------------------- 界面里的模型设置
# 这一段是"在网页里填 key，填完立刻能用"的那一半。另一半在 llm.py：它必须每次
# 读 config 的属性，而不是在 import 时把值抄进自己的命名空间——抄过去就再也改不
# 动了，那正是旧版本非得重启进程的原因。

def _clean_key(value: str | None) -> str:
    """占位符、空白或含非 ASCII 的 key 一律视为未配置（理由见上面 _RAW_KEY 的注释）。"""
    raw = (value or "").strip().strip('"').strip("'")
    return raw if raw.isascii() else ""


def masked_key() -> str:
    """给界面看头尾；完整 key 永远不经过 HTTP。"""
    key = DEEPSEEK_API_KEY
    if not key:
        return ""
    return key[:6] + "…" + key[-4:] if len(key) > 12 else key[:2] + "…"


# ---------------------------------------------------------------- 连接（一个 key 一组）
# 模型列表按"接入方"分组显示：一个 key/base_url 是一组（bigmodel / deepseek / …）。
# 组里存 key 本身——它和 DEEPSEEK_API_KEY 一样落在 .env（已 gitignore），这样切换
# 模型不用重新填 key，删除整组时也能把 key 一起删掉。

def label_from_base_url(url: str) -> str:
    """把 API 地址折成一个短名字：open.bigmodel.cn -> bigmodel。"""
    host = (url or "").split("//")[-1].split("/")[0].lower()
    if not host:
        return "API"
    if "bigmodel" in host:
        return "bigmodel"
    parts = [p for p in host.split(".") if p and p not in ("www",)]
    return parts[-2] if len(parts) >= 2 else parts[0]


def _load_connections() -> list[dict]:
    raw = os.getenv("LITPILOT_CONNECTIONS", "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except Exception:
        return []
    out: list[dict] = []
    for c in data if isinstance(data, list) else []:
        if not isinstance(c, dict) or not c.get("base_url"):
            continue
        # 这里只做最基本的收拾；正规化在文件末尾统一做（normalize_base_url 定义在后面）
        base = str(c["base_url"]).strip().rstrip("/")
        out.append({
            "id": base,
            "label": str(c.get("label") or label_from_base_url(base)),
            "base_url": base,
            "key": _clean_key(str(c.get("key") or "")),
            "model": str(c.get("model") or ""),
            "models": [str(m) for m in (c.get("models") or []) if m],
        })
    return out


CONNECTIONS: list[dict] = _load_connections()


def connections() -> list[dict]:
    return CONNECTIONS


def _persist_connections() -> None:
    try:
        write_env({"LITPILOT_CONNECTIONS": json.dumps(CONNECTIONS, ensure_ascii=False, separators=(",", ":"))})
    except OSError:
        pass  # 只读卷：本次进程内仍然可用


def adopt_active_connection() -> dict | None:
    """把 .env 里现有的"当前生效配置"收进连接表（升级迁移）。

    老版本只有 DEEPSEEK_API_KEY / BASE_URL / MODEL 三个键，没有连接表。升级后如果
    不先收养它，用户再配第二家 provider 时，表里空空如也，这一保存就会把老配置
    挤掉（key 也会被覆盖）。所以：第一次打开模型列表、或第一次保存之前，先收养一次。
    """
    if not DEEPSEEK_API_KEY:
        return None
    base = normalize_base_url(DEEPSEEK_BASE_URL)
    if find_connection(base):
        return None
    conn = {
        "id": base,
        "label": label_from_base_url(base),
        "base_url": base,
        "key": DEEPSEEK_API_KEY,
        "model": DEEPSEEK_MODEL,
        # 只认当前这一个模型名：LITPILOT_MODELS 里可能混着别家的名字（历史遗留），
        # 塞进这一组会把 glm 的模型挂到 deepseek 名下。
        "models": [DEEPSEEK_MODEL] if DEEPSEEK_MODEL else [],
    }
    CONNECTIONS.append(conn)
    _persist_connections()
    return conn


def find_connection(conn_id: str) -> dict | None:
    return next((c for c in CONNECTIONS if c["id"] == conn_id), None)


def upsert_connection(*, base_url: str, api_key: str, model: str) -> dict:
    """保存一次配置 = 新增或更新一组连接（同一 base_url 视为同一组）。"""
    base = normalize_base_url(base_url)
    key = _clean_key(api_key)
    conn = find_connection(base)
    if conn is None:
        conn = {"id": base, "label": label_from_base_url(base), "base_url": base,
                "key": key, "model": model, "models": []}
        CONNECTIONS.append(conn)
    if key:
        conn["key"] = key
    if model:
        conn["model"] = model
        if model not in conn["models"]:
            conn["models"].insert(0, model)
    _persist_connections()
    return conn


def remember_models(base_url: str, models: list[str]) -> None:
    """把供应商 /models 返回的那些名字记进对应连接，下次不用再问一遍。"""
    conn = find_connection(normalize_base_url(base_url))
    if conn is None:
        return
    added = False
    for m in models:
        if m and m not in conn["models"]:
            conn["models"].append(m)
            added = True
    if added:
        _persist_connections()


def delete_connection(conn_id: str) -> bool:
    """删掉一组；如果删的正是当前生效那组，api key 一起清掉（回到离线语料）。"""
    global CONNECTIONS
    conn = find_connection(conn_id)
    if conn is None:
        return False
    CONNECTIONS = [c for c in CONNECTIONS if c["id"] != conn_id]
    _persist_connections()
    if DEEPSEEK_BASE_URL == conn["base_url"] and (not conn["key"] or conn["key"] == DEEPSEEK_API_KEY):
        apply_llm_settings(api_key="")
        # 只清内存不够：.env 里还留着 DEEPSEEK_API_KEY 那一行，下次启动又把
        # 刚删掉的 key 读回来，用户会看到"删了 key 重启又连上了"。
        try:
            write_env({"DEEPSEEK_API_KEY": "", "DEEPSEEK_BASE_URL": DEEPSEEK_BASE_URL,
                       "DEEPSEEK_MODEL": DEEPSEEK_MODEL})
        except OSError:
            pass  # 只读卷：内存里已经生效，重启会退回，这是环境限制
    return True


def activate_connection(conn_id: str, model: str | None = None) -> dict | None:
    """切到某一组（可同时指定组内模型），立刻生效，不改 .env 里的主 key 行以外的内容。"""
    conn = find_connection(conn_id)
    if conn is None:
        return None
    apply_llm_settings(api_key=conn["key"], base_url=conn["base_url"],
                       model=model or conn["model"] or DEEPSEEK_MODEL)
    # 写回 .env：否则"切了模型"只活在内存里，重启就退回 .env 里的旧值——
    # 用户看到的就是"每次重启模型都被切成默认"。
    try:
        write_env({
            "DEEPSEEK_API_KEY": DEEPSEEK_API_KEY,
            "DEEPSEEK_BASE_URL": DEEPSEEK_BASE_URL,
            "DEEPSEEK_MODEL": DEEPSEEK_MODEL,
        })
    except OSError:
        pass  # 只读卷（容器镜像）：内存里已经生效，重启会退回，这是环境限制不是逻辑问题
    if model and model != conn["model"]:
        conn["model"] = model
        if model not in conn["models"]:
            conn["models"].insert(0, model)
        _persist_connections()
    return conn


def llm_settings() -> dict:
    """「模型设置」要显示的全部状态（永远不含完整 key）。"""
    return {
        "llm_ready": llm_ready(),
        "has_key": bool(DEEPSEEK_API_KEY),
        "key_hint": masked_key(),
        "base_url": DEEPSEEK_BASE_URL,
        "model": DEEPSEEK_MODEL,
        "default_mock": DEFAULT_MOCK,
        "mock_forced": bool(_MOCK_ENV),
        "env_file": ENV_PATH.name,
    }


def normalize_base_url(url: str) -> str:
    """把用户粘进来的 API 地址收敛成"base_url"，不带具体接口路径。

    大家习惯把整条 endpoint 粘进来（`.../v4/chat/completions`），而代码里还会再拼
    `/chat/completions`，拼两次就是 404。这里把常见后缀去掉，只留到版本号那一层。
    """
    u = (url or "").strip().rstrip("/")
    for suffix in ("/chat/completions", "/completions", "/chat"):
        if u.endswith(suffix):
            u = u[: -len(suffix)].rstrip("/")
            break
    return u


def apply_llm_settings(*, api_key: str | None = None, base_url: str | None = None,
                       model: str | None = None) -> None:
    """热更新模型配置：改完立刻生效，不用重启进程。

    同时写回 os.environ，这样 eval 脚本或子进程拿到的也是新值。
    """
    global DEEPSEEK_API_KEY, DEEPSEEK_BASE_URL, DEEPSEEK_MODEL, DEFAULT_MOCK
    if api_key is not None:
        DEEPSEEK_API_KEY = _clean_key(api_key)
        os.environ["DEEPSEEK_API_KEY"] = DEEPSEEK_API_KEY
    if base_url:
        DEEPSEEK_BASE_URL = normalize_base_url(base_url)
        os.environ["DEEPSEEK_BASE_URL"] = DEEPSEEK_BASE_URL
    if model:
        DEEPSEEK_MODEL = model.strip()
        os.environ["DEEPSEEK_MODEL"] = DEEPSEEK_MODEL
    # 被 LITPILOT_MOCK=1 强制离线时不因为填了 key 就偷偷联网
    if not _MOCK_ENV:
        DEFAULT_MOCK = not DEEPSEEK_API_KEY


def write_env(updates: dict[str, str], path: Path | None = None) -> Path:
    """把几个键写回 .env：其余行（含注释）原样保留，原子替换。

    为什么落盘而不只放内存：填一次就该一直有效，不然第二天开机还得再填一遍。
    容器/只读卷上写不进去时由调用方降级成"本次运行内生效"。
    """
    target = Path(path) if path else ENV_PATH
    lines = target.read_text(encoding="utf-8").splitlines() if target.exists() else []
    pending = {k: ("" if v is None else str(v)) for k, v in updates.items()}
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            out.append(line)
            continue
        key = stripped.split("=", 1)[0].strip()
        out.append(f"{key}={pending.pop(key)}" if key in pending else line)
    out.extend(f"{k}={v}" for k, v in pending.items())
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return target
# 连接表收尾：把 base_url 统一成 base 形态，并让 id 跟着它（normalize_base_url 在上面才定义）
for _conn in CONNECTIONS:
    _conn["base_url"] = normalize_base_url(_conn["base_url"])
    _conn["id"] = _conn["base_url"]
