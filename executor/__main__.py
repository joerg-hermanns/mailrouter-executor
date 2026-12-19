"""Command line: setup and administration of the executor, and the entry point of the service.

  python -m executor init [--name HOST …] [--port N]   create config.yaml, access.txt and the TLS certificate
  python -m executor set-port N                     change the HTTPS port (config.yaml + firewall rule)
  python -m executor add-client NAME [--commands a,b]   authorise a MailRouter instance (prints its config block)
  python -m executor check                          validate the configuration
  python -m executor monitoring [--new-token|--off] monitoring for PRTG: token, URL and the current figures
  python -m executor fingerprint                    SHA-256 fingerprint of the TLS certificate
  python -m executor run                            run in the foreground (Ctrl+C stops)
  python -m executor test --url … --client … --secret … --fingerprint … [--command NAME]
  python -m executor service install|remove|start|stop|status [--user ACCOUNT --password …] [--firewall]
                                                    (Windows service or systemd unit on Linux)

The data folder is %ProgramData%\\MailRouterExecutor (Windows) or /var/lib/mailrouter-executor (Linux) unless
--data or MRX_DATA says otherwise. It holds everything of one installation: config.yaml (with the client
secrets), access.txt, tls/ (certificate and private key), scripts/, jobs/ and executor.log – which is why
init restricts its permissions to administrators and the service account (restrict_acl).

"run" and the service both end up in run_until(), which loads the config and starts server.serve().
The hidden subcommand "service-host" is what the Windows service starts (see service.py).
Exit codes: 0 = OK, 1 = failed, 2 = configuration error (message on stderr).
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

# config.yaml written by "init". {restart}, {monitoring} and {commands} are filled per platform by
# config_template() with str.replace – not str.format, because the text contains YAML braces ({}, {eml} …).
CONFIG_BASE = """\
# MailRouter Executor – configuration. Changes need a restart of the service:
#   {restart}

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

{monitoring}
# Authorised MailRouter instances – add one with:  python -m executor add-client NAME
clients: {}

# Commands that MailRouter may start. Programs are started WITHOUT a shell (argument list).
# Placeholders: {eml} {json} {job_dir} {job_id} {client} {command} {subject} {sender} {sender_name} {rule}
#               {mailbox} {received} {message_id} {link} {message} {param:NAME}
# Same values as environment variables: MRX_EML, MRX_JSON, MRX_SUBJECT, … MRX_PARAM_<NAME>.
# wait: true  -> MailRouter waits for the exit code (≠ 0 = the rule fails, the mail goes to the error folder)
# wait: false -> answer right away, the command runs in the background
commands:
{commands}"""

COMMANDS_WINDOWS = """\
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

COMMANDS_LINUX = """\
  save-mail:
    bash: scripts/save-mail.sh          # relative paths: relative to this folder
    timeout: 60
    wait: true
#  invoice-import:                        # your own copy of scripts/mail-template.sh
#    bash: scripts/invoice-import.sh
#    args: ["--target", "/srv/invoices"]
#    timeout: 120
#  ticket-import:
#    run: ["/opt/ticket/bin/import", "--file", "{eml}", "--queue", "{param:queue}"]
#    cwd: /opt/ticket
#    timeout: 120
#    wait: false
"""


def config_template() -> str:
    """The initial config.yaml for this platform (restart hint and example commands differ)."""
    base =CONFIG_BASE.replace("{monitoring}", config_mod.MONITORING_BLOCK)
    if os.name == "nt":
        return base.replace("{restart}", "python -m executor service restart   (or: Restart-Service "
                                   "MailRouterExecutor)").replace("{commands}", COMMANDS_WINDOWS)
    return base.replace("{restart}", "sudo systemctl restart mailrouter-executor").replace(
        "{commands}", COMMANDS_LINUX)


CONFIG_TEMPLATE = config_template()          # for this platform

# script templates shipped with the package; "init" copies them into <data>/scripts
TEMPLATE_FILE = Path(__file__).parent / "templates" / "mail-template.ps1"
TEMPLATE_FILE_SH = Path(__file__).parent / "templates" / "mail-template.sh"

# scripts/save-mail.ps1 / .sh – the example command "save-mail" of the initial config.yaml
SAMPLE_SCRIPT =r"""# Example command: copies the mail into a folder. Parameters come from the executor.
param([string]$Eml, [string]$Json)
$data = Get-Content -Raw -Encoding UTF8 $Json | ConvertFrom-Json
$target = Join-Path (Split-Path $PSScriptRoot) "inbox"      # <data folder>\inbox
New-Item -ItemType Directory -Force $target | Out-Null
if ($Eml) { Copy-Item $Eml (Join-Path $target "$($data.job_id).eml") }
Write-Output "saved mail '$($data.mail.subject)' from $($data.mail.sender)"
"""

SAMPLE_SCRIPT_SH = r"""#!/bin/bash
# Example command: copies the mail into a folder. The values come from the executor as MRX_* variables.
set -euo pipefail
target="$(dirname "$(dirname "$(readlink -f "$0")")")/inbox"     # <data folder>/inbox
mkdir -p "$target"
if [[ -n "${MRX_EML:-}" ]]; then cp "$MRX_EML" "$target/$MRX_JOB_ID.eml"; fi
echo "saved mail '${MRX_SUBJECT:-}' from ${MRX_SENDER:-}"
"""


def service_module():
    """Windows service (pywin32) or systemd unit (Linux). Both modules offer the same functions
    (manage, state, update_firewall_port); imported lazily because pywin32 only exists on Windows."""
    if os.name == "nt":
        from . import service
    else:
        from . import service_linux as service
    return service


def default_data_dir() -> Path:
    """The data folder when --data is not given: MRX_DATA, otherwise the platform default."""
    if os.environ.get("MRX_DATA"):
        return Path(os.environ["MRX_DATA"])
    if os.name == "nt":
        return Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "MailRouterExecutor"
    return Path("/var/lib/mailrouter-executor")


def setup_logging(cfg: config_mod.Config | None, console: bool = True) -> None:
    """Console and / or rotating log file as configured; replaces any earlier logging setup (force=True)."""
    handlers: list[logging.Handler] = []
    if console and sys.stdout:                  # a Windows service has no sys.stdout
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
    service account). Linux: owner = service account, mode 700/600."""
    if os.name != "nt":
        from .service_linux import set_owner
        set_owner(path, extra_account)
        return
    import subprocess
    # well-known SIDs instead of names (names are localised): S-1-5-32-544 = Administrators, S-1-5-18 = SYSTEM
    grants = ["/grant:r", "*S-1-5-32-544:(OI)(CI)F", "/grant:r", "*S-1-5-18:(OI)(CI)F"]
    if extra_account is None:                   # default: the account of the installed service (if any)
        from .service import installed_account
        extra_account = installed_account()
    from .service import is_local_system
    if is_local_system(extra_account):          # LocalSystem = SYSTEM, which is granted anyway
        extra_account = None
    me = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True).stdout
    sid = me.strip().split(",")[-1].strip('"') if me.strip() else ""
    if sid.startswith("S-1-5-21-"):             # the (admin) user running this keeps access – not SYSTEM etc.
        grants += ["/grant:r", f"*{sid}:(OI)(CI)F"]
    if extra_account:                           # the service account: modify (jobs, log), not change permissions
        grants += ["/grant:r", f"{extra_account}:(OI)(CI)M"]
    # /inheritance:r drops the permissions inherited from ProgramData (there: Users may read)
    r = subprocess.run(["icacls", str(path), "/inheritance:r", *grants, "/Q"], capture_output=True, text=True)
    if r.returncode == 0:      # everything inside inherits exactly these permissions
        r = subprocess.run(["icacls", str(path / "*"), "/reset", "/T", "/C", "/Q"], capture_output=True,
                           text=True)
    if r.returncode != 0:
        print(f"  ! could not restrict access to {path}: {r.stdout.strip()} {r.stderr.strip()}")


def cmd_init(data: Path, names: list[str], force: bool, port: int | None = None) -> int:
    """Creates the data folder: config.yaml, example script, script template, access.txt, TLS certificate,
    restricted permissions. Existing files are kept (config and certificate are replaced with --force), so
    init can be run again after an update; only the script template is always refreshed.
    `names` are the DNS names / IPs for the certificate."""
    data.mkdir(parents=True, exist_ok=True)
    cfg_path = data / "config.yaml"
    if cfg_path.exists() and not force:
        print(f"{cfg_path} exists – kept")
    else:
        cfg_path.write_text(config_template(), encoding="utf-8")
        print(f"created {cfg_path}")
    if port is not None:
        config_mod.set_port(data, port)
        print(f"port: {port}")
    windows = os.name == "nt"
    script = data / "scripts" / ("save-mail.ps1" if windows else "save-mail.sh")
    if not script.exists():
        script.parent.mkdir(parents=True, exist_ok=True)
        # "\n": bash fails on CRLF ("\r: command not found"); PowerShell accepts either
        script.write_text(SAMPLE_SCRIPT if windows else SAMPLE_SCRIPT_SH, encoding="utf-8", newline="\n")
    src = TEMPLATE_FILE if windows else TEMPLATE_FILE_SH
    template = data / "scripts" / src.name                     # refreshed on every init (update): copy it to use it
    template.parent.mkdir(parents=True, exist_ok=True)
    template.write_bytes(src.read_bytes())
    if not windows:
        for f in (script, template):
            f.chmod(0o700)
    acc = data / "access.txt"
    if not acc.exists():
        from .access import HEADER
        acc.write_text(HEADER + "\nenabled: yes\n\n127.0.0.1             # this machine (tests)\n"
                       "# 203.0.113.10        # MailRouter server\n"
                       "# mailrouter.example.com  # or its DNS name\n", encoding="utf-8")
        print(f"created {acc} – add the address of your MailRouter server(s)!")
    cfg = config_mod.load(data)                 # validates the (new or kept) config and resolves the cert paths
    if not cfg.cert.exists() or force:
        generate_certificate(cfg.cert, cfg.key, names)
        print(f"created TLS certificate {cfg.cert}")
    restrict_acl(data)
    print(f"\nTLS fingerprint (SHA-256): {cert_fingerprint(cfg.cert)}")
    print("Next:  python -m executor add-client <name-of-the-mailrouter-instance>")
    return 0


def mailrouter_block(cfg: config_mod.Config, client_id: str, secret: str) -> str:
    """The "executors:" block for MailRouter's config.yaml (URL, client id, secret, pinned fingerprint)."""
    host = socket.getfqdn()
    port = "" if cfg.port == 443 else f":{cfg.port}"
    return (f"executors:\n  {host.split('.')[0].lower()}:\n"
            f"    url: https://{host}{port}\n"
            f"    client_id: {client_id}\n"
            f"    secret: \"{secret}\"\n"
            f"    fingerprint: \"{cert_fingerprint(cfg.cert)}\"\n")


def cmd_add_client(data: Path, name: str, commands: str) -> int:
    """Adds a client with a new random secret to config.yaml and prints the block for MailRouter's
    config.yaml. `commands` is a comma separated list of command names (empty = "*")."""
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
    """Changes the port in config.yaml and in the firewall rule of the service (if there is one)."""
    old =config_mod.load(data).port
    config_mod.set_port(data, port)
    print(f"port changed in {data / 'config.yaml'}: {old} -> {port}")
    service = service_module()
    service.update_firewall_port(port, data)
    state = service.state()
    if state == "running":
        print("restart the service to listen on the new port:  python -m executor service restart")
    elif state is None:
        print("(service not installed)")
    print(f"In MailRouter's config.yaml change the url of this executor to:  https://{socket.getfqdn()}"
          + ("" if port == 443 else f":{port}"))
    return 0


def cmd_check(data: Path) -> int:
    """Loads the config (errors -> exit code 2 in main) and prints a summary with hints."""
    cfg = config_mod.load(data)
    print(f"config OK: {len(cfg.clients)} client(s), {len(cfg.commands)} command(s), port {cfg.port}")
    if cfg.log_file:
        rot = (f"new file at {cfg.log_max_bytes / 1048576:g} MB, {cfg.log_keep} old file(s) kept"
               if cfg.log_max_bytes else "no rotation")
        print(f"log: {cfg.log_file} ({rot})")
    for c in cfg.commands.values():
        print(f"  {c.name}: {' '.join(c.argv)}  (timeout {c.timeout}s, {'wait' if c.wait else 'background'})")
        if not Path(c.argv[0]).is_absolute() and c.argv[0].lower() not in ("powershell.exe", "pwsh", "bash"):
            print("    ! program without full path – it is searched in PATH of the service account")
    for c in cfg.clients.values():
        print(f"  client {c.id}: commands {', '.join(c.commands)}{', inline allowed' if c.allow_inline else ''}")
    if cfg.cert.exists():
        print(f"TLS fingerprint: {cert_fingerprint(cfg.cert)}")
    from .access import AccessList
    a = AccessList(cfg.access_file, background=False)
    print(f"access.txt: {'on' if a.active else 'OFF – every address may connect'}, {len(a.entries)} entries")
    print(f"monitoring (PRTG): {'on' if cfg.monitoring.token else 'off'}")
    for p in a.problems:
        print(f"  ! {p}")
    return 0


def monitoring_url(cfg: config_mod.Config, token: str) -> str:
    """The URL to enter in the PRTG sensor."""
    port = "" if cfg.port == 443 else f":{cfg.port}"
    return f"https://{socket.getfqdn()}{port}/api/prtg?token={token}"


def cmd_monitoring(data: Path, new_token: bool, off: bool) -> int:
    """Creates / removes the monitoring token if asked, then shows the URL and the current figures."""
    from . import monitoring as mon
    if new_token or off:
        token = mon.new_token() if new_token else ""
        config_mod.set_monitoring_token(data, token)
        print("New monitoring token written to config.yaml." if token else
              "Monitoring switched off (token removed from config.yaml) – /api/prtg and /api/health answer 403.")
        state = service_module().state()
        if state == "running":
            print("Restart the service to apply it:  python -m executor service restart")
    cfg = config_mod.load(data)
    token = cfg.monitoring.token
    if token:
        print("\nPRTG: sensor \"HTTP Data Advanced\", URL (keep it private – the token is in it):")
        print(f"  {monitoring_url(cfg, token)}")
        print("  XML instead of JSON: add &format=xml · plain JSON for other tools: /api/health?token=…")
        print(f"Add the address of the PRTG probe to {cfg.access_file}.")
    elif not off:
        print("Monitoring is off. Switch it on with:  python -m executor monitoring --new-token")
    # what the service would answer now (figures from the job folders; the live counters only in the service)
    m = mon.Monitor(cfg).collect(use_cache=False)
    print(f"\nNow: {m.text}")
    print(f"  jobs 24 h: {m.jobs_24h} (OK {m.jobs_ok}, failed {m.jobs_failed}, timeout {m.jobs_timeout}, "
          f"not started {m.jobs_not_started}), average {m.avg_seconds:.1f}s, longest {m.max_seconds:.1f}s")
    print(f"  certificate: {m.cert_days_left} day(s) left · free disk: {m.disk_free_mb:.0f} MB · "
          f"job folder: {m.jobs_folder_mb:.1f} MB")
    print("  (refused requests, logged errors and running jobs are counted by the running service)")
    return 0


def run_until(data: Path, stop: threading.Event, console: bool = True) -> None:
    """Runs the HTTPS server until `stop` is set (Ctrl+C in "run", the service manager for the service)."""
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
    """Calls an executor like MailRouter does: /v1/ping, or /v1/execute with a test mail if --command is
    given. Exit code 0 if the answer is a 2xx status."""
    from .client import call
    import urllib3
    urllib3.disable_warnings()          # the certificate is self-signed; the fingerprint pins it instead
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
    """Parses the command line and runs the subcommand; returns the exit code."""
    ap =argparse.ArgumentParser(prog="executor", description=f"MailRouter Executor {__version__}")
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
    p = sub.add_parser("monitoring", help="monitoring for PRTG: token, URL and the current figures")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--new-token", action="store_true", help="create a (new) token – switches monitoring on")
    g.add_argument("--off", action="store_true", help="remove the token – switches monitoring off")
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
    p.add_argument("--user", help="service account – Windows: default LocalSystem, e.g. 'NT SERVICE\\MailRouterExecutor'; "
                                  "Linux: default 'mailrouter-executor'")
    p.add_argument("--password", default=None)
    p.add_argument("--firewall", action="store_true", help="install: open the port in the firewall "
                                                            "(Windows firewall, ufw or firewalld)")
    sub.add_parser("service-host", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    data = (args.data or default_data_dir()).resolve()

    try:
        # subcommands that work on the data folder directly (followed by the ownership fix below)
        if args.cmd in ("init", "set-port", "add-client", "check", "monitoring"):
            if args.cmd == "init":
                rc = cmd_init(data, args.name, args.force, args.port)
            elif args.cmd == "set-port":
                rc = cmd_set_port(data, args.port)
            elif args.cmd == "check":
                rc = cmd_check(data)
            elif args.cmd == "monitoring":
                rc = cmd_monitoring(data, args.new_token, args.off)
            else:
                rc = cmd_add_client(data, args.name, args.commands)
            # run with sudo: files written by root (also scripts an admin added) back to the service account
            if os.name != "nt" and os.geteuid() == 0:
                from .service_linux import set_owner, unit_user
                if unit_user():
                    set_owner(data)
            return rc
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
            return service_module().manage(args.action, data, args.user, args.password, args.firewall)
        if args.cmd == "service-host":
            from . import service
            return service.host(data)
    except config_mod.ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
