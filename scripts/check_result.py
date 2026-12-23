"""Read-only structural checks. Exit 0 checked, 1 error, 2 manual review needed."""
import argparse
import json
import re
import sys
from decimal import Decimal, DecimalException
from pathlib import Path


def unique(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def nonfinite(value):
    raise ValueError(f"non-finite number: {value}")


def load(path):
    try:
        obj = json.loads(Path(path).read_text(encoding="utf-8"),
                         object_pairs_hook=unique, parse_float=Decimal, parse_constant=nonfinite)
        if not isinstance(obj, dict):
            raise ValueError("expected a JSON object")
        return obj
    except (OSError, ValueError, DecimalException, RecursionError) as exc:
        raise ValueError(f"{path}: {exc}") from exc


TYPES = {dict: "object", list: "array", str: "string", int: "integer",
         Decimal: "number", bool: "boolean", type(None): "null"}
ALIASES = {"dict": "object", "list": "array", "str": "string", "int": "integer",
           "float": "number", "bool": "boolean"}
WRAPPERS = ("result.json", "result_json", "result_schema", "result_json_schema", "schema",
            "result_json_contract")
FIELDS = ("properties", "fields", "required_fields", "required_keys", "result_json_fields",
          "result_fields", "required", "required_result_fields", "required_result_json_fields",
          "result_json_required_fields", "result_json_required_keys", "required_result_json_keys",
          "result_json_keys", "top_level_fields", "required_top_level_fields")
META = {"$schema", "$id", "description", "title", "notes", "instructions", "format",
        "version", "file", "filename", "path", "type"}
SPECIAL = {"oneOf", "anyOf", "allOf", "patternProperties", "additionalProperties",
           "schema_version", "required_artifacts", "required_files", "files", "deliverables"}


def read_fields(spec, review):
    """Yield candidate field names and their rules, leaving ambiguous text for review."""
    if isinstance(spec, list):
        for item in spec:
            if isinstance(item, str) and re.fullmatch(r"[\w-]+", item):
                yield item, {}
            elif isinstance(item, dict):
                name = next((item[k] for k in ("name", "field", "key")
                             if isinstance(item.get(k), str) and item[k].strip()), None)
                if name:
                    yield name, item
                else:
                    review.add("unrecognized field descriptor in list")
            else:
                review.add("inspect field list for prose or paths")
    elif isinstance(spec, dict):
        wrappers = [k for k in WRAPPERS if isinstance(spec.get(k), (dict, list))]
        fields = [k for k in FIELDS if isinstance(spec.get(k), (dict, list))]
        if wrappers or fields:
            for k in wrappers:
                yield from read_fields(spec[k], review)
            for k in fields:
                if isinstance(spec[k], dict):
                    yield from spec[k].items()
                else:
                    yield from read_fields(spec[k], review)
            ignored = {"additionalProperties"} if isinstance(spec.get("additionalProperties"), bool) else set()
            for k in set(spec) - set(wrappers + fields) - META - ignored:
                review.add(f"contract sibling: {k}")
        else:
            for k, rule in spec.items():
                if k in META | SPECIAL or k.startswith("$") or k in FIELDS + WRAPPERS:
                    review.add(f"field or metadata? {k}")
                else:
                    yield k, rule
    else:
        review.add("unrecognized output_contract")


def matches(value, expected):
    actual = TYPES[type(value)]
    return (actual == expected or (expected == "number" and actual == "integer")
            or (expected == "integer" and actual == "number" and value == value.to_integral_value()))


def equal(x, y):
    if isinstance(x, dict) and isinstance(y, dict):
        return x.keys() == y.keys() and all(equal(x[k], y[k]) for k in x)
    if isinstance(x, list) and isinstance(y, list):
        return len(x) == len(y) and all(equal(a, b) for a, b in zip(x, y))
    return matches(x, TYPES[type(y)]) and x == y


def check(value, spec, loc, errors, review):
    if isinstance(spec, str):
        spec = {"type": spec}
    if not isinstance(spec, dict):
        review.add(f"{loc}: custom rule")
        return
    supported = {"type", "properties", "items", "required", "additionalProperties", "enum", "const",
                 "name", "field", "key", "description", "title", "examples", "nullable"}
    for k in spec.keys() - supported:
        review.add(f"{loc}: {k}")
    if spec.get("nullable") is True and value is None:
        return
    if "const" in spec and not equal(value, spec["const"]):
        errors.append(f"{loc}: const mismatch")
    if "enum" in spec:
        if not isinstance(spec["enum"], list):
            review.add(f"{loc}: enum")
        elif not any(equal(value, choice) for choice in spec["enum"]):
            errors.append(f"{loc}: outside enum")
    if "type" in spec:
        types = spec["type"] if isinstance(spec["type"], list) else [spec["type"]]
        kinds = [ALIASES.get(t, t) for t in types if isinstance(t, str)]
        if not kinds or len(kinds) != len(types) or set(kinds) - set(TYPES.values()):
            review.add(f"{loc}: custom type or prose")
        elif not any(matches(value, t) for t in kinds):
            errors.append(f"{loc}: expected {kinds}, got {TYPES[type(value)]}")
            return
    if isinstance(value, list) and "items" in spec:
        for i, item in enumerate(value):
            check(item, spec["items"], f"{loc}[{i}]", errors, review)
    if isinstance(value, dict):
        required, props = spec.get("required", []), spec.get("properties", {})
        if isinstance(required, list) and all(isinstance(k, str) for k in required):
            for k in required:
                if k not in value:
                    errors.append(f"{loc}.{k}: missing")
        elif not isinstance(required, bool):
            review.add(f"{loc}: required")
        if not isinstance(props, dict):
            review.add(f"{loc}: properties")
            return
        for k, child in value.items():
            if k in props:
                check(child, props[k], f"{loc}.{k}", errors, review)
            elif spec.get("additionalProperties") is False:
                errors.append(f"{loc}.{k}: unexpected")
            elif isinstance(spec.get("additionalProperties"), dict):
                check(child, spec["additionalProperties"], f"{loc}.{k}", errors, review)


def link_audit(args, result, cid, errors, review):
    """Re-run local snapshots. Compare named checkpoints only when supplied in the result."""
    from pipeline import verify
    import csv
    csv.field_size_limit(16 * 1024 * 1024)
    root = args.audit.resolve()
    checks = verify(root, args.scratch)
    audit_id = load(root / "manifest.json")["case_id"]
    if type(audit_id) != type(cid) or audit_id != cid:
        errors.append("audit case_id mismatch")
    for field in ("analysis_readiness", "assumption_checks", "chart_choices", "database_fields",
                  "quality", "rules"):
        if field not in result:
            continue
        ref, doc = result[field], root / (field + ".json")
        if isinstance(ref, str) and ref.endswith(".json"):
            linked = (Path(args.result).resolve().parent / ref).resolve()
            if linked != doc.resolve():
                errors.append(f"{field}: link differs from audit file")
        elif isinstance(ref, dict) and "case_id" in ref:
            if not equal(ref, load(doc)):
                errors.append(f"{field}: inline document differs from audit file")
        else:
            review.add(f"{field}: compare custom projection with audit source")
    return checks


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("case")
    p.add_argument("result")
    p.add_argument("--require", nargs="+", action="extend", default=[])
    p.add_argument("--audit", type=Path, help="also verify an actual v2 evidence directory")
    p.add_argument("--scratch", type=Path, help="existing work directory for replay")
    args = p.parse_args()
    audit = None
    errors, review, names = [], set(), {"case_id", *args.require}
    try:
        case, result = load(args.case), load(args.result)
        cid = case.get("case_id")
        if type(cid) not in (str, int, Decimal) or not str(cid).strip():
            errors.append("case.json: missing or invalid case_id")
        elif "case_id" in result and (type(result["case_id"]) != type(cid) or result["case_id"] != cid):
            errors.append("result.json: case_id mismatch")
        contract = case.get("output_contract")
        rules = list(read_fields(contract, review))
        if not rules:
            review.add("no field list detected; compare with case.json and task.md")
        for key, rule in rules:
            names.add(key)
            if key in result:
                check(result[key], rule, key, errors, review)
        for key in sorted(names - result.keys()):
            errors.append(f"{key}: missing")
        while isinstance(contract, dict):
            if contract.get("additionalProperties") is False and isinstance(contract.get("properties"), dict):
                for key in sorted(result.keys() - contract["properties"].keys() - {"case_id"}):
                    errors.append(f"{key}: unexpected")
            contract = next((contract[k] for k in WRAPPERS if isinstance(contract.get(k), dict)), None)
        if args.audit:
            audit = link_audit(args, result, cid, errors, review)
    except Exception as exc:
        errors.append(str(exc))
    summary = dict(checked_fields=sorted(names), errors=errors[:50], manual_review=sorted(review)[:50],
                   error_count=len(errors), review_count=len(review))
    if args.audit:
        summary["audit"] = audit
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 1 if errors else 2 if review else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.exit(main())
