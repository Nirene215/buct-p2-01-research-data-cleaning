"""Cross-source review candidates, one-to-one pivot and reversible label mappings."""
from collections import defaultdict
from decimal import Decimal
from itertools import combinations

from records import comparable


def edit_distance(a, b):
    if len(a) < len(b):
        a, b = b, a
    last = list(range(len(b) + 1))
    for i, ch in enumerate(a, 1):
        row = [i]
        for j, other in enumerate(b, 1):
            row.append(min(row[-1]+1, last[j]+1, last[j-1]+int(ch != other)))
        last = row
    return last[-1]


NEAR = "metric field context left right left_uid right_uid distance similarity relation decision rule_source".split()
MAP = "uid source column raw_metric metric raw_value raw_unit parsed source_unit factor offset converted value unit decimal_exponent reverse flags rule_source".split()


def candidates(plan, cells, stats):
    """Block on the entire remaining key and metric. Never mutate the source cells."""
    spec = plan.get("fuzzy")
    stats.update(enabled=bool(spec), pairs=0, candidates=0, truncated=False)
    if not spec:
        return
    field = spec["field"]
    limit = spec.get("max_pairs", 200000)
    threshold = Decimal(str(spec["threshold"]))
    blocks = defaultdict(lambda: defaultdict(list))
    for c in cells:
        if c["key_issues"] or "unknown_metric" in c["flags"] or c["decision"] == "exclude":
            continue
        rest = tuple(sorted((k, v) for k, v in c["key"].items() if k != field))
        blocks[(c["metric"], rest)][c["key"][field]].append(c)
    for (metric, rest), keys in blocks.items():
        for a, b in combinations(sorted(keys), 2):
            if stats["pairs"] >= limit:
                stats["truncated"] = True
                return
            stats["pairs"] += 1
            width = max(len(a), len(b))
            if min(len(a), len(b)) < threshold * width:
                continue
            if width > 256:
                stats["truncated"] = True
                continue
            d = edit_distance(a, b)
            if width-d < threshold * width:
                continue
            rule = plan["metrics"][metric]["rule"]
            for left in keys[a]:
                for right in keys[b]:
                    if stats["candidates"] >= limit:
                        stats["truncated"] = True
                        return
                    stats["candidates"] += 1
                    matched = comparable(left, rule) == comparable(right, rule)
                    yield dict(metric=metric, field=field, context=dict(rest), left=a, right=b,
                               left_uid=left["uid"], right_uid=right["uid"], distance=d,
                               similarity=round((width-d)/width, 10),
                               relation="equivalent" if matched else "conflict",
                               decision="review_only", rule_source=spec["source"])


def transformations(cells):
    for c in cells:
        if not (c["changes"] or c["flags"]):
            continue
        details = c["details"]
        out = {key: c.get(key, details.get(key, "")) for key in MAP}
        if details.get("parsed") is not None:
            out["decimal_exponent"] = Decimal(details["parsed"]).as_tuple().exponent
        # Inverse is valid on intermediate y only, not on excluded/capped/null values.
        out["reverse"] = "(converted-offset)/factor" if "factor" in details else "ledger.raw_value"
        yield out


def pivot(plan, cells, save, folder):
    """Audit the pivot even for conflicts: leave ambiguous slots empty, never average."""
    keys = list(plan["sources"][0]["keys"])
    columns = ["key." + k for k in keys] + ["value." + k for k in plan["metrics"]]
    rows, issues = {}, []
    slots = defaultdict(list)
    for c in cells:
        if c["decision"] == "exclude":
            continue
        if c["key_issues"] or "unknown_metric" in c["flags"]:
            issues.append(dict(uid=c["uid"], metric=c["metric"], reason="incomplete_identity"))
            continue
        key = tuple(c["key"][k] for k in keys)
        rows.setdefault(key, dict(zip(columns[:len(keys)], key)))
        slots[key, c["metric"]].append(c)
    for (key, metric), members in slots.items():
        if len(members) == 1:
            rows[key]["value." + metric] = members[0]["value"]
        else:
            issues.extend(dict(uid=c["uid"], metric=metric, reason="multiple_candidates") for c in members)
    save(folder / "wide.csv", columns, rows.values())
    save(folder / "wide_issues.csv", ["uid", "metric", "reason"], issues)
    return dict(rows=len(rows), affected_cells=len(issues))
