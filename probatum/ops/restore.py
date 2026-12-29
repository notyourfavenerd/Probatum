"""Restore Probatum backups. Destructive restore requires an explicit --force flag."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path
from urllib.parse import urlsplit
from probatum.ops.backup import _safe_pg_dsn


def restore_database(backup: Path, database: str, *, force: bool = False) -> dict:
    if database.startswith(("postgres://", "postgresql://")):
        pg_restore = shutil.which("pg_restore")
        if not pg_restore:
            raise RuntimeError("pg_restore is required for PostgreSQL restore; install PostgreSQL client tools")
        if not force:
            raise RuntimeError("PostgreSQL restore replaces database objects; repeat with --force after verifying the target")
        safe_dsn, child_env = _safe_pg_dsn(database)
        env = os.environ.copy(); env.update(child_env)
        subprocess.run([pg_restore, "--clean", "--if-exists", "--no-owner", "--no-acl",
                        "--single-transaction", "--exit-on-error", "--dbname", safe_dsn, str(backup)], check=True, env=env,
                       capture_output=True, text=True, timeout=3600)
        parsed = urlsplit(database)
        target_label = f"{parsed.hostname or 'postgres'}{parsed.path}"
        return {"kind": "postgresql_restore", "target": target_label, "status": "completed"}
    source = sqlite3.connect(f"file:{backup.resolve()}?mode=ro", uri=True)
    try:
        check = source.execute("PRAGMA integrity_check").fetchone()
        if not check or check[0] != "ok":
            raise RuntimeError("backup failed SQLite integrity_check")
    finally:
        source.close()
    target = Path(database).expanduser()
    if target.exists() and not force:
        raise RuntimeError("target database exists; pass --force to replace after taking a backup")
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".restore-partial")
    shutil.copy2(backup, temporary)
    os.chmod(temporary, 0o600)
    os.replace(temporary, target)
    from probatum.ops.backup import _sha256_file
    return {"kind": "sqlite_restore", "target": str(target), "sha256": _sha256_file(target), "status": "completed"}


def restore_local_objects(backup: Path, target: Path, *, force: bool = False) -> dict:
    manifest_path = backup / "backup-manifest.json"
    if not manifest_path.is_file(): raise RuntimeError("object backup manifest is missing")
    manifest = json.loads(manifest_path.read_text("utf-8"))
    for item in manifest.get("files", []):
        path = (backup / item["path"]).resolve()
        if backup.resolve() not in path.parents or not path.is_file():
            raise RuntimeError("object backup contains an invalid path")
        from probatum.ops.backup import _sha256_file
        if path.stat().st_size != item["size_bytes"] or _sha256_file(path) != item["sha256"]:
            raise RuntimeError(f"object backup integrity mismatch: {item['path']}")
    if target.exists() and not force:
        raise RuntimeError("object-store target exists; pass --force after verifying a separate backup")
    temporary = target.with_name(target.name + ".restore-partial")
    if temporary.exists(): shutil.rmtree(temporary)
    shutil.copytree(backup, temporary, ignore=shutil.ignore_patterns("backup-manifest.json"))
    if target.exists(): shutil.rmtree(target)
    os.replace(temporary, target)
    return {"kind": "local_object_store_restore", "files": len(manifest.get("files", [])), "status": "completed"}


def main() -> None:
    parser = argparse.ArgumentParser(description="Restore an Probatum database backup")
    parser.add_argument("--backup", type=Path, help="Database backup file")
    parser.add_argument("--database", default=os.environ.get("PROBATUM_DB", "probatum.db"))
    parser.add_argument("--objects-backup", type=Path, help="Local object-store backup directory")
    parser.add_argument("--object-store-root", default=os.environ.get("PROBATUM_OBJECT_STORE_ROOT", "/data/probatum-objects"))
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    if not args.backup and not args.objects_backup:
        parser.error("provide --backup and/or --objects-backup")
    results = {}
    if args.backup:
        results["database"] = restore_database(args.backup, args.database, force=args.force)
    if args.objects_backup:
        results["object_store"] = restore_local_objects(args.objects_backup, Path(args.object_store_root), force=args.force)
    print(json.dumps(results, indent=2))

if __name__ == "__main__": main()
