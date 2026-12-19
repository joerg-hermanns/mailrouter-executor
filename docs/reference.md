# Reference

Command line, protocol and tests. Installation and operation are in the [README](../README.md), commands and scripts
in [commands-and-scripts.md](commands-and-scripts.md).

## Command line

`executor <command>` stands for the Python of the installation, run as administrator / root in the program folder:

| Windows (PowerShell as administrator) | Linux |
|---|---|
| `cd "C:\Program Files\MailRouterExecutor"` | `cd /opt/mailrouter-executor` |
| `.\.venv\Scripts\python.exe -m executor <command>` | `sudo .venv/bin/python -m executor <command>` |

```
executor [--data FOLDER] init [--name HOST …] [--port N] [--force]
executor add-client NAME [--commands a,b]
executor check
executor fingerprint
executor set-port N
executor monitoring [--new-token | --off]
executor run
executor test --url https://host[:port] --client NAME --secret S [--fingerprint FP] [--command NAME] [--param k=v …] [--timeout 60]
executor service install|remove|start|stop|restart|status [--user ACCOUNT] [--password P] [--firewall]
```

| Command | What it does |
|---|---|
| `init` | creates the data folder: `config.yaml`, `access.txt`, TLS certificate, example script, templates; restricts the folder's permissions. Existing files are **kept** (so it can run again after an update); only the templates are always refreshed. `--name` adds DNS names / IPs to a new certificate (the host name and `localhost` are always in it). `--force` **replaces `config.yaml` and the certificate** – all clients and commands are lost. |
| `add-client NAME` | creates a client with a new random secret in `config.yaml` and prints the block for MailRouter (url, client id, secret, fingerprint). `--commands` restricts it (default `*` = all). Name: letters, digits, `.` `_` `-`. Restart the service afterwards. |
| `check` | validates `config.yaml` (exit code 2 on errors) and lists port, log, commands (points out programs without a full path), clients, fingerprint, access list and monitoring |
| `fingerprint` | the SHA-256 fingerprint of the certificate (as MailRouter expects it) |
| `set-port N` | changes `port:` in `config.yaml` (comments are kept) and moves the firewall rule – on Linux only if it was opened with `--firewall` / by `install.sh`. Restart afterwards. |
| `monitoring` | shows whether monitoring is on, the URL and what the sensor would show now (from the job folders; live counters such as refused requests only in the running service's `/api/health`). `--new-token` switches it on / replaces the token, `--off` switches it off. Restart afterwards. |
| `run` | runs the server in the foreground (Ctrl+C stops) – for tests; stop the service first, it uses the same port |
| `test` | calls an executor like MailRouter does: without `--command` a ping (shows the version and the commands this client may run), with `--command` a real job with test mail data (subject, sender, rule `test`; no `.eml`); `--param` sets rule parameters. Works from any machine with this project, Windows or Linux. |
| `service …` | Windows: the service **MailRouterExecutor** (delayed automatic start; restart after a crash after 10 s / 60 s / 5 min; `--user` / `--password` for another account, `--firewall` opens the port). On an existing service `install` updates its registration in place – without `--user` the account and its password stay. Linux: the systemd unit **mailrouter-executor** (`Restart=on-failure` after 10 s, `UMask=0077`, `CAP_NET_BIND_SERVICE`; `--user` default `mailrouter-executor`, `--firewall` for ufw / firewalld). `remove` also removes the firewall rule. |

`--data FOLDER` (before the command) or the environment variable `MRX_DATA` selects another data folder.
Exit codes: 0 OK, 1 failed, 2 configuration error.

On Linux every command that writes to the data folder (`init`, `add-client`, `set-port`, `check`, `monitoring`)
hands the folder back to the service user once the unit is installed – so files you added as root (scripts) become
readable for the service after `sudo … check`.

## Configuration details

`check` and the service refuse a `config.yaml` with invalid values:

| Key | Allowed | Default |
|---|---|---|
| `port` | 1 – 65535 | 443 |
| command `timeout` | 1 – 86400 seconds | 300 |
| `logging.max_size_mb` · `logging.keep` | 0 – 10000 (0 = never rotate) · 1 – 1000 | 5 · 5 |
| `monitoring.warn_free_disk_mb` · `warn_cert_days` | 0 – 10000000 · 0 – 3650 | 1024 · 30 |
| client / command / parameter names | letters, digits, `.` `_` `-`, max. 64 characters | |

`max_body_mb` (50), `max_clock_skew_seconds` (300), `max_parallel_jobs` (4, at least 1) and `keep_jobs_days`
(14, 0 = keep all) are taken as they are.

`${NAME}` in any value is replaced by the environment variable `NAME` of the service (an unset variable is an error).
An empty `tls:` or `work_dir:` means the default (`tls/executor.crt` + `.key`, `jobs`); an empty `logging.file:`
switches the log file off (console / journal only). Relative paths are relative to the data folder. The file may be
saved with a BOM (Notepad).

**Job cleanup:** at the start of a job, at most once an hour, whole date folders under `jobs/` older than
`keep_jobs_days` are deleted.

## Protocol

MailRouter (or `executor test`) talks HTTPS (TLS 1.2+) with a pinned certificate.

**Requests:** `POST /v1/ping` (connection test) and `POST /v1/execute`, JSON body

```json
{"command": "name", "params": {"k": "v"}, "mail": {"subject": "…", "sender": "…", …}, "eml": "<base64>"}
```

(`inline` instead of `command` for clients with `allow_inline: true`). Headers:

```
X-MRX-Client:    client id
X-MRX-Timestamp: Unix seconds (± max_clock_skew_seconds)
X-MRX-Nonce:     random, accepted once
X-MRX-Signature: v1=<hex HMAC-SHA256(secret, "MRX1\n{client}\n{ts}\n{nonce}\nPOST\n{path}\n{sha256_hex(body)}")>
```

**Answer:** signed as `X-MRX-Signature: v1=<hex HMAC-SHA256(secret, "MRX1-RESPONSE\n{nonce}\n{status}\n{sha256_hex(body)}")>`
– bound to the request by the nonce. Answers before the signature check (401, 404 path, 411, 413) are unsigned:
the client is not known yet.

| Status | Meaning |
|---|---|
| 200 | `/v1/ping`: `{"status": "ok", "version", "client", "commands"}` · `/v1/execute`: the job result (below) |
| 202 | `wait: false` – the job was started in the background (`status: "started"`) |
| 400 | invalid JSON, `command` missing, invalid parameter name, `eml` not base64 … |
| 401 | missing / wrong signature, unknown client, timestamp outside the allowed skew, nonce used twice |
| 403 | command not allowed for this client, `inline` not allowed |
| 404 | unknown command or path |
| 411 / 413 | no `Content-Length` / request larger than `max_body_mb` (the whole JSON: base64 makes the mail ⅓ larger, so 50 MB ≈ 37 MB mail) |
| 500 | internal error (details in `executor.log`) |

**Job result** (also `result.json` in the job folder): `job_id`, `status` (`finished` / `timeout` / `failed` =
could not be started / `started`), `exit_code`, `seconds`, `stdout` and `stderr` (the last 4000 bytes each).
Empty fields are left out.

Details: `executor/security.py` (signatures), `executor/server.py` (routing), `executor/client.py` (client side).

**Brute-force block:** 10 failed authentications (wrong signature or monitoring token) from one address within
10 minutes block it for 15 minutes. The block is kept in memory – a restart of the service lifts it.

## Monitoring endpoints

| Request | Answer |
|---|---|
| `GET /api/prtg?token=…` | PRTG JSON (`{"prtg": {"result": [channels…], "text": "0"}}`); `&format=xml` for XML |
| `GET /api/health?token=…` | `{"status": "ok"\|"warning"\|"error", "problems": […], "warnings": […], <all figures>}`, HTTP 503 on `error` |

The token may also be sent as header `X-Executor-Token`. Monitoring off → 403; wrong token → 403 and counted as a
failed authentication. Answers are cached for 25 s (the size of the job folder for 10 minutes). Figures: `-1` for
*Last job age* = no job in 24 h, for *Certificate days left* = certificate expired or missing, for *Free disk space* = unknown.
Details: `executor/monitoring.py`.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pip install pytest
.\.venv\Scripts\python.exe -m pytest -q
```

```bash
.venv/bin/python -m pip install pytest && .venv/bin/python -m pytest -q
```

The tests start a real HTTPS server. On Linux the PowerShell tests are skipped and the bash tests run with
`/bin/bash`; on Windows the bash tests use Git Bash if installed. If `mailrouter-office365` is next to this folder,
the tests also check that MailRouter's client code talks to the executor correctly.

## Source overview

| File | Content |
|---|---|
| `executor/server.py` | HTTPS server: access list, signature check, routing, monitoring endpoints |
| `executor/access.py` | `access.txt` (shared with MailRouter) |
| `executor/security.py` | signatures, secrets, certificate and fingerprint, brute-force block |
| `executor/config.py` | loading and validating `config.yaml` |
| `executor/runner.py` | one job: job folder, placeholders, start without a shell, timeout, process-tree kill |
| `executor/monitoring.py` | figures and health for PRTG / `/api/health` |
| `executor/client.py` | client side of the protocol (`executor test`) |
| `executor/mailtool.py` | mail reader for scripts (bash template) |
| `executor/__main__.py` | command line |
| `executor/service.py` · `service_host.py` | Windows service |
| `executor/service_linux.py` | systemd unit |
| `executor/templates/` | `mail-template.ps1`, `mail-template.sh` |
| `install.ps1` · `install.sh` | installers |
