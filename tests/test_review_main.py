"""Regression tests for review findings against main.run_monitor(), the
path-trace trigger and the path-trace subprocess lifecycle.

1. down -> degraded must count as leaving down (recovery email, queue flush,
   cooldown cleared) while still starting the degraded episode.
2. ping's diagnostic ``gateway <addr>`` rows must not drive ping's status.
3. Null trace config values must not break run_monitor (alerts, SSE).
4. A running path trace must be killable at shutdown.
"""

from __future__ import annotations

import subprocess
import threading
import time
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import main
import storage.db as db
from alerts.email_alert import EmailAlerter
from monitors import path_trace
from monitors.base import MonitorResult


@pytest.fixture(autouse=True)
async def env(tmp_path, monkeypatch):
    db.configure(str(tmp_path / "test.db"))
    await db.init_db()

    main._monitor_status = {}
    main._monitor_pending = {}
    main._monitor_configs = {}
    main._led = None

    alerter = MagicMock()
    alerter.send_alert = AsyncMock()
    alerter.send_recovery = AsyncMock()
    alerter.flush_alert_queue = AsyncMock()
    alerter.send_degraded_alert = AsyncMock(return_value=True)
    main._alerter = alerter

    broadcasts: list[dict] = []
    monkeypatch.setattr(main, "broadcast_status", broadcasts.append)

    yield {"alerter": alerter, "broadcasts": broadcasts}

    main._alerter = None
    main._monitor_status = {}
    main._monitor_pending = {}
    main._monitor_configs = {}


def _row(status: str, target: str = "1.1.1.1", message: str | None = None) -> MonitorResult:
    if message is None:
        message = "" if status == "ok" else f"{status} detail"
    return MonitorResult(
        monitor="ping",
        target=target,
        timestamp=datetime.now(timezone.utc).isoformat(),
        metric="packet_loss_pct",
        value=60.0 if status == "down" else (40.0 if status == "degraded" else 0.0),
        status=status,
        message=message,
    )


async def _status_changes(monitor: str = "ping") -> list[dict]:
    events = await db.get_events(500)
    rows = [e for e in events if e["monitor"] == monitor and e["event_type"] == "status_change"]
    return sorted(rows, key=lambda e: (e["timestamp"], e["id"]))


# ---------------------------------------------------------------------------
# Finding 1: down -> degraded leaves down
# ---------------------------------------------------------------------------

async def test_down_recovering_through_degraded_sends_recovery(env):
    """Reviewer scenario: down alert, then ok/degraded/ok with recover_polls=3."""
    alerter = env["alerter"]
    main._monitor_status["ping"] = "ok"
    main._monitor_configs["ping"] = {"recover_polls": 3}

    await main.run_monitor("ping", [_row("down")])
    alerter.send_alert.assert_called_once()

    for raw in ("ok", "degraded", "ok"):
        await main.run_monitor("ping", [_row(raw)])

    assert main._monitor_status["ping"] == "degraded"
    alerter.send_recovery.assert_called_once()
    assert alerter.send_recovery.call_args.kwargs.get("new_status") == "degraded"
    alerter.flush_alert_queue.assert_called_once()

    # The degraded episode still starts properly.
    changes = await _status_changes()
    assert [(e["previous_status"], e["new_status"]) for e in changes] == [
        ("ok", "down"),
        ("down", "degraded"),
    ]
    onset = await db.get_state("degraded_onset:ping")
    assert onset
    assert await db.get_state("degraded_since:ping") == onset
    assert await db.get_state("degraded_cycles:ping") == "1"

    # The later degraded -> ok sends no second recovery email.
    for _ in range(3):
        await main.run_monitor("ping", [_row("ok")])
    assert main._monitor_status["ping"] == "ok"
    alerter.send_recovery.assert_called_once()
    changes = await _status_changes()
    assert changes[-1]["previous_status"] == "degraded"
    assert changes[-1]["new_status"] == "ok"


async def test_down_to_degraded_onset_written_once(env):
    main._monitor_status["ping"] = "down"
    main._monitor_configs["ping"] = {}

    await main.run_monitor("ping", [_row("degraded")])
    onset = await db.get_state("degraded_onset:ping")
    await main.run_monitor("ping", [_row("degraded")])

    assert await db.get_state("degraded_onset:ping") == onset
    assert await db.get_state("degraded_cycles:ping") == "2"
    assert len(await _status_changes()) == 1


async def test_ok_to_degraded_sends_no_recovery(env):
    main._monitor_status["ping"] = "ok"
    await main.run_monitor("ping", [_row("degraded")])
    env["alerter"].send_recovery.assert_not_called()
    env["alerter"].flush_alert_queue.assert_not_called()


def _email_cfg() -> dict:
    return {
        "enabled": True,
        "smtp_host": "smtp.example.com",
        "smtp_port": 587,
        "use_tls": True,
        "from_addr": "from@example.com",
        "to_addrs": ["to@example.com"],
        "username": "user",
        "password": "pass",
    }


async def test_recovery_email_to_degraded_does_not_claim_ok():
    alerter = EmailAlerter(_email_cfg())
    alerter._cooldowns["ping"] = datetime.now(timezone.utc)
    sent: list[tuple[str, str]] = []

    async def fake_send(subject, body):
        sent.append((subject, body))
        return True

    with patch.object(alerter, "_send", fake_send):
        await alerter.send_recovery("ping", "No longer down", "2026-11-30T00:00:00+00:00",
                                    new_status="degraded")

    assert "ping" not in alerter._cooldowns
    subject, body = sent[0]
    assert "RECOVERED" not in subject
    assert "DEGRADED" in subject
    assert "OK" not in body
    assert "DEGRADED" in body


async def test_recovery_email_to_ok_unchanged():
    alerter = EmailAlerter(_email_cfg())
    sent: list[tuple[str, str]] = []

    async def fake_send(subject, body):
        sent.append((subject, body))
        return True

    with patch.object(alerter, "_send", fake_send):
        await alerter.send_recovery("ping", "Connection restored", "2026-11-30T00:00:00+00:00")

    subject, body = sent[0]
    assert subject == "[Schminternet] PING has RECOVERED"
    assert "OK (recovered)" in body


# ---------------------------------------------------------------------------
# Finding 2: gateway rows do not drive ping's status
# ---------------------------------------------------------------------------

async def test_gateway_row_down_does_not_raise_ping_alert(env):
    main._monitor_status["ping"] = "ok"
    gw = _row("down", target="gateway 192.168.1.1", message="")

    await main.run_monitor("ping", [_row("ok"), _row("ok", target="8.8.8.8"), gw])

    assert main._monitor_status["ping"] == "ok"
    env["alerter"].send_alert.assert_not_called()
    assert env["broadcasts"][-1]["status"] == "ok"
    # Still persisted and still broadcast.
    rows = await db.query_recent("ping", hours=1)
    assert any(r["target"] == "gateway 192.168.1.1" for r in rows)
    assert any(r["target"] == "gateway 192.168.1.1" for r in env["broadcasts"][-1]["results"])


async def test_internet_down_still_alerts_with_gateway_ok(env):
    main._monitor_status["ping"] = "ok"
    msg = "LAN gateway 192.168.1.1 ok (0% loss) — fault is beyond your router (modem/ISP)"
    rows = [_row("down", message=msg), _row("down", target="8.8.8.8", message=msg),
            _row("ok", target="gateway 192.168.1.1", message="")]

    await main.run_monitor("ping", rows)

    env["alerter"].send_alert.assert_called_once()
    assert env["alerter"].send_alert.call_args.args[1] == msg


async def test_only_gateway_rows_is_unknown(env):
    await main.run_monitor("ping", [_row("down", target="gateway 192.168.1.1", message="")])
    assert main._monitor_status["ping"] == "unknown"
    env["alerter"].send_alert.assert_not_called()


# ---------------------------------------------------------------------------
# Finding 3: null trace config must not block alerting
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("trace_cfg", [
    {"cooldown_minutes": None},
    {"cycles": None},
    {"cooldown_minutes": None, "cycles": None},
    None,
    True,
])
async def test_null_trace_config_does_not_block_alerting(env, trace_cfg):
    main._monitor_status["ping"] = "ok"
    main._monitor_configs["ping"] = {"targets": ["1.1.1.1"], "trace": trace_cfg}

    await main.run_monitor("ping", [_row("down")])

    env["alerter"].send_alert.assert_called_once()
    assert env["broadcasts"][-1]["status"] == "down"
    if main._trace_task is not None:
        await main._trace_task


async def test_null_cycles_falls_back_to_default(monkeypatch):
    calls = []
    monkeypatch.setattr(path_trace, "run_trace", lambda t, c: calls.append((t, c)))
    main._monitor_configs["ping"] = {"targets": ["1.1.1.1"],
                                     "trace": {"cycles": None, "cooldown_minutes": None}}
    task = main._maybe_trace("ping", "ok", "down")
    assert task is not None
    await task
    assert calls == [("1.1.1.1", 20)]
    # cooldown_minutes None -> default 15, so an immediate re-onset is suppressed.
    assert main._maybe_trace("ping", "ok", "down") is None


async def test_trace_trigger_failure_does_not_block_alerting(env, monkeypatch):
    def boom(*_a):
        raise RuntimeError("trigger exploded")

    monkeypatch.setattr(main, "_maybe_trace", boom)
    main._monitor_status["ping"] = "ok"

    await main.run_monitor("ping", [_row("down")])

    env["alerter"].send_alert.assert_called_once()
    assert env["broadcasts"][-1]["status"] == "down"


# ---------------------------------------------------------------------------
# Finding 4: a running trace is killable at shutdown
# ---------------------------------------------------------------------------

class _FakePopen:
    """Stands in for a long mtr run: communicate() blocks until terminated."""

    instances: list["_FakePopen"] = []

    def __init__(self, cmd, **_kw):
        self.cmd = cmd
        self.returncode = None
        self._dead = threading.Event()
        _FakePopen.instances.append(self)

    def communicate(self, timeout=None):
        if not self._dead.wait(timeout):
            raise subprocess.TimeoutExpired(self.cmd, timeout)
        return ("partial", "")

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = -15
        self._dead.set()

    def kill(self):
        self.terminate()

    def wait(self, timeout=None):
        return self.returncode


def test_terminate_running_unblocks_trace(monkeypatch):
    _FakePopen.instances = []
    monkeypatch.setattr(path_trace.platform, "system", lambda: "Linux")
    monkeypatch.setattr(path_trace.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(path_trace.subprocess, "Popen", _FakePopen)

    out: list = []
    worker = threading.Thread(target=lambda: out.append(path_trace._run_trace_impl("1.1.1.1", 20)))
    worker.start()
    deadline = time.monotonic() + 2
    while not _FakePopen.instances and time.monotonic() < deadline:
        time.sleep(0.01)
    assert _FakePopen.instances, "trace never started its subprocess"

    start = time.monotonic()
    path_trace.terminate_running()
    worker.join(2)
    assert not worker.is_alive()
    assert time.monotonic() - start < 1.5
    assert out == [None]  # a terminated trace reports nothing


def test_terminate_running_without_trace_is_noop():
    path_trace.terminate_running()


def test_trace_impl_kills_on_timeout(monkeypatch):
    _FakePopen.instances = []
    monkeypatch.setattr(path_trace.platform, "system", lambda: "Linux")
    monkeypatch.setattr(path_trace.shutil, "which", lambda name: f"/usr/bin/{name}")

    class Slow(_FakePopen):
        def communicate(self, timeout=None):
            if self.returncode is None:
                raise subprocess.TimeoutExpired(self.cmd, timeout)
            return ("", "")

    monkeypatch.setattr(path_trace.subprocess, "Popen", Slow)
    assert path_trace._run_trace_impl("1.1.1.1", 1) is None
    assert Slow.instances[0].returncode is not None


async def test_stop_trace_cancels_task_and_terminates(monkeypatch):
    terminated = []
    monkeypatch.setattr(path_trace, "terminate_running", lambda: terminated.append(True))
    release = threading.Event()
    monkeypatch.setattr(path_trace, "run_trace", lambda *_a: release.wait(5))
    main._monitor_configs["ping"] = {"targets": ["1.1.1.1"], "trace": {}}

    task = main._maybe_trace("ping", "ok", "down")
    assert task is not None
    main._stop_trace()
    release.set()
    assert terminated == [True]
    try:
        await task
    except BaseException:
        pass
    assert task.done()
