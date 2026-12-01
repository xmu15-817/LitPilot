"""Shared searches survive HTTP disconnects; snapshots replay to every subscriber."""
import asyncio
from copy import deepcopy
import time
import uuid

import config
import finder
import venues

JOBS = {}
TTL_S = 300
MAX_JOBS = 64


class SearchJob:
    def __init__(self, key, query, limit, mock):
        self.key, self.query, self.limit, self.mock = key, query, limit, mock
        self.id = uuid.uuid4().hex
        self.status = "running"
        self.error = ""
        self.result = None
        self.items, self.timings, self.sources, self.events = [], [], [], []
        self.subscribers = set()
        self.seq = 0
        self.finished = None
        self.task = asyncio.create_task(self.run())

    def snapshot(self):
        data = deepcopy(self.result) if self.result is not None else {
            "intent": "find", "query": self.query, "items": deepcopy(self.items[:self.limit]),
            "notes": [], "rerank": "pending", "timings": list(self.timings),
        }
        return {**data, "task_id": self.id, "status": self.status, "error": self.error,
                "sources_completed": list(self.sources), "cursor": self.seq}

    def publish(self):
        self.seq += 1
        event = self.snapshot()
        self.events.append(event)
        self.events = self.events[-128:]
        for queue in self.subscribers:
            if queue.full():
                queue.get_nowait()  # snapshots replace older snapshots without losing papers
            queue.put_nowait(event)

    def progress(self, event):
        if event["type"] == "timing":
            self.timings.append({k: v for k, v in event.items() if k != "type"})
        elif event["type"] == "source":
            source = event["source"]
            if source not in self.sources:
                self.sources.append(source)
            self.items = finder._dedupe([*self.items, *deepcopy(event["items"])])
            for item in self.items:
                venues.annotate(item)
        self.publish()

    async def run(self):
        try:
            self.result = await finder.find(self.query, limit=self.limit, mock=self.mock,
                                            on_event=self.progress)
            self.status = "done"
        except asyncio.CancelledError:
            self.status, self.error = "interrupted", "搜索已中断"
            raise
        except Exception as exc:
            self.status = "failed"
            self.error = finder._why(exc)
        finally:
            self.finished = time.monotonic()
            self.publish()


def start(query, limit=20, mock=False):
    query = " ".join((query or "").split())
    if not 2 <= len(query) <= 300:
        raise ValueError("查询长度须为 2–300 个字符")
    limit = max(1, min(50, limit))
    key = (asyncio.get_running_loop(), query.casefold(), limit, mock,
           config.DEEPSEEK_BASE_URL, config.DEEPSEEK_MODEL, config.llm_ready())
    now = time.monotonic()
    for job_id, job in list(JOBS.items()):
        if job.finished is not None and now - job.finished > TTL_S:
            del JOBS[job_id]
    for job in JOBS.values():
        if job.key == key and job.status in ("running", "done"):
            return job
    if len(JOBS) >= MAX_JOBS:
        completed = [j for j in JOBS.values() if j.finished is not None]
        if not completed:
            raise RuntimeError("正在搜索的任务过多，请稍后再试")
        del JOBS[min(completed, key=lambda j: j.finished).id]
    job = SearchJob(key, query, limit, mock)
    JOBS[job.id] = job
    return job


async def find(query, *, limit=20, mock=False):
    job = start(query, limit, mock)
    await asyncio.shield(job.task)  # disconnecting one caller must not cancel everyone
    if job.status != "done":
        raise finder.ToolError("find", job.error)
    return deepcopy(job.result)


async def events(job, after=0):
    queue = asyncio.Queue(maxsize=32)
    job.subscribers.add(queue)  # subscribe before replay, so no completion is lost
    seen = after
    try:
        for event in list(job.events):
            if event["cursor"] > seen:
                seen = event["cursor"]
                yield event
        if not job.events or after > job.seq:
            yield job.snapshot()
            seen = job.seq
        while job.status == "running" or seen < job.seq:
            try:
                event = await asyncio.wait_for(queue.get(), 10)
            except asyncio.TimeoutError:
                yield None
                continue
            if event["cursor"] > seen:
                seen = event["cursor"]
                yield event
    finally:
        job.subscribers.discard(queue)
