"""Regression tests for the pre-deployment audit: body size, sign-in limits, NUL input."""
import os

import pytest
from fastapi.testclient import TestClient

from probatum.api import create_app
from probatum.api.limits import MB
from tests.fakes import Producer

PASSWORD = "correct-horse-battery"
PG_DSN = os.environ.get("PROBATUM_TEST_POSTGRES_DSN")


def client(tmp_path, monkeypatch, db=None):
    monkeypatch.setenv("PROBATUM_AUTH_SECRET", "s" * 48)
    monkeypatch.setenv("PROBATUM_CLIENT_IP_HEADER", "X-Real-IP")
    return TestClient(create_app(Producer(), db or str(tmp_path / "h.db"), ""), raise_server_exceptions=False)


def post(c, path, email, password=PASSWORD, ip="203.0.113.1"):
    return c.post(path, json={"email": email, "password": password}, headers={"X-Real-IP": ip})


@pytest.mark.parametrize("path", ["/auth/register", "/tasks/none/context/upload"])
def test_oversized_body_is_refused_before_authentication(tmp_path, monkeypatch, path):
    c = client(tmp_path, monkeypatch)
    assert c.post(path, content=b"x" * (22 * MB), headers={"content-type": "application/json"}).status_code == 413


def test_oversized_chunked_body_is_refused(tmp_path, monkeypatch):
    c = client(tmp_path, monkeypatch)
    response = c.post("/auth/login", content=(b"x" * MB for _ in range(3)), headers={"content-type": "application/json"})
    assert response.status_code == 413


def test_large_text_file_is_still_accepted_by_the_limit(tmp_path, monkeypatch):
    c = client(tmp_path, monkeypatch)
    # 2 MB reaches authentication (401), so the size limit let it through
    assert c.post("/tasks/none/context/files", json={"filename": "a.txt", "text": "a" * (2 * MB - 100)}).status_code == 401


def test_a_stranger_cannot_lock_the_owner_out(tmp_path, monkeypatch):
    c = client(tmp_path, monkeypatch)
    assert post(c, "/auth/register", "owner@example.com").status_code == 200
    guesses = [post(c, "/auth/login", "owner@example.com", "wrong", "198.51.100.9").status_code for _ in range(150)]
    assert guesses[:10] == [422] * 10 and set(guesses[10:]) == {429}
    assert post(c, "/auth/login", "owner@example.com").status_code == 200


def test_guessing_from_many_addresses_is_still_limited(tmp_path, monkeypatch):
    c = client(tmp_path, monkeypatch)
    codes = [post(c, "/auth/login", "owner@example.com", "wrong", f"198.51.100.{n}").status_code for n in range(101)]
    assert codes == [422] * 100 + [429]


def test_logins_do_not_use_up_the_registration_allowance(tmp_path, monkeypatch):
    c = client(tmp_path, monkeypatch)
    assert post(c, "/auth/register", "first@example.com").status_code == 200
    assert [post(c, "/auth/login", "first@example.com").status_code for _ in range(8)] == [200] * 8
    assert post(c, "/auth/register", "second@example.com").status_code == 200


@pytest.mark.skipif(not PG_DSN, reason="PROBATUM_TEST_POSTGRES_DSN is not configured")
def test_nul_characters_are_a_client_error_on_postgres(tmp_path, monkeypatch):
    monkeypatch.setenv("PROBATUM_OBJECT_STORE", "local")
    monkeypatch.setenv("PROBATUM_OBJECT_STORE_ROOT", str(tmp_path / "objects"))
    c = client(tmp_path, monkeypatch, PG_DSN)
    email = f"nul-{os.urandom(6).hex()}@example.com"
    token = post(c, "/auth/register", email, ip="192.0.2.77").json()["access_token"]
    c.headers["Authorization"] = f"Bearer {token}"
    for path, body in (("/auth/login", {"email": "a\x00@example.com", "password": "x"}),
                       ("/tasks", {"text": "a\x00b"}),
                       ("/memory", {"label": "l", "content": "a\x00b"}),
                       ("/projects/p1/sources", {"filename": "a.txt", "text": "a\x00b"})):
        assert c.post(path, json=body).status_code == 422, path
