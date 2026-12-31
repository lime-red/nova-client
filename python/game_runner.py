# game_runner.py
"""
Cross-platform game runner for BRE, Falcon's Eye and Immortal Barons.

Handles running game maintenance commands on both Windows (direct .EXE)
and Linux (via dosemu, or directly for a native game such as Immortal
Barons). Includes locking to prevent concurrent execution with automatic
queuing.
"""

import asyncio
import contextlib
import os
import platform
import re
import shlex
import signal
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Optional, Set

from client import GAME_LETTERS
from identities import DEFAULT, leagues as config_leagues

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None


# Held (flock, exclusive) in the game folder for the whole of each game run,
# so other programs on the host can tell the game is busy with nova and not a
# player: a BBS that finds the game's INUSE.FLG can say "turn maintenance is
# running, one moment" instead of "in use". The asyncio lock below only
# serialises this daemon's own runs and is invisible outside it. To check
# it, try a shared non-blocking flock on the file and let it go at once.
# An 8.3 name, since the game folder is also a DOS directory.
RUN_LOCK_NAME = "NOVARUN.LCK"


@contextlib.asynccontextmanager
async def game_folder_lock(game_folder: Path, log: Callable[[str, str], None]):
    """Hold RUN_LOCK_NAME in game_folder for the duration (POSIX only).

    Blocking, in a thread: an outside check holds the lock (shared) for only
    a moment, and this must not fail because one happened to be under way.
    A lock that can't be taken (read-only folder) is logged and the run goes
    ahead without it: it is information for others, not a guard."""
    if fcntl is None:
        yield
        return
    path = Path(game_folder) / RUN_LOCK_NAME
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError as e:
        log("WARNING", f"Could not open {path} ({e.strerror or e}); running without it")
        yield
        return
    try:
        await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # releases the lock


# [daemon] maintenance_lock: one file every daemon on a host can share, so
# that several daemons (a local league: one BBS, a client ID per copy of the
# game, #78) run their games one at a time, as one daemon's leagues already
# do. Unset, nothing is taken. How often a waiting run tries again.
HOST_LOCK_POLL_SECONDS = 0.5


def _try_lock(fd: int) -> bool:
    """Take an exclusive lock on fd without waiting; False if it is held."""
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError:
        return False
    return True


@contextlib.asynccontextmanager
async def host_maintenance_lock(path: Optional[str], log: Callable[[str, str], None], what: str):
    """Hold [daemon] maintenance_lock for the duration, waiting as long as
    it takes another daemon to let it go. Polled, not a blocking flock in a
    thread, so a shutdown can cancel the wait.

    Unlike NOVARUN.LCK this is a guard, not information: a lock that can't be
    opened stops the run (logged), rather than letting it add to the load the
    setting exists to cap."""
    if not path:
        yield
        return
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o664)
    try:
        if not _try_lock(fd):
            log("INFO", f"{what}: waiting for the host maintenance lock {path} (another daemon's run)")
            started = time.monotonic()
            while not _try_lock(fd):
                await asyncio.sleep(HOST_LOCK_POLL_SECONDS)
            log("INFO", f"{what}: took the host maintenance lock after {time.monotonic() - started:.0f}s")
        yield
    finally:
        os.close(fd)  # releases the lock


# cmd.exe (Windows) and COMMAND.COM (the batch file under dosemu) give these
# a meaning of their own: chaining, redirection, variables. None belongs in a
# game command or its arguments, and a line break would end the batch line.
UNSAFE_COMMAND_CHARS = set('&|<>^%"\r\n')
UNSAFE_PATH_CHARS = set("\r\n")


def unsafe_chars(value: str, unsafe=UNSAFE_COMMAND_CHARS) -> str:
    """The characters in value the game command must not contain, if any."""
    return "".join(sorted(set(str(value)) & unsafe))


def check_command(league_config: dict, game_type: str) -> str:
    """Why this league's game command cannot be run safely; "" if it can."""
    for key, default, unsafe in (
        ("game_command", game_type, UNSAFE_COMMAND_CHARS),
        ("maintenance_args", "PLANETARY", UNSAFE_COMMAND_CHARS),
        ("game_dos_path", "", UNSAFE_PATH_CHARS),
    ):
        bad = unsafe_chars(league_config.get(key, default), unsafe)
        if bad:
            return f"{key} contains {bad!r}, which the command shell would act on"
    return ""


# Games that are native programs, not DOS doors: never run under dosemu.
NATIVE_GAMES = {"IB"}

# Every game run writes a log of its own, BRE_015_20261031_075417.log, so
# log_dir grows by one file per league per run. daemon.log_days, default 30;
# 0 keeps them all.
DEFAULT_LOG_DAYS = 30
# How many failed names a prune warning lists before "and N more".
PRUNE_FAILURES_NAMED = 2


# The names this client gives a run's log, {game_type}_{league_id}_{stamp}.log
# as the runs below write them, for any game it plays and any league number:
# so a league dropped from the config still ages out, and nothing a sysop is
# likely to name a file can match. The game is as the config spells it.
RUN_LOG_NAME = re.compile(
    rf"(?:{'|'.join(GAME_LETTERS)})_\d{{1,3}}(?:@[A-Za-z0-9_-]{{1,32}})?_\d{{8}}_\d{{6}}\.log",
    re.IGNORECASE)


def is_native(game_type: str, league_config: dict) -> bool:
    """Run this league's game directly rather than under dosemu?"""
    return game_type.upper() in NATIVE_GAMES or league_config.get("runner") == "native"


def default_maintenance_args(game_type: str, game_folder: str) -> str:
    """What maintenance runs when maintenance_args is not set."""
    if game_type.upper() == "IB":
        # -data: IB's data directory, which is game_folder
        return f"-maint -data {game_folder}"
    return "PLANETARY"


@dataclass
class GameRunResult:
    """Result of a game run attempt"""
    success: bool
    game_type: str
    league_id: str
    command: str
    output: str = ""
    error: str = ""
    return_code: int = 0
    duration_seconds: float = 0.0
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())
    queued: bool = False  # True if this run was queued behind another


class GameRunner:
    """
    Cross-platform runner for BRE/FE game commands.

    Ensures only one instance of a game runs at a time per game folder.
    Additional requests are queued and executed after the current run completes.
    """

    def __init__(self, config: dict, verbose: bool = False):
        self.config = config
        self.verbose = verbose
        self.is_windows = platform.system() == "Windows"

        # Per-league locks to prevent concurrent execution
        # Key: game_folder path (normalized)
        self._locks: Dict[str, asyncio.Lock] = {}

        # Track pending queue counts per game folder
        self._queue_counts: Dict[str, int] = {}

    def _get_lock(self, game_folder: str) -> asyncio.Lock:
        """Get or create a lock for the given game folder"""
        normalized = str(Path(game_folder).resolve())
        if normalized not in self._locks:
            self._locks[normalized] = asyncio.Lock()
            self._queue_counts[normalized] = 0
        return self._locks[normalized]

    def _get_queue_count(self, game_folder: str) -> int:
        """Get the current queue count for a game folder"""
        normalized = str(Path(game_folder).resolve())
        return self._queue_counts.get(normalized, 0)

    def _increment_queue(self, game_folder: str):
        """Increment the queue count"""
        normalized = str(Path(game_folder).resolve())
        self._queue_counts[normalized] = self._queue_counts.get(normalized, 0) + 1

    def _decrement_queue(self, game_folder: str):
        """Decrement the queue count"""
        normalized = str(Path(game_folder).resolve())
        if normalized in self._queue_counts and self._queue_counts[normalized] > 0:
            self._queue_counts[normalized] -= 1

    def log(self, level: str, message: str):
        """Simple logging"""
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(f"[{timestamp}] [{level}] [GameRunner] {message}")

    def prune_logs(self) -> int:
        """Delete the game runs' logs in log_dir older than daemon.log_days.
        Returns how many went.

        Only a name this client gives a run's log is touched (RUN_LOG_NAME);
        anything else in log_dir is left alone."""
        daemon_config = self.config.get("daemon", {})
        days = daemon_config.get("log_days", DEFAULT_LOG_DAYS)
        if not days:
            return 0
        log_dir = Path(daemon_config.get("log_dir", "./logs")).resolve()
        cutoff = time.time() - days * 86400
        removed = 0
        failed = []
        try:
            entries = list(log_dir.iterdir())
        except OSError:
            return 0
        for entry in entries:
            if not RUN_LOG_NAME.fullmatch(entry.name):
                continue
            try:
                if entry.is_file() and entry.stat().st_mtime < cutoff:
                    entry.unlink()
                    removed += 1
            except OSError as e:
                failed.append((entry.name, e))
        if failed:
            # One line, not one per file: a log_dir the daemon can't write to
            # would fail on every old log at once.
            shown = ", ".join(name for name, _ in failed[:PRUNE_FAILURES_NAMED])
            more = len(failed) - PRUNE_FAILURES_NAMED
            if more > 0:
                shown += f", and {more} more"
            self.log("WARNING", f"Could not prune {len(failed)} game log(s) in {log_dir}: "
                                f"{shown} ({failed[0][1].strerror or failed[0][1]})")
        if removed:
            self.log("INFO", f"Pruned {removed} game log(s) older than {days} days")
        return removed

    async def run_maintenance(
        self,
        game_type: str,
        league_id: str,
        league_config: dict,
        timeout: float = 300.0,
        args: Optional[str] = None,
        what: str = "maintenance",
        identity: str = DEFAULT,
    ) -> GameRunResult:
        """
        Run maintenance command for a league.

        Args:
            game_type: "BRE" or "FE"
            league_id: League number (e.g., "555")
            league_config: League configuration from config.toml
            timeout: Maximum seconds to wait for game to complete
            args: run the game with these instead of maintenance_args, under
                the same locks (the daemon's recon request: "REQUEST")
            what: what the run is called in the log
            identity: the client whose copy of the league this is (#79); it
                goes into the run's log name, so two copies' logs differ

        Returns:
            GameRunResult with success status and output
        """
        as_whom = "" if identity == DEFAULT else f" as {identity}"
        log_stem = f"{game_type}_{league_id}" + ("" if identity == DEFAULT else f"@{identity}")
        if args is not None:
            league_config = {**league_config, "maintenance_args": args}
        game_folder = league_config.get("game_folder")
        if not game_folder:
            return GameRunResult(
                success=False,
                game_type=game_type,
                league_id=league_id,
                command="",
                error="game_folder not configured for this league"
            )

        game_folder_path = Path(game_folder)
        if not game_folder_path.exists():
            return GameRunResult(
                success=False,
                game_type=game_type,
                league_id=league_id,
                command="",
                error=f"game_folder does not exist: {game_folder}"
            )

        # Get command configuration
        game_command = league_config.get("game_command", game_type)
        maintenance_args = league_config.get(
            "maintenance_args", default_maintenance_args(game_type, game_folder)
        )

        # Build full command string for logging
        full_command = f"{game_command} {maintenance_args}"

        refused = check_command(league_config, game_type)
        if refused:
            return GameRunResult(
                success=False,
                game_type=game_type,
                league_id=league_id,
                command=full_command,
                error=refused,
            )

        # Acquire lock (queue if another run is in progress)
        lock = self._get_lock(game_folder)
        was_queued = lock.locked()

        if was_queued:
            queue_pos = self._get_queue_count(game_folder) + 1
            self._increment_queue(game_folder)
            self.log("INFO", f"Queued {game_type} {league_id} {what} (position {queue_pos})")

        start_time = datetime.now()

        async with lock:
            if was_queued:
                self._decrement_queue(game_folder)
                self.log("INFO", f"Starting queued {game_type} {league_id} {what}")
            else:
                self.log("INFO", f"Starting {game_type} {league_id}{as_whom} {what}: {full_command}")

            try:
                async with host_maintenance_lock(
                    self.config.get("daemon", {}).get("maintenance_lock"), self.log,
                    f"{game_type} {league_id}{as_whom}",
                ), game_folder_lock(game_folder_path, self.log):
                    if self.is_windows:
                        result = await self._run_windows(
                            game_folder_path, game_command, maintenance_args, timeout
                        )
                    elif is_native(game_type, league_config):
                        result = await self._run_native(
                            game_type, league_id, game_folder_path, game_command,
                            maintenance_args, timeout, log_stem=log_stem,
                        )
                    else:
                        result = await self._run_linux_dosemu(
                            game_type, league_id, league_config, timeout, log_stem=log_stem
                        )

                duration = (datetime.now() - start_time).total_seconds()
                result.duration_seconds = duration
                result.queued = was_queued
                result.game_type = game_type
                result.league_id = league_id
                result.command = full_command

                if result.success:
                    self.log("INFO", f"Completed {game_type} {league_id} {what} in {duration:.1f}s")
                else:
                    self.log("ERROR", f"Failed {game_type} {league_id} {what}: {result.error}")

                return result

            except asyncio.TimeoutError:
                duration = (datetime.now() - start_time).total_seconds()
                self.log("ERROR", f"Timeout running {game_type} {league_id} after {timeout}s")
                return GameRunResult(
                    success=False,
                    game_type=game_type,
                    league_id=league_id,
                    command=full_command,
                    error=f"Timeout after {timeout} seconds",
                    duration_seconds=duration,
                    queued=was_queued
                )
            except Exception as e:
                duration = (datetime.now() - start_time).total_seconds()
                self.log("ERROR", f"Exception running {game_type} {league_id}: {e}")
                return GameRunResult(
                    success=False,
                    game_type=game_type,
                    league_id=league_id,
                    command=full_command,
                    error=str(e),
                    duration_seconds=duration,
                    queued=was_queued
                )

    async def _run_windows(
        self,
        game_folder: Path,
        game_command: str,
        args: str,
        timeout: float
    ) -> GameRunResult:
        """
        Run game on Windows via direct subprocess execution.

        The game must be run from its game folder (cwd) because it cannot
        handle being called with a full path.

        Uses synchronous subprocess.run in a thread executor because
        asyncio's subprocess has issues on Windows with console apps.
        """
        import subprocess

        # Build command - game_command might be just "BRE" or a full path
        exe_path: str
        if not game_command.lower().endswith('.exe'):
            # Assume it's in the game folder
            exe_path_candidate = game_folder / f"{game_command}.EXE"
            if not exe_path_candidate.exists():
                # Try without .EXE extension (might be in PATH)
                exe_path = game_command
            else:
                exe_path = str(exe_path_candidate)
        else:
            exe_path = game_command

        # Split args if it's a string
        if isinstance(args, str):
            cmd_args = args.split()
        else:
            cmd_args = list(args)

        # Build full command list
        full_cmd = [str(exe_path)] + cmd_args

        if self.verbose:
            self.log("DEBUG", f"Running: {' '.join(full_cmd)} in {game_folder}")

        def run_sync():
            """Run the subprocess synchronously (called in thread executor)"""
            try:
                # Use shell=True to run through cmd.exe for DOS/legacy program compatibility.
                # Without shell=True, subprocess.run fails with WinError 87 on DOS executables
                # because they can't handle the way Python sets up process I/O handles.
                # list2cmdline quotes a game folder with a space in it; the
                # characters cmd.exe would act on were refused before this.
                cmd_str = subprocess.list2cmdline(full_cmd)

                process = subprocess.Popen(
                    cmd_str,
                    cwd=str(game_folder),
                    shell=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                try:
                    stdout, stderr = process.communicate(timeout=timeout)
                except subprocess.TimeoutExpired:
                    # Killing cmd.exe alone, as subprocess.run does, leaves the
                    # game running with our pipes open, and reading them to the
                    # end then waits for it forever. Kill the whole tree.
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                        capture_output=True,
                    )
                    try:
                        process.communicate(timeout=30)
                    except subprocess.TimeoutExpired:
                        process.kill()
                    return {
                        "success": False,
                        "output": "",
                        "return_code": -1,
                        "error": f"Timeout after {timeout} seconds"
                    }
                return {
                    "success": process.returncode == 0,
                    "output": stdout.decode('utf-8', errors='replace') +
                              stderr.decode('utf-8', errors='replace'),
                    "return_code": process.returncode,
                    "error": "" if process.returncode == 0 else f"Exit code: {process.returncode}"
                }
            except FileNotFoundError:
                return {
                    "success": False,
                    "output": "",
                    "return_code": -1,
                    "error": f"Executable not found: {exe_path}"
                }
            except OSError as e:
                return {
                    "success": False,
                    "output": "",
                    "return_code": -1,
                    "error": f"OS error: {e}"
                }

        # Run in thread executor to not block the event loop
        result = await asyncio.to_thread(run_sync)

        return GameRunResult(
            success=result["success"],
            game_type="",  # Will be filled in by caller
            league_id="",  # Will be filled in by caller
            command="",    # Will be filled in by caller
            output=result["output"],
            error=result["error"],
            return_code=result["return_code"]
        )

    async def _run_native(
        self,
        game_type: str,
        league_id: str,
        game_folder: Path,
        game_command: str,
        args: str,
        timeout: float,
        log_stem: Optional[str] = None,
    ) -> GameRunResult:
        """Run a native game (Immortal Barons) directly, from its folder.

        Output goes to a log in log_dir, as dosemu's transcript does. The game
        runs in a session of its own so that a timeout or shutdown kills it
        and anything it started.
        """
        daemon_config = self.config.get("daemon", {})
        log_dir = Path(daemon_config.get("log_dir", "./logs")).resolve()
        log_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        log_file = log_dir / f"{log_stem or f'{game_type}_{league_id}'}_{timestamp}.log"

        argv = [game_command, *shlex.split(args)]
        if self.verbose:
            self.log("DEBUG", f"Running: {shlex.join(argv)} in {game_folder}")
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=str(game_folder.resolve()),
                start_new_session=True,
            )
        except OSError as e:
            return GameRunResult(
                success=False, game_type="", league_id="", command="",
                error=f"Could not start {game_command}: {e}", return_code=-1,
            )
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout=timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            self._kill_tree(process.pid)
            await process.wait()
            raise

        output = stdout.decode(errors="replace") if stdout else ""
        try:
            log_file.write_text(output)
        except OSError as e:
            self.log("WARNING", f"Could not write {log_file}: {e}")
        return_code = process.returncode if process.returncode is not None else -1

        error = ""
        if return_code != 0:
            # Immortal Barons exits 1 on a new transport fault after doing
            # its work; its last lines say which. One line, for the journal.
            lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
            error = " | ".join([f"Exit code: {return_code}", f"log: {log_file}", *lines[-3:]])[:700]

        return GameRunResult(
            success=return_code == 0,
            game_type="",
            league_id="",
            command="",
            output=output,
            error=error,
            return_code=return_code,
        )

    async def _run_linux_dosemu(
        self,
        game_type: str,
        league_id: str,
        league_config: dict,
        timeout: float,
        log_stem: Optional[str] = None,
    ) -> GameRunResult:
        """
        Run game on Linux via dosemu.

        Uses the same approach as nova-hub's dosemu_runner.
        """
        # Get dosemu configuration from daemon config
        daemon_config = self.config.get("daemon", {})
        dosemu_path = daemon_config.get("dosemu_path", "/usr/bin/dosemu")
        dosemu_config_dir = daemon_config.get("dosemu_config_dir", "./dosemu_configs")

        # Absolute too, for the same reason: it becomes the subprocess cwd.
        game_folder = Path(league_config["game_folder"]).resolve()
        game_dos_path = league_config.get("game_dos_path", "C:\\GAMES\\BRE")
        game_command = league_config.get("game_command", game_type)
        maintenance_args = league_config.get("maintenance_args", "PLANETARY")

        full_command = f"{game_command} {maintenance_args}"

        # These paths are resolved to absolute deliberately. dosemu_config_dir
        # and log_dir default to "./..." - relative to the daemon's working
        # directory - but the subprocess below runs with cwd=game_folder,
        # because the game must be started from its own directory. A relative
        # path therefore lands somewhere entirely different, and script(1) dies
        # with "cannot open logs/...: No such file or directory" and exit 1
        # before dosemu is ever reached, leaving no log to explain why.
        config_dir = Path(dosemu_config_dir).resolve()
        config_dir.mkdir(parents=True, exist_ok=True)

        drives = self._dosemu_drives(daemon_config.get("dosemu_drives") or {})

        # Generate dosemu config
        conf_file = config_dir / f"{game_type.lower()}_{league_id}.conf"
        self._write_dosemu_config(conf_file, drives)

        # Create batch file to run the command
        batch_file = game_folder / "NOVAMNT.BAT"
        self._create_batch_file(batch_file, full_command, game_dos_path, drives)

        # Prepare log file for output capture
        log_dir = Path(daemon_config.get("log_dir", "./logs")).resolve()
        log_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        log_file = log_dir / f"{log_stem or f'{game_type}_{league_id}'}_{timestamp}.log"

        try:
            # Run dosemu with the batch file
            # -K <dir> -E <name>, not a bare host path to the batch file.
            #
            # The bare-path form remaps C: to the batch file's own directory.
            # This batch then does `C:` and `CD <game_dos_path>`, which no
            # longer resolves - so the game never runs, while dosemu exits 0 and
            # the transcript looks ordinary. Verified on novahub-hl against a
            # March-2026 transcript from the same host and config.
            #
            # -K leaves C: as the configured drive_c and runs the named program
            # from <dir>, which is what the batch has always assumed.
            cmd = [
                dosemu_path,
                "-f", str(conf_file),
                "-K", str(batch_file.parent),
                "-E", batch_file.name,
            ]

            # Use script command to capture output including ANSI codes
            import shlex
            dosemu_cmd = " ".join([shlex.quote(str(c)) for c in cmd])
            # -e is load-bearing: without it script(1) reports its *own* exit
            # status, which is 0 even when dosemu died on startup, so a failed
            # maintenance run looked successful. -e returns the child's status.
            script_cmd = ["script", "-e", "-c", dosemu_cmd, str(log_file)]

            # dosemu2 refuses to start unless TERM names a terminal that can
            # clear the screen and position the cursor. Under systemd there is
            # no controlling terminal, so script(1) sets TERM=dumb and dosemu
            # exits 1 with "Your terminal lacks the ability to clear the
            # screen", leaving a ~330-byte log. Pin TERM, the same way
            # nova-hub's DosemuRunner does - this is that identical bug, and it
            # only shows up once the daemon runs as a service rather than from
            # a shell. A healthy log is ~19-26 KB with the FDPP kernel banner.
            env = os.environ.copy()
            env["TERM"] = daemon_config.get("dosemu_term", "linux")

            process = await asyncio.create_subprocess_exec(
                *script_cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=str(game_folder),
                env=env,
            )

            try:
                stdout, _ = await asyncio.wait_for(
                    process.communicate(),
                    timeout=timeout
                )
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._kill_tree(process.pid)
                await process.wait()
                raise

            # script(1) merges its own stderr into what we capture here. That
            # is the ONLY place a failure to even start the transcript shows up
            # - "cannot open logs/...: No such file or directory" and the like.
            # It used to be captured and then dropped, so the single line that
            # explained the failure never reached the journal and there was no
            # log file to find it in either. Keep it.
            captured = stdout.decode(errors="replace").strip() if stdout else ""

            return_code = process.returncode if process.returncode is not None else -1

            # On success the transcript is the log file; script also echoes it
            # to stdout, so prefer the file and ignore the duplicate.
            output = ""
            if log_file.exists():
                output = log_file.read_text(errors="replace")
            elif captured:
                output = captured

            error = ""
            if return_code != 0:
                error = self._describe_failure(return_code, log_file, captured, output)

            if return_code == 0:
                self.log("DEBUG", f"dosemu transcript: {log_file} ({len(output)} bytes)")

            return GameRunResult(
                success=return_code == 0,
                game_type="",
                league_id="",
                command="",
                output=output,
                error=error,
                return_code=return_code
            )

        finally:
            # Cleanup batch file
            batch_file.unlink(missing_ok=True)

    @staticmethod
    def _kill_tree(pid: int) -> None:
        """SIGKILL pid, every process under it, and every process in their sessions.

        script(1) runs dosemu in a session of its own, on a pty of its own, so
        neither killing script nor its process group reaches dosemu. All
        dosemu would get is the pty's hangup, which it need not act on, and it
        would go on holding the game's files after a timeout or shutdown. The
        sessions catch a process whose parent has already exited: it is
        reparented to init, out of the tree, but it is still in dosemu's
        session (#32; the hub's runner does the same, lime/nova-hub#97).
        """
        parent: Dict[int, int] = {}
        session: Dict[int, int] = {}
        for stat in Path("/proc").glob("[0-9]*/stat"):
            try:
                fields = stat.read_text().rsplit(")", 1)[1].split()
                child = int(stat.parent.name)
                parent[child], session[child] = int(fields[1]), int(fields[3])
            except (OSError, IndexError, ValueError):
                continue
        children: Dict[int, list] = {}
        for child, ppid in parent.items():
            children.setdefault(ppid, []).append(child)
        tree, stack = set(), [pid]
        while stack:
            current = stack.pop()
            tree.add(current)
            stack.extend(children.get(current, []))
        # Never our own session: script and a native game each lead their own,
        # so only a daemon started oddly could share one, and then this would
        # kill the daemon.
        sessions = {session[p] for p in tree if p in session} - {os.getsid(0)}
        targets = tree | {p for p, sid in session.items() if sid in sessions}
        for target in targets - {os.getpid()}:
            try:
                os.kill(target, signal.SIGKILL)
            except ProcessLookupError:
                pass

    @staticmethod
    def _describe_failure(
        return_code: int, log_file: Path, captured: str, output: str
    ) -> str:
        """Build an error line that says what actually went wrong.

        This ends up in the daemon's ERROR line and therefore in the journal,
        which is usually the only thing anyone reads. A bare "Exit code: 1" -
        which is all this used to say - sends you looking for a log that in the
        worst case does not exist, because not being able to write it was the
        failure.
        """
        parts = [f"Exit code: {return_code}"]

        if not log_file.exists():
            # Diagnostic in itself: script never got as far as a transcript.
            parts.append(f"no transcript written to {log_file}")
        else:
            parts.append(f"transcript: {log_file}")
            # dosemu2 refusing to start leaves a ~330-byte log; a healthy run is
            # 19-26 KB. Size alone tells you which you are looking at.
            size = log_file.stat().st_size
            if size < 1024:
                parts.append(f"transcript is only {size} bytes, so dosemu likely never booted")

        # script's own stderr first - that is the direct cause when there is
        # one. Otherwise the tail of the transcript, where dosemu says why.
        source = captured if captured else output
        lines = [ln.strip() for ln in source.splitlines() if ln.strip()]
        # script's own bookkeeping says nothing about the failure.
        lines = [
            ln for ln in lines
            if not ln.startswith("Script started") and ln != "Script done."
        ]
        # Collapsed onto one line: journald splits on newlines, and a failure
        # split across several entries is much harder to read than one long one.
        detail = " | ".join(lines[-3:])
        if detail:
            parts.append(detail[:500])

        return " - ".join(parts)

    @staticmethod
    def _dosemu_drives(drives: dict) -> Dict[str, str]:
        """[daemon] dosemu_drives, checked: {"M": "/opt/eqx/bbs"} -> {"M": ...}.

        For games installed where the BBS sees them through a redirected
        drive (an M: that lredir maps to a host directory) rather than under
        drive_c: their own config files hold those drive paths, so the
        maintenance run needs the same drive, not just a CD into the folder.
        """
        checked = {}
        for letter, path in drives.items():
            letter = str(letter).rstrip(":").upper()
            if len(letter) != 1 or not letter.isalpha() or letter == "C":
                raise ValueError(f"dosemu_drives: {letter!r} is not a drive letter other than C")
            if not Path(path).is_absolute():
                raise ValueError(f"dosemu_drives: {letter}: must be an absolute host path, not {path!r}")
            checked[letter] = str(path)
        return checked

    def _write_dosemu_config(self, conf_file: Path, drives: Optional[Dict[str, str]] = None):
        """Write dosemu configuration file"""
        conf_content = """# Nova Client dosemu configuration
$_layout = "us"
$_floppy_a = ""
$_xms = (8192)
$_ems = (8192)
$_X = ""
$_vga = "off"
$_graphics = "off"
$_com1 = ""
$_com2 = ""
$_quiet = (1)
"""
        if drives:
            # dosemu2 lets lredir map only the host paths listed here
            conf_content += f'$_lredir_paths = "{" ".join(drives.values())}"\n'
        conf_file.write_text(conf_content)

    def _create_batch_file(
        self, batch_file: Path, command: str, game_dos_path: str,
        drives: Optional[Dict[str, str]] = None,
    ):
        """Create DOS batch file to run the game command"""
        # Extract drive letter if present
        drive_letter = ""
        if len(game_dos_path) >= 2 and game_dos_path[1] == ':':
            drive_letter = game_dos_path[:2]

        batch_content = "@ECHO OFF\n"
        batch_content += "ECHO Nova Client Maintenance Starting\n"
        for letter, path in (drives or {}).items():
            batch_content += f"lredir -f {letter}: {path}\n"

        if drive_letter:
            batch_content += f"{drive_letter}\n"
            batch_content += f"CD {game_dos_path}\n"
        else:
            batch_content += f"CD {game_dos_path}\n"

        batch_content += f"{command}\n"
        batch_content += "ECHO Nova Client Maintenance Complete\n"
        batch_content += "EXIT\n"

        batch_file.write_text(batch_content)

    async def run_all_maintenance(
        self,
        timeout_per_league: float = 300.0,
        only: Optional[Set[str]] = None,
    ) -> Dict[str, GameRunResult]:
        """
        Run maintenance for all enabled leagues, or those of them named in
        only, by key ("BRE_555").

        Returns:
            Dict mapping league keys (e.g., "BRE_555") to their results
        """
        results = {}
        # Every identity's leagues (#79), one after another: one daemon's runs
        # never overlap, however many clients it signs in as.
        for league in config_leagues(self.config):
            if not league.enabled:
                continue
            if only is not None and league.key not in only:
                continue

            # Skip if no game_folder configured
            if not league.config.get("game_folder"):
                self.log("DEBUG", f"Skipping {league.section} - no game_folder configured")
                continue

            result = await self.run_maintenance(
                league.game_type, league.number, league.config, timeout_per_league,
                identity=league.identity,
            )
            results[league.key] = result

        return results
