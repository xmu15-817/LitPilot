# -*- coding: utf-8 -*-
"""诊断包：运行失败时，把复现所需的材料一次性打包。

为什么需要它：现在出错只有前端一行红字和 data/runs 里的 jsonl，
用户（或队友）要复现问题得自己去翻目录、找日志、拼环境信息。
这里把"出问题那一刻的现场"收成一个 zip：

    env.json           Python/系统版本、模型与限额、Git 提交、是否配了 Key（只说有没有）
    logs/litpilot.log  服务端日志尾部（自动滚动，最多 3×5MB）
    runs/<id>.json    这一轮的结构化结果（含 metrics / failures）
    runs/<id>.jsonl   这一轮逐步 trace（可回放）
    pip-freeze.txt     依赖版本
    README.txt         这些文件是什么、怎么用、为什么不含 API Key

两个入口：失败时自动保存；页面右上角「诊断包」随时手动导出。
"""

from __future__ import annotations

import json
import logging
import platform
import shutil
import subprocess
import sys
import time
import zipfile
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

import config

LOG_DIR = config.ROOT / "logs"
LOG_FILE = LOG_DIR / "litpilot.log"
DIAG_DIR = config.DATA_DIR / "diagnostics"
KEEP = 20
_LOG_READY = False

log = logging.getLogger("litpilot")


def setup_logging(level: int = logging.INFO) -> None:
    """装一次就够；重复调用（测试里 reload）不能重复加 handler。"""
    global _LOG_READY
    if _LOG_READY:
        return
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(LOG_FILE, maxBytes=5 * 1024 * 1024,
                                  backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    log.setLevel(level)
    log.addHandler(handler)
    log.propagate = False
    _LOG_READY = True


def _tail(path: Path, lines: int = 3000) -> str:
    if not path.exists():
        return ""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            return "".join(fh.readlines()[-lines:])
    except OSError as exc:
        return f"<读取失败：{exc}>"


def _git_commit() -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=config.ROOT,
                             capture_output=True, text=True, timeout=5)
        return (out.stdout or "").strip() or "unknown"
    except Exception:
        return "unknown"


def _pip_freeze() -> str:
    try:
        out = subprocess.run([sys.executable, "-m", "pip", "freeze"], capture_output=True,
                             text=True, timeout=20)
        return out.stdout or ""
    except Exception as exc:
        return f"<pip freeze 失败：{exc}>"


def env_summary() -> dict:
    """只放"有助于复现"的字段；Key 只说配没配，绝不写值。"""
    return {
        "generatedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
        "python": sys.version.split()[0],
        "executable": sys.executable,
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cwd": str(Path.cwd()),
        "root": str(config.ROOT),
        "gitCommit": _git_commit(),
        "model": config.DEEPSEEK_MODEL,
        "baseUrl": config.DEEPSEEK_BASE_URL,
        "keyConfigured": bool(config.DEEPSEEK_API_KEY),
        "mockDefault": config.DEFAULT_MOCK,
        "papersPerRun": config.PAPER_LIMIT,
        "recentYears": config.RECENT_YEARS,
        "timeouts": {
            "llm": config.LLM_TIMEOUT_S,
            "http": config.HTTP_TIMEOUT_S,
            "fetch": config.FETCH_TIMEOUT_S,
            "parse": config.PARSE_TIMEOUT_S,
            "reviewSearch": config.SEARCH_TIMEOUT_S,
            "findSource": config.FIND_SOURCE_TIMEOUT_S,
            "findLlm": config.FIND_LLM_TIMEOUT_S,
            "findExtra": config.FIND_EXTRA_TIMEOUT_S,
        },
        "maxExtractRetry": config.MAX_EXTRACT_RETRY,
        "runBudget": config.RUN_BUDGET,
        "dataDir": str(config.DATA_DIR),
        "runsInStore": len(list(config.RUNS_DIR.glob("*.json"))),
    }


README = """LitPilot 诊断包
================

里面是什么
----------
env.json           环境快照（Python / 系统 / 模型 / 超时 / 限额 / Git 提交）
logs/litpilot.log  服务端日志尾部（滚动日志，保留最近几轮）
runs/*.json        每一轮的结构化结果：metrics、claims、failures
runs/*.jsonl       每一轮逐步 trace，可直接回放
pip-freeze.txt     当时的依赖版本

不含什么
--------
不含 .env、不含 API Key、不含 PDF 全文。Key 只记录"配没配"这一个布尔值。

怎么用
------
1. 解压后先看 runs/*.jsonl 的最后几行：失败原因通常写着 status=error 的那条。
2. 再看 logs/litpilot.log 尾部，对照时间戳能定位到具体阶段。
3. 把整个 zip 发给队友或贴到 issue 里即可复现环境。
"""


def _safe_id(run_id: str) -> str:
    """run_id 会拼进文件名，必须白名单化：否则 ../ 能写出目录。"""
    cleaned = "".join(ch for ch in (run_id or "") if ch.isalnum() or ch in "-_")
    return cleaned[:64]


def build_bundle(run_id: str | None = None) -> Path:
    """打包并返回 zip 路径；同一轮重复导出会生成新文件（不覆盖现场）。"""
    run_id = _safe_id(run_id) if run_id else None
    DIAG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    # run_id 本身带时间戳，再拼一次会变成 diag-时间-时间-runid，太难看
    out = DIAG_DIR / (f"diag-{run_id}.zip" if run_id else f"diag-{stamp}.zip")

    runs = []
    if run_id:
        for ext in ("json", "jsonl"):
            p = config.RUNS_DIR / f"{run_id}.{ext}"
            if p.exists():
                runs.append(p)
    else:
        latest = sorted(config.RUNS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:3]
        for p in latest:
            runs.append(p)
            jl = p.with_suffix(".jsonl")
            if jl.exists():
                runs.append(jl)

    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("env.json", json.dumps(env_summary(), ensure_ascii=False, indent=2))
        zf.writestr("README.txt", README)
        zf.writestr("logs/litpilot.log", _tail(LOG_FILE))
        zf.writestr("pip-freeze.txt", _pip_freeze())
        for p in runs:
            zf.write(p, f"runs/{p.name}")

    # 只留最近 KEEP 个，别让诊断包把磁盘占满
    old = sorted(DIAG_DIR.glob("diag-*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in old[KEEP:]:
        try:
            p.unlink()
        except OSError:
            pass

    log.warning("诊断包已保存：%s（%d KB）", out, out.stat().st_size // 1024)
    return out


def upload(bundle: Path) -> dict:
    """可选：POST 到 config.DIAG_UPLOAD_URL（multipart，字段名 file）。

    没配地址就返回本地路径——比赛现场没有上传服务，也不该假装传上去了。
    """
    url = (config.DIAG_UPLOAD_URL or "").strip()
    if not url:
        return {"ok": False, "uploaded": False, "bundle": str(bundle),
                "reason": "未配置 LITPILOT_DIAG_UPLOAD_URL，已保存在本地"}
    try:
        import httpx

        with httpx.Client(timeout=30) as client:
            with bundle.open("rb") as fh:
                resp = client.post(url, files={"file": (bundle.name, fh, "application/zip")})
        ok = 200 <= resp.status_code < 300
        log.warning("诊断包上传 %s：HTTP %s", "成功" if ok else "失败", resp.status_code)
        return {"ok": ok, "uploaded": ok, "bundle": str(bundle),
                "status": resp.status_code, "response": resp.text[:500]}
    except Exception as exc:  # noqa: BLE001 - 上传失败不能影响本地保存
        log.warning("诊断包上传失败：%s", exc)
        return {"ok": False, "uploaded": False, "bundle": str(bundle), "reason": str(exc)}
