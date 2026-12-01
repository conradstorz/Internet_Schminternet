"""LAN gateway detection for the ping monitor's local leg.

The kernel default route is the wrong answer inside Docker: in the
``schminternet`` container it is the bridge (e.g. ``172.25.0.1``), which is
always 0% loss. Instead we walk TTL-limited pings toward a public address and
take the **first private (RFC1918) hop after the container's own bridge** —
on hpz440's container TTL 1 is the bridge (skipped), TTL 2 the LAN router (the
answer); on a Pi on the LAN, TTL 1 is the answer directly. "First", not
"last": ISPs often use 10.x on their early hops, and a double-NAT modem sits
beyond the user's router, so the last private hop can belong to the ISP.

The bridge is the kernel default gateway from ``/proc/net/route``, skipped
only when running in a container (``/.dockerenv`` or ``/run/.containerenv``)
whose route table shows no ``docker0``/``br-*`` interface (i.e. not
``network_mode: host``, where the default gateway *is* the router). If the hop
after the bridge is silent or public the result is ``None`` — never the
bridge, which would always read 0% loss and hide every LAN fault.

A positive result is cached for the process lifetime. A negative one (no
private hop, or the found hop ignores a confirming ping) is retried after
``_RETRY_SECONDS``: detection runs on the first poll after boot, often before
the router is up. The WARNING is logged once per process.

Linux only: on any other OS ``"auto"`` resolves to ``None`` without spawning a
subprocess, cached permanently. See
docs/superpowers/specs/2026-10-13-fault-localisation-design.md.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import platform
import re
import socket
import struct
import subprocess
import time
from typing import Optional

logger = logging.getLogger(__name__)

# RFC1918 only. 100.64.0.0/10 (CGNAT) and everything else belong to the ISP.
_PRIVATE_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)

_FALLBACK_PROBE = "1.1.1.1"
_MAX_TTL = 4
_CONTAINER_MARKERS = ("/.dockerenv", "/run/.containerenv")
_RETRY_SECONDS = 600.0  # back-off before re-running a failed auto-detect

# "From 192.168.86.1 icmp_seq=1 Time to live exceeded"
# "From _gateway (172.25.0.1) icmp_seq=1 Time to live exceeded"
_TTL_EXCEEDED_RE = re.compile(
    r"^From\s+(\S+)(?:\s+\(([^)]+)\))?.*Time to live exceeded", re.IGNORECASE | re.MULTILINE
)
# "64 bytes from 1.1.1.1: icmp_seq=1 ttl=57 time=25.6 ms"
# "64 bytes from one.one.one.one (1.1.1.1): icmp_seq=1 ..."
_ECHO_REPLY_RE = re.compile(
    r"bytes from\s+([^\s:]+)(?:\s+\(([^)]+)\))?:", re.IGNORECASE
)

# Module-level cache.
# _resolved: a final answer is held in _gateway (a detected address, or None
#            on a non-Linux OS). Never set by a failed detection.
# _retry_at: time.monotonic() before which a failed detection is not re-run.
# _warned:   the failed-detection WARNING has been logged (once per process).
_resolved = False
_gateway: Optional[str] = None
_retry_at: Optional[float] = None
_warned = False


def reset() -> None:
    """Forget the cached result, retry back-off and warn-once flag (tests)."""
    global _resolved, _gateway, _retry_at, _warned
    _resolved = False
    _gateway = None
    _retry_at = None
    _warned = False


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

def _parse_ttl_reply(output: str) -> Optional[str]:
    """Return the address that answered a single TTL-limited ping, or None.

    The answerer is either an intermediate router ("Time to live exceeded")
    or the destination itself (an echo reply). A bracketed numeric address is
    preferred over a resolved name.
    """
    if not output:
        return None
    m = _TTL_EXCEEDED_RE.search(output) or _ECHO_REPLY_RE.search(output)
    if not m:
        return None
    return m.group(2) or m.group(1)


def _is_private(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return any(ip in net for net in _PRIVATE_NETS)


def _choose_gateway(
    hops: list[Optional[str]], bridge: Optional[str] = None
) -> Optional[str]:
    """First private hop, after skipping the container *bridge* at TTL 1.

    None when that hop is silent, unparseable or public — inside a container
    that means "not found yet", never the bridge itself.
    """
    if bridge is not None and hops and hops[0] == bridge:
        hops = hops[1:]
    if not hops or hops[0] is None or not _is_private(hops[0]):
        return None
    return hops[0]


def _parse_proc_net_route(text: str) -> tuple[Optional[str], set[str]]:
    """(default gateway address, interface names) from /proc/net/route text."""
    gateway: Optional[str] = None
    ifaces: set[str] = set()
    for line in (text or "").splitlines()[1:]:
        fields = line.split()
        if len(fields) < 8:
            continue
        try:
            dest, gw, flags, mask = (int(fields[i], 16) for i in (1, 2, 3, 7))
        except ValueError:
            continue
        ifaces.add(fields[0])
        # 0.0.0.0/0 with RTF_UP | RTF_GATEWAY; addresses are little-endian hex.
        if gateway is None and dest == 0 and mask == 0 and flags & 0x3 == 0x3:
            gateway = socket.inet_ntoa(struct.pack("<I", gw))
    return gateway, ifaces


def _probe_target(targets: list[str]) -> str:
    """First configured ping target that is a literal public IP, else 1.1.1.1.

    A private target (e.g. someone listed their router) would make the walk
    stop on the LAN, so it is skipped.
    """
    for target in targets or []:
        try:
            ipaddress.ip_address(target)
        except ValueError:
            continue
        if _is_private(target):
            continue
        return target
    return _FALLBACK_PROBE


# ---------------------------------------------------------------------------
# OS-backed helpers (Linux, run in an executor)
# ---------------------------------------------------------------------------

def _read_text(path: str) -> Optional[str]:
    try:
        with open(path, encoding="ascii", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def _container_bridge() -> Optional[str]:
    """The container's bridge gateway (the TTL-1 hop to skip), or None.

    None outside a container, and in a host-networked one: there the route
    table shows the host's docker0/br-* bridges and the default gateway is the
    real router.
    """
    if not any(os.path.exists(p) for p in _CONTAINER_MARKERS):
        return None
    gateway, ifaces = _parse_proc_net_route(_read_text("/proc/net/route") or "")
    if any(i == "docker0" or i.startswith("br-") for i in ifaces):
        return None
    return gateway


def _ping_once(args: list[str]) -> str:
    try:
        return subprocess.run(
            ["ping", "-n", *args], capture_output=True, text=True, timeout=5
        ).stdout
    except (subprocess.TimeoutExpired, OSError):
        return ""


def _walk_sync(target: str, max_ttl: int = _MAX_TTL) -> list[Optional[str]]:
    """TTL-limited pings toward *target* for TTL 1..max_ttl.

    Stops at the first silent hop (recorded as None) or when the destination
    itself answers.
    """
    hops: list[Optional[str]] = []
    for ttl in range(1, max_ttl + 1):
        hop = _parse_ttl_reply(_ping_once(["-c", "1", "-W", "1", "-t", str(ttl), target]))
        hops.append(hop)
        if hop is None or hop == target:
            break
    return hops


def _confirm_sync(addr: str) -> bool:
    """True if *addr* answers at least one ordinary echo request."""
    return _ECHO_REPLY_RE.search(_ping_once(["-c", "3", "-W", "1", addr])) is not None


def _detect_sync(probe: str) -> tuple[Optional[str], Optional[str]]:
    """``(gateway, None)`` on success, else ``(None, reason)`` for the log."""
    bridge = _container_bridge()
    hops = _walk_sync(probe)
    found = _choose_gateway(hops, bridge)
    if found is None:
        return None, (
            f"LAN gateway auto-detect found no private hop toward {probe} "
            f"(hops: {hops}, container bridge: {bridge})"
        )
    if not _confirm_sync(found):
        return None, f"LAN gateway {found} does not answer ping (ICMP ignored?)"
    return found, None


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

async def resolve(config: dict) -> Optional[str]:
    """Return the gateway address to ping, or None when the leg is off.

    ``monitors.ping.gateway``: ``"auto"`` (default), an explicit address, or
    ``None``/``False`` to disable. A detected gateway is cached for the
    process lifetime; a failed detection is retried after ``_RETRY_SECONDS``.
    """
    global _resolved, _gateway, _retry_at, _warned

    setting = config.get("monitors", {}).get("ping", {}).get("gateway", "auto")
    if not setting:
        return None
    if str(setting).lower() != "auto":
        return str(setting)
    if _resolved:
        return _gateway
    if _retry_at is not None and time.monotonic() < _retry_at:
        return None

    if platform.system() != "Linux":
        logger.debug("LAN gateway auto-detect is Linux-only; gateway ping leg off")
        _resolved = True
        return None

    targets = config.get("monitors", {}).get("ping", {}).get("targets", [])
    loop = asyncio.get_running_loop()
    found, reason = await loop.run_in_executor(None, _detect_sync, _probe_target(targets))

    if found is None:
        _retry_at = time.monotonic() + _RETRY_SECONDS
        minutes = int(_RETRY_SECONDS // 60)
        if not _warned:
            logger.warning(
                "%s; gateway ping leg off, retrying every %d min", reason, minutes
            )
            _warned = True
        else:
            logger.debug("%s; retrying in %d min", reason, minutes)
        return None

    logger.info("LAN gateway detected: %s", found)
    _gateway = found
    _resolved = True
    _retry_at = None
    return found
