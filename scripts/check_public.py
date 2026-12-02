"""提交前的公开性检查：拦住"本机路径 / 私钥 / API Key / 内部工作目录"进公开仓库。

为什么需要它：这个仓库里曾经同时出现过
  ``C:\\Users\\<用户名>\\WorkBuddy\\...``（拷贝 vendored 脚本时带进来的注释）、
  ``D:\\user\\Git\\cmd\\git.exe``（本机 Git 路径）、``$env:USERPROFILE\\.ssh\\<key>``（私钥文件名），
  而作者的 .gitignore 里一条规则都没有——知道不该公开，但没变成机制。

用法：
    python scripts/check_public.py            # 检查 git 已跟踪的文件
    python scripts/check_public.py --all      # 检查工作区所有文件（含未跟踪的）
    python scripts/check_public.py --staged   # 只检查暂存区（适合当 pre-commit 钩子）

退出码：0 = 通过；1 = 发现问题（会打印 文件:行号 + 命中规则 + 建议）。

误报怎么办：在该行末尾写 ``public-check: allow``，或把路径加进 allow.txt。
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# (规则名, 正则, 建议)
RULES: list[tuple[str, str, str]] = [
    ("本机绝对路径", r"[A-Za-z]:[\\/]{1,3}Users[\\/]{1,3}[^\\\s\"']+",
     "换成相对路径或 <用户名> 占位符"),
    ("本机绝对路径", r"[A-Za-z]:[\\/]{1,3}user[\\/]{1,3}",
     "换成相对路径，或用 where git 现场探测"),
    ("用户目录变量", r"\$env:USERPROFILE|%USERPROFILE%",
     "文档里写 ~ 或 %USERPROFILE%（带反引号示例），脚本里走 os.path.expanduser"),
    ("私钥目录", r"\.ssh[\\\\/]",
     "不要在仓库里提到私钥文件名；用 ssh-agent 或部署密钥"),
    ("私钥内容", r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
     "私钥绝不能进仓库，立刻轮换"),
    ("API Key", r"\bsk-[A-Za-z0-9]{16,}",
     "Key 只放 .env（已被忽略），示例用 sk-***"),
    ("GitHub Token", r"\bghp_[A-Za-z0-9]{20,}",
     "撤销并改用环境变量"),
    ("HF Token", r"\bhf_[A-Za-z0-9]{20,}",
     "撤销并改用环境变量"),
    ("内部工作目录", r"WorkBuddy|workbuddy",
     "vendored 代码写中性来源说明，不要写个人工作目录"),
    ("个人账号硬编码", r"huggingface\.co/spaces/[a-z0-9_-]+/",
     "部署地址放进配置/文档说明，避免把个人空间当唯一源"),
]

ALLOW_MARK = "public-check: allow"

# 这些文件本身就是"检查器"，规则文本会自命中
SKIP_FILES = {
    "scripts/check_public.py",
    "tests/tests_public_check.py",
    "allow.txt",
}


def _allowed_lines() -> set[str]:
    p = ROOT / "allow.txt"
    if not p.exists():
        return set()
    out = set()
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            out.add(line)
    return out


def _tracked_files() -> list[Path]:
    res = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True)
    if res.returncode != 0:
        # 没有 .git（比如别人直接解压 zip）时退回工作区扫描，
        # 必须复用 _workspace_files 的跳过规则，否则会把 .venv 里的
        # 第三方代码也算进来，报出「私钥内容」这类假警报。
        return _workspace_files()
    return [ROOT / line.strip() for line in res.stdout.splitlines() if line.strip()]


def _staged_files() -> list[Path]:
    res = subprocess.run(["git", "diff", "--cached", "--name-only", "--diff-filter=ACM"],
                         cwd=ROOT, capture_output=True, text=True)
    return [ROOT / line.strip() for line in res.stdout.splitlines() if line.strip()]


def _workspace_files() -> list[Path]:
    skip_dirs = {".git", ".venv", "__pycache__", "node_modules", "dist", "data"}
    out: list[Path] = []
    for p in ROOT.rglob("*"):
        if not p.is_file():
            continue
        if any(part in skip_dirs for part in p.parts):
            continue
        if p.suffix.lower() in {".pdf", ".png", ".jpg", ".jpeg", ".zip", ".docx", ".gif", ".ico"}:
            continue
        out.append(p)
    return out


def _rel(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def scan(files: list[Path], root: Path | None = None) -> list[tuple[Path, int, str, str, str]]:
    """扫描给定文件；``root`` 只影响报错里显示的相对路径（测试用临时目录）。"""
    base = root or ROOT
    allowed = _allowed_lines()
    hits: list[tuple[Path, int, str, str, str]] = []
    for path in files:
        rel = _rel(path, base)
        if rel in SKIP_FILES or rel in allowed:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if ALLOW_MARK in line:
                continue
            for name, pattern, advice in RULES:
                if re.search(pattern, line):
                    hits.append((path, lineno, name, line.strip()[:110], advice))
                    break
    return hits



_SECRET_RULES = {"API Key", "GitHub Token", "HF Token", "私钥内容"}


def _redact(snippet: str, rule: str) -> str:
    """命中密钥类规则时只露前几位——否则检查器自己就成了泄露渠道。"""
    if rule not in _SECRET_RULES:
        return snippet[:110]
    m = re.search(r"[A-Za-z][A-Za-z0-9_]{5,}", snippet.split("=", 1)[-1])
    if not m:
        return "（已隐藏）"
    token = m.group(0)
    keep = 6 if len(token) > 12 else 2
    return snippet.replace(token, token[:keep] + "…（已隐藏）")


def main(argv: list[str]) -> int:
    if "--staged" in argv:
        files = _staged_files()
        scope = "暂存区"
    elif "--all" in argv:
        files = _workspace_files()
        scope = "工作区"
    else:
        files = _tracked_files()
        scope = "已跟踪文件"

    hits = scan(files)
    if not hits:
        print(f"公开性检查通过（{scope}，{len(files)} 个文件）")
        return 0

    print(f"公开性检查发现 {len(hits)} 处问题（{scope}）：\n")
    for path, lineno, name, snippet, advice in hits:
        print(f"  {_rel(path, ROOT)}:{lineno}  [{name}]")
        print(f"      {_redact(snippet, name)}")
        print(f"      → {advice}\n")
    print("确属误报：在该行末尾加 `public-check: allow`，或把该文件写进 allow.txt")
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
