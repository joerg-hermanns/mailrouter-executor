"""mailtool.py (the mail reader of the bash template) and scripts/mail-template.sh.

The same awkward mails as for the PowerShell template (test_mail_template.py). The bash tests need bash 4+:
/bin/bash on Linux, Git Bash on Windows (skipped if there is none).
"""
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).parent))

from executor import mailtool  # noqa: E402
from test_mail_template import PDF, PNG, RAW_MAIL, SUBJECT, TEXT, XML, complex_mail  # noqa: E402

TEMPLATE = ROOT / "executor" / "templates" / "mail-template.sh"


def tool(capsys, eml: Path | str, *args: str, json_path: str = "") -> tuple[int, str]:
    rc = mailtool.main(["--eml", str(eml), "--json", json_path, *args])
    return rc, capsys.readouterr().out


def lines(capsys, eml, *args, **kw) -> list[str]:
    rc, out = tool(capsys, eml, *args, **kw)
    assert rc == 0, out
    return out.splitlines()


@pytest.fixture
def eml(tmp_path):
    p = tmp_path / "mail.eml"
    p.write_bytes(complex_mail())
    return p


def test_reading(capsys, eml):
    assert lines(capsys, eml, "subject") == [SUBJECT]
    assert lines(capsys, eml, "from") == ["Müller, Jörg <jm@example.com>"]
    assert lines(capsys, eml, "from", "--address") == ["jm@example.com"]
    assert lines(capsys, eml, "recipients", "--type", "to", "--address") == ["invoices@example.com", "aerger@example.net"]
    assert lines(capsys, eml, "recipients") == ["invoices@example.com", "Ärger Äbteilung <aerger@example.net>",
                                                "cc1@example.com"]
    assert lines(capsys, eml, "date") == ["2026-12-08T14:30:00+01:00"]
    assert lines(capsys, eml, "message-id") == ["<abc.123@example.com>"]
    assert tool(capsys, eml, "body")[1] == TEXT
    assert "Hallo J&ouml;rg" in tool(capsys, eml, "body", "--html")[1]
    assert lines(capsys, eml, "header", "x-priority") == ["1 (Highest)"]
    assert tool(capsys, eml, "header", "X-Nothing")[0] == 1
    assert lines(capsys, eml, "headers", "X-*") == ["X-Mailer: Test Mailer 1.0", "X-Priority: 1 (Highest)"]


def test_attachments_and_saving(capsys, eml, tmp_path):
    rows = [r.split("\t") for r in lines(capsys, eml, "attachments")]
    assert [r[0] for r in rows] == ["logo.png", "Rechnung März 2026.pdf", "daten.xml",
                                    "Weitergeleitet: Lieferschein.eml", "..\\..\\evil.txt", "foto.png"]
    assert rows[0][3] == "yes" and rows[5][3] == "no" and rows[1][1:3] == ["application/pdf", str(len(PDF))]
    assert lines(capsys, eml, "attachments", "--name", "*.PDF", "--name", "*.xml") == [
        "Rechnung März 2026.pdf\tapplication/pdf\t%d\tno" % len(PDF), "daten.xml\tapplication/xml\t%d\tno" % len(XML)]
    assert [r.split("\t")[0] for r in lines(capsys, eml, "attachments", "--type", "image/*", "--exclude-inline")] == ["foto.png"]
    info = json.loads(tool(capsys, eml, "attachments", "--embedded", "--json")[1])
    assert {"name": "inner.txt", "embedded_in": "Weitergeleitet: Lieferschein"}.items() <= next(
        i for i in info if i["name"] == "inner.txt").items()

    out = tmp_path / "saved"
    saved = [Path(p).name for p in lines(capsys, eml, "save", str(out), "--exclude-inline")]
    assert saved == ["Rechnung März 2026.pdf", "daten.xml", "Weitergeleitet_ Lieferschein.eml", ".._.._evil.txt",
                     "foto.png"]
    assert (out / "Rechnung März 2026.pdf").read_bytes() == PDF and (out / "foto.png").read_bytes() == PNG
    assert (out / "daten.xml").read_bytes() == XML
    assert not (tmp_path / "evil.txt").exists()
    again = [Path(p).name for p in lines(capsys, eml, "save", str(out), "--name", "*.pdf")]
    assert again == ["Rechnung März 2026 (2).pdf"]
    assert lines(capsys, eml, "save", str(out), "--name", "*.xml", "--if-exists", "skip") == []
    assert [Path(p).name for p in lines(capsys, eml, "save", str(out), "--name", "*.xml", "--filename", "CON")] == ["_CON"]
    inner = out / "Weitergeleitet_ Lieferschein.eml"
    assert lines(capsys, inner, "attachments")[0].startswith("inner.txt\t")      # saved mail is readable again


def test_searching(capsys, eml):
    def ok(*a):
        return tool(capsys, eml, "test", *a)[0] == 0
    assert ok(r"rechnung\s+nr\.\s+\d+", "--in", "subject") and not ok("nothing-like-this")
    assert ok("*größe*", "--wildcard", "--in", "subject") and ok("*total:*eur*", "--wildcard", "--in", "body")
    assert ok("TOTAL:", "--fixed") and not ok("TOTAL:", "--fixed", "--case-sensitive")
    assert ok("rechnung", "ticket", "--all") and not ok("rechnung", "nothing-like-this", "--all")
    assert ok("X-Mailer: Test*", "--wildcard", "--in", "headers") and ok(r"\.pdf$", "--in", "attachment-names")
    assert ok(r"example\.com", "--in", "from") and ok("aerger", "--in", "recipients") and ok("all", "--in", "all")
    assert lines(capsys, eml, "find", r"Ticket\s*#?(?<nr>\d+)", "--group", "nr", "--first") == ["998877"]
    assert lines(capsys, eml, "find", r"Total:\s*(?<sum>[\d.,]+)\s*EUR", "--group", "sum") == ["1.234,56"]
    assert tool(capsys, eml, "find", "nothing-like-this")[0] == 1
    assert tool(capsys, eml, "find", "x", "--group", "nope")[0] == 2
    assert tool(capsys, eml, "test", "x", "--in", "nonsense")[0] == 2
    assert lines(capsys, eml, "safe-name", "RE: a/b\\c?*.. ") == ["RE_ a_b_c__"]


def test_raw_mail(capsys, tmp_path):
    p = tmp_path / "raw.eml"
    p.write_bytes(RAW_MAIL)
    assert lines(capsys, p, "subject") == ["Größe 8-bit UTF-8 äö"]
    assert lines(capsys, p, "from") == ["Jörg Grüßer <jg@example.com>"]
    assert lines(capsys, p, "recipients") == []
    assert tool(capsys, p, "body")[1] == "Grüße aus Köln, a soft break."
    assert lines(capsys, p, "date") == ["2026-12-08T09:05:00+00:00"]
    rows = [r.split("\t") for r in lines(capsys, p, "attachments")]
    assert [r[0] for r in rows] == ["Große Datei.dat", "Übersicht.pdf", "attachment-3.zip"]
    out = tmp_path / "o"
    lines(capsys, p, "save", str(out))
    assert (out / "Große Datei.dat").read_bytes() == bytes(range(9))
    assert (out / "Übersicht.pdf").read_bytes() == b"%PDF-1.4\n"
    assert (out / "attachment-3.zip").read_bytes() == base64.b64decode("UEsDBA==")


def test_metadata_only(capsys, tmp_path):
    j = tmp_path / "mail.json"
    j.write_text(json.dumps({"mail": {"subject": "Nur Metadaten", "sender": "a@example.com", "sender_name": "Anna",
                                      "received": "2026-12-08T10:00:00Z",
                                      "body": "<html><body><p>Hallo &amp; tsch&uuml;ss</p></body></html>"}}),
                 encoding="utf-8")
    assert lines(capsys, "", "subject", json_path=str(j)) == ["Nur Metadaten"]
    assert lines(capsys, "", "from", json_path=str(j)) == ["Anna <a@example.com>"]
    assert tool(capsys, "", "body", json_path=str(j))[1] == "Hallo & tschüss"
    assert lines(capsys, "", "date", json_path=str(j)) == ["2026-12-08T10:00:00+00:00"]
    assert lines(capsys, "", "attachments", json_path=str(j)) == []


# ------------------------------------------------------------------------------------------- bash template
def find_bash() -> str | None:
    if os.name != "nt":
        return "/bin/bash" if Path("/bin/bash").exists() else shutil.which("bash")
    git = shutil.which("git")                      # Git Bash, not the WSL launcher in System32
    for base in ([Path(git).resolve().parents[1]] if git else []) + [Path(r"C:\Program Files\Git")]:
        if (base / "bin" / "bash.exe").exists():
            return str(base / "bin" / "bash.exe")
    return None


BASH = find_bash()
needs_bash = pytest.mark.skipif(BASH is None, reason="no bash found")

BASH_LOGIC = r"""
o="$JOB_DIR/out"; mkdir -p "$o"
mail_subject > "$o/subject"
mail_sender > "$o/from"
mail_sender --address > "$o/fromAddr"
mail_recipients --type to --address > "$o/to"
mail_body > "$o/text"
mail_header Message-ID > "$o/msgid"
mail_headers 'X-*' > "$o/xheaders"
mail_date > "$o/date"
mail_attachments | cut -f1 > "$o/attachments"
mail_attachments --name '*.PDF' --name '*.xml' | cut -f1 > "$o/pdfs"
mail_save_attachments "$JOB_DIR/saved" --exclude-inline > "$o/saved"
count=$(mail_attachments --exclude-inline | wc -l)
echo "$count" > "$o/count"
t() { if "$@"; then echo yes; else echo no; fi; }
{
  t mail_test 'rechnung\s+nr\.\s+\d+' --in subject
  t mail_test 'nothing-like-this'
  t mail_test '*Größe*' --wildcard --in subject
  t mail_test 'TOTAL:' --fixed --case-sensitive
  t mail_test rechnung ticket --all
  t mail_test 'X-Mailer: Test*' --wildcard --in headers
} > "$o/tests"
ticket="$(mail_find 'Ticket\s*#?(?<nr>\d+)' --group nr --first)" || ticket=none
echo "$ticket" > "$o/ticket"
missing="$(mail_find 'nothing-like-this' --first)" || missing=none
echo "$missing" > "$o/missing"
{ mail_param queue default; mail_param missing default; mail_param extra; mail_param flag; mail_param target; } > "$o/params"
safe_filename 'RE: a/b\c?*.. ' > "$o/safe"
printf '%s|%s|%s\n' "$JOB_ID" "$RULE" "$SUBJECT" > "$o/vars"
exit 0
"""


def make_bash_script(tmp_path: Path, logic: str = BASH_LOGIC) -> Path:
    src = TEMPLATE.read_text(encoding="utf-8")
    start, end = src.index("# >>> YOUR LOGIC"), src.index("# <<< END OF YOUR LOGIC")
    script = tmp_path / "test-template.sh"
    script.write_bytes((src[:start] + logic + src[end:]).encode("utf-8"))
    return script


def run_bash(script: Path, *args: str, env: dict, cwd: Path) -> subprocess.CompletedProcess:
    full = {k: v for k, v in os.environ.items() if not k.startswith("MRX_")}
    full.update({"MRX_PYTHON": sys.executable, "MRX_MAILTOOL": str(ROOT / "executor" / "mailtool.py"),
                 "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "MSYS_NO_PATHCONV": "1"})
    full.update(env)
    return subprocess.run([BASH, str(script), *args], capture_output=True, cwd=cwd, env=full, timeout=120)


def read(o: Path, name: str) -> str:
    return (o / name).read_text(encoding="utf-8").replace("\r\n", "\n").rstrip("\n")


@needs_bash
def test_bash_template(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    eml = job / "mail.eml"
    eml.write_bytes(complex_mail())
    proc = run_bash(make_bash_script(tmp_path), "--target", "/srv/x", "--extra=a b -c", "--flag", cwd=job,
                    env={"MRX_EML": str(eml), "MRX_JOB_DIR": str(job), "MRX_JOB_ID": "J1", "MRX_RULE": "R1",
                         "MRX_SUBJECT": SUBJECT, "MRX_PARAM_QUEUE": "support"})
    o = job / "out"
    assert proc.returncode == 0 and o.exists(), proc.stdout.decode("utf-8", "replace") + proc.stderr.decode("utf-8", "replace")
    assert read(o, "subject") == SUBJECT
    assert read(o, "from") == "Müller, Jörg <jm@example.com>" and read(o, "fromAddr") == "jm@example.com"
    assert read(o, "to").split("\n") == ["invoices@example.com", "aerger@example.net"]
    assert read(o, "text") == TEXT.rstrip("\n")
    assert read(o, "msgid") == "<abc.123@example.com>"
    assert read(o, "xheaders").split("\n") == ["X-Mailer: Test Mailer 1.0", "X-Priority: 1 (Highest)"]
    assert read(o, "date") == "2026-12-08T14:30:00+01:00"
    assert read(o, "attachments").split("\n")[:2] == ["logo.png", "Rechnung März 2026.pdf"]
    assert read(o, "pdfs").split("\n") == ["Rechnung März 2026.pdf", "daten.xml"]
    assert (job / "saved" / "Rechnung März 2026.pdf").read_bytes() == PDF
    assert read(o, "count") == "5"
    assert read(o, "tests").split("\n") == ["yes", "no", "yes", "no", "yes", "yes"]
    assert read(o, "ticket") == "998877" and read(o, "missing") == "none"
    assert read(o, "params").split("\n") == ["support", "default", "a b -c", "true", "/srv/x"]
    assert read(o, "safe") == "RE_ a_b_c__"
    assert read(o, "vars") == f"J1|R1|{SUBJECT}"


@needs_bash
def test_bash_template_unchanged_and_failure(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    eml = job / "mail.eml"
    eml.write_bytes(complex_mail())
    proc = run_bash(TEMPLATE, "--eml", str(eml), cwd=job, env={"MRX_RULE": "R1"})
    out = proc.stdout.decode("utf-8")
    assert proc.returncode == 0, out + proc.stderr.decode("utf-8", "replace")
    assert f"[INFO] Mail '{SUBJECT}' from Müller, Jörg <jm@example.com>, 6 attachment(s), rule 'R1'" in out

    failing = make_bash_script(tmp_path, 'mail_find "nothing-like-this" --first >/dev/null\nexit 0\n')
    proc = run_bash(failing, "--eml", str(eml), cwd=job, env={})
    assert proc.returncode == 1 and b"[ERROR] failed in line" in proc.stderr

    proc = run_bash(TEMPLATE, cwd=job, env={})                        # no mail at all: warning, still runs
    assert proc.returncode == 0 and b"no .eml received" in proc.stdout


@pytest.mark.skipif(os.name == "nt", reason="bash: commands of the executor are for Linux")
def test_bash_command_through_the_executor(tmp_path):
    import threading
    from test_executor import SECRET, write_config
    from executor import security as sec
    from executor.client import call
    from executor.server import ExecutorServer

    cfg = write_config(tmp_path, {"tpl": {"bash": str(TEMPLATE), "args": ["--target", "{param:queue}"],
                                          "timeout": 60}})
    srv = ExecutorServer(cfg)
    srv.access.background = False
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"https://127.0.0.1:{srv.server_address[1]}"
        payload = {"command": "tpl", "mail": {"subject": SUBJECT, "rule": "R1"}, "params": {"queue": "-x; rm -rf /"},
                   "eml": base64.b64encode(complex_mail()).decode()}
        status, data = call(url, "mr", SECRET, sec.cert_fingerprint(cfg.cert), "/v1/execute", payload)
        assert status == 200 and data["exit_code"] == 0, data
        assert f"Mail '{SUBJECT}' from Müller, Jörg <jm@example.com>, 6 attachment(s), rule 'R1'" in data["stdout"]
    finally:
        srv.shutdown()
        srv.server_close()


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()
