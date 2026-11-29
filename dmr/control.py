"""Process control for the research bot: single-instance lock, detached start, clean stop, health.

Used by the bot itself and by the OpenBot MCP bridge (dmr/mcp_server.py). This module never touches
credentials (no keystore import; enforced by tests/test_static.py) and never sends network requests.
It is the only module in the package allowed to start a process.

Desired state: `bot_stop` (or Ctrl+C) writes data/bot.disabled, so the watchdog does not restart a bot
the user stopped. `bot_start` removes it. A bot that disappears while the desired state is "running"
and without a recorded clean exit is reported as `down` and may be restarted.
"""
import json
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import config

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
# Exit reasons after which the watchdog must NOT restart automatically.
NO_AUTO_RESTART = frozenset({"stopped_by_user", "auth_failures", "missing_or_invalid_keys", "once"})
STALE_AFTER_S = 20 * 60  # running but no status update for this long -> "stalled"


class BotAlreadyRunning(RuntimeError):
    pass


@dataclass(frozen=True)
class Paths:
    root: Path

    @property
    def data(self) -> Path:
        return self.root / "data"

    @property
    def lock(self) -> Path:
        return self.data / "bot.lock"

    @property
    def status(self) -> Path:
        return self.data / "bot_status.json"

    @property
    def stop(self) -> Path:
        return self.data / "bot.stop"

    @property
    def disabled(self) -> Path:
        return self.data / "bot.disabled"

    @property
    def log(self) -> Path:
        return self.data / "logs" / "bot.log"

    @property
    def db(self) -> Path:
        return self.data / "dmr.sqlite3"

    @property
    def venv_python(self) -> Path:
        return self.root / ".venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")

    @property
    def bot_script(self) -> Path:
        return self.root / "bot.py"


DEFAULT = Paths(config.ROOT)


@contextmanager
def single_instance(path: Path, attempts: int = 1, delay_s: float = 0.3):
    """Exclusive, non-blocking lock on `path`. Raises BotAlreadyRunning if another holder exists."""
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+")
    unlock = None
    for i in range(attempts):
        try:
            try:
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                unlock = lambda: (f.seek(0), msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1))  # noqa: E731
            except ImportError:  # non-Windows
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                unlock = lambda: fcntl.flock(f.fileno(), fcntl.LOCK_UN)  # noqa: E731
            break
        except OSError:
            if i + 1 < attempts:
                time.sleep(delay_s)
    if unlock is None:
        f.close()
        raise BotAlreadyRunning("another bot is already running on this project")
    try:
        yield
    finally:
        try:
            unlock()
        finally:
            f.close()


def is_running(paths: Paths = DEFAULT) -> bool:
    """True while a bot holds the lock. Probing never blocks and never starts anything."""
    if not paths.lock.exists():
        return False
    try:
        with single_instance(paths.lock):
            return False
    except BotAlreadyRunning:
        return True


def read_status(paths: Paths = DEFAULT) -> dict | None:
    try:
        return json.loads(paths.status.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None


def desired_state(paths: Paths = DEFAULT) -> str:
    return "stopped" if paths.disabled.exists() else "running"


def health(paths: Paths = DEFAULT, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    running = is_running(paths)
    status = read_status(paths)
    exit_info = None if running else (status or {}).get("exit")  # a previous exit is irrelevant once running
    age = None
    if status and status.get("updated_at"):
        age = int((now - datetime.fromisoformat(status["updated_at"])).total_seconds())
    desired = desired_state(paths)
    if running:
        state = "stalled" if age is not None and age > STALE_AFTER_S else "running"
    elif status is None:
        state = "never_started"
    elif exit_info and exit_info.get("reason") in NO_AUTO_RESTART:
        state = exit_info["reason"]
    else:
        state = "down"
    needs_restart = (not running and desired == "running" and state in ("down", "never_started")
                     and status is not None)
    return {"state": state, "running": running, "desired_state": desired, "needs_restart": needs_restart,
            "status_age_s": age, "exit": exit_info}


def start_background(paths: Paths = DEFAULT, popen=subprocess.Popen, wait_s: float = 20.0,
                     poll_s: float = 0.5, sleep=time.sleep) -> dict:
    """Start the bot detached from any terminal. Never starts a second instance."""
    if is_running(paths):
        return {"started": False, "already_running": True, "health": health(paths)}
    if not paths.venv_python.exists():
        return {"started": False, "error": f"project .venv not found at {paths.venv_python}"}
    paths.data.mkdir(parents=True, exist_ok=True)
    for marker in (paths.disabled, paths.stop):
        marker.unlink(missing_ok=True)
    cmd = [str(paths.venv_python), "-E", "-s", str(paths.bot_script)]
    kwargs = dict(cwd=str(paths.root), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                  stderr=subprocess.DEVNULL, close_fds=True)
    if sys.platform == "win32":
        base = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        try:  # leave the caller's job object so closing the caller (VS Code, MCP host) does not kill the bot
            popen(cmd, creationflags=base | CREATE_BREAKAWAY_FROM_JOB, **kwargs)
        except OSError:
            popen(cmd, creationflags=base, **kwargs)
    else:
        popen(cmd, start_new_session=True, **kwargs)
    waited = 0.0
    while waited < wait_s:
        if is_running(paths):
            return {"started": True, "health": health(paths)}
        sleep(poll_s)
        waited += poll_s
    return {"started": False, "error": "bot did not take the lock in time; see tail_log", "health": health(paths)}


def request_stop(paths: Paths = DEFAULT, wait_s: float = 90.0, poll_s: float = 0.5, sleep=time.sleep) -> dict:
    """Ask the bot to finish its current step and exit. Never kills the process."""
    paths.data.mkdir(parents=True, exist_ok=True)
    paths.disabled.write_text(datetime.now(timezone.utc).isoformat(timespec="seconds"), encoding="utf-8")
    if not is_running(paths):
        paths.stop.unlink(missing_ok=True)
        return {"stopped": True, "was_running": False, "health": health(paths)}
    paths.stop.write_text("stop", encoding="utf-8")
    waited = 0.0
    while waited < wait_s:
        if not is_running(paths):
            return {"stopped": True, "was_running": True, "health": health(paths)}
        sleep(poll_s)
        waited += poll_s
    return {"stopped": False, "was_running": True, "note": "stop requested; the bot is finishing its current step",
            "health": health(paths)}
