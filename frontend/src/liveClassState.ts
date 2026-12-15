import type { AnnotatedFrame, Divider, LiveClassEstimate, LiveClassSnapshot, LiveSettings } from './api'

// The server replaces all live settings on PUT. A single checkbox must retain
// the other settings, including the original camera binding of any divider.
export function nextLiveSettings(previous: LiveClassSnapshot, change?: LiveSettings): LiveSettings {
  return {
    continuity: previous.continuity ?? false,
    preview_hz: previous.preview_hz ?? null,
    divider: previous.divider ?? null,
    ...(previous.divider_camera_id ? {camera_id:previous.divider_camera_id} : {}),
    ...change,
  }
}

// PUT replaces the complete selection. A readback of only the checkbox the
// operator changed cannot confirm the rest of a lost response.
export function matchesLiveSettings(snapshot: LiveClassSnapshot, expected: LiveSettings & {enabled: boolean}) {
  if (snapshot.enabled !== expected.enabled || snapshot.continuity !== expected.continuity ||
      (snapshot.preview_hz ?? null) !== (expected.preview_hz ?? null)) return false
  if (!expected.divider) return snapshot.divider === null && snapshot.divider_camera_id === null
  return !!expected.camera_id && snapshot.divider_camera_id === expected.camera_id &&
    Array.isArray(snapshot.divider) && snapshot.divider.length === 4 &&
    snapshot.divider.every((value,index) => value === expected.divider?.[index])
}

export function normalizedDivider(values: string[]): Divider | null {
  if (values.length !== 4 || values.some(value => !value.trim())) return null
  const coords = values.map(Number) as Divider
  if (!coords.every(value => Number.isFinite(value) && value >= 0 && value <= 1)) return null
  return Math.hypot(coords[0] - coords[2], coords[1] - coords[3]) >= .05 ? coords : null
}

// Deltas are ordered by last update. Match the host's LRU eviction and
// discard all rows on a full response (including source epoch resets).
export function mergeClassSnapshot(previous: LiveClassSnapshot | undefined, next: LiveClassSnapshot) {
  if (!next.delta) return next
  if (!previous || !next.session_id || previous.session_id !== next.session_id || next.revision < previous.revision)
    throw new Error('Live class updates require a fresh session snapshot.')
  if (!next.enabled || !['running','degraded'].includes(next.state)) return {...next, updates:[]}
  if (!next.updates.length) return {...next, updates:previous.updates}
  const rows = new Map(previous.updates.map(row => [row.track_id, row]))
  for (const row of next.updates) {
    if ((rows.get(row.track_id)?.revision ?? -1) >= row.revision) continue
    rows.delete(row.track_id)
    rows.set(row.track_id, row)
  }
  return {...next, updates:[...rows.values()].slice(-512)}
}

const motors = new Set(['car', 'truck', 'bus', 'motorcycle'])
const estimates = new Set(['LV', 'MV', 'HV', 'MC', 'UNKNOWN', 'PENDING'])

// Class snapshots and JPEGs arrive independently. Restrict the join to a single
// analyzed image and its source timeline, even if a newer snapshot arrives first.
export function liveMotorRows(frame: AnnotatedFrame, snapshot: LiveClassSnapshot) {
  if (!snapshot.enabled || !['running', 'degraded'].includes(snapshot.state)
    || snapshot.session_id !== frame.session_id || !frame.source_time?.epoch) return []
  const latest = new Map<string, LiveClassEstimate>()
  for (const vote of snapshot.updates) {
    if (!vote || vote.epoch !== frame.source_time.epoch || vote.frame_id > frame.frame_id
      || !Number.isSafeInteger(vote.frame_id) || !Number.isSafeInteger(vote.revision)
      || vote.frame_id < 0 || vote.revision < 0 || !estimates.has(vote.study_class)) continue
    const previous = latest.get(vote.track_id)
    if (!previous || vote.revision > previous.revision) latest.set(vote.track_id, vote)
  }
  return frame.objects.filter(obj => obj.confirmed === true && obj.observed !== false && motors.has(obj.label))
    .map(obj => ({
      id: obj.track_id,
      detector: obj.label,
      estimate: latest.get(obj.track_id),
    }))
}

// Keep a cursor per active session. A read error requires a fresh baseline.
export function acceptClassSnapshot(snapshot: LiveClassSnapshot, session: string | null, revision: number) {
  if (!snapshot || typeof snapshot.enabled !== 'boolean' || typeof snapshot.state !== 'string'
    || !Array.isArray(snapshot.updates) || !snapshot.metrics || !Number.isSafeInteger(snapshot.revision)
    || snapshot.revision < 0) return false
  if (snapshot.session_id !== session) return false
  return !session || snapshot.revision >= revision
}
