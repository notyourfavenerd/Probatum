"""Optional OpenAI-compatible embedding adapter for semantic memory retrieval.

The application never silently labels lexical ranking as semantic retrieval. If
no embedding endpoint is configured, MemoryManager reports a lexical fallback.
"""
from __future__ import annotations

import json
import math
import os
import urllib.error
import urllib.request
from typing import Protocol

from probatum.security.secrets import redact_text
from probatum.security.http import open_no_redirect


class EmbeddingError(RuntimeError):
    pass


class EmbeddingProvider(Protocol):
    @property
    def identity(self) -> str: ...

    def embed(self, texts: list[str]) -> list[list[float]]: ...


class OpenAICompatibleEmbeddings:
    def __init__(self, base_url: str, api_key: str, model: str, timeout: int = 45,
                 dimensions: int | None = None):
        from urllib.parse import urlparse
        parsed = urlparse(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.query or parsed.fragment:
            raise EmbeddingError("embedding base URL must be an absolute HTTP(S) URL without query or fragment")
        if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise EmbeddingError("non-local embedding endpoints must use HTTPS")
        if not api_key.strip() or not model.strip():
            raise EmbeddingError("embedding API key and model are required")
        self.url = base_url.rstrip("/") + "/embeddings"
        self.api_key, self.model, self.timeout = api_key, model, timeout
        self.expected_dimensions = dimensions

    @property
    def identity(self) -> str:
        from urllib.parse import urlparse
        host = urlparse(self.url).netloc or "configured-endpoint"
        return f"{host}/{self.model}"

    @classmethod
    def from_env(cls) -> "OpenAICompatibleEmbeddings | None":
        from probatum.security.secrets import load_secret
        keys = ("PROBATUM_EMBEDDING_BASE_URL", "PROBATUM_EMBEDDING_API_KEY", "PROBATUM_EMBEDDING_MODEL")
        values = [os.environ.get(keys[0]), load_secret(keys[1]), os.environ.get(keys[2])]
        if not any(values):
            return None
        if not all(values):
            missing = [key for key, value in zip(keys, values) if not value]
            raise EmbeddingError("incomplete embedding configuration; missing " + ", ".join(missing))
        raw_dimensions = os.environ.get("PROBATUM_EMBEDDING_DIMENSIONS")
        try:
            dimensions = int(raw_dimensions) if raw_dimensions else None
        except (TypeError, ValueError):
            raise EmbeddingError("PROBATUM_EMBEDDING_DIMENSIONS must be an integer") from None
        if dimensions is not None and not (1 <= dimensions <= 65536):
            raise EmbeddingError("PROBATUM_EMBEDDING_DIMENSIONS must be between 1 and 65536")
        return cls(values[0], values[1], values[2], dimensions=dimensions)

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        if len(texts) > 128:
            raise EmbeddingError("at most 128 texts may be embedded per request")
        if any(not isinstance(text, str) or not text.strip() for text in texts):
            raise EmbeddingError("embedding inputs must be non-empty strings")
        # Embeddings are a model-provider boundary too. Preserve source originals
        # and hashes internally, but never submit recognizable credentials.
        provider_inputs = [redact_text(text) for text in texts]
        body = {"model": self.model, "input": provider_inputs}
        if self.expected_dimensions:
            body["dimensions"] = self.expected_dimensions
        request = urllib.request.Request(self.url, json.dumps(body).encode("utf-8"), {
            "Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}",
            "User-Agent": "probatum/0.21.0-alpha.1"})
        try:
            with open_no_redirect(request, timeout=self.timeout) as response:
                payload = json.load(response)
        except urllib.error.HTTPError as exc:
            raise EmbeddingError(f"embedding endpoint returned HTTP {exc.code}") from None
        except (OSError, ValueError, TypeError) as exc:
            raise EmbeddingError(f"embedding endpoint unavailable or malformed: {type(exc).__name__}") from None
        try:
            rows = sorted(payload["data"], key=lambda row: int(row["index"]))
            indices = [int(row["index"]) for row in rows]
            vectors = [[float(value) for value in row["embedding"]] for row in rows]
        except (KeyError, TypeError, ValueError):
            raise EmbeddingError("embedding response did not contain indexed numeric vectors") from None
        if len(vectors) != len(texts) or indices != list(range(len(texts))):
            raise EmbeddingError("embedding response count or indices did not match input order")
        dimensions = len(vectors[0]) if vectors else 0
        if dimensions < 1 or any(len(vector) != dimensions for vector in vectors):
            raise EmbeddingError("embedding vectors have invalid or inconsistent dimensions")
        if self.expected_dimensions and dimensions != self.expected_dimensions:
            raise EmbeddingError("embedding vector dimensions differ from configured dimensions")
        if any(not math.isfinite(value) for vector in vectors for value in vector):
            raise EmbeddingError("embedding response contains non-finite values")
        return vectors


def cosine_similarity(left: list[float], right: list[float]) -> float:
    if not left or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(a * a for a in left))
    right_norm = math.sqrt(sum(b * b for b in right))
    if left_norm == 0 or right_norm == 0:
        return 0.0
    return max(-1.0, min(1.0, dot / (left_norm * right_norm)))
