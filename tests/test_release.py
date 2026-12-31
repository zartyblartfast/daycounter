"""Exercise the same release pointer as the operator, only under tmp_path."""

import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Linux release host")


def test_switch_and_revert(tmp_path):
    assert Path("scripts/release.py").is_file(), "no version switch yet"
    from scripts.release import activate

    releases = tmp_path / "releases"
    previous, candidate = "a" * 40, "b" * 40
    for version in (previous, candidate):
        folder = releases / version
        folder.mkdir(parents=True)
        (folder / "run.py").touch()
        (folder / "REVISION").write_text(version)
    current = tmp_path / "current"
    current.symlink_to(releases / previous)
    checks = []

    def restart_and_check():
        checks.append(current.resolve().name)

    activate(tmp_path, candidate, restart_and_check)
    activate(tmp_path, previous, restart_and_check)
    assert checks == [candidate, previous]
    assert current.resolve() == releases / previous
    assert (releases / candidate / "run.py").exists()


def test_failed_health_restores_previous_without_touching_shared(tmp_path):
    from scripts.release import activate

    old, new = "1" * 40, "2" * 40
    for sha in (old, new):
        folder = tmp_path / "releases" / sha
        folder.mkdir(parents=True)
        (folder / "run.py").touch()
        (folder / "REVISION").write_text(sha)
    current = tmp_path / "current"
    current.symlink_to(tmp_path / "releases" / old)
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "evidence").write_bytes(b"synthetic")
    seen = []

    def check():
        seen.append(current.resolve().name)
        if seen[-1] == new:
            raise RuntimeError("bad candidate")

    with pytest.raises(RuntimeError, match="bad candidate"):
        activate(tmp_path, new, check)
    assert seen == [new, old]
    assert current.resolve().name == old
    assert (shared / "evidence").read_bytes() == b"synthetic"
    for invalid in ("../escape", "Main", "e" * 40, old):
        with pytest.raises((ValueError, FileNotFoundError)):
            activate(tmp_path, invalid, check)
    assert seen == [new, old]


def test_approval_is_bound_to_both_releases_expires_and_can_only_run_once(tmp_path):
    from scripts import release
    from time import time

    assert hasattr(release, "dispatch"), "missing deployment gate"
    old, new = "1" * 40, "2" * 40
    for sha in (old, new):
        folder = tmp_path / "releases" / sha
        folder.mkdir(parents=True)
        (folder / "run.py").touch()
        (folder / "REVISION").write_text(sha)
    current = tmp_path / "current"
    current.symlink_to(tmp_path / "releases" / old)
    approval = tmp_path / "approved"
    command = "activate " + new
    checks = []

    def check():
        checks.append(current.resolve().name)

    with pytest.raises(FileNotFoundError):
        release.dispatch(tmp_path, command, check)
    approval.write_text(f"{old} {new}")
    for invalid in ("activate Main", command + "; date", "activate " + old):
        with pytest.raises(ValueError):
            release.dispatch(tmp_path, invalid, check)
    os.utime(approval, (time() - 3600,) * 2)
    with pytest.raises(ValueError):
        release.dispatch(tmp_path, command, check)
    assert not checks
    approval.write_text(f"{old} {new}")
    release.dispatch(tmp_path, command, check)
    assert not approval.exists()
    assert checks == [new]
    with pytest.raises(FileNotFoundError):
        release.dispatch(tmp_path, "activate " + old, check)


def test_health_rejects_wrong_process_and_bad_response(tmp_path):
    from scripts import release

    assert hasattr(release, "healthy"), "missing health verification"
    assert release.healthy(
        tmp_path, tmp_path, 200, b'{"midnights_used":0,"tax_year":"2026-2027"}'
    )
    assert not release.healthy(tmp_path, tmp_path / "old", 200, b"{}")
    assert not release.healthy(tmp_path, tmp_path, 500, b"{}")
    assert not release.healthy(tmp_path, tmp_path, 200, b"no")
    assert not release.healthy(tmp_path, tmp_path, 200, b"{}")
