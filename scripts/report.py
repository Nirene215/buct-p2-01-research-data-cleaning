"""Generate evidence from one ledger. Re-read disk products before accepting them."""
import csv
import json
from collections import Counter, defaultdict

from records import compact, require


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
    return dict(n=n, **{k: states[k] for k in ("ok", "missing", "invalid", "review")},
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
        if not info["rows"]:
            alerts.append([name, "no_data_rows"])
        if info["unmapped_columns"]:
            alerts.append([name, "check_unmapped_columns", info["unmapped_columns"]])
        for col, n in info["blank_counts"].items():
            if n == info["rows"] and n:
                alerts.append([name, "all_blank", col])
        for col, n in info["suspect_text_counts"].items():
            if n:
                alerts.append([name, "replacement_character", col, n])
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
    return summary, rows


def markdown(summary):
    a, b = summary["cells"]["input"], summary["cells"]["retained"]
    text = ["# 清洗核对表", "",
            f"输入 {summary['source_rows']} 行，展开为 {a['n']} 个指标单元。"
            f"排除 {a['excluded']} 个，保留 {b['n']} 个，其中 {b['usable']} 个通过规则且无待审决策。",
            f"发现 {summary['group_count']} 个重复组，涉及 {a['group_members']} 个单元，"
            f"{summary['unresolved_groups']} 组仍需裁决。", "",
            "## 保留单元的指标质量", "",
            "|指标|单元|缺失|缺失率|无效|值待审|硬限外|软限外|单位换算|可用|",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for metric, stats in summary["metrics"].items():
        t = stats["retained"]
        label = metric.replace("|", "\\|").replace("\n", " ").replace("\r", " ") or "（空名称）"
        rate = "—" if not t["n"] else f"{t['missing']/t['n']:.2%}"
        values = [label, t["n"], t["missing"], rate, t["invalid"], t["review"],
                  t["hard_range"], t["soft_range"], t["conversions"], t["usable"]]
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
PRODUCTS = ("ledger.jsonl", "groups.csv", "clean.csv", "fields.csv", "quality.json", "quality.md")


def project(c):
    out = {k: c[k] for k in MAIN}
    out.update({"key." + k: v for k, v in c["key"].items()})
    return out


def write_products(folder, plan, profiles, cells, groups):
    for c in cells:
        annotate(c)
    with (folder / "ledger.jsonl").open("w", encoding="utf-8", newline="\n") as f:
        for c in cells:
            f.write(compact(c) + "\n")
    save_csv(folder / "groups.csv", GROUPS, groups)
    keys = ["key." + k for k in plan["sources"][0]["keys"]]
    save_csv(folder / "clean.csv", MAIN + keys, (project(c) for c in cells if c["decision"] != "exclude"))
    summary, rows = summarize(plan, profiles, cells, groups)
    save_csv(folder / "fields.csv", ["source", "column", "metric", "scope"] + list(counts([])), rows)
    save_json(folder / "quality.json", summary)
    (folder / "quality.md").write_bytes(markdown(summary).encode())
    return reconcile(folder)


def reconcile(folder):
    def read_csv(name):
        with (folder / name).open(encoding="utf-8", newline="") as f:
            return list(csv.DictReader(f, strict=True))

    q = json.loads((folder / "quality.json").read_bytes())
    with (folder / "ledger.jsonl").open(encoding="utf-8") as stream:
        ledger = [json.loads(line) for line in stream]
    seen = {c["uid"]: c for c in ledger}
    expected = sum(s["rows"] * len(s["value_columns"]) for s in q["sources"].values())
    require(len(seen) == len(ledger) == expected, "ledger coverage mismatch")
    groups = read_csv("groups.csv")
    members = set()
    for g in groups:
        uids = json.loads(g["members"])
        require(len(uids) > 1 and not members.intersection(uids) and len(set(uids)) == len(uids),
                "overlapping or singleton groups")
        members.update(uids)
        chosen = g["keeper"]
        require(not chosen or chosen in uids, "unknown keeper")
        for uid in uids:
            c = seen[uid]
            require(c["group"] == g["group"] and c["keeper"] == chosen and
                    (c["decision"] == "exclude") == bool(chosen and chosen != uid), "group mismatch")
    require(len(groups) == q["group_count"] and members == {c["uid"] for c in ledger if c["group"]},
            "group coverage mismatch")
    require(len({g["group"] for g in groups}) == len(groups), "duplicate group ID")
    require(not any(c["decision"] == "exclude" and c["uid"] not in members for c in ledger),
            "excluded cell outside a group")
    clean = read_csv("clean.csv")
    kept = [c for c in ledger if c["decision"] != "exclude"]
    require(len(kept) == len(clean), "retained count mismatch")
    for row, c in zip(clean, kept):
        for k, v in project(c).items():
            val = compact(v) if isinstance(v, list) else "" if v is None else str(v)
            require(row[k] == val, f"clean mismatch {c['uid']}.{k}")
        require(c["state"] not in ("missing", "invalid") or c["value"] is None, "unexpected imputation")
    field_rows = read_csv("fields.csv")
    field_counts = Counter()
    for c in ledger:
        for scope in ("input", "retained"):
            if scope == "retained" and c["decision"] == "exclude":
                continue
            k = (c["source"], c["column"], c["metric"], scope)
            field_counts[k, "n"] += 1
            field_counts[k, c["state"]] += 1
            field_counts[k, "usable"] += int(c["usable"])
            field_counts[k, "conversions"] += int("unit_conversion" in c["flags"])
    expected_fields = {(c["source"], c["column"], c["metric"], scope)
                       for c in ledger for scope in ("input", "retained")}
    for row in field_rows:
        key = (row["source"], row["column"], row["metric"], row["scope"])
        require(key in expected_fields, f"unexpected field: {key}")
        expected_fields.remove(key)
        for stat in ("n", "ok", "missing", "invalid", "review", "usable", "conversions"):
            require(int(row[stat]) == field_counts[key, stat], f"field mismatch: {key}, {stat}")
        rate = row["missing_rate"]
        n = int(row["n"])
        require((not n and not rate) or (n and float(rate) == round(int(row["missing"]) / n, 8)),
                f"missing rate mismatch: {key}")
    require(not expected_fields, "field report incomplete")
    for scope, source in (("input", ledger), ("retained", clean)):
        a = q["cells"][scope]
        require(a["n"] == len(source) == sum(a[k] for k in ("ok", "missing", "invalid", "review")),
                "state total mismatch")
        require(a["n"] == sum(m[scope]["n"] for m in q["metrics"].values()), "metric total mismatch")
        for state in ("ok", "missing", "invalid", "review"):
            require(a[state] == sum(c["state"] == state for c in source), "state mismatch")
        require(a["conversions"] == sum("unit_conversion" in (json.loads(c["flags"]) if scope == "retained"
                    else c["flags"]) for c in source), "unit count mismatch")
    return dict(source_rows=q["source_rows"], input_cells=len(seen), excluded=len(seen)-len(clean),
                retained=len(clean), groups=len(groups), alerts=len(q["alerts"]))
