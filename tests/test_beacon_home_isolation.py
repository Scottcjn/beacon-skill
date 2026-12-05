"""Guards for tests/conftest.py: no test may touch the developer's real ~/.beacon."""

import os
import subprocess
import sys
from pathlib import Path

from beacon_skill import config, identity, storage


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def test_storage_dir_is_redirected(isolated_beacon_home, real_beacon_dir):
    d = storage._dir()
    assert d == isolated_beacon_home / ".beacon"
    assert not _is_within(d, real_beacon_dir)


def test_identity_and_config_paths_are_redirected(isolated_beacon_home, real_beacon_dir):
    key_path = identity.AgentIdentity.generate()._identity_path()
    for p in (key_path, config._config_path()):
        assert _is_within(p, isolated_beacon_home), p
        assert not _is_within(p, real_beacon_dir), p


def test_beacon_path_overrides_are_cleared():
    for var in ("BEACON_CONFIG_PATH", "BEACON_IDENTITY_PATH", "BEACON_INBOX_PATH"):
        assert var not in os.environ


def test_storage_writes_land_in_isolated_home(isolated_beacon_home, real_beacon_dir):
    real_outbox = real_beacon_dir / "outbox.jsonl"
    before = real_outbox.stat().st_mtime_ns if real_outbox.exists() else None

    storage.append_jsonl("outbox.jsonl", {"isolation_probe": True})

    assert (isolated_beacon_home / ".beacon" / "outbox.jsonl").exists()
    after = real_outbox.stat().st_mtime_ns if real_outbox.exists() else None
    assert after == before


def test_subprocesses_inherit_isolated_home(isolated_beacon_home):
    out = subprocess.run(
        [sys.executable, "-c", "from pathlib import Path; print(Path.home())"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert Path(out) == isolated_beacon_home


def test_each_test_gets_a_fresh_home(isolated_beacon_home):
    # Nothing from the previous test's outbox write may be visible here.
    assert not (isolated_beacon_home / ".beacon" / "outbox.jsonl").exists()
