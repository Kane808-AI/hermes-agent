"""Producer-owned publication and receipt use only disposable synthetic homes."""

import json
import hashlib
from dataclasses import replace
from contextlib import contextmanager
import os
from pathlib import Path
import stat
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from hermes_state import SessionDB


ID = "20261203_120000_abcdef"
REQUEST = "a" * 32


def fixture_context(tmp_path, monkeypatch):
    home = tmp_path.resolve() / "user" / ".hermes"
    home.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: home.parent)
    monkeypatch.setenv("HERMES_HOME", str(home))
    workspace = home.parent / "agent-os-ide"
    workspace.mkdir()
    db = SessionDB(home / "state.db")
    info = Path(db.db_path).stat()
    raw = {"request_id": REQUEST, "generation": 1, "store": str(db.db_path), "workspace": str(workspace),
           "device": info.st_dev, "inode": info.st_ino, "build": "fixture-reviewed-build",
           "owner": "fixture-owner", "project": "agent-os-ide", "entity": "hermes-infrastructure",
           "created_at": 100_000, "deadline": 220_000}
    root = home / "desktop" / "metadata-artifacts" / "agent-os-ide-item75"
    root.mkdir(parents=True, mode=0o700)
    root.chmod(0o700)
    folder = root / REQUEST
    folder.mkdir(mode=0o700)
    grant = folder / "grant.json"
    grant.write_text(json.dumps(raw))
    grant.chmod(0o600)
    return db, raw, folder


@pytest.mark.platforms("macos")
def test_post_commit_receipt_unlocks_exact_artifact_only(tmp_path, monkeypatch):
    from tui_gateway.session_metadata_artifact import claim
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, folder = fixture_context(tmp_path, monkeypatch)
    try:
        receiver = ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)
        with claim(receiver) as attempt:
            captured = db._create_session_with_metadata(ID, "desktop", metadata_request=attempt.capture_request(),
                                                        profile_name="default", cwd=raw["workspace"])
            receipt = attempt.publish(captured)
        assert receipt is not None
        result = receiver.receive(receipt)
        assert result["status"] == "selected"
        assert set(result["candidate"]) == {"session_id", "profile", "cwd", "store"}
        assert result["candidate"]["session_id"] == ID
        assert result["candidate"]["store"]["path"] == raw["store"]
        assert receiver.receive(receipt) == {"status": "unavailable", "candidate": None}
        assert (folder / "result.json").stat().st_mode & 0o777 == 0o600
    finally:
        db.close()


@pytest.mark.platforms("macos")
@pytest.mark.parametrize("existing_temp", [False, True])
def test_temp_session_write_cannot_acknowledge_a_row_absent_from_durable_store(tmp_path, monkeypatch, existing_temp):
    import sqlite3
    from tui_gateway.session_metadata_artifact import claim, producer_row_writer
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, folder = fixture_context(tmp_path, monkeypatch)
    try:
        for table in ("system_prompts", "sessions"):
            sql = db._conn.execute("SELECT sql FROM main.sqlite_schema WHERE name=?", (table,)).fetchone()[0]
            db._conn.execute(sql.replace("CREATE TABLE ", "CREATE TEMP TABLE ", 1))
        if existing_temp:
            db._conn.execute("INSERT INTO temp.sessions(id,source,profile_name,cwd,started_at) "
                             "VALUES(?,'desktop','foreign','/PRIVATE_FOREIGN_CWD',0)", (ID,))
            db._conn.commit()
        receiver = ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)
        with claim(receiver) as attempt:
            assert attempt is not None
            assert producer_row_writer(db, attempt)(ID, "desktop", profile_name="default", cwd=raw["workspace"]) == ID
            receipt = attempt.receipt
        assert not db._conn.in_transaction
        assert db._conn.execute("SELECT count(*) FROM main.sessions WHERE id=?", (ID,)).fetchone()[0] == 0
        temporary = db._conn.execute("SELECT cwd,profile_name FROM temp.sessions WHERE id=?", (ID,)).fetchone()
        expected = ("/PRIVATE_FOREIGN_CWD", "foreign") if existing_temp else (raw["workspace"], "default")
        assert tuple(temporary) == expected
        db.close()
        with sqlite3.connect(raw["store"]) as reopened:
            assert reopened.execute("SELECT count(*) FROM main.sessions WHERE id=?", (ID,)).fetchone()[0] == 0
        assert receipt is None
        assert receiver.receive(receipt) == {"status": "unavailable", "candidate": None}
        assert not (folder / "result.json").exists()
    finally:
        db.close()


@pytest.mark.platforms("macos")
@pytest.mark.parametrize("constraint", ["source_unique", "omitted_not_null"])
def test_ignored_insert_cannot_acknowledge_a_row_absent_from_durable_store(tmp_path, monkeypatch, constraint):
    import sqlite3
    from tui_gateway.session_metadata_artifact import claim, producer_row_writer
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, folder = fixture_context(tmp_path, monkeypatch)
    try:
        sql = db._conn.execute("SELECT sql FROM main.sqlite_schema WHERE name='sessions'").fetchone()[0]
        if constraint == "source_unique":
            sql = sql.replace("source TEXT NOT NULL,", "source TEXT NOT NULL UNIQUE ON CONFLICT IGNORE,", 1)
        else:
            sql = sql.replace("git_metadata_generation INTEGER NOT NULL DEFAULT 0,",
                              "git_metadata_generation INTEGER NOT NULL ON CONFLICT IGNORE DEFAULT NULL,", 1)
        db._conn.execute("DROP TABLE main.sessions")
        db._conn.execute(sql)
        if constraint == "source_unique":
            db._conn.execute("INSERT INTO main.sessions(id,source,profile_name,cwd,started_at) "
                             "VALUES('20261203_110000_abcdef','desktop','PRIVATE_FOREIGN_PROFILE',?,0)",
                             (b"PRIVATE_FOREIGN_CWD",))
        receiver = ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)
        with claim(receiver) as attempt:
            assert producer_row_writer(db, attempt)(ID, "desktop", profile_name="default", cwd=raw["workspace"]) == ID
            receipt = attempt.receipt
        assert not db._conn.in_transaction
        assert db._conn.execute("SELECT count(*) FROM main.sessions WHERE id=?", (ID,)).fetchone()[0] == 0
        ordinary_id = "20261203_130000_abcdef"
        assert db.create_session(ordinary_id, "desktop", profile_name="default", cwd=raw["workspace"]) == ordinary_id
        assert db._conn.execute("SELECT count(*) FROM main.sessions WHERE id=?", (ordinary_id,)).fetchone()[0] == 0
        db.close()
        with sqlite3.connect(raw["store"]) as reopened:
            assert reopened.execute("SELECT count(*) FROM main.sessions WHERE id=?", (ID,)).fetchone()[0] == 0
        assert receipt is None
        assert receiver.receive(receipt) == {"status": "unavailable", "candidate": None}
        assert not (folder / "result.json").exists()
    finally:
        db.close()


@pytest.mark.platforms("macos")
def test_directory_fsync_failure_has_no_receipt_despite_visible_result(tmp_path, monkeypatch):
    from tui_gateway.session_metadata_artifact import claim
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, folder = fixture_context(tmp_path, monkeypatch)
    original = os.fsync
    try:
        receiver = ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)
        with claim(receiver) as attempt:
            captured = db._create_session_with_metadata(ID, "tui", metadata_request=attempt.capture_request(),
                                                        profile_name="default", cwd=raw["workspace"])
            def failed_directory(fd):
                import stat
                if stat.S_ISDIR(os.fstat(fd).st_mode):
                    raise OSError("PRIVATE_FSYNC_CANARY")
                return original(fd)
            monkeypatch.setattr(os, "fsync", failed_directory)
            receipt = attempt.publish(captured)
        assert receipt is None
        assert (folder / "result.json").exists()
        monkeypatch.setattr(os, "open", lambda *a, **kw: pytest.fail("receiver opened before receipt"))
        assert receiver.receive(receipt) == {"status": "unavailable", "candidate": None}
    finally:
        db.close()


@pytest.mark.platforms("macos")
def test_claim_cannot_capture_from_a_different_producer_store(tmp_path, monkeypatch):
    from tui_gateway.session_metadata_artifact import claim
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, _ = fixture_context(tmp_path, monkeypatch)
    other = SessionDB(Path(raw["store"]).with_name("foreign.db"))
    try:
        receiver = ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)
        with claim(receiver) as attempt:
            captured = other._create_session_with_metadata(ID, "tui", metadata_request=attempt.capture_request(),
                                                            profile_name="default", cwd=raw["workspace"])
            assert captured is None
            assert other._conn.execute("SELECT id FROM sessions WHERE id=?", (ID,)).fetchone()[0] == ID
    finally:
        other.close()
        db.close()


@pytest.mark.platforms("macos")
def test_claim_capture_request_is_one_use(tmp_path, monkeypatch):
    from tui_gateway.session_metadata_artifact import claim
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, _ = fixture_context(tmp_path, monkeypatch)
    try:
        receiver = ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)
        with claim(receiver) as attempt:
            assert attempt.capture_request() is not None
            assert attempt.capture_request() is None
        assert attempt.capture_request() is None
    finally:
        db.close()


@pytest.mark.platforms("macos")
def test_no_receiver_open_between_rename_and_directory_fsync(tmp_path, monkeypatch):
    from tui_gateway.session_metadata_artifact import claim
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, folder = fixture_context(tmp_path, monkeypatch)
    fsync = os.fsync
    phases = []
    try:
        receiver = ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)
        with claim(receiver) as attempt:
            captured = db._create_session_with_metadata(ID, "desktop", metadata_request=attempt.capture_request(),
                                                        profile_name="default", cwd=raw["workspace"])
            def observed(fd):
                kind = "directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file"
                phases.append(kind)
                assert attempt.receipt is None
                if kind == "directory":
                    assert (folder / "result.json").exists()
                with monkeypatch.context() as patch:
                    patch.setattr(os, "open", lambda *a, **kw: pytest.fail("premature receiver open"))
                    assert receiver.receive(None)["status"] == "unavailable"
                return fsync(fd)
            monkeypatch.setattr(os, "fsync", observed)
            receipt = attempt.publish(captured)
        assert phases == ["file", "directory"]
        assert receipt is not None and receiver.receive(receipt)["status"] == "selected"
    finally:
        db.close()


@pytest.mark.platforms("macos")
@pytest.mark.parametrize("fault", ["file_fsync", "rename", "source_replaced", "claim_replaced", "folder_replaced"])
def test_failed_publication_never_issues_a_receipt(tmp_path, monkeypatch, fault, caplog):
    from tui_gateway.session_metadata_artifact import claim
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, folder = fixture_context(tmp_path, monkeypatch)
    try:
        receiver = ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)
        with claim(receiver) as attempt:
            captured = db._create_session_with_metadata(ID, "desktop", metadata_request=attempt.capture_request(),
                                                        profile_name="default", cwd=raw["workspace"])
            def failed(*args, **kwargs):
                raise OSError("PRIVATE_PUBLICATION_CANARY")
            def source_replaced():
                Path(raw["store"]).rename(Path(raw["store"]).with_name("old.db"))
                Path(raw["store"]).touch()
            def claim_replaced():
                (folder / "claimed.json").unlink()
                (folder / "claimed.json").write_text("PRIVATE_PUBLICATION_CANARY")
            def folder_replaced():
                folder.rename(folder.with_name("old-request"))
                folder.mkdir(mode=0o700)
            faults = {"file_fsync": lambda: monkeypatch.setattr(os, "fsync", failed),
                      "rename": lambda: monkeypatch.setattr(os, "rename", failed),
                      "source_replaced": source_replaced, "claim_replaced": claim_replaced,
                      "folder_replaced": folder_replaced}
            faults[fault]()
            assert attempt.publish(captured) is None
            assert attempt.receipt is None
        assert receiver.receive(None)["status"] == "unavailable"
        assert "PRIVATE_PUBLICATION_CANARY" not in caplog.text
    finally:
        db.close()


@pytest.mark.platforms("macos")
@pytest.mark.parametrize("fault", ["missing", "unknown_field", "scope", "mode", "symlink", "hardlink", "fifo",
                                  "directory", "oversize", "duplicate_key"])
def test_bad_grant_is_never_claimed(tmp_path, monkeypatch, fault):
    from tui_gateway.session_metadata_artifact import claim
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, folder = fixture_context(tmp_path, monkeypatch)
    grant = folder / "grant.json"
    try:
        def symlink():
            grant.rename(folder / "other.json")
            grant.symlink_to("other.json")
        def fifo():
            grant.unlink()
            os.mkfifo(grant, 0o600)
        def as_directory():
            grant.unlink()
            grant.mkdir(mode=0o700)
        faults = {"missing": grant.unlink,
                  "unknown_field": lambda: grant.write_text(json.dumps({**raw, "prompt": "PRIVATE_CANARY"})),
                  "scope": lambda: grant.write_text(json.dumps({**raw, "workspace": "/foreign/workspace"})),
                  "mode": lambda: grant.chmod(0o644), "symlink": symlink,
                  "hardlink": lambda: os.link(grant, folder / "other.json"), "fifo": fifo,
                  "directory": as_directory, "oversize": lambda: grant.write_bytes(b" " * 4097),
                  "duplicate_key": lambda: grant.write_text(json.dumps(raw)[:-1] + ',"generation":1}')}
        faults[fault]()
        receiver = ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)
        if fault == "fifo":
            code = """
import json,sys
from tui_gateway.session_metadata_artifact import claim
from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver
r=ArtifactReceiver(json.load(sys.stdin),clock=lambda:100000,monotonic=lambda:10)
with claim(r) as attempt: assert attempt is None
print('unavailable')
"""
            run = subprocess.run([sys.executable, "-E", "-S", "-B", "-c", code], input=json.dumps(raw),
                                 text=True, capture_output=True, timeout=3,
                                 env={"HOME": str(Path(raw["store"]).parent.parent), "PATH": "/usr/bin:/bin"})
            assert run.returncode == 0 and run.stdout == "unavailable\n" and run.stderr == ""
            return
        with claim(receiver) as attempt:
            assert attempt is None
        assert not (folder / "result.json").exists()
    finally:
        db.close()


@pytest.mark.platforms("macos")
@pytest.mark.parametrize("fault", ["expired", "wall_rollback", "mono_rollback", "replacement", "tamper", "no_receipt"])
def test_receiver_fails_closed_on_stale_replaced_or_untrusted_artifact(tmp_path, monkeypatch, fault):
    from tui_gateway.session_metadata_artifact import claim
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, folder = fixture_context(tmp_path, monkeypatch)
    clock = {"wall": 100_000, "mono": 10}
    try:
        receiver = ArtifactReceiver(raw, clock=lambda: clock["wall"], monotonic=lambda: clock["mono"])
        with claim(receiver) as attempt:
            captured = db._create_session_with_metadata(ID, "desktop", metadata_request=attempt.capture_request(),
                                                        profile_name="default", cwd=raw["workspace"])
            receipt = attempt.publish(captured)
        assert receipt is not None
        faults = {
            "expired": lambda: clock.update(wall=130_000, mono=30_010),
            "wall_rollback": lambda: clock.update(wall=99_999),
            "mono_rollback": lambda: clock.update(mono=9),
            "replacement": lambda: receiver.replace({**raw, "request_id": "b" * 32, "generation": 2}),
            "tamper": lambda: (folder / "result.json").write_text("PRIVATE_CANARY"),
            "no_receipt": lambda: None,
        }
        faults[fault]()
        assert receiver.receive(None if fault == "no_receipt" else receipt) == {
            "status": "unavailable", "candidate": None}
    finally:
        db.close()


@pytest.mark.platforms("macos")
def test_capture_ack_from_another_grant_cannot_be_published(tmp_path, monkeypatch):
    from tui_gateway.session_metadata_artifact import claim
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, folder = fixture_context(tmp_path, monkeypatch)
    try:
        old = ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)
        with claim(old) as first:
            captured = db._create_session_with_metadata(ID, "desktop", metadata_request=first.capture_request(),
                                                        profile_name="default", cwd=raw["workspace"])
        replacement = {**raw, "request_id": "b" * 32, "generation": 2}
        new_folder = folder.with_name(replacement["request_id"])
        new_folder.mkdir(mode=0o700)
        grant = new_folder / "grant.json"
        grant.write_text(json.dumps(replacement))
        grant.chmod(0o600)
        current = ArtifactReceiver(replacement, clock=lambda: 100_000, monotonic=lambda: 10)
        with claim(current) as second:
            second.capture_request()
            assert second.publish(captured) is None
        assert not (new_folder / "result.json").exists()
    finally:
        db.close()


@pytest.mark.platforms("macos")
def test_opt_in_gateway_boundary_preserves_result_and_hands_off_receipt(tmp_path, monkeypatch):
    from tui_gateway import server
    from tui_gateway.session_metadata_artifact import claim
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, _ = fixture_context(tmp_path, monkeypatch)
    @contextmanager
    def owner(*args):
        yield db
    monkeypatch.setattr(server, "_workdir_owner_db", owner)
    monkeypatch.setattr(server, "_workdir_row_model_config", lambda session: ("fixture-model", {}))
    monkeypatch.setattr(server, "_session_auth_user_id", lambda session: None)
    monkeypatch.setattr(server, "profile_name_for_home", lambda home: "default")
    probes = []
    monkeypatch.setattr(server, "_schedule_row_git_meta", lambda *args: probes.append(True))
    try:
        receiver = ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)
        session = {"session_key": ID, "source": "desktop", "profile_home": str(Path(raw["store"]).parent),
                   "cwd": raw["workspace"], "explicit_cwd": True}
        with claim(receiver) as attempt:
            assert server._ensure_session_db_row(session, metadata_attempt=attempt) is True
            receipt = attempt.receipt
        assert probes == [True]  # Exactly the pre-existing ordinary enrichment call.
        assert receipt is not None
        assert receiver.receive(receipt)["status"] == "selected"
    finally:
        db.close()


@pytest.mark.platforms("macos")
def test_receiver_positive_path_never_opens_source_or_calls_sqlite(tmp_path, monkeypatch):
    import sqlite3
    from tui_gateway.session_metadata_artifact import claim
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, _ = fixture_context(tmp_path, monkeypatch)
    original_open = os.open
    try:
        receiver = ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)
        with claim(receiver) as attempt:
            captured = db._create_session_with_metadata(ID, "desktop", metadata_request=attempt.capture_request(),
                                                        profile_name="default", cwd=raw["workspace"])
            receipt = attempt.publish(captured)
        assert receipt is not None
        def only_artifact(name, flags, *args, **kwargs):
            if not flags & os.O_DIRECTORY:
                assert name == "result.json", "receiver opened a source or private file"
            return original_open(name, flags, *args, **kwargs)
        monkeypatch.setattr(os, "open", only_artifact)
        monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: pytest.fail("receiver opened SQLite"))
        assert receiver.receive(receipt)["status"] == "selected"
    finally:
        db.close()


def test_receiver_import_and_missing_receipt_have_no_runtime_or_external_io(tmp_path):
    code = """
import importlib.abc, sys
class Guard(importlib.abc.MetaPathFinder):
 def find_spec(self, fullname, path=None, target=None):
  if fullname.split('.')[0] in {'sqlite3','hermes_state','gateway','agent','tools','hermes_cli'}:
   raise AssertionError('forbidden runtime dependency')
sys.meta_path.insert(0, Guard())
def audit(event,args):
 if event.startswith(('socket.','subprocess.','os.exec','os.spawn','os.posix_spawn')) or event in {'os.system','os.kill'}:
  raise AssertionError('forbidden external I/O')
sys.addaudithook(audit)
from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver
raw={'request_id':'a'*32,'generation':1,'store':'/fixture/state.db','workspace':'/fixture/workspace',
 'device':1,'inode':2,'build':'fixture','owner':'fixture','project':'fixture','entity':'hermes',
 'created_at':1,'deadline':120001}
r=ArtifactReceiver(raw,clock=lambda:1,monotonic=lambda:1)
assert r.receive(None)=={'status':'unavailable','candidate':None}
print('unavailable')
"""
    run = subprocess.run([sys.executable, "-E", "-S", "-B", "-c", code], text=True,
                         capture_output=True, timeout=5, env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"})
    assert run.returncode == 0 and run.stdout == "unavailable\n" and run.stderr == ""


def test_hostile_host_context_does_not_invoke_getters():
    from hermes_platform.private_artifacts import ArtifactUnavailable
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    class Hostile(dict):
        def __iter__(self):
            pytest.fail("hostile mapping was iterated")
    with pytest.raises(ArtifactUnavailable):
        ArtifactReceiver(Hostile(), clock=lambda: 1, monotonic=lambda: 1)


@pytest.mark.platforms("macos")
def test_expiry_during_durability_sync_prevents_receipt(tmp_path, monkeypatch):
    from tui_gateway.session_metadata_artifact import claim
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, _ = fixture_context(tmp_path, monkeypatch)
    clock = {"wall": 100_000}
    fsync = os.fsync
    try:
        receiver = ArtifactReceiver(raw, clock=lambda: clock["wall"], monotonic=lambda: 10)
        with claim(receiver) as attempt:
            captured = db._create_session_with_metadata(ID, "desktop", metadata_request=attempt.capture_request(),
                                                        profile_name="default", cwd=raw["workspace"])
            def expired_sync(fd):
                fsync(fd)
                if stat.S_ISDIR(os.fstat(fd).st_mode):
                    clock["wall"] = 130_000
            monkeypatch.setattr(os, "fsync", expired_sync)
            assert attempt.publish(captured) is None
    finally:
        db.close()


@pytest.mark.platforms("macos")
def test_cached_candidate_rechecks_expiry_and_copies_metadata(tmp_path, monkeypatch):
    from tui_gateway.session_metadata_artifact import claim
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, _ = fixture_context(tmp_path, monkeypatch)
    clock = {"wall": 100_000, "mono": 10}
    try:
        receiver = ArtifactReceiver(raw, clock=lambda: clock["wall"], monotonic=lambda: clock["mono"])
        with claim(receiver) as attempt:
            captured = db._create_session_with_metadata(ID, "desktop", metadata_request=attempt.capture_request(),
                                                        profile_name="default", cwd=raw["workspace"])
            receipt = attempt.publish(captured)
        output = receiver.receive(receipt)
        output["candidate"]["session_id"] = "borrowed"
        output["candidate"]["store"]["path"] = "/foreign"
        assert receiver.current_result()["candidate"]["session_id"] == ID
        assert receiver.current_result()["candidate"]["store"]["path"] == raw["store"]
        clock.update(mono=30_010)  # Frozen wall clock must not extend validity.
        assert receiver.current_result() == {"status": "unavailable", "candidate": None}
    finally:
        db.close()


@pytest.mark.platforms("macos")
def test_two_publishers_cannot_claim_one_grant(tmp_path, monkeypatch):
    from tui_gateway.session_metadata_artifact import claim
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, _ = fixture_context(tmp_path, monkeypatch)
    barrier = threading.Barrier(2)
    try:
        def contender():
            receiver = ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)
            with claim(receiver) as attempt:
                won = attempt is not None
                barrier.wait(timeout=5)
                return won
        with ThreadPoolExecutor(max_workers=2) as workers:
            first, second = workers.submit(contender), workers.submit(contender)
            assert sorted([first.result(timeout=10), second.result(timeout=10)]) == [False, True]
    finally:
        db.close()


@pytest.mark.platforms("macos")
@pytest.mark.parametrize("fault", ["store_alias", "store_hardlink", "workspace_alias", "root_symlink", "root_mode"])
def test_source_and_artifact_namespaces_are_exact(tmp_path, monkeypatch, fault):
    from tui_gateway.session_metadata_artifact import claim
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, folder = fixture_context(tmp_path, monkeypatch)
    db.close()
    store = Path(raw["store"])
    def store_alias():
        store.rename(store.with_name("STATE.DB"))
    def workspace_alias():
        raw["workspace"] = str(Path(raw["workspace"]).with_name("AGENT-OS-IDE"))
        (folder / "grant.json").write_text(json.dumps(raw))
    def root_symlink():
        root = folder.parent
        root.rename(root.with_name("other-root"))
        root.symlink_to("other-root")
    faults = {"store_alias": store_alias,
              "store_hardlink": lambda: os.link(store, store.with_name("other.db")),
              "workspace_alias": workspace_alias, "root_symlink": root_symlink,
              "root_mode": lambda: folder.parent.chmod(0o755)}
    faults[fault]()
    receiver = ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)
    with claim(receiver) as attempt:
        assert attempt is None


def test_nonempty_or_unreadable_acl_is_rejected():
    import ctypes
    from types import SimpleNamespace
    from unittest.mock import Mock
    from hermes_platform.private_artifacts import ArtifactUnavailable, _no_acl

    lib = SimpleNamespace(acl_get_fd_np=Mock(return_value=1), acl_valid=Mock(return_value=0),
                          acl_get_entry=Mock(return_value=0), acl_free=Mock())
    with pytest.raises(ArtifactUnavailable):
        _no_acl(lib, 10, descriptor=True)
    lib.acl_free.assert_called_once_with(1)
    def inaccessible(*args):
        import errno
        ctypes.set_errno(errno.EACCES)
    lib.acl_get_fd_np = inaccessible
    with pytest.raises(ArtifactUnavailable):
        _no_acl(lib, 10, descriptor=True)


@pytest.mark.platforms("macos")
@pytest.mark.parametrize("field,value", [
    (("prompt",), "PRIVATE_PACKET_CANARY"), (("candidate", "model"), "PRIVATE_PACKET_CANARY"),
    (("candidate", "session_id"), "short"), (("candidate", "profile"), "borrowed"),
    (("candidate", "store", "path"), "/foreign/state.db"),
    (("candidate", "store", "application_id"), True), (("generation",), True),
    (("captured_at",), 100_001), (("expires_at",), 130_001),
])
def test_packet_allowlist_rejects_even_when_fixture_receipt_hash_matches(tmp_path, monkeypatch, field, value, caplog):
    from tui_gateway.session_metadata_artifact import claim
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, folder = fixture_context(tmp_path, monkeypatch)
    try:
        receiver = ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)
        with claim(receiver) as attempt:
            captured = db._create_session_with_metadata(ID, "desktop", metadata_request=attempt.capture_request(),
                                                        profile_name="default", cwd=raw["workspace"])
            receipt = attempt.publish(captured)
        packet = json.loads((folder / "result.json").read_bytes())
        target = packet
        for key in field[:-1]:
            target = target[key]
        target[field[-1]] = value
        data = json.dumps(packet, separators=(",", ":")).encode()
        (folder / "result.json").write_bytes(data)
        # Trusted fixture fault injection, not an ingress API: simulate a publisher bug past hash binding.
        injected = replace(receipt, length=len(data), sha256=hashlib.sha256(data).hexdigest())
        assert receiver.receive(injected) == {"status": "unavailable", "candidate": None}
        assert "PRIVATE_PACKET_CANARY" not in caplog.text
    finally:
        db.close()


@pytest.mark.platforms("macos")
def test_artifact_fifo_refuses_without_waiting_for_a_writer(tmp_path):
    folder = tmp_path.resolve() / "private"
    folder.mkdir(mode=0o700)
    os.mkfifo(folder / "result.json", 0o600)
    code = """
import sys
from pathlib import Path
from hermes_platform.private_artifacts import ArtifactUnavailable,directory,read_file
p=Path(sys.argv[1])
with directory(p,private=True) as fd:
 try: read_file(fd,'result.json',p/'result.json')
 except ArtifactUnavailable: print('unavailable')
 else: raise AssertionError('FIFO accepted')
"""
    run = subprocess.run([sys.executable, "-E", "-S", "-B", "-c", code, str(folder)],
                         text=True, capture_output=True, timeout=3,
                         env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"})
    assert run.returncode == 0 and run.stdout == "unavailable\n" and run.stderr == ""


@pytest.mark.platforms("macos")
def test_ambient_profile_does_not_redirect_pinned_default_source(tmp_path, monkeypatch):
    from tui_gateway.session_metadata_artifact import claim
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, folder = fixture_context(tmp_path, monkeypatch)
    try:
        monkeypatch.setenv("HERMES_HOME", "/unapproved/profile")
        receiver = ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)
        with claim(receiver) as attempt:
            assert attempt is not None
        (folder / "claimed.json").rename(folder / "grant.json")
        monkeypatch.setenv("HERMES_DATA_DIR_SUFFIX", "-other")
        with claim(ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)) as attempt:
            assert attempt is None
    finally:
        db.close()


@pytest.mark.platforms("macos")
def test_claim_cleanup_failure_cannot_fail_committed_producer_work(tmp_path, monkeypatch, caplog):
    import hermes_state_session_metadata as metadata
    from tui_gateway.session_metadata_artifact import claim, producer_row_writer
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, _ = fixture_context(tmp_path, monkeypatch)
    close = os.close
    monkeypatch.setattr(metadata, "capture_metadata", lambda *args: None)
    try:
        receiver = ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)
        with claim(receiver) as attempt:
            assert producer_row_writer(db, attempt)(ID, "desktop", cwd=raw["workspace"],
                                                     profile_name="default") == ID
            grant_fd = attempt.fd
            def failed_close(fd):
                close(fd)
                if fd == grant_fd:
                    raise OSError("PRIVATE_CLOSE_CANARY")
            monkeypatch.setattr(os, "close", failed_close)
        assert db._conn.execute("SELECT id FROM main.sessions WHERE id=?", (ID,)).fetchone()[0] == ID
        assert attempt.receipt is None
        assert "PRIVATE_CLOSE_CANARY" not in caplog.text
    finally:
        monkeypatch.setattr(os, "close", close)
        db.close()


@pytest.mark.platforms("macos")
def test_real_extended_acl_on_result_is_static_unavailable(tmp_path, monkeypatch, caplog, capsys):
    from tui_gateway.session_metadata_artifact import claim
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, folder = fixture_context(tmp_path, monkeypatch)
    try:
        receiver = ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)
        with claim(receiver) as attempt:
            captured = db._create_session_with_metadata(ID, "desktop", metadata_request=attempt.capture_request(),
                                                        profile_name="default", cwd=raw["workspace"])
            receipt = attempt.publish(captured)
        assert receipt is not None
        subprocess.run(["/bin/chmod", "+a", "everyone allow read", str(folder / "result.json")],
                       check=True, capture_output=True, timeout=3)
        assert receiver.receive(receipt) == {"status": "unavailable", "candidate": None}
        output = capsys.readouterr()
        assert output.out == output.err == ""
        assert str(folder) not in caplog.text and ID not in caplog.text
    finally:
        db.close()


@pytest.mark.parametrize("fault", ["empty", "invalid_acl", "entry_error", "missing_symbol", "unexpected_return"])
def test_acl_inspection_accepts_only_valid_darwin_empty_acl(fault):
    import ctypes
    import errno
    from types import SimpleNamespace
    from unittest.mock import Mock
    from hermes_platform.private_artifacts import ArtifactUnavailable, _no_acl

    def first_entry(*args):
        ctypes.set_errno(errno.EINVAL if fault == "empty" else errno.EIO)
        return -1
    lib = SimpleNamespace(acl_get_fd_np=Mock(return_value=1), acl_valid=Mock(return_value=0),
                          acl_get_entry=Mock(side_effect=first_entry), acl_free=Mock())
    if fault == "invalid_acl":
        lib.acl_valid.return_value = -1
    elif fault == "missing_symbol":
        del lib.acl_get_entry
    elif fault == "unexpected_return":
        lib.acl_get_entry.side_effect = None
        lib.acl_get_entry.return_value = 1  # A non-Darwin success convention must not look empty.
    if fault == "empty":
        _no_acl(lib, 10, descriptor=True)
    else:
        with pytest.raises(ArtifactUnavailable):
            _no_acl(lib, 10, descriptor=True)
    lib.acl_free.assert_called_once_with(1)


@pytest.mark.platforms("macos")
@pytest.mark.parametrize("foreign_count", [1, 25])
def test_foreign_directories_are_never_traversed_by_capture_or_publication(tmp_path, monkeypatch, foreign_count, caplog):
    import tui_gateway.session_metadata_artifact as artifact
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, folder = fixture_context(tmp_path, monkeypatch)
    foreign = str(Path(raw["workspace"]).with_name("PRIVATE_FOREIGN_CWD"))
    original_open, original_stat = os.open, os.stat
    def safe_open(name, *args, **kwargs):
        assert "PRIVATE_FOREIGN" not in os.fsdecode(name), "foreign directory traversal"
        return original_open(name, *args, **kwargs)
    def safe_stat(name, *args, **kwargs):
        if not isinstance(name, int):
            assert "PRIVATE_FOREIGN" not in os.fsdecode(name), "foreign path metadata inspection"
        return original_stat(name, *args, **kwargs)
    try:
        db._execute_write(lambda conn: conn.executemany(
            "INSERT INTO sessions(id,source,profile_name,cwd,started_at,model,title,origin_json,system_prompt) "
            "VALUES(?,'desktop','default',?,0,'PRIVATE_FOREIGN_MODEL',?,"
            "'PRIVATE_FOREIGN_ORIGIN','PRIVATE_FOREIGN_PROMPT')",
            [(f"20261203_110000_{i:06x}", foreign, f"PRIVATE_FOREIGN_TITLE_{i}") for i in range(foreign_count)]))
        monkeypatch.setattr(os, "open", safe_open)
        monkeypatch.setattr(os, "stat", safe_stat)
        receiver = ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)
        with artifact.claim(receiver) as attempt:
            result = artifact.producer_row_writer(db, attempt)(ID, "desktop", profile_name="default", cwd=raw["workspace"])
            assert result == ID
            receipt = attempt.receipt
        assert receipt is not None and receiver.receive(receipt)["candidate"]["session_id"] == ID
        assert "PRIVATE_FOREIGN" not in (folder / "result.json").read_text() + caplog.text
    finally:
        db.close()


@pytest.mark.platforms("macos")
def test_forged_foreign_candidate_is_rejected_before_traversal(tmp_path, monkeypatch):
    import tui_gateway.session_metadata_artifact as artifact
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, folder = fixture_context(tmp_path, monkeypatch)
    original_directory = artifact.directory
    @contextmanager
    def approved_only(path, **kwargs):
        assert "PRIVATE_FOREIGN" not in str(path), "foreign directory traversal"
        with original_directory(path, **kwargs) as fd:
            yield fd
    monkeypatch.setattr(artifact, "directory", approved_only)
    try:
        receiver = ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)
        with artifact.claim(receiver) as attempt:
            captured = db._create_session_with_metadata(ID, "desktop", metadata_request=attempt.capture_request(),
                                                        profile_name="default", cwd=raw["workspace"])
            foreign = replace(captured, candidate=(ID, "default", "/PRIVATE_FOREIGN_CWD"))
            assert attempt.publish(foreign) is None
        assert not (folder / "result.json").exists()
    finally:
        db.close()


@pytest.mark.platforms("macos")
@pytest.mark.parametrize("phase", ["before_request", "before_write", "before_publish", "before_receive", "selected"])
def test_trusted_host_revocation_invalidates_attempt_receipt_and_cached_selection(tmp_path, monkeypatch, phase):
    from tui_gateway.session_metadata_artifact import claim
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, _ = fixture_context(tmp_path, monkeypatch)
    try:
        receiver = ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)
        with claim(receiver) as attempt:
            if phase == "before_request":
                receiver.revoke()
            request = attempt.capture_request()
            if phase == "before_write":
                receiver.revoke()
            captured = db._create_session_with_metadata(ID, "desktop", metadata_request=request,
                                                        profile_name="default", cwd=raw["workspace"])
            if phase in ("before_request", "before_write"):
                assert captured is None
            if phase == "before_publish":
                receiver.revoke()
            receipt = attempt.publish(captured)
        assert not db._conn.in_transaction
        assert db._conn.execute("SELECT id FROM sessions WHERE id=?", (ID,)).fetchone()[0] == ID
        if phase in ("before_request", "before_write", "before_publish"):
            assert receipt is None
        if phase == "before_receive":
            receiver.revoke()
        if phase == "selected":
            assert receiver.receive(receipt)["status"] == "selected"
            receiver.revoke()
        monkeypatch.setattr(os, "open", lambda *_a, **_k: pytest.fail("revoked receiver did I/O"))
        assert receiver.current_result() == {"status": "unavailable", "candidate": None}
        assert receiver.receive(receipt) == {"status": "unavailable", "candidate": None}
        assert attempt.capture_request() is None
    finally:
        db.close()


@pytest.mark.platforms("macos")
def test_derived_default_profile_cannot_supply_explicit_capture_authority(tmp_path, monkeypatch):
    from tui_gateway.session_metadata_artifact import claim
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, _ = fixture_context(tmp_path, monkeypatch)
    try:
        receiver = ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)
        with claim(receiver) as attempt:
            assert db._create_session_with_metadata(ID, "desktop", metadata_request=attempt.capture_request(),
                                                    cwd=raw["workspace"]) is None
        assert db._conn.execute("SELECT profile_name FROM sessions WHERE id=?", (ID,)).fetchone()[0] == "default"
    finally:
        db.close()


@pytest.mark.platforms("macos")
def test_context_replacement_retires_already_issued_capture_request(tmp_path, monkeypatch):
    from tui_gateway.session_metadata_artifact import claim
    from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver

    db, raw, _ = fixture_context(tmp_path, monkeypatch)
    try:
        receiver = ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)
        with claim(receiver) as attempt:
            request = attempt.capture_request()
            receiver.replace({**raw, "generation": 2, "request_id": "b" * 32})
            assert db._create_session_with_metadata(ID, "desktop", metadata_request=request,
                                                    profile_name="default", cwd=raw["workspace"]) is None
            assert attempt.publish(None) is None
        assert db._conn.execute("SELECT id FROM sessions WHERE id=?", (ID,)).fetchone()[0] == ID
    finally:
        db.close()
