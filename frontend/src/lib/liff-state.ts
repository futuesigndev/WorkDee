/**
 * Where a LINE `liff.state` should send the visitor.
 *
 * Moved out of `app/liff/page.tsx` (task 064): Next's generated page-type check rejects a page file that
 * exports anything besides the page itself, so `next build --webpack` failed on the `stateTarget` export
 * while the documented Turbopack build tolerated it. The code is unchanged — only its home is.
 */

/**
 * The URL that `liff.state` asks for, or `null` when there is nothing to forward to.
 *
 * LINE sends the requested path relative to the endpoint URL (the SDK does the same merge: endpoint
 * path + state path), so `/checkin` on this page means `/liff/checkin`. Only a same-origin path is
 * accepted, and the other query parameters LINE added (`liff.referrer`, `access_token`, …) are kept,
 * because dropping them would break the very initialisation this page exists for.
 */
export function stateTarget(rawState: string, href: string): string | null {
  if (!rawState.startsWith("/") || rawState.startsWith("//")) return null
  try {
    const here = new URL(href)
    const state = new URL(rawState, here.origin)
    if (state.origin !== here.origin) return null
    const basePath = here.pathname.replace(/\/+$/, "")
    const target = new URL(`${basePath}${state.pathname}${state.search}${state.hash}`, here.origin)
    const params = new URLSearchParams(here.search)
    params.delete("liff.state")
    params.forEach((value, key) => {
      if (!target.searchParams.has(key)) target.searchParams.append(key, value)
    })
    return target.toString()
  } catch {
    return null
  }
}
