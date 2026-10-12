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
from app.models import LeaveMailItem, LeaveMailState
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


def item_values(parsed: ParsedMail, *, uid: int | None, uidvalidity: int | None,
                folder: str) -> dict[str, Any]:
    """The DB row for one parsed mail. `message_id` is synthesised when the header is missing, so the
    unique index still makes a re-run idempotent."""
    message_id = parsed.message_id or f"imap:{folder}:{uidvalidity or 0}:{uid or 0}"
    return {
        "message_id": message_id,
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


# ─── IMAP source ──────────────────────────────────────────────────────────────────────────────────

class MailSource(Protocol):
    """The only mailbox operations the poller is allowed to perform (read-only)."""

    def select_readonly(self, folder: str) -> tuple[int, int | None]: ...
    def from_uids(self, sender: str) -> list[bytes]: ...
    def fetch_many(self, uids: list[bytes]) -> list[bytes]: ...
    def fetch_flags(self, uids: list[bytes]) -> dict[str, str]: ...
    def logout(self) -> None: ...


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
        "by_kind": {k: 0 for k in STORE_KINDS},
        "by_parse_status": {k: 0 for k in PARSE_STATUSES},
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
    counts = _empty_counts()
    exists, uidvalidity = source.select_readonly(folder)
    uids = source.from_uids(sender)
    counts["from_sender"] = len(uids)
    counts["folder_exists"] = exists
    counts["uidvalidity"] = uidvalidity

    async with session_factory() as db:
        locked = await db.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LEAVE_MAIL_LOCK_KEY})
        if not locked:
            counts["status"] = "locked"
            counts["exit_code"] = 0
            return counts
        try:
            state = await _get_state(db, folder)
            rescan = state.uidvalidity is None or state.uidvalidity != uidvalidity
            last_uid = 0 if rescan else int(state.last_uid or 0)
            cutoff_day = now.astimezone(BANGKOK_TZ).date() - timedelta(days=max(0, backfill_days))
            candidates = [u for u in uids if int(u) > last_uid]

            for i in range(0, len(candidates), FETCH_BATCH):
                chunk = candidates[i:i + FETCH_BATCH]
                raws = source.fetch_many(chunk)
                for uid_bytes, raw in zip(chunk, raws):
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
        finally:
            try:
                await db.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": LEAVE_MAIL_LOCK_KEY})
            except Exception:  # noqa: BLE001
                pass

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
        raws = source.fetch_many(chunk)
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
    if "buddhist_year_dates" in counts:
        print("  buddhist_year_dates:", counts.get("buddhist_year_dates"))
    if "seen_flags_changed" in counts:
        print("  seen_flags_changed:", counts.get("seen_flags_changed"))
    if counts.get("status") == "locked":
        print("  status: another run active (nothing done)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Poll the Bplus e-leave mailbox (one run = one poll).")
    parser.add_argument("--dry-run", action="store_true",
                        help="read the mailbox and print counts only; write nothing to the database")
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = build_parser().parse_args(argv)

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
        if args.dry_run:
            counts = dry_run(source, folder=folder, sender=sender)
        else:
            from app.database import AsyncSessionLocal

            counts = asyncio.run(poll_once(source, AsyncSessionLocal, folder=folder, sender=sender,
                                           backfill_days=settings.leave_mail_backfill_days))
    except PollError as exc:
        print(f"poll failed: {exc}", file=sys.stderr)
        return 3
    finally:
        source.logout()

    _print_summary(counts)
    return int(counts.get("exit_code", 0))


if __name__ == "__main__":
    sys.exit(main())
