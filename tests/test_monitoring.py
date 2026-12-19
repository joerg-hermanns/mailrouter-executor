"""Monitoring for PRTG: config / token, the endpoints with real jobs, limits, no token in the log."""
import json
import logging
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import requests
import urllib3

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_executor import OTHER, SECRET, server, write_config  # noqa: E402,F401  (server is a fixture)

from executor import config as cfgmod  # noqa: E402
from executor import monitoring as mon  # noqa: E402
from executor import security as sec  # noqa: E402
from executor.client import call  # noqa: E402

urllib3.disable_warnings()
pytestmark = pytest.mark.filterwarnings("ignore::urllib3.exceptions.InsecureRequestWarning")
TOKEN = "t" * 32


def get(srv, path, **kw):
    """GET like PRTG does it: no certificate check (self-signed)."""
    return requests.get(srv.url + path, verify=False, timeout=30, **kw)


def channels(data: dict) -> dict:
    return {c["channel"]: c["value"] for c in data["prtg"]["result"]}


# ------------------------------------------------------------------------------------------ configuration
def test_token_in_config_keeps_comments(tmp_path):
    from executor.__main__ import CONFIG_TEMPLATE
    (tmp_path / "config.yaml").write_text(CONFIG_TEMPLATE, encoding="utf-8")
    assert cfgmod.load(tmp_path).monitoring.token == ""
    cfgmod.set_monitoring_token(tmp_path, TOKEN)
    text = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    assert f'  token: "{TOKEN}"' in text and "# warning this many days" in text and "# Commands that" in text
    c = cfgmod.load(tmp_path)
    assert c.monitoring.token == TOKEN and c.monitoring.warn_cert_days == 30 and c.commands
    cfgmod.set_monitoring_token(tmp_path, "")
    assert cfgmod.load(tmp_path).monitoring.token == ""
    assert text.count("monitoring:") == (tmp_path / "config.yaml").read_text(encoding="utf-8").count("monitoring:")


def test_token_added_to_old_config(tmp_path):
    """A config.yaml from before 1.7.0 has no monitoring block: it is appended, nothing else changes."""
    old = "port: 443   # the port\nclients: {}\ncommands: {}\n"
    (tmp_path / "config.yaml").write_text(old, encoding="utf-8")
    cfgmod.set_monitoring_token(tmp_path, TOKEN)
    text = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    assert text.startswith(old) and "warn_free_disk_mb: 1024" in text
    assert cfgmod.load(tmp_path).monitoring.token == TOKEN
    # block written by hand without a token line, followed by another key
    (tmp_path / "config.yaml").write_text("monitoring:\n  warn_cert_days: 10\nport: 8443\n", encoding="utf-8")
    cfgmod.set_monitoring_token(tmp_path, TOKEN)
    c = cfgmod.load(tmp_path)
    assert c.monitoring.token == TOKEN and c.monitoring.warn_cert_days == 10 and c.port == 8443


def test_monitoring_config_validation(tmp_path):
    write_config(tmp_path, {})
    raw = json.loads((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    for bad, msg in (({"token": "short"}, "shorter than 16"), ({"warn_cert_days": "x"}, "must be numbers"),
                     ({"warn_free_disk_mb": -1}, "0 … 10000000"), ("on", "must be a mapping")):
        (tmp_path / "config.yaml").write_text(json.dumps({**raw, "monitoring": bad}), encoding="utf-8")
        with pytest.raises(cfgmod.ConfigError, match=msg):
            cfgmod.load(tmp_path)


# ----------------------------------------------------------------------------------------------- endpoints
def test_endpoints_with_jobs(server):
    assert get(server, "/api/prtg?token=x").status_code == 403                     # monitoring off
    assert "switched off" in get(server, "/api/prtg").json()["prtg"]["text"]
    server.cfg.monitoring.token = TOKEN

    r = get(server, "/api/prtg?token=" + TOKEN)
    assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store"
    ch = channels(r.json())
    assert ch["Health"] == mon.OK and ch["Jobs 24h"] == 0 and ch["Clients"] == 2 and ch["Commands"] == 5
    assert ch["Certificate days left"] >= 3640 and ch["Access list active"] == 1 and ch["Free disk space"] > 0
    assert r.json()["prtg"]["text"] == "0"

    # jobs: OK, exit code 3, timeout; requests: unknown command, not allowed command, wrong secret, wrong token
    assert call(server.url, "mr", SECRET, server.fp, "/v1/execute", {"command": "echo", "mail": {}})[1]["exit_code"] == 0
    call(server.url, "mr", SECRET, server.fp, "/v1/execute", {"command": "echo", "params": {"exit": "3"}, "mail": {}})
    call(server.url, "mr", SECRET, server.fp, "/v1/execute", {"command": "slow"})
    assert call(server.url, "mr", SECRET, server.fp, "/v1/execute", {"command": "nope"})[0] == 404
    assert call(server.url, "mr", SECRET, server.fp, "/v1/execute", {"command": "secret-cmd"})[0] == 403
    assert call(server.url, "mr", OTHER, server.fp, "/v1/ping", {})[0] == 401
    assert get(server, "/api/prtg?token=wrong").status_code == 403

    server.monitor._cached = None                                                  # skip the 25 s cache
    r = get(server, "/api/prtg", headers={"X-Executor-Token": TOKEN})              # token as header
    data = r.json()
    ch = channels(data)
    assert ch["Health"] == mon.WARNING
    assert (ch["Jobs 24h"], ch["Jobs OK 24h"], ch["Jobs failed 24h"], ch["Jobs timed out 24h"]) == (3, 1, 1, 1)
    assert ch["Commands refused 24h"] == 2 and ch["Requests with wrong signature 24h"] == 2
    assert ch["Longest job 24h"] >= 1.0 and 0 <= ch["Last job age"] < 60 and ch["Uptime"] >= 0
    assert data["prtg"]["text"] == "1"                                              # message: only the state
    text = server.monitor.collect().text                                           # the reasons: CLI / health
    assert text.startswith("Warning: 2 job(s) not OK in 24 h (1 failed, 1 timed out: 1× echo, 1× slow)")
    assert "2 request(s) with wrong signature or token" in text and "unknown / not allowed commands" in text
    health = next(c for c in data["prtg"]["result"] if c["channel"] == "Health")
    assert health["limitmaxwarning"] == 0 and health["limitmaxerror"] == 1               # PRTG colours by itself

    xml = ET.fromstring(get(server, f"/api/prtg?token={TOKEN}&format=xml").content)
    res = {r.findtext("Channel"): r.findtext("Value") for r in xml.findall("result")}
    assert res["Jobs 24h"] == "3" and xml.findtext("text") == "1"
    assert xml.find("result").findtext("LimitMaxWarning") == "0"

    r = get(server, "/api/health?token=" + TOKEN)
    assert r.status_code == 200 and r.json()["status"] == "warning" and r.json()["jobs_failed"] == 1
    assert r.json()["failing_commands"] == {"echo": 1, "slow": 1}


def test_jobs_survive_a_restart_and_old_jobs_drop_out(server):
    """The 24-hour figures come from the job folders: a new Monitor (= restarted service) sees them too."""
    call(server.url, "mr", SECRET, server.fp, "/v1/execute", {"command": "echo", "mail": {}})
    m = mon.Monitor(server.cfg).collect(use_cache=False)
    assert m.jobs_24h == 1 and m.uptime == 0 and m.health == mon.OK
    old = time.time() - 25 * 3600
    for res in server.cfg.work_dir.rglob("result.json"):
        import os
        os.utime(res, (old, old))
    assert mon.Monitor(server.cfg).collect(use_cache=False).jobs_24h == 0


def test_errors_certificate_and_disk(server, tmp_path):
    server.cfg.monitoring.token = TOKEN
    server.cfg.monitoring.warn_free_disk_mb = 10 ** 7                             # 10 TB: always too little
    sec.generate_certificate(tmp_path / "short.crt", tmp_path / "short.key", days=10)
    server.cfg.cert = tmp_path / "short.crt"
    m = server.monitor.collect(use_cache=False)
    assert m.health == mon.WARNING and 9 <= m.cert_days_left <= 10
    assert any("TLS certificate expires in" in w for w in m.warnings)
    assert any("MB free on the data folder's disk" in w for w in m.warnings)
    ch = {c["channel"]: c for c in mon.prtg_json(m, server.cfg.monitoring)["prtg"]["result"]}
    assert ch["Certificate days left"]["limitminwarning"] == 30 and ch["Free disk space"]["limitminwarning"] == 10 ** 7

    assert ch["Certificate days left"]["limitminerror"] == 0                       # fires below 0, i.e. at -1

    server.monitor._cached = None
    orig = mon._cert_days_left
    mon._cert_days_left = lambda cert, now: -3                                      # expired 3 days ago
    try:
        m = server.monitor.collect(use_cache=False)
    finally:
        mon._cert_days_left = orig
    assert m.cert_days_left == -1 and m.health == mon.ERROR and "TLS certificate expired" in m.text

    server.cfg.cert = tmp_path / "missing.crt"
    m = server.monitor.collect(use_cache=False)
    assert m.health == mon.ERROR and "TLS certificate missing" in m.text
    r = get(server, "/api/health?token=" + TOKEN)
    assert r.status_code in (200, 503)                                               # cache may still be warm
    server.monitor._cached = None
    assert get(server, "/api/health?token=" + TOKEN).status_code == 503


def test_logged_errors_are_counted_and_token_never_logged(server, caplog):
    server.cfg.monitoring.token = TOKEN
    counter = mon.LogCounter(server.events)
    logging.getLogger().addHandler(counter)
    try:
        with caplog.at_level(logging.DEBUG):
            logging.getLogger("executor.test").error("something broke")
            get(server, "/api/prtg?token=" + TOKEN)
            get(server, "/api/prtg?token=" + TOKEN[:-1] + "x")
        assert server.events.count("errors_logged") == 1 and server.events.count("warnings_logged") >= 1
        own = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("executor"))
        assert "token=***" in own and TOKEN not in own and TOKEN[:-1] not in own
    finally:
        logging.getLogger().removeHandler(counter)


def test_wrong_tokens_block_the_address(server):
    from executor.server import FAIL_LIMIT
    server.cfg.monitoring.token = TOKEN
    for _ in range(FAIL_LIMIT):
        assert get(server, "/api/prtg?token=guess").status_code == 403
    with pytest.raises(requests.exceptions.ConnectionError):                       # blocked, even with the token
        get(server, "/api/prtg?token=" + TOKEN)
    assert server.failures.blocked_count() == 1


def test_events_window():
    clock = [1000.0]
    ev = mon.Events(clock=lambda: clock[0])
    ev.add("auth_failed")
    clock[0] += 3600
    ev.add("auth_failed")
    assert ev.count("auth_failed") == 2
    clock[0] += 23 * 3600 + 1
    assert ev.count("auth_failed") == 1
