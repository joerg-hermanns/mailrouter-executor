# Commands and scripts

For everyone who defines commands in `config.yaml` and writes the scripts behind them. Installation, clients, the
access list and MailRouter's side are in the [README](../README.md).

**Contents:** [Defining commands](#defining-commands) · [Values a command gets](#values-a-command-gets) ·
[Rule parameters](#rule-parameters-from-mailrouter) · [Results](#exit-code-output-and-what-mailrouter-shows) ·
[PowerShell template](#powershell-template-with-mail-functions) · [Bash template](#bash-template-with-mail-functions) ·
[mailtool.py](#mailtoolpy--reading-mails-from-any-language) · [Testing by hand](#testing-a-script-by-hand)

`<data>` below is the data folder: `C:\ProgramData\MailRouterExecutor` on Windows, `/var/lib/mailrouter-executor` on
Linux. After changing `commands:` run `executor check` and restart the service (see
[README – running the executor commands](../README.md#running-the-executor-commands)).

## Defining commands

MailRouter only sends the **name** of a command; what runs is defined here, under `commands:` in `<data>/config.yaml`.
Names: letters, digits, `.` `_` `-`, at most 64 characters.

```yaml
commands:
  ticket-import:                           # a program with arguments
    run: ["C:\\Tools\\Ticket\\import.exe", "--file", "{eml}", "--queue", "{param:queue}"]
    cwd: C:\Tools\Ticket
    timeout: 120
  archive:                                 # a PowerShell script (Windows PowerShell, on Linux pwsh)
    powershell: scripts/archive.ps1        # relative paths: relative to the data folder
    args: ["-Eml", "{eml}", "-Json", "{json}", "-Sender", "{sender}"]
    wait: false
  invoice-import:                          # a bash script (Linux; on Windows if bash is in PATH)
    bash: scripts/invoice-import.sh
    args: ["--queue", "{param:queue}"]
    env: {TARGET: /srv/invoices}
```

| Key | Meaning | Default |
|---|---|---|
| `run:` | program and arguments as a **list**; started **without a shell**. In `"…"` write `\\` for a backslash. Without a full path the program is searched in the `PATH` of the service account (`check` points this out). | – |
| `powershell:` | script started as `powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File <script> <args>` (Linux: `pwsh -NoProfile -NonInteractive -File …`, needs PowerShell 7) | – |
| `bash:` | script started as `/bin/bash <script> <args>` (Windows: `bash` from `PATH`); no execute bit needed | – |
| `args:` | arguments for `powershell:` / `bash:` (a list) | none |
| `timeout:` | seconds (1 – 86400); then the command **and everything it started** is killed | **300** |
| `wait:` | `true`: MailRouter waits for the exit code · `false`: answer at once (HTTP 202), the command runs in the background and always counts as success in MailRouter | `true` |
| `cwd:` | working directory | the job folder |
| `env:` | extra environment variables (a mapping) | – |

One of `run:`, `powershell:`, `bash:` per command. Any value in `config.yaml` may use `${NAME}` for an
environment variable of the service (an unset variable is an error).

**Timeouts – two sides:** MailRouter waits for a `wait: true` command at most its executor *timeout* (default **120 s**,
5 – 3600, in *App-Settings → Executors*) plus 15 s. The executor's default `timeout:` is **300 s**. If the command runs
longer than MailRouter waits, MailRouter reports a failure while the command keeps running. Keep the command's
`timeout:` below MailRouter's, or raise MailRouter's executor timeout. Long jobs: `wait: false`.

**Parallel jobs:** at most `max_parallel_jobs` (default 4) commands run at the same time; further requests wait for a
free slot – that waiting counts against MailRouter's timeout too.

**How the arguments are passed:**

- No shell, no command line parsing: text from the mail (`{subject}` …) cannot run commands, whatever it contains.
- `bash:` / `run:` on Linux: every argument reaches the program exactly as it is – in a bash script always quote
  them (`"$1"`).
- `powershell:` on Windows: every argument is quoted, and each `"-Name", "{value}"` pair in `args:` is bound as
  `-Name:value`. A value therefore arrives verbatim even if it contains spaces, quotes, `$`, `;` or looks like a
  parameter itself (a subject `-Force` or `--`). Declare the script's parameters as `[string]`
  (`param([string]$Sender)`) so PowerShell does not convert values like `00123`, and pass mail values by name.
  This only applies to `powershell:` – `run: ["powershell.exe", "-File", …]` gets none of it, so use `powershell:`.
- **Batch files** (`.bat`, `.cmd`) and `cmd.exe` interpret `&`, `|`, `%` … in their arguments. They may only get
  `{eml}` `{json}` `{job_dir}` `{job_id}` `{client}` `{command}` – a config with mail text for them is refused – and
  get no mail-text `MRX_*` variables. Read the values from `mail.json`, or use PowerShell.

**Where commands run:** under the service account (Windows: LocalSystem or the `-User` account; Linux: the user
`mailrouter-executor`), without a desktop or terminal – no windows, no prompts, no mapped drives (use
`\\server\share`). Give that account the rights the command needs.

## Values a command gets

Every call gets its own **job folder** `<data>/jobs/<YYYY-MM-DD>/<job id>/` (deleted after `keep_jobs_days`):

| File | Content |
|---|---|
| `mail.eml` | the complete mail (MIME, with attachments) – missing if the rule sends no `.eml` (`{"send_eml": false}`) |
| `mail.json` | `{"job_id", "client", "command", "mail": {…}, "params": {…}, "eml": "<path or null>"}` |
| `stdout.txt` / `stderr.txt` | the command's output |
| `result.json` | `status` (`finished` / `timeout` / `failed`), `exit_code`, `seconds`, end of the output |

`mail` in `mail.json` holds what MailRouter sends: `rule`, `mailbox`, `id`, `internet_message_id`, `sender`,
`sender_name`, `subject`, `received`, `body` (the text), `has_attachments`, `link`, `message` (and `test: true` for
MailRouter's *Run test command*).

**Placeholders** in `run:` / `args:` and the **environment variables** with the same values:

| Placeholder | Variable | Value |
|---|---|---|
| `{eml}` | `MRX_EML` | path of `mail.eml` (empty without `.eml`) |
| `{json}` | `MRX_JSON` | path of `mail.json` |
| `{job_dir}` · `{job_id}` | `MRX_JOB_DIR` · `MRX_JOB_ID` | the job folder and its id |
| `{client}` · `{command}` | `MRX_CLIENT` · `MRX_COMMAND` | the calling MailRouter instance (client id) and the command name |
| `{subject}` · `{sender}` · `{sender_name}` | `MRX_SUBJECT` · `MRX_SENDER` · `MRX_SENDER_NAME` | subject, sender address and name |
| `{rule}` · `{mailbox}` | `MRX_RULE` · `MRX_MAILBOX` | name of the MailRouter rule, the mailbox the mail arrived in |
| `{received}` | `MRX_RECEIVED` | time received (ISO 8601) |
| `{message_id}` | `MRX_MESSAGE_ID` | Internet Message-ID of the mail |
| `{link}` | `MRX_LINK` | link to the mail in Outlook on the web |
| `{message}` | `MRX_MESSAGE` | the **Message** field of the rule's executor action (MailRouter placeholders already filled in) – a free text per rule, e.g. the text of a notification |
| `{param:NAME}` | `MRX_PARAM_<NAME>` | a rule parameter (below); in the variable name everything but letters, digits and `_` becomes `_`, upper case |

Also always set: `MRX_PYTHON` and `MRX_MAILTOOL` (Python and the mail tool of the executor, used by the bash template).
Missing values are empty strings. Batch files get only the path / id variables (see above). Scripts are usually
easiest with `{json}` / `{eml}` only – `mail.json` has everything.

## Rule parameters from MailRouter

`{param:NAME}` / `MRX_PARAM_<NAME>` come from the MailRouter rule:

- **Extra JSON** of the rule: `{"params": {"queue": "support", "customer": "{regex-customer}"}}` – MailRouter
  placeholders in the values are filled in first.
- **Named groups of the rule's search regex** (MailRouter 3.14 or later) arrive without Extra JSON: `(?P<pid>\d+)`
  becomes `{param:regex-pid}` (`MRX_PARAM_REGEX_PID`). Explicit `params` with the same name win. (The numbered
  `{searchregex1}` … were removed in MailRouter 3.27 – use named groups.)
- Parameter names: letters, digits, `.` `_` `-`, at most 64 characters – other names are refused (HTTP 400).

Example for an event id from the subject:

```yaml
  event:
    powershell: C:\Scripts\event.ps1
    args: ["-ProcessId", "{param:regex-pid}"]
```

## Exit code, output and what MailRouter shows

- **Exit code 0** = success. MailRouter notes `executor NAME: COMMAND exit 0 (job …)`; the output is *not* shown there.
- **Exit code ≠ 0, timeout or not started** = the rule fails in MailRouter (the mail goes to the error folder) unless
  *Ignore executor errors* is ticked in the rule. MailRouter shows the last 300 characters of `stderr` (or of `stdout`
  if `stderr` is empty) – so write a clear error message to `stderr` as the last line.
- The executor answers with the last 4000 bytes of `stdout` and `stderr`; everything is in `stdout.txt` / `stderr.txt`
  of the job folder, the start and the result in `executor.log`.
- `wait: false`: MailRouter notes `… started (job …)` at once; the result is only in the job folder and the log.

Example script (the included `scripts/save-mail.ps1` works the same way and copies the mail to `<data>\inbox`):

```powershell
param([string]$Eml, [string]$Json)
$data = Get-Content -Raw -Encoding UTF8 $Json | ConvertFrom-Json
# $data.mail.subject, $data.mail.sender, $data.mail.body, $data.mail.message, $data.params.queue …
Copy-Item $Eml "D:\Mails\$($data.job_id).eml"
Write-Output "saved mail '$($data.mail.subject)'"      # stdout.txt (MailRouter shows output only on errors)
exit 0                                                  # ≠ 0 = error in MailRouter
```

## PowerShell template with mail functions

`<data>\scripts\mail-template.ps1` is a starting point: it reads the mail (the `.eml`, including attachments) and the
parameters, so you only write your logic at the end – the place is marked `YOUR LOGIC`. Copy it under a new name:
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
| `$Mail` | the mail: `.From` `.Sender` `.To` `.Cc` `.Bcc` `.ReplyTo` (each `.Name` / `.Address`), `.Subject`, `.Date`, `.MessageId`, `.TextBody`, `.HtmlBody`, `.Headers`, `.Attachments`, `.HasEml` |
| `$Eml` `$Json` `$JobDir` `$JobId` `$Client` `$Command` `$Subject` `$Sender` `$SenderName` `$Rule` `$Mailbox` `$Received` `$MessageId` `$Link` `$Message` | the values the executor passes |
| `$MailParams`, `Get-MailParam NAME [DEFAULT]` | the `params` of the MailRouter rule and extra script arguments (`-Name value`; these win over rule params of the same name) |
| `Get-MailSender`, `Get-MailRecipient`, `Get-MailSubject`, `Get-MailBody [-Html]`, `Get-MailHeader` | read the mail |
| `Get-MailAttachment` | attachments, filtered by name / type / size, without inline images, also from attached mails |
| `Save-MailAttachment` | save attachments to a folder (safe file names, rename / overwrite / skip) |
| `Test-MailContent`, `Find-MailContent` | search subject, body, headers, addresses, attachment names – regex, `-Wildcard` or `-SimpleMatch`; `Find-…` returns what was found (e.g. an order number) |
| `Test-MailHeader` | check a header (`X-Priority`, `Auto-Submitted`, `List-Id` …) |
| `Read-MailFile PATH` | parse another `.eml` (e.g. an attached mail saved before) |
| `Get-SafeFileName`, `Write-Log` | file names from any text; output lines with time and level for `stdout.txt` |

Example – save the PDFs of invoices into the folder given by the rule parameter `target`:

```powershell
if (Test-MailContent 'invoice|rechnung' -In Subject, AttachmentNames) {
    $files = Get-MailAttachment '*.pdf' -ExcludeInline | Save-MailAttachment (Get-MailParam 'target' 'D:\Invoices')
    Write-Log "saved: $(($files | ForEach-Object Name) -join ', ')"
}
```

Without the `.eml` (rule with `send_eml: false`) `$Mail` holds only what `mail.json` has: sender, subject, text –
no attachments and headers (`$Mail.HasEml` is `$false`). The parser handles the usual MIME forms itself (multipart,
base64, quoted-printable, encoded and RFC 2231 file names, charsets); Outlook's `winmail.dat` (TNEF) is passed on as
an attachment, not unpacked.

## Bash template with mail functions

`<data>/scripts/mail-template.sh` is the counterpart for Linux: it collects the values and offers functions, you only
write your logic between `# >>> YOUR LOGIC` and `# <<< END OF YOUR LOGIC`. The mail itself is read by
`executor/mailtool.py` (Python standard library – MIME, attachments, encodings and file names are handled there, not in
bash). Copy it under a new name – the template is replaced by every `install.sh` run.

```bash
sudo cp /var/lib/mailrouter-executor/scripts/mail-template.sh /var/lib/mailrouter-executor/scripts/invoice-import.sh
sudo /opt/mailrouter-executor/.venv/bin/python -m executor check     # gives the new file to the service user
```

```yaml
commands:
  invoice-import:
    bash: scripts/invoice-import.sh
    args: ["--target", "/srv/invoices"]     # optional – extra parameters for mail_param (they win over rule params)
    timeout: 120
```

| | |
|---|---|
| `$EML` `$JSON` `$JOB_DIR` `$JOB_ID` `$CLIENT` `$COMMAND` `$SUBJECT` `$SENDER` `$SENDER_NAME` `$RULE` `$MAILBOX` `$RECEIVED` `$MESSAGE_ID` `$LINK` `$MESSAGE` | the values the executor passes |
| `mail_param NAME [DEFAULT]` | `--NAME VALUE` of the script call, else the rule parameter, else the default |
| `mail_subject`, `mail_sender [--address]`, `mail_recipients [--type to\|cc\|bcc\|all] [--address]`, `mail_reply_to`, `mail_date`, `mail_body [--html]`, `mail_header NAME`, `mail_headers [GLOB]` | read the mail |
| `mail_attachments` | one line per attachment: name, type, size, inline – filters `--name '*.pdf'` (repeatable), `--type 'image/*'`, `--exclude-inline`, `--embedded`, `--min-size BYTES`; `--json` for JSON |
| `mail_save_attachments DIR` | save attachments (same filters, safe file names, `--if-exists rename\|overwrite\|skip`, `--filename`), prints the saved paths |
| `mail_test PATTERN…` | exit code 0 if found – regex (default), `--wildcard` or `--fixed`, `--case-sensitive`, `--in subject,body,html,from,to,cc,recipients,headers,attachment-names,all` (default `subject,body`), `--all` (every pattern must match) |
| `mail_find PATTERN [--group NAME] [--first]` | prints what was found, e.g. an order number (same options as `mail_test`) |
| `safe_filename TEXT`, `log_info` / `log_warn` / `log_error` | file names from any text; output lines with time and level (`log_error` to `stderr`) |

Example – save the PDFs of invoices:

```bash
if mail_test 'invoice|rechnung' --in subject,attachment-names; then
    mapfile -t files < <(mail_save_attachments "$(mail_param target /srv/invoices)" --name '*.pdf' --exclude-inline)
    log_info "saved: ${files[*]}"
fi
```

The template needs bash 4+, stops at the first failing command (`set -Eeuo pipefail`) and logs the failing line.
Outside the service it finds the mail tool through `MRX_HOME` (default `/opt/mailrouter-executor`) – set it if the
program folder is elsewhere.

## mailtool.py – reading mails from any language

The tool behind the bash template can be used from any script:

```bash
python3 /opt/mailrouter-executor/executor/mailtool.py --eml mail.eml attachments --name '*.pdf' --json
python3 /opt/mailrouter-executor/executor/mailtool.py --help
```

Actions: `subject`, `from`, `recipients`, `reply-to`, `date`, `message-id`, `body`, `header NAME`, `headers [GLOB]`,
`attachments`, `save DIR`, `test PATTERN…`, `find PATTERN…`, `safe-name TEXT`. Without `--eml` / `--json` it uses
`MRX_EML` / `MRX_JSON`; without an `.eml` it answers from `mail.json`. Exit codes: **0** OK / found, **1** not found
(`test`, `find`, `header`), **2** error (invalid regex, unknown field, missing file).

## Testing a script by hand

No MailRouter needed – any saved mail (`.eml`, e.g. *Save as* in Outlook or the `mail.eml` of an earlier job) works:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\invoice-import.ps1 -Eml C:\Temp\test.eml -target D:\Temp\out
```

```bash
sudo -u mailrouter-executor bash /var/lib/mailrouter-executor/scripts/invoice-import.sh --eml /tmp/test.eml --target /tmp/out
```

On Linux run it as the service user, so the rights are the same as in the service. To test the whole path with
MailRouter, use *Run test command* on MailRouter's executor page or
`executor test --command NAME` ([reference](reference.md#command-line)).
