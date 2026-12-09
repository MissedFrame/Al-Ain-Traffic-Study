import { useEffect, useId, useRef, useState } from 'react'
import { getSystemStatus } from '../api'
import type { SystemStatus } from '../api'
import { StatusIcon } from './icons'
import type { StatusState } from './icons'
import { statusFromText } from './StatusChip'

const selfPollMs = 15_000
const rank: Record<StatusState, number> = { ok: 0, off: 1, warning: 2, critical: 3 }

function timeLabel(value: string | null | undefined) {
  if (!value) return 'Not checked yet'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : 'Checked ' + new Intl.DateTimeFormat(undefined, { hour: '2-digit', minute: '2-digit' }).format(date)
}

/** Compact system health (API, database, media relay) with a detail popover.
 *  Pass `status` when the parent already polls; omit it to let the chip poll on its own. */
export function HealthChip({ status, unavailable, error }: { status?: SystemStatus | null; unavailable?: boolean; error?: string | null }) {
  const external = status !== undefined
  const [own, setOwn] = useState<SystemStatus | null>(null)
  const [ownError, setOwnError] = useState<string | null>(null)
  const [open, setOpen] = useState(false)
  const id = useId(), button = useRef<HTMLButtonElement>(null), wrap = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (external) return
    let disposed = false, timer = 0, controller: AbortController | null = null
    const poll = async () => {
      controller = new AbortController()
      try { const value = await getSystemStatus(controller.signal); if (!disposed) { setOwn(value); setOwnError(null) } }
      catch (e) { if (!disposed && !controller.signal.aborted) setOwnError(e instanceof Error ? e.message : 'Could not contact the local API.') }
      finally { if (!disposed) timer = window.setTimeout(() => void poll(), selfPollMs) }
    }
    void poll()
    return () => { disposed = true; window.clearTimeout(timer); controller?.abort() }
  }, [external])

  useEffect(() => {
    if (!open) return
    const onPointer = (event: PointerEvent) => { if (!wrap.current?.contains(event.target as Node)) setOpen(false) }
    document.addEventListener('pointerdown', onPointer)
    return () => document.removeEventListener('pointerdown', onPointer)
  }, [open])

  const system = external ? status : own
  const failed = external ? Boolean(unavailable) : ownError !== null
  const failure = external ? error ?? null : ownError
  const services = [
    { name: 'API', value: system?.api },
    { name: 'Database', value: system?.database },
    { name: 'Media relay', value: system?.relay },
  ].map((s) => ({ ...s, state: failed ? 'critical' as const : statusFromText(s.value?.status) }))
  const worst = services.reduce<StatusState>((acc, s) => rank[s.state] > rank[acc] ? s.state : acc, 'ok')
  const summary = !system && !failed ? 'Checking…' : failed ? 'API unavailable' : worst === 'ok' ? 'OK' : worst === 'critical' ? 'Error' : worst === 'warning' ? 'Degraded' : 'Unknown'
  const chipState: StatusState = !system && !failed ? 'off' : worst

  return <div className="ns-health" ref={wrap} onKeyDown={(event) => { if (event.key === 'Escape' && open) { event.stopPropagation(); setOpen(false); button.current?.focus() } }}>
    <button ref={button} type="button" className={`ns-health__chip ns-status--${chipState}`} aria-expanded={open} aria-controls={id}
      onClick={() => setOpen((v) => !v)}>
      <StatusIcon state={chipState} size={16}/>
      <span className="ns-health__label"><span className="ns-health__services">API · DB · Relay</span> {summary}</span>
    </button>
    {open && <div className="ns-popover" id={id} role="region" aria-label="System health">
      <ul className="ns-health__list">
        {services.map((s) => <li key={s.name}>
          <span className={`ns-status ns-status--${s.state}`}><StatusIcon state={s.state} size={16}/>{s.name}</span>
          <span className="ns-muted">{failed ? (failure ?? 'Could not contact the local API.') : s.value?.detail ?? s.value?.status ?? 'No detail reported'}</span>
        </li>)}
      </ul>
      <p className="ns-health__checked ns-muted ns-mono">{timeLabel(system?.checked_at)}{failed && system ? ' · showing last received status' : ''}</p>
    </div>}
  </div>
}
