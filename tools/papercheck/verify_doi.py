#!/usr/bin/env python3
"""
verify_doi.py - 批量核验 DOI 是否真实存在，并比对引用元数据一致性。

用途：paper-source-verifier Step 2 / D1（存在性）的机器证据。
渠道优先级：doi.org 解析 -> Crossref -> DataCite。任一渠道的失败都要留痕。

重要区分：
  UNRESOLVED     = 权威渠道明确返回「无此 DOI」
  NETWORK_ERROR  = 网络/超时导致本次无法确定（**绝不可据此判定来源不存在**）
  --offline 输出 = 内置演示样本，标记 DEMO=true，禁止作为真实证据写入报告

用法：
    python verify_doi.py --doi 10.1038/nature12373
    python verify_doi.py --doi 10.1038/nature12373 --doi 10.9999/not.real
    python verify_doi.py --file dois.txt --out doi_evidence.json
    python verify_doi.py --claims claims.json --out doi_evidence.json
    python verify_doi.py --doi 10.1038/nature12373 --expected expected.json --out result.json
    python verify_doi.py --demo            # 离线演示，验证脚本逻辑，不联网

--expected 文件格式（JSON，按 DOI 索引）：
    {"10.xxxx/yyy": {"title": "...", "first_author": "...", "year": 2020,
                     "container": "...", "volume": "12", "page": "34-45"}}

依赖：仅 Python 标准库（3.8+）。
"""

import argparse
import csv
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# 排除 JSON/HTML 包裹符与中文标点，避免抽出 10.xxxx/yyy" 这类脏值
DOI_RE = re.compile(r"\b10\.\d{4,9}/[^\s\"'<>，。；、）)】\]}]+", re.I)
UA = "paper-source-verifier/1.0 (academic source audit; +https://example.invalid/bot)"
TODAY = date.today().isoformat()

# 离线演示样本（仅用于验证脚本逻辑，绝不可作为证据）
DEMO_DATA = {
    "10.1038/nature12373": {
        "status": "RESOLVED", "source": "DEMO_Crossref",
        "title": "A reproducible demonstration record", "first_author": "Demo A",
        "year": 2013, "container": "Nature", "volume": "501", "issue": "7466",
        "page": "123-126", "publisher": "Nature Publishing Group",
        "resolved_url": "https://doi.org/10.1038/nature12373",
        "update_to": [],
    },
    "10.9999/not.real": {
        "status": "UNRESOLVED", "source": "DEMO_Crossref",
        "title": None, "first_author": None, "year": None, "container": None,
        "volume": None, "issue": None, "page": None, "publisher": None,
        "resolved_url": None, "update_to": [],
        "note": "DEMO: 权威渠道明确返回 404（仅演示 UNRESOLVED 与 NETWORK_ERROR 的区别）",
    },
}


def normalize_doi(raw):
    d = (raw or "").strip().rstrip(".,;:)]}>》」\"'“”‘’，。；：、）】")
    d = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", d, flags=re.I)
    d = re.sub(r"^doi\s*[:：]\s*", "", d, flags=re.I)
    return d.strip()


def valid_format(doi):
    return bool(re.fullmatch(r"10\.\d{4,9}/\S+", doi or ""))


def http_json(url, timeout):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", errors="replace"))


def http_head_doi(doi, timeout):
    """doi.org 解析：用 HEAD 避免下载全文；返回落地 URL 或 None。"""
    url = "https://doi.org/" + doi
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.geturl()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def crossref_lookup(doi, timeout, mailto=None):
    url = "https://api.crossref.org/works/" + urllib.parse.quote(doi, safe="/")
    if mailto:
        url += "?mailto=" + urllib.parse.quote(mailto)
    return http_json(url, timeout)["message"]


def datacite_lookup(doi, timeout):
    url = "https://api.datacite.org/dois/" + urllib.parse.quote(doi, safe="/")
    return http_json(url, timeout)["data"]["attributes"]


def parse_crossref(msg):
    titles = msg.get("title") or []
    authors = msg.get("author") or []
    date_parts = ((msg.get("issued") or {}).get("date-parts") or [[]])[0]
    return {
        "title": titles[0] if titles else None,
        "first_author": (authors[0].get("family") or authors[0].get("name")) if authors else None,
        "year": date_parts[0] if date_parts else None,
        "container": (msg.get("container-title") or [None])[0],
        "volume": msg.get("volume"),
        "issue": msg.get("issue"),
        "page": msg.get("page"),
        "publisher": msg.get("publisher"),
        "type": msg.get("type"),
        "update_to": [u.get("DOI") for u in (msg.get("update-to") or [])],
    }


def parse_datacite(attr):
    creators = attr.get("creators") or []
    pub = attr.get("publicationYear")
    titles = attr.get("titles") or []
    return {
        "title": (titles[0].get("title") if titles else None),
        "first_author": (creators[0].get("familyName") or creators[0].get("name")) if creators else None,
        "year": int(pub) if str(pub).isdigit() else None,
        "container": attr.get("publisher"),
        "volume": None, "issue": None, "page": None,
        "publisher": attr.get("publisher"),
        "type": attr.get("types", {}).get("resourceTypeGeneral"),
        "update_to": [],
    }


def verify_one(doi, timeout, mailto, offline=False):
    doi = normalize_doi(doi)
    base = {
        "doi": doi, "checked_on": TODAY, "demo": offline,
        "status": None, "source": None, "resolved_url": None,
        "title": None, "first_author": None, "year": None,
        "container": None, "volume": None, "issue": None, "page": None,
        "publisher": None, "type": None, "update_to": [],
        "evidence": [], "anomalies": [], "note": None,
    }
    if not valid_format(doi):
        base["status"] = "INVALID_FORMAT"
        base["anomalies"].append("DOI 格式不合法")
        return base

    if offline:
        if doi in DEMO_DATA:
            base.update(DEMO_DATA[doi])
            base["evidence"].append("离线演示样本（DEMO）——禁止作为真实证据")
            base["note"] = "DEMO 输出，仅用于验证脚本逻辑"
        else:
            base["status"] = "NETWORK_ERROR"
            base["note"] = "离线演示模式未覆盖该 DOI；真实运行时请去掉 --demo"
        return base

    # 1) doi.org 解析
    head_result, head_error = "UNKNOWN", None
    try:
        resolved = http_head_doi(doi, timeout)
        if resolved:
            base["resolved_url"] = resolved
            base["evidence"].append({"channel": "doi.org", "result": "resolved", "url": resolved, "date": TODAY})
            head_result = "RESOLVED"
        else:
            head_result = "NOT_FOUND"
            base["evidence"].append({"channel": "doi.org", "result": "404", "date": TODAY})
    except Exception as e:
        head_result = "NETWORK_ERROR"
        head_error = f"{type(e).__name__}: {e}"
        base["evidence"].append({"channel": "doi.org", "result": "error", "detail": head_error, "date": TODAY})

    # 2) Crossref
    meta, used = None, None
    try:
        msg = crossref_lookup(doi, timeout, mailto)
        meta = parse_crossref(msg)
        used = "Crossref"
        base["evidence"].append({"channel": "api.crossref.org", "result": "200", "date": TODAY})
    except urllib.error.HTTPError as e:
        base["evidence"].append({"channel": "api.crossref.org", "result": f"HTTP {e.code}", "date": TODAY})
    except Exception as e:
        base["evidence"].append({"channel": "api.crossref.org", "result": "error", "detail": f"{type(e).__name__}: {e}", "date": TODAY})

    # 3) DataCite（Crossref 未命中时）
    if meta is None:
        try:
            attr = datacite_lookup(doi, timeout)
            meta = parse_datacite(attr)
            used = "DataCite"
            base["evidence"].append({"channel": "api.datacite.org", "result": "200", "date": TODAY})
        except urllib.error.HTTPError as e:
            base["evidence"].append({"channel": "api.datacite.org", "result": f"HTTP {e.code}", "date": TODAY})
        except Exception as e:
            base["evidence"].append({"channel": "api.datacite.org", "result": "error", "detail": f"{type(e).__name__}: {e}", "date": TODAY})

    if meta:
        base.update(meta)
        base["source"] = used
        base["status"] = "RESOLVED"
        if base["update_to"]:
            base["anomalies"].append("存在撤稿/勘误关联记录（update-to），须人工确认")
    elif head_result == "RESOLVED":
        base["status"] = "METADATA_ONLY"
        base["source"] = "doi.org"
        base["note"] = "DOI 可解析，但 Crossref/DataCite 均无元数据；须到落地页人工核验"
    elif head_result == "NOT_FOUND":
        base["status"] = "UNRESOLVED"
        base["source"] = "doi.org"
        base["note"] = "doi.org 明确返回 404；建议再用期刊官网/机构官网复核后方可标记 SUSPECT"
    else:
        base["status"] = "NETWORK_ERROR"
        base["note"] = "本次网络请求失败，无法确定该 DOI 是否存在；禁止据此判定来源不存在"
        if head_error:
            base["evidence"].append({"channel": "summary", "detail": head_error})

    return base


def compare_expected(record, expected):
    """把核验到的元数据与论文引用条目比对，输出异常点。"""
    anomalies = []
    if not expected:
        return anomalies
    label = {"title": "题名", "first_author": "第一作者", "year": "年份",
             "container": "期刊/载体", "volume": "卷", "issue": "期", "page": "页码"}
    for key, name in label.items():
        exp, got = expected.get(key), record.get(key)
        if exp in (None, ""):
            continue
        if got in (None, ""):
            anomalies.append(f"{name}：来源元数据缺失，无法比对")
            continue
        e, g = str(exp).strip().lower(), str(got).strip().lower()
        if key == "title":
            e_norm = re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", e)
            g_norm = re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", g)
            if e_norm != g_norm and e_norm not in g_norm and g_norm not in e_norm:
                anomalies.append(f"{name}不一致：论文『{exp}』/ 元数据『{got}』")
        elif key == "year":
            if str(exp) != str(got):
                anomalies.append(f"{name}不一致：论文 {exp} / 元数据 {got}")
        elif e != g:
            anomalies.append(f"{name}不一致：论文『{exp}』/ 元数据『{got}』")
    return anomalies


def collect_dois(args):
    dois = []
    for d in (args.doi or []):
        dois.append(d)
    if args.file:
        for line in Path(args.file).read_text(encoding="utf-8-sig", errors="replace").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                dois.append(line)
    if args.claims:
        data = json.loads(Path(args.claims).read_text(encoding="utf-8"))
        blob = json.dumps(data, ensure_ascii=False)
        dois.extend(DOI_RE.findall(blob))
    if not dois and args.demo:
        dois = list(DEMO_DATA.keys())
    if not dois:
        raise ValueError("未提供 DOI：使用 --doi / --file / --claims / --demo 之一")
    seen, out = set(), []
    for d in dois:
        nd = normalize_doi(d)
        if nd and nd not in seen:
            seen.add(nd)
            out.append(nd)
    return out


def main():
    ap = argparse.ArgumentParser(description="批量核验 DOI 与元数据一致性（仅标准库）")
    ap.add_argument("--doi", action="append", help="DOI，可重复传入")
    ap.add_argument("--file", help="每行一个 DOI 的文本文件")
    ap.add_argument("--claims", help="从 claims.json 中自动抽取 DOI")
    ap.add_argument("--expected", help="论文引用条目元数据 JSON，用于一致性比对")
    ap.add_argument("--out", help="输出 JSON 路径；不指定则输出到 stdout")
    ap.add_argument("--csv", help="额外输出 CSV 摘要到该路径")
    ap.add_argument("--timeout", type=float, default=12.0, help="单次请求超时秒数，默认 12")
    ap.add_argument("--mailto", help="Crossref polite pool 邮箱")
    ap.add_argument("--demo", action="store_true", help="离线演示模式，不联网（输出不可作为证据）")
    args = ap.parse_args()

    try:
        dois = collect_dois(args)
    except (ValueError, FileNotFoundError, json.JSONDecodeError) as e:
        print(f"[错误] {e}", file=sys.stderr)
        return 2

    expected_all = {}
    if args.expected:
        try:
            expected_all = json.loads(Path(args.expected).read_text(encoding="utf-8"))
        except Exception as e:
            print(f"[错误] --expected 读取失败: {e}", file=sys.stderr)
            return 2

    results = []
    for doi in dois:
        rec = verify_one(doi, args.timeout, args.mailto, offline=args.demo)
        rec["metadata_anomalies"] = compare_expected(rec, expected_all.get(normalize_doi(doi), {}))
        results.append(rec)

    counts = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    payload = {
        "tool": "verify_doi.py",
        "checked_on": TODAY,
        "demo_mode": args.demo,
        "warning": ("离线演示输出，禁止作为真实证据" if args.demo else
                    "NETWORK_ERROR 不等于来源不存在；UNRESOLVED 需人工用期刊/机构官网二次复核"),
        "total": len(results),
        "status_counts": counts,
        "results": results,
    }

    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"已写入 {args.out}")
        print(json.dumps({"total": payload["total"], "status_counts": counts,
                          "demo_mode": args.demo}, ensure_ascii=False, indent=2))
    else:
        print(text)

    if args.csv:
        fields = ["doi", "status", "source", "title", "first_author", "year",
                  "container", "volume", "page", "resolved_url", "anomalies", "metadata_anomalies", "note"]
        with open(args.csv, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            for r in results:
                row = dict(r)
                for k in ("anomalies", "metadata_anomalies"):
                    row[k] = "; ".join(row.get(k, []))
                w.writerow({k: row.get(k, "") or "" for k in fields})
        print(f"CSV 已写入 {args.csv}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
