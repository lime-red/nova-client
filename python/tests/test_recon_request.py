"""The daemon's timed recon request (hub #185, #273): BRE and FE only, on by default,
under the same locks as maintenance, every recon_request_interval minutes."""
import asyncio
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import daemon as daemon_module  # noqa: E402
from game_runner import GameRunner, GameRunResult  # noqa: E402


def _config(tmp_path, daemon_extra=""):
    folder = tmp_path / "game"
    folder.mkdir(exist_ok=True)
    path = tmp_path / "config.toml"
    path.write_text(
        f'[hub]\nurl = "http://127.0.0.1:1"\n[daemon]\nlog_dir = "{tmp_path / "logs"}"\n{daemon_extra}\n'
        f'[leagues.BRE.015]\ngame_folder = "{folder}"\n'
        f'[leagues.FE.015]\ngame_folder = "{folder}"\n'
        f'[leagues.IB.015]\ngame_folder = "{folder}"\n'
        f'[leagues.BRE.016]\n'  # no game_folder: not maintained
    )
    return path


def _daemon(tmp_path, **kw):
    return daemon_module.NovaDaemon(str(_config(tmp_path, **kw)))


def test_on_and_daily_by_default(tmp_path):
    d = _daemon(tmp_path)
    assert d.config["daemon"]["recon_request"] is True
    assert d.config["daemon"]["recon_request_interval"] == 1440
    assert set(d._requesting()) == {"BRE_015", "FE_015"}


def test_off_asks_nowhere(tmp_path):
    d = _daemon(tmp_path, daemon_extra="recon_request = false")
    assert d._requesting() == {}
    d._last_maintenance = datetime.now()
    assert not d._request_due(datetime.now())


def test_on_asks_in_bre_and_fe_never_ib(tmp_path):
    d = _daemon(tmp_path, daemon_extra="recon_request = true")
    assert set(d._requesting()) == {"BRE_015", "FE_015"}


def test_a_league_overrides_the_daemon_either_way(tmp_path):
    d = _daemon(tmp_path, daemon_extra="recon_request = true")
    d.config["leagues"]["FE"]["015"]["recon_request"] = False
    assert set(d._requesting()) == {"BRE_015"}
    off = _daemon(tmp_path, daemon_extra="recon_request = false")
    off.config["leagues"]["FE"]["015"]["recon_request"] = True
    assert set(off._requesting()) == {"FE_015"}


def test_first_after_the_first_maintenance_then_every_interval(tmp_path):
    d = _daemon(tmp_path, daemon_extra="recon_request = true\nrecon_request_interval = 60")
    now = datetime(2026, 12, 11, 12, 0)
    assert not d._request_due(now)          # no maintenance yet
    d._last_maintenance = now
    assert d._request_due(now)
    d._last_request = now
    assert not d._request_due(now + timedelta(minutes=59))
    assert d._request_due(now + timedelta(minutes=60))


def test_the_request_runs_the_game_with_request_under_its_lock(tmp_path, monkeypatch):
    d = _daemon(tmp_path, daemon_extra="recon_request = true")
    runs = []

    async def fake_run(game_type, league_id, league_config, timeout=300.0, args=None,
                       what="maintenance", identity="default"):
        runs.append((game_type, league_id, args, what))
        return GameRunResult(success=True, game_type=game_type, league_id=league_id, command="")

    monkeypatch.setattr(d.game_runner, "run_maintenance", fake_run)
    before = datetime.now()
    asyncio.run(d._run_recon_requests())
    assert sorted(runs) == [("BRE", "015", "REQUEST", "recon request"),
                            ("FE", "015", "REQUEST", "recon request")]
    assert d._last_request >= before


def test_args_replace_maintenance_args_for_that_run_only(tmp_path, monkeypatch):
    runner = GameRunner({"daemon": {}})
    seen = []

    async def fake_dosemu(game_type, league_id, league_config, timeout, log_stem=None):
        seen.append(league_config["maintenance_args"])
        return GameRunResult(success=True, game_type=game_type, league_id=league_id, command="")

    monkeypatch.setattr(runner, "is_windows", False)
    monkeypatch.setattr(runner, "_run_linux_dosemu", fake_dosemu)
    folder = tmp_path / "g"
    folder.mkdir()
    config = {"game_folder": str(folder), "maintenance_args": "PLANETARY"}
    r = asyncio.run(runner.run_maintenance("BRE", "015", config, args="REQUEST"))
    assert r.success and r.command == "BRE REQUEST"
    asyncio.run(runner.run_maintenance("BRE", "015", config))
    assert seen == ["REQUEST", "PLANETARY"]
    assert config["maintenance_args"] == "PLANETARY"


def test_unsafe_request_args_are_refused(tmp_path):
    runner = GameRunner({"daemon": {}})
    folder = tmp_path / "g"
    folder.mkdir()
    r = asyncio.run(runner.run_maintenance("BRE", "015", {"game_folder": str(folder)},
                                           args="REQUEST & del *"))
    assert not r.success and "maintenance_args" in r.error


@pytest.mark.parametrize("line, match", [
    ("recon_request = 1", "recon_request must be true or false"),
    ('recon_request = "yes"', "recon_request must be true or false"),
    ("recon_request_interval = 0", "recon_request_interval"),
    ("recon_request_interval = 1.5", "recon_request_interval"),
    ("recon_request_interval = true", "recon_request_interval"),
    ('recon_request_args = ""', "recon_request_args"),
])
def test_bad_settings_are_refused(tmp_path, line, match):
    with pytest.raises(ValueError, match=match):
        daemon_module.NovaDaemon._load_config(None, str(_config(tmp_path, daemon_extra=line)))


def test_a_bad_league_setting_is_refused(tmp_path):
    path = _config(tmp_path)
    path.write_text(path.read_text().replace(
        "[leagues.FE.015]\n", "[leagues.FE.015]\nrecon_request = \"on\"\n"))
    with pytest.raises(ValueError, match="leagues.FE.015.recon_request"):
        daemon_module.NovaDaemon._load_config(None, str(path))
