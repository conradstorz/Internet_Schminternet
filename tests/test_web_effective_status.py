"""Dashboard cards vs. recovery hysteresis.

/api/status serves raw metric rows (and, for ping, the `gateway <addr>`
diagnostic rows), so a card reset from them flips back to the raw status while
the monitor is still held at its effective status. /api/status/effective
exposes the effective status that broadcast_status() already receives.
(That run_monitor passes the held effective status to broadcast_status is
covered by tests/test_flap_damping.py.)
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import storage.db as db
import web.app as web_app
from monitors.base import MonitorResult
from web.app import app, broadcast_status


@pytest.fixture(autouse=True)
def isolated(tmp_path):
    db.configure(str(tmp_path / "test.db"))
    web_app._effective_status.clear()
    yield
    web_app._effective_status.clear()


@pytest.fixture
def client():
    return TestClient(app)


def _payload(monitor: str, status: str) -> dict:
    return {"monitor": monitor, "status": status, "results": []}


def test_effective_empty_before_any_poll(client):
    res = client.get("/api/status/effective")
    assert res.status_code == 200
    assert res.json() == {}


def test_broadcast_records_effective_status_without_subscribers(client):
    assert web_app._sse_subscribers == []
    broadcast_status(_payload("ping", "down"))
    broadcast_status(_payload("dns", "degraded"))
    assert client.get("/api/status/effective").json() == {"ping": "down", "dns": "degraded"}


def test_later_broadcast_overwrites(client):
    broadcast_status(_payload("ping", "down"))
    broadcast_status(_payload("ping", "ok"))
    assert client.get("/api/status/effective").json() == {"ping": "ok"}


def test_malformed_payload_ignored(client):
    broadcast_status({"monitor": "ping"})
    broadcast_status({"status": "down"})
    assert client.get("/api/status/effective").json() == {}


async def test_raw_rows_disagree_with_held_effective_status(client):
    """Reproduces the finding: ping held at effective `down` while a recovery
    poll lands raw ok. The newest ping latency row in /api/status is the
    gateway's ok row; only /api/status/effective still reports `down`.
    /api/status itself keeps its row-list shape for existing consumers."""
    await db.init_db()
    await db.insert_metrics([
        MonitorResult(monitor="ping", target="1.1.1.1", metric="latency_ms",
                      value=25.0, status="ok",
                      timestamp="2026-01-01T00:00:00.000001+00:00"),
        MonitorResult(monitor="ping", target="gateway 192.168.1.1", metric="latency_ms",
                      value=0.4, status="ok",
                      timestamp="2026-01-01T00:00:00.000500+00:00"),
    ])
    broadcast_status(_payload("ping", "down"))

    rows = client.get("/api/status").json()
    assert isinstance(rows, list)
    ping_latency = [r for r in rows if r["monitor"] == "ping" and r["metric"] == "latency_ms"]
    newest = max(ping_latency, key=lambda r: r["timestamp"])
    assert newest["target"] == "gateway 192.168.1.1"
    assert newest["status"] == "ok"
    assert {r["status"] for r in ping_latency} == {"ok"}

    assert client.get("/api/status/effective").json() == {"ping": "down"}
