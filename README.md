# MailRouter Executor

A small service for **Windows** (Windows Server and Windows 10/11) and **Linux** (any distribution with systemd) that
**runs configured commands when an authorised [MailRouter](https://github.com/joerg-hermanns/mailrouter-office365)
instance calls it**. MailRouter sends the mail along – the complete mail as `.eml` (MIME, with attachments) plus its
data as JSON – so a script or program on the machine can process it: import it into a ticket or ERP system, save
attachments to a file share, start a print job …

> Like MailRouter this is a hobby project – use at your own risk, no support; security vulnerabilities please report
> privately (see [SECURITY.md](SECURITY.md)). The executor starts programs on your machines:
> configure only commands you would also run by hand, and keep `config.yaml` private.

**Contents:** [How it works](#how-it-works) · [Requirements](#requirements) · [Quick start](#quick-start) ·
[Installation (Windows)](#installation-windows) · [Installation (Linux)](#installation-linux) ·
[Running the executor commands](#running-the-executor-commands) ·
[Adding an executor to MailRouter](#adding-an-executor-to-mailrouter--step-by-step) ·
[Configuration](#configuration) · [Changing things later](#changing-things-later) ·
[Monitoring with PRTG](#monitoring-with-prtg) · [Updates, uninstall](#updates-python-certificate-uninstall) ·
[Troubleshooting](#troubleshooting) · [Security](#security)

**More documentation:** [Commands and scripts](docs/commands-and-scripts.md) (placeholders, `mail.json`, results,
PowerShell and bash templates) · [Reference](docs/reference.md) (command line, protocol, status codes, tests)

## How it works

```
MailRouter (Docker)                                   Windows or Linux machine
  rule ──► action "executor" ──HTTPS :443──────────►  MailRouter Executor (service)
           (signed request,      cert pinned           ├─ access.txt          (who may connect at all)
            mail as .eml)                              ├─ HMAC signature      (which MailRouter instance)
                                                       ├─ command allow list  (what it may start)
                                                       └─ runs the command:  jobs/<date>/<job>/mail.eml, mail.json
```

1. A MailRouter rule with the action **executor** names an executor and a **command name** (e.g. `ticket-import`).
2. MailRouter sends a signed HTTPS request with the command name, the rule's parameters, the mail data and the `.eml`.
3. The executor checks the caller's address (`access.txt`), the signature (client id + secret) and whether this
   client may run the command.
4. It creates a job folder with `mail.eml` and `mail.json` and starts the command **as defined in its own
   `config.yaml`** – MailRouter cannot send a command line, only a name.
5. The exit code goes back to MailRouter: 0 = success, anything else lets the rule fail (the mail goes to the error
   folder). With `wait: false` the executor answers at once and the command runs in the background.

## Requirements

| What | Needed |
|---|---|
| Windows | Windows Server 2016 or newer, or Windows 10 / 11 (64 bit) – Python **3.14, 64 bit, for all users** (minimum 3.10) |
| or Linux | a distribution with **systemd**, e.g. Debian 12+, Ubuntu 22.04+, RHEL / Rocky / Alma 9+, SUSE 15 – Python 3.10+ |
| Rights | administrator (Windows) or root / sudo (Linux) for the installation |
| Network | MailRouter (the Docker host) must reach the machine on the HTTPS port – **443** by default, any other port possible; firewalls between the networks included |
| Time | the clocks of MailRouter and the machine may differ by at most 5 minutes (Windows time sync / NTP / chrony) |
| MailRouter | 3.7 or newer (named search-regex groups as parameters: 3.14 or newer) |

## Quick start

| | Windows (PowerShell as administrator) | Linux (as root / sudo) |
|---|---|---|
| 1 | install Python 3.14 **for all users** ([details](#1-install-python)) | `apt install python3 python3-venv git` ([other distributions](#1-install-python-and-git)) |
| 2 | `git clone https://github.com/joerg-hermanns/mailrouter-executor.git "C:\Program Files\MailRouterExecutor"` | `sudo git clone https://github.com/joerg-hermanns/mailrouter-executor.git /opt/mailrouter-executor` |
| 3 | `cd "C:\Program Files\MailRouterExecutor"; .\install.ps1 -Names host.example.com` | `cd /opt/mailrouter-executor && sudo ./install.sh --name host.example.com` |
| 4 | define your commands in `C:\ProgramData\MailRouterExecutor\config.yaml` | … in `/var/lib/mailrouter-executor/config.yaml` |
| 5 | `executor add-client mailrouter-prod`, add MailRouter's address to `access.txt`, `executor service restart` | the same |
| 6 | in MailRouter: *App-Settings → Executors → + New executor*, paste the block from step 5 | the same |

`executor …` is short for the Python of the installation – see
[Running the executor commands](#running-the-executor-commands). Step by step with explanations:
[Adding an executor to MailRouter](#adding-an-executor-to-mailrouter--step-by-step).

## Installation (Windows)

### 1. Install Python

The service starts Python under its own account (LocalSystem or a service account), not under yours. Python must
therefore be installed **for all users** into `C:\Program Files` – a Python installed only for your user (the default
of many installers) may not be usable by the service.

1. On [python.org/downloads/windows](https://www.python.org/downloads/windows/) download the **Windows installer
   (64-bit)** of the latest **Python 3.14.x** release. Use this classic installer, not the “Python install manager”
   (that one installs for the current user only).
2. Start it and choose **Customize installation**:
   - first page: keep **py launcher** selected (the installation script uses it); *Add python.exe to PATH* is optional;
   - second page: tick **Install Python 3.14 for all users** – the target folder changes to
     `C:\Program Files\Python314`.
3. **Install**. Then check in a new PowerShell: `py -3.14 --version` should print `Python 3.14.x`.

Alternative with winget (as administrator): `winget install --id Python.Python.3.14 --scope machine`.

Several Python versions side by side are fine – `install.ps1 -PythonVersion 3.14` picks the one to use (default: the
newest installed). Python 3.15 is not tested yet; stay with 3.14 on servers for now.

### 2. Copy the executor to the machine

Put the project into a folder that **only administrators can change** – the service runs this code with its
rights, so anyone who can change the files could run code as LocalSystem. Recommended:
`C:\Program Files\MailRouterExecutor`.

```powershell
git clone https://github.com/joerg-hermanns/mailrouter-executor.git "C:\Program Files\MailRouterExecutor"
```

Or without git: on GitHub *Code → Download ZIP*, unpack it to `C:\Program Files\MailRouterExecutor`, then remove the
“downloaded from the internet” mark, otherwise PowerShell refuses to run `install.ps1`:

```powershell
Get-ChildItem -Recurse -File "C:\Program Files\MailRouterExecutor" | Unblock-File
```

### 3. Run the installation script

In a PowerShell **as administrator**:

```powershell
cd "C:\Program Files\MailRouterExecutor"
.\install.ps1 -Names fileserver.example.com
```

If PowerShell does not allow scripts at all (`running scripts is disabled on this system`), start it like this
instead: `powershell -ExecutionPolicy Bypass -File .\install.ps1 -Names fileserver.example.com`.

The script

- creates the Python environment `.venv` in the program folder and installs the packages (`cryptography`,
  `pywin32`, `PyYAML`, `requests`),
- creates the data folder `C:\ProgramData\MailRouterExecutor` with `config.yaml`, `access.txt`, the TLS certificate,
  an example script and the script template; its permissions are restricted to Administrators, SYSTEM, the
  installing administrator and the service account,
- installs the service **MailRouterExecutor** (automatic delayed start; restart after a crash after 10 s, 60 s and
  5 min; events in the Windows event log), opens the port in the Windows firewall and starts the service,
- prints the TLS fingerprint.

| Option | Meaning |
|---|---|
| `-Names a.example.com,10.0.0.5` | DNS names / IP addresses for the certificate – the host name and `localhost` are always added (informational: MailRouter checks the fingerprint, not the name). Only used when a new certificate is created. |
| `-Port 8443` | HTTPS port (default **443**; another one e.g. when IIS already uses 443). Without `-Port` an update keeps the configured port. |
| `-PythonVersion 3.14` | use exactly this Python (default: the newest installed one) |
| `-User "NT SERVICE\MailRouterExecutor"` | run the service under a virtual account instead of LocalSystem – then give this account the rights your commands need (folders, shares, programs). Accounts with a password: `executor service install --user … --password …`. An update without `-User` keeps the account; back to LocalSystem: `-User LocalSystem`. |
| `-DataDir D:\Executor` | another data folder (an update without it keeps the folder of the installed service) |
| `-NoFirewall` / `-NoStart` | no firewall rule (kept on updates: without a rule none is created) / do not start the service yet |
| `-Uninstall` | remove the service, its firewall rule and `.venv` – see [Uninstall](#updates-python-certificate-uninstall) |
| `-Uninstall -RemoveData` | … and delete the data folder (`config.yaml`, client secrets, certificate, jobs, log) |

After the installation the executor is running but nobody may use it yet: no MailRouter instance is authorised and
`access.txt` only allows `127.0.0.1`. Continue with
[Adding an executor to MailRouter](#adding-an-executor-to-mailrouter--step-by-step).

## Installation (Linux)

The executor runs as systemd service under its own unprivileged system user `mailrouter-executor`. It may use port
443 without root rights (`CAP_NET_BIND_SERVICE`). Commands are usually **bash scripts** or any program; PowerShell 7
(`pwsh`) works as well if installed.

### 1. Install Python and git

Python **3.10 or newer** with the `venv` module – the version of the distribution is fine:

| Distribution | Command (as root) |
|---|---|
| Debian 12 / Ubuntu 22.04 / 24.04 | `apt install python3 python3-venv git` |
| RHEL / Rocky / Alma 9 | `dnf install python3.12 git` (the default `python3` 3.9 is too old) |
| SUSE 15 | `zypper install python312 git` |

`install.sh` picks the newest `python3.x` it finds (3.14 … 3.10) – or the one given with `--python`.

### 2. Copy the executor to the machine

Into a folder that only root can change – the service runs this code. Recommended: `/opt/mailrouter-executor`.

```bash
sudo git clone https://github.com/joerg-hermanns/mailrouter-executor.git /opt/mailrouter-executor
```

(Without git: *Code → Download ZIP* on GitHub, unpack it to `/opt/mailrouter-executor`.)

### 3. Run the installation script

```bash
cd /opt/mailrouter-executor
sudo ./install.sh --name executor1.example.com
```

The script

- creates the system user `mailrouter-executor` (no login shell),
- creates `.venv` in the program folder and installs the packages (`cryptography`, `PyYAML`, `requests`); behind a
  TLS-inspecting company proxy pip uses the system's CA certificates,
- creates the data folder `/var/lib/mailrouter-executor` with `config.yaml`, `access.txt`, the TLS certificate, an
  example script and the script template – owned by the service user, readable only by it and root,
- installs and enables the systemd unit **mailrouter-executor** (start at boot, restart 10 s after a crash), opens
  the port in **ufw** or **firewalld** if one of them is active, starts the service and prints the TLS fingerprint.

| Option | Meaning |
|---|---|
| `--name a.example.com` | DNS name / IP for the certificate, repeatable (default: the host name; informational – MailRouter checks the fingerprint) |
| `--port 8443` | HTTPS port (default **443**; an update without `--port` keeps the configured one) |
| `--user NAME` | another service account (created if missing) |
| `--python /usr/bin/python3.12` | use exactly this Python |
| `--data-dir /srv/executor` | another data folder |
| `--no-firewall` / `--no-start` | do not open the port / do not start the service yet |
| `--uninstall` / `--uninstall --remove-data` | remove the installation – see [Uninstall](#updates-python-certificate-uninstall) |
| `--help` | show the options |

An update without `--data-dir`, `--user` or `--no-firewall` takes them over from the installed unit (the port is
opened again only if the installer opened it before).

**Rights of the commands:** they run as user `mailrouter-executor` – give this user access to the folders your
scripts use (`sudo chown mailrouter-executor: /srv/invoices` or a group), or run the service under another account
with `--user NAME`. The service has no terminal: no prompts, `sudo` in scripts only with a `NOPASSWD` rule for
exactly the command needed.

Continue with [Adding an executor to MailRouter](#adding-an-executor-to-mailrouter--step-by-step).

## Running the executor commands

The executor is managed with `python -m executor <command>` – run with the Python of its `.venv`, **as administrator
/ root, in the program folder**. This documentation writes it short as `executor <command>`:

| | Windows (PowerShell as administrator) | Linux |
|---|---|---|
| program folder | `C:\Program Files\MailRouterExecutor` | `/opt/mailrouter-executor` |
| `executor <command>` | `.\.venv\Scripts\python.exe -m executor <command>` | `sudo .venv/bin/python -m executor <command>` |
| data folder | `C:\ProgramData\MailRouterExecutor` | `/var/lib/mailrouter-executor` |
| service | `MailRouterExecutor` (Services, event log *Application*) | `mailrouter-executor` (`systemctl`, `journalctl -u mailrouter-executor`) |
| script type | PowerShell (`powershell:`), programs (`run:`) | bash (`bash:`), programs (`run:`), `pwsh` |

The most used commands (all of them: [Reference – command line](docs/reference.md#command-line)):

```
executor check                      # validate config.yaml; shows port, commands, clients, fingerprint, access list
executor add-client NAME [--commands a,b]   # authorise a MailRouter instance, prints the block for MailRouter
executor set-port N                 # change the HTTPS port (config.yaml + firewall rule)
executor monitoring [--new-token|--off]     # monitoring for PRTG
executor fingerprint                # the certificate's fingerprint
executor service restart|status|start|stop  # the service (Linux: or systemctl … mailrouter-executor)
```

**What is where** (in the data folder):

| Path | Content |
|---|---|
| `config.yaml` | port, clients (MailRouter instances with their secrets), commands, monitoring |
| `access.txt` | addresses that may connect |
| `tls/` | certificate and private key |
| `scripts/` | your scripts (example `save-mail.ps1` / `.sh`, templates `mail-template.ps1` / `.sh`) |
| `jobs/<date>/<job>/` | one folder per call: `mail.eml`, `mail.json`, `stdout.txt`, `stderr.txt`, `result.json` |
| `executor.log` | log: start, every call, refused connections, errors (Linux: also in the journal) |

The program folder holds the code, `.venv` and the installer; on Linux the unit is
`/etc/systemd/system/mailrouter-executor.service`.

On Linux the data folder belongs to the service user. `init`, `add-client`, `set-port`, `check` and `monitoring`
give it back to that user – so after adding a script as root run `sudo … check`, otherwise the service cannot read it.

## Adding an executor to MailRouter – step by step

Example: a new executor on `fileserver.example.com`; MailRouter runs in Docker and its connections arrive from
`203.0.113.10`.

**On the executor machine** (as administrator / root, in the program folder):

1. Install it as described under [Installation (Windows)](#installation-windows) or
   [Installation (Linux)](#installation-linux).
2. Define the command(s) in `config.yaml` under `commands:`, e.g. `ticket-import`
   (see [Commands](#commands) and [Commands and scripts](docs/commands-and-scripts.md)), then `executor check`.
3. Authorise the MailRouter instance and copy the printed block:
   `executor add-client mailrouter-prod --commands ticket-import`
4. Add `203.0.113.10` (or MailRouter's DNS name) to `access.txt`.
5. `executor service restart`

**In MailRouter** (web UI, as administrator):

6. **App-Settings → Executors → + New executor**. Paste the block from step 3 into *Fill in from add-client* –
   name, URL, client id, secret and fingerprint are filled in. Adjust the **name** if you like (e.g. `fileserver`):
   rules choose the executor by it. With another port the URL is `https://fileserver.example.com:8443`.
   *Timeout* (default 120 s) is how long MailRouter waits for a command – keep it above the command's `timeout:`.
7. **Test connection** – checks the network path, TLS and fingerprint, `access.txt`, client id / secret and the
   clocks, and lists the commands this MailRouter may run. *Run test command* runs a command with a test mail.
   **Save** – applies at once, no restart. Every further executor is another *+ New executor*.
8. In a rule choose the action **executor**, *Executor* `fileserver` and *Executor command* `ticket-import`.
   - *Message*: an optional text for the command (`{message}` / `MRX_MESSAGE`), MailRouter placeholders allowed.
   - *Ignore executor errors*: the rule continues even if the command fails.
   - Values for `{param:NAME}` go into the rule's Extra JSON; MailRouter placeholders are filled in:
     `{"params": {"queue": "support", "customer": "{regex-customer}"}}`.
   - Named groups of the rule's *search regex* arrive without Extra JSON: `(?P<pid>\d+)` becomes
     `{param:regex-pid}` (`MRX_PARAM_REGEX_PID`).
   - `{"send_eml": false}` in Extra JSON sends only the mail data without the `.eml` file.
9. Send a test mail. The result (`… exit 0 (job …)` or the error) is in MailRouter's processed mails / log; on the
   executor in `executor.log` and the job folder. MailRouter shows the command's output only when it fails.

<details><summary>Alternative: in MailRouter's <code>config.yaml</code> instead of the web UI</summary>

Secret into MailRouter's `.env` (`EXECUTOR_FILESERVER_SECRET=<secret from step 3>`), the block into
`data/config.yaml` with the secret as a reference, then `docker compose up -d` (needed for the new `.env` value;
changes to `config.yaml` alone apply at MailRouter's next run):

```yaml
executors:
  fileserver:
    url: https://fileserver.example.com      # with another port: https://fileserver.example.com:8443
    client_id: mailrouter-prod
    secret: ${EXECUTOR_FILESERVER_SECRET}
    fingerprint: "12:73:78:54:…:0E:78"
    timeout: 120                             # seconds MailRouter waits for a command (5 – 3600, default 120)
```

Entries from `config.yaml` are shown read-only on the Executors page; a web entry with the same name replaces one.
</details>

One executor can serve several MailRouter instances (one client each); one MailRouter can use several executors.

## Configuration

`config.yaml` in the data folder. Changes need `executor service restart` – except `access.txt`, which applies within
seconds. Check the file before restarting with `executor check`.

### General settings

```yaml
listen: "::"                 # all addresses, IPv4 and IPv6 ("0.0.0.0" = IPv4 only, "10.0.0.5" = one network card)
port: 443                    # HTTPS port – change it with "executor set-port N"
max_body_mb: 50              # largest request – the mail is base64 inside it, so 50 MB ≈ 37 MB mail with attachments
max_clock_skew_seconds: 300  # allowed time difference to MailRouter
max_parallel_jobs: 4         # commands running at the same time; further requests wait for a free slot
keep_jobs_days: 14           # job folders older than this are deleted (checked hourly at a job start; 0 = keep)
logging:
  file: executor.log         # empty = no log file (console / journal only)
  level: INFO                # DEBUG (very detailed), INFO (normal), WARNING, ERROR, CRITICAL (only serious errors)
  max_size_mb: 5             # start a new file at this size (0 = never rotate)
  keep: 5                    # old files kept (executor.log.1 … .5), older ones are deleted
```

When `executor.log` reaches `max_size_mb`, it is renamed to `executor.log.1` (the previous `.1` becomes `.2`, and so
on) and a new file is started; the oldest file beyond `keep` is deleted – the log never takes more than about
`max_size_mb × (keep + 1)`. Any value may use `${NAME}` for an environment variable of the service. All limits:
[Reference – configuration details](docs/reference.md#configuration-details).

**Port:** `executor set-port 8443` changes `config.yaml` (comments are kept) and moves the firewall rule created by
the installer; then `executor service restart` and change the URL in every MailRouter that uses this executor
(`https://host:8443`; without `:port` = 443).

### Commands

The commands MailRouter may start. MailRouter only sends the **name** – what runs is defined here:

```yaml
commands:
  ticket-import:                                     # a program, started without a shell
    run: ["C:\\Tools\\Ticket\\import.exe", "--file", "{eml}", "--queue", "{param:queue}"]
    cwd: C:\Tools\Ticket
    timeout: 120          # seconds (default 300); then the process and everything it started is killed
  archive:                                           # a PowerShell script (relative to the data folder)
    powershell: scripts/archive.ps1
    args: ["-Eml", "{eml}", "-Json", "{json}", "-Sender", "{sender}"]
    wait: false           # answer at once, run in the background (always counts as success in MailRouter)
  invoice-import:                                    # a bash script (Linux)
    bash: scripts/invoice-import.sh
    args: ["--queue", "{param:queue}", "--sender", "{sender}"]
```

- **Placeholders** such as `{eml}` (the mail file), `{json}` (`mail.json` with all data), `{subject}`, `{sender}`,
  `{message}` or `{param:NAME}` (a rule parameter) are filled in; the same values arrive as environment variables
  `MRX_EML`, `MRX_JSON`, `MRX_SUBJECT`, … `MRX_PARAM_<NAME>`.
- **No shell:** arguments reach the program exactly as they are – text from a mail cannot run commands. With
  `powershell:` declare the parameters as `[string]` and pass mail values as `"-Name", "{value}"` pairs.
  Batch files (`.bat`, `.cmd`) may only get paths, not mail text.
- **Timeouts:** MailRouter waits at most its executor *timeout* (default 120 s) for a command – keep `timeout:`
  below it or raise MailRouter's, or use `wait: false` for long jobs.
- **Service account:** commands run without a desktop, under the service account – give it the rights they need.

Everything about commands – all keys and placeholders, `mail.json`, exit codes and what MailRouter shows, the
**PowerShell and bash templates with mail functions** (attachments, search, headers) and testing by hand – is in
**[Commands and scripts](docs/commands-and-scripts.md)**.

### Clients (MailRouter instances)

Every MailRouter instance that may call this executor is a *client* with its own id and secret:

```
executor add-client mailrouter-prod                          # may run all commands
executor add-client mailrouter-test --commands save-mail     # only these commands
executor service restart
```

`add-client` writes the client into `config.yaml` and prints the block MailRouter needs (url, client id, secret,
fingerprint). The secret is not printed again, but stays readable in `config.yaml`.

```yaml
clients:
  mailrouter-prod:
    secret: "…"                 # 256 bit, random
    commands: ["*"]             # or a list of command names
    allow_inline: false         # true = this client may send its own command line instead of a name (not recommended)
```

`allow_inline` is for MailRouter's *inline* rule option (only MailRouter administrators may set it). Leave it off
unless you need it: it lets that MailRouter run any command line on this machine.

### Access list (`access.txt`)

Only addresses listed here may connect at all – everything else is disconnected before TLS. Same format as
MailRouter's access list; changes apply within a few seconds, no restart:

```
enabled: yes
203.0.113.10              # MailRouter server (its outgoing address as seen by this machine)
mailrouter.example.com    # or its DNS name – re-resolved every 60 s, dynamic addresses work
10.20.0.0/16              # or a whole network
```

A new installation allows only `127.0.0.1`. An empty list or `enabled: no` allows **everybody** – keep at least one
entry. Invalid lines are skipped (and logged); if a DNS name cannot be resolved, its last addresses are kept for up to
an hour. Behind NAT the executor sees the address MailRouter's connections come *from* – if unsure, look for
“refused (not in access.txt)” in `executor.log`, it names the address.

## Changing things later

| What | On the executor | Restart service? | In MailRouter |
|---|---|---|---|
| add / change a command | edit `commands:` in `config.yaml`, `check` | yes | new command name in the rule |
| allow a client more / fewer commands | edit its `commands:` list | yes | – |
| another MailRouter instance | `add-client NAME` (+ its address in `access.txt`) | yes | *+ New executor* in that MailRouter |
| remove a client | delete its block under `clients:` | yes | delete the executor there |
| new secret for a client | delete its block, `add-client` with the same name again | yes | *Edit* → enter the new secret |
| allowed addresses | edit `access.txt` | no | – |
| port | `set-port N` | yes | change the URL (`https://host:N`) |
| monitoring with PRTG on / new token / off | `monitoring --new-token` / `--off` | yes | – (URL in the PRTG sensor) |
| service account | run the installer again with `-User` / `--user` | (done by the script) | – |
| longer-running command | `timeout:` of the command | yes | raise the executor's *timeout* there too |

## Monitoring with PRTG

The executor delivers its state in the PRTG JSON format – the same as MailRouter (*Settings → Monitoring → PRTG
fetches the data*). PRTG fetches it with the sensor **HTTP Data Advanced**.

1. Switch it on – this creates a token in `config.yaml` and prints the URL, e.g.
   `https://fileserver.example.com/api/prtg?token=…`:

   ```
   executor monitoring --new-token
   ```

2. Add the address of the **PRTG probe** to `access.txt` (it is checked before everything else, like for MailRouter)
   and restart the service (needed for the new token).
3. In PRTG add a sensor **HTTP Data Advanced** to the device with this URL (`&format=xml` for XML; the token can also
   be sent as header `X-Executor-Token`). The certificate is self-signed: the token is only safe over HTTPS, so keep
   the `https://`. Interval: 60 s or more.

`executor monitoring` shows whether it is on, the URL and what the sensor would show right now (the job figures;
refused requests and logged lines are only counted by the running service, see `/api/health`). `--new-token`
replaces the token (enter the new URL in PRTG), `--off` switches it off (then `/api/prtg` answers 403); both need a
restart. Wrong tokens count like wrong signatures: after 10 within 10 minutes the address is blocked for 15 minutes.

**Channels:**

| Channel | Meaning | Limit (sensor colour) |
|---|---|---|
| Health | 0 = OK, 1 = warning, 2 = error | warning > 0, error > 1 |
| Uptime | seconds since the service started | |
| Jobs 24h · Jobs OK 24h | commands run in the last 24 hours, of them with exit code 0 | |
| Jobs failed / timed out / not started 24h | exit code ≠ 0 · killed after `timeout:` · program could not be started | warning > 0 |
| Jobs running · Max parallel jobs | running now (incl. `wait: false` jobs) · `max_parallel_jobs` | |
| Average job duration 24h · Longest job 24h · Last job age | seconds (Last job age `-1` = no job in 24 h) | |
| Requests with wrong signature 24h | wrong secret / client id / clock, or wrong monitoring token | warning > 0 |
| Commands refused 24h | unknown command, command not allowed for the client, inline not allowed | warning > 0 |
| Connections refused by access list 24h | addresses not in `access.txt` (scanners, a forgotten MailRouter) | |
| Addresses blocked | blocked now after repeated failed authentications | warning > 0 |
| Errors logged 24h · Warnings logged 24h | lines in `executor.log` | errors: warning > 0 |
| Clients · Commands | configured | no client: warning |
| Access list active | 1 = `access.txt` is on | 0: warning |
| Certificate days left | until the TLS certificate expires; `-1` = expired or missing | warning below `warn_cert_days` (30), error below 0 |
| Free disk space | MB free on the disk of the data folder | warning below `warn_free_disk_mb` (1024), error below 100 |
| Job folder size | MB in `jobs` (kept `keep_jobs_days`) | |

The sensor message is only the state (`0`, `1` or `2`). What is wrong is shown by `executor monitoring` on the
machine and by `/api/health` (`problems`, `warnings`), e.g.
`Warning: 2 job(s) not OK in 24 h (1 failed, 1 timed out: 1× invoice-import, 1× ticket-import)` – the channels show
it too.

Job figures come from the job folders, so they are right after a restart too; refused requests and logged lines are
counted by the running service since its start. A failed job keeps the sensor yellow for 24 hours – acknowledge it in
PRTG or change the channel limits there (PRTG takes the limits over when it creates a channel, later changes only in
PRTG). If the service is stopped, PRTG cannot connect and shows the sensor as down by itself. Answers are cached for
25 seconds.

The thresholds in `config.yaml`:

```yaml
monitoring:
  token: "…"                 # executor monitoring --new-token   (empty = off)
  warn_free_disk_mb: 1024
  warn_cert_days: 30
```

For other tools (e.g. Uptime Kuma) there is `/api/health?token=…`: plain JSON with `status` (`ok` / `warning` /
`error`), `problems`, `warnings` and all figures, HTTP 503 on error.

## Updates, Python, certificate, uninstall

**Update the executor** – fetch the new version and run the installer again. Without options it keeps the setup of
the installed service: service account (on Windows including its password), data folder, port and whether a firewall
rule exists. It keeps `config.yaml`, `access.txt`, the certificate, your scripts and the jobs, updates the packages,
the templates and the service, and restarts it.

```powershell
cd "C:\Program Files\MailRouterExecutor"
git pull                          # or unpack the new ZIP over it and run Unblock-File again
.\install.ps1
```

```bash
cd /opt/mailrouter-executor && sudo git pull && sudo ./install.sh
```

**Update Python** – bugfix releases (3.14.7 → 3.14.8): just install them, nothing else to do. New version on Windows
(3.14 → 3.15): install it for all users, then `.\install.ps1 -PythonVersion 3.15` – the script notices that `.venv`
belongs to the old version and creates it again; uninstall the old Python only afterwards. On Linux just run
`install.sh` again after the distribution's Python was upgraded.

**Renew the certificate** (valid 10 years; e.g. after the key may have leaked): stop the service, delete
`tls/executor.crt` and `tls/executor.key` in the data folder, run `executor init` (creates a new certificate, keeps
everything else and prints the new fingerprint), start the service and enter the new fingerprint in every MailRouter
that uses this executor (*Edit* → fingerprint, or *Read from server*). Do **not** use `init --force` for this – it
also replaces `config.yaml`.

**Uninstall on Windows** – in a PowerShell as administrator, in the program folder:

```powershell
cd "C:\Program Files\MailRouterExecutor"
.\install.ps1 -Uninstall                 # stops and removes the service, the firewall rule and .venv
.\install.ps1 -Uninstall -RemoveData     # ... and deletes the data folder as well
```

The data folder of the installed service is found by itself. Without `-RemoveData` the data folder stays (clients,
secrets, certificate, jobs) – a new installation uses it again, MailRouter then needs no new fingerprint. Afterwards
delete the program folder (`cd \; Remove-Item -Recurse -Force "C:\Program Files\MailRouterExecutor"`) and the executor
in MailRouter (*App-Settings → Executors*).

**Uninstall on Linux:**

```bash
cd /opt/mailrouter-executor
sudo ./install.sh --uninstall                 # removes the unit, the firewall port, the user mailrouter-executor and .venv
sudo ./install.sh --uninstall --remove-data   # ... and deletes the data folder as well
cd / && sudo rm -rf /opt/mailrouter-executor  # the program folder
```

Without `--remove-data` the data folder stays, like on Windows. A service account given with `--user` is not
deleted.

## Troubleshooting

The error appears with the mail in MailRouter (error folder, processed mails, log). On the executor see
`executor.log` in the data folder, plus the Windows event log (*Windows Logs → Application*: start, stop, crashes)
or `sudo journalctl -u mailrouter-executor`.

| Message in MailRouter | Cause |
|---|---|
| `not reachable` / connection refused or reset | port / firewall / routing, the service is not running, or MailRouter's address is missing in `access.txt` (`executor.log`: “refused (not in access.txt)” with the address) |
| `TLS check failed` | fingerprint in MailRouter wrong, or the certificate was renewed |
| `not authorised` | client id / secret do not match, the service was not restarted after `add-client`, the clocks differ by more than 5 minutes (`executor.log` names the reason), or the address is blocked after 10 failed attempts (wait 15 minutes or restart the service) |
| `answered 403` / `404` | the client may not run this command / the command does not exist on the executor (restarted after editing `config.yaml`?) |
| `answered 413` | the mail is larger than `max_body_mb` allows (base64: 50 MB ≈ 37 MB mail) |
| `answered 400` | invalid request, e.g. a parameter name with characters other than letters, digits, `.` `_` `-` |
| `exit code N` | the command itself failed – the end of its `stderr` is in the message, everything in the job folder |
| `timeout` | the command ran longer than its `timeout:` – or longer than MailRouter's executor timeout (then it may still be running) |

| On the executor | Cause |
|---|---|
| service does not start | `executor.log` / event log / journal; often: port already in use (another program on 443 → `set-port`), `config.yaml` invalid (`check`), Python removed or installed for one user only (Windows: install for all users, run `install.ps1` again) |
| `install.ps1` cannot be run | ZIP not unblocked (`Unblock-File`) or execution policy (`powershell -ExecutionPolicy Bypass -File .\install.ps1`) |
| command works by hand but not from the service | it runs as the service account: other user profile, no mapped drives (use `\\server\share`), no desktop; give the account the rights or use another account (`-User` / `--user`) |
| Linux: `Permission denied` in a command | the command runs as user `mailrouter-executor`: give it rights to the folder / program, or `install.sh --user NAME`; scripts added as root: `sudo … check` |
| Linux: port in use | `sudo ss -ltnp 'sport = :443'` → `set-port` |
| `install.sh`: Python 3.10 or newer not found / module 'venv' missing | install it (see [Installation (Linux)](#installation-linux)), on Debian / Ubuntu `python3-venv` |
| `install.sh`: pip `CERTIFICATE_VERIFY_FAILED` | a company proxy breaks up HTTPS: add its root CA to the system (`/usr/local/share/ca-certificates/` + `update-ca-certificates`, RHEL: `/etc/pki/ca-trust/source/anchors/` + `update-ca-trust`) – `install.sh` makes pip use the system CAs |
| `pwsh: not found` | `powershell:` on Linux needs PowerShell 7 – or use `bash:` |
| connection refused although the service runs | firewall: Windows rule “MailRouter Executor (HTTPS)”, `sudo ufw status` / `sudo firewall-cmd --list-ports`; other firewalls (cloud security group, nftables) must be opened by hand |

Test the connection from any machine with this project, Windows or Linux (without `--command`: shows the commands
this client may run):

```
executor test --url https://fileserver.example.com --client mailrouter-prod --secret … --fingerprint … [--command NAME]
```

## Security

All of the following must pass for a command to run:

| Layer | What it does |
|---|---|
| **access.txt** | Same module and file format as in MailRouter: IP addresses, networks (CIDR) and DNS names (dynamic addresses are re-resolved). Checked *before* the TLS handshake – other addresses are disconnected immediately. Changes apply within seconds. Created with only `127.0.0.1`. |
| **HTTPS with a pinned certificate** | TLS 1.2+. A self-signed certificate (EC P-256, 10 years) is created at installation. MailRouter checks its SHA-256 **fingerprint** during the handshake, so neither the mail nor the request reaches anyone else – no CA needed. |
| **Signed requests (HMAC-SHA256)** | Every MailRouter instance is a *client* with its own id and a random 256-bit secret. The signature covers client id, timestamp, a one-time nonce, method, path and the SHA-256 of the body. |
| **Replay protection** | Timestamp must be within ±5 minutes, every nonce is accepted once. |
| **Signed answers** | The result is signed with the same secret and bound to the request – MailRouter knows it really comes from the executor. |
| **Brute-force block** | 10 failed authentications within 10 minutes block the address for 15 minutes. |
| **Monitoring is read-only** | `/api/prtg` and `/api/health` (GET, off by default) only report figures – no mail text, no command lines – and need the monitoring token; a wrong token counts as failed authentication. The token is never written to the log. |
| **Command allow list** | MailRouter only sends a *command name*; the command line is defined here. Per client you can restrict the allowed commands. Own command lines (`inline`) only with `allow_inline: true` for that client. |
| **No shell** | Programs are started with an argument list, never through a shell, so text from a mail (`{subject}` …) cannot inject commands. Batch files only get paths, not mail text – such a config is refused. |
| **Limits** | at most `max_body_mb` per request (default 50 MB), a `timeout:` per command (the whole process tree is killed), at most `max_parallel_jobs` commands at the same time |
| **Protected folders** | Windows: the data folder (secrets, TLS key) is restricted to Administrators, SYSTEM, the installing administrator and the service account; the program folder belongs in `C:\Program Files`. Linux: the data folder belongs to the service user (mode 700, files 600, `UMask=0077`); the program folder in `/opt` belongs to root; the service runs unprivileged with only `CAP_NET_BIND_SERVICE`. |

Protocol details: [Reference – protocol](docs/reference.md#protocol).
