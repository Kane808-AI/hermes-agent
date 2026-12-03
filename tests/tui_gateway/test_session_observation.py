"""Dormant item 75 contract, using synthetic metadata only and no server imports."""

import builtins
import copy
import importlib
import io
import json
import logging
import os
import socket
import sqlite3
import subprocess
from dataclasses import FrozenInstanceError

import pytest

from tui_gateway import session_observation as observation


NOW = 1_800_000_000_000
CANARY = "PRIVATE_PROMPT_CANARY_never_export_or_log"


def identity(index=1):
    return {
        "session_id": f"20260101_000000_{index:06x}", "engine": "hermes", "surface": "desktop",
        "owner": "synthetic-owner", "project": "synthetic-project", "entity": "synthetic-entity",
        "cwd": "/synthetic/project", "runtime_id": f"{index:032x}", "runtime_generation": 1,
        "persisted": True, "borrowed": False,
    }


def context(identities=None, generation=1):
    return {
        "source": "hermes-tui-metadata-v1", "store": "/synthetic/profile/state.db",
        "store_id": "a" * 32, "profile": "synthetic-profile", "producer_id": "b" * 32,
        "producer_generation": 1, "generation": generation,
        "identities": [identity()] if identities is None else identities,
    }


def envelope(trusted=None, rows=None):
    trusted = context() if trusted is None else trusted
    return {
        "version": 2, **{key: value for key, value in trusted.items() if key != "identities"},
        "coverage": "allowlisted-hermes-tui-desktop", "complete": True, "health": "available",
        "observed_at": NOW, "expires_at": NOW + 30_000,
        "sessions": [{**row, "state": "observed", "observed_at": NOW}
                     for row in trusted["identities"]] if rows is None else rows,
    }


def project(raw=None, trusted=None, now=NOW):
    binding = observation.bind_host(context() if trusted is None else trusted)
    return observation.project_sessions(binding, envelope() if raw is None else raw, now_ms=now)


def rejected(result):
    wire = result.to_dict()
    assert wire["available"] is False
    assert wire["sessions"] == []
    assert wire["counts"] == {"hermes": None}
    assert wire["observation"] is None
    assert wire["liveness"] == "unknown"
    return wire


def test_complete_projection_is_exact_metadata_and_binding_is_copied():
    trusted = context()
    binding = observation.bind_host(trusted)
    trusted["identities"][0]["owner"] = "changed"
    result = observation.project_sessions(binding, envelope(), now_ms=NOW)
    wire = result.to_dict()
    assert wire["available"] is True
    assert wire["counts"] == {"hermes": 1}
    assert wire["sessions"] == envelope()["sessions"]
    assert wire["liveness"] == "unknown"
    assert wire["observation"]["coverage"] == "allowlisted-hermes-tui-desktop"
    assert len(json.dumps(wire, separators=(",", ":")).encode()) <= observation.MAX_OUTPUT_BYTES
    wire["sessions"][0]["owner"] = "changed"
    assert result.to_dict()["sessions"][0]["owner"] == "synthetic-owner"
    with pytest.raises(FrozenInstanceError):
        binding.generation = 9


def test_complete_empty_is_distinct_from_missing_or_unavailable():
    trusted = context(identities=[])
    assert project(envelope(trusted), trusted).to_dict()["counts"] == {"hermes": 0}
    rejected(observation.project_sessions(None, envelope(), now_ms=NOW))
    rejected(project({}))
    rejected(project(envelope(rows=[])))  # omitting an approved identity is incomplete
    for patch in ({"complete": False}, {"health": "outage"}):
        rejected(project({**envelope(trusted), **patch}, trusted))


@pytest.mark.parametrize("field", list(context()))
def test_missing_binding_fields_cannot_establish_authority(field):
    trusted = context()
    del trusted[field]
    with pytest.raises(observation.BindingRejected, match="Host binding rejected"):
        observation.bind_host(trusted)


@pytest.mark.parametrize("field", list(identity()))
def test_missing_or_wrong_identity_rejects_entire_observation(field):
    raw = envelope(context([identity(1), identity(2)]))
    trusted = context([identity(1), identity(2)])
    del raw["sessions"][1][field]
    rejected(project(raw, trusted))
    raw = envelope(trusted)
    raw["sessions"][1][field] = "wrong"
    rejected(project(raw, trusted))


@pytest.mark.parametrize("field", [key for key in context() if key != "identities"])
def test_wrong_source_store_profile_producer_or_generation_rejects(field):
    raw = envelope()
    raw[field] = 2 if field.endswith("generation") else "other"
    rejected(project(raw))


@pytest.mark.parametrize("field", list(envelope()))
def test_every_envelope_field_is_required(field):
    raw = envelope()
    del raw[field]
    rejected(project(raw))


@pytest.mark.parametrize("patch", [
    {"engine": "codex"}, {"surface": "cli"}, {"surface": "tui-viewer"},
    {"persisted": False}, {"persisted": 1}, {"borrowed": True}, {"borrowed": 0},
    {"owner": None}, {"project": ""}, {"entity": None}, {"runtime_generation": True},
    {"runtime_id": "1234abcd"}, {"session_id": "000001"},
    {"cwd": "/synthetic/../other"}, {"cwd": "/synthetic//project"},
    {"cwd": "/synthetic/./project"}, {"cwd": "/synthetic/project/"},
    {"cwd": "relative/project"}, {"cwd": "/synthetic/project%2fother"},
])
def test_drafts_borrowed_children_missing_mapping_and_aliases_cannot_bind(patch):
    trusted = context([{**identity(), **patch}])
    with pytest.raises(observation.BindingRejected):
        observation.bind_host(trusted)
    raw = envelope()
    raw["sessions"][0].update(patch)
    rejected(project(raw))


@pytest.mark.parametrize("field", ["session_id", "runtime_id"])
def test_duplicate_binding_or_packet_is_atomic(field):
    trusted = context([identity(1), identity(2)])
    trusted["identities"][1][field] = trusted["identities"][0][field]
    with pytest.raises(observation.BindingRejected):
        observation.bind_host(trusted)
    trusted = context([identity(1), identity(2)])
    raw = envelope(trusted)
    raw["sessions"][1] = copy.deepcopy(raw["sessions"][0])
    rejected(project(raw, trusted))


def test_time_bounds_and_clock_rollback_cannot_resurrect_expired_data():
    binding = observation.bind_host(context())
    fresh = observation.project_sessions(binding, envelope(), now_ms=NOW + 29_999)
    assert fresh.to_dict()["available"]
    expired = observation.project_sessions(fresh.binding, envelope(), now_ms=NOW + 30_000)
    rejected(expired)
    rejected(observation.project_sessions(expired.binding, envelope(), now_ms=NOW))
    for now in (NOW - 1, True, "now", float("nan"), float("inf")):
        rejected(observation.project_sessions(binding, envelope(), now_ms=now))
    for patch in ({"expires_at": NOW}, {"expires_at": NOW + 30_001},
                  {"observed_at": NOW + 1}, {"observed_at": True}, {"expires_at": 1.5}):
        rejected(project({**envelope(), **patch}))
    raw = envelope()
    raw["sessions"][0]["observed_at"] -= 1
    rejected(project(raw))


def test_replacement_revokes_old_generation_even_when_new_packet_fails():
    binding = observation.bind_host(context())
    current = project()
    replacement = context(generation=2)
    replacement["producer_id"] = "c" * 32
    replacement["store_id"] = "d" * 32
    binding = observation.replace_host(current.binding, replacement)
    failed = observation.project_sessions(binding, {**envelope(replacement), "health": "outage"}, now_ms=NOW)
    rejected(failed)
    rejected(observation.project_sessions(failed.binding, envelope(), now_ms=NOW))
    assert observation.project_sessions(failed.binding, envelope(replacement), now_ms=NOW).to_dict()["available"]
    for generation in (1, 2):
        with pytest.raises(observation.BindingRejected):
            observation.replace_host(binding, context(generation=generation))


def test_compression_cwd_and_owner_rebinding_requires_new_exact_mapping():
    trusted = context(generation=2)
    trusted["identities"][0].update(session_id="20260101_000001_abcdef", cwd="/synthetic/new",
                                   owner="new-owner", runtime_generation=2)
    binding = observation.replace_host(observation.bind_host(context()), trusted)
    rejected(observation.project_sessions(binding, envelope(), now_ms=NOW))
    assert observation.project_sessions(binding, envelope(trusted), now_ms=NOW).to_dict()["available"]


def test_same_producer_cannot_regress_or_change_mapping_without_generation():
    binding = observation.bind_host(context())
    for patch in ({"owner": "other"}, {"cwd": "/synthetic/other"}, {"runtime_generation": 0}):
        trusted = context(generation=2)
        trusted["identities"][0].update(patch)
        with pytest.raises(observation.BindingRejected):
            observation.replace_host(binding, trusted)
    trusted = context(generation=2)
    trusted["store_id"] = "d" * 32
    with pytest.raises(observation.BindingRejected):
        observation.replace_host(binding, trusted)
    trusted["producer_generation"] = 2
    binding = observation.replace_host(binding, trusted)
    trusted = {**trusted, "generation": 3, "producer_generation": 1}
    with pytest.raises(observation.BindingRejected):
        observation.replace_host(binding, trusted)


class Hostile:
    def __str__(self):
        raise AssertionError("coercion executed")

    @property
    def sessions(self):
        raise AssertionError("getter executed")


class HostileDict(dict):
    def __iter__(self):
        raise AssertionError("iteration executed")

    def __getitem__(self, key):
        raise AssertionError("getter executed")


@pytest.mark.parametrize("extra", ["messages", "system_prompt", "credentials", "pid", "argv", "trusted"])
def test_unknown_fields_and_privacy_canaries_never_export_or_log(extra, caplog):
    caplog.set_level(logging.DEBUG)
    for location in ("envelope", "row", "binding"):
        raw = envelope()
        trusted = context()
        target = trusted if location == "binding" else raw if location == "envelope" else raw["sessions"][0]
        target[extra] = CANARY
        if location == "binding":
            with pytest.raises(observation.BindingRejected) as error:
                observation.bind_host(trusted)
            assert CANARY not in str(error.value)
        else:
            assert CANARY not in json.dumps(rejected(project(raw)))
    assert CANARY not in caplog.text


def test_hostile_objects_getters_subclasses_and_values_are_not_executed():
    for bad in (Hostile(), HostileDict(envelope()), [], None):
        rejected(observation.project_sessions(observation.bind_host(context()), bad, now_ms=NOW))
        with pytest.raises(observation.BindingRejected):
            observation.bind_host(bad)
    raw = envelope()
    raw["sessions"][0]["owner"] = Hostile()
    rejected(project(raw))
    raw["sessions"][0] = HostileDict(raw["sessions"][0])
    rejected(project(raw))


def test_max_cohort_and_fixed_output_budget_never_truncate():
    trusted = context([identity(i) for i in range(1, 21)])
    assert project(envelope(trusted), trusted).to_dict()["counts"] == {"hermes": 20}
    trusted["identities"].append(identity(21))
    with pytest.raises(observation.BindingRejected):
        observation.bind_host(trusted)
    trusted = context([identity(i) for i in range(1, 21)])
    for row in trusted["identities"]:
        row.update(owner="o" * 128, project="p" * 128, entity="e" * 128,
                   cwd="/synthetic/" + "a" * 490)
    rejected(project(envelope(trusted), trusted))


def test_import_and_projection_do_not_perform_io_or_log(monkeypatch, caplog):
    trusted, raw = context(), envelope()
    calls = []

    def forbidden(*args, **kwargs):
        calls.append("forbidden")
        raise AssertionError("forbidden I/O")

    with monkeypatch.context() as guarded:
        for module, name in ((builtins, "open"), (io, "open"), (sqlite3, "connect"),
                             (socket, "socket"), (subprocess, "Popen"), (os, "stat"),
                             (os, "listdir"), (os, "scandir"), (os, "getpid"),
                             (os, "kill"), (logging.Logger, "_log")):
            guarded.setattr(module, name, forbidden)
        # Reload executes the actual import body with I/O tripwires in place.
        module = importlib.reload(observation)
        binding = module.bind_host(trusted)
        assert module.project_sessions(binding, raw, now_ms=NOW).to_dict()["available"]
    assert calls == []
    assert caplog.text == ""
