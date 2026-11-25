"""把 dist/hf-space 的内容发布到一个 GitHub 仓库（用 Git Data API，一次提交传完）。

为什么不用 git push：这台机器的沙箱里 `git push` 走 https 会挂在
`schannel: AcquireCredentialsHandle failed: SEC_E_NO_CREDENTIALS`（命名管道被禁），
但普通的 HTTPS API 调用是通的，所以走 REST。

用法：
    $env:GH_TOKEN = "github_pat_xxx"
    python scripts\\publish_github.py [repo_name]

做的事：查 /user 拿到用户名 → 建 public 仓库（已存在就复用）→ 逐个文件建 blob
→ 一次建 tree → 建 commit（空仓库用 parents=[]）→ 把 main 指过去 → 验证。
"""

from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "dist" / "hf-space"
API = "https://api.github.com"

# 这两个是本地推送助手（含本机路径），不往公开仓库里放。
SKIP = {"push.ps1", "push.cmd", "push_github.cmd", ".gitignore"}
SKIP_DIRS = {".git", "__pycache__", "data", "dist"}


def die(msg: str, detail: str = "") -> None:
    print(f"[FAIL] {msg}")
    if detail:
        print(detail[:600])
    raise SystemExit(1)


def main() -> int:
    token = os.getenv("GH_TOKEN", "").strip()
    if not token:
        die("没设置 GH_TOKEN 环境变量")
    if not SRC.is_dir():
        die(f"找不到 {SRC}，先跑 python scripts\\hf_space_export.py")

    h = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
         "X-GitHub-Api-Version": "2022-11-28"}
    c = httpx.Client(timeout=40, headers=h, follow_redirects=True)

    me = c.get(f"{API}/user")
    if me.status_code != 200:
        die(f"token 无效或权限不足（/user -> {me.status_code}）", me.text)
    owner = me.json()["login"]
    print(f"[ok] token 属于 {owner}")

    name = (sys.argv[1] if len(sys.argv) > 1 else "litpilot").strip()
    repo = f"{owner}/{name}"

    got = c.get(f"{API}/repos/{repo}")
    if got.status_code == 200:
        print(f"[ok] 仓库已存在：{repo}")
    else:
        made = c.post(f"{API}/user/repos", json={
            "name": name, "private": False, "auto_init": False,
            "description": "LitPilot — 面向本科生的文献综述智能体（每条结论都能回原文核对）",
        })
        if made.status_code not in (200, 201):
            die(f"建仓库失败（{made.status_code}）",
                made.text + "\n\n细粒度 token 可能没有建仓库的权限："
                "去 token 设置里把 Repository access 改成 All repositories，"
                "并给 Administration 读写；或者你手动在网页上建一个空仓库再跑本脚本。")
        print(f"[ok] 仓库已创建：{repo}")

    files = []
    for p in sorted(SRC.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(SRC).as_posix()
        if rel in SKIP or (set(p.relative_to(SRC).parts) & SKIP_DIRS):
            continue
        files.append((rel, p))
    if not files:
        die("没有可上传的文件")
    print(f"[..] 待上传 {len(files)} 个文件")

    tree = []
    bootstrapped = False
    for i, (rel, p) in enumerate(files, 1):
        raw = p.read_bytes()
        try:
            text = raw.decode("utf-8")
            payload = {"content": text, "encoding": "utf-8"}
        except UnicodeDecodeError:  # 二进制就走 base64
            payload = {"content": base64.b64encode(raw).decode(), "encoding": "base64"}
        r = c.post(f"{API}/repos/{repo}/git/blobs", json=payload)
        if r.status_code == 409 and not bootstrapped:
            # 空仓库（一个 commit 都没有）时 Git Data API 一律 409 "Git Repository is empty"。
            # 先用 Contents API 落一个文件，把仓库从"空"变成"有一个 commit"，再回来走批量。
            print("[..] 空仓库，先用 Contents API 打第一个 commit")
            b = c.put(f"{API}/repos/{repo}/contents/README.md", json={
                "message": "initial commit", "content": base64.b64encode(raw).decode(),
            })
            if b.status_code not in (200, 201):
                die(f"初始化 commit 失败（{b.status_code}）", b.text)
            bootstrapped = True
            r = c.post(f"{API}/repos/{repo}/git/blobs", json=payload)
        if r.status_code not in (200, 201):
            die(f"上传 {rel} 失败（{r.status_code}）", r.text)
        tree.append({"path": rel, "mode": "100644", "type": "blob", "sha": r.json()["sha"]})
        if i % 10 == 0 or i == len(files):
            print(f"     {i}/{len(files)}")

    head = c.get(f"{API}/repos/{repo}/git/ref/heads/main")
    parents = [] if head.status_code != 200 else [head.json()["object"]["sha"]]

    tr = c.post(f"{API}/repos/{repo}/git/trees", json={"tree": tree})
    if tr.status_code not in (200, 201):
        die(f"建 tree 失败（{tr.status_code}）", tr.text)
    cm = c.post(f"{API}/repos/{repo}/git/commits", json={
        "message": "LitPilot: deploy snapshot",
        "tree": tr.json()["sha"],
        "parents": parents,
    })
    if cm.status_code not in (200, 201):
        die(f"建 commit 失败（{cm.status_code}）", cm.text)
    sha = cm.json()["sha"]

    if parents:
        ref = c.patch(f"{API}/repos/{repo}/git/refs/heads/main", json={"sha": sha, "force": True})
    else:
        ref = c.post(f"{API}/repos/{repo}/git/refs", json={"ref": "refs/heads/main", "sha": sha})
    if ref.status_code not in (200, 201):
        die(f"更新 main 失败（{ref.status_code}）", ref.text)

    verify = c.get(f"{API}/repos/{repo}/contents/render.yaml")
    print(f"[ok] main -> {sha[:10]}，render.yaml 可见：{verify.status_code == 200}")
    print(f"\n仓库地址：https://github.com/{repo}")
    print(f"Render 用这个：https://github.com/{repo}.git")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
