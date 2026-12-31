"""Switch pre-staged, trusted Linux releases. Never extract or modify user data."""

import os
from pathlib import Path
import re
import uuid


def release(base: Path, revision: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("expected a full commit ID")
    directory = base / "releases" / revision
    if (
        directory.resolve(strict=True) != directory
        or not (directory / "run.py").is_file()
        or (directory / "REVISION").read_text().strip() != revision
    ):
        raise ValueError("not a prepared release")
    return directory


def point(current, directory):
    temporary = current.with_name(".switch-" + uuid.uuid4().hex)
    temporary.symlink_to(directory)
    try:
        os.replace(temporary, current)
    finally:
        temporary.unlink(missing_ok=True)


def activate(base, revision, restart_and_check):
    current = base / "current"
    previous = current.resolve(strict=True)
    if not current.is_symlink() or release(base, previous.name) != previous:
        raise ValueError("invalid current release")
    candidate = release(base, revision)
    if candidate == previous:
        raise ValueError("already active")
    point(current, candidate)
    try:
        restart_and_check()
    except BaseException:
        point(current, previous)
        restart_and_check()
        raise


def dispatch(base, command, restart_and_check):
    import fcntl
    import time

    match = re.fullmatch(r"activate ([a-f0-9]{40})", command)
    if not match:
        raise ValueError("expected activate and a full commit ID")
    candidate = match.group(1)
    with (base / "switch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        approval = base / "approved"
        previous = (base / "current").resolve(strict=True).name
        if (
            approval.is_symlink()
            or not 0 <= time.time() - approval.stat().st_mtime < 900
            or approval.read_text().split() != [previous, candidate]
        ):
            raise ValueError("missing, stale or mismatched release approval")
        approval.unlink()
        activate(base, candidate, restart_and_check)


def healthy(expected, running, status, body):
    import json

    if expected != running or status != 200:
        return False
    try:
        data = json.loads(body)
    except (ValueError, UnicodeError):
        return False
    return (
        isinstance(data, dict)
        and type(data.get("midnights_used")) is int
        and bool(re.fullmatch(r"[0-9]{4}-[0-9]{4}", str(data.get("tax_year"))))
    )


def restart_and_check(base):
    import http.client
    import subprocess
    import time

    expected = (base / "current").resolve(strict=True)
    unit = "daytracker.service"
    subprocess.run(["/usr/bin/systemctl", "restart", unit], check=True, timeout=60)
    for _ in range(10):
        conn = http.client.HTTPConnection("127.0.0.1", 8002, timeout=2)
        try:
            pid = subprocess.check_output(
                ["/usr/bin/systemctl", "show", "--value", "-p", "MainPID", unit],
                text=True,
                timeout=3,
            ).strip()
            running = Path(f"/proc/{int(pid)}/cwd").resolve(strict=True)
            conn.request("GET", "/api/status")
            response = conn.getresponse()
            if healthy(expected, running, response.status, response.read(16384)):
                return
        except (OSError, http.client.HTTPException):
            pass
        finally:
            conn.close()
        time.sleep(1)
    raise RuntimeError("release failed its service or HTTP check")


if __name__ == "__main__":
    import sys

    # Run only via the fixed, root-owned wrapper after the separate host cutover.
    root = Path("/opt/countdays-releases")
    if len(sys.argv) != 2 or os.geteuid() != 0:
        raise SystemExit("requires the restricted release wrapper")
    dispatch(root, sys.argv[1], lambda: restart_and_check(root))
