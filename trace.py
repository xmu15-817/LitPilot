"""Trace: every step of every run becomes one JSONL line and one SSE event.

The trace is not logging. It is the deliverable the judges look at: it proves the
system worked instead of a recorded video. Keep the event shape stable.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from pathlib import Path

from config import RUNS_DIR
from schema import TraceEvent


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


class Trace:
    """One run's trace: append-only JSONL + live fan-out to every subscriber.

    ``emit`` fans out instead of feeding a single queue: two browser tabs on the
    same run used to steal each other's events, each one getting half the story.
    """

    QUEUE_MAX = 2000  # a stalled subscriber must not grow the process forever

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        self.path: Path = RUNS_DIR / f"{run_id}.jsonl"
        self.path.touch(exist_ok=True)
        self.seq = 0
        self.paused_s = 0.0
        self._pause_until = 0.0
        self.subscribers: list[asyncio.Queue[dict]] = []
        self.queue: asyncio.Queue[dict] = self.subscribe()  # legacy single-consumer handle
        self._fh = self.path.open("a", encoding="utf-8")

    def subscribe(self) -> asyncio.Queue[dict]:
        q: asyncio.Queue[dict] = asyncio.Queue(maxsize=self.QUEUE_MAX)
        self.subscribers.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict]) -> None:
        try:
            self.subscribers.remove(q)
        except ValueError:
            pass

    def emit(
        self,
        node: str,
        title: str,
        *,
        tool: str = "",
        status: str = "ok",
        detail: dict | None = None,
        decision: str = "",
    ) -> TraceEvent:
        self.seq += 1
        ev = TraceEvent(
            seq=self.seq,
            ts=_now(),
            run_id=self.run_id,
            node=node,
            tool=tool,
            status=status,
            title=title,
            detail=detail or {},
            decision=decision,
        )
        line = ev.model_dump_json()
        self._fh.write(line + "\n")
        self._fh.flush()
        payload = ev.model_dump()
        for q in list(self.subscribers):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                # the listener is gone or hopelessly behind; drop it, not the run
                self.unsubscribe(q)
        return ev

    async def pause(self, seconds: float = 0.0) -> None:
        """Small human-visible beat so the live replay is readable.

        Time spent here is demo pacing, not work — it is accumulated so the
        metrics can report real duration instead of the scripted one.
        """
        if seconds > 0:
            start = time.perf_counter()
            end = start + seconds
            self.paused_s += max(0.0, end - max(start, self._pause_until))
            self._pause_until = max(self._pause_until, end)
            await asyncio.sleep(seconds)

    def close(self) -> None:
        try:
            self._fh.close()
        except Exception:
            pass

    def replay(self) -> list[dict]:
        out: list[dict] = []
        if not self.path.exists():
            return out
        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        return out


def load_trace(run_id: str) -> list[dict]:
    path = RUNS_DIR / f"{run_id}.jsonl"
    if not path.exists():
        return []
    items = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    items.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return items


def list_runs() -> list[dict]:
    runs = []
    for p in sorted(RUNS_DIR.glob("*.jsonl"), key=lambda x: x.stat().st_mtime, reverse=True):
        runs.append(
            {
                "run_id": p.stem,
                "mtime": datetime.fromtimestamp(p.stat().st_mtime).astimezone().isoformat(timespec="seconds"),
                "events": sum(1 for _ in p.open("r", encoding="utf-8")),
            }
        )
    return runs[:50]
