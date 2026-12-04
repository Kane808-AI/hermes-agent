"""Standalone stdlib-only synthetic WAL differential, usable with a second installed SQLite build."""

from contextlib import nullcontext
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from hermes_state_session_metadata import _EXISTS, capture_metadata, prepare_metadata
from tui_gateway.session_metadata_artifact import claim
from tui_gateway.session_metadata_artifact_reader import ArtifactReceiver


WRITER = """
import json,sqlite3,sys
c=sqlite3.connect(sys.argv[1],timeout=0)
try:
 mode=c.execute('PRAGMA journal_mode='+sys.argv[2]).fetchone()[0]
 print(json.dumps(mode))
finally: c.close()
"""


def writer(store, mode="WAL"):
    return subprocess.run([sys.executable, "-E", "-S", "-B", "-c", WRITER, str(store), mode],
                          capture_output=True, text=True, timeout=5,
                          env={"HOME": str(store.parent.parent), "PATH": "/usr/bin:/bin"})


def case(root, schema, export, journal):
    home = root / "user" / ".hermes"
    home.mkdir(parents=True)
    workspace = home.parent / "workspace"
    workspace.mkdir()
    os.environ["HOME"] = str(home.parent)
    store = home / "state.db"
    conn = sqlite3.connect(store)
    conn.execute("PRAGMA journal_mode=" + journal)
    conn.executescript(schema)
    conn.execute("INSERT INTO schema_version VALUES(31)")
    conn.execute("INSERT INTO state_meta VALUES('db_file_generation',?)", ("a" * 32,))
    conn.execute("PRAGMA application_id=12345")
    conn.executemany("INSERT INTO sessions(id,source,profile_name,cwd,started_at) VALUES(?,'desktop',?,?,0)",
                     [(f"20261203_110000_{i:06x}", "PRIVATE_FOREIGN_PROFILE", b"PRIVATE_FOREIGN_CWD")
                      for i in range(25)])
    conn.commit()
    info = store.stat()
    raw = {"request_id": "c" * 32, "generation": 1, "store": str(store), "workspace": str(workspace),
           "device": info.st_dev, "inode": info.st_ino, "build": "fixture-build", "owner": "fixture-owner",
           "project": "agent-os-ide", "entity": "hermes", "created_at": 100_000, "deadline": 220_000}
    folder = home / "desktop" / "metadata-artifacts" / "agent-os-ide-item75" / raw["request_id"]
    folder.mkdir(parents=True, mode=0o700)
    folder.parent.chmod(0o700)
    grant = folder / "grant.json"
    grant.write_text(json.dumps(raw))
    grant.chmod(0o600)
    receiver = ArtifactReceiver(raw, clock=lambda: 100_000, monotonic=lambda: 10)
    captured, selected = None, False
    with claim(receiver) if export else nullcontext(None) as attempt:
        conn.execute("BEGIN IMMEDIATE")
        blocked = writer(store, "WAL" if journal == "DELETE" else "DELETE")
        assert blocked.returncode != 0, "cooperating writer entered the owner's active write transaction"
        if export:
            assert attempt is not None
            prepare_conflict = []
            def authorizer(action, first, second, database, trigger):
                if action == sqlite3.SQLITE_READ and first == "sessions":
                    assert second == "id", "export read a persisted scope/content value"
                if action == sqlite3.SQLITE_READ and first == "sqlite_master" and not prepare_conflict:
                    attempt_writer = writer(store, "WAL" if journal == "DELETE" else "DELETE")
                    prepare_conflict.append(attempt_writer.returncode != 0)
                return sqlite3.SQLITE_OK
            conn.set_authorizer(authorizer)
            original_connect = sqlite3.connect
            def forbidden(*args, **kwargs):
                raise AssertionError("export opened another SQLite connection")
            sqlite3.connect = forbidden
            try:
                changes = conn.total_changes
                plan = conn.execute("EXPLAIN QUERY PLAN " + _EXISTS, ("20261203_120000_abcdef",)).fetchall()
                assert len(plan) == 1 and "SEARCH" in plan[0][3] and "COVERING INDEX" in plan[0][3], plan
                prepared = prepare_metadata(conn, attempt.capture_request(), "20261203_120000_abcdef",
                                            "desktop", "default", str(workspace), str(store),
                                            (info.st_dev, info.st_ino))
                assert prepared is not None
                assert conn.total_changes == changes and conn.in_transaction
                assert prepare_conflict == [True], "writer entered metadata schema-preparation window"
            finally:
                sqlite3.connect = original_connect
                conn.set_authorizer(None)
        conn.execute("INSERT INTO sessions(id,source,profile_name,cwd,started_at,system_prompt) "
                     "VALUES('20261203_120000_abcdef','desktop','default',?,0,'PRIVATE_WAL_CANARY')",
                     (str(workspace),))
        if export:
            conn.set_authorizer(authorizer)
            sqlite3.connect = forbidden
            try:
                changes = conn.total_changes
                captured = capture_metadata(conn, prepared)
                assert captured is not None
                assert conn.total_changes == changes and conn.in_transaction
            finally:
                sqlite3.connect = original_connect
                conn.set_authorizer(None)
        conn.commit()
        conn.close()
        switched = writer(store)
        assert switched.returncode == 0 and json.loads(switched.stdout) == "wal", switched.stderr
        before = sorted(p.name for p in home.glob("state.db*"))
        assert before == ["state.db"]
        if export:
            original_connect = sqlite3.connect
            sqlite3.connect = forbidden
            try:
                receipt = attempt.publish(captured)
                assert receipt is not None
                selected = receiver.receive(receipt)["status"] == "selected"
            finally:
                sqlite3.connect = original_connect
        after = sorted(p.name for p in home.glob("state.db*"))
        assert after == before, "artifact publication or receiver created a SQLite sidecar"
    return {"writer_blocked_in_transaction": blocked.returncode != 0, "after_writer": before,
            "after_receiver": after, "selected": selected}


def main():
    schema = json.load(sys.stdin)["schema"]
    with tempfile.TemporaryDirectory(prefix="item75-owned-wal-") as temp:
        root = Path(temp).resolve()
        cases = {}
        for journal in ("DELETE", "WAL"):
            baseline = case(root / journal / "baseline", schema, False, journal)
            exported = case(root / journal / "export", schema, True, journal)
            assert exported["selected"]
            assert baseline["after_receiver"] == exported["after_receiver"]
            cases[journal] = {"baseline": baseline, "export": exported}
        print(json.dumps({"sqlite": sqlite3.sqlite_version, "cases": cases}))


if __name__ == "__main__":
    main()
