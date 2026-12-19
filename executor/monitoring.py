"""Monitoring for PRTG (or any other system that reads JSON / XML) – the same format as MailRouter's.

  GET /api/prtg?token=…              PRTG sensor "HTTP Data Advanced" (JSON, or &format=xml)
  GET /api/health?token=…            plain JSON (status ok / warning / error + all figures), HTTP 503 on error

The token is set in config.yaml (monitoring: token:, python -m executor monitoring --new-token) and may also be sent
as header X-Executor-Token. The address of the PRTG probe must be in access.txt like any other client.

The answer is {"prtg": {"result": [channels…], "text": "0"}} – the message is only the state. The channel
"Health" is 0 = OK, 1 = warning, 2 = error, with limits, so the sensor turns yellow / red by itself (PRTG takes
the limits over when it creates a channel). The reasons are in /api/health and "python -m executor monitoring".

Two sources of figures:
  * job folders (runner.py): jobs of the last 24 hours, read from result.json / mail.json – they survive a
    restart and are also available to the CLI, which has no running service
  * in-memory counters (Events, LogCounter, Runner.running, the failure / access lists of the server):
    refused requests, logged errors etc. since the service started, at most the last 24 hours
`Monitor.collect` caches the result for CACHE_SECONDS (several sensors / probes polling at once read the
folders only once) and the size of the job folder for SIZE_CACHE_SECONDS.

Health verdict: a problem (error) is something that stops MailRouter from using the executor – TLS certificate
missing / expired, less than DISK_ERROR_MB free. Everything that needs a look but still works is a warning
(failed jobs, wrong signatures, blocked addresses, logged errors, certificate expiring soon, little disk space,
no client, access.txt off).
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import secrets
import shutil
import socket
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from xml.sax.saxutils import escape

from . import __version__

log = logging.getLogger(__name__)
OK, WARNING, ERROR = 0, 1, 2
HEALTH_TEXT = {OK: "OK", WARNING: "Warning", ERROR: "Error"}
DAY = 86400
CACHE_SECONDS = 25            # PRTG may poll every 30 s – the job folders are read again after this time
SIZE_CACHE_SECONDS = 600      # size of the job folder (walks every file): at most every 10 minutes
MAX_JOBS_READ = 50_000        # upper bound for one collection (keeps a poll fast even after a flood of jobs)
DISK_ERROR_MB = 100           # below this the data folder's disk is an error (jobs cannot be written any more)


def new_token() -> str:
    """A random monitoring token (32 URL-safe characters – it is sent as query parameter)."""
    return secrets.token_urlsafe(24)


# ------------------------------------------------------------------------------------------ live counters
class Events:
    """Timestamps of events of the last 24 hours, counted in memory (bounded).

    The server calls add() (wrong signature / token, refused command, connection refused by access.txt),
    LogCounter adds the logged errors / warnings. Each kind keeps at most `maxlen` timestamps, so a flood
    of requests cannot use up memory (the count then stops at maxlen). `clock` is replaceable for tests.
    """

    KINDS = ("auth_failed", "command_refused", "access_refused", "errors_logged", "warnings_logged")

    def __init__(self, clock=time.time, maxlen: int = 100_000):
        self.clock = clock
        self.started = clock()
        self._lock = threading.Lock()
        self._events = {k: deque(maxlen=maxlen) for k in self.KINDS}

    def add(self, kind: str) -> None:
        """Records one event now; `kind` must be one of KINDS."""
        with self._lock:
            self._events[kind].append(self.clock())

    def count(self, kind: str, seconds: int = DAY) -> int:
        """Events of this kind in the last `seconds`; older timestamps are dropped on the way."""
        limit = self.clock() - seconds
        with self._lock:
            q = self._events[kind]
            while q and q[0] < limit:
                q.popleft()
            return len(q)


class LogCounter(logging.Handler):
    """Counts the warnings and errors the executor logs (for the channels "Errors / Warnings logged 24h")."""

    def __init__(self, events: Events):
        super().__init__(level=logging.WARNING)
        self.events = events

    def emit(self, record: logging.LogRecord) -> None:
        self.events.add("errors_logged" if record.levelno >= logging.ERROR else "warnings_logged")


# ------------------------------------------------------------------------------------------------- metrics
@dataclass
class Metrics:
    """All figures of one collection plus the verdict. Fields become /api/health keys and PRTG channels."""

    health: int = OK
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    uptime: int = 0                       # seconds since the service started, 0 = not running (offline check)
    jobs_24h: int = 0
    jobs_ok: int = 0                      # exit code 0
    jobs_failed: int = 0                  # exit code ≠ 0
    jobs_timeout: int = 0
    jobs_not_started: int = 0             # the program could not be started at all
    jobs_running: int = 0                 # started and not ended, including jobs waiting for a slot
    max_parallel_jobs: int = 0
    avg_seconds: float = 0.0
    max_seconds: float = 0.0
    last_job_age: int = -1                # seconds since the last job finished, -1 = none in 24 h
    # the following counters are in memory: last 24 h, but only since the service started
    auth_failed: int = 0                  # wrong signature / secret / clock / monitoring token
    command_refused: int = 0              # unknown or not allowed command, inline not allowed
    access_refused: int = 0               # connections refused by access.txt
    addresses_blocked: int = 0            # currently blocked after repeated authentication failures
    errors_logged: int = 0
    warnings_logged: int = 0
    clients: int = 0
    commands: int = 0
    access_list_on: int = 0               # 1 = access.txt is enabled (int: it is a PRTG channel)
    cert_days_left: int = -1              # -1 = certificate missing, unreadable or expired, 0 = expires today
    disk_free_mb: float = 0.0             # free space on the data folder's disk, -1 = unknown
    jobs_folder_mb: float = 0.0
    failing_commands: dict[str, int] = field(default_factory=dict)   # command name -> jobs not OK in 24 h
    version: str = __version__
    host: str = ""
    collected: str = ""                   # local time of the collection, ISO 8601

    @property
    def text(self) -> str:
        """One line with the state and its reasons – for the CLI (the PRTG message is prtg_text)."""
        head = HEALTH_TEXT[self.health]
        if self.problems or self.warnings:
            head += ": " + "; ".join(self.problems + self.warnings)
        else:
            head += f" – {self.jobs_24h} job(s) in 24 h, {self.jobs_running} running"
        return f"{head} · MailRouter Executor {self.version} ({self.host})"[:2000]


def _cert_days_left(cert: Path, now: dt.datetime) -> int | None:
    """Whole days until the certificate expires (negative = expired), None if it cannot be read."""
    try:
        from cryptography import x509
        c = x509.load_pem_x509_certificate(Path(cert).read_bytes())
        # not_valid_after_utc exists from cryptography 42 on; older versions only have the naive UTC value
        end = getattr(c, "not_valid_after_utc", None) or c.not_valid_after.replace(tzinfo=dt.timezone.utc)
        return int((end - now).total_seconds() // DAY)
    except Exception as exc:              # missing / unreadable: reported as unknown
        log.debug("monitoring: certificate not readable: %s", exc)
        return None


def _folder_mb(path: Path) -> float:
    """Total size of all files below `path` in MB. Iterative (no recursion limit), symlinks are not
    followed, files that vanish or cannot be read meanwhile are skipped."""
    total = 0
    stack = [path]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(Path(e.path))
                        else:
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return round(total / 1048576, 1)


def _jobs(work_dir: Path, now: float):
    """(finished at, result, command) of every job of the last 24 hours, newest folders first.

    "Finished at" is the modification time of result.json; jobs without it are still running (or were
    refused while preparing) and are skipped. Unreadable files give an empty result / command "?".
    At most MAX_JOBS_READ jobs are read.
    """
    today = dt.date.fromtimestamp(now)
    n = 0
    # 24 hours always lie within today's and yesterday's day folder
    for day in (today, today - dt.timedelta(days=1)):
        folder = Path(work_dir) / day.isoformat()
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name, reverse=True)
        except OSError:
            continue
        for e in entries:
            if n >= MAX_JOBS_READ:
                return
            res = Path(e.path) / "result.json"
            try:
                finished = res.stat().st_mtime
            except OSError:
                continue                  # still running (or a request that was refused while preparing)
            if now - finished > DAY:
                continue
            n += 1
            try:
                result = json.loads(res.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                result = {}
            try:
                command = json.loads((Path(e.path) / "mail.json").read_text(encoding="utf-8")).get("command", "")
            except (OSError, ValueError):
                command = ""
            yield finished, result, str(command or "?")


class Monitor:
    """Collects the metrics for one executor (server). Cached for CACHE_SECONDS.

    `cfg` is the Config. The live sources are optional: the server passes its Events, Runner, failure
    tracker (blocked addresses) and AccessList; the CLI passes none and gets only the figures from the job
    folders, certificate and disk (uptime 0, counters 0).
    """

    def __init__(self, cfg, events: Events | None = None, runner=None, failures=None, access=None):
        self.cfg, self.runner, self.failures, self.access = cfg, runner, failures, access
        self.events = events
        self._lock = threading.Lock()
        self._cached: tuple[float, Metrics] | None = None
        self._size: tuple[float, float] | None = None

    def collect(self, use_cache: bool = True) -> Metrics:
        """The current metrics (cached unless use_cache is False). Thread-safe: parallel polls wait for
        one collection instead of reading the job folders several times."""
        with self._lock:
            if use_cache and self._cached and time.monotonic() - self._cached[0] < CACHE_SECONDS:
                return self._cached[1]
            m = self._collect()
            self._cached = (time.monotonic(), m)
            return m

    def _collect(self) -> Metrics:
        cfg, mon = self.cfg, self.cfg.monitoring
        now = time.time()
        m = Metrics(host=socket.gethostname(), collected=dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                    clients=len(cfg.clients), commands=len(cfg.commands), max_parallel_jobs=cfg.max_parallel_jobs)

        # jobs of the last 24 hours (job folders: also the jobs before a restart)
        durations, last = [], None
        for finished, r, command in _jobs(cfg.work_dir, now):
            m.jobs_24h += 1
            status, code = r.get("status"), r.get("exit_code")
            if status == "finished" and code == 0:
                m.jobs_ok += 1
            else:
                if status == "timeout":
                    m.jobs_timeout += 1
                elif status == "finished":
                    m.jobs_failed += 1
                else:
                    m.jobs_not_started += 1
                m.failing_commands[command] = m.failing_commands.get(command, 0) + 1
            if isinstance(r.get("seconds"), (int, float)):
                durations.append(float(r["seconds"]))
            last = finished if last is None else max(last, finished)
        if durations:
            m.avg_seconds = round(sum(durations) / len(durations), 2)
            m.max_seconds = round(max(durations), 2)
        if last is not None:
            m.last_job_age = max(0, int(now - last))

        # live state of the running service
        if self.runner is not None:
            m.jobs_running = self.runner.running
        if self.events is not None:
            m.uptime = int(now - self.events.started)
            for k in ("auth_failed", "command_refused", "access_refused", "errors_logged", "warnings_logged"):
                setattr(m, k, self.events.count(k))
        if self.failures is not None:
            m.addresses_blocked = self.failures.blocked_count()
        if self.access is not None:
            m.access_list_on = int(bool(self.access.active))

        # certificate, disk
        days = _cert_days_left(cfg.cert, dt.datetime.now(dt.timezone.utc))
        if days is not None:
            # expired = -1 like "missing": PRTG's error limit (limitminerror=0) fires only below 0
            m.cert_days_left = days if days >= 0 else -1
        try:
            m.disk_free_mb = round(shutil.disk_usage(cfg.data_dir).free / 1048576, 1)
        except OSError:
            m.disk_free_mb = -1.0
        if not self._size or time.monotonic() - self._size[0] > SIZE_CACHE_SECONDS:
            self._size = (time.monotonic(), _folder_mb(cfg.work_dir))
        m.jobs_folder_mb = self._size[1]

        # verdict
        if days is None:
            m.problems.append("TLS certificate missing or unreadable")
        elif days < 0:
            m.problems.append("TLS certificate expired – MailRouter cannot connect any more")
        elif days < mon.warn_cert_days:
            m.warnings.append(f"TLS certificate expires in {days} day(s)")
        if 0 <= m.disk_free_mb < DISK_ERROR_MB:
            m.problems.append(f"only {m.disk_free_mb:.0f} MB free on the data folder's disk")
        elif 0 <= m.disk_free_mb < mon.warn_free_disk_mb:
            m.warnings.append(f"{m.disk_free_mb:.0f} MB free on the data folder's disk")
        bad = m.jobs_failed + m.jobs_timeout + m.jobs_not_started
        if bad:                           # e.g. "3 job(s) not OK in 24 h (2 failed, 1 timed out: 2× import, 1× x)"
            parts = [f"{n}× {c}" for c, n in sorted(m.failing_commands.items(), key=lambda x: (-x[1], x[0]))[:5]]
            kinds = [f"{n} {w}" for n, w in ((m.jobs_failed, "failed"), (m.jobs_timeout, "timed out"),
                                             (m.jobs_not_started, "could not start")) if n]
            m.warnings.append(f"{bad} job(s) not OK in 24 h ({', '.join(kinds)}: {', '.join(parts)})")
        if m.auth_failed:
            m.warnings.append(f"{m.auth_failed} request(s) with wrong signature or token (24 h)")
        if m.addresses_blocked:
            m.warnings.append(f"{m.addresses_blocked} address(es) blocked after failed logins")
        if m.command_refused:
            m.warnings.append(f"{m.command_refused} request(s) for unknown / not allowed commands (24 h)")
        if m.errors_logged:
            m.warnings.append(f"{m.errors_logged} error(s) logged (24 h)")
        if not m.clients:
            m.warnings.append("no client configured (python -m executor add-client NAME)")
        if self.access is not None and not m.access_list_on:
            m.warnings.append("access.txt is switched off – every address may connect")
        m.health = ERROR if m.problems else WARNING if m.warnings else OK
        return m


# --------------------------------------------------------------------------------------------- PRTG format
def _ch(name: str, value, unit: str = "Count", **extra) -> dict:
    """One PRTG channel. Floats need "float": 1, otherwise PRTG rounds them; `extra` are limit settings etc."""
    c = {"channel": name, "value": value, "unit": unit}
    if isinstance(value, float):
        c["float"] = 1
        c["decimalmode"] = "2"
    c.update(extra)
    return c


def channels(m: Metrics, warn_cert_days: int = 30, warn_free_disk_mb: int = 1024) -> list[dict]:
    """The PRTG channels. Limits (limitmode=1) are only applied by PRTG when it creates a channel; changing
    them here later has no effect on existing sensors. "limitmaxwarning=0" = warning as soon as the count
    is above 0; "limitminwarning=0.5" on a 0/1 value = warning at 0. The channel names are the identity of
    a channel in PRTG – renaming one creates a new channel."""
    return [
        _ch("Health", m.health, "Custom", customunit="0=OK 1=Warn 2=Err", limitmode=1, limitmaxwarning=0,
            limitmaxerror=1, limitwarningmsg="MailRouter Executor needs attention",
            limiterrormsg="MailRouter Executor has a problem"),
        _ch("Uptime", m.uptime, "TimeSeconds"),
        _ch("Jobs 24h", m.jobs_24h),
        _ch("Jobs OK 24h", m.jobs_ok),
        _ch("Jobs failed 24h", m.jobs_failed, limitmode=1, limitmaxwarning=0),
        _ch("Jobs timed out 24h", m.jobs_timeout, limitmode=1, limitmaxwarning=0),
        _ch("Jobs not started 24h", m.jobs_not_started, limitmode=1, limitmaxwarning=0),
        _ch("Jobs running", m.jobs_running),
        _ch("Max parallel jobs", m.max_parallel_jobs),
        _ch("Average job duration 24h", float(m.avg_seconds), "TimeSeconds"),
        _ch("Longest job 24h", float(m.max_seconds), "TimeSeconds"),
        _ch("Last job age", m.last_job_age, "TimeSeconds"),
        _ch("Requests with wrong signature 24h", m.auth_failed, limitmode=1, limitmaxwarning=0),
        _ch("Commands refused 24h", m.command_refused, limitmode=1, limitmaxwarning=0),
        _ch("Connections refused by access list 24h", m.access_refused),
        _ch("Addresses blocked", m.addresses_blocked, limitmode=1, limitmaxwarning=0),
        _ch("Errors logged 24h", m.errors_logged, limitmode=1, limitmaxwarning=0),
        _ch("Warnings logged 24h", m.warnings_logged),
        _ch("Clients", m.clients, limitmode=1, limitminwarning=0.5),
        _ch("Commands", m.commands),
        _ch("Access list active", m.access_list_on, "Custom", customunit="1=yes", limitmode=1, limitminwarning=0.5),
        _ch("Certificate days left", m.cert_days_left, "Custom", customunit="days", limitmode=1,
            limitminwarning=warn_cert_days, limitminerror=0, limitwarningmsg="TLS certificate expires soon"),
        _ch("Free disk space", float(m.disk_free_mb), "Custom", customunit="MB", limitmode=1,
            limitminwarning=warn_free_disk_mb, limitminerror=DISK_ERROR_MB),
        _ch("Job folder size", float(m.jobs_folder_mb), "Custom", customunit="MB"),
    ]


def prtg_json(m: Metrics, mon=None) -> dict:
    """The answer for "HTTP Data Advanced" in JSON; `mon` (config Monitoring) supplies the warning limits."""
    return {"prtg": {"result": channels(m, *_limits(mon)), "text": prtg_text(m)}}


def prtg_xml(m: Metrics, mon=None) -> str:
    """The same as prtg_json in PRTG's XML format (&format=xml); the XML tags are CamelCase."""
    names = {"channel": "Channel", "value": "Value", "unit": "Unit", "customunit": "CustomUnit",
             "limitmode": "LimitMode", "limitmaxwarning": "LimitMaxWarning", "limitmaxerror": "LimitMaxError",
             "limitminwarning": "LimitMinWarning", "limitminerror": "LimitMinError",
             "limitwarningmsg": "LimitWarningMsg", "limiterrormsg": "LimitErrorMsg", "float": "Float",
             "decimalmode": "DecimalMode"}
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', "<prtg>"]
    for c in channels(m, *_limits(mon)):
        parts.append("  <result>")
        parts += [f"    <{names[k]}>{escape(str(v))}</{names[k]}>" for k, v in c.items()]
        parts.append("  </result>")
    parts += [f"  <text>{escape(prtg_text(m))}</text>", "</prtg>"]
    return "\n".join(parts)


def prtg_text(m: Metrics) -> str:
    """The sensor message in PRTG: only the state 0 / 1 / 2 (the reasons are in /api/health and in
    "python -m executor monitoring")."""
    return str(m.health)


def prtg_error(text: str) -> dict:
    """PRTG's error answer (token wrong / monitoring off / collecting failed): the sensor goes red with
    this text."""
    return {"prtg": {"error": 1, "text": f"MailRouter Executor: {text}"}}


def health_json(m: Metrics) -> dict:
    """Plain JSON (not PRTG-specific) – e.g. for Uptime Kuma or scripts."""
    data = {k: v for k, v in m.__dict__.items() if k not in ("problems", "warnings", "health")}
    return {"status": HEALTH_TEXT[m.health].lower(), "problems": m.problems, "warnings": m.warnings, **data}


def _limits(mon) -> tuple[int, int]:
    """(warn_cert_days, warn_free_disk_mb) from the config, or the defaults."""
    return (mon.warn_cert_days, mon.warn_free_disk_mb) if mon is not None else (30, 1024)
