"""Generate evidence from one ledger. Re-read disk products before accepting them."""
import csv
import json
from collections import Counter, defaultdict

from records import compact
from alignment import MAP, NEAR, candidates, pivot, transformations
from diagnostics import process


def save_json(path, value):
    path.write_bytes((json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode())


def save_csv(path, columns, rows):
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, columns, lineterminator="\r\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: compact(v) if isinstance(v, (list, dict)) else v for k, v in row.items()})


def annotate(c):
    changes = []
    for field in ("key", "metric", "value", "unit"):
        if c[field] != c["raw_" + field]:
            changes.append(field)
    if c["decision"] == "exclude":
        changes.append("excluded")
    c["changes"] = changes
    c["needs_review"] = c["state"] == "review" or c["decision"] == "review"
    c["usable"] = c["state"] == "ok" and c["decision"] == "keep" and c["value"] is not None


def counts(cells):
    n = len(cells)
    states = Counter(c["state"] for c in cells)
    flags = Counter(f for c in cells for f in set(c["flags"] + c["key_issues"]))
    abnormal = sum(bool(set(c["flags"]) & {"hard_range", "soft_range", "qc_flag"}) for c in cells)
    return dict(n=n, abnormal=abnormal, capped=flags["qc_cap"], qc_excluded=flags["qc_exclusion"], **{k: states[k] for k in ("ok", "missing", "invalid", "review")},
                missing_rate=round(states["missing"]/n, 8) if n else None,
                nulls=sum(c["value"] is None for c in cells),
                needs_review=sum(c["needs_review"] for c in cells),
                usable=sum(c["usable"] for c in cells),
                changed=sum(bool(c["changes"]) for c in cells),
                conversions=flags["unit_conversion"], soft_range=flags["soft_range"],
                hard_range=flags["hard_range"], groups=len({c["group"] for c in cells if c["group"]}),
                group_members=sum(bool(c["group"]) for c in cells),
                excluded=sum(c["decision"] == "exclude" for c in cells), flags=dict(sorted(flags.items())))


def breakdown(cells):
    return {"input": counts(cells), "retained": counts([c for c in cells if c["decision"] != "exclude"])}


def summarize(plan, profiles, cells, groups):
    fields, metrics = defaultdict(list), defaultdict(list)
    for c in cells:
        fields[c["source"], c["column"], c["metric"]].append(c)
        metrics[c["metric"]].append(c)
    rows = []
    for (source, column, metric), subset in fields.items():
        for scope, stats in breakdown(subset).items():
            rows.append(dict(source=source, column=column, metric=metric, scope=scope, **stats))
    alerts = []
    for name, info in profiles.items():
        if info.get("issue"):
            alerts.append([name, info["issue"], info.get("detail") or info.get("missing_columns") or info.get("warnings", [])])
        if not info["rows"]:
            alerts.append([name, "no_data_rows"])
        if info["unmapped_columns"]:
            alerts.append([name, "check_unmapped_columns", info["unmapped_columns"]])
        for col, n in info["blank_counts"].items():
            if n == info["rows"] and n:
                alerts.append([name, "all_blank", col])
        for col, n in info["suspect_text_counts"].items():
            if n:
                alerts.append([name, "suspect_encoding", col, n])
        if info.get("repeated_row_ids") or info.get("blank_row_ids"):
            alerts.append([name, "check_row_id"])
    for name, subset in metrics.items():
        if all(c["value"] is None for c in subset):
            alerts.append([name, "all_null_metric"])
    total = breakdown(cells)
    if total["input"]["needs_review"]:
        alerts.append(["ledger", "pending_review", total["input"]["needs_review"]])
    summary = dict(case_id=plan["case_id"], source_rows=sum(x["rows"] for x in profiles.values()),
                   sources=profiles, cells=total, metrics={k: breakdown(v) for k, v in metrics.items()},
                   unobserved_rules=sorted(set(plan["metrics"]) - set(metrics)),
                   duplicate_groups=dict(Counter(g["relation"] for g in groups)),
                   group_count=len(groups), unresolved_groups=sum(g["review"] for g in groups),
                   alerts=alerts)
    a, b = total["input"], total["retained"]
    summary["balance"] = dict(source_rows=summary["source_rows"],
        skipped_rows=sum(x["rows"] for x in profiles.values() if not x["value_columns"]),
        input_cells=a["n"], retained=b["n"], merged=a["excluded"]-a["qc_excluded"],
        excluded_qc=a["qc_excluded"], added=0)
    return summary, rows


def markdown(summary):
    a, b = summary["cells"]["input"], summary["cells"]["retained"]
    text = ["# 清洗核对表", "", f"状态 {summary['status']}。"
            f"重复合并 {summary['balance']['merged']} 个，质控排除 {a['qc_excluded']} 个，"
            f"近似候选 {summary['fuzzy']['candidates']} 对。", "",
            f"输入 {summary['source_rows']} 行，展开为 {a['n']} 个指标单元。"
            f"排除 {a['excluded']} 个，保留 {b['n']} 个，其中 {b['usable']} 个通过规则且无待审决策。",
            f"发现 {summary['group_count']} 个重复组，涉及 {a['group_members']} 个单元，"
            f"{summary['unresolved_groups']} 组仍需裁决。", "",
            "## 保留单元的指标质量", "",
            "|指标|单元|缺失|缺失率|无效|值待审|硬限外|软限外|异常并集|盖帽|单位换算|可用|",
            "|---|" + "---:|" * 11]
    for metric, stats in summary["metrics"].items():
        t = stats["retained"]
        label = metric.replace("|", "\\|").replace("\n", " ").replace("\r", " ") or "（空名称）"
        rate = "—" if not t["n"] else f"{t['missing']/t['n']:.2%}"
        values = [label, t["n"], t["missing"], rate, t["invalid"], t["review"],
                  t["hard_range"], t["soft_range"], t["abnormal"], t["capped"], t["conversions"], t["usable"]]
        text.append("|" + "|".join(map(str, values)) + "|")
    text += ["", "缺失率以该指标该范围全部单元为分母。缺失、无效、值待审和通过互斥。"
             "限外与换算可重叠，重复按键和指标分组。空值不等于零。"
             "可用仅指通过当前清洗规则，不能据此推断总体。", "",
             f"保留集中有 {b['needs_review']} 个单元涉及值或分组待审。"
             "按 uid 在 ledger.jsonl 查看原文、原因、规则位置和去向。"
             "fields.csv 同列出处理前及保留口径，groups.csv 给出组成员和保留依据。", "",
             "## 核查提示", ""]
    text.extend("- " + compact(x) for x in summary["alerts"])
    if not summary["alerts"]:
        text.append("本轮自动检查未触发提示。仍需按工单核实规则与交付结构。")
    return "\n".join(text) + "\n"


MAIN = "uid source record line_start line_end row_id column metric value unit state decision usable needs_review group flags key_issues".split()
GROUPS = "group metric key relation members policy keeper reason review rule_source".split()
PRODUCTS = ("ledger.jsonl", "groups.csv", "clean.csv", "fields.csv", "quality.json", "quality.md",
            "near_duplicates.csv", "conversions.csv", "rules.json", "database_fields.json",
            "analysis_readiness.json", "assumption_checks.json", "chart_choices.json")


def products(plan):
    return PRODUCTS + (("wide.csv", "wide_issues.csv") if plan.get("wide") else ())


def project(c):
    out = {k: c[k] for k in MAIN}
    out.update({"key." + k: v for k, v in c["key"].items()})
    return out


def write_products(folder, plan, profiles, cells, groups):
    for name, data in process(plan, cells).items():
        save_json(folder / name, data)
    for c in cells:
        annotate(c)
    scope = plan.get("scope", "aggregate")
    rules = {k: plan.get(k, {}) for k in ("case_id", "basis", "key_rules", "metric_rule", "metrics", "fuzzy")}
    rules.update(scope=scope, sources=plan["sources"],
                 dedup={"equivalent": "review", "conflict": "review", **plan.get("dedup", {})},
                 defaults=dict(blank="missing", missing="retain_null", invalid="retain_null",
                               hard="null_and_flag", soft="retain_and_review", unknown_unit="null_and_review",
                               incomplete_key="no_merge", imputation=False))
    save_json(folder / "rules.json", rules)
    databases = {sid: info["database"] for sid, info in profiles.items() if info.get("database")}
    save_json(folder / "database_fields.json", dict(case_id=plan["case_id"], sources=databases,
              status="reported" if databases else "no_readable_database",
              lineage="ledger.jsonl: source + locator + column, map source to manifest.inputs"))
    fuzzy = {}
    save_csv(folder / "near_duplicates.csv", NEAR, candidates(plan, cells, fuzzy))
    save_csv(folder / "conversions.csv", MAP, transformations(cells))
    with (folder / "ledger.jsonl").open("w", encoding="utf-8", newline="\n") as f:
        for c in cells:
            f.write(compact(c) + "\n")
    save_csv(folder / "groups.csv", GROUPS, groups)
    keys = ["key." + k for k in plan["sources"][0]["keys"]]
    save_csv(folder / "clean.csv", MAIN + keys, (project(c) for c in cells if c["decision"] != "exclude"))
    summary, rows = summarize(plan, profiles, cells, groups)
    summary["fuzzy"] = fuzzy
    if fuzzy["truncated"]:
        summary["alerts"].append(["fuzzy", "incomplete_scan"])
    if plan.get("wide"):
        summary["wide"] = pivot(plan, cells, save_csv, folder)
        if summary["wide"]["affected_cells"]:
            summary["alerts"].append(["wide", "ambiguous_cells", summary["wide"]["affected_cells"]])
    pending = (any(x.get("status") == "partial" or x.get("repeated_row_ids") or x.get("blank_row_ids")
                   for x in profiles.values()) or
               any(a[1] == "all_null_metric" for a in summary["alerts"]) or
               summary["cells"]["retained"]["needs_review"] or fuzzy["truncated"] or
               summary.get("wide", {}).get("affected_cells") or not cells)
    summary["status"] = "partial" if pending else "complete"
    save_csv(folder / "fields.csv", ["source", "column", "metric", "scope"] + list(counts([])), rows)
    save_json(folder / "quality.json", summary)
    (folder / "quality.md").write_bytes(markdown(summary).encode())
    return summary["status"]


def reconcile(folder):
    from reconcile import check_tables
    return check_tables(folder)
