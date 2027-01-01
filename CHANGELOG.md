# Changelog

All notable changes to Nova Client are documented here.

Versions before 0.2.0 were never tagged; 0.2.0 was applied retroactively to the last
Python-only release, which is the code that had been running in production.

## [Unreleased]

## [0.11.2] — 2027-01-01

A local league's exchange keeps moving in seconds past the first answer, and the advice on a
BBS name that differs from the hub's no longer suggests a routing fault. Works against any
hub 0.11.1 did; the vendored spec is unchanged.

### Fixed

- **The local-league nudge stopped after one answer** (Python). When a poll found a packet
  and that league's sync sent the game's answer, nothing polled for the hub's reply to it,
  and the polls asked only about the other copies, though the hub answers the sender too.
  On eqx-hl the reply to sj1 then waited 8 minutes for the regular sync. Polls now cover
  every copy of the league, and a sync they asked for may poll again up to
  `[daemon] local_nudge_hops` times in a row (default 4).

- **`daemon.py --validate` passed `[daemon]` settings the daemon refuses** (Python). It now
  runs the daemon's own checks too, so the unit's `ExecStartPre` catches them before start.

- **Advice on a BBS name that differs from the hub's** (Python and PowerShell, #127).
  `--test-connection`, `-TestConnection` and `config.psd1.example` said the games need the
  names to match, or that a mismatch misroutes packets. BRE and FE route by index and
  FidoNet address. They now say the name is only a label and point at the index to check.

## [0.11.1] — 2027-01-01

A BBS name that differs from the game's nodes file no longer stops the daemon from
starting. 0.11.0's deploy stopped at eqx-hl on this, and no other board ever ran 0.11.0.
Works against any hub 0.11.0 did.

### Fixed

- **A BBS name unlike the nodes file stopped the daemon** (Python and PowerShell, #125). The
  name in the config has to match nothing the game goes by, and the nodes file comes from
  the hub, so a client renamed on the hub left the board's daemon refusing to start, and
  so unable to fetch the file that would fix it. It is now a warning. A wrong or missing
  index is still an error.

## [0.11.0] — 2027-01-01

A local league's copies now hear from each other within seconds: after one sends a packet,
the daemon asks the hub until the reply is there and syncs that league at once. An optional
outbound watch sends a packet as soon as a game writes it. Both work league by league. No
config change is needed, and the watch is off unless set. Python only (#113). Works
against any hub 0.10.0 did; the vendored spec is unchanged.

### Added

- **Outbound watch** (Python, #120). With `[daemon] outbound_watch = true` the daemon syncs
  as soon as a new packet appears in an `outbound_dir`, once it has not changed for
  `outbound_settle` seconds (default 3), rather than at the next `sync_interval`. It syncs
  that packet's league only, and a sync leaves any packet younger than that for the watch.
  A player's message goes to the hub within seconds. Off by default.

### Fixed

- **The local-league nudge came too early** (Python, #120). It synced again less than a
  second after a copy sent a packet, before the hub's game had turned it into packets for the
  other copies (about 6 seconds on the dev hub), so it never found them and they waited for
  the next sync. It now asks the hub at each of `[daemon] local_nudge_polls` (default 5, 10,
  20 and 40 seconds after sending) and syncs that league, no other, at the first packet for
  another copy. Each league has its own poller. `metrics.json` keeps the other leagues'
  figures from the last whole sync when only one league syncs.

## [0.10.0] — 2026-12-31

One config and one daemon can now run every copy of a local league: `[clients.<name>]`
gives each copy its own client ID, and `[leagues.BRE.013.sj1]` is that client's copy.
Existing configs need no change and mean what they did. Python only for now (#113).
Works against any hub 0.9.0 did; the vendored spec is unchanged.

### Added

- **Several clients in one config** (Python, #79). A local league is two copies of one
  league on one BBS, each a member of the hub under its own client ID. `[clients.<name>]`
  holds a client's `client_id`, `client_secret` and `bbs_name`, and `[leagues.BRE.013.sj1]`
  is client sj1's copy of 013B. One daemon signs in as each client in turn, with a token
  each, and runs every copy's maintenance one at a time, so a local league needs no extra
  unit and no `maintenance_lock`. A packet one copy sends another arrives in the same sync,
  or the daemon syncs once more straight away (a sync started that way never asks again).
  `--test-connection` checks every client. A copy is `BRE_013@sj1` in `metrics.json` and the
  logs. A config without `[clients]` means what it always did, and the default client may
  now also be written as `[clients.default]` (with `bbs_name` in place of `[bbs] name`); both
  at once is refused. The PowerShell clients don't read `[clients]` yet (#113).

### Removed

- **The deploy runner's files** (`deploy/ci/install.sh`, `config.yaml`,
  `act-runner.service`): since 0.9.0 releases deploy through common/deploy, and
  novahub-hl's runner is being retired (common/homelab#119). `deploy/ci/README.md`
  now says who may do what on the new route and how to add a board.

## [0.9.0] — 2026-12-30

Several daemons on one host now share the work: `maintenance_lock` makes their game runs
take turns, and `linux/nova-client@.service` runs one per client ID, for local leagues.
A sync can be asked for at once, with a signal or a file. Releases now deploy through
common/deploy. No config change is needed: every new setting is off unless set. Works
against any hub 0.8.0 did; the vendored spec is unchanged.

### Added

- **`[daemon] maintenance_lock`: daemons on one host can take turns** (Python, #78).
  Each daemon already runs its own leagues' games one at a time. Several daemons on one
  host would run theirs side by side, one dosemu each. That's the setup for a local
  league, where the BBS runs a copy of the game per client ID with a config and daemon
  for each. Point them all at the same file, e.g. `/run/lock/nova-maint.lock`, and game
  runs across the host go one at a time. A run that has to wait logs that it is waiting
  and how long it waited, and the wait doesn't count towards `maintenance_timeout`. Unset
  (the default), nothing changes. `--validate` checks the file can be opened for writing.
  A run that can't open it doesn't start, since running anyway would add the load the
  setting is there to cap.
- **Sync now** (#78): SIGUSR1 (`systemctl kill --kill-whom=main -s USR1 nova-client`), or touching
  `<config>.sync` next to the config, ends the daemon's wait and syncs at once.
  The file is deleted first, so one touch is one sync. Asks during a sync give
  one more sync after it, never two at once. Maintenance timing doesn't change.
- **`linux/nova-client@.service`** (#78), a template for running one daemon per
  client ID on a host (local leagues). `%i` names the config and the working
  directory, `/opt/nova-client/instances/%i/`. `linux/README.md` explains it,
  and warns that relative paths in a config follow the working directory, not
  the config file.

### Changed

- **Releases deploy through common/deploy** (common/homelab#119). The release
  workflow's `deploy` job no longer needs its own runner on novahub-hl: it starts
  common/deploy's deploy workflow and follows it. The boards, and the order they
  go in, are now in common/deploy's `services.json`, not the `NOVA_DEPLOY_HOSTS`
  variable. Nothing in the client itself changes.

### Fixed

- `--validate` on Python 3.14 and later: a game folder behind a folder the
  client's user can't enter was reported as "does not exist". From 3.14 Python
  can't tell those two apart, so unless the client runs as root the message now
  says "not found or not accessible" and asks you to check both (#88).

## [0.8.0] — 2026-12-16

Every board's recon now reaches the others daily (hub #273). The recon request is on by
default, so a board that upgrades starts sending it with no config change; set
`[daemon] recon_request = false` to opt out. Works against any hub 0.7.3 did; the vendored
spec is unchanged.

### Added
- **The daemon asks every board for a recon once a day** (Python and PowerShell, hub
  #273, #185). Each BRE and FE league runs `BRE REQUEST` / `FE REQUEST` every
  `recon_request_interval` minutes (default 1440), under the same locks as maintenance,
  and the next PLANETARY sends what it queued: a Recon Request, plus this board's own
  Recon Update and Config Update, to every board. Until now a board's recon reached the
  other boards only at a reset or, in FE, the 4-day Time Check; it answered other boards'
  requests only to the board that asked. So boards running this client went days without
  seeing each other in 015F, while eots and Tentacle, which request daily, stayed fresh.
  On by default; `[daemon] recon_request = false` turns it off, and a league's own
  `recon_request` overrides the daemon either way. The REQUEST run writes nothing itself;
  checked on scratch copies of both games.

## [0.7.3] — 2026-12-10

### Fixed
- **`--validate` names a folder it can't reach instead of crashing** (Python, #65). A
  `game_folder`, `inbound_dir` or `outbound_dir` under a folder the client's user may not
  enter (another user's home, say) made Python before 3.14 raise in the existence check,
  so validation ended in a traceback. It now reports that the directory cannot be checked,
  naming the league and the setting.
- **A timed-out or cancelled game run leaves no process behind** (Python, Linux and macOS,
  #32). The kill walked the process tree down from `script`, so a process under dosemu whose
  parent had already exited, reparented to init, was missed and could go on holding the game
  folder. It now also kills every process in the run's sessions, never the daemon's own, as
  nova-hub's runner does.

### Changed
- **A release tag now releases itself** (`.gitea/workflows/release.yml`,
  `deploy/ci/README.md`). Pushing `X.Y.Z` checks that the tests passed on the
  tagged commit, publishes the notes to gitea and GitHub, and deploys to the
  boards one at a time. Each board waits until the client is between syncs and
  game runs before restarting it, and rolls back if it does not stay up.
  Nothing in the client itself changes.
- `tools/release.sh` reads the notes from the tag rather than the working tree,
  and talks to GitHub's API with `GH_TOKEN` rather than through `gh`. When
  gitea or GitHub refuses, it prints why and what the token needs. Each side
  is tried even if the other fails, and the script exits 1 if either did, so
  the release run shows it.

### Dependencies
- Python requirements updated: python-dotenv 1.2.4, attrs 26.1.0, multidict 7.2.1,
  propcache 0.5.4, idna 3.20, aiohappyeyeballs 2.7.1, typing-extensions 4.16.0.

## [0.7.2] — 2026-12-09

Maintenance runs only where packets arrived. Works against any hub 0.7.1 did; the
vendored spec is nova-hub v0.14.0's, which adds only the validation error's `ctx` and
`input` fields.

### Fixed
- **Packets for one league no longer run maintenance in every league** (Python and
  PowerShell, #64). When a sync downloaded anything, the daemon ran every league set to
  run on download, whichever league the packets were for. On a board that also plays
  Immortal Barons a broadcast arrives nearly every sync, so bbs11 ran each of its four
  BRE and FE leagues about 550 times a day, writing a log each time (69,753 logs, 458 MB
  in 30 days). Now only the leagues that received packets run; the rest wait for their
  schedule, which is reset only when every league has run.

## [0.7.1] — 2026-11-12

Game runs can be seen from outside the daemon. Works against any hub 0.7.0 did; the
vendored spec is nova-hub v0.13.1's, unchanged but for its version.

### Added
- **Game runs hold `NOVARUN.LCK` in the game folder** (Python, Linux and macOS): an
  exclusive `flock` for the length of each run, so programs outside the daemon can tell the
  game is busy with nova. The per-folder asyncio lock that queues the daemon's own runs is
  invisible to anything else, and BRE and FE take `INUSE.FLG` for maintenance just as they do
  for a player, so a BBS couldn't tell the two apart. eqx uses it to tell a caller "turn
  maintenance is running, one moment" and wait, instead of BRE's bare "in use". The lock is
  taken blocking, in a thread: an outside check holds it (shared) for only a moment. A folder
  it can't be created in is logged and the run goes ahead. Windows is unchanged.

### Changed
- Runtime dependencies: aiohttp 3.14.5 and yarl 1.25.1 (from 3.14.3 and 1.22.0).

## [0.7.0] — 2026-11-01

Game logs stop piling up. Works against any hub 0.6.0 did; the vendored spec is
nova-hub v0.11.0's, unchanged but for its version.

### Added
- **The daemon ages out its game logs** (Python). Every game run writes a log
  of its own in `log_dir`, which nothing ever deleted: eclipse had 27,816 of them
  (163 MB) after three months. Logs older than `daemon.log_days` (default 30; 0
  keeps them all) are deleted after maintenance, checked at most once an hour.
  Only a name this client gives a run's log is touched (`BRE_015_<stamp>.log`:
  a game it plays, a league number, the run's time), so a league dropped from
  the config still ages out. Files it can't delete are reported in
  one warning. The PowerShell client writes no per-run logs, so has nothing to
  prune.

## [0.6.0] — 2026-10-30

Immortal Barons leagues, both clients. Needs nova-hub 0.10.0 or later for an IB league;
BRE and FE leagues work against any hub they did before.

### Upgrading

Nothing to do for BRE and FE leagues: no dependency, config or unit changes. An IB league
needs its `[leagues.IB.<n>]` section (see `config.toml.example`) and, usually,
`run_maintenance_on_download = false` in it. Check the config with `daemon.py --validate`.

### Added

- **Immortal Barons** (`[leagues.IB.<n>]`, `Game = 'IB'`), nova-hub #100:
  - Its packets, `L555-2-<seq>-1.brp`, upload and download beside BRE and FE. A broadcast
    (destination 0) is uploaded once; the hub hands it to every board.
  - The hub's roster, `IBNODES.<n>`, is installed as `ibnodes.dat` in the game folder, IB's
    data directory: IB reads it there and won't exchange packets without one. Only where
    there is none: IB keeps the file current itself from the Coordinator's signed roster,
    so an existing one is left alone (from andy5995's lime-red/nova-client#1).
  - A `.brp` in outbound that is not named as this board's packet gets a warning: IB names
    one without node numbers until it has a roster (also from andy5995's #1).
  - The League Coordinator's public key, which IB needs before it accepts the league's
    signed rules and roster, is fetched from the hub (`GET .../coordinator-key`) and
    recorded as `coord.pub` in the game folder, as `immortal-barons -coord-key` would. Only
    where there is none: an existing key is never replaced. Validation warns until it is there.
  - IB never reuses a packet name, so one already in inbound is never replaced (the same
    bytes count as delivered; different bytes are kept and logged), and IB packets in the
    sent archive are deleted after `sync.archive_days` / `Sync.ArchiveDays` (default 30;
    0 keeps them).
  - Maintenance runs IB directly, on Linux too: `runner = "native"`, default arguments
    `-maint -data <game_folder>`. A non-zero exit, as IB gives after a new transport fault,
    fails the run with IB's last lines; the Linux log is in `log_dir`.
  - Validation knows IB: `ibnodes.dat` with its optional key line, no HOST-line warning,
    and a `game_command` that has to exist.
  - `run_maintenance_on_download` / `RunMaintenanceOnDownload` can be set per league,
    overriding `[daemon]`'s / `Daemon`'s. IB sends packets on every run and the hub answers each upload, so an IB
    league that runs on every download keeps a packet going round with the hub every
    sync; set it to `false` there and its packets wait for the scheduled run. Leagues
    left out of a download's run keep their schedule, which such a run no longer resets.

### Changed

- `openapi/service-api.json` is regenerated from nova-hub v0.10.0, and the mock hub follows it: league ids ending `I`, IB names, a row per
  board for a broadcast, 409 for a different packet under a used name, and `expires_in`.

## [0.5.0] — 2026-10-28

Linux nodes whose BBS runs its games from a redirected DOS drive can now run maintenance.

### Upgrading

Nothing to do unless you need the new setting: no dependency, config or unit changes. On
Linux, rebuild nothing; check the config with `daemon.py --validate` after pulling, as usual.

### Added

- `[daemon] dosemu_drives` (Linux): DOS drives mapped with lredir for maintenance runs, for
  games set up on a redirected drive such as an `M:` holding the BBS tree. Their config files
  keep those drive paths, so PLANETARY run from `drive_c` alone can't find its own files.
  `--validate` checks the letters and that each directory exists.

## [0.4.0] — 2026-10-26

The review release. Downloads survive a 502 or a full disk, a daemon keeps one token and
shares nothing with a hand-run client, a hung game is killed whole, and the PowerShell
client's first nodelist reaches the game. Both daemons now say when a game leaves packets
unprocessed in inbound.

### Upgrading

**Python dependencies come from the lock.** aiohttp moves to 3.14.3. Python itself doesn't
change: 3.12 or later, as before. From the repo root, with the daemon stopped:

```bash
mv .venv .venv-0.3.0                # keep it for a rollback
uv sync --no-dev --frozen           # or: pip install -r python/requirements.txt
cd python && ../.venv/bin/python daemon.py --validate --config config.toml
```

Keep the old venv until the new one has run for a while. To go back, put it back. Rebuilding
0.3.0's from its `requirements.txt` asks for aiohttp 3.10.0, which has no wheels for Python
3.13 and fails to build without a compiler.

Validate before restarting. An unknown `sync.sent_action` and a malformed `bbs_index` are now
refused at start, and a game command containing a character the shell would act on is not run.

Stop the daemon between maintenance runs. Its stop timeout is shorter than a PLANETARY run.

The daemon now keeps a lock file beside its config (`config.toml.lock`), so the account it runs
as must be able to write that folder. An installed systemd unit needs no change; the one in
`linux/` assumes `/opt/nova-client` and a `nova` user, so don't copy it over a working one.

**PowerShell:** pull and restart. Re-running `Install-NovaClientTask.ps1` is optional; it now
warns if ordinary users can change what the SYSTEM task runs.

### Fixed (PowerShell client)

- **The bootstrap nodelist went where the game never looked.** A node with no nodelist fetched
  `BRNODES.<league>` into the game folder, then counted that file as having one, so the game
  never took it in and it was never fetched again. It now goes in the inbound folder, where a
  nodelist the hub sends as a packet lands. A node counts as having a nodelist when the game's
  `brnodes.dat` / `fenodes.dat` exists, or one is waiting in inbound.
- **On a FIPS-mode Windows host, the client could not start.** The single-instance check
  hashed the config path with MD5, which .NET Framework refuses there. It uses SHA256.
- **`-Once` could run alongside the scheduled task.** The task, as SYSTEM, creates its mutex
  with security an ordinary account cannot open, and the client then fell back to a mutex of
  its own. It now says another instance is running under another account, and exits 3.
- **Windows PowerShell 5.1 turned TLS 1.3 off and TLS 1.1 on.** Where .NET leaves the choice
  to Windows, so does the client; otherwise TLS 1.2 is added and SSL 3, TLS 1.0 and 1.1 are
  removed.
- `-Validate` read the nodes file by blank lines, so a blank city split an entry in two; it now
  reads fixed six-line records, as the hub and the Python client do.
- A maintenance run that failed was not counted in the daemon's errors.
- A packet name with a trailing newline passed the name check.

### Added (PowerShell client)

- `-Validate` warns about a nodes-file index line that is not a number, and about nodes no
  `HOST` line routes through the hub (#19).
- `GameCommand` and `MaintenanceArgs` holding `& | < > ^ % "` or a line break are refused, by
  `-Validate` and by maintenance.
- After the maintenance that new packets trigger, the daemon uploads the replies at once.
- `Install-NovaClientTask.ps1` warns when the task runs as SYSTEM and Everyone, Users,
  Authenticated Users or INTERACTIVE can change the launcher, the shared script, the config or
  a game folder: any of them could run code as SYSTEM.

### Fixed (Python client)

- **A download interrupted by a 502, 503 or a full disk could lose the packet.** The hub
  counts a packet delivered once it has sent it, but the client gave up on any non-200 reply
  at once and wrote straight into the inbound directory. Requests now retry 408, 429 (waiting
  the hub's `Retry-After`) and 5xx as well as dropped connections, up to `sync.max_retries`.
  Packets are written to `.part` and renamed into place, and a reply over 10 MB is refused.
- **The daemon fetched a new token every sync cycle** (#20). It now keeps one until the hub's
  `expires_in` is near or the hub refuses it, and a refused token is replaced and the request
  retried once, in `client.py` too.
- **Archiving a sent packet whose name was already in `archive_dir` crashed the sync on
  Windows**, before it downloaded anything, and every later sync sent the packet again.
  Sequence numbers wrap and restart after a game reset, so this was a matter of time. The
  archive is overwritten, a different drive works, and a failure to tidy up a sent packet is
  logged without stopping the sync.
- **On Windows, a maintenance timeout could hang the daemon for good** (#22). Killing
  `cmd.exe` left the game running with the output pipe open, and Python waited on it. The
  whole process tree is killed. A game folder with a space in it is quoted.
- **On Linux, a timeout or shutdown left dosemu running.** script(1) puts dosemu in a session
  of its own, so killing script never reached it. The whole tree is killed now.
- `[leagues.bre.555]` was treated as Falcon's Eye, and `bbs_index = true` as BBS 1. A
  trailing slash on `hub.url` made every request 404, and an empty `HUB_CLIENT_ID` in the
  environment overrode the config. A packet name with a trailing newline passed the name
  check.
- `python validator.py`, as the README says to run it, did nothing and exited 0.

### Added (Python client)

- `client.py` and the daemon take a lock beside the config (`config.toml.lock`), so a
  hand-run sync cannot run alongside the daemon's. The daemon waits; `client.py` exits 1.
- After the maintenance that new packets trigger, the daemon uploads the replies at once
  rather than at the next sync.
- `daemon.enabled = false` is honoured: the daemon starts and waits, without syncing.
  (Exiting would only have been restarted by systemd.)
- The validator checks `[hub]`, `sync.sent_action`, the game type and `bbs_index`, as
  `client.py` does. It warns about nodes no `HOST` line routes through the hub (#19). It
  refuses game commands, arguments or DOS paths with `& | < > ^ % "` or a line break, and so
  does the daemon.

### Changed (Python client)

- A missing `brnodes.dat` / `fenodes.dat` is a warning rather than an error, as it is in the
  PowerShell client. A new node has none until it has processed the hub's first nodelist, and
  the error stopped the systemd unit starting, so it never fetched one.
- An unknown `sync.sent_action` is refused at start. It used to leave every packet in
  outbound, to be sent again each sync.
- **aiohttp 3.10.0 → 3.14.3**, the version the hub runs. 3.10.0 has no wheels for Python
  3.13 or later, so pip there tried to build it from source and failed without a compiler.
  It also picks up the aiohttp security fixes since 3.10.0. A pip install gets it from
  `python/requirements.txt`; `uv sync --no-dev` from `uv.lock`. (#27)

### Changed

- **Python dependencies are locked with uv.** `pyproject.toml` at the repo root lists
  them, `uv.lock` holds the exact versions, and `uv sync --no-dev` builds `.venv` at the
  repo root, where `linux/nova-client.service` already expected it. `python/requirements.txt`
  is now exported from the lock with every indirect dependency pinned, so a pip install
  gets exactly what CI tested. `python/requirements-dev.txt` is gone: the test
  dependencies are the lock's dev group (`uv sync`). No version changed.

### Added

- **What maintenance left in inbound is reported** (both clients, #15). After each maintenance
  run the daemon lists any packet or nodelist still in a league's inbound, which the game
  should have taken in, as a WARNING naming the files. It also writes them to metrics.json as
  `unprocessed` (by league) and `total_unprocessed`. A game that can't see its inbound folder,
  or won't read a packet, used to show nothing at all. A `-Once` / one-shot sync runs no
  maintenance and leaves both fields out.
- **Connection test**: `client.py --test-connection` and `-TestConnection`. Signs in to the
  hub, says "Authenticated Successfully" or why not (unreachable, wrong ID or secret, rate
  limited), then compares each league and BBS index in the config with what the hub has for
  this BBS (the hub's new `GET /service/api/v1/me`). A wrong index or a league the BBS is not
  in fails; a league missing from the config, or a `bbs.name` that differs from the hub's,
  warns. Syncs nothing. Against an older hub without `/me` it signs in and skips the league
  check.
- MIT licence, and `tools/release.sh` to publish a tag's CHANGELOG section as a release.
- `openapi/service-api.json`, the hub's Service API spec, generated by the hub's
  `export_openapi.py`. CI checks the mock hub both client suites run against has the same
  routes and returns bodies of the shape the spec gives, so a mock that drifts from the hub
  fails here rather than on a live node.

### Changed

- A config with no leagues is valid: a BBS that has claimed its credentials but is not in a
  league yet can sign in. `--validate` and `-Validate` warn instead of failing, and a sync
  signs in, logs "No leagues configured; nothing to sync" and exits 0.
- A successful sign-in logs "Authenticated Successfully" (was "OAuth token obtained").
- Upgrade steps live in the release notes (CHANGELOG.md and the Releases page) instead of
  the README. The 0.3.0 steps moved into its entry.
- The systemd unit and `linux/README.md` assume a checkout at `/opt/nova-client`, run as a
  user called `nova`, instead of one person's home directory. Adjust both to your install.

### Fixed

- Python: a config with no `[leagues]` section crashed with a KeyError straight after
  signing in.

## [0.3.0] — 2026-08-06

Nova Client becomes multi-language. The Python client is unchanged in behaviour but has
moved; a PowerShell client is added for Windows nodes that would rather not install Python.

### Upgrading

**The Python client moved into `python/`.** Nothing about how it works changed, but paths did.
After pulling this release, update wherever you launch it from:

| | Before | After |
|---|---|---|
| systemd | `WorkingDirectory=/opt/nova-client` | `WorkingDirectory=/opt/nova-client/python` |
| Windows | `cd C:\BBS\nova-client` | `cd C:\BBS\nova-client\python` |
| CI / scripts | `pytest` at the repo root | `cd python && pytest` |
| Config | `config.toml` at the repo root | `python/config.toml` |

The paths assume a checkout at `/opt/nova-client`; use wherever yours is.

Move your config with the code — it belongs next to the client that reads it, which is where
`client.py --validate` looks by default:

```bash
mv /opt/nova-client/config.toml /opt/nova-client/python/
```

[`linux/nova-client.service`](linux/nova-client.service) still passes it by absolute path, so a
wrong `WorkingDirectory` fails loudly rather than quietly loading a different file.

Pull, update the path, restart, in that order. A node that pulls while its service is running
will keep working until the next restart, but do not leave it in that state.

### Added

- **PowerShell client** (`powershell/`), Windows only, in two variants:
  - `NovaClient-WinPS5.ps1` for Windows PowerShell 5.1 — needs nothing installed.
  - `NovaClient-PS7.ps1` for PowerShell 7+.

  Full parity with the Python client: one-shot sync, continuous daemon with independent sync
  and maintenance schedules, game maintenance, and configuration validation.

  Each of those files holds only its own HTTP layer — the one place 5.1 and 7 genuinely
  differ. Everything else lives once in `NovaClient.Common.ps1`, dot-sourced by both, so
  **the whole `powershell/` folder must be deployed together**; a launcher alone exits 2 with
  an explanation. `NovaClient.Common.ps1` is held to Windows PowerShell 5.1 syntax, enforced
  in CI by PSScriptAnalyzer's `PSUseCompatibleSyntax`; the file documents how to fork it if
  that ever stops being possible.
- **Nodelist handling (PowerShell).** The client no longer polls `GET .../nodelist` on every
  sync. The hub queues a regenerated nodelist as an ordinary packet addressed to each member
  BBS, so it already arrives through the normal unread-packet flow — which is the point of
  that design, since a nodelist changes once or twice a year. New `Sync.NodelistCheck`:

  - `'bootstrap'` (default) — fetch directly only when this node has no nodelist at all, so
    a newly registered node is not blind until the next hub-side regeneration.
  - `'always'` — poll every sync. Sends `If-None-Match` and expects a `304`; against a hub
    without conditional support it falls back to comparing bytes, so an unchanged nodelist is
    still never rewritten and never logged at INFO. The ETag lives in `nodelist-etags.json`
    beside `metrics.json`, deliberately not in the game folder.
  - `'never'` — rely purely on the packet queue.
- **Fixed: the daemon re-authenticated and reprinted its banner every cycle (PowerShell).**
  `Invoke-NovaSync` passed `-Force` to the token fetch, so the cache existed but nothing ever
  hit it — a token good for 24 hours was refetched every two minutes, exactly the behaviour
  the cache was added to avoid. The startup banner lived in the sync pass too, so a daemon
  reintroduced itself every cycle and the log read like a series of restarts. The banner now
  prints once per process.
- **Fixed: `-Daemon` threw on every cycle before maintenance had run once (PowerShell).** The
  sleep calculation used `[Math]::Max(1, $wait)`, and until `$lastMaintenance` was set it was
  about -6.4e10 — correct, meaning "long overdue", but the literal `1` selected the `Int32`
  overload and the conversion threw. The daemon's own error handling caught it, so packets kept
  moving and only an error line every cycle gave it away. Clamped with plain comparisons now,
  keeping everything `[double]` until one cast at the end.
- **Fixed: nodes.dat entries with `HOST` routing were rejected (Python) or silently dropped
  (PowerShell).** The index line may read `1 HOST 2 3 4`, which is how the hub writes its own
  entry — so every real nodelist has one. `nova-hub`'s parser has always handled it; neither
  client did. Python failed the whole file, blocking `--validate` on a live node; PowerShell
  skipped the entry with no message at all, which is why it looked fine. Both now take the
  first token, and Python records the routing targets like the hub does.
- **Fixed: Linux maintenance never ran — `script(1)` died before dosemu started (Python).**
  `dosemu_config_dir` and `log_dir` default to `./...`, relative to the daemon's working
  directory, but the subprocess runs with `cwd=game_folder` because BRE/FE must start from
  their own directory. So `script` looked for `logs/` *inside the game folder*, failed with
  `cannot open logs/...: No such file or directory`, and exited 1 — instantly, and with no log
  to explain it. All three paths are resolved to absolute now.
- **Maintenance failures now say why (Python).** `script(1)`'s output was captured and then
  discarded, so a failed run reported only `Exit code: 1` — with no log to consult, because
  being unable to write the log was often the failure itself. The error now carries script's
  own stderr (or the tail of the transcript), names the transcript path, and flags a
  suspiciously small transcript as dosemu never having booted. Collapsed to a single line,
  since journald splits on newlines. The daemon already forwards this to the journal.
- **UNC path rejection (PowerShell).** `-Validate` now fails a `GameFolder` under `\\server\share`
  and warns for inbound/outbound directories. BRE and FE are DOS programs and DOS has no
  concept of UNC, so the game cannot run from one however happily PowerShell reads it. This
  also corrects the Scheduled Task guidance, which previously suggested UNC as the workaround
  for SYSTEM not seeing mapped drives — the fix is to run the task as an account that has the
  drive mapped, or to keep the game local.
- `config.psd1` configuration format for the PowerShell client — a PowerShell data file, read
  with `Import-PowerShellDataFile` so it cannot execute code. Single-quoted strings mean
  Windows paths need no backslash escaping.
- `Install-NovaClientTask.ps1` — registers the daemon as a Windows Scheduled Task that starts
  at boot, restarts on failure, and has no execution time limit.
- Pester test suite (`powershell/tests/`) that drives the real scripts against the existing
  Python mock hub, so both implementations are held to one definition of the API.
- `linux/nova-client.service` — a systemd unit for the Python daemon.
- `VERSION`, `python/_version.py` and `$Script:NovaClientVersion`, all reporting `0.3.0` and
  feeding a `User-Agent` (`nova-client-py/0.3.0`, `nova-client-ps/0.3.0`) so the hub's logs
  identify which implementation a node runs.
- CI now lints the PowerShell with PSScriptAnalyzer and runs Pester alongside pytest.

### Changed

- **Repository restructured.** The Python client moved from the repository root into
  `python/`; `sync_and_process.sh.example` moved into `linux/`. Deployments must update
  their working directory: see **Upgrading** below.
- The Python client now sets an explicit HTTP timeout (`sync.timeout_seconds`, default 120)
  instead of inheriting aiohttp's five-minute default.
- `.gitignore`: `outound/` was a typo and never matched `outbound/`. Also now ignores
  `config_*.toml`, `config.psd1`, `sent/`, `logs/` and `*.part`.

### Removed

- `run_nova_cycle.ps1`, an uncommitted pre-daemon PowerShell orchestrator. Superseded by
  daemon mode, and it assigned to `$matches` — a variable PowerShell's `-match` operator
  silently overwrites — so its config parsing read the wrong capture group.

### PowerShell client differences from the Python client

These are deliberate improvements, not translation drift:

- **Atomic downloads.** Packets are written to `<name>.part` and renamed into place only once
  complete. The Python client writes directly, so a crash mid-write can leave a truncated
  packet that the game then treats as real data.
- **Token caching and refresh.** The token is reused across sync cycles and refreshed a minute
  before expiry, or once on a `401`. The Python daemon re-authenticates every cycle.
- **Retries cover more.** Transport failures, `5xx` and `429` are retried; `4xx` are not,
  because they are configuration errors that will fail identically forever. The Python client
  retries only transport exceptions, so a `502` from a restarting hub fails the whole packet.
- **Single-instance guard.** A named mutex per config file. Two Python daemons on one config
  will both claim the same packets and both run the game in the same folder.
- **Process-tree kill on maintenance timeout** (`taskkill /T /F`). Killing only `cmd.exe`
  leaves the game running with its data files open.

## [0.2.0] — 2026-02-01

Retroactive tag for the last Python-only release. `main` had never been updated to include
any of this — it was all sitting on `dev` while production ran it.

### Added

- **Daemon mode** (`daemon.py`) — continuous operation with independent sync and maintenance
  schedules, immediate maintenance on packet arrival, and graceful shutdown.
- **Game runner** (`game_runner.py`) — BRE/FE execution, native on Windows and via dosemu on
  Linux, with per-game-folder locking so two runs cannot overlap in one directory.
- Mock hub server and integration test suite; unit tests and the Gitea Actions workflow.
- Configuration validator (`validator.py`) — checks directories, cross-checks `nodes.dat`
  against the configured BBS index and name, and flags directories shared between leagues.

### Fixed

- **Path traversal and filename injection** — `sanitize_filename()` is now applied at every
  point where a filename becomes part of a path or a URL, including filenames returned by the
  server.
- `BRNODES.xxx` / `FENODES.xxx` added to the filename allowlist; nodelist downloads had been
  failing validation.
- Windows game execution: `CREATE_NO_WINDOW` removed and the call routed through the shell.
  DOS console programs need a real console; without one they fail with `WinError 87`.
- Streaming upload with a 10 MiB limit — packets are no longer read wholly into memory.

## [0.1.0] — 2026-01-11

Initial release. One-shot sync, OAuth2 client credentials, multi-league support.
