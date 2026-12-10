"""Command line.

  python -m executor init [--name HOST …] [--port N]   create config.yaml, access.txt and the TLS certificate
  python -m executor set-port N                     change the HTTPS port (config.yaml + firewall rule)
  python -m executor add-client NAME [--commands a,b]   authorise a MailRouter instance (prints its config block)
  python -m executor check                          validate the configuration
  python -m executor fingerprint                    SHA-256 fingerprint of the TLS certificate
  python -m executor run                            run in the foreground (Ctrl+C stops)
  python -m executor test --url … --client … --secret … --fingerprint … [--command NAME]
  python -m executor service install|remove|start|stop|status [--user ACCOUNT --password …] [--firewall]

The data folder is %ProgramData%\\MailRouterExecutor (Windows) unless --data or MRX_DATA says otherwise.
"""
from __future__ import annotations

import argparse
import logging
import os
import socket
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import __version__
from . import config as config_mod
from .security import cert_fingerprint, generate_certificate, new_secret

log = logging.getLogger("executor")

CONFIG_TEMPLATE = """\
# MailRouter Executor – configuration. Changes need a restart of the service:
#   python -m executor service stop / start   (or: Restart-Service MailRouterExecutor)

listen: "::"                 # all addresses, IPv4 and IPv6 ("0.0.0.0" = IPv4 only)
port: 443                    # HTTPS port – change with: python -m executor set-port 8443
tls:
  cert: tls/executor.crt     # created by "init"; MailRouter pins its fingerprint
  key: tls/executor.key
max_body_mb: 50              # largest accepted request (the mail incl. attachments, base64)
max_clock_skew_seconds: 300  # allowed time difference between MailRouter and this machine
max_parallel_jobs: 4
work_dir: jobs               # one folder per job: mail.eml, mail.json, stdout/stderr, result
keep_jobs_days: 14
logging:
  file: executor.log
  level: INFO                # DEBUG (very detailed), INFO (normal), WARNING, ERROR, CRITICAL (only serious errors)
  max_size_mb: 5             # start a new file at this size (0 = never rotate)
  keep: 5                    # old files kept (executor.log.1 … .5), older ones are deleted

# Authorised MailRouter instances – add one with:  python -m executor add-client NAME
clients: {}

# Commands that MailRouter may start. Programs are started WITHOUT a shell (argument list).
# Placeholders: {eml} {json} {job_dir} {job_id} {client} {command} {subject} {sender} {sender_name} {rule}
#               {mailbox} {received} {message_id} {link} {message} {param:NAME}
# Same values as environment variables: MRX_EML, MRX_JSON, MRX_SUBJECT, … MRX_PARAM_<NAME>.
# wait: true  -> MailRouter waits for the exit code (≠ 0 = the rule fails, the mail goes to the error folder)
# wait: false -> answer right away, the command runs in the background
commands:
  save-mail:
    powershell: scripts/save-mail.ps1   # relative paths: relative to this folder
    args: ["-Eml", "{eml}", "-Json", "{json}"]
    timeout: 60
    wait: true
#  invoice-import:                        # your own copy of scripts/mail-template.ps1
#    powershell: scripts/invoice-import.ps1
#    args: ["-Eml", "{eml}", "-Json", "{json}"]
#    timeout: 120
#  ticket-import:
#    run: ["C:\\\\Tools\\\\Ticket\\\\import.exe", "--file", "{eml}", "--queue", "{param:queue}"]
#    cwd: C:\\Tools\\Ticket
#    timeout: 120
#    wait: false
"""

TEMPLATE_FILE = Path(__file__).parent / "templates" / "mail-template.ps1"

SAMPLE_SCRIPT = r"""# Example command: copies the mail into a folder. Parameters come from the executor.
param([string]$Eml, [string]$Json)
$data = Get-Content -Raw -Encoding UTF8 $Json | ConvertFrom-Json
$target = Join-Path (Split-Path $PSScriptRoot) "inbox"      # <data folder>\inbox
New-Item -ItemType Directory -Force $target | Out-Null
if ($Eml) { Copy-Item $Eml (Join-Path $target "$($data.job_id).eml") }
Write-Output "saved mail '$($data.mail.subject)' from $($data.mail.sender)"
"""


def default_data_dir() -> Path:
    if os.environ.get("MRX_DATA"):
        return Path(os.environ["MRX_DATA"])
    if os.name == "nt":
        return Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "MailRouterExecutor"
    return Path("data")


def setup_logging(cfg: config_mod.Config | None, console: bool = True) -> None:
    handlers: list[logging.Handler] = []
    if console and sys.stdout:
        handlers.append(logging.StreamHandler(sys.stdout))
    if cfg and cfg.log_file:
        cfg.log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(cfg.log_file, maxBytes=cfg.log_max_bytes, backupCount=cfg.log_keep,
                                            encoding="utf-8", delay=True))
    logging.basicConfig(level=getattr(logging, cfg.log_level if cfg else "INFO", logging.INFO),
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", handlers=handlers, force=True)
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def restrict_acl(path: Path, extra_account: str | None = None) -> None:
    """Data folder (contains the client secrets and the TLS key): only Administrators, SYSTEM (and the
    service account) – Windows only."""
    if os.name != "nt":
        os.chmod(path, 0o700)
        return
    import subprocess
    grants = ["/grant:r", "*S-1-5-32-544:(OI)(CI)F", "/grant:r", "*S-1-5-18:(OI)(CI)F"]
    me = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True).stdout
    sid = me.strip().split(",")[-1].strip('"') if me.strip() else ""
    if sid.startswith("S-1-5-21-"):             # the (admin) user running this keeps access – not SYSTEM etc.
        grants += ["/grant:r", f"*{sid}:(OI)(CI)F"]
    if extra_account:
        grants += ["/grant:r", f"{extra_account}:(OI)(CI)M"]
    r = subprocess.run(["icacls", str(path), "/inheritance:r", *grants, "/Q"], capture_output=True, text=True)
    if r.returncode == 0:      # everything inside inherits exactly these permissions
        r = subprocess.run(["icacls", str(path / "*"), "/reset", "/T", "/C", "/Q"], capture_output=True,
                           text=True)
    if r.returncode != 0:
        print(f"  ! could not restrict access to {path}: {r.stdout.strip()} {r.stderr.strip()}")


def cmd_init(data: Path, names: list[str], force: bool, port: int | None = None) -> int:
    data.mkdir(parents=True, exist_ok=True)
    cfg_path = data / "config.yaml"
    if cfg_path.exists() and not force:
        print(f"{cfg_path} exists – kept")
    else:
        cfg_path.write_text(CONFIG_TEMPLATE, encoding="utf-8")
        print(f"created {cfg_path}")
    if port is not None:
        config_mod.set_port(data, port)
        print(f"port: {port}")
    script = data / "scripts" / "save-mail.ps1"
    if not script.exists():
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(SAMPLE_SCRIPT, encoding="utf-8")
    template = data / "scripts" / "mail-template.ps1"          # refreshed on every init (update): copy it to use it
    template.parent.mkdir(parents=True, exist_ok=True)
    template.write_bytes(TEMPLATE_FILE.read_bytes())
    acc = data / "access.txt"
    if not acc.exists():
        from .access import HEADER
        acc.write_text(HEADER + "\nenabled: yes\n\n127.0.0.1             # this machine (tests)\n"
                       "# 203.0.113.10        # MailRouter server\n"
                       "# mailrouter.example.com  # or its DNS name\n", encoding="utf-8")
        print(f"created {acc} – add the address of your MailRouter server(s)!")
    cfg = config_mod.load(data)
    if not cfg.cert.exists() or force:
        generate_certificate(cfg.cert, cfg.key, names)
        print(f"created TLS certificate {cfg.cert}")
    restrict_acl(data)
    print(f"\nTLS fingerprint (SHA-256): {cert_fingerprint(cfg.cert)}")
    print("Next:  python -m executor add-client <name-of-the-mailrouter-instance>")
    return 0


def mailrouter_block(cfg: config_mod.Config, client_id: str, secret: str) -> str:
    host = socket.getfqdn()
    port = "" if cfg.port == 443 else f":{cfg.port}"
    return (f"executors:\n  {host.split('.')[0].lower()}:\n"
            f"    url: https://{host}{port}\n"
            f"    client_id: {client_id}\n"
            f"    secret: \"{secret}\"\n"
            f"    fingerprint: \"{cert_fingerprint(cfg.cert)}\"\n")


def cmd_add_client(data: Path, name: str, commands: str) -> int:
    secret = new_secret()
    cmds = [c.strip() for c in commands.split(",") if c.strip()] or ["*"]
    config_mod.append_client(data, name, secret, cmds)
    cfg = config_mod.load(data)
    print(f"Client '{name}' added (commands: {', '.join(cmds)}). Restart the service to activate it.\n")
    print("Put this into the config.yaml of that MailRouter instance (keep the secret private,")
    print("better: secret: ${EXECUTOR_SECRET} and the value in .env):\n")
    print(mailrouter_block(cfg, name, secret))
    return 0


def cmd_set_port(data: Path, port: int) -> int:
    old = config_mod.load(data).port
    config_mod.set_port(data, port)
    print(f"port changed in {data / 'config.yaml'}: {old} -> {port}")
    if os.name == "nt":
        from . import service
        service.update_firewall_port(port)
        state = service.state()
        if state == "running":
            print("restart the service to listen on the new port:  python -m executor service restart")
        elif state is None:
            print("(service not installed)")
    print(f"In MailRouter's config.yaml change the url of this executor to:  https://{socket.getfqdn()}"
          + ("" if port == 443 else f":{port}"))
    return 0


def cmd_check(data: Path) -> int:
    cfg = config_mod.load(data)
    print(f"config OK: {len(cfg.clients)} client(s), {len(cfg.commands)} command(s), port {cfg.port}")
    if cfg.log_file:
        rot = (f"new file at {cfg.log_max_bytes / 1048576:g} MB, {cfg.log_keep} old file(s) kept"
               if cfg.log_max_bytes else "no rotation")
        print(f"log: {cfg.log_file} ({rot})")
    for c in cfg.commands.values():
        print(f"  {c.name}: {' '.join(c.argv)}  (timeout {c.timeout}s, {'wait' if c.wait else 'background'})")
        if not Path(c.argv[0]).is_absolute() and c.argv[0].lower() != "powershell.exe":
            print("    ! program without full path – it is searched in PATH of the service account")
    for c in cfg.clients.values():
        print(f"  client {c.id}: commands {', '.join(c.commands)}{', inline allowed' if c.allow_inline else ''}")
    if cfg.cert.exists():
        print(f"TLS fingerprint: {cert_fingerprint(cfg.cert)}")
    from .access import AccessList
    a = AccessList(cfg.access_file, background=False)
    print(f"access.txt: {'on' if a.active else 'OFF – every address may connect'}, {len(a.entries)} entries")
    for p in a.problems:
        print(f"  ! {p}")
    return 0


def run_until(data: Path, stop: threading.Event, console: bool = True) -> None:
    cfg = config_mod.load(data)
    setup_logging(cfg, console)
    from .server import serve
    srv = serve(cfg)
    try:
        stop.wait()
    finally:
        log.info("Stopping")
        srv.shutdown()
        srv.server_close()


def cmd_test(args) -> int:
    from .client import call
    import urllib3
    urllib3.disable_warnings()
    if args.command:
        payload = {"command": args.command, "params": dict(p.split("=", 1) for p in args.param),
                   "mail": {"subject": "Test from MailRouter Executor", "sender": "test@example.com",
                            "rule": "test"}}
        path = "/v1/execute"
    else:
        payload, path = {}, "/v1/ping"
    import requests
    try:
        status, data = call(args.url, args.client, args.secret, args.fingerprint, path, payload, args.timeout)
    except (requests.RequestException, RuntimeError) as exc:
        print(f"failed: {exc}")
        return 1
    print(status, data)
    return 0 if status < 300 else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="executor", description=f"MailRouter Executor {__version__}")
    ap.add_argument("--data", type=Path, default=None, help="data folder (default: %(default)s)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init")
    p.add_argument("--name", action="append", default=[], help="DNS name / IP for the certificate (repeatable)")
    p.add_argument("--force", action="store_true", help="overwrite config.yaml and the certificate")
    p.add_argument("--port", type=int, help="HTTPS port to listen on (default 443)")
    p = sub.add_parser("set-port", help="change the HTTPS port (config.yaml and firewall rule)")
    p.add_argument("port", type=int)
    p = sub.add_parser("add-client")
    p.add_argument("name")
    p.add_argument("--commands", default="*", help="comma separated command names (default: all)")
    sub.add_parser("check")
    sub.add_parser("fingerprint")
    sub.add_parser("run")
    p = sub.add_parser("test")
    p.add_argument("--url", required=True)
    p.add_argument("--client", required=True)
    p.add_argument("--secret", required=True)
    p.add_argument("--fingerprint", default="")
    p.add_argument("--command")
    p.add_argument("--param", action="append", default=[], help="NAME=VALUE")
    p.add_argument("--timeout", type=float, default=60)
    p = sub.add_parser("service")
    p.add_argument("action", choices=["install", "remove", "start", "stop", "restart", "status"])
    p.add_argument("--user", help="service account (default: LocalSystem), e.g. 'NT SERVICE\\MailRouterExecutor'")
    p.add_argument("--password", default=None)
    p.add_argument("--firewall", action="store_true", help="install: open the port in the Windows firewall")
    sub.add_parser("service-host", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    data = (args.data or default_data_dir()).resolve()

    try:
        if args.cmd == "init":
            return cmd_init(data, args.name, args.force, args.port)
        if args.cmd == "set-port":
            return cmd_set_port(data, args.port)
        if args.cmd == "add-client":
            return cmd_add_client(data, args.name, args.commands)
        if args.cmd == "check":
            return cmd_check(data)
        if args.cmd == "fingerprint":
            print(cert_fingerprint(config_mod.load(data).cert))
            return 0
        if args.cmd == "test":
            return cmd_test(args)
        if args.cmd == "run":
            stop = threading.Event()
            try:
                run_until(data, stop)
            except KeyboardInterrupt:
                stop.set()
            return 0
        if args.cmd == "service":
            from . import service
            return service.manage(args.action, data, args.user, args.password, args.firewall)
        if args.cmd == "service-host":
            from . import service
            return service.host(data)
    except config_mod.ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
