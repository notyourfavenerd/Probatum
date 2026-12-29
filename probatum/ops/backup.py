"""Create consistent database and object-store backups.

Examples:
  python -m probatum.ops.backup --database "$PROBATUM_DB" --output-dir ./backups
  python -m probatum.ops.backup --database "$PROBATUM_DB" --output-dir ./backups --include-object-store

SQLite backups use the online backup API. PostgreSQL backups use pg_dump's
custom format. Object-store backups are integrity-manifested (local) or copied
to an explicitly configured S3-compatible backup bucket/prefix.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote, parse_qsl, urlencode, urlsplit, urlunsplit


def _safe_pg_dsn(dsn: str) -> tuple[str, dict[str, str]]:
    parts = urlsplit(dsn)
    if not parts.scheme.startswith("postgres") or not parts.hostname:
        raise ValueError("invalid PostgreSQL DSN")
    env: dict[str, str] = {}
    if parts.password is not None:
        env["PGPASSWORD"] = unquote(parts.password)
    userinfo = quote(unquote(parts.username), safe="") + "@" if parts.username else ""
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    if parts.port:
        host += f":{parts.port}"
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k.lower() != "password"]
    safe = urlunsplit((parts.scheme, userinfo + host, parts.path, urlencode(query), ""))
    return safe, env


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def backup_database(database: str, destination: Path) -> dict:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".partial")
    temporary.unlink(missing_ok=True)
    if database.startswith(("postgres://", "postgresql://")):
        pg_dump = shutil.which("pg_dump")
        if not pg_dump:
            raise RuntimeError("pg_dump is required for PostgreSQL backups; install the PostgreSQL client tools")
        safe_dsn, child_env = _safe_pg_dsn(database)
        env = os.environ.copy(); env.update(child_env)
        try:
            subprocess.run([pg_dump, "--format=custom", "--no-owner", "--no-acl",
                            "--file", str(temporary), "--dbname", safe_dsn],
                           check=True, env=env, capture_output=True, text=True, timeout=3600)
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f"pg_dump failed: {(exc.stderr or '')[-1000:]}") from exc
        kind = "postgresql_custom_dump"
    else:
        source = Path(database).expanduser()
        if not source.is_file():
            raise FileNotFoundError(source)
        src = sqlite3.connect(f"file:{source.resolve()}?mode=ro", uri=True, timeout=30)
        dst = sqlite3.connect(temporary)
        try:
            src.backup(dst)
            check = dst.execute("PRAGMA integrity_check").fetchone()
            if not check or check[0] != "ok":
                raise RuntimeError(f"SQLite backup integrity check failed: {check}")
            dst.commit()
        finally:
            dst.close(); src.close()
        kind = "sqlite_online_backup"
    os.chmod(temporary, 0o600)
    os.replace(temporary, destination)
    digest = _sha256_file(destination)
    return {"kind": kind, "path": destination.name, "size_bytes": destination.stat().st_size,
            "sha256": digest}


def backup_local_objects(source_root: Path, destination: Path) -> dict:
    source_root = source_root.expanduser().resolve()
    if not source_root.is_dir():
        raise FileNotFoundError(source_root)
    if any(path.is_symlink() for path in source_root.rglob("*")):
        raise RuntimeError("object-store backup refused because the source contains symlinks")
    temporary = destination.with_name(destination.name + ".partial")
    if temporary.exists(): shutil.rmtree(temporary)
    shutil.copytree(source_root, temporary)
    files = []
    for path in sorted(p for p in temporary.rglob("*") if p.is_file()):
        files.append({"path": path.relative_to(temporary).as_posix(),
                      "size_bytes": path.stat().st_size, "sha256": _sha256_file(path)})
        os.chmod(path, 0o600)
    manifest = {"created_at": datetime.now(timezone.utc).isoformat(), "files": files}
    (temporary / "backup-manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    os.chmod(temporary / "backup-manifest.json", 0o600)
    if destination.exists(): shutil.rmtree(destination)
    os.replace(temporary, destination)
    return {"kind": "local_object_store_copy", "path": destination.name,
            "files": len(files), "bytes": sum(item["size_bytes"] for item in files)}


def main() -> None:
    parser = argparse.ArgumentParser(description="Back up Probatum database and object storage")
    parser.add_argument("--database", default=os.environ.get("PROBATUM_DB", "probatum.db"))
    parser.add_argument("--output-dir", type=Path, default=Path("./backups"))
    parser.add_argument("--include-object-store", action="store_true")
    parser.add_argument("--skip-database", action="store_true")
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    try:
        results = {"created_at": datetime.now(timezone.utc).isoformat()}
        if not args.skip_database:
            results["database"] = backup_database(args.database, args.output_dir / f"probatum-db-{stamp}.backup")
        if args.include_object_store:
            backend = os.environ.get("PROBATUM_OBJECT_STORE", "").lower()
            if backend == "local":
                root = Path(os.environ.get("PROBATUM_OBJECT_STORE_ROOT", "/data/probatum-objects"))
                results["object_store"] = backup_local_objects(root, args.output_dir / f"probatum-objects-{stamp}")
            elif backend == "s3":
                from probatum.storage.s3 import S3ObjectStore
                bucket = os.environ.get("PROBATUM_BACKUP_S3_BUCKET")
                prefix = os.environ.get("PROBATUM_BACKUP_S3_PREFIX", f"probatum-backups/{stamp}")
                if not bucket:
                    raise RuntimeError("PROBATUM_BACKUP_S3_BUCKET is required for S3 object-store backup")
                results["object_store"] = S3ObjectStore.from_env().backup_to(bucket, prefix)
            else:
                raise RuntimeError("PROBATUM_OBJECT_STORE must be local or s3 when --include-object-store is used")
        manifest = args.output_dir / f"probatum-backup-{stamp}.json"
        manifest.write_text(json.dumps(results, indent=2), encoding="utf-8")
        os.chmod(manifest, 0o600)
        print(json.dumps({"manifest": str(manifest), **results}, indent=2))
    except Exception as exc:
        logging.getLogger("probatum.ops.backup").exception("backup_failed", extra={"probatum_event": {"event": "backup_failure", "error_type": type(exc).__name__}})
        raise


if __name__ == "__main__":
    main()
