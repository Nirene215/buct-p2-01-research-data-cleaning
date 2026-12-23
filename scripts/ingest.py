"""Decode one selected table. Never infer scientific units, missing codes or keys."""
import codecs
import csv
import io
import json
import math
import re
import sqlite3
import zipfile
from contextlib import closing, contextmanager
from datetime import date, time, timedelta
from itertools import islice
from pathlib import Path


class Row(dict):
    """String tokens compatible with records.py, with provenance outside column names."""
    __slots__ = ("locator", "null_fields", "absent_fields")


def _need(ok, message):
    if not ok:
        raise ValueError(message)


def _format(path, src):
    fmt = src.get("format") or "auto"
    _need(isinstance(fmt, str), "format must be a string")
    fmt = fmt.lower()
    if fmt == "auto":
        fmt = path.suffix[1:].lower()
        with path.open("rb") as f:
            head = f.read(64)
        if head.startswith(b"SQLite format 3\0"):
            fmt = "sqlite"
        elif head.startswith(b"PK\x03\x04") and zipfile.is_zipfile(path):
            fmt = "xlsx"
    fmt = {"db": "sqlite", "db3": "sqlite", "sqlite3": "sqlite",
           "ndjson": "jsonl", "xlsm": "xlsx"}.get(fmt, fmt)
    _need(fmt in ("csv", "tsv", "txt", "json", "jsonl", "xlsx", "sqlite"),
          "unsupported format; set format for an unlabelled text source")
    for option, expected in (("sheet", "xlsx"), ("table", "sqlite")):
        _need(option not in src or fmt == expected, f"{option} is only for {expected}")
    return fmt


def _decode(path, src, info):
    data = path.read_bytes()
    enc = src.get("encoding") or "auto"
    _need(isinstance(enc, str), "encoding must be a string")
    if enc.lower() == "auto":
        if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
            enc = "utf-32"
        elif data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            enc = "utf-16"
        elif data.startswith(codecs.BOM_UTF8):
            enc = "utf-8-sig"
        else:
            choices = []
            for codec in ("utf-8", "gb18030", "cp1252"):
                try:
                    data.decode(codec, "strict")
                except UnicodeError:
                    continue
                choices.append(codec)
                if codec == "utf-8":
                    break
            _need(choices, "no strict UTF-8/GB18030/CP1252 decoding; check encoding")
            enc = choices[0]
            info["encoding_candidates"] = choices
            if len(choices) > 1:
                info["warnings"].append("ambiguous encoding: verify tokens and set encoding explicitly")
            elif enc == "cp1252":
                info["warnings"].append("CP1252 fallback: confirm encoding against the source")
    if codecs.lookup(enc).name == "utf-8" and data.startswith(codecs.BOM_UTF8):
        enc = "utf-8-sig"
    info["encoding"] = enc
    text = data.decode(enc, "strict")
    _need("\0" not in text, "NUL in input; check encoding or file type")
    return text


def _delimiter(text, src, info):
    sep = src.get("delimiter")
    if sep is not None and sep != "auto":
        _need(isinstance(sep, str) and len(sep) == 1 and sep not in '\r\n"\0', "bad delimiter")
        return sep
    first = "\t" if info["format"] == "tsv" else ","
    # Score logical rows with real CSV quoting. Decimal commas in a data
    # column alone cannot turn a semicolon header into comma-separated fields.
    scores = {}
    for sep in dict.fromkeys([first, ",", "\t", ";", "|"]):
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=sep, strict=True)
        try:
            sample = list(islice((r for r in reader if r), 32))
        except csv.Error:
            continue
        if sample and len(sample[0]) > 1:
            width = len(sample[0])
            scores[sep] = sum(len(r) == width for r in sample) / len(sample)
    if not scores:
        return first
    winners = [sep for sep, score in scores.items() if score == max(scores.values())]
    if len(winners) > 1:
        info["warnings"].append(f"ambiguous delimiters {winners!r}; verify and set delimiter")
    return winners[0]


def _start(info, header):
    _need(header and all(isinstance(x, str) and x.strip() for x in header), "empty input/header")
    _need(len(set(header)) == len(header), "repeated header")
    _need(not any("\0" in x or "\ufffd" in x for x in header), "damaged header")
    for x in header:
        x.encode("utf-8", "strict")
    info["columns"] = header
    for field in ("blank_counts", "suspect_text_counts", "null_counts", "absent_counts"):
        info[field] = dict.fromkeys(header, 0)


def _token(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("non-finite value")
    if isinstance(value, (int, float, timedelta)):
        return str(value)
    raise ValueError(f"unsupported cell type {type(value).__name__}; provide an explicit adapter")


_DAMAGED = re.compile(r"[\ufffd\ud800-\udfff]|ï»¿|Ã[\x80-\xbf]|Â[\x80-\xbf]|â€")


def _add(info, rows, start, end, values, loc, absent=()):
    cols = info["columns"]
    _need(len(values) == len(cols), f"row {start}: {len(values)} cells vs {len(cols)} headers")
    row = Row()
    row.locator, row.null_fields, row.absent_fields = loc, [], list(absent)
    for key, v in zip(cols, values):
        try:
            token = _token(v)
        except ValueError as exc:
            raise ValueError(f"row {start}, {key}: {exc}") from exc
        if "\0" in token or (not token.isascii() and _DAMAGED.search(token)):
            _need("\0" not in token and not re.search(r"[\ud800-\udfff]", token),
                  f"row {start}, {key}: NUL or invalid Unicode")
            info["suspect_text_counts"][key] += 1
        if key in absent:
            info["absent_counts"][key] += 1
        elif v is None:
            row.null_fields.append(key)
            info["null_counts"][key] += 1
        if not token.strip():
            info["blank_counts"][key] += 1
        row[key] = token
    rows.append((start, end, row))


def _csv(text, src, info, rows, limit):
    info["delimiter"] = _delimiter(text, src, info)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=info["delimiter"], strict=True)
    while "columns" not in info or limit is None or len(rows) < limit:
        start = reader.line_num + 1
        vals = next(reader, None)
        if vals is None:
            break
        if not vals:
            info["blank_lines"].append(start)
        elif "columns" not in info:
            _start(info, vals)
            info["header_line"] = start
        else:
            _add(info, rows, start, reader.line_num, vals,
                 {"line_start": start, "line_end": reader.line_num})


def _unique(pairs):
    d = {}
    for k, v in pairs:
        _need(k not in d, f"duplicate JSON field {k!r}")
        d[k] = v
    return d


def _invalid(s):
    raise ValueError(f"non-finite JSON token {s}")


def _json(text, info, rows, limit):
    def parse(data):
        return json.loads(data, parse_int=str, parse_float=str, object_pairs_hook=_unique,
                          parse_constant=_invalid)

    records = []
    if info["format"] == "jsonl":
        for i, line in enumerate(io.StringIO(text, newline=""), 1):
            if limit is not None and len(records) >= max(1, limit):
                break
            if not line.strip():
                info["blank_lines"].append(i)
                continue
            try:
                records.append((i, parse(line), {"line": i}))
            except ValueError as exc:
                raise ValueError(f"JSONL line {i}: {exc}") from exc
    else:
        data = parse(text)
        if isinstance(data, dict):
            records.append((1, data, {"json_pointer": ""}))
        else:
            _need(isinstance(data, list), "expected JSON object or array of records")
            for i, obj in enumerate(islice(data, None if limit is None else max(1, limit))):
                records.append((i + 1, obj, {"json_pointer": f"/{i}"}))
    _need(all(isinstance(obj, dict) for _, obj, _ in records), "expected JSON object per record")
    cols = list(dict.fromkeys(k for _, obj, _ in records for k in obj))
    _start(info, cols)
    for i, obj, loc in islice(records, limit):
        _add(info, rows, i, i, [obj.get(k) for k in cols], loc, [k for k in cols if k not in obj])


def _select(names, src, key):
    if key not in src:
        _need(len(names) == 1, f"select one {key} explicitly from {names!r}")
        return names[0]
    _need(src[key] in names, f"unknown {key} {src[key]!r}; available: {names!r}")
    return src[key]


@contextmanager
def _book(path):
    try:
        import openpyxl
    except ImportError as exc:
        raise ValueError("XLSX requires openpyxl >= 3.1; inspect available resources") from exc
    with path.open("rb") as stream:
        workbook = openpyxl.load_workbook(stream, read_only=True, data_only=False, keep_links=False)
        with closing(workbook):
            yield workbook


def _excel(path, src, info, rows, limit):
    with _book(path) as book:
        names = [ws.title for ws in book.worksheets]
        name = _select(names, src, "sheet")
        ws = book[name]
        info.update(sheet=name, sheets=names, date_epoch=book.epoch.date().isoformat())
        ws.reset_dimensions()
        for i, cells in enumerate(ws.iter_rows(), 1):
            if "columns" in info and limit is not None and len(rows) >= limit:
                break
            vals = ["" if c.value is None and c.data_type == "inlineStr" else c.value for c in cells]
            while vals and vals[-1] is None:
                vals.pop()
            if not vals:
                info["blank_lines"].append(i)
            elif "columns" not in info:
                _need(not any(c.data_type in ("e", "f") for c in cells), "error/formula in header")
                _start(info, [_token(v) for v in vals])
                info["header_line"] = i
            else:
                cols = info["columns"]
                vals.extend([None] * (len(cols) - len(vals)))
                loc = {"sheet": name, "row": i}
                for typ, key in (("f", "formula_fields"), ("e", "error_fields")):
                    marked = [k for k, c in zip(cols, cells) if c.data_type == typ]
                    if marked:
                        loc[key] = marked
                        if key not in info:
                            info["warnings"].append(f"{key}: inspect source cells; no formula evaluation")
                            info[key] = 0
                        info[key] += len(marked)
                _add(info, rows, i, i, vals, loc)


def check_snapshot(path):
    """Call before copying the original, too. A .db alone can omit committed WAL data."""
    path = Path(path)
    with path.open("rb") as f:
        if f.read(16) != b"SQLite format 3\0":
            return
    for suffix in ("-wal", "-journal"):
        sidecar = path.with_name(path.name + suffix)
        if sidecar.exists() and sidecar.stat().st_size:
            raise ValueError(f"SQLite {suffix} present; use a consistent standalone snapshot")


@contextmanager
def _connect(path):
    check_snapshot(path)
    # Never create a database or sidecars, load extensions, or execute user-supplied SQL.
    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        catalog = db.execute(
            "SELECT name,type,sql FROM main.sqlite_master WHERE type IN ('table','view') "
            "AND substr(name,1,7) <> 'sqlite_' ORDER BY name COLLATE BINARY").fetchall()
        yield db, {name: (kind, ddl) for name, kind, ddl in catalog}


def _quote(identifier):
    return '"' + identifier.replace('"', '""') + '"'


def _metadata(db, table, kind, ddl, src):
    name = _quote(table)
    columns = [r for r in db.execute(f"PRAGMA main.table_xinfo({name})") if r[6] != 1]
    _need(columns, "no visible SQL columns")
    keys = [r[1] for r in sorted(columns, key=lambda r: r[5]) if r[5]]
    foreign = [dict(id=i, seq=j, table=t, column=c, target_column=d, on_update=u, on_delete=v, match=m)
               for i, j, t, c, d, u, v, m in db.execute(f"PRAGMA main.foreign_key_list({name})")]
    units, nulls = src.get("units", {}), src.get("null_semantics", {})
    fields = [dict(name=k, type=declared, pk=pk, not_null=bool(nn), default=default,
                   generated=hidden in (2, 3), unit=units.get(k), null_semantics=nulls.get(k))
              for _, k, declared, nn, default, pk, hidden in columns]
    rowid = None
    if kind == "table":
        used = {r[1].lower() for r in columns}
        alias = next((k for k in ("_rowid_", "rowid", "oid") if k not in used), None)
        if alias:
            try:
                db.execute(f"SELECT t.{alias} FROM main.{name} AS t LIMIT 0")
                rowid = alias
            except sqlite3.OperationalError as exc:
                if "no such column" not in str(exc):
                    raise
    order = ["t." + _quote(k) + " COLLATE BINARY" for k in keys]
    if rowid:
        order.append("t." + rowid)
    elif not keys:
        order = ["t." + _quote(r[1]) + " COLLATE BINARY" for r in columns]
    prefix = f"t.{rowid}, " if rowid else ""
    query = f"SELECT {prefix}t.* FROM main.{name} AS t ORDER BY " + ", ".join(order)
    return dict(table=table, kind=kind, query=query, fields=fields, ddl=ddl,
                primary_key=keys, foreign_keys=foreign, rowid_alias=rowid)


def _sqlite(path, src, info, rows, limit):
    with _connect(path) as (db, catalog):
        table = _select(list(catalog), src, "table")
        meta = _metadata(db, table, *catalog[table], src)
        info.update(database=meta, table=table, tables=list(catalog))
        _start(info, [f["name"] for f in meta["fields"]])
        types = {str: "text", int: "integer", float: "real", type(None): "null"}
        for field in meta["fields"]:
            field["storage_counts"] = {}
        cursor = db.execute(meta["query"])
        for i, values in enumerate(islice(cursor, limit), 1):
            loc = {"table": table, "query_row": i}
            if meta["rowid_alias"]:
                loc["rowid"], *values = values
            _add(info, rows, i, i, values, loc)
            for field, value in zip(meta["fields"], values):
                counts = field["storage_counts"]
                category = types[type(value)]
                counts[category] = counts.get(category, 0) + 1
            if meta["primary_key"]:
                row = rows[-1][2]
                loc["primary_key"] = {k: None if k in row.null_fields else row[k]
                                      for k in meta["primary_key"]}
        for field in meta["fields"]:
            field["null_count"] = info["null_counts"][field["name"]]
        meta["rows_read"] = len(rows)
        meta["limit"] = limit


def _maps(src):
    for key in ("units", "null_semantics"):
        mapping = src.get(key, {})
        _need(isinstance(mapping, dict) and
              all(isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
                  for k, v in mapping.items()), f"{key} must map column names to descriptions")


def inspect_file(path, src):
    """Inventory a multi-table source without selecting its first sheet or table."""
    path = Path(path)
    _maps(src)
    fmt = _format(path, src)
    info = {"format": fmt, "warnings": []}
    if fmt == "xlsx":
        with _book(path) as book:
            info["sheets"] = [ws.title for ws in book.worksheets]
            info["sheet_states"] = {ws.title: ws.sheet_state for ws in book.worksheets}
    elif fmt == "sqlite":
        with _connect(path) as (db, catalog):
            info.update(tables=list(catalog), database={})
            for table, (kind, ddl) in catalog.items():
                cfg = src if table == src.get("table") or len(catalog) == 1 else {}
                try:
                    info["database"][table] = _metadata(db, table, kind, ddl, cfg)
                except (sqlite3.Error, ValueError) as exc:
                    info["database"][table] = dict(table=table, kind=kind, error=str(exc))
                    info["warnings"].append(f"schema unavailable: {table}")
    else:
        text = _decode(path, src, info)
        if fmt not in ("json", "jsonl"):
            info["delimiter"] = _delimiter(text, src, info)
    return info


def read_table(path, src, limit=None):
    """Return (profile, [(start, end, string_row), ...]). Counts cover read rows only."""
    _need(limit is None or type(limit) is int and limit >= 0, "invalid row limit")
    _maps(src)
    path = Path(path)
    fmt = _format(path, src)
    info = dict(format=fmt, blank_lines=[], warnings=[])
    rows = []
    if fmt == "xlsx":
        _excel(path, src, info, rows, limit)
    elif fmt == "sqlite":
        _sqlite(path, src, info, rows, limit)
    else:
        text = _decode(path, src, info)
        if fmt in ("json", "jsonl"):
            _json(text, info, rows, limit)
        else:
            _csv(text, src, info, rows, limit)
    _need("columns" in info, "empty input/header")
    info["rows"] = len(rows)
    for key in ("units", "null_semantics"):
        if key in src:
            _need(set(src[key]).issubset(info["columns"]), f"{key}: annotations for unknown column")
            info[key] = src[key]
    if not rows and limit != 0:
        info["warnings"].append("table has no data rows")
    if any(info["suspect_text_counts"].values()):
        info["warnings"].append("possible text corruption; inspect original tokens")
    return info, rows
