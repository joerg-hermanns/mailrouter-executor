"""Runs a command for one request ("job").

The server checks the request (signature, client, command) and hands it to `Runner.run`, which writes the
job folder, fills the placeholders, starts the program and – for wait: true – returns its result.

Every job gets its own folder  <work_dir>/<YYYY-MM-DD>/<job id>/  (job id = HHMMSS-<random>) with
    mail.eml     the complete mail as sent by MailRouter (MIME, with attachments) – if it was sent
    mail.json    job id, client, command, the mail data and the parameters of the rule
    stdout.txt / stderr.txt   the output of the program (the last 4000 bytes go back to MailRouter)
    result.json  status, exit code, duration – written when the job has ended (monitoring.py reads it)
Day folders older than keep_jobs_days are removed (`Runner.cleanup`). The job folder is the working
directory of the program unless the command sets cwd.

The command is started WITHOUT a shell (argument list), so text from the mail cannot inject commands.
Placeholders in the arguments: {eml} {json} {job_dir} {job_id} {client} {command} {subject} {sender}
{sender_name} {rule} {mailbox} {received} {message_id} {link} {message} {param:NAME}.
Each placeholder is replaced inside its argument; the result stays ONE argument whatever the mail contains.
Unknown parameters and missing values become "".
The same values are available as environment variables MRX_EML, MRX_JSON, MRX_JOB_DIR, … MRX_PARAM_<NAME>
(mail text only for non-batch programs, see config.parse_command), plus MRX_PYTHON / MRX_MAILTOOL for the
mail tool (mailtool.py) used by the script templates.

powershell: commands need extra care: with -File PowerShell binds the arguments itself, so "-Name", "value"
pairs are joined to "-Name:value" (bind_powershell_args) and on Windows every argument is quoted
explicitly (command_line). On timeout the whole process tree is killed, not only the started program.
"""
from __future__ import annotations

import base64
import binascii
import datetime as dt
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from .config import SAFE_PLACEHOLDERS, Command, _PH

log = logging.getLogger(__name__)
OUTPUT_TAIL = 4000                                         # bytes of stdout / stderr returned to MailRouter
MAILTOOL = Path(__file__).with_name("mailtool.py")
_PARAM_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")         # names of rule parameters ({param:NAME})
_PS_PARAM = re.compile(r"^-[A-Za-z_][A-Za-z0-9_]*$")       # "-Subject" in the args of a powershell: command


def quote_arg(arg: str) -> str:
    """One argument in double quotes by the Windows command line rules (CommandLineToArgvW / PowerShell -File):
    backslashes are doubled before a quote and at the end, the quote itself is escaped."""
    out, backslashes = ['"'], 0
    # backslashes are collected and written once it is known what follows them
    for ch in arg:
        if ch == "\\":
            backslashes += 1
            continue
        out.append("\\" * (backslashes * 2 + 1) + '"' if ch == '"' else "\\" * backslashes + ch)
        backslashes = 0
    out.append("\\" * (backslashes * 2) + '"')
    return "".join(out)


def bind_powershell_args(raw: list[str], filled: list[str]) -> list[str]:
    """Arguments of a powershell: script. "-Name", "value" becomes "-Name:value": with -File PowerShell would
    otherwise take a value that looks like a parameter ("-Force", "--", "-X:y" – e.g. a subject) for one, and
    the following parameters would get the wrong values. An empty value stays "-Name", "" (the colon form
    cannot express it). `raw` (from the config) decides what is a parameter name – never text from the mail."""
    out: list[str] = []
    i = 0
    while i < len(raw):
        # a parameter name followed by a value (not by the next parameter name, i.e. not a switch)
        if _PS_PARAM.match(raw[i]) and i + 1 < len(raw) and not _PS_PARAM.match(raw[i + 1]):
            value = filled[i + 1]
            out += [raw[i], ""] if value == "" else [f"{raw[i]}:{value}"]
            i += 2
        else:
            out.append(filled[i])
            i += 1
    return out


def command_line(cmd: Command, argv: list[str]) -> str | list[str]:
    """What Popen gets: for PowerShell on Windows one string with every argument in quotes, otherwise the list
    (Linux has no command line string – the arguments reach the program as they are).

    Windows passes a single command line string that the program splits itself. subprocess.list2cmdline only
    quotes arguments with spaces; quoting every argument (quote_arg) leaves powershell.exe no unquoted text
    of its own to interpret. Other programs get the list and Python's standard quoting."""
    return " ".join(quote_arg(a) for a in argv) if cmd.ps_args_at is not None and os.name == "nt" else argv


class JobError(Exception):
    """The request itself is not valid (400)."""


@dataclass
class JobResult:
    """What the server answers and what is stored in result.json."""

    job_id: str
    status: str                 # "finished" / "timeout" / "failed" (could not start) / "started" (wait: false)
    exit_code: int | None = None
    stdout: str = ""            # last OUTPUT_TAIL bytes
    stderr: str = ""
    seconds: float = 0.0

    def to_dict(self) -> dict:
        """As JSON object, without empty fields."""
        return {k: v for k, v in self.__dict__.items() if v not in (None, "")}


def _tail(path: Path) -> str:
    """The last OUTPUT_TAIL bytes of an output file as text ("" if it cannot be read)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - OUTPUT_TAIL))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _kill_tree(proc: subprocess.Popen) -> None:
    """The command and everything it started (Windows: taskkill /T, Linux: its own process group).

    Killing only the started process would leave e.g. the programs of a script running, and they would keep
    the job's output files open."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:                # already gone
        pass
    except OSError:                           # e.g. no permission for the group: at least the program itself
        proc.kill()


def _popen_options() -> dict:
    """Platform options for Popen: no console window on Windows (the service has no desktop)."""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {"start_new_session": True}            # own process group: a timeout ends the children too


class Runner:
    """Starts jobs; at most `max_parallel` programs run at the same time, further jobs wait for a slot.
    One instance per server; thread-safe (every request runs in its own thread)."""

    def __init__(self, work_dir: Path, max_parallel: int = 4, keep_days: int = 14):
        self.work_dir = Path(work_dir)
        self.keep_days = keep_days
        self.slots = threading.BoundedSemaphore(max_parallel)
        self._last_cleanup = 0.0
        self._running = 0                      # jobs started and not finished (also those waiting for a slot)
        self._running_lock = threading.Lock()

    @property
    def running(self) -> int:
        """Jobs started and not yet ended (for the monitoring channel "Jobs running")."""
        return self._running

    # ------------------------------------------------------------- prepare
    def prepare(self, client: str, cmd: Command, payload: dict) -> tuple[str, Path, list[str], dict]:
        """Creates the job folder with mail.eml / mail.json and fills the placeholders.

        `payload` is the request body: {"mail": {…}, "params": {…}, "eml": base64}. Returns
        (job id, job folder, argv, environment). Raises JobError for an invalid payload.
        """
        mail = payload.get("mail") or {}
        params = payload.get("params") or {}
        if not isinstance(mail, dict) or not isinstance(params, dict):
            raise JobError("'mail' and 'params' must be objects")
        for k in params:
            if not _PARAM_NAME.match(str(k)):
                raise JobError(f"invalid parameter name '{k}'")
        params = {str(k): "" if v is None else str(v) for k, v in params.items()}

        # time first: the job folders of a day sort chronologically (monitoring reads the newest first)
        job_id =dt.datetime.now().strftime("%H%M%S") + "-" + uuid.uuid4().hex[:10]
        job_dir = self.work_dir / dt.date.today().isoformat() / job_id
        job_dir.mkdir(parents=True)
        eml_path = job_dir / "mail.eml"
        if payload.get("eml"):
            try:
                eml_path.write_bytes(base64.b64decode(payload["eml"], validate=True))
            except (binascii.Error, ValueError) as exc:
                raise JobError(f"'eml' is not valid base64: {exc}") from exc
        json_path = job_dir / "mail.json"
        json_path.write_text(json.dumps({"job_id": job_id, "client": client, "command": cmd.name,
                                         "mail": mail, "params": params,
                                         "eml": str(eml_path) if eml_path.exists() else None},
                                        ensure_ascii=False, indent=2), encoding="utf-8")

        values = {
            "eml": str(eml_path) if eml_path.exists() else "", "json": str(json_path), "job_dir": str(job_dir),
            "job_id": job_id, "client": client, "command": cmd.name,
            "subject": mail.get("subject"), "sender": mail.get("sender"), "sender_name": mail.get("sender_name"),
            "rule": mail.get("rule"), "mailbox": mail.get("mailbox"), "received": mail.get("received"),
            "message_id": mail.get("internet_message_id"), "link": mail.get("link"),
            "message": mail.get("message"),
        }
        values = {k: "" if v is None else str(v) for k, v in values.items()}

        # a single pass with re.sub: a value that itself contains "{subject}" etc. is not replaced again
        def fill(arg: str) -> str:
            def sub(m: re.Match) -> str:
                key = m.group(1)
                if key.startswith("param:"):
                    return params.get(key[6:], "")
                return values.get(key, "")
            return _PH.sub(sub, arg)

        argv = [cmd.argv[0], *[fill(a) for a in cmd.argv[1:]]]       # the program is never filled
        if cmd.ps_args_at is not None:
            at = cmd.ps_args_at
            argv = argv[:at] + bind_powershell_args(cmd.argv[at:], argv[at:])
        env = dict(os.environ)
        env["MRX_PYTHON"] = sys.executable                     # for the mail tool of the script templates
        env["MRX_MAILTOOL"] = str(MAILTOOL)
        env.update(cmd.env)
        # batch files would expand %MRX_SUBJECT% as cmd.exe code – they only get the executor's own values
        for k, v in values.items():
            if k in SAFE_PLACEHOLDERS or not cmd.is_batch:
                env[f"MRX_{k.upper()}"] = v
        if not cmd.is_batch:
            for k, v in params.items():          # "my.param-1" -> MRX_PARAM_MY_PARAM_1
                env[f"MRX_PARAM_{re.sub(r'[^A-Za-z0-9_]', '_', k).upper()}"] = v
        return job_id, job_dir, argv, env

    # ----------------------------------------------------------------- run
    def _execute(self, job_id: str, job_dir: Path, cmd: Command, argv: list[str], env: dict) -> JobResult:
        """Runs the job and keeps the `running` counter (also while the job waits for a slot)."""
        with self._running_lock:
            self._running += 1
        try:
            return self._execute_counted(job_id, job_dir, cmd, argv, env)
        finally:
            with self._running_lock:
                self._running -= 1

    def _execute_counted(self, job_id: str, job_dir: Path, cmd: Command, argv: list[str], env: dict) -> JobResult:
        """Waits for a free slot, starts the program, waits up to cmd.timeout and writes result.json.
        Output goes straight into stdout.txt / stderr.txt (no pipes that could fill up and block)."""
        start = time.monotonic()
        out, err = job_dir / "stdout.txt", job_dir / "stderr.txt"
        result: JobResult
        with self.slots, open(out, "wb") as fo, open(err, "wb") as fe:
            line = command_line(cmd, argv)
            log.info("Job %s: start %s %s", job_id, cmd.name,
                     line if isinstance(line, str) else subprocess.list2cmdline(line))
            try:
                proc = subprocess.Popen(line, cwd=cmd.cwd or str(job_dir), env=env, stdin=subprocess.DEVNULL,
                                        stdout=fo, stderr=fe, **_popen_options())
            except OSError as exc:
                result = JobResult(job_id, "failed", None, "", f"could not start: {exc}",
                                   time.monotonic() - start)
            else:
                try:
                    code = proc.wait(timeout=cmd.timeout)
                    result = JobResult(job_id, "finished", code, seconds=time.monotonic() - start)
                except subprocess.TimeoutExpired:
                    _kill_tree(proc)
                    proc.wait(10)
                    result = JobResult(job_id, "timeout", proc.returncode, seconds=time.monotonic() - start)
        if result.status != "failed":
            result.stdout, result.stderr = _tail(out), _tail(err)
        (job_dir / "result.json").write_text(json.dumps(result.to_dict(), ensure_ascii=False, indent=2),
                                             encoding="utf-8")
        level = logging.INFO if result.status == "finished" and result.exit_code == 0 else logging.WARNING
        log.log(level, "Job %s: %s, exit code %s, %.1fs", job_id, result.status, result.exit_code, result.seconds)
        return result

    def run(self, client: str, cmd: Command, payload: dict) -> JobResult:
        """Prepares and runs one job. wait: true -> the final result; wait: false -> status "started" at once,
        the program runs in a background thread. Raises JobError for an invalid payload."""
        self.cleanup()
        job_id, job_dir, argv, env = self.prepare(client, cmd, payload)
        if cmd.wait:
            return self._execute(job_id, job_dir, cmd, argv, env)
        threading.Thread(target=self._safe_execute, args=(job_id, job_dir, cmd, argv, env),
                         name=f"job-{job_id}", daemon=True).start()
        return JobResult(job_id, "started")

    def _safe_execute(self, *args) -> None:
        try:
            self._execute(*args)
        except Exception:                            # background job: log, never crash the service
            log.exception("Job %s failed", args[0])

    # ------------------------------------------------------------- cleanup
    def cleanup(self) -> None:
        """Delete job folders older than keep_days (at most once an hour, called before each job).
        Only day folders named YYYY-MM-DD are touched; keep_days <= 0 keeps everything."""
        now = time.time()
        if now - self._last_cleanup < 3600 or self.keep_days <= 0:
            return
        self._last_cleanup = now
        limit = dt.date.today() - dt.timedelta(days=self.keep_days)
        if not self.work_dir.exists():
            return
        for d in self.work_dir.iterdir():
            try:
                if d.is_dir() and dt.date.fromisoformat(d.name) < limit:
                    shutil.rmtree(d, ignore_errors=True)
                    log.info("Removed old job folder %s", d.name)
            except ValueError:
                continue
