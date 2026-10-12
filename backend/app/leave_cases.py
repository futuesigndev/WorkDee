"""Task 079 — the one place that decides a leave case's state, its days and the safe e-Leave link.

These functions were **moved here from `leave_router`** (task 076) so the supervisor's LIFF page and the HR
report page can never disagree about what a case's state is — the spec's one allowed change to 076's code.
`leave_router` imports the same names back, so the 076 page, its suite and its route behaviour are unchanged
(the opaque `case_key` output is byte-identical to before).

The rule (task 076, reused by task 079): a **case** is one document (`document_no`; a row without one is its
own case). Its state is decided by its **newest usable row** — `FAILED` rows are ignored, and a `RESULT` only
counts when it carries a status text (the same classification the LINE notice cards use). Ordering is
`mail_date` descending with `id` descending as the tie-break, so a re-sent REQUEST never overturns a newer
RESULT or CANCEL.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from decimal import Decimal
from typing import Iterable

from app import leave_mail_poller as poller
from app.models import LeaveMailItem

STATE_AWAITING = "AWAITING"
STATE_APPROVED = "APPROVED"
STATE_NOT_APPROVED = "NOT_APPROVED"
STATE_CANCELLED = "CANCELLED"
APPROVAL_STATES = (STATE_AWAITING, STATE_APPROVED, STATE_NOT_APPROVED, STATE_CANCELLED)

#: The kinds whose rows may decide a case's state, mapped to the state they mean.
_KIND_STATE = {
    "REQUEST": STATE_AWAITING,
    "CANCEL": STATE_CANCELLED,
}

#: The unit words the two report columns are filled from (task 083; the poller owns the parsing itself).
DAY_UNIT = "วัน"
HOUR_UNIT = "ชม"


def mail_instant(value: datetime | None) -> datetime:
    """A comparable instant for a stored `mail_date` (naive values are read as UTC, never as local)."""
    if value is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def newest_first(rows: Iterable[LeaveMailItem]) -> list[LeaveMailItem]:
    """The case's rows, newest usable-order first (mail_date desc, id desc)."""
    return sorted(rows, key=lambda row: (mail_instant(row.mail_date), row.id), reverse=True)


def case_group(row: LeaveMailItem) -> str:
    """The grouping key: the document number, or a per-row key when the row carries none."""
    document_no = (row.document_no or "").strip()
    return document_no or f"row:{row.id}"


def case_key_for(row: LeaveMailItem) -> str:
    """The **opaque** case key (task 076, unchanged output): a hash of the document number, or of the row
    id when there is none. Deterministic, so the same document answers with the same key on every request.
    """
    document_no = (row.document_no or "").strip()
    seed = f"leave-case:{document_no}" if document_no else f"leave-row:{row.id}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def safe_link(url: str | None) -> str | None:
    """`http`/`https` only — anything else (`javascript:`, `ftp:`, empty) becomes `None` and no button."""
    value = (url or "").strip()
    if not value or value.split(":", 1)[0].lower() not in ("http", "https"):
        return None
    return value


def case_state(rows: Iterable[LeaveMailItem]) -> tuple[str, LeaveMailItem] | None:
    """`(state, deciding row)` from the case's newest **usable** row, or `None` when no row can decide.

    `FAILED` rows are ignored outright. A `PARTIAL` row is used only when it carries what its state needs —
    a `RESULT` needs its status text, because without it there is no way to say approved or not approved
    (the same classification the notice cards use decides which).
    """
    for row in newest_first(rows):
        if row.parse_status == "FAILED":
            continue
        if row.kind == "RESULT":
            if not (row.result_status_text or "").strip():
                continue                      # a PARTIAL without its status text decides nothing
            state = STATE_APPROVED if poller.status_is_approved(row.result_status_text) else STATE_NOT_APPROVED
            return state, row
        if row.kind in _KIND_STATE:
            return _KIND_STATE[row.kind], row
    return None


def _case_column(rows: Iterable[LeaveMailItem], attr: str) -> Decimal | None:
    """The case's value from one column: its newest **RESULT** row that has it, else its newest REQUEST."""
    ordered = newest_first(rows)
    for kind in ("RESULT", "REQUEST"):
        for row in ordered:
            if row.kind == kind and getattr(row, attr) is not None:
                return getattr(row, attr)
    return None


def case_days(rows: Iterable[LeaveMailItem]) -> Decimal | None:
    """The case's **day figure** (`qty_days`) — the newest RESULT row's, else the REQUEST's (task 083).

    No unit test and no conversion: the value comes straight from the column the poller filled from the
    mail's Thai unit word. `None` when the mail carried no day figure.
    """
    return _case_column(rows, "qty_days")


def case_hours(rows: Iterable[LeaveMailItem]) -> Decimal | None:
    """The case's **hour figure** (`qty_hours`), same fallback rule. `None` when absent (task 083)."""
    return _case_column(rows, "qty_hours")
