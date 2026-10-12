"""Task 079 — the HR leave report (admin web): a pivot of employees x leave types, a drill-down, a CSV
export and the LINE notice counts.

Everything here is **read-only** except the one `LEAVE_REPORT_EXPORT` audit row the CSV writes (the same
convention as the attendance export of task 024). The report answers three questions the HR team asked
(User, 2026-10-12):

* how much leave each employee has **used**, by type, counted **by document** (a cancelled document is not
  used) and shown in **days** when the mail's unit is `วัน` (any other unit counts as a case and is listed
  under "units other / not stated" — never converted, never dropped);
* the individual documents behind a number, with a link to e-Leave;
* how the LINE notices for those mails went.

Round 1 has **no allowance comparison** (days used only). The case/state rule and the days rule live in
`leave_cases` (shared with the supervisor LIFF page of task 076) so the two pages can never disagree.

The whole table is read once per request and grouped in Python: a case's rows must all be seen together (a
case's REQUEST mail can predate the window by weeks), the live table holds one row per real mail, and the
spec allows "aggregate in SQL **or** on a bounded set". The query count is therefore constant (1 for the
summary, 1 for the cases page) no matter how many employees match.
"""
from __future__ import annotations

import csv
import io
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Iterable

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import leave_cards as cards
from app import leave_cases as cases
from app.database import get_db
from app.dependencies import require_permission
from app.models import AuditLog, LeaveMailItem, LeaveNotification
from app.photo_storage import BANGKOK_TZ

router = APIRouter(prefix="/admin/leave/report", tags=["leave-report"])

#: The seeded menu key this report is guarded by (granted to Admin only).
REPORT_PERMISSION = "leave-report"

EXPORT_AUDIT_ACTION = "LEAVE_REPORT_EXPORT"
EXPORT_MAX_ROWS = 20_000            # rows of the CSV before the request is refused
MAX_SPAN_YEARS = 3                  # the widest date window the summary/cases/export accept
PAGE_SIZE = 50                      # employee rows / case rows per page

UNKNOWN_TYPE_TH = "ไม่ระบุประเภท"       # the label of a `NULL` type code
SPAN_TOO_LONG_TH = "ช่วงวันที่กว้างเกินไป กรุณาเลือกไม่เกิน 3 ปี"
EXPORT_TOO_MANY_TH = "ข้อมูลมากเกินไป กรุณาเลือกช่วงวันที่ให้แคบลง"

CASE_HEADERS = ["วันที่ลา", "รหัสพนักงาน", "ชื่อ-นามสกุล", "ประเภทการลา", "รหัสประเภท",
                "สถานะ", "จำนวน", "วัน", "ชม.", "เลขที่เอกสาร", "วันที่รับเมล"]

STATE_LABEL_TH = {
    cases.STATE_AWAITING: "รออนุมัติ",
    cases.STATE_APPROVED: "อนุมัติ",
    cases.STATE_NOT_APPROVED: "ไม่อนุมัติ",
    cases.STATE_CANCELLED: "ยกเลิก",
}

#: Cells that a spreadsheet treats as a formula when a file is opened.
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


# ─── Small helpers ─────────────────────────────────────────────────────────────────────────────────

def bangkok_today() -> date:
    return datetime.now(timezone.utc).astimezone(BANGKOK_TZ).date()


def default_year_window() -> tuple[date, date]:
    """The current calendar year in Asia/Bangkok (the report opens on year-to-date)."""
    today = bangkok_today()
    return date(today.year, 1, 1), date(today.year, 12, 31)


def known_state(state: str | None) -> str:
    """The four states; an unknown value is treated as not-approved (never counted as used)."""
    return state if state in cases.APPROVAL_STATES else cases.STATE_NOT_APPROVED


def format_days(value: Decimal | None) -> str | None:
    """`3.00` → `3`, `0.50` → `0.50`, `1.25` → `1.25` (two decimals, whole numbers show none)."""
    if value is None:
        return None
    quantised = value.quantize(Decimal("0.01"))
    if quantised == quantised.to_integral_value():
        return str(quantised.to_integral_value())
    return f"{quantised:.2f}"


def csv_cell(value: Any) -> str:
    """A user-supplied string, safe in a spreadsheet (a leading formula character is prefixed with `'`)."""
    text_value = "" if value is None else str(value)
    if text_value.startswith(FORMULA_PREFIXES):
        return "'" + text_value
    return text_value


def plain(value: Any) -> str:
    """A value the server produced itself (dates, codes, numbers) — never formula-guarded."""
    return "" if value is None else str(value)


def _resolve_window(date_from: date | None, date_to: date | None) -> tuple[date, date]:
    if date_from is None or date_to is None:
        default_from, default_to = default_year_window()
        date_from = date_from or default_from
        date_to = date_to or default_to
    if date_to < date_from:
        raise HTTPException(status_code=422, detail="วันที่สิ้นสุดต้องไม่ก่อนวันที่เริ่มต้น")
    if (date_to - date_from) > timedelta(days=MAX_SPAN_YEARS * 366):
        raise HTTPException(status_code=422, detail=SPAN_TOO_LONG_TH)
    return date_from, date_to


def _like_escape(value: str) -> str:
    """Escape LIKE wildcards so a user's `%` or `_` is matched literally (used below in the row filter)."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# ─── Case aggregation (one read, grouped in Python) ────────────────────────────────────────────────

class CaseRow:
    """One document, reduced to what the report needs. Never holds the remark or the raw mail text."""

    __slots__ = ("group", "employee_id", "employee_name", "type_code", "type_text", "state", "days",
                 "hours", "quantity", "date_from", "date_to", "document_no", "link_url", "mail_date", "rows")

    def __init__(self, group: str, rows: list[LeaveMailItem]) -> None:
        self.group = group
        self.rows = rows
        ordered = cases.newest_first(rows)
        decided = cases.case_state(rows)
        state, deciding = decided if decided else (None, None)
        self.state = known_state(state)
        used = state == cases.STATE_APPROVED
        self.days = cases.case_days(rows) if used else None
        # An hour figure is reported only when the case has **no** day figure (task 083): a case that carries
        # both is counted in days alone and its hours never leak into the hours-only column.
        self.hours = cases.case_hours(rows) if (used and self.days is None) else None
        self.employee_id = deciding.employee_id if deciding else (ordered[0].employee_id if ordered else None)
        self.employee_name = _latest_name(ordered)
        self.type_code = _case_type_code(ordered, deciding)
        self.type_text = _first_text(ordered, "leave_type_text")
        self.quantity = _first_text(ordered, "qty_text")
        self.date_from = deciding.date_from if deciding else (ordered[0].date_from if ordered else None)
        self.date_to = deciding.date_to if deciding else (ordered[0].date_to if ordered else None)
        self.document_no = next((r.document_no for r in ordered if (r.document_no or "").strip()), None)
        self.link_url = cases.safe_link(next((r.link_url for r in ordered if r.link_url), None))
        self.mail_date = ordered[0].mail_date if ordered else None


def _latest_name(ordered: list[LeaveMailItem]) -> str | None:
    for row in ordered:
        if (row.employee_name or "").strip():
            return row.employee_name
    return None


def _first_text(ordered: list[LeaveMailItem], attr: str) -> str | None:
    for row in ordered:
        value = getattr(row, attr)
        if (value or "").strip():
            return value
    return None


def _case_type_code(ordered: list[LeaveMailItem], deciding: LeaveMailItem | None) -> str | None:
    if deciding is not None and (deciding.leave_type_code or "").strip():
        return deciding.leave_type_code
    for row in ordered:
        if (row.leave_type_code or "").strip():
            return row.leave_type_code
    return None


async def load_cases(db: AsyncSession, date_from: date, date_to: date) -> list[CaseRow]:
    """Every case whose leave date falls in the window, one query.

    The window is applied to `leave_mail_items.date_from` — the mail's own request date, which every row of a
    case carries (the parser sets it for REQUEST, RESULT and CANCEL alike), so filtering rows and filtering
    cases are the same thing here.
    """
    rows = (await db.execute(
        select(LeaveMailItem).where(LeaveMailItem.date_from >= date_from, LeaveMailItem.date_from <= date_to)
    )).scalars().all()
    grouped: dict[str, list[LeaveMailItem]] = {}
    for row in rows:
        grouped.setdefault(cases.case_group(row), []).append(row)
    # A case whose rows are all unusable (FAILED, or a RESULT with no status text) is **not** a case: it is
    # dropped here rather than being shown under a made-up state (task 076's `case_dict` does the same).
    return [CaseRow(group, group_rows) for group, group_rows in grouped.items()
            if cases.case_state(group_rows) is not None]


def _matches_search(case_row: CaseRow, query: str) -> bool:
    """`employee_id` exact, or the latest name containing the text (case-insensitive).

    The text is matched with plain `in` on the lowered strings, so a `%` or `_` the user types is a literal
    character — there is no LIKE pattern for a wildcard to leak into (`_like_escape` documents the same
    intent where a LIKE would have been used).
    """
    if case_row.employee_id == query:
        return True
    name = (case_row.employee_name or "").lower()
    return query.lower() in name


def _type_option_label(type_code: str | None, type_text: str | None) -> str:
    if not type_code:
        return UNKNOWN_TYPE_TH
    return cards.leave_type_label(type_text)


def _type_options(case_rows: Iterable[CaseRow]) -> list[dict[str, str | None]]:
    seen: dict[str, str] = {}
    unknown = False
    for case_row in case_rows:
        if not case_row.type_code:
            unknown = True
            continue
        seen.setdefault(case_row.type_code, _type_option_label(case_row.type_code, case_row.type_text))
    options = [{"code": code, "label": seen[code]} for code in sorted(seen)]
    if unknown:
        options.append({"code": None, "label": UNKNOWN_TYPE_TH})
    return options


def _empty_bucket() -> dict[str, Any]:
    return {"cases": 0, "days": Decimal("0"), "hours": Decimal("0")}


def _by_type_list(mapping: dict[str | None, dict[str, Any]]) -> list[dict[str, Any]]:
    """The per-type buckets as a list, codes first (sorted), the `NULL` code ("ไม่ระบุประเภท") last."""
    items = sorted(mapping.items(), key=lambda kv: (kv[0] is None, kv[0] or ""))
    return [{"code": code, "cases": bucket["cases"], "days": format_days(bucket["days"]),
             "hours": format_days(bucket["hours"])}
            for code, bucket in items]


def _aggregate(case_rows: list[CaseRow]) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, int]]:
    """Per-employee pivot rows, per-type totals and the state counts (counts only, no personal data).

    ``cases`` counts **approved documents** (used). A used case is summed into **days** when it has a day
    figure (`qty_days`), else into the **hours-only** figure (`qty_hours`), else it is counted in
    ``unspecified_cases`` ("ไม่ระบุจำนวน") — **never converted** between the two, never dropped (task 083).
    A used case with no type code lands in the `null` type bucket, which the page shows as "ไม่ระบุประเภท".
    """
    employees: dict[str, dict[str, Any]] = {}
    totals_by_type: dict[str | None, dict[str, Any]] = {}
    state_counts = {state: 0 for state in cases.APPROVAL_STATES}
    total_cases = 0
    total_days = Decimal("0")
    total_hours = Decimal("0")
    total_unspecified = 0

    for case_row in case_rows:
        state_counts[case_row.state] = state_counts.get(case_row.state, 0) + 1
        key = case_row.employee_id or ""
        entry = employees.setdefault(key, {
            "employee_id": case_row.employee_id,
            "employee_name": None,
            "name_rank": None,
            "by_type": {},
            "unspecified_cases": 0,
            "cases": 0,
            "days": Decimal("0"),
            "hours": Decimal("0"),
        })
        if case_row.employee_name:
            # The latest non-empty name for that employee id wins (a person spelled two ways is one key).
            rank = cases.mail_instant(case_row.mail_date)
            if entry["name_rank"] is None or rank > entry["name_rank"]:
                entry["employee_name"] = case_row.employee_name
                entry["name_rank"] = rank
        if case_row.state == cases.STATE_APPROVED:
            entry["cases"] += 1
            total_cases += 1
            code = case_row.type_code
            bucket = entry["by_type"].setdefault(code, _empty_bucket())
            bucket["cases"] += 1
            totals_by_type.setdefault(code, _empty_bucket())["cases"] += 1
            if case_row.days is not None:
                entry["days"] += case_row.days
                total_days += case_row.days
                bucket["days"] += case_row.days
                totals_by_type[code]["days"] += case_row.days
            elif case_row.hours is not None:
                entry["hours"] += case_row.hours
                total_hours += case_row.hours
                bucket["hours"] += case_row.hours
                totals_by_type[code]["hours"] += case_row.hours
            else:
                entry["unspecified_cases"] += 1
                total_unspecified += 1

    rows = []
    for entry in employees.values():
        rows.append({
            "employee_id": entry["employee_id"],
            "employee_name": entry["employee_name"],
            "by_type": _by_type_list(entry["by_type"]),
            "unspecified_cases": entry["unspecified_cases"],
            "cases": entry["cases"],
            "days": format_days(entry["days"]),
            "hours": format_days(entry["hours"]),
        })
    rows.sort(key=lambda row: (row["employee_id"] or ""))
    totals = {
        "cases": total_cases,
        "days": format_days(total_days),
        "hours": format_days(total_hours),
        "unspecified_cases": total_unspecified,
        "by_type": _by_type_list(totals_by_type),
    }
    return rows, totals, state_counts


# ─── Routes ───────────────────────────────────────────────────────────────────────────────────────

@router.get("/summary")
async def report_summary(
    date_from: date | None = Query(None, description="เริ่มต้น (ค่าเริ่มต้น = 1 ม.ค. ของปีปัจจุบัน)"),
    date_to: date | None = Query(None, description="สิ้นสุด (ค่าเริ่มต้น = 31 ธ.ค. ของปีปัจจุบัน)"),
    type: str | None = Query(None, description="รหัสประเภทการลา"),
    q: str | None = Query(None, max_length=120, description="รหัสพนักงาน (ตรงทั้งค่า) หรือชื่อ (บางส่วน)"),
    cursor: str | None = Query(None, description="employee_id ของแถวสุดท้ายที่เห็นแล้ว"),
    db: AsyncSession = Depends(get_db),
    _user=Depends(require_permission(REPORT_PERMISSION)),
):
    """The employees x leave-types pivot (used = approved documents only), paged by employee id."""
    date_from, date_to = _resolve_window(date_from, date_to)
    all_cases = await load_cases(db, date_from, date_to)
    if type is not None:
        all_cases = [c for c in all_cases if (c.type_code or "") == type]
    if q and q.strip():
        query = q.strip()
        all_cases = [c for c in all_cases if _matches_search(c, query)]

    employee_rows, totals, state_counts = _aggregate(all_cases)
    page = employee_rows
    next_cursor = None
    if cursor:
        page = [row for row in employee_rows if (row["employee_id"] or "") > cursor]
    if len(page) > PAGE_SIZE:
        next_cursor = page[PAGE_SIZE - 1]["employee_id"]
        page = page[:PAGE_SIZE]

    return {
        "filters": {"date_from": date_from.isoformat(), "date_to": date_to.isoformat(),
                    "type": type, "q": q},
        "types": _type_options(all_cases),
        "employees": page,
        "totals": totals,
        "state_counts": {state: state_counts.get(state, 0) for state in cases.APPROVAL_STATES},
        "next": {"employee_id": next_cursor} if next_cursor is not None else None,
        "page_size": PAGE_SIZE,
    }


@router.get("/cases")
async def report_cases(
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    type: str | None = Query(None),
    q: str | None = Query(None, max_length=120),
    employee_id: str | None = Query(None, description="เฉพาะพนักงานคนนี้"),
    cursor: str | None = Query(None, description="document_no (หรือกุญแจแถว) ของรายการสุดท้ายที่เห็นแล้ว"),
    db: AsyncSession = Depends(get_db),
    _user=Depends(require_permission(REPORT_PERMISSION)),
):
    """The drill-down: the individual documents under the current filters, newest first, paged by group key."""
    date_from, date_to = _resolve_window(date_from, date_to)
    all_cases = await load_cases(db, date_from, date_to)
    if type is not None:
        all_cases = [c for c in all_cases if (c.type_code or "") == type]
    if q and q.strip():
        query = q.strip()
        all_cases = [c for c in all_cases if _matches_search(c, query)]
    if employee_id:
        all_cases = [c for c in all_cases if (c.employee_id or "") == employee_id]

    all_cases.sort(key=lambda c: (cases.mail_instant(c.mail_date), c.group), reverse=True)
    page = all_cases
    next_cursor = None
    if cursor is not None:
        # The cursor is the last (mail_date, group) pair as one opaque string.
        marker = _decode_cursor(cursor)
        page = [c for c in all_cases if (cases.mail_instant(c.mail_date), c.group) < marker]
    if len(page) > PAGE_SIZE:
        last = page[PAGE_SIZE - 1]
        next_cursor = _encode_cursor(last)
        page = page[:PAGE_SIZE]

    return {
        "cases": [_case_payload(c) for c in page],
        "next": next_cursor,
        "page_size": PAGE_SIZE,
    }


def _case_payload(case_row: CaseRow) -> dict[str, Any]:
    return {
        "document_no": case_row.document_no,
        "state": case_row.state,
        "state_label": STATE_LABEL_TH[case_row.state],
        "type_code": case_row.type_code,
        "type_label": _type_option_label(case_row.type_code, case_row.type_text),
        "employee_id": case_row.employee_id,
        "employee_name": case_row.employee_name,
        "date_from": case_row.date_from.isoformat() if case_row.date_from else None,
        "date_to": case_row.date_to.isoformat() if case_row.date_to else None,
        "quantity": case_row.quantity,
        "days": format_days(case_row.days),
        "hours": format_days(case_row.hours),
        "mail_date": case_row.mail_date.isoformat() if case_row.mail_date else None,
        "link_url": case_row.link_url,
    }


def _encode_cursor(case_row: CaseRow) -> str:
    return f"{cases.mail_instant(case_row.mail_date).isoformat()}|{case_row.group}"


def _decode_cursor(cursor: str) -> tuple[datetime, str]:
    head, _, tail = cursor.partition("|")
    try:
        return cases.mail_instant(datetime.fromisoformat(head)), tail
    except ValueError:
        raise HTTPException(status_code=422, detail="ตัวบอกตำแหน่งของรายการถัดไปไม่ถูกต้อง")


@router.get("/notices")
async def report_notices(
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    db: AsyncSession = Depends(get_db),
    _user=Depends(require_permission(REPORT_PERMISSION)),
):
    """LINE notice delivery counts in the window (on `leave_notifications.created_at`), counts only.

    No list of names in round 1 — only how many notices of each event landed in each outcome, and how many
    distinct recipients were never reached (every outcome starting with `skipped`/`failed` at least once).
    """
    date_from, date_to = _resolve_window(date_from, date_to)
    start = datetime.combine(date_from, datetime.min.time(), tzinfo=BANGKOK_TZ)
    end = datetime.combine(date_to + timedelta(days=1), datetime.min.time(), tzinfo=BANGKOK_TZ)
    rows = (await db.execute(
        select(LeaveNotification.event, LeaveNotification.outcome,
               LeaveNotification.recipient_employee_id)
        .where(LeaveNotification.created_at >= start, LeaveNotification.created_at < end)
    )).all()

    by_event: dict[str, dict[str, int]] = {}
    reached: set[str] = set()
    all_recipients: set[str] = set()
    for event, outcome, recipient in rows:
        by_event.setdefault(event, {})
        by_event[event][outcome] = by_event[event].get(outcome, 0) + 1
        if recipient:
            all_recipients.add(recipient)
            if outcome == "delivered":
                reached.add(recipient)

    return {
        "by_event": {event: dict(sorted(outcomes.items())) for event, outcomes in sorted(by_event.items())},
        "recipients": len(all_recipients),
        "not_reached": len(all_recipients - reached),
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
    }


@router.get("/export")
async def report_export(
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    type: str | None = Query(None),
    q: str | None = Query(None, max_length=120),
    db: AsyncSession = Depends(get_db),
    _user=Depends(require_permission(REPORT_PERMISSION)),
):
    """Download the cases under the current filters as CSV (every state, with a `state` column).

    UTF-8 **with BOM** (Excel on Windows), Thai header row, ISO Gregorian dates, the formula-injection guard
    on every user-controlled cell, at most 20 000 rows (more → a Thai 422 before anything streams), and a
    file name that carries no personal data. One `LEAVE_REPORT_EXPORT` audit row is written **after** the
    last chunk — who, the filters and the row count, never a value.
    """
    date_from, date_to = _resolve_window(date_from, date_to)
    all_cases = await load_cases(db, date_from, date_to)
    if type is not None:
        all_cases = [c for c in all_cases if (c.type_code or "") == type]
    if q and q.strip():
        query = q.strip()
        all_cases = [c for c in all_cases if _matches_search(c, query)]
    all_cases.sort(key=lambda c: (cases.mail_instant(c.mail_date), c.group), reverse=True)

    if len(all_cases) > EXPORT_MAX_ROWS:
        raise HTTPException(status_code=422, detail=EXPORT_TOO_MANY_TH)

    actor_id = getattr(_user, "employee_id", None)
    stream = _csv_stream(all_cases, actor_id=actor_id, db=db, date_from=date_from, date_to=date_to,
                         type=type, q=q)
    return StreamingResponse(
        stream,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="leave-report_{date_from.isoformat()}_{date_to.isoformat()}.csv"',
            "Cache-Control": "private, no-store",
        },
    )


async def _csv_stream(all_cases: list[CaseRow], *, actor_id: str | None, db: AsyncSession,
                      date_from: date, date_to: date, type: str | None, q: str | None):
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
    writer.writerow(CASE_HEADERS)
    produced = 0
    for case_row in all_cases:
        writer.writerow([
            plain(case_row.date_from.isoformat() if case_row.date_from else ""),
            csv_cell(case_row.employee_id),
            csv_cell(case_row.employee_name),
            csv_cell(_type_option_label(case_row.type_code, case_row.type_text)),
            plain(case_row.type_code or ""),
            plain(STATE_LABEL_TH[case_row.state]),
            csv_cell(case_row.quantity),
            plain(format_days(case_row.days) or ""),
            plain(format_days(case_row.hours) or ""),
            csv_cell(case_row.document_no),
            plain(case_row.mail_date.isoformat() if case_row.mail_date else ""),
        ])
        produced += 1
    yield "\ufeff" + buffer.getvalue()

    db.add(AuditLog(
        action=EXPORT_AUDIT_ACTION,
        actor_id=actor_id,
        details=f"ส่งออกไฟล์รายงานการลา ช่วง {date_from}..{date_to}",
        metadata_json={
            "date_from": date_from.isoformat(),
            "date_to": date_to.isoformat(),
            "rows": produced,
            "filtered_by_type": bool(type),
            "filtered_by_search": bool(q),
        },
    ))
    await db.commit()
