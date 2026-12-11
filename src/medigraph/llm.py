"""One small LLM client for M7 (standard library only): Ollama, Anthropic, replay and a fake.

``complete(system, user, *, max_tokens, temperature=0, seed=16, num_ctx)`` returns a
:class:`Completion` (text, model, digest, prompt and completion token counts, latency, truncated).
Systems hold an :class:`LLM`, which wraps one backend and, given a results folder, a completion cache
(``llm_cache.jsonl``): every completion is stored under ``sha256(backend, model, digest, params,
system, user)``, so an interrupted run resumes without new calls and CI can replay a committed run.

Backends, chosen with ``MEDIGRAPH_LLM`` (or ``--llm``):

* ``ollama:<tag>``: ``POST /api/chat`` on the server named by ``OLLAMA_HOST`` (the repo's mise.toml
  sets a repo-local server on 127.0.0.1:11435; there is no default, so a run never reaches another
  server by accident). ``num_ctx`` and ``num_predict`` are always sent, because Ollama otherwise
  truncates the prompt silently to its default context. ``think`` is sent (as false) only when
  ``/api/show`` lists the ``thinking`` capability, and any ``<think>`` block is stripped from the
  reply. The model digest comes from ``/api/tags``.
* ``anthropic:<model id>``: the Messages API. It refuses to start unless the run passed
  ``--backend anthropic`` **and** ``ANTHROPIC_API_KEY`` is set. There is no default model id: the
  caller names one. (The repo's tests run it against a local fake server only; no real call is made.)
* ``replay:<results folder>``: answers from that folder's ``llm_cache.jsonl`` and fails on a miss.
* ``fake``: scripted answers for unit tests.

Long prompts are stored in the cache as sha256 hashes only (with their length), so committed results
folders stay small; the replay key is computed from the full prompt at replay time, so a replay only
hits when the prompt is rebuilt byte for byte. All data medigraph sends is synthetic (Synthea).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

DATA_LABEL = "synthetic"
ENV = "MEDIGRAPH_LLM"
CACHE_FILE = "llm_cache.jsonl"
DEFAULT_SEED = 16
KEEP_ALIVE = "30m"  # keep the model loaded between questions of one run
LONG_PROMPT_CHARS = 1000  # a system or user prompt longer than this is cached as a hash only
ANTHROPIC_VERSION = "2023-06-01"
ANTHROPIC_URL = "https://api.anthropic.com"
_THINK = re.compile(r"<think>.*?</think>\s*", re.DOTALL)


class LLMError(RuntimeError):
    """The model could not be reached, refused, or a replay had no cached answer."""


@dataclass(frozen=True)
class Request:
    system: str
    user: str
    max_tokens: int
    num_ctx: int
    temperature: float = 0.0
    seed: int = DEFAULT_SEED
    format: Any = None  # an Ollama ``format`` (a JSON schema), or None

    def params(self) -> dict[str, Any]:
        return {
            "format": self.format,
            "max_tokens": self.max_tokens,
            "num_ctx": self.num_ctx,
            "seed": self.seed,
            "temperature": self.temperature,
        }


@dataclass(frozen=True)
class Completion:
    text: str
    model: str
    digest: str | None
    prompt_tokens: int | None
    completion_tokens: int | None
    latency_s: float
    truncated: bool  # the reply stopped at max_tokens
    backend: str = "ollama"
    cached: bool = False  # served from llm_cache.jsonl (latency_s is then the original call's)
    key: str = ""
    load_s: float | None = None  # Ollama: time spent loading the model in this call
    prompt_eval_s: float | None = None  # Ollama: time spent reading the prompt

    def summary(self, prompt_chars: int) -> dict[str, Any]:
        """What a prediction row records about one call (no prompt, no reply)."""
        return {
            "key": self.key,
            "cached": self.cached,
            "prompt_chars": prompt_chars,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "latency_s": round(self.latency_s, 3),
            "load_s": None if self.load_s is None else round(self.load_s, 3),
            "prompt_eval_s": None if self.prompt_eval_s is None else round(self.prompt_eval_s, 3),
            "truncated": self.truncated,
        }


def strip_think(text: str) -> str:
    """The reply without ``<think>…</think>`` blocks (and without an unclosed leading one)."""
    text = _THINK.sub("", text)
    if text.lstrip().startswith("<think>") and "</think>" not in text:
        return ""
    return text.strip()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def cache_key(identity: tuple[str, str, str | None], req: Request) -> str:
    backend, model, digest = identity
    blob = json.dumps(
        [backend, model, digest, req.params(), req.system, req.user],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return sha256_text(blob)


class Backend(Protocol):
    name: str

    def identity(self) -> tuple[str, str, str | None]: ...

    def info(self) -> dict[str, Any]: ...

    def complete(self, req: Request) -> Completion: ...


# ---- HTTP ----------------------------------------------------------------------------------------
Opener = Callable[..., Any]


def _http_json(
    url: str,
    body: Mapping[str, Any] | None = None,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 600.0,
    opener: Opener = urllib.request.urlopen,
) -> Any:
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="GET" if body is None else "POST")
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with opener(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise LLMError(f"{url}: HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise LLMError(f"{url}: {exc}") from exc


# ---- Ollama --------------------------------------------------------------------------------------
class OllamaBackend:
    """``/api/chat`` on one Ollama server (``OLLAMA_HOST``)."""

    name = "ollama"

    def __init__(
        self,
        model: str,
        *,
        host: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout_s: float = 1800.0,
        keep_alive: str = KEEP_ALIVE,
        opener: Opener = urllib.request.urlopen,
    ) -> None:
        if not model:
            raise LLMError("ollama needs a model tag: MEDIGRAPH_LLM=ollama:<tag>")
        host = host or (env if env is not None else os.environ).get("OLLAMA_HOST")
        if not host:
            raise LLMError(
                "OLLAMA_HOST is not set; name the Ollama server to use (the repo's mise.toml sets the "
                "repo-local server, 127.0.0.1:11435; run commands with `mise exec --`)"
            )
        self.model = model
        self.base = (host if "://" in host else f"http://{host}").rstrip("/")
        self.timeout_s = timeout_s
        self.keep_alive = keep_alive
        self.opener = opener
        self._show: dict[str, Any] | None = None
        self._digest: str | None = None
        self._version: str | None = None

    def _get(self, path: str) -> Any:
        return _http_json(self.base + path, timeout=30.0, opener=self.opener)

    def _post(self, path: str, body: Mapping[str, Any], timeout: float | None = None) -> Any:
        return _http_json(self.base + path, body, timeout=timeout or self.timeout_s, opener=self.opener)

    def show(self) -> dict[str, Any]:
        if self._show is None:
            self._show = self._post("/api/show", {"model": self.model}, timeout=60.0)
        return self._show

    def thinking(self) -> bool:
        return "thinking" in (self.show().get("capabilities") or [])

    def digest(self) -> str:
        if self._digest is None:
            for m in self._get("/api/tags").get("models") or []:
                if self.model in (m.get("name"), m.get("model")):
                    self._digest = m.get("digest")
                    break
            if not self._digest:
                raise LLMError(f"model {self.model!r} is not pulled on {self.base} (see `ollama list`)")
        return self._digest

    def version(self) -> str | None:
        if self._version is None:
            self._version = self._get("/api/version").get("version")
        return self._version

    def identity(self) -> tuple[str, str, str | None]:
        return (self.name, self.model, self.digest())

    def info(self) -> dict[str, Any]:
        return {
            "backend": self.name,
            "model": self.model,
            "digest": self.digest(),
            "ollama_version": self.version(),
            "thinking_capability": self.thinking(),
            "host": self.base,
        }

    def body(self, req: Request) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "system", "content": req.system}, {"role": "user", "content": req.user}],
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": {
                "temperature": req.temperature,
                "seed": req.seed,
                "num_ctx": req.num_ctx,
                "num_predict": req.max_tokens,
            },
        }
        if req.format is not None:
            body["format"] = req.format
        if self.thinking():
            body["think"] = False
        return body

    def complete(self, req: Request) -> Completion:
        body = self.body(req)
        t0 = time.monotonic()
        resp = self._post("/api/chat", body)
        latency = time.monotonic() - t0
        msg = resp.get("message") or {}
        ns = 1e9
        return Completion(
            text=strip_think(str(msg.get("content") or "")),
            model=self.model,
            digest=self.digest(),
            prompt_tokens=resp.get("prompt_eval_count"),
            completion_tokens=resp.get("eval_count"),
            latency_s=latency,
            truncated=resp.get("done_reason") == "length",
            backend=self.name,
            load_s=resp["load_duration"] / ns if isinstance(resp.get("load_duration"), int) else None,
            prompt_eval_s=(
                resp["prompt_eval_duration"] / ns
                if isinstance(resp.get("prompt_eval_duration"), int)
                else None
            ),
        )


# ---- Anthropic -----------------------------------------------------------------------------------
class AnthropicBackend:
    """The Anthropic Messages API. Built only through :func:`make_anthropic` (flag and key checks)."""

    name = "anthropic"

    def __init__(
        self,
        model: str,
        *,
        api_key: str,
        base_url: str = ANTHROPIC_URL,
        timeout_s: float = 600.0,
        opener: Opener = urllib.request.urlopen,
    ) -> None:
        if not model:
            raise LLMError("anthropic needs a model id: MEDIGRAPH_LLM=anthropic:<model id>")
        self.model = model
        self.api_key = api_key
        self.base = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self.opener = opener

    def identity(self) -> tuple[str, str, str | None]:
        return (self.name, self.model, None)

    def info(self) -> dict[str, Any]:
        return {"backend": self.name, "model": self.model, "digest": None}

    def body(self, req: Request) -> dict[str, Any]:
        # The Messages API has no seed and no output schema; the prompt itself asks for the format.
        return {
            "model": self.model,
            "max_tokens": req.max_tokens,
            "temperature": req.temperature,
            "system": req.system,
            "messages": [{"role": "user", "content": req.user}],
        }

    def complete(self, req: Request) -> Completion:
        headers = {"x-api-key": self.api_key, "anthropic-version": ANTHROPIC_VERSION}
        t0 = time.monotonic()
        resp = _http_json(
            self.base + "/v1/messages",
            self.body(req),
            headers=headers,
            timeout=self.timeout_s,
            opener=self.opener,
        )
        latency = time.monotonic() - t0
        text = "".join(b.get("text", "") for b in resp.get("content") or [] if b.get("type") == "text")
        usage = resp.get("usage") or {}
        return Completion(
            text=strip_think(text),
            model=str(resp.get("model") or self.model),
            digest=None,
            prompt_tokens=usage.get("input_tokens"),
            completion_tokens=usage.get("output_tokens"),
            latency_s=latency,
            truncated=resp.get("stop_reason") == "max_tokens",
            backend=self.name,
        )


def make_anthropic(
    model: str,
    *,
    backend_flag: str | None,
    env: Mapping[str, str] | None = None,
    base_url: str = ANTHROPIC_URL,
    opener: Opener = urllib.request.urlopen,
) -> AnthropicBackend:
    """The Anthropic backend, only when the run passed ``--backend anthropic`` and a key is set."""
    env = os.environ if env is None else env
    if backend_flag != "anthropic":
        raise LLMError(
            "the anthropic backend runs only with --backend anthropic (paid API; never by default)"
        )
    key = env.get("ANTHROPIC_API_KEY")
    if not key:
        raise LLMError("the anthropic backend needs ANTHROPIC_API_KEY in the environment")
    return AnthropicBackend(model, api_key=key, base_url=base_url, opener=opener)


# ---- replay and fake -----------------------------------------------------------------------------
def read_cache(path: Path) -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                rows[row["key"]] = row
    return rows


def _from_row(row: Mapping[str, Any], *, cached: bool) -> Completion:
    return Completion(
        text=row["text"],
        model=row["model"],
        digest=row.get("digest"),
        prompt_tokens=row.get("prompt_tokens"),
        completion_tokens=row.get("completion_tokens"),
        latency_s=float(row.get("latency_s") or 0.0),
        truncated=bool(row.get("truncated")),
        backend=row["backend"],
        cached=cached,
        key=row["key"],
        load_s=row.get("load_s"),
        prompt_eval_s=row.get("prompt_eval_s"),
    )


class ReplayBackend:
    """Answers from a results folder's ``llm_cache.jsonl``; a request it has no answer for is an error."""

    name = "replay"

    def __init__(self, folder: str | Path) -> None:
        self.path = Path(folder) / CACHE_FILE
        self.rows = read_cache(self.path)
        if not self.rows:
            raise LLMError(f"nothing to replay: no completions in {self.path}")
        ids = {(r["backend"], r["model"], r.get("digest")) for r in self.rows.values()}
        if len(ids) != 1:
            raise LLMError(f"{self.path} mixes models {sorted(map(str, ids))}; replay needs one")
        self._identity: tuple[str, str, str | None] = next(iter(ids))

    def identity(self) -> tuple[str, str, str | None]:
        return self._identity

    def info(self) -> dict[str, Any]:
        backend, model, digest = self._identity
        return {"backend": self.name, "replays": backend, "model": model, "digest": digest}

    def complete(self, req: Request) -> Completion:
        key = cache_key(self._identity, req)
        row = self.rows.get(key)
        if row is None:
            raise LLMError(f"replay miss: no completion for key {key[:12]} in {self.path}")
        return _from_row(row, cached=True)


class FakeBackend:
    """Scripted replies for tests: a list (served in order) or a function of the request."""

    name = "fake"

    def __init__(
        self, replies: list[str] | Callable[[Request], str] | None = None, *, model: str = "fake-model"
    ) -> None:
        self.replies = replies if replies is not None else ["[]"]
        self.model = model
        self.requests: list[Request] = []

    def identity(self) -> tuple[str, str, str | None]:
        return (self.name, self.model, "fake-digest")

    def info(self) -> dict[str, Any]:
        return {"backend": self.name, "model": self.model, "digest": "fake-digest"}

    def complete(self, req: Request) -> Completion:
        self.requests.append(req)
        if callable(self.replies):
            text = self.replies(req)
        elif self.replies:
            text = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        else:
            text = ""
        return Completion(
            text=strip_think(text),
            model=self.model,
            digest="fake-digest",
            prompt_tokens=(len(req.system) + len(req.user)) // 3,
            completion_tokens=len(text) // 3,
            latency_s=0.0,
            truncated=False,
            backend=self.name,
        )


# ---- the client systems use ----------------------------------------------------------------------
@dataclass
class LLM:
    """One backend plus an optional completion cache file (``<results folder>/llm_cache.jsonl``)."""

    backend: Any
    cache_path: Path | None = None
    _cache: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        if self.cache_path is not None:
            self._cache = read_cache(self.cache_path)

    def info(self) -> dict[str, Any]:
        return self.backend.info()

    def identity(self) -> tuple[str, str, str | None]:
        return self.backend.identity()

    def complete(
        self,
        system: str,
        user: str,
        *,
        max_tokens: int,
        num_ctx: int,
        temperature: float = 0.0,
        seed: int = DEFAULT_SEED,
        format: Any = None,
    ) -> Completion:
        req = Request(system, user, max_tokens, num_ctx, temperature, seed, format)
        key = cache_key(self.identity(), req)
        if key in self._cache:
            return _from_row(self._cache[key], cached=True)
        got = self.backend.complete(req)
        backend, model, digest = self.identity()
        comp = Completion(**{**asdict(got), "key": key, "backend": backend, "model": model, "digest": digest})
        if self.cache_path is not None:
            row = cache_row(req, comp)
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            with self.cache_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n")
            self._cache[key] = row
        return comp


def cache_row(req: Request, comp: Completion) -> dict[str, Any]:
    """One ``llm_cache.jsonl`` row: the reply in full, each prompt in full only when short."""
    return {
        "data_label": DATA_LABEL,
        "key": comp.key,
        "backend": comp.backend,
        "model": comp.model,
        "digest": comp.digest,
        "params": req.params(),
        "system_sha256": sha256_text(req.system),
        "system_chars": len(req.system),
        "system": req.system if len(req.system) <= LONG_PROMPT_CHARS else None,
        "user_sha256": sha256_text(req.user),
        "user_chars": len(req.user),
        "user": req.user if len(req.user) <= LONG_PROMPT_CHARS else None,
        "text": comp.text,
        "prompt_tokens": comp.prompt_tokens,
        "completion_tokens": comp.completion_tokens,
        "latency_s": round(comp.latency_s, 3),
        "load_s": None if comp.load_s is None else round(comp.load_s, 3),
        "prompt_eval_s": None if comp.prompt_eval_s is None else round(comp.prompt_eval_s, 3),
        "truncated": comp.truncated,
    }


def make_backend(spec: str, *, backend_flag: str | None = None, env: Mapping[str, str] | None = None) -> Any:
    """A backend from ``ollama:<tag>``, ``anthropic:<id>``, ``replay:<dir>`` or ``fake``."""
    env = os.environ if env is None else env
    kind, _, arg = spec.partition(":")
    if backend_flag is not None and backend_flag != kind:
        raise LLMError(f"--backend {backend_flag} does not match the model spec {spec!r}")
    if kind == "ollama":
        return OllamaBackend(arg, env=env)
    if kind == "anthropic":
        return make_anthropic(arg, backend_flag=backend_flag, env=env)
    if kind == "replay":
        if not arg:
            raise LLMError("replay needs a results folder: MEDIGRAPH_LLM=replay:<dir>")
        return ReplayBackend(arg)
    if kind == "fake":
        return FakeBackend()
    raise LLMError(f"unknown LLM spec {spec!r}; use ollama:<tag>, anthropic:<id>, replay:<dir> or fake")


def from_env(
    spec: str | None = None,
    *,
    default: str | None = None,
    backend_flag: str | None = None,
    cache_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> LLM:
    """The LLM named by ``spec``, else ``MEDIGRAPH_LLM``, else ``default`` (the frozen run config)."""
    env = os.environ if env is None else env
    chosen = spec or env.get(ENV) or default
    if not chosen:
        raise LLMError(f"no model chosen: set {ENV}=ollama:<tag>|anthropic:<id>|replay:<dir>|fake")
    backend = make_backend(chosen, backend_flag=backend_flag, env=env)
    return LLM(backend, None if cache_dir is None else Path(cache_dir) / CACHE_FILE)


def complete(
    system: str,
    user: str,
    *,
    max_tokens: int,
    num_ctx: int,
    temperature: float = 0.0,
    seed: int = DEFAULT_SEED,
    format: Any = None,
    llm: LLM | None = None,
) -> Completion:
    """One completion with the LLM from :func:`from_env` (or the one given)."""
    return (llm or from_env()).complete(
        system,
        user,
        max_tokens=max_tokens,
        num_ctx=num_ctx,
        temperature=temperature,
        seed=seed,
        format=format,
    )
