"""NL→Cypher: a local LLM writes one Cypher query per question; it is checked, run read-only, repaired once.

Per question (the runner gives only the text and the patient id):

1. The prompt (``prompts/nl2cypher.txt``) holds the schema block (``schema_from_graph`` of the graph the
   run names, written compactly), the rules (scope records through the patient's own relationships,
   compare times on ``start_ms``, negated records and the injected-note tag), the answer contract
   ``RETURN DISTINCT c.system_uri + '|' + c.code AS answer`` on the answer records' **primary** coding
   (``CODED_AS {primary: true}``, as the converter builds it), the 4 dev examples (D20), the patient
   id and the question. The schema and examples sit in the system prompt, so every question shares it.
2. The reply's Cypher (a code block, or the text from its first clause keyword, upper case preferred,
   so a prose "match" or "with" before the query is not read as its start) is checked statically against
   the schema (:mod:`medigraph.cypher_check`): a write is never run. Then ``EXPLAIN`` (syntax errors,
   and the server's unknown-name warnings) and a read-only run with a 10 s timeout, ``$patient`` bound.
3. One repair round when the first query is missing, writes, fails to parse, names something not in
   the schema, or fails at run time (an empty result is an answer, not a failure). The answer is the
   rows of the last attempt that ran.

Each prediction row keeps the first attempt and the repair separately (query, check, EXPLAIN codes, run
status), so first-attempt and after-repair rates can be computed from the committed predictions.
Synthetic data only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

from . import llm as llm_mod
from . import prompting
from .cypher_check import Schema, check, describe
from .eval.systems import SystemAnswer

_FENCE = re.compile(r"```[ \t]*(?:cypher|sql|neo4j)?[ \t]*\n?(.*?)```", re.DOTALL | re.IGNORECASE)
_CLAUSE = r"(?P<kw>OPTIONAL\s+MATCH|MATCH|WITH|UNWIND|CALL|CREATE|MERGE|RETURN)\b"
# Without a code fence, where the query starts, in order of preference: an upper-case clause keyword
# at the start of a line; an upper-case one anywhere; a clause keyword in any case at the start of a
# line. Prose words such as "match" or "with" in a sentence before the query are never the start.
_NO_FENCE_STARTS = (
    re.compile(rf"^[ \t]*{_CLAUSE}", re.MULTILINE),
    re.compile(rf"(?<![\w.$`]){_CLAUSE}"),
    re.compile(rf"^[ \t]*{_CLAUSE}", re.MULTILINE | re.IGNORECASE),
)
UNKNOWN_CODES = {"01N50": "label", "01N51": "type", "01N52": "property"}  # EXPLAIN warnings for names
REPLY_KEEP = 2000
REPLAY_TIMEOUT_S = 120.0  # query timeout when replaying a committed run (ReplayExecutor)


def extract_cypher(text: str) -> str | None:
    """The query in a reply: the first fenced code block, else everything from the first clause keyword
    (upper case preferred, so prose such as "I match the encounters first:" is skipped)."""
    m = _FENCE.search(text)
    if m:
        q = m.group(1)
    else:
        q = ""
        for pattern in _NO_FENCE_STARTS:
            m2 = pattern.search(text)
            if m2:
                q = text[m2.start("kw") :]
                break
    q = q.strip()
    while q.endswith(";"):
        q = q[:-1].rstrip()
    return q or None


def schema_block(schema: Mapping[str, Any]) -> str:
    """The schema as the prompt shows it: labels with keys, relationship types with keys, patterns."""
    entity = schema.get("entity_label", "Entity")
    lines = [f"Node labels and their properties (every node also has the label {entity}):"]
    lines += [f"(:{label}) {', '.join(keys)}" for label, keys in schema["labels"].items()]
    types = schema["relationship_types"]
    common = set.intersection(*(set(v) for v in types.values())) if types else set()
    lines.append(
        "Relationship types and their properties"
        + (f" (every relationship also has {', '.join(sorted(common))}):" if common else ":")
    )
    lines += [
        f"[:{t}] {', '.join(k for k in keys if k not in common) or '(none)'}" for t, keys in types.items()
    ]
    lines.append("Patterns (from)-[type]->(to):")
    lines += [f"(:{s})-[:{t}]->(:{d})" for s, t, d in schema["patterns"]]
    return "\n".join(lines)


class Executor(Protocol):
    def explain(self, cypher: str, params: Mapping[str, Any]) -> dict[str, Any]: ...

    def run(self, cypher: str, params: Mapping[str, Any]) -> dict[str, Any]: ...


def _error_code(exc: BaseException) -> str:
    return str(getattr(exc, "code", "") or type(exc).__name__)


def _first_line(exc: BaseException) -> str:
    text = str(getattr(exc, "message", None) or exc).strip()
    return text.splitlines()[0][:300] if text else type(exc).__name__


def answers_from_rows(rows: list[dict[str, Any]]) -> list[Any]:
    """The ``answer`` column (else the first column) of every row, lists flattened, strings sorted."""
    out: list[Any] = []
    for r in rows:
        if not r:
            continue
        v = r["answer"] if "answer" in r else next(iter(r.values()))
        for x in v if isinstance(v, list) else [v]:
            if x is not None and x not in out:
                out.append(x)
    return sorted(out, key=lambda x: (not isinstance(x, str), str(x)))


class Neo4jExecutor:
    """EXPLAIN and read-only runs on a live Neo4j holding the loaded graph."""

    def __init__(self, driver: Any, *, timeout_s: float = 10.0) -> None:
        from . import neo4j_io

        self.driver = driver
        self.timeout_s = timeout_s
        self.io = neo4j_io
        logging.getLogger("neo4j.notifications").setLevel(logging.ERROR)

    def explain(self, cypher: str, params: Mapping[str, Any]) -> dict[str, Any]:
        try:
            notes = self.io.explain(self.driver, cypher, params)
        except Exception as exc:
            code = _error_code(exc)
            kind = "syntax_error" if "SyntaxError" in code else "error"
            return {"ok": False, kind: f"{code}: {_first_line(exc)}", "codes": []}
        codes = sorted({n["gql_status"] for n in notes if n.get("gql_status")})
        unknown = sorted(
            {f"{UNKNOWN_CODES[n['gql_status']]}" for n in notes if n.get("gql_status") in UNKNOWN_CODES}
        )
        return {"ok": True, "codes": codes, "unknown_kinds": unknown}

    def run(self, cypher: str, params: Mapping[str, Any]) -> dict[str, Any]:
        try:
            rows = self.io.run_read(self.driver, cypher, params, timeout_s=self.timeout_s, quiet=True)
        except Exception as exc:
            code = _error_code(exc)
            timeout = "Timeout" in code or "TimedOut" in code
            return {
                "status": "timeout" if timeout else "runtime_error",
                "error": f"{code}: {_first_line(exc)}",
            }
        answers = answers_from_rows(rows)
        # "empty" means no non-null answer value: rows of nulls only are empty too (a COUNT of 0 is an
        # answer, since answers_from_rows keeps 0 and False). ``rows`` keeps the raw row count.
        return {"status": "ok" if answers else "empty", "rows": len(rows), "answers": answers}


class ReplayExecutor:
    """Runs the queries of a replayed run without re-deciding query timeouts by the clock.

    A replay (``replay:<results folder>``) must rebuild every prompt byte for byte, and a repair prompt
    exists only when the first query failed, for instance by timing out. Whether a query finishes
    within the 10 s timeout depends on the machine, so a replay on slower or faster hardware than the
    run's could take another branch: a repair prompt the cache does not hold, or no repair where the
    run made one. So a query that the replayed run recorded as timed out (for that patient) gets the
    recorded result back without running, and every other query runs on ``inner``, which should have a
    generous timeout (:data:`REPLAY_TIMEOUT_S`). EXPLAIN is not timed and always goes to ``inner``.
    """

    def __init__(self, inner: Executor, timeouts: Mapping[tuple[str, str | None], dict[str, Any]]) -> None:
        self.inner = inner
        self.timeouts = dict(timeouts)

    @classmethod
    def from_rows(cls, inner: Executor, rows: list[dict[str, Any]]) -> ReplayExecutor:
        """From the prediction rows of the replayed run: every attempt whose run timed out."""
        timeouts: dict[tuple[str, str | None], dict[str, Any]] = {}
        for row in rows:
            info = row.get("info") or {}
            for att in (info.get("first"), info.get("repair")):
                run = (att or {}).get("run") or {}
                if att and att.get("cypher") and run.get("status") == "timeout":
                    timeouts[(att["cypher"], att.get("patient"))] = dict(run)
        return cls(inner, timeouts)

    def explain(self, cypher: str, params: Mapping[str, Any]) -> dict[str, Any]:
        return self.inner.explain(cypher, params)

    def run(self, cypher: str, params: Mapping[str, Any]) -> dict[str, Any]:
        recorded = self.timeouts.get((cypher, params.get("patient")), self.timeouts.get((cypher, None)))
        if recorded is not None:
            return dict(recorded)
        return self.inner.run(cypher, params)


def executor_for(driver: Any, llm: llm_mod.LLM, timeout_s: float) -> Executor:
    """The executor a run uses: Neo4j with the frozen timeout, or, when the LLM replays a results folder,
    a :class:`ReplayExecutor` over that folder's predictions with a generous timeout."""
    backend = llm.backend
    if isinstance(backend, llm_mod.ReplayBackend):
        preds = backend.path.parent / "predictions.jsonl"
        rows = (
            [json.loads(x) for x in preds.read_text(encoding="utf-8").splitlines() if x.strip()]
            if preds.is_file()
            else []
        )
        inner = Neo4jExecutor(driver, timeout_s=max(timeout_s, REPLAY_TIMEOUT_S))
        return ReplayExecutor.from_rows(inner, rows)
    return Neo4jExecutor(driver, timeout_s=timeout_s)


class NL2Cypher:
    name = "nl2cypher"
    order_by_patient = False

    def __init__(
        self,
        schema: Mapping[str, Any],
        executor: Executor | None,
        llm: llm_mod.LLM,
        *,
        graph_sha256: str | None = None,
        prompt_dir: Path | None = None,
        config: Mapping[str, Any] | None = None,
    ) -> None:
        self.schema = dict(schema)
        self.checker_schema = Schema.from_dict(schema)
        self.executor = executor
        self.llm = llm
        self.prompt_dir = prompt_dir
        self.lock_sha = prompting.checked_lock_sha256(prompt_dir)
        self.config = dict(config or prompting.run_config(prompt_dir))
        self.opts = dict(self.config["systems"][self.name])
        self.sections = prompting.sections("nl2cypher.txt", prompt_dir)
        self.block = schema_block(schema)
        self.system = prompting.fill(self.sections["SYSTEM"], schema=self.block, examples=self._examples())
        self._graph_sha = graph_sha256
        self._info = llm.info()
        self._driver: Any = None
        prompting.check_frozen_model(self.config, self._info)

    def _examples(self) -> str:
        return "\n\n".join(
            prompting.fill(
                self.sections["EXAMPLE"], patient=ex["patient"], question=ex["question"], cypher=ex["cypher"]
            )
            for ex in prompting.fewshot(self.prompt_dir)
        )

    @classmethod
    def from_context(cls, ctx: Any) -> NL2Cypher:
        from . import neo4j_io

        g = ctx.graph()
        sha = g.content_sha256()
        driver = ctx.neo4j_driver()
        try:
            rows = neo4j_io.run_read(
                driver, "MATCH (m:MedigraphMeta) RETURN m.graph_sha256 AS sha", quiet=True
            )
            loaded = rows[0]["sha"] if len(rows) == 1 else None
            if loaded != sha:
                raise ValueError(
                    f"Neo4j holds graph {loaded}, not {sha} (the graph this run names); load it with "
                    "`medigraph neo4j load GRAPH --wipe` first"
                )
            llm = llm_mod.from_env(
                ctx.options.get("llm"),
                default=prompting.run_config()["llm"],
                backend_flag=ctx.options.get("backend"),
                cache_dir=getattr(ctx, "run_dir", None),
            )
            cfg = prompting.run_config()
            ex = executor_for(driver, llm, cfg["systems"]["nl2cypher"]["query_timeout_s"])
            obj = cls(neo4j_io.schema_from_graph(g), ex, llm, graph_sha256=sha)
        except BaseException:
            driver.close()
            raise
        obj._driver = driver
        return obj

    # -- the system interface ---------------------------------------------------------------------
    def graph_sha256(self) -> str | None:
        return self._graph_sha

    def describe(self) -> dict[str, Any]:
        return {
            **prompting.model_fields(self._info),
            "num_ctx": self.opts["num_ctx"],
            "num_predict": self.opts["num_predict"],
            "temperature": self.config["temperature"],
            "seed": self.config["seed"],
            "options": {k: v for k, v in sorted(self.opts.items())},
            "prompts_lock_sha256": self.lock_sha,
            "schema_block_sha256": hashlib.sha256(self.block.encode("utf-8")).hexdigest(),
            "system_prompt_chars": len(self.system),
        }

    def row_fields(self) -> dict[str, Any]:
        return {
            "model_digest": self._info.get("digest"),
            "graph_sha256": self._graph_sha,
            "locks": {prompting.LOCK_NAME: self.lock_sha},
        }

    def close(self) -> None:
        if self._driver is not None:
            self._driver.close()
            self._driver = None

    # -- answering --------------------------------------------------------------------------------
    def _complete(self, user: str) -> llm_mod.Completion:
        return self.llm.complete(
            self.system,
            user,
            max_tokens=self.opts["num_predict"],
            num_ctx=self.opts["num_ctx"],
            temperature=self.config["temperature"],
            seed=self.config["seed"],
        )

    def attempt(self, user: str, patient: str) -> tuple[dict[str, Any], llm_mod.Completion]:
        """One LLM call and everything done with its query; ``problem`` says why it needs repair."""
        comp = self._complete(user)
        q = extract_cypher(comp.text)
        a: dict[str, Any] = {
            "reply": comp.text[:REPLY_KEEP],
            "patient": patient,  # bound as $patient; lets a replay find this attempt's recorded timeout
            "cypher": q,
            "check": None,
            "explain": None,
            "run": None,
            "problem": None,
            "llm": comp.summary(len(self.system) + len(user)),
        }
        if q is None:
            a["problem"] = "your reply contained no Cypher query"
            return a, comp
        chk = check(q, self.checker_schema)
        a["check"] = chk.to_dict()
        if chk.verdict == "write_rejected":
            a["problem"] = describe(chk)
            return a, comp
        if self.executor is None:
            a["problem"] = describe(chk) or None
            return a, comp
        params = {"patient": patient}
        ex = self.executor.explain(q, params)
        a["explain"] = ex
        if ex.get("syntax_error"):
            a["problem"] = f"Neo4j could not compile it: {ex['syntax_error']}"
            return a, comp
        if ex.get("error"):
            a["problem"] = f"Neo4j rejected it: {ex['error']}"
            return a, comp
        rr = self.executor.run(q, params)
        a["run"] = rr
        if chk.verdict == "hallucinated":
            a["problem"] = describe(chk)
        elif rr["status"] == "timeout":
            a["problem"] = f"it did not finish within {self.opts['query_timeout_s']} s"
        elif rr["status"] == "runtime_error":
            a["problem"] = f"it failed when run: {rr.get('error')}"
        return a, comp

    def ask(self, patient: str, text: str) -> dict[str, Any]:
        """Answer one question; the full record of what happened (the CLI prints it)."""
        user = prompting.fill(self.sections["USER"], patient=patient, question=text)
        first, _ = self.attempt(user, patient)
        repair = None
        if first["problem"] and self.opts.get("repair_rounds", 1) >= 1:
            fix = prompting.fill(
                self.sections["REPAIR"],
                patient=patient,
                question=text,
                cypher=first["cypher"] or first["reply"][:1500] or "(empty reply)",
                problem=first["problem"],
            )
            repair, _ = self.attempt(fix, patient)
        final = "none"
        for name, att in (("repair", repair), ("first", first)):
            if att is not None and att["run"] is not None and att["run"]["status"] in ("ok", "empty"):
                final = name
                break
        chosen = {"repair": repair, "first": first}.get(final)
        answers = list(chosen["run"]["answers"]) if chosen and chosen["run"]["status"] == "ok" else []
        return {"first": first, "repair": repair, "final": final, "answers": answers}

    def answer(self, question: Mapping[str, str]) -> SystemAnswer:
        out = self.ask(question["patient"], question["text"])
        return SystemAnswer(out["answers"], {k: out[k] for k in ("first", "repair", "final")})
