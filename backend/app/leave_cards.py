"""Task 074 — the LINE Flex cards for the leave and payslip notices.

Pure builders only: no database, no LINE client, no logging of any value. The notify phase of
`app.leave_mail_poller` builds rows from the stored items, calls these functions, and sends the result through
`app.line_router.send_line_flex_notifications`.

Rules that live here (spec 074 + fix round 1):
  * **one bubble per meaning, up to four in one push call**: `leave-awaiting` / `leave-results` /
    `leave-cancelled` / `payslip`, in that order; empty kinds are omitted and most runs carry one bubble;
  * at most 10 item rows per bubble, then a last line `และอีก N ใบ`;
  * every row is three lines: a bold title line, a detail line, and dates/quantity on one line
    (dates left, quantity right) — never one long line joined with `·`;
  * every text colour reaches at least 4.5:1 against what is behind it (`contrast_ratio` proves it in tests);
  * the leave-type label and the quantity are derived from the stored text at send time — no hard-coded list
    of types, no extra column;
  * Thai short month with the Buddhist year, e.g. `9 ต.ค. 2569`;
  * never a remark, a document number, a password, an e-mail body or another person's id.
"""
from __future__ import annotations

import re
from datetime import date
from typing import Any, Iterable

# The eight types the User listed on 2026-10-12 are test data only — more will be added, so nothing here
# knows them: the label is derived from whatever text the mail carried.
FALLBACK_LEAVE_LABEL = "ใบลา"
MAX_ITEMS = 10                 # rows drawn per bubble (the rest become one `และอีก N ใบ` line)
MAX_MESSAGES = 5               # bubbles per push call — LINE's own limit (served in the order below)
MAX_ALT_TEXT = 400
OVERFLOW_NOTE = "และอีก {n} ใบ"

# The app's own semantic colours (CONTEXT.md 011/012): the eight web themes only move `--primary`, so a card
# does not follow a theme. Every pair below is at least 4.5:1 (the ratios are quoted in the 074 report).
COLOR_AWAITING = "#b45309"      # --color-warning, white text on it
COLOR_APPROVED = "#15803d"      # --color-success, white text on it
COLOR_REJECTED = "#dc2626"      # --color-error, white text on it
COLOR_CANCELLED = "#64748b"     # grey, white text on it
COLOR_PAYSLIP = "#1d4ed8"       # --color-info, white text on it
COLOR_MIXED = "#0f172a"        # results header when approved and not-approved are mixed
COLOR_TEXT = "#0f172a"          # row title
COLOR_DETAIL = "#475569"        # row detail line, 7.6:1 on white (the old grey was 4.5:1 at best)
COLOR_MUTED = "#64748b"         # the small brand line in the footer
COLOR_LINE = "#e2e8f0"
COLOR_WHITE = "#ffffff"
COLOR_BADGE = "#e2e8f0"
COLOR_BADGE_TEXT = "#334155"    # 8.4:1 on COLOR_BADGE (COLOR_MUTED was only 3.9:1 there)

# Three typography levels, one look in every bubble.
SIZE_HEADER = "xl"              # the coloured strip: title large and bold
SIZE_HEADER_SUB = "xs"          # one short subtitle under it
SIZE_ROW_TITLE = "md"           # row title
SIZE_ROW_DETAIL = "sm"          # row detail
LINE_SPACING = "12px"           # air for Thai tone marks on wrapped lines
MAX_WRAP_CHARS = 80             # the character guard behind `maxLines: 2` (2 lines of Thai at md size)
PADDING_CARD = "16px"           # inside the header, the body and the footer
SPACE_ROW = "12px"              # above every row, inside a divider
PADDING_BODY = "12px"           # the coloured strip's own padding

KIND_AWAITING = "leave-awaiting"
KIND_RESULTS = "leave-results"
KIND_CANCELLED = "leave-cancelled"
KIND_PAYSLIP = "payslip"
LEAVE_KINDS = (KIND_AWAITING, KIND_RESULTS, KIND_CANCELLED)
ALL_KINDS = (KIND_AWAITING, KIND_RESULTS, KIND_CANCELLED, KIND_PAYSLIP)

AWAITING_TITLE = "มีใบลารออนุมัติ {n} ใบ"
RESULTS_TITLE = "ผลการพิจารณาใบลาของคุณ"
CANCELLED_TITLE = "ใบลาที่ถูกยกเลิก"
PAYSLIP_TITLE = "สลิปเงินเดือน"
AWAITING_SUBTITLE = "กรุณาพิจารณาใน e-Leave"
BUTTON_LABELS = {KIND_AWAITING: "เปิด e-Leave เพื่อพิจารณา", KIND_RESULTS: "ดูใน e-Leave",
                 KIND_CANCELLED: "ดูใน e-Leave", KIND_PAYSLIP: "ดูสลิป"}
HEADER_COLORS = {KIND_AWAITING: COLOR_AWAITING, KIND_CANCELLED: COLOR_CANCELLED,
                 KIND_PAYSLIP: COLOR_PAYSLIP}
TITLES = {KIND_AWAITING: AWAITING_TITLE, KIND_RESULTS: RESULTS_TITLE,
          KIND_CANCELLED: CANCELLED_TITLE, KIND_PAYSLIP: PAYSLIP_TITLE}
STATUS_APPROVED = "อนุมัติ"
STATUS_REJECTED = "ไม่อนุมัติ"

THAI_MONTHS = ("ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.", "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.",
               "ธ.ค.")

SPACE = " "


def _squash(value: str) -> str:
    return SPACE.join(value.replace("\u00a0", SPACE).split())


def _srgb(channel: int) -> float:
    value = channel / 255
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


def luminance(color: str) -> float:
    """Relative luminance of `#rrggbb` (WCAG 2.1) — the test suite proves the 4.5:1 rule with this."""
    text = color.lstrip("#")
    red, green, blue = (int(text[index:index + 2], 16) for index in (0, 2, 4))
    return 0.2126 * _srgb(red) + 0.7152 * _srgb(green) + 0.0722 * _srgb(blue)


def contrast_ratio(foreground: str, background: str) -> float:
    """WCAG 2.1 contrast ratio between two `#rrggbb` colours (1.0 - 21.0)."""
    first, second = luminance(foreground), luminance(background)
    lighter, darker = max(first, second), min(first, second)
    return (lighter + 0.05) / (darker + 0.05)


def thai_short_date(value: date | None) -> str:
    """`9 ต.ค. 2569` — short Thai month, Buddhist year, the way the notices already speak to the User."""
    if value is None:
        return ""
    return f"{value.day} {THAI_MONTHS[value.month - 1]} {value.year + 543}"


def date_range_text(start: date | None, end: date | None) -> str:
    """`9 ต.ค. 2569`, `9 – 11 ต.ค. 2569` inside one month, or two full dates across months/years."""
    if start is None:
        return thai_short_date(end)
    if end is None or end == start:
        return thai_short_date(start)
    if (start.year, start.month) == (end.year, end.month):
        return f"{start.day} – {end.day} {THAI_MONTHS[start.month - 1]} {start.year + 543}"
    return f"{thai_short_date(start)} – {thai_short_date(end)}"


def leave_type_label(raw: str | None) -> str:
    """A clean Thai label from the stored leave-type text: `-01ลาพักร้อน(ตามสิทธิ)-` → `ลาพักร้อน (ตามสิทธิ)`.

    Drops the leading `-NN` code and the trailing `-`, then a long ASCII tail (the English translation some
    mails append). A short ASCII token that is part of the Thai name (`ลา OT`) survives. Anything unusable
    becomes the neutral `ใบลา` — the function never invents a type and never returns an empty string.
    """
    text = _squash(raw or "").strip()
    if not text:
        return FALLBACK_LEAVE_LABEL
    text = text.lstrip("-–—").strip()
    if text[:1].isdigit():                      # `-05…` lost its dash, or `05…`
        text = text.lstrip("0123456789").lstrip("-–—").strip()
    else:
        parts = text.split("-", 1)              # `-05ป่วย…` style code followed by the Thai name
        if len(parts) == 2 and parts[0].strip().isdigit():
            text = parts[1].strip()
    text = text.strip(" -–—:\t")
    if not text:
        return FALLBACK_LEAVE_LABEL
    long_tail = re_tail(text)
    if long_tail:
        text = text[:long_tail].strip(" -–—")
    parts = [part for part in text.split("-") if part.strip()]
    text = parts[0].strip() if parts else ""
    if not text:
        return FALLBACK_LEAVE_LABEL
    text = _squash(text)
    text = " (".join(part.strip() for part in text.split("(")) if "(" in text else text
    if "(" in text and ")" not in text:
        text = text + ")"
    if not any("\u0e00" <= char <= "\u0e7f" for char in text):
        return FALLBACK_LEAVE_LABEL
    return text


def re_tail(text: str) -> int | None:
    """Index where a long ASCII tail (≥5 letters: an English translation) starts, or None."""
    match = re.search(r"[\s\-–—]+([A-Za-z][A-Za-z0-9 ,.()/\-']{4,})$", text)
    return match.start() if match else None


def quantity_label(raw: str | None) -> str | None:
    """The Thai part of the stored quantity, e.g. `1 วัน 1 Day` → `1 วัน`. None when there is nothing usable."""
    text = _squash(raw or "")
    thai = "".join(char for char in text
                   if char.isdigit() or char in ". /" or "\u0e00" <= char <= "\u0e7f")
    kept = _squash(thai.replace("/", " ")).strip()
    numbers = kept.split(SPACE)[0] if kept else ""
    unit = next((token for token in kept.split(SPACE)[1:] if "\u0e00" <= token[0] <= "\u0e7f"), "")
    if not numbers or not numbers[0].isdigit():
        return None
    return _squash(f"{numbers} {unit}") if unit else numbers


def truncate(text: str | None, width: int = 40) -> str:
    """A long applicant name is cut with an ellipsis; empty stays empty (never `None`, never a bracket)."""
    value = _squash(text or "")
    return value if len(value) <= width else value[: width - 1].rstrip() + "…"


def _text(content: str, *, size: str = SIZE_ROW_DETAIL, color: str = COLOR_TEXT, weight: str = "regular",
          wrap: bool = True, margin: str | None = None, max_lines: int | None = None,
          flex: int | None = None) -> dict[str, Any]:
    """One text node. `lineSpacing` is always on: Thai tone marks need air on a wrapped line."""
    node: dict[str, Any] = {"type": "text", "text": content, "size": size, "color": color,
                            "wrap": wrap, "lineSpacing": LINE_SPACING}
    if weight != "regular":
        node["weight"] = weight
    if margin:
        node["margin"] = margin
    if max_lines:
        node["maxLines"] = max_lines          # wrap, then cut with an ellipsis
    if flex is not None:
        node["flex"] = flex
    if not wrap:
        node["maxLines"] = 1
    return node


def _box(contents: list[dict[str, Any]], *, layout: str = "vertical", spacing: str = "none",
         color: str | None = None, padding: str | None = None, margin: str | None = None,
         justify: str | None = None) -> dict[str, Any]:
    node: dict[str, Any] = {"type": "box", "layout": layout, "contents": contents, "spacing": spacing}
    if color:
        node["backgroundColor"] = color
        node["paddingAll"] = padding or PADDING_BODY
        node["cornerRadius"] = "md"
    elif padding:
        node["paddingAll"] = padding
    if margin:
        node["margin"] = margin
    if justify:
        node["justifyContent"] = justify
    return node


def badge(pilot: bool) -> list[dict[str, Any]]:
    """The grey `ทดสอบ` badge the pilot shows instead of the `[ทดสอบ] ` text prefix."""
    if not pilot:
        return []
    return [_box([_text("ทดสอบ", size="xxs", color=COLOR_BADGE_TEXT, weight="bold", wrap=False)],
                 layout="horizontal", spacing="none", color=COLOR_BADGE, padding="4px", margin="md")]


def _dates_and_qty(row: dict[str, Any]) -> dict[str, Any]:
    """Dates on the left, quantity right-aligned on the same line; neither of them ever wraps."""
    contents = [_text(row.get("dates") or "", size=SIZE_ROW_DETAIL, color=COLOR_DETAIL, wrap=False, flex=1)]
    if row.get("qty"):
        contents.append(_text(row["qty"], size=SIZE_ROW_DETAIL, color=COLOR_DETAIL, wrap=False))
    return _box(contents, layout="horizontal", justify="space-between")


def _row_awaiting(row: dict[str, Any]) -> dict[str, Any]:
    """Approver row: line 1 the applicant's name, line 2 the leave type, line 3 dates + quantity."""
    lines: list[dict[str, Any]] = []
    if row.get("name"):
        lines.append(_text(truncate(row["name"], MAX_WRAP_CHARS), size=SIZE_ROW_TITLE, weight="bold",
                           max_lines=2))
    if row.get("type"):
        lines.append(_text(truncate(row["type"], MAX_WRAP_CHARS), size=SIZE_ROW_DETAIL, color=COLOR_DETAIL,
                           max_lines=2))
    lines.append(_dates_and_qty(row))
    return _box(lines, spacing="sm", margin=SPACE_ROW)


def _row_result(row: dict[str, Any]) -> dict[str, Any]:
    """Result row: line 1 the leave type with the status word right-aligned, line 2 dates + quantity."""
    approved = bool(row.get("approved"))
    head = _box([_text(row.get("type") or FALLBACK_LEAVE_LABEL, size=SIZE_ROW_TITLE, weight="bold",
                       max_lines=2, flex=1),
                 _text(STATUS_APPROVED if approved else STATUS_REJECTED, size=SIZE_ROW_DETAIL, weight="bold",
                       color=COLOR_APPROVED if approved else COLOR_REJECTED, wrap=False)],
                layout="horizontal", justify="space-between")
    return _box([head, _dates_and_qty(row)], spacing="sm", margin=SPACE_ROW)


def _row_cancelled(row: dict[str, Any]) -> dict[str, Any]:
    """Cancel row: the leave type in bold, then dates + quantity (the word ยกเลิก lives in the title)."""
    return _box([_text(row.get("type") or FALLBACK_LEAVE_LABEL, size=SIZE_ROW_TITLE, weight="bold",
                       max_lines=2),
                 _dates_and_qty(row)], spacing="sm", margin=SPACE_ROW)


ROW_BUILDERS = {KIND_AWAITING: _row_awaiting, KIND_RESULTS: _row_result, KIND_CANCELLED: _row_cancelled}


def results_header_color(rows: Iterable[dict[str, Any]]) -> str:
    """Green when every result is approved, red when none is, dark slate when they are mixed."""
    approved = [bool(row.get("approved")) for row in rows]
    if approved and all(approved):
        return COLOR_APPROVED
    if approved and not any(approved):
        return COLOR_REJECTED
    return COLOR_MIXED


def header_color(kind: str, rows: Iterable[dict[str, Any]]) -> str:
    if kind == KIND_RESULTS:
        return results_header_color(rows)
    return HEADER_COLORS.get(kind, COLOR_MUTED)


def alt_text(kind: str, count: int) -> str:
    """One line in that bubble's own words — what an old client shows instead of the card."""
    if kind == KIND_AWAITING:
        return AWAITING_TITLE.format(n=count)[:MAX_ALT_TEXT]
    if kind == KIND_RESULTS:
        return f"{RESULTS_TITLE} {count} ใบ"[:MAX_ALT_TEXT]
    if kind == KIND_CANCELLED:
        return f"{CANCELLED_TITLE} {count} ใบ"[:MAX_ALT_TEXT]
    return "มีสลิปเงินเดือนใหม่"


def payslip_alt_text(period: date | None) -> str:
    stamp = thai_short_date(period)
    return f"สลิปเงินเดือนงวด {stamp} ส่งถึงอีเมลของคุณแล้ว" if stamp else "มีสลิปเงินเดือนใหม่"


def _button(kind: str, url: str | None, color: str) -> list[dict[str, Any]]:
    """One full-width footer button; `http`/`https` only — anything else means no button at all."""
    if not url or url.split(":", 1)[0].lower() not in ("http", "https"):
        return []
    return [{"type": "button", "style": "primary", "color": color, "height": "md",
             "margin": PADDING_CARD, "action": {"type": "uri", "label": BUTTON_LABELS[kind][:40],
                                                  "uri": url}}]


def _footer(brand: str, buttons: list[dict[str, Any]]) -> dict[str, Any]:
    contents = [_text(brand, size="xxs", color=COLOR_MUTED, wrap=False)]
    contents.extend(buttons)
    return _box(contents, spacing="none", padding=PADDING_CARD)


def _header(title: str, subtitle: str, color: str) -> dict[str, Any]:
    contents = [_text(title, size=SIZE_HEADER, weight="bold", color=COLOR_WHITE)]
    if subtitle:                                 # never an empty text node: LINE would draw a blank line
        contents.append(_text(subtitle, size=SIZE_HEADER_SUB, color=COLOR_WHITE, margin="md"))
    return _box(contents, spacing="none", color=color, padding=PADDING_CARD)


def leave_bubble(kind: str, rows: Iterable[dict[str, Any]], *, pilot: bool, brand: str,
                 link_url: str | None, overflow: int = 0) -> dict[str, Any]:
    """One bubble of one kind for one recipient: at most 10 rows, then `และอีก N ใบ`.

    `overflow` is how many of this kind's items the caller already dropped (it records them as
    `grouped_overflow`), so the bubble still tells the reader how many were left out.
    """
    ordered = list(rows)
    kept = ordered[:MAX_ITEMS]
    dropped = len(ordered) - len(kept) + max(0, overflow)
    total = len(ordered) + max(0, overflow)      # what this bubble is responsible for, drawn or not
    title = TITLES[kind].format(n=total) if kind == KIND_AWAITING else TITLES[kind]
    subtitle = AWAITING_SUBTITLE if kind == KIND_AWAITING else ""

    body: list[dict[str, Any]] = badge(pilot)
    build = ROW_BUILDERS[kind]
    for index, row in enumerate(kept):
        if index:
            body.append({"type": "separator", "margin": SPACE_ROW, "color": COLOR_LINE})
        body.append(build(row))
    if dropped:
        body.append(_text(OVERFLOW_NOTE.format(n=dropped), size=SIZE_ROW_DETAIL, color=COLOR_DETAIL,
                          margin="md"))
    if not kept:                                # nothing to show: never an empty card
        body.append(_text("ไม่มีรายการ", size=SIZE_ROW_DETAIL, color=COLOR_DETAIL))

    return {
        "type": "bubble",
        "size": "giga",
        "header": _header(title, subtitle, header_color(kind, ordered)),
        "body": _box(body, spacing="none", padding=PADDING_CARD),
        "footer": _footer(brand, _button(kind, link_url, header_color(kind, ordered))),
    }


def payslip_bubble(period: date | None, *, pilot: bool, brand: str, portal_url: str | None,
                   title: str = PAYSLIP_TITLE) -> dict[str, Any]:
    """The payslip card: the period only — never an amount, never a file name."""
    stamp = thai_short_date(period)
    body = badge(pilot)
    body.append(_text("สลิปของคุณส่งถึงอีเมลแล้ว", size=SIZE_ROW_DETAIL, color=COLOR_TEXT,
                      margin="md"))
    body.append(_text(f"งวดวันที่ {stamp}" if stamp else "ไม่ทราบงวด", size=SIZE_ROW_TITLE, weight="bold",
                      color=COLOR_PAYSLIP, margin="sm"))
    body.append(_text("ดูรายละเอียดได้ในระบบ HR ของบริษัท", size=SIZE_ROW_DETAIL, color=COLOR_DETAIL,
                      margin="sm"))
    return {
        "type": "bubble",
        "size": "mega",
        "header": _header(title, stamp or "", COLOR_PAYSLIP),
        "body": _box(body, spacing="none", padding=PADDING_CARD),
        "footer": _footer(brand, _button(KIND_PAYSLIP, portal_url, COLOR_PAYSLIP)),
    }


def flex_message(alt_text: str, contents: dict[str, Any]) -> dict[str, Any]:
    """One LINE message object holding one card."""
    return {"type": "flex", "altText": alt_text[:MAX_ALT_TEXT], "contents": contents}


def json_size(payload: Any) -> int:
    """The byte size of a payload as LINE would receive it (tests assert the 30 KB limit with this)."""
    import json

    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
