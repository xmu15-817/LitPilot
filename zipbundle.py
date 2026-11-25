"""One zip of the project — for handing to a teammate or a reviewer.

    from zipbundle import build_zip
    path = build_zip()

What goes in: source, web assets, docs, scripts, README, .env.example, tests, the
legacy chain (agent/ + static/), evals/ (the numbers in the docs come from there),
and the deployment configs (Dockerfile / fly.toml / render.yaml).
What stays out: .env (contains the API key), .packages / .wheels (~150 MB of
wheels), data/cache and data/runs (PDFs and traces, reproducible), __pycache__,
and scratch/ (one-off probe scripts that are not part of the product).

The same file is served by the running app at /download/litpilot.zip. It is built
at most once per source change instead of on every request, and old builds are
pruned — otherwise dist/ grows by one zip per page refresh.
"""

from __future__ import annotations

import os
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"

# 目录白名单。agent/ 与 static/ 是旧链路（server.py:8848）的依赖，evals/ 是文档里所有
# 评测数字的出处——三者漏掉，收到包的人就打不开旧版界面、也复现不了任何指标。
INCLUDE_DIRS = ["tools", "web", "scripts", "docs", "tests", "agent", "static", "evals"]
# .bat 必须进包：收到包的人第一步是双击 start.bat，包里没有它，说明文档就等于没写。
INCLUDE_FILES = ["README.md", ".env.example", ".gitignore", "requirements.txt",
                 "start.bat", "start_legacy.bat", "check.bat", "打开配置.bat",
                 "Dockerfile", ".dockerignore", "fly.toml", "render.yaml",
                 # 旧链路在 import 时就读它（agent/tools.py:15），4.5 KB 的演示语料，
                 # 属于"代码的一部分"而不是运行时缓存。
                 "data/papers.json"]
EXCLUDE_SUFFIXES = {".pyc", ".log", ".zip", ".exe", ".whl"}
EXCLUDE_PARTS = {"__pycache__", "data", "dist", ".packages", ".wheels", ".tmppip",
                 ".git", "scratch", ".venv", ".tmp"}

CACHE_NAME = "litpilot-latest.zip"
KEEP_OLD = 2  # besides the current build


def _iter_files() -> list[Path]:
    out: list[Path] = []
    for name in INCLUDE_FILES:
        p = ROOT / name
        if p.exists():
            out.append(p)
    out.extend(sorted(ROOT.glob("*.py")))
    for d in INCLUDE_DIRS:
        base = ROOT / d
        if not base.exists():
            continue
        for p in sorted(base.rglob("*")):
            if p.is_file() and not (set(p.parts) & EXCLUDE_PARTS):
                out.append(p)
    seen: set[Path] = set()
    keep: list[Path] = []
    for p in out:
        if p in seen or p.suffix in EXCLUDE_SUFFIXES or p.name == ".env":
            continue
        seen.add(p)
        keep.append(p)
    return keep


def _is_fresh(target: Path, files: list[Path]) -> bool:
    if not target.exists():
        return False
    built = target.stat().st_mtime
    return all(p.stat().st_mtime <= built for p in files)


def _prune(keep: Path) -> None:
    others = sorted(
        (p for p in DIST.glob("litpilot-*.zip") if p != keep),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for old in others[KEEP_OLD:]:
        try:
            old.unlink()
        except OSError:
            pass


def build_zip(tag: str | None = None) -> Path:
    DIST.mkdir(parents=True, exist_ok=True)
    files = _iter_files()
    target = DIST / (f"litpilot-{tag}.zip" if tag else CACHE_NAME)
    if tag is None and _is_fresh(target, files):
        return target

    tmp = target.with_suffix(".zip.tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for p in files:
            zf.write(p, Path("LitPilot") / p.relative_to(ROOT))
    os.replace(tmp, target)
    if tag is None:
        _prune(target)
    return target
