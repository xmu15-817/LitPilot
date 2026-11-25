"""探针：跑一轮真实链路，专门看第 6 步「研究判断」是不是模型写的、话是否落在表内。

    python scripts/probe_judgement.py ["研究题目"]

为什么单独有这个探针：synth 的模型路径有兜底，失败会静默降级成规则版——
如果不专门看一眼 source 字段，你会在演示前半小时才发现"其实是规则在说话"。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / ".packages")]

from executor import execute  # noqa: E402

TOPIC = sys.argv[1] if len(sys.argv) > 1 else "retrieval augmented generation chunking and reranking"


async def main() -> None:
    r = await execute("judge-probe", TOPIC, mock=False, inject_fault=False)
    j = r.judgement
    print("source:", j.source)
    for key in ("consensus", "divergence", "gaps", "followups"):
        print(f"\n[{key}]")
        for item in getattr(j, key):
            print("  -", item)
    print("\nmetrics:", json.dumps(r.metrics.model_dump(mode="json"), ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
