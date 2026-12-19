"""Configuration: loads and validates config.yaml from the data folder, and edits it for the CLI.

Everything else gets a `Config` object from `load()`; the server, the runner and the monitoring never read
the YAML themselves. The file is read once at start – changes need a restart of the service.

    listen: 0.0.0.0
    port: 443
    tls: {cert: tls/executor.crt, key: tls/executor.key}   # relative paths: relative to the data folder
    max_body_mb: 50                  # largest request body
    max_clock_skew_seconds: 300      # allowed difference of the signed timestamp
    max_parallel_jobs: 4
    work_dir: jobs                   # job folders, see runner.py
    keep_jobs_days: 14
    logging: {file: executor.log, level: INFO, max_size_mb: 5, keep: 5}
    monitoring: {token: "", warn_free_disk_mb: 1024, warn_cert_days: 30}   # see monitoring.py
    clients:                         # authorised MailRouter instances
      mailrouter-prod:
        secret: ${MRX_SECRET_PROD}   # environment variables are expanded
        commands: ["*"]              # command names this client may run ("*" = all)
        allow_inline: false          # may the client send its own command line? (default: no)
    commands:
      ticket-import:
        run: ["C:\\Tools\\import.exe", "--eml", "{eml}", "--subject", "{subject}"]
        timeout: 120
        wait: true

A command is given in one of three forms (see `parse_command`):
    run: [program, arg, …]                 any program, started without a shell
    powershell: script.ps1, args: [ … ]   powershell.exe -File (Windows) / pwsh -File (Linux)
    bash: script.sh, args: [ … ]          /bin/bash script.sh (Linux)
plus optional cwd, timeout (1 … 86400 s, default 300), wait (default true) and env.

Validation rules (every violation is a ConfigError, the service does not start):
  * ${VAR} must be set in the environment; client ids and command names: letters, digits, . _ - (max. 64)
  * client secrets have at least 32 characters, a monitoring token (if set) at least 16
  * a client may only list commands that exist
  * only known placeholders; the program itself (argv[0]) must not contain one
  * batch files / cmd.exe only get the placeholders that the executor fills itself (SAFE_PLACEHOLDERS),
    because cmd.exe re-parses its arguments and mail text could otherwise run its own commands

The CLI changes config.yaml (add-client, set-port, monitoring --new-token) by editing the text, not by
dumping the parsed YAML, so the comments of the file are kept. After each change the file is loaded again;
if it is no longer valid, the old text is written back.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .security import _CLIENT

# placeholders filled by the executor itself (paths and ids, never mail text)
SAFE_PLACEHOLDERS = {"eml", "json", "job_dir", "job_id", "client", "command"}
# placeholders with text from the mail – may contain anything the sender typed
MAIL_PLACEHOLDERS = {"subject", "sender", "sender_name", "rule", "mailbox", "received", "message_id", "link",
                     "message"}
# a placeholder in an argument: {name} or {param:NAME} (NAME = a parameter of the MailRouter rule)
_PH = re.compile(r"\{(param:[A-Za-z0-9_.-]+|[a-z_]+)\}")
BATCH_EXT = (".bat", ".cmd")
_NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")      # command names


class ConfigError(Exception):
    """config.yaml (or an inline command) is invalid; the message says what to fix."""


@dataclass
class Command:
    """One command that a client may run (from config.yaml, or an inline command of a client)."""

    name: str
    argv: list[str]                  # program + arguments, placeholders not yet filled
    cwd: str | None = None
    timeout: int = 300
    wait: bool = True                # True: answer with exit code / output; False: answer 202 immediately
    env: dict[str, str] = field(default_factory=dict)
    ps_args_at: int | None = None    # "powershell:" command: index in argv where the script's arguments start

    @property
    def is_batch(self) -> bool:
        """True if the program runs through cmd.exe (a .bat / .cmd file or cmd itself). Such commands get
        neither mail text placeholders nor mail text environment variables (see the module docstring)."""
        exe = Path(self.argv[0]).name.lower()
        return exe.endswith(BATCH_EXT) or exe in ("cmd", "cmd.exe")


@dataclass
class Client:
    """An authorised MailRouter instance: its id, the shared HMAC secret and what it may run."""

    id: str
    secret: str
    commands: list[str]                  # allowed command names, "*" = all
    allow_inline: bool = False           # may send its own command line instead of a configured command

    def may_run(self, command: str) -> bool:
        return "*" in self.commands or command in self.commands


@dataclass
class Monitoring:
    """The "monitoring:" block (PRTG / health endpoints)."""

    token: str = ""                # empty = /api/prtg and /api/health switched off
    warn_free_disk_mb: int = 1024    # warning when the disk of the data folder has less free space
    warn_cert_days: int = 30         # warning this many days before the TLS certificate expires


@dataclass
class Config:
    """The validated configuration. All paths are absolute (relative ones are resolved against data_dir)."""

    data_dir: Path
    listen: str = "0.0.0.0"
    port: int = 443
    cert: Path = Path("tls/executor.crt")
    key: Path = Path("tls/executor.key")
    max_body_bytes: int = 50 * 1024 * 1024
    max_clock_skew: int = 300
    max_parallel_jobs: int = 4
    work_dir: Path = Path("jobs")
    keep_jobs_days: int = 14
    log_file: Path | None = None
    log_level: str = "INFO"
    log_max_bytes: int = 5 * 1024 * 1024   # rotate at this size (0 = never rotate)
    log_keep: int = 5                      # old versions kept: executor.log.1 … executor.log.N
    clients: dict[str, Client] = field(default_factory=dict)
    commands: dict[str, Command] = field(default_factory=dict)
    monitoring: Monitoring = field(default_factory=Monitoring)

    @property
    def access_file(self) -> Path:
        """The IP access list (see access.py); always in the data folder, not configurable."""
        return self.data_dir / "access.txt"


def _expand_env(value: Any) -> Any:
    """Replaces ${NAME} in every string of the parsed YAML (recursively) with the environment variable.
    A variable that is not set is an error – an empty secret must never be used silently."""
    if isinstance(value, str):
        def sub(m: re.Match) -> str:
            v = os.environ.get(m.group(1))
            if v is None:
                raise ConfigError(f"environment variable {m.group(1)} is not set")
            return v
        return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", sub, value)
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    return value


def placeholders(argv: list[str]) -> set[str]:
    """The placeholder names used in the arguments, e.g. {"eml", "param:queue"}."""
    return {m.group(1) for a in argv for m in _PH.finditer(a)}


def parse_command(name: str, raw: dict, where: str = "", base: Path | None = None) -> Command:
    """A command from the config or an inline command sent by a client (same rules).

    `where` prefixes error messages ("inline "), `base` is the folder relative script paths are resolved
    against (the data folder; None for inline commands). Raises ConfigError if the command is invalid.
    """
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}command '{name}': must be a mapping")
    ps_args_at = None
    if raw.get("powershell"):
        script = Path(str(raw["powershell"]))
        if base is not None and not script.is_absolute():
            script = base / script
        args = raw.get("args") or []
        if not isinstance(args, list):
            raise ConfigError(f"{where}command '{name}': 'args' must be a list [\"-Name\", \"{{value}}\", …]")
        if os.name == "nt":
            # Bypass: the script is chosen by the admin in config.yaml, a machine policy must not block it
            argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                    "-File", str(script)]
        else:                                                 # PowerShell 7 on Linux
            argv = ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(script)]
        # the runner binds "-Name", "value" pairs from here on (runner.bind_powershell_args)
        ps_args_at = len(argv)
        argv += [str(a) for a in args]
    elif raw.get("bash"):
        script = Path(str(raw["bash"]))
        if base is not None and not script.is_absolute():
            script = base / script
        args = raw.get("args") or []
        if not isinstance(args, list):
            raise ConfigError(f"{where}command '{name}': 'args' must be a list [\"--name\", \"{{value}}\", …]")
        argv = ["/bin/bash" if os.name != "nt" else "bash", str(script), *[str(a) for a in args]]
    elif raw.get("run"):
        run = raw["run"]
        argv = [str(a) for a in run] if isinstance(run, list) else None
        if not argv:
            raise ConfigError(f"{where}command '{name}': 'run' must be a list [program, arg, …] "
                              "(no shell string – arguments are passed without a shell)")
    else:
        raise ConfigError(f"{where}command '{name}': 'run', 'bash' or 'powershell' missing")
    if _PH.search(argv[0]):         # the mail must never choose which program runs
        raise ConfigError(f"{where}command '{name}': the program itself must not contain placeholders")
    cmd = Command(name=name, argv=argv, cwd=str(raw["cwd"]) if raw.get("cwd") else None,
                  timeout=int(raw.get("timeout", 300)), wait=bool(raw.get("wait", True)),
                  env={str(k): str(v) for k, v in (raw.get("env") or {}).items()}, ps_args_at=ps_args_at)
    if not 1 <= cmd.timeout <= 86400:
        raise ConfigError(f"{where}command '{name}': timeout must be 1 … 86400 seconds")
    unknown = {p for p in placeholders(argv)
               if p not in SAFE_PLACEHOLDERS | MAIL_PLACEHOLDERS and not p.startswith("param:")}
    if unknown:
        raise ConfigError(f"{where}command '{name}': unknown placeholder(s) {', '.join(sorted(unknown))}")
    if cmd.is_batch:
        risky = {p for p in placeholders(argv) if p not in SAFE_PLACEHOLDERS}
        if risky:
            # cmd.exe interprets & | < > ^ % in arguments – text from a mail could run its own commands
            raise ConfigError(f"{where}command '{name}': batch files / cmd.exe may only use "
                              f"{{eml}}, {{json}}, {{job_dir}}, {{job_id}} – not {', '.join(sorted(risky))}. "
                              "Read the values from the JSON file or use PowerShell.")
    return cmd


def load(data_dir: Path) -> Config:
    """Reads, expands and validates <data_dir>/config.yaml. Raises ConfigError with a readable message."""
    data_dir = Path(data_dir).resolve()
    path = data_dir / "config.yaml"
    if not path.exists():
        raise ConfigError(f"{path} not found – create it with:  python -m executor init")
    try:
        # utf-8-sig: Windows editors (Notepad) may save the file with a BOM
        raw = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    raw = _expand_env(raw)

    def rel(p: Any, default: str) -> Path:
        pp = Path(str(p or default))
        return pp if pp.is_absolute() else data_dir / pp

    tls = raw.get("tls") or {}
    log = raw.get("logging") or {}
    cfg = Config(
        data_dir=data_dir,
        listen=str(raw.get("listen", "0.0.0.0")),
        port=int(raw.get("port", 443)),
        cert=rel(tls.get("cert"), "tls/executor.crt"),
        key=rel(tls.get("key"), "tls/executor.key"),
        max_body_bytes=int(float(raw.get("max_body_mb", 50)) * 1024 * 1024),
        max_clock_skew=int(raw.get("max_clock_skew_seconds", 300)),
        max_parallel_jobs=max(1, int(raw.get("max_parallel_jobs", 4))),
        work_dir=rel(raw.get("work_dir"), "jobs"),
        keep_jobs_days=int(raw.get("keep_jobs_days", 14)),
        # "file:" empty / null switches the log file off (console only); missing = executor.log
        log_file=rel(log.get("file"), "executor.log") if log.get("file", "executor.log") else None,
        log_level=str(log.get("level", "INFO")).upper(),
    )
    try:
        size_mb = float(log.get("max_size_mb", 5))
        cfg.log_keep = int(log.get("keep", 5))
    except (TypeError, ValueError):
        raise ConfigError("logging: max_size_mb and keep must be numbers") from None
    if not 0 <= size_mb <= 10_000:
        raise ConfigError("logging: max_size_mb must be 0 … 10000 (0 = never rotate)")
    if not 1 <= cfg.log_keep <= 1000:
        raise ConfigError("logging: keep must be 1 … 1000 (number of old log files)")
    cfg.log_max_bytes = int(size_mb * 1024 * 1024)
    mon = raw.get("monitoring") or {}
    if not isinstance(mon, dict):
        raise ConfigError("monitoring: must be a mapping (token: …)")
    try:
        cfg.monitoring = Monitoring(token=str(mon.get("token") or "").strip(),
                                    warn_free_disk_mb=int(mon.get("warn_free_disk_mb", 1024)),
                                    warn_cert_days=int(mon.get("warn_cert_days", 30)))
    except (TypeError, ValueError):
        raise ConfigError("monitoring: warn_free_disk_mb and warn_cert_days must be numbers") from None
    if cfg.monitoring.token and len(cfg.monitoring.token) < 16:
        raise ConfigError("monitoring: token shorter than 16 characters "
                          "(create one with: python -m executor monitoring --new-token)")
    if not 0 <= cfg.monitoring.warn_free_disk_mb <= 10_000_000 or not 0 <= cfg.monitoring.warn_cert_days <= 3650:
        raise ConfigError("monitoring: warn_free_disk_mb must be 0 … 10000000, warn_cert_days 0 … 3650")
    for cid, c in (raw.get("clients") or {}).items():
        cid = str(cid)
        if not _CLIENT.match(cid):
            raise ConfigError(f"client id '{cid}': only letters, digits, . _ - (max. 64)")
        c = c or {}
        secret = str(c.get("secret") or "")
        if len(secret) < 32:
            raise ConfigError(f"client '{cid}': secret missing or shorter than 32 characters "
                              "(create one with: python -m executor add-client NAME)")
        cmds = c.get("commands", ["*"])
        cmds = [str(x) for x in (cmds if isinstance(cmds, list) else [cmds])]
        cfg.clients[cid] = Client(cid, secret, cmds, bool(c.get("allow_inline", False)))
    for name, c in (raw.get("commands") or {}).items():
        if not _NAME.match(str(name)):
            raise ConfigError(f"command name '{name}': only letters, digits, . _ - (max. 64)")
        cfg.commands[str(name)] = parse_command(str(name), c, base=data_dir)
    # typos in a client's command list would otherwise only show up as refused requests
    for cl in cfg.clients.values():
        missing = [n for n in cl.commands if n != "*" and n not in cfg.commands]
        if missing:
            raise ConfigError(f"client '{cl.id}': unknown command(s) {', '.join(missing)}")
    return cfg


def append_client(data_dir: Path, client_id: str, secret: str, commands: list[str]) -> None:
    """Adds a client block to config.yaml as text, so the comments in the file are kept.

    The block is inserted directly below the top-level "clients:" line (replacing an empty "{}" / null
    there), or a new "clients:" section is appended. Raises ConfigError if the client exists or the result
    is not valid (the file is then restored).
    """
    path = Path(data_dir) / "config.yaml"
    text = path.read_text(encoding="utf-8-sig")
    raw = yaml.safe_load(text) or {}
    if client_id in (raw.get("clients") or {}):
        raise ConfigError(f"client '{client_id}' already exists")
    block = (f"  {client_id}:\n    secret: \"{secret}\"\n"
             f"    commands: {json.dumps(commands)}\n"         # a JSON list is valid YAML flow syntax
             f"    allow_inline: false\n")
    # "clients:" alone or with an empty value ({} / null / ~) and an optional comment; existing clients
    # below it stay where they are, the new one comes first
    m = re.search(r"^clients:[ \t]*(\{\}|null|~)?[ \t]*(#.*)?$", text, re.M)
    if not m:
        new = text.rstrip("\n") + "\n\nclients:\n" + block
    else:
        new = text[:m.start()] + "clients:\n" + block + text[m.end():]
    path.write_text(new, encoding="utf-8")
    try:
        load(data_dir)          # still valid? otherwise put the old file back
    except ConfigError:
        path.write_text(text, encoding="utf-8")
        raise


# appended by set_monitoring_token to older config.yaml files without a monitoring block; also part of the
# template written by "init" (__main__.CONFIG_BASE)
MONITORING_BLOCK = """\
# Monitoring with PRTG (sensor "HTTP Data Advanced"):  GET https://<this machine>/api/prtg?token=…
# Create / change the token with:  python -m executor monitoring --new-token   (empty = switched off)
monitoring:
  token: ""
  warn_free_disk_mb: 1024    # warning when the disk of the data folder has less free space
  warn_cert_days: 30         # warning this many days before the TLS certificate expires
"""


def set_monitoring_token(data_dir: Path, token: str) -> None:
    """Sets "token:" under "monitoring:" in config.yaml as text (comments are kept); adds the block if missing.

    An empty token switches monitoring off. Raises ConfigError (and restores the file) if the result does
    not load or does not contain the new token.
    """
    path = Path(data_dir) / "config.yaml"
    # line endings normalised so the regexes only have to handle "\n"; the file is written back with "\n"
    text = path.read_text(encoding="utf-8-sig").replace("\r\n", "\n")
    line = f'  token: "{token}"'
    padded = text if text.endswith("\n") else text + "\n"
    # "monitoring:" (optionally empty: {} / null / ~) and the indented or blank lines that belong to it
    block = re.search(r"^monitoring:[ \t]*(\{\}|null|~)?[ \t]*(#.*)?\n((?:[ \t]+.*\n|[ \t]*\n)*)", padded, re.M)
    if not block:
        new = padded.rstrip("\n") + "\n\n" + MONITORING_BLOCK.replace('  token: ""', line)
    else:
        # replace only the value – a comment after it stays
        body, n = re.subn(r"^[ \t]+token:[^#\n]*", line, block.group(3), count=1, flags=re.M)
        if not n:
            body = line + "\n" + body
        new = padded[:block.start()] + "monitoring:\n" + body + padded[block.end():]
    path.write_text(new, encoding="utf-8")
    try:
        if load(data_dir).monitoring.token != token:
            raise ConfigError("monitoring token could not be changed")
    except ConfigError:
        path.write_text(text, encoding="utf-8")
        raise


def set_port(data_dir: Path, port: int) -> None:
    """Changes "port:" in config.yaml as text, so the comments in the file are kept.

    A comment after the value stays aligned at column 30 (as in the template); a missing "port:" line is
    appended. Raises ConfigError for an invalid port or if the result does not load (the file is restored).
    """
    port = int(port)
    if not 1 <= port <= 65535:
        raise ConfigError(f"port {port}: must be 1 … 65535")
    path = Path(data_dir) / "config.yaml"
    text = path.read_text(encoding="utf-8-sig")

    def repl(m: re.Match) -> str:
        value = f"port: {port}"
        return value + " " * max(1, 29 - len(value)) + m.group(1) if m.group(1) else value

    new, n = re.subn(r"^port:[^#\n]*(#.*)?$", repl, text, count=1, flags=re.M)
    if not n:
        new = text.rstrip("\n") + f"\nport: {port}\n"
    path.write_text(new, encoding="utf-8")
    try:
        if load(data_dir).port != port:
            raise ConfigError("port could not be changed")
    except ConfigError:
        path.write_text(text, encoding="utf-8")
        raise
