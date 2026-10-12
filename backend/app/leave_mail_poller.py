"""Task 068 — the standalone Bplus e-leave mail poller.

One process = one poll. It is started by the host's cron or a systemd timer (every 5 minutes, no queue),
reads the designated mailbox **read-only**, parses the Bplus e-leave notices and stores one row per
leave item in `leave_mail_items`. It does **not** start FastAPI and FastAPI does **not** start it.

Run from the backend folder (one poll, then exit):

    python -m app.leave_mail_poller            # one poll, writes to the DB
    python -m app.leave_mail_poller --dry-run  # read-only, prints counts only, writes nothing

Exit code 0 on a normal run (including "nothing new"), 2 for a configuration/plaintext refusal, 3 for a
connection/login failure — a failed run never leaves partial rows.

Safety rules (survey 067, task 068 spec):
  * the folder is selected **read-only** and every fetch uses `BODY.PEEK` — no STORE/COPY/MOVE/EXPUNGE/
    DELETE/APPEND, no mail is ever sent, no link found in a mail is ever opened;
  * `LEAVE_MAIL_IMAP_SECURITY=none` (plaintext) is refused unless `LEAVE_MAIL_ALLOW_PLAINTEXT=true`, and
    then logs exactly one warning line per run;
  * certificate checking is never disabled by any setting (a default *verified* SSL context is used);
  * the password is never written to a log, an error message or the database.

The parsing is stdlib-only (`imaplib`, `email`, `html.parser`); there is no new dependency.
"""
from __future__ import annotations

import argparse
import asyncio
import email
import email.policy
import email.utils
import logging
import re
import ssl
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from email.header import decode_header, make_header
from html.parser import HTMLParser
from typing import Any, Callable, Iterable, Protocol

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import (LeaveMailItem, LeaveMailState, LeaveNotification, LineBinding,
                        PayslipMailItem, PayslipNotification)
from app.photo_storage import BANGKOK_TZ

logger = logging.getLogger("app.leave_mail_poller")

# The three stored kinds; everything else is counted as OTHER and never stored.
STORE_KINDS = ("REQUEST", "RESULT", "CANCEL")
PARSE_STATUSES = ("OK", "PARTIAL", "FAILED")

# How many UIDs are fetched in one IMAP round trip.
FETCH_BATCH = 25

# Advisory-lock key (task 068 item 8): a fixed 64-bit int, only this app uses it.
LEAVE_MAIL_LOCK_KEY = 8675309

# A mail older than this many Bangkok days is skipped on the first run / after a UIDVALIDITY change.
DEFAULT_BACKFILL_DAYS = 30

# A hard cap on stored text columns (the column also caps it; this keeps a weird body from erroring).
_TEXT_CAP = 900


class PollError(Exception):
    """A configuration or connection problem; the caller turns it into a non-zero exit code."""


# ─── Plaintext rule ───────────────────────────────────────────────────────────────────────────────

def ensure_plaintext_allowed(security: str, allow_plaintext: bool) -> None:
    """Refuse `security=none` unless the operator opted in. Certificate checking is never weakened."""
    if security == "none" and not allow_plaintext:
        raise PollError(
            "refusing a plaintext IMAP login: LEAVE_MAIL_IMAP_SECURITY=none needs "
            "LEAVE_MAIL_ALLOW_PLAINTEXT=true (the connection carries the password in clear text)"
        )


# ─── Parsed result ────────────────────────────────────────────────────────────────────────────────

@dataclass
class ParsedMail:
    kind: str = "OTHER"
    message_id: str | None = None
    mail_date: datetime | None = None
    employee_id: str | None = None
    employee_name: str | None = None
    document_no: str | None = None
    leave_type_text: str | None = None
    date_from: date | None = None
    date_to: date | None = None
    time_from: time | None = None
    time_to: time | None = None
    qty_text: str | None = None
    approver_employee_id: str | None = None
    endorsee_name: str | None = None
    result_status_text: str | None = None
    approve_date: date | None = None
    link_url: str | None = None
    parse_status: str = "OK"
    parse_note: str | None = None
    labels: dict[str, str] = field(default_factory=dict)


# ─── Small helpers ────────────────────────────────────────────────────────────────────────────────

def _text(value: Any, cap: int = _TEXT_CAP) -> str | None:
    if value is None:
        return None
    cleaned = _NORM_WS.sub(" ", str(value)).strip()
    if not cleaned:
        return None
    return cleaned[:cap]


_NORM_WS = re.compile(r"\s+")


def decoded_header(msg: email.message.Message, name: str) -> str:
    raw = msg.get(name)
    if not raw:
        return ""
    try:
        return str(make_header(decode_header(raw)))
    except Exception:  # noqa: BLE001 - a broken header must never crash a run
        return str(raw)


def parse_date_header(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(value)
    except Exception:  # noqa: BLE001
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def classify_subject(subject: str) -> str:
    s = subject or ""
    if "แจ้งยกเลิกลาหยุดงาน" in s:
        return "CANCEL"
    if "แจ้งขออนุมัติลาหยุดงาน" in s:
        return "REQUEST"
    if "แจ้งผลการอนุมัติใบลา" in s or "Result of Request for Leave" in s:
        return "RESULT"
    return "OTHER"


def subject_fields(subject: str) -> tuple[str | None, str | None]:
    """`(employee_id, name)` from the subject — values are placeholders (id) and the name as sent."""
    s = subject or ""
    m = re.search(r"\[(?:รหัส|Code)\s*([^\]\s]+)", s)
    employee_id = _text(m.group(1), 64) if m else None
    name = None
    m2 = re.search(r"คุณ\s*(.+?)\s*\[", s)
    if m2:
        name = _text(m2.group(1), 200)
    else:
        m3 = re.search(r"Mr\.\s*(.+?)\s*\[", s)
        if m3:
            name = _text(m3.group(1), 200)
    return employee_id, name


_DATE_RE = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{4})")
_TIME_RE = re.compile(r"(\d{1,2}):(\d{2})")


def parse_thai_date(value: str, *, buddhist_cutoff: int = 2400) -> tuple[date | None, bool]:
    """`dd/mm/yyyy`; a year over `buddhist_cutoff` is Buddhist Era and loses 543. Returns (date, was_be)."""
    m = _DATE_RE.search(value or "")
    if not m:
        return None, False
    day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
    was_be = year > buddhist_cutoff
    if was_be:
        year -= 543
    try:
        return date(year, month, day), was_be
    except ValueError:
        return None, was_be


def parse_date_range(value: str) -> tuple[date | None, date | None, bool]:
    matches = _DATE_RE.findall(value or "")
    if not matches:
        return None, None, False
    first = parse_thai_date(f"{matches[0][0]}/{matches[0][1]}/{matches[0][2]}")
    last = parse_thai_date(f"{matches[-1][0]}/{matches[-1][1]}/{matches[-1][2]}")
    return first[0], last[0], (first[1] or last[1])


def parse_time_range(value: str) -> tuple[time | None, time | None]:
    matches = _TIME_RE.findall(value or "")
    if not matches:
        return None, None

    def to_time(h: str, mm: str) -> time | None:
        try:
            return time(int(h), int(mm))
        except ValueError:
            return None

    return to_time(*matches[0]), to_time(*matches[-1])


# ─── HTML / body extraction (stdlib html.parser only) ─────────────────────────────────────────────

class _BodyParser(HTMLParser):
    """Collects table rows (label/value), visible text and link hrefs from a mail body."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self.links: list[str] = []
        self.text_chunks: list[str] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th"):
            self._cell = []
        elif tag == "a":
            for key, value in attrs:
                if key.lower() == "href" and value:
                    self.links.append(value)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("td", "th"):
            if self._cell is not None:
                text = _text("".join(self._cell), 1000) or ""
                if self._row is not None:
                    self._row.append(text)
                self._cell = None
        elif tag == "tr":
            if self._row is not None and any(self._row):
                self.rows.append(self._row)
            self._row = None

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)
        else:
            self.text_chunks.append(data)


_LABEL_KEYS: tuple[tuple[str, str], ...] = (
    ("ชื่อพนักงาน", "employee_name"),
    ("เลขที่เอกสาร", "document_no"),
    ("ประเภทการลา", "leave_type"),
    ("วันที่ลา", "request_date"),
    ("เวลาที่ลา", "request_time"),
    ("จำนวนที่ลา", "qty"),
    ("ชื่อผู้อนุมัติ", "endorsee_name"),
    ("วันที่อนุมัติ", "approve_date"),
    ("สถานะใบลา", "status"),
    ("วันที่บันทึก", "document_date"),  # parsed for completeness; not stored
)


def label_key(label: str) -> str | None:
    for thai, key in _LABEL_KEYS:
        if thai in label:
            return key
    return None


def resolve_codec(charset: str | None) -> str:
    """A usable codec name for a mail-declared charset.

    Outlook/Exchange declare Thai mail as `windows-874` or `tis-620`, neither of which is a Python
    codec name (Python calls the same single-byte Thai codec `cp874`), so those names are mapped. An
    unknown charset falls back to `utf-8` — decoding never raises (the caller uses errors="replace").
    """
    name = (charset or "").strip()
    low = name.lower()
    if any(token in low for token in ("874", "tis-620", "tis620", "8859-11", "thai")):
        return "cp874"
    if not name:
        return "utf-8"
    try:
        import codecs

        codecs.lookup(name)
        return name
    except LookupError:
        return "utf-8"


def decode_part(part: email.message.Message) -> str | None:
    payload = part.get_payload(decode=True)
    if payload is None:
        return None
    codec = resolve_codec(part.get_content_charset())
    try:
        return payload.decode(codec, "replace")
    except Exception:  # noqa: BLE001
        return payload.decode("utf-8", "replace")


def extract_body(msg: email.message.Message) -> tuple[list[list[str]], list[str], str]:
    """Return (rows, links, plain_text) from the message, HTML preferred, text as a fallback."""
    rows: list[list[str]] = []
    links: list[str] = []
    text_parts: list[str] = []
    parser = _BodyParser()
    for part in msg.walk():
        ctype = part.get_content_type()
        if part.get_content_disposition() == "attachment" or part.get_filename():
            continue
        if ctype not in ("text/html", "text/plain"):
            continue
        decoded = decode_part(part)
        if decoded is None:
            continue
        if ctype == "text/html":
            parser.feed(decoded)
        else:
            text_parts.append(decoded)
    rows = parser.rows
    links = parser.links
    plain = "\n".join(text_parts)
    if not rows and plain:
        for line in plain.splitlines():
            m = re.match(r"^\s*([^:：]{1,60}?)\s*[:：]\s*(.+?)\s*$", line)
            if m:
                rows.append([m.group(1).strip(), m.group(2).strip()])
    blob = " ".join(" ".join(cells) for cells in rows) + " " + " ".join(parser.text_chunks) + " " + plain
    return rows, links, blob


def pick_link(links: Iterable[str]) -> str | None:
    for href in links:
        low = (href or "").lower()
        if "/fs/" in low or "eleave" in low or low.endswith(".aspx"):
            return _text(href, 1024)
    return None


# ─── Parsing one raw message ──────────────────────────────────────────────────────────────────────

_REQUIRED: dict[str, tuple[str, ...]] = {
    "REQUEST": ("employee_id", "employee_name", "document_no", "leave_type_text", "date_from"),
    "RESULT": ("employee_id", "employee_name", "document_no", "result_status_text", "approve_date"),
    "CANCEL": ("employee_id", "employee_name", "document_no"),
}


def parse_mail(raw: bytes) -> ParsedMail:
    try:
        msg = email.message_from_bytes(raw, policy=email.policy.default)
    except Exception:  # noqa: BLE001
        return ParsedMail(kind="OTHER")

    subject = decoded_header(msg, "Subject")
    parsed = ParsedMail(kind=classify_subject(subject))
    if parsed.kind == "OTHER":
        return parsed

    parsed.message_id = _text(msg.get("Message-ID"), 998)
    parsed.mail_date = parse_date_header(msg.get("Date"))
    employee_id, name = subject_fields(subject)
    parsed.employee_id = employee_id
    parsed.employee_name = name

    rows, links, blob = extract_body(msg)
    fields: dict[str, str] = {}
    for row in rows:
        if len(row) >= 2:
            key = label_key(row[0])
            if key and key not in fields:
                fields[key] = row[1]
    parsed.labels = fields

    if fields.get("employee_name"):
        parsed.employee_name = _text(fields["employee_name"], 200) or parsed.employee_name
    parsed.document_no = _text(fields.get("document_no"), 64)
    parsed.leave_type_text = _text(fields.get("leave_type"), 200)
    parsed.qty_text = _text(fields.get("qty"), 64)
    parsed.endorsee_name = _text(fields.get("endorsee_name"), 200)
    parsed.result_status_text = _text(fields.get("status"), 200)
    parsed.link_url = pick_link(links)

    date_from, date_to, _be = parse_date_range(fields.get("request_date", ""))
    parsed.date_from, parsed.date_to = date_from, date_to or date_from
    parsed.time_from, parsed.time_to = parse_time_range(fields.get("request_time", ""))
    if fields.get("approve_date"):
        parsed.approve_date, _ = parse_thai_date(fields["approve_date"])

    # The approver's employee id lives in the greeting line, not in a label/value row.
    m = re.search(r"ผู้จัดการ[^\[]{0,40}\[\s*(\d{4,8})", blob)
    if m:
        parsed.approver_employee_id = m.group(1)

    # parse_status: no rows at all = a body we cannot read (FAILED); missing required labels = PARTIAL.
    if not rows:
        parsed.parse_status = "FAILED"
        parsed.parse_note = "no label rows in body"
        return parsed
    missing = [key for key in _REQUIRED.get(parsed.kind, ()) if not getattr(parsed, key)]
    if missing:
        parsed.parse_status = "PARTIAL"
        parsed.parse_note = "missing labels: " + ", ".join(missing)
    else:
        parsed.parse_status = "OK"
    return parsed


def message_key(parsed: ParsedMail, *, uid: int | None, uidvalidity: int | None, folder: str) -> str:
    """The `message_id` stored for a parsed mail. Synthesised when the header is missing, so the unique
    index still makes a re-run idempotent."""
    return parsed.message_id or f"imap:{folder}:{uidvalidity or 0}:{uid or 0}"


def item_values(parsed: ParsedMail, *, uid: int | None, uidvalidity: int | None,
                folder: str) -> dict[str, Any]:
    """The DB row for one parsed mail."""
    return {
        "message_id": message_key(parsed, uid=uid, uidvalidity=uidvalidity, folder=folder),
        "imap_uid": uid,
        "uidvalidity": uidvalidity,
        "mail_date": parsed.mail_date,
        "kind": parsed.kind,
        "employee_id": parsed.employee_id,
        "employee_name": parsed.employee_name,
        "document_no": parsed.document_no,
        "leave_type_text": parsed.leave_type_text,
        "date_from": parsed.date_from,
        "date_to": parsed.date_to,
        "time_from": parsed.time_from,
        "time_to": parsed.time_to,
        "qty_text": parsed.qty_text,
        "approver_employee_id": parsed.approver_employee_id,
        "endorsee_name": parsed.endorsee_name,
        "result_status_text": parsed.result_status_text,
        "approve_date": parsed.approve_date,
        "link_url": parsed.link_url,
        "parse_status": parsed.parse_status,
        "parse_note": parsed.parse_note,
    }


# ─── Payslip mails (task 072) ─────────────────────────────────────────────────────────────────────
# A payslip is NOT a leave kind: it has its own parser, its own two tables and its own notify phase, so
# `STORE_KINDS`, `leave_mail_items`, `leave_notifications`, the leave notify events and the leave report all
# stay exactly as they were. Nothing below can store an amount, a name, an attachment name or any bytes.

PAYSLIP_KIND = "PAYSLIP"
PAYSLIP_SUBJECT = re.compile(r"^\s*Payslip\s+for\b", re.IGNORECASE)
# `Payslip for <name> as of dd/mm/yyyy` — the period the mail announces, in the Gregorian calendar.
PAYSLIP_SUBJECT_PERIOD = re.compile(r"as\s+of\s+(\d{2})/(\d{2})/(\d{4})\s*$", re.IGNORECASE)
# The attachment name the task-072 probe validated over 33 real payslips:
# `Payslip-<yyyymmdd>-<digits>[(<n>)].<ext>`. The `(<n>)` suffix is **optional** (32 of 33 have none) and is
# ignored — two payslips of one period are told apart by `message_id`, never by the suffix. `<ext>` is
# matched case-insensitively.
PAYSLIP_FILENAME = re.compile(
    r"^Payslip-(\d{4})(\d{2})(\d{2})-(\d+)(?:\((\d+)\))?\.([A-Za-z0-9]{2,5})$", re.IGNORECASE)


@dataclass
class ParsedPayslip:
    """What the poller keeps about one payslip mail (task 072) — never a value, never an attachment name."""

    employee_id: str | None = None
    pay_period: date | None = None          # from the attachment name: the date the notice quotes
    subject_period: date | None = None      # from the Subject: cross-check only, never stored
    attachment_size: int | None = None
    parse_status: str = "OK"
    parse_note: str | None = None


def is_payslip_subject(subject: str) -> bool:
    """Task 072: `Payslip for … as of dd/mm/yyyy` is a payslip, not a leave item."""
    return bool(PAYSLIP_SUBJECT.match(subject or ""))


def payslip_subject_period(subject: str) -> date | None:
    """The `dd/mm/yyyy` at the end of the Subject.

    The real mails are Gregorian (33 of 33 in the probe), so the date is taken as written; a year over 2400
    is the Buddhist Era and loses 543, reusing the same cutoff the leave parser uses — a safety net only.
    """
    m = PAYSLIP_SUBJECT_PERIOD.search(subject or "")
    if not m:
        return None
    day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if year > 2400:
        year -= 543
    try:
        return date(year, month, day)
    except ValueError:
        return None


def parse_payslip_filename(name: str | None) -> tuple[date | None, str | None]:
    """`(pay_period, employee_id)` from an attachment name — `(None, None)` when it is not the shape.

    The filename date is `yyyymmdd` and is read as-is (no Buddhist-Era conversion).
    """
    m = PAYSLIP_FILENAME.match((name or "").strip())
    if not m:
        return None, None
    try:
        period = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        period = None
    return period, m.group(4) or None


def _parse_sexpr(text: str):
    """A tiny s-expression reader — enough for `BODYSTRUCTURE`, stdlib only."""
    pos = 0

    def skip_ws() -> None:
        nonlocal pos
        while pos < len(text) and text[pos] in " \r\n\t":
            pos += 1

    def parse_value():
        nonlocal pos
        skip_ws()
        if pos >= len(text):
            return None
        if text[pos] == "(":
            pos += 1
            items = []
            while True:
                skip_ws()
                if pos >= len(text):
                    break
                if text[pos] == ")":
                    pos += 1
                    break
                items.append(parse_value())
            return items
        if text[pos] == '"':
            pos += 1
            out = []
            while pos < len(text) and text[pos] != '"':
                if text[pos] == "\\" and pos + 1 < len(text):
                    pos += 1
                out.append(text[pos])
                pos += 1
            pos += 1
            return "".join(out)
        start = pos
        while pos < len(text) and text[pos] not in " \r\n\t()":
            pos += 1
        atom = text[start:pos]
        if atom.upper() == "NIL":
            return None
        if re.fullmatch(r"\d+", atom):
            return int(atom)
        return atom

    return parse_value()


def _part_params(node: list) -> dict[str, str]:
    """The MIME parameter pairs inside one part (`filename`, `name`, `charset`, …).

    RFC 2231 forms are normalised to the plain key: `filename*=utf-8''Payslip-….pdf` is decoded, and the
    continuations `filename*0*` / `filename*1*` are concatenated in the order they appear. The 33 real
    payslips all use the plain quoted form — this is only so an encoded name cannot slip past the parser.
    """
    params: dict[str, str] = {}

    def walk(item) -> None:
        if isinstance(item, list):
            if len(item) == 2 and all(isinstance(x, str) for x in item):
                key, value = item[0].lower(), item[1]
                if "*" in key:
                    charset, _, encoded = value.partition("''")
                    if encoded:
                        try:
                            value = encoded.encode("latin-1", "replace").decode(charset or "utf-8",
                                                                                "replace")
                        except Exception:  # noqa: BLE001 - an odd charset must never crash a run
                            value = encoded
                    params[re.sub(r"\*\d*\*?$", "", key)] = params.get(re.sub(r"\*\d*\*?$", "", key), "") + value
                else:
                    params.setdefault(key, value)
            for sub in item:
                walk(sub)

    walk(node)
    return params


def _collect_parts(node, out: list[dict]) -> None:
    """Every leaf part of a BODYSTRUCTURE.

    A leaf part always carries at least type, subtype, params, id and description, so a node shorter than 4
    elements is a MIME **parameter pair** (`("name" "x.pdf")`) and never a part. Getting that distinction
    wrong printed an attachment name once (2026-10-12, 072 probe) — do not weaken it.
    """
    if not isinstance(node, list):
        return
    if len(node) >= 4 and isinstance(node[0], str) and isinstance(node[1], str):
        params = _part_params(node)
        out.append({
            "type": node[0].lower(),
            "subtype": node[1].lower(),
            "size": node[6] if len(node) >= 7 and isinstance(node[6], int) else None,
            "filename": params.get("filename") or params.get("name"),
        })
    for item in node:
        if isinstance(item, list):
            _collect_parts(item, out)


def structure_parts(raw: bytes) -> list[dict]:
    """The leaf parts of a `BODYSTRUCTURE` response (empty list when it cannot be read)."""
    text = raw.decode("latin-1", "replace") if raw else ""
    idx = text.upper().find("BODYSTRUCTURE")
    if idx < 0:
        return []
    start = text.find("(", idx)
    if start < 0:
        return []
    node = _parse_sexpr(text[start:])
    parts: list[dict] = []
    if isinstance(node, list):
        _collect_parts(node, parts)
    return parts


def payslip_message_key(*, message_id: str | None, uid: int | None, uidvalidity: int | None,
                        folder: str) -> str:
    """The stored `message_id`, synthesised when the header is missing (same rule as the leave path)."""
    return message_id or f"imap:{folder}:{uidvalidity or 0}:{uid or 0}"


def parse_payslip(*, subject: str, structure: bytes | None, message_id: str | None = None,
                  uid: int | None = None, uidvalidity: int | None = None,
                  folder: str = "INBOX") -> tuple[ParsedPayslip, str]:
    """`(parsed, message_id)` for one payslip mail, from the Subject and the MIME structure **only**.

    The body is never parsed (it names the national-id password) and the attachment is never fetched. Both
    stored values come from the attachment name; the Subject date is a cross-check whose mismatch downgrades
    the row to `PARTIAL` (the attachment date is the one used).
    """
    key = payslip_message_key(message_id=message_id, uid=uid, uidvalidity=uidvalidity, folder=folder)
    parsed = ParsedPayslip()
    parsed.subject_period = payslip_subject_period(subject)

    pdfs = [p for p in structure_parts(structure or b"")
            if p["type"] == "application" and p["subtype"] == "pdf"]
    if len(pdfs) != 1:
        parsed.parse_status = "FAILED"
        parsed.parse_note = f"expected exactly one PDF part, found {len(pdfs)}"
        return parsed, key

    pdf = pdfs[0]
    parsed.attachment_size = pdf["size"]
    parsed.pay_period, parsed.employee_id = parse_payslip_filename(pdf["filename"])
    if parsed.pay_period is None or parsed.employee_id is None:
        parsed.parse_status = "FAILED"
        parsed.parse_note = ("attachment name is not in the "
                             "Payslip-<yyyymmdd>-<digits>[(<n>)].<ext> shape"
                             if pdf["filename"] else "the structure has no attachment name")
        return parsed, key
    if parsed.subject_period is not None and parsed.subject_period != parsed.pay_period:
        parsed.parse_status = "PARTIAL"
        parsed.parse_note = "the Subject date differs from the attachment date; the attachment date is used"
    return parsed, key


def payslip_item_values(parsed: ParsedPayslip, *, message_key: str, uid: int | None,
                        uidvalidity: int | None, mail_date: datetime | None) -> dict[str, Any]:
    """The DB row for one parsed payslip — the column list is closed on purpose."""
    return {
        "message_id": message_key,
        "imap_uid": uid,
        "uidvalidity": uidvalidity,
        "mail_date": mail_date,
        "employee_id": parsed.employee_id,
        "pay_period": parsed.pay_period,
        "attachment_size": parsed.attachment_size,
        "parse_status": parsed.parse_status,
        "parse_note": parsed.parse_note,
    }


def payslip_notice_text(pay_period: date | None, portal_url: str) -> str:
    """The Thai notice for one payslip period: the period, plus the HR link only when one is configured.

    Fixed text on purpose — no amount, no employee name, no attachment name, never a password. The date is
    Gregorian (never the Buddhist year the leave notices use), as the Subject writes it.
    """
    stamp = f"{pay_period.day:02d}/{pay_period.month:02d}/{pay_period.year}" if pay_period else "ไม่ทราบงวด"
    lines = [f"สลิปเงินเดือนงวดวันที่ {stamp} ส่งถึงอีเมลของคุณแล้ว"]
    if portal_url:
        lines.append(f"ดูรายละเอียดได้ที่ระบบ HR: {portal_url}")
    return "\n".join(lines)


# The header tuple the poller reads for every candidate UID: `(subject, mail_date, message_id)`.
Headers = dict[str, tuple[str, datetime | None, str | None]]


def payslip_scan(source: MailSource, uids: list[bytes]) -> tuple[Headers, dict[str, bytes]]:
    """`(headers, structures)` for the UIDs that are payslips — **never a body, never the PDF part**.

    A source that cannot read headers itself yields `({}, {})`, and then no mail is classified as a payslip:
    everything is fetched whole and counted as OTHER, exactly as before task 072.
    """
    fetch_headers = getattr(source, "fetch_headers", None)
    fetch_structures = getattr(source, "fetch_structures", None)
    if not callable(fetch_headers) or not callable(fetch_structures) or not uids:
        return {}, {}
    headers = fetch_headers(uids) or {}
    payslip_uids = [uid for uid in headers
                    if is_payslip_subject(headers[uid][0] if headers[uid] else "")]
    if not payslip_uids:
        return headers, {}
    return headers, (fetch_structures([uid.encode() for uid in payslip_uids]) or {})


def payslip_rows(headers: Headers, structures: dict[str, bytes], *, uids: list[bytes],
                 uidvalidity: int | None, folder: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The DB rows for the payslips among `uids`, plus count-only statistics."""
    rows: list[dict[str, Any]] = []
    counts: dict[str, Any] = {"processed": 0, "by_parse_status": {k: 0 for k in PARSE_STATUSES},
                              "no_structure": 0}
    for uid in uids:
        key = uid.decode() if isinstance(uid, bytes) else str(uid)
        subject, mail_date, message_id = headers.get(key, ("", None, None))
        if not is_payslip_subject(subject):
            continue
        parsed, message_key = parse_payslip(subject=subject, structure=structures.get(key),
                                            message_id=message_id, uid=int(key),
                                            uidvalidity=uidvalidity, folder=folder)
        counts["processed"] += 1
        counts["by_parse_status"][parsed.parse_status] = counts["by_parse_status"].get(parsed.parse_status, 0) + 1
        if key not in structures:
            counts["no_structure"] += 1
        rows.append(payslip_item_values(parsed, message_key=message_key, uid=int(key),
                                        uidvalidity=uidvalidity, mail_date=mail_date))
    return rows, counts


def payslip_involves(parsed: ParsedPayslip, allowlist: tuple[str, ...]) -> bool:
    """Task 072: a payslip involves its own employee only — a payslip has no approver field."""
    return bool(parsed.employee_id) and parsed.employee_id in allowlist


async def insert_payslips(db: AsyncSession, rows: list[dict[str, Any]]) -> int:
    """Store the payslip rows; `message_id` UNIQUE makes a re-run a no-op."""
    inserted = 0
    for values in rows:
        stmt = pg_insert(PayslipMailItem).values(**values).on_conflict_do_nothing(
            index_elements=["message_id"])
        result = await db.execute(stmt)
        inserted += result.rowcount or 0
    return inserted


# ─── IMAP source ──────────────────────────────────────────────────────────────────────────────────

class MailSource(Protocol):
    """The only mailbox operations the poller is allowed to perform (read-only)."""

    def select_readonly(self, folder: str) -> tuple[int, int | None]: ...
    def from_uids(self, sender: str) -> list[bytes]: ...
    def fetch_many(self, uids: list[bytes]) -> list[bytes]: ...
    def fetch_flags(self, uids: list[bytes]) -> dict[str, str]: ...
    def logout(self) -> None: ...
    # Task 072. Both are optional for a source: the poller asks for them with `getattr` and falls back to
    # the 068 behaviour (every mail fetched whole, payslips counted as OTHER) when a source cannot read a
    # header or a BODYSTRUCTURE on its own. That keeps `body-only` sources — the fakes of the 068/070/071
    # suites — working unchanged.
    def fetch_headers(self, uids: list[bytes]) -> dict[str, tuple[str, datetime | None, str | None]]: ...
    def fetch_structures(self, uids: list[bytes]) -> dict[str, bytes]: ...


def _fetch_items(data: list) -> list[tuple[str, bytes]]:
    """`[(uid, payload)]` from one imaplib fetch response.

    imaplib returns a **tuple** `(head, literal)` when the response carries a literal (a header section
    does) and a plain **bytes** element when it is inline (`BODYSTRUCTURE` is) — both are handled.
    """
    out: list[tuple[str, bytes]] = []
    for entry in data or []:
        if isinstance(entry, bytes):
            head, payload = entry, b""
        elif isinstance(entry, tuple):
            head = entry[0] if entry and isinstance(entry[0], bytes) else b""
            payload = entry[1] if len(entry) > 1 and isinstance(entry[1], bytes) else b""
        else:
            continue
        m = re.search(rb"UID (\d+)", head)
        if m:
            out.append((m.group(1).decode(), head + payload))
    return out


def _header_message(raw: bytes):
    """A Message built from a **header-only** fetch (never a body), or `None` when nothing is readable.

    The literal the server sends starts right after the `{<n>}` length marker, and the **first** header line
    is glued to it (`… {137}Subject: …`) so it has no line start. Starting at the first line-start header
    name therefore silently drops the Subject — which is exactly what made the real mailbox report
    `payslips: 0` with every field but the Subject filled in (fix round 1, 2026-10-12). Start at the marker
    of the prefix line; keep the line-start search only for an inline (marker-less) response.
    """
    text = raw.decode("latin-1", "replace")
    end_of_first_line = text.find("\r\n")
    prefix = text[:end_of_first_line] if end_of_first_line >= 0 else text
    marker = re.search(r"\{(\d+)\}", prefix)
    if marker is not None:
        text = text[marker.end():]
    else:
        found = re.search(r"(?m)^[A-Za-z][A-Za-z-]*:", text)
        text = text[found.start():] if found else ""
    cut = text.find("\r\n\r\n")
    if cut >= 0:
        text = text[:cut]
    try:
        return email.message_from_bytes(text.encode("latin-1", "replace"), policy=email.policy.default)
    except Exception:  # noqa: BLE001 - a broken header must never crash a run
        return email.message_from_bytes(text.encode("latin-1", "replace"))


def _default_connect(host: str, port: int, security: str):
    import imaplib

    if security == "ssl":
        return imaplib.IMAP4_SSL(host, port)
    conn = imaplib.IMAP4(host, port)
    if security == "starttls":
        conn.starttls(ssl.create_default_context())  # default context: certificate is verified
    return conn


class ExchangeImapSource:
    """A thin read-only wrapper over `imaplib`. Never issues a mutating command."""

    def __init__(self, *, host: str, port: int, security: str, user: str, password: str,
                 connect_factory: Callable[[str, int, str], Any] | None = None) -> None:
        self._host = host
        self._port = port
        self._security = security
        self._user = user
        self._password = password
        self._connect_factory = connect_factory or _default_connect
        self._conn: Any = None

    def connect(self) -> None:
        factory = self._connect_factory
        self._conn = factory(self._host, self._port, self._security)
        try:
            self._conn.login(self._user, self._password)
        except Exception:
            # never include the password in an error; imaplib's own message is safe
            raise

    def select_readonly(self, folder: str) -> tuple[int, int | None]:
        typ, data = self._conn.select(folder, readonly=True)
        if typ != "OK":
            raise PollError(f"cannot open folder (server said {typ!r})")
        exists = int(data[0]) if data and data[0] else 0
        uidvalidity = None
        try:
            resp = self._conn.response("UIDVALIDITY")
            if resp and resp[1] and resp[1][0]:
                uidvalidity = int(resp[1][0])
        except Exception:  # noqa: BLE001
            uidvalidity = None
        return exists, uidvalidity

    def from_uids(self, sender: str) -> list[bytes]:
        typ, data = self._conn.uid("search", None, "HEADER", "From", f'"{sender}"')
        if typ != "OK":
            raise PollError(f"SEARCH failed (server said {typ!r})")
        return data[0].split() if data and data[0] else []

    def fetch_many(self, uids: list[bytes]) -> list[bytes]:
        out: list[bytes] = []
        for i in range(0, len(uids), FETCH_BATCH):
            chunk = uids[i:i + FETCH_BATCH]
            typ, data = self._conn.uid("fetch", b",".join(chunk), "(BODY.PEEK[])")
            if typ != "OK":
                continue
            j = 0
            while j < len(data or []):
                item = data[j]
                if isinstance(item, tuple):
                    out.append(bytes(item[1]))
                    j += 2  # the tuple is followed by a separate b' UID n)' element
                else:
                    j += 1
        return out

    def fetch_headers(self, uids: list[bytes]) -> dict[str, tuple[str, datetime | None, str | None]]:
        """`{uid: (Subject, Date, Message-ID)}` for the given UIDs — headers only, never a body.

        The poller needs all three before it decides whether a mail is a payslip, and a payslip's body must
        never be fetched (task 072 item 6): the Subject says `Payslip for …`, the Date orders the notices and
        the Message-ID is the idempotency key.
        """
        result: dict[str, tuple[str, datetime | None, str | None]] = {}
        for i in range(0, len(uids), FETCH_BATCH):
            chunk = uids[i:i + FETCH_BATCH]
            typ, data = self._conn.uid("fetch", b",".join(chunk),
                                       "(UID BODY.PEEK[HEADER.FIELDS (SUBJECT DATE MESSAGE-ID)])")
            if typ != "OK":
                continue
            for uid, header in _fetch_items(list(data or [])):
                msg = _header_message(header)
                result[uid] = (decoded_header(msg, "Subject"), parse_date_header(msg.get("Date")),
                               _text(msg.get("Message-ID"), 998)) if msg is not None else ("", None, None)
        return result

    def fetch_structures(self, uids: list[bytes]) -> dict[str, bytes]:
        """`{uid: BODYSTRUCTURE response}` — the MIME structure only; the PDF part is never requested."""
        result: dict[str, bytes] = {}
        for i in range(0, len(uids), FETCH_BATCH):
            chunk = uids[i:i + FETCH_BATCH]
            typ, data = self._conn.uid("fetch", b",".join(chunk), "(UID BODYSTRUCTURE)")
            if typ != "OK":
                continue
            for uid, structure in _fetch_items(list(data or [])):
                result[uid] = structure
        return result

    def fetch_flags(self, uids: list[bytes]) -> dict[str, str]:
        result: dict[str, str] = {}
        for i in range(0, len(uids), FETCH_BATCH):
            chunk = uids[i:i + FETCH_BATCH]
            typ, data = self._conn.uid("fetch", b",".join(chunk), "(FLAGS)")
            if typ != "OK":
                continue
            buf = b""
            for item in data or []:
                if isinstance(item, tuple):
                    buf += bytes(item[0]) + b" "
                elif isinstance(item, (bytes, bytearray)):
                    buf += bytes(item) + b" "
            for m in re.finditer(rb"UID (\d+) FLAGS \(([^)]*)\)", buf):
                result[m.group(1).decode()] = m.group(2).decode()
        return result

    def logout(self) -> None:
        try:
            self._conn.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._conn.logout()
        except Exception:  # noqa: BLE001
            pass


# ─── Counts ───────────────────────────────────────────────────────────────────────────────────────

def _empty_counts() -> dict[str, Any]:
    return {
        "from_sender": 0,
        "processed": 0,
        "inserted": 0,
        "other": 0,
        # Task 072: payslips have their own counters so nothing about the leave numbers moves.
        "payslips": 0,
        "payslips_inserted": 0,
        "by_kind": {k: 0 for k in STORE_KINDS},
        "by_parse_status": {k: 0 for k in PARSE_STATUSES},
        "payslip_by_parse_status": {k: 0 for k in PARSE_STATUSES},
    }


def _bump(counts: dict[str, Any], parsed: ParsedMail) -> None:
    counts["processed"] += 1
    counts["by_kind"][parsed.kind] = counts["by_kind"].get(parsed.kind, 0) + 1
    counts["by_parse_status"][parsed.parse_status] = counts["by_parse_status"].get(parsed.parse_status, 0) + 1


def _in_backfill_window(mail_date: datetime | None, cutoff_day: date) -> bool:
    if mail_date is None:
        return False
    return mail_date.astimezone(BANGKOK_TZ).date() >= cutoff_day


# ─── The poll ─────────────────────────────────────────────────────────────────────────────────────

async def _get_state(db: AsyncSession, folder: str) -> LeaveMailState:
    row = (await db.execute(select(LeaveMailState).where(LeaveMailState.folder == folder))).scalar_one_or_none()
    if row is None:
        row = LeaveMailState(folder=folder, last_counts={})
        db.add(row)
        await db.flush()
    return row


async def _try_lock(db: AsyncSession) -> bool:
    """Take the run-wide advisory lock (task 068 item 8). Both phases are inside it."""
    return bool(await db.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LEAVE_MAIL_LOCK_KEY}))


async def _unlock(db: AsyncSession) -> None:
    try:
        await db.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": LEAVE_MAIL_LOCK_KEY})
    except Exception:  # noqa: BLE001 - an unlock failure must never turn a good run into a failure
        pass


async def _poll_work(db: AsyncSession, source: MailSource, *, folder: str, sender: str, backfill_days: int,
                     now: datetime, exists: int, uidvalidity: int | None, uids: list[bytes]) -> dict[str, Any]:
    """The poll itself (no lock, no unlock): find candidates, parse, upsert, update the state row."""
    counts = _empty_counts()
    counts["from_sender"] = len(uids)
    counts["folder_exists"] = exists
    counts["uidvalidity"] = uidvalidity
    state = await _get_state(db, folder)
    rescan = state.uidvalidity is None or state.uidvalidity != uidvalidity
    last_uid = 0 if rescan else int(state.last_uid or 0)
    cutoff_day = now.astimezone(BANGKOK_TZ).date() - timedelta(days=max(0, backfill_days))
    candidates = [u for u in uids if int(u) > last_uid]

    for i in range(0, len(candidates), FETCH_BATCH):
        chunk = candidates[i:i + FETCH_BATCH]
        # Task 072: the headers of every candidate are read first, so a payslip is never fetched as a body
        # (its body names the national-id password) and its PDF part is never requested at all.
        headers, structures = payslip_scan(source, chunk)
        pay_rows, pay_counts = payslip_rows(headers, structures, uids=chunk,
                                            uidvalidity=uidvalidity, folder=folder)
        if pay_rows:
            counts["payslips"] += pay_counts["processed"]
            for key, value in pay_counts["by_parse_status"].items():
                counts["payslip_by_parse_status"][key] += value
            if rescan:
                pay_rows = [r for r in pay_rows if _in_backfill_window(r["mail_date"], cutoff_day)]
            counts["payslips_inserted"] += await insert_payslips(db, pay_rows)
        body_uids = [u for u in chunk if u.decode() not in structures]
        raws = source.fetch_many(body_uids) if body_uids else []
        for uid_bytes, raw in zip(body_uids, raws):
            parsed = parse_mail(raw)
            if parsed.kind not in STORE_KINDS:
                counts["other"] += 1
                continue
            if rescan and not _in_backfill_window(parsed.mail_date, cutoff_day):
                continue
            uid_int = int(uid_bytes)
            stmt = pg_insert(LeaveMailItem).values(
                **item_values(parsed, uid=uid_int, uidvalidity=uidvalidity, folder=folder)
            ).on_conflict_do_nothing(index_elements=["message_id"])
            result = await db.execute(stmt)
            counts["inserted"] += result.rowcount or 0
            _bump(counts, parsed)

    max_uid = max((int(u) for u in uids), default=int(state.last_uid or 0))
    state.uidvalidity = uidvalidity
    state.last_uid = max(max_uid, int(state.last_uid or 0))
    state.last_run_at = now
    state.last_counts = dict(counts)
    await db.commit()
    return counts


async def poll_once(
    source: MailSource,
    session_factory: Callable[[], AsyncSession],
    *,
    folder: str,
    sender: str,
    backfill_days: int = DEFAULT_BACKFILL_DAYS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """One poll. Returns a count-only summary (never any mail value)."""
    now = now or datetime.now(timezone.utc)
    exists, uidvalidity = source.select_readonly(folder)
    uids = source.from_uids(sender)

    async with session_factory() as db:
        if not await _try_lock(db):
            counts = _empty_counts()
            counts.update({"from_sender": len(uids), "folder_exists": exists, "uidvalidity": uidvalidity,
                           "status": "locked", "exit_code": 0})
            return counts
        try:
            counts = await _poll_work(db, source, folder=folder, sender=sender, backfill_days=backfill_days,
                                      now=now, exists=exists, uidvalidity=uidvalidity, uids=uids)
        finally:
            await _unlock(db)

    counts["status"] = "ok"
    counts["exit_code"] = 0
    return counts


def dry_run(source: MailSource, *, folder: str, sender: str) -> dict[str, Any]:
    """Read-only: parse everything from the sender, write nothing, print counts only."""
    counts = _empty_counts()
    exists, uidvalidity = source.select_readonly(folder)
    uids = source.from_uids(sender)
    counts["from_sender"] = len(uids)
    counts["folder_exists"] = exists
    counts["uidvalidity"] = uidvalidity
    counts["buddhist_year_dates"] = 0
    flags_before = source.fetch_flags(uids)
    for i in range(0, len(uids), FETCH_BATCH):
        chunk = uids[i:i + FETCH_BATCH]
        headers, structures = payslip_scan(source, chunk)
        pay_rows, pay_counts = payslip_rows(headers, structures, uids=chunk,
                                            uidvalidity=uidvalidity, folder=folder)
        counts["payslips"] += len(pay_rows)
        for key, value in pay_counts["by_parse_status"].items():
            counts["payslip_by_parse_status"][key] += value
        body_uids = [u for u in chunk if u.decode() not in structures]
        raws = source.fetch_many(body_uids) if body_uids else []
        for raw in raws:
            parsed = parse_mail(raw)
            if parsed.kind not in STORE_KINDS:
                counts["other"] += 1
                continue
            if parsed.date_from is not None and parsed.mail_date is not None:
                # detect the date style from the raw label without printing any value
                _d, was_be = parse_thai_date(parsed.labels.get("request_date", ""))
                if was_be:
                    counts["buddhist_year_dates"] += 1
            _bump(counts, parsed)
    flags_after = source.fetch_flags(uids)
    changed = [uid for uid in flags_before if flags_before[uid] != flags_after.get(uid)]
    counts["seen_flags_changed"] = len(changed)
    counts["exit_code"] = 0
    return counts


# ─── LINE notices (task 070) ──────────────────────────────────────────────────────────────────────

EVENT_REQUEST = "REQUEST_TO_APPROVER"
EVENT_RESULT = "RESULT_TO_EMPLOYEE"
EVENT_CANCEL = "CANCEL_TO_EMPLOYEE"
EVENTS = (EVENT_REQUEST, EVENT_RESULT, EVENT_CANCEL)
# Task 072: the payslip phase has its own single event, and adds one outcome to 070's vocabulary.
EVENT_PAYSLIP = "PAYSLIP_TO_EMPLOYEE"
EVENT_PAYSLIP_SAME_PERIOD = "skipped_same_period"
PAYSLIP_OUTCOMES = ("delivered", "skipped_not_friend", "skipped_not_bound", "skipped_no_token",
                    "skipped_no_recipient", "skipped_too_old", "failed", EVENT_PAYSLIP_SAME_PERIOD)
# Sorting a payslip whose Date header is missing: oldest, so a dated sibling always wins the period's notice.
_OLDEST = datetime.min.replace(tzinfo=timezone.utc)

# The outcome vocabulary recorded in `leave_notifications` (`would_send` is used by --dry-run only).
OUTCOMES = ("delivered", "skipped_not_friend", "skipped_not_bound", "skipped_no_token",
            "skipped_no_recipient", "skipped_too_old", "failed")
RETRY_SKIPS = ("skipped_not_friend", "skipped_not_bound")  # retried every run while inside the window
MAX_ATTEMPTS = 3                                           # `failed` is retried up to this many attempts

FOOTER_REQUEST = "กรุณาพิจารณาในระบบ e-Leave"
FOOTER_CHECK = "กรุณาตรวจสอบสถานะในระบบ e-Leave"


def _thai_date(value: date | None) -> str | None:
    """`dd/mm/yyyy` in the Buddhist year (the year the mail itself uses)."""
    if value is None:
        return None
    return f"{value.day:02d}/{value.month:02d}/{value.year + 543}"


def _date_line(date_from: date | None, date_to: date | None) -> str | None:
    start = _thai_date(date_from)
    if start is None:
        return None
    end = _thai_date(date_to) or start
    return f"วันที่ลา {start} – {end}"


def status_is_approved(text: str | None) -> bool:
    """The approved word as sent, compared on the Thai part (`อนุมัติ`) or the English part (`Approved`).

    Comparing the **whole part**, not a substring, so a hypothetical `ไม่อนุมัติ Not Approved` is not
    mistaken for approved (a rejected mail has never been seen — its wording is not guessed).
    """
    value = (text or "").strip()
    if not value:
        return False
    thai = "".join(re.findall(r"[\u0e00-\u0e7f]+", value))
    english = re.sub(r"[\u0e00-\u0e7f]+", " ", value).strip(" -–—/:")
    return thai == "อนุมัติ" or english.lower() == "approved"


def notice_for(item: LeaveMailItem) -> tuple[str, str | None, str]:
    """`(event, recipient_employee_id, text)` for one stored leave item (plain, short Thai)."""
    if item.kind == "REQUEST":
        lines = ["มีใบลารออนุมัติ"]
        if item.employee_name:
            lines.append(f"จาก {item.employee_name}")
        date_line = _date_line(item.date_from, item.date_to)
        if date_line:
            lines.append(date_line)
        lines.append(FOOTER_REQUEST)
        return EVENT_REQUEST, item.approver_employee_id, "\n".join(lines)
    if item.kind == "RESULT":
        if status_is_approved(item.result_status_text):
            lines = ["ใบลาของคุณได้รับอนุมัติแล้ว"]
            date_line = _date_line(item.date_from, item.date_to)
            if date_line:
                lines.append(date_line)
        else:
            lines = ["มีผลการพิจารณาใบลาของคุณแล้ว", FOOTER_CHECK]
        return EVENT_RESULT, item.employee_id, "\n".join(lines)
    if item.kind == "CANCEL":
        start = _thai_date(item.date_from)
        if start:
            end = _thai_date(item.date_to) or start
            text = f"ใบลาของคุณวันที่ {start} – {end} ถูกยกเลิกแล้ว"
        else:
            text = "ใบลาของคุณถูกยกเลิกแล้ว"
        return EVENT_CANCEL, item.employee_id, text
    raise ValueError(f"unknown kind {item.kind!r}")


def notice_recipient(kind: str, employee_id: str | None,
                     approver_employee_id: str | None) -> tuple[str | None, str | None]:
    """`(event, recipient_employee_id)` for a parsed/stored item, without building the text."""
    if kind == "REQUEST":
        return EVENT_REQUEST, approver_employee_id
    if kind == "RESULT":
        return EVENT_RESULT, employee_id
    if kind == "CANCEL":
        return EVENT_CANCEL, employee_id
    return None, None


async def binding_line_user_id(db: AsyncSession, employee_id: str | None) -> str | None:
    """The `line_user_id` of the employee's APPROVED binding, newest row wins (same rule as task 018)."""
    if not employee_id:
        return None
    return (await db.execute(
        select(LineBinding.line_user_id)
        .where(LineBinding.employee_id == employee_id)
        .where(LineBinding.status == "APPROVED")
        .order_by(LineBinding.created_at.desc())
        .limit(1)
    )).scalar_one_or_none()


def _within_max_age(mail_date: datetime | None, max_age_hours: int, now: datetime) -> bool:
    if mail_date is None:
        return True          # no date to judge by: keep it rather than silently dropping it
    return (now - mail_date) <= timedelta(hours=max(0, max_age_hours))  # a future date is "within"


def _next_action(existing: LeaveNotification | None, within_window: bool) -> str:
    """`send` or `final` for one (item, event) — the retry rules of task 070 item 7."""
    if existing is None:
        return "send"
    if existing.outcome in ("delivered", "skipped_no_token", "skipped_no_recipient", "skipped_too_old"):
        return "final"
    if existing.outcome == "failed":
        return "send" if (existing.attempts or 0) < MAX_ATTEMPTS else "final"
    if existing.outcome in RETRY_SKIPS:
        return "send" if within_window else "final"
    return "final"


def _default_line_sender():
    # imported lazily so the poller module does not pull the whole LINE router in at import time
    from app.line_router import send_line_text_notification

    return send_line_text_notification


async def notify_once(db: AsyncSession, *, enabled: bool, max_age_hours: int, now: datetime,
                      line_sender=None, dry_run: bool = False,
                      only_employees: Iterable[str] = (), ignore_age: bool = False,
                      text_prefix: str = "", detail_tag: str | None = None,
                      item_ids: Iterable[Any] | None = None) -> dict[str, Any]:
    """Send the leave notices still owed (or, in `dry_run`, count what it would send).

    Writes one `leave_notifications` row per notice (every outcome, including skips), each in its own
    transaction. `enabled=false` sends nothing and records nothing.

    Task 071 pilot switches: `only_employees` restricts the recipients handled (others are counted in
    `outside_pilot` and get no row/LINE call); `ignore_age` drops the 48-hour window; `text_prefix`
    prefixes the sent text; `detail_tag` overrides `outcome_detail`; `item_ids` restricts to those items.
    """
    only = tuple(only_employees)
    want_ids = set(item_ids) if item_ids is not None else None
    counts: dict[str, Any] = {
        "enabled": bool(enabled), "items": 0, "attempted": 0, "line_calls": 0, "outside_pilot": 0,
        "by_event": {event: 0 for event in EVENTS}, "by_outcome": {},
    }
    if not enabled:
        return counts
    line_sender = line_sender or _default_line_sender()

    items = (await db.execute(
        select(LeaveMailItem)
        .where(LeaveMailItem.parse_status.in_(("OK", "PARTIAL")))
        .where(LeaveMailItem.kind.in_(STORE_KINDS))
    )).scalars().all()
    if want_ids is not None:
        items = [item for item in items if item.id in want_ids]
    counts["items"] = len(items)
    existing = {(row.item_id, row.event): row
                for row in (await db.execute(select(LeaveNotification))).scalars().all()}

    async def record(item: LeaveMailItem, event: str, recipient: str | None, outcome: str,
                     detail: str | None) -> None:
        counts["attempted"] += 1
        counts["by_event"][event] = counts["by_event"].get(event, 0) + 1
        counts["by_outcome"][outcome] = counts["by_outcome"].get(outcome, 0) + 1
        if dry_run:
            return
        row = existing.get((item.id, event))
        if row is None:
            row = LeaveNotification(item_id=item.id, event=event, recipient_employee_id=recipient,
                                    outcome=outcome, outcome_detail=detail_tag or detail, attempts=0)
            db.add(row)
            existing[(item.id, event)] = row
        row.outcome = outcome
        row.outcome_detail = detail_tag or detail
        row.attempts = (row.attempts or 0) + 1
        row.last_attempt_at = now
        if outcome == "delivered":
            row.delivered_at = now
        await db.commit()  # one notice = one transaction

    for item in items:
        event, recipient, text = notice_for(item)
        if only and recipient not in only:
            counts["outside_pilot"] += 1
            continue
        within = True if ignore_age else _within_max_age(item.mail_date, max_age_hours, now)
        if _next_action(existing.get((item.id, event)), within) != "send":
            continue
        if not within:
            await record(item, event, recipient, "skipped_too_old", None)
            continue
        if recipient is None:
            await record(item, event, recipient, "skipped_no_recipient", None)
            continue
        line_user = await binding_line_user_id(db, recipient)
        if not line_user:
            await record(item, event, recipient, "skipped_not_bound", None)
            continue
        if dry_run:
            await record(item, event, recipient, "would_send", None)
            continue
        outcome, detail = await line_sender(line_user, text_prefix + text, db)
        counts["line_calls"] += 1
        await record(item, event, recipient, outcome, detail)
    return counts


async def notify_payslips_once(db: AsyncSession, *, enabled: bool, max_age_hours: int, now: datetime,
                               portal_url: str = "", line_sender=None, dry_run: bool = False,
                               only_employees: Iterable[str] = (), ignore_age: bool = False,
                               text_prefix: str = "", detail_tag: str | None = None,
                               item_ids: Iterable[Any] | None = None) -> dict[str, Any]:
    """Send the payslip notices still owed — one per person per pay period (task 072 item 5).

    HR may send two payslips for one month (split income): the **first item in mail-date order** (ties by
    IMAP UID) carries the notice, every later item of that period is recorded as `skipped_same_period` so the
    number of payslips stays visible. Retry rules, the 48-hour window, the allowlist and the send path are
    070's, unchanged; `enabled=false` sends nothing and records nothing.
    """
    only = tuple(only_employees)
    want_ids = set(item_ids) if item_ids is not None else None
    counts: dict[str, Any] = {"enabled": bool(enabled), "items": 0, "periods": 0, "attempted": 0,
                              "line_calls": 0, "outside_pilot": 0, "same_period": 0, "by_outcome": {}}
    if not enabled:
        return counts
    line_sender = line_sender or _default_line_sender()

    items = (await db.execute(
        select(PayslipMailItem).where(PayslipMailItem.parse_status.in_(("OK", "PARTIAL")))
    )).scalars().all()
    if want_ids is not None:
        items = [item for item in items if item.id in want_ids]
    counts["items"] = len(items)

    groups: dict[tuple[str | None, date | None], list[PayslipMailItem]] = {}
    for item in items:
        groups.setdefault((item.employee_id, item.pay_period), []).append(item)

    existing = (await db.execute(select(PayslipNotification))).scalars().all()
    notices = {(row.recipient_employee_id, row.pay_period): row for row in existing
               if row.outcome != EVENT_PAYSLIP_SAME_PERIOD}
    already_extra = {row.item_id for row in existing if row.outcome == EVENT_PAYSLIP_SAME_PERIOD}

    async def write(item: PayslipMailItem, recipient: str | None, period: date | None, outcome: str,
                    detail: str | None) -> None:
        counts["attempted"] += 1
        counts["by_outcome"][outcome] = counts["by_outcome"].get(outcome, 0) + 1
        if dry_run:
            return
        row = notices.get((recipient, period)) if outcome != EVENT_PAYSLIP_SAME_PERIOD else None
        if row is None:
            row = PayslipNotification(item_id=item.id, recipient_employee_id=recipient, pay_period=period,
                                      outcome=outcome, outcome_detail=detail_tag or detail, attempts=0)
            db.add(row)
            if outcome != EVENT_PAYSLIP_SAME_PERIOD:
                notices[(recipient, period)] = row
        row.outcome = outcome
        row.outcome_detail = detail_tag or detail
        row.attempts = (row.attempts or 0) + 1
        row.last_attempt_at = now
        if outcome == "delivered":
            row.delivered_at = now
        await db.commit()  # one notice = one transaction

    for (recipient, period), group in groups.items():
        counts["periods"] += 1
        ordered = sorted(group, key=lambda i: (i.mail_date or _OLDEST, i.imap_uid or 0))
        winner, extras = ordered[0], ordered[1:]
        if only and recipient not in only:
            counts["outside_pilot"] += 1
            continue                     # an outsider gets no row at all, exactly like the leave pilot
        within = True if ignore_age else _within_max_age(winner.mail_date, max_age_hours, now)
        if _next_action(notices.get((recipient, period)), within) == "send":
            if not within:
                await write(winner, recipient, period, "skipped_too_old", None)
            elif recipient is None:
                await write(winner, recipient, period, "skipped_no_recipient", None)
            else:
                line_user = await binding_line_user_id(db, recipient)
                if not line_user:
                    await write(winner, recipient, period, "skipped_not_bound", None)
                elif dry_run:
                    await write(winner, recipient, period, "would_send", None)
                else:
                    text = text_prefix + payslip_notice_text(period, portal_url)
                    outcome, detail = await line_sender(line_user, text, db)
                    counts["line_calls"] += 1
                    await write(winner, recipient, period, outcome, detail)
        for item in extras:
            if item.id in already_extra:
                continue
            await write(item, recipient, period, EVENT_PAYSLIP_SAME_PERIOD,
                        "another payslip of the same period")
            counts["same_period"] += 1
    return counts


async def poll_and_notify(
    source: MailSource,
    session_factory: Callable[[], AsyncSession],
    *,
    folder: str,
    sender: str,
    backfill_days: int,
    notify_enabled: bool,
    notify_max_age_hours: int,
    with_notify: bool = True,
    only_employees: Iterable[str] = (),
    payslip_notify_enabled: bool = False,
    payslip_portal_url: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    """One run of both phases under a single advisory lock (the notify phase never rolls back the poll)."""
    now = now or datetime.now(timezone.utc)
    exists, uidvalidity = source.select_readonly(folder)
    uids = source.from_uids(sender)

    async with session_factory() as db:
        if not await _try_lock(db):
            poll_counts = _empty_counts()
            poll_counts.update({"from_sender": len(uids), "folder_exists": exists,
                                "uidvalidity": uidvalidity, "status": "locked", "exit_code": 0})
            return {"poll": poll_counts,
                    "notify": {"enabled": bool(notify_enabled), "skipped": "locked"},
                    "exit_code": 0}
        try:
            poll_counts = await _poll_work(db, source, folder=folder, sender=sender,
                                           backfill_days=backfill_days, now=now, exists=exists,
                                           uidvalidity=uidvalidity, uids=uids)
            if with_notify:
                notify_counts = await notify_once(db, enabled=notify_enabled,
                                                  max_age_hours=notify_max_age_hours, now=now,
                                                  only_employees=only_employees)
                # Task 072: the payslip phase runs after the leave phase, under the same lock, with its own
                # switch but the same 48-hour window, the same allowlist and the same send path.
                notify_counts["payslip"] = await notify_payslips_once(
                    db, enabled=payslip_notify_enabled, max_age_hours=notify_max_age_hours, now=now,
                    portal_url=payslip_portal_url, only_employees=only_employees)
            else:
                notify_counts = {"enabled": bool(notify_enabled), "skipped": "no-notify"}
        finally:
            await _unlock(db)

    poll_counts["status"] = "ok"
    poll_counts["exit_code"] = 0
    return {"poll": poll_counts, "notify": notify_counts, "exit_code": 0}


# ─── One-user pilot history (task 071) ────────────────────────────────────────────────────────────

PILOT_HISTORY_MAX = 10
PILOT_TEXT_PREFIX = "[ทดสอบ] "
PILOT_DETAIL_TAG = "pilot_history"


def parse_pilot_n(value: str | None) -> int | None:
    """`N` for --pilot-history: 1..10 (default 10). `None` means the value was not usable."""
    if value is None:
        return PILOT_HISTORY_MAX
    text = str(value).strip()
    if not text.isdigit():
        return None
    number = int(text)
    return number if 1 <= number <= PILOT_HISTORY_MAX else None


def parse_allowlist(values: Iterable[str]) -> tuple[str, ...] | None:
    """Task 071: the pilot allowlist holds employee ids, so every entry must be digits. `None` means the
    setting is malformed — the run stops (exit 2) instead of silently matching nobody."""
    cleaned = tuple(str(value).strip() for value in values)
    if any(not value.isdigit() for value in cleaned):
        return None
    return cleaned


def pilot_involves(parsed: ParsedMail, allowlist: tuple[str, ...]) -> bool:
    return (parsed.employee_id in allowlist) or (parsed.approver_employee_id in allowlist)


def pilot_plan(source: MailSource, *, folder: str, sender: str, allowlist: tuple[str, ...],
               n: int) -> dict[str, Any]:
    """Read-only plan for `--pilot-history --dry-run`: what would be stored/sent. No writes, no LINE.

    Payslips count inside N like any other mail and are read through the header/structure path only.
    """
    exists, uidvalidity = source.select_readonly(folder)
    uids = source.from_uids(sender)
    newest = uids[-n:]
    headers, structures = payslip_scan(source, newest)
    body_uids = [u for u in newest if u.decode() not in structures]
    raws = source.fetch_many(body_uids) if body_uids else []
    raw_by_uid = {uid.decode(): raw for uid, raw in zip(body_uids, raws)}
    plan: dict[str, Any] = {"folder_exists": exists, "uidvalidity": uidvalidity, "from_sender": len(uids),
                            "scanned": 0, "payslips": 0, "would_store": 0, "discarded": 0, "items": []}
    seen_periods: set[tuple[str | None, date | None]] = set()
    for uid in newest:
        key = uid.decode()
        if key in structures:
            subject, mail_date, message_id = headers.get(key, ("", None, None))
            parsed_payslip, _key = parse_payslip(subject=subject, structure=structures.get(key),
                                                 message_id=message_id, uid=int(key),
                                                 uidvalidity=uidvalidity, folder=folder)
            involve = payslip_involves(parsed_payslip, allowlist)
            period_key = (parsed_payslip.employee_id, parsed_payslip.pay_period)
            if not involve:
                planned = None
            elif period_key in seen_periods:
                planned = EVENT_PAYSLIP_SAME_PERIOD
            else:
                planned = "would_send"
            seen_periods.add(period_key)
            plan["scanned"] += 1
            plan["payslips"] += 1
            plan["would_store"] += 1 if involve else 0
            plan["discarded"] += 0 if involve else 1
            plan["items"].append({
                "mail_date": mail_date.isoformat() if mail_date else None,
                "kind": PAYSLIP_KIND, "parse_status": parsed_payslip.parse_status,
                "employee_id": parsed_payslip.employee_id, "approver_employee_id": None,
                "pay_period": parsed_payslip.pay_period.isoformat() if parsed_payslip.pay_period else None,
                "would_store": involve, "event": EVENT_PAYSLIP if involve else None,
                "to": parsed_payslip.employee_id if involve else None, "plan": planned,
            })
            continue
        raw = raw_by_uid.get(key)
        if raw is None:
            continue
        parsed = parse_mail(raw)
        plan["scanned"] += 1
        involve = pilot_involves(parsed, allowlist)
        event, recipient = notice_recipient(parsed.kind, parsed.employee_id, parsed.approver_employee_id)
        plan["would_store"] += 1 if involve else 0
        plan["discarded"] += 0 if involve else 1
        plan["items"].append({
            "mail_date": parsed.mail_date.isoformat() if parsed.mail_date else None,
            "kind": parsed.kind, "parse_status": parsed.parse_status,
            "employee_id": parsed.employee_id, "approver_employee_id": parsed.approver_employee_id,
            "pay_period": None,
            "would_store": involve, "event": event, "to": recipient,
        })
    return plan


async def pilot_history(source: MailSource, session_factory: Callable[[], AsyncSession], *,
                        folder: str, sender: str, allowlist: tuple[str, ...], n: int,
                        notify_enabled: bool, max_age_hours: int, now: datetime,
                        portal_url: str = "", dry_run: bool = False) -> dict[str, Any]:
    """The `--pilot-history N` mode: store the newest N mails from the sender that involve the allowlist
    (leave items and payslips alike) and notify them with the `[ทดสอบ] ` prefix, without touching
    `leave_mail_state` or the 48-hour window."""
    exists, uidvalidity = source.select_readonly(folder)
    uids = source.from_uids(sender)
    newest = uids[-n:]
    headers, structures = payslip_scan(source, newest)
    body_uids = [u for u in newest if u.decode() not in structures]
    raws = source.fetch_many(body_uids) if body_uids else []
    raw_by_uid = {uid.decode(): raw for uid, raw in zip(body_uids, raws)}
    result: dict[str, Any] = {"folder_exists": exists, "uidvalidity": uidvalidity, "from_sender": len(uids),
                              "scanned": 0, "stored": 0, "already": 0, "discarded": 0, "payslips": 0,
                              "notify": None, "payslip_notify": None}

    async with session_factory() as db:
        if not await _try_lock(db):
            result.update({"status": "locked", "exit_code": 0})
            return result
        try:
            handled_ids: list[Any] = []
            payslip_ids: list[Any] = []
            for uid in newest:
                key = uid.decode()
                if key in structures:
                    subject, mail_date, message_id = headers.get(key, ("", None, None))
                    parsed_payslip, payslip_key = parse_payslip(
                        subject=subject, structure=structures.get(key), message_id=message_id,
                        uid=int(key), uidvalidity=uidvalidity, folder=folder)
                    result["scanned"] += 1
                    result["payslips"] += 1
                    if not payslip_involves(parsed_payslip, allowlist):
                        result["discarded"] += 1
                        continue
                    stmt = pg_insert(PayslipMailItem).values(
                        **payslip_item_values(parsed_payslip, message_key=payslip_key, uid=int(key),
                                              uidvalidity=uidvalidity, mail_date=mail_date)
                    ).on_conflict_do_nothing(index_elements=["message_id"])
                    inserted = await db.execute(stmt)
                    result["stored" if (inserted.rowcount or 0) > 0 else "already"] += 1
                    payslip_ids.append((await db.execute(
                        select(PayslipMailItem.id).where(PayslipMailItem.message_id == payslip_key))
                    ).scalar_one())
                    continue
                raw = raw_by_uid.get(key)
                if raw is None:
                    continue
                parsed = parse_mail(raw)
                result["scanned"] += 1
                if not pilot_involves(parsed, allowlist):
                    result["discarded"] += 1
                    continue
                uid_int = int(uid)
                item_key = message_key(parsed, uid=uid_int, uidvalidity=uidvalidity, folder=folder)
                stmt = pg_insert(LeaveMailItem).values(
                    **item_values(parsed, uid=uid_int, uidvalidity=uidvalidity, folder=folder)
                ).on_conflict_do_nothing(index_elements=["message_id"])
                inserted = await db.execute(stmt)
                result["stored" if (inserted.rowcount or 0) > 0 else "already"] += 1
                item_id = (await db.execute(
                    select(LeaveMailItem.id).where(LeaveMailItem.message_id == item_key))).scalar_one()
                handled_ids.append(item_id)
            await db.commit()
            dry = dry_run or not notify_enabled
            result["notify"] = await notify_once(
                db, enabled=True, max_age_hours=max_age_hours, now=now, only_employees=allowlist,
                ignore_age=True, text_prefix=PILOT_TEXT_PREFIX, detail_tag=PILOT_DETAIL_TAG,
                item_ids=handled_ids, dry_run=dry)
            result["payslip_notify"] = await notify_payslips_once(
                db, enabled=True, max_age_hours=max_age_hours, now=now, portal_url=portal_url,
                only_employees=allowlist, ignore_age=True, text_prefix=PILOT_TEXT_PREFIX,
                detail_tag=PILOT_DETAIL_TAG, item_ids=payslip_ids, dry_run=dry)
        finally:
            await _unlock(db)

    result.update({"status": "ok", "exit_code": 0})
    return result


# ─── Entry point ──────────────────────────────────────────────────────────────────────────────────

def _print_summary(counts: dict[str, Any]) -> None:
    """Counts only — never a name, id, remark, subject or link."""
    print("leave-mail poll summary")
    print("  messages_from_sender:", counts.get("from_sender"))
    print("  folder_exists:", counts.get("folder_exists"))
    print("  uidvalidity:", counts.get("uidvalidity"))
    print("  processed:", counts.get("processed"), "inserted:", counts.get("inserted"),
          "other:", counts.get("other"))
    print("  by_kind:", counts.get("by_kind"))
    print("  by_parse_status:", counts.get("by_parse_status"))
    if counts.get("payslips"):
        print("  payslips:", counts.get("payslips"), "inserted:", counts.get("payslips_inserted"),
              "by_parse_status:", counts.get("payslip_by_parse_status"))
    if "buddhist_year_dates" in counts:
        print("  buddhist_year_dates:", counts.get("buddhist_year_dates"))
    if "seen_flags_changed" in counts:
        print("  seen_flags_changed:", counts.get("seen_flags_changed"))
    if counts.get("status") == "locked":
        print("  status: another run active (nothing done)")


def _print_pilot_plan(plan: dict[str, Any]) -> None:
    print("pilot-history dry run")
    print("  folder_exists:", plan.get("folder_exists"), "uidvalidity:", plan.get("uidvalidity"))
    print("  from_sender:", plan.get("from_sender"), "scanned:", plan.get("scanned"),
          "payslips:", plan.get("payslips"), "would_store:", plan.get("would_store"),
          "discarded:", plan.get("discarded"))
    for it in plan["items"]:
        if it["kind"] == PAYSLIP_KIND:
            print("  item:", it["mail_date"], it["kind"], it["parse_status"],
                  "emp:", it["employee_id"], "period:", it["pay_period"],
                  "would_store:", it["would_store"], "event:", it["event"], "to:", it["to"],
                  "plan:", it.get("plan") or "no_notice")
            continue
        print("  item:", it["mail_date"], it["kind"], it["parse_status"],
              "emp:", it["employee_id"], "approver:", it["approver_employee_id"],
              "would_store:", it["would_store"], "event:", it["event"], "to:", it["to"])


def _print_pilot_summary(result: dict[str, Any]) -> None:
    print("pilot-history summary")
    print("  scanned:", result.get("scanned"), "stored:", result.get("stored"),
          "already:", result.get("already"), "discarded:", result.get("discarded"),
          "payslips:", result.get("payslips"))
    if result.get("notify"):
        _print_notify_summary(result["notify"])
    if result.get("payslip_notify"):
        _print_payslip_summary(result["payslip_notify"])
    if result.get("status") == "locked":
        print("  status: another run active (nothing done)")


def _print_notify_summary(counts: dict[str, Any]) -> None:
    """Counts only — never a name, id, remark, subject, link or token."""
    print("leave-mail notify summary")
    print("  enabled:", counts.get("enabled"), "items:", counts.get("items"),
          "attempted:", counts.get("attempted"), "line_calls:", counts.get("line_calls"))
    print("  by_event:", counts.get("by_event"))
    print("  by_outcome:", counts.get("by_outcome"))
    if counts.get("skipped"):
        print("  skipped:", counts["skipped"])


def _print_payslip_summary(counts: dict[str, Any]) -> None:
    """Counts only — a payslip notice never carries an amount, a name or a file name."""
    print("payslip notify summary")
    print("  enabled:", counts.get("enabled"), "items:", counts.get("items"),
          "periods:", counts.get("periods"), "attempted:", counts.get("attempted"),
          "line_calls:", counts.get("line_calls"))
    if counts.get("outside_pilot"):
        print("  outside_pilot:", counts["outside_pilot"])
    print("  by_outcome:", counts.get("by_outcome"))
    if counts.get("same_period"):
        print("  skipped_same_period:", counts["same_period"])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Poll the Bplus e-leave mailbox (one run = one poll).")
    parser.add_argument("--dry-run", action="store_true",
                        help="read the mailbox and print counts only; write nothing to the database")
    parser.add_argument("--no-notify", action="store_true",
                        help="poll only; skip the LINE notify phase")
    parser.add_argument("--send-test-notice", metavar="EMPLOYEE_ID", default=None,
                        help="send one fixed Thai test notice to that employee's APPROVED binding, "
                             "print the outcome word and write nothing")
    parser.add_argument("--pilot-history", metavar="N", default=None,
                        help="import the newest N (1-10) mails that involve the pilot allowlist and notify "
                             "them with a [ทดสอบ] prefix; requires LEAVE_NOTIFY_ONLY_EMPLOYEES")
    return parser


def _send_test_notice(employee_id: str) -> int:
    async def go() -> str:
        from app.database import AsyncSessionLocal
        from app.line_router import send_line_text_notification

        async with AsyncSessionLocal() as db:
            line_user = await binding_line_user_id(db, employee_id)
            if not line_user:
                return "skipped_not_bound"
            outcome, _detail = await send_line_text_notification(
                line_user, "ทดสอบการแจ้งเตือนใบลาจาก WorkDee", db)
            return outcome

    print(asyncio.run(go()))
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = build_parser().parse_args(argv)

    # `--send-test-notice` never touches the mailbox and writes nothing; the User runs it himself.
    if args.send_test_notice:
        return _send_test_notice(args.send_test_notice)

    # A malformed allowlist (a non-digit entry) is a configuration error in every mode: stop before any
    # work, so nobody believes the pilot ran while it silently matched nobody. Read through `getattr`
    # because the poller is also driven with a minimal settings-like object by the suites.
    allowlist = parse_allowlist(getattr(settings, "leave_notify_only_employees", ()))
    if allowlist is None:
        print("LEAVE_NOTIFY_ONLY_EMPLOYEES must be comma-separated employee ids (digits only)",
              file=sys.stderr)
        return 2

    pilot_n = None
    if args.pilot_history is not None:
        pilot_n = parse_pilot_n(args.pilot_history)
        if pilot_n is None:
            print(f"--pilot-history N must be 1..{PILOT_HISTORY_MAX}", file=sys.stderr)
            return 2
        if not allowlist:
            print("--pilot-history requires LEAVE_NOTIFY_ONLY_EMPLOYEES (non-empty)", file=sys.stderr)
            return 2

    host = (settings.LEAVE_MAIL_IMAP_HOST or "").strip()
    user = (settings.LEAVE_MAIL_USER or "").strip()
    sender = (settings.LEAVE_MAIL_SENDER or "").strip()
    password = settings.LEAVE_MAIL_PASSWORD or ""
    folder = (settings.LEAVE_MAIL_FOLDER or "INBOX").strip() or "INBOX"
    security = settings.leave_mail_security
    missing = [name for name, value in (("LEAVE_MAIL_IMAP_HOST", host), ("LEAVE_MAIL_USER", user),
                                        ("LEAVE_MAIL_SENDER", sender), ("LEAVE_MAIL_PASSWORD", password))
               if not value]
    if missing:
        print("configuration incomplete; missing: " + ", ".join(missing), file=sys.stderr)
        return 2

    try:
        ensure_plaintext_allowed(security, settings.leave_mail_allow_plaintext)
    except PollError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if security == "none":
        logger.warning("LEAVE_MAIL_IMAP_SECURITY=none: the IMAP login is sent in clear text "
                       "(LEAVE_MAIL_ALLOW_PLAINTEXT=true)")

    source = ExchangeImapSource(host=host, port=settings.leave_mail_port, security=security,
                                user=user, password=password)
    try:
        source.connect()
    except Exception as exc:  # noqa: BLE001 - login/connection failure: report, never work around it
        print(f"cannot connect or log in to the mailbox: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 3

    try:
        from app.database import AsyncSessionLocal

        if pilot_n is not None:
            if args.dry_run:
                _print_pilot_plan(pilot_plan(source, folder=folder, sender=sender,
                                             allowlist=allowlist, n=pilot_n))
                return 0
            pilot = asyncio.run(pilot_history(
                source, AsyncSessionLocal, folder=folder, sender=sender, allowlist=allowlist, n=pilot_n,
                notify_enabled=settings.leave_notify_enabled,
                max_age_hours=settings.leave_notify_max_age_hours, now=datetime.now(timezone.utc),
                portal_url=settings.payslip_portal_url))
            _print_pilot_summary(pilot)
            return int(pilot.get("exit_code", 0))

        if args.dry_run:
            poll_counts = dry_run(source, folder=folder, sender=sender)

            async def dry_notify() -> dict[str, Any]:
                async with AsyncSessionLocal() as db:
                    leave_counts = await notify_once(
                        db, enabled=settings.leave_notify_enabled,
                        max_age_hours=settings.leave_notify_max_age_hours,
                        now=datetime.now(timezone.utc), dry_run=True, only_employees=allowlist)
                    payslip_counts = await notify_payslips_once(
                        db, enabled=settings.payslip_notify_enabled,
                        max_age_hours=settings.leave_notify_max_age_hours,
                        now=datetime.now(timezone.utc), dry_run=True, only_employees=allowlist,
                        portal_url=settings.payslip_portal_url)
                    leave_counts["payslip"] = payslip_counts
                    return leave_counts

            _print_summary(poll_counts)
            dry_counts = asyncio.run(dry_notify())
            _print_notify_summary(dry_counts)
            _print_payslip_summary(dry_counts["payslip"])
            return 0

        result = asyncio.run(poll_and_notify(
            source, AsyncSessionLocal, folder=folder, sender=sender,
            backfill_days=settings.leave_mail_backfill_days,
            notify_enabled=settings.leave_notify_enabled,
            notify_max_age_hours=settings.leave_notify_max_age_hours,
            only_employees=allowlist,
            payslip_notify_enabled=settings.payslip_notify_enabled,
            payslip_portal_url=settings.payslip_portal_url,
            with_notify=not args.no_notify))
        _print_summary(result["poll"])
        _print_notify_summary(result["notify"])
        _print_payslip_summary(result["notify"].get("payslip") or {})
        return int(result.get("exit_code", 0))
    except PollError as exc:
        print(f"poll failed: {exc}", file=sys.stderr)
        return 3
    finally:
        source.logout()


if __name__ == "__main__":
    sys.exit(main())
