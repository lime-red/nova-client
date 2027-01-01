# Nova Client — Python

Async Python client for syncing packets with Nova Hub. Supports one-shot syncs and continuous daemon operation with automatic game maintenance.

> This is one of two implementations — see the [repository README](../README.md) for the
> PowerShell client, which is the better choice on a Windows node with no Python installed.
> For running this as a service on Linux, see [`../linux/`](../linux/).

## Features

- **OAuth2 Authentication**: Secure client credentials flow
- **One-Shot Sync**: Run once via cron or manual execution
- **Daemon Mode**: Continuous operation with scheduled sync and maintenance
- **Cross-Platform Game Execution**: Windows native or Linux via dosemu
- **Multi-League Support**: Handle multiple BRE, FE and Immortal Barons leagues simultaneously
- **Configuration Validation**: Verify directories, nodes.dat files, and BBS index consistency
- **Metrics Tracking**: JSON metrics output for monitoring

## Requirements

- Python 3.12+
- aiohttp, toml, python-dotenv

## Installation

```bash
# From the repo root: .venv there, with exactly the versions in uv.lock
cd nova-client
uv sync --no-dev

# Or with pip (python/requirements.txt is exported from uv.lock)
python -m venv .venv
.venv/bin/pip install -r python/requirements.txt   # .venv\Scripts\pip on Windows
```

## Configuration

Copy the example configuration and edit:

```bash
cp config.toml.example config.toml
```

### Hub Connection

```toml
[hub]
url = "https://hub.example.com"
client_id = "your_client_id"      # Get from hub admin
client_secret = "your_secret"     # Get from hub admin

[bbs]
name = "My BBS"
```

Credentials can also be set via environment variables:
- `HUB_CLIENT_ID`
- `HUB_CLIENT_SECRET`

### Several clients in one config (local leagues)

A local league is two or more copies of one league on one BBS, each a member of the hub
under its own client ID. One config, and one daemon, can sign in as each of them (#79):

```toml
[hub]
url = "https://hub.example.com"

[clients.default]                 # or client_id/client_secret in [hub] and [bbs] name,
client_id = "sj_nonprod_1"        # as above
client_secret = "..."
bbs_name = "SJ eqx-hl #1"

[clients.sj1]
client_id = "sj_local_1"
client_secret = "..."
bbs_name = "SJ Local 1"           # how the hub names this copy; left out, the default's

[clients.sj2]
client_id = "sj_local_2"
client_secret = "..."
bbs_name = "SJ Local 2"

[leagues.IB.902]                  # no suffix: the default client
bbs_index = 2
# ...

[leagues.BRE.013.sj1]             # a suffix naming a [clients.<name>]: that client's copy
bbs_index = 2
game_folder = "/opt/bbs/doors/bre_sj1"
# ...

[leagues.BRE.013.sj2]
bbs_index = 3
game_folder = "/opt/bbs/doors/bre_sj2"
# ...
```

- A config with no `[clients]` is what it has always been, and stays valid: the
  credentials in `[hub]`, the name in `[bbs]`, every league the default client's.
- The default client is set in one place only: `[clients.default]` or `[hub]`/`[bbs]`.
  Both is an error. `HUB_CLIENT_ID` and `HUB_CLIENT_SECRET` override the default client
  only.
- A sub-table of a league is a client's copy only if it names a `[clients.<name>]`; any
  other is refused, so a typo can't become a league of the default client. No league
  setting is itself a table.
- Each sync signs in as each client in turn, with a token each, and syncs that client's
  leagues.
- **Local nudge** (#120). A packet one copy sends goes to the hub, and the hub's copy of the
  game turns it into packets for the others, which takes a few seconds. So after a sync sends
  a packet in a league another client here also plays, the daemon asks the hub whether it has
  a packet for any copy of it here (the sender's too: the hub's game answers the sender as
  well) at each of `[daemon] local_nudge_polls` (seconds after sending;
  default `[5, 10, 20, 40]`), and as soon as it has, syncs that league: every copy of it
  here, and no other league. It reads the hub's lists only. Each league has its own poller,
  so leagues never wait on, widen or cancel each other. A poll due during a sync waits for
  it to finish. `local_nudge_polls = []` turns it off. A sync a poller asked for starts
  another poller if it sends a packet (the game's answer), and so on, up to
  `[daemon] local_nudge_hops` times in a row (default 4; 0 stops after the first), so two
  copies answering each other can't keep it syncing. A player's packet, or any ordinary
  sync, starts the count again.
- Maintenance runs every client's leagues one at a time, as one daemon's always have.
  `maintenance_lock` is only needed between separate daemons.
- In `metrics.json` and the logs a copy is `BRE_013@sj1` (with `"client": "sj1"`); the
  default client's leagues keep their names (`BRE_013`). Game run logs are named
  `BRE_013@sj1_<time>.log`.
- `client.py --test-connection` checks every client against the hub, each with its own
  BBS name.

The PowerShell clients don't read `[clients]` yet (#113).

### Sync Settings

```toml
[sync]
sent_action = "archive"       # "archive" or "delete"
archive_dir = "./sent"        # Where to move sent packets
max_retries = 3               # Attempts per request, for a dropped connection,
                              # 408, 429 or 5xx; others fail at once
retry_delay = 5               # Seconds between them, unless the hub sends Retry-After
timeout_seconds = 120         # Per-request HTTP timeout
metrics_file = "./metrics.json"
```

A downloaded packet is written to `<name>.part` and renamed once complete, so the game
never reads half a packet. Anything over 10 MB is refused.

### League Configuration

Each league requires:
- `bbs_index`: Your BBS ID for this league (integer 1-255, must match hub config)
- `outbound_dir`: Where your game writes outbound packets
- `inbound_dir`: Where to place downloaded packets

```toml
[leagues.BRE.555]
enabled = true
bbs_index = 2
outbound_dir = "/opt/bre/league555/outbound"
inbound_dir = "/opt/bre/league555/inbound"

# For daemon mode - game execution settings
game_folder = "/home/user/.dosemu/drive_c/BBS/BRE"
game_command = "BRE"
maintenance_args = "PLANETARY"
game_dos_path = "C:\\BBS\\BRE"  # DOS path inside dosemu
```

### Daemon Configuration

For continuous operation:

```toml
[daemon]
enabled = true
sync_interval = 120               # Seconds between hub syncs
maintenance_interval = 600        # Seconds between scheduled maintenance
maintenance_timeout = 300         # Max seconds for game execution
run_maintenance_on_download = true # unless a league sets its own (below)
recon_request = true              # BRE/FE: ask every board for a recon daily
recon_request_interval = 1440     # minutes between recon requests

# Linux dosemu settings
dosemu_path = "/usr/bin/dosemu"
dosemu_config_dir = "./dosemu_configs"
log_dir = "./logs"
log_days = 30                     # game logs older than this are deleted; 0 keeps all
# Optional: DOS drives the games were set up on, mapped with lredir
# dosemu_drives = { M = "/opt/bbs" }
```

If the BBS runs its games from a redirected drive (for example an `M:` that
lredir maps to the BBS tree) rather than from `drive_c`, list it in
`dosemu_drives`. BRE and FE store the drive paths they were set up with in
their own config files, so maintenance has to see the same drive; set
`game_dos_path` on that drive too.

`run_maintenance_on_download` runs a league's maintenance as soon as packets
arrive for that league; leagues that received nothing wait for their schedule.
It applies to every league unless the league sets
its own in `[leagues.<game>.<id>]`. Immortal Barons sends packets on every run,
so its leagues are best left to the schedule:

```toml
[leagues.IB.016]
run_maintenance_on_download = false
```

`recon_request` makes the daemon run `BRE REQUEST` / `FE REQUEST` in each BRE
and FE league every `recon_request_interval` minutes (default 1440, daily), starting
after the first maintenance. The game then asks every board in the league for
a recon. The command writes no packet itself: it queues the request, and the
next maintenance (PLANETARY) sends it, so requests need not line up with
`maintenance_interval`. The request also carries this board's own Recon
Update to every board. Without it, a board's recon reaches the others only at
a reset or, in FE, the 4-day Time Check, so their score and Recon screens show
it days old (hub #273). It is on by default. A league can set its own `recon_request` in
`[leagues.<game>.<id>]` to opt in or out. Immortal Barons has no such command
and is never asked. `recon_request_args` (default `"REQUEST"`) is what the
game is run with.

## Usage

### One-Shot Sync

Run a single sync cycle:

```bash
python client.py
python client.py --config myconfig.toml --verbose
```

Schedule via cron:
```bash
# Sync every 5 minutes
*/5 * * * * cd /path/to/nova-client/python && ../.venv/bin/python client.py
```

### Daemon Mode

Continuous operation with automatic sync and game maintenance:

```bash
python daemon.py
python daemon.py --config config.toml --verbose
```

The daemon:
1. Syncs with Nova Hub at `sync_interval`, keeping one token until it expires
2. Runs game maintenance at `maintenance_interval`
3. Triggers immediate maintenance when packets are downloaded (for the leagues
   with `run_maintenance_on_download` on), then uploads the replies it wrote
4. With `enabled = false` it starts, syncs nothing, and waits to be stopped

The daemon and `client.py` take a lock beside the config (`config.toml.lock`), so only one
of them syncs that config at a time. A `client.py` run while the daemon is mid-cycle says so
and exits 1; the daemon waits for a hand-run `client.py` to finish.

On Linux and macOS each game run also holds an `flock` on `NOVARUN.LCK` in the game folder,
for as long as the game runs. Nothing in the client depends on it: it is there so a BBS can
tell that the game is busy with maintenance rather than with a player (eqx tells a caller who
finds BRE's or FE's `INUSE.FLG` "turn maintenance is running, one moment"). To check it, take a
shared, non-blocking `flock` on the file and let it go straight away; a check that finds it
held means a run is under way. The client never removes the file.

### Configuration Validation

Validate your config before running:

```bash
python validator.py
python validator.py --config myconfig.toml
```

Checks:
- `[hub]` has a URL, and a client ID and secret (or `HUB_CLIENT_ID` / `HUB_CLIENT_SECRET`)
- `sync.sent_action` is `delete` or `archive`
- Directory paths exist and are accessible
- No duplicate directories across leagues
- nodes.dat files are parseable. A missing one warns: a new node has none until it has
  processed the hub's first nodelist
- Every node is behind a `HOST` line (a warning if one would be sent to directly)
- BBS index consistency
- `game_command`, `maintenance_args` and `game_dos_path` hold nothing the command shell
  would act on (`& | < > ^ % "` or a line break). The daemon refuses to run one that does.

A BBS with no leagues yet passes, with a warning: it can sign in, it just has nothing to sync.

### Connection Test

```bash
python client.py --test-connection
```

Signs in to the hub with the configured credentials, then compares every league and
`bbs_index` in the config with what the hub has for this BBS. Syncs nothing, and works
whether or not any leagues are configured. Exits 1 if the hub would refuse something: a wrong
index, or an enabled league the BBS is not a member of. A league the hub has but the config
does not is only a warning.

## Components

| File | Description |
|------|-------------|
| `client.py` | One-shot sync client with OAuth |
| `daemon.py` | Continuous operation daemon |
| `game_runner.py` | Cross-platform BRE/FE execution, and native IB |
| `validator.py` | Configuration validation |
| `nodes_parser.py` | BRE/FE nodes.dat (and IB ibnodes.dat) file parser |
| `_version.py` | Version string, shared with the User-Agent header |

## Packet Format

Packets follow the naming convention: `<league><game><source><dest>.<seq>`

Example: `555B0201.001`
- League: `555`
- Game: `B` (BRE) or `F` (FE)
- Source BBS: `02` (hex)
- Destination BBS: `01` (hex)
- Sequence: `001` (000-999, wraps)

Immortal Barons packets are `L<league>-<source>-<sequence>-<dest>.brp`, nodes and sequence in
base 36 (see the top-level README).

## Metrics

After each sync, `metrics.json` contains:

```json
{
  "start_time": "2025-01-06T10:00:00",
  "end_time": "2025-01-06T10:00:05",
  "total_uploaded": 3,
  "total_downloaded": 2,
  "success": true,
  "errors": [],
  "leagues": {
    "BRE_555": {
      "uploaded": 3,
      "downloaded": 2,
      "errors": 0
    }
  },
  "unprocessed": {
    "BRE_555": ["555B0102.001"]
  },
  "total_unprocessed": 1
}
```

`unprocessed` lists the packets and nodelists still in each league's inbound after the
daemon's last maintenance run. The game should have taken those in, so a name here means it
skipped them. The daemon also logs a WARNING naming them after each maintenance. Two common
causes are an inbound path the game can't see (BRE ignores one with a directory name longer
than 8.3) and a packet the game won't read. A one-shot `client.py`, or the daemon before its
first maintenance, runs none, so these two fields are left out. The PowerShell client writes
the same fields.

## Testing

```bash
# Install test dependencies (the dev group), from the repo root
uv sync

# Run the suite. The integration tests start their own mock hub
# (tests/mock_server.py) on a free port, so nothing else needs to be running.
pytest
```

The same mock hub backs the PowerShell client's Pester tests, so both implementations are
tested against one definition of the API.

## Troubleshooting

### Authentication Errors
- Verify `client_id` and `client_secret` match hub admin settings
- Check hub is reachable: `curl https://hub.example.com/service/docs`
- Confirm client is marked active in hub admin

### Directory Errors
- Run `python validator.py` to check all paths
- Verify game has created outbound directory
- Check file permissions

### Connection Errors
- Check hub URL (include port if non-standard)
- Verify firewall allows outbound HTTPS
- Test connectivity: `curl https://hub.example.com/health`

### Dosemu Issues (Linux)
- Ensure dosemu 2.x is installed
- Verify `dosemu_path` points to correct binary
- Check `dosemu_config_dir` contains valid configs
- Review logs in configured `log_dir`

## Exit Codes

- `0`: Success
- `1`: Errors occurred (check metrics.json and console output)

## License

MIT License - See LICENSE file
