# MailRouter Executor

A small Windows service (Windows Server and Windows 10/11 workstations) that **runs configured commands when an
authorised [MailRouter](https://github.com/joerg-hermanns/mailrouter-office365) instance calls it**. MailRouter
sends the mail along – the complete mail as `.eml` (MIME, with attachments) plus its data as JSON – so a script or
program on the machine can process it: import it into a ticket or ERP system, save attachments to a file share,
start a print job …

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

**Contents:** [Requirements](#requirements) · [Installation](#installation) ·
[Configuration](#configuration) · [Adding an executor to MailRouter](#adding-an-executor-to-mailrouter--step-by-step) ·
[Changing things later](#changing-things-later) · [Updates](#updates-python-certificate-uninstall) ·
[Troubleshooting](#troubleshooting) · [Security](#security) · [Command line](#command-line)

## Requirements

| What | Needed |
|---|---|
| Windows | Windows Server 2016 or newer, or Windows 10 / 11 (64 bit) |
| Python | **Python 3.14, 64 bit, installed for all users** (minimum 3.10; developed and tested with 3.14) – see below |
| Rights | an administrator account for the installation |
| Network | MailRouter (the Docker host) must reach the machine on the HTTPS port – **443** by default, any other port possible; firewalls between the networks included |
| Time | the clocks of MailRouter and the machine may differ by at most 5 minutes (normally given by Windows time sync / NTP) |

## Installation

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
3. **Install**. Then check in a new PowerShell:

   ```powershell
   py -3.14 --version
   ```

   It should print `Python 3.14.x`.

Alternative with winget (as administrator): `winget install --id Python.Python.3.14 --scope machine`.

Several Python versions side by side are fine – `install.ps1 -PythonVersion 3.14` picks the one to use.
Python 3.15 is not tested yet; stay with 3.14 on servers for now.

### 2. Copy the executor to the machine

Put the project into a folder that **only administrators can change** – the service runs this code with its
rights, so anyone who can change the files could run code as LocalSystem. Recommended:
`C:\Program Files\MailRouterExecutor`.

With git (as administrator):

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
.\install.ps1 -Names fileserver.example.com -PythonVersion 3.14
```

If PowerShell does not allow scripts at all (`running scripts is disabled on this system`), start it like this
instead: `powershell -ExecutionPolicy Bypass -File .\install.ps1 -Names fileserver.example.com -PythonVersion 3.14`.

The script

- creates the Python environment `.venv` in the program folder and installs the packages (`cryptography`,
  `pywin32`, `PyYAML`, `requests`),
- creates the data folder `C:\ProgramData\MailRouterExecutor` with `config.yaml`, `access.txt`, the TLS certificate
  and an example script, and restricts its permissions to Administrators, SYSTEM and the service account,
- installs the service **MailRouterExecutor** (automatic start, restart after a crash, events in the Windows event
  log), opens the port in the Windows firewall and starts the service,
- prints the TLS fingerprint.

Options:

| Option | Meaning |
|---|---|
| `-Names a.example.com,10.0.0.5` | DNS names / IP addresses written into the certificate (informational – MailRouter checks the fingerprint, not the name) |
| `-Port 8443` | HTTPS port (default **443**; another one e.g. when IIS already uses 443) |
| `-PythonVersion 3.14` | use exactly this Python (default: the newest installed one) |
| `-User "NT SERVICE\MailRouterExecutor"` | run the service under a virtual account instead of LocalSystem – then give this account the rights your commands need (folders, shares, programs) |
| `-DataDir D:\Executor` | another data folder |
| `-NoFirewall` / `-NoStart` | no firewall rule / do not start the service yet |

After the installation the executor is running but nobody may use it yet: no MailRouter instance is authorised and
`access.txt` only allows `127.0.0.1`. That is the next section.

### What is where

| Path | Content |
|---|---|
| `C:\Program Files\MailRouterExecutor\` | program, `.venv`, `install.ps1` |
| `C:\ProgramData\MailRouterExecutor\config.yaml` | port, clients (MailRouter instances with their secrets), commands |
| `C:\ProgramData\MailRouterExecutor\access.txt` | addresses that may connect |
| `C:\ProgramData\MailRouterExecutor\tls\` | certificate and private key |
| `C:\ProgramData\MailRouterExecutor\scripts\` | your scripts (example: `save-mail.ps1`, template: `mail-template.ps1`) |
| `C:\ProgramData\MailRouterExecutor\jobs\<date>\<job>\` | one folder per call: `mail.eml`, `mail.json`, `stdout.txt`, `stderr.txt`, `result.json` |
| `C:\ProgramData\MailRouterExecutor\executor.log` | log (start, every call, refused connections, errors) |

All `python -m executor …` commands below are run as administrator in the program folder, as
`.\.venv\Scripts\python.exe -m executor …`.

## Configuration

`C:\ProgramData\MailRouterExecutor\config.yaml` – changes need `python -m executor service restart`
(except `access.txt`, which applies within seconds). Check the file before restarting:

```powershell
.\.venv\Scripts\python.exe -m executor check
```

`check` validates the file and lists port, commands, clients, the TLS fingerprint and the access list.

### General settings

```yaml
listen: "::"                 # all addresses, IPv4 and IPv6 ("0.0.0.0" = IPv4 only, "10.0.0.5" = one network card)
port: 443                    # HTTPS port
max_body_mb: 50              # largest accepted mail (incl. attachments)
max_clock_skew_seconds: 300  # allowed time difference to MailRouter
max_parallel_jobs: 4         # commands running at the same time
keep_jobs_days: 14           # job folders older than this are deleted
logging:
  file: executor.log
  level: INFO                # DEBUG (very detailed), INFO (normal), WARNING, ERROR, CRITICAL (only serious errors)
  max_size_mb: 5             # start a new file at this size (0 = never rotate)
  keep: 5                    # old files kept (executor.log.1 … .5), older ones are deleted
```

When `executor.log` reaches `max_size_mb`, it is renamed to `executor.log.1` (the previous `.1` becomes `.2`,
and so on) and a new file is started; the oldest file beyond `keep` is deleted. So the log never takes more
than about `max_size_mb × (keep + 1)`. Changes apply after `python -m executor service restart`.

### Port

To change the port later:

```powershell
.\.venv\Scripts\python.exe -m executor set-port 8443
.\.venv\Scripts\python.exe -m executor service restart
```

`set-port` changes `config.yaml` (comments are kept) and moves the firewall rule created by the installer. Then
change the URL of this executor in every MailRouter that uses it: `https://host:8443` (without `:port` = 443).

### Commands

The commands MailRouter may start. MailRouter only sends the **name** – what runs is defined here.

```yaml
commands:
  ticket-import:
    run: ["C:\\Tools\\Ticket\\import.exe", "--file", "{eml}", "--queue", "{param:queue}"]
    cwd: C:\Tools\Ticket
    timeout: 120          # seconds; then the process and its children are killed
    wait: true            # MailRouter waits: exit code ≠ 0 → the rule fails, the mail goes to the error folder
  archive:
    powershell: scripts\archive.ps1          # relative to the data folder
    args: ["-Eml", "{eml}", "-Json", "{json}", "-Sender", "{sender}"]
    wait: false           # answer at once, run in the background (always counts as success in MailRouter)
```

- `run:` is a list – program and arguments – and is started **without a shell**. Write `\\` for a backslash
  inside `"…"`. `powershell:` is a short form for a PowerShell script (`-NoProfile -ExecutionPolicy Bypass -File`).
- With `powershell:` every argument is passed in double quotes, and each `"-Name", "{value}"` pair in `args` is
  bound as `-Name:value`. So a value arrives verbatim even if it contains spaces, quotes, `$`, `;` or looks
  like a parameter itself (a subject `-Force` or `--`). Declare the script's parameters as `[string]`
  (`param([string]$Sender)`) so PowerShell does not convert values like `00123`; pass mail values by name,
  not as positional arguments.
- Placeholders in the arguments: `{eml}` (path of the mail file) `{json}` (path of `mail.json`) `{job_dir}`
  `{job_id}` `{client}` `{command}` `{subject}` `{sender}` `{sender_name}` `{rule}` `{mailbox}` `{received}`
  `{message_id}` `{link}` `{message}` `{param:NAME}` (values from the MailRouter rule, see below).
- The same values are set as environment variables: `MRX_EML`, `MRX_JSON`, `MRX_SUBJECT`, … `MRX_PARAM_<NAME>`.
- `mail.json` contains everything: mail data (sender, subject, text, received, link …), the rule parameters and the
  path of the `.eml`. Scripts are usually easiest with `{json}` / `{eml}` only.
- Batch files (`.bat`, `.cmd`) and `cmd.exe` may only get `{eml}`, `{json}`, `{job_dir}`, `{job_id}` – `cmd.exe`
  would interpret characters like `&` or `|` in a subject as commands. Read the values from `mail.json` there,
  or use PowerShell.
- The command runs under the service account (LocalSystem or `-User`), without a desktop – no windows, no prompts.

Example script (the included `scripts\save-mail.ps1` works the same way and copies the mail to
`C:\ProgramData\MailRouterExecutor\inbox`):

```powershell
param([string]$Eml, [string]$Json)
$data = Get-Content -Raw -Encoding UTF8 $Json | ConvertFrom-Json
# $data.mail.subject, $data.mail.sender, $data.mail.body, $data.params.queue …
Copy-Item $Eml "D:\Mails\$($data.job_id).eml"
Write-Output "saved mail '$($data.mail.subject)'"     # shows up in MailRouter's result / stdout.txt
exit 0                                                 # ≠ 0 = error in MailRouter
```

### PowerShell template with mail functions

`scripts\mail-template.ps1` is a starting point for your own scripts. It reads the mail (the `.eml`,
including attachments) and the parameters, so you only write your logic at the end. Copy it under a new name –
the template itself is replaced by every update (`init` / `install.ps1`).

```powershell
Copy-Item C:\ProgramData\MailRouterExecutor\scripts\mail-template.ps1 C:\ProgramData\MailRouterExecutor\scripts\invoice-import.ps1
```

```yaml
commands:
  invoice-import:
    powershell: scripts/invoice-import.ps1
    args: ["-Eml", "{eml}", "-Json", "{json}"]    # optional – all values also arrive as MRX_* variables
    timeout: 120
```

What the script offers (each function has examples in the source):

| | |
|---|---|
| `$Mail` | the mail: `.From` `.To` `.Cc` `.ReplyTo` (`.Name` / `.Address`), `.Subject`, `.Date`, `.TextBody`, `.HtmlBody`, `.Headers`, `.Attachments` |
| `$MailParams`, `Get-MailParam` | the `params` of the MailRouter rule (and extra script arguments) |
| `$Eml` `$Json` `$JobDir` `$Subject` `$Sender` `$Rule` … | all values the executor passes |
| `Get-MailSender`, `Get-MailRecipient`, `Get-MailSubject`, `Get-MailBody [-Html]`, `Get-MailHeader` | read the mail |
| `Get-MailAttachment` | attachments, filtered by name / type / size, without inline images, from attached mails |
| `Save-MailAttachment` | save attachments to a folder (safe file names, rename / overwrite / skip) |
| `Test-MailContent`, `Find-MailContent` | search subject, body, headers, addresses, attachment names – regex, `-Wildcard` or `-SimpleMatch`; `Find-…` returns what was found (e.g. an order number) |
| `Test-MailHeader` | check a header (`X-Priority`, `Auto-Submitted`, `List-Id` …) |
| `Get-SafeFileName`, `Write-Log` | file names from any text; output lines for `stdout.txt` / MailRouter |

Example – save the PDFs of invoices into the folder given by the rule parameter `target`:

```powershell
if (Test-MailContent 'invoice|rechnung' -In Subject, AttachmentNames) {
    $files = Get-MailAttachment '*.pdf' -ExcludeInline | Save-MailAttachment (Get-MailParam 'target' 'D:\Invoices')
    Write-Log "saved: $(($files | ForEach-Object Name) -join ', ')"
}
```

Try it by hand with any saved mail – no MailRouter needed:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\invoice-import.ps1 -Eml C:\Temp\test.eml -target D:\Temp\out
```

Without the `.eml` (rule with `send_eml: false`) `$Mail` holds only what `mail.json` has: sender, subject, text –
no attachments and headers. The parser handles the usual MIME forms itself (multipart, base64,
quoted-printable, encoded and RFC 2231 file names, charsets); Outlook's `winmail.dat` (TNEF) is passed on as an
attachment, not unpacked.

### Clients (MailRouter instances)

Every MailRouter instance that may call this executor is a *client* with its own id and secret:

```powershell
.\.venv\Scripts\python.exe -m executor add-client mailrouter-prod                          # may run all commands
.\.venv\Scripts\python.exe -m executor add-client mailrouter-test --commands save-mail     # only these commands
.\.venv\Scripts\python.exe -m executor service restart
```

`add-client` writes the client into `config.yaml` and prints the block MailRouter needs (url, client id, secret,
fingerprint) – keep it for the next section; the secret is not shown again (it stays readable in `config.yaml`).

```yaml
clients:
  mailrouter-prod:
    secret: "…"                 # 256 bit, random
    commands: ["*"]             # or a list of command names
    allow_inline: false         # true = this client may send its own command line instead of a name (not recommended)
```

### Access list (`access.txt`)

Only addresses listed here may connect at all – everything else is disconnected before TLS. Same format as
MailRouter's access list; changes apply within a few seconds, no restart:

```
enabled: yes
203.0.113.10              # MailRouter server (its outgoing address as seen by this machine)
mailrouter.example.com    # or its DNS name – resolved regularly, dynamic addresses work
10.20.0.0/16              # or a whole network
```

Behind NAT the executor sees the address MailRouter's connections come *from* – if unsure, look for
“refused (not in access.txt)” in `executor.log`, it names the address.

## Adding an executor to MailRouter – step by step

Example: a new executor on `fileserver.example.com`, MailRouter (3.7 or newer) runs in Docker; its connections
arrive from `203.0.113.10`.

**On the Windows machine** (PowerShell as administrator, in `C:\Program Files\MailRouterExecutor`):

1. Install Python and the executor as described under [Installation](#installation).
2. Define the command(s) in `C:\ProgramData\MailRouterExecutor\config.yaml` under `commands:`, e.g.
   `ticket-import`, and check with `.\.venv\Scripts\python.exe -m executor check`.
3. Authorise the MailRouter instance and copy the printed block:
   `.\.venv\Scripts\python.exe -m executor add-client mailrouter-prod --commands ticket-import`
4. Add `203.0.113.10` (or MailRouter's DNS name) to `C:\ProgramData\MailRouterExecutor\access.txt`.
5. `.\.venv\Scripts\python.exe -m executor service restart`

**In MailRouter** (web UI, as administrator):

6. **App-Settings → Executors → + New executor**. Paste the block from step 3 into *Fill in from add-client* –
   name, URL, client id, secret and fingerprint are filled in. Adjust the **name** if you like (e.g. `fileserver`):
   rules choose the executor by it. With another port the URL is `https://fileserver.example.com:8443`.
7. **Test connection** – checks the network path, TLS and fingerprint, `access.txt`, client id / secret and the
   clocks, and lists the commands this MailRouter may run. **Save** – applies at once, no restart.
   Every further executor is another *+ New executor*.
8. In a rule choose the action **executor**, *Executor* `fileserver` and *Executor command* `ticket-import`.
   Values for `{param:NAME}` go into the rule's Extra JSON; MailRouter placeholders are filled in:

   ```json
   {"params": {"queue": "{searchregex1}"}}
   ```

   Named groups of the rule's *search regex* (MailRouter 3.14.0 or later) arrive without Extra JSON: `(?P<pid>…)`
   becomes `{param:regex-pid}` (environment variable `MRX_PARAM_REGEX_PID`), e.g.
   `run: ["powershell.exe", "-File", "C:\\Scripts\\event.ps1", "-ProcessId", "{param:regex-pid}"]`.
   `{"send_eml": false}` sends only the mail data without the `.eml` file.
9. Send a test mail. The result (`exit 0 (job …)` or the error) is in MailRouter's processed mails / log; on the
   executor in `executor.log` and the job folder.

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
    timeout: 120                             # seconds MailRouter waits for a command (default 120)
```

Entries from `config.yaml` are shown read-only on the Executors page; a web entry with the same name replaces one.
</details>

One executor can serve several MailRouter instances (one client each); one MailRouter can use several executors.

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
| service account | `.\install.ps1 -User "…"` again | (done by the script) | – |
| longer-running command | `timeout:` of the command | yes | raise the executor's *timeout* there too |

`python -m executor service restart` restarts the service; `service status` shows whether it runs.

## Updates, Python, certificate, uninstall

**Update the executor** – fetch the new version (`git pull` in the program folder, or unpack the new ZIP over it and
run `Unblock-File` again), then run `.\install.ps1 -PythonVersion 3.14` again. It keeps `config.yaml`,
`access.txt`, the certificate and the jobs, updates the packages and reinstalls the service.

**Update Python** – bugfix releases (3.14.7 → 3.14.8): just install them, nothing else to do. New version
(3.14 → 3.15): install it for all users, then `.\install.ps1 -PythonVersion 3.15` – the script notices that `.venv`
belongs to the old version and creates it again. Uninstall the old Python only afterwards.

**Renew the certificate** (valid 10 years; e.g. after the key may have leaked): stop the service, delete
`C:\ProgramData\MailRouterExecutor\tls\executor.crt` and `executor.key`, run
`.\.venv\Scripts\python.exe -m executor init` (creates a new certificate, keeps everything else and prints the new
fingerprint), start the service and enter the new fingerprint in every MailRouter that uses this executor
(*Edit* → fingerprint, or *Read from server*). Do **not** use `init --force` for this – it also replaces
`config.yaml`.

**Uninstall:**

```powershell
.\.venv\Scripts\python.exe -m executor service remove      # service and firewall rule
```

Then delete `C:\Program Files\MailRouterExecutor` and – with clients, secrets and jobs – `C:\ProgramData\MailRouterExecutor`.

## Troubleshooting

The error appears with the mail in MailRouter (error folder, processed mails, log). On the executor see
`C:\ProgramData\MailRouterExecutor\executor.log` and the Windows event log
(*Windows Logs → Application*: start, stop, crashes of the service).

| Message in MailRouter | Cause |
|---|---|
| `not reachable` / connection refused or reset | port / firewall / routing, the service is not running, or MailRouter's address is missing in `access.txt` (`executor.log`: “refused (not in access.txt)” with the address) |
| `TLS check failed` | fingerprint in MailRouter wrong, or the certificate was renewed |
| `not authorised` | client id / secret do not match, the service was not restarted after `add-client`, or the clocks differ by more than 5 minutes (`executor.log` names the reason) |
| `answered 403` / `404` | the client may not run this command / the command does not exist on the executor |
| `exit code N` | the command itself failed – `stderr` is in the message and in the job folder |
| `timeout` | the command ran longer than its `timeout:` |

| On the executor | Cause |
|---|---|
| service does not start | `executor.log` / event log; often: port already in use (another program on 443 → `set-port`), `config.yaml` invalid (`check`), Python removed or installed for one user only (→ install for all users, run `install.ps1` again) |
| `install.ps1` cannot be run | ZIP not unblocked (`Unblock-File`) or execution policy (`powershell -ExecutionPolicy Bypass -File .\install.ps1`) |
| command works by hand but not from the service | it runs as LocalSystem / the service account: other user profile, no mapped drives (use `\\server\share`), no desktop; give the account the rights or use `-User` |

Test the connection from any Windows machine with the project (shows the commands this client may run):

```powershell
.\.venv\Scripts\python.exe -m executor test --url https://fileserver.example.com --client mailrouter-prod --secret … --fingerprint …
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
| **Command allow list** | MailRouter only sends a *command name*; the command line is defined here. Per client you can restrict the allowed commands. Own command lines (`inline`) only with `allow_inline: true` for that client. |
| **No shell** | Programs are started with an argument list, never through `cmd.exe`, so text from a mail (`{subject}` …) cannot inject commands. Batch files only get paths, not mail text – such a config is refused. |
| **Protected folders** | The data folder (secrets, TLS key) is restricted to Administrators, SYSTEM and the service account; the program folder belongs in `C:\Program Files` (only administrators can change it). |

Size limit (default 50 MB per request), timeout per command (the whole process tree is killed), at most
`max_parallel_jobs` commands at the same time.

## Command line

```powershell
python -m executor init [--name HOST …] [--port N]   # data folder, config, access list, certificate (keeps existing files)
python -m executor add-client NAME [--commands a,b]  # authorise a MailRouter instance
python -m executor check                             # validate config.yaml, show commands, clients, fingerprint, access list
python -m executor fingerprint                       # SHA-256 fingerprint of the certificate
python -m executor set-port N                        # change the HTTPS port (config.yaml + firewall rule)
python -m executor run                               # in the foreground for tests (Ctrl+C stops) – stop the service first
python -m executor test --url https://host --client NAME --secret … --fingerprint … [--command NAME --param k=v]
python -m executor service install|remove|start|stop|restart|status
```

`--data <folder>` (or the environment variable `MRX_DATA`) selects another data folder.

## Protocol

`POST /v1/ping` (connection test) and `POST /v1/execute`, JSON body
`{"command": "name", "params": {…}, "mail": {…}, "eml": "<base64>"}`, headers `X-MRX-Client`, `X-MRX-Timestamp`,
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
