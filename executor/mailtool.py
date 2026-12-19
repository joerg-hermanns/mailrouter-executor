#!/usr/bin/env python3
"""Mail tool for scripts (used by scripts/mail-template.sh, usable from any language).

Reads the mail of a job (.eml, otherwise mail.json) and prints what is asked for. Only the Python standard
library is used, so any Python 3.10+ can run it:  python3 mailtool.py [--eml FILE] [--json FILE] ACTION …
Without --eml / --json the variables MRX_EML / MRX_JSON of the executor are used.
It does not import the executor package: the runner passes its path and interpreter to the scripts as
MRX_MAILTOOL / MRX_PYTHON, and the file may also be copied and used on its own.

If no .eml was sent, the values come from the "mail" object of mail.json (subject, sender, received, body,
internet_message_id); headers, recipients and attachments are then empty.

Actions (one value per line on stdout, line breaks inside a value become spaces – except for body and find):
Exit codes: 0 = OK, 1 = nothing found (header, test, find), 2 = error (bad pattern / field / option, unreadable mail).
  subject                                   the subject
  from [--address]                          sender ("Name <address>" or only the address)
  recipients [--type to|cc|bcc|all] [--address]
  reply-to [--address]
  date                                      date of the mail (ISO 8601)
  message-id
  body [--html]                             text (or HTML) of the mail
  header NAME                               value(s) of a header
  headers [GLOB]                            "Name: Value" lines (all or e.g. 'X-*')
  attachments [FILTER] [--json]             name<TAB>content type<TAB>size<TAB>inline (yes/no)
  save DIR [FILTER] [--if-exists rename|overwrite|skip] [--filename NAME]   prints the saved files
  test PATTERN… [--in FIELDS] [--wildcard|--fixed] [--case-sensitive] [--all]   exit code 0 = found
  find PATTERN… [--in FIELDS] [--wildcard|--fixed] [--case-sensitive] [--first] [--group NAME]
  safe-name TEXT                            TEXT as a valid file name

FILTER: --name GLOB (repeatable) --type GLOB --exclude-inline --embedded --min-size BYTES
FIELDS: subject,body,html,from,to,cc,recipients,headers,attachment-names or all (default: subject,body)
Patterns are regular expressions (case-insensitive, ^ $ per line, (?<name>…) allowed), with --wildcard
* and ? on the whole value, with --fixed plain text.
"""
from __future__ import annotations

import argparse
import fnmatch
import html as html_mod
import json
import os
import re
import sys
from datetime import datetime, timezone
from email import policy
from email.header import decode_header, make_header
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime
from pathlib import Path

FIELDS = ["subject", "body", "html", "from", "to", "cc", "recipients", "headers", "attachment-names"]
# file extension for attachments without a file name
EXT = {"application/pdf": ".pdf", "image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif",
       "text/plain": ".txt", "text/html": ".html", "text/calendar": ".ics", "message/rfc822": ".eml",
       "application/zip": ".zip", "application/xml": ".xml", "text/xml": ".xml", "application/json": ".json",
       "text/csv": ".csv"}
RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|COM\d|LPT\d)(\..*)?$", re.I)      # device names Windows reserves


# ------------------------------------------------------------------------------------------------ helpers
def decode_words(s: str) -> str:
    """Decodes RFC 2047 encoded words ("=?utf-8?B?…?="); returns the text unchanged if that fails."""
    if s and "=?" in s:
        try:
            return str(make_header(decode_header(s)))
        except (ValueError, LookupError, UnicodeError):
            return s
    return s or ""


def safe_name(name: str, fallback: str = "unnamed") -> str:
    """A file name that is valid on Windows and Linux and cannot leave the target folder: characters
    invalid on Windows (also / and \\) and control characters become "_", reserved device names get a "_"
    prefix, trailing dots / spaces are removed, the length is limited to 150 (the extension is kept)."""
    n ="".join("_" if c in '<>:"/\\|?*' or ord(c) < 32 else c for c in name or "")
    n = n.strip().rstrip(".").strip()
    if RESERVED.match(n):
        n = "_" + n
    if not n or set(n) == {"."}:
        n = fallback
    if len(n) > 150:
        ext = os.path.splitext(n)[1]
        ext = ext if len(ext) <= 20 else ""
        n = n[:150 - len(ext)] + ext
    return n


def html_to_text(h: str) -> str:
    """Rough plain text of an HTML body (for searching / printing, not for display): scripts and styles
    removed, block ends become line breaks, tags removed, entities decoded, white space collapsed."""
    t =re.sub(r"(?is)<(script|style|head)\b.*?</\1\s*>", "", h)
    t = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h[1-6]|table)\s*>", "\n", t)
    t = re.sub(r"(?s)<[^>]*>", "", t)
    t = html_mod.unescape(t)
    t = re.sub(r"[ \t ]+", " ", t)
    t = re.sub(r"(\n[ \t]*){3,}", "\n\n", t)
    return t.strip()


def address(name: str, addr: str, only_address: bool) -> str:
    """"Name <address>", or only the address if asked or there is no name."""
    name =" ".join((name or "").split()).strip('"')      # Python < 3.13 may leave double spaces
    return addr if only_address or not name else f"{name} <{addr}>"


# ------------------------------------------------------------------------------------------------ the mail
class Attachment:
    """One non-body part of the mail. An attached mail (message/rfc822) is an attachment too: its data is
    the complete inner mail, its name the inner subject + ".eml" if it has no file name.
    `inline` = part of the body (an image of the HTML text), `embedded_in` = subject of the attached mail it
    comes from (only with --embedded)."""

    def __init__(self, part, number: int, embedded_in: str = ""):
        self.part = part
        self.content_type = part.get_content_type()
        name = decode_words(part.get_filename() or "")
        self.is_mail = self.content_type == "message/rfc822"
        inner = self._inner()
        if not name and inner is not None:
            subj = decode_words(str(inner.get("Subject", "") or ""))
            name = f"{subj}.eml" if subj else ""
        self.name = name or f"attachment-{number}{EXT.get(self.content_type, '.bin')}"
        disposition = (part.get_content_disposition() or "").lower()
        self.content_id = str(part.get("Content-ID", "") or "").strip().strip("<>")
        # explicit "attachment" wins; otherwise "inline" or a Content-ID (referenced by cid: in the HTML)
        self.inline =disposition != "attachment" and (disposition == "inline" or bool(self.content_id))
        self.embedded_in = embedded_in
        self.data = self._data(inner)

    def _inner(self):
        """The attached mail as message object, None for other attachments."""
        if not self.is_mail:
            return None
        payload = self.part.get_payload()
        return payload[0] if isinstance(payload, list) and payload else None

    def _data(self, inner) -> bytes:
        """The decoded content (an attached mail as .eml bytes with CRLF line ends)."""
        if inner is not None:
            return inner.as_bytes(policy=policy.SMTP)
        return self.part.get_payload(decode=True) or b""


def _leaves(part):
    """All non-multipart parts, depth first (an attached mail is a leaf – its parts are not entered)."""
    if part.get_content_maintype() == "multipart":
        for p in part.iter_parts():
            yield from _leaves(p)
    else:
        yield part


def _is_body(part) -> bool:
    """Text or HTML that is part of the message text (not a .txt / .html file attached to it)."""
    return (part.get_content_type() in ("text/plain", "text/html")
            and (part.get_content_disposition() or "") != "attachment" and not part.get_filename())


def _text(part) -> str:
    """The text of a part. Unknown or wrong charsets: UTF-8, else Windows-1252 (the usual culprit)."""
    try:
        return part.get_content()
    except (LookupError, UnicodeError, AttributeError):
        raw = part.get_payload(decode=True) or b""
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("cp1252", "replace")


class Mail:
    """The mail of a job: parsed from the .eml if there is one (`msg`), with the "mail" object of mail.json
    (`meta`) as fallback. Missing files are no error – the values are then empty."""

    def __init__(self, eml: str = "", json_path: str = ""):
        self.msg = None
        self.meta: dict = {}
        if json_path and Path(json_path).is_file():
            self.meta = (json.loads(Path(json_path).read_text(encoding="utf-8-sig")) or {}).get("mail") or {}
        if eml and Path(eml).is_file():
            with open(eml, "rb") as f:
                self.msg = BytesParser(policy=policy.default).parse(f)

    def header_values(self, name: str) -> list[str]:
        if self.msg is None:
            return []
        return [decode_words(str(v)) for v in (self.msg.get_all(name) or [])]

    def headers(self) -> list[tuple[str, str]]:
        if self.msg is None:
            return []
        return [(k, decode_words(str(v))) for k, v in self.msg.items()]

    def addresses(self, name: str) -> list[tuple[str, str]]:
        """(display name, address) of an address header (from, to, cc, bcc, reply-to)."""
        if self.msg is None:
            if name == "from" and self.meta.get("sender"):
                return [(self.meta.get("sender_name") or "", self.meta["sender"])]
            return []
        out: list[tuple[str, str]] = []
        for raw in self.msg.get_all(name) or []:
            try:
                out += [(a.display_name, a.addr_spec) for a in raw.addresses if a.addr_spec]
            except (AttributeError, IndexError, ValueError):     # malformed header: the old, lenient parser
                out += [(n, a) for n, a in getaddresses([str(raw)]) if "@" in a]
        return out

    @property
    def subject(self) -> str:
        if self.msg is None:
            return str(self.meta.get("subject") or "")
        return decode_words(str(self.msg.get("Subject", "") or ""))

    @property
    def date(self) -> str:
        """The Date header (or "received" of mail.json) as ISO 8601; no time zone is taken as UTC."""
        try:
            if self.msg is not None and self.msg.get("Date"):
                d = parsedate_to_datetime(str(self.msg["Date"]))
            elif self.meta.get("received"):
                d = datetime.fromisoformat(str(self.meta["received"]).replace("Z", "+00:00"))
            else:
                return ""
        except (TypeError, ValueError):
            return ""
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.isoformat()

    def body(self, as_html: bool = False) -> str:
        """The message text: all text/plain parts, or the HTML converted to text if there are none.
        as_html: the first HTML part ("" for a text-only mail)."""
        if self.msg is None:
            b = str(self.meta.get("body") or "")
            is_html = bool(re.search(r"(?i)<(html|body|div|p|br|table)\b", b))
            return (b if is_html else "") if as_html else (html_to_text(b) if is_html else b)
        leaves = [p for p in _leaves(self.msg) if _is_body(p)]
        htmls = [_text(p) for p in leaves if p.get_content_type() == "text/html"]
        if as_html:
            return htmls[0] if htmls else ""
        text = "\n".join(_text(p) for p in leaves if p.get_content_type() == "text/plain")
        return text if text.strip() else (html_to_text(htmls[0]) if htmls else "")

    def attachments(self, embedded: bool = False) -> list[Attachment]:
        """All attachments (inline images included); embedded: also those of attached mails, recursively."""
        return self._attachments(self.msg, embedded, "") if self.msg is not None else []

    def _attachments(self, root, embedded: bool, embedded_in: str) -> list[Attachment]:
        out: list[Attachment] = []
        n = 0
        for leaf in _leaves(root):
            if _is_body(leaf):
                continue
            n += 1
            a = Attachment(leaf, n, embedded_in)
            out.append(a)
            inner = a._inner()
            if embedded and inner is not None:
                out += self._attachments(inner, True, decode_words(str(inner.get("Subject", "") or "")))
        return out

    def field_values(self, field: str) -> list[str]:
        """The values a search field (FIELDS) consists of; each value is searched separately."""
        if field == "subject":
            return [self.subject]
        if field == "body":
            return [self.body()]
        if field == "html":
            return [self.body(True)]
        if field in ("from", "to", "cc"):
            return [address(n, a, False) for n, a in self.addresses(field)]
        if field == "recipients":
            return [address(n, a, False) for f in ("to", "cc", "bcc") for n, a in self.addresses(f)]
        if field == "headers":
            return [f"{k}: {v}" for k, v in self.headers()]
        if field == "attachment-names":
            return [a.name for a in self.attachments()]
        return []


# ------------------------------------------------------------------------------------------------ actions
def _filter(atts: list[Attachment], args) -> list[Attachment]:
    """The attachments that pass FILTER (all conditions; --name: any of the patterns, case-insensitive)."""
    names =args.name or ["*"]
    out = []
    for a in atts:
        if args.exclude_inline and a.inline:
            continue
        if len(a.data) < args.min_size or not fnmatch.fnmatchcase(a.content_type.lower(), args.type.lower()):
            continue
        if any(fnmatch.fnmatchcase(a.name.lower(), n.lower()) for n in names):
            out.append(a)
    return out


def _matcher(pattern: str, args):
    """A function value -> [(matched text, named groups)] for one pattern in the chosen mode.
    --wildcard must match the whole value, --fixed and regex find the text anywhere (regex: every match)."""
    if args.wildcard:
        rx = re.compile(fnmatch.translate(pattern), re.S | (0 if args.case_sensitive else re.I))
        return lambda v: [(v, {})] if rx.match(v) else []
    if args.fixed:
        def fixed(v: str):
            i = v.find(pattern) if args.case_sensitive else v.lower().find(pattern.lower())
            return [(v[i:i + len(pattern)], {})] if i >= 0 else []
        return fixed
    pattern = re.sub(r"\(\?<([A-Za-z_]\w*)>", r"(?P<\1>", pattern)      # .NET / PCRE style named groups
    rx = re.compile(pattern, re.M | (0 if args.case_sensitive else re.I))
    return lambda v: [(m.group(0), {k: (g or "") for k, g in m.groupdict().items()}) for m in rx.finditer(v)]


def _hits(mail: Mail, patterns: list[str], args):
    """Yields (pattern, matched text, groups) for every match in the selected fields (lazily, so test
    and find --first stop at the first hit)."""
    fields =FIELDS if "all" in args.fields else args.fields
    for field in fields:
        for value in mail.field_values(field):
            if not value:
                continue
            for p in patterns:
                for found, groups in _matcher(p, args)(value):
                    yield p, found, groups


def _save(atts: list[Attachment], folder: Path, args) -> list[Path]:
    """Writes the attachments into `folder` (created if needed) and returns the written files.
    Names go through safe_name, so a name from the mail cannot point outside the folder.
    --if-exists: rename -> "name (2).ext", skip -> message on stderr, overwrite."""
    folder.mkdir(parents=True, exist_ok=True)
    saved = []
    for a in atts:
        name = safe_name(args.filename or a.name, "attachment" + EXT.get(a.content_type, ".bin"))
        target = folder / name
        if target.exists():
            if args.if_exists == "skip":
                print(f"exists, skipped: {target}", file=sys.stderr)
                continue
            if args.if_exists == "rename":
                stem, ext, i = target.stem, target.suffix, 2
                while target.exists():
                    target = folder / f"{stem} ({i}){ext}"
                    i += 1
        target.write_bytes(a.data)
        saved.append(target)
    return saved


def main(argv: list[str] | None = None) -> int:
    """Command line entry point; returns the exit code (see the module docstring)."""
    # UTF-8 and "\n" whatever the console / code page: scripts read the output as UTF-8 lines
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", newline="\n")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(prog="mailtool", description=__doc__.split("\n\n")[0])
    ap.add_argument("--eml", default=os.environ.get("MRX_EML", ""))
    ap.add_argument("--json", default=os.environ.get("MRX_JSON", ""))
    sub = ap.add_subparsers(dest="action", required=True)

    def addr_opts(p):
        p.add_argument("--address", action="store_true", help="only the address")

    def filters(p):
        p.add_argument("--name", action="append", help="file name pattern, e.g. '*.pdf' (repeatable)")
        p.add_argument("--type", default="*", help="content type pattern, e.g. 'image/*'")
        p.add_argument("--exclude-inline", action="store_true", help="without images of the body")
        p.add_argument("--embedded", action="store_true", help="also attachments of attached mails")
        p.add_argument("--min-size", type=int, default=0)

    def search(p):
        p.add_argument("patterns", nargs="+")
        p.add_argument("--in", dest="fields", default="subject,body",
                       type=lambda s: [x.strip().lower() for x in s.split(",") if x.strip()])
        p.add_argument("--wildcard", action="store_true")
        p.add_argument("--fixed", action="store_true")
        p.add_argument("--case-sensitive", action="store_true")

    sub.add_parser("subject")
    addr_opts(sub.add_parser("from"))
    p = sub.add_parser("recipients")
    p.add_argument("--type", default="all", choices=["to", "cc", "bcc", "all"])
    addr_opts(p)
    addr_opts(sub.add_parser("reply-to"))
    sub.add_parser("date")
    sub.add_parser("message-id")
    sub.add_parser("body").add_argument("--html", action="store_true")
    sub.add_parser("header").add_argument("name")
    sub.add_parser("headers").add_argument("pattern", nargs="?", default="*")
    p = sub.add_parser("attachments")
    filters(p)
    p.add_argument("--json", dest="as_json", action="store_true")
    p = sub.add_parser("save")
    p.add_argument("folder")
    filters(p)
    p.add_argument("--if-exists", choices=["rename", "overwrite", "skip"], default="rename")
    p.add_argument("--filename")
    p = sub.add_parser("test")
    search(p)
    p.add_argument("--all", action="store_true", help="every pattern must match")
    p = sub.add_parser("find")
    search(p)
    p.add_argument("--first", action="store_true")
    p.add_argument("--group", help="print this group of the regex instead of the whole match")
    sub.add_parser("safe-name").add_argument("text")
    args = ap.parse_args(argv)

    if args.action == "safe-name":
        print(safe_name(args.text))
        return 0
    try:
        mail = Mail(args.eml, args.json)
    except OSError as exc:
        print(f"mailtool: {exc}", file=sys.stderr)
        return 2
    # test / find: check fields and patterns first, so a typo is an error (2) and not "no match" (1)
    if fields := getattr(args, "fields", None):
        unknown = [f for f in fields if f not in FIELDS + ["all"]]
        if unknown:
            print(f"mailtool: unknown field(s) {', '.join(unknown)} – use {','.join(FIELDS)} or all", file=sys.stderr)
            return 2
        if not (args.wildcard or args.fixed):
            for p in args.patterns:
                try:
                    re.compile(re.sub(r"\(\?<([A-Za-z_]\w*)>", r"(?P<\1>", p))
                except re.error as exc:
                    print(f"mailtool: invalid regular expression '{p}': {exc}", file=sys.stderr)
                    return 2

    lines: list[str] = []
    a = args.action
    if a == "subject":
        lines = [mail.subject]
    elif a in ("from", "reply-to"):
        lines = [address(n, ad, args.address) for n, ad in mail.addresses(a)][:1]
    elif a == "recipients":
        kinds = ["to", "cc", "bcc"] if args.type == "all" else [args.type]
        lines = [address(n, ad, args.address) for k in kinds for n, ad in mail.addresses(k)]
    elif a == "date":
        lines = [mail.date]
    elif a == "message-id":
        lines = [str(mail.msg.get("Message-ID", "")).strip()] if mail.msg is not None else \
            [str(mail.meta.get("internet_message_id") or "")]
    elif a == "body":
        sys.stdout.write(mail.body(args.html).replace("\r\n", "\n"))
        return 0
    elif a == "header":
        lines = mail.header_values(args.name)
        if not lines:
            return 1
    elif a == "headers":
        lines = [f"{k}: {v}" for k, v in mail.headers() if fnmatch.fnmatch(k.lower(), args.pattern.lower())]
    elif a == "attachments":
        atts = _filter(mail.attachments(args.embedded), args)
        if args.as_json:
            print(json.dumps([{"name": x.name, "type": x.content_type, "size": len(x.data), "inline": x.inline,
                               "mail": x.is_mail, "content_id": x.content_id, "embedded_in": x.embedded_in}
                              for x in atts], ensure_ascii=False, indent=2))
            return 0
        lines = [f"{x.name}\t{x.content_type}\t{len(x.data)}\t{'yes' if x.inline else 'no'}" for x in atts]
    elif a == "save":
        lines = [str(p) for p in _save(_filter(mail.attachments(args.embedded), args), Path(args.folder), args)]
    elif a == "test":
        if args.all:
            return 0 if all(next(_hits(mail, [p], args), None) for p in args.patterns) else 1
        return 0 if next(_hits(mail, args.patterns, args), None) else 1
    elif a == "find":
        if args.group and (args.wildcard or args.fixed):
            print("mailtool: --group needs a regular expression (not --wildcard / --fixed)", file=sys.stderr)
            return 2
        if args.group and not all(args.group in re.compile(re.sub(r"\(\?<([A-Za-z_]\w*)>", r"(?P<\1>", p)).groupindex
                                  for p in args.patterns):
            print(f"mailtool: the pattern has no group '{args.group}'", file=sys.stderr)
            return 2
        for _, found, groups in _hits(mail, args.patterns, args):
            if args.group:
                if args.group not in groups:
                    print(f"mailtool: the pattern has no group '{args.group}'", file=sys.stderr)
                    return 2
                found = groups[args.group]
            lines.append(found)
            if args.first:
                break
        if not lines:
            return 1
    for line in lines:
        print(line.replace("\r\n", "\n").replace("\n", " ") if a not in ("find",) else line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
