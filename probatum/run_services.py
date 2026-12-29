"""Single-container launcher for the API and durable worker.

Both processes share one local SQLite volume. Keep a single application replica
while SQLite is the persistence backend. For multi-replica deployments, migrate
repositories and queue to PostgreSQL plus a shared queue backend first.
"""
from __future__ import annotations

import os
import signal
from subprocess import Popen, TimeoutExpired
import sys
import time


def supervise(children, sleep_fn=time.sleep, stop_requested=None) -> int:
    """Monitor child processes and return nonzero for any unrequested exit.

    ``stop_requested`` is an optional deterministic test seam. Production
    shutdown is driven by SIGTERM/SIGINT handlers installed here.
    """
    stopping = False
    crashed = False

    def stop(_signum=None, _frame=None):
        nonlocal stopping
        if stopping:
            return
        stopping = True
        for child in children:
            if child.poll() is None:
                child.terminate()

    previous = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGINT)}
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        while not stopping:
            if stop_requested is not None and stop_requested():
                stop()
                break
            failed = next((child for child in children if child.poll() is not None), None)
            if failed is not None and not stopping:
                crashed = True  # any exit we did not ask for, whatever its code
                stop()
                break
            sleep_fn(0.5)
    finally:
        stop()
        for child in children:
            try:
                child.wait(timeout=15)
            except TimeoutExpired:
                child.kill()
        for number, handler in previous.items():
            signal.signal(number, handler)
    return 1 if crashed else 0


def main() -> int:
    port = os.environ.get("PORT", "8000")
    commands = [
        [sys.executable, "-m", "uvicorn", "--factory", "probatum.api:create_app", "--host", "0.0.0.0", "--port", port, "--workers", "1"],
        [sys.executable, "-m", "probatum.workers.run"],
    ]
    children = [Popen(command) for command in commands]
    return supervise(children)


if __name__ == "__main__":
    raise SystemExit(main())
