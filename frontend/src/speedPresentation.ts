import type { AnnotatedFrame } from './api'

export function speedNotice(speed: AnnotatedFrame['speed']): string {
  if (!speed || speed.status === 'disabled') return 'Speed disabled · configure two measurement lines and a distance before starting analysis.'
  if (speed.status === 'unavailable') {
    const reason = speed.diagnostics[0]?.reason?.replaceAll('_', ' ') ?? 'source timing or observed motion tracking is unavailable'
    return `Speed unavailable · ${reason}. No speed is being estimated.`
  }
  return `TEST ONLY · ${speed.calibration_id ?? 'Draft calibration'} · version ${speed.calibration_version ?? '—'}`
}
