"""LLM access (DeepSeek, OpenAI-compatible).

Only two things matter for this project:
  1. JSON mode must be reliable -> we re-ask with the parse error attached.
  2. A failure must be visible, never silently swallowed -> LLMError carries why.

配置一律通过 ``config.*`` 现取，不在 import 时抄进本模块的命名空间：网页上填的
key 要能立刻生效，靠的就是这一条（旧版本 `from config import DEEPSEEK_API_KEY`
把值冻住了，改完只能重启进程）。
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import re
import time
from contextlib import contextmanager

import httpx

import config

__all__ = [
    "LLMError",
    "chat_json",
    "llm_ready",
    "list_models",
    "model_name",
    "probe",
    "reset_usage",
    "usage",
    "usage_of",
    "usage_scope",
    "targets",
]


def llm_ready() -> bool:
    """保留这个出口：调用方（finder / rerank / verifier / synth）都写 llm.llm_ready()。"""
    return config.llm_ready()

# 官方价（USD / 1M tokens）。原来只有一张 flash 峰价表，但默认模型是
# deepseek-chat —— 成本会被算高 4 倍左右，答辩时那张"$0.0x/轮"的表就不可信了。
# 这里按模型选表，未知模型退回 flash 峰价（宁可高估，不可低报）。
#   flash：命中 $0.006 / 未命中 $0.30 / 输出 $1.20（峰价，演示时段正好落在峰时）
#   chat ：命中 $0.07  / 未命中 $0.27 / 输出 $1.10
PRICES = {
    "deepseek-flash": {"hit": 0.006, "miss": 0.30, "out": 1.20},
    "deepseek-chat": {"hit": 0.07, "miss": 0.27, "out": 1.10},
}


def _prices() -> dict:
    return PRICES.get(config.DEEPSEEK_MODEL, PRICES["deepseek-flash"])

USAGE: dict[str, int] = {
    "calls": 0,
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "cache_hit_tokens": 0,
    "cache_miss_tokens": 0,
    "backup_calls": 0,
}


class LLMError(RuntimeError):
    pass


class QuotaError(LLMError):
    """充值或更换配置前重试无效；不包含供应商响应或密钥。"""


class QuotaState:
    def __init__(self):
        self.error = None
        self.stopped = asyncio.Event()


_quota = contextvars.ContextVar("litpilot_quota", default=None)


@contextmanager
def quota_scope():
    """同轮并发工作/同批评测共享停止信号，下一轮不受旧故障影响。"""
    state = _quota.get()
    token = _quota.set(state if state is not None else QuotaState())
    try:
        yield _quota.get()
    finally:
        _quota.reset(token)


def check_quota():
    state = _quota.get()
    if state is not None and state.error is not None:
        raise state.error


def _check_quota_response(response):
    # 429 也可能是永久额度耗尽；普通限流继续使用原有重试策略。
    exhausted = response.status_code == 402
    if response.status_code in (403, 429):
        try:
            error = response.json().get("error", {})
            exhausted = isinstance(error, dict) and any(
                error.get(key) in {"insufficient_quota", "insufficient_balance", "quota_exceeded"}
                for key in ("code", "type")
            )
        except (ValueError, AttributeError, TypeError):
            pass
    if exhausted:
        exc = QuotaError(f"模型账户余额或额度不足（HTTP {response.status_code}），已停止重试；请充值或更换模型配置后重新运行")
        state = _quota.get()
        if state is not None:
            state.error = exc
            state.stopped.set()
        raise exc


# 每一处"该单独算钱"的调用开一个 scope：综述一轮、一次 chat 请求各算各的。
# 没有 scope 时仍累加到 USAGE（那是进程累计，给 /api/usage 看，不再冒充某一轮的成本）。
_sink: contextvars.ContextVar[dict | None] = contextvars.ContextVar("litpilot_usage", default=None)


@contextmanager
def usage_scope():
    bucket = {k: 0 for k in USAGE}
    token = _sink.set(bucket)
    try:
        yield bucket
    finally:
        _sink.reset(token)


def reset_usage() -> None:
    """每轮开始清零，这样 metrics 里的成本是"这一轮"的，不是进程累计。"""
    for k in USAGE:
        USAGE[k] = 0


def usage_of(bucket: dict | None = None) -> dict:
    """把一份用量账本换算成 tokens 与美元成本（价格表跟随 DEEPSEEK_MODEL）。

    ``bucket`` 传 ``usage_scope()`` 给的那本；不传就是进程累计。
    """
    data = USAGE if bucket is None else bucket
    price = _prices()
    hit = data["cache_hit_tokens"]
    miss = data["cache_miss_tokens"]
    if hit + miss == 0:  # 老接口不返回缓存明细时，全部按 miss 算（高估）
        miss = data["prompt_tokens"]
    cost = (
        hit / 1_000_000 * price["hit"]
        + miss / 1_000_000 * price["miss"]
        + data["completion_tokens"] / 1_000_000 * price["out"]
    )
    return {
        "calls": data["calls"],
        "tokens": data["prompt_tokens"] + data["completion_tokens"],
        "prompt_tokens": data["prompt_tokens"],
        "completion_tokens": data["completion_tokens"],
        "cache_hit_tokens": hit,
        "backup_calls": data["backup_calls"],
        "cost_usd": round(cost, 6),
    }


def usage() -> dict:
    """进程累计用量（"某一轮花了多少"要用 usage_scope 单独记）。"""
    return usage_of(None)


def _record_usage(body: dict) -> None:
    u = body.get("usage") or {}
    target = _sink.get() or USAGE
    target["calls"] += 1
    target["prompt_tokens"] += int(u.get("prompt_tokens") or 0)
    target["completion_tokens"] += int(u.get("completion_tokens") or 0)
    target["cache_hit_tokens"] += int(u.get("prompt_cache_hit_tokens") or 0)
    target["cache_miss_tokens"] += int(u.get("prompt_cache_miss_tokens") or 0)


def model_name() -> str:
    return config.DEEPSEEK_MODEL


def _extract_json(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        return json.loads(text[start : end + 1])
    raise LLMError(f"model did not return JSON: {text[:200]}")


def targets() -> list[dict]:
    """按优先级返回可用的模型端点：主供应商 → 备用（配了才有）。

    备用是**自动**的：主端点在重试耗尽后仍然失败（连不上、5xx、超时、限流），
    就把同一个请求原样发给备用端点再试一轮。失败过程会进 trace 的 LLM 事件，
    所以"换源了"这件事用户看得见，不是悄悄发生。
    """
    out = []
    if config.DEEPSEEK_API_KEY:
        out.append(
            {
                "name": "primary",
                "base_url": config.DEEPSEEK_BASE_URL,
                "api_key": config.DEEPSEEK_API_KEY,
                "model": config.DEEPSEEK_MODEL,
            }
        )
    if config.BACKUP_READY:
        out.append(
            {
                "name": "backup",
                "base_url": config.DEEPSEEK_BACKUP_BASE_URL,
                "api_key": config.DEEPSEEK_BACKUP_API_KEY,
                "model": config.DEEPSEEK_BACKUP_MODEL,
            }
        )
    return out


async def chat_json(
    system: str,
    user: str,
    *,
    retries: int = 2,
    temperature: float | None = None,
) -> dict:
    check_quota()
    if not config.llm_ready():
        raise LLMError("DEEPSEEK_API_KEY is not configured")

    last_err: Exception | None = None
    tried: list[str] = []

    for target in targets() or []:
        tried.append(target["name"])
        payload = {
            "model": target["model"],
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": config.LLM_TEMPERATURE if temperature is None else temperature,
            "response_format": {"type": "json_object"},
            "stream": False,
        }
        headers = {
            "Authorization": f"Bearer {target['api_key']}",
            "Content-Type": "application/json",
        }
        for attempt in range(retries + 1):
            check_quota()
            try:
                async with httpx.AsyncClient(verify=config.HTTP_SSL_CONTEXT, timeout=config.LLM_TIMEOUT_S) as client:
                    r = await client.post(
                        f"{target['base_url']}/chat/completions", json=payload, headers=headers
                    )
                _check_quota_response(r)
                if r.status_code == 429:
                    raise LLMError("rate limited (429)")
                if r.status_code >= 500:
                    raise LLMError(f"upstream {r.status_code}")
                if r.status_code != 200:
                    raise LLMError(f"http {r.status_code}: {r.text[:200]}")
                body = r.json()
                _record_usage(body)
                content = body["choices"][0]["message"]["content"]
                if target["name"] == "backup":
                    (_sink.get() or USAGE)["backup_calls"] += 1
                return _extract_json(content)
            except QuotaError:
                raise
            except Exception as exc:  # noqa: BLE001 - every failure must be retried or surfaced
                last_err = exc
                if attempt < retries:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                break  # 这个端点用尽了，换下一个

    raise LLMError(f"{' → '.join(tried) or 'no endpoint'} 都失败：{last_err}")


async def web_search(query: str, *, limit: int = 6) -> list[dict]:
    """让模型自己上网搜一轮，返回 [{title, url, snippet}]。

    不同供应商的"联网"参数长得不一样，这里按常见的三种发：
      * 智谱 / BigModel —— tools=[{"type":"web_search","web_search":{"enable":true,"search_result":true}}]
      * OpenAI 托管检索 —— tools=[{"type":"web_search_preview"}]
      * 其他兼容端点 —— 先按 {"type":"web_search"} 试
    供应商不支持时抛 LLMError（写明"不支持模型内联网检索"），由调用方降级，
    绝不假装"搜到了 0 条"。
    """
    check_quota()
    if not config.llm_ready():
        raise LLMError("还没有可用的 API Key，无法联网检索")
    target = (targets() or [None])[0]
    if target is None:
        raise LLMError("没有可用的模型端点")

    base = target["base_url"].lower()
    if "bigmodel" in base:
        tool = {"type": "web_search", "web_search": {"enable": True, "search_result": True}}
    elif "openai" in base:
        tool = {"type": "web_search_preview"}
    else:
        tool = {"type": "web_search"}

    prompt = (
        f"检索这个主题的最新网页来源：{query}\n"
        f"只要和学术论文/期刊/预印本相关的页面，最多 {limit} 条。"
    )
    payload = {
        "model": target["model"],
        "messages": [{"role": "user", "content": prompt}],
        "tools": [tool],
        "temperature": 0,
        "stream": False,
    }
    headers = {"Authorization": f"Bearer {target['api_key']}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(verify=config.HTTP_SSL_CONTEXT, timeout=config.LLM_TIMEOUT_S) as client:
            r = await client.post(
                f"{target['base_url']}/chat/completions", json=payload, headers=headers
            )
    except Exception as exc:  # noqa: BLE001
        raise LLMError(f"联网检索连不上：{type(exc).__name__}") from exc
    _check_quota_response(r)
    if r.status_code in (400, 404, 422):
        raise LLMError(
            f"这个供应商不支持模型内联网检索（HTTP {r.status_code}）；"
            "换带 web search 的模型，或把检索交给 arXiv/OpenAlex 等来源"
        )
    if r.status_code != 200:
        raise LLMError(f"联网检索失败：HTTP {r.status_code} {r.text[:160]}")

    body = r.json()
    _record_usage(body)
    msg = ((body.get("choices") or [{}])[0].get("message")) or {}
    return _web_hits(msg, limit)


def _web_hits(msg: dict, limit: int) -> list[dict]:
    """从回复里抽网页来源：OpenAI 放 annotations，智谱放 message.web_search。"""
    hits: list[dict] = []
    for ann in msg.get("annotations") or []:
        cite = (ann or {}).get("url_citation") or {}
        url, title = (cite.get("url") or "").strip(), (cite.get("title") or "").strip()
        if url:
            hits.append({"title": title or url, "url": url, "snippet": (cite.get("content") or "")[:300]})
    for w in msg.get("web_search") or []:
        url = (w.get("link") or w.get("url") or "").strip()
        if url:
            hits.append({
                "title": (w.get("title") or url).strip(),
                "url": url,
                "snippet": (w.get("content") or w.get("refer") or "")[:300],
            })
    seen, out = set(), []
    for h in hits:
        if h["url"] in seen:
            continue
        seen.add(h["url"])
        out.append(h)
    return out[:limit]


async def chat_text(system: str, messages: list[dict], *, temperature: float = 0.5,
                    max_tokens: int = 900, model: str | None = None) -> str:
    """普通对话（要文本，不要 JSON）。「在线问 AI」用的就是它。

    和 chat_json 共用同一套主/备端点与用量记账，区别只有两点：不要求 JSON、
    允许指定模型名（聊天面板里选的那个）。
    """
    check_quota()
    if not config.llm_ready():
        raise LLMError("还没有可用的 API Key")
    last_err: Exception | None = None
    for target in targets() or []:
        payload = {
            "model": (model or target["model"]),
            "messages": [{"role": "system", "content": system}, *messages],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        headers = {"Authorization": f"Bearer {target['api_key']}", "Content-Type": "application/json"}
        for attempt in range(2):
            check_quota()
            try:
                async with httpx.AsyncClient(verify=config.HTTP_SSL_CONTEXT, timeout=config.LLM_TIMEOUT_S) as client:
                    r = await client.post(
                        f"{target['base_url']}/chat/completions", json=payload, headers=headers
                    )
                _check_quota_response(r)
                if r.status_code == 429:
                    raise LLMError("rate limited (429)")
                if r.status_code >= 500:
                    raise LLMError(f"upstream {r.status_code}")
                if r.status_code != 200:
                    raise LLMError(f"http {r.status_code}: {r.text[:200]}")
                body = r.json()
                _record_usage(body)
                if target["name"] == "backup":
                    (_sink.get() or USAGE)["backup_calls"] += 1
                content = ((body.get("choices") or [{}])[0].get("message") or {}).get("content")
                if not isinstance(content, str) or not content.strip():
                    raise LLMError("模型返回了空回答")
                return content.strip()
            except QuotaError:
                raise
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                if attempt < 1:
                    await asyncio.sleep(1.2)
                    continue
                break
    raise LLMError(str(last_err) if last_err else "没有可用端点")


async def list_models(*, api_key: str | None = None, base_url: str | None = None) -> list[str]:
    """向供应商要模型清单（OpenAI 兼容的 GET /models）。

    这是「模型列表」里"供应商侧"的那一半——DeepSeek / OpenAI / OpenRouter / ollama
    都实现了这个端点，所以换个中转也不用改代码。拿不到就抛 LLMError，由调用方决定
    是显示"只有本地已配置的模型"还是把错误亮出来，而不是假装列表是空的。
    """
    key = (api_key or config.DEEPSEEK_API_KEY or "").strip()
    base = config.normalize_base_url(base_url or config.DEEPSEEK_BASE_URL)
    if not key:
        raise LLMError("还没有可用的 key")
    try:
        async with httpx.AsyncClient(verify=config.HTTP_SSL_CONTEXT, timeout=6) as client:
            r = await client.get(
                f"{base}/models",
                headers={"Authorization": f"Bearer {key}"},
            )
    except Exception as exc:  # noqa: BLE001
        raise LLMError(f"连不上 {base}：{type(exc).__name__}") from exc
    if r.status_code == 401:
        raise LLMError("key 无效（HTTP 401）")
    if r.status_code != 200:
        raise LLMError(f"HTTP {r.status_code}")
    try:
        body = r.json()
    except Exception as exc:  # noqa: BLE001
        raise LLMError("返回的不是 JSON") from exc
    ids = [str(m.get("id")) for m in (body.get("data") or []) if isinstance(m, dict) and m.get("id")]
    return ids


async def probe(*, api_key: str | None = None, base_url: str | None = None,
                model: str | None = None) -> dict:
    """用最小代价确认这组配置真的能拿到回复：「测试连接」按钮背后就是它。

    可以传**表单里还没保存的值**——用户刚粘完 key 就点测试是常态，此时进程里的配置
    还是空的；测"已保存的配置"只会得到一句"还没有可用的 key"，等于白点。

    只发 1 个 token 的 ping，不写 JSON 约束——这里要判的是"这个 key 能不能用"，
    模型会不会输出 JSON 是另一回事，混在一起会把 401 误报成格式错误。
    错误按 401/402/429 分开说，因为用户要做的事完全不同（换 key / 充钱 / 等一会）。
    """
    key = (api_key or config.DEEPSEEK_API_KEY or "").strip()
    base = config.normalize_base_url(base_url or config.DEEPSEEK_BASE_URL)
    name = (model or "").strip()
    if not key:
        raise LLMError("还没有填写 API Key")
    if not name:
        # 没指定模型：同地址就直接用当前模型；换了一家就先问它有哪些模型，取第一个来 ping。
        # 这样界面上不需要"手动填模型名"这一栏。
        if base == config.normalize_base_url(config.DEEPSEEK_BASE_URL) and config.DEEPSEEK_MODEL:
            name = config.DEEPSEEK_MODEL
        else:
            ids = await list_models(api_key=key, base_url=base)  # 401/404 等直接冒泡
            if not ids:
                raise LLMError("供应商没返回任何模型，无法自动选择；请确认这个 key 的权限")
            name = ids[0]

    payload = {
        "model": name,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
        "temperature": 0,
        "stream": False,
    }
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(verify=config.HTTP_SSL_CONTEXT, timeout=config.LLM_TIMEOUT_S) as client:
            r = await client.post(f"{base}/chat/completions", json=payload, headers=headers)
    except Exception as exc:  # noqa: BLE001
        raise LLMError(f"连不上 {base}：{type(exc).__name__}: {exc}") from exc

    if r.status_code == 401:
        raise LLMError("key 无效或已过期（HTTP 401）")
    if r.status_code == 402:
        raise LLMError("账户余额不足（HTTP 402）")
    if r.status_code == 404:
        raise LLMError(f"地址不对（HTTP 404）：{base}/chat/completions 不存在，检查是不是填到了版本号那一层")
    if r.status_code == 429:
        raise LLMError("被限流了（HTTP 429），过一会儿再试")
    if r.status_code >= 400:
        raise LLMError(f"HTTP {r.status_code}: {r.text[:200]}")
    return {
        "model": name,
        "base_url": base,
        "latency_ms": int((time.perf_counter() - started) * 1000),
    }
