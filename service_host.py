"""Started by the Windows service control manager with the base Python interpreter.

Adds the project folder and the packages of .venv to the import path (the venv launcher python.exe cannot host a
service), then hands over to `python -m executor`.

The command line is registered by executor/service.py (`service install`):
    <base python.exe> <program>\\service_host.py --data <folder> service-host
Windows only; on Linux systemd starts `python -m executor run` from .venv directly (see service_linux.py).
"""
import site
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
venv_site = ROOT / ".venv" / "Lib" / "site-packages"
if venv_site.is_dir():
    site.addsitedir(str(venv_site))          # also runs pywin32.pth (DLL path of pywin32)
sys.path.insert(0, str(ROOT))                # the program folder first: this checkout's `executor` package wins

from executor.__main__ import main  # noqa: E402

sys.exit(main())
