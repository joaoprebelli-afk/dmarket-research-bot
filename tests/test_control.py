"""Process control: single instance, detached start, clean stop, health and restart decisions."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from dmr import control
from dmr.control import BotAlreadyRunning, Paths, single_instance


@pytest.fixture
def paths(tmp_path):
    p = Paths(tmp_path)
    p.data.mkdir()
    return p


def write_status(p, updated_at=None, exit_info=None):
    st = {"updated_at": (updated_at or datetime.now(timezone.utc)).isoformat(timespec="seconds"), "steps": 3}
    if exit_info:
        st["exit"] = exit_info
    p.status.write_text(json.dumps(st), encoding="utf-8")


def test_is_running_follows_the_lock(paths):
    assert not control.is_running(paths)
    with single_instance(paths.lock):
        assert control.is_running(paths)
    assert not control.is_running(paths)


def test_single_instance_rejects_second_holder_even_with_retries(paths):
    with single_instance(paths.lock):
        with pytest.raises(BotAlreadyRunning):
            with single_instance(paths.lock, attempts=3, delay_s=0.01):
                pass


def test_health_states(paths):
    assert control.health(paths)["state"] == "never_started"
    write_status(paths)
    h = control.health(paths)
    assert h["state"] == "down" and h["needs_restart"] is True  # vanished without a clean exit
    write_status(paths, exit_info={"reason": "crashed"})
    assert control.health(paths)["needs_restart"] is True
    for reason in ("stopped_by_user", "auth_failures", "missing_or_invalid_keys", "once"):
        write_status(paths, exit_info={"reason": reason})
        h = control.health(paths)
        assert h["state"] == reason and h["needs_restart"] is False
    write_status(paths)
    paths.disabled.write_text("x")
    assert control.health(paths)["needs_restart"] is False  # user wants it stopped
    with single_instance(paths.lock):
        assert control.health(paths)["state"] == "running" and not control.health(paths)["needs_restart"]
        write_status(paths, updated_at=datetime.now(timezone.utc) - timedelta(minutes=30))
        assert control.health(paths)["state"] == "stalled"


class FakePopen:
    def __init__(self, paths, take_lock=True, fail_breakaway=False):
        self.paths, self.take_lock, self.fail_breakaway = paths, take_lock, fail_breakaway
        self.calls, self.ctx = [], None

    def __call__(self, cmd, **kw):
        if self.fail_breakaway and kw.get("creationflags", 0) & control.CREATE_BREAKAWAY_FROM_JOB:
            raise OSError("access denied")
        self.calls.append((cmd, kw))
        if self.take_lock:
            self.ctx = single_instance(self.paths.lock)
            self.ctx.__enter__()
        return object()

    def release(self):
        if self.ctx:
            self.ctx.__exit__(None, None, None)


def fake_venv(paths):
    paths.venv_python.parent.mkdir(parents=True)
    paths.venv_python.write_text("")


def test_start_background_detached_and_clears_stop_markers(paths):
    fake_venv(paths)
    paths.disabled.write_text("x")
    paths.stop.write_text("x")
    pop = FakePopen(paths)
    try:
        r = control.start_background(paths, popen=pop, sleep=lambda s: None)
        assert r["started"] is True
        cmd, kw = pop.calls[0]
        assert cmd[1:] == ["-E", "-s", str(paths.bot_script)]
        import sys
        if sys.platform == "win32":
            assert kw["creationflags"] & control.DETACHED_PROCESS
            assert kw["creationflags"] & control.CREATE_NEW_PROCESS_GROUP
        assert not paths.disabled.exists() and not paths.stop.exists()
    finally:
        pop.release()


def test_start_falls_back_when_job_breakaway_is_denied(paths):
    fake_venv(paths)
    pop = FakePopen(paths, fail_breakaway=True)
    try:
        assert control.start_background(paths, popen=pop, sleep=lambda s: None)["started"] is True
    finally:
        pop.release()


def test_start_never_creates_a_second_instance(paths):
    fake_venv(paths)
    pop = FakePopen(paths)
    with single_instance(paths.lock):
        r = control.start_background(paths, popen=pop, sleep=lambda s: None)
    assert r == {"started": False, "already_running": True, "health": r["health"]} and pop.calls == []


def test_start_reports_failure_when_bot_never_locks(paths):
    fake_venv(paths)
    r = control.start_background(paths, popen=FakePopen(paths, take_lock=False), wait_s=1, poll_s=0.5,
                                 sleep=lambda s: None)
    assert r["started"] is False and "lock" in r["error"]


def test_stop_requests_and_waits_without_killing(paths):
    ctx = single_instance(paths.lock)
    ctx.__enter__()
    released = {"done": False}

    def sleep(s):  # the "bot" notices the stop file and exits
        if paths.stop.exists() and not released["done"]:
            ctx.__exit__(None, None, None)
            released["done"] = True
    r = control.request_stop(paths, sleep=sleep)
    assert r["stopped"] is True and r["was_running"] is True
    assert paths.disabled.exists() and control.desired_state(paths) == "stopped"


def test_stop_when_not_running_marks_desired_state(paths):
    r = control.request_stop(paths)
    assert r == {"stopped": True, "was_running": False, "health": r["health"]}
    assert not paths.stop.exists() and paths.disabled.exists()


def test_stop_timeout_reports_still_finishing(paths):
    with single_instance(paths.lock):
        r = control.request_stop(paths, wait_s=1, poll_s=0.5, sleep=lambda s: None)
    assert r["stopped"] is False and "finishing" in r["note"]
