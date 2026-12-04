"""Item 75: opt-in capture rides an existing producer transaction, never a reader open."""

import sqlite3

import pytest

from hermes_state import SessionDB
from hermes_state_common import SCHEMA_SQL


ID = "20261203_120000_abcdef"


def test_existing_upsert_is_preserved_but_cannot_be_captured(tmp_path):
    from hermes_state_session_metadata import CaptureRequest

    workspace = str(tmp_path.resolve())
    db = SessionDB(tmp_path / "state.db")
    try:
        assert db.create_session(ID, "desktop", profile_name="default", cwd=workspace) == ID
        request = CaptureRequest(workspace, 200_000, lambda: 100_000, str(db.db_path), db._db_file_identity)
        result = db._create_session_with_metadata(ID, "desktop", metadata_request=request,
                                                   profile_name="default", cwd="/ignored/incoming")
        assert result is None
        assert not db._conn.in_transaction
        assert db._conn.execute("SELECT cwd FROM sessions WHERE id=?", (ID,)).fetchone()[0] == workspace
    finally:
        db.close()


def capture_fixture(conn, request):
    from hermes_state_session_metadata import prepare_metadata, capture_metadata

    prepared = prepare_metadata(conn, request, ID, "desktop", "default", request.workspace,
                                request.store, request.identity)
    if prepared is None:
        return None
    conn.execute("INSERT INTO main.sessions(id,source,profile_name,cwd,started_at) VALUES(?,'desktop','default',?,0)",
                 (ID, request.workspace))
    return capture_metadata(conn, prepared)


@pytest.mark.parametrize("error", [ValueError, TypeError, RuntimeError])
def test_export_validation_failure_does_not_roll_back_normal_insert(tmp_path, monkeypatch, caplog, error):
    import hermes_state_session_metadata as metadata

    def rejected(*args):
        raise error("PRIVATE_VALIDATION_CANARY")

    monkeypatch.setattr(metadata, "capture_metadata", rejected)
    db = SessionDB(tmp_path / "state.db")
    try:
        request = metadata.CaptureRequest(str(tmp_path.resolve()), 200_000, lambda: 100_000,
                                          str(db.db_path), db._db_file_identity)
        assert db._create_session_with_metadata(ID, "tui", metadata_request=request,
                                                profile_name="default", cwd=str(tmp_path)) is None
        assert not db._conn.in_transaction
        assert db._conn.execute("SELECT id FROM sessions WHERE id=?", (ID,)).fetchone()[0] == ID
        assert "PRIVATE_VALIDATION_CANARY" not in caplog.text
    finally:
        db.close()


def test_normal_insert_failure_keeps_rollback_semantics(tmp_path):
    from hermes_state_session_metadata import CaptureRequest

    db = SessionDB(tmp_path / "state.db")
    try:
        request = CaptureRequest(str(tmp_path.resolve()), 200_000, lambda: 100_000,
                                  str(db.db_path), db._db_file_identity)
        with pytest.raises(sqlite3.IntegrityError):
            db._create_session_with_metadata(ID, None, metadata_request=request, profile_name="default")
        assert db._conn.execute("SELECT id FROM sessions WHERE id=?", (ID,)).fetchone() is None
    finally:
        db.close()


@pytest.mark.parametrize("table", ["sessions", "schema_version", "state_meta"])
def test_view_substitution_is_rejected_before_any_private_value(table):
    from hermes_state_session_metadata import CaptureRequest

    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(SCHEMA_SQL)
        conn.execute("INSERT INTO schema_version VALUES(31)")
        conn.execute("INSERT INTO state_meta VALUES('db_file_generation',?)", ("b" * 32,))
        conn.execute("PRAGMA application_id=12345")
        conn.execute(f"ALTER TABLE {table} RENAME TO private_rows")
        conn.execute(f"CREATE VIEW {table} AS SELECT * FROM private_rows")
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        reads = []
        conn.set_authorizer(lambda *args: (reads.append(args), sqlite3.SQLITE_OK)[1])
        assert capture_fixture(conn, CaptureRequest("/fixture/workspace", 200_000, lambda: 100_000)) is None
        assert not any(action == sqlite3.SQLITE_READ and name == "private_rows"
                       for action, name, *_ in reads)
        assert conn.in_transaction
    finally:
        conn.close()


@pytest.mark.parametrize("mutation", [
    "ALTER TABLE schema_version ADD COLUMN private_field TEXT",
    "DROP TABLE schema_version; CREATE TABLE schema_version(version TEXT); INSERT INTO schema_version VALUES('31')",
    "DELETE FROM schema_version", "INSERT INTO schema_version VALUES(31)",
    "UPDATE schema_version SET version=32", "DELETE FROM state_meta",
    "UPDATE state_meta SET value='PRIVATE_BAD_UUID'",
    "ALTER TABLE state_meta ADD COLUMN private_field TEXT",
    "ALTER TABLE sessions ADD COLUMN unexpected TEXT",
    "ALTER TABLE schema_version RENAME TO private_rows; CREATE TABLE schema_version(private_field TEXT, "
    "version INTEGER GENERATED ALWAYS AS (CASE WHEN private_field='canary' THEN 31 ELSE 32 END)); "
    "INSERT INTO schema_version(private_field) VALUES('canary')",
])
def test_schema_and_cardinality_rejections_leave_producer_transaction_open(mutation):
    from hermes_state_session_metadata import CaptureRequest

    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(SCHEMA_SQL)
        conn.execute("INSERT INTO schema_version VALUES(31)")
        conn.execute("INSERT INTO state_meta VALUES('db_file_generation',?)", ("b" * 32,))
        conn.execute("PRAGMA application_id=12345")
        conn.commit()
        conn.executescript(mutation)
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        assert capture_fixture(conn, CaptureRequest("/fixture/workspace", 200_000, lambda: 100_000)) is None
        assert conn.in_transaction
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("count,matches", [(0, 0), (20, 1), (21, 1), (2, 2)])
def test_only_current_new_row_is_captured_regardless_of_other_workspace_matches(tmp_path, count, matches):
    from hermes_state_session_metadata import CaptureRequest

    db = SessionDB(tmp_path / "state.db")
    try:
        def seed(conn):
            conn.executemany("INSERT INTO sessions(id,source,profile_name,cwd,started_at) VALUES(?,'tui','default',?,0)",
                             [(f"20261203_120000_{i:06x}", "/fixture/workspace" if i < matches else "/fixture/other")
                              for i in range(count)])
        db._execute_write(seed)
        request = CaptureRequest("/fixture/workspace", 200_000, lambda: 100_000,
                                  str(db.db_path), db._db_file_identity)
        result = db._create_session_with_metadata(ID, "desktop", metadata_request=request,
                                                 profile_name="default", cwd="/fixture/workspace")
        assert result.candidate == (ID, "default", "/fixture/workspace")
    finally:
        db.close()


def test_export_capture_reads_only_approved_sql_columns(tmp_path, monkeypatch):
    import hermes_state_session_metadata as metadata

    db = SessionDB(tmp_path / "state.db")
    reads = set()
    capture = metadata.capture_metadata
    allowed = {"sessions": set(),
               "schema_version": {"version"}, "state_meta": {"key", "value"},
               "sqlite_master": {"name", "type", "tbl_name"},
               "pragma_table_list": {"schema", "name", "type", "ncol", "wr", "strict"},
               "pragma_foreign_key_list": {"table", "from", "to", "on_update", "on_delete", "match"},
               "pragma_table_xinfo": {"cid", "name", "type", "notnull", "pk", "hidden"}}
    def observed(conn, request):
        def authorizer(action, first, second, database, trigger):
            if action == sqlite3.SQLITE_READ:
                assert database == "main" and second in allowed.get(first, set()), "private value read"
                reads.add((first, second))
            return sqlite3.SQLITE_OK
        conn.set_authorizer(authorizer)
        try:
            return capture(conn, request)
        finally:
            conn.set_authorizer(None)
    monkeypatch.setattr(metadata, "capture_metadata", observed)
    try:
        request = metadata.CaptureRequest(str(tmp_path), 200_000, lambda: 100_000,
                                          str(db.db_path), db._db_file_identity)
        captured = db._create_session_with_metadata(ID, "desktop", metadata_request=request,
                                                    cwd=str(tmp_path), profile_name="default",
                                                    model="PRIVATE_MODEL", origin_json="PRIVATE_ORIGIN",
                                                    system_prompt="PRIVATE_PROMPT")
        assert captured is not None
        assert not any(table == "sessions" for table, _ in reads)
    finally:
        db.close()


def test_commit_failure_discards_capture_and_rolls_back(tmp_path):
    from hermes_state_session_metadata import CaptureRequest

    db = SessionDB(tmp_path / "state.db")
    connection = db._conn
    rollbacks = []
    class FailedCommit:
        def __getattr__(self, name):
            return getattr(connection, name)
        def commit(self):
            raise sqlite3.OperationalError("synthetic commit rejection")
        def rollback(self):
            rollbacks.append(True)
            connection.rollback()
    try:
        db._conn = FailedCommit()
        request = CaptureRequest(str(tmp_path), 200_000, lambda: 100_000,
                                  str(db.db_path), db._db_file_identity)
        with pytest.raises(sqlite3.OperationalError):
            db._create_session_with_metadata(ID, "desktop", metadata_request=request,
                                              cwd=str(tmp_path), profile_name="default")
        assert rollbacks == [True]
        assert connection.execute("SELECT id FROM sessions WHERE id=?", (ID,)).fetchone() is None
    finally:
        db._conn = connection
        db.close()


def test_inherited_scope_is_persisted_but_not_exported_without_explicit_scope(tmp_path):
    from hermes_state_session_metadata import CaptureRequest

    db = SessionDB(tmp_path / "state.db")
    try:
        parent = "20261203_110000_abcdef"
        db.create_session(parent, "cli", cwd=str(tmp_path), profile_name="default")
        request = CaptureRequest(str(tmp_path), 200_000, lambda: 100_000,
                                  str(db.db_path), db._db_file_identity)
        result = db._create_session_with_metadata(ID, "desktop", metadata_request=request,
                                                  parent_session_id=parent, profile_name="default")
        assert result is None
        assert db._conn.execute("SELECT cwd FROM sessions WHERE id=?", (ID,)).fetchone()[0] == str(tmp_path)
    finally:
        db.close()


def test_store_generation_key_requires_exact_binary_identity():
    from hermes_state_session_metadata import CaptureRequest

    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(SCHEMA_SQL.replace("key TEXT PRIMARY KEY,", "key TEXT COLLATE NOCASE PRIMARY KEY,"))
        conn.execute("INSERT INTO schema_version VALUES(31)")
        conn.execute("INSERT INTO state_meta VALUES('DB_FILE_GENERATION',?)", ("c" * 32,))
        conn.execute("PRAGMA application_id=12345")
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        assert capture_fixture(conn, CaptureRequest("/fixture/workspace", 200_000, lambda: 100_000)) is None
    finally:
        conn.close()


@pytest.mark.parametrize("namespace", ["temp", "other"])
def test_temp_write_shadow_disables_capture_and_attached_shadows_cannot_supply_metadata(namespace):
    from hermes_state_session_metadata import CaptureRequest

    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(SCHEMA_SQL)
        conn.execute("INSERT INTO main.schema_version VALUES(31)")
        conn.execute("INSERT INTO main.state_meta VALUES('db_file_generation',?)", ("d" * 32,))
        conn.execute("PRAGMA main.application_id=12345")
        conn.execute("ATTACH DATABASE ':memory:' AS other")
        conn.execute(f"CREATE TABLE {namespace}.sessions(private_field TEXT)")
        conn.execute(f"INSERT INTO {namespace}.sessions VALUES('PRIVATE_SHADOW_CANARY')")
        conn.execute(f"CREATE TABLE {namespace}.schema_version(private_field TEXT)")
        conn.execute(f"CREATE TABLE {namespace}.state_meta(private_field TEXT)")
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        result = capture_fixture(conn, CaptureRequest("/fixture/workspace", 200_000, lambda: 100_000))
        if namespace == "temp":
            assert result is None
        else:
            assert result.candidate == (ID, "default", "/fixture/workspace") and result.store_id == "d" * 32
    finally:
        conn.close()


@pytest.mark.parametrize("field,value", [("profile_name", None), ("profile_name", "borrowed"),
                                       ("cwd", None), ("cwd", "/fixture/../workspace"),
                                       ("id", "draft-id")])
def test_invalid_foreign_row_cannot_affect_current_new_row_capture(tmp_path, field, value):
    from hermes_state_session_metadata import CaptureRequest

    db = SessionDB(tmp_path / "state.db")
    try:
        db.create_session(ID, "desktop", cwd="/fixture/foreign", profile_name="default")
        db._execute_write(lambda conn: conn.execute(f"UPDATE main.sessions SET {field}=?", (value,)))
        request = CaptureRequest("/fixture/workspace", 200_000, lambda: 100_000,
                                  str(db.db_path), db._db_file_identity)
        target = "20261203_130000_abcdef"
        captured = db._create_session_with_metadata(target, "desktop", metadata_request=request,
                                                   profile_name="default", cwd="/fixture/workspace")
        assert captured.candidate == (target, "default", "/fixture/workspace")
    finally:
        db.close()


@pytest.mark.parametrize("code,message", [(sqlite3.SQLITE_IOERR, "disk I/O error"),
                                         (sqlite3.SQLITE_FULL, "database or disk is full")])
def test_native_storage_error_is_not_reclassified_as_export_unavailable(tmp_path, monkeypatch, code, message):
    import hermes_state_session_metadata as metadata

    db = SessionDB(tmp_path / "state.db")
    injected = sqlite3.OperationalError(message)
    injected.sqlite_errorcode = code
    def failed(conn, request):
        raise injected
    monkeypatch.setattr(metadata, "capture_metadata", failed)
    try:
        request = metadata.CaptureRequest(str(tmp_path.resolve()), 200_000, lambda: 100_000,
                                          str(db.db_path), db._db_file_identity)
        with pytest.raises(sqlite3.Error) as caught:
            db._create_session_with_metadata(ID, "desktop", metadata_request=request,
                                              profile_name="default", cwd=str(tmp_path.resolve()))
        assert caught.value is injected
        assert not db._conn.in_transaction
        assert db._conn.execute("SELECT id FROM main.sessions WHERE id=?", (ID,)).fetchone() is None
    finally:
        db.close()


@pytest.mark.parametrize("error", [KeyError, AttributeError])
def test_export_shape_error_does_not_rollback_ordinary_row(tmp_path, monkeypatch, error, caplog):
    import hermes_state_session_metadata as metadata

    db = SessionDB(tmp_path / "state.db")
    def failed(conn, request):
        raise error("SYNTHETIC_EXPORT_SHAPE_ERROR")
    monkeypatch.setattr(metadata, "capture_metadata", failed)
    try:
        request = metadata.CaptureRequest(str(tmp_path.resolve()), 200_000, lambda: 100_000,
                                          str(db.db_path), db._db_file_identity)
        assert db._create_session_with_metadata(ID, "desktop", metadata_request=request,
                                                profile_name="default", cwd=str(tmp_path.resolve())) is None
        assert not db._conn.in_transaction
        assert db._conn.execute("SELECT id FROM main.sessions WHERE id=?", (ID,)).fetchone()[0] == ID
        assert "SYNTHETIC_EXPORT_SHAPE_ERROR" not in caplog.text
    finally:
        db.close()


@pytest.mark.parametrize("error", [sqlite3.OperationalError, OSError, KeyboardInterrupt])
def test_capture_engine_os_and_cancellation_errors_keep_native_transaction_path(tmp_path, monkeypatch, error):
    import hermes_state_session_metadata as metadata

    db = SessionDB(tmp_path / "state.db")
    injected = error("SYNTHETIC_NATIVE_FAILURE")
    def failed(conn, request):
        raise injected
    monkeypatch.setattr(metadata, "capture_metadata", failed)
    try:
        request = metadata.CaptureRequest(str(tmp_path.resolve()), 200_000, lambda: 100_000,
                                          str(db.db_path), db._db_file_identity)
        with pytest.raises(error) as caught:
            db._create_session_with_metadata(ID, "desktop", metadata_request=request,
                                              profile_name="default", cwd=str(tmp_path.resolve()))
        assert caught.value is injected
        assert not db._conn.in_transaction
        assert db._conn.execute("SELECT id FROM main.sessions WHERE id=?", (ID,)).fetchone() is None
    finally:
        db.close()
