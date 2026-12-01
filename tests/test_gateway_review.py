"""Regression tests for two code-review findings on monitors/gateway.py.

A. Gateway selection: "last private hop" picks an ISP 10.x hop (or a modem
   behind a double NAT) instead of the user's router, and inside Docker it
   fell back to the bridge when the hop after it was silent (observed live on
   hpz440: ``LAN gateway detected: 172.25.0.1`` after a boot with the network
   still coming up). Rule now: skip the container's own bridge hop, then take
   the FIRST private hop.

B. A negative auto-detect result was cached for the process lifetime; it is
   now retried after a back-off.
"""

from __future__ import annotations

import logging
from unittest.mock import patch

import pytest

from monitors import gateway
from monitors.gateway import _choose_gateway, _parse_proc_net_route

BRIDGE = "172.17.0.1"


# ---------------------------------------------------------------------------
# Finding A: selection
# ---------------------------------------------------------------------------

class TestFirstPrivateHop:
    def test_isp_10x_hop_after_router_without_docker(self):
        assert _choose_gateway(["192.168.1.1", "10.20.0.1", "8.8.8.8"]) == "192.168.1.1"

    def test_docker_bridge_then_router(self):
        assert _choose_gateway([BRIDGE, "192.168.1.1", "8.8.8.8"], bridge=BRIDGE) == "192.168.1.1"

    def test_docker_bridge_then_router_then_isp_10x(self):
        hops = [BRIDGE, "192.168.1.1", "10.20.0.1", "8.8.8.8"]
        assert _choose_gateway(hops, bridge=BRIDGE) == "192.168.1.1"

    def test_double_nat_picks_own_router_not_upstream_modem(self):
        # The fault message for a dead modem then reads "beyond your router
        # (modem/ISP)", which is what it says on the tin.
        assert _choose_gateway(["192.168.1.1", "192.168.0.1", "8.8.8.8"]) == "192.168.1.1"

    def test_docker_bridge_then_silent_hop_is_not_the_bridge(self):
        # Live failure: router not answering yet at boot -> must not pick the
        # bridge (it always answers, 0% loss, and hides every LAN fault).
        assert _choose_gateway(["172.25.0.1", None], bridge="172.25.0.1") is None

    def test_docker_bridge_then_public_is_none(self):
        assert _choose_gateway(["172.25.0.1", "8.8.8.8"], bridge="172.25.0.1") is None

    def test_bridge_not_first_hop_is_not_skipped_elsewhere(self):
        # Bridge only ever appears at TTL 1; a first hop that is not the bridge
        # is taken on its own merits.
        assert _choose_gateway(["192.168.1.1", "8.8.8.8"], bridge=BRIDGE) == "192.168.1.1"

    def test_lan_router_in_172_range_without_docker(self):
        assert _choose_gateway(["172.16.0.1", "8.8.8.8"]) == "172.16.0.1"


# /proc/net/route as read live inside the schminternet container on hpz440
# (default via 172.25.0.1 on eth0; a second network on eth1).
_CONTAINER_ROUTE = (
    "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
    "eth0\t00000000\t010019AC\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"
    "eth1\t000015AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n"
    "eth0\t000019AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n"
)

_HOST_ROUTE = (
    "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
    "eno1\t00000000\t0156A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"
    "eno1\t0056A8C0\t00000000\t0001\t0\t0\t100\t00FFFFFF\t0\t0\t0\n"
    "docker0\t000011AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n"
    "br-1a2b3c\t000019AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n"
)


class TestProcNetRoute:
    def test_container_default_gateway(self):
        gw, ifaces = _parse_proc_net_route(_CONTAINER_ROUTE)
        assert gw == "172.25.0.1"
        assert ifaces == {"eth0", "eth1"}

    def test_host_route_table(self):
        gw, ifaces = _parse_proc_net_route(_HOST_ROUTE)
        assert gw == "192.168.86.1"
        assert "docker0" in ifaces

    def test_garbage(self):
        assert _parse_proc_net_route("") == (None, set())
        assert _parse_proc_net_route("nonsense\nmore nonsense\n") == (None, set())


class TestContainerBridge:
    def _run(self, route_text, marker=True):
        with patch.object(gateway, "_read_text", return_value=route_text), \
             patch.object(gateway.os.path, "exists", return_value=marker):
            return gateway._container_bridge()

    def test_bridged_container(self):
        assert self._run(_CONTAINER_ROUTE) == "172.25.0.1"

    def test_not_in_a_container(self):
        assert self._run(_CONTAINER_ROUTE, marker=False) is None

    def test_host_network_container_has_no_bridge_hop(self):
        # network_mode: host sees the host's docker0/br-* interfaces; its
        # default gateway is the real router and must not be skipped.
        assert self._run(_HOST_ROUTE) is None

    def test_unreadable_route_table(self):
        assert self._run(None) is None


def test_detect_skips_live_bridge(caplog):
    with patch.object(gateway, "_container_bridge", return_value="172.25.0.1"), \
         patch.object(gateway, "_walk_sync",
                      return_value=["172.25.0.1", "192.168.86.1", "10.20.0.1", "8.8.8.8"]), \
         patch.object(gateway, "_confirm_sync", return_value=True):
        found, reason = gateway._detect_sync("1.1.1.1")
    assert found == "192.168.86.1"
    assert reason is None


# ---------------------------------------------------------------------------
# Finding B: negative result retried after a back-off
# ---------------------------------------------------------------------------

def _cfg() -> dict:
    return {"monitors": {"ping": {"targets": ["1.1.1.1"], "gateway": "auto"}}}


class _Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


async def test_negative_result_is_retried_after_backoff(caplog):
    clock = _Clock()
    walks = []
    answers = [[None], [None], ["192.168.86.1", "8.8.8.8"]]

    def walk(target, max_ttl=4):
        walks.append(target)
        return answers[len(walks) - 1]

    with patch.object(gateway.platform, "system", return_value="Linux"), \
         patch.object(gateway, "_container_bridge", return_value=None), \
         patch.object(gateway, "_walk_sync", walk), \
         patch.object(gateway, "_confirm_sync", return_value=True), \
         patch.object(gateway.time, "monotonic", clock), \
         caplog.at_level(logging.INFO, logger="monitors.gateway"):
        assert await gateway.resolve(_cfg()) is None          # boot: router not up
        clock.t += 30
        assert await gateway.resolve(_cfg()) is None          # within back-off: cached
        assert len(walks) == 1
        clock.t += gateway._RETRY_SECONDS
        assert await gateway.resolve(_cfg()) is None          # retry 1: still nothing
        assert len(walks) == 2
        clock.t += gateway._RETRY_SECONDS
        assert await gateway.resolve(_cfg()) == "192.168.86.1"  # retry 2: found
        assert len(walks) == 3
        clock.t += 10 * gateway._RETRY_SECONDS
        assert await gateway.resolve(_cfg()) == "192.168.86.1"  # positive: forever
        assert len(walks) == 3

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1   # once per process, not once per retry
    infos = [r for r in caplog.records
             if r.levelno == logging.INFO and "192.168.86.1" in r.getMessage()]
    assert len(infos) == 1


async def test_unconfirmed_gateway_is_negative_and_retried():
    clock = _Clock()
    confirms = iter([False, True])

    with patch.object(gateway.platform, "system", return_value="Linux"), \
         patch.object(gateway, "_container_bridge", return_value=None), \
         patch.object(gateway, "_walk_sync", return_value=["192.168.86.1", "8.8.8.8"]), \
         patch.object(gateway, "_confirm_sync", lambda _a: next(confirms)), \
         patch.object(gateway.time, "monotonic", clock):
        assert await gateway.resolve(_cfg()) is None
        clock.t += gateway._RETRY_SECONDS
        assert await gateway.resolve(_cfg()) == "192.168.86.1"


async def test_windows_auto_stays_off_without_subprocess_or_retry():
    clock = _Clock()

    def no_shell(*_a, **_kw):
        raise AssertionError("must not shell out on Windows")

    with patch.object(gateway.platform, "system", return_value="Windows"), \
         patch.object(gateway, "_walk_sync", no_shell), \
         patch.object(gateway, "_confirm_sync", no_shell), \
         patch.object(gateway, "_container_bridge", no_shell), \
         patch.object(gateway.time, "monotonic", clock):
        assert await gateway.resolve(_cfg()) is None
        clock.t += 100 * gateway._RETRY_SECONDS
        assert await gateway.resolve(_cfg()) is None


async def test_reset_clears_backoff_and_warn_once():
    clock = _Clock()
    with patch.object(gateway.platform, "system", return_value="Linux"), \
         patch.object(gateway, "_container_bridge", return_value=None), \
         patch.object(gateway, "_walk_sync", return_value=[None]), \
         patch.object(gateway.time, "monotonic", clock):
        assert await gateway.resolve(_cfg()) is None
    gateway.reset()
    assert gateway._retry_at is None
    assert gateway._warned is False
    assert gateway._resolved is False
    assert gateway._gateway is None
