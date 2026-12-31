"""[daemon] maintenance_lock: several daemons on one host take turns (#78).

A local league runs a daemon per client ID on one BBS. Without a shared lock
each would start its own dosemu whenever it liked; with it, game runs across
the host go one at a time, as one daemon's leagues already do.
"""

import asyncio
import fcntl
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import game_runner  # noqa: E402
from game_runner import GameRunner, GameRunResult, host_maintenance_lock  # noqa: E402


def _runner(tmp_path, monkeypatch, lock, name="bre_015", log=None):
    game = tmp_path / name
    game.mkdir()
    runner = GameRunner({"daemon": {"maintenance_lock": str(lock) if lock else None}})
    runner.is_windows = False
    if log is not None:
        runner.log = lambda level, msg: log.append(msg)
    league = {"game_folder": str(game), "game_command": "BRE", "maintenance_args": "PLANETARY"}
    return runner, league


def test_runs_in_two_daemons_take_turns(tmp_path, monkeypatch):
    """Two runners (two daemons) on one lock file never run at once."""
    monkeypatch.setattr(game_runner, "HOST_LOCK_POLL_SECONDS", 0.01)
    lock = tmp_path / "nova-maint.lock"
    events = []

    def fake(tag):
        async def run(game_type, league_id, league_config, timeout, log_stem=None):
            events.append(f"{tag} start")
            await asyncio.sleep(0.1)
            events.append(f"{tag} end")
            return GameRunResult(success=True, game_type=game_type, league_id=league_id, command="")
        return run

    a, league_a = _runner(tmp_path, monkeypatch, lock, "copy_a")
    b, league_b = _runner(tmp_path, monkeypatch, lock, "copy_b")
    monkeypatch.setattr(a, "_run_linux_dosemu", fake("a"))
    monkeypatch.setattr(b, "_run_linux_dosemu", fake("b"))

    async def both():
        return await asyncio.gather(a.run_maintenance("BRE", "555", league_a),
                                    b.run_maintenance("BRE", "555", league_b))

    results = asyncio.run(both())
    assert all(r.success for r in results)
    # Each start is followed by its own end before the other starts.
    assert events in (["a start", "a end", "b start", "b end"],
                      ["b start", "b end", "a start", "a end"])


def test_a_run_waits_for_another_process_and_says_so(tmp_path, monkeypatch):
    """The lock held by another daemon (another open file, here) holds the run
    back until it is let go, and the log says it waited."""
    monkeypatch.setattr(game_runner, "HOST_LOCK_POLL_SECONDS", 0.01)
    lock = tmp_path / "nova-maint.lock"
    lock.touch()
    other = os.open(lock, os.O_RDWR)
    fcntl.flock(other, fcntl.LOCK_EX)
    log = []
    runner, league = _runner(tmp_path, monkeypatch, lock, log=log)
    started = []

    async def fake(game_type, league_id, league_config, timeout, log_stem=None):
        started.append(True)
        return GameRunResult(success=True, game_type=game_type, league_id=league_id, command="")

    monkeypatch.setattr(runner, "_run_linux_dosemu", fake)

    async def go():
        task = asyncio.create_task(runner.run_maintenance("BRE", "015", league))
        await asyncio.sleep(0.1)
        assert not started            # still waiting
        os.close(other)               # the other daemon's run ends
        return await task

    assert asyncio.run(go()).success
    assert any("waiting for the host maintenance lock" in m for m in log)
    assert any("took the host maintenance lock" in m for m in log)


def test_unset_takes_nothing(tmp_path, monkeypatch):
    runner, league = _runner(tmp_path, monkeypatch, None)

    async def fake(game_type, league_id, league_config, timeout, log_stem=None):
        return GameRunResult(success=True, game_type=game_type, league_id=league_id, command="")

    monkeypatch.setattr(runner, "_run_linux_dosemu", fake)
    assert asyncio.run(runner.run_maintenance("BRE", "015", league)).success
    assert list(tmp_path.glob("*.lock")) == []


def test_a_lock_that_cannot_be_opened_stops_the_run(tmp_path, monkeypatch):
    """A guard, not information: running anyway would add the load it caps."""
    runner, league = _runner(tmp_path, monkeypatch, tmp_path / "no-such-dir" / "x.lock")
    ran = []

    async def fake(*a, **kw):
        ran.append(True)
        return GameRunResult(success=True, game_type="BRE", league_id="015", command="")

    monkeypatch.setattr(runner, "_run_linux_dosemu", fake)
    result = asyncio.run(runner.run_maintenance("BRE", "015", league))
    assert not result.success and not ran
    assert "x.lock" in result.error


def test_a_shutdown_cancels_the_wait_and_lets_go(tmp_path, monkeypatch):
    monkeypatch.setattr(game_runner, "HOST_LOCK_POLL_SECONDS", 0.01)
    lock = tmp_path / "nova-maint.lock"
    lock.touch()
    other = os.open(lock, os.O_RDWR)
    fcntl.flock(other, fcntl.LOCK_EX)

    async def go():
        async def wait():
            async with host_maintenance_lock(str(lock), lambda *a: None, "BRE 015"):
                pass
        task = asyncio.create_task(wait())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    os.close(other)
    # Nothing of the cancelled waiter is left holding it.
    fd = os.open(lock, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.close(fd)


@pytest.mark.parametrize("value", [3, "", "  ", True])
def test_the_daemon_refuses_a_lock_that_is_not_a_path(tmp_path, value):
    import toml
    from daemon import NovaDaemon
    cfg = tmp_path / "config.toml"
    cfg.write_text(toml.dumps({"hub": {"url": "http://x", "client_id": "a", "client_secret": "b"},
                               "daemon": {"maintenance_lock": value}}))
    with pytest.raises(ValueError, match="maintenance_lock"):
        NovaDaemon(str(cfg))


@pytest.mark.parametrize("where, flagged", [("ok", False), ("missing-dir", True)])
def test_the_validator_checks_the_lock_can_be_opened(tmp_path, where, flagged):
    from validator import ClientValidator
    lock = tmp_path / "nova-maint.lock" if where == "ok" else tmp_path / "nope" / "x.lock"
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'[bbs]\nname = "X"\n[hub]\nurl = "https://hub.example"\n'
                   f'[daemon]\nmaintenance_lock = "{lock}"\n')
    v = ClientValidator(str(cfg))
    v.validate()
    assert any("maintenance_lock" in e.message for e in v.errors) is flagged
