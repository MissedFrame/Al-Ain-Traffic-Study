import { StatusIcon } from './icons'
import type { StatusState } from './icons'

/** Status = icon + word, never colour alone. */
export function StatusChip({ state, label, className }: { state: StatusState; label: string; className?: string }) {
  return <span className={`ns-status ns-status--${state}${className ? ' ' + className : ''}`}>
    <StatusIcon state={state} size={16}/>{label}
  </span>
}

/** Map free-form health strings from the API to the four HMI states. Unknown text stays "off". */
export function statusFromText(value: string | null | undefined, unavailable = false): StatusState {
  if (unavailable) return 'critical'
  const v = (value ?? '').toLowerCase()
  if (!v) return 'off'
  if (/(^|\b)(ok|ready|running|streaming|live|available|connected)(\b|$)/.test(v)) return 'ok'
  if (/(error|fail|unavailable|offline|critical)/.test(v)) return 'critical'
  if (/(starting|stopping|draining|recovering|pending|waiting|degraded|warning|retry)/.test(v)) return 'warning'
  return 'off'
}
