"""Dormant, I/O-free session metadata contract. Only an approved host may bind authority.

No runtime imports or registration: callers supply primitive DTOs and a clock explicitly.
The binding asserts metadata provenance, never process liveness or permission to control a session.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace

SOURCE = "hermes-tui-metadata-v1"
COVERAGE = "allowlisted-hermes-tui-desktop"
MAX_IDENTITIES = 20
MAX_OUTPUT_BYTES = 16_384
MAX_AGE_MS = 30_000
_MAX_INTEGER = 2**53 - 1
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_UUID = re.compile(r"[0-9a-f]{32}")
_SESSION_ID = re.compile(r"[0-9]{8}_[0-9]{6}_[0-9a-f]{6}")
_PATH_PART = re.compile(r"[A-Za-z0-9_. -]+")
_SCOPE_FIELDS = ("source", "store", "store_id", "profile", "producer_id", "producer_generation", "generation")
_IDENTITY_FIELDS = ("session_id", "engine", "surface", "owner", "project", "entity", "cwd",
                    "runtime_id", "runtime_generation", "persisted", "borrowed")
_ENVELOPE_FIELDS = (*_SCOPE_FIELDS, "version", "coverage", "complete", "health", "observed_at",
                    "expires_at", "sessions")
_ROW_FIELDS = (*_IDENTITY_FIELDS, "state", "observed_at")


class BindingRejected(ValueError):
    """Static, payload-free refusal: malformed host data must never reach logs."""


def _shape(value: object, fields: tuple[str, ...]) -> bool:
    # Exact builtins exclude custom iteration, key equality, descriptors and coercion.
    return (type(value) is dict and len(value) == len(fields)
            and all(type(key) is str for key in value) and set(value) == set(fields))


def _integer(value: object, minimum: int = 0) -> bool:
    return type(value) is int and minimum <= value <= _MAX_INTEGER


def _matches(pattern: re.Pattern, value: object) -> bool:
    return type(value) is str and pattern.fullmatch(value) is not None


def _canonical_path(value: object) -> bool:
    """Lexical canonical form only; an approved host must attest namespace and symlink resolution."""
    if type(value) is not str or not value.startswith("/") or len(value) > 512:
        return False
    parts = value[1:].split("/")
    return all(part not in ("", ".", "..") and _matches(_PATH_PART, part)
               and part == part.strip() for part in parts)


def _valid_scope(value: dict) -> bool:
    return (type(value["source"]) is str and value["source"] == SOURCE
            and _canonical_path(value["store"]) and value["store"].endswith("/state.db")
            and _matches(_UUID, value["store_id"]) and _matches(_TOKEN, value["profile"])
            and _matches(_UUID, value["producer_id"])
            and _integer(value["producer_generation"], 1) and _integer(value["generation"], 1))


def _valid_identity(value: dict) -> bool:
    return (value["persisted"] is True and value["borrowed"] is False
            and type(value["engine"]) is str and value["engine"] == "hermes"
            and type(value["surface"]) is str and value["surface"] in ("tui", "desktop")
            and _matches(_SESSION_ID, value["session_id"])
            and all(_matches(_TOKEN, value[key]) for key in ("owner", "project", "entity"))
            and _canonical_path(value["cwd"]) and _matches(_UUID, value["runtime_id"])
            and _integer(value["runtime_generation"], 1))


@dataclass(frozen=True, slots=True)
class SessionIdentity:
    """Exact persisted owner mapping, qualified by its HostBinding's store/profile/producer."""

    session_id: str
    engine: str
    surface: str
    owner: str
    project: str
    entity: str
    cwd: str
    runtime_id: str
    runtime_generation: int
    persisted: bool
    borrowed: bool

    def to_dict(self) -> dict:
        return {key: getattr(self, key) for key in _IDENTITY_FIELDS}


def _identities(value: object) -> tuple[SessionIdentity, ...] | None:
    if type(value) is not list or len(value) > MAX_IDENTITIES:
        return None
    result = []
    durable_ids, runtime_ids = set(), set()
    for row in value:
        if not _shape(row, _IDENTITY_FIELDS) or not _valid_identity(row):
            return None
        if row["session_id"] in durable_ids or row["runtime_id"] in runtime_ids:
            return None
        durable_ids.add(row["session_id"])
        runtime_ids.add(row["runtime_id"])
        result.append(SessionIdentity(**row))
    return tuple(result)


@dataclass(frozen=True, slots=True)
class HostBinding:
    """Out-of-band authority and clock watermark, copied by bind_host, never taken from a packet."""

    source: str
    store: str
    store_id: str
    profile: str
    producer_id: str
    producer_generation: int
    generation: int
    identities: tuple[SessionIdentity, ...]
    last_now_ms: int = 0

    def scope(self) -> dict:
        return {key: getattr(self, key) for key in _SCOPE_FIELDS}


def _valid_binding(binding: object) -> bool:
    if type(binding) is not HostBinding:
        return False
    if (not _valid_scope(binding.scope()) or not _integer(binding.last_now_ms)
            or type(binding.identities) is not tuple or len(binding.identities) > MAX_IDENTITIES):
        return False
    if not all(type(row) is SessionIdentity for row in binding.identities):
        return False
    return _identities([row.to_dict() for row in binding.identities]) is not None


def bind_host(context: object) -> HostBinding:
    """Call only from an approved host, with trusted metadata independent of observation input."""
    if not _shape(context, (*_SCOPE_FIELDS, "identities")) or not _valid_scope(context):
        raise BindingRejected("Host binding rejected")
    identities = _identities(context["identities"])
    if identities is None:
        raise BindingRejected("Host binding rejected")
    return HostBinding(**{key: context[key] for key in _SCOPE_FIELDS}, identities=identities)


def _replacement_fresh(previous: HostBinding, replacement: HostBinding) -> bool:
    if replacement.generation <= previous.generation:
        return False
    if replacement.producer_id != previous.producer_id:
        return True
    if replacement.producer_generation < previous.producer_generation:
        return False
    old_store = (previous.store, previous.store_id, previous.profile)
    new_store = (replacement.store, replacement.store_id, replacement.profile)
    if old_store != new_store and replacement.producer_generation <= previous.producer_generation:
        return False
    old_runtimes = {row.runtime_id: row for row in previous.identities}
    for row in replacement.identities:
        old = old_runtimes.get(row.runtime_id)
        if old is not None and (row.runtime_generation < old.runtime_generation
                                or (row != old and row.runtime_generation <= old.runtime_generation)):
            return False
    return True


def replace_host(previous: HostBinding, context: object) -> HostBinding:
    """A trusted replacement fences old packets even when the replacement observation fails."""
    if not _valid_binding(previous):
        raise BindingRejected("Host binding rejected")
    replacement = bind_host(context)
    if not _replacement_fresh(previous, replacement):
        raise BindingRejected("Host replacement generation rejected")
    return replace(replacement, last_now_ms=previous.last_now_ms)


@dataclass(frozen=True, slots=True)
class SessionObservation:
    identity: SessionIdentity
    state: str
    observed_at: int

    def to_dict(self) -> dict:
        return {**self.identity.to_dict(), "state": self.state, "observed_at": self.observed_at}


@dataclass(frozen=True, slots=True)
class Projection:
    """Carry binding forward on every call, including rejection, to preserve the clock watermark."""

    binding: HostBinding | None
    available: bool = False
    reason: str = "Observation unavailable"
    sessions: tuple[SessionObservation, ...] = ()
    observed_at: int | None = None
    expires_at: int | None = None

    def to_dict(self) -> dict:
        metadata = None
        if self.available:
            metadata = {"version": 2, **self.binding.scope(), "coverage": COVERAGE,
                        "complete": True, "health": "available", "observed_at": self.observed_at,
                        "expires_at": self.expires_at}
        return {"available": self.available, "reason": self.reason, "liveness": "unknown",
                "counts": {"hermes": len(self.sessions) if self.available else None},
                "sessions": [row.to_dict() for row in self.sessions], "observation": metadata}


def _valid_envelope(raw: object, binding: HostBinding, now_ms: int) -> bool:
    if not _shape(raw, _ENVELOPE_FIELDS):
        return False
    if not _valid_scope(raw) or any(raw[key] != value for key, value in binding.scope().items()):
        return False
    if (type(raw["version"]) is not int or raw["version"] != 2
            or type(raw["coverage"]) is not str or raw["coverage"] != COVERAGE
            or raw["complete"] is not True or type(raw["health"]) is not str
            or raw["health"] != "available"):
        return False
    start, end = raw["observed_at"], raw["expires_at"]
    return (_integer(start) and _integer(end) and start <= now_ms < end
            and 0 < end - start <= MAX_AGE_MS)


def _observed_rows(raw: dict, binding: HostBinding) -> tuple[SessionObservation, ...] | None:
    rows = raw["sessions"]
    if type(rows) is not list or len(rows) != len(binding.identities):
        return None
    allowed = {row.session_id: row for row in binding.identities}
    seen = set()
    result = []
    for row in rows:
        if not _shape(row, _ROW_FIELDS) or not _valid_identity(row):
            return None
        identity = SessionIdentity(**{key: row[key] for key in _IDENTITY_FIELDS})
        if allowed.get(identity.session_id) != identity or identity.session_id in seen:
            return None
        if (type(row["state"]) is not str or row["state"] not in ("observed", "ended", "unknown")
                or not _integer(row["observed_at"]) or row["observed_at"] != raw["observed_at"]):
            return None
        seen.add(identity.session_id)
        result.append(SessionObservation(identity, row["state"], row["observed_at"]))
    return tuple(result)


def project_sessions(binding: HostBinding | None, raw: object, *, now_ms: int) -> Projection:
    """Pure projection, with atomic rejection and static reasons that contain no input values."""
    if not _valid_binding(binding):
        return Projection(None, reason="Host binding unavailable")
    if not _integer(now_ms) or now_ms < binding.last_now_ms:
        return Projection(binding, reason="Observation clock rejected")
    binding = replace(binding, last_now_ms=now_ms)
    if not _valid_envelope(raw, binding, now_ms):
        return Projection(binding, reason="Observation contract rejected")
    rows = _observed_rows(raw, binding)
    if rows is None:
        return Projection(binding, reason="Session identity contract rejected")
    result = Projection(binding, True, "Metadata observed, process liveness unknown", rows,
                        raw["observed_at"], raw["expires_at"])
    if len(json.dumps(result.to_dict(), separators=(",", ":"), ensure_ascii=True).encode("utf-8")) > MAX_OUTPUT_BYTES:
        return Projection(binding, reason="Observation output budget exceeded")
    return result
