"""Regressions: same-host models fail independently; Compose delivers the fallback settings."""
import io
import json
import re
import urllib.error
from pathlib import Path
from unittest import mock

import pytest
from pydantic import BaseModel

from probatum.kernel import llm
from probatum.kernel.provider_health import ProviderHealthRegistry

COMPOSE = (Path(__file__).resolve().parents[1] / "compose.production.yaml").read_text()


class Reply(BaseModel):
    ok: bool


def test_a_paused_model_does_not_pause_another_on_the_same_host():
    def serve(request, timeout):
        if json.loads(request.data)["model"] == "vendor/a":
            raise urllib.error.HTTPError(request.full_url, 429, "busy", {}, io.BytesIO(b""))
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": '{"ok": true}'}}]}).encode())

    def model(name):
        return llm.HttpModel("https://host.example/v1", "k", name, attempts=1)

    with mock.patch.object(llm, "provider_health", ProviderHealthRegistry()), \
            mock.patch.object(llm, "open_no_redirect", serve):
        for _ in range(5):
            with pytest.raises(llm.ModelError):
                model("vendor/a").ask("s", "u", Reply)
        assert llm.ModelRouter(model("vendor/a"), model("vendor/b")).ask("s", "u", Reply).ok


@pytest.mark.parametrize("role,backup", [("PRIMARY", "vendor/b"), ("EVAL", "vendor/c")])
def test_compose_delivers_the_fallback(monkeypatch, role, backup):
    host = {"PRIMARY_BASE_URL": "https://p.example/v1", "PRIMARY_API_KEY": "k", "PRIMARY_MODEL": "vendor/a",
            "FALLBACK_BASE_URL": "https://f.example/v1", "FALLBACK_API_KEY": "k", "FALLBACK_MODEL": "vendor/b",
            "EVAL_FALLBACK_MODEL": "vendor/c"}

    def expand(value):  # ${NAME:-default}, ${NAME:?error}, innermost first
        inner = re.compile(r"\$\{(\w+)(?::[-?]([^${}]*))?\}")
        while inner.search(value):
            value = inner.sub(lambda m: host.get(m[1]) or m[2] or "", value)
        return value

    for name, value in re.findall(r"^      ([A-Z0-9_]+): (\$\{.*\})$", COMPOSE, re.M):
        monkeypatch.setenv(name, expand(value))
    router = llm.model_from_env(role)
    assert router.fallback.model == backup
