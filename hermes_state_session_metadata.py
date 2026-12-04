"""Dormant producer capture on the caller's existing write transaction. No file I/O or opens."""

from dataclasses import dataclass
from pathlib import PurePosixPath
import re
from typing import Callable


_ORDER = """id source created_source user_id session_key chat_id chat_type thread_id display_name origin_json
expiry_finalized model model_config system_prompt system_prompt_hash parent_session_id started_at ended_at end_reason
message_count tool_call_count input_tokens output_tokens cache_read_tokens cache_write_tokens reasoning_tokens cwd
git_branch git_repo_root git_metadata_generation billing_provider billing_base_url billing_mode estimated_cost_usd
actual_cost_usd cost_status cost_source pricing_version title title_source last_activity_at last_activity_description
last_activity_provenance api_call_count handoff_state handoff_platform handoff_error compression_failure_cooldown_until
compression_failure_error compression_fallback_streak compression_ineffective_count compression_recovery_deadline
compression_overload_streak profile_name transport_profile rewind_count archived auto_archived pinned hidden last_read_at
tool_names""".split()
_INTS = set("""expiry_finalized message_count tool_call_count input_tokens output_tokens cache_read_tokens
cache_write_tokens reasoning_tokens git_metadata_generation api_call_count compression_fallback_streak
compression_ineffective_count compression_overload_streak rewind_count archived auto_archived pinned hidden""".split())
_REALS = set("""started_at ended_at estimated_cost_usd actual_cost_usd last_activity_at compression_failure_cooldown_until
compression_recovery_deadline last_read_at""".split())
_REQUIRED = set("""source started_at git_metadata_generation compression_fallback_streak compression_ineffective_count
compression_overload_streak rewind_count archived auto_archived pinned hidden""".split())
_SESSIONS = tuple((i, name, "INTEGER" if name in _INTS else "REAL" if name in _REALS else "TEXT",
                   int(name in _REQUIRED), int(name == "id"), 0) for i, name in enumerate(_ORDER))
_LAYOUTS = {"sessions": _SESSIONS, "schema_version": ((0, "version", "INTEGER", 1, 0, 0),),
            "state_meta": ((0, "key", "TEXT", 0, 1, 0), (1, "value", "TEXT", 0, 0, 0))}
_ID = re.compile(r"[0-9]{8}_[0-9]{6}_[0-9a-f]{6}")
_UUID = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True, slots=True)
class CaptureRequest:
    workspace: str
    deadline: int
    clock: Callable[[], int]
    store: str | None = None
    identity: tuple[int, int] | None = None
    request_id: str | None = None
    generation: int = 0


@dataclass(frozen=True, slots=True)
class CapturedMetadata:
    candidate: tuple[str, str, str] | None
    store_id: str
    application_id: int
    observed_at: int
    expires_at: int
    cwds: tuple[str, ...]
    store: str | None
    identity: tuple[int, int] | None
    request_id: str | None
    generation: int


def canonical_text(value) -> bool:
    return (type(value) is str and len(value) <= 512 and value.startswith("/")
            and str(PurePosixPath(value)) == value and ".." not in value.split("/")
            and all(32 <= ord(c) < 127 and c != "\\" for c in value))


def _schema(conn) -> bool:
    objects = conn.execute("SELECT name,type,tbl_name FROM main.sqlite_schema "
                           "WHERE name IN ('sessions','schema_version','state_meta') ORDER BY name").fetchall()
    if [tuple(row) for row in objects] != [(name, "table", name) for name in sorted(_LAYOUTS)]:
        return False
    for name, expected in _LAYOUTS.items():
        tables = conn.execute("SELECT schema,name,type,ncol,wr,strict FROM pragma_table_list(?) "
                              "WHERE schema='main'", (name,)).fetchall()
        if [tuple(row) for row in tables] != [("main", name, "table", len(expected), 0, 0)]:
            return False
        columns = conn.execute('SELECT cid,name,type,"notnull",pk,hidden FROM pragma_table_xinfo(?,\'main\')',
                               (name,)).fetchall()
        if tuple(tuple(row) for row in columns) != expected:
            return False
    return True


def capture_metadata(conn, request: CaptureRequest) -> CapturedMetadata | None:
    if type(request) is not CaptureRequest or not conn.in_transaction or not canonical_text(request.workspace):
        return None
    if not _schema(conn):
        return None
    if [tuple(row) for row in conn.execute("SELECT version FROM main.schema_version LIMIT 2")] != [(31,)]:
        return None
    generation = conn.execute("SELECT key,value FROM main.state_meta WHERE key COLLATE BINARY=? LIMIT 2",
                              ("db_file_generation",)).fetchall()
    if (len(generation) != 1 or generation[0][0] != "db_file_generation" or type(generation[0][1]) is not str
            or not _UUID.fullmatch(generation[0][1])):
        return None
    application = conn.execute("PRAGMA main.application_id").fetchone()[0]
    if type(application) is not int or not 0 < application < 2**31:
        return None
    observed = request.clock()
    if type(observed) is not int or type(request.deadline) is not int or not 0 <= observed < request.deadline:
        return None
    rows = conn.execute("SELECT id,profile_name,cwd FROM main.sessions "
                        "WHERE source COLLATE BINARY IN ('tui','desktop') LIMIT 21").fetchall()
    if len(rows) > 20:
        return None
    seen, candidates, cwds = set(), [], []
    for session_id, profile, cwd in rows:
        if (type(session_id) is not str or not _ID.fullmatch(session_id) or session_id in seen
                or type(profile) is not str or profile != "default" or not canonical_text(cwd)):
            return None
        seen.add(session_id)
        cwds.append(cwd)
        if cwd == request.workspace:
            candidates.append((session_id, profile, cwd))
    if len(candidates) > 1:
        return None
    return CapturedMetadata(candidates[0] if candidates else None, generation[0][1], application,
                            observed, min(observed + 30_000, request.deadline), tuple(cwds), request.store,
                            request.identity, request.request_id, request.generation)
