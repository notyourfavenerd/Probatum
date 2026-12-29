"""Shared test lifecycle hygiene.

Starlette TestClient owns an AnyIO blocking portal once its first request is
made. Tests in this repository frequently construct clients directly rather
than using them as context managers. Without an explicit close, those portals
can survive the test that created them and interfere with later tests (and
keep worker/event-loop resources alive during a monolithic run).

Track clients created during each test and close them during fixture teardown.
This is test-only cleanup; it does not alter application runtime behavior.
"""
from __future__ import annotations

import pytest
from starlette.testclient import TestClient


@pytest.fixture(autouse=True)
def close_test_clients(monkeypatch: pytest.MonkeyPatch):
    clients: list[TestClient] = []
    original_init = TestClient.__init__

    def tracked_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        clients.append(self)
        original_close = self.close
        closed = False

        def close_once():
            nonlocal closed
            if not closed:
                closed = True
                return original_close()
            return None

        self.close = close_once

    monkeypatch.setattr(TestClient, "__init__", tracked_init)
    yield

    for client in reversed(clients):
        try:
            client.close()
        except Exception:
            # Cleanup must continue for remaining clients; a test's assertion
            # result should not be hidden by a secondary close failure.
            pass
