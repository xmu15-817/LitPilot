"""LitPilot 本地服务。

三件事：
1. 浏览器打开 http://127.0.0.1:8848 就能用；
2. /api/run 用 SSE 把 Agent 每一步推给前端；
3. 中途的"方向选择"通过 /api/choice 回传——这是人机协同的关键：
   Agent 跑到检查点会停下来等，用户点完才继续。
"""

import asyncio
import json
import uuid
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from agent.core import LitPilot

BASE = Path(__file__).resolve().parent
app = FastAPI(title="LitPilot")
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")

# 每个运行一个队列：Agent 在检查点等它，前端通过 /api/choice 放进去
RUN_CHOICES: dict[str, asyncio.Queue] = {}
# 运行结束后保留上下文，供追问使用（最多留 20 个）
RUN_STATES: dict[str, LitPilot] = {}
MAX_STATES = 20
CHOICE_TIMEOUT = 180  # 秒；无人点选时自动选第一个，演示不会卡死


@app.get("/")
def index():
    return FileResponse(BASE / "static" / "index.html")


@app.get("/api/health")
def health():
    return {"ok": True, "features": ["choice", "ask", "insight", "access"], "version": "0.4"}


@app.post("/api/choice")
async def choose(request: Request):
    payload = await request.json()
    run_id = payload.get("run_id")
    queue = RUN_CHOICES.get(run_id)
    if queue is None:
        return JSONResponse({"ok": False, "error": "运行不存在或已结束"}, status_code=404)
    queue.put_nowait(str(payload.get("choice") or ""))
    return {"ok": True}


@app.post("/api/ask")
async def ask(request: Request):
    payload = await request.json()
    run_id = payload.get("run_id")
    question = str(payload.get("question") or "").strip()
    pilot = RUN_STATES.get(run_id)
    if pilot is None:
        return JSONResponse({"ok": False, "error": "这次运行已过期，请重新跑一次"}, status_code=404)
    if not question:
        return JSONResponse({"ok": False, "error": "问题为空"}, status_code=400)
    answer = await asyncio.to_thread(pilot.answer, question)
    return {"ok": True, "answer": answer}


@app.get("/api/run")
async def run(topic: str = "retrieval augmented generation", limit: int = 5):
    limit = max(1, min(20, limit))
    run_id = uuid.uuid4().hex[:12]
    queue: asyncio.Queue = asyncio.Queue()
    RUN_CHOICES[run_id] = queue

    async def chooser(options: list[str]) -> str:
        try:
            return await asyncio.wait_for(queue.get(), timeout=CHOICE_TIMEOUT)
        except asyncio.TimeoutError:
            return options[0]  # 超时自动选第一个

    async def stream():
        pilot = LitPilot()
        try:
            yield "data: " + json.dumps({"type": "run", "id": run_id}, ensure_ascii=False) + "\n\n"
            async for event in pilot.run(topic, choose=chooser, limit=limit):
                yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
            # 跑完后保留上下文，供 /api/ask 追问
            RUN_STATES[run_id] = pilot
            while len(RUN_STATES) > MAX_STATES:
                RUN_STATES.pop(next(iter(RUN_STATES)))
        except Exception as exc:
            yield "data: " + json.dumps({"type": "error", "message": str(exc)}, ensure_ascii=False) + "\n\n"
        finally:
            RUN_CHOICES.pop(run_id, None)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )