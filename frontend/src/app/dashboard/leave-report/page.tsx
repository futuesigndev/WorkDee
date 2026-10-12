"use client"

import React, { useCallback, useEffect, useMemo, useState } from "react"
import { AlertCircle, BarChart2, Download, Loader2, RefreshCw, X } from "lucide-react"
import { apiFetch } from "@/lib/api"
import { isPermissionDenied } from "@/lib/errors"
import { bangkokDay } from "@/lib/datetime"
import AccessDenied from "@/components/AccessDenied"

/**
 * HR leave report — usage by employee and leave type (task 079).
 *
 * Round 1 counts **used** leave only: one case per document, a case is used when it is APPROVED, and days
 * are summed only for the `วัน` unit (an hours case is counted as a case and shown under "units other / not
 * stated"). There is **no allowance comparison yet** — that is a later task. The pivot, the drill-down, the
 * CSV export and the LINE-notice counts all come from `GET /admin/leave/report/*`, guarded like every other
 * admin page (a read is not audited; the export writes exactly one audit row).
 *
 * Conventions follow the attendance report page: Bangkok days, `apiFetch` (403 → AccessDenied, 401 →
 * redirect), the project's own Thai copy for loading/empty/error, and the LINE card colours for state badges.
 */

const NO_PERMISSION_TH = "คุณไม่มีสิทธิ์ดูรายงานการลา กรุณาติดต่อผู้ดูแลระบบ"
const LOAD_ERROR_TH = "โหลดรายงานไม่สำเร็จ กรุณาลองใหม่อีกครั้ง"
const NETWORK_ERROR_TH = "เชื่อมต่อเซิร์ฟเวอร์ไม่ได้ กรุณาลองใหม่อีกครั้ง"
const EMPTY_TH = "ไม่พบใบลาในช่วงที่เลือก"
const EXPORT_ERROR_TH = "ส่งออกไฟล์ไม่สำเร็จ กรุณาลองใหม่อีกครั้ง"
const EXPORTING_TH = "กำลังสร้างไฟล์..."
const NO_CASES_TH = "ไม่พบเอกสารของพนักงานคนนี้ในช่วงที่เลือก"
const NOTE_TH = "สิทธิ์ลาต่อปีจะเพิ่มในรอบถัดไป — ตอนนี้แสดงเฉพาะที่ใช้ไป"
const COLUMNS_NOTE_TH =
  "คอลัมน์ “ชม.” คือใบลาที่อนุมัติแล้วซึ่งระบุเป็นชั่วโมงและไม่มีจำนวนวัน ส่วน “ไม่ระบุจำนวน” คือใบที่ไม่มีตัวเลขทั้งชั่วโมงและวัน — ระบบไม่แปลงชั่วโมงเป็นวัน"
const SEARCH_HINT_TH = "ค้นหารหัสพนักงาน (ตรงทั้งค่า) หรือชื่อ (บางส่วน)"

type LeaveState = "AWAITING" | "APPROVED" | "NOT_APPROVED" | "CANCELLED"

/** The LINE cards' own colours (measured ≥ 4.5:1 with white text in task 074/076). */
const STATE: Record<LeaveState, { label: string; cls: string }> = {
  AWAITING: { label: "รออนุมัติ", cls: "bg-[#b45309] text-white" },
  APPROVED: { label: "อนุมัติ", cls: "bg-[#15803d] text-white" },
  NOT_APPROVED: { label: "ไม่อนุมัติ", cls: "bg-[#dc2626] text-white" },
  CANCELLED: { label: "ยกเลิก", cls: "bg-[#64748b] text-white" },
}

interface TypeOption { code: string | null; label: string }
interface ByType { code: string | null; cases: number; days: string | null; hours: string | null }
interface EmployeeRow {
  employee_id: string | null
  employee_name: string | null
  by_type: ByType[]
  unspecified_cases: number
  cases: number
  days: string | null
  hours: string | null
}
interface Summary {
  filters: { date_from: string; date_to: string; type: string | null; q: string | null }
  types: TypeOption[]
  employees: EmployeeRow[]
  totals: { cases: number; days: string | null; hours: string | null; unspecified_cases: number; by_type: ByType[] }
  state_counts: Record<LeaveState, number>
  next: { employee_id: string } | null
  page_size: number
}
interface CaseRow {
  document_no: string | null
  state: LeaveState
  state_label: string
  type_code: string | null
  type_label: string
  employee_id: string | null
  employee_name: string | null
  date_from: string | null
  date_to: string | null
  quantity: string | null
  mail_date: string | null
  link_url: string | null
}
interface Notices {
  by_event: Record<string, Record<string, number>>
  recipients: number
  not_reached: number
}

export default function LeaveReportPage() {
  // The default window is the current calendar year in Asia/Bangkok, the same zone the backend uses.
  const [dateFrom, setDateFrom] = useState(`${bangkokDay(0).slice(0, 4)}-01-01`)
  const [dateTo, setDateTo] = useState(`${bangkokDay(0).slice(0, 4)}-12-31`)
  const [type, setType] = useState("")
  const [q, setQ] = useState("")
  const [summary, setSummary] = useState<Summary | null>(null)
  const [notices, setNotices] = useState<Notices | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState("")
  const [accessDenied, setAccessDenied] = useState(false)

  const [drill, setDrill] = useState<{ employee: EmployeeRow; cases: CaseRow[]; done: boolean } | null>(null)
  const [drillLoading, setDrillLoading] = useState(false)
  const [exporting, setExporting] = useState(false)
  const [exportError, setExportError] = useState("")

  const query = useMemo(() => {
    const params = new URLSearchParams({ date_from: dateFrom, date_to: dateTo })
    if (type) params.set("type", type)
    if (q.trim()) params.set("q", q.trim())
    return params
  }, [dateFrom, dateTo, type, q])

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const res = await apiFetch(`/api/v1/admin/leave/report/summary?${query.toString()}`)
      if (!res.ok) {
        const body = await res.json().catch(() => null)
        // The backend's own Thai sentence (a window longer than 3 years) is more useful than a generic one.
        setError(typeof body?.detail === "string" ? body.detail : LOAD_ERROR_TH)
        setSummary(null)
        setLoading(false)
        return
      }
      setSummary(await res.json())
      setError("")
      const nres = await apiFetch(`/api/v1/admin/leave/report/notices?${new URLSearchParams({
        date_from: dateFrom, date_to: dateTo,
      }).toString()}`)
      setNotices(nres.ok ? await nres.json() : null)
    } catch (err) {
      if (isPermissionDenied(err as Error)) {
        setAccessDenied(true)
        return
      }
      setError(NETWORK_ERROR_TH)
      setSummary(null)
    } finally {
      setLoading(false)
    }
  }, [query, dateFrom, dateTo])

  useEffect(() => {
    const handle = setTimeout(() => {
      void load()
    }, 0)
    return () => clearTimeout(handle)
  }, [load])

  const openDrill = useCallback(async (employee: EmployeeRow) => {
    setDrill({ employee, cases: [], done: false })
    setDrillLoading(true)
    try {
      const params = new URLSearchParams(query)
      if (employee.employee_id) params.set("employee_id", employee.employee_id)
      const res = await apiFetch(`/api/v1/admin/leave/report/cases?${params.toString()}`)
      const body = res.ok ? await res.json() : { cases: [] }
      setDrill({ employee, cases: body.cases ?? [], done: true })
    } catch {
      setDrill({ employee, cases: [], done: true })
    } finally {
      setDrillLoading(false)
    }
  }, [query])

  const exportCsv = useCallback(async () => {
    if (exporting) return
    setExporting(true)
    setExportError("")
    try {
      const res = await apiFetch(`/api/v1/admin/leave/report/export?${query.toString()}`)
      if (!res.ok) {
        const body = await res.json().catch(() => null)
        setExportError(typeof body?.detail === "string" ? body.detail : EXPORT_ERROR_TH)
        return
      }
      const blob = await res.blob()
      const href = URL.createObjectURL(blob)
      const link = document.createElement("a")
      link.href = href
      link.download = `leave-report_${dateFrom}_${dateTo}.csv`
      document.body.appendChild(link)
      link.click()
      link.remove()
      URL.revokeObjectURL(href)
    } catch (err) {
      if (isPermissionDenied(err as Error)) {
        setAccessDenied(true)
        return
      }
      setExportError(EXPORT_ERROR_TH)
    } finally {
      setExporting(false)
    }
  }, [exporting, query, dateFrom, dateTo])

  if (accessDenied) return <AccessDenied message={NO_PERMISSION_TH} />

  const columns: TypeOption[] = (() => {
    const seen = new Map<string | null, string>()
    for (const option of summary?.types ?? []) seen.set(option.code, option.label)
    for (const employee of summary?.employees ?? []) {
      for (const bucket of employee.by_type) seen.set(bucket.code, seen.get(bucket.code) ?? (bucket.code ?? "ไม่ระบุประเภท"))
    }
    return Array.from(seen, ([code, label]) => ({ code, label })).sort(
      (a, b) => (a.code === null ? 1 : 0) - (b.code === null ? 1 : 0) || (a.code ?? "").localeCompare(b.code ?? ""))
  })()

  const statClass = "bg-base-100 rounded-2xl border border-base-300 p-5 flex flex-col gap-1"
  const headClass = "px-4 py-3 text-[11px] font-black text-base-content/50 whitespace-nowrap"
  const cellClass = "px-4 py-3 text-sm font-bold tabular-nums whitespace-nowrap"

  return (
    <div className="space-y-6">
      <div className="flex flex-col sm:flex-row sm:items-end justify-between gap-4">
        <div>
          <h1 className="text-2xl font-black tracking-tight text-base-content flex items-center gap-2">
            <BarChart2 className="text-primary" /> รายงานการลา
          </h1>
          <p className="text-base-content/50 text-sm font-bold">การใช้งานรายพนักงานและประเภทการลา (ตามวันที่ลา)</p>
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => void exportCsv()}
            disabled={exporting}
            className="flex items-center justify-center gap-2 px-4 py-2 bg-primary text-primary-content rounded-xl font-black text-xs transition-all active:scale-95 cursor-pointer disabled:opacity-60"
          >
            {exporting ? <Loader2 size={14} className="animate-spin" /> : <Download size={14} />}
            {exporting ? EXPORTING_TH : "ส่งออก CSV"}
          </button>
          <button
            type="button"
            onClick={() => void load()}
            className="flex items-center justify-center gap-2 px-4 py-2 bg-base-100 border border-base-300 rounded-xl font-black text-xs text-base-content/60 hover:text-primary transition-all active:scale-95 cursor-pointer"
          >
            <RefreshCw size={14} /> รีเฟรช
          </button>
        </div>
      </div>

      <div className="bg-base-100 rounded-2xl border border-base-300 shadow-sm p-4 space-y-3">
        <div className="grid grid-cols-1 md:grid-cols-4 gap-4">
          <label className="block">
            <span className="text-[10px] font-black text-base-content/40 block mb-1.5">วันที่ลาเริ่มต้น</span>
            <input type="date" value={dateFrom} onChange={(e) => setDateFrom(e.target.value)}
                   className="input input-bordered input-sm w-full text-xs" />
          </label>
          <label className="block">
            <span className="text-[10px] font-black text-base-content/40 block mb-1.5">วันที่ลาสิ้นสุด</span>
            <input type="date" value={dateTo} onChange={(e) => setDateTo(e.target.value)}
                   className="input input-bordered input-sm w-full text-xs" />
          </label>
          <label className="block">
            <span className="text-[10px] font-black text-base-content/40 block mb-1.5">ประเภทการลา</span>
            <select value={type} onChange={(e) => setType(e.target.value)}
                    className="select select-bordered select-sm w-full text-xs">
              <option value="">ทุกประเภท</option>
              {(summary?.types ?? []).map((option) => (
                <option key={option.code ?? "none"} value={option.code ?? ""}>{option.label}</option>
              ))}
            </select>
          </label>
          <label className="block">
            <span className="text-[10px] font-black text-base-content/40 block mb-1.5">{SEARCH_HINT_TH}</span>
            <input type="search" value={q} onChange={(e) => setQ(e.target.value)}
                   placeholder="รหัส หรือชื่อ" className="input input-bordered input-sm w-full text-xs" />
          </label>
        </div>
        <p className="text-[11px] font-bold text-base-content/50">{NOTE_TH}</p>
        <p className="text-[11px] font-bold text-base-content/50">{COLUMNS_NOTE_TH}</p>
      </div>

      {error && (
        <div className="bg-error/5 border border-error/20 rounded-2xl p-4 flex items-start gap-2">
          <AlertCircle size={16} className="text-error mt-0.5 shrink-0" />
          <p className="text-sm font-bold text-error">{error}</p>
        </div>
      )}
      {exportError && (
        <div className="bg-error/5 border border-error/20 rounded-2xl p-4 flex items-start gap-2">
          <AlertCircle size={16} className="text-error mt-0.5 shrink-0" />
          <p className="text-sm font-bold text-error">{exportError}</p>
        </div>
      )}

      {loading && !summary && (
        <div className={statClass}>
          <p className="text-xs font-bold text-base-content/40 flex items-center gap-1.5">
            <Loader2 size={14} className="animate-spin" /> กำลังโหลด...
          </p>
        </div>
      )}

      {summary && (
        <>
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-4">
            <div className={statClass}>
              <span className="text-[10px] font-black text-base-content/40">ใบลาที่ใช้ไป (อนุมัติ)</span>
              <span className="text-2xl font-black tabular-nums text-base-content">{summary.totals.cases}</span>
              <span className="text-[11px] font-bold text-base-content/50">ใบ (นับตามเอกสาร)</span>
            </div>
            <div className={statClass}>
              <span className="text-[10px] font-black text-base-content/40">รวมจำนวนวัน</span>
              <span className="text-2xl font-black tabular-nums text-base-content">{summary.totals.days ?? "0"}</span>
              <span className="text-[11px] font-bold text-base-content/50">วัน</span>
            </div>
            <div className={statClass}>
              <span className="text-[10px] font-black text-base-content/40">รออนุมัติ / ไม่อนุมัติ</span>
              <span className="text-2xl font-black tabular-nums text-base-content">
                {summary.state_counts.AWAITING} / {summary.state_counts.NOT_APPROVED}
              </span>
              <span className="text-[11px] font-bold text-base-content/50">ยกเลิก {summary.state_counts.CANCELLED} ใบ</span>
            </div>
            <div className={statClass}>
              <span className="text-[10px] font-black text-base-content/40">ชม. (ไม่มีจำนวนวัน)</span>
              <span className="text-2xl font-black tabular-nums text-base-content">{summary.totals.hours ?? "0"}</span>
              <span className="text-[11px] font-bold text-base-content/50">
                ไม่ระบุจำนวน {summary.totals.unspecified_cases} ใบ
              </span>
            </div>
          </div>

          <div className="bg-base-100 rounded-2xl border border-base-300 shadow-sm overflow-hidden">
            <div className="overflow-x-auto">
              <table className="w-full text-left min-w-[640px]">
                <thead className="bg-base-200/60 border-b border-base-300">
                  <tr>
                    <th className={headClass}>พนักงาน</th>
                    {columns.map((option) => (
                      <th key={option.code ?? "none"} className={`${headClass} text-right`}>{option.label}</th>
                    ))}
                    <th className={`${headClass} text-right`}>ชม. (ไม่มีจำนวนวัน)</th>
                    <th className={`${headClass} text-right`}>ไม่ระบุจำนวน</th>
                    <th className={`${headClass} text-right`}>รวมวัน</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-base-300">
                  {summary.employees.length === 0 && (
                    <tr>
                      <td colSpan={columns.length + 4} className="px-4 py-12 text-center text-sm font-bold text-base-content/50">
                        {EMPTY_TH}
                      </td>
                    </tr>
                  )}
                  {summary.employees.map((employee) => (
                    <tr key={employee.employee_id ?? "none"} className="hover:bg-base-200/40 transition-colors cursor-pointer"
                        onClick={() => void openDrill(employee)}>
                      <td className={cellClass}>
                        <span className="block text-base-content">{employee.employee_name || "ไม่ระบุชื่อ"}</span>
                        <span className="block text-[11px] font-bold text-base-content/50">{employee.employee_id}</span>
                      </td>
                      {columns.map((option) => {
                        const bucket = employee.by_type.find((b) => b.code === option.code)
                        return (
                          <td key={option.code ?? "none"} className={`${cellClass} text-right`}>
                            {bucket ? (
                              <>
                                <span className="block">{bucket.days ?? "-"}</span>
                                <span className="block text-[11px] font-bold text-base-content/50">{bucket.cases} ใบ</span>
                              </>
                            ) : (<span className="text-base-content/30">-</span>)}
                          </td>
                        )
                      })}
                      <td className={`${cellClass} text-right`}>{employee.hours ?? "-"}</td>
                      <td className={`${cellClass} text-right text-base-content/60`}>{employee.unspecified_cases}</td>
                      <td className={`${cellClass} text-right`}>{employee.days ?? "0"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>

          {notices && (
            <div className="bg-base-100 rounded-2xl border border-base-300 shadow-sm p-5 space-y-3">
              <h2 className="text-sm font-black text-base-content">การแจ้งเตือน LINE</h2>
              <div className="flex flex-wrap gap-4">
                {Object.entries(notices.by_event).map(([event, outcomes]) => (
                  <div key={event} className="text-xs font-bold text-base-content/70">
                    <span className="block text-base-content">{event}</span>
                    {Object.entries(outcomes).map(([outcome, count]) => (
                      <span key={outcome} className="block">{outcome}: {count}</span>
                    ))}
                  </div>
                ))}
              </div>
              <p className="text-[11px] font-bold text-base-content/50">
                ผู้รับทั้งหมด {notices.recipients} คน · ยังไม่ถึง {notices.not_reached} คน
              </p>
            </div>
          )}

          {drill && (
            <div className="bg-base-100 rounded-2xl border border-base-300 shadow-sm p-5 space-y-3">
              <div className="flex items-start justify-between gap-4">
                <div>
                  <h2 className="text-sm font-black text-base-content">
                    เอกสารของ {drill.employee.employee_name || drill.employee.employee_id}
                  </h2>
                  <p className="text-[11px] font-bold text-base-content/50">{drill.employee.employee_id}</p>
                </div>
                <button type="button" onClick={() => setDrill(null)}
                        className="p-1.5 rounded-lg hover:bg-base-200 text-base-content/50 cursor-pointer">
                  <X size={16} />
                </button>
              </div>
              {drillLoading && (
                <p className="text-xs font-bold text-base-content/40 flex items-center gap-1.5">
                  <Loader2 size={14} className="animate-spin" /> กำลังโหลด...
                </p>
              )}
              {!drillLoading && drill.cases.length === 0 && (
                <p className="text-sm font-bold text-base-content/50">{NO_CASES_TH}</p>
              )}
              <div className="divide-y divide-base-300">
                {drill.cases.map((row) => (
                  <div key={`${row.document_no ?? row.mail_date}-${row.state}`} className="py-3 flex items-start justify-between gap-4">
                    <div className="min-w-0">
                      <div className="flex items-center gap-2 flex-wrap">
                        <span className={`px-2 py-0.5 rounded-lg text-[11px] font-black ${STATE[row.state].cls}`}>
                          {STATE[row.state].label}
                        </span>
                        <span className="text-sm font-bold text-base-content">{row.type_label}</span>
                        <span className="text-xs font-bold text-base-content/50">{row.quantity || "-"}</span>
                      </div>
                      <p className="text-[11px] font-bold text-base-content/50 mt-1">
                        {row.date_from}
                        {row.date_to && row.date_to !== row.date_from ? ` – ${row.date_to}` : ""}
                        {row.document_no ? ` · ${row.document_no}` : ""}
                      </p>
                    </div>
                    {row.link_url && (
                      <a href={row.link_url} target="_blank" rel="noreferrer"
                         className="shrink-0 px-3 py-1.5 bg-base-100 border border-base-300 rounded-lg text-[11px] font-black text-primary hover:border-primary transition-all">
                        เปิด e-Leave
                      </a>
                    )}
                  </div>
                ))}
              </div>
            </div>
          )}
        </>
      )}
    </div>
  )
}
