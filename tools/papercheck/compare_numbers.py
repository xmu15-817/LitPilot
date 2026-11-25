#!/usr/bin/env python3
"""
compare_numbers.py - 单位归一后的数值一致性比对（论文值 vs 来源原文值）。

用途：paper-source-verifier Step 2 / D3（数值一致性）。
自动识别常见单位并归一到基准量纲，输出绝对差、相对差、判定与口径陷阱提示。

判定（严格区分「不一致」与「不可比」）：
  MATCH            单位与口径可比，差异在容差内
  MISMATCH         可比，差异超出容差
  NOT_COMPARABLE   量纲不同（如 % 与 百分点）、区间 vs 点值、或用户声明口径不同
  PARSE_ERROR      无法解析为数值

用法：
    python compare_numbers.py --claimed "5.2%" --source "5.2%"
    python compare_numbers.py --claimed "3.2亿元" --source "32000万元"
    python compare_numbers.py --file pairs.json --out diff.json
    python compare_numbers.py --file pairs.csv --out diff.csv --format csv
    python compare_numbers.py --claimed "5%" --source "5个百分点"   # -> NOT_COMPARABLE
    python compare_numbers.py --self-test                              # 离线自检

--file 支持的 JSON 结构：
    [{"id":"C001","claimed":"5.2%","source":"5.24%","scope_note":"同比"},
     {"id":"C002","claimed":"1.2亿元","source":"12000万元"}]
  或 {"pairs":[...]}
CSV 需含列：id, claimed, source, scope_note（可选）

依赖：仅 Python 标准库（3.8+）。
"""

import argparse
import csv
import json
import re
import sys
from pathlib import Path

if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


# 数值量纲：ratio(比例) / pp(百分点) / currency(货币) / count(计数) / physical(物理量) / plain(无量纲)
UNIT_MAP = {
    "%": ("ratio", 1.0), "％": ("ratio", 1.0), "percent": ("ratio", 1.0),
    "个百分点": ("pp", 1.0), "percentage point": ("pp", 1.0),
    "‰": ("ratio", 0.1),
    "bp": ("pp", 0.01), "bps": ("pp", 0.01), "basis points": ("pp", 0.01),
    "亿元": ("currency", 1e8), "万元": ("currency", 1e4), "元": ("currency", 1.0),
    "美元": ("currency", 1.0), "人民币": ("currency", 1.0), "¥": ("currency", 1.0),
    "billion": ("count", 1e9), "million": ("count", 1e6), "trillion": ("count", 1e12),
    "千": ("count", 1e3), "万": ("count", 1e4), "亿": ("count", 1e8), "倍": ("plain", 1.0),
    "亿人": ("count", 1e8), "万人": ("count", 1e4), "千人": ("count", 1e3),
    "人": ("count", 1.0), "人次": ("count", 1.0), "个": ("count", 1.0),
    "吨": ("physical", 1.0), "公斤": ("physical", 1.0), "kg": ("physical", 1.0),
    "km": ("physical", 1.0), "公里": ("physical", 1.0), "米": ("physical", 1.0),
    "平方米": ("physical", 1.0), "公顷": ("physical", 1.0),
}

# 量纲不兼容组合（即使数字相同也判不可比）
INCOMPATIBLE = {
    frozenset(("ratio", "pp")), frozenset(("ratio", "count")),
    frozenset(("ratio", "currency")), frozenset(("pp", "count")),
    frozenset(("pp", "currency")), frozenset(("currency", "count")),
    frozenset(("currency", "physical")), frozenset(("count", "physical")),
    frozenset(("ratio", "physical")), frozenset(("pp", "physical")),
}

_NUM = r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][+-]?\d+)?"
_RANGE_RE = re.compile(rf"^\s*({_NUM})\s*[-–~至]\s*({_NUM})\s*(.*)$")
_APPROX_RE = re.compile(r"(?:约|大约|近似|approximately|approx\.?|~|≈|ca\.)", re.I)


def parse_value(raw):
    """返回 (value, dimension, unit_label, meta)。"""
    s = str(raw).strip()
    if not s:
        return None, None, "", {"error": "空值"}
    meta = {"raw": s, "approx": bool(_APPROX_RE.search(s)), "range": None}

    m = _RANGE_RE.match(s)
    if m:
        lo, hi = float(m.group(1).replace(",", "")), float(m.group(2).replace(",", ""))
        meta["range"] = [lo, hi]
        meta["approx"] = True
        rest = m.group(3).strip()
        dim, factor, label = match_unit(rest)
        value = (lo + hi) / 2.0 * factor
        return value, dim, label or "range", meta

    # 去掉近似词、常见包裹符
    clean = _APPROX_RE.sub("", s).strip().strip("（）()[]【】\"'")
    clean = re.sub(r"^(?:达到|为|约|共计|合计|增长了?|下降了?)\s*", "", clean).strip()

    m = re.match(rf"^({_NUM})\s*(.*)$", clean)
    if not m:
        return None, None, "", {"raw": s, "error": "无法解析出数值"}
    num = float(m.group(1).replace(",", ""))
    rest = m.group(2).strip()
    dim, factor, label = match_unit(rest)
    return num * factor, dim, label, meta


def match_unit(rest):
    """按最长匹配识别单位；返回 (dimension, factor, label)。"""
    if not rest:
        return "plain", 1.0, ""
    # 去掉尾部标点/说明
    rest = rest.strip(" ,;:：，；。.）)")
    for unit in sorted(UNIT_MAP, key=len, reverse=True):
        if rest.lower().startswith(unit.lower()):
            dim, factor = UNIT_MAP[unit]
            return dim, factor, unit
    # 有未知后缀（如「年」「月」「美元现价」）→ 记录但不强行换算
    return "plain", 1.0, ""


def scope_warnings(claimed_raw, source_raw, scope_note):
    warns = []
    blob = f"{claimed_raw} {source_raw} {scope_note or ''}"
    if "%" in str(claimed_raw) and "百分点" in str(source_raw) or \
       "%" in str(source_raw) and "百分点" in str(claimed_raw):
        warns.append("百分比 vs 百分点：两者量纲不同，不可直接比较")
    for kw, msg in [
        ("同比", "确认同比口径（与上年同期比）"),
        ("环比", "确认环比口径（与上一期比）"),
        ("累计", "确认累计值 vs 当期值"),
        ("名义", "确认名义值 vs 实际值（是否扣除价格因素）"),
        ("不变价", "确认可比价/不变价口径"),
        ("初步核算", "注意初步核算数可能与最终核实数不同"),
        ("修订", "注意历史数据修订版本"),
        ("预测", "注意预测值 vs 实测值"),
        ("置信区间", "注意区间估计 vs 点估计"),
    ]:
        if kw in blob:
            warns.append(msg)
    if _APPROX_RE.search(str(claimed_raw)) or _APPROX_RE.search(str(source_raw)):
        warns.append("含近似表述（约/approximately），容差已按近似处理")
    if not warns:
        warns.append("须人工确认口径四项：指标定义、时间范围、地域范围、样本/分母")
    return warns


def compare_one(claimed, source, tolerance=0.005, scope_note="", pid="", force_not_comparable=False):
    cv, cd, cu, cm = parse_value(claimed)
    sv, sd, su, sm = parse_value(source)
    rec = {
        "id": pid, "claimed_raw": str(claimed), "source_raw": str(source),
        "claimed_normalized": cv, "source_normalized": sv,
        "claimed_dimension": cd, "source_dimension": sd,
        "claimed_unit": cu, "source_unit": su,
        "scope_note": scope_note or "", "tolerance": tolerance,
        "absolute_diff": None, "relative_diff": None,
        "verdict": None, "warnings": [], "note": "",
    }
    if cv is None or sv is None:
        rec["verdict"] = "PARSE_ERROR"
        rec["note"] = f"解析失败：claimed={cm.get('error')}, source={sm.get('error')}"
        rec["warnings"] = scope_warnings(claimed, source, scope_note)
        return rec

    dim_pair = frozenset((cd, sd))
    if force_not_comparable or (len(dim_pair) == 2 and dim_pair in INCOMPATIBLE):
        rec["verdict"] = "NOT_COMPARABLE"
        rec["note"] = f"量纲不兼容：{cd} vs {sd}；须先统一口径再比数值"
        rec["warnings"] = scope_warnings(claimed, source, scope_note)
        return rec

    if cm.get("range") or sm.get("range"):
        rec["verdict"] = "NOT_COMPARABLE"
        rec["note"] = "区间值与点值不可直接比较；须明确取区间端点还是中点"
        rec["warnings"] = scope_warnings(claimed, source, scope_note)
        return rec

    diff = abs(cv - sv)
    denom = abs(sv) if abs(sv) > 1e-12 else 1.0
    rel = diff / denom
    # 近似表述放宽 10 倍容差
    eff_tol = tolerance * (10 if (cm.get("approx") or sm.get("approx")) else 1)
    rec["absolute_diff"] = diff
    rec["relative_diff"] = rel
    rec["effective_tolerance"] = eff_tol
    rec["verdict"] = "MATCH" if rel <= eff_tol else "MISMATCH"

    # 舍入一致性：论文值精度低于来源值时，按论文精度四舍五入来源值再比
    # 例：论文 5.2%，来源 5.24% -> 属正常四舍五入，不应判 MISMATCH
    if rec["verdict"] == "MISMATCH" and cu == su and not cm.get("range") and not sm.get("range"):
        def decimals(x):
            m = re.match(r"^\s*[+-]?\d[\d,]*(?:\.(\d+))?", str(x))
            return len(m.group(1)) if (m and m.group(1)) else 0
        cp, sp = decimals(claimed), decimals(source)
        if cp < sp:
            factor = UNIT_MAP.get(cu, ("plain", 1.0))[1]
            base_s = sv / factor if factor else sv
            rounded = round(base_s, cp)
            if abs(rounded - (cv / factor if factor else cv)) < 1e-12:
                rec["verdict"] = "MATCH"
                rec["note"] = (f"来源值按论文精度（{cp} 位小数）四舍五入后与论文值一致；"
                               f"原始相对差 {rel:.4%}，属正常舍入，非数值不一致")
                rec["warnings"].append("数值为舍入关系；报告须注明来源原始精度")

    # 精确计数/样本量：0 容差
    if cd in ("count", "currency") and cd == sd and diff != 0 and float(sv).is_integer() and float(cv).is_integer():
        rec["verdict"] = "MISMATCH"
        rec["note"] = "计数/金额类数值要求完全一致，已按 0 容差判定"

    if not rec["note"]:
        rec["note"] = (f"相对差 {rel:.4%}，容差 {eff_tol:.4%}；" +
                       ("在容差内" if rec["verdict"] == "MATCH" else "超出容差"))
    rec["warnings"] = scope_warnings(claimed, source, scope_note)
    return rec


SELF_TEST = [
    ("5.2%", "5.2%", "MATCH"),
    ("5.2%", "5.24%", "MATCH"),
    ("5.2%", "6.1%", "MISMATCH"),
    ("3.2亿元", "32000万元", "MATCH"),
    ("1.2亿元", "1200万元", "MISMATCH"),
    ("5%", "5个百分点", "NOT_COMPARABLE"),
    ("1,234", "1234", "MATCH"),
    ("约3.2%", "3.24%", "MATCH"),
    ("10-20", "15", "NOT_COMPARABLE"),
    ("abc", "5.2%", "PARSE_ERROR"),
]


def load_pairs(path):
    p = Path(path)
    if p.suffix.lower() == ".csv":
        with open(p, encoding="utf-8-sig", newline="") as f:
            return [dict(r) for r in csv.DictReader(f)]
    data = json.loads(p.read_text(encoding="utf-8"))
    return data["pairs"] if isinstance(data, dict) else data


def main():
    ap = argparse.ArgumentParser(description="单位归一后的数值一致性比对（仅标准库）")
    ap.add_argument("--claimed", help="论文中的数值")
    ap.add_argument("--source", help="来源原文中的数值")
    ap.add_argument("--file", help="批量比对文件（JSON 或 CSV）")
    ap.add_argument("--out", help="输出文件路径")
    ap.add_argument("--format", choices=("json", "csv"), default="json")
    ap.add_argument("--tolerance", type=float, default=0.005, help="相对容差，默认 0.005 (0.5%%)")
    ap.add_argument("--scope-note", default="", help="口径备注（同比/累计/名义值等）")
    ap.add_argument("--id", default="", help="声明编号")
    ap.add_argument("--self-test", action="store_true", help="运行内置离线自检")
    args = ap.parse_args()

    if args.self_test:
        passed = 0
        for c, s, expect in SELF_TEST:
            r = compare_one(c, s, args.tolerance)
            ok = r["verdict"] == expect
            passed += ok
            flag = "OK " if ok else "FAIL"
            print(f"[{flag}] {c!r:>14} vs {s!r:<14} -> {r['verdict']:<15} (期望 {expect})")
        print(f"\n自检结果：{passed}/{len(SELF_TEST)} 通过")
        return 0 if passed == len(SELF_TEST) else 1

    if args.file:
        pairs = load_pairs(args.file)
        results = [compare_one(p.get("claimed"), p.get("source"), args.tolerance,
                               p.get("scope_note", ""), p.get("id", f"C{i+1:03d}"))
                   for i, p in enumerate(pairs)]
    elif args.claimed is not None and args.source is not None:
        results = [compare_one(args.claimed, args.source, args.tolerance,
                               args.scope_note, args.id)]
    else:
        print("[错误] 需提供 --claimed + --source，或 --file，或 --self-test", file=sys.stderr)
        return 2

    counts = {}
    for r in results:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    payload = {
        "tool": "compare_numbers.py", "total": len(results),
        "verdict_counts": counts,
        "warning": "数值一致不等于口径一致；报告前须人工确认指标定义、时间范围、地域范围、样本/分母",
        "results": results,
    }

    if args.format == "csv" or (args.out and args.out.lower().endswith(".csv")):
        if not args.out:
            print("[错误] CSV 需要 --out", file=sys.stderr)
            return 2
        fields = ["id", "claimed_raw", "source_raw", "claimed_normalized", "source_normalized",
                  "claimed_dimension", "source_dimension", "absolute_diff", "relative_diff",
                  "tolerance", "verdict", "note", "warnings", "scope_note"]
        with open(args.out, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            for r in results:
                row = dict(r)
                row["warnings"] = "; ".join(row.get("warnings", []))
                w.writerow({k: row.get(k, "") if row.get(k) is not None else "" for k in fields})
        print(f"已写入 {args.out}")
        print(json.dumps({"total": len(results), "verdict_counts": counts}, ensure_ascii=False, indent=2))
        return 0

    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"已写入 {args.out}")
        print(json.dumps({"total": len(results), "verdict_counts": counts}, ensure_ascii=False, indent=2))
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
