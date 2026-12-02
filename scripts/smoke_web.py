"""End-to-end web smoke test (no browser): health -> start run -> SSE -> result.

    python scripts/smoke_web.py [port]
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / ".packages")]

import config  # noqa: E402
import httpx  # noqa: E402

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
BASE = f"http://127.0.0.1:{PORT}"


def main() -> None:
    with httpx.Client(timeout=30) as c:
        # 设了访问口令时，先带 ?k= 打一次，让 cookie 落在客户端里；
        # 后面的 EventSource 也靠这个 cookie（它发不了自定义 header）。
        if config.SHARE_TOKEN:
            c.get(f"{BASE}/", params={"k": config.SHARE_TOKEN})

        h = c.get(f"{BASE}/api/health").json()
        print("health:", h)
        assert h["ok"]

        home = c.get(f"{BASE}/")
        print("home:", home.status_code, len(home.text), "bytes")
        assert home.status_code == 200 and "LitPilot" in home.text
        assert "安装客户端" in home.text, "开场页右上角少了「安装客户端」"
        assert "/app?mode=review" in home.text, "开场页的入口没有指向正式页"
        assert "/web/app.js" not in home.text, "开场页不该挂 app.js"

        page = c.get(f"{BASE}/app")
        print("/app:", page.status_code, len(page.text), "bytes")
        assert page.status_code == 200
        # 「记忆库」已并入「本轮详情」里的指标/抽取/召回三块（见 README），
        # 原来的「研究判断」卡也改名成「本轮材料观察与待验证方向」。
        for marker in ("本轮详情", "本轮材料观察与待验证方向", "接下来聚焦哪个方向"):
            assert marker in page.text, f"app.html 少了「{marker}」区块"
        assert 'class="install"' not in page.text, "正式页不该出现「安装客户端」"
        js = c.get(f"{BASE}/web/app.js")
        css = c.get(f"{BASE}/web/style.css")
        assert js.status_code == 200 and css.status_code == 200

        r = c.post(f"{BASE}/api/runs", json={
            "topic": "面向长文档的检索增强生成中片段切分与重排序的对比研究",
            "mock": True, "inject_fault": True,
        })
        assert r.status_code == 200, r.text
        run_id = r.json()["run_id"]
        print("run:", run_id)

        seen, deadline = 0, time.time() + 60
        nodes = []
        with c.stream("GET", f"{BASE}/api/runs/{run_id}/stream") as s:
            for line in s.iter_lines():
                if not line or not line.startswith("data: "):
                    continue
                ev = json.loads(line[6:])
                seen += 1
                nodes.append(ev["node"])
                if ev["node"] == "done":
                    print("done:", ev["title"], "|", ev["decision"][:60])
                    break
                if time.time() > deadline:
                    raise SystemExit("timeout waiting for done")
        assert "critic" in nodes and "verify" in nodes, nodes
        print(f"sse events: {seen}, nodes: {nodes}")

        res = c.get(f"{BASE}/api/runs/{run_id}/result").json()
        assert res["status"] == "done"
        m = res["metrics"]
        print("metrics:", json.dumps(m, ensure_ascii=False))
        assert m["claims_total"] > 0 and m["failures"] >= 1
        assert len(res["table"]) == 5
        jd = res.get("judgement") or {}
        print("judgement source:", jd.get("source"), "| 共识", len(jd.get("consensus") or []),
              "分歧", len(jd.get("divergence") or []), "空白", len(jd.get("gaps") or []))
        assert jd.get("consensus") and jd.get("gaps"), "研究判断没生成"
        assert len(jd.get("followups") or []) == 3, "下一步方向应给 3 个"

        streams = c.get(f"{BASE}/api/runs/{run_id}/stream")
        print("replay of finished run:", streams.status_code, "events in body:", streams.text.count("data: "))
        print("history:", c.get(f"{BASE}/api/runs").json()["runs"][:2])
        print("tools:", c.get(f"{BASE}/api/tools").json()["names"])
    print("\nWEB OK")


if __name__ == "__main__":
    main()
