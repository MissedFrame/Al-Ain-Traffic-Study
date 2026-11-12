import type { ApproachKey, TurningConfiguration, TurningConfigurationInput, TurningConfigurationsResponse, TurningTotals } from './api'

export const approachKeys: ApproachKey[] = ['north', 'east', 'south', 'west']
export type ApproachDraft = { included: boolean; label: string; startX: string; startY: string; endX: string; endY: string; direction: '' | 'negative_to_positive' | 'positive_to_negative' }
export type TurningDraft = {
  name: string; approaches: Record<ApproachKey, ApproachDraft>; routes: Record<string, '' | 'left' | 'through' | 'right'>
  deadband: string; stable: string; gap: string; traversal: string; amStart: string; amEnd: string; pmStart: string; pmEnd: string; peakStep: '' | '15' | '60'
}
export function emptyTurningDraft(): TurningDraft {
  const approach = (): ApproachDraft => ({ included: false, label: '', startX: '', startY: '', endX: '', endY: '', direction: '' })
  return { name: '', approaches: { north: approach(), east: approach(), south: approach(), west: approach() }, routes: {}, deadband: '0.01', stable: '2', gap: '0.5', traversal: '120', amStart: '07:00', amEnd: '09:00', pmStart: '16:00', pmEnd: '19:00', peakStep: '15' }
}
export function draftFromConfiguration(item: TurningConfiguration): TurningDraft {
  const draft = emptyTurningDraft()
  const config = item.config
  Object.assign(draft, { name: item.name, deadband: String(config.deadband), stable: String(config.stable_observations), gap: String(config.max_gap_seconds), traversal: String(config.max_traversal_seconds), amStart: config.peak_periods.am.start, amEnd: config.peak_periods.am.end, pmStart: config.peak_periods.pm.start, pmEnd: config.peak_periods.pm.end, peakStep: String(config.peak_step_minutes) })
  for (const a of config.approaches) draft.approaches[a.key] = { included: true, label: a.label, startX: String(a.start[0]), startY: String(a.start[1]), endX: String(a.end[0]), endY: String(a.end[1]), direction: a.enter_direction }
  for (const route of config.routes) draft.routes[`${route.from_approach}:${route.to_approach}`] = route.turn
  return draft
}
export function turningInput(draft: TurningDraft): TurningConfigurationInput {
  const keys = approachKeys.filter((key) => draft.approaches[key].included)
  if (!draft.name.trim() || draft.name.trim().length > 120) throw new Error('Enter a configuration name of 1–120 characters.')
  if (keys.length < 2) throw new Error('Select between two and four approaches.')
  if (draft.peakStep !== '15' && draft.peakStep !== '60') throw new Error('Choose rolling 15-minute or fixed 60-minute peak stepping explicitly.')
  const approaches = keys.map((key) => {
    const a = draft.approaches[key]
    if (!a.label.trim() || a.label.trim().length > 80) throw new Error(`Enter a road label of 1–80 characters for ${key}.`)
    const coordinates = [a.startX, a.startY, a.endX, a.endY]
    if (coordinates.some((value) => value.trim() === '' || !Number.isFinite(Number(value)) || Number(value) < 0 || Number(value) > 1)) throw new Error(`Enter four finite coordinates between 0 and 1 for ${key}.`)
    const start: [number, number] = [Number(a.startX), Number(a.startY)]
    const end: [number, number] = [Number(a.endX), Number(a.endY)]
    if (Math.hypot(end[0] - start[0], end[1] - start[1]) < 0.01) throw new Error(`The ${key} gate must be at least 0.01 normalized units long.`)
    if (!a.direction) throw new Error(`Choose the entering direction for ${key}.`)
    return { key, label: a.label.trim(), start, end, enter_direction: a.direction }
  })
  const routes: TurningConfigurationInput['routes'] = []
  for (const from of keys) for (const to of keys) {
    const turn = draft.routes[`${from}:${to}`]
    if (from !== to && turn) routes.push({ from_approach: from, to_approach: to, turn })
  }
  if (!routes.length) throw new Error('Assign at least one explicit left, through or right route. Same-approach U-turns are excluded.')
  for (const [name, start, end] of [['AM', draft.amStart, draft.amEnd], ['PM', draft.pmStart, draft.pmEnd]]) {
    const validStart = /^([01]\d|2[0-3]):(00|15|30|45)$/.test(start!)
    const validEnd = /^([01]\d|2[0-3]):(00|15|30|45)$/.test(end!) || end === '24:00'
    const minutes = (time: string) => Number(time.slice(0, 2)) * 60 + Number(time.slice(3))
    if (!validStart || !validEnd || minutes(end!) - minutes(start!) < 60) throw new Error(`${name} must use quarter-hour boundaries (00, 15, 30 or 45 minutes) and span at least 60 minutes within the same local day. End may be 24:00.`)
  }
  const range = (value: string, min: number, max: number, name: string, integer = false) => {
    const number = Number(value)
    if (!value.trim() || !Number.isFinite(number) || number < min || number > max || (integer && !Number.isInteger(number))) throw new Error(`${name} must be ${integer ? 'an integer ' : ''}between ${min} and ${max}.`)
    return number
  }
  const gap = range(draft.gap, 0.05, 5, 'Observation gap')
  const traversal = range(draft.traversal, 1, 600, 'Traversal time')
  if (traversal < gap) throw new Error('Maximum traversal time must be at least the maximum observation gap.')
  return { name: draft.name.trim(), approaches, routes, deadband: range(draft.deadband, 0.0001, 0.1, 'Deadband'), stable_observations: range(draft.stable, 2, 10, 'Stable observations', true), max_gap_seconds: gap, max_traversal_seconds: traversal, peak_periods: { am: { start: draft.amStart, end: draft.amEnd }, pm: { start: draft.pmStart, end: draft.pmEnd } }, peak_step_minutes: Number(draft.peakStep) as 15 | 60 }
}
export function turningCount(coverage: 'none' | 'partial', value: number | null): string {
  return coverage === 'none' || value === null ? '—' : value.toLocaleString()
}
export function turningScopeMatches(totals: TurningTotals, cameraId: string, configurationId: string, date: string): boolean {
  return totals.configuration.camera_id === cameraId && totals.configuration.id === configurationId && totals.date === date
}

export type TurningWriteIntent = { cameraId: string } & (
  { kind: 'create'; input: TurningConfigurationInput; previousIds: string[] }
  | { kind: 'enabled'; configurationId: string; enabled: boolean }
)
export type TurningWriteRecovery = { intent: TurningWriteIntent; reviewedCatalog: boolean }
export function turningWriteRequiresReconciliation(dispatched: boolean, confirmed: boolean, rejectedStatus?: number): boolean {
  // A transport failure, timeout, malformed success or 5xx response may follow a commit.
  // Explicit client-error responses (other than request timeout) reject this write.
  return dispatched && !confirmed && !(rejectedStatus !== undefined && rejectedStatus >= 400 && rejectedStatus < 500 && rejectedStatus !== 408)
}
const canonical = (value: unknown): string => {
  if (Array.isArray(value)) return `[${value.map(canonical).join(',')}]`
  if (value !== null && typeof value === 'object') return `{${Object.entries(value).sort(([a], [b]) => a.localeCompare(b)).map(([key, item]) => `${JSON.stringify(key)}:${canonical(item)}`).join(',')}}`
  return JSON.stringify(value)
}
export function reconcileTurningWrite(intent: TurningWriteIntent, catalog: TurningConfigurationsResponse): TurningConfiguration | null {
  if (catalog.camera_id !== intent.cameraId) return null
  if (intent.kind === 'enabled') return catalog.items.find((item) => item.camera_id === intent.cameraId && item.id === intent.configurationId && item.enabled === intent.enabled) ?? null
  return catalog.items.find((item) => {
    if (item.camera_id !== intent.cameraId || intent.previousIds.includes(item.id)) return false
    const actual = Object.fromEntries(Object.keys(intent.input).map((key) => [key, key === 'name' ? item.name : item.config[key as keyof typeof item.config]]))
    return canonical(actual) === canonical(intent.input)
  }) ?? null
}
