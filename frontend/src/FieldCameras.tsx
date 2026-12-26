import { useEffect, useRef, useState } from 'react'
import { Icon } from './ui/icons'
import { StatusChip, statusFromText } from './ui/StatusChip'
import { HsrSurvey } from './HsrSurvey'
import { fieldCameraIds, queueAdvice, queueDelays, type QueueDelays } from './fieldWallState'
import { classNames, detailCodes, legacyCodes, needsReference, reviewGuidance, voteSummary } from './desktopOverlay'
import './FieldCameras.css'

const endpoint = '/api/field'
export const recorderStates = {
  stopped: 'Stopped', starting: 'Starting', recording: 'Recording', reconnecting: 'Reconnecting',
  storage_full: 'Storage full', stopping: 'Stopping', error: 'Error',
}
const actions = {
  record_analyze: 'Record and analyze', record: 'Start recording', stop: 'Stop recording',
  analyze: 'Start analysis', pause: 'Pause analysis',
}
type Action = keyof typeof actions
const groupLabels: Record<Action, string> = {
  record_analyze: 'Record and analyze all', record: 'Start recording on all', stop: 'Stop all recordings',
  analyze: 'Start analysis on all', pause: 'Pause all analysis',
}
type Command = { camera_id: string; action: Action }
const workerStates = {
  cold: 'Not loaded', warming: 'Warming up', ready: 'Ready', active: 'Active',
  recovering: 'Restoring tracking', unavailable: 'Unavailable',
}
type FieldProfile = {
  scene_profile?: 'coverage' | 'dense' | 'dense_recovery' | 'hsr_precision' | 'parallel_precision' | 'dense_precision' | 'overhead_precision' | 'overhead' | 'overhead_consensus'
  batch_size?: number; requests?: number; crossing_review?: boolean
  compact_prepare?: boolean; detector_backend?: 'openvino' | 'cuda'
}
export type Camera = {
  camera_id: string; name: string; desired_running: boolean; state: keyof typeof recorderStates
  epoch: string | null; segments: number; bytes: number; last_segment_at: string | null
  last_frame_at: string | null; restarts: number; gaps: number; error: string | null
  free_bytes: number; preview: boolean; until?: number | null
  preview_at?: string | null; preview_configured?: boolean
  archive_remaining_seconds?: number | null; segment_seconds?: number | null
  latest_clip?: { id: number; started: string; seconds: number } | null
  command?: { request_id: string | null; action: Action | null }
  shift_id?: string | null
  analysis: FieldProfile & {
    worker_id?: string | null; worker_mode?: string; worker_message?: string | null
    worker_pool_size?: number; worker_pool_online?: number | null; worker_pool_unavailable?: number | null
    worker_processing_fps?: number | null; worker_camera_count?: number | null
    worker_seconds_per_video_second?: number | null; worker_prepared?: boolean
    worker_state?: keyof typeof workerStates | null; recovered_segments?: number; capacity_profile?: boolean
    backlog_seconds?: number | null; oldest_pending_seconds?: number | null
    processing_fps?: number | null; result_delay_seconds?: number | null
    latest_result_profile?: FieldProfile | null
    latest_live_at?: string | null; latest_recovery_at?: string | null; recovery_pending?: number
    enabled: boolean; state: string; pending: number; failed?: number; error: string | null
    frames: number; tracks: number; counts: Record<string, number>; crossings: number | null
    movement_kind?: 'turning' | 'weaving' | null; movements?: number | null
    movement_quality?: { unmatched_entries: number; unmatched_exits: number; pending_entries: number; unmapped_routes: number } | null
    uvh_samples: number; session_id: string | null; lag_seconds: number | null
  }
}
type CatalogCamera = Pick<Camera, 'camera_id' | 'name' | 'segments'>
type Archived = CatalogCamera & {
  catalog_only: true; state: 'stopped'; desired_running: false; preview: false; until: null
  analysis: { enabled: false; state: 'offline' }
}
export type FieldStatus = {
  configured: boolean; online: boolean; message: string | null; cameras: Camera[]; archived?: CatalogCamera[]
}
type Controls = { disabled: boolean; permissions?: string[]; send(command: Command): void }

function validProfile(p: FieldProfile) {
  return p !== null && typeof p === 'object' && !Array.isArray(p)
    && (p.scene_profile === undefined || (typeof p.scene_profile === 'string' && Object.hasOwn(sceneNames, p.scene_profile)))
    && (p.batch_size === undefined || p.batch_size === 1 || p.batch_size === 4)
    && (p.requests === undefined || p.requests === 1 || p.requests === 2 || p.requests === 3)
    && (p.crossing_review === undefined || typeof p.crossing_review === 'boolean')
    && (p.compact_prepare === undefined || typeof p.compact_prepare === 'boolean')
    && (p.detector_backend === undefined || p.detector_backend === 'openvino' || p.detector_backend === 'cuda')
}

export const sceneNames = { coverage: 'Extra UVH views', dense: 'Dense traffic', dense_recovery: 'Dense recovery', hsr_precision: 'HSR precision', parallel_precision: 'Parallel inference', dense_precision: 'Dense precision', overhead_precision: 'Overhead precision', overhead: 'Overhead · VisDrone', overhead_consensus: 'Overhead consensus · VisDrone' }

function profileSettings({ requests, batch_size, crossing_review, compact_prepare, detector_backend, scene_profile }: FieldProfile) {
  if (requests === undefined || batch_size === undefined) return 'Inference settings unavailable'
  const detector = detector_backend === 'cuda' ? 'CUDA detector' : `${requests} CPU ${requests === 1 ? 'request' : 'requests'}`
  return `${detector} · UVH-26 batch ${batch_size}` +
    (scene_profile ? ' · ' + sceneNames[scene_profile] : '') +
    (compact_prepare ? ' · Parallel preparation' : '') +
    (crossing_review === undefined ? '' : ` · Crossing review ${crossing_review ? 'on' : 'off'}`)
}

function profileLabel(profile: Camera['analysis']) {
  if (profile.scene_profile) return 'Scene comparison · OpenVINO'
  const { requests, batch_size, crossing_review, compact_prepare, detector_backend, capacity_profile } = profile
  if (requests === undefined || batch_size === undefined || crossing_review === undefined) return null
  // The field API omits the detector key for OpenVINO, including on saved results.
  if (batch_size === 1 && !crossing_review && (detector_backend ?? 'openvino') === 'openvino') {
    if (requests === 3 && capacity_profile && compact_prepare) return 'Production default · OpenVINO'
    if (requests === 2 && !capacity_profile && !compact_prepare) return 'Previous default · Two-request fallback'
  }
  return capacity_profile ? 'Capacity trial' : 'Custom profile'
}

// Only use known camera identifiers for same-origin requests. Never accept a stream URL.
export function validFieldStatus(data: FieldStatus) {
  const text = (value: unknown) => value == null || typeof value === 'string'
  return data && typeof data.configured === 'boolean' && typeof data.online === 'boolean'
    && text(data.message) && Array.isArray(data.cameras) && data.cameras.length <= fieldCameraIds.length
    && data.cameras.every(c => c && fieldCameraIds.includes(c.camera_id)
      && typeof c.name === 'string' && text(c.error) && text(c.last_frame_at) && text(c.last_segment_at) && text(c.epoch)
      && Number.isFinite(c.until ?? 0)
      && (c.preview_at == null || (typeof c.preview_at === 'string' && Number.isFinite(Date.parse(c.preview_at))))
      && (c.preview_configured == null || typeof c.preview_configured === 'boolean')
      && (c.archive_remaining_seconds == null || (Number.isFinite(c.archive_remaining_seconds) && c.archive_remaining_seconds >= 0))
      && (c.segment_seconds == null || (Number.isFinite(c.segment_seconds) && c.segment_seconds > 0))
      && (c.latest_clip == null || (Number.isSafeInteger(c.latest_clip.id) && c.latest_clip.id > 0
        && typeof c.latest_clip.started === 'string' && Number.isFinite(Date.parse(c.latest_clip.started))
        && Number.isFinite(c.latest_clip.seconds) && c.latest_clip.seconds > 0))
      && typeof c.desired_running === 'boolean' && Object.hasOwn(recorderStates, c.state)
      && typeof c.preview === 'boolean' && typeof c.analysis?.enabled === 'boolean'
      && text(c.analysis.error) && text(c.analysis.session_id)
      && [c.analysis.lag_seconds, c.analysis.backlog_seconds, c.analysis.oldest_pending_seconds,
        c.analysis.processing_fps, c.analysis.worker_processing_fps, c.analysis.worker_seconds_per_video_second,
        c.analysis.result_delay_seconds].every(v => v == null || (Number.isFinite(v) && v >= 0))
      && [c.analysis.worker_pool_size, c.analysis.worker_pool_online, c.analysis.worker_pool_unavailable]
        .every(v => v == null || (Number.isSafeInteger(v) && v >= 0 && v <= 11))
      && (c.analysis.worker_camera_count == null || (Number.isSafeInteger(c.analysis.worker_camera_count)
        && c.analysis.worker_camera_count >= 0 && c.analysis.worker_camera_count <= fieldCameraIds.length))
      && (c.analysis.worker_prepared === undefined || typeof c.analysis.worker_prepared === 'boolean')
      && (c.analysis.capacity_profile === undefined || typeof c.analysis.capacity_profile === 'boolean')
      && (c.analysis.worker_state == null || (typeof c.analysis.worker_state === 'string' && Object.hasOwn(workerStates, c.analysis.worker_state)))
      && text(c.analysis.latest_live_at) && text(c.analysis.latest_recovery_at) && text(c.analysis.worker_id)
      && text(c.analysis.worker_mode) && text(c.analysis.worker_message) && text(c.command?.request_id) && text(c.shift_id)
      && (c.analysis.movement_kind == null || ['turning', 'weaving'].includes(c.analysis.movement_kind))
      && (c.analysis.movement_quality == null || [c.analysis.movement_quality.unmatched_entries,
        c.analysis.movement_quality.unmatched_exits, c.analysis.movement_quality.pending_entries,
        c.analysis.movement_quality.unmapped_routes].every(value => Number.isSafeInteger(value) && value >= 0))
      && validProfile(c.analysis) && (c.analysis.latest_result_profile == null || validProfile(c.analysis.latest_result_profile))
      && typeof c.analysis.state === 'string' && c.analysis.counts && typeof c.analysis.counts === 'object'
      && [c.segments, c.bytes, c.restarts, c.gaps, c.free_bytes, c.analysis.pending, c.analysis.failed ?? 0, c.analysis.recovery_pending ?? 0, c.analysis.frames,
        c.analysis.tracks, c.analysis.uvh_samples, c.analysis.crossings ?? 0, c.analysis.movements ?? 0,
        c.analysis.recovered_segments ?? 0, ...Object.values(c.analysis.counts)]
        .every(n => Number.isSafeInteger(n) && n >= 0))
    && new Set(data.cameras.map(c => c.camera_id)).size === data.cameras.length
}

// A restored clip catalog can populate Review Studio before the recorder has
// ever published a snapshot. Never feed those entries into live camera metrics.
export function parseFieldStatus(data: Omit<FieldStatus, 'cameras'> & { cameras: (Camera | Archived)[] }): FieldStatus | undefined {
  if (!data || !Array.isArray(data.cameras) || data.cameras.length > fieldCameraIds.length) return
  const cameras: Camera[] = []
  const archived: CatalogCamera[] = []
  for (const row of data.cameras) {
    if (!row || typeof row !== 'object') return
    if ('catalog_only' in row) {
      if (row.catalog_only !== true || !data.configured || data.online || row.state !== 'stopped'
          || row.desired_running !== false || row.preview !== false || row.until !== null
          || row.analysis?.enabled !== false || row.analysis.state !== 'offline'
          || !fieldCameraIds.includes(row.camera_id)
          || typeof row.name !== 'string' || !Number.isSafeInteger(row.segments) || row.segments <= 0) return
      archived.push({ camera_id: row.camera_id, name: row.name, segments: row.segments })
    } else cameras.push(row)
  }
  const status = { ...data, cameras, archived }
  if (validFieldStatus(status) && new Set(data.cameras.map(row => row.camera_id)).size === data.cameras.length) return status
}

export function time(iso: string | null) {
  if (!iso || !Number.isFinite(Date.parse(iso))) return '—'
  return new Date(iso).toLocaleTimeString(undefined, { hour12: false })
}

export function size(bytes: number) {
  if (!bytes) return '0 B'
  const index = Math.min(4, Math.floor(Math.log2(bytes) / 10))
  return (bytes / 1024 ** index).toFixed(index > 0 ? 1 : 0) + ' ' + ['B', 'KiB', 'MiB', 'GiB', 'TiB'][index]
}

export function lag(seconds: number | null | undefined) {
  if (seconds == null) return '—'
  if (seconds > 0 && seconds < 0.1) return '<0.1 s'
  if (seconds < 10) return Number(seconds.toFixed(1)) + ' s'
  if (seconds < 60) return Math.round(seconds) + ' s'
  if (seconds < 3600) return (seconds / 60).toFixed(1) + ' min'
  return (seconds / 3600).toFixed(1) + ' h'
}

export function queueAge(analysis: Camera['analysis']) {
  return analysis.oldest_pending_seconds === undefined ? analysis.lag_seconds : analysis.oldest_pending_seconds
}

export function workerStatus(analysis: Camera['analysis']) {
  if (analysis.worker_state === 'cold' && !analysis.worker_id) return 'Unassigned'
  return analysis.worker_state && workerStates[analysis.worker_state]
}

// Queues on distinct workers drain concurrently. Suppress estimates when
// anything pending lacks a measured rate or is unable to run.
function drainEstimate(queued: Camera[]) {
  const seconds = new Map<string, number>()
  for (const { analysis: a } of queued) {
    const cost = a.worker_seconds_per_video_second
    if (!a.enabled || a.error || a.failed || a.worker_message || !a.worker_id || !cost
      || (a.worker_state !== 'active' && a.worker_state !== 'ready')
      || !a.backlog_seconds) return null
    seconds.set(a.worker_id, (seconds.get(a.worker_id) ?? 0) + a.backlog_seconds * cost)
  }
  const estimate = Math.max(...seconds.values())
  return Number.isFinite(estimate) && estimate > 0 ? estimate : null
}

function CameraPerformance({ cameras }: { cameras: Camera[] }) {
  return <details className="field-performance">
    <summary>Compare camera performance ({cameras.length})</summary>
    <p className="field-cameras__help">Analysis starts when a clip closes. Video queued totals the pending footage. Oldest clip measures time since capture began. FPS and result delay refer to the last completed clip.</p>
    <div className="field-survey__scroll">
      <table aria-label="Live camera performance">
        <thead><tr>
          <th scope="col">Camera</th><th scope="col">Worker</th><th scope="col">Analysis</th>
          <th scope="col">Queued clips</th><th scope="col">Video queued</th><th scope="col">Oldest clip</th>
          <th scope="col">Last clip FPS</th><th scope="col">Result delay</th>
        </tr></thead>
        <tbody>{cameras.map(({ camera_id, name, analysis }) => <tr key={camera_id}>
          <th scope="row">{camera_id}<small>{name}</small></th>
          <td>{analysis.worker_id ?? '—'}<small>{workerStatus(analysis)}</small></td>
          <td className={analysis.error || analysis.failed ? 'field-camera__warning' : ''}>
            {analysis.state.replaceAll('_', ' ')}
            {!!analysis.failed && <small>{analysis.failed} failed</small>}
          </td>
          <td>{analysis.pending}</td><td>{lag(analysis.backlog_seconds)}</td><td>{lag(queueAge(analysis))}</td>
          <td>{analysis.processing_fps?.toFixed(2) ?? '—'}</td><td>{lag(analysis.result_delay_seconds)}</td>
        </tr>)}</tbody>
      </table>
    </div>
  </details>
}

// A shift may still be scheduled while the recorder is stopped, e.g. during a relay outage.
function recordingRequested(camera: Camera) {
  return camera.desired_running || (camera.until ?? 0) * 1000 > Date.now()
}

function matches(command: Command, camera: Camera) {
  switch (command.action) {
    case 'record': return recordingRequested(camera)
    case 'record_analyze': return recordingRequested(camera) && camera.analysis.enabled
    case 'stop': return !recordingRequested(camera)
    case 'analyze': return camera.analysis.enabled
    case 'pause': return !camera.analysis.enabled
  }
}

function offlineRecording() {
  return typeof document !== 'undefined' && !!document.querySelector?.('meta[name="al-ain-import"]')
}

function GroupControls({ cameras, disabled, send }: Controls & { cameras: Camera[] }) {
  const [choice, setChoice] = useState<Action | null>(null)
  const needed = (action: Action) => cameras.some(camera => !matches({ camera_id: 'all', action }, camera))
  const startBoth = needed('record') && needed('analyze')
  function review(action: Action) {
    if (!needed(action)) return null
    const stopping = action === 'stop' || action === 'pause'
    return <button type="button" disabled={disabled} onClick={() => setChoice(action)}
      className={stopping ? 'ns-btn--danger-quiet' : !startBoth || action === 'record' ? 'ns-btn--primary' : undefined}>
      {groupLabels[action]}
    </button>
  }
  return <div className="field-cameras__group" onKeyDown={event => {
    if (event.key === 'Escape') setChoice(null)
  }}>
    {!choice ? <div className="field-cameras__actions" role="group" aria-label="All field cameras">
      {review('stop')}
      {review('pause')}
      {startBoth ? <>
        {review('record')}
        <details className="field-cameras__more">
          <summary>Analysis options</summary>
          <div className="field-cameras__actions">{review('analyze')}{review('record_analyze')}</div>
        </details>
      </> : <>{review('record')}{review('analyze')}</>}
    </div> : <div role="group" aria-label="Confirm group action" className="field-cameras__confirm">
      <p><strong>{actions[choice]} on all {cameras.length} cameras?</strong> {cameras.map(c => c.camera_id).join(', ')}</p>
      <p>{choice === 'stop' ? 'Recording ends. Enabled analysis continues on queued segments.'
        : choice === 'pause' ? 'Recording continues where active. Queued segments are kept.'
        : choice === 'record' ? 'Analysis settings stay unchanged.'
        : choice === 'analyze' ? 'Analyze queued and newly recorded segments. Recording settings stay unchanged.'
        : 'Enable recording and analysis for every listed camera.'}</p>
      <div className="field-cameras__actions">
        <button type="button" onClick={() => setChoice(null)}>Cancel</button>
        <button type="button" className={choice === 'stop' || choice === 'pause' ? 'ns-btn--danger-quiet' : 'ns-btn--primary'}
          disabled={disabled || !needed(choice)} onClick={() => { setChoice(null); send({ camera_id: 'all', action: choice }) }}>
          Confirm for all cameras
        </button>
      </div>
    </div>}
  </div>
}

type Shift = { shift_id: string; start_utc: string; segments: number; incomplete: number }
type Candidate = {
  session_id: string; track_id: number; revision: number; automatic: string; manual: string | null
  itc_auto: string; itc_class: string; itc_reason: string; native_label: string | null; native_votes: string
  reviewer_evidence: string | null
  conflict: number; repeat_crossing?: number; reason: string; crossings: number; movements?: number; frame: { box: number[] } | null
  origin: string; started: string; reviewer: string | null
}
type ReviewPage = {
  scope: { shift_id: string; tracks: number; events: number; sessions: number; line: number[] | null }
  total: number; reviewed: number; crossing_classes: Record<string, number>; itc_crossing_classes?: Record<string, number>
  items: Candidate[]; next_cursor: number | null
}

function received(command: Command & { requestId?: string }, camera: Camera) {
  return !!command.requestId && camera.command?.request_id === command.requestId
    && camera.command.action === command.action
}

export function confirmation(command: Command & { requestId?: string }, camera: Camera) {
  if (!received(command, camera)) return 'pending'
  if (command.action.startsWith('record')) {
    if (camera.state === 'error' || camera.state === 'storage_full') return 'failed'
    if (camera.state !== 'recording' || !camera.desired_running || camera.error) return 'waiting'
  }
  if (command.action === 'stop' && camera.state === 'stopping') return 'pending'
  return matches(command, camera) ? 'applied' : 'pending'
}

async function readField(path: string, body?: object) {
  const response = await fetch(path, {
    mode: 'same-origin', redirect: 'error', cache: 'no-store', signal: AbortSignal.timeout(95000),
    ...(body ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {}),
  })
  const data = await response.json()
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'The field service rejected this request.')
  return data
}

function quantity(n: number, unit: string) {
  return n.toLocaleString() + ' ' + unit + (n === 1 ? '' : 's')
}

function Closeout({ path, id, disabled }: { path: string; id: string; disabled: boolean }) {
  const [shifts, setShifts] = useState<Shift[]>([])
  const [shift, setShift] = useState('')
  const [page, setPage] = useState<ReviewPage | null>(null)
  const [offset, setOffset] = useState(0)
  const [selected, setSelected] = useState<Candidate | null>(null)
  const [actor, setActor] = useState('')
  const [label, setLabel] = useState('')
  const [evidence, setEvidence] = useState('')
  const [feedback, setFeedback] = useState('')
  const [working, setWorking] = useState(false)
  const [image, setImage] = useState<'loading' | 'ready' | 'failed'>('loading')
  const lock = useRef(false)
  const unavailable = disabled || working
  async function action(task: () => Promise<void>) {
    if (disabled || lock.current) return
    lock.current = true
    setWorking(true)
    setFeedback('')
    try { await task() }
    catch (e) { setFeedback((e instanceof Error ? e.message : 'Request failed.') + ' Reload the shift before retrying.') }
    finally { setWorking(false); lock.current = false }
  }
  function clear() {
    setSelected(null)
    setLabel('')
    setEvidence('')
    setImage('loading')
  }
  const scope = (shiftId: string) => '?shift_id=' + encodeURIComponent(shiftId)
  async function show(cursor: number, shiftId = shift) {
    clear()
    setPage(null)
    setShift(shiftId)
    const next: ReviewPage = await readField(path + '/review' + scope(shiftId) + '&cursor=' + cursor)
    if (next.scope.shift_id !== shiftId || !Array.isArray(next.items)) throw new Error('Shift changed.')
    setPage(next)
    setOffset(cursor)
  }
  const save = () => action(async () => {
    if (!selected || !label || !actor.trim() || image !== 'ready' || (needsReference(label) && !evidence.trim())) return
    const result = await readField(path + '/review', { shift_id: shift, session_id: selected.session_id,
      track_id: selected.track_id, revision: selected.revision, label, reviewer: actor.trim(),
      reviewer_evidence: evidence.trim() || null })
    await show(offset)
    setFeedback('Saved revision ' + result.revision + '. Automatic evidence is unchanged.')
  })
  const count = page?.scope
  const describe = (row: Shift) => (row.shift_id === 'legacy' ? 'Legacy archive' : new Date(row.start_utc).toLocaleString())
    + ' · ' + quantity(row.segments, 'clip') + ' · ' + row.incomplete + ' unfinished'
  return <div className="field-closeout">
    <button type="button" disabled={unavailable} aria-label={(shifts.length ? 'Refresh shifts · ' : 'Review shifts · ') + id}
      onClick={() => action(async () => {
        setPage(null)
        clear()
        const { items }: { items: Shift[] } = await readField(path + '/shifts')
        setShifts(items)
        const current = items.find(row => row.shift_id === shift) ?? items[0]
        if (current) await show(0, current.shift_id)
        else { setShift(''); setFeedback('No archived shifts.') }
      })}>{shifts.length ? 'Refresh shifts' : 'Review shifts'}</button>
    {shifts.length === 1 && shifts[0] && <p>{describe(shifts[0])}</p>}
    {shifts.length > 1 &&
      <label>Recorded shift
        <select value={shift} disabled={unavailable} onChange={event => action(() => show(0, event.target.value))}>
          {shifts.map(row => <option key={row.shift_id} value={row.shift_id}>{describe(row)}</option>)}
        </select>
      </label>}
    {page && count && <>
      <p><strong>{quantity(count.sessions, 'session')} · {quantity(count.tracks, 'track')}</strong></p>
      <p>{count.line ? quantity(count.events, 'crossing') + ' · ' + Object.entries(page.crossing_classes).map(([k, n]) => k + ' ' + n).join(' / ') : 'No counting line for this shift.'}</p>
      <p className="field-cameras__help">Decisions update this shift and future exports only. Check the manifest for gaps before using counts.</p>
      {!unavailable && <a href={path + '/package' + scope(shift)} download>Download shift ZIP</a>}
      {count.line && page.itc_crossing_classes && <p>ITC detail · draft · {Object.entries(page.itc_crossing_classes)
        .map(([key,n]) => key + ' ' + n).join(' / ')}</p>}
      <strong>Crossings, conflicts, unknowns and survey movements · {page.reviewed} of {page.total} reviewed</strong>
      {page.items.length > 0 && <>
        <label>Track
          <select disabled={unavailable} value={selected ? String(page.items.indexOf(selected)) : ''}
            onChange={event => { clear(); if (event.target.value !== '') setSelected(page.items[Number(event.target.value)] ?? null) }}>
            <option value="">Choose a track</option>
            {page.items.map((row, i) => <option key={row.session_id + '-' + row.track_id} value={i}>
              {row.session_id.slice(0, 6)} / {row.track_id} · {row.manual ?? row.automatic} · {quantity(row.crossings, 'crossing')}
              {row.movements ? ' · ' + quantity(row.movements, 'movement') : ''}
              {row.repeat_crossing ? ' · repeat crossing' : ''}{row.conflict ? ' · conflict' : ''}{row.revision ? ' · reviewed' : ''}
            </option>)}
          </select>
        </label>
        {(offset > 0 || page.next_cursor != null) && <div className="field-cameras__actions">
          <button type="button" disabled={unavailable || !offset} onClick={() => action(() => show(Math.max(0, offset - 12)))}>Previous</button>
          <button type="button" disabled={unavailable || page.next_cursor == null} onClick={() => action(() => show(page.next_cursor!))}>Next</button>
        </div>}
      </>}
      {selected && <>
        <p>{selected.origin} · {new Date(selected.started).toLocaleString()} · {selected.reason.replaceAll('_', ' ')}</p>
        <p>Detector · {selected.native_label ?? 'Unresolved'} · ITC estimate {selected.itc_auto}
          {' · '}{selected.itc_reason?.replaceAll('_', ' ')} · ITC detail {selected.itc_class}</p>
        <p>{voteSummary(selected.native_votes)}</p>
        {selected.revision > 0 && <p>Revision {selected.revision} by {selected.reviewer} · {selected.manual}</p>}
        {selected.reviewer_evidence && <p>{selected.reviewer_evidence}</p>}
        <img key={selected.session_id + '-' + selected.track_id}
          src={path + '/review/frame' + scope(shift) + '&session_id=' + encodeURIComponent(selected.session_id) + '&track_id=' + selected.track_id}
          alt={'Evidence for track ' + selected.track_id}
          onLoad={() => setImage('ready')} onError={() => setImage('failed')} />
        {image === 'failed' && <p>Image unavailable. Check the archive.</p>}
        <p className="field-cameras__help">{selected.frame ? 'Check the yellow box. Leave unclear vehicles unknown.' : 'No target box available. Confirm the target in the source before assigning a class.'}</p>
        <label>Reviewed by<input value={actor} maxLength={60} disabled={unavailable} onChange={e => setActor(e.target.value)} /></label>
        <label>Human decision<select value={label} disabled={unavailable} onChange={e => { setLabel(e.target.value); setEvidence('') }}>
          <option value="">Choose a class</option>
          <optgroup label="ITC detail · draft">
            {detailCodes.map(c => <option key={c} value={c}>{c} · {classNames[c]}</option>)}
          </optgroup>
          <optgroup label="Legacy groups">
            {legacyCodes.map(c => <option key={c} value={c}>{c} · {classNames[c]}</option>)}
          </optgroup>
        </select></label>
        <p className="field-cameras__help">{reviewGuidance(label)}</p>
        <label>Evidence reference {needsReference(label) ? '(required)' : '(optional)'}
          <input value={evidence} disabled={unavailable} maxLength={160} required={needsReference(label)}
            onChange={e => setEvidence(e.target.value)} placeholder="Field log or document ID" /></label>
        <button type="button" disabled={unavailable || !actor.trim() || !label || image !== 'ready'
          || (needsReference(label) && !evidence.trim())} onClick={save}>Save decision</button>
      </>}
    </>}
    {working && <p role="status">Preparing shift evidence…</p>}
    {feedback && <p role="status">{feedback}</p>}
  </div>
}

function CameraTile({ camera, online, disabled, send, permissions }: Controls & { camera: Camera; online: boolean }) {
  const { camera_id: id, name, analysis, state } = camera
  const [failedPreview, setFailedPreview] = useState<string>()
  const path = endpoint + '/' + id
  const preview = online && camera.preview && state !== 'stopped'
    ? path + '/preview?v=' + encodeURIComponent(camera.last_frame_at ?? camera.epoch ?? '') : null
  const recording = state === 'recording'
  const requested = online && recordingRequested(camera)
  const session = !!analysis.session_id
  const analysisLabel = analysis.state.replaceAll('_', ' ')
  const quality = analysis.movement_quality
  const settings = profileSettings(analysis)
  const previous = analysis.latest_result_profile && profileSettings(analysis.latest_result_profile)
  const profile = profileLabel(analysis)
  const worker = online ? analysis.worker_state : null
  const workerLabel = online && workerStatus(analysis)
  const workerBusy = worker === 'warming' || worker === 'recovering'
  const canOperate = online && (!permissions || permissions.includes('operate'))
  const stopped = online && state === 'stopped' && !requested
  const idle = !requested && !analysis.enabled && !offlineRecording()
  function control(action: Action) {
    if (action.startsWith('record') && offlineRecording()) return null
    const stop = action === 'stop' || action === 'pause'
    return <button type="button" className={stop ? 'ns-btn--danger-quiet' : action === 'record' ? 'ns-btn--primary' : undefined}
      aria-label={actions[action] + ' · ' + id} disabled={disabled || (state === 'stopping' && action.startsWith('record'))}
      onClick={() => send({ camera_id: id, action })}>
      <Icon name={stop ? 'stop' : 'play'} size={16}/>{actions[action]}
    </button>
  }
  return <article className="field-camera" id={'tile-' + id} data-stopped={stopped} aria-labelledby={'field-' + id}>
    <div className="field-camera__title">
      <h3 id={'field-' + id}><span>{id}</span>{name}</h3>
      <StatusChip state={!online ? 'off' : state === 'storage_full' || camera.error ? 'critical'
        : recording ? 'ok' : state === 'reconnecting' ? 'warning' : statusFromText(state)}
        label={online ? recorderStates[state] : 'Last known'} />
    </div>
    {!stopped && <div className="field-camera__preview">
      {preview && preview !== failedPreview ?
        <img src={preview} alt={'Latest frame from ' + name} loading="eager" onError={() => setFailedPreview(preview)} />
        : <span><Icon name="nocamera" size={24}/>{!online ? 'Preview offline' : state === 'stopped' ? 'Waiting to record' : 'Preview unavailable'}</span>}
      {camera.last_frame_at && <time dateTime={camera.last_frame_at}>Last frame {time(camera.last_frame_at)}</time>}
    </div>}
    {requested && !!camera.until && <p className="field-cameras__help">Recording requested until {new Date(camera.until * 1000).toLocaleString()}</p>}
    {camera.error && <p className="field-camera__error">{camera.error.replaceAll('_', ' ')}</p>}
    {canOperate && <div className="field-camera__controls">
      <div className="field-cameras__actions">
        {idle ? <>
          {control('record')}
          <details className="field-cameras__more">
            <summary>Analysis options</summary>
            <div className="field-cameras__actions">{control('analyze')}{control('record_analyze')}</div>
          </details>
        </> : <>
          {control(requested ? 'stop' : 'record')}
          {control(analysis.enabled ? 'pause' : 'analyze')}
        </>}
      </div>
    </div>}
    <div className="field-camera__title">
      <strong>Analysis</strong>
      <StatusChip state={!online ? 'off' : analysis.error || worker === 'unavailable' ? 'critical'
        : workerBusy || analysis.worker_message || analysis.state === 'queued' ? 'warning'
        : analysis.state === 'processing' ? 'ok' : statusFromText(analysis.state)}
        label={online ? analysisLabel.charAt(0).toUpperCase() + analysisLabel.slice(1) : 'Last known'} />
    </div>
    <dl className="field-camera__stats">
      <div><dt>Segments</dt><dd>{camera.segments.toLocaleString()}</dd></div>
      <div><dt>Disk free</dt><dd>{size(camera.free_bytes)}</dd></div>
      <div><dt>Capture gaps</dt><dd className={camera.gaps > 0 ? 'field-camera__warning' : ''}>{camera.gaps}</dd></div>
      <div><dt>Queued clips</dt><dd>{analysis.pending}</dd></div>
      <div><dt>Crossings</dt><dd>{analysis.crossings ?? '—'}</dd></div>
      <div><dt>Tracks</dt><dd>{analysis.tracks.toLocaleString()}</dd></div>
    </dl>
    {analysis.movement_kind && <div>
      <strong>{analysis.movement_kind === 'weaving' ? 'Weaving OD pairs' : 'Turning movements'} · {analysis.movements ?? '—'}</strong>
      {quality && <p className="field-cameras__help">{quality.pending_entries} pending · {quality.unmatched_entries} unmatched entries · {quality.unmatched_exits} unmatched exits · {quality.unmapped_routes} unmapped routes</p>}
    </div>}
    {(analysis.latest_live_at || analysis.latest_recovery_at || !!analysis.recovery_pending) &&
      <p className="field-cameras__help">
        {analysis.latest_live_at ? 'Live results through segment starting ' + new Date(analysis.latest_live_at).toLocaleString()
          : analysis.latest_recovery_at ? 'Only recovered results available' : 'Awaiting recovered results'}
        {analysis.latest_recovery_at && <><br/>Latest recovery · {new Date(analysis.latest_recovery_at).toLocaleString()}</>}
        {!!analysis.recovery_pending && <><br/>{analysis.recovery_pending} recovery clips queued</>}
      </p>}
    <dl className="field-camera__classes" aria-label="Latest session vehicle classes">
      {['LV', 'MV', 'HV', 'MC', '3W', 'UNKNOWN'].map(key => <div key={key}><dt>{key === 'UNKNOWN' ? 'Unknown' : key}</dt>
        <dd>{session ? (analysis.counts[key] ?? 0).toLocaleString() : '—'}</dd></div>)}
    </dl>
    {session && analysis.tracks > 0 && analysis.counts.UNKNOWN === analysis.tracks &&
      <p className="field-camera__error" role="status">All tracks in this session are unclassified. Check the camera view and review the footage before using class totals.</p>}
    {online && analysis.worker_message && !analysis.error &&
      <p className="field-cameras__help" role="status">{analysis.worker_message}</p>}
    {analysis.error && <p className="field-camera__error">{analysis.error.replaceAll('_', ' ')}</p>}
    {!!analysis.failed && <p className="field-camera__error">Segments that failed analysis · {analysis.failed}</p>}
    <div className="field-camera__footer">
      <details className="field-cameras__more">
        <summary>Camera details{(workerBusy || worker === 'unavailable') && ' · ' + workerLabel}
          {online && !!analysis.worker_pool_unavailable && <span className="field-camera__warning"> · {analysis.worker_pool_unavailable} unavailable</span>}
        </summary>
        <dl className="field-camera__stats">
          {stopped && camera.last_frame_at && <div><dt>Last frame</dt><dd>{time(camera.last_frame_at)}</dd></div>}
          <div><dt>Recorded</dt><dd>{size(camera.bytes)}</dd></div>
          <div><dt>Last segment</dt><dd>{time(camera.last_segment_at)}</dd></div>
          <div><dt>Restarts</dt><dd>{camera.restarts}</dd></div>
          <div><dt>Video queued</dt><dd>{lag(analysis.backlog_seconds)}</dd></div>
          <div><dt>Oldest clip</dt><dd>{lag(queueAge(analysis))}</dd></div>
          <div><dt>Last clip FPS</dt><dd>{analysis.processing_fps?.toFixed(2) ?? '—'}</dd></div>
          <div><dt>Result delay</dt><dd>{lag(analysis.result_delay_seconds)}</dd></div>
          <div><dt>Frames</dt><dd>{analysis.frames.toLocaleString()}</dd></div>
          <div><dt>UVH samples</dt><dd>{analysis.uvh_samples.toLocaleString()}</dd></div>
        </dl>
        <p className="field-cameras__help">
          <strong>{online ? 'Worker' : 'Last worker'} {analysis.worker_id ?? analysis.worker_mode ?? 'unassigned'}</strong>
          {workerLabel && ' · ' + workerLabel}
          {online && analysis.worker_pool_online != null && analysis.worker_pool_size != null &&
            <><br/>Workers ready · {analysis.worker_pool_online}/{analysis.worker_pool_size}
              {!!analysis.worker_pool_unavailable && <> · {analysis.worker_pool_unavailable} unavailable</>}
              {analysis.worker_processing_fps != null && <> · Worker average {analysis.worker_processing_fps.toFixed(2)} FPS</>}
            </>}
          {profile && ' · ' + profile}
          <br/>{settings}
        </p>
        {online && !!analysis.recovered_segments &&
          <p className="field-cameras__help">Clips replayed by this worker · {analysis.recovered_segments.toLocaleString()}</p>}
        {session && previous && previous !== settings &&
          <p className="field-cameras__help">Latest result · {previous}</p>}
      </details>
      {(!permissions || permissions.includes('export')) && (session || camera.segments > 0 || analysis.pending > 0 || !!analysis.failed) && <a href={path + '/export'} download aria-label={'Download analysis evidence · ' + id}>
        <Icon name="download" size={16}/>Evidence · NDJSON
      </a>}
    </div>
    {!permissions && !requested && camera.segments > 0 && state === 'stopped' &&
      <Closeout path={path} id={id} disabled={disabled || !online} />}
  </article>
}

function QueueNotice({ delays }: { delays: QueueDelays }) {
  const entries = Object.entries(delays)
  const growing = entries.filter(([, row]) => row.overload).map(([id]) => id)
  const waiting = entries.filter(([, row]) => !row.overload).map(([id]) => id)
  const worst = entries.sort(([, a], [, b]) => Number(b.overload) - Number(a.overload) || b.age - a.age)[0]
  if (!worst) return null
  const [camera, { age, result }] = worst
  return <p className="field-cameras__notice">
    <strong role="status">
      {!!growing.length && <>Possible analysis overload on {growing.join(', ')}. The queue has grown. </>}
      {!!waiting.length && <>Analysis behind on {waiting.join(', ')}. </>}
    </strong>
    {camera} · Oldest clip {lag(age)}{result != null && <> · Last result delay {lag(result)}</>}. {queueAdvice}
  </p>
}

export function FieldOverview({ data, stale, disabled, send, permissions, delays = queueDelays(data) }:
  Controls & { data: FieldStatus; stale: boolean; delays?: QueueDelays }) {
  const { cameras, configured, message } = data
  const online = data.online && !stale
  const locked = disabled || !configured || !online
  const unclassified = cameras.some(c => c.segments && c.analysis.session_id && (c.analysis.counts.UNKNOWN ?? 0) > 0)
  const queued = cameras.filter(c => c.analysis.pending > 0)
  const estimate = online ? drainEstimate(queued) : null
  const oldest = queued.every(c => queueAge(c.analysis) != null)
    ? queued.sort((a, b) => (queueAge(b.analysis) ?? 0) - (queueAge(a.analysis) ?? 0))[0] : undefined
  const backlog = queued.length && queued.every(c => c.analysis.backlog_seconds != null)
    ? queued.reduce((seconds, c) => seconds + (c.analysis.backlog_seconds ?? 0), 0) : null
  return <>
    {!!data.archived?.length && <p className="field-cameras__notice" role="status">
      The offline catalog lists recordings for {data.archived.length} {data.archived.length === 1 ? 'camera' : 'cameras'}.
      {permissions && <> <a href="/?workspace=review">Open Review Studio</a> to inspect saved shifts.</>}
    </p>}
    {!configured || !cameras.length ? <div className="field-cameras__setup">
      <Icon name="camera" size={28}/>
      <div><h3>{!configured ? 'No field cameras configured' : online ? 'Waiting for camera status' : 'Field service offline'}</h3>
        {!configured && (permissions ? <>
          <p>Create or open a project to set up cameras.</p>
          <a className="field-cameras__primary" href="/?workspace=projects">Open Projects</a>
        </> :
          <p>Configure up to {fieldCameraIds.length} cameras in <code>data/field/cameras.json</code> and run <strong>Start Field Cameras</strong> in VS Code.</p>)}
        {configured && message && <p>{message}</p>}
      </div>
    </div> : <>
      {!online && <p className="field-cameras__notice" role="status">{stale
        ? 'Last known status. Controls will return when the connection recovers.'
        : 'Field service offline. Showing saved results. ' + (message || (permissions ? '' : 'Run Start Field Cameras in VS Code to restore controls.'))}</p>}
      {online && message && <p className="field-cameras__notice">{message}</p>}
      {online && <QueueNotice delays={delays} />}
      {online && <div className="field-cameras__toolbar">
        <div className="field-cameras__summary">
          <span><strong>{cameras.filter(c => c.state === 'recording').length} / {cameras.length}</strong> recording</span>
          <span><strong>{cameras.filter(c => c.analysis.enabled).length}</strong> analysis enabled</span>
          <span><strong>{cameras.reduce((n, c) => n + c.analysis.pending, 0)}</strong> queued clips</span>
          {backlog != null && <span><strong>{lag(backlog)}</strong> video queued</span>}
          {estimate != null && <span title="Based on recent clips. Excludes new recordings.">
            <strong>~{lag(estimate)}</strong> to process current queue</span>}
          {cameras.some(c => c.analysis.enabled && c.analysis.worker_prepared)
            && <span role="status">Analysis ready for recording</span>}
          {oldest && <span><strong>{lag(queueAge(oldest.analysis))}</strong> oldest · {oldest.camera_id}</span>}
          <span><strong>{cameras.reduce((n, c) => n + c.gaps, 0)}</strong> capture gaps</span>
        </div>
        {cameras.length > 1 && (!permissions || permissions.includes('operate')) && !offlineRecording() &&
          <GroupControls key={JSON.stringify(cameras.map(c => [c.camera_id, c.name]))} cameras={cameras} disabled={locked} send={send}/>}
      </div>}
      <div className="field-cameras__heading">
        <p className="field-cameras__help">Latest session per camera · Provisional counts
          {permissions && unclassified && <> · <a href="/?workspace=review">Review unknown classes</a></>}
        </p>
        {online && cameras.length > 1 && <CameraPerformance cameras={cameras} />}
      </div>
      <div className="field-cameras__grid">
        {cameras.map(camera => <CameraTile key={camera.camera_id} camera={camera} online={online} disabled={locked} send={send} permissions={permissions} />)}
      </div>
    </>}
  </>
}

export function FieldCameras({ permissions }: { permissions?: string[] } = {}) {
  const canOperate = !permissions || permissions.includes('operate')
  const [field, setField] = useState<{ data: FieldStatus; delays: QueueDelays }>()
  const data = field?.data
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [refresh, setRefresh] = useState(0)
  const [scheduling, setScheduling] = useState(false)
  const [pending, setPending] = useState<(Command & { deadline?: number; requestId?: string; targets?: string[] }) | null>(null)
  const submitting = useRef(false)

  useEffect(() => {
    if (pending && !pending.deadline) return
    let disposed = false
    let timer = 0
    let delays: QueueDelays = {}
    const controller = new AbortController()
    async function poll() {
      try {
        const response = await fetch(endpoint, { cache: 'no-store', mode: 'same-origin', redirect: 'error',
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(8000)]) })
        if (!response.ok) throw new Error()
        const status = parseFieldStatus(await response.json())
        if (disposed) return
        if (!status) throw new Error()
        delays = queueDelays(status, delays)
        setField({ data: status, delays })
        setError('')
        if (pending?.deadline) {
          const targets = status.cameras.filter(c => pending.targets?.includes(c.camera_id))
          const checks = targets.map(camera => confirmation(pending, camera))
          if (status.online && targets.length && targets.length === pending.targets?.length && !checks.includes('pending')) {
            setPending(null)
            setNotice(checks.includes('failed') ? 'Recording failed on one or more cameras. Check the camera errors.'
              : checks.includes('waiting') ? 'Recording requested. Some cameras are still waiting for video.'
              : 'Camera settings applied.')
          } else if (!status.online || Date.now() > pending.deadline) {
            setPending(null)
            setNotice('The request could not be confirmed. Check camera status before trying again.')
          }
        }
      } catch {
        if (disposed) return
        delays = {}
        setError('Field camera status is unavailable. Retrying automatically.')
        if (pending?.deadline && Date.now() > pending.deadline) {
          setPending(null)
          setNotice('Check the camera state before trying again.')
        }
      } finally {
        if (!disposed) timer = window.setTimeout(poll, 2000)
      }
    }
    void poll()
    return () => { disposed = true; controller.abort(); window.clearTimeout(timer) }
  }, [pending, refresh])

  async function send(command: Command) {
    if (!canOperate || pending || scheduling || submitting.current || !data?.online || !data.configured || error) return
    submitting.current = true
    setPending(command)
    setNotice('')
    try {
      const response = await fetch(endpoint + '/control', {
        method: 'POST', mode: 'same-origin', redirect: 'error', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(command), signal: AbortSignal.timeout(10000),
      })
      const receipt = await response.json()
      if (response.status === 409) {
        setPending(null)
        setError('Refreshing field status after a rejected request.')
        setNotice(typeof receipt.detail === 'string' ? receipt.detail : 'The field service rejected this request.')
        return
      }
      if (response.status !== 202 || !receipt.accepted || typeof receipt.request_id !== 'string' || !receipt.request_id) throw new Error()
      const targets = data.cameras.filter(c => command.camera_id === 'all' || command.camera_id === c.camera_id).map(c => c.camera_id)
      setPending({ ...command, requestId: receipt.request_id, targets, deadline: Date.now() + 15000 })
    } catch {
      setPending(null)
      setError('Unable to verify the field camera request. Refreshing camera status.')
      setNotice('Check the camera state before trying again. No automatic retry was sent.')
    } finally { submitting.current = false }
  }

  const setupFirst = permissions && data?.configured === false
  const overview = field ? <FieldOverview data={field.data} delays={field.delays} stale={!!error} permissions={permissions}
    disabled={!canOperate || !!pending || scheduling} send={send} /> : !error && <p role="status">Checking field cameras…</p>
  return <section className="field-cameras" aria-label="Field cameras">
    {(!permissions || error) && <div className="field-cameras__heading">
      {!permissions && <h2>Field cameras</h2>}
      <div className="field-cameras__actions">
        {!permissions && data?.configured && <a href="/?workspace=wall"><Icon name="review" size={16}/>Camera wall</a>}
        {error && <button type="button" aria-label="Retry now" disabled={!!pending} onClick={() => setRefresh(n => n + 1)}><Icon name="refresh" size={16}/>Retry now</button>}
      </div>
    </div>}
    {!canOperate && <p role="status">Camera controls are read-only.</p>}
    {error && <p role="alert" className="field-camera__error">{error}</p>}
    {pending ? <p role="status">{actions[pending.action]} · {pending.camera_id === 'all' ? 'all field cameras' : pending.camera_id} · {pending.deadline ? 'Waiting for confirmation…' : 'Sending request…'}</p>
      : notice && <p role="status">{notice}</p>}
    {setupFirst && overview}
    <HsrSurvey request={readField} cameras={data?.cameras.map(row => row.camera_id) ?? []} permissions={permissions}
      disabled={!!pending} setScheduling={setScheduling} />
    {!setupFirst && overview}
  </section>
}
