"""人机协同的闸门：在某一步停下来，等用户点「继续」或改一句话再继续。

为什么要有超时：演示现场没人点按钮，程序不能陪着一起卡死。到点就按原计划
继续，并在 trace 里写清"没等到确认"——比起悄悄按默认值走，用户至少能看见
这一步他们本来可以干预。
"""

from __future__ import annotations

import asyncio
from typing import Any

# 90 秒足够一个人读完三条检索词并改一处；再长就变成"演示卡住了"。
TIMEOUT_S = 30.0

_GATES: dict[str, dict[str, Any]] = {}


def has_pending(run_id: str) -> bool:
    gate = _GATES.get(run_id)
    return bool(gate) and not gate["event"].is_set()


async def wait(run_id: str, payload: dict, timeout_s: float | None = TIMEOUT_S) -> dict | None:
    """挂起当前运行，返回用户的答复；超时返回 None（调用方按默认值继续）。"""
    gate: dict[str, Any] = {
        "event": asyncio.Event(),
        "payload": payload,
        "answer": None,
    }
    _GATES[run_id] = gate
    try:
        await asyncio.wait_for(gate["event"].wait(), timeout=timeout_s)
        return gate["answer"]
    except asyncio.TimeoutError:
        return None
    finally:
        _GATES.pop(run_id, None)


def answer(run_id: str, payload: dict) -> bool:
    """把用户的答复交给等待中的运行。没有等待中的闸门时返回 False。"""
    gate = _GATES.get(run_id)
    if gate is None or gate["event"].is_set():
        return False
    gate["answer"] = payload
    gate["event"].set()
    return True


def cancel(run_id: str) -> None:
    """运行被取消时把闸门收掉，别让协程永远挂着。"""
    gate = _GATES.pop(run_id, None)
    if gate is not None:
        gate["event"].set()
