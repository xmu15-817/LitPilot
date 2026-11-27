"""LitPilot runtime configuration.

Everything that a demo must be able to change without touching code lives here.
Values come from environment (.env) with safe defaults so the app always boots.
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
ENV_PATH = ROOT / ".env"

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
RECENT_YEARS = int(os.getenv("LITPILOT_RECENT_YEARS", "5"))
# how much of a paper we hand to the extraction model, in characters
EXTRACT_CHAR_BUDGET = int(os.getenv("LITPILOT_EXTRACT_CHARS", "14000"))
HTTP_TIMEOUT_S = float(os.getenv("LITPILOT_HTTP_TIMEOUT", "30"))
FETCH_TIMEOUT_S = float(os.getenv("LITPILOT_FETCH_TIMEOUT", "25"))
# PDF 解析是同步的、纯 CPU 的，而且对畸形 PDF 没有上界（实测有一份 86 页的
# arXiv PDF 让 pypdf 一直转）。不给它加墙钟上限，一份坏 PDF 就能把整轮拖死，
# 而且是静默的：trace 停在上一句，用户只看到"卡住了"。
PARSE_TIMEOUT_S = float(os.getenv("LITPILOT_PARSE_TIMEOUT", "90"))
MAX_EXTRACT_RETRY = int(os.getenv("LITPILOT_MAX_EXTRACT_RETRY", "2"))

# Offline / no-key mode: the whole trace pipeline still runs.
# Without a key, mock is the only honest default — a run that cannot call a model
# should not pretend to be a live run.
_MOCK_ENV = os.getenv("LITPILOT_MOCK", "").strip().lower()
DEFAULT_MOCK = _MOCK_ENV in ("1", "true", "yes") if _MOCK_ENV else not DEEPSEEK_API_KEY

# 分享口令：设了就要求 ?k=<口令>（首访写 cookie）。本地演示留空；
# 开公网隧道时必须设——否则任何人拿到链接都能烧你的 API 额度。
SHARE_TOKEN = os.getenv("LITPILOT_SHARE_TOKEN", "").strip()

# 公网部署的额度闸。链接一旦被转发，任何人都能点"运行"，每一次真实运行都在花
# 你的 DeepSeek 额度：所以进程内按天计数，超了就 429 而不是默默烧钱。
# 演示前几天可以调大；比赛当天建议 ≥30（一天几十次足够反复彩排）。
RUN_BUDGET = int(os.getenv("LITPILOT_RUN_BUDGET", "40"))
# 免费档只有 2 vCPU，同时跑两个真实任务（每个 60s+）会互相拖慢并触发 fetch 超时。
MAX_CONCURRENT = int(os.getenv("LITPILOT_MAX_CONCURRENT", "1"))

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
