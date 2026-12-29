"""Regression: rate limits follow the real client behind a configured proxy only."""
import pytest
from fastapi.testclient import TestClient

from probatum.api import create_app
from tests.fakes import Producer


def register(tmp_path, monkeypatch, header, addresses):
    monkeypatch.setenv("PROBATUM_AUTH_SECRET", "x" * 40)
    if header:
        monkeypatch.setenv("PROBATUM_CLIENT_IP_HEADER", header)
    else:
        monkeypatch.delenv("PROBATUM_CLIENT_IP_HEADER", raising=False)
    client = TestClient(create_app(Producer(), str(tmp_path / "t.db"), ""))
    return [client.post("/auth/register", headers={"X-Real-IP": address},
                        json={"email": f"u{i}@example.com", "password": "long-enough-password"}).status_code
            for i, address in enumerate(addresses)]


DISTINCT = [f"203.0.113.{i}" for i in range(7)]


def test_each_client_behind_the_proxy_has_its_own_limit(tmp_path, monkeypatch):
    assert register(tmp_path, monkeypatch, "X-Real-IP", DISTINCT) == [200] * 7


def test_one_client_is_still_limited(tmp_path, monkeypatch):
    assert register(tmp_path, monkeypatch, "X-Real-IP", DISTINCT[:1] * 7) == [200] * 5 + [429] * 2


@pytest.mark.parametrize("header,addresses", [
    (None, DISTINCT),  # local: a forged header must not buy a fresh limit
    ("X-Real-IP", [f"junk-{i}" for i in range(7)]),
])
def test_untrusted_or_invalid_values_are_ignored(tmp_path, monkeypatch, header, addresses):
    assert register(tmp_path, monkeypatch, header, addresses) == [200] * 5 + [429] * 2
