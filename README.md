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
.\install.ps1 -Names executor1.example.com              # HTTPS on port 443
.\install.ps1 -Names executor1.example.com -Port 8443    # or any other port
```

This creates `.venv`, installs the packages, creates `C:\ProgramData\MailRouterExecutor` (`config.yaml`,
`access.txt`, TLS certificate, example script), installs the service **MailRouterExecutor** (automatic start,
restart after a crash), opens the port in the Windows firewall and starts the service.
Options: `-Port` (default 443), `-DataDir`, `-User "NT SERVICE\MailRouterExecutor"` (virtual account instead of
LocalSystem – give it the rights your commands need), `-NoFirewall`, `-NoStart`.

### Port

The executor listens on the `port:` in `config.yaml` (default **443**). Use another one when 443 is taken (IIS,
another web server) or not wanted. To change it later, as administrator:

```powershell
.\.venv\Scripts\python.exe -m executor set-port 8443
.\.venv\Scripts\python.exe -m executor service restart
```

`set-port` changes `config.yaml` (comments are kept) and moves the firewall rule created by the installer to the
new port. Then change the `url` of this executor in every MailRouter that uses it: `https://host:8443`
(without `:port` means 443). `listen:` selects the address (`"::"` = all, IPv4 and IPv6; e.g. `"10.0.0.5"` for one
network card only).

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

### Adding an executor to MailRouter – step by step

Example: a new executor on `fileserver.example.com`, MailRouter runs in Docker on `mailrouter.example.com`
(public address of its outgoing connections: `203.0.113.10`).

**On the Windows machine (PowerShell as administrator, in the project folder):**

1. Install (once): `.\install.ps1 -Names fileserver.example.com` (add `-Port 8443` for another port).
2. Define the command(s) MailRouter may start in `C:\ProgramData\MailRouterExecutor\config.yaml` under
   `commands:` (see below), e.g. `ticket-import`. Check with `.\.venv\Scripts\python.exe -m executor check`.
3. Authorise the MailRouter instance:
   `.\.venv\Scripts\python.exe -m executor add-client mailrouter-prod --commands ticket-import`
   and copy the printed block (url, client_id, secret, fingerprint).
4. Allow MailRouter's address in `C:\ProgramData\MailRouterExecutor\access.txt` – one line `203.0.113.10` or
   `mailrouter.example.com` (applies within seconds).
5. `.\.venv\Scripts\python.exe -m executor service restart` (new clients and commands are read at start).

**In MailRouter (web UI, as administrator) – from version 3.7:**

6. **App-Settings → Executors → + New executor**. Paste the block from step 3 into *Fill in from add-client* –
   name, URL, client id, secret and fingerprint are filled in. The name (e.g. `fileserver`) is what rules choose
   later; with another port the URL is `https://fileserver.example.com:8443`.
7. **Test connection** – checks the network path, TLS and fingerprint, `access.txt`, client id / secret and the
   clocks, and lists the commands this MailRouter may run. Save. Applies at once, no restart.
   A second executor is simply another *+ New executor*.
8. Make sure MailRouter can reach the machine: `https://fileserver.example.com` (port 443 or yours) must be
   routable from the Docker host – firewalls between the networks included.

<details><summary>Alternative: in MailRouter's <code>config.yaml</code> instead of the web UI</summary>

Secret into `.env` (`EXECUTOR_FILESERVER_SECRET=<secret from step 3>`), the block into `data/config.yaml` with the
secret as a reference, then `docker compose up -d` (needed for the new `.env` value; changes to `config.yaml`
alone apply at the next run):

```yaml
executors:
  fileserver:
    url: https://fileserver.example.com      # with another port: https://fileserver.example.com:8443
    client_id: mailrouter-prod
    secret: ${EXECUTOR_FILESERVER_SECRET}
    fingerprint: "12:73:78:54:…:0E:78"
```

Entries from `config.yaml` are shown read-only on the Executors page.
</details>

**Use it in a rule:**

9. Rule → action **executor** → *Executor* `fileserver`, *Executor command* `ticket-import`; optionally Extra JSON
    `{"params": {"queue": "{searchregex1}"}}`. Use *Simulate* / a test mail and look at the result in the rule's
    history; on the executor the job is in `C:\ProgramData\MailRouterExecutor\jobs\<date>\` and in `executor.log`.

**When it does not work** – the error is shown with the mail (error folder) and in MailRouter's log:

| Message | Cause |
|---|---|
| `not reachable` / connection refused or reset | port / firewall / routing, the service is not running, or MailRouter's address is missing in `access.txt` (the executor logs “refused (not in access.txt)”) |
| `TLS check failed` | fingerprint in MailRouter wrong, or the certificate was renewed (`init --force`) |
| `not authorised` | client_id / secret do not match, the service was not restarted after `add-client`, or the clocks differ by more than 5 minutes |
| `answered 403` / `404` | the client may not run this command / the command does not exist on the executor |
| `exit code N` | the command itself failed – see `stderr` in the message and the job folder |

Test from any Windows machine with the project: `python -m executor test --url https://fileserver.example.com
--client mailrouter-prod --secret … --fingerprint …` (answers with the commands this client may run).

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
python -m executor set-port 8443    # change the HTTPS port (config.yaml + firewall rule)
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
