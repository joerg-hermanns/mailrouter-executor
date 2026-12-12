"""Executor: signature, replay, configuration rules, HTTPS server end to end, access list, MailRouter interop."""
import base64
import importlib.util
import json
import os
import socket
import sys
import time
import types
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from executor import config as cfgmod  # noqa: E402
from executor import security as sec  # noqa: E402
from executor.client import call  # noqa: E402
from executor.server import ExecutorServer, FAIL_LIMIT  # noqa: E402

SECRET = "s" * 43
OTHER = "o" * 43


# ------------------------------------------------------------------ signature
def test_valid_signature_and_replay():
    v = sec.Verifier({"mr": SECRET})
    body = b'{"a":1}'
    h = sec.sign_request(SECRET, "mr", "POST", "/v1/execute", body)
    assert v.verify(h, "POST", "/v1/execute", body) == ("mr", h[sec.H_NONCE])
    with pytest.raises(sec.AuthError, match="replay"):
        v.verify(h, "POST", "/v1/execute", body)


@pytest.mark.parametrize("change", ["body", "path", "secret", "client", "old", "future", "nonce", "missing"])
def test_invalid_signatures(change):
    v = sec.Verifier({"mr": SECRET, "other": OTHER}, max_skew=300)
    body, path, secret, client, ts = b"{}", "/v1/execute", SECRET, "mr", None
    if change == "secret":
        secret = OTHER
    if change == "old":
        ts = time.time() - 301
    if change == "future":
        ts = time.time() + 301
    h = sec.sign_request(secret, client, "POST", path, body, ts=ts)
    if change == "body":
        body = b'{"x":1}'
    if change == "path":
        path = "/v1/ping"
    if change == "client":
        h[sec.H_CLIENT] = "other"
    if change == "nonce":
        h[sec.H_NONCE] = "short"
    if change == "missing":
        del h[sec.H_SIG]
    with pytest.raises(sec.AuthError):
        v.verify(h, "POST", path, body)


def test_unknown_client_and_invalid_id():
    v = sec.Verifier({"mr": SECRET})
    for cid in ("nobody", "../x", "a b"):
        h = sec.sign_request(SECRET, cid, "POST", "/v1/ping", b"")
        with pytest.raises(sec.AuthError):
            v.verify(h, "POST", "/v1/ping", b"")


# ---------------------------------------------------------------- config
def test_batch_files_may_not_get_mail_text():
    with pytest.raises(cfgmod.ConfigError, match="batch"):
        cfgmod.parse_command("x", {"run": ["C:\\x\\run.cmd", "{subject}"]})
    with pytest.raises(cfgmod.ConfigError, match="batch"):
        cfgmod.parse_command("x", {"run": ["cmd.exe", "/c", "echo", "{param:a}"]})
    assert cfgmod.parse_command("x", {"run": ["C:\\x\\run.bat", "{eml}", "{json}"]}).is_batch


def test_command_rules():
    with pytest.raises(cfgmod.ConfigError, match="list"):
        cfgmod.parse_command("x", {"run": "notepad.exe {eml}"})               # no shell strings
    with pytest.raises(cfgmod.ConfigError, match="unknown placeholder"):
        cfgmod.parse_command("x", {"run": ["a.exe", "{password}"]})
    with pytest.raises(cfgmod.ConfigError, match="program itself"):
        cfgmod.parse_command("x", {"run": ["{param:exe}"]})
    ps = cfgmod.parse_command("x", {"powershell": "scripts/a.ps1", "args": ["-S", "{subject}"]}, base=Path("C:/d"))
    assert ps.argv[ps.ps_args_at - 1] == str(Path("C:/d/scripts/a.ps1")) and ps.argv[ps.ps_args_at:] == ["-S", "{subject}"]
    assert ps.argv[0] == ("powershell.exe" if os.name == "nt" else "pwsh")


def write_config(tmp_path, commands: dict, clients: dict | None = None, access="127.0.0.1\n::1\n"):
    sec.generate_certificate(tmp_path / "tls" / "executor.crt", tmp_path / "tls" / "executor.key", ["localhost"])
    clients = clients if clients is not None else {"mr": {"secret": SECRET, "commands": ["*"]}}
    raw = {"listen": "127.0.0.1", "port": 0, "logging": {"file": None}, "clients": clients, "commands": commands}
    (tmp_path / "config.yaml").write_text(json.dumps(raw), encoding="utf-8")          # JSON is valid YAML
    (tmp_path / "access.txt").write_text(access, encoding="utf-8")
    return cfgmod.load(tmp_path)


def test_config_validation(tmp_path):
    with pytest.raises(cfgmod.ConfigError, match="shorter than 32"):
        write_config(tmp_path, {}, {"mr": {"secret": "short"}})
    with pytest.raises(cfgmod.ConfigError, match="unknown command"):
        write_config(tmp_path, {}, {"mr": {"secret": SECRET, "commands": ["nope"]}})


def test_add_client_keeps_comments(tmp_path):
    from executor.__main__ import CONFIG_TEMPLATE
    (tmp_path / "config.yaml").write_text(CONFIG_TEMPLATE, encoding="utf-8")
    cfgmod.append_client(tmp_path, "mr-prod", SECRET, ["save-mail"])
    cfgmod.append_client(tmp_path, "mr-test", OTHER, ["*"])
    c = cfgmod.load(tmp_path)
    assert set(c.clients) == {"mr-prod", "mr-test"} and c.clients["mr-prod"].commands == ["save-mail"]
    assert "# Commands that MailRouter may start" in (tmp_path / "config.yaml").read_text(encoding="utf-8")
    with pytest.raises(cfgmod.ConfigError, match="already exists"):
        cfgmod.append_client(tmp_path, "mr-prod", SECRET, ["*"])


# ---------------------------------------------------------------- server
SCRIPT = """
import json, os, sys
data = json.load(open(os.environ["MRX_JSON"], encoding="utf-8"))
eml = open(sys.argv[1], "rb").read() if sys.argv[1] else b""
print(json.dumps({"args": sys.argv[2:], "subject_env": os.environ.get("MRX_SUBJECT"),
                  "param_env": os.environ.get("MRX_PARAM_QUEUE"), "eml": eml.decode(),
                  "rule": data["mail"].get("rule")}))
sys.exit(int(os.environ.get("MRX_PARAM_EXIT") or 0))
"""

PS_SCRIPT = """param([string]$Subject, [string]$Queue, [string]$Empty, [string]$Last)
$out = @{subject = $Subject; queue = $Queue; empty = $Empty; last = $Last} | ConvertTo-Json -Compress
[IO.File]::WriteAllText((Join-Path (Get-Location) 'ps.json'), $out, [Text.UTF8Encoding]::new($false))
"""


@pytest.fixture
def server(tmp_path):
    script = tmp_path / "job.py"
    script.write_text(SCRIPT, encoding="utf-8")
    (tmp_path / "job.ps1").write_text(PS_SCRIPT, encoding="utf-8-sig")
    cfg = write_config(tmp_path, {
        "echo": {"run": [sys.executable, str(script), "{eml}", "{subject}", "{param:queue}"], "timeout": 30},
        "bg": {"run": [sys.executable, "-c", "pass"], "wait": False},
        "slow": {"run": [sys.executable, "-c", "import time; time.sleep(30)"], "timeout": 1},
        "secret-cmd": {"run": [sys.executable, "-c", "pass"]},
        "ps": {"powershell": str(tmp_path / "job.ps1"), "timeout": 60,
               "args": ["-Subject", "{subject}", "-Queue", "{param:queue}", "-Empty", "{param:none}", "-Last", "end"]},
    }, {"mr": {"secret": SECRET, "commands": ["echo", "bg", "slow"]},
        "inl": {"secret": OTHER, "commands": ["*"], "allow_inline": True}})
    srv = ExecutorServer(cfg)
    srv.access.background = False
    import threading
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    srv.url = f"https://127.0.0.1:{srv.server_address[1]}"
    srv.fp = sec.cert_fingerprint(cfg.cert)
    yield srv
    srv.shutdown()
    srv.server_close()


def test_ping_and_execute_with_mail(server):
    status, data = call(server.url, "mr", SECRET, server.fp, "/v1/ping", {})
    assert status == 200 and data["commands"] == ["bg", "echo", "slow"] and data["inline"] is False
    subject = 'Order 4711 & "quotes" | ; $(evil) %PATH%'
    payload = {"command": "echo", "params": {"queue": "support", "exit": "0"},
               "mail": {"subject": subject, "rule": "R1"},
               "eml": base64.b64encode(b"Subject: hi\r\n\r\nbody").decode()}
    status, data = call(server.url, "mr", SECRET, server.fp, "/v1/execute", payload)
    assert status == 200 and data["status"] == "finished" and data["exit_code"] == 0
    out = json.loads(data["stdout"])
    assert out["args"] == [subject, "support"]                     # passed verbatim, no shell
    assert out["subject_env"] == subject and out["param_env"] == "support"
    assert out["eml"].startswith("Subject: hi") and out["rule"] == "R1"
    job = server.cfg.work_dir / time.strftime("%Y-%m-%d") / data["job_id"]
    assert (job / "mail.eml").exists() and (job / "result.json").exists()


def test_exit_code_timeout_and_background(server):
    status, data = call(server.url, "mr", SECRET, server.fp, "/v1/execute",
                        {"command": "echo", "params": {"exit": "3"}, "mail": {}})
    assert status == 200 and data["exit_code"] == 3
    status, data = call(server.url, "mr", SECRET, server.fp, "/v1/execute", {"command": "slow"})
    assert status == 200 and data["status"] == "timeout"
    status, data = call(server.url, "mr", SECRET, server.fp, "/v1/execute", {"command": "bg"})
    assert status == 202 and data["status"] == "started"


def test_permissions(server):
    assert call(server.url, "mr", SECRET, server.fp, "/v1/execute", {"command": "secret-cmd"})[0] == 403
    assert call(server.url, "mr", SECRET, server.fp, "/v1/execute", {"command": "nope"})[0] == 404
    inline = {"inline": {"run": [sys.executable, "-c", "print('inline ok')"]}}
    assert call(server.url, "mr", SECRET, server.fp, "/v1/execute", inline)[0] == 403
    status, data = call(server.url, "inl", OTHER, server.fp, "/v1/execute", inline)
    assert status == 200 and "inline ok" in data["stdout"]
    bad = {"inline": {"run": ["cmd.exe", "/c", "echo", "{subject}"]}}
    assert call(server.url, "inl", OTHER, server.fp, "/v1/execute", bad)[0] == 400


def test_wrong_secret_wrong_fingerprint_and_blocking(server):
    with pytest.raises(requests.exceptions.SSLError):
        call(server.url, "mr", SECRET, "AB" * 32, "/v1/ping", {})
    for _ in range(FAIL_LIMIT):
        assert call(server.url, "mr", OTHER, server.fp, "/v1/ping", {})[0] == 401
    with pytest.raises(requests.exceptions.ConnectionError):        # now blocked, even with the right secret
        call(server.url, "mr", SECRET, server.fp, "/v1/ping", {})


def test_access_list_refuses_before_tls(server):
    (server.cfg.access_file).write_text("enabled: yes\n10.99.99.99\n", encoding="utf-8")
    server.access._reload(force=True)
    with pytest.raises(requests.exceptions.ConnectionError):
        call(server.url, "mr", SECRET, server.fp, "/v1/ping", {})
    (server.cfg.access_file).write_text("enabled: yes\n127.0.0.0/8\n", encoding="utf-8")
    server.access._reload(force=True)
    assert call(server.url, "mr", SECRET, server.fp, "/v1/ping", {})[0] == 200


def test_body_limit(server):
    server.cfg.max_body_bytes = 1000
    status, _ = call(server.url, "mr", SECRET, server.fp, "/v1/execute", {"command": "echo", "x": "y" * 2000})
    assert status == 413


# ------------------------------------------------------- MailRouter interop
MR = ROOT.parent / "mailrouter-office365" / "mailrouter" / "actions" / "executor.py"


@pytest.mark.skipif(not MR.exists(), reason="mailrouter-office365 not next to this project")
def test_mailrouter_action_talks_to_executor(server):
    """The copy of the protocol in MailRouter must match the executor exactly."""
    import re
    src = re.sub(r"^from \.\.(\w+) import (.+)$",                      # MailRouter internals: not needed here
                 lambda m: " = ".join(n.strip() for n in m.group(2).split(",")) + " = None",
                 MR.read_text(encoding="utf-8"), flags=re.M) \
        .replace("from . import ActionContext, ActionError, register",
                 "class ActionError(Exception): pass\nActionContext = None\nregister = lambda c: c")
    mod = types.ModuleType("mr_executor")
    exec(compile(src, str(MR), "exec"), mod.__dict__)
    target = types.SimpleNamespace(name="t", url=server.url, client_id="mr", secret=SECRET,
                                   fingerprint=server.fp.replace(":", "").lower(), timeout=30)
    status, data = mod.call(target, "/v1/execute", {"command": "echo", "mail": {"subject": "S"}})
    assert status == 200 and data["exit_code"] == 0
    target.fingerprint = "ab" * 32
    with pytest.raises(mod.ActionError, match="TLS"):
        mod.call(target, "/v1/ping", {})
    target.fingerprint, target.secret = server.fp.replace(":", "").lower(), OTHER
    with pytest.raises(mod.ActionError, match="not authorised"):
        mod.call(target, "/v1/ping", {})
    target.secret = SECRET                                         # address not in access.txt: clear hint
    server.cfg.access_file.write_text("enabled: yes\n10.99.99.99\n", encoding="utf-8")
    server.access._reload(force=True)
    with pytest.raises(mod.ActionError, match="access.txt"):
        mod.call(target, "/v1/execute", {"command": "echo", "eml": "x" * 500_000})


def test_set_port_keeps_comments(tmp_path):
    from executor.__main__ import CONFIG_TEMPLATE
    (tmp_path / "config.yaml").write_text(CONFIG_TEMPLATE, encoding="utf-8")
    assert cfgmod.load(tmp_path).port == 443
    cfgmod.set_port(tmp_path, 8443)
    text = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    assert cfgmod.load(tmp_path).port == 8443
    assert "port: 8443                   # HTTPS port" in text and "# Commands that MailRouter may start" in text
    for bad in (0, 70000):
        with pytest.raises(cfgmod.ConfigError):
            cfgmod.set_port(tmp_path, bad)
    assert cfgmod.load(tmp_path).port == 8443


def test_init_with_port(tmp_path, monkeypatch, capsys):
    from executor import __main__ as cli
    monkeypatch.setattr(cli, "restrict_acl", lambda *a, **k: None)
    assert cli.main(["--data", str(tmp_path), "init", "--port", "9443", "--name", "localhost"]) == 0
    assert cfgmod.load(tmp_path).port == 9443
    src = cli.TEMPLATE_FILE if os.name == "nt" else cli.TEMPLATE_FILE_SH
    template = tmp_path / "scripts" / src.name
    assert template.read_bytes() == src.read_bytes()
    assert (tmp_path / "scripts" / ("save-mail.ps1" if os.name == "nt" else "save-mail.sh")).exists()
    template.write_text("old", encoding="utf-8")                     # an update brings the current template
    assert cli.main(["--data", str(tmp_path), "init"]) == 0 and template.read_text(encoding="utf-8") != "old"
    assert cli.main(["--data", str(tmp_path), "add-client", "mr"]) == 0
    assert ":9443" in capsys.readouterr().out                       # MailRouter block has the port in the url


def test_quote_and_bind_powershell_args():
    from executor.runner import bind_powershell_args, quote_arg
    assert quote_arg("a b") == '"a b"' and quote_arg("") == '""' and quote_arg("x") == '"x"'
    assert quote_arg('say "hi"') == r'"say \"hi\""' and quote_arg("C:\\dir\\") == r'"C:\dir\\"'
    raw = ["-Subject", "{subject}", "-Switch", "-Empty", "{x}", "positional"]
    assert bind_powershell_args(raw, ["-Subject", "-Force", "-Switch", "-Empty", "", "-p"]) == \
        ["-Subject:-Force", "-Switch", "-Empty", "", "-p"]


@pytest.mark.skipif(sys.platform != "win32", reason="needs Windows PowerShell")
@pytest.mark.parametrize("subject", ['Order 4711', '-Force', '--', '-Queue:x', 'say "hi" now', 'C:\\dir\\',
                                     "it's $(whoami) %PATH% `n", "ümlaut €", "a,b;c", "00123"])
def test_powershell_gets_values_verbatim(server, subject):
    status, data = call(server.url, "inl", OTHER, server.fp, "/v1/execute",
                        {"command": "ps", "params": {"queue": "sup port"}, "mail": {"subject": subject}})
    assert status == 200 and data["exit_code"] == 0, data
    job = server.cfg.work_dir / time.strftime("%Y-%m-%d") / data["job_id"]
    got = json.loads((job / "ps.json").read_text(encoding="utf-8"))
    assert got == {"subject": subject, "queue": "sup port", "empty": "", "last": "end"}


def test_log_rotation_settings(tmp_path):
    import logging
    from logging.handlers import RotatingFileHandler
    from executor.__main__ import setup_logging
    cfg = write_config(tmp_path, {})
    assert (cfg.log_max_bytes, cfg.log_keep) == (5 * 1024 * 1024, 5)                 # defaults
    raw = json.loads((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    raw["logging"] = {"file": "logs/x.log", "max_size_mb": 0.001, "keep": 2}
    (tmp_path / "config.yaml").write_text(json.dumps(raw), encoding="utf-8")
    cfg = cfgmod.load(tmp_path)
    assert (cfg.log_max_bytes, cfg.log_keep) == (1048, 2)
    root = logging.getLogger()
    old = root.handlers[:]
    root.handlers.clear()
    try:
        setup_logging(cfg, console=False)
        for i in range(100):
            logging.getLogger("t").warning("line %03d %s", i, "x" * 50)
    finally:
        for h in root.handlers:
            h.close()
        root.handlers[:] = old
    files = sorted(p.name for p in (tmp_path / "logs").iterdir())
    assert files == ["x.log", "x.log.1", "x.log.2"]                                # older ones deleted
    assert all(p.stat().st_size <= 1048 for p in (tmp_path / "logs").iterdir())
    for bad in ({"keep": 0}, {"max_size_mb": -1}, {"keep": "many"}):
        raw["logging"] = {"file": None, **bad}
        (tmp_path / "config.yaml").write_text(json.dumps(raw), encoding="utf-8")
        with pytest.raises(cfgmod.ConfigError, match="logging"):
            cfgmod.load(tmp_path)


def test_bash_command_and_systemd_unit(tmp_path):
    from executor import service_linux
    b = cfgmod.parse_command("x", {"bash": "scripts/a.sh", "args": ["--s", "{subject}"]}, base=Path("/d"))
    assert b.argv[1] == str(Path("/d/scripts/a.sh")) and b.argv[2:] == ["--s", "{subject}"] and b.ps_args_at is None
    assert b.argv[0] in ("/bin/bash", "bash")
    with pytest.raises(cfgmod.ConfigError, match="'args' must be a list"):
        cfgmod.parse_command("x", {"bash": "a.sh", "args": "--s x"})
    from pathlib import PurePosixPath
    unit = service_linux.unit_text(PurePosixPath("/var/lib/my data"), "mrx", "/opt/mrx/.venv/bin/python")
    assert "User=mrx" in unit and "AmbientCapabilities=CAP_NET_BIND_SERVICE" in unit
    assert 'ExecStart=/opt/mrx/.venv/bin/python -m executor --data "/var/lib/my data" run' in unit
    assert 'WorkingDirectory="/var/lib/my data"' in unit
