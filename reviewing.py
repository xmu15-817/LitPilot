"""Persistent local review decisions tied to immutable extraction fingerprints."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import os
import uuid
from threading import RLock

import config
from schema import RunResult
from tools.parse_sections import parse_sections
from tools.verify_citation import verify_citation
from schema import Evidence, EvidenceLevel

_LOCK = RLock()


class ReviewError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def report(run_id):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", run_id):
        raise ReviewError("运行编号无效")
    path = config.RUNS_DIR / f"{run_id}.json"
    if not path.is_file():
        raise ReviewError("本轮尚未完成或结果不存在", 404)
    return RunResult.model_validate_json(path.read_text(encoding="utf-8"))


def targets(result):
    items = []
    titles = {p.paper_id: p.title for p in result.papers}
    def add(key, kind, pid, label, value, ev, eligible=True):
        item = {"id": key, "kind": kind, "paper_id": pid, "title": titles.get(pid, pid),
                "label": label, "value": value, "quote": ev.quote if ev else "", "page": ev.page if ev else None,
                "document_sha256": next((p.document_sha256 for p in result.papers if p.paper_id == pid), ""),
                "machine_located": bool(ev and (getattr(ev, "status", "") == "located" or
                                         getattr(ev, "level", "D") == "A" or
                                         (getattr(ev, "level", "D") == "B" and getattr(ev, "matching_version", 0) >= 2))),
                "eligible": eligible and result.paper_scopes.get(pid, {}).get("role") != "background"}
        item["fingerprint"] = hashlib.sha256(json.dumps(item, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        items.append(item)
    for claim in result.claims:
        add("claim:" + claim.claim_id, "claim", claim.paper_id, "结论解释", claim.text, claim.evidence)
    for row in result.table:
        names = ("review_scope", "taxonomy", "key_findings") if row.paper_type in {"survey", "theory"} else ("method", "dataset")
        for name in names:
            if getattr(row, name):
                add(f"field:{row.paper_id}:{name}", "field", row.paper_id, name, getattr(row, name), row.field_evidence.get(name))
        for index, metric in enumerate(row.metrics):
            add(f"metric:{row.paper_id}:{index}", "metric", row.paper_id, metric.name,
                f"{metric.name}={metric.value}；数据集={metric.dataset}；归属={metric.result_origin}", metric.evidence,
                metric.result_origin == "own_experiment" and metric.origin_status == "confirmed" and metric.origin_version == 3)
    return items


def _events(run_id):
    path = config.DATA_DIR / "reviews" / f"{run_id}.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def snapshot(run_id):
    result = report(run_id)
    history = _events(run_id)
    items = targets(result)
    for item in items:
        same = [event for event in history if event["target_id"] == item["id"] and event["fingerprint"] == item["fingerprint"]]
        item["review"] = same[-1] if same else {"status": "pending", "proposed_text": item["value"]}
    return {"run_id": run_id, "revision": len(history), "items": items, "history": history,
            "approved": sum(item["review"]["status"] == "approved" for item in items),
            "identity_note": "复核人姓名由使用者自行填写，系统未认证导师身份；人工确认与机器定位分别记录。"}


def inherit(parent_run_id, result):
    """Carry human decisions only when the immutable target fingerprint matches."""
    with _LOCK:
        parent = snapshot(parent_run_id)
        by_key = {(item["id"], item["fingerprint"]): item for item in targets(result)}
        events = []
        for item in parent["items"]:
            decision = item["review"]
            if decision.get("status") != "approved" or (item["id"], item["fingerprint"]) not in by_key:
                continue
            events.append({**decision, "seq": len(events)+1, "inherited_from": parent_run_id})
        if not events:
            return
        path = config.DATA_DIR / "reviews" / f"{result.run_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            return
        temporary = path.with_suffix(".jsonl." + uuid.uuid4().hex + ".tmp")
        temporary.write_text(''.join(json.dumps(event, ensure_ascii=False)+'\n' for event in events), encoding="utf-8")
        os.replace(temporary, path)


def save(run_id, data):
    with _LOCK:
        state = snapshot(run_id)
        if data["revision"] != state["revision"]:
            raise ReviewError("记录已被其他窗口修改，请刷新后再提交", 409)
        item = next((x for x in state["items"] if x["id"] == data["target_id"]), None)
        if not item or data["fingerprint"] != item["fingerprint"]:
            raise ReviewError("抽取内容已变化，请重新打开本轮结果复核", 409)
        previous = item["review"]
        manual = data.pop("verified_manual_evidence", None) or previous.get("manual_evidence")
        status = data["status"]
        if data["action"] == "revise":
            status = "pending"
            proposed = data["proposed_text"].strip()
            if not proposed:
                raise ReviewError("修订稿不能为空")
        else:
            proposed = previous.get("proposed_text") or item["value"]
            if not data["reviewer"].strip():
                raise ReviewError("请填写复核人姓名或标识")
            located = item["machine_located"] or bool(manual and manual.get("quote"))
            eligible = item["eligible"] or bool(item["kind"] == "metric" and manual and manual.get("origin_quote"))
            if status == "approved" and (not located or not eligible):
                raise ReviewError("该项缺少可靠定位或原创实验归属，请先核对/补齐证据，不能直接确认用于写作")
            if status == "approved" and not (data["semantic_checked"] and data["location_checked"]):
                raise ReviewError("确认前请分别核对原文位置和解释是否准确")
            if status == "approved" and item["kind"] == "metric" and not data["attribution_checked"]:
                raise ReviewError("指标还需核对作者实验归属与评测条件")
            if status == "approved" and item["kind"] == "metric" and manual and not manual.get("conditions_note", "").strip():
                raise ReviewError("使用人工补充的指标证据时，请记录评测条件或明确哪些条件仍未知")
            if status in {"needs_revision", "rejected"} and not data["note"].strip():
                raise ReviewError("请说明需要修改或驳回的原因")
        event = {**data, "status": status, "proposed_text": proposed, "seq": state["revision"] + 1,
                 "ts": datetime.now(timezone.utc).isoformat(), "machine_located": item["machine_located"],
                 "manual_evidence": manual}
        if data["action"] == "revise":
            event.update(semantic_checked=False, location_checked=False, attribution_checked=False)
        path = config.DATA_DIR / "reviews" / f"{run_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".jsonl." + uuid.uuid4().hex + ".tmp")
        content = "".join(json.dumps(old, ensure_ascii=False) + "\n" for old in state["history"])
        temporary.write_text(content + json.dumps(event, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(temporary, path)
        return snapshot(run_id)


def writing_export(run_id):
    state = snapshot(run_id)
    lines = ["# 已人工确认的写作材料", "", state["identity_note"],
             "确认仅适用于所列 PDF 版本与修订稿；不表示实验可比性或研究新颖性已经成立。", ""]
    for item in state["items"]:
        review = item["review"]
        if review["status"] != "approved":
            continue
        lines += [f"## {item['title']} — {item['label']}", "", review["proposed_text"], "",
                  f"原文（第 {item['page'] or '?'} 页）：{item['quote']}",
                  f"复核人：{review['reviewer']}；时间：{review['ts']}；PDF SHA-256：{item['document_sha256']}",
                  f"批注：{review['note']}", ""]
        manual = review.get("manual_evidence") or {}
        for name in ("quote", "origin_quote"):
            proof = manual.get(name)
            if proof:
                lines += [f"人工补充并逐字定位的原文（第 {proof['page']} 页）：{proof['quote']}"]
        if manual.get("conditions_note"):
            lines += ["评测条件与限制：" + manual["conditions_note"], ""]
    if not state["approved"]:
        lines += ["尚无已确认材料；待核验、需修改和驳回的内容未纳入。"]
    return "\n".join(lines)


async def verify_manual(run_id, data):
    """Locate human-supplied quotations in the actual versioned PDF, never trust a page supplied by a client."""
    if not (data.get("manual_quote") or data.get("manual_origin_quote")):
        return None
    result = report(run_id)
    item = next((x for x in targets(result) if x["id"] == data["target_id"]), None)
    if not item or item["fingerprint"] != data["fingerprint"]:
        raise ReviewError("抽取内容已变化，请重新打开复核", 409)
    paper = next(p for p in result.papers if p.paper_id == item["paper_id"])
    path = Path(paper.pdf_path or "").resolve()
    try:
        path.relative_to(config.PDF_DIR.resolve())
    except ValueError:
        raise ReviewError("补充证据必须使用本项目保存的本轮 PDF") from None
    if not path.is_file() or not paper.document_sha256:
        raise ReviewError("没有可核对版本的本轮 PDF，请先重新分析全文")
    expected_hash = paper.document_sha256
    try:
        parsed = await parse_sections(paper)
    except Exception:
        raise ReviewError("本轮 PDF 解析未成功，补充证据未保存") from None
    if paper.document_sha256 != expected_hash:
        raise ReviewError("PDF 内容与本轮核验版本不同，请重新分析", 409)
    found = {"conditions_note": data.get("manual_conditions_note", ""), "document_sha256": expected_hash}
    for key in ("manual_quote", "manual_origin_quote"):
        quote = data.get(key, "").strip()
        if not quote:
            continue
        if len(quote) < 8:
            raise ReviewError("补充引句过短，请逐字复制完整相关原句")
        evidence = verify_citation(Evidence(evid_id="manual", paper_id=paper.paper_id, claim_id="manual",
                                            quote=quote, level=EvidenceLevel.D), paper, parsed["pages"])
        if evidence.level != EvidenceLevel.A:
            raise ReviewError("补充引句未能在本轮 PDF 逐字定位，请直接复制原文，不能改写或拼接")
        field = "quote" if key == "manual_quote" else "origin_quote"
        found[field] = {"quote": quote, "page": evidence.page, "matched_text": evidence.matched_text}
    return found


def context_note(run_id):
    try:
        state = snapshot(run_id)
    except ReviewError:
        return "尚无人工复核记录；机器定位结果不能直接当作已确认写作材料。"
    labels = {"pending": "待确认", "approved": "人工已确认", "needs_revision": "需修改", "rejected": "已驳回"}
    lines = ["人工复核与机器定位分开。驳回/需修改的内容不能作为写作事实；待确认只作线索。确认身份由使用者自行填写。"]
    for item in state["items"]:
        review = item["review"]
        if review["status"] != "pending":
            lines.append(f"{item['id']}：{labels[review['status']]}；修订稿={review.get('proposed_text', '')}；批注={review.get('note', '')}")
    return "\n".join(lines)[:14000]
