"""Raw FHIR reading for gold: files, entries, identity, references and times (docs/eval-spec.md S1-S7, S17).

Standard library only. Nothing here is shared with ``medigraph.fhir`` or ``medigraph.timeutil``.
"""

from __future__ import annotations

import gzip
import json
import re
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any


class GoldShapeError(ValueError):
    """An unexpected shape inside an in-scope element (S7)."""


def as_list(x: Any) -> list[Any]:
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


# ---- files (S1) ----------------------------------------------------------------------------------
SUFFIXES = (".json", ".json.gz")


def read_file(path: str | Path) -> Any:
    p = Path(path)
    raw = gzip.decompress(p.read_bytes()) if p.name.endswith(".gz") else p.read_bytes()
    return json.loads(raw.decode("utf-8"))


def _is_bundle(data: Any) -> bool:
    return isinstance(data, dict) and data.get("resourceType") == "Bundle"


def read_inputs(inputs: Iterable[str | Path]) -> tuple[list[dict[str, Any]], list[str]]:
    """Bundles from files and folders (folders non-recursive, name order), plus skipped file names."""
    bundles: list[dict[str, Any]] = []
    skipped: list[str] = []
    for item in inputs:
        p = Path(item)
        if p.is_dir():
            for f in sorted(x for x in p.iterdir() if x.is_file() and x.name.endswith(SUFFIXES)):
                data = read_file(f)
                if _is_bundle(data):
                    bundles.append(data)
                else:
                    skipped.append(str(f))
        else:
            data = read_file(p)
            if not _is_bundle(data):
                raise GoldShapeError(f"{p}: not a FHIR Bundle")
            bundles.append(data)
    return bundles, skipped


# ---- times (S17) ---------------------------------------------------------------------------------
_TIME = re.compile(
    r"(?P<y>\d{4})(?:-(?P<mo>\d{2})(?:-(?P<d>\d{2})"
    r"(?:T(?P<h>\d{2}):(?P<mi>\d{2}):(?P<s>\d{2})(?:\.(?P<f>\d+))?(?P<tz>Z|[+-]\d{2}:\d{2})?)?)?)?"
)


def parse_time(value: Any, where: str = "") -> datetime:
    """A FHIR date, dateTime or instant as an aware UTC datetime (earliest instant of a partial date)."""
    if not isinstance(value, str):
        raise GoldShapeError(f"{where}: time is not a string: {value!r}")
    m = _TIME.fullmatch(value.strip())
    if not m:
        raise GoldShapeError(f"{where}: not a FHIR date/dateTime/instant: {value!r}")
    try:
        frac = (m["f"] or "")[:6].ljust(6, "0")
        dt = datetime(
            int(m["y"]),
            int(m["mo"] or 1),
            int(m["d"] or 1),
            int(m["h"] or 0),
            int(m["mi"] or 0),
            int(m["s"] or 0),
            int(frac),
            tzinfo=UTC,
        )
    except ValueError as exc:
        raise GoldShapeError(f"{where}: impossible date {value!r}: {exc}") from None
    tz = m["tz"]
    if tz and tz != "Z":
        sign = 1 if tz[0] == "+" else -1
        dt -= sign * timedelta(hours=int(tz[1:3]), minutes=int(tz[4:6]))
    return dt


def utc_text(dt: datetime) -> str:
    """One fixed text form for a UTC instant: ``YYYY-MM-DDTHH:MM:SS.ffffffZ``."""
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# ---- entries and identity (S2-S4) ----------------------------------------------------------------
@dataclass
class Item:
    """One kept resource: its node id, the resource, and the fullUrl aliases of all its copies."""

    node_id: str
    rtype: str
    res: dict[str, Any]
    full_urls: list[str] = field(default_factory=list)


def _last_updated(res: dict[str, Any]) -> tuple[bool, datetime]:
    value = (res.get("meta") or {}).get("lastUpdated")
    if not value:
        return (False, datetime.min.replace(tzinfo=UTC))
    return (True, parse_time(value, f"{res.get('resourceType')}.meta.lastUpdated"))


class RawIndex:
    """Every addressable resource across the bundles, with the lookups references need (S5)."""

    def __init__(self, bundles: Iterable[dict[str, Any]]) -> None:
        self.items: dict[str, Item] = {}
        self.order: list[str] = []
        self.counts: Counter[str] = Counter()
        self._alias: dict[str, str] = {}
        self._ident: dict[tuple[str, str, str], set[str]] = {}
        self._ident_any: dict[tuple[str, str], set[str]] = {}
        for b in bundles:
            for entry in as_list(b.get("entry")):
                res = entry.get("resource") if isinstance(entry, dict) else None
                if not isinstance(res, dict) or not isinstance(res.get("resourceType"), str):
                    self.counts["entries_without_resource"] += 1
                    continue
                self._add(res, entry.get("fullUrl") if isinstance(entry.get("fullUrl"), str) else None)
        for item in self.items.values():
            for url in item.full_urls:
                self._alias[url] = item.node_id
            self._alias[item.node_id] = item.node_id
            for ident in as_list(item.res.get("identifier")):
                if isinstance(ident, dict) and ident.get("system") and ident.get("value"):
                    key = (item.rtype, str(ident["system"]), str(ident["value"]))
                    self._ident.setdefault(key, set()).add(item.node_id)
                    self._ident_any.setdefault(key[1:], set()).add(item.node_id)

    def _add(self, res: dict[str, Any], full_url: str | None) -> None:
        rtype = res["resourceType"]
        rid = res.get("id")
        if not rid and full_url:
            rid = re.split(r"[:/]", full_url)[-1] or None
        if not rid:
            self.counts["unaddressable"] += 1
            return
        node_id = f"{rtype}/{rid}"
        old = self.items.get(node_id)
        if old is None:
            self.items[node_id] = Item(node_id, rtype, res, [full_url] if full_url else [])
            self.order.append(node_id)
            return
        self.counts["duplicates"] += 1
        if full_url and full_url not in old.full_urls:
            old.full_urls.append(full_url)
        if _last_updated(res) >= _last_updated(old.res):  # S4: later lastUpdated wins; a tie, the later copy
            old.res = res

    def __iter__(self) -> Iterator[Item]:
        return (self.items[n] for n in self.order)

    def get(self, node_id: str) -> Item | None:
        return self.items.get(node_id)

    def resolve(self, ref_obj: Any, where: str) -> str | None:
        """Node id a Reference reaches, or None (S5). Raises on a value that is not a Reference (S7)."""
        if not isinstance(ref_obj, dict):
            raise GoldShapeError(f"{where}: Reference is not an object: {ref_obj!r}")
        ref = ref_obj.get("reference")
        ident = ref_obj.get("identifier")
        if isinstance(ref, str) and ref:
            if ref.startswith("#"):
                raise GoldShapeError(f"{where}: contained reference {ref!r} outside medicationReference")
            if ref in self._alias:
                return self._alias[ref]
            if "?identifier=" in ref:
                rtype, _, query = ref.partition("?identifier=")
                system, sep, value = query.partition("|")
                if not sep:
                    raise GoldShapeError(f"{where}: conditional reference without system|value: {ref!r}")
                hits = self._ident.get((rtype.rsplit("/", 1)[-1], system, value), set())
                return next(iter(hits)) if len(hits) == 1 else None
            parts = [p for p in ref.split("?", 1)[0].split("/") if p]
            if "_history" in parts:
                parts = parts[: parts.index("_history")]
            if len(parts) >= 2:
                return self._alias.get("/".join(parts[-2:]))
            return None
        if isinstance(ident, dict):
            system, value = ident.get("system"), ident.get("value")
            if not system or not value:
                raise GoldShapeError(f"{where}: identifier reference without system and value")
            rtype = ref_obj.get("type")
            hits = (
                self._ident.get((rtype, str(system), str(value)), set())
                if rtype
                else self._ident_any.get((str(system), str(value)), set())
            )
            return next(iter(hits)) if len(hits) == 1 else None
        raise GoldShapeError(f"{where}: Reference has neither reference nor identifier: {ref_obj!r}")


def is_reference(x: Any) -> bool:
    """A Reference value: a string ``reference``, or an identifier object with nothing but Reference keys."""
    if not isinstance(x, dict):
        return False
    if isinstance(x.get("reference"), str):
        return True
    return isinstance(x.get("identifier"), dict) and set(x) <= {"identifier", "type", "display"}


def reference_paths(res: dict[str, Any]) -> Iterator[tuple[str, Any]]:
    """(element path, Reference) for every Reference in a resource, outside ``contained``.

    Paths drop list indices: ``Encounter.participant.individual``.
    """
    stack: list[tuple[Any, str]] = [(res, res["resourceType"])]
    while stack:
        x, path = stack.pop()
        if isinstance(x, list):
            stack.extend((v, path) for v in reversed(x))
        elif isinstance(x, dict):
            if is_reference(x):
                yield path, x
                continue
            for k in sorted(x, reverse=True):
                if k != "contained":
                    stack.append((x[k], f"{path}.{k}"))
