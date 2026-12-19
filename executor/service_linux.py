"""Linux service (systemd). Works on every distribution with systemd (Debian, Ubuntu, RHEL/Rocky/Alma, SUSE …).

The unit runs   <program>/.venv/bin/python -m executor --data <folder> run   as an unprivileged system user
(default "mailrouter-executor"). It may bind port 443 through CAP_NET_BIND_SERVICE – nothing else of root.

Same functions as service.py (Windows): `manage()` implements `python -m executor service …`, `state()` and
`update_firewall_port()` are used by the CLI. Unlike Windows there is no separate service host – systemd simply
runs `python -m executor run` as a normal foreground process.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

SERVICE_NAME = "mailrouter-executor"
UNIT_FILE = Path("/etc/systemd/system") / f"{SERVICE_NAME}.service"
DEFAULT_USER = "mailrouter-executor"
ROOT = Path(__file__).resolve().parents[1]           # program folder (put on PYTHONPATH by the unit)
FIREWALL_MARK = ".firewall-port"          # in the data folder: the port this executor opened in the firewall


def _q(value: object) -> str:
    """A value for a systemd unit line (quotes for paths with spaces)."""
    s = str(value)
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"' if any(c in s for c in ' "\\') else s


def unit_text(data: Path, user: str, python: str | None = None) -> str:
    """Content of the systemd unit file. `python` defaults to the running interpreter (the .venv one when
    called through install.sh)."""
    python = python or sys.executable
    return f"""\
# MailRouter Executor – created by "python -m executor service install". Changes: edit and run
#   systemctl daemon-reload && systemctl restart {SERVICE_NAME}
[Unit]
Description=MailRouter Executor (HTTPS webhook for MailRouter)
Documentation=https://github.com/joerg-hermanns/mailrouter-executor
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={user}
WorkingDirectory={_q(data)}
Environment=PYTHONPATH={_q(ROOT)}
Environment=PYTHONUNBUFFERED=1
ExecStart={_q(python)} -m executor --data {_q(data)} run
# port 443 without root
AmbientCapabilities=CAP_NET_BIND_SERVICE
UMask=0077
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
"""


def _systemctl(*args: str, check: bool = False) -> subprocess.CompletedProcess:
    """Runs systemctl. With `check` a non-zero exit code ends the program with systemctl's message."""
    if not shutil.which("systemctl"):
        raise SystemExit("systemctl not found – this needs a Linux with systemd (or use 'run' in the foreground)")
    r = subprocess.run(["systemctl", *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise SystemExit(f"systemctl {' '.join(args)} failed: {(r.stderr or r.stdout).strip()}")
    return r


def _require_root(action: str) -> None:
    if os.geteuid() != 0:
        raise SystemExit(f"'service {action}' needs root – run it with sudo")


def unit_user() -> str | None:
    """The account in the installed unit (None if not installed)."""
    try:
        for line in UNIT_FILE.read_text(encoding="utf-8").splitlines():
            if line.startswith("User="):
                return line[5:].strip()
    except OSError:
        return None
    return None


def set_owner(data: Path, user: str | None = None) -> None:
    """Data folder: owned by the service account, only it (and root) may read it – it holds the client secrets
    and the TLS key. Scripts keep their execute bit.

    Folders and executable files become 700, all other files 600. Without root (or if `user` does not exist)
    only the modes are changed. Symlinks are skipped, so a link in the data folder cannot be used to change
    files elsewhere. Errors are printed, not raised.
    """
    user = user or unit_user()
    uid = gid = -1                                      # -1 = leave owner unchanged
    if user and os.geteuid() == 0:
        import pwd
        try:
            pw = pwd.getpwnam(user)
            uid, gid = pw.pw_uid, pw.pw_gid
        except KeyError:
            print(f"  ! user '{user}' does not exist – owner not changed")
    for dirpath, dirnames, filenames in os.walk(data):
        for p in [dirpath, *(os.path.join(dirpath, f) for f in filenames)]:
            if os.path.islink(p):
                continue
            try:
                if uid >= 0:
                    os.chown(p, uid, gid)
                mode = os.stat(p).st_mode
                os.chmod(p, 0o700 if os.path.isdir(p) or mode & 0o100 else 0o600)
            except OSError as exc:
                print(f"  ! {p}: {exc}")


# ------------------------------------------------------------------------------------------------ firewall
def _ufw_active() -> bool:
    """ufw installed and enabled (Debian / Ubuntu)."""
    if not shutil.which("ufw"):
        return False
    r = subprocess.run(["ufw", "status"], capture_output=True, text=True)
    return r.returncode == 0 and "Status: active" in r.stdout


def _firewalld_active() -> bool:
    """firewalld installed and running (RHEL family, SUSE)."""
    if not shutil.which("firewall-cmd"):
        return False
    return subprocess.run(["firewall-cmd", "--state"], capture_output=True, text=True).returncode == 0


def _firewall(add: bool, port: int) -> bool:
    """Opens / closes port/tcp in ufw or firewalld (whichever is active). True if a firewall was changed."""
    rule = f"{port}/tcp"
    if _ufw_active():
        args = ["ufw", "allow", rule] if add else ["ufw", "delete", "allow", rule]
        r = subprocess.run(args, capture_output=True, text=True)
        print(f"firewall (ufw): {'opened' if add else 'closed'} {rule}" if r.returncode == 0
              else f"firewall (ufw): {(r.stderr or r.stdout).strip()}")
        return r.returncode == 0
    if _firewalld_active():
        flag = "--add-port" if add else "--remove-port"
        # change the permanent configuration (survives reboots), then reload so it applies now (default zone)
        r = subprocess.run(["firewall-cmd", "--permanent", f"{flag}={rule}"], capture_output=True, text=True)
        subprocess.run(["firewall-cmd", "--reload"], capture_output=True)
        print(f"firewall (firewalld): {'opened' if add else 'closed'} {rule}" if r.returncode == 0
              else f"firewall (firewalld): {(r.stderr or r.stdout).strip()}")
        return r.returncode == 0
    if add:
        print("firewall: no active ufw / firewalld found – open the port yourself if another firewall is used")
    return False


def update_firewall_port(port: int, data: Path | None = None) -> None:
    """After a port change: move the port opened by 'service install --firewall' (if it opened one).

    The marker file FIREWALL_MARK records which port the executor opened, so only that port is ever closed –
    never a port the admin opened for something else. Needs root; otherwise nothing is changed.
    """
    mark = (data / FIREWALL_MARK) if data else None
    if not mark or not mark.exists() or os.geteuid() != 0:
        return
    try:
        old = int(mark.read_text().strip())
    except ValueError:
        old = None
    if old and old != port:
        _firewall(False, old)
    if _firewall(True, port):
        mark.write_text(str(port))


def state() -> str | None:
    """"running", "stopped", … or None if the service is not installed."""
    if not UNIT_FILE.exists() or not shutil.which("systemctl"):
        return None
    out = subprocess.run(["systemctl", "is-active", SERVICE_NAME], capture_output=True, text=True).stdout.strip()
    return {"active": "running", "inactive": "stopped", "failed": "stopped (failed)",
            "activating": "starting", "deactivating": "stopping"}.get(out, out or "unknown")


def manage(action: str, data: Path, user: str | None, password: str | None, firewall: bool) -> int:
    """`service <action>`: install, remove, start, stop, restart or status. Returns the exit code.

    install: checks the configuration, hands the data folder to the service account, writes and enables the
    unit and opens the firewall with `firewall`. remove: disables and stops the service, deletes the unit and
    closes the port it opened; the data folder stays. `password` is unused (Windows only).
    Fatal problems (no root, no systemd, user missing) end the program with SystemExit.
    """
    from . import config as config_mod

    if action == "install":
        _require_root(action)
        cfg = config_mod.load(data)                     # refuse to install a broken configuration
        if not cfg.cert.exists():
            raise SystemExit("TLS certificate missing – run 'init' first")
        user = user or DEFAULT_USER
        import pwd
        try:
            pwd.getpwnam(user)
        except KeyError:
            raise SystemExit(f"user '{user}' does not exist – create it (install.sh does) or pass --user") from None
        set_owner(data, user)
        # 644: the unit contains no secrets, and systemd / admins must be able to read it
        UNIT_FILE.write_text(unit_text(data, user), encoding="utf-8")
        os.chmod(UNIT_FILE, 0o644)
        _systemctl("daemon-reload", check=True)
        _systemctl("enable", SERVICE_NAME, check=True)
        if firewall and _firewall(True, cfg.port):
            (data / FIREWALL_MARK).write_text(str(cfg.port))     # remember it, so 'remove' closes exactly this port
        print(f"service '{SERVICE_NAME}' installed ({UNIT_FILE}, user {user}) and enabled at boot")
        print(f"start it with:  sudo systemctl start {SERVICE_NAME}")
    elif action == "remove":
        _require_root(action)
        _systemctl("disable", "--now", SERVICE_NAME)       # no check: removing a half-installed service must work
        UNIT_FILE.unlink(missing_ok=True)
        _systemctl("daemon-reload")
        mark = data / FIREWALL_MARK
        if mark.exists():
            try:
                _firewall(False, int(mark.read_text().strip()))
            except ValueError:
                pass
            mark.unlink()
        print(f"service '{SERVICE_NAME}' removed (data folder {data} kept)")
    elif action in ("start", "stop", "restart"):
        _require_root(action)
        r = _systemctl(action, SERVICE_NAME)
        if r.returncode != 0:
            print(f"{action} failed: {(r.stderr or r.stdout).strip()}\n"
                  f"details:  journalctl -u {SERVICE_NAME} -n 50", file=sys.stderr)
            return 1
        print({"start": "running", "stop": "stopped", "restart": "restarted"}[action])
    elif action == "status":
        print(state() or "not installed")
    return 0
