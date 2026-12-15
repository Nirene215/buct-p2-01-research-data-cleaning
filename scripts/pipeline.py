"""Auditable aggregate-table cleaning, Python 3.9+ standard library."""
import argparse
import hashlib
import platform
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from check_result import load
from records import collect, compact, read_table, require, resolve, validate
from report import PRODUCTS, reconcile, save_json, write_products

VERSION = "1.0.0"
CODE = ("pipeline.py", "records.py", "values.py", "report.py", "check_result.py")
HERE = Path(__file__).resolve().parent


def sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1048576), b""):
            digest.update(chunk)
    return digest.hexdigest()


def snapshot(plan_path, folder):
    plan_path.stat()
    plan = load(plan_path)
    validate(plan)
    (folder / "input").mkdir()
    (folder / "scripts").mkdir()
    for name in CODE:
        shutil.copyfile(HERE / name, folder / "scripts" / name)
    files = []

    def copy(name, kind):
        path = plan_path.parent / name
        path.stat()
        require(path.is_file(), f"expected a file: {path}")
        ext = path.suffix.lower()
        rel = f"input/{len(files)+1:03d}{ext}"
        target = folder / rel
        shutil.copyfile(path, target)
        require(sha(path) == sha(target), f"source changed during copy: {path}")
        files.append(dict(role=kind, original=name, snapshot=rel, sha256=sha(target)))
        return rel

    original = copy(plan_path.name, "original_plan")
    require(plan == load(folder / original), "plan changed during read")
    for src in plan["sources"]:
        src["file"] = copy(src["file"], src["id"])
    plan["evidence"] = [copy(path, "evidence") for path in plan.get("evidence", [])]
    save_json(folder / "plan.json", plan)
    return files


def generate(bundle, dest):
    plan = load(bundle / "plan.json")
    validate(plan)
    cells, profiles = collect(plan, bundle)
    groups = resolve(plan, cells)
    return write_products(dest, plan, profiles, cells, groups)


def run(path, folder):
    files = snapshot(path, folder)
    checks = generate(folder, folder)
    manifest = dict(engine=VERSION, case_id=load(folder / "plan.json")["case_id"],
                    python=platform.python_version(), random_seed=None, dependencies="stdlib",
                    completed_utc=datetime.now(timezone.utc).isoformat(), inputs=files,
                    checks=checks, check_status="reconciled", replay="python -B scripts/pipeline.py run plan.json NEW_DIR",
                    sha256={p.relative_to(folder).as_posix(): sha(p)
                            for p in sorted(folder.rglob("*")) if p.is_file()})
    save_json(folder / "manifest.json", manifest)
    return checks


def verify(folder, scratch):
    manifest = load(folder / "manifest.json")
    hashes = manifest["sha256"]
    required = {"plan.json", *PRODUCTS, *("scripts/" + name for name in CODE)}
    required.update(item["snapshot"] for item in manifest["inputs"])
    require(required == set(hashes), "unexpected/missing manifest entry")
    for rel, digest in hashes.items():
        path = (folder / rel).resolve()
        require(folder in path.parents and sha(path) == digest, f"digest mismatch: {rel}")
    for name in CODE:
        require(sha(HERE / name) == hashes["scripts/" + name], f"version differs: {name}")
    plan = load(folder / "plan.json")
    require(plan["case_id"] == manifest["case_id"], "case_id mismatch")
    for rel in [s["file"] for s in plan["sources"]] + plan.get("evidence", []):
        require(rel.startswith("input/") and rel in hashes, "input outside bundle")
    checks = reconcile(folder)
    require(checks == manifest["checks"], "summary changed")
    with tempfile.TemporaryDirectory(dir=scratch) as tmp:
        generate(folder, Path(tmp))
        for rel in PRODUCTS:
            require(sha(Path(tmp) / rel) == hashes[rel], f"replay mismatch: {rel}")
    return checks


def scan(args):
    src = {"encoding": args.encoding}
    if args.delimiter:
        src["delimiter"] = "\t" if args.delimiter == r"\t" else args.delimiter
    require(args.limit >= 0, "limit must be nonnegative")
    info, rows = read_table(args.file, src, args.limit or None)
    info["scope"] = "full" if not args.limit else f"first <= {args.limit} rows"
    info["examples"] = [dict(start=a, end=b, raw=r) for a, b, r in rows[:3]]
    return info


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    probe = commands.add_parser("scan", help="inspect raw tokens; omit --limit to count all")
    probe.add_argument("file", type=Path)
    probe.add_argument("--encoding", default="utf-8-sig")
    probe.add_argument("--delimiter")
    probe.add_argument("--limit", type=int, default=0)
    job = commands.add_parser("run", help="write a new evidence directory")
    job.add_argument("plan", type=Path)
    job.add_argument("folder", type=Path)
    check = commands.add_parser("verify", help="check hashes, reconcile, then recompute from snapshots")
    check.add_argument("folder", type=Path)
    check.add_argument("--scratch", type=Path, help="existing working directory")
    args = cli.parse_args()
    created = False
    try:
        if args.command == "scan":
            result = scan(args)
        elif args.command == "verify":
            result = verify(args.folder.resolve(), args.scratch)
        else:
            args.folder.mkdir(parents=True, exist_ok=False)
            created = True
            result = run(args.plan.resolve(), args.folder.resolve())
        print(compact(dict(operation=args.command, completed=True, result=result)))
        return 0
    except Exception as exc:
        missing = isinstance(exc, FileNotFoundError)
        msg = dict(operation=args.command, completed=False,
                   category="missing_material" if missing else "execution_error",
                   error=type(exc).__name__, detail=str(exc))
        if created:
            try:
                save_json(args.folder / "error.json", msg)
            except OSError as err:
                msg["log_error"] = str(err)
        print(compact(msg), file=sys.stderr)
        return 1


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.exit(main())
