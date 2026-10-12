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
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from email.header import decode_header, make_header
from html.parser import HTMLParser
from typing import Any, Callable, Iterable, Protocol

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app import leave_cards as cards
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
    # Task 081: the Subject or the From came through as bytes nothing could read. Counted, never printed.
    undecodable_header: bool = False


# ─── Small helpers ────────────────────────────────────────────────────────────────────────────────

def _text(value: Any, cap: int = _TEXT_CAP) -> str | None:
    if value is None:
        return None
    cleaned = _NORM_WS.sub(" ", str(value)).strip()
    if not cleaned:
        return None
    return cleaned[:cap]


_NORM_WS = re.compile(r"\s+")


# Task 081: a header whose bytes are neither UTF-8 nor cp874 keeps this marker instead of replacement
# characters, so the caller can count the mail and no mangled text ever reaches the log or the database.
UNDECODABLE_HEADER = "<header not decodable>"


def is_undecodable_header(value: str | None) -> bool:
    return value == UNDECODABLE_HEADER


def _header_text(msg: email.message.Message, name: str) -> str:
    """The value of one header, with the folding removed and the original bytes intact.

    `Message.get()` runs the value through the policy, which turns a raw 8-bit header into `\ufffd`
    placeholders and **loses the bytes** (a windows-874 Subject comes back as `\ufffd\ufffd\ufffd...`),
    so `raw_items()` is the source of truth whenever `.get()` shows a replacement character: it hands the
    bytes over as `surrogateescape` placeholders. It also keeps the fold (`\r\n `), and RFC 5322
    unfolding is simply dropping the CRLF.
    """
    value = msg.get(name)
    if value is None:
        return ""
    if "\ufffd" in value:
        low = name.lower()
        for key, item in msg.raw_items():
            if key.lower() == low:
                value = item
                break
    return value.replace("\r\n", "").replace("\r", "").replace("\n", "")


def _decode_bytes(payload: bytes) -> str | None:
    """The text of a header value that arrived as raw bytes, or `None` when no codec can read it.

    Strict UTF-8 first — a value that is valid in both codecs is text (`b"\xc3\xa9"` is `é`, while cp874
    would read the same bytes as Thai garbage) — then cp874, the single-byte Thai codec that
    `windows-874`, `tis-620` and `iso-8859-11` all name (these values are exactly what Bplus/Outlook
    send). Never `errors="replace"`: a byte cp874 leaves undefined (0xDB-0xDE, 0xFC-0xFF) must be
    reported as undecodable, not silently turned into `\ufffd`.
    """
    for codec in ("utf-8", "cp874"):
        try:
            return payload.decode(codec)
        except UnicodeDecodeError:
            continue
    return None


def decoded_header(msg: email.message.Message, name: str) -> str:
    """The text of one header, or `UNDECODABLE_HEADER` when its bytes cannot be read at all.

    Three shapes reach this function: an ASCII value that may carry RFC 2047 encoded words, a value whose
    bytes came through raw with no encoding at all (Outlook/Exchange do this with Thai text), and a value
    that is neither. Encoded words keep their declared charset, with `windows-874`/`tis-620`/
    `iso-8859-11` mapped to `cp874` by `resolve_codec` because Python has no codec under those names.
    """
    raw = _header_text(msg, name)
    if not raw.strip():
        return ""
    if any("\udc80" <= char <= "\udcff" for char in raw):
        # Raw 8-bit bytes: the mail library kept them as surrogateescape placeholders.
        text = _decode_bytes(raw.encode("utf-8", "surrogateescape"))
        return UNDECODABLE_HEADER if text is None else text
    try:
        chunks = decode_header(raw)
    except Exception:  # noqa: BLE001 - a broken header must never crash a run
        return UNDECODABLE_HEADER
    for payload, charset in chunks:
        if not isinstance(payload, bytes) or not charset:
            continue
        try:
            payload.decode(resolve_codec(charset))
        except (LookupError, UnicodeDecodeError):
            # A declared charset cannot read its own bytes: mark it rather than store mojibake.
            return UNDECODABLE_HEADER
    try:
        return str(make_header([(payload, resolve_codec(charset)) if isinstance(payload, bytes) and charset
                                else (payload, charset) for payload, charset in chunks]))
    except Exception:  # noqa: BLE001
        return UNDECODABLE_HEADER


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


# ─── Report fields (task 078) ─────────────────────────────────────────────────────────────────────
# Two pure functions derive queryable report fields from the text the mail carried. The type code is the
# leading `-NN` of the Bplus text — **never** a list of the eight types in code, so a ninth type works
# without a change. The quantity is the first number and the unit word exactly as sent. `leave_cards.
# leave_type_label` and `quantity_label` are untouched: they keep rendering the original text.

_THAI_TO_ARABIC = str.maketrans("๐๑๒๓๔๕๖๗๘๙", "0123456789")
_LEADING_CODE_RE = re.compile(r"^\s*-\s*([0-9]+)")
# The number first (with an optional sign and an optional comma/thousands group), then optionally the unit
# word as sent — the unit may not start with a digit, a space or the very punctuation a number uses.
_QUANTITY_RE = re.compile(r"^\s*([+-]?[0-9][0-9.,]*)(?:\s*([^\s0-9.,][^\s0-9]*))?")


def parse_leave_type_code(text: str | None) -> str | None:
    """The digits right after the leading `-`, e.g. `-05ป่วย…` -> `"05"`. `None` when absent.

    Kept as a string so a leading zero survives (`"07"`, never `7`). Thai digits are accepted.
    """
    if not text:
        return None
    m = _LEADING_CODE_RE.match(str(text).translate(_THAI_TO_ARABIC))
    return m.group(1) if m else None


def _quantity_number(token: str) -> Decimal | None:
    token = token.strip()
    if not token:
        return None
    if "." in token and "," in token:
        token = token.replace(",", "")            # the comma is a thousands separator
    elif "," in token:
        parts = token.split(",")
        if len(parts) == 2 and 1 <= len(parts[1]) <= 2:
            token = f"{parts[0]}.{parts[1]}"      # the comma is the decimal mark (`1,5` -> `1.5`)
        else:
            token = token.replace(",", "")        # a three-digit group: thousands
    try:
        return Decimal(token)
    except InvalidOperation:
        return None


def parse_quantity(text: str | None) -> tuple[Decimal | None, str | None]:
    """The first number and the unit word as sent, e.g. `"1.00 วัน Day"` -> `(Decimal("1.00"), "วัน")`.

    Thai digits, a comma decimal mark and a bilingual tail are accepted. A missing number **or** a missing
    unit yields `None` for that part; a value with two numbers (`1.00 วัน 4.00 ชม.`) keeps the first pair.
    """
    if not text:
        return None, None
    m = _QUANTITY_RE.match(str(text).translate(_THAI_TO_ARABIC))
    if not m:
        return None, None
    unit = (m.group(2) or "").strip()
    return _quantity_number(m.group(1)), (unit or None)


_PAIR_RE = re.compile(r"([+-]?[0-9][0-9.,]*)(?:\s*([^\s0-9.,][^\s0-9]*))?")


def parse_quantities(text: str | None) -> list[tuple[Decimal, str]]:
    """**Every** `(number, unit)` pair in the text, in order (task 083).

    The live Bplus texts carry the same figure twice — the Thai unit and its English mirror, e.g.
    `4.00 ชม. 4.00 Hr.` or `1.00 วัน 1.00 Day` (task 083 survey) — so this returns both pairs. A unit word
    keeps the text as sent with a trailing `.` trimmed (`ชม.` -> `ชม`). Junk and empty text yield `[]`, and
    a number with no unit word is not a pair. Same tolerance as `parse_quantity`: Thai digits, a comma
    decimal mark. An unknown unit word is kept as it was written (never dropped).
    """
    if not text:
        return []
    out: list[tuple[Decimal, str]] = []
    for m in _PAIR_RE.finditer(str(text).translate(_THAI_TO_ARABIC)):
        number = _quantity_number(m.group(1))
        unit = (m.group(2) or "").strip().rstrip(".").strip()
        if number is not None and unit:
            out.append((number, unit))
    return out


#: The unit words that mean days / hours; every other unit word is kept but not summed into either column.
DAY_UNITS = ("วัน",)
HOUR_UNITS = ("ชม",)


def _round2(value: Decimal) -> Decimal:
    """Store at two decimals, rounded half-up (never bankers' rounding)."""
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def quantities_by_kind(text: str | None) -> tuple[Decimal | None, Decimal | None]:
    """`(days, hours)` from a `qty_text` — the first pair whose unit is `วัน` / `ชม`, else `None`.

    The English mirror (`Day`, `Hr.`) is a different unit word, so it is **not** added to either column: only
    the Thai unit decides, exactly as the spec says. No conversion between the two is ever attempted.
    """
    days: Decimal | None = None
    hours: Decimal | None = None
    for value, unit in parse_quantities(text):
        if days is None and unit in DAY_UNITS:
            days = _round2(value)
        elif hours is None and unit in HOUR_UNITS:
            hours = _round2(value)
    return days, hours


def _report_field_unparsed(parsed: ParsedMail) -> bool:
    """True when a non-empty source text produced no report value (task 078). Count only."""
    if parsed.leave_type_text and parse_leave_type_code(parsed.leave_type_text) is None:
        return True
    if parsed.qty_text and parse_quantity(parsed.qty_text)[0] is None:
        return True
    return False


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
    parsed = ParsedMail(kind=classify_subject(subject),
                        undecodable_header=is_undecodable_header(subject)
                        or is_undecodable_header(decoded_header(msg, "From")))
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
    """The DB row for one parsed mail. The three report fields (task 078) are derived from the text the
    mail carried; they stay `NULL` when the text cannot be parsed, and the `*_text` columns remain the
    source of truth."""
    qty_value, qty_unit = parse_quantity(parsed.qty_text)
    qty_days, qty_hours = quantities_by_kind(parsed.qty_text)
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
        "leave_type_code": parse_leave_type_code(parsed.leave_type_text),
        "date_from": parsed.date_from,
        "date_to": parsed.date_to,
        "time_from": parsed.time_from,
        "time_to": parsed.time_to,
        "qty_text": parsed.qty_text,
        "qty_value": qty_value,
        "qty_unit": qty_unit,
        "qty_days": qty_days,
        "qty_hours": qty_hours,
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
        # Task 078: how many stored items had a report field that could not be parsed (count only).
        "unparsed_fields": 0,
        # Task 081: mails whose Subject/From bytes could not be read at all (count only, no header value).
        "undecodable_header": 0,
        "by_kind": {k: 0 for k in STORE_KINDS},
        "by_parse_status": {k: 0 for k in PARSE_STATUSES},
        "payslip_by_parse_status": {k: 0 for k in PARSE_STATUSES},
    }


def _bump(counts: dict[str, Any], parsed: ParsedMail) -> None:
    counts["processed"] += 1
    counts["by_kind"][parsed.kind] = counts["by_kind"].get(parsed.kind, 0) + 1
    counts["by_parse_status"][parsed.parse_status] = counts["by_parse_status"].get(parsed.parse_status, 0) + 1
    if _report_field_unparsed(parsed):
        counts["unparsed_fields"] = counts.get("unparsed_fields", 0) + 1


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
            if parsed.undecodable_header:
                # Task 081: a counted skip instead of a silent one. Storage is then decided by the rules
                # below, unchanged: the existing 068/071 rule for an unreadable mail is what applies.
                counts["undecodable_header"] += 1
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
            if parsed.undecodable_header:
                counts["undecodable_header"] += 1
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


# ─── Backfill report fields (task 078) ────────────────────────────────────────────────────────────

async def _report_fields_left_null(db: AsyncSession) -> int:
    stmt = select(func.count()).select_from(LeaveMailItem).where(
        or_(and_(LeaveMailItem.leave_type_code.is_(None), LeaveMailItem.leave_type_text.is_not(None)),
            and_(LeaveMailItem.qty_value.is_(None), LeaveMailItem.qty_days.is_(None),
                 LeaveMailItem.qty_hours.is_(None), LeaveMailItem.qty_text.is_not(None))))
    return int(await db.scalar(stmt) or 0)


async def backfill_report_fields(db: AsyncSession) -> dict[str, int]:
    """Fill the report columns for stored rows where they are `NULL` (tasks 078 + 083).

    A plain UPDATE of `NULL` columns only — it never overwrites a value that is already there, so a
    concurrent poller run and a second backfill are both safe. The two unit-specific columns are selected
    only when the text actually carries that unit word (`LIKE '%วัน%'` / `'%ชม%'`), so an hours-only row
    (which legitimately has no `qty_days`) is **not** re-scanned on every run: a second run selects nothing
    and fills 0. A row whose source text is empty stays `NULL`; a row whose text cannot be parsed is counted
    in `left_null` and stays `NULL`. Counts only.
    """
    rows = (await db.execute(select(LeaveMailItem).where(
        or_(and_(LeaveMailItem.leave_type_code.is_(None),
                 LeaveMailItem.leave_type_text.is_not(None)),
            and_(LeaveMailItem.qty_value.is_(None), LeaveMailItem.qty_text.is_not(None)),
            and_(LeaveMailItem.qty_unit.is_(None), LeaveMailItem.qty_text.is_not(None)),
            and_(LeaveMailItem.qty_days.is_(None), LeaveMailItem.qty_text.like("%วัน%")),
            and_(LeaveMailItem.qty_hours.is_(None), LeaveMailItem.qty_text.like("%ชม%")))))).scalars().all()
    seen = len(rows)
    filled = 0
    for row in rows:
        changed = False
        if row.leave_type_code is None and row.leave_type_text:
            code = parse_leave_type_code(row.leave_type_text)
            if code:
                row.leave_type_code = code
                changed = True
        if row.qty_text:
            value, unit = parse_quantity(row.qty_text)
            if row.qty_value is None and value is not None:
                row.qty_value = value
                changed = True
            if row.qty_unit is None and unit is not None:
                row.qty_unit = unit
                changed = True
            days, hours = quantities_by_kind(row.qty_text)
            if row.qty_days is None and days is not None:
                row.qty_days = days
                changed = True
            if row.qty_hours is None and hours is not None:
                row.qty_hours = hours
                changed = True
        if changed:
            filled += 1
    await db.commit()
    left_null = await _report_fields_left_null(db)
    return {"seen": seen, "filled": filled, "left_null": left_null}


# ─── LINE notices (task 070) ──────────────────────────────────────────────────────────────────────

EVENT_REQUEST = "REQUEST_TO_APPROVER"
EVENT_RESULT = "RESULT_TO_EMPLOYEE"
EVENT_CANCEL = "CANCEL_TO_EMPLOYEE"
EVENTS = (EVENT_REQUEST, EVENT_RESULT, EVENT_CANCEL)
# Task 072: the payslip phase has its own single event, and adds one outcome to 070's vocabulary.
EVENT_PAYSLIP = "PAYSLIP_TO_EMPLOYEE"
EVENT_PAYSLIP_SAME_PERIOD = "skipped_same_period"
FLEX_FALLBACK_DETAIL = "flex_fallback_text"     # LINE refused the card: the plain text went out instead
GROUPED_OVERFLOW_DETAIL = "grouped_overflow"   # the row was settled by a bubble that did not draw it
MESSAGE_LIMIT_DETAIL = "message_limit"         # more bubbles than one push allows: kept for the next run


def _row_detail(detail: str | None, tag: str | None) -> str | None:
    """The pilot tag names the run; a more specific card-level detail always survives it."""
    if detail in (FLEX_FALLBACK_DETAIL, GROUPED_OVERFLOW_DETAIL):
        return detail
    return tag or detail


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


def _default_flex_sender():
    """The batch sender: one call, one or two cards (task 074)."""
    from app.line_router import send_line_flex_notifications

    return send_line_flex_notifications


# ─── Grouped Flex cards (task 074) ─────────────────────────────────────────────────────────────────
# One push per recipient per run, holding up to four bubbles — one per meaning (awaiting / results /
# cancelled / payslip), each with its own title, colour and button. Bookkeeping stays **per item and event**:
# every row of a bubble gets the same outcome and the same `attempts`, so a failed push leaves all of them
# retryable and the next run rebuilds the bubbles.

TEST_CARD_FALLBACK_LINK = "https://example.com/"     # only when no stored `link_url` exists at all


def leave_card_row(item: LeaveMailItem, event: str) -> dict[str, Any]:
    """One card row for one (item, event): what the item has, never a remark or a document number."""
    row: dict[str, Any] = {
        "kind": cards.KIND_AWAITING,
        "name": None,
        "type": cards.leave_type_label(item.leave_type_text),
        "dates": cards.date_range_text(item.date_from, item.date_to),
        "qty": cards.quantity_label(item.qty_text),
        "approved": None,
        "mail_date": item.mail_date,
    }
    if event == EVENT_REQUEST:
        row["name"] = item.employee_name
    elif event == EVENT_RESULT:
        row["kind"] = cards.KIND_RESULTS
        row["approved"] = status_is_approved(item.result_status_text)
    else:
        row["kind"] = cards.KIND_CANCELLED
    return row


def leave_card_link(items: Iterable[LeaveMailItem]) -> str | None:
    """The first non-empty `link_url` among a bubble's items — the User confirmed the links are the same.

    The stored link is the generic e-Leave entry page (no per-document deep link exists and none of the mails
    carries a token), so the button is the same for every row of a bubble.
    """
    for item in items:
        url = (item.link_url or "").strip()
        if url:
            return url
    return None


async def newest_link_url(db: AsyncSession) -> str | None:
    """The newest stored `link_url`, for the sample card's buttons only (read-only, never printed).

    One `SELECT`: the few newest links plus the fallback of `leave_card_link` if none of them is usable. The
    value only ever ends up inside the sample card's button — never a log line, a row or a file.
    """
    rows = (await db.execute(
        select(LeaveMailItem.link_url)
        .where(LeaveMailItem.link_url.isnot(None))
        .where(LeaveMailItem.link_url != "")
        .order_by(LeaveMailItem.mail_date.desc().nullslast(), LeaveMailItem.created_at.desc())
        .limit(10)
    )).scalars().all()
    return next((url.strip() for url in rows if url and url.strip()), None)


def _card_sort_key(work: dict[str, Any]) -> tuple:
    """Oldest first inside a bubble; the bubbles keep their own order when the run is assembled."""
    return (work["item"].mail_date or _OLDEST, work["item"].imap_uid or 0)


async def notify_batches(db: AsyncSession, *, leave_enabled: bool = False, payslip_enabled: bool = False,
                         max_age_hours: int, now: datetime, portal_url: str = "", brand: str = "WorkDee",
                         line_sender=None, flex_sender=None, dry_run: bool = False,
                         only_employees: Iterable[str] = (), ignore_age: bool = False,
                         text_prefix: str = "", detail_tag: str | None = None,
                         leave_item_ids: Iterable[Any] | None = None,
                         payslip_item_ids: Iterable[Any] | None = None,
                         pilot_badge: bool = False) -> dict[str, Any]:
    """Send this run's leave and payslip notices as grouped cards.

    Returns `{"leave": counts, "payslip": counts, "batches": counts}`. `notify_once` and
    `notify_payslips_once` are thin wrappers over this, so the two phases share one send path and one
    retry/allowlist/window implementation. `enabled=false` for a phase leaves it untouched (no row, no call).
    """
    only = tuple(only_employees)
    leave_want = set(leave_item_ids) if leave_item_ids is not None else None
    payslip_want = set(payslip_item_ids) if payslip_item_ids is not None else None
    leave: dict[str, Any] = {
        "enabled": bool(leave_enabled), "items": 0, "attempted": 0, "line_calls": 0, "outside_pilot": 0,
        "cards": 0, "overflow_rows": 0, "by_event": {event: 0 for event in EVENTS}, "by_outcome": {},
    }
    payslips: dict[str, Any] = {
        "enabled": bool(payslip_enabled), "items": 0, "periods": 0, "attempted": 0, "line_calls": 0,
        "outside_pilot": 0, "same_period": 0, "cards": 0, "by_outcome": {},
    }
    batches: dict[str, Any] = {"recipients": 0, "line_calls": 0, "messages": 0, "fallback_text": 0}
    if not leave_enabled and not payslip_enabled:
        return {"leave": leave, "payslip": payslips, "batches": batches}
    flex_sender = flex_sender or _default_flex_sender()
    text_sender = line_sender or _default_line_sender()

    leave_existing = {(row.item_id, row.event): row
                      for row in (await db.execute(select(LeaveNotification))).scalars().all()}

    async def record_leave(item: LeaveMailItem, event: str, recipient: str | None, outcome: str,
                           detail: str | None) -> None:
        leave["attempted"] += 1
        leave["by_event"][event] = leave["by_event"].get(event, 0) + 1
        leave["by_outcome"][outcome] = leave["by_outcome"].get(outcome, 0) + 1
        if dry_run:
            return
        row = leave_existing.get((item.id, event))
        if row is None:
            row = LeaveNotification(item_id=item.id, event=event, recipient_employee_id=recipient,
                                    outcome=outcome, outcome_detail=_row_detail(detail, detail_tag),
                                    attempts=0)
            db.add(row)
            leave_existing[(item.id, event)] = row
        row.outcome = outcome
        row.outcome_detail = _row_detail(detail, detail_tag)
        row.attempts = (row.attempts or 0) + 1
        row.last_attempt_at = now
        if outcome == "delivered":
            row.delivered_at = now
        await db.commit()

    payslip_existing = (await db.execute(select(PayslipNotification))).scalars().all()
    payslip_notices = {(row.recipient_employee_id, row.pay_period): row for row in payslip_existing
                       if row.outcome != EVENT_PAYSLIP_SAME_PERIOD}
    payslip_extra = {row.item_id for row in payslip_existing
                     if row.outcome == EVENT_PAYSLIP_SAME_PERIOD}

    async def record_payslip(item: PayslipMailItem, recipient: str | None, period: date | None,
                             outcome: str, detail: str | None) -> None:
        payslips["attempted"] += 1
        payslips["by_outcome"][outcome] = payslips["by_outcome"].get(outcome, 0) + 1
        if dry_run:
            return
        row = payslip_notices.get((recipient, period)) if outcome != EVENT_PAYSLIP_SAME_PERIOD else None
        if row is None:
            row = PayslipNotification(item_id=item.id, recipient_employee_id=recipient, pay_period=period,
                                      outcome=outcome, outcome_detail=_row_detail(detail, detail_tag),
                                      attempts=0)
            db.add(row)
            if outcome != EVENT_PAYSLIP_SAME_PERIOD:
                payslip_notices[(recipient, period)] = row
        row.outcome = outcome
        row.outcome_detail = _row_detail(detail, detail_tag)
        row.attempts = (row.attempts or 0) + 1
        row.last_attempt_at = now
        if outcome == "delivered":
            row.delivered_at = now
        await db.commit()

    leave_work: dict[str, list[dict[str, Any]]] = {}
    if leave_enabled:
        items = (await db.execute(
            select(LeaveMailItem)
            .where(LeaveMailItem.parse_status.in_(("OK", "PARTIAL")))
            .where(LeaveMailItem.kind.in_(STORE_KINDS))
        )).scalars().all()
        if leave_want is not None:
            items = [item for item in items if item.id in leave_want]
        leave["items"] = len(items)
        for item in items:
            event, recipient, text = notice_for(item)
            if only and recipient not in only:
                leave["outside_pilot"] += 1
                continue
            within = True if ignore_age else _within_max_age(item.mail_date, max_age_hours, now)
            if _next_action(leave_existing.get((item.id, event)), within) != "send":
                continue
            if not within:
                await record_leave(item, event, recipient, "skipped_too_old", None)
                continue
            if recipient is None:
                await record_leave(item, event, recipient, "skipped_no_recipient", None)
                continue
            leave_work.setdefault(recipient, []).append(
                {"item": item, "event": event, "text": text, "row": leave_card_row(item, event)})

    payslip_work: dict[str, list[dict[str, Any]]] = {}
    if payslip_enabled:
        payslip_items = (await db.execute(
            select(PayslipMailItem).where(PayslipMailItem.parse_status.in_(("OK", "PARTIAL")))
        )).scalars().all()
        if payslip_want is not None:
            payslip_items = [item for item in payslip_items if item.id in payslip_want]
        payslips["items"] = len(payslip_items)
        groups: dict[tuple[str | None, date | None], list[PayslipMailItem]] = {}
        for item in payslip_items:
            groups.setdefault((item.employee_id, item.pay_period), []).append(item)
        for (recipient, period), group in groups.items():
            payslips["periods"] += 1
            ordered = sorted(group, key=lambda i: (i.mail_date or _OLDEST, i.imap_uid or 0))
            if only and recipient not in only:
                payslips["outside_pilot"] += 1
                continue
            within = True if ignore_age else _within_max_age(ordered[0].mail_date, max_age_hours, now)
            if _next_action(payslip_notices.get((recipient, period)), within) == "send":
                if not within:
                    await record_payslip(ordered[0], recipient, period, "skipped_too_old", None)
                elif recipient is None:
                    await record_payslip(ordered[0], recipient, period, "skipped_no_recipient", None)
                else:
                    payslip_work.setdefault(recipient, []).append({"item": ordered[0], "period": period})
            for extra in ordered[1:]:
                if extra.id in payslip_extra:
                    continue
                await record_payslip(extra, recipient, period, EVENT_PAYSLIP_SAME_PERIOD,
                                     "another payslip of the same period")
                payslips["same_period"] += 1

    recipients = list(leave_work) + [who for who in payslip_work if who not in leave_work]
    for recipient in recipients:
        work = sorted(leave_work.get(recipient, []), key=_card_sort_key)
        # one payslip card per period, all of them in the same push as the leave card (LINE allows 5)
        payslip_cards = sorted(payslip_work.get(recipient, []),
                               key=lambda entry: entry["period"] or date.min)
        line_user = await binding_line_user_id(db, recipient)
        if not line_user:
            for entry in work:
                await record_leave(entry["item"], entry["event"], recipient, "skipped_not_bound", None)
            for entry in payslip_cards:
                await record_payslip(entry["item"], recipient, entry["period"], "skipped_not_bound", None)
            continue

        # One bubble per meaning, in the spec's order: awaiting, results, cancelled, then the payslip(s).
        # Each entry carries the rows it is responsible for, so a bubble that does not fit in one push can
        # be recorded honestly instead of being dropped silently.
        bubbles: list[tuple[str, str, dict[str, Any], list[dict[str, Any]]]] = []
        overflow: list[dict[str, Any]] = []
        by_kind: dict[str, list[dict[str, Any]]] = {}
        for entry in work:
            by_kind.setdefault(entry["row"]["kind"], []).append(entry)
        for kind in cards.LEAVE_KINDS:
            rows = by_kind.get(kind, [])
            if not rows:
                continue
            kept, dropped = rows[:cards.MAX_ITEMS], rows[cards.MAX_ITEMS:]
            bubbles.append((kind, cards.alt_text(kind, len(rows)),
                            cards.leave_bubble(kind, [entry["row"] for entry in kept], pilot=pilot_badge,
                                               brand=brand,
                                               link_url=leave_card_link([entry["item"] for entry in rows]),
                                               overflow=len(dropped)),
                            rows))
            overflow.extend(dropped)
        for entry in payslip_cards:
            bubbles.append((cards.KIND_PAYSLIP, cards.payslip_alt_text(entry["period"]),
                            cards.payslip_bubble(entry["period"], pilot=pilot_badge, brand=brand,
                                                 portal_url=portal_url), [entry]))
        if not bubbles:
            continue
        sending, beyond_limit = bubbles[:cards.MAX_MESSAGES], bubbles[cards.MAX_MESSAGES:]
        payloads = [(alt, contents) for _kind, alt, contents, _entries in sending]
        batches["recipients"] += 1
        batches["messages"] += len(payloads)
        leave["cards"] += sum(1 for kind, _alt, _c, _e in sending if kind != cards.KIND_PAYSLIP)
        payslips["cards"] += sum(1 for kind, _alt, _c, _e in sending if kind == cards.KIND_PAYSLIP)
        leave["overflow_rows"] += len(overflow)
        limit_rows = {id(entry) for _kind, _alt, _c, entries in beyond_limit for entry in entries}

        if dry_run:
            for entry in work:
                await record_leave(entry["item"], entry["event"], recipient, "would_send", None)
            for entry in payslip_cards:
                await record_payslip(entry["item"], recipient, entry["period"], "would_send", None)
            continue

        outcome, detail = await flex_sender(line_user, payloads, db)
        batches["line_calls"] += 1
        if any(kind != cards.KIND_PAYSLIP for kind, _alt, _c, _e in sending):
            leave["line_calls"] += 1                     # one call can carry both phases: credit both
        if any(kind == cards.KIND_PAYSLIP for kind, _alt, _c, _e in sending):
            payslips["line_calls"] += 1
        if detail == "HTTP 400":
            # LINE refused the Flex payload: send the old plain-text form of **every** owed item once and say
            # so in outcome_detail (a mixed call must not lose its payslip line).
            parts = [entry["text"] for entry in work if id(entry) not in limit_rows]
            parts += [payslip_notice_text(entry["period"], portal_url) for entry in payslip_cards
                      if id(entry) not in limit_rows]
            outcome, _fb_detail = await text_sender(line_user, text_prefix + "\n\n".join(parts), db)
            detail = FLEX_FALLBACK_DETAIL
            batches["fallback_text"] += 1
        extra_rows = {id(entry) for entry in overflow}
        for entry in work:
            if id(entry) in limit_rows:                  # never entered the push: keep it retryable
                await record_leave(entry["item"], entry["event"], recipient, "failed", MESSAGE_LIMIT_DETAIL)
                continue
            row_detail = GROUPED_OVERFLOW_DETAIL if (id(entry) in extra_rows
                                                     and outcome == "delivered") else detail
            await record_leave(entry["item"], entry["event"], recipient, outcome, row_detail)
        for entry in payslip_cards:
            if id(entry) in limit_rows:
                await record_payslip(entry["item"], recipient, entry["period"], "failed",
                                     MESSAGE_LIMIT_DETAIL)
                continue
            await record_payslip(entry["item"], recipient, entry["period"], outcome, detail)
    return {"leave": leave, "payslip": payslips, "batches": batches}


async def notify_once(db: AsyncSession, *, enabled: bool, max_age_hours: int, now: datetime,
                      line_sender=None, dry_run: bool = False,
                      only_employees: Iterable[str] = (), ignore_age: bool = False,
                      text_prefix: str = "", detail_tag: str | None = None,
                      item_ids: Iterable[Any] | None = None,
                      flex_sender=None, pilot_badge: bool = False) -> dict[str, Any]:
    """The leave phase (task 070/071's entry point) — now sending one grouped card per recipient.

    Writes one `leave_notifications` row per (item, event), every outcome, each in its own transaction.
    `enabled=false` sends nothing and records nothing. Task 071's pilot switches are unchanged:
    `only_employees` (outsiders are counted in `outside_pilot` and get no row), `ignore_age`, `text_prefix`
    (kept for the plain-text fallback), `detail_tag`, `item_ids`; task 074 adds `flex_sender` and
    `pilot_badge` (the grey `ทดสอบ` badge instead of the text prefix).
    """
    result = await notify_batches(
        db, leave_enabled=enabled, payslip_enabled=False, max_age_hours=max_age_hours, now=now,
        line_sender=line_sender, flex_sender=flex_sender, dry_run=dry_run, only_employees=only_employees,
        ignore_age=ignore_age, text_prefix=text_prefix, detail_tag=detail_tag, leave_item_ids=item_ids,
        pilot_badge=pilot_badge)
    return result["leave"]



async def notify_payslips_once(db: AsyncSession, *, enabled: bool, max_age_hours: int, now: datetime,
                               portal_url: str = "", line_sender=None, dry_run: bool = False,
                               only_employees: Iterable[str] = (), ignore_age: bool = False,
                               text_prefix: str = "", detail_tag: str | None = None,
                               item_ids: Iterable[Any] | None = None,
                               flex_sender=None, pilot_badge: bool = False) -> dict[str, Any]:
    """The payslip phase (task 072's entry point) — now a Flex card, one per person per pay period.

    A thin wrapper over `notify_batches`, so the payslip notices share the leave phase's send path, retry
    rules, window, allowlist and per-item bookkeeping. Task 072's rule is unchanged: the first item of the
    period in mail-date order carries the notice and every later item is recorded `skipped_same_period`.
    """
    result = await notify_batches(
        db, leave_enabled=False, payslip_enabled=enabled, max_age_hours=max_age_hours, now=now,
        portal_url=portal_url, line_sender=line_sender, flex_sender=flex_sender, dry_run=dry_run,
        only_employees=only_employees, ignore_age=ignore_age, text_prefix=text_prefix,
        detail_tag=detail_tag, payslip_item_ids=item_ids, pilot_badge=pilot_badge)
    return result["payslip"]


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
                # Task 074: one call builds both card types and sends one push per recipient — the leave
                # card first, the payslip card second — under the same lock, window, allowlist and retries.
                batch_result = await notify_batches(
                    db, leave_enabled=notify_enabled, payslip_enabled=payslip_notify_enabled,
                    max_age_hours=notify_max_age_hours, now=now, portal_url=payslip_portal_url,
                    only_employees=only_employees)
                notify_counts = batch_result["leave"]
                notify_counts["payslip"] = batch_result["payslip"]
                notify_counts["batches"] = batch_result["batches"]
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
                              "undecodable_header": 0, "notify": None, "payslip_notify": None}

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
                if parsed.undecodable_header:
                    result["undecodable_header"] += 1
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
            batch = await notify_batches(
                db, leave_enabled=True, payslip_enabled=True, max_age_hours=max_age_hours, now=now,
                portal_url=portal_url, only_employees=allowlist, ignore_age=True,
                text_prefix=PILOT_TEXT_PREFIX, detail_tag=PILOT_DETAIL_TAG, pilot_badge=True,
                leave_item_ids=handled_ids, payslip_item_ids=payslip_ids, dry_run=dry)
            result["notify"] = batch["leave"]
            result["payslip_notify"] = batch["payslip"]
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
    print("  unparsed_fields:", counts.get("unparsed_fields", 0))
    print("  undecodable_header:", counts.get("undecodable_header", 0))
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
    print("  undecodable_header:", result.get("undecodable_header", 0))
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
          "attempted:", counts.get("attempted"), "line_calls:", counts.get("line_calls"),
          "cards:", counts.get("cards"), "overflow_rows:", counts.get("overflow_rows"))
    print("  by_event:", counts.get("by_event"))
    print("  by_outcome:", counts.get("by_outcome"))
    if counts.get("skipped"):
        print("  skipped:", counts["skipped"])


def _print_payslip_summary(counts: dict[str, Any]) -> None:
    """Counts only — a payslip notice never carries an amount, a name or a file name."""
    print("payslip notify summary")
    print("  enabled:", counts.get("enabled"), "items:", counts.get("items"),
          "periods:", counts.get("periods"), "attempted:", counts.get("attempted"),
          "line_calls:", counts.get("line_calls"), "cards:", counts.get("cards"))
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
    parser.add_argument("--send-test-card", metavar="EMPLOYEE_ID", default=None,
                        help="send the sample Flex cards (synthetic data) to that employee's APPROVED "
                             "binding; writes nothing to the database")
    parser.add_argument("--pilot-history", metavar="N", default=None,
                        help="import the newest N (1-10) mails that involve the pilot allowlist and notify "
                             "them with a [ทดสอบ] prefix; requires LEAVE_NOTIFY_ONLY_EMPLOYEES")
    parser.add_argument("--backfill-report-fields", action="store_true",
                        help="fill leave_type_code/qty_value/qty_unit on stored rows where they are NULL "
                             "(never overwrites a value); no mailbox contact, prints counts only")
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


def sample_card_payloads(*, portal_url: str, brand: str,
                        link_url: str | None) -> list[tuple[str, str, dict[str, Any]]]:
    """The synthetic sample bubbles of `--send-test-card` — invented values only, never a real one.

    `(kind, alt_text, contents)` in send order: awaiting (3 rows, several leave types, one very long name),
    results (1 approved + 1 not approved, so the header shows the mixed colour), cancelled (1 row) and the
    payslip. `link_url` is the button target of every bubble that has one — the caller passes the newest
    stored link (or the fallback), so the sample teaches the real look.
    """
    def row(kind: str, name: str | None, raw_type: str, start: date, end: date | None,
            qty: str | None, approved: bool | None = None) -> dict[str, Any]:
        return {"kind": kind, "name": name, "type": cards.leave_type_label(raw_type),
                "dates": cards.date_range_text(start, end), "qty": cards.quantity_label(qty),
                "approved": approved}

    awaiting = [
        row(cards.KIND_AWAITING, "ทดสอบ ตัวอย่างที่หนึ่ง", "-01ลาพักร้อน(ตามสิทธิ)-",
            date(2026, 10, 9), date(2026, 10, 11), "1.00 วัน"),
        row(cards.KIND_AWAITING, "ทดสอบ ตัวอย่างที่สอง", "-06ลากิจ(ตามสิทธิ)-",
            date(2026, 10, 12), None, "0.50 วัน"),
        row(cards.KIND_AWAITING, "ทดสอบ ตัวอย่างที่สามที่มีชื่อยาวมากจนต้องถูกตัดให้สั้นลงและยาวต่ออีกนิด",
            "-07ลา OT-", date(2026, 10, 14), date(2026, 10, 14), "2.00 ชั่วโมง"),
    ]
    results = [
        row(cards.KIND_RESULTS, None, "-05ป่วยมีใบแพทย์(ตามสิทธิ)-", date(2026, 10, 1), None, "1 วัน", True),
        row(cards.KIND_RESULTS, None, "-03ลาบวช-", date(2026, 10, 5), date(2026, 10, 6), "2 วัน", False),
    ]
    cancelled = [
        row(cards.KIND_CANCELLED, None, "-06ลากิจ(ตามสิทธิ)-", date(2026, 10, 7), date(2026, 10, 8),
            "1 วัน"),
    ]
    period = date(2026, 9, 30)
    return [
        (cards.KIND_AWAITING, cards.alt_text(cards.KIND_AWAITING, len(awaiting)),
         cards.leave_bubble(cards.KIND_AWAITING, awaiting, pilot=True, brand=brand, link_url=link_url)),
        (cards.KIND_RESULTS, cards.alt_text(cards.KIND_RESULTS, len(results)),
         cards.leave_bubble(cards.KIND_RESULTS, results, pilot=True, brand=brand, link_url=link_url)),
        (cards.KIND_CANCELLED, cards.alt_text(cards.KIND_CANCELLED, len(cancelled)),
         cards.leave_bubble(cards.KIND_CANCELLED, cancelled, pilot=True, brand=brand, link_url=link_url)),
        (cards.KIND_PAYSLIP, cards.payslip_alt_text(period),
         cards.payslip_bubble(period, pilot=True, brand=brand, portal_url=portal_url)),
    ]


def _send_test_card(employee_id: str) -> int:
    """`--send-test-card <employee_id>`: the sample bubbles to that employee's APPROVED binding.

    Prints **one line per bubble** (`leave-awaiting delivered`, `payslip skipped (LEAVE_NOTIFY_ENABLED is
    off)` …) so a card that does not arrive always has a stated reason. Writes nothing to the database.
    Exit 2 when both notify switches are off (nothing to preview at all). **The User runs this** — it is a
    real LINE message to a real phone.
    """
    if not (settings.leave_notify_enabled or settings.payslip_notify_enabled):
        print("both LEAVE_NOTIFY_ENABLED and PAYSLIP_NOTIFY_ENABLED are off: nothing to preview",
              file=sys.stderr)
        return 2
    for kind, status in asyncio.run(send_test_card(employee_id)):
        print(f"{kind} {status}")
    return 0


async def send_test_card(employee_id: str) -> list[tuple[str, str]]:
    """The awaitable core of `--send-test-card` (the CLI wrapper owns the switches and the exit code).

    Returns `[(kind, status)]` in send order, one entry per bubble including the ones a switch keeps out.
    Reads a binding, the channel token and **one** newest stored `link_url` (read-only, never printed) and
    sends only the synthetic sample bubbles; it never writes a row.
    """
    from app.database import AsyncSessionLocal
    from app.line_router import brand_name, send_line_flex_notifications

    off_reasons = {cards.KIND_PAYSLIP: "skipped (PAYSLIP_NOTIFY_ENABLED is off)",
                   cards.KIND_AWAITING: "skipped (LEAVE_NOTIFY_ENABLED is off)",
                   cards.KIND_RESULTS: "skipped (LEAVE_NOTIFY_ENABLED is off)",
                   cards.KIND_CANCELLED: "skipped (LEAVE_NOTIFY_ENABLED is off)"}
    wanted = [kind for kind in cards.LEAVE_KINDS if settings.leave_notify_enabled]
    if settings.payslip_notify_enabled:
        wanted.append(cards.KIND_PAYSLIP)

    async with AsyncSessionLocal() as db:
        line_user = await binding_line_user_id(db, employee_id)
        if not line_user:
            return [(kind, "skipped (no APPROVED LINE binding)") for kind in cards.ALL_KINDS]
        brand = await brand_name(db)
        link_url = await newest_link_url(db) or TEST_CARD_FALLBACK_LINK
        payloads = [(alt, contents) for kind, alt, contents
                    in sample_card_payloads(portal_url=settings.payslip_portal_url, brand=brand,
                                            link_url=link_url) if kind in wanted]
        outcome, _detail = await send_line_flex_notifications(line_user, payloads, db)
    return [(kind, outcome if kind in wanted else off_reasons[kind]) for kind in cards.ALL_KINDS]


def _backfill_report_fields() -> int:
    """`--backfill-report-fields`: DB-only, no mailbox, no config; safe to repeat (task 078)."""
    async def go() -> dict[str, int]:
        from app.database import AsyncSessionLocal
        async with AsyncSessionLocal() as db:
            return await backfill_report_fields(db)

    counts = asyncio.run(go())
    print("backfill report fields: rows seen", counts["seen"],
          "/ filled", counts["filled"], "/ left NULL", counts["left_null"])
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = build_parser().parse_args(argv)

    # `--backfill-report-fields` touches only the database: no mailbox, no config check (task 078).
    if args.backfill_report_fields:
        return _backfill_report_fields()
    # `--send-test-notice` never touches the mailbox and writes nothing; the User runs it himself.
    if args.send_test_notice:
        return _send_test_notice(args.send_test_notice)
    # `--send-test-card` sends the sample Flex cards from synthetic data; the User runs it, never AI Dev.
    if args.send_test_card:
        return _send_test_card(args.send_test_card)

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
                    batch = await notify_batches(
                        db, leave_enabled=settings.leave_notify_enabled,
                        payslip_enabled=settings.payslip_notify_enabled,
                        max_age_hours=settings.leave_notify_max_age_hours,
                        now=datetime.now(timezone.utc), dry_run=True, only_employees=allowlist,
                        portal_url=settings.payslip_portal_url)
                    counts = batch["leave"]
                    counts["payslip"] = batch["payslip"]
                    return counts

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
