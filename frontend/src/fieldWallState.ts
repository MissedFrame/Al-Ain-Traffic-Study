import type { Camera, FieldStatus } from './FieldCameras'

export const fieldCameraIds = Array.from({ length: 22 }, (_, i) => 'cam' + String(i + 1).padStart(2, '0'))

type Alert = {
  id: string; camera: string; title: string; detail: string; severity: 'critical' | 'warning'
}
export type Incident = Alert & { since: number; acknowledged?: number; cleared?: number }
type Sample = { at: number; queued: number }
export type Monitor = {
  data?: FieldStatus; live: boolean; checked?: number; confirmed?: number
  incidents: Incident[]; history: Incident[]; samples: Sample[]; delays: QueueDelays
}
export const emptyMonitor: Monitor = { live: false, incidents: [], history: [], samples: [], delays: {} }

export type QueueDelays = Record<string, {
  epoch: string | null; worker?: string | null; initialAge: number; initialDepth: number
  age: number; result?: number | null; overload: boolean
}>
export const queueAdvice = 'Recording runs independently. In Field controls, an operator can choose Pause analysis to keep queued clips and Start analysis to resume.'

// Queue age begins at clip start. Apply the existing 15 s delay target after
// allowing for the clip itself. A delayed clip alone cannot establish overload.
export function queueDelays(data?: FieldStatus, previous: QueueDelays = {}) {
  const delays: QueueDelays = {}
  if (!data?.online || !data.configured) return delays
  for (const c of data.cameras) {
    const a = c.analysis
    if (c.state !== 'recording' || !a.enabled || !a.pending || a.failed || a.error || a.recovery_pending
        || a.worker_message || a.worker_pool_online === 0
        || (a.state && a.state !== 'processing' && a.state !== 'queued')
        || (a.worker_state && a.worker_state !== 'active' && a.worker_state !== 'ready')) continue
    const age = a.oldest_pending_seconds === undefined ? a.lag_seconds : a.oldest_pending_seconds
    const clip = c.segment_seconds ?? 5
    if (age == null || age <= clip + 15) continue
    const prior = previous[c.camera_id]
    const same = c.epoch && prior?.epoch === c.epoch && prior.worker === a.worker_id
      && prior.initialAge <= age && prior.initialDepth <= a.pending
    const initialAge = same ? prior.initialAge : age
    const initialDepth = same ? prior.initialDepth : a.pending
    const result = a.result_delay_seconds
    // Require real growth in both age and clip count within the same recording,
    // plus a late completion on a working lane. Source FPS is not a capacity test.
    const overload = !!a.worker_state && (result ?? 0) > 15 && a.pending > initialDepth && age - initialAge >= clip
    delays[c.camera_id] = { epoch: c.epoch, worker: a.worker_id, initialAge, initialDepth, age, result, overload }
  }
  return delays
}

export function age(timestamp: string | null | undefined, now: number) {
  if (!timestamp || !Number.isFinite(Date.parse(timestamp))) return null
  return Math.max(0, Math.floor((now - Date.parse(timestamp)) / 1000))
}

function faults(cameras: Camera[], now: number, failedImages: Set<string>, delays: QueueDelays) {
  const alerts: Alert[] = []
  let lowSpace = false
  for (const c of cameras) {
    const { camera_id, analysis } = c
    function add(code: string, title: string, detail: string, severity: Alert['severity'] = 'warning') {
      alerts.push({ id: camera_id + '/' + code, title, detail, camera: camera_id, severity })
    }
    if (c.state === 'storage_full' || c.state === 'reconnecting' || c.state === 'error' || c.error
        || (c.state === 'stopped' && (c.desired_running || (c.until ?? 0) * 1000 > now))) {
      add('capture', 'Capture at risk', c.error || 'Verify the main stream and archive. Check the last confirmed clip.', 'critical')
    } else if (c.state === 'recording') {
      const lastFrame = age(c.last_frame_at, now)
      const lastSeal = age(c.latest_clip?.started ?? c.last_segment_at, now)
      const seconds = c.segment_seconds ?? 5
      if ((lastFrame != null && lastFrame > 10) || (c.latest_clip && lastSeal != null && lastSeal > seconds * 2 + 8)) {
        add('stalled', 'Recording progress delayed', 'Check the main stream and archive writer. Inspect the last sealed clip.', 'critical')
      }
      if (c.preview_configured !== false && (!c.preview || failedImages.has(camera_id) || (age(c.preview_at, now) ?? 0) >= 5)) {
        add('preview', 'Preview unavailable', 'Check the secondary stream. Confirm main recording health separately.')
      }
    }
    if (c.gaps) add('gaps/' + c.gaps, 'Recorded gaps', c.gaps + ' in the archive. Check survey coverage before delivery.')
    if (c.archive_remaining_seconds != null && c.archive_remaining_seconds < Math.max(1800, (c.until ?? 0) - now / 1000)) {
      lowSpace = true
    }
    if (analysis.error || analysis.failed || (analysis.enabled && analysis.worker_state === 'unavailable')) {
      add('worker', 'Analysis needs attention', analysis.error || 'Inspect the worker and retry failed segments. Preserve the archive.', 'critical')
    } else if (delays[camera_id]) {
      const { age, result, overload } = delays[camera_id]
      add('behind', overload ? 'Possible analysis overload' : 'Analysis behind',
        (overload ? 'The queue has grown. ' : '') + 'Oldest clip ' + Math.round(age) + ' s. '
        + (result == null ? '' : 'Last result delay ' + Math.round(result) + ' s. ') + queueAdvice)
    }
  }
  // Reassignment can keep every camera online while a worker remains unavailable.
  // Emit a single fleet warning even when all cameras report the same outage.
  const pool = cameras.find(c => c.analysis.enabled && (c.analysis.worker_pool_size ?? 0) > 1
    && (c.analysis.worker_pool_unavailable ?? 0) > 0)?.analysis
  if (pool) alerts.push({
    id: 'workers', camera: '', severity: pool.worker_pool_unavailable === pool.worker_pool_size ? 'critical' : 'warning',
    title: 'Reduced analysis capacity',
    detail: pool.worker_pool_unavailable + ' of ' + pool.worker_pool_size +
      ' workers unavailable. Check worker connections and watch queued clips. Recording can continue independently.',
  })
  if (lowSpace) alerts.unshift({
    id: 'storage', camera: '', severity: 'critical', title: 'Storage running low',
    detail: 'Capacity at peak rate is below the shift budget or 30 minutes. Check the archive volume and postpone exports.',
  })
  return alerts.sort((a, b) => a.severity.localeCompare(b.severity))
}

// Episodes belong to this monitoring session. Acknowledging one is never a command to the recorder.
export function observe(previous: Monitor, data: FieldStatus | undefined, now: number, failedImages = new Set<string>()): Monitor {
  const live = !!(data?.configured && data.online && data.cameras.length)
  const delays = queueDelays(data, previous.delays)
  const problems: Alert[] = live ? faults(data!.cameras, now, failedImages, delays)
    : data && !data.configured && !previous.confirmed ? [] : [{
      id: 'contact', camera: '', title: 'Recorder contact lost', severity: 'critical',
      detail: 'Capture status is unknown. Check the service and wait for a fresh update before taking action.',
    }]
  if (live && data?.message) problems.unshift({
    id: 'service/' + data.message, camera: '', title: 'Recorder notice',
    severity: 'warning', detail: data.message,
  })
  const active = problems.map(problem => {
    const old = previous.incidents.find(i => i.id === problem.id)
    return { ...problem, since: old?.since ?? now, acknowledged: old?.acknowledged }
  })
  // Keep open incidents through a network outage. Only confirmed healthy updates clear them.
  const absent = previous.incidents.filter(i => !active.some(a => a.id === i.id))
  const history = live ? [...absent.map(i => ({ ...i, cleared: now })), ...previous.history].slice(0, 50) : previous.history
  const cameras = data?.cameras ?? []
  const queued = cameras.reduce((n, c) => n + c.analysis.pending, 0)
  const samples = live ? [...previous.samples.slice(-59), { at: now, queued }] : []
  return {
    live, checked: now, confirmed: live ? now : previous.confirmed, samples, delays,
    data: live || !previous.confirmed ? data ?? previous.data : previous.data,
    incidents: live ? active : [...active, ...absent], history,
  }
}

export function acknowledge(state: Monitor, id: string, since: number, now: number): Monitor {
  return { ...state, incidents: state.incidents.map(i => i.id === id && i.since === since && !i.acknowledged
    ? { ...i, acknowledged: now } : i) }
}

export function layout(count: number, compact: boolean) {
  const standard = Math.max(1, Math.ceil(Math.sqrt(count)))
  const columns = compact && count > 6 ? (count > 8 ? Math.max(5, standard + 1) : 4) : standard
  const rows = Math.ceil(count / columns)
  return { columns, rows, spare: rows * columns - count }
}
