"""A timed-out game run leaves nothing behind (#32).

script(1) puts dosemu in a session of its own. A process under dosemu whose
parent has exited is reparented to init, so walking the process tree from
script no longer finds it, but it is still in dosemu's session, and it may
still hold the game folder. The same case as nova-hub's
test_a_timeout_kills_an_orphan_left_in_dosemus_session.
"""

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from game_runner import GameRunner  # noqa: E402

pytestmark = pytest.mark.skipif(
    not Path("/proc").is_dir() or shutil.which("script") is None,
    reason="needs /proc and script(1)")


def _running(pid: int) -> bool:
    """Alive and not a zombie. In a container with no init to reap orphans
    (CI's), a killed process lingers as a zombie, which kill(pid, 0) still
    finds."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] not in ("Z", "X")


def _wait_for(pidfile: Path) -> int:
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text().strip():
            return int(pidfile.read_text())
        time.sleep(0.05)
    raise AssertionError("the orphan never started")


def _gone(pid: int) -> bool:
    for _ in range(50):
        if not _running(pid):
            return True
        time.sleep(0.05)
    return False


def _under_script(command: str) -> subprocess.Popen:
    """As the runner starts dosemu: script(1), which gives it its own session."""
    return subprocess.Popen(["script", "-qefc", command, "/dev/null"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


def test_a_process_orphaned_out_of_the_tree_is_killed(tmp_path):
    pidfile = tmp_path / "orphan.pid"
    # The subshell starts sleep and exits, so sleep is reparented out of the
    # tree under script; only its session still ties it to the run.
    run = _under_script(f"trap '' HUP; (sleep 60 & echo $! > {pidfile}); sleep 60")
    orphan = _wait_for(pidfile)
    try:
        GameRunner._kill_tree(run.pid)
        run.wait(timeout=5)
        assert _gone(orphan), "an orphan in the run's session outlived the kill"
    finally:
        if _running(orphan):
            os.kill(orphan, 9)


def test_the_kill_spares_the_daemons_own_session(tmp_path):
    # A child started in our own session, as a daemon started oddly might
    # share one with its game: the sweep must not take the daemon with it.
    bystander = subprocess.Popen(["sleep", "60"])
    pidfile = tmp_path / "game.pid"
    run = _under_script(f"echo $$ > {pidfile}; sleep 60")
    _wait_for(pidfile)
    try:
        GameRunner._kill_tree(run.pid)
        run.wait(timeout=5)
        assert _running(bystander.pid)
        assert _running(os.getpid())
    finally:
        bystander.kill()
        bystander.wait()
