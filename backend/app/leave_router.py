"""The supervisor's leave approvals in LIFF — the employee-facing read side of tasks 068-074.

One route, `GET /leave/me/approvals`, and nothing else. Tasks 068-074 store every Bplus e-Leave mail in
`leave_mail_items` and push the LINE cards; this module answers what the **approver** sees when he opens
"ใบลาที่ต้องพิจารณา" from the service hub. The round-1 design (CONTEXT.md, 2026-10-12) is explicit: the
supervisor decides **in e-Leave**, so this page is display only — there is no approve/reject route here, no
write of any kind, and no Bplus call. The one button opens the link the mail itself carried.

Rules this module keeps:

* **Own data only.** The route takes no employee id from the client. The identity is a verified LINE ID
  token plus an APPROVED binding (`get_bound_employee`, the same dependency the attendance and news
  `/me/*` routes use), so an unbound / pending / rejected / revoked account is refused with the identical
  Thai sentence those routes give.
* **A case = one leave document.** Rows are grouped by `document_no`; a row without one is its own case.
  A case is visible to the caller when he is the approver of at least one of its rows, and "who is the
  approver of this row" is answered by **task 070's own mapping** (`leave_mail_poller.notice_recipient`)
  rather than by a second rule invented here.
* **Never in the payload:** the document number, the remark, the message id, the approver's own employee
  id, any employee id (the applicant's included), `parse_note`, mail text or audit data. The case is
  identified by an opaque `case_key`.
* **Reads are not audited** — the `attendance/me/history` and `news/me` convention: a read writes nothing.

Measured limit worth knowing (report 076, counts only): live RESULT rows carry **no** `approver_employee_id`
(0 of 2), so a case whose REQUEST mail was never stored is visible to nobody. Two of the eight live cases are
exactly that, and the route deliberately does not guess an approver for them.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import leave_cards as cards
from app import leave_mail_poller as poller
from app.database import get_db
from app.line_identity import LineIdentity, get_bound_employee, get_verified_line_identity
from app.models import LeaveMailItem

router = APIRouter(prefix="/leave", tags=["leave"])

# ─── The window, the page and the four states (every number lives here, once) ───────────────────────
APPROVALS_WINDOW_DAYS = 60      # a case older than this drops off the page
APPROVALS_PAGE_SIZE = 20        # cases per response

STATE_AWAITING = "AWAITING"
STATE_APPROVED = "APPROVED"
STATE_NOT_APPROVED = "NOT_APPROVED"
STATE_CANCELLED = "CANCELLED"
APPROVAL_STATES = (STATE_AWAITING, STATE_APPROVED, STATE_NOT_APPROVED, STATE_CANCELLED)

# Thai sentences the page shows as-is (the same wording the cards use for the four states).
STATE_NOT_VALID_TH = (
    "สถานะที่เลือกไม่ถูกต้อง กรุณาเลือกจาก รออนุมัติ อนุมัติ ไม่อนุมัติ หรือ ยกเลิก"
)
CURSOR_PAIR_TH = "ตัวบอกตำแหน่งของรายการถัดไปไม่ครบ (ต้องส่ง before และ before_id มาคู่กัน)"
CURSOR_TIMEZONE_TH = "เวลาของตัวบอกตำแหน่งต้องระบุเขตเวลา (เช่น 2026-09-30T07:00:00+00:00)"

# The kinds whose rows may decide a case's state, mapped to the state they mean.
_KIND_STATE = {
    "REQUEST": STATE_AWAITING,
    "CANCEL": STATE_CANCELLED,
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _mail_instant(value: datetime | None) -> datetime:
    """A comparable instant for a stored `mail_date` (naive values are read as UTC, never as local)."""
    if value is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def case_key_for(row: LeaveMailItem) -> str:
    """The opaque case key: a hash of the document number, or of the row id when there is none.

    Opaque on purpose — the page never needs the document number, and the payload must not carry it. It is
    deterministic, so the same document answers with the same key on every request and in the cursor.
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


def case_row(*, employee_name: str | None, leave_type: str | None, date_from,
             date_to, qty_text: str | None, link_url: str | None,
             mail_date: datetime | None) -> dict[str, Any]:
    """One response row — the page's own field list, and nothing else."""
    return {
        "employee_name": employee_name,
        "leave_type": cards.leave_type_label(leave_type),
        "date_from": date_from.isoformat() if date_from else None,
        "date_to": date_to.isoformat() if date_to else None,
        "quantity": cards.quantity_label(qty_text),
        "link_url": safe_link(link_url),
        "mail_date": mail_date.isoformat() if mail_date else None,
    }


def case_state(rows: Iterable[LeaveMailItem]) -> tuple[str, LeaveMailItem] | None:
    """`(state, deciding row)` from the case's newest **usable** row, or `None` when no row can decide.

    `FAILED` rows are ignored outright. A `PARTIAL` row is used only when it carries what its state needs —
    a `RESULT` needs its status text, because without it there is no way to say approved or not approved
    (the same classification the notice cards use decides which). Ordering is `mail_date` descending with
    `id` descending as the tie-break, so a re-sent REQUEST never overturns a newer RESULT or CANCEL.
    """
    ordered = sorted(rows, key=lambda row: (_mail_instant(row.mail_date), row.id), reverse=True)
    for row in ordered:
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


def case_dict(key: str, rows: list[LeaveMailItem]) -> dict[str, Any] | None:
    """One case, or `None` when nothing in it can decide a state (never a half-built row).

    The state comes from the newest **usable** row, but `mail_date` is the case's newest row whatever it
    says: that is the value the window, the ordering and the cursor all use, so the page's dates stay in
    step with the order it renders. When the newest mail is one that cannot decide (a `PARTIAL` RESULT with
    no status text), the card therefore shows the newest mail's date with the older state — which is the
    truth, not a hole.
    """
    decided = case_state(rows)
    if decided is None:
        return None
    state, row = decided
    return {"case_key": key, "state": state, **case_row(
        employee_name=row.employee_name, leave_type=row.leave_type_text,
        date_from=row.date_from, date_to=row.date_to, qty_text=row.qty_text,
        link_url=row.link_url, mail_date=rows[0].mail_date)}


def visible_to(rows: Iterable[LeaveMailItem], employee_id: str) -> bool:
    """Is `employee_id` the approver of at least one row of this case?

    Uses task 070's own mapping (`notice_recipient`) — the function the poller uses to decide who receives
    an approval request — so the page and the LINE notice can never disagree about who the approver is.
    A `RESULT` or `CANCEL` row maps to the *applicant* there, so only the REQUEST rows are considered:
    that is exactly the "the case's REQUEST row names me" rule the spec settled on.
    """
    for row in rows:
        event, recipient = poller.notice_recipient(row.kind, row.employee_id, row.approver_employee_id)
        if event == poller.EVENT_REQUEST and recipient == employee_id:
            return True
    return False


async def load_cases(db: AsyncSession) -> list[tuple[str, list[LeaveMailItem]]]:
    """Every stored case, keyed by the opaque key, **newest row first inside each case**.

    The whole table is read and grouped in Python on purpose: a case's REQUEST row may be older than the
    window (an approval that took weeks), and the cookie-cutter "filter the window in SQL first" would drop
    it and lose both the approver and the state. The table holds one row per real mail (8 live), so this is
    a few hundred rows at most in practice; the report records the volume limit.

    The per-case sort is not decoration: the case's window position, its order and the cursor all read
    `rows[0]`, so the list has to be newest-first before anything looks at it.
    """
    rows = (await db.execute(
        select(LeaveMailItem).where(LeaveMailItem.parse_status.in_(("OK", "PARTIAL")))
    )).scalars().all()
    grouped: dict[str, list[LeaveMailItem]] = {}
    for row in rows:
        grouped.setdefault(case_key_for(row), []).append(row)
    for case_rows in grouped.values():
        case_rows.sort(key=lambda row: (_mail_instant(row.mail_date), row.id), reverse=True)
    return list(grouped.items())


@router.get("/me/approvals")
async def list_my_approvals(
    state: str | None = Query(None, description="กรองตามสถานะ: AWAITING, APPROVED, NOT_APPROVED, CANCELLED"),
    before: datetime | None = Query(None, description="mail_date ของการ์ดสุดท้ายที่เห็นแล้ว"),
    before_id: str | None = Query(None, description="case_key ของการ์ดสุดท้ายที่เห็นแล้ว"),
    db: AsyncSession = Depends(get_db),
    identity: LineIdentity = Depends(get_verified_line_identity),
):
    """The leave documents this caller has to decide, newest first, plus the count per state.

    `counts` is the number of **visible, in-window** cases per state, ignoring the `state` filter, so the
    page can label its chips without a second call. The cursor is the last case's `(mail_date, case_key)`
    pair: a mail that arrives between page one and page two is newer than the cursor and can neither repeat
    a case already shown nor hide one that was not (a page number would do both).

    Nothing is written — not an audit row, not a cache entry — and the route never asks for `link_url`: it
    answers with the link only when the stored value is already `http`/`https`.
    """
    employee_id = await get_bound_employee(identity, db)

    if state is not None and state not in APPROVAL_STATES:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=STATE_NOT_VALID_TH)
    if (before is None) != (before_id is None):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=CURSOR_PAIR_TH)
    if before is not None and before.tzinfo is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=CURSOR_TIMEZONE_TH)

    cutoff = _utcnow() - timedelta(days=APPROVALS_WINDOW_DAYS)
    visible: list[tuple[str, dict[str, Any], list[LeaveMailItem]]] = []
    for key, rows in await load_cases(db):
        if not any(row.approver_employee_id for row in rows):
            continue                          # nobody to show it to: a case with no REQUEST row
        if not visible_to(rows, employee_id):
            continue                          # somebody else's approval
        if _mail_instant(rows[0].mail_date) < cutoff:
            continue                          # the newest row fell out of the window
        payload = case_dict(key, rows)
        if payload is None:
            continue                          # nothing in the case can decide a state
        visible.append((key, payload, rows))

    counts = {value: 0 for value in APPROVAL_STATES}
    for _key, payload, _rows in visible:
        counts[payload["state"]] += 1

    ordered = sorted(visible, key=lambda entry: (_mail_instant(entry[2][0].mail_date), entry[0]),
                     reverse=True)
    if before is not None and before_id is not None:
        ordered = [entry for entry in ordered
                   if (_mail_instant(entry[2][0].mail_date), entry[0])
                   < (_mail_instant(before), before_id)]
    if state is not None:
        ordered = [entry for entry in ordered if entry[1]["state"] == state]

    page = ordered[:APPROVALS_PAGE_SIZE]
    more = len(ordered) > APPROVALS_PAGE_SIZE
    next_cursor = None
    if more and page:
        last_key, _payload, last_rows = page[-1]
        next_cursor = {"before": _mail_instant(last_rows[0].mail_date).isoformat(), "before_id": last_key}

    return {
        "items": [payload for _key, payload, _rows in page],
        "counts": counts,
        "states": list(APPROVAL_STATES),
        "next": next_cursor,
        "page_size": APPROVALS_PAGE_SIZE,
        "window_days": APPROVALS_WINDOW_DAYS,
        "state": state,
    }
