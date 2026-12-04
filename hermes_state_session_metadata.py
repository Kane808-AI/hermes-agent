"""Dormant producer capture on the caller's existing write transaction. No file I/O or opens."""

from dataclasses import dataclass, replace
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
_EXISTS = ("SELECT 1 FROM main.sessions INDEXED BY sqlite_autoindex_sessions_1 "
           "WHERE id COLLATE BINARY=? LIMIT 1")


@dataclass(frozen=True, slots=True)
class _NewRow:
    connection: object
    candidate: tuple[str, str, str]


@dataclass(frozen=True, slots=True)
class CaptureRequest:
    workspace: str
    deadline: int
    clock: Callable[[], int]
    store: str | None = None
    identity: tuple[int, int] | None = None
    request_id: str | None = None
    generation: int = 0
    _row: _NewRow | None = None


@dataclass(frozen=True, slots=True)
class CapturedMetadata:
    candidate: tuple[str, str, str]
    store_id: str
    application_id: int
    observed_at: int
    expires_at: int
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
    relations = conn.execute('SELECT "table","from","to",on_update,on_delete,match FROM '
                             'pragma_foreign_key_list(\'sessions\',\'main\') ORDER BY "from"').fetchall()
    if [tuple(row) for row in relations] != [
            ("sessions", "parent_session_id", "id", "NO ACTION", "NO ACTION", "NONE"),
            ("system_prompts", "system_prompt_hash", "hash", "NO ACTION", "NO ACTION", "NONE")]:
        return False
    return True


def prepare_metadata(conn, request, session_id, source, profile, cwd, store, identity):
    """Prove a fresh, explicitly scoped insertion without fetching any persisted row values.

    Called under the owner's BEGIN IMMEDIATE, before its upsert. Existing IDs are unavailable:
    COALESCE could preserve a foreign cwd even when the incoming cwd matches the grant.
    """
    if (type(request) is not CaptureRequest or not conn.in_transaction
            or request.store != store or request.identity != identity
            or not canonical_text(request.workspace) or type(session_id) is not str or not _ID.fullmatch(session_id)
            or type(source) is not str or source not in ("tui", "desktop")
            or type(profile) is not str or profile != "default" or type(cwd) is not str or cwd != request.workspace):
        return None
    observed = request.clock()
    if type(observed) is not int or type(request.deadline) is not int or not 0 <= observed < request.deadline:
        return None
    if not _schema(conn):
        return None
    # TEMP relations must not redirect the producer's unqualified writes away from main.
    # No trigger may change the proven insert or its explicit non-NULL scope fields.
    for namespace in ("main", "temp"):
        if conn.execute(f"SELECT 1 FROM {namespace}.sqlite_schema WHERE "
                        "(type='trigger' AND tbl_name COLLATE NOCASE IN ('sessions','system_prompts')) "
                        "OR (?='temp' AND name COLLATE NOCASE IN ('sessions','system_prompts')) LIMIT 1",
                        (namespace,)).fetchone():
            return None
    keys = conn.execute('SELECT name,"unique",origin,partial FROM pragma_index_list(\'sessions\',\'main\') '
                        "WHERE origin='pk'").fetchall()
    if [tuple(row) for row in keys] != [("sqlite_autoindex_sessions_1", 1, "pk", 0)]:
        return None
    columns = conn.execute('SELECT seqno,cid,name,desc,coll,key FROM '
                           "pragma_index_xinfo('sqlite_autoindex_sessions_1','main')").fetchall()
    if [tuple(row) for row in columns] != [(0, 0, "id", 0, "BINARY", 1), (1, -1, None, 0, "BINARY", 0)]:
        return None
    # Forced, covering BINARY primary-key seek, not a cwd predicate or a cohort scan.
    if conn.execute(_EXISTS, (session_id,)).fetchone() is not None:
        return None
    return replace(request, _row=_NewRow(conn, (session_id, profile, cwd)))


def capture_metadata(conn, request: CaptureRequest) -> CapturedMetadata | None:
    if (type(request) is not CaptureRequest or not conn.in_transaction or not canonical_text(request.workspace)
            or type(request._row) is not _NewRow or request._row.connection is not conn
            or request._row.candidate[1:] != ("default", request.workspace)):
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
    return CapturedMetadata(request._row.candidate, generation[0][1], application,
                            observed, min(observed + 30_000, request.deadline), request.store,
                            request.identity, request.request_id, request.generation)
