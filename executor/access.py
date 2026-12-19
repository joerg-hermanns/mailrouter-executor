"""Access list: the executor may only be called from these IP addresses, networks or DNS names.

Same module and file format as in MailRouter (mailrouter/access.py). The list lives in a plain text file in the
data folder (access.txt) and can be edited while the service is running – changes apply within a few seconds.
It is an additional layer: every request must also carry a valid signature (see security.py).

    # comment
    enabled: yes
    192.168.10.0/24          # office network
    203.0.113.7              # single address
    admin-home.dyndns.org    # DNS name – resolved regularly, so dynamic addresses work

DNS names are resolved forward (A and AAAA) every DNS_REFRESH seconds and additionally right away when a
request from an unknown address arrives (at most every MISS_REFRESH seconds), so a changed dynamic address
is accepted within seconds. If a name cannot be resolved, its last addresses stay valid for STALE_MAX seconds.

The server calls AccessList.check() for every new connection, before the TLS handshake (see server.py). An empty
list or "enabled: no" means no restriction, so a fresh installation cannot lock anybody out. IPv4-mapped IPv6
addresses (::ffff:192.0.2.1, as seen on a dual-stack socket) are compared as plain IPv4.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import re
import socket
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

log = logging.getLogger(__name__)

FILE_NAME = "access.txt"
DNS_REFRESH = 60          # seconds between regular DNS lookups
MISS_REFRESH = 15         # an unknown client triggers a new lookup at most this often
STALE_MAX = 3600          # keep the last addresses of a name that cannot be resolved this long
FILE_CHECK = 2            # check the file for changes at most every … seconds

# RFC 1123 host name (lower case, max. 253 characters, labels of 1–63 characters, optional trailing dot)
_HOSTNAME = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*\.?$")
HEADER = """\
# MailRouter Executor access list – only these addresses may connect to the executor.
# One entry per line: IP address, network (CIDR, e.g. 192.168.10.0/24) or DNS name (e.g. mailrouter.example.com).
# Text after # is a comment. "enabled: no" (or no entries) = no restriction (not recommended).
# Changes apply within a few seconds, no restart needed.
"""


@dataclass
class Entry:
    """One line of access.txt."""
    value: str                      # as written: IP, network or host name
    note: str = ""
    network: object = None           # ipaddress network for IPs/CIDRs, None for DNS names

    @property
    def is_dns(self) -> bool:
        return self.network is None


@dataclass
class Resolved:
    """DNS state of one name: the addresses that currently count as allowed for it."""
    ips: set = field(default_factory=set)
    at: float = 0.0                  # last successful lookup
    tried: float = 0.0               # last attempt
    error: str | None = None         # last lookup error (None after a successful lookup)


def parse_entry(value: str, note: str = "") -> tuple[Entry | None, str | None]:
    """Parses one entry: returns (entry, None), (None, error message) or (None, None) for an empty value.

    IP addresses and networks become an ipaddress network (host bits of a CIDR are ignored); everything else
    must be a valid host name and is stored lower case without a trailing dot.
    """
    value = value.strip()
    if not value:
        return None, None
    try:
        return Entry(value, note.strip(), ipaddress.ip_network(value, strict=False)), None
    except ValueError:
        pass
    host = value.lower()
    # an invalid IP / CIDR (e.g. 300.1.2.3, 10.0.0.0/33) must not be taken for a host name
    if "/" in host or ":" in host or not _HOSTNAME.match(host) or re.fullmatch(r"[\d.]+", host):
        return None, f"'{value}' is neither an IP address, a network nor a DNS name"
    return Entry(host.rstrip("."), note.strip()), None


def parse_text(text: str) -> tuple[bool, list[Entry], list[str]]:
    """Parses the content of access.txt. Returns (enabled, entries, problems).

    Invalid lines are reported in `problems` and skipped – the rest of the list still applies. Duplicates are
    dropped. Without an "enabled:" line the list is enabled.
    """
    enabled, entries, problems = True, [], []
    for n, raw in enumerate(text.splitlines(), 1):
        line, _, note = raw.partition("#")
        line = line.strip()
        if not line:
            continue
        m = re.fullmatch(r"enabled\s*[:=]\s*(\S+)", line, re.I)
        if m:
            enabled = m.group(1).lower() in ("yes", "true", "1", "on")
            continue
        e, err = parse_entry(line, note)
        if err:
            problems.append(f"line {n}: {err}")
        elif e and all(x.value != e.value for x in entries):
            entries.append(e)
    return enabled, entries, problems


def render_text(enabled: bool, entries: list[Entry]) -> str:
    """File content for access.txt (header, enabled line, one entry per line with aligned comments)."""
    width = max([len(e.value) for e in entries] + [20])
    lines = [HEADER, f"enabled: {'yes' if enabled else 'no'}", ""]
    for e in entries:
        lines.append(f"{e.value:<{width}}  # {e.note}" if e.note else e.value)
    return "\n".join(lines) + "\n"


def _default_resolve(name: str) -> set[str]:
    """All A and AAAA addresses of `name` (scope id of link-local IPv6 addresses removed). Raises OSError."""
    infos = socket.getaddrinfo(name, None, proto=socket.IPPROTO_TCP)
    return {i[4][0].split("%")[0] for i in infos}


def _ip(value: str | None):
    """Normalised ipaddress object (no scope id, IPv4-mapped IPv6 -> IPv4) or None if `value` is no address."""
    try:
        ip = ipaddress.ip_address((value or "").split("%")[0])
    except ValueError:
        return None
    return ip.ipv4_mapped if ip.version == 6 and ip.ipv4_mapped else ip


class AccessList:
    """The live access list of one access.txt.

    The file is re-read when its modification time changes (checked at most every FILE_CHECK seconds, on
    check() and in the background thread). DNS names are resolved by a daemon thread that starts with the
    first check(). `resolve`, `background` and `clock` are injectable for tests. Thread-safe.
    """

    def __init__(self, path: Path, resolve: Callable[[str], set] | None = None, background: bool = True,
                 clock: Callable[[], float] = time.monotonic):
        self.path = Path(path)
        self.resolve_fn = resolve or _default_resolve
        self.background = background
        self.clock = clock
        self._lock = threading.RLock()     # guards enabled / entries / resolved
        self._mtime: float | None = None
        self._checked = -1e9               # "long ago", so the first call does its work at once
        self._last_miss_refresh = -1e9
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.enabled, self.entries, self.problems = False, [], []
        self.resolved: dict[str, Resolved] = {}
        self._reload(force=True)

    # ------------------------------------------------------------- file
    def _reload(self, force: bool = False) -> None:
        """Re-reads access.txt if it changed (or always with `force`), then resolves new DNS names.

        A missing or unreadable file means "no restriction" – logged as an error for an unreadable file.
        Resolved addresses of names that are still in the list are kept.
        """
        now = self.clock()
        if not force and now - self._checked < FILE_CHECK:
            return
        self._checked = now
        try:
            mtime = self.path.stat().st_mtime if self.path.exists() else None
        except OSError:
            mtime = None
        if not force and mtime == self._mtime:
            return
        self._mtime = mtime
        text = ""
        if mtime is not None:
            try:
                text = self.path.read_text(encoding="utf-8-sig")
            except OSError as exc:
                log.error("Access list %s could not be read: %s – no restriction", self.path, exc)
        enabled, entries, problems = parse_text(text)
        for p in problems:
            log.error("Access list %s: %s (ignored)", self.path.name, p)
        with self._lock:
            self.enabled, self.entries, self.problems = enabled, entries, problems
            names = {e.value for e in entries if e.is_dns}
            self.resolved = {n: r for n, r in self.resolved.items() if n in names}
        if mtime is not None or not force:       # no log line at start-up when there is no file
            log.info("Access list loaded: %s, %d entries%s", "on" if self.active else "off", len(entries),
                     f", {len(problems)} invalid" if problems else "")
        self.refresh_dns(only_missing=True)

    def save(self, enabled: bool, entries: list[Entry]) -> None:
        """Writes access.txt atomically (temporary file + rename, so a reader never sees half a file) and
        applies it at once. Kept from MailRouter's copy; the executor's list is edited by hand."""
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(render_text(enabled, entries), encoding="utf-8")
        os.replace(tmp, self.path)
        self._reload(force=True)

    @property
    def active(self) -> bool:
        """Restriction in force? An empty list never locks anybody out."""
        return self.enabled and bool(self.entries)

    # -------------------------------------------------------------- DNS
    def refresh_dns(self, only_missing: bool = False, names: list[str] | None = None) -> None:
        """Resolves `names`, or all DNS entries (only those never resolved with `only_missing`).

        The lookups run outside the lock, so a slow DNS server does not block check() for IP entries.
        """
        with self._lock:
            todo = names or [e.value for e in self.entries if e.is_dns
                             and (not only_missing or e.value not in self.resolved)]
        for name in todo:
            self._resolve(name)

    def _resolve(self, name: str) -> None:
        """Looks up one name and stores the result. On failure the last addresses stay valid until they are
        STALE_MAX seconds old; the warning is logged only once per failure streak."""
        now = self.clock()
        try:
            ips = {str(_ip(a)) for a in self.resolve_fn(name) if _ip(a)}
            if not ips:
                raise OSError("no addresses")
            with self._lock:
                old = self.resolved.get(name)
                if old and old.ips and old.ips != ips:
                    log.info("Access list: %s now resolves to %s (was %s)", name, ", ".join(sorted(ips)),
                             ", ".join(sorted(old.ips)))
                self.resolved[name] = Resolved(ips, now, now, None)
        except (OSError, UnicodeError) as exc:
            with self._lock:
                old = self.resolved.get(name) or Resolved()
                keep = old.ips if old.at and now - old.at < STALE_MAX else set()
                if not old.error:
                    log.warning("Access list: %s could not be resolved (%s)%s", name, exc,
                                " – keeping its last addresses for now" if keep else "")
                self.resolved[name] = Resolved(keep, old.at, now, str(exc))

    def _loop(self) -> None:
        """Background thread: every 5 s pick up file changes and re-resolve names older than DNS_REFRESH."""
        while not self._stop.wait(5):
            try:
                self._reload()
                now = self.clock()
                with self._lock:
                    due = [e.value for e in self.entries if e.is_dns
                           and now - self.resolved.get(e.value, Resolved()).tried >= DNS_REFRESH]
                if due:
                    self.refresh_dns(names=due)
            except Exception as exc:          # never let the refresher die
                log.warning("Access list refresh failed: %s", exc)

    def _ensure_thread(self) -> None:
        """Starts the background thread once (lazily, so tools that only read the list start no thread)."""
        if self.background and self._thread is None:
            with self._lock:                  # double-checked: two connections may arrive at the same time
                if self._thread is None:
                    self._thread = threading.Thread(target=self._loop, name="access-dns", daemon=True)
                    self._thread.start()

    # ------------------------------------------------------------ check
    def _matches(self, ip) -> Entry | None:
        """First entry that allows `ip` (a normalised ipaddress object), or None."""
        with self._lock:
            for e in self.entries:
                if e.network is not None:
                    if ip.version == e.network.version and ip in e.network:
                        return e
                elif str(ip) in self.resolved.get(e.value, Resolved()).ips:
                    return e
        return None

    def check(self, address: str | None) -> tuple[bool, Entry | None]:
        """(allowed, matching entry). Unknown clients trigger one fresh DNS lookup (rate-limited).

        Returns (True, None) when the list is not active. An address that cannot be parsed is refused.
        """
        self._ensure_thread()
        self._reload()
        if not self.active:
            return True, None
        ip = _ip(address)
        if ip is None:
            return False, None
        hit = self._matches(ip)
        # maybe a dynamic address has just changed: resolve all names again, but at most every MISS_REFRESH
        # seconds, so unknown addresses (scanners) cannot turn the executor into a DNS query generator
        if hit is None and any(e.is_dns for e in self.entries):
            now = self.clock()
            if now - self._last_miss_refresh >= MISS_REFRESH:
                self._last_miss_refresh = now
                self.refresh_dns()
                hit = self._matches(ip)
        return hit is not None, hit

    def would_allow(self, enabled: bool, entries: list[Entry], address: str | None) -> bool:
        """Would this new list still let `address` in?

        Meant for a check before saving a changed list, so an admin does not lock themselves out. Kept from
        MailRouter's copy of this module; the executor itself does not call it. Resolves the DNS names
        directly (no cache); names that cannot be resolved do not match.
        """
        if not enabled or not entries:
            return True
        ip = _ip(address)
        if ip is None:
            return False
        for e in entries:
            if e.network is not None:
                if ip.version == e.network.version and ip in e.network:
                    return True
            else:
                try:
                    if str(ip) in {str(_ip(a)) for a in self.resolve_fn(e.value) if _ip(a)}:
                        return True
                except (OSError, UnicodeError):
                    continue
        return False

    def status(self) -> list[dict]:
        """One dict per entry for display: value, note, whether it is a DNS name, its current addresses,
        the last lookup error and the age of the last successful lookup in seconds."""
        with self._lock:
            return [{"value": e.value, "note": e.note, "dns": e.is_dns,
                     "ips": sorted(self.resolved.get(e.value, Resolved()).ips) if e.is_dns else [],
                     "error": self.resolved.get(e.value, Resolved()).error if e.is_dns else None,
                     "age": (self.clock() - self.resolved[e.value].at)
                     if e.is_dns and e.value in self.resolved and self.resolved[e.value].at else None}
                    for e in self.entries]
