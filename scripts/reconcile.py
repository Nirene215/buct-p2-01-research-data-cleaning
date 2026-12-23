"""Read exported data back. Rebuild the denominators independently of the writer."""
import csv
import json
from collections import Counter, defaultdict
from contextlib import ExitStack

from records import compact, require
from report import MAIN, markdown, project


class Totals:
    def __init__(self):
        self.counts = Counter()
        self.flags = Counter()
        self.groups = set()

    def add(self, c):
        n = self.counts
        flags = set(c["flags"] + c["key_issues"])
        self.flags.update(flags)
        n["n"] += 1
        n[c["state"]] += 1
        n["nulls"] += c["value"] is None
        n["needs_review"] += c["state"] == "review" or c["decision"] == "review"
        n["usable"] += c["usable"]
        n["changed"] += bool(c["changes"])
        n["abnormal"] += bool(flags.intersection(("hard_range", "soft_range", "qc_flag")))
        n["group_members"] += bool(c["group"])
        n["excluded"] += c["decision"] == "exclude"
        if c["group"]:
            self.groups.add(c["group"])

    def stats(self):
        ct, f = self.counts, self.flags
        names = "n ok missing invalid review abnormal nulls needs_review usable changed group_members excluded"
        out = {k: ct[k] for k in names.split()}
        require(ct["n"] == sum(ct[k] for k in ("ok", "missing", "invalid", "review")), "bad state")
        return dict(out, missing_rate=round(ct["missing"]/ct["n"], 8) if ct["n"] else None,
                    conversions=f["unit_conversion"], soft_range=f["soft_range"], hard_range=f["hard_range"],
                    capped=f["qc_cap"], qc_excluded=f["qc_exclusion"], groups=len(self.groups),
                    flags=dict(sorted(f.items())))


def text(val):
    if isinstance(val, (dict, list)):
        return compact(val)
    return "" if val is None else str(val)


def check_tables(folder):
    def doc(name):
        return json.loads((folder / name).read_bytes())

    q, plan = doc("quality.json"), doc("plan.json")
    require(q["case_id"] == plan["case_id"], "case mismatch")
    scopes = ("input", "retained")
    totals = {s: Totals() for s in scopes}
    per_field, metrics = defaultdict(Totals), defaultdict(Totals)
    actual, membership = Counter(), {}
    with ExitStack() as stack:
        def table(name):
            stream = stack.enter_context((folder / name).open(encoding="utf-8", newline=""))
            return csv.DictReader(stream, strict=True)

        group_ids, relations, pending = set(), Counter(), 0
        for row in table("groups.csv"):
            gid = row["group"]
            uids = json.loads(row["members"])
            require(len(uids) > 1 and gid not in group_ids, "duplicate or singleton group")
            group_ids.add(gid)
            relations[row["relation"]] += 1
            pending += row["review"] == "True"
            require(not row["keeper"] or row["keeper"] in uids, "winner outside group")
            for uid in uids:
                require(uid not in membership, "overlapping groups")
                membership[uid] = (gid, row["keeper"], row["relation"])
        require(len(group_ids) == q["group_count"] and dict(relations) == q["duplicate_groups"] and
                pending == q["unresolved_groups"], "group totals mismatch")
        clean = table("clean.csv")
        require(clean.fieldnames == MAIN + ["key." + k for k in plan["sources"][0]["keys"]], "header mismatch")
        seen = set()
        with (folder / "ledger.jsonl").open(encoding="utf-8") as records:
            for line in records:
                c = json.loads(line)
                uid = c["uid"]
                require(uid not in seen, "repeated ledger id")
                seen.add(uid)
                actual[c["source"], c["column"]] += 1
                require(membership.pop(uid, ("", "", "")) == (c["group"], c["keeper"], c["relation"]),
                        f"membership mismatch: {uid}")
                removed = c["decision"] == "exclude"
                by_qc = "qc_exclusion" in c["flags"]
                merged = bool(c["keeper"] and c["keeper"] != uid)
                require(removed == (merged or by_qc) and not (merged and by_qc), f"bad exclusion: {uid}")
                require(c["state"] not in ("missing", "invalid") or c["value"] is None, f"imputation: {uid}")
                require(c["usable"] == (c["state"] == "ok" and c["decision"] == "keep" and c["value"] is not None),
                        f"usability mismatch: {uid}")
                for scope in scopes:
                    if scope == "retained":
                        if removed:
                            break
                        row = next(clean, None)
                        require(row == {k: text(v) for k, v in project(c).items()}, f"clean mismatch: {uid}")
                        # Parse the retained record itself. Only original changes require the ledger.
                        c = dict(row, value=row["value"] or None, flags=json.loads(row["flags"]),
                                 key_issues=json.loads(row["key_issues"]), usable=row["usable"] == "True",
                                 changes=c["changes"])
                    totals[scope].add(c)
                    metrics[c["metric"], scope].add(c)
                    per_field[c["source"], c["column"], c["metric"], scope].add(c)
        require(not membership and next(clean, None) is None, "extra members or rows")
        expected = Counter({(source, col): info["rows"] for source, info in q["sources"].items()
                            for col in info["value_columns"] if info["rows"]})
        require(actual == expected, "incomplete source coverage")
        field_keys = {(*k[:3], s) for k in per_field for s in scopes}
        for row in table("fields.csv"):
            key = tuple(row[k] for k in ("source", "column", "metric", "scope"))
            require(key in field_keys, f"unexpected field: {key}")
            field_keys.remove(key)
            stat = per_field[key].stats()
            require(all(row[k] == text(v) for k, v in stat.items()), f"field mismatch: {key}")
        require(not field_keys, "field report incomplete")
        require(sum(1 for _ in table("near_duplicates.csv")) == q["fuzzy"]["candidates"], "candidate count")
        if plan.get("wide"):
            require(sum(1 for _ in table("wide.csv")) == q["wide"]["rows"] and
                    sum(1 for _ in table("wide_issues.csv")) == q["wide"]["affected_cells"], "pivot counts")
    require(q["cells"] == {s: totals[s].stats() for s in scopes}, "summary counts mismatch")
    names = {name for name, s in metrics}
    require(q["metrics"] == {m: {s: metrics[m, s].stats() for s in scopes} for m in names},
            "per-metric mismatch")
    for name in ("analysis_readiness", "assumption_checks", "chart_choices", "database_fields"):
        dataset = doc(name + ".json")
        require(dataset["case_id"] == q["case_id"], f"{name}: inconsistent case")
        if name == "database_fields":
            require(dataset["sources"] == {k: s["database"] for k, s in q["sources"].items()
                                           if s.get("database")}, "database mismatch")
            continue
        require(set(dataset["metrics"]) == names | set(plan["metrics"]), f"{name}: incomplete coverage")
        for m in names:
            expected = q["metrics"][m]["retained"]
            got = dataset["metrics"][m]
            if name == "analysis_readiness":
                require(all(got["retained"][k] == expected[k] for k in ("n", "usable", "missing", "invalid")),
                        f"{m}: readiness mismatch")
            if name == "chart_choices":
                require(got["usable"] == expected["usable"], f"{m}: chart n mismatch")
    a, b = q["cells"]["input"], q["cells"]["retained"]
    rows = sum(info["rows"] for info in q["sources"].values())
    skipped = sum(info["rows"] for info in q["sources"].values() if not info["value_columns"])
    balance = dict(source_rows=rows, skipped_rows=skipped, input_cells=a["n"], retained=b["n"],
                   merged=a["excluded"]-a["qc_excluded"], excluded_qc=a["qc_excluded"], added=0)
    require(q["balance"] == balance and rows == q["source_rows"] and a["n"] == b["n"] + a["excluded"],
            "count conservation failed")
    require((folder / "quality.md").read_bytes() == markdown(q).encode(), "markdown mismatch")
    return dict(status=q["status"], source_rows=rows, input_cells=a["n"], excluded=a["excluded"],
                retained=b["n"], groups=q["group_count"], alerts=len(q["alerts"]))
