"""The client package — one zip with everything LitPilot needs in order to run.

    from zipbundle import build_zip
    path = build_zip()

Served by the running app at ``/download/litpilot.zip``, which is the「安装客户端」
button on the start screen. The rule is single: *项目要靠它才能起来，它才在包里。*

What goes in:
    * every module the app imports — root ``*.py``
    * ``tools/``   the six tools; ``tools/papercheck`` is imported by verifier.py
    * ``web/``     the UI that app.py serves
    * ``scripts/`` launcher + diagnostics (``run_dev.py`` is what start.bat runs)
    * ``tests/``   README tells people to run them, so they have to be in the box
    * the files a user double-clicks: start.bat / check.bat / 打开配置.bat
    * requirements.txt / .env.example / README.md
    * deployment configs: Dockerfile / .dockerignore / fly.toml / render.yaml

What stays out:
    * ``docs/`` ``evals/`` — paperwork and evidence, not runtime
    * release tooling — publish_github / hf_space_export / push_* / probe_judgement
    * eval runners (``tools/run_eval.py`` ``tools/run_find_eval.py``) — they need
      ``evals/``, which is not shipped
    * ``.env`` (holds the API key), ``.packages`` / ``.wheels`` (~150 MB of wheels),
      ``data/cache`` and ``data/runs`` (PDFs and traces, reproducible), ``dist/``,
      ``__pycache__``, ``scratch/``

Runtime directories are whitelisted *whole* on purpose: a new module under tools/ or
web/ must never be silently dropped from the package. Everything that is not runtime
is excluded *whole* as well, so docs cannot leak in by accident.

The same file is built at most once per source change instead of on every request,
swapped in atomically, and old builds are pruned — otherwise dist/ grows by one zip
per page refresh.
"""

from __future__ import annotations

import os
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"

# 只要"跑起来要用"的目录。docs/ 是文档、evals/ 是评测数据——它们不参与运行；
# tests/ 参与：README 让人收到包后跑一遍自测，包里没有就自相矛盾。
INCLUDE_DIRS = ["tools", "web", "scripts", "tests"]
INCLUDE_FILES = [
    "README.md", ".env.example", ".gitignore", "requirements.txt",
    # .bat 必须进包：收到包的人第一步是双击 start.bat，包里没有它，说明文档就等于没写。
    "start.bat", "check.bat", "打开配置.bat",
    "Dockerfile", ".dockerignore", "fly.toml", "render.yaml",
]
# 按相对路径排除：发布脚本、以及必须配合 evals/ 才能跑的评测脚本。
EXCLUDE_FILES = {
    "tools/run_eval.py", "tools/run_find_eval.py",
    "tools/prepare_annotations.py", "tools/run_evidence_eval.py",
    "tools/finalize_eval.py",
    "scripts/publish_github.py", "scripts/hf_space_export.py",
    "scripts/push_github.cmd", "scripts/push_space.cmd", "scripts/push_space.ps1",
    "scripts/probe_judgement.py",
}
EXCLUDE_SUFFIXES = {".pyc", ".log", ".zip", ".exe", ".whl"}
EXCLUDE_PARTS = {"__pycache__", "data", "dist", ".packages", ".wheels", ".tmppip",
                 ".git", "scratch", ".venv", ".tmp"}

CACHE_NAME = "litpilot-latest.zip"
KEEP_OLD = 2  # besides the current build


def _rel(p: Path) -> str:
    return str(p.relative_to(ROOT)).replace("\\", "/")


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
        if _rel(p) in EXCLUDE_FILES:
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
