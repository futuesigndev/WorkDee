"use client"

import { useCallback, useEffect, useState } from "react"
import Script from "next/script"

/**
 * "ใบลาที่ต้องพิจารณา" — the leaves a supervisor has to decide (task 076).
 *
 * Reached from the service hub card (`/liff/approvals`) and meant to be opened from a rich-menu slot later.
 * The round-1 design (CONTEXT.md, 2026-10-12) is the whole reason this page has no approve/reject button:
 * **the decision is made in e-Leave**, so the page shows the documents, their state, and one button that
 * opens e-Leave for that person. Nothing here writes anything, and the API behind it takes no employee id —
 * the identity is a verified LINE ID token, so a supervisor can never ask for somebody else's list.
 *
 * Three rules shaped the copy, the same ones the other LIFF pages follow:
 *
 * * **Thai, plain and calm.** A supervisor reads this while deciding somebody's leave: state words come from
 *   the same four the LINE cards use (รออนุมัติ / อนุมัติ / ไม่อนุมัติ / ยกเลิก), never a code.
 * * **Says nothing it cannot know.** Most employees are not approvers of anything, so the empty state is the
 *   normal case, not an error, and it says so.
 * * **One idea per element.** A card is name, type, dates, quantity and state — the same shape the LINE card
 *   gives, so the two never disagree about what a document says.
 */

type LiffSdk = {
  init: (config: { liffId: string }) => Promise<void>
  isLoggedIn: () => boolean
  login: () => void
  getIDToken: () => string | null
  openWindow?: (options: { url: string; external?: boolean }) => void
}

const readLiff = (): LiffSdk | undefined => (window as unknown as { liff?: LiffSdk }).liff

/** A fetch failure that already carries the Thai sentence the page should show. */
class ApprovalsError extends Error {}

/**
 * One read of `/leave/me/approvals`. Split out of the component so the first load can ask for the counts and
 * for the chip it decides to show without any component state being read back mid-flight.
 */
async function fetchApprovals(token: string, state: Chip, from: Cursor | null): Promise<ApprovalsPayload> {
  const params = new URLSearchParams()
  if (state !== "ALL") params.set("state", state)
  if (from) {
    // `URLSearchParams` percent-encodes the `+` in the ISO instant; a hand-built string would turn it into a
    // space and the server would (rightly) refuse a cursor with no timezone.
    params.set("before", from.before)
    params.set("before_id", from.before_id)
  }
  const query = params.toString()

  let res: Response
  try {
    res = await fetch(`/api/v1/leave/me/approvals${query ? `?${query}` : ""}`, {
      headers: { Authorization: `Bearer ${token}` },
    })
  } catch {
    throw new ApprovalsError(MSG_CANNOT_CONNECT)
  }
  if (res.status === 401) throw new ApprovalsError(MSG_SESSION_EXPIRED)
  if (res.status === 503) throw new ApprovalsError(MSG_CANNOT_VERIFY)
  if (!res.ok) {
    // 403/404 (not bound, pending, revoked) and 422 carry a Thai sentence from the server — show it as is.
    const body = await res.json().catch(() => null)
    throw new ApprovalsError(body?.detail || MSG_GENERIC_ERROR)
  }
  return (await res.json()) as ApprovalsPayload
}

type ApprovalState = "AWAITING" | "APPROVED" | "NOT_APPROVED" | "CANCELLED"

type ApprovalCase = {
  case_key: string
  state: ApprovalState
  employee_name: string | null
  leave_type: string
  date_from: string | null
  date_to: string | null
  quantity: string | null
  link_url: string | null
  mail_date: string | null
}

type ApprovalsPayload = {
  items: ApprovalCase[]
  counts: Record<ApprovalState, number>
  states: ApprovalState[]
  next: { before: string; before_id: string } | null
  page_size: number
  window_days: number
  state: ApprovalState | null
}

type Stage = "loading" | "ready" | "error"
type Chip = "ALL" | ApprovalState
type Cursor = { before: string; before_id: string }

// The same Thai wording the check-in and history pages use for the identity failures (task 018/021).
const MSG_SESSION_EXPIRED = "เซสชัน LINE หมดอายุ กรุณาปิดแล้วเปิดหน้านี้ใหม่จาก LINE"
const MSG_CANNOT_VERIFY = "ตรวจสอบตัวตนไม่ได้ในขณะนี้ กรุณาลองใหม่อีกครั้ง"
const MSG_NO_ID_TOKEN =
  "ไม่พบข้อมูลยืนยันตัวตนจาก LINE กรุณาเปิดหน้านี้จากแอป LINE อีกครั้ง หากยังพบปัญหา กรุณาติดต่อผู้ดูแลระบบ"
const MSG_GENERIC_ERROR = "เกิดข้อผิดพลาด กรุณาติดต่อผู้ดูแลระบบ"
const MSG_CANNOT_CONNECT = "เชื่อมต่อเซิร์ฟเวอร์ไม่ได้ กรุณาลองใหม่อีกครั้ง"
const MSG_NO_LIFF = "ไม่สามารถเชื่อมต่อกับ LINE ได้ กรุณาเปิดหน้านี้ในแอป LINE อีกครั้ง"
const MSG_NO_LIFF_ID = "LIFF ID ยังไม่ได้ตั้งค่าในระบบ กรุณาติดต่อผู้ดูแลระบบ"
const MSG_EMPTY = "ยังไม่มีใบลาให้คุณพิจารณา"
const MSG_EMPTY_CHIP = "ไม่มีรายการในสถานะนี้"
const MSG_HINT = "ตัดสินใจอนุมัติ/ไม่อนุมัติได้ในระบบ e-Leave"
const MSG_OPEN_LEAVE = "เปิด e-Leave"
const MSG_MORE = "โหลดเพิ่ม"
const MSG_UNKNOWN_APPLICANT = "ไม่ระบุชื่อผู้ขอ"

// The four states, the words and colours the LINE cards use (measured at >= 4.5:1 with white text).
const STATE_TH: Record<ApprovalState, string> = {
  AWAITING: "รออนุมัติ",
  APPROVED: "อนุมัติ",
  NOT_APPROVED: "ไม่อนุมัติ",
  CANCELLED: "ยกเลิก",
}
const STATE_CLASS: Record<ApprovalState, string> = {
  AWAITING: "bg-[#b45309] text-white",
  APPROVED: "bg-[#15803d] text-white",
  NOT_APPROVED: "bg-[#dc2626] text-white",
  CANCELLED: "bg-[#64748b] text-white",
}
const CHIPS: { key: Chip; label: string }[] = [
  { key: "ALL", label: "ทั้งหมด" },
  { key: "AWAITING", label: STATE_TH.AWAITING },
  // A chip is a filter, so it reads as "already approved"; the badge keeps the LINE card's short word.
  { key: "APPROVED", label: "อนุมัติแล้ว" },
  { key: "NOT_APPROVED", label: STATE_TH.NOT_APPROVED },
  { key: "CANCELLED", label: STATE_TH.CANCELLED },
]

/** `9 ต.ค. 2569`, the Buddhist-era short month the LINE cards use (`Asia/Bangkok`, never the device's). */
function formatThaiShortDate(value: string | null): string {
  if (!value) return ""
  const date = new Date(`${value}T00:00:00+07:00`)
  if (Number.isNaN(date.getTime())) return ""
  return date.toLocaleDateString("th-TH", {
    timeZone: "Asia/Bangkok",
    day: "numeric",
    month: "short",
    year: "numeric",
  })
}

/** `9 – 11 ต.ค. 2569`, or one date when the second is missing or earlier than the first. */
function formatRange(from: string | null, to: string | null): string {
  const start = formatThaiShortDate(from)
  if (!start) return "-"
  if (!to || to <= (from ?? "")) return start
  const end = formatThaiShortDate(to)
  return end ? `${start} – ${end}` : start
}

export default function LiffApprovalsPage() {
  const [stage, setStage] = useState<Stage>("loading")
  const [errorMsg, setErrorMsg] = useState("")
  const [liffReady, setLiffReady] = useState(false)
  const [idToken, setIdToken] = useState<string | null>(null)
  const [chip, setChip] = useState<Chip>("ALL")
  const [cases, setCases] = useState<ApprovalCase[]>([])
  const [counts, setCounts] = useState<Record<ApprovalState, number> | null>(null)
  const [cursor, setCursor] = useState<{ before: string; before_id: string } | null>(null)
  const [busy, setBusy] = useState(false)
  const [windowDays, setWindowDays] = useState<number | null>(null)
  const [bootKey, setBootKey] = useState(0)

  /** Show one answer: replace the list or append the next page to it. */
  const apply = useCallback((payload: ApprovalsPayload, append: boolean) => {
    setCases((current) => (append ? [...current, ...payload.items] : payload.items))
    setCounts(payload.counts)
    setCursor(payload.next)
    setWindowDays(payload.window_days)
    setStage("ready")
  }, [])

  /** One page of cases for a chip: no cursor starts from the newest. */
  const loadPage = useCallback(async (token: string, wanted: Chip, from: Cursor | null,
                                     append: boolean) => {
    setBusy(true)
    try {
      apply(await fetchApprovals(token, wanted, from), append)
    } catch (error) {
      setErrorMsg(error instanceof ApprovalsError ? error.message : MSG_GENERIC_ERROR)
      setStage("error")
    } finally {
      setBusy(false)
    }
  }, [apply])

  const initLiff = useCallback(
    async (liffId: string) => {
      const sdk = readLiff()
      if (!sdk) {
        setErrorMsg(MSG_NO_LIFF)
        setStage("error")
        return
      }
      try {
        await sdk.init({ liffId })
        if (!sdk.isLoggedIn()) {
          sdk.login()
          return
        }
        let token: string | null = null
        try {
          token = sdk.getIDToken()
        } catch {
          token = null
        }
        if (typeof token !== "string" || !token) {
          setErrorMsg(MSG_NO_ID_TOKEN)
          setStage("error")
          return
        }
        setIdToken(token)
        // First read unfiltered, so the counts decide the default chip: รออนุมัติ whenever something waits,
        // ทั้งหมด otherwise. The list shown always belongs to the chip that ends up highlighted.
        setBusy(true)
        try {
          const first = await fetchApprovals(token, "ALL", null)
          const target: Chip = first.counts.AWAITING > 0 ? "AWAITING" : "ALL"
          const payload = target === "ALL" ? first : await fetchApprovals(token, target, null)
          setChip(target)
          apply(payload, false)
        } catch (error) {
          setErrorMsg(error instanceof ApprovalsError ? error.message : MSG_GENERIC_ERROR)
          setStage("error")
        } finally {
          setBusy(false)
        }
      } catch {
        setErrorMsg(MSG_NO_LIFF)
        setStage("error")
      }
    },
    [apply],
  )

  useEffect(() => {
    if (!liffReady) return
    const boot = async () => {
      try {
        const res = await fetch("/api/v1/settings")
        if (!res.ok) throw new Error("settings")
        const settings = await res.json()
        const liffId: string | undefined = settings.line_liff_id
        if (liffId && liffId !== "YOUR_LIFF_ID") await initLiff(liffId)
        else {
          setErrorMsg(MSG_NO_LIFF_ID)
          setStage("error")
        }
      } catch {
        setErrorMsg("ไม่สามารถดึงข้อมูลการตั้งค่าเริ่มต้นได้ กรุณาติดต่อผู้ดูแลระบบ")
        setStage("error")
      }
    }
    boot()
  }, [liffReady, bootKey, initLiff])

  const chooseChip = (next: Chip) => {
    if (next === chip) return
    setChip(next)
    setStage("loading")
    setCases([])
    setCursor(null)
    if (idToken) void loadPage(idToken, next, null, false)
  }

  const loadMore = () => {
    if (!idToken || !cursor || busy) return     // the guard is what stops a double tap
    void loadPage(idToken, chip, cursor, true)
  }

  const retry = () => {
    setStage("loading")
    setErrorMsg("")
    if (idToken) void loadPage(idToken, chip, null, false)
    else setBootKey((value) => value + 1)       // re-run the whole boot, LIFF init included
  }

  /** Open the e-Leave link the mail carried, outside the LIFF app. No link → no button (never a dead one). */
  const openLeave = (url: string) => {
    const sdk = readLiff()
    if (sdk?.openWindow) {
      sdk.openWindow({ url, external: true })
      return
    }
    window.open(url, "_blank", "noopener,noreferrer")
  }

  const total = counts ? Object.values(counts).reduce((all, value) => all + value, 0) : 0

  return (
    <>
      <Script
        src="https://static.line-scdn.net/liff/edge/2/sdk.js"
        onReady={() => setLiffReady(true)}
        strategy="afterInteractive"
      />

      <div className="min-h-screen bg-gradient-to-br from-[#06C755]/5 via-base-100 to-base-200 flex items-start justify-center p-4">
        <div className="w-full max-w-sm space-y-4 py-4 min-w-0">
          <div className="bg-[#06C755] rounded-3xl px-6 py-6 text-white shadow-xl">
            <p className="text-xs text-white/80">สำหรับผู้อนุมัติ</p>
            <p className="font-black text-lg mt-0.5">ใบลาที่ต้องพิจารณา</p>
            <p className="text-white/80 text-xs mt-1">
              {windowDays ? `ย้อนหลัง ${windowDays} วัน` : "ใบลาของคุณในระบบ e-Leave"}
            </p>
          </div>

          {/* === LOADING === */}
          {stage === "loading" && (
            <div className="bg-base-100 rounded-3xl shadow-xl p-10 text-center border border-base-300">
              <div className="w-12 h-12 rounded-full bg-[#06C755]/10 flex items-center justify-center mx-auto mb-4 animate-spin">
                <div className="w-6 h-6 rounded-full border-4 border-[#06C755] border-t-transparent"></div>
              </div>
              <p className="font-bold text-base-content/70">กำลังโหลด...</p>
            </div>
          )}

          {/* === ERROR === */}
          {stage === "error" && (
            <div className="bg-base-100 rounded-3xl border border-base-300 shadow-lg p-6 text-center space-y-4">
              <p className="text-sm text-base-content/80">{errorMsg}</p>
              <button
                type="button"
                onClick={retry}
                className="w-full rounded-2xl bg-[#06C755] text-white font-bold py-3"
              >
                ลองใหม่อีกครั้ง
              </button>
            </div>
          )}

          {/* === READY === */}
          {stage === "ready" && (
            <>
              {/* The chip row scrolls sideways on its own; the page itself never scrolls sideways. */}
              <div className="overflow-x-auto -mx-1 px-1" data-chip-row="true">
                <div className="flex flex-nowrap gap-2 w-max">
                  {CHIPS.map((entry) => {
                    const value = entry.key === "ALL" ? total
                      : (counts ? counts[entry.key] : 0)
                    const active = chip === entry.key
                    return (
                      <button
                        key={entry.key}
                        type="button"
                        onClick={() => chooseChip(entry.key)}
                        data-chip={entry.key}
                        aria-pressed={active}
                        className={`shrink-0 rounded-full px-3 py-1.5 text-xs font-bold border transition-all ${
                          active
                            ? "bg-[#06C755] text-white border-[#06C755]"
                            : "bg-base-100 text-base-content/70 border-base-300"
                        }`}
                      >
                        {entry.label} {value}
                      </button>
                    )
                  })}
                </div>
              </div>

              <p className="text-xs text-base-content/60 text-center" data-hint="true">{MSG_HINT}</p>

              {cases.length === 0 && (
                <div className="bg-base-100 rounded-3xl border border-base-300 p-6 text-center space-y-1">
                  <p className="text-sm text-base-content/80">{MSG_EMPTY}</p>
                  {chip !== "ALL" && <p className="text-xs text-base-content/60">{MSG_EMPTY_CHIP}</p>}
                </div>
              )}

              {cases.map((entry) => (
                <div
                  key={entry.case_key}
                  data-case="true"
                  data-state={entry.state}
                  className="bg-base-100 rounded-3xl border border-base-300 shadow-lg p-4 space-y-2 min-w-0"
                >
                  <div className="flex items-start justify-between gap-3">
                    <p className="font-bold text-sm text-base-content break-words min-w-0">
                      {entry.employee_name || MSG_UNKNOWN_APPLICANT}
                    </p>
                    <span
                      className={`shrink-0 rounded-full px-2.5 py-0.5 text-xs font-bold ${STATE_CLASS[entry.state] ?? "bg-base-300 text-base-content"}`}
                      data-badge={entry.state}
                    >
                      {STATE_TH[entry.state] ?? entry.state}
                    </span>
                  </div>
                  <p className="text-sm text-base-content/70 break-words">{entry.leave_type}</p>
                  <div className="flex items-center justify-between gap-2">
                    <p className="text-sm text-base-content/70">{formatRange(entry.date_from, entry.date_to)}</p>
                    {entry.quantity && (
                      <p className="text-sm text-base-content/70 shrink-0">{entry.quantity}</p>
                    )}
                  </div>
                  {entry.link_url && (
                    <button
                      type="button"
                      onClick={() => openLeave(entry.link_url as string)}
                      data-open-leave="true"
                      className="w-full rounded-2xl bg-[#06C755] text-white font-bold py-2.5 text-sm"
                    >
                      {MSG_OPEN_LEAVE}
                    </button>
                  )}
                </div>
              ))}

              {cursor && (
                <button
                  type="button"
                  onClick={loadMore}
                  disabled={busy}
                  data-load-more="true"
                  className="w-full rounded-2xl bg-base-200 text-base-content font-bold py-3 disabled:opacity-50"
                >
                  {busy ? "กำลังโหลด..." : MSG_MORE}
                </button>
              )}

              <p className="text-[11px] text-base-content/50 text-center">
                แสดงเฉพาะใบลาที่คุณเป็นผู้อนุมัติ
              </p>
            </>
          )}
        </div>
      </div>
    </>
  )
}
