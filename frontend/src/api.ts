export type HealthStatus = {
  status: string
  detail: string | null
}

export type CameraState = 'stopped' | 'starting' | 'streaming' | 'recovering' | 'error'

export type CameraSnapshot = {
  desired_running: boolean
  state: CameraState
  name: string | null
  width: number | null
  height: number | null
  fps: number | null
  pid: number | null
  restart_count: number
  last_frame_at: string | null
  last_error: string | null
  next_retry_at: string | null
}

export type AnalysisState = 'stopped' | 'starting' | 'waiting' | 'running' | 'recovering' | 'error'
export type ExecutionProvider = 'CPUExecutionProvider' | 'CUDAExecutionProvider' | 'PyTorchCPU' | 'OpenVINOCPU'

export type RuntimeProperties = {
  requested_threads: number
  effective_threads: number | null
  core_type: string | null
  num_streams: number | null
  precision: string | null
}

export type AnalysisStage = 'preprocess' | 'forward' | 'postprocess' | 'tracking' | 'annotate' | 'jpeg' | 'output_queue_wait' | 'speed'

export type SessionCloseStatus = {
  session_id: string | null
  state: 'none' | 'pending' | 'journaled' | 'error'
  error: string | null
}

export type AnalysisSnapshot = {
  session_close?: SessionCloseStatus
  capture_start_blocked?: boolean
  desired_running: boolean
  state: AnalysisState
  pid: number | null
  session_id: string | null
  last_frame_at: string | null
  last_error: string | null
  restart_count: number
  frames_processed: number
  inference_ms: number | null
  inference_fps: number | null
  model: string
  tracker: string
  detection_profile?: 'standard'
  input_size?: 640 | 1280
  input_height?: 384
  review_evidence?: boolean
  // These are optional because an older, already-running API may not yet
  // include provider telemetry until it is restarted.
  runtime_backend?: string | null
  execution_provider?: ExecutionProvider | null
  device?: 'unknown' | 'cpu' | 'cuda:0' | null
  requested_device?: 'cpu' | 'cuda' | null
  fallback_reason?: string | null
  frame_age_ms: number | null
  runtime_properties?: RuntimeProperties | null
  stages_ms?: Partial<Record<AnalysisStage, number | null>> | null
  source_frames_decoded?: number | null
  frames_replaced?: number | null
  decode_age_ms?: number | null
}

export function executionProviderLabel(analysis: AnalysisSnapshot | null | undefined): string {
  if (!analysis) return 'Unknown'
  if (analysis.execution_provider === 'CUDAExecutionProvider') return 'CUDAExecutionProvider active'
  if (analysis.execution_provider === 'PyTorchCPU') return 'PyTorch CPU active'
  if (analysis.execution_provider === 'OpenVINOCPU') return 'OpenVINO CPU active'
  if (analysis.execution_provider === 'CPUExecutionProvider') {
    return analysis.requested_device === 'cuda' || analysis.fallback_reason
      ? 'CPU fallback active'
      : 'CPUExecutionProvider active'
  }
  if (analysis.state === 'starting' || analysis.state === 'waiting') return 'Waiting for worker runtime report'
  if (analysis.requested_device === 'cuda') return 'CUDA requested; active provider unknown'
  return 'Execution provider not reported'
}

export type AnalysisObject = {
  track_id: string
  label: string
  observed?: boolean
  confidence: number
  box: [number, number, number, number]
  confirmed?: boolean
  track_hits?: number
  first_frame_id?: number
  first_seen_at?: string
}

export type AnnotatedFrame = {
  source_time?: { epoch?: string; pts: number; time_base: string; relative_seconds?: number }
  speed?: {
    status: string
    test_only: boolean
    field_accepted: false
    calibration_id?: string | null
    calibration_version?: number | null
    camera_id?: string
    calibration_calculation_sha256?: string
    tracks: Record<string, { speed_kmh: number | null; quality: string; reason: string; measurement_id: string | null }>
    measurements: { measurement_id: string; speed_kmh: number; direction: string }[]
    diagnostics: { reason: string; track_id?: string }[]
  }
  frame_id: number
  session_id: string
  timestamp: string
  // Supervisor receipt time for preview freshness; timestamp remains source/event time.
  received_at?: string
  width: number
  height: number
  inference_ms: number
  inference_fps: number
  objects: AnalysisObject[]
  image_jpeg_base64: string
}

export type LatestAnalysisResponse = {
  status: AnalysisSnapshot
  frame: AnnotatedFrame | null
  unchanged: boolean
}

export type LatestFrameCursor = {
  sessionId: string
  frameId: number
} | null

export type SystemStatus = {
  persistence?: RegistryPersistenceStatus
  remote_capture_active?: boolean
  checked_at: string
  api: HealthStatus
  database: HealthStatus
  relay: HealthStatus
  camera: CameraSnapshot
  analysis: AnalysisSnapshot
  stream: {
    hls_url: string
    ready: boolean
  }
}

export type RegistrySite = {
  id: string
  name: string
  timezone_name: string
}

export type RegistryCamera = {
  id: string
  site_id: string
  site_name: string
  name: string
  media_path: string
  is_enabled: boolean
  is_active: boolean
  can_activate: boolean
}

export type RegistryPersistenceStatus = {
  session_close?: SessionCloseStatus
  capture_start_blocked?: boolean
  status: 'ok' | 'pending' | 'error' | string
  pending: number
  error: string | null
  saved_tracks: number
  saved_by_label: Record<string, number>
  dropped_count?: number
  last_success_at?: string | null
  outbox_pending_bytes?: number
  outbox_disk_bytes?: number
  outbox_payload_limit?: number | null
  outbox_seconds_remaining?: number | null
  outbox_warning?: boolean
  disk_free_bytes?: number | null
  disk_warning?: boolean
  journal_pending?: number | null
  ingress_pending?: number | null
  oldest_pending_age_seconds?: number | null
}

export type RegistryStatus = {
  active_camera_id: string | null
  active_camera: RegistryCamera | null
  can_activate: boolean
  reason: 'no_active_camera' | 'camera_disabled' | 'unsupported_media_path' | 'pipeline_running' | string | null
  pipeline_running: boolean
  persistence: RegistryPersistenceStatus
}

export type RegistryTrack = {
  id: string
  camera_id: string
  session_id: string | null
  source_track_id: number | null
  observed_label: string | null
  started_at: string
  last_seen_at: string | null
  confidence: number
  observation_count: number
  first_frame_id: number | null
  last_frame_id: number | null
  last_box: [number, number, number, number] | null
  end_reason: string | null
}

export type RegistryTrackPage = {
  items: RegistryTrack[]
  next_cursor: string | null
}

const apiBase = (import.meta.env.VITE_API_URL ?? 'http://127.0.0.1:8000').replace(/\/$/, '')

export type SpeedSummary = { sample_count: number; mean_kmh: number | null; p85_kmh: number | null; field_accepted: false; test_only: true }

export async function getSpeedSummary(cameraId: string, sessionId: string, calculation: string, signal: AbortSignal): Promise<SpeedSummary> {
  const params=new URLSearchParams({session_id:sessionId,calculation_sha256:calculation,summary_only:'true'})
  const result=await requestJson<{scope:{camera_id:string;session_id:string;calculation_sha256:string};summary:SpeedSummary}>(
    `/api/cameras/${encodeURIComponent(cameraId)}/speed-measurements?${params}`,{signal,cache:'no-store'})
  if(result.scope?.camera_id!==cameraId || result.scope?.session_id!==sessionId || result.scope?.calculation_sha256!==calculation || result.summary?.field_accepted!==false || result.summary?.test_only!==true) throw new Error('Speed summary scope does not match the current analysis.')
  return result.summary
}
const requestTimeoutMs = 5_000

export class ApiHttpError extends Error {
  readonly status: number
  constructor(status: number, detail: string) {
    super(detail)
    this.name = 'ApiHttpError'
    this.status = status
  }
}

async function requestJson<T>(path: string, init: RequestInit = {}, timeoutMs = requestTimeoutMs): Promise<T> {
  const controller = new AbortController()
  const externalSignal = init.signal
  const abortFromExternal = () => controller.abort(externalSignal?.reason)
  if (externalSignal?.aborted) abortFromExternal()
  else externalSignal?.addEventListener('abort', abortFromExternal, { once: true })

  const timeout = window.setTimeout(() => controller.abort(new DOMException('Request timed out', 'TimeoutError')), timeoutMs)
  try {
    const response = await fetch(`${apiBase}${path}`, {
      ...init,
      signal: controller.signal,
      headers: {
        ...(init.body ? { 'Content-Type': 'application/json' } : {}),
        ...init.headers,
      },
    })
    const body = await response.json().catch(() => null)
    if (!response.ok) {
      const detail = typeof body?.detail === 'string' ? body.detail
        : typeof body?.detail?.message === 'string' ? body.detail.message
          : body?.detail?.code === 'prior_session_close_pending'
            ? 'The prior session is still closing. Wait for its local journal confirmation before starting capture again.'
            : `Request failed (${response.status})`
      throw new ApiHttpError(response.status, detail)
    }
    return body as T
  } finally {
    window.clearTimeout(timeout)
    externalSignal?.removeEventListener('abort', abortFromExternal)
  }
}

export function getSystemStatus(signal?: AbortSignal): Promise<SystemStatus> {
  return requestJson<SystemStatus>('/api/system/status', { signal })
}

export function getRegistrySites(signal?: AbortSignal): Promise<{ items: RegistrySite[] }> {
  return requestJson<{ items: RegistrySite[] }>('/api/sites', { signal })
}

export function createRegistrySite(input: { name: string; timezone_name: string }, signal?: AbortSignal): Promise<{ site: RegistrySite }> {
  return requestJson<{ site: RegistrySite }>('/api/sites', { method: 'POST', body: JSON.stringify(input), signal })
}

export function getRegistryCameras(signal?: AbortSignal): Promise<{ items: RegistryCamera[]; active_camera_id: string | null }> {
  return requestJson<{ items: RegistryCamera[]; active_camera_id: string | null }>('/api/cameras', { signal })
}

export function createRegistryCamera(input: { site_id: string; name: string; media_path: string }, signal?: AbortSignal): Promise<{ camera: RegistryCamera }> {
  return requestJson<{ camera: RegistryCamera }>('/api/cameras', { method: 'POST', body: JSON.stringify(input), signal })
}

export function getRegistryStatus(signal?: AbortSignal): Promise<RegistryStatus> {
  return requestJson<RegistryStatus>('/api/registry/status', { signal })
}

export function activateRegistryCamera(cameraId: string, signal?: AbortSignal): Promise<{ active_camera: RegistryCamera; can_activate: boolean; reason: string | null }> {
  return requestJson<{ active_camera: RegistryCamera; can_activate: boolean; reason: string | null }>(
    `/api/cameras/${encodeURIComponent(cameraId)}/activate`, { method: 'POST', body: '{}', signal }, 15_000,
  )
}

export function getRegistryTracks(cameraId: string, limit = 25, cursor?: string | null, signal?: AbortSignal): Promise<RegistryTrackPage> {
  const query = new URLSearchParams({ camera_id: cameraId, limit: String(limit) })
  if (cursor) query.set('cursor', cursor)
  return requestJson<RegistryTrackPage>(`/api/tracks?${query.toString()}`, { signal })
}

export function getLatestAnalysis(signal?: AbortSignal, cursor: LatestFrameCursor = null): Promise<LatestAnalysisResponse> {
  const query = new URLSearchParams()
  if (cursor) {
    query.set('after_session', cursor.sessionId)
    query.set('after_frame_id', String(cursor.frameId))
  }
  const suffix = cursor ? `?${query.toString()}` : ''
  return requestJson<LatestAnalysisResponse>(`/api/analysis/latest${suffix}`, { signal })
}

export type CameraAction = 'start' | 'stop' | 'restart'

export type LiveClassEstimate = {
  track_id: string
  study_class: 'LV' | 'MV' | 'HV' | 'MC' | 'UNKNOWN' | 'PENDING'
  reason: string
  revision: number
  frame_id: number
  epoch: string
  supporting_views: number
  elapsed_us: number
}

type LiveClassTotals = Record<LiveClassEstimate['study_class'] | 'UNAVAILABLE' | 'total', number>
export type Divider = [number, number, number, number]
export type LiveSettings = { continuity?: boolean; divider?: Divider | null; camera_id?: string; preview_hz?: number | null }
export type MeasurementStatus = 'observed' | 'partial' | 'unconfigured' | 'no_coverage' | 'unavailable'
export type LiveExportReason = 'verification_pending' | 'journal_unavailable' | 'journal_integrity_failed'
  | 'journal_unsealed' | 'journal_incomplete' | 'event_counts_unavailable' | 'frame_mismatch' | 'session_open'
type PictureIssue = 'blackout' | 'whiteout' | 'frozen' | 'obstructed'
export type PictureQuality = {
  state: 'ok' | 'unknown' | PictureIssue
  samples: number
  impaired_ms: number
  truncated: boolean
  intervals: {
    start_utc: string
    impaired_ms: number
    max_gap_ms: number
    issues: (PictureIssue | 'gap')[]
  }[]
}

export type LiveClassRun = {
  session_id: string | null
  camera_id?: string | null
  state: string
  error: string | null
  metrics: Record<string, number>
  picture_quality?: PictureQuality | null
  export_eligible?: boolean
  export_reason?: LiveExportReason | null
  storage?: {
    journaled: number
    pending: number
    dropped: number
    conflicts: number
    error: string | null
  } | null
  counts?: {
    session_id: string
    as_of: string
    measurement_status?: Record<'turns' | 'passages', MeasurementStatus>
    passages: LiveClassTotals
    turns: LiveClassTotals
  } | null
}

export type LiveClassSnapshot = LiveClassRun & {
  enabled: boolean
  continuity: boolean
  preview_hz?: number | null
  divider: Divider | null
  divider_camera_id: string | null
  delta?: boolean
  revision: number
  updates: LiveClassEstimate[]
  last_run?: LiveClassRun | null
}

export function getLiveClasses(signal?: AbortSignal, totalsOnly=false, previous?: LiveClassSnapshot): Promise<LiveClassSnapshot> {
  const query = totalsOnly ? '?totals_only=true' : previous?.session_id && previous.enabled
    ? '?' + new URLSearchParams({after_session: previous.session_id, after_revision: String(previous.revision)}) : ''
  return requestJson('/api/analysis/live-classes'+query, { signal, cache: 'no-store' }, 2_000)
}

export function setLiveClassesEnabled(enabled: boolean, settings?: LiveSettings): Promise<LiveClassSnapshot> {
  return requestJson('/api/analysis/live-classes', { method: 'PUT', body: JSON.stringify({ enabled, ...settings }) })
}

export async function downloadLiveClasses(camera: string, session: string, signal: AbortSignal) {
  const path = '/api/analysis/live-classes/export/' + encodeURIComponent(camera) + '/' + encodeURIComponent(session)
  const response = await fetch(apiBase + path, {signal, cache:'no-store'})
  if (!response.ok || !response.headers.get('content-type')?.startsWith('application/zip')) {
    const problem = await response.json().catch(() => null)
    throw new Error(typeof problem?.detail === 'string' ? problem.detail : 'The provisional export is unavailable. Check the session and retry.')
  }
  const url = URL.createObjectURL(await response.blob())
  if (!signal.aborted) {
    const link = document.createElement('a')
    link.href = url
    link.download = 'provisional-' + session + '.zip'
    link.click()
  }
  window.setTimeout(() => URL.revokeObjectURL(url), 30_000)
}

export function sendCameraAction(action: CameraAction): Promise<CameraSnapshot> {
  return requestJson<CameraSnapshot>(`/api/camera/${action}`, {
    method: 'POST',
    body: '{}',
  }, 15_000)
}

export type PassageLabel = 'car' | 'motorcycle' | 'bus' | 'truck'
export type PassageDirection = 'negative_to_positive' | 'positive_to_negative'
export type CountingLineConfig = {
  algorithm: 'line_crossing_v1'
  anchor: 'bottom_center'
  start: [number, number]
  end: [number, number]
  deadband: number
  stable_observations: number
  max_gap_seconds: number
  timezone_name: string
  positive_label: string
  negative_label: string
  eligible_labels: PassageLabel[]
  repeat_policy: 'every_stable_crossing'
}
export type CountingLine = {
  id: string
  camera_id: string
  name: string
  version: number
  enabled: boolean
  config: CountingLineConfig
  config_sha256: string
}
export type CountingLinesResponse = {
  camera_id: string
  timezone_name: string
  items: CountingLine[]
  configurable: boolean
}
export type CountingLineInput = Pick<CountingLineConfig,
  'start' | 'end' | 'deadband' | 'stable_observations' | 'max_gap_seconds' | 'positive_label' | 'negative_label'> & { name: string }
export type PassageBucket = {
  start: string
  end: string
  local_start: string
  observed_count: number
  directions: Record<PassageDirection, number>
  by_label: Record<PassageLabel, number>
  analysed_frames: number
  coverage: 'none' | 'partial'
}
export type PassageTotals = {
  line: CountingLine
  date: string
  timezone_name: string
  as_of: string
  status: 'no_observations' | 'provisional'
  totals: Record<PassageDirection, number> & { observed_count: number; by_label: Record<PassageLabel, number> }
  intervals_15m: PassageBucket[]
  hourly: PassageBucket[]
  daily: PassageBucket
}

export function getCountingLines(cameraId: string, signal?: AbortSignal): Promise<CountingLinesResponse> {
  return requestJson<CountingLinesResponse>(`/api/cameras/${encodeURIComponent(cameraId)}/counting-lines`, { signal, cache: 'no-store' })
}

export function createCountingLine(cameraId: string, input: CountingLineInput, signal?: AbortSignal): Promise<{ line: CountingLine }> {
  return requestJson<{ line: CountingLine }>(`/api/cameras/${encodeURIComponent(cameraId)}/counting-lines`, {
    method: 'POST', body: JSON.stringify(input), signal,
  })
}

export function setCountingLineEnabled(lineId: string, enabled: boolean, signal?: AbortSignal): Promise<unknown> {
  return requestJson<unknown>(`/api/counting-lines/${encodeURIComponent(lineId)}/enabled`, {
    method: 'POST', body: JSON.stringify({ enabled }), signal,
  })
}

export function getPassageTotals(lineId: string, date: string, signal?: AbortSignal): Promise<PassageTotals> {
  const query = new URLSearchParams({ date })
  return requestJson<PassageTotals>(`/api/counting-lines/${encodeURIComponent(lineId)}/totals?${query.toString()}`, { signal })
}

export type ApproachKey = 'north' | 'east' | 'south' | 'west'
export type TurningRoute = { from_approach: ApproachKey; to_approach: ApproachKey; turn: 'left' | 'through' | 'right' }
export type TurningApproach = { key: ApproachKey; label: string; start: [number, number]; end: [number, number]; enter_direction: PassageDirection }
export type PeakPeriods = Record<'am' | 'pm', { start: string; end: string }>
export type TurningConfigurationInput = {
  name: string
  approaches: TurningApproach[]
  routes: TurningRoute[]
  deadband: number
  stable_observations: number
  max_gap_seconds: number
  max_traversal_seconds: number
  peak_periods: PeakPeriods
  peak_step_minutes: 15 | 60
}
export type TurningConfig = Omit<TurningConfigurationInput, 'name'> & {
  version: 1; algorithm: 'ordered_approaches_v1'; anchor: 'bottom_center'; timezone_name: string
  eligible_labels: PassageLabel[]; repeat_policy: 'every_ordered_pair'; aggregation_time: 'entry'
}
export type TurningConfiguration = {
  id: string; camera_id: string; name: string; version: number; enabled: boolean; config: TurningConfig; config_sha256: string
}
export type TurningConfigurationsResponse = {
  camera_id: string; timezone_name: string; configurable: boolean; items: TurningConfiguration[]
}
export type TurningRouteCount = TurningRoute & { observed_count: number; by_label: Record<PassageLabel, number> }
export type TurningBucket = {
  start: string; end: string; local_start: string; observed_count: number; by_label: Record<PassageLabel, number>
  routes: TurningRouteCount[]; analysed_frames: number; coverage: 'none' | 'partial'
}
export type TurningPeak = {
  period: 'am' | 'pm' | 'site'; status: 'provisional' | 'no_candidate'; window_start: string | null; window_end: string | null
  observed_count: number | null; routes: TurningRouteCount[]; coverage: 'none' | 'partial'; reason: string | null
}
export type TurningTotals = {
  configuration: TurningConfiguration; date: string; timezone_name: string; as_of: string; provisional: true
  aggregation_time: 'entry'; classification: 'generic_unvalidated'; intervals_15m: TurningBucket[]; hourly: TurningBucket[]
  daily: TurningBucket; peaks: Record<'am' | 'pm' | 'site', TurningPeak>
}
export function getTurningConfigurations(cameraId: string, signal?: AbortSignal): Promise<TurningConfigurationsResponse> {
  return requestJson(`/api/cameras/${encodeURIComponent(cameraId)}/turning-configurations`, { signal, cache: 'no-store' })
}
export function createTurningConfiguration(cameraId: string, input: TurningConfigurationInput, signal?: AbortSignal): Promise<{ configuration: TurningConfiguration }> {
  return requestJson(`/api/cameras/${encodeURIComponent(cameraId)}/turning-configurations`, { method: 'POST', body: JSON.stringify(input), signal, cache: 'no-store' })
}
export function setTurningConfigurationEnabled(id: string, enabled: boolean, signal?: AbortSignal): Promise<{ configuration: TurningConfiguration }> {
  return requestJson(`/api/turning-configurations/${encodeURIComponent(id)}/enabled`, { method: 'POST', body: JSON.stringify({ enabled }), signal, cache: 'no-store' })
}
export function getTurningTotals(id: string, date: string, signal?: AbortSignal): Promise<TurningTotals> {
  return requestJson(`/api/turning-configurations/${encodeURIComponent(id)}/totals?${new URLSearchParams({ date })}`, { signal, cache: 'no-store' })
}
