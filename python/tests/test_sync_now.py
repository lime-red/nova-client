"""Sync now (#78): SIGUSR1 or a <config>.sync file ends the daemon's wait.

The daemon here never talks to a hub: _run_sync and maintenance are replaced,
so only the loop's timing is under test. sync_interval is an hour, so any sync
after the first one was asked for.
"""

import asyncio
import os
import signal
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import daemon as daemon_module  # noqa: E402


def _daemon(tmp_path, monkeypatch, sync_seconds=0.0):
    (tmp_path / "in").mkdir()
    (tmp_path / "out").mkdir()
    config = tmp_path / "config.toml"
    config.write_text(f"""
[hub]
url = "http://127.0.0.1:9"
client_id = "c"
client_secret = "s"

[bbs]
name = "Test BBS"

[sync]
metrics_file = "{tmp_path / 'metrics.json'}"

[daemon]
sync_interval = 3600
maintenance_interval = 3600
recon_request = false

[leagues.BRE.555]
bbs_index = 2
inbound_dir = "{tmp_path / 'in'}"
outbound_dir = "{tmp_path / 'out'}"
""")
    d = daemon_module.NovaDaemon(str(config))
    d.syncs = []          # (start, end) loop times of each sync
    d.running = 0
    d.overlapped = False
    d.logged = []
    d.log = lambda level, msg: d.logged.append((level, msg))

    async def fake_sync(only=None):
        loop = asyncio.get_running_loop()
        d.running += 1
        d.overlapped |= d.running > 1
        start = loop.time()
        await asyncio.sleep(sync_seconds)
        d.running -= 1
        d.syncs.append((start, loop.time()))
        d._last_sync = daemon_module.datetime.now()

    async def no_maintenance():
        d._last_maintenance = daemon_module.datetime.now()

    monkeypatch.setattr(d, "_run_sync", fake_sync)
    monkeypatch.setattr(d, "_run_scheduled_maintenance", no_maintenance)
    return d


async def _until(predicate, timeout=5.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not predicate():
        assert loop.time() < end, "timed out"
        await asyncio.sleep(0.02)


async def _stop(d, task):
    d._handle_signal(signal.SIGTERM)
    await asyncio.wait_for(task, 5)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="SIGUSR1 is POSIX")
async def test_sigusr1_while_waiting_syncs_at_once(tmp_path, monkeypatch):
    d = _daemon(tmp_path, monkeypatch)
    task = asyncio.create_task(d.run())
    await _until(lambda: len(d.syncs) == 1)       # the initial sync
    await asyncio.sleep(0.2)                      # now waiting out the hour
    os.kill(os.getpid(), signal.SIGUSR1)
    await _until(lambda: len(d.syncs) == 2, timeout=2)
    await asyncio.sleep(0.5)
    assert len(d.syncs) == 2                      # one signal, one sync
    await _stop(d, task)


@pytest.mark.asyncio
async def test_asks_during_a_sync_give_one_more_sync_after_it(tmp_path, monkeypatch):
    d = _daemon(tmp_path, monkeypatch, sync_seconds=0.5)
    task = asyncio.create_task(d.run())
    await _until(lambda: d.running == 1)          # inside the initial sync
    for _ in range(3):
        d._ask_sync()
    d.sync_trigger.touch()
    await _until(lambda: len(d.syncs) >= 2, timeout=3)
    await asyncio.sleep(1.5)
    # The signals collapse into one; the file, read only while waiting, may
    # land in the same wait or the next one. Never more than one more each,
    # and never two at once.
    assert 2 <= len(d.syncs) <= 3
    assert not d.overlapped
    assert d.syncs[1][0] >= d.syncs[0][1]
    assert not d.sync_trigger.exists()
    await _stop(d, task)


@pytest.mark.asyncio
async def test_the_trigger_file_syncs_once_per_touch(tmp_path, monkeypatch):
    d = _daemon(tmp_path, monkeypatch)
    assert d.sync_trigger == tmp_path / "config.toml.sync"
    task = asyncio.create_task(d.run())
    await _until(lambda: len(d.syncs) == 1)
    d.sync_trigger.touch()
    await _until(lambda: len(d.syncs) == 2, timeout=2.5)
    assert not d.sync_trigger.exists()            # deleted: one touch, one sync
    await asyncio.sleep(1.5)
    assert len(d.syncs) == 2
    d.sync_trigger.touch()
    await _until(lambda: len(d.syncs) == 3, timeout=2.5)
    await _stop(d, task)


@pytest.mark.asyncio
async def test_a_trigger_that_cannot_be_deleted_syncs_once_and_is_logged(tmp_path, monkeypatch):
    d = _daemon(tmp_path, monkeypatch)
    d.sync_trigger.touch()
    real_unlink = Path.unlink

    def refuse(self, *a, **k):
        if self == d.sync_trigger:
            raise PermissionError(13, "Permission denied")
        return real_unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", refuse)
    task = asyncio.create_task(d.run())
    await _until(lambda: len(d.syncs) == 2, timeout=2.5)   # initial + the file
    await asyncio.sleep(2.5)
    assert len(d.syncs) == 2                      # no sync every second
    warnings = [m for lvl, m in d.logged if lvl == "WARNING" and "sync trigger" in m]
    assert len(warnings) == 1 and "Permission denied" in warnings[0]

    # Touched again (a new mtime): one more sync, logged again.
    st = d.sync_trigger.stat()
    os.utime(d.sync_trigger, (st.st_atime, st.st_mtime + 5))
    await _until(lambda: len(d.syncs) == 3, timeout=2.5)
    await _stop(d, task)


@pytest.mark.asyncio
async def test_without_an_ask_the_wait_runs_its_course(tmp_path, monkeypatch):
    d = _daemon(tmp_path, monkeypatch)
    loop = asyncio.get_running_loop()
    start = loop.time()
    assert await d._wait(0.3) is False
    assert loop.time() - start >= 0.29
    d._handle_signal(signal.SIGTERM)
    assert await d._wait(5) is False              # shutdown ends it too


@pytest.mark.asyncio
async def test_a_zero_wait_still_lets_other_callbacks_run(tmp_path, monkeypatch):
    # A first sync that keeps failing leaves _last_sync unset: the loop then
    # waits 0 s over and over, and must still let a SIGTERM's callback run.
    d = _daemon(tmp_path, monkeypatch)
    ran = []
    asyncio.get_running_loop().call_soon(ran.append, True)
    assert await d._wait(0) is False
    assert ran == [True]


@pytest.mark.asyncio
async def test_a_signal_and_a_touch_during_one_sync_give_one_more_sync(tmp_path, monkeypatch):
    d = _daemon(tmp_path, monkeypatch, sync_seconds=0.5)
    task = asyncio.create_task(d.run())
    await _until(lambda: d.running == 1)
    d._ask_sync()
    d.sync_trigger.touch()
    await _until(lambda: len(d.syncs) == 2, timeout=3)
    await asyncio.sleep(2)
    assert len(d.syncs) == 2
    assert not d.sync_trigger.exists()
    await _stop(d, task)


@pytest.mark.parametrize("value, loaded", [("1", False), ("true", False), ("", True)])
def test_python_dotenv_disabled_keeps_a_dotenv_out(tmp_path, value, loaded):
    # nova-client@.service sets it, so a shared python/.env can't give every
    # instance the same credentials (#78). client.py loads .env on import.
    import subprocess
    here = Path(__file__).resolve().parent.parent
    (tmp_path / ".env").write_text("HUB_CLIENT_ID=from-dotenv\n")
    env = {k: v for k, v in os.environ.items() if k != "HUB_CLIENT_ID"}
    env["PYTHON_DOTENV_DISABLED"] = value
    out = subprocess.run(
        [sys.executable, "-c",
         f"import sys, os; sys.path.insert(0, {str(here)!r}); "
         "import dotenv; dotenv.find_dotenv = lambda *a, **k: '.env'; "
         "import client; print(os.environ.get('HUB_CLIENT_ID'))"],
        cwd=tmp_path, env=env, capture_output=True, text=True, check=True).stdout.strip()
    assert out == ("from-dotenv" if loaded else "None")
