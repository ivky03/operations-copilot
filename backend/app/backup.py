"""Back up, restore and verify: the database and the uploaded files, together.

    uv run python -m app.backup create  [--out backups]
    uv run python -m app.backup restore BACKUP_DIR --database NEW_DB [--bucket NEW_BUCKET]
    uv run python -m app.backup verify  BACKUP_DIR --database DB   [--bucket BUCKET]
    uv run python -m app.backup drill   [--out backups]      # all three, timed, then cleaned up

A backup is a folder:
    db.dump          pg_dump, custom format (compressed; restorable table by table)
    files/<bucket>/<key>   every uploaded file the database refers to (jobs.payload)
    manifest.json    when, from which database and migration, and a fingerprint of every
                     table (row count + checksum of its rows) and every file (SHA-256)

Why the manifest: "pg_restore finished without errors" doesn't prove the data came back. Verify
compares the restored database and files with the fingerprints taken at backup time, table by
table, including each published dataset table in the `datasets` schema.

Files the database refers to but storage no longer has are listed in the manifest as
`missing_files` rather than stopping the backup.

Restore never overwrites: it refuses a database that already exists. Roles are cluster-wide, so
the dump leaves out owners and privileges (--no-owner --no-acl) and restore re-applies the
read-only role's grants (app/query/executor.py), as on a fresh server.

pg_dump/pg_restore come from the PATH if installed (CI, a server), otherwise they run inside the
local Postgres container (`docker compose`), whose version always matches the server.
BACKUP_PG_CONTAINER names a different container.
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url

from app.aws import get_client
from app.config import get_settings
from app.query.executor import READER_GRANTS_SQL

DEFAULT_OUT = Path(__file__).resolve().parents[2] / "backups"  # git-ignored
COMPOSE_CONTAINER = "opscopilot-postgres-1"


class BackupError(RuntimeError):
    pass


# ----------------------------------------------------------------------------- Postgres tools


def _pg(tool: str, url: URL, args: list[str], stdin=None, stdout=None) -> None:
    """Run pg_dump/pg_restore against `url`, in the container if configured. The password is
    passed in the environment, never on the command line (visible in `ps`)."""
    container = get_settings().backup_pg_container
    if not container and not shutil.which(tool):
        container = COMPOSE_CONTAINER
    if container:
        cmd = ["docker", "exec", "-i", container, tool, "-U", url.username, "-d", url.database]
        env = None
    else:
        cmd = [tool, "-h", url.host, "-p", str(url.port or 5432), "-U", url.username]
        cmd += ["-d", url.database]
        env = {**os.environ, "PGPASSWORD": url.password or ""}
    done = subprocess.run(  # noqa: S603 - fixed tool names, no shell
        cmd + args, stdin=stdin, stdout=stdout, stderr=subprocess.PIPE, env=env, check=False
    )
    if done.returncode != 0:
        raise BackupError(f"{tool} failed: {done.stderr.decode(errors='replace')[-500:]}")


def _admin(url: URL):
    return create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")


# ----------------------------------------------------------------------------- fingerprints


def fingerprint_tables(url: URL) -> dict[str, dict]:
    """Row count and an MD5 of all rows (sorted) for every table in `public` and `datasets`."""
    engine = create_engine(url)
    out = {}
    with engine.connect() as conn:
        tables = conn.execute(
            text(
                "SELECT table_schema, table_name FROM information_schema.tables "
                "WHERE table_schema IN ('public', 'datasets') AND table_type = 'BASE TABLE' "
                "ORDER BY 1, 2"
            )
        ).all()
        for schema, name in tables:
            ident = f'"{schema}"."{name}"'  # names come from the catalog, not from users
            count, digest = conn.execute(
                text(
                    f"SELECT count(*), md5(coalesce(string_agg(t::text, E'\\n' "  # noqa: S608
                    f"ORDER BY t::text), '')) FROM {ident} t"
                )
            ).one()
            out[f"{schema}.{name}"] = {"rows": count, "md5": digest}
    engine.dispose()
    return out


def _referenced_files(url: URL) -> list[tuple[str, str]]:
    engine = create_engine(url)
    with engine.connect() as conn:
        payloads = conn.scalars(text("SELECT payload FROM jobs")).all()
    engine.dispose()
    return sorted({(p["bucket"], key) for p in payloads for key in p.get("keys", {}).values()})


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ----------------------------------------------------------------------------- commands


def create(out: Path = DEFAULT_OUT, database_url: str | None = None) -> Path:
    url = make_url(database_url or get_settings().database_url)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    folder = out / f"{url.database}-{stamp}"
    (folder / "files").mkdir(parents=True)
    # Fingerprints first, then the dump: on a busy database, rows written in between would be
    # in the dump but not the manifest. Verify would then report it, rather than hide it.
    tables = fingerprint_tables(url)
    with (folder / "db.dump").open("wb") as f:
        _pg("pg_dump", url, ["--format=custom", "--no-owner", "--no-acl"], stdout=f)
    s3, files, missing = get_client("s3"), {}, []
    for bucket, key in _referenced_files(url):
        try:
            body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
        except s3.exceptions.NoSuchKey:
            # Already gone from storage. A backup records the state it finds; it doesn't refuse
            # to run. The drill reports these, so someone looks at why.
            missing.append(f"{bucket}/{key}")
            continue
        target = folder / "files" / bucket / key
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
        files[f"{bucket}/{key}"] = _sha256(body)
    engine = create_engine(url)
    with engine.connect() as conn:
        revision = conn.scalar(text("SELECT version_num FROM alembic_version"))
    engine.dispose()
    manifest = {
        "created_at": datetime.now(UTC).isoformat(),
        "database": url.database,
        "alembic_revision": revision,
        "tables": tables,
        "files": files,
        "missing_files": missing,  # referred to by the database, absent from storage
        "dump_bytes": (folder / "db.dump").stat().st_size,
    }
    (folder / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return folder


def restore(folder: Path, database: str, bucket: str | None = None) -> None:
    base = make_url(get_settings().database_url)
    target = base.set(database=database)
    admin = _admin(base)
    with admin.connect() as conn:
        if conn.scalar(text("SELECT 1 FROM pg_database WHERE datname = :d"), {"d": database}):
            raise BackupError(f"Database {database} already exists; restore never overwrites.")
        conn.execute(text(f'CREATE DATABASE "{database}"'))
    admin.dispose()
    with (folder / "db.dump").open("rb") as f:
        _pg("pg_restore", target, ["--no-owner", "--no-acl", "--exit-on-error"], stdin=f)
    engine = create_engine(target)
    with engine.begin() as conn:
        for statement in READER_GRANTS_SQL:
            conn.execute(text(statement))
    engine.dispose()
    manifest = json.loads((folder / "manifest.json").read_text())
    s3 = get_client("s3")
    made = set()
    for name in manifest["files"]:
        original_bucket, key = name.split("/", 1)
        dest = bucket or original_bucket
        if dest not in made:
            existing = {b["Name"] for b in s3.list_buckets().get("Buckets", [])}
            if dest not in existing:
                s3.create_bucket(Bucket=dest)
            made.add(dest)
        body = (folder / "files" / original_bucket / key).read_bytes()
        s3.put_object(Bucket=dest, Key=key, Body=body)


def verify(folder: Path, database: str, bucket: str | None = None) -> list[str]:
    """Differences between the backup's fingerprints and what is restored. [] = identical."""
    manifest = json.loads((folder / "manifest.json").read_text())
    url = make_url(get_settings().database_url).set(database=database)
    problems = []
    restored = fingerprint_tables(url)
    for table, expected in manifest["tables"].items():
        got = restored.get(table)
        if got is None:
            problems.append(f"{table}: missing")
        elif got != expected:
            same = "same" if got["md5"] == expected["md5"] else "differs"
            problems.append(
                f"{table}: {got['rows']} rows (expected {expected['rows']}), checksum {same}"
            )
    problems += [f"{t}: not in the backup" for t in restored.keys() - manifest["tables"].keys()]
    s3 = get_client("s3")
    for name, digest in manifest["files"].items():
        original_bucket, key = name.split("/", 1)
        try:
            body = s3.get_object(Bucket=bucket or original_bucket, Key=key)["Body"].read()
        except s3.exceptions.NoSuchKey:
            problems.append(f"file {name}: missing")
            continue
        if _sha256(body) != digest:
            problems.append(f"file {name}: contents differ")
    return problems


def drop(database: str, bucket: str | None = None) -> None:
    """Remove a drill's database (and bucket). Refuses the application's own database."""
    if database == make_url(get_settings().database_url).database:
        raise BackupError("Refusing to drop the database the application uses.")
    admin = _admin(make_url(get_settings().database_url))
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)'))
    admin.dispose()
    if bucket and _bucket_exists(bucket):  # a restore with no files makes no bucket
        s3 = get_client("s3")
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
            keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
            if keys:
                s3.delete_objects(Bucket=bucket, Delete={"Objects": keys})
        s3.delete_bucket(Bucket=bucket)


def drill(out: Path = DEFAULT_OUT, keep: bool = False) -> dict:
    """Back up the configured database, restore it under a new name and bucket, verify, time."""
    source = make_url(get_settings().database_url).database
    database, bucket = f"{source}_restore_drill", "opscopilot-restore-drill"
    drop(database, bucket)  # a previous drill's leftovers, if any
    timings = {}
    start = time.monotonic()
    folder = create(out)
    timings["backup_s"] = round(time.monotonic() - start, 1)
    start = time.monotonic()
    restore(folder, database, bucket)
    timings["restore_s"] = round(time.monotonic() - start, 1)
    start = time.monotonic()
    problems = verify(folder, database, bucket)
    timings["verify_s"] = round(time.monotonic() - start, 1)
    manifest = json.loads((folder / "manifest.json").read_text())
    if not keep:
        drop(database, bucket)
    return {
        "backup": str(folder),
        "source": source,
        "restored_as": database,
        "tables": len(manifest["tables"]),
        "rows": sum(t["rows"] for t in manifest["tables"].values()),
        "files": len(manifest["files"]),
        "missing_files": manifest["missing_files"],
        "dump_bytes": manifest["dump_bytes"],
        **timings,
        "problems": problems,
    }


def _bucket_exists(name: str) -> bool:
    return name in {b["Name"] for b in get_client("s3").list_buckets().get("Buckets", [])}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    c = sub.add_parser("create")
    c.add_argument("--out", type=Path, default=DEFAULT_OUT)
    for name in ("restore", "verify"):
        p = sub.add_parser(name)
        p.add_argument("folder", type=Path)
        p.add_argument("--database", required=True)
        p.add_argument("--bucket")
    d = sub.add_parser("drill")
    d.add_argument("--out", type=Path, default=DEFAULT_OUT)
    d.add_argument("--keep", action="store_true", help="keep the restored database and bucket")
    args = parser.parse_args(argv)
    if args.command == "create":
        print(create(args.out))
    elif args.command == "restore":
        restore(args.folder, args.database, args.bucket)
        print(f"Restored into {args.database}. Check it: python -m app.backup verify ...")
    elif args.command == "verify":
        problems = verify(args.folder, args.database, args.bucket)
        print("\n".join(problems) or "Identical to the backup: every table and file matches.")
        return 1 if problems else 0
    else:
        report = drill(args.out, args.keep)
        print(json.dumps(report, indent=2))
        return 1 if report["problems"] else 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
