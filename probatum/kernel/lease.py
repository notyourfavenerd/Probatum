"""Stop work as soon as this worker no longer owns its job."""
from __future__ import annotations

import contextvars
from typing import Callable

_OWNS: contextvars.ContextVar[Callable[[], bool] | None] = contextvars.ContextVar("probatum_job_lease", default=None)


class LeaseLost(BaseException):
    """BaseException so that ``except Exception`` fallbacks cannot swallow it."""


def check_lease() -> None:
    owns = _OWNS.get()
    if owns is not None and not owns():
        raise LeaseLost("job lease is no longer owned by this worker")


class lease_context:
    def __init__(self, owns: Callable[[], bool]):
        self.owns = owns

    def __enter__(self):
        self.token = _OWNS.set(self.owns)

    def __exit__(self, *_):
        _OWNS.reset(self.token)
