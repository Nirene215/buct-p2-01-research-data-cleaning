"""Conservative per-metric decoding; raw evidence and rule locations live in records."""
import re
from datetime import datetime, timezone
from decimal import Context, Decimal, Inexact, InvalidOperation, Rounded, localcontext


_GLYPHS = str.maketrans("０１２３４５６７８９＋－−．，Ｅｅ", "0123456789+--.,Ee")
_NUMBER = r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?"
_FIELDS = {"kind", "aliases", "missing"}
_NUMERIC = {"target", "units", "unit_aliases", "default_unit", "inline_unit", "decimal",
            "thousands", "numeric_missing", "hard", "soft"}


def _check(ok, message):
    if not ok:
        raise ValueError("value rule: " + message)


def _label(x):
    return isinstance(x, str) and x and x.strip() == x


def _decimal(x):
    """Strict JSON integer or decimal string. Bound coefficient/exponent before expansion."""
    _check(type(x) in (str, int), "use decimal strings or integers, not floats")
    s = str(x)
    if len(s) > 1024:
        raise OverflowError
    _check(re.fullmatch(_NUMBER, s), "invalid number " + repr(s))
    try:
        n = Decimal(s)
    except InvalidOperation as exc:
        raise OverflowError from exc
    if abs(n.as_tuple().exponent) > 1024:
        raise OverflowError
    return n


def _scale(spec):
    if isinstance(spec, dict):
        _check("factor" in spec and set(spec) <= {"factor", "offset"}, "bad unit transform")
        return _decimal(spec["factor"]), _decimal(spec.get("offset", 0))
    return _decimal(spec), Decimal(0)


def _validate_numeric(rule):
    point, group = rule.get("decimal", "."), rule.get("thousands", "")
    _check(point in (".", ",") and group in ("", ".", ",", " ", "\u00a0", "\u202f", "'")
           and point != group, "invalid decimal or thousands separators")
    sentinels = rule.get("numeric_missing", {})
    _check(len({_decimal(k) for k in sentinels}) == len(sentinels), "duplicate numeric sentinel")
    target, units = rule.get("target", ""), rule.get("units", {})
    aliases = rule.get("unit_aliases", {})
    _check(type(rule.get("inline_unit", False)) is bool, "inline_unit must be boolean")
    _check(isinstance(units, dict) and (target == "" or _label(target)), "bad units or target")
    if not target:
        _check(not (units or aliases or "default_unit" in rule or rule.get("inline_unit")),
               "unit rules need a target")
    known = set(units) | {target}
    for name, spec in units.items():
        factor, offset = _scale(spec)
        _check(_label(name) and factor > 0, "unit names must be nonblank and factors positive")
        _check(name != target or (factor == 1 and offset == 0), "target must use identity")
    _check(not (known & set(aliases)) and set(aliases.values()) <= known,
           "unit aliases must map new tokens directly to known units")
    if "default_unit" in rule:
        _check(_label(rule["default_unit"]) and rule["default_unit"] in known, "bad default_unit")
    for key in ("hard", "soft"):
        if key not in rule:
            continue
        bounds = rule[key]
        _check(isinstance(bounds, dict) and set(bounds) & {"min", "max"}
               and set(bounds) <= {"min", "max", "min_open", "max_open"}, "bad " + key)
        numbers = []
        for side in ("min", "max"):
            if side + "_open" in bounds:
                _check(side in bounds and type(bounds[side + "_open"]) is bool, "bad open bound")
            if side in bounds:
                numbers.append(_decimal(bounds[side]))
        if len(numbers) == 2:
            a, b = numbers
            _check(a < b or (a == b and not (bounds.get("min_open") or bounds.get("max_open"))),
                   "empty " + key + " interval")


def validate_rule(rule):
    _check(isinstance(rule, dict), "expected an object")
    kind = rule.get("kind", "number")
    numeric = kind in ("number", "integer")
    temporal = kind in ("date", "datetime")
    _check(numeric or temporal or kind == "text", "bad kind")
    extra = set(rule) - _FIELDS - (_NUMERIC if numeric else {"format", "to_utc"} if temporal else set())
    _check(not extra, f"unknown options {sorted(extra)}")
    for name in ("aliases", "unit_aliases", "missing", "numeric_missing"):
        obj = rule.get(name, {})
        _check(isinstance(obj, dict) and all((_label(k) or (k == "" and name == "missing"))
                                              and _label(v) for k, v in obj.items()), "bad " + name)
    aliases = rule.get("aliases", {})
    _check(not set(aliases).intersection(rule.get("missing", {}))
           and not set(aliases).intersection(aliases.values()), "ambiguous alias")
    if numeric:
        try:
            _validate_numeric(rule)
        except OverflowError as exc:
            raise ValueError("value rule: number too large") from exc
    if temporal:
        fmt = rule.get("format")
        _check(_label(fmt), "provide an explicit format")
        parts = re.findall(r"%(.)", fmt)
        if "to_utc" in rule:
            _check(type(rule["to_utc"]) is bool and kind == "datetime" and "z" in parts,
                   "to_utc requires datetime, a boolean, and an explicit %z offset")
        allowed = "Ymd" if kind == "date" else "YmdHMSfz"
        required = "Ymd" if kind == "date" else "YmdHM"
        _check(set(required) <= set(parts) <= set(allowed) and len(parts) == len(set(parts))
               and not fmt.endswith(("%", "Z")) and ("f" not in parts or "S" in parts),
               "use unambiguous date/time fields, %z for an offset")
        trial = datetime(2020, 11, 28, 13, 58, 59, 123456, timezone.utc)
        datetime.strptime(trial.strftime(fmt), fmt)


def _temporal(text, fmt):
    # strptime can silently choose between month 1/day 11 and month 11/day 1.
    if re.search(r"%[YmdHMSf]%[YmdHMSf]", fmt):
        pattern = re.escape(fmt)
        for part in "YmdHMSfz":
            token = {"Y": "[0-9]{4}", "f": "[0-9]{1,6}",
                     "z": "(?:Z|[+-][0-9]{2}:?[0-9]{2})"}.get(part, "[0-9]{2}")
            pattern = pattern.replace("%" + part, token)
        if not re.fullmatch(pattern, text):
            raise ValueError("ambiguous compact timestamp")
    return datetime.strptime(text, fmt)


def _parse(s, rule):
    s = s.translate(_GLYPHS)
    point, group = rule.get("decimal", "."), rule.get("thousands", "")
    if group and group in s:
        # Reject malformed grouping before removing any characters.
        pattern = (r"[+-]?[0-9]{1,3}(?:" + re.escape(group) + r"[0-9]{3})+"
                   + "(?:" + re.escape(point) + r"[0-9]*)?(?:[Ee][+-]?[0-9]+)?")
        _check(re.fullmatch(pattern, s), "bad thousands grouping")
        s = s.replace(group, "")
    if point == ",":
        _check("." not in s, "unexpected decimal point")
        s = s.replace(",", ".")
    return _decimal(s)


def _split(s, rule):
    """Extract a declared suffix only if a whole number does not already parse."""
    if rule.get("inline_unit"):
        try:
            _parse(s, rule)
        except ValueError:
            labels = set(rule.get("units", {})) | set(rule.get("unit_aliases", {})) | {rule["target"]}
            for suffix in sorted(labels, key=len, reverse=True):
                if s.endswith(suffix) and len(s) > len(suffix):
                    prefix = s[:-len(suffix)]
                    if prefix[-1].isspace() or not suffix[0].isdigit():
                        return prefix.rstrip(), suffix
    return s, ""


def _outside(x, limits):
    for side in ("min", "max"):
        if side in limits:
            n = _decimal(limits[side])
            if ((x < n if side == "min" else x > n) or (x == n and limits.get(side + "_open"))):
                return side
    return None


def evaluate(raw, unit, rule):
    """Call validate_rule once for each metric before processing its cells."""
    _check(isinstance(raw, str) and isinstance(unit, str), "expected source tokens as strings")
    kind, target = rule.get("kind", "number"), rule.get("target", "")
    flags, details = [], {}

    def finish(state, value=None, flag=None):
        if flag:
            flags.append(flag)
        return dict(value=value, unit=target, state=state, flags=flags, details=details)

    text = raw.strip()
    text = rule.get("aliases", {}).get(text, text)
    missing = rule.get("missing", {})
    try:
        text, suffix = (text, "") if text in missing else _split(text, rule)
    except OverflowError:
        return finish("review", flag="numeric_limit")
    if text != raw:
        flags.append("value_normalized")
        details["token"] = text

    units, aliases = rule.get("units", {}), rule.get("unit_aliases", {})
    column = aliases.get(unit.strip(), unit.strip())
    inline = aliases.get(suffix, suffix)
    if column != unit or inline != suffix:
        flags.append("unit_normalized")
    if suffix:
        details["inline_unit"] = suffix
    src = column or inline
    if not src and "default_unit" in rule:
        src = rule["default_unit"]
        flags.append("unit_defaulted")
    if src:
        details["source_unit"] = src
    unit_error = None
    if inline and column and inline != column:
        unit_error = "unit_conflict"
    elif src != target and src not in units:
        unit_error = "unit_unknown" if src else "unit_missing"
    if unit_error:
        flags.append(unit_error)

    if not text or text in missing:
        return finish("missing", flag="missing:" + missing.get(text, "blank"))
    if "\ufffd" in text:
        return finish("review", flag="damaged_text")
    if kind in ("text", "date", "datetime"):
        if unit_error:
            return finish("review")
        if kind == "text":
            return finish("ok", text)
        try:
            dt = _temporal(text, rule["format"])
            if rule.get("to_utc"):
                details["original_timestamp"] = dt.isoformat()
                dt = dt.astimezone(timezone.utc)
                flags.append("timezone_to_utc")
        except (ValueError, OverflowError):
            return finish("invalid", flag="invalid_date")
        iso = (dt.date() if kind == "date" else dt).isoformat()
        if iso != text and "value_normalized" not in flags:
            flags.append("value_normalized")
        return finish("ok", iso)

    if text.startswith(("<", ">", "≤", "≥", "＜", "＞")):
        return finish("review", flag="censored")
    try:
        x = _parse(text, rule)
    except ValueError:
        return finish("invalid", flag="invalid_number")
    except OverflowError:
        return finish("review", flag="numeric_limit")
    details["parsed"] = str(x)
    if format(x, "f") != text and "value_normalized" not in flags:
        flags.append("value_normalized")
    for code, reason in rule.get("numeric_missing", {}).items():
        if x == _decimal(code):
            return finish("missing", flag="missing:" + reason)
    if unit_error:
        return finish("review")

    # Each operand has <=1024 coefficient digits and |exponent| <=1024.
    # 8192 digits cover exact alignment even with an affine offset.
    y = x
    if src != target:
        factor, offset = _scale(units[src])
        with localcontext(Context(prec=8192)) as ctx:
            ctx.traps[Inexact] = ctx.traps[Rounded] = True
            y = x * factor
            if offset:
                y += offset
        flags.append("unit_conversion")
        details.update(factor=str(factor), offset=str(offset))
    details["converted"] = str(y)
    if kind == "integer" and y != y.to_integral_value():
        return finish("invalid", flag="non_integer")
    value = format(y, "f") if kind == "number" else format(y, ".0f")
    if kind == "integer" and value != format(y, "f") and "value_normalized" not in flags:
        flags.append("value_normalized")
    for level in ("hard", "soft"):
        side = _outside(y, rule.get(level, {}))
        if side:
            details.update(side=side, bounds=rule[level])
            if level == "hard":
                return finish("invalid", flag="hard_range")
            return finish("review", value, "soft_range")
    return finish("ok", value)
