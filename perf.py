"""Request-local stage timings, inherited by concurrent child tasks."""
from contextlib import contextmanager
from contextvars import ContextVar
import time

_CURRENT = ContextVar("stage_timings", default=None)


class Recorder:
    def __init__(self, callback=None):
        self.records = []
        self.callback = callback

    def record(self, stage, seconds, status, **details):
        row = {"stage": stage, "seconds": round(seconds, 4), "status": status, **details}
        self.records.append(row)
        if self.callback:
            self.callback(row)


@contextmanager
def scope(callback=None):
    recorder = Recorder(callback)
    token = _CURRENT.set(recorder)
    try:
        yield recorder
    finally:
        _CURRENT.reset(token)


def current():
    return _CURRENT.get()


async def measured(stage, call, **details):
    started = time.perf_counter()
    status = "ok"
    try:
        result = await call
        if isinstance(result, Exception) or (isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], Exception)):
            status = "error"
        if hasattr(result, "fetched_from_cache"):
            details["cached"] = result.fetched_from_cache
        if stage == "rerank" and isinstance(result, tuple) and len(result) == 3:
            details["method"] = result[1]
            if result[1] == "bm25" and "没成功" in result[2]:
                status = "fallback"
        return result
    except BaseException as exc:
        status = "cancelled" if type(exc).__name__ == "CancelledError" else "error"
        raise
    finally:
        recorder = current()
        if recorder:
            recorder.record(stage, time.perf_counter() - started, status, **details)
