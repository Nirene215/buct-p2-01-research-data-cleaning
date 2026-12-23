"""Optional, non-destructive comparison of one documented metric across sources."""
import argparse
import csv
import hashlib
import json
import re
import sqlite3
import sys
import unicodedata
import zipfile
from collections import Counter
from contextlib import closing
from decimal import Decimal, localcontext
from pathlib import Path

import read_any as reader


def require(condition, message):
    if not condition:
        raise ValueError(message)


def label(text):
    return isinstance(text, str) and bool(text.strip())


def fields(obj, required, optional=()):
    require(isinstance(obj, dict), "expected an object")
    missing = set(required) - obj.keys()
    extra = obj.keys() - set(required) - set(optional)
    require(not missing and not extra, f"missing {sorted(missing)}, unknown {sorted(extra)}")


def number(token):
    # Guard both parsing and multiplication against unbounded exponents.
    if (not isinstance(token, str) or len(token) > 256 or
            not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,5})?", token)):
        return None
    return Decimal(token)


def width(text):
    # Fold only width variants. NFKC over the whole key would merge e.g. ① and 1.
    return re.sub(r"[\u3000\uff01-\uffef]+",
                  lambda m: unicodedata.normalize("NFKC", m.group()), text)


TRANSFORMS = {"width": width, "strip": str.strip, "remove_spaces": lambda s: "".join(s.split()),
              "casefold": str.casefold}


def normal(text, rule, field, changes):
    for op, transform in TRANSFORMS.items():
        if rule.get(op):
            updated = transform(text)
            if updated != text:
                changes.append(dict(field=field, op=op, before=text, after=updated))
                text = updated
    return text


def validate(plan):
    fields(plan, ("metric", "evidence", "target_unit", "factors", "tables"), ("normalize",))
    require(all(label(plan[k]) for k in ("metric", "evidence", "target_unit")),
            "supply metric, evidence and target_unit")
    require(isinstance(plan["factors"], dict), "expected unit factors")
    factors = {}
    for unit, raw in plan["factors"].items():
        factor = number(raw)
        require(label(unit) and factor is not None and factor > 0,
                f"{unit!r}: use a positive decimal string")
        factors[unit] = factor
    require(factors.get(plan["target_unit"]) == 1, "include target_unit with factor 1")
    sources = plan["tables"]
    require(isinstance(sources, list) and len(sources) >= 2, "need at least two tables")
    names = set()
    length = None
    for spec in sources:
        fields(spec, ("id", "file", "keys", "value", "unit"), ("sheet", "table", "encoding", "missing"))
        require(all(label(spec[k]) for k in spec if k not in ("keys", "missing")), "blank table setting")
        require(spec["id"] not in names, "duplicate table id")
        names.add(spec["id"])
        keys = spec["keys"]
        require(isinstance(keys, list) and keys and all(map(label, keys)), "keys must be column names")
        length = length or len(keys)
        require(len(keys) == length and len(set(keys + [spec["value"], spec["unit"]])) == length + 2,
                "use distinct columns and the same key arity in every table")
        markers = spec.get("missing", {})
        fields(markers, (), ("keys", "value", "unit"))
        for tokens in markers.values():
            require(isinstance(tokens, list) and all(isinstance(t, str) for t in tokens),
                    "missing markers must be arrays of strings")
    rules = plan.get("normalize", [{} for _ in range(length)])
    require(isinstance(rules, list) and len(rules) == length, "one rule per key component")
    compiled = []
    for rule in rules:
        fields(rule, (), (*TRANSFORMS, "prefixes"))
        require(all(type(rule.get(k, False)) is bool for k in TRANSFORMS), "use true or false")
        raw = rule.get("prefixes", [])
        require(isinstance(raw, list) and all(map(label, raw)), "prefixes must be nonempty strings")
        prefixes = [normal(t, rule, "", []) for t in raw]
        require(all(sum(p.startswith(q) for q in prefixes) == 1 for p in prefixes),
                "overlapping or identical prefixes")
        compiled.append((rule, tuple(prefixes)))
    return factors, compiled


def locate(path, spec):
    fmt = path.suffix[1:].lower()
    fmt = {"db": "sqlite", "sqlite3": "sqlite", "db3": "sqlite", "ndjson": "jsonl"}.get(fmt, fmt)
    require(fmt in ("csv", "tsv", "jsonl", "json", "xlsx", "sqlite"), "unsupported input format")
    for key, allowed in (("sheet", fmt == "xlsx"), ("table", fmt == "sqlite"),
                         ("encoding", fmt not in ("xlsx", "sqlite"))):
        require(key not in spec or allowed, f"unexpected selector {key} for {fmt}")
    settings = dict(format=fmt, limit=None)
    if fmt == "xlsx":
        settings["sheet"] = spec.get("sheet")
        return reader.excel_rows, settings
    if fmt == "sqlite":
        settings["table"] = spec.get("table")
        return reader.sql_rows, settings
    settings["encoding"] = spec.get("encoding", "utf-8-sig")
    return reader.text_rows, settings


def observe(spec, row, loc, factors, rules):
    missing = spec.get("missing", {})

    def absent(v, kind):
        return not label(v) or v in missing.get(kind, ())

    problems, changes, key = [], [], []
    original = [row[col] for col in spec["keys"]]
    for field, text, (rule, prefixes) in zip(spec["keys"], original, rules):
        if absent(text, "keys"):
            key.append(None)
            continue
        text = normal(text, rule, field, changes)
        for prefix in prefixes:
            if text.startswith(prefix):
                after = text[len(prefix):]
                changes.append(dict(field=field, op="prefix", before=text, after=after))
                text = normal(after, rule, field, changes)
                break
        key.append(None if absent(text, "keys") else text)
    if None in key:
        problems.append("missing_key")
    unit, raw = row[spec["unit"]], row[spec["value"]]
    factor, value, converted = None, None, None
    if absent(unit, "unit"):
        problems.append("missing_unit")
    elif unit not in factors:
        problems.append("unknown_unit")
    else:
        factor = factors[unit]
    if absent(raw, "value"):
        problems.append("missing_value")
    else:
        value = number(raw)
        if value is None:
            problems.append("invalid_value")
    if factor is not None and value is not None:
        with localcontext() as ctx:
            ctx.prec = len(factor.as_tuple().digits) + len(value.as_tuple().digits)
            converted = str(value * factor)
    member = dict(source=spec["id"], file=spec["file"], location=loc, raw_key=original,
                  raw_value=raw, raw_unit=unit, changes=changes, problems=problems,
                  factor=str(factor) if factor is not None else None, converted=converted)
    return tuple(key), member


def read_source(path, spec, factory, meta, factors, rules):
    observed = []
    with closing(factory(path, meta)) as stream:
        cols, _ = next(stream, ([], None))
        if not cols:
            return []
        require(all(map(label, cols)) and len(set(cols)) == len(cols), "invalid or duplicated header")
        absent = set(spec["keys"] + [spec["value"], spec["unit"]]) - set(cols)
        require(not absent, f"missing columns {sorted(absent)}")
        selected = {k: meta[k] for k in ("sheet", "table") if k in meta}
        for i, (values, loc) in enumerate(stream, 1):
            require(len(values) == len(cols), f"{loc}: column count mismatch")
            row = {k: reader.token(v) if v is not None else None for k, v in zip(cols, values)}
            observed.append(observe(spec, row, dict(record=i, **selected, **loc), factors, rules))
    return observed


def classify(key, members, tables, exceptions):
    counts = Counter(m["source"] for m in members)
    absent = [t for t in tables if t not in counts]
    repeated = [name for name, n in counts.items() if n > 1]
    if repeated:
        exceptions.append(dict(code="duplicate_key", key=key, sources=repeated, status="unresolved"))
    known = [(m["source"], Decimal(m["converted"])) for m in members if m["converted"] is not None]
    comparable = len({source for source, _ in known}) > 1
    conflict = comparable and len({value for _, value in known}) > 1
    if conflict:
        exceptions.append(dict(code="conflict", key=key))
    if len(counts) == 1:
        exceptions.append(dict(code="unmatched", key=key, absent_from=absent))
    elif absent:
        exceptions.append(dict(code="incomplete_coverage", key=key, absent_from=absent))
    if repeated or len(known) != len(members):
        status, action = "unresolved", "review"
        reason = "同表同键有多条记录，无法确认一一对应。" if repeated else "有值或单位无法核实，不能判定全组一致。"
        if conflict:
            reason += "已知换算值也存在差异。"
    elif conflict:
        status, action, reason = "conflict", "review", "同键的换算值不同，保留各行并核对来源。"
    elif comparable:
        status, action, reason = "consistent", "merge_candidate", "已出现的各表各一行且换算值相等，合并前须确认同一观测。"
    else:
        status, action, reason = "unmatched", "keep", "仅一张表有此键，保留原行并检查其他来源。"
    return dict(key=key, sources=list(counts), absent_from=absent,
                duplicate_candidate=len(counts) > 1, duplicate_within=repeated, status=status,
                agreement={"consistent": True, "conflict": False}.get(status),
                action=action, reason=reason, members=members)


def audit(config, out):
    content = config.read_bytes()
    plan = json.loads(content.decode("utf-8-sig"), object_pairs_hook=reader.unique,
                      parse_constant=reader.reject)
    factors, rules = validate(plan)
    exceptions, sources, by_key, fingerprints, identities = [], [], {}, {}, set()
    missing_keys = 0
    for spec in plan["tables"]:
        path = config.parent / spec["file"]
        require(path.resolve() != out.resolve(), "input path reserved for the report")
        factory, meta = locate(path, spec)
        src = dict(spec, rows=0, sha256=None)
        sources.append(src)
        try:
            stat = path.stat()
            require(path.is_file(), "expected a regular file")
            src["sha256"] = reader.digest(path)
            rows = read_source(path, spec, factory, meta, factors, rules)
        except (OSError, ValueError, LookupError, RuntimeError, ArithmeticError, EOFError,
                csv.Error, sqlite3.Error, zipfile.BadZipFile, SyntaxError) as exc:
            src["status"] = "unresolved"
            exceptions.append(dict(code="source_error", source=spec["id"], status="unresolved",
                                   reason=f"{type(exc).__name__}: {exc}"))
            continue
        require(fingerprints.setdefault(path, src["sha256"]) == src["sha256"], "source changed")
        identity = (stat.st_dev, stat.st_ino or str(path.resolve()), meta.get("sheet"), meta.get("table"))
        require(identity not in identities, "same physical table selected twice")
        identities.add(identity)
        src.update({k: v for k, v in meta.items() if k not in ("limit", "ddl")})
        src.update(rows=len(rows), status="read" if rows else "unresolved")
        if not rows:
            exceptions.append(dict(code="empty_table", source=spec["id"], status="unresolved",
                                   reason="没有数据行，不能核实此表。"))
        for key, member in rows:
            if None in key:
                missing_keys += 1
                exceptions.append(dict(code="missing_key", status="unresolved", member=member,
                                       action="review", reason="键不完整，单独待核，不参与配对。"))
            else:
                by_key.setdefault(key, []).append(member)
            for issue in member["problems"]:
                if issue != "missing_key":
                    exceptions.append(dict(code=issue, source=spec["id"], key=key,
                                           location=member["location"], status="unresolved"))
    table_ids = [s["id"] for s in sources]
    groups = [classify(key, records, table_ids, exceptions) for key, records in by_key.items()]
    counts = Counter(g["status"] for g in groups)
    rows = sum(s["rows"] for s in sources)
    require(sum(len(g["members"]) for g in groups) + missing_keys == rows, "row count mismatch")
    require(config.read_bytes() == content and all(reader.digest(p) == h for p, h in fingerprints.items()),
            "input changed during audit")
    summary = dict(rows=rows, missing_keys=missing_keys, groups=len(groups),
                   cross_table_candidates=sum(g["duplicate_candidate"] for g in groups),
                   exceptions=len(exceptions), **{k: counts[k] for k in (
                       "consistent", "conflict", "unresolved", "unmatched")})
    return dict(status="partial" if exceptions else "ok", metric=plan["metric"],
                target_unit=plan["target_unit"], evidence=plan["evidence"], factors=plan["factors"],
                normalize=plan.get("normalize", [{} for _ in rules]),
                plan_sha256=hashlib.sha256(content).hexdigest(), sources=sources, summary=summary,
                groups=groups, exceptions=exceptions,
                scope="只比较所列来源中已读入的同键表值。建议须核实，不执行合并、删行或回填。")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("plan", type=Path, help="cross-table comparison plan (JSON)")
    cli.add_argument("directory", type=Path, help="work directory for the new audit")
    args = cli.parse_args()
    out = args.directory / "cross_table_audit.json"
    try:
        require(not out.exists(), "choose a new directory, report already exists")
        report = audit(args.plan, out)
        payload = json.dumps(report, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        data = (payload + "\n").encode("utf-8")
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("xb") as stream:
            stream.write(data)
        print(json.dumps(dict(status=report["status"], summary=report["summary"], report=out.name)))
        return 0
    except Exception as exc:
        print(json.dumps(dict(status="error", reason=f"{type(exc).__name__}: {exc}")), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
