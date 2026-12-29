#!/usr/bin/env python3
"""Exercise a real PostgreSQL custom-format dump and restore round trip.

Requires PROBATUM_TEST_POSTGRES_DSN for a disposable PostgreSQL 16 database and
matching pg_dump/pg_restore executables on PATH. The script creates a temporary
database on the same PostgreSQL cluster and drops it after verification.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path


def main() -> int:
    dsn = os.environ.get("PROBATUM_TEST_POSTGRES_DSN", "").strip()
    if not dsn:
        print("ERROR: PROBATUM_TEST_POSTGRES_DSN is required", file=sys.stderr)
        return 2
    for command in ("pg_dump", "pg_restore"):
        if not shutil.which(command):
            print(f"ERROR: {command} is not installed", file=sys.stderr)
            return 2

    try:
        import psycopg
        from psycopg.conninfo import conninfo_to_dict, make_conninfo
        from probatum.kernel.store import Store
    except ImportError as exc:
        print(f"ERROR: missing PostgreSQL dependency: {exc}", file=sys.stderr)
        return 2

    parameters = conninfo_to_dict(dsn)
    source_database = parameters.get("dbname") or parameters.get("database")
    if not source_database:
        print("ERROR: DSN must name its source database", file=sys.stderr)
        return 2
    admin_parameters = dict(parameters)
    admin_parameters["dbname"] = "postgres"
    admin_dsn = make_conninfo(**admin_parameters)
    restored_database = "probatum_restore_" + uuid.uuid4().hex[:16]
    restored_parameters = dict(parameters)
    restored_parameters["dbname"] = restored_database
    restored_dsn = make_conninfo(**restored_parameters)
    created = False

    try:
        with psycopg.connect(admin_dsn, autocommit=True) as connection:
            connection.execute(f'CREATE DATABASE "{restored_database}"')
            created = True
        with tempfile.TemporaryDirectory(prefix="probatum-v020-pg-restore-") as directory:
            dump_path = Path(directory) / "probatum.dump"
            subprocess.run(
                ["pg_dump", "--format=custom", "--no-owner", "--no-acl", "--file", str(dump_path), "--dbname", dsn],
                check=True, timeout=180, capture_output=True, text=True,
            )
            subprocess.run(
                ["pg_restore", "--exit-on-error", "--no-owner", "--no-acl", "--dbname", restored_dsn, str(dump_path)],
                check=True, timeout=240, capture_output=True, text=True,
            )
            restored = Store(restored_dsn)
            if restored.health_check().get("ok") is not True:
                raise RuntimeError("restored PostgreSQL store failed its health check")
            source_version = Store(dsn).schema_version()
            restored_version = restored.schema_version()
            if restored_version != source_version:
                raise RuntimeError(f"schema version mismatch after restore: source={source_version}, restored={restored_version}")
            if restored_version != 7:
                raise RuntimeError(f"expected schema version 7, received {restored_version}")
            print(f"PostgreSQL custom dump/restore passed; restored schema version {restored_version}.")
        return 0
    except subprocess.CalledProcessError as exc:
        print(f"ERROR: {exc.cmd[0]} failed: {exc.stderr or exc.stdout}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"ERROR: PostgreSQL dump/restore verification failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        if created:
            try:
                with psycopg.connect(admin_dsn, autocommit=True) as connection:
                    connection.execute(f'DROP DATABASE IF EXISTS "{restored_database}" WITH (FORCE)')
            except Exception as exc:
                print(f"WARNING: could not remove temporary restore database: {type(exc).__name__}", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
