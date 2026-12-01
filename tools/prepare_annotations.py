"""Export blinded review packets; never manufacture independent human ratings."""
import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import secrets
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import reviewing
from schema import RunResult
from evaluation import manual_summary


def prepare(results_file, data_dir, output, per_paper=2):
    report = json.loads(Path(results_file).read_text(encoding="utf-8"))
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    packets, key = [], {}
    salt = secrets.token_hex(16)
    for row in report["rows"]:
        run_id = row["full"]["run_id"]
        path = Path(data_dir) / "runs" / f"{run_id}.json"
        if not path.exists():
            continue
        full = RunResult.model_validate_json(path.read_text(encoding="utf-8"))
        variants = {"full": full}
        if full.evaluation.get("no_critic"):
            variants["no_critic"] = RunResult.model_validate(full.evaluation["no_critic"])
        completed = Path(data_dir) / "runs" / f"{run_id}-no-critic.json"
        if completed.exists():
            variants["no_critic"] = RunResult.model_validate_json(completed.read_text(encoding="utf-8"))
        single = Path(data_dir) / "runs" / f"{run_id}-single.json"
        if single.exists():
            variants["single_prompt"] = RunResult.model_validate_json(single.read_text(encoding="utf-8"))
        for variant, result in variants.items():
            groups = defaultdict(list)
            for target in reviewing.targets(result):
                groups[(target["paper_id"], target["kind"])].append(target)
            for group in groups.values():
                ordered = sorted(group, key=lambda item: hashlib.sha256(("fixed-sample-v1" + item["id"]).encode()).hexdigest())
                for target in ordered[:per_paper]:
                    code = hashlib.sha256((salt + run_id + variant + target["id"]).encode()).hexdigest()[:20]
                    paper = next(p for p in result.papers if p.paper_id == target["paper_id"])
                    packets.append({"packet_id": code, "task": result.topic, "paper_title": target["title"],
                                    "paper_url": paper.url, "pdf_path": paper.pdf_path, "pdf_sha256": paper.document_sha256,
                                    "kind": target["kind"], "extracted_value": target["value"], "quoted_text": target["quote"],
                                    "claimed_page": target["page"], "ratings": [], "adjudicated_correct": None,
                                    "instructions": "两位独立复核者分别打开原文，填写 reviewer、correct 布尔值及理由；核查引句、含义、归属，指标还需核对条件。分歧另行裁定。"})
                    key[code] = {"task_id": row["full"]["id"], "variant": variant, "target_id": target["id"]}
    packets.sort(key=lambda packet: packet["packet_id"])
    (output / "blinded-packets.json").write_text(json.dumps(packets, ensure_ascii=False, indent=2), encoding="utf-8")
    (output / "variant-key.private.json").write_text(json.dumps(key, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"packets": len(packets), "human_ratings": 0, "sampling": "固定哈希顺序，每篇每类最多两项；复核者不得读取流程对应表。"}


def summarize(packets, key):
    return manual_summary(packets, key)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--results", type=Path)
    parser.add_argument("--data", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--score", action="store_true")
    args = parser.parse_args()
    if args.score:
        packets = json.loads((args.output / "blinded-packets.json").read_text(encoding="utf-8"))
        key = json.loads((args.output / "variant-key.private.json").read_text(encoding="utf-8"))
        print(json.dumps(summarize(packets, key), ensure_ascii=False))
    else:
        if not args.results or not args.data:
            parser.error("prepare requires --results and --data")
        print(json.dumps(prepare(args.results, args.data, args.output), ensure_ascii=False))


if __name__ == "__main__":
    main()
