"""Windows service (pywin32). Works on Windows Server and Windows 10/11.

The service runs   <python.exe> <project>\\service_host.py --data <folder> service-host
(or, for a PyInstaller build,  mailrouter-executor.exe --data <folder> service-host). The base interpreter is
used instead of the venv launcher because the service control manager must talk to the process it started.
(On Windows .venv\\Scripts\\python.exe is only a launcher that starts the real interpreter as a child process.)

`manage()` implements `python -m executor service install|remove|start|stop|restart|status`; `host()` is the
entry point inside the service process, which then runs the same server as `python -m executor run`
(__main__.run_until). The Linux counterpart with the same functions is service_linux.py.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

SERVICE_NAME = "MailRouterExecutor"
DISPLAY_NAME = "MailRouter Executor"
DESCRIPTION = ("Runs configured commands for authorised MailRouter instances (HTTPS webhook, "
               "signed requests, access.txt).")
FIREWALL_RULE = "MailRouter Executor (HTTPS)"
ROOT = Path(__file__).resolve().parents[1]           # program folder (contains service_host.py)

log = logging.getLogger(__name__)
# data folder of the hosted service; set by host() – pywin32 creates the service class itself, so it cannot be
# passed as a constructor argument
_DATA: Path | None = None


def _require_windows() -> None:
    """Exits with a message on other systems (pywin32 is only installed on Windows)."""
    if os.name != "nt":
        raise SystemExit("The service is only available on Windows – use 'run' elsewhere.")


def _exe_and_args(data: Path) -> tuple[str, str]:
    """Program and command line the service is registered with (paths quoted for spaces)."""
    if getattr(sys, "frozen", False):                      # PyInstaller build
        return sys.executable, f'--data "{data}" service-host'
    base = getattr(sys, "_base_executable", sys.executable)     # the real python.exe behind the venv launcher
    return base, f'"{ROOT / "service_host.py"}" --data "{data}" service-host'


def _service_class():
    """Builds the pywin32 service class. Inside a function so that importing this module does not need pywin32."""
    import servicemanager
    import win32event
    import win32service
    import win32serviceutil

    class ExecutorService(win32serviceutil.ServiceFramework):
        _svc_name_ = SERVICE_NAME
        _svc_display_name_ = DISPLAY_NAME
        _svc_description_ = DESCRIPTION

        def __init__(self, args):
            super().__init__(args)
            self.stop_event = threading.Event()                 # what run_until waits on
            self.h_stop = win32event.CreateEvent(None, 0, 0, None)

        def SvcStop(self):
            """Called by the service control manager (in another thread) on stop / shutdown."""
            self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
            self.stop_event.set()
            win32event.SetEvent(self.h_stop)

        def SvcDoRun(self):
            """Runs the server until SvcStop; start, stop and fatal errors go to the Windows event log too."""
            from .__main__ import run_until
            servicemanager.LogMsg(servicemanager.EVENTLOG_INFORMATION_TYPE, servicemanager.PYS_SERVICE_STARTED,
                                  (self._svc_name_, f" – data folder {_DATA}"))
            try:
                run_until(_DATA, self.stop_event, console=False)
            except Exception as exc:
                servicemanager.LogErrorMsg(f"{DISPLAY_NAME} stopped with an error: {exc!r} "
                                           f"(see executor.log in {_DATA})")
                logging.getLogger("executor").exception("Service failed")
                raise
            servicemanager.LogMsg(servicemanager.EVENTLOG_INFORMATION_TYPE, servicemanager.PYS_SERVICE_STOPPED,
                                  (self._svc_name_, ""))

    return ExecutorService


def host(data: Path) -> int:
    """Entry point when started by the service control manager (`service-host` command).

    Blocks in StartServiceCtrlDispatcher until the service has stopped.
    """
    _require_windows()
    global _DATA
    _DATA = data
    import servicemanager
    cls = _service_class()
    servicemanager.Initialize()
    servicemanager.PrepareToHostSingle(cls)
    servicemanager.StartServiceCtrlDispatcher()
    return 0


def _firewall(add: bool, port: int) -> None:
    """Removes the inbound rule FIREWALL_RULE and, with `add`, creates it again for `port`/TCP.

    Delete first, so repeated installs never leave duplicate rules (netsh allows several with the same name).
    """
    subprocess.run(["netsh", "advfirewall", "firewall", "delete", "rule", f"name={FIREWALL_RULE}"],
                   capture_output=True)
    if add:
        r = subprocess.run(["netsh", "advfirewall", "firewall", "add", "rule", f"name={FIREWALL_RULE}",
                            "dir=in", "action=allow", "protocol=TCP", f"localport={port}", "profile=any"],
                           capture_output=True, text=True)
        print(f"firewall: port {port}/TCP opened" if r.returncode == 0 else f"firewall: {r.stdout.strip()}")


def _firewall_rule_exists() -> bool:
    """True if the rule created by 'service install --firewall' exists."""
    r = subprocess.run(["netsh", "advfirewall", "firewall", "show", "rule", f"name={FIREWALL_RULE}"],
                       capture_output=True)
    return r.returncode == 0


def update_firewall_port(port: int, data: Path | None = None) -> None:
    """After a port change: move the firewall rule created by 'service install --firewall' (if there is one).

    `data` is unused on Windows (the rule is found by its name); it exists for the same signature as
    service_linux.update_firewall_port.
    """
    if not _firewall_rule_exists():
        return
    r = subprocess.run(["netsh", "advfirewall", "firewall", "set", "rule", f"name={FIREWALL_RULE}", "new",
                        f"localport={port}"], capture_output=True, text=True)
    if r.returncode == 0:
        print(f"firewall: rule '{FIREWALL_RULE}' now opens port {port}/TCP")
    else:
        print(f"firewall: rule not changed ({r.stdout.strip() or r.stderr.strip()}) – run as administrator")


# names of LocalSystem as the service manager reports / accepts them (lower case)
_LOCAL_SYSTEM = {"localsystem", ".\\localsystem", "nt authority\\system"}


def is_local_system(account: str | None) -> bool:
    """True for an empty account (= LocalSystem when installing) and the names of LocalSystem."""
    return not account or account.strip().lower() in _LOCAL_SYSTEM


def installed_account() -> str | None:
    """The account the installed service runs under ("LocalSystem", "NT SERVICE\\…", ".\\user" …),
    None if the service is not installed or cannot be queried (pywin32 missing, no rights)."""
    try:
        import win32service
        hscm = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_CONNECT)
        try:
            hs = win32service.OpenService(hscm, SERVICE_NAME, win32service.SERVICE_QUERY_CONFIG)
            try:
                return win32service.QueryServiceConfig(hs)[7] or None
            finally:
                win32service.CloseServiceHandle(hs)
        finally:
            win32service.CloseServiceHandle(hscm)
    except Exception:                   # not installed, pywin32 missing, access denied
        return None


def state() -> str | None:
    """"running", "stopped", … or None if the service is not installed."""
    try:
        import pywintypes
        import win32serviceutil
        code = win32serviceutil.QueryServiceStatus(SERVICE_NAME)[1]
    except ImportError:                 # pywin32 not installed
        return None
    except pywintypes.error:            # service does not exist
        return None
    return {1: "stopped", 2: "starting", 3: "stopping", 4: "running"}.get(code, f"state {code}")


def manage(action: str, data: Path, user: str | None, password: str | None, firewall: bool) -> int:
    """`service <action>`: install, remove, start, stop, restart or status. Returns the exit code.

    install: checks the configuration, registers the service (automatic, delayed start, under `user` /
    `password` or LocalSystem) – or, if it is already installed (update), changes its registration in place:
    then without `user` the account and its password stay as they are. Sets restart-on-failure, restricts the data folder's ACL to Administrators, SYSTEM
    and the service account, and opens the firewall with `firewall`. remove: stops and deletes the service and the
    firewall rule; the data folder stays. Most actions need an elevated console (access denied -> hint).
    """
    _require_windows()
    import pywintypes
    import win32service
    import win32serviceutil

    from . import config as config_mod
    from .__main__ import restrict_acl

    try:
        if action == "install":
            cfg = config_mod.load(data)                     # refuse to install a broken configuration
            if not cfg.cert.exists():
                raise SystemExit("TLS certificate missing – run 'init' first")
            exe, args = _exe_and_args(data)
            # delayed start: the network (and DNS for access.txt names) is usually up by then
            if state() is None:
                win32serviceutil.InstallService(
                    None, SERVICE_NAME, DISPLAY_NAME, startType=win32service.SERVICE_AUTO_START,
                    exeName=exe, exeArgs=args, userName=None if is_local_system(user) else user,
                    password=password, description=DESCRIPTION, delayedstart=True)
            else:
                # update: new Python path / command line. userName None = keep the account and its password
                # (so an update cannot silently switch the service back to LocalSystem); for LocalSystem the
                # service manager wants an empty password.
                if user and is_local_system(user):
                    user, password = "LocalSystem", ""
                win32serviceutil.ChangeServiceConfig(
                    None, SERVICE_NAME, startType=win32service.SERVICE_AUTO_START, userName=user or None,
                    password=password, exeName=exe, exeArgs=args, displayName=DISPLAY_NAME,
                    description=DESCRIPTION, delayedstart=True)
                print(f"service '{SERVICE_NAME}' already installed – registration updated")
            user = installed_account() or user
            # restart automatically after a crash: 10 s, 60 s, then every 5 min (failure counter reset after 1 day);
            # not available through pywin32, hence sc.exe
            subprocess.run(["sc.exe", "failure", SERVICE_NAME, "reset=", "86400",
                            "actions=", "restart/10000/restart/60000/restart/300000"], capture_output=True)
            restrict_acl(data, user)
            if firewall:
                _firewall(True, cfg.port)
            print(f"service '{SERVICE_NAME}' installed ({exe} {args})")
            print(f"start it with:  python -m executor service start")
        elif action == "remove":
            try:
                win32serviceutil.StopService(SERVICE_NAME)
                time.sleep(2)                                   # give the process time to end
            except pywintypes.error:                            # not running
                pass
            win32serviceutil.RemoveService(SERVICE_NAME)
            _firewall(False, 0)
            print(f"service '{SERVICE_NAME}' removed (data folder {data} kept)")
        elif action == "start":
            win32serviceutil.StartService(SERVICE_NAME)
            win32serviceutil.WaitForServiceStatus(SERVICE_NAME, win32service.SERVICE_RUNNING, 30)
            print("running")
        elif action == "stop":
            win32serviceutil.StopService(SERVICE_NAME)
            print("stopped")
        elif action == "restart":
            win32serviceutil.RestartService(SERVICE_NAME)
            print("restarted")
        elif action == "status":
            state = win32serviceutil.QueryServiceStatus(SERVICE_NAME)[1]
            names = {1: "stopped", 2: "starting", 3: "stopping", 4: "running"}
            print(names.get(state, f"state {state}"))
    except pywintypes.error as exc:
        hint = " – run the console as administrator" if exc.winerror == 5 else ""   # 5 = ERROR_ACCESS_DENIED
        print(f"{action} failed: {exc.strerror} ({exc.winerror}){hint}", file=sys.stderr)
        return 1
    return 0
