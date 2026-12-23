"""Optional descriptive checks on a verified v1 clean.csv. Never reruns cleaning."""
import argparse
import csv
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from decimal import Decimal, localcontext
from pathlib import Path

from check_result import load
from records import require, validate
from report import MAIN


PARTITIONS = {"denominator", "denom", "base_n", "sample_size", "n", "statistic", "分母", "样本量", "统计量"}
STATES = ("ok", "missing", "invalid", "review")


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for part in iter(lambda: stream.read(1048576), b""):
            h.update(part)
    return h.hexdigest()


def skewness(values):
    """Equal cell weights. Translate first to preserve small differences at large offsets."""
    n = len(values)
    if n < 3:
        return None, "不足三个可用汇总格。"
    if min(values) == max(values):
        return None, "可用值恒定，二阶中心矩为零。"
    with localcontext() as context:
        context.prec = 48
        base = values[0]
        center = sum(x - base for x in values) / n
        m2 = sum((x - base - center)**2 for x in values) / n
        m3 = sum((x - base - center)**3 for x in values) / n
        return float(m3 / (m2 * m2.sqrt())), None


class Field:
    def __init__(self):
        self.states = Counter()
        self.flags = Counter()
        self.values = []
        self.pending = self.nulls = 0
        self.examples = []

    def add(self, row, flags, value):
        self.states[row["state"]] += 1
        self.flags.update(set(flags))
        self.pending += row["needs_review"] == "True"
        self.nulls += value is None
        if row["usable"] == "True":
            self.values.append(value)
        elif len(self.examples) < 3:
            self.examples.append(row["uid"])

    def counts(self):
        n = sum(self.states.values())
        return dict(n=n, **{k: self.states[k] for k in STATES},
                    missing_rate=round(self.states["missing"]/n, 8) if n else None,
                    nulls=self.nulls, needs_review=self.pending, usable=len(self.values),
                    usable_zero=self.values.count(0), hard_range=self.flags["hard_range"],
                    soft_range=self.flags["soft_range"],
                    abnormal=self.flags["hard_range"] + self.flags["soft_range"],
                    missing_reasons={k[8:]: v for k, v in self.flags.items() if k.startswith("missing:")},
                    example_nonusable_uids=self.examples)


def read_flags(row):
    uid, state, action = row["uid"], row["state"], row["decision"]
    require(state in STATES and action in ("keep", "review"), f"{uid}: unexpected state or decision")
    expected = (state == "ok" and action == "keep" and row["value"] != "")
    require(row["usable"] == str(expected), f"{uid}: inconsistent usable")
    require(row["needs_review"] == str(state == "review" or action == "review"),
            f"{uid}: inconsistent needs_review")
    if state in ("missing", "invalid"):
        require(row["value"] == "", f"{uid}: nonempty missing/invalid value")
    if state == "ok":
        require(row["value"] != "", f"{uid}: empty ok value")
    flags = json.loads(row["flags"])
    require(isinstance(flags, list) and all(isinstance(f, str) for f in flags), f"{uid}: invalid flags")
    require(("hard_range" not in flags or state == "invalid") and
            ("soft_range" not in flags or (state == "review" and row["value"])),
            f"{uid}: inconsistent range flag")
    return flags


def numeric_value(row, rule):
    token, uid = row["value"], row["uid"]
    require(row["unit"] == rule.get("target", ""), f"{uid}: unit differs from plan")
    if token == "":
        return None
    require(re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", token), f"{uid}: invalid v1 decimal")
    x = Decimal(token)
    require(rule.get("kind") != "integer" or x == x.to_integral_value(), f"{uid}: noninteger")
    return x


def read_cells(clean, plan, metrics):
    sources = {s["id"]: {m["value"]: m for m in s["measurements"]} for s in plan["sources"]}
    keys = ["key." + k for k in plan["sources"][0]["keys"]]
    partition = [k for k in keys if k[4:].casefold() in PARTITIONS]
    seen, omitted, unknown = set(), 0, Counter()
    with clean.open("r", encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream, strict=True)
        header = next(reader, [])
        require(len(set(header)) == len(header) and set(header) == set(MAIN + keys),
                "expected the v1 clean.csv columns and the plan's key columns")
        for cells in reader:
            require(len(cells) == len(header), f"line {reader.line_num}: wrong column count")
            row = dict(zip(header, cells))
            uid, name = row["uid"], row["metric"]
            require(uid and uid not in seen, f"line {reader.line_num}: missing or duplicate uid")
            seen.add(uid)
            origin = row["source"], row["column"]
            measurement = sources.get(origin[0], {}).get(origin[1])
            require(measurement and measurement.get("metric", name) == name, f"{uid}: source not in plan")
            flags = read_flags(row)
            if "unknown_metric" in flags:
                require(row["state"] == row["decision"] == "review" and not row["value"],
                        f"{uid}: unexpected unknown metric disposition")
                unknown[name] += 1
                continue
            require(name in plan["metrics"], f"{uid}: metric not in plan")
            if name not in metrics:
                omitted += 1
                continue
            value = numeric_value(row, plan["metrics"][name]["rule"])
            group = tuple((k, row[k]) for k in partition)
            total, fields = metrics[name]
            total.add(row, flags, value)
            fields[origin, group].add(row, flags, value)
    return dict(rows=len(seen), nonnumeric_rows=omitted, unknown_metrics=dict(unknown),
                partition_keys=partition)


def describe(total, fields, cfg):
    rule = cfg["rule"]
    stats = total.counts()
    parts = []
    for ((source, column), group), field in fields.items():
        skew, reason = skewness(field.values)
        parts.append(dict(source=source, column=column, partition=dict(group), **field.counts(),
                          skewness=skew, skewness_reason=reason))
    if len(parts) == 1:
        skew, reason = parts[0]["skewness"], parts[0]["skewness_reason"]
    else:
        skew, reason = None, "无保留记录。" if not parts else "来源字段或分母等分层不同，禁止合并。"
    charts = ["按状态画计数条形图，区分未测、无效和待审。"]
    if stats["usable"]:
        charts.append("按来源与分母分面画可用汇总值点图，保留单位并标明每层格数。")
    checks = ["复核表头、单位与分母定义，确认同层汇总值可比且无重复覆盖。",
              "个体独立性、正态性与方差齐性无法由汇总格验证，不做假设检验。"]
    if stats["needs_review"] or stats["abnormal"]:
        checks.append("按 uid 查回原文与软硬限依据，区分真实极端值、冲突和转录问题。")
    if stats["missing"]:
        checks.append("核查缺失原因及分母变化，不把缺失视为零或随机缺失。")
    return dict(**stats, kind=rule.get("kind", "number"), unit=rule.get("target", ""),
                rule_source=cfg["source"], fields=parts, skewness=skew, skewness_reason=reason,
                assumption_checks=checks, chart_choices=charts)


def build(clean, plan_path):
    inputs = {"clean": clean, "plan": plan_path}
    hashes = {k: digest(p) for k, p in inputs.items()}
    plan = load(plan_path)
    validate(plan)
    metrics = {k: (Field(), defaultdict(Field)) for k, cfg in plan["metrics"].items()
               if cfg["rule"].get("kind", "number") in ("number", "integer")}
    coverage = read_cells(clean, plan, metrics)
    require(hashes == {k: digest(p) for k, p in inputs.items()}, "input changed during read")
    data = {k: describe(total, fields, plan["metrics"][k]) for k, (total, fields) in metrics.items()}
    require(sum(m["n"] for m in data.values()) + coverage["nonnumeric_rows"] +
            sum(coverage["unknown_metrics"].values()) == coverage["rows"], "unaccounted rows")
    incomplete = not data or any(not m["usable"] or m["needs_review"] for m in data.values())
    return dict(case_id=plan["case_id"], status="partial" if incomplete or coverage["unknown_metrics"] else "ok",
                inputs={k: {"file": p.name, "sha256": hashes[k]} for k, p in inputs.items()},
                coverage=coverage, metrics=data,
                scope="保留的汇总格。n 为格数，异常只计原硬限或软限标记。偏度只描述同层可用表值，逐格等权。",
                limits="同列同单位仍须核实分母与统计定义。跨口径不可混合。禁止个体或总体推断，禁止插补。",
                database_fields=dict(
                    status="suggested_mapping_only", candidate_key=["case_id", "uid"],
                    case_id="from plan.json", uid="TEXT, unique within this clean.csv",
                    source_locator=["source", "column", "record", "row_id", "line_start", "line_end"],
                    key_columns=["key." + k for k in plan["sources"][0]["keys"]],
                    value="TEXT preserving decimal precision. Map empty to NULL and retain state and flags.",
                    metadata=["metric", "unit", "state", "decision", "usable", "needs_review", "flags", "key_issues"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("clean", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--plan", type=Path)
    args = parser.parse_args()
    try:
        require(args.output.name == "analysis_readiness.json", "use a new analysis_readiness.json")
        doc = build(args.clean, args.plan or args.clean.with_name("plan.json"))
        payload = (json.dumps(doc, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("xb") as target:
            target.write(payload)
        print(json.dumps(dict(status=doc["status"], metrics=len(doc["metrics"]), rows=doc["coverage"]["rows"])))
        return 0
    except (ValueError, OSError, ArithmeticError, csv.Error, TypeError, RecursionError) as exc:
        print(json.dumps(dict(status="error", error=type(exc).__name__, reason=str(exc))), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
