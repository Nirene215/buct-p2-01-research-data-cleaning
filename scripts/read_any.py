"""Optional format bridge to a CSV and a per-record provenance file."""
import argparse
import csv
import hashlib
import json
import math
import shutil
import sqlite3
import sys
import tempfile
import zipfile
from contextlib import closing
from itertools import islice
from pathlib import Path
from xml.etree.ElementTree import iterparse


def need(test, message):
    if not test:
        raise ValueError(message)


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def unique(pairs):
    obj = {}
    for key, value in pairs:
        need(key not in obj, f"duplicate JSON field {key!r}")
        obj[key] = value
    return obj


def reject(token):
    raise ValueError(f"non-finite JSON number: {token}")


# Lexical numbers (e.g. 1.2300e-6) must not pass through a binary float.
DECODER = json.JSONDecoder(parse_int=str, parse_float=str, object_pairs_hook=unique,
                           parse_constant=reject)


def objects(stream):
    """Read one flat object or an array, buffering one record plus a block."""
    buf = ""

    def peek():
        nonlocal buf
        buf = buf.lstrip(" \t\r\n")
        while not buf:
            chunk = stream.read(65536)
            if not chunk:
                return ""
            buf = chunk.lstrip(" \t\r\n")
        return buf[0]

    array = peek() == "["
    if array:
        buf = buf[1:]
    index = 0
    while not array or peek() != "]":
        if index:
            need(peek() == ",", "expected comma between JSON records")
            buf = buf[1:]
        need(peek() == "{", f"expected JSON object at index {index}")
        while True:
            try:
                obj, end = DECODER.raw_decode(buf)
                break
            except json.JSONDecodeError:
                block = stream.read(65536)
                if not block:
                    raise
                buf += block
        yield obj, {"pointer": f"/{index}" if array else ""}
        buf = buf[end:]
        index += 1
        if not array:
            break
    if array:
        buf = buf[1:]
    need(not peek(), "trailing content after JSON")


def lines(stream):
    for line, raw in enumerate(stream, 1):
        if raw.strip():
            try:
                yield DECODER.decode(raw), {"line": line}
            except ValueError as exc:
                raise ValueError(f"JSONL line {line}: {exc}") from exc


def text_rows(path, meta):
    with path.open(encoding=meta["encoding"], errors="strict", newline="") as f:
        fmt = meta["format"]
        if fmt in ("csv", "tsv"):
            reader = csv.reader(f, strict=True, delimiter="\t" if fmt == "tsv" else ",")
            yield next(reader, []), None
            while True:
                start = reader.line_num + 1
                values = next(reader, None)
                if values is None:
                    return
                if values:
                    yield values, {"line_start": start, "line_end": reader.line_num}
        cols = None
        for obj, loc in (objects(f) if fmt == "json" else lines(f)):
            need(isinstance(obj, dict), f"{loc}: expected a flat object")
            if cols is None:
                cols = list(obj)
                yield cols, None
            need(obj.keys() == set(cols), f"{loc}: inconsistent fields; map omitted keys explicitly")
            yield [obj[col] for col in cols], loc


def select_name(requested, names, option):
    if requested is None and len(names) == 1:
        return names[0]
    need(requested in names, f"select {option} by exact name from {names!r}")
    return requested


def sheet_tokens(stream):
    """Use original OOXML numeric tokens instead of openpyxl's rounded floats."""
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    for _, row in iterparse(stream, events=("end",)):
        if row.tag != ns + "row":
            continue
        raw = {}
        for c in row.iterfind(ns + "c"):
            if c.get("t", "n") in ("n", "d", "b"):
                token = c.findtext(ns + "v")
                if token:
                    raw[c.get("r")] = token
        yield int(row.attrib["r"]), raw
        row.clear()


def excel_rows(path, meta):
    try:
        import openpyxl
    except ImportError as exc:
        raise ValueError("XLSX requires optional openpyxl 3.1.x") from exc
    with closing(openpyxl.load_workbook(path, read_only=True, data_only=False, keep_links=False)) as book:
        name = select_name(meta["sheet"], [ws.title for ws in book.worksheets], "--sheet")
        sheet = book[name]
        meta.update(sheet=name, epoch=book.epoch.date().isoformat(), openpyxl=openpyxl.__version__)
        xml = getattr(sheet, "_worksheet_path", None)
        need(xml, "worksheet XML unavailable; cannot guarantee numeric precision")
        sheet.reset_dimensions()
        with zipfile.ZipFile(path) as archive, archive.open(xml) as stream:
            tokens = sheet_tokens(stream)
            physical, raw = next(tokens, (None, {}))
            width = None
            for number, row in enumerate(sheet.iter_rows(), 1):
                if physical != number:
                    need(not row or all(c.value is None for c in row), "worksheet row mismatch")
                    continue
                values, formats, types = [], {}, {}
                for c in row:
                    need(c.data_type != "f", f"formula at {name} row {number}; provide verified values")
                    if c.value is None:
                        values.append("" if c.data_type == "inlineStr" else None)
                        continue
                    if c.data_type in ("n", "b", "d"):
                        need(c.coordinate in raw, f"missing raw numeric token at {c.coordinate}")
                        values.append(raw[c.coordinate])
                    else:
                        values.append(c.value)
                    if c.data_type in ("d", "b", "e"):
                        types[c.coordinate] = c.data_type
                    if c.number_format and c.number_format != "General":
                        formats[c.coordinate] = c.number_format
                while values and values[-1] is None:
                    values.pop()
                if values:
                    if width is None:
                        width = len(values)
                        meta["header_row"] = number
                        yield values, None
                    else:
                        values.extend([None] * (width - len(values)))
                        loc = {"row": number}
                        if formats:
                            loc["formats"] = formats
                        if types:
                            loc["cell_types"] = types
                        yield values, loc
                physical, raw = next(tokens, (None, {}))
            need(physical is None, "incomplete worksheet scan")


def check_db(path):
    for suffix in ("-wal", "-journal"):
        other = path.with_name(path.name + suffix)
        need(not other.exists() or other.stat().st_size == 0,
             f"live SQLite {suffix} present; use a consistent standalone backup")


def sql_rows(path, meta):
    check_db(path)
    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        tables = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='table' "
                                 "AND substr(name,1,7) <> 'sqlite_' ORDER BY name"))
        name = select_name(meta["table"], list(tables), "--table")
        need(not tables[name].upper().startswith("CREATE VIRTUAL"), "unsupported virtual table")
        quoted = '"' + name.replace('"', '""') + '"'
        fields = [c for c in db.execute(f"PRAGMA table_xinfo({quoted})") if c[6] != 1]
        cols = [c[1] for c in fields]
        pk = [c[1] for c in sorted(fields, key=lambda x: x[5]) if c[5]]
        alias = next((a for a in ("_rowid_", "rowid", "oid") if a not in {k.lower() for k in cols}), None)
        if alias:
            try:
                db.execute(f"SELECT t.{alias} FROM {quoted} AS t LIMIT 0")
            except sqlite3.OperationalError as exc:
                if "no such column" not in str(exc):
                    raise
                alias = None
        need(alias or pk, "no accessible rowid or primary key")
        order = alias or ", ".join(str(cols.index(k) + 1) for k in pk)
        prefix = f"t.{alias}, " if alias else ""
        query = f"SELECT {prefix}t.* FROM {quoted} AS t ORDER BY {order}"
        if meta["limit"]:
            query += f" LIMIT {meta['limit']}"
        meta.update(table=name, query=query, primary_key=pk, ddl=tables[name])
        yield cols, None
        for i, data in enumerate(db.execute(query), 1):
            loc = {"query_row": i}
            if alias:
                loc["rowid"], *data = data
            if pk:
                loc["key"] = [data[cols.index(k)] for k in pk]
            yield data, loc
    check_db(path)


def token(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    need(isinstance(value, (int, float, str)), "nested or binary value needs an explicit adapter")
    need(not isinstance(value, float) or math.isfinite(value), "non-finite value")
    result = str(value)
    need("\0" not in result and "\ufffd" not in result, "NUL or replacement character; check encoding")
    return result


def emit(data, log):
    print(json.dumps(data, ensure_ascii=False, allow_nan=False), file=log)


def stage(src, args, meta, data, log):
    factory = {"sqlite": sql_rows, "xlsx": excel_rows}.get(meta["format"], text_rows)
    with closing(factory(src, meta)) as stream, data.open("w", encoding="utf-8", newline="") as out:
        cols, _ = next(stream, ([], None))
        need(cols and all(isinstance(c, str) and token(c).strip() for c in cols), "empty or invalid header")
        need(len(set(cols)) == len(cols), "duplicate column names")
        emit(dict(meta, columns=cols), log)
        writer = csv.writer(out)
        passthrough = meta["format"] == "csv"
        if not passthrough:
            writer.writerow(cols)
        n = 0
        for n, (row, loc) in enumerate(islice(stream, args.limit), 1):
            need(len(row) == len(cols), f"{loc}: expected {len(cols)} fields, got {len(row)}")
            nulls = [k for k, v in zip(cols, row) if v is None]
            if nulls:
                loc["null_fields"] = nulls
            try:
                values = [token(v) for v in row]
            except ValueError as exc:
                raise ValueError(f"{loc}: {exc}") from exc
            if not passthrough:
                writer.writerow(values)
            emit(dict(record=n, **loc), log)
        need(n, "table has no data rows")
        if passthrough and args.encoding:
            with src.open(encoding=args.encoding, newline="") as f:
                shutil.copyfileobj(f, out, 65536)
    if passthrough and not args.encoding:
        shutil.copyfile(src, data)
    if meta["format"] == "sqlite":
        check_db(src)
    need(digest(src) == meta["source_sha256"], "source changed during reading")
    sha = digest(data)
    if passthrough and not args.encoding:
        need(sha == meta["source_sha256"], "CSV byte mismatch")
    result = dict(status="ok", rows=n, csv_sha256=sha)
    if args.limit:
        result.update(status="partial", reason="preview only; rerun without --limit for full coverage")
    emit(result, log)
    return result


def convert(args):
    src, dest = args.source, args.dest
    sidecar = dest.with_name(dest.name + ".source.jsonl")
    need(dest.suffix.lower() == ".csv", "destination must end in .csv")
    need(not dest.exists() and not sidecar.exists(), "destination or provenance file already exists")
    fmt = src.suffix[1:].lower()
    fmt = {"db": "sqlite", "sqlite3": "sqlite", "db3": "sqlite", "ndjson": "jsonl"}.get(fmt, fmt)
    need(fmt in ("csv", "tsv", "json", "jsonl", "xlsx", "sqlite"), "unsupported source extension")
    need(args.sheet is None or fmt == "xlsx", "--sheet requires XLSX")
    need(args.table is None or fmt == "sqlite", "--table requires SQLite")
    need(args.limit is None or args.limit > 0, "--limit must be positive")
    need(not (fmt == "csv" and args.limit), "CSV is whole-file only; use pipeline.py scan --limit")
    meta = dict(source=src.name, source_sha256=digest(src), format=fmt, limit=args.limit)
    if fmt in ("sqlite", "xlsx"):
        need(args.encoding is None, "--encoding is only for text input")
        meta.update({"table": args.table} if fmt == "sqlite" else {"sheet": args.sheet})
    else:
        meta.update(encoding=args.encoding or "utf-8-sig")
    with tempfile.TemporaryDirectory(dir=dest.parent) as scratch:
        data = Path(scratch) / "staged.csv"
        trace = Path(scratch) / "source.jsonl"
        with trace.open("w", encoding="utf-8", newline="\n") as log:
            result = stage(src, args, meta, data, log)
        # Exclusive creates also protect against destinations appearing during conversion.
        created = []
        try:
            for staged, target in ((trace, sidecar), (data, dest)):
                with staged.open("rb") as f, target.open("xb") as out:
                    created.append(target)
                    shutil.copyfileobj(f, out)
        except BaseException:
            for target in created:
                target.unlink()
            raise
    return dict(result, csv=dest.name, provenance=sidecar.name)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("source", type=Path)
    p.add_argument("dest", type=Path)
    selection = p.add_mutually_exclusive_group()
    selection.add_argument("--sheet")
    selection.add_argument("--table")
    p.add_argument("--encoding", help="explicit input codec; opts CSV into UTF-8 transcoding")
    p.add_argument("--limit", type=int, help="positive row limit for previews of non-CSV sources")
    args = p.parse_args()
    try:
        result = convert(args)
    except UnicodeError as exc:
        result = dict(status="partial", reason=f"{exc}; check source bytes and specify --encoding")
    except Exception as exc:
        result = dict(status="partial", reason=f"{type(exc).__name__}: {exc}")
    emit(result, sys.stdout)
    return 0 if result["status"] == "ok" else 2


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.exit(main())
