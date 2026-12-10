"""The PowerShell template (executor/templates/mail-template.ps1) against real, deliberately awkward mails.

The section "YOUR LOGIC" of the template is replaced by test code that writes what the functions return
into out.json; the test compares it with what Python's email package put into the mail.
"""
import base64
import hashlib
import json
import os
import subprocess
import sys
import time
from email.message import EmailMessage
from email.policy import SMTP
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "executor" / "templates" / "mail-template.ps1"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).parent))

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="needs Windows PowerShell")

PDF = b"%PDF-1.4\n" + bytes(range(256)) * 40 + b"\n%%EOF\n"
PNG = b"\x89PNG\r\n\x1a\n" + os.urandom(500)
XML = "<?xml version='1.0'?><r>Größe ü</r>".encode("utf-8")
SUBJECT = "Rechnung Nr. 4711 für März – Größe ü, a rather long subject that has to be folded into several lines"
TEXT = "Hallo Jörg,\nanbei die Rechnung Nr. 4711.\nTotal: 1.234,56 EUR\nTicket #998877\n"

TEST_LOGIC = r"""
$out = Join-Path $JobDir 'saved'
$r = [ordered]@{
    subject     = Get-MailSubject
    from        = "$(Get-MailSender)"
    fromAddr    = Get-MailSender -AddressOnly
    fromName    = (Get-MailSender).Name
    to          = @(Get-MailRecipient -Type To -AddressOnly)
    toNames     = @(Get-MailRecipient -Type To | ForEach-Object Name)
    cc          = @(Get-MailRecipient -Type Cc -AddressOnly)
    all         = @(Get-MailRecipient -AddressOnly)
    text        = Get-MailBody
    html        = Get-MailBody -Html
    msgId       = Get-MailHeader 'Message-ID'
    xHeaders    = @(Get-MailHeader 'X-*' | ForEach-Object { '{0}={1}' -f $_.Name, $_.Value })
    date        = $(if ($Mail.Date) { $Mail.Date.ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ss') } else { '' })
    attachments = @(Get-MailAttachment | ForEach-Object { [ordered]@{ name = $_.FileName; type = $_.ContentType; size = $_.Size
                    inline = $_.IsInline; mail = $_.IsMail; sha = ([BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash([byte[]]$_.Bytes)) -replace '-').ToLower() } })
    embedded    = @(Get-MailAttachment -IncludeEmbeddedMails | ForEach-Object { '{0}|{1}' -f $_.FileName, $_.EmbeddedIn })
    pdfs        = @(Get-MailAttachment '*.PDF', '*.xml' | ForEach-Object FileName)
    images      = @(Get-MailAttachment -ContentType 'image/*' -ExcludeInline | ForEach-Object FileName)
    saved       = @(Get-MailAttachment -ExcludeInline | Save-MailAttachment $out | ForEach-Object Name)
    saved2      = @(Save-MailAttachment $out | ForEach-Object Name)
    skipped     = @(Get-MailAttachment '*.xml' | Save-MailAttachment $out -IfExists Skip).Count
    renamed     = @(Get-MailAttachment '*.xml' | Save-MailAttachment $out -FileName 'CON' -IfExists Overwrite | ForEach-Object Name)
    savedFiles  = @(Get-ChildItem -LiteralPath $out | Sort-Object Name | ForEach-Object Name)
    reSubject   = Test-MailContent 'rechnung\s+nr\.\s+\d+' -In Subject
    reNo        = Test-MailContent 'nothing-like-this'
    wildSubject = Test-MailContent '*größe*' -Wildcard -In Subject
    wildBody    = Test-MailContent '*total:*eur*' -Wildcard -In Body
    simple      = Test-MailContent 'TOTAL:' -SimpleMatch
    simpleCase  = Test-MailContent 'TOTAL:' -SimpleMatch -CaseSensitive
    allTrue     = Test-MailContent 'rechnung', 'ticket' -All
    allFalse    = Test-MailContent 'rechnung', 'nothing-like-this' -All
    inHeaders   = Test-MailContent 'X-Mailer: Test*' -Wildcard -In Headers
    inAttNames  = Test-MailContent '\.pdf$' -In AttachmentNames
    inFrom      = Test-MailContent 'example\.com' -In From
    ticket      = $(if ($h = Find-MailContent 'Ticket\s*#?(?<nr>\d+)' -First) { $h.Groups['nr'] })
    amount      = $(if ($h = Find-MailContent 'Total:\s*(?<sum>[\d.,]+)\s*EUR' -First) { $h.Groups['sum'] })
    findCount   = @(Find-MailContent '\d{4}' -In Subject, Body).Count
    hdrExists   = Test-MailHeader 'X-Mailer'
    hdrMissing  = Test-MailHeader 'X-Nothing'
    hdrRegex    = Test-MailHeader 'X-Priority' '^1'
    hdrWild     = Test-MailHeader 'X-*' 'test*' -Wildcard
    safe        = Get-SafeFileName 'RE: a/b\c?*.. '
    safeEmpty   = Get-SafeFileName '..' 'fallback.txt'
    queue       = Get-MailParam 'queue' 'default'
    missing     = Get-MailParam 'missing' 'default'
    extra       = Get-MailParam 'extra'
    flag        = Get-MailParam 'flag'
    params      = $MailParams
    vars        = [ordered]@{ JobId = $JobId; Client = $Client; Command = $Command; Rule = $Rule; Sender = $Sender
                    Subject = $Subject; Link = $Link; HasEml = $Mail.HasEml; Eml = [bool]$Eml }
}
$r | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $JobDir 'out.json') -Encoding UTF8
exit 0
"""


def make_script(tmp_path: Path, logic: str = TEST_LOGIC) -> Path:
    src = TEMPLATE.read_text(encoding="utf-8")
    start, end = src.index("# >>> YOUR LOGIC"), src.index("# <<< END OF YOUR LOGIC")
    script = tmp_path / "test-template.ps1"
    script.write_text(src[:start] + logic + src[end:], encoding="utf-8-sig")   # BOM: umlauts in the test code
    return script


def run(script: Path, *args: str, env: dict | None = None, cwd: Path | None = None) -> subprocess.CompletedProcess:
    argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script), *args]
    full_env = {k: v for k, v in os.environ.items() if not k.startswith("MRX_")}
    full_env.update(env or {})
    return subprocess.run(argv, capture_output=True, cwd=cwd, env=full_env, timeout=120)


def result(job: Path, proc: subprocess.CompletedProcess) -> dict:
    out = job / "out.json"
    assert out.exists(), proc.stdout.decode("utf-8", "replace") + proc.stderr.decode("utf-8", "replace")
    return json.loads(out.read_text(encoding="utf-8-sig"))


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def complex_mail() -> bytes:
    inner = EmailMessage()
    inner["Subject"], inner["From"], inner["To"] = "Weitergeleitet: Lieferschein", "lager@example.org", "x@example.com"
    inner.set_content("inner mail")
    inner.add_attachment(b"inner attachment\r\n", maintype="text", subtype="plain", filename="inner.txt")

    msg = EmailMessage()
    msg["From"] = '"Müller, Jörg" <jm@example.com>'
    msg["To"] = 'invoices@example.com, "Ärger Äbteilung" <aerger@example.net>'
    msg["Cc"] = "cc1@example.com"
    msg["Subject"] = SUBJECT
    msg["Date"] = "Tue, 08 Dec 2026 14:30:00 +0100"
    msg["Message-ID"] = "<abc.123@example.com>"
    msg["X-Mailer"] = "Test Mailer 1.0"
    msg["X-Priority"] = "1 (Highest)"
    msg.set_content(TEXT, cte="quoted-printable")
    msg.add_alternative("<html><body><p>Hallo J&ouml;rg,</p><img src='cid:logo1'></body></html>", subtype="html")
    msg.get_payload()[1].add_related(PNG, maintype="image", subtype="png", cid="<logo1>", filename="logo.png",
                                      disposition="inline")
    msg.add_attachment(PDF, maintype="application", subtype="pdf", filename="Rechnung März 2026.pdf")
    msg.add_attachment(XML, maintype="application", subtype="xml", filename="daten.xml")
    msg.add_attachment(inner)
    msg.add_attachment(b"evil", maintype="text", subtype="plain", filename="..\\..\\evil.txt")
    msg.add_attachment(PNG, maintype="image", subtype="png", filename="foto.png")
    return msg.as_bytes(policy=SMTP)


RAW_MAIL = (
    b"Return-Path: <x@example.com>\n"
    b"From: =?iso-8859-1?Q?J=F6rg_?= =?iso-8859-1?Q?Gr=FC=DFer?= <jg@example.com>\n"
    b"To: undisclosed-recipients:;\n"
    b"Subject: Gr\xc3\xb6\xc3\x9fe 8-bit UTF-8 =?utf-8?B?w6TDtg==?=\n"
    b"Date: 8 Dec 2026 09:05 GMT\n"
    b"X-Custom: value\n"
    b"  continued\n"
    b"MIME-Version: 1.0\n"
    b"Content-Type: multipart/mixed; boundary=\"b+1=?\"\n"
    b"\n"
    b"preamble\n"
    b"--b+1=?\n"
    b"Content-Type: text/plain; charset=iso-8859-1\n"
    b"Content-Transfer-Encoding: quoted-printable\n"
    b"\n"
    b"Gr=FC=DFe aus K=F6ln, a soft=\n"
    b" break.\n"
    b"--b+1=?\n"
    b"Content-Type: application/octet-stream\n"
    b"Content-Disposition: attachment;\n"
    b" filename*0*=utf-8''Gro%C3%9Fe%20Datei;\n"
    b" filename*1=\".dat\"\n"
    b"Content-Transfer-Encoding: base64\n"
    b"\n"
    b"AAECAwQF\n"
    b"BgcI\n"
    b"--b+1=?\n"
    b"Content-Type: application/pdf; name=\"=?utf-8?B?w5xiZXJzaWNodC5wZGY=?=\"\n"
    b"Content-Transfer-Encoding: base64\n"
    b"\n"
    b"JVBERi0xLjQK\n"
    b"--b+1=?\n"
    b"Content-Type: application/zip\n"
    b"Content-Transfer-Encoding: base64\n"
    b"\n"
    b"UEsDBA\n"
    b"--b+1=?--\n"
    b"epilogue\n"
)


def test_complex_mail(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    eml = job / "mail.eml"
    eml.write_bytes(complex_mail())
    (job / "mail.json").write_text(json.dumps({
        "job_id": "J1", "client": "mr", "command": "tpl", "eml": str(eml),
        "mail": {"subject": SUBJECT, "sender": "jm@example.com", "rule": "R1", "link": "https://x"},
        "params": {"queue": "support", "Mixed-Case": "v"}}, ensure_ascii=False), encoding="utf-8")
    proc = run(make_script(tmp_path), "-Eml", str(eml), "-Json", str(job / "mail.json"),
               "-extra:a b -c", "-flag", cwd=job)
    r = result(job, proc)

    assert r["subject"] == SUBJECT
    assert r["from"] == "Müller, Jörg <jm@example.com>" and r["fromName"] == "Müller, Jörg"
    assert r["fromAddr"] == "jm@example.com"
    assert r["to"] == ["invoices@example.com", "aerger@example.net"] and r["toNames"] == ["", "Ärger Äbteilung"]
    assert r["cc"] == ["cc1@example.com"] and r["all"] == r["to"] + r["cc"]
    assert r["text"].replace("\r\n", "\n") == TEXT
    assert "Hallo J&ouml;rg" in r["html"]
    assert r["msgId"] == "<abc.123@example.com>"
    assert r["xHeaders"] == ["X-Mailer=Test Mailer 1.0", "X-Priority=1 (Highest)"]
    assert r["date"] == "2026-12-08T13:30:00"

    att = {a["name"]: a for a in r["attachments"]}
    assert list(att) == ["logo.png", "Rechnung März 2026.pdf", "daten.xml", "Weitergeleitet: Lieferschein.eml",
                         "..\\..\\evil.txt", "foto.png"]
    assert att["logo.png"]["inline"] and not att["foto.png"]["inline"]
    assert att["Rechnung März 2026.pdf"] | {} == {"name": "Rechnung März 2026.pdf", "type": "application/pdf",
                                                 "size": len(PDF), "inline": False, "mail": False, "sha": sha(PDF)}
    assert att["daten.xml"]["sha"] == sha(XML) and att["foto.png"]["sha"] == sha(PNG)
    assert att["Weitergeleitet: Lieferschein.eml"]["mail"] is True
    assert "inner.txt|Weitergeleitet: Lieferschein" in r["embedded"]
    assert r["pdfs"] == ["Rechnung März 2026.pdf", "daten.xml"] and r["images"] == ["foto.png"]

    assert r["saved"] == ["Rechnung März 2026.pdf", "daten.xml", "Weitergeleitet_ Lieferschein.eml",
                          ".._.._evil.txt", "foto.png"]                           # no path parts
    assert "Rechnung März 2026 (2).pdf" in r["saved2"] and "logo.png" in r["saved2"]
    assert r["skipped"] == 0 and r["renamed"] == ["_CON"]
    saved = job / "saved"
    assert (saved / "Rechnung März 2026.pdf").read_bytes() == PDF
    assert not (tmp_path / "evil.txt").exists() and not (job / "evil.txt").exists()

    assert r["reSubject"] and not r["reNo"] and r["wildSubject"] and r["wildBody"]
    assert r["simple"] and not r["simpleCase"] and r["allTrue"] and not r["allFalse"]
    assert r["inHeaders"] and r["inAttNames"] and r["inFrom"]
    assert r["ticket"] == "998877" and r["amount"] == "1.234,56" and r["findCount"] >= 3
    assert r["hdrExists"] and not r["hdrMissing"] and r["hdrRegex"] and r["hdrWild"]
    assert r["safe"] == "RE_ a_b_c__" and r["safeEmpty"] == "fallback.txt"
    assert r["queue"] == "support" and r["missing"] == "default"
    assert r["extra"] == "a b -c" and r["flag"] == "true"
    assert r["params"]["Mixed-Case"] == "v"
    assert r["vars"] == {"JobId": "J1", "Client": "mr", "Command": "tpl", "Rule": "R1", "Sender": "jm@example.com",
                         "Subject": SUBJECT, "Link": "https://x", "HasEml": True, "Eml": True}


def test_raw_mail_from_environment(tmp_path):
    """Hand-written MIME: LF only, 8-bit header, iso-8859-1, RFC 2231 continuation, base64 without padding,
    name only in Content-Type, group syntax; values only as MRX_* variables (no script arguments)."""
    job = tmp_path / "job"
    job.mkdir()
    eml = job / "mail.eml"
    eml.write_bytes(RAW_MAIL)
    proc = run(make_script(tmp_path), cwd=job, env={"MRX_EML": str(eml), "MRX_JOB_ID": "J2", "MRX_RULE": "R2",
                                                     "MRX_PARAM_QUEUE": "from-env", "MRX_JOB_DIR": str(job)})
    r = result(job, proc)
    assert r["subject"] == "Größe 8-bit UTF-8 äö"
    assert r["from"] == "Jörg Grüßer <jg@example.com>"
    assert r["to"] == [] and r["all"] == []
    assert r["text"] == "Grüße aus Köln, a soft break."
    assert r["date"] == "2026-12-08T09:05:00"
    assert "X-Custom=value continued" in r["xHeaders"]
    att = {a["name"]: a for a in r["attachments"]}
    assert list(att) == ["Große Datei.dat", "Übersicht.pdf", "attachment-3.zip"]
    assert att["Große Datei.dat"]["sha"] == sha(bytes(range(9)))
    assert att["Übersicht.pdf"]["sha"] == sha(b"%PDF-1.4\n")
    assert att["attachment-3.zip"]["sha"] == sha(base64.b64decode("UEsDBA=="))
    assert r["queue"] == "from-env" and r["vars"]["JobId"] == "J2" and r["vars"]["Rule"] == "R2"


def test_metadata_only(tmp_path):
    """Rule with send_eml: false - only mail.json."""
    job = tmp_path / "job"
    job.mkdir()
    (job / "mail.json").write_text(json.dumps({
        "job_id": "J3", "client": "mr", "command": "tpl", "eml": None,
        "mail": {"subject": "Nur Metadaten", "sender": "a@example.com", "sender_name": "Anna",
                 "received": "2026-12-08T10:00:00Z", "body": "<html><body><p>Hallo &amp; tsch&uuml;ss</p></body></html>"},
        "params": {}}, ensure_ascii=False), encoding="utf-8")
    proc = run(make_script(tmp_path), "-Json", str(job / "mail.json"), cwd=job)
    r = result(job, proc)
    assert r["subject"] == "Nur Metadaten" and r["from"] == "Anna <a@example.com>"
    assert r["text"] == "Hallo & tschüss" and r["attachments"] == [] and r["vars"]["HasEml"] is False
    assert r["date"] == "2026-12-08T10:00:00"
    assert "no .eml received" in proc.stdout.decode("utf-8")


def test_template_through_the_executor(tmp_path):
    """The unchanged template as a real executor command: exit code 0 and its log line in the answer."""
    from test_executor import OTHER, SECRET, write_config  # noqa: F401
    from executor import security as sec
    from executor.client import call
    from executor.server import ExecutorServer
    import threading

    cfg = write_config(tmp_path, {"tpl": {"powershell": str(TEMPLATE), "args": ["-Eml", "{eml}", "-Json", "{json}"],
                                          "timeout": 120}})
    srv = ExecutorServer(cfg)
    srv.access.background = False
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"https://127.0.0.1:{srv.server_address[1]}"
        payload = {"command": "tpl", "mail": {"subject": SUBJECT, "rule": "R1"},
                   "eml": base64.b64encode(complex_mail()).decode()}
        status, data = call(url, "mr", SECRET, sec.cert_fingerprint(cfg.cert), "/v1/execute", payload)
        assert status == 200 and data["exit_code"] == 0, data
        assert f"Mail '{SUBJECT}' from Müller, Jörg <jm@example.com>, 6 attachment(s), rule 'R1'" in data["stdout"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_failure_gives_exit_code_1(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    eml = job / "mail.eml"
    eml.write_bytes(complex_mail())
    logic = "try { throw 'no ticket number' ; exit 0 } catch { Write-Log \"failed: $($_.Exception.Message)\" -Level ERROR; exit 1 }\n"
    proc = run(make_script(tmp_path, logic), "-Eml", str(eml), cwd=job)
    assert proc.returncode == 1 and b"[ERROR] failed: no ticket number" in proc.stderr
    time.sleep(0)
