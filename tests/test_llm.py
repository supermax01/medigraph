"""medigraph.llm: request bodies against a stdlib http.server fake (loopback only, no real model, no
paid API), the completion cache and its replay. Synthetic data only."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from medigraph import llm
from medigraph.llm import (
    LLM,
    AnthropicBackend,
    FakeBackend,
    LLMError,
    OllamaBackend,
    ReplayBackend,
    make_anthropic,
    make_backend,
    strip_think,
)

MODEL = "qwen3:test"
DIGEST = "d" * 64


class FakeServer:
    """A loopback HTTP server that records every request and answers like Ollama or Anthropic."""

    def __init__(self, *, capabilities=("completion",), content="MATCH (n) RETURN n", done_reason="stop"):
        self.requests: list[dict] = []
        self.capabilities = list(capabilities)
        self.content = content
        self.done_reason = done_reason
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # quiet
                pass

            def _reply(self, obj, code=200):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                outer.requests.append({"method": "GET", "path": self.path, "headers": dict(self.headers)})
                if self.path == "/api/tags":
                    self._reply({"models": [{"name": MODEL, "model": MODEL, "digest": DIGEST}]})
                elif self.path == "/api/version":
                    self._reply({"version": "0.0-test"})
                else:
                    self._reply({"error": "not found"}, 404)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
                outer.requests.append(
                    {"method": "POST", "path": self.path, "headers": dict(self.headers), "body": body}
                )
                if self.path == "/api/show":
                    self._reply({"capabilities": outer.capabilities})
                elif self.path == "/api/chat":
                    self._reply(
                        {
                            "message": {"role": "assistant", "content": outer.content},
                            "done_reason": outer.done_reason,
                            "prompt_eval_count": 123,
                            "eval_count": 7,
                            "load_duration": 2_000_000_000,
                            "prompt_eval_duration": 500_000_000,
                        }
                    )
                elif self.path == "/v1/messages":
                    self._reply(
                        {
                            "model": body.get("model"),
                            "content": [{"type": "text", "text": outer.content}],
                            "stop_reason": "end_turn",
                            "usage": {"input_tokens": 11, "output_tokens": 3},
                        }
                    )
                else:
                    self._reply({"error": "not found"}, 404)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def host(self) -> str:
        return f"127.0.0.1:{self.httpd.server_address[1]}"

    def __enter__(self) -> FakeServer:
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def chats(self) -> list[dict]:
        return [r["body"] for r in self.requests if r["path"] in ("/api/chat", "/v1/messages")]


# ---- Ollama --------------------------------------------------------------------------------------
def test_ollama_sends_num_ctx_num_predict_and_no_think_without_the_capability() -> None:
    with FakeServer(capabilities=["completion"]) as srv:
        b = OllamaBackend(MODEL, host=srv.host)
        comp = LLM(b).complete("sys", "user", max_tokens=512, num_ctx=16384)
    (body,) = srv.chats()
    assert body["options"] == {"temperature": 0.0, "seed": 16, "num_ctx": 16384, "num_predict": 512}
    assert "think" not in body
    assert body["stream"] is False and body["keep_alive"] == llm.KEEP_ALIVE
    assert body["messages"] == [{"role": "system", "content": "sys"}, {"role": "user", "content": "user"}]
    assert (comp.model, comp.digest, comp.prompt_tokens, comp.completion_tokens) == (MODEL, DIGEST, 123, 7)
    assert comp.load_s == 2.0 and comp.prompt_eval_s == 0.5 and not comp.truncated


def test_ollama_sends_think_false_only_when_the_capability_is_listed() -> None:
    with FakeServer(capabilities=["completion", "thinking"]) as srv:
        LLM(OllamaBackend(MODEL, host=srv.host)).complete(
            "s", "u", max_tokens=8, num_ctx=1024, format={"a": 1}
        )
    (body,) = srv.chats()
    assert body["think"] is False
    assert body["format"] == {"a": 1}


def test_ollama_strips_think_blocks_and_flags_length_stops() -> None:
    with FakeServer(
        content="<think>let me think</think>\n```cypher\nMATCH (n)\n```", done_reason="length"
    ) as srv:
        comp = LLM(OllamaBackend(MODEL, host=srv.host)).complete("s", "u", max_tokens=8, num_ctx=1024)
    assert comp.text == "```cypher\nMATCH (n)\n```"
    assert comp.truncated


def test_ollama_needs_an_explicit_host_and_a_pulled_model(monkeypatch) -> None:
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    with pytest.raises(LLMError, match="OLLAMA_HOST"):
        OllamaBackend(MODEL, env={})
    with FakeServer() as srv, pytest.raises(LLMError, match="not pulled"):
        OllamaBackend("other:model", host=srv.host).digest()


def test_strip_think() -> None:
    assert strip_think("<think>a\nb</think>answer") == "answer"
    assert strip_think("  <think>never closed") == ""
    assert strip_think("plain") == "plain"


# ---- Anthropic (fake server only; never a real call) ---------------------------------------------
def test_anthropic_refuses_without_the_flag_or_the_key() -> None:
    with pytest.raises(LLMError, match="--backend anthropic"):
        make_anthropic("some-model", backend_flag=None, env={"ANTHROPIC_API_KEY": "k"})
    with pytest.raises(LLMError, match="--backend anthropic"):
        make_anthropic("some-model", backend_flag="ollama", env={"ANTHROPIC_API_KEY": "k"})
    with pytest.raises(LLMError, match="ANTHROPIC_API_KEY"):
        make_anthropic("some-model", backend_flag="anthropic", env={})
    with pytest.raises(LLMError):  # the spec route applies the same checks
        make_backend("anthropic:some-model", env={"ANTHROPIC_API_KEY": "k"})
    with pytest.raises(LLMError, match="model id"):
        make_anthropic("", backend_flag="anthropic", env={"ANTHROPIC_API_KEY": "k"})


def test_anthropic_request_body_against_a_fake_server() -> None:
    with FakeServer(content="[]") as srv:
        b = make_anthropic(
            "test-model", backend_flag="anthropic", env={"ANTHROPIC_API_KEY": "test-key"},
            base_url=f"http://{srv.host}",
        )  # fmt: skip
        assert isinstance(b, AnthropicBackend)
        comp = LLM(b).complete("the system", "the user", max_tokens=256, num_ctx=16384)
    req = next(r for r in srv.requests if r["path"] == "/v1/messages")
    headers = {k.lower(): v for k, v in req["headers"].items()}
    assert headers["x-api-key"] == "test-key" and headers["anthropic-version"] == llm.ANTHROPIC_VERSION
    assert req["body"] == {
        "model": "test-model",
        "max_tokens": 256,
        "temperature": 0.0,
        "system": "the system",
        "messages": [{"role": "user", "content": "the user"}],
    }
    assert (comp.text, comp.prompt_tokens, comp.completion_tokens, comp.digest) == ("[]", 11, 3, None)


# ---- choosing a backend --------------------------------------------------------------------------
def test_spec_parsing_and_flag_mismatch(tmp_path) -> None:
    assert isinstance(make_backend("fake"), FakeBackend)
    assert isinstance(make_backend("ollama:x", env={"OLLAMA_HOST": "127.0.0.1:1"}), OllamaBackend)
    with pytest.raises(LLMError, match="does not match"):
        make_backend("fake", backend_flag="ollama")
    with pytest.raises(LLMError, match="unknown LLM spec"):
        make_backend("gpt:4")
    with pytest.raises(LLMError, match="nothing to replay"):
        make_backend(f"replay:{tmp_path}")
    with pytest.raises(LLMError, match="no model chosen"):
        llm.from_env(env={})
    assert isinstance(llm.from_env(default="fake", env={}).backend, FakeBackend)
    assert isinstance(llm.from_env(env={"MEDIGRAPH_LLM": "fake"}).backend, FakeBackend)


# ---- cache and replay ----------------------------------------------------------------------------
def test_cache_stores_replies_hashes_long_prompts_and_serves_hits(tmp_path) -> None:
    fake = FakeBackend(["first reply", "second reply"])
    m = LLM(fake, tmp_path / llm.CACHE_FILE)
    long_system = "S" * (llm.LONG_PROMPT_CHARS + 1)
    a = m.complete(long_system, "short user", max_tokens=16, num_ctx=1024)
    assert a.text == "first reply" and not a.cached and len(a.key) == 64
    rows = [json.loads(x) for x in (tmp_path / llm.CACHE_FILE).read_text().splitlines()]
    assert len(rows) == 1
    row = rows[0]
    assert row["data_label"] == "synthetic"
    assert row["system"] is None and row["system_chars"] == len(long_system)
    assert row["system_sha256"] == llm.sha256_text(long_system)
    assert row["user"] == "short user" and row["text"] == "first reply"
    # the same request is served from the cache, also by a fresh client (a resumed run)
    b = LLM(FakeBackend(["never used"]), tmp_path / llm.CACHE_FILE).complete(
        long_system, "short user", max_tokens=16, num_ctx=1024
    )
    assert b.cached and b.text == "first reply"
    # other options are another key
    c = m.complete(long_system, "short user", max_tokens=17, num_ctx=1024)
    assert c.text == "second reply" and c.key != a.key


def test_replay_answers_from_the_cache_and_misses_loudly(tmp_path) -> None:
    rec = LLM(FakeBackend(["recorded"], model="m1"), tmp_path / llm.CACHE_FILE)
    rec.complete("s", "u", max_tokens=8, num_ctx=512)
    replay = LLM(ReplayBackend(tmp_path))
    got = replay.complete("s", "u", max_tokens=8, num_ctx=512)
    assert got.text == "recorded" and got.cached and got.model == "m1" and got.backend == "fake"
    with pytest.raises(LLMError, match="replay miss"):
        replay.complete("s", "different", max_tokens=8, num_ctx=512)
    assert replay.info()["replays"] == "fake"


def test_replay_refuses_a_cache_with_two_models(tmp_path) -> None:
    LLM(FakeBackend(["a"], model="m1"), tmp_path / llm.CACHE_FILE).complete(
        "s", "u", max_tokens=8, num_ctx=512
    )
    LLM(FakeBackend(["b"], model="m2"), tmp_path / llm.CACHE_FILE).complete(
        "s", "u", max_tokens=8, num_ctx=512
    )
    with pytest.raises(LLMError, match="mixes models"):
        ReplayBackend(tmp_path)


def test_module_complete_uses_the_given_client() -> None:
    m = LLM(FakeBackend(["x"]))
    assert llm.complete("s", "u", max_tokens=4, num_ctx=64, llm=m).text == "x"


def test_llm_module_is_standard_library_only() -> None:
    import ast

    src = Path(llm.__file__).read_text(encoding="utf-8")
    mods = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Import):
            mods |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and not node.level:
            mods.add((node.module or "").split(".")[0])
    import sys

    assert mods <= set(sys.stdlib_module_names) | {"__future__"}, mods
