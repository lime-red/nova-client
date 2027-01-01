# Nova Client — Linux

Files for running the Python client as a service on Linux. The client itself lives in
[`../python/`](../python/); there is no separate Linux implementation.

## systemd

```bash
sudo cp nova-client.service /etc/systemd/system/
sudo systemctl edit --full nova-client       # adjust User, Group and the three paths
sudo systemctl daemon-reload
sudo systemctl enable --now nova-client

journalctl -u nova-client -f
```

The unit assumes:

- the repo checked out at `/opt/nova-client` (change it to wherever you cloned it),
- its virtualenv at the repo root (`/opt/nova-client/.venv`),
- a user and group called `nova` that owns the BBS and game files,
- the Python client in `python/` (this is where it moved in 0.3.0),
- `config.toml` in `python/` alongside the code — the same place `python/README.md` tells you
  to create it, and where `client.py --validate` looks by default. The unit still passes it by
  absolute path, so a wrong `WorkingDirectory` fails loudly instead of quietly loading a
  different file.

If you are upgrading from 0.2.0, your `config.toml` was at the repo root. Move it:

```bash
mv /opt/nova-client/config.toml /opt/nova-client/python/
```

### Keeping credentials out of the checkout

`client.py` prefers `HUB_CLIENT_ID` / `HUB_CLIENT_SECRET` from the environment over whatever
is in `config.toml`, so:

```bash
sudo install -m 600 -o root -g root /dev/null /etc/default/nova-client
printf 'HUB_CLIENT_ID=...\nHUB_CLIENT_SECRET=...\n' | sudo tee /etc/default/nova-client
```

The unit reads that file if it exists and starts anyway if it does not.

### Things in the unit that are load-bearing

- **`PYTHONUNBUFFERED=1`** — without it Python buffers stdout when it is a pipe and journald
  receives your logs in 8 KB bursts. `journalctl -f` then sits silent for an hour and dumps
  everything at once.
- **`StartLimitIntervalSec` / `StartLimitBurst`** — systemd's default is 5 starts in 10
  seconds, after which it gives up *permanently*. With `Restart=always`, any fault that kills
  the daemon quickly would silently take the node offline until someone noticed.
- **`KillMode=mixed`** — SIGTERM goes to the daemon only, which handles it and shuts down
  cleanly. The default (`control-group`) would SIGTERM a running dosemu child mid-game.
- **`ExecStartPre=... --validate`** — a bad config fails at start with a readable message
  instead of crash-looping with the reason buried in a restart storm.
- **The mild hardening is deliberate.** dosemu2 needs `/dev` access, a writable tmp and a
  `TERM` that can position the cursor, so `ProtectSystem=strict`, `PrivateDevices`,
  `PrivateTmp` and `MemoryDenyWriteExecute` are all left off. Tightening them produces a
  game that silently stops processing turns — do not change them without testing a real
  `PLANETARY` run afterwards.

Check your edits before restarting:

```bash
systemd-analyze verify /etc/systemd/system/nova-client.service
```

## Several daemons on one host (local leagues)

A BBS that runs several copies of a game, each polling the hub under its own client ID, can
list every client ID in one config and run one daemon (`[clients]`, #79; see
`python/README.md`, "Several clients in one config"). That is simpler, and its game runs
never overlap. Or it runs one daemon per client ID (#78). `nova-client@.service` is a
template for that: the instance name picks both the config and the working directory.

```bash
sudo cp nova-client@.service /etc/systemd/system/
sudo mkdir -p /opt/nova-client/instances/sj2
sudo cp sj2-config.toml /opt/nova-client/instances/sj2/config.toml
sudo chown -R nova:nova /opt/nova-client/instances/sj2
sudo systemctl daemon-reload
sudo systemctl enable --now nova-client@sj2

journalctl -u nova-client@sj2 -f
```

- **Give each instance its own working directory.** Relative paths in a config
  (`archive_dir`, `metrics_file`, `log_dir`, `dosemu_config_dir`) resolve against the
  *working directory*, not the config file. Two instances sharing one write the same archive,
  and since BRE and FE reuse packet names they overwrite each other's packets. The template
  gives each `/opt/nova-client/instances/<name>/`. Absolute paths work as well.
- **Share one `maintenance_lock`.** Put the same `[daemon] maintenance_lock` path, for
  example `/run/lock/nova-maint.lock`, in every instance's config. The daemons then run games
  one at a time across the host, the way one daemon's leagues already do.
- **Credentials** go in `/etc/default/nova-client-<name>`, one file per instance. The template
  sets `PYTHON_DOTENV_DISABLED=1`, so a `.env` in `python/` or the repo root is not read: it
  would give every instance the same client ID.

### Sync now

A daemon waits `sync_interval` between syncs. Either of these ends the wait and syncs at once:

- `systemctl kill --kill-whom=main -s USR1 nova-client@sj2` (or `nova-client`): SIGUSR1 to the daemon.
  `--kill-whom=main` matters: without it systemd signals every process in the unit, and a
  game running maintenance would get SIGUSR1 too.
- `touch /opt/nova-client/instances/sj2/config.toml.sync`: a file named after the config with
  `.sync` added. The daemon looks for it about once a second while it waits, deletes it, then
  syncs. This works across users (give the other user write access to the directory) and on
  Windows.

- `[daemon] outbound_watch = true` (#120): the daemon looks in every league's `outbound_dir`
  about once a second while it waits. When a new packet appears and hasn't changed for
  `outbound_settle` seconds (default 3), it syncs that packet's league only. A game still
  writing a packet is left alone, and a sync skips any packet younger than that. Each packet
  starts one sync. Off by default. It sends a player's message within
  seconds rather than at the next sync, without changing the game's batch file.

One ask is one sync. Asks that arrive during a sync give one more sync after it, never two at
once. A trigger file the daemon can't delete gives one sync and one warning in the log, and is
then ignored until it is touched again.

## sync_and_process.sh.example

A pre-daemon shell wrapper: run one sync, then run the game if packets arrived. Superseded by
`daemon.py --daemon`, but kept for anyone who would rather drive the client from cron.
