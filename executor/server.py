"""HTTPS server: accepts connections from MailRouter, authenticates them and hands the job to the runner.

Order of checks for every connection (cheapest and least exposed first):
  1. access list (access.txt) – checked before the TLS handshake; refused connections are closed at once, so an
     address that is not listed never gets to talk TLS or HTTP (no handshake CPU, no parser exposure)
  2. temporary block after repeated authentication failures from the same address (FailureTracker)
  3. TLS handshake (TLS 1.2+, certificate pinned by MailRouter)
  4. size limit, then HMAC signature + timestamp + one-time nonce (security.Verifier)
  5. client may run this command? (allow list per client in config.yaml, inline commands only with allow_inline)
  6. runner.Runner starts the command (synchronously or as a background job) and returns the result

Threading: ThreadingHTTPServer gives every connection its own thread; access list, failure tracker, nonce cache
and monitoring counters are shared between those threads and therefore lock-protected.

Endpoints (POST, signed):
  /v1/ping      connection test – answers with the version and the commands this client may run
  /v1/execute   {"command": "name", "params": {…}, "mail": {…}, "eml": "<base64 MIME>"}
                optional "inline": {"run": [...]} instead of "command" (only if allow_inline is set for the client)
Monitoring (GET, with the monitoring token instead of a signature – see monitoring.py; access list still applies):
  /api/prtg?token=…[&format=xml]   PRTG "HTTP Data Advanced"
  /api/health?token=…              plain JSON, HTTP 503 on error
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import re
import socket
import socketserver
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__
from . import monitoring as mon
from .access import AccessList
from .config import Config, ConfigError, parse_command
from .runner import JobError, Runner
from .security import AuthError, Verifier, sign_response

log = logging.getLogger(__name__)
# the monitoring token may arrive as query parameter – it is masked before a request line is logged
_TOKEN_IN_URL = re.compile(r"(token=)[^&\s]*", re.I)
FAIL_WINDOW, FAIL_LIMIT, BLOCK_SECONDS = 600, 10, 900     # 10 failures in 10 min -> blocked for 15 min
CONNECTION_TIMEOUT = 30          # seconds per socket operation (handshake, reading the request) – stops slow clients


class FailureTracker:
    """After FAIL_LIMIT failed authentications within FAIL_WINDOW an address is blocked for BLOCK_SECONDS.

    Slows down guessing of secrets / the monitoring token. Blocked addresses are refused in
    ExecutorServer.finish_request before the TLS handshake. Thread-safe; `clock` is injectable for tests.
    """

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self._fails: dict[str, list[float]] = {}
        self._blocked: dict[str, float] = {}
        self._lock = threading.Lock()

    def blocked(self, ip: str) -> bool:
        """True while `ip` is blocked; an expired block is dropped on the way."""
        with self._lock:
            until = self._blocked.get(ip)
            if until and until > self.clock():
                return True
            self._blocked.pop(ip, None)
            return False

    def fail(self, ip: str) -> None:
        """Records one failed authentication of `ip`; blocks the address when FAIL_LIMIT is reached."""
        now = self.clock()
        with self._lock:
            # sliding window: only failures of the last FAIL_WINDOW seconds count
            lst = [t for t in self._fails.get(ip, []) if now - t < FAIL_WINDOW] + [now]
            self._fails[ip] = lst
            if len(lst) >= FAIL_LIMIT:
                self._blocked[ip] = now + BLOCK_SECONDS
                self._fails.pop(ip, None)
                log.warning("Address %s blocked for %d minutes after %d failed authentications",
                            ip, BLOCK_SECONDS // 60, FAIL_LIMIT)
            if len(self._fails) > 10000:            # keep memory bounded
                self._fails = {k: v for k, v in self._fails.items() if now - v[-1] < FAIL_WINDOW}

    def blocked_count(self) -> int:
        """Number of addresses blocked right now (monitoring figure)."""
        now = self.clock()
        with self._lock:
            return sum(1 for until in self._blocked.values() if until > now)


class ExecutorServer(ThreadingHTTPServer):
    """The HTTPS server. Owns the shared state of all connections: access list, runner, signature verifier,
    failure tracker and monitoring.

    TLS is not set up on the listening socket but per connection in finish_request, after the access list and
    the block list have been checked. `access` and `runner` can be passed in by tests.
    Raises OSError if the port cannot be bound and ssl.SSLError / OSError if certificate or key cannot be loaded.
    """
    daemon_threads = True              # connection threads must not keep the process alive on shutdown
    request_queue_size = 64            # listen() backlog
    # Windows: SO_EXCLUSIVEADDRUSE instead (see server_bind) – SO_REUSEADDR there would allow port hijacking.
    # Linux: SO_REUSEADDR only allows a restart while old connections are in TIME_WAIT.
    allow_reuse_address = os.name != "nt"
    allow_reuse_port = False

    def __init__(self, cfg: Config, access: AccessList | None = None, runner: Runner | None = None):
        self.cfg = cfg
        self.access = access or AccessList(cfg.access_file)
        self.runner = runner or Runner(cfg.work_dir, cfg.max_parallel_jobs, cfg.keep_jobs_days)
        self.verifier = Verifier({c.id: c.secret for c in cfg.clients.values()}, cfg.max_clock_skew)
        self.failures = FailureTracker()
        self.events = mon.Events()
        self.monitor = mon.Monitor(cfg, self.events, self.runner, self.failures, self.access)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(str(cfg.cert), str(cfg.key))
        self.ssl_context = ctx
        # must be set before super().__init__, which creates and binds the socket
        family = socket.AF_INET6 if ":" in cfg.listen else socket.AF_INET
        self.address_family = family
        super().__init__((cfg.listen, cfg.port), Handler)

    def server_bind(self):
        """Binds the socket. Dual stack for "::"; on Windows exclusive use of the port, so no other process
        (even of another user) can bind the same port and take over connections meant for the executor."""
        if self.address_family == socket.AF_INET6:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)   # "::" = IPv4 and IPv6
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):                             # Windows: no port hijacking
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        socketserver.TCPServer.server_bind(self)        # not HTTPServer.server_bind: no slow reverse DNS
        self.server_name, self.server_port = "executor", self.server_address[1]

    def finish_request(self, request, client_address):
        """Runs in the connection's own thread: access list, block list, then the TLS handshake.

        Returning without a response closes the plain TCP connection (socketserver shuts it down afterwards).
        The checks come before the handshake on purpose: refused addresses cost no TLS work and see nothing
        of the server – not even its certificate.
        """
        ip = client_address[0]
        ok, _ = self.access.check(ip)
        if not ok:
            self.events.add("access_refused")
            log.warning("Connection from %s refused (not in access.txt)", ip)
            return
        if self.failures.blocked(ip):
            log.info("Connection from %s refused (temporarily blocked)", ip)
            return
        request.settimeout(CONNECTION_TIMEOUT)      # also bounds the handshake
        try:
            tls = self.ssl_context.wrap_socket(request, server_side=True)
        except (ssl.SSLError, OSError) as exc:
            # info, not warning: port scanners and clients that reject the self-signed certificate end up here
            log.info("TLS handshake with %s failed: %s", ip, exc)
            return
        try:
            self.RequestHandlerClass(tls, client_address, self)    # parses and answers one HTTP request
        finally:
            try:
                tls.close()
            except OSError:
                pass


class Handler(BaseHTTPRequestHandler):
    """Handles exactly one HTTP request on a TLS connection that has already passed access list and block list.

    Every answer closes the connection (no keep-alive), so each request goes through the access list and the
    TLS handshake again.
    """
    server: ExecutorServer
    server_version = "MailRouterExecutor"
    sys_version = ""                   # no Python version in the Server header
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):            # access log at debug level only – never with the token
        log.debug("%s %s", self.client_address[0], _TOKEN_IN_URL.sub(r"\1***", fmt % args))

    def _send(self, status: int, obj: dict, secret: str | None = None, nonce: str | None = None) -> None:
        """JSON answer. With `secret` and `nonce` (i.e. after a successful signature check) the response is
        signed and bound to the request nonce, so the client can tell it really comes from this executor."""
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        headers = {"X-MRX-Signature": sign_response(secret, nonce, status, body)} if secret and nonce else {}
        self._send_body(status, body, "application/json; charset=utf-8", headers)

    def _send_body(self, status: int, body: bytes, content_type: str, headers: dict | None = None) -> None:
        """Writes status, headers and body and marks the connection to be closed."""
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def do_GET(self):
        """Monitoring endpoints. Authenticated by the monitoring token (query parameter `token` or header
        X-Executor-Token) instead of an HMAC signature, because PRTG can only send a fixed URL.
        A wrong token counts as a failed authentication for the FailureTracker."""
        path, _, query = self.path.partition("?")
        if path not in ("/api/prtg", "/api/health"):
            return self._send(405, {"error": "use POST"})
        srv, ip = self.server, self.client_address[0]
        from urllib.parse import parse_qs
        args = {k: v[-1] for k, v in parse_qs(query).items()}       # repeated parameter: the last one wins
        token = srv.cfg.monitoring.token
        given = args.get("token") or self.headers.get("X-Executor-Token") or ""
        if not token:
            return self._send(403, mon.prtg_error("monitoring is switched off "
                                                  "(python -m executor monitoring --new-token)"))
        if not hmac.compare_digest(given.encode(), token.encode()):    # constant time: no timing side channel
            srv.failures.fail(ip)
            srv.events.add("auth_failed")
            log.warning("Monitoring request from %s with %s token", ip, "a wrong" if given else "no")
            return self._send(403, mon.prtg_error("monitoring token missing or wrong"))
        try:
            m = srv.monitor.collect()
        except Exception as exc:
            log.exception("Monitoring: collecting the figures failed")
            return self._send(500, mon.prtg_error(f"collecting the figures failed: {exc.__class__.__name__}"))
        nocache = {"Cache-Control": "no-store"}
        # health: the HTTP status carries the state (for simple HTTP checks); PRTG: 200, the state is in the
        # channels / the sensor message
        if path == "/api/health":
            body = json.dumps(mon.health_json(m), ensure_ascii=False).encode("utf-8")
            return self._send_body(503 if m.health == mon.ERROR else 200, body, "application/json; charset=utf-8",
                                   nocache)
        if args.get("format") == "xml":
            return self._send_body(200, mon.prtg_xml(m, srv.cfg.monitoring).encode("utf-8"),
                                   "application/xml; charset=utf-8", nocache)
        body = json.dumps(mon.prtg_json(m, srv.cfg.monitoring), ensure_ascii=False).encode("utf-8")
        return self._send_body(200, body, "application/json; charset=utf-8", nocache)

    def do_POST(self):
        """Signed API: /v1/ping and /v1/execute.

        Status codes: 200 done, 202 started in the background, 400 bad request / job error, 401 signature,
        403 command not allowed for the client, 404 unknown path or command, 411/413 body length, 500 internal.
        Answers before the signature check (401, 404 path, 411, 413) are unsigned – the client is not known yet.
        """
        ip = self.client_address[0]
        srv, cfg = self.server, self.server.cfg
        if self.path not in ("/v1/ping", "/v1/execute"):
            return self._send(404, {"error": "not found"})
        # The body is needed for the signature, so its size is limited before it is read (no chunked encoding).
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self._send(411, {"error": "Content-Length required"})
        if length < 0 or length > cfg.max_body_bytes:
            # moderately too large: read and discard it, so the client gets the answer, not a reset
            # (closing a socket with unread data makes the OS send RST); far too large: just close
            if 0 < length <= 4 * cfg.max_body_bytes:
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(min(remaining, 1 << 20))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            return self._send(413, {"error": f"request larger than {cfg.max_body_bytes // 1048576} MB"})
        body = self.rfile.read(length)
        if len(body) != length:            # client closed the connection early – nobody left to answer
            return
        try:
            client_id, nonce = srv.verifier.verify(self.headers, "POST", self.path, body)
        except AuthError as exc:
            srv.failures.fail(ip)
            srv.events.add("auth_failed")
            log.warning("Rejected request from %s: %s", ip, exc)
            # the reason is only logged – the caller learns nothing that helps guessing
            return self._send(401, {"error": "not authorised"})
        client = cfg.clients[client_id]

        # from here on every answer is signed
        def reply(status: int, obj: dict) -> None:
            self._send(status, obj, client.secret, nonce)

        try:
            payload = json.loads(body.decode("utf-8") or "{}")
            if not isinstance(payload, dict):
                raise ValueError("must be a JSON object")
        except (ValueError, UnicodeDecodeError) as exc:
            return reply(400, {"error": f"invalid JSON: {exc}"})

        if self.path == "/v1/ping":
            log.info("Ping from client '%s' (%s)", client_id, ip)
            allowed = sorted(cfg.commands) if "*" in client.commands else sorted(client.commands)
            return reply(200, {"status": "ok", "version": __version__, "client": client_id,
                               "commands": allowed, "inline": client.allow_inline})

        # /v1/execute: resolve the command – either a named command from config.yaml that the client may run,
        # or an inline definition sent by MailRouter (validated like a config entry by parse_command)
        name = str(payload.get("command") or "").strip()
        try:
            if payload.get("inline") is not None:
                if not client.allow_inline:
                    srv.events.add("command_refused")
                    log.warning("Client '%s' (%s) sent an inline command – not allowed", client_id, ip)
                    return reply(403, {"error": "inline commands are not allowed for this client"})
                cmd = parse_command(name or "inline", payload["inline"], "inline ")
            elif not name:
                return reply(400, {"error": "'command' missing"})
            elif name not in cfg.commands:
                srv.events.add("command_refused")
                log.warning("Client '%s' (%s) asked for unknown command '%s'", client_id, ip, name[:64])
                return reply(404, {"error": f"unknown command '{name}'"})
            elif not client.may_run(name):
                srv.events.add("command_refused")
                log.warning("Client '%s' (%s) may not run '%s'", client_id, ip, name)
                return reply(403, {"error": f"client may not run '{name}'"})
            else:
                cmd = cfg.commands[name]
            log.info("Client '%s' (%s): command '%s' for mail \"%s\"", client_id, ip, cmd.name,
                     str((payload.get("mail") or {}).get("subject", ""))[:120])
            result = srv.runner.run(client_id, cmd, payload)
        except (ConfigError, JobError) as exc:
            return reply(400, {"error": str(exc)})
        except Exception as exc:
            log.exception("Job for client '%s' failed", client_id)
            # only the exception class goes to the client; details (paths, output) stay in the log
            return reply(500, {"error": f"internal error: {exc.__class__.__name__}"})
        if result.status == "started":
            return reply(202, result.to_dict())
        return reply(200, result.to_dict())


def serve(cfg: Config, stop: threading.Event | None = None) -> ExecutorServer:
    """Starts the server in a background thread and returns it (call .shutdown() to stop).

    `stop` is not used here; the caller (__main__.run_until) waits on it and shuts the server down.
    Errors while binding the port or loading the certificate are raised to the caller.
    """
    srv = ExecutorServer(cfg)
    logging.getLogger().addHandler(mon.LogCounter(srv.events))     # "Errors / Warnings logged 24h"
    srv.access.check("127.0.0.1")              # load the list + start the DNS refresher now
    if not srv.access.active:
        log.warning("access.txt is switched off or empty – every address may connect (signature still required)")
    if not cfg.clients:
        log.warning("No clients configured – every request will be rejected (python -m executor add-client NAME)")
    threading.Thread(target=srv.serve_forever, name="https", daemon=True).start()
    log.info("MailRouter Executor %s listening on https://%s:%d (%d client(s), %d command(s), monitoring %s)",
             __version__, cfg.listen, cfg.port, len(cfg.clients), len(cfg.commands),
             "on" if cfg.monitoring.token else "off")
    return srv

