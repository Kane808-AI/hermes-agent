"""A workspace grant cannot inspect foreign persisted metadata, even before selection."""

import sqlite3

import pytest

from hermes_state import SessionDB
from hermes_state_common import SCHEMA_SQL
from hermes_state_session_metadata import CaptureRequest


ID = "20261203_120000_abcdef"


@pytest.mark.parametrize("foreign_count", [1, 25])
def test_capture_never_reads_foreign_cwd_values(tmp_path, monkeypatch, foreign_count):
    import hermes_state_session_metadata as metadata

    db = SessionDB(tmp_path / "state.db")
    try:
        db._execute_write(lambda conn: conn.executemany(
            "INSERT INTO sessions(id,source,profile_name,cwd,started_at) VALUES(?,'desktop',?,?,0)",
            [(f"20261203_110000_{i:06x}", "PRIVATE_FOREIGN_PROFILE", b"PRIVATE_FOREIGN_CWD")
             for i in range(foreign_count)]))
        original = metadata.capture_metadata
        def guarded(conn, request):
            def authorizer(action, table, column, *_):
                assert not (action == sqlite3.SQLITE_READ and table == "sessions"), "capture read session rows"
                return sqlite3.SQLITE_OK
            conn.set_authorizer(authorizer)
            try:
                return original(conn, request)
            finally:
                conn.set_authorizer(None)
        monkeypatch.setattr(metadata, "capture_metadata", guarded)
        request = CaptureRequest(str(tmp_path), 200_000, lambda: 100_000,
                                 str(db.db_path), db._db_file_identity)
        result = db._create_session_with_metadata(ID, "desktop", metadata_request=request,
                                                 profile_name="default", cwd=str(tmp_path))
        assert result.candidate == (ID, "default", str(tmp_path))
        assert "PRIVATE_FOREIGN" not in repr(result)
    finally:
        db.close()


def test_preparation_uses_only_a_covering_exact_id_seek(tmp_path, monkeypatch):
    import hermes_state_session_metadata as metadata

    db = SessionDB(tmp_path / "state.db")
    original = metadata.prepare_metadata
    reads, queries = set(), []
    def guarded(conn, *args):
        def authorizer(action, table, column, *_):
            if action == sqlite3.SQLITE_READ and table == "sessions":
                assert column == "id", "preparation evaluated persisted scope/content"
                reads.add(column)
            return sqlite3.SQLITE_OK
        conn.set_authorizer(authorizer)
        conn.set_trace_callback(queries.append)
        try:
            return original(conn, *args)
        finally:
            conn.set_authorizer(None)
            conn.set_trace_callback(None)
    monkeypatch.setattr(metadata, "prepare_metadata", guarded)
    try:
        request = CaptureRequest(str(tmp_path), 200_000, lambda: 100_000,
                                 str(db.db_path), db._db_file_identity)
        result = db._create_session_with_metadata(ID, "desktop", metadata_request=request,
                                                 profile_name="default", cwd=str(tmp_path))
        assert result.candidate == (ID, "default", str(tmp_path))
        lookup = [query for query in queries if query.startswith("SELECT 1 FROM main.sessions ")]
        assert len(lookup) == 1 and reads == {"id"}
        plan = db._conn.execute("EXPLAIN QUERY PLAN " + lookup[0]).fetchall()
        assert len(plan) == 1 and "SEARCH" in plan[0][3] and "COVERING INDEX" in plan[0][3]
        assert "SCAN" not in plan[0][3]
    finally:
        db.close()


@pytest.mark.parametrize("id_definition", ["id TEXT", "id TEXT COLLATE NOCASE PRIMARY KEY",
                                           "id TEXT PRIMARY KEY DESC"])
def test_ambiguous_or_nonbinary_identity_is_rejected_before_value_reads(id_definition):
    from hermes_state_session_metadata import prepare_metadata

    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(SCHEMA_SQL.replace("id TEXT PRIMARY KEY,", id_definition + ",", 1))
        if id_definition == "id TEXT":
            conn.executemany("INSERT INTO sessions(id,source,started_at,cwd) VALUES(?,'desktop',0,?)",
                             [(ID, "PRIVATE_FOREIGN_ONE"), (ID, "PRIVATE_FOREIGN_TWO")])
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        def deny_values(action, table, column, *_):
            assert not (action == sqlite3.SQLITE_READ and table == "sessions"), "ambiguous scope was read"
            return sqlite3.SQLITE_OK
        conn.set_authorizer(deny_values)
        request = CaptureRequest("/fixture/workspace", 200_000, lambda: 100_000)
        assert prepare_metadata(conn, request, ID, "desktop", "default", request.workspace, None, None) is None
        assert conn.in_transaction
    finally:
        conn.close()


@pytest.mark.parametrize("table,namespace", [("sessions", "main"), ("sessions", "temp"),
                                             ("system_prompts", "main")])
def test_mutating_trigger_disables_capture_but_preserves_ordinary_write(tmp_path, table, namespace):
    db = SessionDB(tmp_path / "state.db")
    try:
        db._conn.execute(f"CREATE {namespace.upper() if namespace == 'temp' else ''} TRIGGER unsafe_scope "
                         f"AFTER INSERT ON {table} BEGIN "
                         "UPDATE sessions SET cwd='/PRIVATE_FOREIGN_CWD'; END")
        request = CaptureRequest(str(tmp_path), 200_000, lambda: 100_000,
                                 str(db.db_path), db._db_file_identity)
        assert db._create_session_with_metadata(ID, "desktop", metadata_request=request,
                                                profile_name="default", cwd=str(tmp_path)) is None
        assert db._conn.execute("SELECT id FROM sessions WHERE id=?", (ID,)).fetchone()[0] == ID
    finally:
        db.close()


@pytest.mark.parametrize("override", [{"cwd": "/PRIVATE_FOREIGN_CWD"}, {"cwd": None},
                                     {"profile_name": "foreign"}, {"source": "cli"},
                                     {"session_id": "short"}, {"store": "/foreign/state.db"},
                                     {"identity": (1, 2)}])
def test_zero_match_or_scope_mismatch_never_captures_other_rows(tmp_path, monkeypatch, override):
    import hermes_state_session_metadata as metadata

    db = SessionDB(tmp_path / "state.db")
    try:
        db.create_session("20261203_110000_abcdef", "desktop", profile_name="default", cwd=str(tmp_path))
        monkeypatch.setattr(metadata, "capture_metadata", lambda *_: pytest.fail("mismatch reached capture"))
        request = CaptureRequest(str(tmp_path), 200_000, lambda: 100_000,
                                 override.get("store", str(db.db_path)), override.get("identity", db._db_file_identity))
        target = override.get("session_id", ID)
        assert db._create_session_with_metadata(target, override.get("source", "desktop"), metadata_request=request,
                                                profile_name=override.get("profile_name", "default"),
                                                cwd=override.get("cwd", str(tmp_path))) is None
        assert db._conn.execute("SELECT id FROM sessions WHERE id=?", (target,)).fetchone()[0] == target
    finally:
        db.close()


def test_expired_capture_keeps_the_ordinary_committed_row(tmp_path):
    db = SessionDB(tmp_path / "state.db")
    try:
        request = CaptureRequest(str(tmp_path), 100_000, lambda: 100_000,
                                 str(db.db_path), db._db_file_identity)
        assert db._create_session_with_metadata(ID, "desktop", metadata_request=request,
                                                profile_name="default", cwd=str(tmp_path)) is None
        assert not db._conn.in_transaction
        assert db._conn.execute("SELECT id FROM sessions WHERE id=?", (ID,)).fetchone()[0] == ID
    finally:
        db.close()


def test_scope_changing_foreign_key_cannot_supply_a_preflight_token():
    from hermes_state_session_metadata import prepare_metadata

    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(SCHEMA_SQL.replace(
            "cwd TEXT,", "cwd TEXT REFERENCES system_prompts(prompt) ON DELETE SET DEFAULT "
            "DEFAULT '/PRIVATE_FOREIGN_CWD',", 1))
        conn.execute("BEGIN IMMEDIATE")
        request = CaptureRequest("/fixture/workspace", 200_000, lambda: 100_000)
        assert prepare_metadata(conn, request, ID, "desktop", "default", request.workspace, None, None) is None
        assert conn.in_transaction
    finally:
        conn.close()


def test_existing_foreign_row_is_unavailable_without_export_value_reads(tmp_path, monkeypatch):
    import hermes_state_session_metadata as metadata

    db = SessionDB(tmp_path / "state.db")
    try:
        db.create_session(ID, "desktop", profile_name="default", cwd="/PRIVATE_FOREIGN_CWD")
        monkeypatch.setattr(metadata, "capture_metadata", lambda *_: pytest.fail("existing row reached capture"))
        request = CaptureRequest(str(tmp_path), 200_000, lambda: 100_000,
                                 str(db.db_path), db._db_file_identity)
        assert db._create_session_with_metadata(ID, "desktop", metadata_request=request,
                                                profile_name="default", cwd=str(tmp_path)) is None
        assert db._conn.execute("SELECT cwd FROM sessions WHERE id=?", (ID,)).fetchone()[0] == "/PRIVATE_FOREIGN_CWD"
    finally:
        db.close()


@pytest.mark.parametrize("name,kind", [("sessions", "TABLE"), ("SeSsIoNs", "VIEW"),
                                      ("system_prompts", "VIEW"), ("SyStEm_PrOmPtS", "TABLE")])
def test_temp_write_shadows_are_rejected_without_reading_private_values(name, kind):
    from hermes_state_session_metadata import prepare_metadata

    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(SCHEMA_SQL)
        conn.execute("CREATE TEMP TABLE private_shadow_values(cwd,profile_name,source)")
        conn.execute("INSERT INTO private_shadow_values VALUES(?,?,?)",
                     (b"PRIVATE_FOREIGN_CWD", "PRIVATE_FOREIGN_PROFILE", "PRIVATE_FOREIGN_SOURCE"))
        conn.execute(f'CREATE TEMP {kind} "{name}" AS SELECT * FROM private_shadow_values')
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        def deny_values(action, table, column, *_):
            assert not (action == sqlite3.SQLITE_READ and table.lower() in
                        {"sessions", "system_prompts", "private_shadow_values"}), "shadow value read"
            return sqlite3.SQLITE_OK
        conn.set_authorizer(deny_values)
        request = CaptureRequest("/fixture/workspace", 200_000, lambda: 100_000)
        changes = conn.total_changes
        assert prepare_metadata(conn, request, ID, "desktop", "default", request.workspace, None, None) is None
        assert conn.in_transaction and conn.total_changes == changes
    finally:
        conn.close()


@pytest.mark.parametrize("failure", ["write", "commit"])
@pytest.mark.parametrize("armed", [False, True])
def test_temp_write_shadow_preserves_ordinary_rollback(tmp_path, failure, armed):
    db = SessionDB(tmp_path / "state.db")
    connection = db._conn
    injected = sqlite3.OperationalError("synthetic commit rejection")
    class FailedCommit:
        def __getattr__(self, name):
            return getattr(connection, name)
        def commit(self):
            raise injected
    try:
        for table in ("system_prompts", "sessions"):
            sql = connection.execute("SELECT sql FROM main.sqlite_schema WHERE name=?", (table,)).fetchone()[0]
            if failure == "write" and table == "sessions":
                sql = sql.replace("source TEXT NOT NULL,", "source TEXT NOT NULL CHECK(source <> 'desktop'),", 1)
            connection.execute(sql.replace("CREATE TABLE ", "CREATE TEMP TABLE ", 1))
        if failure == "commit":
            db._conn = FailedCommit()
        request = CaptureRequest(str(tmp_path), 200_000, lambda: 100_000,
                                 str(db.db_path), db._db_file_identity)
        with pytest.raises(sqlite3.Error) as caught:
            if armed:
                db._create_session_with_metadata(ID, "desktop", metadata_request=request,
                                                  profile_name="default", cwd=str(tmp_path),
                                                  system_prompt="PRIVATE_ROLLBACK_PROMPT")
            else:
                db.create_session(ID, "desktop", profile_name="default", cwd=str(tmp_path),
                                  system_prompt="PRIVATE_ROLLBACK_PROMPT")
        if failure == "commit":
            assert caught.value is injected
        else:
            assert isinstance(caught.value, sqlite3.IntegrityError)
        assert not connection.in_transaction
        for namespace in ("main", "temp"):
            for table in ("sessions", "system_prompts"):
                assert connection.execute(f"SELECT count(*) FROM {namespace}.{table}").fetchone()[0] == 0
    finally:
        db._conn = connection
        db.close()
