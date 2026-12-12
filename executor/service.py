"""Windows service (pywin32). Works on Windows Server and Windows 10/11.

The service runs   <python.exe> <project>\\service_host.py --data <folder> service-host
(or, for a PyInstaller build,  mailrouter-executor.exe --data <folder> service-host). The base interpreter is
used instead of the venv launcher because the service control manager must talk to the process it started.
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
ROOT = Path(__file__).resolve().parents[1]

log = logging.getLogger(__name__)
_DATA: Path | None = None


def _require_windows() -> None:
    if os.name != "nt":
        raise SystemExit("The service is only available on Windows – use 'run' elsewhere.")


def _exe_and_args(data: Path) -> tuple[str, str]:
    if getattr(sys, "frozen", False):                      # PyInstaller build
        return sys.executable, f'--data "{data}" service-host'
    base = getattr(sys, "_base_executable", sys.executable)
    return base, f'"{ROOT / "service_host.py"}" --data "{data}" service-host'


def _service_class():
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
            self.stop_event = threading.Event()
            self.h_stop = win32event.CreateEvent(None, 0, 0, None)

        def SvcStop(self):
            self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
            self.stop_event.set()
            win32event.SetEvent(self.h_stop)

        def SvcDoRun(self):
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
    """Entry point when started by the service control manager."""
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
    subprocess.run(["netsh", "advfirewall", "firewall", "delete", "rule", f"name={FIREWALL_RULE}"],
                   capture_output=True)
    if add:
        r = subprocess.run(["netsh", "advfirewall", "firewall", "add", "rule", f"name={FIREWALL_RULE}",
                            "dir=in", "action=allow", "protocol=TCP", f"localport={port}", "profile=any"],
                           capture_output=True, text=True)
        print(f"firewall: port {port}/TCP opened" if r.returncode == 0 else f"firewall: {r.stdout.strip()}")


def _firewall_rule_exists() -> bool:
    r = subprocess.run(["netsh", "advfirewall", "firewall", "show", "rule", f"name={FIREWALL_RULE}"],
                       capture_output=True)
    return r.returncode == 0


def update_firewall_port(port: int, data: Path | None = None) -> None:
    """After a port change: move the firewall rule created by 'service install --firewall' (if there is one)."""
    if not _firewall_rule_exists():
        return
    r = subprocess.run(["netsh", "advfirewall", "firewall", "set", "rule", f"name={FIREWALL_RULE}", "new",
                        f"localport={port}"], capture_output=True, text=True)
    if r.returncode == 0:
        print(f"firewall: rule '{FIREWALL_RULE}' now opens port {port}/TCP")
    else:
        print(f"firewall: rule not changed ({r.stdout.strip() or r.stderr.strip()}) – run as administrator")


def state() -> str | None:
    """"running", "stopped", … or None if the service is not installed."""
    try:
        import pywintypes
        import win32serviceutil
        code = win32serviceutil.QueryServiceStatus(SERVICE_NAME)[1]
    except ImportError:
        return None
    except pywintypes.error:
        return None
    return {1: "stopped", 2: "starting", 3: "stopping", 4: "running"}.get(code, f"state {code}")


def manage(action: str, data: Path, user: str | None, password: str | None, firewall: bool) -> int:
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
            win32serviceutil.InstallService(
                None, SERVICE_NAME, DISPLAY_NAME, startType=win32service.SERVICE_AUTO_START,
                exeName=exe, exeArgs=args, userName=user, password=password, description=DESCRIPTION,
                delayedstart=True)
            # restart automatically after a crash: 10 s, 60 s, then every 5 min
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
                time.sleep(2)
            except pywintypes.error:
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
        hint = " – run the console as administrator" if exc.winerror == 5 else ""
        print(f"{action} failed: {exc.strerror} ({exc.winerror}){hint}", file=sys.stderr)
        return 1
    return 0
