#!/usr/bin/env python3
# daemon.py
"""
Nova Client Daemon - Continuous synchronization and game maintenance.

This daemon runs in the background and:
1. Periodically syncs packets with Nova Hub (configurable interval)
2. Runs game maintenance (PLANETARY) on a schedule
3. Triggers immediate maintenance when new packets are downloaded
4. Supports both Windows and Linux platforms

Usage:
    python daemon.py [--config config.toml] [--verbose]

Configuration (config.toml):
    [daemon]
    enabled = true
    sync_interval = 120        # seconds between hub syncs
    maintenance_interval = 600 # seconds between scheduled maintenance runs
    run_maintenance_on_download = true

    [leagues.IB.016]
    run_maintenance_on_download = false  # overrides [daemon] for this league
"""

import argparse
import asyncio
import os
import signal
import sys
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import toml

from _version import __version__
from client import NovaHubClient, is_packet_name, unprocessed_packets
from identities import League, identities as config_identities, leagues as config_leagues
from instance_lock import InstanceLock
from game_runner import DEFAULT_LOG_DAYS, GameRunner, GameRunResult

LOG_PRUNE_EVERY = 3600  # seconds

# The games a recon request applies to. BRE and FE answer "<game> REQUEST" by
# queueing a Recon Request to every board (with a Recon Update and Config
# Update); it writes nothing itself, and the next PLANETARY sends it. Tried
# on a scratch copy of each, 2026-12-11. Immortal Barons has no such command.
RECON_REQUEST_GAMES = {"BRE", "FE"}
DEFAULT_RECON_REQUEST_INTERVAL = 1440  # minutes: daily, as eots and Tentacle do
# Seconds after a copy sends a packet in a local league at which to ask the hub
# whether it has processed it into a packet for another copy here (#120). The
# hub's game takes a few seconds; longer as a league grows.
DEFAULT_LOCAL_NUDGE_POLLS = (5, 10, 20, 40)
DEFAULT_LOCAL_NUDGE_HOPS = 4


class NovaDaemon:
    """
    Nova Client Daemon for continuous operation.

    Manages two independent schedules:
    - Sync schedule: Polls Nova Hub for packets
    - Maintenance schedule: Runs game maintenance (PLANETARY)

    Also triggers immediate maintenance when packets are downloaded.
    """

    def __init__(self, config_path: str = "config.toml", verbose: bool = False):
        self.config_path = config_path
        self.verbose = verbose
        self.config = self._load_config(config_path)
        self.game_runner = GameRunner(self.config, verbose=verbose)

        # Shutdown flag
        self._shutdown = False
        self._shutdown_event = asyncio.Event()

        # Sync now (#78): SIGUSR1, or a file <config>.sync, ends the wait for
        # the next sync. One flag, so any number of asks during a sync give
        # one more sync after it, never two at once.
        self._sync_now = asyncio.Event()
        # What the next sync is asked to cover: everything (a signal, the
        # trigger file) or just some leagues, by League.key (#120): a packet
        # written in one league, or one the hub has for it, syncs that league.
        self._asked_all = False
        self._asked_keys: Set[str] = set()
        # Copies the outbound watch asked a sync for: a player's packet, which
        # starts a chain of polls afresh even in a sync a poll also asked for
        self._watch_keys: Set[str] = set()
        self.sync_trigger = Path(str(config_path) + ".sync")
        self._stuck_trigger: Optional[float] = None  # mtime of one we could not delete

        # Local leagues (#79, #120): after a sync sends a packet in a league
        # that another of this daemon's clients also plays, ask the hub a few
        # times (local_nudge_polls seconds after) whether it has processed it
        # into a packet for any copy of that league, the sender's own included,
        # and sync that league as soon as it has. One poller per league,
        # (GAME, number) -> task, each with the copies it waits for, so leagues
        # never wait on or cancel each other.
        # A sync a poller asked for may start another poller, and so on, but
        # only local_nudge_hops times in a row: two copies answering each other
        # would otherwise keep the daemon syncing. _nudge_started holds, per
        # league, how far along that chain the sync asked for is (1 = asked
        # for by the poller of an ordinary sync); _poll_hops the same for
        # the sync whose packet a running poller waits on.
        self._pollers: Dict[tuple, asyncio.Task] = {}
        self._poll_targets: Dict[tuple, Dict[str, League]] = {}
        self._poll_hops: Dict[tuple, int] = {}
        self._poll_senders: Dict[tuple, Set[str]] = {}
        self._nudge_started: Dict[tuple, int] = {}
        self._syncing = False
        self._sync_idle = asyncio.Event()  # set while no sync is running
        self._sync_idle.set()

        # Outbound watch (#120): a packet the game writes between syncs (a
        # player's message) starts a sync once it has stopped changing for
        # outbound_settle seconds. path -> (size, mtime, already synced for).
        self._outbound_seen: Dict[str, tuple] = {}

        # Timing state
        self._last_sync: Optional[datetime] = None
        self._last_maintenance: Optional[datetime] = None
        self._last_request: Optional[datetime] = None
        self._last_log_prune: Optional[float] = None

        # One token for every sync until it expires or the hub refuses it,
        # rather than a fresh one each cycle (#20)
        self._token_cache: Dict[str, Any] = {}

        # What the last maintenance of each league left in its inbound (#15).
        # None until one has run: until then there is nothing to judge by.
        self._unprocessed: Optional[Dict[str, List[str]]] = None

        # Shared with client.py run by hand: see instance_lock.py
        self._lock = InstanceLock(config_path)
        self._lock_usable = True

        # Statistics
        self.stats: Dict[str, Any] = {
            "start_time": None,
            "sync_count": 0,
            "maintenance_count": 0,
            "packets_uploaded": 0,
            "packets_downloaded": 0,
            "errors": 0,
        }

    def _load_config(self, config_path: str) -> dict:
        """Load and validate configuration. Also what --validate runs, so it
        refuses whatever the daemon would refuse to start with."""
        if not Path(config_path).exists():
            raise FileNotFoundError(f"Config file not found: {config_path}")

        config = toml.load(config_path)

        # Validate daemon section exists
        if "daemon" not in config:
            raise ValueError(
                "Missing [daemon] section in config. "
                "Add [daemon] with sync_interval and maintenance_interval settings."
            )

        daemon = config["daemon"]

        # Set defaults
        daemon.setdefault("enabled", True)
        daemon.setdefault("sync_interval", 120)
        daemon.setdefault("maintenance_interval", 600)
        daemon.setdefault("maintenance_timeout", 300)
        daemon.setdefault("run_maintenance_on_download", True)
        daemon.setdefault("dosemu_path", "/usr/bin/dosemu")
        daemon.setdefault("dosemu_config_dir", "./dosemu_configs")
        # dosemu2 will not start under TERM=dumb, which is what script(1)
        # supplies when the daemon runs as a service. See game_runner.py.
        daemon.setdefault("dosemu_term", "linux")
        daemon.setdefault("log_dir", "./logs")
        log_days = daemon.setdefault("log_days", DEFAULT_LOG_DAYS)
        if isinstance(log_days, bool) or not isinstance(log_days, int) or log_days < 0:
            raise ValueError(f"daemon.log_days must be a whole number of days (0 keeps all), got {log_days!r}")
        # Drive letter -> host directory, mapped with lredir for maintenance
        daemon.setdefault("dosemu_drives", {})
        # A file shared by every daemon on the host: their game runs take it in
        # turn (#78). Unset, each daemon only queues its own runs.
        lock = daemon.get("maintenance_lock")
        if lock is not None and (not isinstance(lock, str) or not lock.strip()):
            raise ValueError(f"daemon.maintenance_lock must be a file path, got {lock!r}")
        # Ask every board for a recon now and then. On by default: a board
        # sends its own Recon Update to the others only with a REQUEST, a reset
        # or FE's 4-day Time Check, so boards that never ask go stale to each
        # other (hub #273). A league can override recon_request either way.
        daemon.setdefault("recon_request", True)
        interval = daemon.setdefault("recon_request_interval", DEFAULT_RECON_REQUEST_INTERVAL)
        if isinstance(interval, bool) or not isinstance(interval, int) or interval < 1:
            raise ValueError("daemon.recon_request_interval must be a whole number of minutes "
                             f"(1 or more), got {interval!r}")
        args = daemon.setdefault("recon_request_args", "REQUEST")
        if not isinstance(args, str) or not args.strip():
            raise ValueError(f"daemon.recon_request_args must be a command line, got {args!r}")

        polls = daemon.setdefault("local_nudge_polls", list(DEFAULT_LOCAL_NUDGE_POLLS))
        if (not isinstance(polls, list)
                or any(isinstance(p, bool) or not isinstance(p, (int, float)) or not 0 < p <= 600
                       for p in polls)
                or polls != sorted(set(polls))):
            raise ValueError("daemon.local_nudge_polls must be a list of seconds, rising, each "
                             f"more than 0 and at most 600 ([] turns the nudge off), got {polls!r}")
        hops = daemon.setdefault("local_nudge_hops", DEFAULT_LOCAL_NUDGE_HOPS)
        if isinstance(hops, bool) or not isinstance(hops, int) or not 0 <= hops <= 20:
            raise ValueError("daemon.local_nudge_hops must be a whole number from 0 to 20, "
                             f"got {hops!r}")
        watch = daemon.setdefault("outbound_watch", False)
        if not isinstance(watch, bool):
            raise ValueError(f"daemon.outbound_watch must be true or false, got {watch!r}")
        settle = daemon.setdefault("outbound_settle", 3)
        if isinstance(settle, bool) or not isinstance(settle, (int, float)) or not 0 <= settle <= 300:
            raise ValueError(f"daemon.outbound_settle must be seconds from 0 to 300, got {settle!r}")

        NovaDaemon._check_league_switches(config)
        return config

    @staticmethod
    def _check_league_switches(config: dict):
        """The daemon's true/false settings, in [daemon] and in each league."""
        for setting in ("run_maintenance_on_download", "recon_request"):
            for key, value in [("daemon", config["daemon"].get(setting))] + [
                (league.section, league.config.get(setting))
                for league in config_leagues(config)
            ]:
                if value is not None and not isinstance(value, bool):
                    raise ValueError(f"{key}.{setting} must be true or false, got {value!r}")

    def _bbs_names(self) -> str:
        """Every client's BBS name, for the startup log."""
        try:
            return ", ".join(i.bbs_name or "(no name)" for i in config_identities(self.config).values())
        except ValueError:
            return "Unknown"

    def _on_download(self, league_config: dict) -> bool:
        """Whether packets arriving run this league's maintenance at once: the
        league's own run_maintenance_on_download, else [daemon]'s. Immortal
        Barons sends packets on every run, so a league of it that answers each
        download keeps a packet going round with the hub every sync."""
        return league_config.get(
            "run_maintenance_on_download", self.config["daemon"]["run_maintenance_on_download"]
        )

    def log(self, level: str, message: str):
        """Simple logging with timestamp"""
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(f"[{timestamp}] [{level}] [Daemon] {message}")

    async def run(self):
        """Main daemon loop"""
        self.stats["start_time"] = datetime.now().isoformat()
        self.log("INFO", f"Nova Client Daemon {__version__} starting")
        self.log("INFO", f"BBS: {self._bbs_names()}")
        self.log("INFO", f"Hub: {self.config.get('hub', {}).get('url', 'Unknown')}")

        daemon_config = self.config["daemon"]
        sync_interval = daemon_config["sync_interval"]
        if self._requesting():
            self.log("INFO", f"Recon request every {daemon_config['recon_request_interval']} min: "
                             f"{', '.join(sorted(self._requesting()))}")
        maintenance_interval = daemon_config["maintenance_interval"]

        self.log("INFO", f"Sync interval: {sync_interval}s")
        self.log("INFO", f"Maintenance interval: {maintenance_interval}s")

        # Setup signal handlers
        self._setup_signal_handlers()

        if not daemon_config["enabled"]:
            # Exiting would not stop it: the systemd unit restarts on any exit
            self.log("INFO", "daemon.enabled is false; not syncing. Waiting to be stopped.")
            await self._shutdown_event.wait()
            self.log("INFO", "Daemon shutting down...")
            return

        # Run initial sync immediately
        self.log("INFO", "Running initial sync...")
        await self._run_sync()

        # Main loop
        while not self._shutdown:
            try:
                # Calculate time until next events
                now = datetime.now()

                # Time until next sync
                if self._last_sync:
                    next_sync = self._last_sync + timedelta(seconds=sync_interval)
                    sync_wait = max(0, (next_sync - now).total_seconds())
                else:
                    sync_wait = 0

                # Time until next maintenance
                if self._last_maintenance:
                    next_maint = self._last_maintenance + timedelta(seconds=maintenance_interval)
                    maint_wait = max(0, (next_maint - now).total_seconds())
                else:
                    # Run initial maintenance after first sync
                    maint_wait = maintenance_interval

                # Wait for the shorter interval or shutdown
                wait_time = min(sync_wait, maint_wait, 10)  # Check at least every 10s

                asked = await self._wait(wait_time)
                if self._shutdown:
                    break

                # Check if sync is due, or was asked for
                now = datetime.now()
                if asked:
                    await self._run_sync(self._take_asked())
                elif self._last_sync:
                    time_since_sync = (now - self._last_sync).total_seconds()
                    if time_since_sync >= sync_interval:
                        await self._run_sync()

                # Check if maintenance is due
                if self._last_maintenance:
                    time_since_maint = (now - self._last_maintenance).total_seconds()
                    if time_since_maint >= maintenance_interval:
                        await self._run_scheduled_maintenance()
                elif self._last_sync:
                    # First maintenance after first sync
                    await self._run_scheduled_maintenance()

                if self._request_due(datetime.now()):
                    await self._run_recon_requests()

            except Exception as e:
                self.log("ERROR", f"Error in main loop: {e}")
                self.stats["errors"] += 1
                if self.verbose:
                    traceback.print_exc()
                # Brief pause before retrying
                await asyncio.sleep(5)

        for poller in list(self._pollers.values()):
            poller.cancel()
        self.log("INFO", "Daemon shutting down...")
        self._print_stats()

    async def _wait(self, seconds: float) -> bool:
        """Wait up to `seconds`. True if a sync was asked for meanwhile, by
        SIGUSR1 or the trigger file; False on timeout or shutdown.

        The trigger file is looked at about once a second. Maintenance and
        recon timing are untouched: the loop goes on to check them as after
        any wait."""
        deadline = asyncio.get_running_loop().time() + max(0.0, seconds)
        while not self._shutdown:
            # The file first: a signal and a touch during one sync are one ask.
            if self._take_trigger():
                self._ask()
            ready = self._outbound_ready()
            if ready:
                self._watch_keys |= ready
                self._ask(ready)
            if self._sync_now.is_set():
                self._sync_now.clear()
                if self._asked_all or self._asked_keys:
                    return True
                continue  # what was asked was covered by a whole sync since
            left = deadline - asyncio.get_running_loop().time()
            if left <= 0:
                # Yield even so: a loop of zero waits (a first sync that keeps
                # failing) must still let SIGTERM and SIGUSR1 run.
                await asyncio.sleep(0)
                return False
            shutdown = asyncio.ensure_future(self._shutdown_event.wait())
            asked = asyncio.ensure_future(self._sync_now.wait())
            try:
                await asyncio.wait({shutdown, asked}, timeout=min(1.0, left),
                                   return_when=asyncio.FIRST_COMPLETED)
            finally:
                for f in (shutdown, asked):
                    f.cancel()
        return False

    def _take_trigger(self) -> bool:
        """True once per touch of <config>.sync. The file goes first, so one
        touch is one sync. One that cannot be deleted is logged and then left
        alone until it is touched again, rather than syncing every second."""
        try:
            mtime = self.sync_trigger.stat().st_mtime
        except FileNotFoundError:
            self._stuck_trigger = None
            return False
        except OSError as e:
            self.log("WARNING", f"Cannot read sync trigger {self.sync_trigger}: {e}")
            return False
        if self._stuck_trigger == mtime:
            return False
        try:
            self.sync_trigger.unlink()
        except FileNotFoundError:
            return False  # taken by someone else between the two calls
        except OSError as e:
            self._stuck_trigger = mtime
            self.log("WARNING", f"Cannot delete sync trigger {self.sync_trigger} ({e}); "
                                f"syncing once, then ignoring it until it is touched again")
            return True
        self._stuck_trigger = None
        self.log("INFO", f"Sync asked for by {self.sync_trigger.name}")
        return True

    def _outbound_ready(self) -> Set[str]:
        """With outbound_watch on: True once for each packet that has appeared
        in an outbound folder since the last look, once it has not changed for
        outbound_settle seconds, so a game still writing it is left alone.
        Looked at about once a second, between syncs."""
        daemon = self.config["daemon"]
        if not daemon.get("outbound_watch"):
            return set()
        settle = daemon.get("outbound_settle", 3)
        now = time.time()
        seen: Dict[str, tuple] = {}
        ready = []
        for league in config_leagues(self.config):
            folder = league.config.get("outbound_dir")
            if not league.enabled or not isinstance(folder, str):
                continue
            try:
                entries = list(os.scandir(folder))
            except OSError:
                continue  # the sync reports a missing folder
            for entry in entries:
                try:
                    if not entry.is_file() or not is_packet_name(entry.name):
                        continue
                    st = entry.stat()
                except OSError:
                    continue
                sig = (st.st_size, st.st_mtime)
                before = self._outbound_seen.get(entry.path)
                done = before is not None and before[:2] == sig and before[2]
                settled = before is not None and before[:2] == sig and now - st.st_mtime >= settle
                if settled and not done:
                    ready.append((league.key, entry.name))
                    done = True
                seen[entry.path] = (*sig, done)
        # Forget what has gone (sent), so a new packet of the same name counts
        self._outbound_seen = seen
        keys = {key for key, _ in ready}
        if ready:
            self.log("INFO", f"New outbound packet{'s' if len(ready) > 1 else ''} "
                             f"{', '.join(sorted(name for _, name in ready))}: "
                             f"syncing {', '.join(sorted(keys))} now")
        return keys

    def _ask_sync(self, sig=None):
        """SIGUSR1: sync now, or once more after the sync under way."""
        self.log("INFO", "Received SIGUSR1: syncing now")
        self._ask()

    def _ask(self, keys: Optional[Set[str]] = None):
        """Ask for a sync: of everything, or of these leagues (League.key)."""
        if keys is None:
            self._asked_all = True
        else:
            self._asked_keys |= set(keys)
        self._sync_now.set()

    def _take_asked(self) -> Optional[Set[str]]:
        """What the sync now starting was asked to cover: None for all."""
        every, keys = self._asked_all, self._asked_keys
        self._asked_all, self._asked_keys = False, set()
        return None if every or not keys else keys

    async def _hold_lock(self) -> bool:
        """Wait for a hand-run client.py to finish. False if shut down first."""
        if not self._lock_usable:
            return True
        waiting = False
        while not self._shutdown:
            try:
                if self._lock.acquire():
                    return True
            except OSError as e:
                self.log("WARNING", f"Could not open lock file {self._lock.path} ({e}); running unlocked")
                self._lock_usable = False
                return True
            if not waiting:
                self.log("INFO", "Another nova-client is syncing with this config; waiting for it")
                waiting = True
            try:
                await asyncio.wait_for(self._shutdown_event.wait(), timeout=1)
            except asyncio.TimeoutError:
                pass
        return False

    async def _run_sync(self, only: Optional[Set[str]] = None):
        """Run a single sync cycle, and any maintenance it triggers: of every
        league, or of only these (League.key)"""
        if not await self._hold_lock():
            return
        if only is None:
            # A whole sync covers whatever was asked before it started
            self._asked_all, self._asked_keys = False, set()
        self._syncing = True
        self._sync_idle.clear()
        try:
            await self._sync_locked(only)
        finally:
            self._syncing = False
            self._sync_idle.set()
            self._lock.release()

    def _client(self) -> NovaHubClient:
        # A new client each cycle, so edits to the config take effect
        client = NovaHubClient(self.config_path, verbose=self.verbose,
                               token_cache=self._token_cache, unprocessed=self._unprocessed)
        # Maintenance and the nudge follow the same edits (#79): a client or
        # copy added or removed since the daemon started. The game runner
        # holds this same dict. Checked first, so a bad edit changes nothing.
        fresh = {**self.config, "clients": client.config.get("clients", {}),
                 "leagues": client.config.get("leagues", {})}
        self._check_league_switches(fresh)
        for section in ("clients", "leagues"):
            self.config[section] = fresh[section]
        if self._unprocessed is not None:
            # A copy no longer maintained can't clear what it left waiting
            maintained = self._maintained()
            self._unprocessed = {key: names for key, names in self._unprocessed.items()
                                 if key in maintained}
            client.unprocessed = self._unprocessed
        return client

    async def _sync_locked(self, only: Optional[Set[str]] = None):
        self.log("INFO", "=" * 50)
        self.log("INFO", "Starting sync cycle" + (f" ({', '.join(sorted(only))})" if only else ""))
        # How far along a chain of polls this sync is, for the leagues a
        # poller asked for it. Only those this sync covers: a poller may have
        # asked for another league's sync since this one was asked for.
        if only is None:
            nudged, self._nudge_started = self._nudge_started, {}
        else:
            covered = {(lg.game_type.upper(), lg.number)
                       for lg in config_leagues(self.config) if lg.key in only}
            nudged = {lid: hop for lid, hop in self._nudge_started.items() if lid in covered}
            for lid in nudged:
                del self._nudge_started[lid]
        watched, self._watch_keys = self._watch_keys, set()

        try:
            client = self._client()
            if self.config["daemon"].get("outbound_watch"):
                # Leave a packet a game may still be writing for the watch (#120)
                client.outbound_settle = self.config["daemon"].get("outbound_settle", 3)
            await client.run(locked=True, only=only)

            if only is None:
                # Only a whole sync resets the clock: a league's own sync
                # leaves the others as they were
                self._last_sync = datetime.now()
            self.stats["sync_count"] += 1

            # Extract metrics
            downloaded = client.metrics.get("total_downloaded", 0)
            uploaded = client.metrics.get("total_uploaded", 0)
            errors = len(client.metrics.get("errors", []))

            self.stats["packets_downloaded"] += downloaded
            self.stats["packets_uploaded"] += uploaded
            self.stats["errors"] += errors

            self.log(
                "INFO",
                f"Sync complete: uploaded={uploaded}, downloaded={downloaded}, errors={errors}"
            )
            synced = client.metrics.get("leagues", {})
            # A league whose player's packet the watch found and this sync sent
            # starts its chain afresh, whatever poll also asked for the sync
            for lg in config_leagues(self.config):
                if lg.key in watched and synced.get(lg.key, {}).get("uploaded"):
                    nudged.pop((lg.game_type.upper(), lg.number), None)
            self._nudge(synced, chain=nudged)

            # Run maintenance at once for the leagues packets arrived for, of
            # those that want it. Only those: on a board that also plays IB, a
            # broadcast arrives nearly every sync, and setting off every other
            # league's game each time ran BRE and FE ~550 times a day for
            # nothing (#64).
            if downloaded > 0:
                due = self._due_on_download(client.metrics.get("leagues", {}))
                if due:
                    self.log("INFO", f"Packets downloaded for {', '.join(sorted(due))}"
                                     " - triggering immediate maintenance")
                    await self._run_triggered_maintenance(due)
                    await self._upload_replies(nudged, due)
                else:
                    self.log("INFO", "Packets downloaded - maintenance waits for its schedule")

        except Exception as e:
            self.log("ERROR", f"Sync failed: {e}")
            self.stats["errors"] += 1
            if self.verbose:
                traceback.print_exc()

    def _nudge(self, synced: dict, chain: Optional[Dict[tuple, int]] = None):
        """After a packet went out in a league another of this daemon's clients
        also plays, start (or widen) that league's poller. synced is the
        client's metrics["leagues"]; chain holds, for leagues a poller asked
        for this sync, how far along the chain of polls it is."""
        polls = self.config["daemon"].get("local_nudge_polls", DEFAULT_LOCAL_NUDGE_POLLS)
        if not polls:
            return
        chain = chain or {}
        limit = self.config["daemon"].get("local_nudge_hops", DEFAULT_LOCAL_NUDGE_HOPS)
        by_key: Dict[str, League] = {
            league.key: league for league in config_leagues(self.config) if league.enabled}
        for key, counts in synced.items():
            sent = by_key.get(key)
            if not counts.get("uploaded") or sent is None:
                continue
            league_id = (sent.game_type.upper(), sent.number)
            # Every copy, the sender's too: the hub's game answers a packet to
            # its sender as well as to the others
            copies = {lg.key: lg for lg in by_key.values()
                      if (lg.game_type.upper(), lg.number) == league_id}
            if not any(lg.identity != sent.identity for lg in copies.values()):
                continue  # no other client here plays it: the regular sync will do
            hop = chain.get(league_id, 0)
            if hop > limit:
                continue  # told once, when the chain reached its limit
            senders = {key}
            running = self._pollers.get(league_id)
            if running is not None and not running.done():
                # Still waiting for an earlier packet: the fresher chain counts
                hop = min(hop, self._poll_hops.get(league_id, hop))
                copies.update({k: lg for k, lg in self._poll_targets.get(league_id, {}).items()
                               if k in by_key})
                senders |= self._poll_senders.get(league_id, set())
                running.cancel()
            self.log("INFO", f"Sent a packet in {sent.game_type} {sent.number}, which another "
                             f"client here also plays: asking the hub for "
                             f"{', '.join(sorted(copies))} "
                             f"{', '.join(f'{p:g}' for p in polls)}s from now")
            self._poll_targets[league_id] = copies
            self._poll_hops[league_id] = hop
            self._poll_senders[league_id] = senders
            self._pollers[league_id] = asyncio.ensure_future(
                self._poll_for_local(league_id, list(copies.values()), polls))

    async def _poll_for_local(self, league_id: tuple, others: List[League], polls: List[float]):
        """Ask the hub at each of polls (seconds from now) whether it has a
        packet for any of these copies of one league yet, and sync that league
        as soon as it has.

        A poll due while a sync or its maintenance runs waits for it to end,
        then stands for every poll that came due meanwhile, so a long game run
        can't use up the schedule without asking. Syncs meanwhile don't end the
        schedule: nothing ties what they fetched to the packet waited for."""
        loop = asyncio.get_running_loop()
        start = loop.time()
        names = ", ".join(sorted(league.key for league in others))
        try:
            i = 0
            while i < len(polls):
                if not await self._until(start + polls[i]) or not await self._idle():
                    return  # shutting down
                # Polls that came due while a sync ran: this one asks for them all
                while i + 1 < len(polls) and start + polls[i + 1] <= loop.time():
                    i += 1
                at, i = polls[i], i + 1
                try:
                    found = await NovaHubClient(self.config_path, verbose=self.verbose,
                                                token_cache=self._token_cache).waiting(others)
                except Exception as e:  # best effort: the next sync fetches it anyway
                    self.log("WARNING", f"Could not ask the hub for {names}: {e}")
                    continue
                # Asked for even if a sync ran meanwhile: that one may have been
                # another league's. At worst the league's sync finds nothing.
                if found:
                    copies = {lg.key for lg in config_leagues(self.config)
                              if lg.enabled and (lg.game_type.upper(), lg.number) == league_id}
                    # A sync already pending for this league keeps its hop:
                    # two finds merged into one sync are one step (#129 F4)
                    hop = self._nudge_started.setdefault(
                        league_id, self._poll_hops.get(league_id, 0) + 1)
                    limit = self.config["daemon"].get("local_nudge_hops",
                                                      DEFAULT_LOCAL_NUDGE_HOPS)
                    self.log("INFO", f"The hub has a packet for {', '.join(found)} "
                                     f"({at:g}s after sending): syncing "
                                     f"{', '.join(sorted(copies))} now"
                                     + ("" if hop <= limit else
                                        f"; the {hop - 1} answers in a row before this one are"
                                        f" local_nudge_hops' limit, so any packet this sync"
                                        f" sends waits for the regular sync"))
                    self._ask(copies)
                    senders = self._poll_senders.get(league_id, set())
                    rest = [lg for lg in others if lg.key not in senders]
                    if set(found) <= senders and rest and i < len(polls) and hop <= limit:
                        # Only a sender had something (an answer, or another
                        # packet): the other copies' packet may still be on its
                        # way, so keep asking for those, a sync from here on
                        # one further along the chain
                        others = rest
                        names = ", ".join(sorted(lg.key for lg in others))
                        self._poll_hops[league_id] = hop
                        self._poll_targets[league_id] = {lg.key: lg for lg in others}
                        continue
                    return
            self.log("INFO", f"No packet for {names} at the hub {polls[-1]:g}s after sending; "
                             f"the next sync fetches it")
        finally:
            if self._pollers.get(league_id) is asyncio.current_task():
                del self._pollers[league_id]
                self._poll_targets.pop(league_id, None)
                self._poll_hops.pop(league_id, None)
                self._poll_senders.pop(league_id, None)

    async def _until(self, when: float) -> bool:
        """Sleep until the loop's clock reads `when`. False on shutdown."""
        try:
            await asyncio.wait_for(self._shutdown_event.wait(),
                                   timeout=max(0.0, when - asyncio.get_running_loop().time()))
            return False
        except asyncio.TimeoutError:
            return not self._shutdown

    async def _idle(self) -> bool:
        """Wait until no sync is running. False on shutdown."""
        if self._sync_idle.is_set():
            return not self._shutdown
        idle = asyncio.ensure_future(self._sync_idle.wait())
        shutdown = asyncio.ensure_future(self._shutdown_event.wait())
        try:
            await asyncio.wait({idle, shutdown}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for f in (idle, shutdown):
                f.cancel()
        return not self._shutdown

    async def _upload_replies(self, nudged: Optional[Dict[tuple, int]] = None,
                              only: Optional[Set[str]] = None):
        """Send what maintenance just wrote, rather than at the next sync: from
        the leagues it ran for (only), or every league"""
        try:
            client = self._client()
            if self.config["daemon"].get("outbound_watch"):
                # As for any sync: a packet a player's game may still be
                # writing waits, and the watch sends it once it has settled
                client.outbound_settle = self.config["daemon"].get("outbound_settle", 3)
                # But give what the game just wrote that long first, so its
                # replies go in this pass: left to the watch, they'd go in an
                # ordinary sync, which starts a chain of polls afresh (#123 F11)
                if client.outbound_settle and not await self._until(
                        asyncio.get_running_loop().time() + client.outbound_settle):
                    return
            await client.run(locked=True, upload_only=True, only=only)
            uploaded = client.metrics.get("total_uploaded", 0)
            errors = len(client.metrics.get("errors", []))
            self.stats["packets_uploaded"] += uploaded
            self.stats["errors"] += errors
            self.log("INFO", f"Post-maintenance upload: uploaded={uploaded}, errors={errors}")
            self._nudge(client.metrics.get("leagues", {}), chain=nudged)
        except Exception as e:
            self.log("ERROR", f"Post-maintenance upload failed: {e}")
            self.stats["errors"] += 1
            if self.verbose:
                traceback.print_exc()

    async def _run_scheduled_maintenance(self):
        """Run scheduled maintenance for all leagues"""
        if not await self._hold_lock():
            return
        try:
            self.log("INFO", "=" * 50)
            self.log("INFO", "Starting scheduled maintenance")
            await self._run_maintenance("scheduled")
            self._last_maintenance = datetime.now()
        finally:
            self._lock.release()

    def _leagues(self) -> Dict[str, League]:
        """The enabled leagues that run maintenance (have a game_folder), by
        key as the runner and the client's metrics name them: BRE_015, or
        BRE_013@sj1 for another client's copy (#79)."""
        return {
            league.key: league for league in config_leagues(self.config)
            if league.enabled and league.config.get("game_folder")
        }

    def _maintained(self) -> Dict[str, dict]:
        """As _leagues, each with its config."""
        return {key: league.config for key, league in self._leagues().items()}

    def _requesting(self) -> Dict[str, dict]:
        """The maintained BRE and FE leagues that send a recon request: the
        league's own recon_request, else [daemon]'s."""
        default = self.config["daemon"].get("recon_request", True)
        return {
            key: league.config for key, league in self._leagues().items()
            if league.game_type.upper() in RECON_REQUEST_GAMES
            and league.config.get("recon_request", default)
        }

    def _request_due(self, now: datetime) -> bool:
        """The first request goes after the first maintenance, then one every
        recon_request_interval minutes. Not tied to the maintenance schedule:
        the next maintenance, whenever it runs, sends what a request queued."""
        if self._last_maintenance is None or not self._requesting():
            return False
        if self._last_request is None:
            return True
        interval = timedelta(minutes=self.config["daemon"]["recon_request_interval"])
        return now - self._last_request >= interval

    async def _run_recon_requests(self):
        """Queue a recon request in each league that sends one."""
        if not await self._hold_lock():
            return
        try:
            daemon = self.config["daemon"]
            timeout = daemon.get("maintenance_timeout", 300)
            leagues = self._leagues()
            for key, league_config in self._requesting().items():
                league = leagues[key]
                result = await self.game_runner.run_maintenance(
                    league.game_type, league.number, league_config, timeout,
                    args=daemon["recon_request_args"], what="recon request",
                    identity=league.identity)
                if not result.success:
                    self.stats["errors"] += 1
            # Also after a failure: retrying every 10 s would not help.
            self._last_request = datetime.now()
        finally:
            self._lock.release()

    def _due_on_download(self, synced: dict) -> Set[str]:
        """The leagues a sync downloaded packets for that run maintenance when
        packets arrive. synced is the client's metrics["leagues"]."""
        maintained = self._maintained()
        return {
            key for key, counts in synced.items()
            if counts.get("downloaded") and key in maintained
            and self._on_download(maintained[key])
        }

    async def _run_triggered_maintenance(self, due: Set[str]):
        """Run maintenance for the leagues in due, which packets just arrived for"""
        self.log("INFO", "Starting triggered maintenance (packets arrived)")
        await self._run_maintenance("packet-triggered", only=due)
        # Also reset the schedule, but only if every league ran: one left out
        # would otherwise wait as long as packets keep arriving
        if due >= set(self._maintained()):
            self._last_maintenance = datetime.now()

    async def _run_maintenance(self, reason: str, only: Optional[Set[str]] = None):
        """Run maintenance for all enabled leagues, or those named in only"""
        timeout = self.config["daemon"].get("maintenance_timeout", 300)

        try:
            results = await self.game_runner.run_all_maintenance(
                timeout_per_league=timeout, only=only
            )

            success_count = sum(1 for r in results.values() if r.success)
            fail_count = sum(1 for r in results.values() if not r.success)

            self.stats["maintenance_count"] += 1

            self.log(
                "INFO",
                f"Maintenance complete ({reason}): success={success_count}, failed={fail_count}"
            )

            # Log individual results
            for league_key, result in results.items():
                if result.success:
                    self.log(
                        "INFO",
                        f"  {league_key}: OK ({result.duration_seconds:.1f}s)"
                    )
                else:
                    self.log(
                        "ERROR",
                        f"  {league_key}: FAILED - {result.error}"
                    )
                    self.stats["errors"] += 1

            self._check_inbound(results)
            self._prune_logs()

        except Exception as e:
            self.log("ERROR", f"Maintenance failed: {e}")
            self.stats["errors"] += 1
            if self.verbose:
                traceback.print_exc()

    def _prune_logs(self):
        """Age out the game logs, at most once an hour: log_dir can hold tens of
        thousands of them, and a run every few minutes needn't read it each time."""
        now = time.monotonic()
        if self._last_log_prune is not None and now - self._last_log_prune < LOG_PRUNE_EVERY:
            return
        self._last_log_prune = now
        try:
            self.game_runner.prune_logs()
        except Exception as e:
            self.log("WARNING", f"Pruning game logs failed: {e}")

    def _check_inbound(self, results: Dict[str, GameRunResult]):
        """Warn about, and record for metrics.json, any packet maintenance left
        in inbound. Only leagues that ran are judged; nothing downloads while
        maintenance holds the lock, so everything there was there before it.
        A league that did not run keeps what its last run left."""
        unprocessed: Dict[str, List[str]] = dict(self._unprocessed or {})
        for league in config_leagues(self.config):
            league_key = league.key
            if league_key not in results or not league.config.get("inbound_dir"):
                continue
            names = unprocessed_packets(league.config["inbound_dir"])
            unprocessed[league_key] = names
            if names:
                self.log(
                    "WARNING",
                    f"  {league_key}: {len(names)} file(s) still in inbound after "
                    f"maintenance: {', '.join(names)}"
                )
        self._unprocessed = unprocessed

    def _setup_signal_handlers(self):
        """Setup handlers for graceful shutdown"""
        self._loop = asyncio.get_event_loop()

        if sys.platform != "win32":
            # Unix-like systems
            for sig in (signal.SIGINT, signal.SIGTERM):
                self._loop.add_signal_handler(sig, self._handle_signal, sig)
            # Sync now (#78): systemctl kill --kill-whom=main -s USR1 nova-client@sj2
            self._loop.add_signal_handler(signal.SIGUSR1, self._ask_sync)
        else:
            # Windows - use signal module (works for SIGINT/Ctrl+C)
            signal.signal(signal.SIGINT, self._handle_signal_windows)

    def _handle_signal(self, sig):
        """Handle shutdown signal (Unix)"""
        self.log("INFO", f"Received signal {sig.name}, initiating shutdown...")
        self._shutdown = True
        self._shutdown_event.set()

    def _handle_signal_windows(self, signum, frame):
        """Handle shutdown signal (Windows)"""
        self.log("INFO", f"Received signal {signum}, initiating shutdown...")
        self._shutdown = True
        # Use call_soon_threadsafe since signal handler runs in different context
        self._loop.call_soon_threadsafe(self._shutdown_event.set)

    def _print_stats(self):
        """Print daemon statistics"""
        self.log("INFO", "=" * 50)
        self.log("INFO", "Daemon Statistics:")
        self.log("INFO", f"  Started: {self.stats['start_time']}")
        self.log("INFO", f"  Sync cycles: {self.stats['sync_count']}")
        self.log("INFO", f"  Maintenance runs: {self.stats['maintenance_count']}")
        self.log("INFO", f"  Packets uploaded: {self.stats['packets_uploaded']}")
        self.log("INFO", f"  Packets downloaded: {self.stats['packets_downloaded']}")
        self.log("INFO", f"  Errors: {self.stats['errors']}")
        self.log("INFO", "=" * 50)


def main():
    """Main entry point"""
    parser = argparse.ArgumentParser(
        description="Nova Client Daemon - Continuous sync and game maintenance"
    )
    parser.add_argument(
        "--config",
        default="config.toml",
        help="Path to configuration file (default: config.toml)",
    )
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Enable verbose output"
    )
    parser.add_argument(
        "--validate",
        action="store_true",
        help="Validate configuration without running"
    )

    args = parser.parse_args()

    # Validation mode
    if args.validate:
        try:
            # The daemon's own checks ([daemon] settings), then the client's
            config = NovaDaemon._load_config(None, args.config)  # uses no instance state
            daemon = config["daemon"]
            print(f"Configuration: {args.config}")
            print(f"  sync_interval: {daemon.get('sync_interval', 120)}s")
            print(f"  maintenance_interval: {daemon.get('maintenance_interval', 600)}s")
            print(f"  run_maintenance_on_download: {daemon.get('run_maintenance_on_download', True)}")
            for league in config_leagues(config):
                if "run_maintenance_on_download" in league.config:
                    print(f"    {league.section.split('.', 1)[1]}: "
                          f"{league.config['run_maintenance_on_download']}")

            # Also run client validation
            from validator import ClientValidator
            validator = ClientValidator(args.config)
            success = validator.validate()
            validator.print_results()
            sys.exit(0 if success else 1)

        except Exception as e:
            print(f"ERROR: {e}")
            sys.exit(1)

    # Normal daemon mode
    try:
        daemon = NovaDaemon(args.config, verbose=args.verbose)
        asyncio.run(daemon.run())
        sys.exit(0)

    except KeyboardInterrupt:
        print("\nInterrupted by user")
        sys.exit(130)
    except Exception as e:
        print(f"\n{'='*60}", file=sys.stderr)
        print(f"FATAL ERROR", file=sys.stderr)
        print(f"{'='*60}", file=sys.stderr)
        print(f"Exception type: {type(e).__name__}", file=sys.stderr)
        print(f"Exception message: {e}", file=sys.stderr)
        print(f"\nFull traceback:", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        print(f"{'='*60}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
