"""One source cell -> one decision. Keys are tuples, never delimiter-joined strings."""
import json
import unicodedata
from collections import Counter, defaultdict
from decimal import Decimal
from ingest import read_table
from diagnostics import validate_diagnostics

from values import evaluate, validate_rule


def require(condition, message):
    if not condition:
        raise ValueError(message)


def label(value):
    return isinstance(value, str) and value.strip()


def fields(obj, allowed, context):
    require(isinstance(obj, dict), f"{context}: expected object")
    extra = set(obj) - set(allowed.split())
    require(not extra, f"{context}: unknown options {sorted(extra)}")


def compact(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def check_normalizer(spec, context):
    fields(spec, "steps aliases missing allowed remove", context)
    steps = spec.get("steps", [])
    require(isinstance(steps, list) and all(s in ("strip", "NFC", "NFKC", "casefold", "spaces", "upper", "lower")
                                            for s in steps), f"{context}: bad steps")
    require(isinstance(spec.get("remove", ""), str), f"{context}: remove must be literal characters")
    aliases = spec.get("aliases", {})
    require(isinstance(aliases, dict) and all(label(k) and label(v) for k, v in aliases.items()),
            f"{context}: aliases")
    for opt in ("missing", "allowed"):
        if opt in spec:
            require(isinstance(spec[opt], list) and all(isinstance(x, str) for x in spec[opt]),
                    f"{context}: {opt} must be list[str]")


def normalize(raw, spec):
    val = raw
    for step in spec.get("steps", []):
        if step == "strip":
            val = val.strip()
        elif step == "spaces":
            val = " ".join(val.split())
        elif step == "casefold":
            val = val.casefold()
        elif step == "upper":
            val = val.upper()
        elif step == "lower":
            val = val.lower()
        else:
            val = unicodedata.normalize(step, val)
    if not val.strip() or val in spec.get("missing", []):
        return val, "missing"
    if spec.get("remove"):
        val = val.translate(str.maketrans("", "", spec["remove"]))
    val = spec.get("aliases", {}).get(val, val)
    error = None
    if not val.strip() or val in spec.get("missing", []):
        error = "missing"
    elif "\ufffd" in val or ("allowed" in spec and val not in spec["allowed"]):
        error = "unrecognized"
    return val, error


def validate(plan):
    fields(plan, "case_id basis evidence sources metrics key_rules metric_rule dedup fuzzy scope wide", "plan")
    scope = plan.get("scope", "aggregate")
    require(scope in ("observations", "aggregate"), "unknown scope")
    require(type(plan.get("wide", False)) is bool, "wide expects a boolean")
    require(label(plan.get("case_id")) or type(plan.get("case_id")) is int, "missing case_id")
    require(label(plan.get("basis")), "basis must locate the workorder and key definition")
    files = plan.get("evidence", [])
    require(isinstance(files, list) and all(label(s) for s in files), "evidence must be paths")
    metrics = plan.get("metrics")
    require(isinstance(metrics, dict) and metrics, "metrics missing")
    for name, cfg in metrics.items():
        fields(cfg, "source rule diagnostics", name)
        require(label(name) and label(cfg.get("source")), f"{name}: provide rule source")
        require(isinstance(cfg.get("rule"), dict), f"{name}: expected rule object")
        validate_rule(cfg["rule"])
        if "diagnostics" in cfg:
            validate_diagnostics(cfg["diagnostics"], scope)
    specs = plan.get("key_rules", {})
    require(isinstance(specs, dict), "key_rules must be object")
    for field, spec in specs.items():
        check_normalizer(spec, field)
    check_normalizer(plan.get("metric_rule", {}), "metric_rule")
    d = plan.get("dedup", {})
    fields(d, "equivalent conflict order source", "dedup")
    if d:
        require(label(d.get("source")), "locate dedup rule")
    eq, conflict = d.get("equivalent", "review"), d.get("conflict", "review")
    allowed = ("review", "keep", "first", "last", "priority")
    require(eq in allowed and conflict in allowed + ("prefer_ok",), "unknown dedup action")
    if "priority" in (eq, conflict):
        order = d.get("order")
        require(isinstance(order, list) and order and all(label(x) for x in order)
                and len(order) == len(set(order)), "order must list distinct priorities")
    sources = plan.get("sources")
    require(isinstance(sources, list) and sources, "sources missing")
    ids = set()
    dimensions = None
    for src in sources:
        fields(src, "id file format encoding delimiter sheet table units null_semantics keys row_id priority measurements", "source")
        sid = src.get("id")
        require(label(sid) and sid not in ids and label(src.get("file")), "missing/duplicate source id or file")
        for opt in ("encoding", "priority", "row_id"):
            require(opt not in src or label(src[opt]), f"{sid}: specify a valid {opt}")
        ids.add(sid)
        keys = src.get("keys")
        require(isinstance(keys, dict) and all(label(k) and label(v) for k, v in keys.items()),
                f"{sid}: keys must map canonical names to columns")
        if dimensions is None:
            dimensions = set(keys)
        require(dimensions == set(keys) and set(specs) <= dimensions, "inconsistent key dimensions")
        require(keys or not (d or plan.get("wide")), "dedup and wide export need key dimensions")
        if "fuzzy" in plan:
            f = plan["fuzzy"]
            fields(f, "field threshold source max_pairs", "fuzzy")
            require(f.get("field") in keys and label(f.get("source")), "fuzzy requires a key and source")
            require(0 < Decimal(str(f["threshold"])) <= 1, "threshold must be in (0,1]")
            f["threshold"] = str(f["threshold"])
            require(type(f.get("max_pairs", 200000)) is int and f.get("max_pairs", 200000) > 0,
                    "max_pairs must be a positive integer")
        if "priority" in (eq, conflict):
            require(label(src.get("priority")), f"{sid}: priority column needed")
        measures = src.get("measurements")
        require(isinstance(measures, list) and measures, f"{sid}: measurements missing")
        seen = set()
        for m in measures:
            fields(m, "metric metric_column value unit_column unit", f"{sid} measurement")
            require(("metric" in m) ^ ("metric_column" in m), "use one of metric or metric_column")
            require("unit" not in m or "unit_column" not in m, "unit specified twice")
            require(all(isinstance(v, str) for v in m.values()), "measurement values must be strings")
            if "metric" in m:
                require(m["metric"] in metrics, f"{sid}: unknown fixed metric {m['metric']}")
            require(label(m.get("value")) and m["value"] not in seen, f"{sid}: missing/reused value column")
            seen.add(m["value"])


def collect(plan, base):
    cells, profiles = [], {}
    for s, src in enumerate(plan["sources"], 1):
        sid = src["id"]
        cols = list(src["keys"].values()) + [src[k] for k in ("row_id", "priority") if k in src]
        for m in src["measurements"]:
            cols.extend(m[k] for k in ("value", "metric_column", "unit_column") if k in m)
        profile = dict(rows=0, columns=[], blank_lines=[], blank_counts={}, suspect_text_counts={},
                       value_columns=[], unmapped_columns=[], status="partial")
        try:
            info, rows = read_table(base / src["file"], src)
        except Exception as exc:
            # No guessing a malformed schema. Keep good sources and make skipped coverage explicit.
            why = "missing_material" if isinstance(exc, FileNotFoundError) else "read_error"
            detail = str(exc).replace(str(base / src["file"]), src["file"])
            profiles[sid] = dict(profile, issue=why, detail=f"{type(exc).__name__}: {detail}")
            continue
        absent = set(cols) - set(info["columns"])
        if absent:
            profiles[sid] = dict(info, issue="missing_columns", missing_columns=sorted(absent),
                                 status="partial", value_columns=[], unmapped_columns=info["columns"])
            continue
        if not rows:
            info.update(status="partial", issue="empty_table")
        else:
            info.setdefault("status", "complete")
        if info.get("warnings") and rows:
            info.update(status="partial", issue="inspect_source_warnings")
        info["value_columns"] = [m["value"] for m in src["measurements"]]
        info["unmapped_columns"] = [col for col in info["columns"] if col not in cols]
        if "row_id" in src:
            counts = Counter(r[src["row_id"]] for _, _, r in rows)
            info["repeated_row_ids"] = {k: v for k, v in counts.items() if v > 1}
            info["blank_row_ids"] = sum(v for k, v in counts.items() if not k.strip())
        profiles[sid] = info
        for i, (start, end, row) in enumerate(rows, 1):
            key, raw_key, issues = {}, {}, []
            locator = getattr(row, "locator", {})
            suspect = set(locator.get("formula_fields", [])) | set(locator.get("error_fields", []))
            for k, col in src["keys"].items():
                raw_key[k] = row[col]
                key[k], err = normalize(row[col], plan.get("key_rules", {}).get(k, {}))
                if col in suspect:
                    issues.append(f"key_formula_or_error:{k}")
                if err:
                    issues.append(f"key_{err}:{k}")
            for j, m in enumerate(src["measurements"], 1):
                raw = row[m["value"]]
                unit = row[m["unit_column"]] if "unit_column" in m else m.get("unit", "")
                if "metric_column" in m:
                    raw_name = row[m["metric_column"]]
                    metric, err = normalize(raw_name, plan.get("metric_rule", {}))
                else:
                    raw_name = metric = m["metric"]
                    err = None
                cfg = plan["metrics"].get(metric) if not err else None
                if cfg:
                    result = evaluate(raw, unit, cfg["rule"])
                    ref = cfg["source"]
                else:
                    result = dict(value=None, unit="", state="review", flags=["unknown_metric"], details={})
                    ref = ""
                cell = dict(uid=f"{s}.{i}.{j}", source=sid, record=i, line_start=start, line_end=end,
                            row_id=row.get(src.get("row_id"), ""), column=m["value"], raw_key=raw_key,
                            key=key, key_issues=issues, raw_metric=raw_name, metric=metric,
                            raw_value=raw, raw_unit=unit, rule_source=ref, priority=row.get(src.get("priority"), ""),
                            group="", relation="", keeper="", decision="keep", reason="unique",
                            **result)
                if info.get("format") in ("xlsx", "sqlite", "json", "jsonl") or src.get("sheet") or src.get("table"):
                    cell.update(locator=locator, null_fields=getattr(row, "null_fields", []),
                                absent_fields=getattr(row, "absent_fields", []))
                if suspect.intersection(m.get(k) for k in ("value", "metric_column", "unit_column")):
                    cell["flags"].append("formula_or_error")
                    cell.update(value=None, state="review", decision="review", reason="formula_or_error")
                if not key and cell["decision"] == "keep":
                    cell["reason"] = "no_grouping"
                if issues or not cfg:
                    cell.update(decision="review", reason="incomplete_key_or_metric")
                cells.append(cell)
    return cells, profiles


def comparable(c, rule):
    if c["value"] is None:
        # Two different missing codes or invalid strings do not prove equivalence.
        return c["state"], c["raw_value"], c["raw_unit"], tuple(c["flags"])
    val = c["value"]
    if rule.get("kind", "number") in ("integer", "number"):
        val = Decimal(val)
    return c["state"], val, c["unit"]


def resolve(plan, cells):
    index = defaultdict(list)
    for c in cells:
        if c["key"] and c["decision"] != "review":
            index[(tuple(sorted(c["key"].items())), c["metric"])].append(c)
    d = plan.get("dedup", {})
    groups = []
    for (_, metric), rows in index.items():
        if len(rows) < 2:
            continue
        gid = f"G{len(groups)+1:05d}"
        rule = plan["metrics"][metric]["rule"]
        equal = len({comparable(c, rule) for c in rows}) == 1
        same = len({(tuple(sorted(c["raw_key"].items())), c["raw_metric"], c["raw_value"],
                     c["raw_unit"]) for c in rows}) == 1
        relation = ("exact" if same else "normalized") if equal else "conflict"
        policy = d.get("equivalent" if equal else "conflict", "review")
        reason, winner = policy, None
        if policy in ("first", "last"):
            winner = rows[0 if policy == "first" else -1]
        elif policy == "priority":
            order = d["order"]
            if all(c["priority"] in order for c in rows):
                best = min(order.index(c["priority"]) for c in rows)
                top = [c for c in rows if c["priority"] == order[best]]
                if len(top) == 1:
                    winner = top[0]
                else:
                    reason = "tied_priority"
            else:
                reason = "unknown_priority"
        elif policy == "prefer_ok":
            valid = [c for c in rows if c["state"] == "ok"]
            if len(valid) == 1:
                winner = valid[0]
            else:
                reason = "no_unique_ok"
        keeper = winner["uid"] if winner else ""
        pending = not winner and policy != "keep"
        for c in rows:
            decision = "review" if pending else ("exclude" if winner and c is not winner else "keep")
            c.update(decision=decision, group=gid, relation=relation, keeper=keeper, reason=reason)
        groups.append(dict(group=gid, metric=metric, key=rows[0]["key"], relation=relation,
                           members=[c["uid"] for c in rows], policy=policy, keeper=keeper,
                           reason=reason, review=pending, rule_source=d.get("source", plan["basis"])))
    return groups
