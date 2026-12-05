"""Suite-wide isolation of the Beacon state directory (``~/.beacon``).

Every Beacon state path (``storage._dir()``, the identity key, ``config.json``,
contracts, x402 payments DB, and the npm wrapper's venv in ``bin/beacon.js``)
resolves from the user's home directory at call time. Without isolation, a
test run appends fixture records to the developer's real ``~/.beacon``
(outbox, relay log, rules log, known keys) and reads their real config,
including API keys.

This conftest is the single source of truth for that isolation:

* At configure time (before any test module is imported) HOME/USERPROFILE are
  pointed at a throwaway session home, so anything computed during collection
  or in class/session-scoped setup is isolated too.
* An autouse fixture gives every test its own fresh, empty home and clears the
  ``BEACON_*_PATH`` overrides the package honors, so one test cannot see
  another's state and a developer's shell overrides cannot redirect writes.
* At session end the real ``~/.beacon`` is compared against a snapshot taken at
  start; any change fails the run. Set ``BEACON_TESTS_SKIP_HOME_GUARD=1`` to
  disable that check (e.g. while a live beacon agent is writing to the same
  home during the test run).
"""

from __future__ import annotations

import os
import shlex
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Dict, Optional, Tuple

import pytest

# Environment variables that decide where Path.home()/expanduser("~") point.
_HOME_VARS = ("HOME", "USERPROFILE")
# Path overrides honored by beacon_skill (config.py, identity.py, storage.py).
_BEACON_PATH_VARS = ("BEACON_CONFIG_PATH", "BEACON_IDENTITY_PATH", "BEACON_INBOX_PATH")
_SKIP_GUARD_VAR = "BEACON_TESTS_SKIP_HOME_GUARD"

_Snapshot = Optional[Dict[str, Tuple[int, int]]]

_state: dict = {}


def _snapshot_beacon_dir(beacon_dir: Path) -> _Snapshot:
    """Return {relative path: (size, mtime_ns)} for every entry, or None if absent."""
    if not beacon_dir.exists():
        return None
    snap: Dict[str, Tuple[int, int]] = {}
    for root, dirs, files in os.walk(beacon_dir):
        for name in dirs + files:
            p = Path(root) / name
            try:
                st = p.lstat()
            except OSError:
                continue
            snap[str(p.relative_to(beacon_dir))] = (st.st_size, st.st_mtime_ns)
    return snap


def _describe_diff(before: _Snapshot, after: _Snapshot) -> str:
    if before is None:
        return "directory was created" if after is not None else ""
    if after is None:
        return "directory was removed"
    lines = []
    for rel in sorted(set(before) | set(after)):
        if rel not in before:
            lines.append(f"  created:  {rel}")
        elif rel not in after:
            lines.append(f"  removed:  {rel}")
        elif before[rel] != after[rel]:
            lines.append(f"  modified: {rel}")
    return "\n".join(lines)


def _make_npm_wrapper_shim(root: Path) -> Optional[Path]:
    """Build a stand-in for the npm wrapper's ``~/.beacon/npm`` install dir.

    ``bin/beacon.js`` creates a venv and pip-installs requests/cryptography
    from the network the first time it runs in a home without one. Tests that
    invoke the wrapper only need *a* Python that can import beacon_skill, so
    point its venv python at the interpreter running the tests (the wrapper
    already puts the repo root on PYTHONPATH). POSIX only: on Windows the
    wrapper falls back to bootstrapping inside the isolated home.
    """
    if os.name == "nt":
        return None
    npm_dir = root / "npm"
    bin_dir = npm_dir / "venv" / "bin"
    bin_dir.mkdir(parents=True)
    python = bin_dir / "python"
    python.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n")
    python.chmod(0o755)
    (npm_dir / ".deps_ok").write_text("ok test-shim\n")
    return npm_dir


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    real_home = Path(os.path.expanduser("~"))
    real_beacon = real_home / ".beacon"
    session_root = Path(tempfile.mkdtemp(prefix="beacon-tests-"))
    session_home = session_root / "home"
    session_home.mkdir()

    _state.update(
        real_home=real_home,
        real_beacon=real_beacon,
        real_snapshot=_snapshot_beacon_dir(real_beacon),
        session_root=session_root,
        session_home=session_home,
        npm_shim=_make_npm_wrapper_shim(session_root),
        saved_env={k: os.environ.get(k) for k in _HOME_VARS + _BEACON_PATH_VARS},
    )
    for var in _HOME_VARS:
        os.environ[var] = str(session_home)
    for var in _BEACON_PATH_VARS:
        os.environ.pop(var, None)


@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish(session, exitstatus):
    if "real_beacon" not in _state or os.environ.get(_SKIP_GUARD_VAR) == "1":
        return
    after = _snapshot_beacon_dir(_state["real_beacon"])
    diff = _describe_diff(_state["real_snapshot"], after)
    if not diff:
        return
    msg = (
        f"\nBEACON HOME GUARD: the test run changed the real {_state['real_beacon']}\n"
        f"{diff}\n"
        "A test or the code it exercises is writing outside the isolated home "
        "(tests/conftest.py). If a live beacon agent shares this home, rerun with "
        f"{_SKIP_GUARD_VAR}=1.\n"
    )
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.write_line(msg, red=True, bold=True)
    else:
        sys.stderr.write(msg)
    session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_unconfigure(config):
    saved = _state.pop("saved_env", None)
    if saved is not None:
        for var, value in saved.items():
            if value is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = value
    root = _state.pop("session_root", None)
    if root is not None:
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(scope="session")
def real_beacon_dir() -> Path:
    """The developer's real ~/.beacon as resolved before isolation (never write to it)."""
    return _state["real_beacon"]


@pytest.fixture(autouse=True)
def isolated_beacon_home(tmp_path_factory, monkeypatch) -> Path:
    """Give each test a fresh, empty home so ~/.beacon resolves inside it."""
    home = tmp_path_factory.mktemp("home")
    for var in _HOME_VARS:
        monkeypatch.setenv(var, str(home))
    for var in _BEACON_PATH_VARS:
        monkeypatch.delenv(var, raising=False)
    shim = _state.get("npm_shim")
    if shim is not None:
        beacon_dir = home / ".beacon"
        beacon_dir.mkdir()
        (beacon_dir / "npm").symlink_to(shim, target_is_directory=True)
    return home
