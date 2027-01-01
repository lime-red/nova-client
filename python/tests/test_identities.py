"""One config, several client identities (#79).

A local league is two copies of one league on one BBS, each a member of the
hub under its own client ID. [clients.<name>] holds each identity's
credentials and BBS name; [leagues.<game>.<number>.<name>] is that client's
copy. No suffix, and no [clients] at all, is the default identity, so a config
from before this change means what it always did.
"""

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import daemon as daemon_module  # noqa: E402
from client import NovaHubClient  # noqa: E402
from game_runner import RUN_LOG_NAME, GameRunner, GameRunResult  # noqa: E402
from identities import DEFAULT, identities, leagues  # noqa: E402
from validator import ClientValidator  # noqa: E402

import toml  # noqa: E402

NO_ENV = {}


def _parse(text):
    return toml.loads(text)


LOCAL = """
[hub]
url = "https://hub.example"

[clients.default]
client_id = "nonprod"
client_secret = "s0"
bbs_name = "SJ eqx-hl #1"

[clients.sj1]
client_id = "sj_local_1"
client_secret = "s1"
bbs_name = "SJ Local 1"

[clients.sj2]
client_id = "sj_local_2"
client_secret = "s2"

[leagues.IB.902]
bbs_index = 2

[leagues.BRE.901.sj1]
bbs_index = 2

[leagues.BRE.901.sj2]
bbs_index = 3
"""


# -- reading the config ---------------------------------------------------------------

def test_a_config_without_clients_is_what_it_always_was():
    config = _parse("""
[hub]
url = "https://hub.example"
client_id = "c"
client_secret = "s"
[bbs]
name = "My BBS"
[leagues.BRE.555]
bbs_index = 2
""")
    found = identities(config, NO_ENV)
    assert list(found) == [DEFAULT]
    assert (found[DEFAULT].client_id, found[DEFAULT].bbs_name) == ("c", "My BBS")
    [league] = leagues(config)
    assert (league.identity, league.key, league.section) == (DEFAULT, "BRE_555", "leagues.BRE.555")
    # The table itself, so a change made to the config shows through
    assert league.config is config["leagues"]["BRE"]["555"]


def test_each_client_signs_in_as_itself_and_suffixes_name_its_copies():
    config = _parse(LOCAL)
    found = identities(config, NO_ENV)
    assert list(found) == ["default", "sj1", "sj2"]
    assert found["sj1"].client_id == "sj_local_1"
    assert found["sj1"].bbs_name == "SJ Local 1"
    assert found["sj2"].bbs_name == "SJ eqx-hl #1"  # left out: the default's
    keys = {lg.key: lg.config["bbs_index"] for lg in leagues(config)}
    assert keys == {"IB_902": 2, "BRE_901@sj1": 2, "BRE_901@sj2": 3}


def test_a_league_table_can_hold_the_default_copy_and_another_clients():
    config = _parse(LOCAL + "\n[leagues.BRE.901]\nbbs_index = 4\n")
    found = {(lg.identity, lg.config["bbs_index"]) for lg in leagues(config)
             if lg.game_type == "BRE"}
    assert found == {("default", 4), ("sj1", 2), ("sj2", 3)}


@pytest.mark.parametrize("extra, message", [
    ("[leagues.BRE.901.sj3]\nbbs_index = 4\n", r"\[leagues.BRE.901.sj3\] names no client"),
    ("[leagues.BRE.901.default]\nbbs_index = 4\n", "the default client needs no suffix"),
    ('[clients."s j"]\nclient_id = "x"\nclient_secret = "y"\n', "may only have letters"),
    ('[clients.sj3]\nclient_id = "x"\n', r"\[clients.sj3\] needs client_secret"),
    ('[clients.sj3]\nclient_id = "sj_local_1"\nclient_secret = "y"\n', "same client_id"),
])
def test_mistakes_in_clients_are_refused(extra, message):
    with pytest.raises(ValueError, match=message):
        identities(_parse(LOCAL + extra), NO_ENV)


def test_the_default_set_in_both_places_is_refused():
    both = LOCAL.replace('url = "https://hub.example"',
                         'url = "https://hub.example"\nclient_id = "c"')
    with pytest.raises(ValueError, match="set twice"):
        identities(_parse(both), NO_ENV)
    named_twice = LOCAL + '\n[bbs]\nname = "Old"\n'
    with pytest.raises(ValueError, match="BBS name is set twice"):
        identities(_parse(named_twice), NO_ENV)


def test_a_league_without_a_suffix_needs_a_default_client():
    config = LOCAL.replace('[clients.default]\nclient_id = "nonprod"\nclient_secret = "s0"\n'
                           'bbs_name = "SJ eqx-hl #1"\n', "")
    with pytest.raises(ValueError, match=r"\[leagues.IB.902\] use it"):
        identities(_parse(config), NO_ENV)
    # Without one, only the named clients
    only_named = config.replace("[leagues.IB.902]\nbbs_index = 2\n", "")
    assert list(identities(_parse(only_named), NO_ENV)) == ["sj1", "sj2"]


def test_the_environment_overrides_the_default_client_only():
    found = identities(_parse(LOCAL), {"HUB_CLIENT_ID": "from-env", "HUB_CLIENT_SECRET": "e"})
    assert found["default"].client_id == "from-env"
    assert found["sj1"].client_id == "sj_local_1"


# -- syncing against a hub ----------------------------------------------------------

def _local_config(tmp_path, url, extra=""):
    dirs = {}
    for name in ("d", "a", "b"):
        for kind in ("in", "out"):
            dirs[name + kind] = tmp_path / f"{name}_{kind}"
            dirs[name + kind].mkdir()
    path = tmp_path / "config.toml"
    path.write_text(f"""
[hub]
url = "{url}"

[clients.default]
client_id = "main_client"
client_secret = "main_secret"
bbs_name = "Main BBS"

[clients.sj1]
client_id = "sj_local_1"
client_secret = "secret1"
bbs_name = "SJ Local 1"

[clients.sj2]
client_id = "sj_local_2"
client_secret = "secret2"
bbs_name = "SJ Local 2"

[sync]
metrics_file = "{tmp_path / 'metrics.json'}"

[daemon]
sync_interval = 3600
maintenance_interval = 3600
recon_request = false

[leagues.BRE.777]
bbs_index = 2
inbound_dir = "{dirs['din']}"
outbound_dir = "{dirs['dout']}"

[leagues.BRE.555.sj1]
bbs_index = 2
inbound_dir = "{dirs['ain']}"
outbound_dir = "{dirs['aout']}"

[leagues.BRE.555.sj2]
bbs_index = 3
inbound_dir = "{dirs['bin']}"
outbound_dir = "{dirs['bout']}"
{extra}""")
    return str(path), dirs


def _register(storage):
    storage.add_client("main_client", "main_secret", "Main BBS",
                       [{"league_id": "777B", "bbs_index": 2}])
    storage.add_client("sj_local_1", "secret1", "SJ Local 1",
                       [{"league_id": "555B", "bbs_index": 2}])
    storage.add_client("sj_local_2", "secret2", "SJ Local 2",
                       [{"league_id": "555B", "bbs_index": 3}])


@pytest.mark.asyncio
async def test_one_sync_carries_a_packet_from_one_copy_to_the_other(
        mock_server_url, mock_storage, tmp_path):
    _register(mock_storage)
    config, dirs = _local_config(tmp_path, mock_server_url)
    (dirs["aout"] / "555B0203.001").write_bytes(b"from copy 2 to copy 3")
    tokens = {}

    client = NovaHubClient(config, token_cache=tokens)
    assert await client.run() == 0

    # sj1 sent it as BBS 2; sj2, later in the same pass, fetched it as BBS 3
    assert not (dirs["aout"] / "555B0203.001").exists()
    assert (dirs["bin"] / "555B0203.001").read_bytes() == b"from copy 2 to copy 3"
    metrics = json.loads((tmp_path / "metrics.json").read_text())
    assert metrics["leagues"]["BRE_555@sj1"]["uploaded"] == 1
    assert metrics["leagues"]["BRE_555@sj2"]["downloaded"] == 1
    assert metrics["leagues"]["BRE_555@sj2"]["client"] == "sj2"
    assert "client" not in metrics["leagues"]["BRE_777"]
    # A token each, kept for the next sync
    assert set(tokens) == {"default", "sj1", "sj2"}
    assert len({t["access_token"] for t in tokens.values()}) == 3


@pytest.mark.asyncio
async def test_a_client_the_hub_refuses_does_not_stop_the_others(
        mock_server_url, mock_storage, tmp_path):
    _register(mock_storage)
    mock_storage.clients["sj_local_1"]["secret"] = "changed on the hub"
    config, dirs = _local_config(tmp_path, mock_server_url)
    mock_storage.packets.clear()
    (dirs["bout"] / "555B0302.001").write_bytes(b"from copy 3")

    client = NovaHubClient(config)
    assert await client.run() == 1  # an error, for sj1
    assert not (dirs["bout"] / "555B0302.001").exists()  # sj2 still synced
    assert any("for sj1" in e["message"] for e in client.metrics["errors"])


@pytest.mark.asyncio
async def test_test_connection_checks_every_client(mock_server_url, mock_storage, tmp_path, capsys):
    _register(mock_storage)
    config, _ = _local_config(tmp_path, mock_server_url)
    assert await NovaHubClient(config).check_connection() == 0
    out = capsys.readouterr().out
    for client_id in ("main_client", "sj_local_1", "sj_local_2"):
        assert f"as {client_id}" in out
    assert out.count("Connection test passed.") == 3


@pytest.mark.asyncio
async def test_test_connection_compares_each_clients_own_bbs_name(
        mock_server_url, mock_storage, tmp_path, capsys):
    _register(mock_storage)
    mock_storage.clients["sj_local_2"]["bbs_name"] = "Someone Else"
    config, _ = _local_config(tmp_path, mock_server_url)
    await NovaHubClient(config).check_connection()
    out = capsys.readouterr().out
    assert "clients.sj2.bbs_name is 'SJ Local 2', but the hub has 'Someone Else'" in out
    assert out.count("WARNING") == 1


# -- maintenance and the daemon -----------------------------------------------------

def _with_games(config, tmp_path):
    text = Path(config).read_text()
    for section, folder in (("[leagues.BRE.555.sj1]", "bre_sj1"), ("[leagues.BRE.555.sj2]", "bre_sj2")):
        (tmp_path / folder).mkdir()
        text = text.replace(section + "\n", f'{section}\ngame_folder = "{tmp_path / folder}"\n')
    Path(config).write_text(text)
    return config


@pytest.mark.asyncio
async def test_each_copy_runs_its_own_maintenance_one_after_the_other(tmp_path, monkeypatch):
    config = _with_games(_local_config(tmp_path, "http://127.0.0.1:9")[0], tmp_path)
    runner = GameRunner(toml.load(config))
    ran = []

    async def run(game_type, league_id, league_config, timeout, identity=DEFAULT):
        ran.append((game_type, league_id, identity, Path(league_config["game_folder"]).name))
        return GameRunResult(success=True, game_type=game_type, league_id=league_id, command="x")

    monkeypatch.setattr(runner, "run_maintenance", run)
    results = await runner.run_all_maintenance()
    assert ran == [("BRE", "555", "sj1", "bre_sj1"), ("BRE", "555", "sj2", "bre_sj2")]
    assert set(results) == {"BRE_555@sj1", "BRE_555@sj2"}
    assert set(await runner.run_all_maintenance(only={"BRE_555@sj2"})) == {"BRE_555@sj2"}


def test_a_copys_run_log_names_its_client_and_is_pruned_like_any():
    assert RUN_LOG_NAME.fullmatch("BRE_555@sj1_20261231_101500.log")
    assert RUN_LOG_NAME.fullmatch("BRE_555_20261231_101500.log")
    assert not RUN_LOG_NAME.fullmatch("BRE_555@../x_20261231_101500.log")


def test_the_daemon_maintains_and_requests_recon_for_each_copy(tmp_path):
    config = _with_games(_local_config(tmp_path, "http://127.0.0.1:9")[0], tmp_path)
    Path(config).write_text(Path(config).read_text().replace("recon_request = false", "recon_request = true"))
    d = daemon_module.NovaDaemon(config)
    assert set(d._maintained()) == {"BRE_555@sj1", "BRE_555@sj2"}
    assert set(d._requesting()) == {"BRE_555@sj1", "BRE_555@sj2"}
    assert d._due_on_download({"BRE_555@sj2": {"downloaded": 1}, "BRE_777": {"downloaded": 1}}) \
        == {"BRE_555@sj2"}


@pytest.mark.asyncio
async def test_the_daemon_queues_recon_requests_as_each_copy(tmp_path, monkeypatch):
    config = _with_games(_local_config(tmp_path, "http://127.0.0.1:9")[0], tmp_path)
    Path(config).write_text(Path(config).read_text().replace("recon_request = false", "recon_request = true"))
    d = daemon_module.NovaDaemon(config)
    runs = []

    async def fake_run(game_type, league_id, league_config, timeout=300.0, args=None,
                       what="maintenance", identity=DEFAULT):
        runs.append((league_id, identity, what))
        return GameRunResult(success=True, game_type=game_type, league_id=league_id, command="")

    monkeypatch.setattr(d.game_runner, "run_maintenance", fake_run)
    await d._run_recon_requests()
    assert sorted(runs) == [("555", "sj1", "recon request"), ("555", "sj2", "recon request")]


def _quiet_daemon(config):
    d = daemon_module.NovaDaemon(config)
    d.logged = []
    d.log = lambda level, msg: d.logged.append((level, msg))
    return d


def _polls(d, *at):
    d.config["daemon"]["local_nudge_polls"] = list(at)


def _hub_answers(monkeypatch, *answers):
    """NovaHubClient.waiting returns these in turn, recording each ask."""
    asked = []
    queue = list(answers)

    async def waiting(self, copies):
        asked.append(sorted(league.key for league in copies))
        return queue.pop(0) if queue else []

    monkeypatch.setattr(daemon_module.NovaHubClient, "waiting", waiting)
    return asked


L555 = ("BRE", "555")


def _shared_config(tmp_path, url="http://127.0.0.1:9"):
    """_local_config plus a second shared league, 666B, played by sj1 and sj2."""
    config, dirs = _local_config(tmp_path, url)
    for name in ("sj1", "sj2"):
        for kind in ("in", "out"):
            (tmp_path / f"666{name}{kind}").mkdir()
    text = Path(config).read_text()
    text += "".join(f"""
[leagues.BRE.666.{name}]
enabled = true
bbs_index = {index}
inbound_dir = "{tmp_path / f'666{name}in'}"
outbound_dir = "{tmp_path / f'666{name}out'}"
sent_action = "delete"
""" for name, index in (("sj1", 2), ("sj2", 3)))
    Path(config).write_text(text)
    return config, dirs


@pytest.mark.asyncio
async def test_the_nudge_waits_for_the_hub_then_syncs_that_league(tmp_path, monkeypatch):
    """#120: the hub needs a few seconds to turn sj1's packet into one for
    sj2, so the daemon asks it a few times, then syncs 555B only."""
    d = _quiet_daemon(_local_config(tmp_path, "http://127.0.0.1:9")[0])
    _polls(d, 0.01, 0.02, 0.03)
    asked = _hub_answers(monkeypatch, [], ["BRE_555@sj2"])
    d._nudge({"BRE_555@sj1": {"uploaded": 1}})
    assert not d._sync_now.is_set()  # not before the hub has had its moment
    await d._pollers[L555]
    both = ["BRE_555@sj1", "BRE_555@sj2"]  # the sender's copy too: the hub answers it
    assert asked == [both, both]           # stopped at the packet
    assert d._sync_now.is_set()
    assert d._take_asked() == {"BRE_555@sj1", "BRE_555@sj2"}  # that league, no other
    assert d._nudge_started == {L555: 1}
    assert L555 not in d._pollers
    assert any("The hub has a packet for BRE_555@sj2" in msg for _, msg in d.logged)


@pytest.mark.asyncio
async def test_the_nudge_gives_up_after_its_last_poll(tmp_path, monkeypatch):
    d = _quiet_daemon(_local_config(tmp_path, "http://127.0.0.1:9")[0])
    _polls(d, 0.01, 0.02)
    asked = _hub_answers(monkeypatch)
    d._nudge({"BRE_555@sj2": {"uploaded": 1}})
    await d._pollers[L555]
    assert asked == [["BRE_555@sj1", "BRE_555@sj2"]] * 2
    assert not d._sync_now.is_set()
    assert any("the next sync fetches it" in msg for _, msg in d.logged)


@pytest.mark.asyncio
async def test_each_league_polls_on_its_own(tmp_path, monkeypatch):
    """Lime, on #123: leagues must not clonk together. Two shared leagues get
    a poller each; one finding its packet syncs only that league, and the
    other keeps asking for its own."""
    d = _quiet_daemon(_shared_config(tmp_path)[0])
    _polls(d, 0.01, 0.03)
    asked = []

    async def waiting(self, copies):
        keys = sorted(league.key for league in copies)
        asked.append(keys)
        return ["BRE_555@sj2"] if "BRE_555@sj2" in keys else []

    monkeypatch.setattr(daemon_module.NovaHubClient, "waiting", waiting)
    d._nudge({"BRE_555@sj1": {"uploaded": 1}, "BRE_666@sj2": {"uploaded": 1}})
    assert set(d._pollers) == {L555, ("BRE", "666")}
    await asyncio.gather(*d._pollers.values())
    assert d._take_asked() == {"BRE_555@sj1", "BRE_555@sj2"}
    assert asked.count(["BRE_666@sj1", "BRE_666@sj2"]) == 2   # 666B went on to its last poll
    assert asked.count(["BRE_555@sj1", "BRE_555@sj2"]) == 1   # 555B stopped at its packet


@pytest.mark.asyncio
async def test_a_sync_meanwhile_does_not_end_the_polls(tmp_path, monkeypatch):
    """#123 F3, F7: nothing ties what another sync fetched to the packet
    waited for, so the schedule runs on."""
    d = _quiet_daemon(_local_config(tmp_path, "http://127.0.0.1:9")[0])
    _polls(d, 0.02, 0.04)
    asked = _hub_answers(monkeypatch, [], ["BRE_555@sj2"])
    d._nudge({"BRE_555@sj1": {"uploaded": 1}})
    d.stats["sync_count"] += 1          # a sync that fetched something for sj2
    await d._pollers[L555]
    assert len(asked) == 2 and d._sync_now.is_set()


@pytest.mark.asyncio
async def test_polls_due_during_a_sync_wait_for_it_and_ask_once(tmp_path, monkeypatch):
    """#123 F4: a long game run must not use up the schedule unasked."""
    d = _quiet_daemon(_local_config(tmp_path, "http://127.0.0.1:9")[0])
    _polls(d, 0.01, 0.02, 0.03)
    asked = _hub_answers(monkeypatch)
    d._syncing = True
    d._sync_idle.clear()
    d._nudge({"BRE_555@sj1": {"uploaded": 1}})
    await asyncio.sleep(0.06)
    assert asked == []                 # nothing asked while the sync ran
    d._syncing = False
    d._sync_idle.set()
    await d._pollers[L555]
    assert len(asked) == 1             # one ask for the three that came due


@pytest.mark.asyncio
async def test_a_new_nudge_keeps_the_copies_the_last_one_waited_for(tmp_path, monkeypatch):
    """#123 F2, within one league"""
    d = _quiet_daemon(_local_config(tmp_path, "http://127.0.0.1:9")[0])
    _polls(d, 0.05)
    asked = _hub_answers(monkeypatch)
    d._nudge({"BRE_555@sj1": {"uploaded": 1}})   # waits for sj2
    first = d._pollers[L555]
    d._nudge({"BRE_555@sj2": {"uploaded": 1}})   # and now for sj1
    assert first.cancelling()
    await d._pollers[L555]
    assert asked == [["BRE_555@sj1", "BRE_555@sj2"]]


@pytest.mark.asyncio
async def test_the_nudge_fetches_a_reply_the_hub_publishes_later(
        mock_server_url, mock_storage, tmp_path):
    """#123 F6: the real daemon and mock hub, the reply appearing only after
    the daemon has started asking."""
    _register(mock_storage)
    config, dirs = _local_config(tmp_path, mock_server_url)
    d = _quiet_daemon(config)
    _polls(d, 0.02, 0.15, 0.3, 0.6)
    (dirs["aout"] / "555B0201.001").write_bytes(b"out")
    await d._run_sync()
    assert L555 in d._pollers
    reply = dict(mock_storage.packets[-1], id=mock_storage.next_packet_id, source="01",
                 dest="03", filename="555B0103.002", sequence=2, file_data=b"reply",
                 file_size=5, retrieved_at=None)
    mock_storage.next_packet_id += 1
    asyncio.get_running_loop().call_later(0.08, mock_storage.packets.append, reply)
    assert await d._wait(5)
    only = d._take_asked()
    assert only == {"BRE_555@sj1", "BRE_555@sj2"}
    await d._run_sync(only)
    assert (dirs["bin"] / "555B0103.002").read_bytes() == b"reply"
    assert L555 not in d._pollers      # the league's own sync asked for no more


@pytest.mark.asyncio
async def test_a_packet_found_during_another_leagues_sync_is_still_asked_for(
        tmp_path, monkeypatch):
    """#123 F9"""
    d = _quiet_daemon(_shared_config(tmp_path)[0])
    _polls(d, 0.01)
    _hub_answers(monkeypatch, ["BRE_666@sj2"])
    d._nudge({"BRE_666@sj1": {"uploaded": 1}})
    d._syncing = True                  # 555B's own sync, say, under way
    d.stats["sync_count"] += 1
    await d._pollers[("BRE", "666")]
    assert d._take_asked() == {"BRE_666@sj1", "BRE_666@sj2"}


@pytest.mark.asyncio
async def test_a_league_sync_takes_only_its_own_nudge_marker(tmp_path, monkeypatch):
    """#123 F10"""
    d = _quiet_daemon(_shared_config(tmp_path)[0])
    _polls(d)

    class Quiet:
        metrics = {"total_uploaded": 0, "total_downloaded": 0, "errors": [], "leagues": {}}

        async def run(self, locked=False, upload_only=False, only=None):
            return 0

    monkeypatch.setattr(d, "_client", lambda: Quiet())
    d._nudge_started = {L555: 1, ("BRE", "666"): 2}
    await d._run_sync({"BRE_555@sj1", "BRE_555@sj2"})
    assert d._nudge_started == {("BRE", "666"): 2}


@pytest.mark.asyncio
async def test_with_the_watch_the_reply_upload_leaves_a_fresh_packet(tmp_path, monkeypatch):
    """#123 F1: the pass after maintenance settles packets too."""
    d = _quiet_daemon(_local_config(tmp_path, "http://127.0.0.1:9")[0])
    d.config["daemon"].update(outbound_watch=True, outbound_settle=7)
    seen = []

    class Replies:
        metrics = {"total_uploaded": 0, "errors": [], "leagues": {}}
        outbound_settle = None

        async def run(self, locked=False, upload_only=False, only=None):
            seen.append((self.outbound_settle, upload_only, only))
            return 0

    monkeypatch.setattr(d, "_client", lambda: Replies())
    d.config["daemon"]["outbound_settle"] = 0.05
    await d._upload_replies(only={"BRE_555@sj1"})
    assert seen == [(0.05, True, {"BRE_555@sj1"})]


@pytest.mark.asyncio
async def test_a_nudged_leagues_fresh_reply_goes_in_the_same_pass(tmp_path, monkeypatch):
    """#123 F11: with the watch on, maintenance's reply waits out the settle
    time inside the nudged pass, so it is sent there (where the chain's limit
    holds) rather than by a later ordinary sync that would start it afresh."""
    d = _quiet_daemon(_local_config(tmp_path, "http://127.0.0.1:9")[0])
    d.config["daemon"].update(outbound_watch=True, outbound_settle=0.05)
    loop = asyncio.get_running_loop()
    start = loop.time()
    ran_at = []

    class Replies:
        metrics = {"total_uploaded": 1, "errors": [],
                   "leagues": {"BRE_555@sj2": {"uploaded": 1}}}
        outbound_settle = None

        async def run(self, locked=False, upload_only=False, only=None):
            ran_at.append(loop.time() - start)
            return 0

    monkeypatch.setattr(d, "_client", lambda: Replies())
    await d._upload_replies(nudged={L555: 5}, only={"BRE_555@sj2"})  # past the limit
    assert ran_at and ran_at[0] >= 0.05
    assert d._pollers == {}


@pytest.mark.asyncio
async def test_a_failed_poll_is_not_the_end(tmp_path, monkeypatch):
    d = _quiet_daemon(_local_config(tmp_path, "http://127.0.0.1:9")[0])
    _polls(d, 0.01, 0.02)
    calls = []

    async def waiting(self, copies):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("hub unreachable")
        return ["BRE_555@sj2"]

    monkeypatch.setattr(daemon_module.NovaHubClient, "waiting", waiting)
    d._nudge({"BRE_555@sj1": {"uploaded": 1}})
    await d._pollers[L555]
    assert d._sync_now.is_set()
    assert any(level == "WARNING" and "hub unreachable" in msg for level, msg in d.logged)


def test_no_polls_means_no_nudge(tmp_path):
    d = _quiet_daemon(_local_config(tmp_path, "http://127.0.0.1:9")[0])
    _polls(d)
    d._nudge({"BRE_555@sj1": {"uploaded": 1}})
    assert d._pollers == {}


def test_a_packet_in_a_league_no_other_client_plays_asks_for_nothing(tmp_path):
    d = _quiet_daemon(_local_config(tmp_path, "http://127.0.0.1:9")[0])
    d._nudge({"BRE_777": {"uploaded": 1}, "BRE_555@sj2": {"downloaded": 1}})
    assert d._pollers == {}


def _sends(d, monkeypatch, sent):
    class Sent:
        metrics = {"total_uploaded": len(sent), "total_downloaded": 0, "errors": [],
                   "leagues": sent}

        async def run(self, locked=False, upload_only=False, only=None):
            return 0

    monkeypatch.setattr(d, "_client", lambda: Sent())


@pytest.mark.asyncio
async def test_a_poller_started_sync_that_sends_polls_again(tmp_path, monkeypatch):
    """eqx-hl, 2027-01-01: sj1 answered the packet a poll fetched, and the
    hub's answer to that waited 8 minutes for the regular sync."""
    d = _quiet_daemon(_local_config(tmp_path, "http://127.0.0.1:9")[0])
    _polls(d, 0.01)
    asked = _hub_answers(monkeypatch, ["BRE_555@sj1"])
    _sends(d, monkeypatch, {"BRE_555@sj1": {"uploaded": 1}})
    d._nudge_started = {L555: 1}       # a poll asked for this sync
    await d._run_sync({"BRE_555@sj1", "BRE_555@sj2"})
    assert d._poll_hops == {L555: 1}
    await d._pollers[L555]
    assert asked == [["BRE_555@sj1", "BRE_555@sj2"]]   # the sender's own answer found
    assert d._nudge_started == {L555: 2}                # one further along the chain


@pytest.mark.asyncio
async def test_the_chain_of_polls_stops_at_local_nudge_hops(tmp_path, monkeypatch):
    d = _quiet_daemon(_shared_config(tmp_path)[0])
    d.config["daemon"]["local_nudge_hops"] = 2
    _polls(d, 0.01)
    _hub_answers(monkeypatch, ["BRE_555@sj2"])
    _sends(d, monkeypatch, {"BRE_555@sj1": {"uploaded": 1}, "BRE_666@sj1": {"uploaded": 1}})
    d._nudge_started = {L555: 3}       # third poll-asked sync in a row
    await d._run_sync({"BRE_555@sj1", "BRE_555@sj2"})
    assert set(d._pollers) == {("BRE", "666")}   # 555B's chain is over; 666B's is new
    await d._pollers[("BRE", "666")]
    assert d._nudge_started == {("BRE", "666"): 1}
    await d._run_sync()                # the next ordinary sync starts 555B afresh
    assert d._poll_hops.get(L555) == 0
    await asyncio.gather(*d._pollers.values())


@pytest.mark.asyncio
async def test_the_last_sync_of_a_chain_says_so(tmp_path, monkeypatch):
    d = _quiet_daemon(_local_config(tmp_path, "http://127.0.0.1:9")[0])
    d.config["daemon"]["local_nudge_hops"] = 0   # the one-hop rule of 0.11
    _polls(d, 0.01)
    _hub_answers(monkeypatch, ["BRE_555@sj2"])
    d._nudge({"BRE_555@sj1": {"uploaded": 1}})
    await d._pollers[L555]
    assert d._nudge_started == {L555: 1}
    assert any("local_nudge_hops' limit" in msg for _, msg in d.logged)


@pytest.mark.asyncio
async def test_a_packet_for_the_sender_alone_keeps_the_polls_for_the_others(
        tmp_path, monkeypatch):
    """PR #129 F1: sj1's own packet at the first poll; sj2's only at the
    second. The first find syncs the league, and the polls go on for sj2."""
    d = _quiet_daemon(_local_config(tmp_path, "http://127.0.0.1:9")[0])
    _polls(d, 0.01, 0.03)
    asked = _hub_answers(monkeypatch, ["BRE_555@sj1"], ["BRE_555@sj2"])
    d._nudge({"BRE_555@sj1": {"uploaded": 1}})
    poller = d._pollers[L555]
    await asyncio.sleep(0.02)
    assert d._take_asked() == {"BRE_555@sj1", "BRE_555@sj2"}   # the first find
    d._nudge_started.clear()           # that sync ran, and sent nothing
    await poller
    assert asked == [["BRE_555@sj1", "BRE_555@sj2"], ["BRE_555@sj2"]]
    assert d._take_asked() == {"BRE_555@sj1", "BRE_555@sj2"}   # and sj2's
    assert d._nudge_started == {L555: 2}                        # one hop on


@pytest.mark.asyncio
async def test_two_finds_before_the_sync_runs_are_one_hop(tmp_path, monkeypatch):
    """PR #129 F4: both finds come while the first sync waits its turn."""
    d = _quiet_daemon(_local_config(tmp_path, "http://127.0.0.1:9")[0])
    d.config["daemon"]["local_nudge_hops"] = 1
    _polls(d, 0.01, 0.02)
    asked = _hub_answers(monkeypatch, ["BRE_555@sj1"], ["BRE_555@sj2"])
    d._nudge({"BRE_555@sj1": {"uploaded": 1}})
    await d._pollers[L555]
    assert len(asked) == 2
    assert d._nudge_started == {L555: 1}    # one pending sync, still its first hop


@pytest.mark.asyncio
async def test_a_player_packet_in_a_poll_asked_sync_starts_the_chain_afresh(
        tmp_path, monkeypatch):
    """PR #129 F2: the watch and a poll at the chain's limit ask for one sync."""
    d, dirs = _watching(tmp_path)
    _polls(d, 0.01)
    _hub_answers(monkeypatch)
    _sends(d, monkeypatch, {"BRE_555@sj1": {"uploaded": 1}})
    (dirs["aout"] / "555B0201.001").write_bytes(b"x")
    d._outbound_ready()
    d._nudge_started = {L555: 5}       # a poll past the limit asked too
    d._ask({"BRE_555@sj1", "BRE_555@sj2"})
    assert await asyncio.wait_for(d._wait(30), timeout=10)
    await d._run_sync(d._take_asked())
    assert d._poll_hops == {L555: 0}   # the player's packet is polled for
    await d._pollers[L555]


@pytest.mark.asyncio
async def test_a_fresh_packet_restarts_a_long_chain(tmp_path, monkeypatch):
    d = _quiet_daemon(_local_config(tmp_path, "http://127.0.0.1:9")[0])
    _polls(d, 0.05)
    _hub_answers(monkeypatch)
    d._nudge({"BRE_555@sj1": {"uploaded": 1}}, chain={L555: 4})
    assert d._poll_hops == {L555: 4}
    d._nudge({"BRE_555@sj2": {"uploaded": 1}})    # a player's packet, from the watch
    assert d._poll_hops == {L555: 0}
    await d._pollers[L555]


@pytest.mark.asyncio
async def test_a_league_sync_leaves_the_other_leagues_alone(
        mock_server_url, mock_storage, tmp_path):
    _register(mock_storage)
    config, dirs = _local_config(tmp_path, mock_server_url)
    (dirs["aout"] / "555B0201.001").write_bytes(b"sj1")
    (dirs["dout"] / "777B0201.001").write_bytes(b"default")
    assert await NovaHubClient(config).run() == 0
    (dirs["dout"] / "777B0201.002").write_bytes(b"default again")
    (dirs["aout"] / "555B0201.002").write_bytes(b"sj1 again")
    client = NovaHubClient(config)
    assert await client.run(only={"BRE_555@sj1"}) == 0
    assert not (dirs["aout"] / "555B0201.002").exists()
    assert (dirs["dout"] / "777B0201.002").exists()      # not its turn
    metrics = json.loads((tmp_path / "metrics.json").read_text())
    assert metrics["leagues"]["BRE_555@sj1"]["uploaded"] == 1
    assert metrics["leagues"]["BRE_777"]["uploaded"] == 1  # the last whole sync's figure, kept
    assert "BRE_777" not in client.metrics["leagues"]      # but not as this run's (#123 F8)


@pytest.mark.asyncio
async def test_the_hub_is_asked_without_fetching_anything(
        mock_server_url, mock_storage, tmp_path):
    """NovaHubClient.waiting against the mock hub: it sees sj2's packet and
    leaves it for the sync to download."""
    _register(mock_storage)
    config, dirs = _local_config(tmp_path, mock_server_url)
    text = Path(config).read_text()
    # sj2 doesn't sync in this pass, so the packet waits at the hub for it
    Path(config).write_text(text.replace("[leagues.BRE.555.sj2]", "[leagues.BRE.555.sj2]\nenabled = false", 1))
    (dirs["aout"] / "555B0203.001").write_bytes(b"from copy 2 to copy 3")
    tokens = {}
    assert await NovaHubClient(config, token_cache=tokens).run() == 0
    Path(config).write_text(text)
    client = NovaHubClient(config, token_cache=tokens)
    copies = [lg for lg in leagues(client.config) if lg.section.startswith("leagues.BRE.555")]
    assert await client.waiting(copies) == ["BRE_555@sj2"]
    assert await client.waiting(copies) == ["BRE_555@sj2"]  # still unread
    assert await NovaHubClient(config, token_cache=tokens).run() == 0
    assert (dirs["bin"] / "555B0203.001").exists()


# -- outbound watch (#120) -------------------------------------------------------------

def _watching(tmp_path, settle=0):
    config, dirs = _local_config(tmp_path, "http://127.0.0.1:9")
    d = _quiet_daemon(config)
    d.config["daemon"].update(outbound_watch=True, outbound_settle=settle)
    return d, dirs


def test_a_new_outbound_packet_asks_for_a_sync_once(tmp_path):
    d, dirs = _watching(tmp_path)
    assert not d._outbound_ready()
    (dirs["aout"] / "555B0201.001").write_bytes(b"x")
    assert not d._outbound_ready()     # first seen: not yet known to be still
    assert d._outbound_ready() == {"BRE_555@sj1"}  # unchanged since: sync that league
    assert not d._outbound_ready()     # and only once
    assert any("555B0201.001: syncing BRE_555@sj1 now" in msg for _, msg in d.logged)


def test_a_packet_still_being_written_waits(tmp_path):
    d, dirs = _watching(tmp_path)
    packet = dirs["aout"] / "555B0201.001"
    packet.write_bytes(b"x")
    d._outbound_ready()
    packet.write_bytes(b"xy")          # grew since the last look
    assert not d._outbound_ready()
    assert d._outbound_ready()


def test_a_packet_newer_than_outbound_settle_waits(tmp_path):
    d, dirs = _watching(tmp_path, settle=60)
    (dirs["aout"] / "555B0201.001").write_bytes(b"x")
    d._outbound_ready()
    assert not d._outbound_ready()
    old = time.time() - 120
    os.utime(dirs["aout"] / "555B0201.001", (old, old))
    d._outbound_ready()
    assert d._outbound_ready()


def test_the_watch_ignores_what_is_not_a_packet_and_is_off_by_default(tmp_path):
    d, dirs = _watching(tmp_path)
    (dirs["aout"] / "notes.txt").write_bytes(b"x")
    d._outbound_ready()
    assert not d._outbound_ready()
    d.config["daemon"]["outbound_watch"] = False
    (dirs["aout"] / "555B0201.002").write_bytes(b"x")
    d._outbound_ready()
    assert not d._outbound_ready()
    (tmp_path / "b").mkdir()
    assert daemon_module.NovaDaemon(_local_config(tmp_path / "b", "http://x")[0]) \
        .config["daemon"]["outbound_watch"] is False


def test_a_sent_packet_of_the_same_name_counts_again(tmp_path):
    d, dirs = _watching(tmp_path)
    packet = dirs["aout"] / "555B0201.001"
    packet.write_bytes(b"x")
    d._outbound_ready()
    assert d._outbound_ready()
    packet.unlink()                    # the sync sent it
    d._outbound_ready()
    packet.write_bytes(b"x")
    d._outbound_ready()
    assert d._outbound_ready()


@pytest.mark.asyncio
async def test_the_wait_ends_for_a_new_outbound_packet(tmp_path):
    d, dirs = _watching(tmp_path)
    (dirs["aout"] / "555B0201.001").write_bytes(b"x")
    assert await asyncio.wait_for(d._wait(30), timeout=10)
    assert d._take_asked() == {"BRE_555@sj1"}


@pytest.mark.parametrize("line, message", [
    ("local_nudge_polls = [10, 5]", "local_nudge_polls"),
    ("local_nudge_polls = [0]", "local_nudge_polls"),
    ('local_nudge_polls = "5"', "local_nudge_polls"),
    ("local_nudge_hops = -1", "local_nudge_hops"),
    ("local_nudge_hops = 2.5", "local_nudge_hops"),
    ("local_nudge_hops = true", "local_nudge_hops"),
    ("outbound_watch = 1", "outbound_watch"),
    ("outbound_settle = -1", "outbound_settle"),
])
def test_bad_nudge_and_watch_settings_are_refused(tmp_path, line, message):
    config = _local_config(tmp_path, "http://127.0.0.1:9")[0]
    text = Path(config).read_text().replace("[daemon]\n", f"[daemon]\n{line}\n", 1)
    Path(config).write_text(text)
    with pytest.raises(ValueError, match=message):
        daemon_module.NovaDaemon(config)


# -- validation ---------------------------------------------------------------------

def _validate(tmp_path, extra=""):
    config, _ = _local_config(tmp_path, "https://hub.example", extra)
    validator = ClientValidator(config)
    return validator, validator.validate()


def test_a_local_league_config_validates(tmp_path):
    validator, ok = _validate(tmp_path)
    assert ok, [str(e) for e in validator.errors]


def test_two_copies_as_one_bbs_index_are_refused(tmp_path):
    config, _ = _local_config(tmp_path, "https://hub.example")
    Path(config).write_text(Path(config).read_text().replace("bbs_index = 3", "bbs_index = 2"))
    validator = ClientValidator(config)
    assert not validator.validate()
    assert any("are both BBS #2 of BRE 555" in str(e) for e in validator.errors)


def test_a_suffix_naming_no_client_is_reported(tmp_path):
    validator, ok = _validate(tmp_path, '[leagues.FE.556.sj9]\nbbs_index = 2\n')
    assert not ok
    assert any("names no client" in str(e) for e in validator.errors)


def test_two_copies_sharing_a_folder_are_reported_by_section(tmp_path):
    config, dirs = _local_config(tmp_path, "https://hub.example")
    Path(config).write_text(Path(config).read_text().replace(str(dirs["bin"]), str(dirs["ain"])))
    validator = ClientValidator(config)
    assert not validator.validate()
    assert any("BRE.555.sj1 (inbound_dir), BRE.555.sj2 (inbound_dir)" in str(e)
               for e in validator.errors)


def test_a_config_of_named_clients_only_needs_no_bbs_section(tmp_path):
    config, _ = _local_config(tmp_path, "https://hub.example")
    text = Path(config).read_text()
    start = text.index("[clients.default]")
    text = text[:start] + text[text.index("[clients.sj1]"):]
    start = text.index("[leagues.BRE.777]")
    text = text[:start] + text[text.index("[leagues.BRE.555.sj1]"):]
    Path(config).write_text(text)
    validator = ClientValidator(config)
    assert validator.validate(), [str(e) for e in validator.errors]



def test_the_default_in_hub_and_bbs_beside_named_clients():
    """As eqx-hl has it: the default client written the old way."""
    config = _parse("""
[hub]
url = "https://hub.example"
client_id = "sj_nonprod_1"
client_secret = "s0"

[clients.sj1]
bbs_name = "SJ eqx-hl Local #1"
client_id = "sj_local_1"
client_secret = "s1"

[bbs]
name = "SJ eqx-hl #1"

[leagues.IB.902]
bbs_index = 2

[leagues.BRE.013.sj1]
bbs_index = 2
""")
    found = identities(config, NO_ENV)
    assert [(i.name, i.client_id, i.bbs_name) for i in found.values()] == [
        ("default", "sj_nonprod_1", "SJ eqx-hl #1"), ("sj1", "sj_local_1", "SJ eqx-hl Local #1")]
    assert [lg.key for lg in leagues(config)] == ["IB_902", "BRE_013@sj1"]


# -- review fixes (#114) -------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_token_is_dropped_when_its_client_becomes_another_account(
        mock_server_url, mock_storage, tmp_path):
    _register(mock_storage)
    config, dirs = _local_config(tmp_path, mock_server_url)
    tokens = {}
    assert await NovaHubClient(config, token_cache=tokens).run() == 0
    before = tokens["sj1"]["access_token"]
    # sj1 and sj2 swap accounts, indexes and folders
    text = Path(config).read_text()
    text = (text.replace('"sj_local_1"', '"@1"').replace('"sj_local_2"', '"sj_local_1"')
            .replace('"@1"', '"sj_local_2"').replace('"secret1"', '"@s"')
            .replace('"secret2"', '"secret1"').replace('"@s"', '"secret2"'))
    Path(config).write_text(text)
    assert await NovaHubClient(config, token_cache=tokens).run() == 0
    assert tokens["sj1"]["access_token"] != before
    assert tokens["sj1"]["owner"] == (mock_server_url, "sj_local_2")


@pytest.mark.asyncio
async def test_a_folder_one_copy_cannot_read_does_not_stop_the_others(
        mock_server_url, mock_storage, tmp_path, monkeypatch):
    _register(mock_storage)
    config, dirs = _local_config(tmp_path, mock_server_url)
    (dirs["bout"] / "555B0302.001").write_bytes(b"from copy 3")
    real = NovaHubClient.upload_outbound

    async def upload(self, game_type, league_number, league_config):
        if self.identity == "sj1":
            raise PermissionError(13, "Permission denied", league_config["outbound_dir"])
        return await real(self, game_type, league_number, league_config)

    monkeypatch.setattr(NovaHubClient, "upload_outbound", upload)
    client = NovaHubClient(config)
    assert await client.run() == 1
    assert not (dirs["bout"] / "555B0302.001").exists()  # sj2 synced after it
    assert client.metrics["leagues"]["BRE_555@sj1"]["errors"] == 1
    [error] = client.metrics["errors"]
    assert "[leagues.BRE.555.sj1]" in error["message"] and error["client"] == "sj1"
    assert json.loads((tmp_path / "metrics.json").read_text())["total_uploaded"] == 1


@pytest.mark.asyncio
async def test_a_failed_listing_is_counted_against_its_own_copy(
        mock_server_url, mock_storage, tmp_path, monkeypatch):
    _register(mock_storage)
    config, _ = _local_config(tmp_path, mock_server_url)
    real = NovaHubClient._request

    async def request(self, method, path, *args, **kwargs):
        if self.identity == "sj1" and path.startswith("/leagues/555B/packets"):
            return 503, b"busy"
        return await real(self, method, path, *args, **kwargs)

    monkeypatch.setattr(NovaHubClient, "_request", request)
    client = NovaHubClient(config)
    assert await client.run() == 1
    assert client.metrics["leagues"]["BRE_555@sj1"]["errors"] == 1
    assert client.metrics["leagues"]["BRE_555@sj2"]["errors"] == 0
    assert [e.get("client") for e in client.metrics["errors"]] == ["sj1"]


@pytest.mark.asyncio
async def test_with_no_leagues_every_client_still_signs_in(
        mock_server_url, mock_storage, tmp_path):
    _register(mock_storage)
    mock_storage.clients["sj_local_2"]["secret"] = "changed on the hub"
    config, _ = _local_config(tmp_path, mock_server_url)
    text = Path(config).read_text()
    Path(config).write_text(text[:text.index("[leagues.BRE.777]")])
    client = NovaHubClient(config)
    assert await client.run() == 1
    assert client.metrics["errors"][-1]["message"] == "Failed to obtain OAuth token for sj2"
    assert {e["client"] for e in client.metrics["errors"]} == {"sj2"}


def test_the_daemon_follows_copies_added_to_its_config(tmp_path):
    config = _with_games(_local_config(tmp_path, "http://127.0.0.1:9")[0], tmp_path)
    text = Path(config).read_text()
    start = text.index("[leagues.BRE.555.sj2]")
    Path(config).write_text(text[:start])
    d = daemon_module.NovaDaemon(config)
    assert set(d._maintained()) == {"BRE_555@sj1"}
    Path(config).write_text(text)
    d._client()
    assert set(d._maintained()) == {"BRE_555@sj1", "BRE_555@sj2"}
    assert d.game_runner.config is d.config  # so maintenance sees it too
    # An edit the daemon would refuse at start changes nothing
    Path(config).write_text(text + "\nrecon_request = 1\n")
    with pytest.raises(ValueError, match="recon_request must be true or false"):
        d._client()
    assert set(d._maintained()) == {"BRE_555@sj1", "BRE_555@sj2"}


@pytest.mark.asyncio
async def test_the_nudge_knows_one_league_however_its_game_is_spelt(tmp_path):
    config = _local_config(tmp_path, "http://127.0.0.1:9")[0]
    Path(config).write_text(Path(config).read_text().replace("[leagues.BRE.555.sj2]", "[leagues.bre.555.sj2]"))
    d = _quiet_daemon(config)
    d._nudge({"bre_555@sj2": {"uploaded": 1}})
    assert set(d._pollers) == {L555}
    d._pollers[L555].cancel()


def test_a_list_for_a_bbs_index_is_reported_not_a_crash(tmp_path):
    config, _ = _local_config(tmp_path, "https://hub.example")
    Path(config).write_text(Path(config).read_text().replace("bbs_index = 3", "bbs_index = [3]"))
    validator = ClientValidator(config)
    assert not validator.validate()
    assert any("bbs_index" in str(e) for e in validator.errors)


def test_a_removed_copy_leaves_no_waiting_packets_behind(tmp_path):
    config = _with_games(_local_config(tmp_path, "http://127.0.0.1:9")[0], tmp_path)
    d = daemon_module.NovaDaemon(config)
    d._unprocessed = {"BRE_555@sj1": [], "BRE_555@sj2": ["555B0203.001"]}
    text = Path(config).read_text()
    Path(config).write_text(text[:text.index("[leagues.BRE.555.sj2]")])
    client = d._client()
    assert d._unprocessed == {"BRE_555@sj1": []}
    assert client.unprocessed is d._unprocessed


@pytest.mark.parametrize("line", ['client_id = ["board"]', "client_id = 7"])
def test_a_default_client_id_that_is_not_text_is_refused(line):
    config = _parse(f"""
[hub]
url = "https://hub.example"
[clients.default]
{line}
client_secret = "s"
""")
    with pytest.raises(ValueError, match=r"\[clients.default\]"):
        identities(config, NO_ENV)
