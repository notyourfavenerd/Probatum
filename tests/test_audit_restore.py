"""Regressions: the production restore works, is all-or-nothing and never restarts a half restore."""
import os
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from probatum.ops import restore

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "restore-production.sh"
pytestmark = pytest.mark.skipif(os.name != "posix", reason="shell script")


def run(tmp_path, fail_on=None, dump="dump"):
    """Run the real script with a stand-in docker that records each command."""
    log, docker = tmp_path / "log", tmp_path / "docker"
    docker.write_text(f'''#!/bin/sh
echo "$*" >> "{log}"
case "$*" in *"{fail_on or "never"}"*) exit 1;; esac
''')
    docker.chmod(0o755)
    (tmp_path / "dump").write_text("data")
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
           "PROBATUM_DB_BACKUP_FILE": str(tmp_path / dump), "PROBATUM_OBJECTS_BACKUP_DIR": "/backups/o"}
    done = subprocess.run(["sh", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30)
    return done.returncode, log.read_text() if log.exists() else ""


def test_success_is_atomic_and_restarts(tmp_path):
    code, log = run(tmp_path)
    command = next(line for line in log.splitlines() if "pg_restore" in line)
    assert code == 0 and "start worker api" in log
    assert "--single-transaction --exit-on-error" in command and not command.rstrip("'").endswith(" -")


def test_failed_database_restore_restarts_on_the_untouched_data(tmp_path):
    code, log = run(tmp_path, fail_on="pg_restore")
    assert code != 0 and "start worker api" in log and "probatum.ops.restore" not in log


def test_failed_object_restore_stays_stopped(tmp_path):
    code, log = run(tmp_path, fail_on="probatum.ops.restore")
    assert code != 0 and "start worker api" not in log


def test_missing_dump_stops_nothing(tmp_path):
    code, log = run(tmp_path, dump="missing")
    assert code != 0 and log == ""


def test_python_postgres_restore_is_atomic(tmp_path):
    with mock.patch.object(restore.shutil, "which", return_value="pg_restore"), \
            mock.patch.object(restore.subprocess, "run") as called:
        restore.restore_database(tmp_path / "dump", "postgresql://u@host/db", force=True)
    assert {"--single-transaction", "--exit-on-error"} <= set(called.call_args.args[0])
