"""HTTPS server.

Order of checks for every connection:
  1. access list (access.txt) – checked before the TLS handshake; refused connections are closed at once
  2. temporary block after repeated authentication failures from the same address
  3. TLS handshake (TLS 1.2+)
  4. size limit, then HMAC signature + timestamp + one-time nonce (security.Verifier)
  5. client may run this command?

Endpoints (all POST, all signed):
  /v1/ping      connection test – answers with the version and the commands this client may run
  /v1/execute   {"command": "name", "params": {…}, "mail": {…}, "eml": "<base64 MIME>"}
                optional "inline": {"run": [...]} instead of "command" (only if allow_inline is set for the client)
"""
from __future__ import annotations

import json
import logging
import os
import socket
import socketserver
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__
from .access import AccessList
from .config import Config, ConfigError, parse_command
from .runner import JobError, Runner
from .security import AuthError, Verifier, sign_response

log = logging.getLogger(__name__)
FAIL_WINDOW, FAIL_LIMIT, BLOCK_SECONDS = 600, 10, 900
CONNECTION_TIMEOUT = 30


class FailureTracker:
    """After FAIL_LIMIT failed authentications within FAIL_WINDOW an address is blocked for BLOCK_SECONDS."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self._fails: dict[str, list[float]] = {}
        self._blocked: dict[str, float] = {}
        self._lock = threading.Lock()

    def blocked(self, ip: str) -> bool:
        with self._lock:
            until = self._blocked.get(ip)
            if until and until > self.clock():
                return True
            self._blocked.pop(ip, None)
            return False

    def fail(self, ip: str) -> None:
        now = self.clock()
        with self._lock:
            lst = [t for t in self._fails.get(ip, []) if now - t < FAIL_WINDOW] + [now]
            self._fails[ip] = lst
            if len(lst) >= FAIL_LIMIT:
                self._blocked[ip] = now + BLOCK_SECONDS
                self._fails.pop(ip, None)
                log.warning("Address %s blocked for %d minutes after %d failed authentications",
                            ip, BLOCK_SECONDS // 60, FAIL_LIMIT)
            if len(self._fails) > 10000:            # keep memory bounded
                self._fails = {k: v for k, v in self._fails.items() if now - v[-1] < FAIL_WINDOW}


class ExecutorServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64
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
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(str(cfg.cert), str(cfg.key))
        self.ssl_context = ctx
        family = socket.AF_INET6 if ":" in cfg.listen else socket.AF_INET
        self.address_family = family
        super().__init__((cfg.listen, cfg.port), Handler)

    def server_bind(self):
        if self.address_family == socket.AF_INET6:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)   # "::" = IPv4 and IPv6
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):                             # Windows: no port hijacking
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        socketserver.TCPServer.server_bind(self)        # not HTTPServer.server_bind: no slow reverse DNS
        self.server_name, self.server_port = "executor", self.server_address[1]

    def finish_request(self, request, client_address):
        """Runs in the connection's own thread: access list, block list, then the TLS handshake."""
        ip = client_address[0]
        ok, _ = self.access.check(ip)
        if not ok:
            log.warning("Connection from %s refused (not in access.txt)", ip)
            return
        if self.failures.blocked(ip):
            log.info("Connection from %s refused (temporarily blocked)", ip)
            return
        request.settimeout(CONNECTION_TIMEOUT)
        try:
            tls = self.ssl_context.wrap_socket(request, server_side=True)
        except (ssl.SSLError, OSError) as exc:
            log.info("TLS handshake with %s failed: %s", ip, exc)
            return
        try:
            self.RequestHandlerClass(tls, client_address, self)
        finally:
            try:
                tls.close()
            except OSError:
                pass


class Handler(BaseHTTPRequestHandler):
    server: ExecutorServer
    server_version = "MailRouterExecutor"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):            # access log at debug level only
        log.debug("%s %s", self.client_address[0], fmt % args)

    def _send(self, status: int, obj: dict, secret: str | None = None, nonce: str | None = None) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        if secret and nonce:
            self.send_header("X-MRX-Signature", sign_response(secret, nonce, status, body))
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def do_GET(self):
        self._send(405, {"error": "use POST"})

    def do_POST(self):
        ip = self.client_address[0]
        srv, cfg = self.server, self.server.cfg
        if self.path not in ("/v1/ping", "/v1/execute"):
            return self._send(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self._send(411, {"error": "Content-Length required"})
        if length < 0 or length > cfg.max_body_bytes:
            if 0 < length <= 4 * cfg.max_body_bytes:      # read it, so the client gets the answer, not a reset
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(min(remaining, 1 << 20))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            return self._send(413, {"error": f"request larger than {cfg.max_body_bytes // 1048576} MB"})
        body = self.rfile.read(length)
        if len(body) != length:
            return
        try:
            client_id, nonce = srv.verifier.verify(self.headers, "POST", self.path, body)
        except AuthError as exc:
            srv.failures.fail(ip)
            log.warning("Rejected request from %s: %s", ip, exc)
            return self._send(401, {"error": "not authorised"})
        client = cfg.clients[client_id]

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

        name = str(payload.get("command") or "").strip()
        try:
            if payload.get("inline") is not None:
                if not client.allow_inline:
                    log.warning("Client '%s' (%s) sent an inline command – not allowed", client_id, ip)
                    return reply(403, {"error": "inline commands are not allowed for this client"})
                cmd = parse_command(name or "inline", payload["inline"], "inline ")
            elif not name:
                return reply(400, {"error": "'command' missing"})
            elif name not in cfg.commands:
                return reply(404, {"error": f"unknown command '{name}'"})
            elif not client.may_run(name):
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
            return reply(500, {"error": f"internal error: {exc.__class__.__name__}"})
        if result.status == "started":
            return reply(202, result.to_dict())
        return reply(200, result.to_dict())


def serve(cfg: Config, stop: threading.Event | None = None) -> ExecutorServer:
    """Starts the server in a background thread and returns it (call .shutdown() to stop)."""
    srv = ExecutorServer(cfg)
    srv.access.check("127.0.0.1")              # load the list + start the DNS refresher now
    if not srv.access.active:
        log.warning("access.txt is switched off or empty – every address may connect (signature still required)")
    if not cfg.clients:
        log.warning("No clients configured – every request will be rejected (python -m executor add-client NAME)")
    threading.Thread(target=srv.serve_forever, name="https", daemon=True).start()
    log.info("MailRouter Executor %s listening on https://%s:%d (%d client(s), %d command(s))",
             __version__, cfg.listen, cfg.port, len(cfg.clients), len(cfg.commands))
    return srv

