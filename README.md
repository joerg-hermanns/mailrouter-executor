# MailRouter Executor

A small Windows service (Windows Server and Windows 10/11 workstations) that **runs configured commands when an
authorised [MailRouter](https://github.com/joerg-hermanns/mailrouter-office365) instance calls it**. MailRouter sends the mail along – the complete
mail as `.eml` (MIME, with attachments) plus its data as JSON – so a script or program on the machine can process it:
import it into a ticket or ERP system, save attachments to a file share, start a print job …

```
MailRouter (Docker)                                   Windows server / workstation
  rule ──► action "executor" ──HTTPS :443──────────►  MailRouter Executor (service)
           (signed request,      cert pinned           ├─ access.txt          (who may connect at all)
            mail as .eml)                              ├─ HMAC signature      (which MailRouter instance)
                                                       ├─ command allow list  (what it may start)
                                                       └─ runs the command:  jobs\<date>\<job>\mail.eml / mail.json
```

> Like MailRouter this is a hobby project – use at your own risk, no support; security vulnerabilities please report
> privately (see [SECURITY.md](SECURITY.md)). The executor starts programs on your machines:
> configure only commands you would also run by hand, and keep `config.yaml` private.

## Security

All of the following must pass for a command to run:

| Layer | What it does |
|---|---|
| **access.txt** | Same module and file format as in MailRouter: IP addresses, networks (CIDR) and DNS names (dynamic addresses are re-resolved). Checked *before* the TLS handshake – other addresses are disconnected immediately. Changes apply within seconds. `init` creates it with only `127.0.0.1` – add your MailRouter server(s). |
| **HTTPS with a pinned certificate** | TLS 1.2+. `init` creates a self-signed certificate (EC P-256, 10 years). MailRouter checks its SHA-256 **fingerprint** during the handshake, so neither the mail nor the request reaches anyone else – no CA needed. Port **443** by default. |
| **Signed requests (HMAC-SHA256)** | Every MailRouter instance is a *client* with its own id and a random 256-bit secret. The signature covers client id, timestamp, a one-time nonce, method, path and the SHA-256 of the body. |
| **Replay protection** | Timestamp must be within ±5 minutes (keep the clocks in sync – NTP), every nonce is accepted once. |
| **Signed answers** | The result is signed with the same secret and bound to the request – MailRouter knows it really comes from the executor. |
| **Brute-force block** | 10 failed authentications within 10 minutes block the address for 15 minutes. |
| **Command allow list** | MailRouter only sends a *command name*; the command line is defined here. Per client you can restrict the allowed commands. Sending its own command line (`inline`) is off unless you set `allow_inline: true` for that client. |
| **No shell** | Programs are started with an argument list, never through `cmd.exe`, so text from a mail (`{subject}` …) cannot inject commands. Batch files (`.bat`/`.cmd`) may only get the paths `{eml}`, `{json}`, `{job_dir}`, `{job_id}` – a config with mail text in a batch command is refused. |
| **Protected data folder** | `init` / `service install` restrict `C:\ProgramData\MailRouterExecutor` (secrets, TLS key) to Administrators, SYSTEM and the service account. |

Size limit (default 50 MB per request), timeout per command (the whole process tree is killed), at most
`max_parallel_jobs` commands at the same time.

## Installation

Requirements: Python 3.10+ installed **for all users** (python.org installer → “Install for all users”).

In a PowerShell **as administrator**, in this folder:

```powershell
.\install.ps1 -Names executor1.example.com
```

This creates `.venv`, installs the packages, creates `C:\ProgramData\MailRouterExecutor` (`config.yaml`,
`access.txt`, TLS certificate, example script), installs the service **MailRouterExecutor** (automatic start,
restart after a crash), opens TCP 443 in the Windows firewall and starts the service.
Options: `-DataDir`, `-User "NT SERVICE\MailRouterExecutor"` (virtual account instead of LocalSystem – give it the
rights your commands need), `-NoFirewall`, `-NoStart`.

> **Port 443 already in use** (IIS, another web server)? Set `port:` in `config.yaml` to e.g. 8443 and use
> `https://host:8443` in MailRouter.

### Authorise a MailRouter instance

```powershell
.\.venv\Scripts\python.exe -m executor add-client mailrouter-prod
.\.venv\Scripts\python.exe -m executor service restart
```

`--commands a,b` restricts the client to these commands. The command prints the block for MailRouter's
`config.yaml` – url, client id, secret and fingerprint:

```yaml
executors:
  fileserver:
    url: https://fileserver.example.com
    client_id: mailrouter-prod
    secret: ${EXECUTOR_FILESERVER_SECRET}      # value in MailRouter's .env
    fingerprint: "12:73:78:54:…:0E:78"
```

Then add the MailRouter server's address to `access.txt`. One executor can serve several MailRouter instances
(one client each), and one MailRouter can use several executors (one `executors:` entry each).

## Commands (`config.yaml`)

```yaml
commands:
  ticket-import:
    run: ["C:\\Tools\\Ticket\\import.exe", "--file", "{eml}", "--queue", "{param:queue}"]
    cwd: C:\Tools\Ticket
    timeout: 120          # seconds; then the process tree is killed
    wait: true            # MailRouter waits: exit code ≠ 0 → the rule fails, the mail goes to the error folder
  archive:
    powershell: scripts\archive.ps1          # relative to the data folder
    args: ["-Eml", "{eml}", "-Json", "{json}", "-Sender", "{sender}"]
    wait: false           # answer at once, run in the background
```

Placeholders in arguments: `{eml}` `{json}` `{job_dir}` `{job_id}` `{client}` `{command}` `{subject}` `{sender}`
`{sender_name}` `{rule}` `{mailbox}` `{received}` `{message_id}` `{link}` `{message}` `{param:NAME}`.
The same values are set as environment variables `MRX_EML`, `MRX_JSON`, `MRX_SUBJECT`, … `MRX_PARAM_<NAME>`.

Each job has its own folder `jobs\<date>\<job id>\` with `mail.eml`, `mail.json` (mail data, rule parameters),
`stdout.txt`, `stderr.txt` and `result.json`; folders older than `keep_jobs_days` are removed.
The example `scripts\save-mail.ps1` copies the mail to `<data folder>\inbox`.

## MailRouter side

Rule → action **executor** → *Executor* (name from `executors:`) and *Executor command*. Extra JSON:

```json
{"params": {"queue": "{searchregex1}"}, "send_eml": true}
```

`params` are filled with MailRouter placeholders and arrive as `{param:NAME}`; `send_eml: false` sends only the
mail data without the MIME file.

## Command line

```powershell
python -m executor check            # validate config.yaml, show commands, clients, fingerprint, access list
python -m executor fingerprint
python -m executor run              # foreground (tests), Ctrl+C stops
python -m executor test --url https://host --client mailrouter-prod --secret … --fingerprint … [--command NAME --param k=v]
python -m executor service install|remove|start|stop|restart|status
```

`--data <folder>` (or `MRX_DATA`) selects another data folder. Log: `executor.log` in the data folder; start/stop
and crashes also go to the Windows event log (Application).

Certificate renewed (`init --force`)? Update the `fingerprint` in every MailRouter that uses this executor.

## Protocol

`POST /v1/ping` (connection test) and `POST /v1/execute`, JSON body, headers `X-MRX-Client`, `X-MRX-Timestamp`,
`X-MRX-Nonce`, `X-MRX-Signature: v1=<hex>` with
`HMAC-SHA256(secret, "MRX1\n{client}\n{ts}\n{nonce}\nPOST\n{path}\n{sha256(body)}")`. Answer signature:
`HMAC-SHA256(secret, "MRX1-RESPONSE\n{nonce}\n{status}\n{sha256(body)}")`. Details in `executor/security.py`.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pip install pytest
.\.venv\Scripts\python.exe -m pytest -q
```

The tests start a real HTTPS server; if `mailrouter-office365` is next to this folder, they also check that
MailRouter's client code talks to the executor correctly.
