"""Regression: clients that send an API key never follow a redirect."""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from pydantic import BaseModel

from probatum.context.embeddings import EmbeddingError, OpenAICompatibleEmbeddings
from probatum.kernel.llm import HttpModel, ModelError
from probatum.tools.search import SearchError, Tavily


class Reply(BaseModel):
    ok: bool


@pytest.fixture(params=[301, 302, 303, 307, 308])
def redirecting(request):
    followed = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            followed.append(self.path)
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            if self.path.startswith("/target"):
                return self.do_GET()
            self.send_response(request.param)
            self.send_header("Location", "/target")
            self.end_headers()

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/v1", followed
    server.shutdown()
    server.server_close()


def test_model_client(redirecting):
    url, followed = redirecting
    with pytest.raises(ModelError) as error:
        HttpModel(url, "key", "m", attempts=1).ask("s", "u", Reply)
    assert not error.value.retryable and followed == []


def test_embedding_client(redirecting):
    url, followed = redirecting
    with pytest.raises(EmbeddingError):
        OpenAICompatibleEmbeddings(url, "key", "m").embed(["text"])
    assert followed == []


def test_search_client(redirecting, monkeypatch):
    url, followed = redirecting
    monkeypatch.setattr(Tavily, "URL", url)
    with pytest.raises(SearchError):
        Tavily("key", attempts=1)("query")
    assert followed == []
