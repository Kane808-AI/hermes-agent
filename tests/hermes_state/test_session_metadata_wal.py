"""Native cooperating-writer differential, with no imported source/runtime readers in the child."""

import json
from pathlib import Path
import subprocess
import sys

import pytest

from hermes_state_common import SCHEMA_SQL


@pytest.mark.platforms("macos")
def test_owner_transaction_and_artifact_only_read_add_no_sqlite_sidecars(tmp_path):
    script = Path(__file__).with_name("session_metadata_wal_probe.py")
    run = subprocess.run([sys.executable, "-E", "-S", "-B", str(script)],
                         input=json.dumps({"schema": SCHEMA_SQL}), text=True, capture_output=True, timeout=20,
                         env={"HOME": str(tmp_path.resolve()), "TMPDIR": str(tmp_path.resolve()), "PATH": "/usr/bin:/bin"})
    assert run.returncode == 0, run.stderr
    result = json.loads(run.stdout)
    for case in result["cases"].values():
        assert case["export"]["selected"] is True
        assert case["export"]["writer_blocked_in_transaction"] is True
        assert case["export"]["after_receiver"] == case["baseline"]["after_receiver"] == ["state.db"]
    assert "PRIVATE_WAL_CANARY" not in run.stdout + run.stderr
