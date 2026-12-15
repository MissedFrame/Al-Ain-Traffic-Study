/** Settled operator-review request fields only. Other service consumers await their freeze. */
export const PROTOTYPE_CLASSES = ['LV', 'MV', 'HV', 'MC'] as const
export type PrototypeClass = typeof PROTOTYPE_CLASSES[number]
export type EntryOrigin = 'operator_entry' | 'automated_walkthrough' | 'synthetic_fixture'
export const AUTOMATED_PROTOTYPE_ACTOR = 'Automated prototype walkthrough'

export type OperatorReviewRequest = {
  schema_version: 1
  operation_id: string
  expected_revision: number
  target_identity_sha256: string
  study_class: PrototypeClass | null
  actor: string
  entry_origin: EntryOrigin
  reason: string
}

type WriteOutcome = 'not_sent' | 'rejected' | 'unknown'

export class PrototypeApiError extends Error {
  constructor(
    message: string,
    readonly status: number | null,
    readonly code: string,
    readonly writeOutcome: WriteOutcome,
  ) {
    super(message)
    this.name = 'PrototypeApiError'
  }
}

export function isObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

export function safeRevision(value: unknown, label = 'Review revision'): number {
  if (typeof value !== 'number' || !Number.isSafeInteger(value) || value < 0) {
    throw new PrototypeApiError(`${label} cannot be represented safely. No write was sent.`, null, 'unsafe_revision', 'not_sent')
  }
  return value
}

function canonicalUuid(value: unknown): value is string {
  return typeof value === 'string' && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(value)
}

/** Do not add timestamps, status, confidence or approval flags to this exact DTO. */
export function operatorReviewRequest(value: unknown): OperatorReviewRequest {
  const fields = ['schema_version', 'operation_id', 'expected_revision', 'target_identity_sha256', 'study_class', 'actor', 'entry_origin', 'reason']
  const invalid = () => new PrototypeApiError('Review details are incomplete or invalid. No write was sent.', null, 'invalid_review_request', 'not_sent')
  if (!isObject(value) || Object.keys(value).length !== fields.length || fields.some((key) => !Object.hasOwn(value, key))) throw invalid()
  if (value.schema_version !== 1 || !canonicalUuid(value.operation_id)
    || typeof value.target_identity_sha256 !== 'string' || !/^[0-9a-f]{64}$/.test(value.target_identity_sha256)
    || (value.study_class !== null && !PROTOTYPE_CLASSES.some((kind) => kind === value.study_class))
    || typeof value.actor !== 'string' || value.actor.trim().length === 0 || Array.from(value.actor).length > 120
    || typeof value.reason !== 'string' || value.reason.trim().length === 0 || Array.from(value.reason).length > 1024
    || typeof value.entry_origin !== 'string' || !['operator_entry', 'automated_walkthrough', 'synthetic_fixture'].includes(value.entry_origin)
    || (value.entry_origin === 'automated_walkthrough' && value.actor !== AUTOMATED_PROTOTYPE_ACTOR)) throw invalid()
  return {
    schema_version: 1,
    operation_id: value.operation_id,
    expected_revision: safeRevision(value.expected_revision),
    target_identity_sha256: value.target_identity_sha256,
    study_class: value.study_class as PrototypeClass | null,
    actor: value.actor,
    entry_origin: value.entry_origin as EntryOrigin,
    reason: value.reason,
  }
}

type PrototypeRequestOptions = {
  method?: 'GET' | 'POST' | 'PUT'
  body?: unknown
  recording?: File
  signal?: AbortSignal
  timeoutMs?: number
}

/** The loopback owner gateway marks its Studio document. The private build has no marker. */
export function isStudioGateway(): boolean {
  return typeof document !== 'undefined'
    && document.querySelector('meta[name="al-ain-studio-gateway"]')?.getAttribute('content') === '1'
}

function studioPath(path: string): string {
  if ((path === '/api/studies' || path.startsWith('/api/studies/')) && isStudioGateway()) {
    return '/api/studio' + path.slice('/api'.length)
  }
  return path
}

/** Same-origin transport; every consumer must supply its own settled response decoder. */
export async function requestPrototypeJson<T>(
  path: string,
  options: PrototypeRequestOptions,
  decode: (value: unknown) => T,
): Promise<T> {
  const method = options.method ?? 'GET'
  const mutation = method !== 'GET'
  const recording = options.recording
  const url = new URL(path, window.location.origin)
  const allowed = url.pathname.startsWith('/api/prototype/') || url.pathname === '/api/studies' || url.pathname.startsWith('/api/studies/')
  if (!path.startsWith('/api/') || url.origin !== window.location.origin
    || !allowed || url.hash || (method === 'GET' && options.body !== undefined)
    || (recording !== undefined && (path !== '/api/prototype/inputs' || method !== 'POST'
      || options.body !== undefined || !isStudioGateway()))) {
    throw new PrototypeApiError('Unsupported prototype request. No write was sent.', null, 'invalid_request_path', 'not_sent')
  }
  const headers: Record<string, string> = { Accept: 'application/json' }
  if (recording !== undefined) {
    let encodedName: string
    try { encodedName = encodeURIComponent(recording.name) }
    catch { throw new PrototypeApiError('This recording name could not be encoded.', null, 'invalid_recording_name', 'not_sent') }
    headers['Content-Type'] = 'video/mp4'
    headers['X-Recording-Name'] = encodedName
  } else if (options.body !== undefined) {
    headers['Content-Type'] = 'application/json'
  }
  url.pathname = studioPath(url.pathname)
  const controller = new AbortController()
  const abort = () => controller.abort(options.signal?.reason)
  if (options.signal?.aborted) abort()
  else options.signal?.addEventListener('abort', abort, { once: true })
  const timeout = window.setTimeout(() => controller.abort(new DOMException('Request timed out', 'TimeoutError')), options.timeoutMs ?? 15_000)
  try {
    const response = await fetch(url, {
      method, body: recording ?? (options.body === undefined ? undefined : JSON.stringify(options.body)),
      signal: controller.signal, credentials: 'same-origin', cache: 'no-store',
      headers, ...(recording === undefined ? {} : { redirect: 'error' as const }),
    })
    const data: unknown = await response.json().catch(() => null)
    if (!response.ok) {
      const rawDetail = isObject(data) ? data.detail : null
      const detail = isObject(rawDetail) ? rawDetail : null
      const code = typeof detail?.code === 'string' ? detail.code : 'prototype_request_failed'
      const rejected = response.status >= 400 && response.status < 500 && response.status !== 408
      throw new PrototypeApiError(`Prototype request failed (${response.status}): ${typeof rawDetail === 'string' ? rawDetail : code}`, response.status, code, mutation && !rejected ? 'unknown' : 'rejected')
    }
    try {
      return decode(data)
    } catch {
      throw new PrototypeApiError(
        mutation ? 'The write response could not be confirmed. Reload saved state before retrying.' : 'The service response could not be confirmed.',
        response.status, 'prototype_response_unconfirmed', mutation ? 'unknown' : 'not_sent',
      )
    }
  } catch (error) {
    if (error instanceof PrototypeApiError) throw error
    throw new PrototypeApiError(
      mutation ? 'The write outcome is unknown. Reload saved state before retrying.' : 'The prototype request did not complete. Refresh to retry.',
      null, controller.signal.aborted ? 'prototype_request_aborted' : 'prototype_response_unconfirmed', mutation ? 'unknown' : 'not_sent',
    )
  } finally {
    window.clearTimeout(timeout)
    options.signal?.removeEventListener('abort', abort)
  }
}

// Frozen consumer interfaces: prototype-integration-annex C14E6C5E.
export type TargetIdentity = { track_id: string; camera_id: string; session_id: string | null; source_track_id: number | null; detector_model_id: string | null }
export type ReviewTarget = TargetIdentity & { target_identity_sha256: string; observed_label: string | null }
export type ReviewEvidence = { version: 1; evidence_id: string; run_id: string; camera_id: string; session_id: string; source_track_id: number; frame_id: number; frame_timestamp_utc: string; utc_basis: 'declared_file_origin'; origin_kind: 'test' | 'recorded'; source_time: { epoch: string; pts: number; time_base_num: number; time_base_den: number }; bbox_normalized: [number,number,number,number]; source_frame_width: number; source_frame_height: number; image_sha256: string; image_bytes: number; image_width: number; image_height: number; image_url: string; test_only: true; field_accepted: false }
export type CohortTarget = ReviewTarget & { evidence: ReviewEvidence | null; evidence_unavailable_reason: string | null }
export type OperatorReview = { schema_version: 1; operation_id: string; track_id: string; review_revision: number; canonical_request_sha256: string; target_identity: TargetIdentity; target_identity_sha256: string; study_class: PrototypeClass | null; status: 'assigned' | 'unresolved'; actor: string; entry_origin: EntryOrigin; reason: string; recorded_at: string; observed_label: string | null; test_only: true; field_accepted: false }
export type ReviewHistory = { target: ReviewTarget; current_review: OperatorReview | null; head_revision: number; items: OperatorReview[]; next_before_revision: number | null }
export type Retention = { mode: 'retained_input_copy'; sha256: string; bytes: number; duration_seconds: number | null; duration_basis: 'measured_metadata' | 'declared' | 'unknown'; manifest_sha256: string }
export type RunState = 'preparing' | 'running' | 'stopping' | 'draining' | 'completed' | 'stopped' | 'failed' | 'interrupted'
type RecordingCompletion = { review: 'preparing' | 'ready' | 'unavailable'; classification: 'pending' | 'exploratory' | 'unavailable' }
type RecordingExecutionProfile = { runtime_backend: 'onnxruntime'; requested_device: 'cuda'; execution_provider: 'CUDAExecutionProvider'; device: 'cuda:0'; use_tf32: 0; runtime_manifest_sha256: string }
export type FileRun = {
  run_id: string; session_id: string; camera_id: string; input_id: string; input_sha256: string; model_id: string; model_sha256: string; config_sha256: string; run_manifest_sha256: string; state: RunState
  processed_frames: number; accepted_frames: number; rejected_frames: number; journal_pending: number | null; drain_state: 'pending' | 'drained' | 'failed' | 'unknown'
  persisted_tracks: number; persisted_passages: number; persisted_turns: number; observed_start: string | null; observed_end: string | null; source_epoch: string | null; first_pts: number | null; time_base_num: number | null; time_base_den: number | null
  origin: string; origin_kind: 'test' | 'recorded'; retention: Retention | null; error_code: string | null; test_only: true; field_accepted: false
  recording_completion?: RecordingCompletion
  recording_execution_profile?: RecordingExecutionProfile
}
export type CatalogInput = { input_id: string; label: string; input_sha256: string; model_id: string; model_sha256: string; origin: string; origin_kind: 'test' | 'recorded'; frame_limit: number | null; config_sha256?: string }
export function isImportedRecording(inputId: unknown): boolean {
  return typeof inputId === 'string' && /^import-[0-9a-f]{32}$/.test(inputId)
}
export type Catalog = { schema_version: 1; config_sha256: string; timezone: string; can_import?: boolean; only_recording?: string; inputs: CatalogInput[] }
export type CohortItem = { target: CohortTarget; current_review: OperatorReview | null; head_revision: number; persisted_passages: number; persisted_turns: number }
export type Cohort = { run_id: string; session_id: string; items: CohortItem[]; next_cursor: string | null }
export type Narrative = { version: 1; methodology: string; findings: string; recommendations: string; actor: string; entry_origin: EntryOrigin }
export type DayPolicy = { schema_version: 1; weekday_iso_days: number[]; weekend_iso_days: number[]; excluded_local_dates: string[] }
export type PrototypeStudy = Record<string, unknown> & { schema_version: 3; study_id: string; revision: number; name: string; site: string; timezone: string; data_kind: 'real' | 'synthetic'; source_selection: { camera_ids: string[]; start: string; end: string }; day_comparison: DayPolicy; narrative: Narrative; prototype_profile: { version: 1; profile: 'review_assisted_prototype'; run_id: string; run_manifest_sha256: string; expected_review_selection_sha256: string | null } }
export type TablePreview = { name: string; columns: string[]; rows: (string | number | boolean | null)[][]; total_rows: number; preview_limit: 100 }
type EvaluationSummary =
  | { coverage_state?: undefined; passages: number; turning_occurrences: number; class_counts: Record<PrototypeClass | 'UNKNOWN', number> }
  | { coverage_state: 'unconfigured'; passages: null; turning_occurrences: null; class_counts: Record<PrototypeClass | 'UNKNOWN', null>; selected_tracks: number; reviewed_tracks: number }
type EvaluationSource = Pick<FileRun, 'run_id' | 'session_id' | 'camera_id' | 'run_manifest_sha256' | 'input_id' | 'input_sha256'>
type EvaluatedFileRun = EvaluationSource & { version: 1 }
export type Evaluation = { schema_version: 1; report_type: 'prototype_evaluation'; study_id: string; revision: number; input_sha256: string; state: 'prototype_draft'; field_acceptance: false; snapshot: Record<string, unknown>; review_selection_sha256: string; narrative_sha256: string; profile: PrototypeStudy['prototype_profile']; run: EvaluatedFileRun; summary: EvaluationSummary; tables: TablePreview[]; turning_diagram_svg: string; limitations: string[]; blockers: string[] }
export type PrototypeManifest = Record<string, unknown> & { schema_version: 2; report_type: 'review_assisted_prototype'; study_id: string; revision: number; input_sha256: string; package_id: string; files: { name: string }[]; prototype_outputs: Record<string, unknown> }
export type PackageJob = { job_id: string; package_id: string; study_id: string; revision: number; input_sha256: string; state: 'queued' | 'running' | 'completed' | 'failed' | 'interrupted'; manifest: PrototypeManifest | null; error: string | null }
export type RunRequest = { operation_id: string; input_id: string; expected_config_sha256: string }
// Recorded-processing observer CC24: accepted frames and durable counts are separate reads.
export type ProcessingFrame = { frame_id: number; timestamp: string; camera_id: string; session_id: string; utc_basis: 'declared_file_origin'; origin_kind: 'test'; test_only: true; field_accepted: false; source_time: { epoch: string; pts: number; time_base_num: number; time_base_den: number }; source_frame_width: number; source_frame_height: number; image_width: number; image_height: number; image_sha256: string; image_bytes: number; image_jpeg_base64: string }
export type ProcessingSnapshot = { schema_version: 1; run_id: string; session_id: string; state: RunState; drain_state: FileRun['drain_state']; accepted_status: { processed_frames: number; accepted_frames: number; rejected_frames: number; journal_pending: number | null }; durable: { persisted_tracks: number; persisted_passages: number; persisted_turns: number; last_frame_id: number | null; session_closed: boolean }; frame: ProcessingFrame | null; frame_unavailable_reason: null | 'awaiting_accepted_frame' | 'not_retained' | 'image_invalid' }

function ensure(condition: unknown, label: string): asserts condition { if (!condition) throw new Error(`Invalid ${label} response`) }
function object(value: unknown): Record<string, unknown> { ensure(isObject(value), 'object'); return value }
function array(value: unknown): unknown[] { ensure(Array.isArray(value), 'array'); return value }
function text(value: unknown): string { ensure(typeof value === 'string', 'text'); return value }
function nullableText(value: unknown): string | null { return value === null ? null : text(value) }
export function isUuid(value: unknown): value is string { return canonicalUuid(value) }
function uuid(value: unknown): string { ensure(canonicalUuid(value), 'UUID'); return value }
function sha(value: unknown): string { ensure(typeof value === 'string' && /^[0-9a-f]{64}$/.test(value), 'SHA256'); return value }
function count(value: unknown): number { return safeRevision(value, 'Count or revision') }
function nullableCount(value: unknown): number | null { return value === null ? null : count(value) }
function utc(value: unknown): string { const s = text(value); ensure(/(?:Z|[+-]\d\d:\d\d)$/.test(s) && Number.isFinite(Date.parse(s)), 'aware time'); return s }
function flags(value: Record<string, unknown>) { ensure(value.test_only === true && value.field_accepted === false, 'prototype flags') }
function origin(value: unknown): EntryOrigin { ensure(value === 'operator_entry' || value === 'automated_walkthrough' || value === 'synthetic_fixture', 'entry origin'); return value }
function targetIdentity(value: unknown): TargetIdentity {
  const v = object(value)
  return { track_id: uuid(v.track_id), camera_id: uuid(v.camera_id), session_id: v.session_id === null ? null : uuid(v.session_id), source_track_id: nullableCount(v.source_track_id), detector_model_id: v.detector_model_id === null ? null : uuid(v.detector_model_id) }
}
function target(value: unknown): ReviewTarget { const v = object(value); return { ...targetIdentity(v), target_identity_sha256: sha(v.target_identity_sha256), observed_label: nullableText(v.observed_label) } }
export function sameReviewTarget(a: ReviewTarget, b: ReviewTarget): boolean {
  return a.track_id === b.track_id && a.camera_id === b.camera_id && a.session_id === b.session_id && a.source_track_id === b.source_track_id && a.detector_model_id === b.detector_model_id && a.target_identity_sha256 === b.target_identity_sha256
}
function evidenceUrl(e: ReviewEvidence, t: ReviewTarget): string {
  return `/api/prototype/runs/${encodeURIComponent(e.run_id)}/tracks/${encodeURIComponent(t.track_id)}/evidence/${e.evidence_id}.jpg`
}
function cohortTarget(value: unknown, r: FileRun): CohortTarget {
  const v = object(value), t = target(v), reason = nullableText(v.evidence_unavailable_reason)
  if (v.evidence === null) { ensure(reason !== null, 'missing evidence reason'); return { ...t, evidence: null, evidence_unavailable_reason: reason } }
  const e = object(v.evidence), s = object(e.source_time); flags(e)
  ensure(e.version === 1 && e.utc_basis === 'declared_file_origin' && (e.origin_kind === 'test' || e.origin_kind === 'recorded') && reason === null, 'review evidence version/basis')
  const box = array(e.bbox_normalized)
  ensure(box.length === 4 && box.every((n) => typeof n === 'number' && Number.isFinite(n) && n >= 0 && n <= 1), 'normalized box')
  const bbox = box as [number,number,number,number]; ensure(bbox[0] < bbox[2] && bbox[1] < bbox[3], 'box extent')
  ensure(typeof s.pts === 'number' && Number.isSafeInteger(s.pts), 'evidence signed PTS')
  const result = { ...e, evidence_id: sha(e.evidence_id), run_id: uuid(e.run_id), camera_id: uuid(e.camera_id), session_id: uuid(e.session_id), source_track_id: count(e.source_track_id), frame_id: count(e.frame_id), frame_timestamp_utc: utc(e.frame_timestamp_utc), source_time: { epoch: text(s.epoch), pts: s.pts, time_base_num: count(s.time_base_num), time_base_den: count(s.time_base_den) }, bbox_normalized: bbox, source_frame_width: count(e.source_frame_width), source_frame_height: count(e.source_frame_height), image_sha256: sha(e.image_sha256), image_bytes: count(e.image_bytes), image_width: count(e.image_width), image_height: count(e.image_height), image_url: text(e.image_url) } as ReviewEvidence
  ensure(result.run_id === r.run_id && result.camera_id === r.camera_id && result.session_id === r.session_id && result.camera_id === t.camera_id && result.session_id === t.session_id && result.source_track_id === t.source_track_id, 'evidence target binding')
  ensure(result.source_frame_width > 0 && result.source_frame_height > 0 && result.image_width > 0 && result.image_height > 0 && result.source_time.time_base_num > 0 && result.source_time.time_base_den > 0 && result.image_bytes > 0 && result.image_bytes <= 1048576, 'evidence bounds')
  ensure(result.image_url === evidenceUrl(result,t), 'same-origin evidence URL')
  return { ...t, evidence: result, evidence_unavailable_reason: null }
}

/** Retrieve only the retained, target-bound JPEG and verify bytes before display. */
export async function fetchReviewImage(e: ReviewEvidence, t: ReviewTarget, runId: string, signal: AbortSignal): Promise<Blob> {
  ensure(e.run_id === runId && e.camera_id === t.camera_id && e.session_id === t.session_id && e.source_track_id === t.source_track_id && e.image_url === evidenceUrl(e,t), 'image identity')
  const controller = new AbortController(), abort = () => controller.abort(signal.reason)
  if (signal.aborted) abort(); else signal.addEventListener('abort',abort,{once:true})
  const timeout = window.setTimeout(() => controller.abort(),15000)
  try {
    const response = await fetch(e.image_url,{signal:controller.signal,credentials:'same-origin',cache:'no-store',redirect:'error'})
    if (!response.ok || response.headers.get('content-type')?.split(';')[0] !== 'image/jpeg' || !response.body) throw new Error('Retained review image is unavailable.')
    const length = response.headers.get('content-length')
    if (length !== null && (!/^\d+$/.test(length) || Number(length) > 1048576)) throw new Error('Review image exceeds its retained bound.')
    const reader = response.body.getReader(), chunks: Uint8Array[] = []; let total = 0
    try { while (true) { const part = await reader.read(); if (part.done) break; total += part.value.byteLength; if (total > 1048576 || total > e.image_bytes) { await reader.cancel(); throw new Error('Review image size does not match retained metadata.') } chunks.push(part.value) } } finally { reader.releaseLock() }
    ensure(total === e.image_bytes, 'retained JPEG length')
    const bytes = new Uint8Array(total); let offset = 0; for (const chunk of chunks) { bytes.set(chunk,offset); offset += chunk.byteLength }
    ensure(bytes[0] === 255 && bytes[1] === 216 && bytes[total-2] === 255 && bytes[total-1] === 217, 'JPEG signature')
    const digest = Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',bytes.buffer))).map((n) => n.toString(16).padStart(2,'0')).join('')
    ensure(digest === e.image_sha256, 'retained JPEG hash')
    return new Blob([bytes.buffer],{type:'image/jpeg'})
  } finally { controller.abort(); window.clearTimeout(timeout); signal.removeEventListener('abort',abort) }
}
function review(value: unknown): OperatorReview {
  const v = object(value); flags(v)
  ensure(v.schema_version === 1 && (v.study_class === null || PROTOTYPE_CLASSES.includes(v.study_class as PrototypeClass)), 'review')
  ensure(v.status === (v.study_class === null ? 'unresolved' : 'assigned'), 'review status')
  const who = text(v.actor), entry = origin(v.entry_origin)
  ensure(entry !== 'automated_walkthrough' || who === AUTOMATED_PROTOTYPE_ACTOR, 'automated actor')
  const result = { ...v, operation_id: uuid(v.operation_id), track_id: uuid(v.track_id), review_revision: count(v.review_revision), canonical_request_sha256: sha(v.canonical_request_sha256), target_identity: targetIdentity(v.target_identity), target_identity_sha256: sha(v.target_identity_sha256), actor: who, entry_origin: entry, reason: text(v.reason), recorded_at: utc(v.recorded_at), observed_label: nullableText(v.observed_label) } as OperatorReview
  ensure(result.review_revision > 0 && result.target_identity.track_id === result.track_id, 'review binding')
  return result
}
function history(value: unknown): ReviewHistory {
  const v = object(value), t = target(v.target), current = v.current_review === null ? null : review(v.current_review), head = count(v.head_revision)
  const items = array(v.items).map(review)
  ensure((current === null ? head === 0 : current.track_id === t.track_id && current.review_revision === head && current.target_identity_sha256 === t.target_identity_sha256) && items.every((r) => r.track_id === t.track_id), 'review head')
  return { target: t, current_review: current, head_revision: head, items, next_before_revision: nullableCount(v.next_before_revision) }
}
function run(value: unknown): FileRun {
  const v = object(value); flags(v)
  ensure(['preparing','running','stopping','draining','completed','stopped','failed','interrupted'].includes(text(v.state)), 'run state')
  ensure(['pending','drained','failed','unknown'].includes(text(v.drain_state)) && (v.origin_kind === 'test' || v.origin_kind === 'recorded'), 'run provenance')
  const result = { ...v, run_id: uuid(v.run_id), session_id: uuid(v.session_id), camera_id: uuid(v.camera_id), input_id: text(v.input_id), input_sha256: sha(v.input_sha256), model_id: uuid(v.model_id), model_sha256: sha(v.model_sha256), config_sha256: sha(v.config_sha256), run_manifest_sha256: sha(v.run_manifest_sha256), origin: utc(v.origin), observed_start: v.observed_start === null ? null : utc(v.observed_start), observed_end: v.observed_end === null ? null : utc(v.observed_end), source_epoch: nullableText(v.source_epoch), error_code: nullableText(v.error_code), journal_pending: nullableCount(v.journal_pending), time_base_num: nullableCount(v.time_base_num), time_base_den: nullableCount(v.time_base_den) } as FileRun
  for (const key of ['processed_frames','accepted_frames','rejected_frames','persisted_tracks','persisted_passages','persisted_turns'] as const) result[key] = count(v[key])
  ensure(v.first_pts === null || (typeof v.first_pts === 'number' && Number.isSafeInteger(v.first_pts)), 'signed PTS'); result.first_pts = v.first_pts as number | null
  if (v.retention !== null) { const r = object(v.retention); ensure(r.mode === 'retained_input_copy' && ['measured_metadata','declared','unknown'].includes(text(r.duration_basis)), 'retention'); ensure(r.duration_seconds === null || (typeof r.duration_seconds === 'number' && Number.isFinite(r.duration_seconds) && r.duration_seconds >= 0), 'duration'); result.retention = { ...r, sha256: sha(r.sha256), bytes: count(r.bytes), manifest_sha256: sha(r.manifest_sha256) } as Retention }
  if(v.recording_completion!==undefined){
    const completion=object(v.recording_completion)
    const {review,classification}=completion
    ensure(isImportedRecording(result.input_id)&&result.drain_state==='drained'
      &&['draining','completed','stopped'].includes(result.state)
      &&(review==='preparing'||review==='ready'||review==='unavailable')
      &&(classification==='pending'||classification==='exploratory'||classification==='unavailable'), 'recording completion')
    result.recording_completion={review,classification}
  }
  if(v.recording_execution_profile!==undefined){
    const execution=object(v.recording_execution_profile)
    const {runtime_backend,requested_device,execution_provider,device,use_tf32}=execution
    ensure(isImportedRecording(result.input_id)&&runtime_backend==='onnxruntime'&&requested_device==='cuda'
      &&execution_provider==='CUDAExecutionProvider'&&device==='cuda:0'&&use_tf32===0, 'recording execution profile')
    result.recording_execution_profile={runtime_backend,requested_device,execution_provider,device,use_tf32,
      runtime_manifest_sha256:sha(execution.runtime_manifest_sha256)}
  }
  return result
}
export function study(value: unknown): PrototypeStudy {
  const v = object(value), p = object(v.prototype_profile), n = object(v.narrative), s = object(v.source_selection), d = object(v.day_comparison)
  ensure(v.schema_version === 3 && p.version === 1 && p.profile === 'review_assisted_prototype' && n.version === 1 && d.schema_version === 1 && (v.data_kind === 'real' || v.data_kind === 'synthetic'), 'prototype study')
  const actor = text(n.actor), entry = origin(n.entry_origin); ensure(entry !== 'automated_walkthrough' || actor === AUTOMATED_PROTOTYPE_ACTOR, 'narrative actor')
  return { ...v, study_id: uuid(v.study_id), revision: count(v.revision), name: text(v.name), site: text(v.site), timezone: text(v.timezone), prototype_profile: { version: 1, profile: 'review_assisted_prototype', run_id: uuid(p.run_id), run_manifest_sha256: sha(p.run_manifest_sha256), expected_review_selection_sha256: p.expected_review_selection_sha256 === null ? null : sha(p.expected_review_selection_sha256) }, narrative: { version: 1, methodology: text(n.methodology), findings: text(n.findings), recommendations: text(n.recommendations), actor, entry_origin: entry }, source_selection: { camera_ids: array(s.camera_ids).map(uuid), start: utc(s.start), end: utc(s.end) }, day_comparison: { schema_version: 1, weekday_iso_days: array(d.weekday_iso_days).map(count), weekend_iso_days: array(d.weekend_iso_days).map(count), excluded_local_dates: array(d.excluded_local_dates).map(text) } } as PrototypeStudy
}
function evaluation(value: unknown, study: PrototypeStudy, source?: EvaluationSource): Evaluation {
  const v = object(value), s = object(v.summary), classes = object(s.class_counts)
  ensure(v.schema_version === 1 && v.report_type === 'prototype_evaluation' && v.state === 'prototype_draft'
    && v.field_acceptance === false && !Object.hasOwn(v, 'speed') && !Object.hasOwn(v, 'live_source'), 'file evaluation profile')
  ensure(v.study_id === study.study_id && v.revision === study.revision, 'evaluation identity')
  const profile = object(v.profile), savedProfile = study.prototype_profile
  ensure(profile.version === savedProfile.version && profile.profile === savedProfile.profile
    && profile.run_id === savedProfile.run_id && profile.run_manifest_sha256 === savedProfile.run_manifest_sha256
    && profile.expected_review_selection_sha256 === savedProfile.expected_review_selection_sha256, 'evaluation study profile')
  const reviewSelection = sha(v.review_selection_sha256)
  ensure(savedProfile.expected_review_selection_sha256 === null
    || reviewSelection === savedProfile.expected_review_selection_sha256, 'saved evaluation review cut')

  const classKeys = [...PROTOTYPE_CLASSES, 'UNKNOWN'] as const
  const incomingRun = object(v.run)
  flags(incomingRun)
  ensure(incomingRun.version === 1 && (incomingRun.state === 'completed' || incomingRun.state === 'stopped')
    && incomingRun.drain_state === 'drained', 'file evaluation run binding')
  sha(incomingRun.final_status_sha256)
  const evaluatedRun: EvaluatedFileRun = {
    ...incomingRun, version: 1, input_id: text(incomingRun.input_id), input_sha256: sha(incomingRun.input_sha256),
    run_id: uuid(incomingRun.run_id), session_id: uuid(incomingRun.session_id), camera_id: uuid(incomingRun.camera_id),
    run_manifest_sha256: sha(incomingRun.run_manifest_sha256),
  }
  const cameras = study.source_selection.camera_ids
  ensure(evaluatedRun.run_id === savedProfile.run_id && evaluatedRun.run_manifest_sha256 === savedProfile.run_manifest_sha256
    && cameras.length === 1 && evaluatedRun.camera_id === cameras[0], 'evaluation run and camera')
  if (source) {
    ensure(evaluatedRun.run_id === source.run_id && evaluatedRun.run_manifest_sha256 === source.run_manifest_sha256
      && evaluatedRun.camera_id === source.camera_id && evaluatedRun.session_id === source.session_id
      && evaluatedRun.input_id === source.input_id && evaluatedRun.input_sha256 === source.input_sha256, 'evaluation source identity')
  }

  let summary: EvaluationSummary
  if (isImportedRecording(evaluatedRun.input_id)) {
    ensure(s.coverage_state === 'unconfigured' && s.passages === null && s.turning_occurrences === null
      && classKeys.every((label) => classes[label] === null), 'unconfigured import movements')
    const selected_tracks = count(s.selected_tracks), reviewed_tracks = count(s.reviewed_tracks)
    ensure(reviewed_tracks <= selected_tracks, 'import track totals')
    summary = { coverage_state: 'unconfigured', passages: null, turning_occurrences: null,
      class_counts: { LV: null, MV: null, HV: null, MC: null, UNKNOWN: null }, selected_tracks, reviewed_tracks }
  } else {
    ensure(s.coverage_state !== 'unconfigured', 'configured source movements')
    const totals = Object.fromEntries(classKeys.map((label) => [label, count(classes[label])])) as Record<PrototypeClass | 'UNKNOWN', number>
    const passages = count(s.passages)
    ensure(Object.values(totals).reduce((sum, n) => sum + n, 0) === passages, 'passage/class conservation')
    summary = { passages, turning_occurrences: count(s.turning_occurrences), class_counts: totals }
  }
  const tables = array(v.tables).map((raw) => { const t = object(raw), name = text(t.name); ensure(!/speed|heading/i.test(name), 'prototype table profile'); const columns = array(t.columns).map(text); const rows = array(t.rows).map((row) => array(row).map((cell) => { ensure(cell === null || typeof cell === 'string' || typeof cell === 'boolean' || (typeof cell === 'number' && Number.isFinite(cell) && (!Number.isInteger(cell) || Number.isSafeInteger(cell))), 'table cell'); return cell as string | number | boolean | null })); ensure(t.preview_limit === 100 && rows.length <= 100 && rows.every((row) => row.length === columns.length), 'preview'); return { name, columns, rows, total_rows: count(t.total_rows), preview_limit: 100 as const } })
  return { ...v, run: evaluatedRun, study_id: uuid(v.study_id), revision: count(v.revision), input_sha256: sha(v.input_sha256), review_selection_sha256: reviewSelection, narrative_sha256: sha(v.narrative_sha256), summary, tables, turning_diagram_svg: text(v.turning_diagram_svg), limitations: array(v.limitations).map(text), blockers: array(v.blockers).map(text) } as Evaluation
}
function manifest(value: unknown): PrototypeManifest {
  const v = object(value); ensure(v.schema_version === 2 && v.report_type === 'review_assisted_prototype' && !Object.hasOwn(v,'six_outputs') && !Object.hasOwn(v,'speed_outputs'), 'manifest profile')
  const files = array(v.files).map((f) => { const name = text(object(f).name); ensure(!/speed|heading/i.test(name) && name.length > 0 && !/[\\/]/.test(name) && name !== '..', 'prototype file'); return { name } })
  return { ...v, study_id: uuid(v.study_id), revision: count(v.revision), input_sha256: sha(v.input_sha256), package_id: uuid(v.package_id), files, prototype_outputs: object(v.prototype_outputs) } as PrototypeManifest
}
function job(value: unknown): PackageJob {
  const v = object(value); ensure(['queued','running','completed','failed','interrupted'].includes(text(v.state)), 'job state')
  const result = { ...v, job_id: uuid(v.job_id), package_id: uuid(v.package_id), study_id: uuid(v.study_id), revision: count(v.revision), input_sha256: sha(v.input_sha256), manifest: v.manifest === null ? null : manifest(v.manifest), error: nullableText(v.error) } as PackageJob
  ensure(result.package_id === result.job_id && (result.state === 'completed') === (result.manifest !== null), 'job completion/package binding')
  if (result.manifest) ensure(result.manifest.study_id === result.study_id && result.manifest.revision === result.revision && result.manifest.input_sha256 === result.input_sha256 && result.manifest.package_id === result.package_id, 'job manifest binding')
  return result
}
const studyPath = (id: string) => `/api/studies/${encodeURIComponent(id)}`
const runPath = (id: string) => `/api/prototype/runs/${encodeURIComponent(id)}`
const get = <T>(path: string, decode: (v: unknown) => T, signal?: AbortSignal) => requestPrototypeJson(path, { signal, timeoutMs: 90_000 }, decode)
const post = <T>(path: string, body: unknown, decode: (v: unknown) => T, signal?: AbortSignal) => requestPrototypeJson(path, { method: 'POST', body, signal, timeoutMs: 90_000 }, decode)

function catalogInput(raw: unknown): CatalogInput {
  const value = object(raw)
  ensure(value.origin_kind === 'test' || value.origin_kind === 'recorded', 'input origin')
  const input_id = text(value.input_id)
  ensure(input_id.length > 0, 'input identity')
  return {
    input_id, label: text(value.label), input_sha256: sha(value.input_sha256),
    model_id: uuid(value.model_id), model_sha256: sha(value.model_sha256),
    origin: utc(value.origin), origin_kind: value.origin_kind, frame_limit: nullableCount(value.frame_limit),
    ...(value.config_sha256 === undefined ? {} : { config_sha256: sha(value.config_sha256) }),
  }
}

function processingJpeg(frame: ProcessingFrame): Uint8Array<ArrayBuffer> {
  const encoded = frame.image_jpeg_base64
  ensure(encoded.length > 0 && encoded.length <= 1398104 && encoded.length % 4 === 0 && /^[A-Za-z0-9+/]+={0,2}$/.test(encoded), 'processing base64 bound')
  const raw = atob(encoded)
  ensure(raw.length === frame.image_bytes && raw.length <= 1048576 && btoa(raw) === encoded, 'processing JPEG length/encoding')
  const bytes = Uint8Array.from(raw, (character) => character.charCodeAt(0)), data = new DataView(bytes.buffer)
  ensure(bytes.length >= 4 && data.getUint16(0) === 0xffd8 && data.getUint16(bytes.length - 2) === 0xffd9, 'processing JPEG signature')
  let offset = 2
  while (offset + 4 <= bytes.length) {
    ensure(data.getUint8(offset++) === 0xff, 'processing JPEG marker')
    while (offset < bytes.length && data.getUint8(offset) === 0xff) offset++
    ensure(offset < bytes.length, 'processing JPEG marker bound')
    const marker = data.getUint8(offset++)
    if (marker === 0xda || marker === 0xd9) break
    if (marker === 0x01 || (marker >= 0xd0 && marker <= 0xd7)) continue
    ensure(offset + 2 <= bytes.length, 'processing JPEG segment')
    const length = data.getUint16(offset)
    ensure(length >= 2 && offset + length <= bytes.length, 'processing JPEG segment bound')
    if ([0xc0,0xc1,0xc2,0xc3,0xc5,0xc6,0xc7,0xc9,0xca,0xcb,0xcd,0xce,0xcf].includes(marker)) {
      ensure(length >= 8 && data.getUint16(offset + 3) === frame.image_height && data.getUint16(offset + 5) === frame.image_width, 'processing JPEG dimensions')
      return bytes
    }
    offset += length
  }
  throw new Error('Processing JPEG dimensions unavailable')
}

function processingSnapshot(value: unknown, runId: string): { snapshot: ProcessingSnapshot; bytes: Uint8Array<ArrayBuffer> | null } {
  const v = object(value), accepted = object(v.accepted_status), durable = object(v.durable)
  ensure(v.schema_version === 1 && v.run_id === runId && ['preparing','running','stopping','draining','completed','stopped','failed','interrupted'].includes(text(v.state)) && ['pending','drained','failed','unknown'].includes(text(v.drain_state)), 'processing identity/state')
  ensure(typeof durable.session_closed === 'boolean', 'processing session closure')
  const reason = v.frame_unavailable_reason
  ensure(reason === null || reason === 'awaiting_accepted_frame' || reason === 'not_retained' || reason === 'image_invalid', 'processing availability')
  const snapshot: ProcessingSnapshot = { schema_version: 1, run_id: uuid(v.run_id), session_id: uuid(v.session_id), state: v.state as RunState, drain_state: v.drain_state as FileRun['drain_state'], accepted_status: { processed_frames: count(accepted.processed_frames), accepted_frames: count(accepted.accepted_frames), rejected_frames: count(accepted.rejected_frames), journal_pending: nullableCount(accepted.journal_pending) }, durable: { persisted_tracks: count(durable.persisted_tracks), persisted_passages: count(durable.persisted_passages), persisted_turns: count(durable.persisted_turns), last_frame_id: nullableCount(durable.last_frame_id), session_closed: durable.session_closed }, frame: null, frame_unavailable_reason: reason }
  if (v.frame === null) {
    ensure(reason !== null && new TextEncoder().encode(JSON.stringify(v)).byteLength <= 65536, 'processing empty-frame metadata')
    return { snapshot, bytes: null }
  }
  const f = object(v.frame), source = object(f.source_time); flags(f)
  ensure(reason === null && f.session_id === snapshot.session_id && f.utc_basis === 'declared_file_origin' && f.origin_kind === 'test', 'processing frame provenance')
  ensure(typeof source.pts === 'number' && Number.isSafeInteger(source.pts), 'processing signed PTS')
  const frame: ProcessingFrame = { frame_id: count(f.frame_id), timestamp: utc(f.timestamp), camera_id: uuid(f.camera_id), session_id: uuid(f.session_id), utc_basis: 'declared_file_origin', origin_kind: 'test', test_only: true, field_accepted: false, source_time: { epoch: text(source.epoch), pts: source.pts, time_base_num: count(source.time_base_num), time_base_den: count(source.time_base_den) }, source_frame_width: count(f.source_frame_width), source_frame_height: count(f.source_frame_height), image_width: count(f.image_width), image_height: count(f.image_height), image_sha256: sha(f.image_sha256), image_bytes: count(f.image_bytes), image_jpeg_base64: text(f.image_jpeg_base64) }
  ensure(frame.source_time.epoch.length > 0 && frame.source_time.time_base_num > 0 && frame.source_time.time_base_den > 0 && frame.source_frame_width > 0 && frame.source_frame_height > 0 && frame.image_width > 0 && frame.image_height > 0 && frame.image_bytes > 0 && frame.image_bytes <= 1048576, 'processing frame bounds')
  ensure(new TextEncoder().encode(JSON.stringify({ ...v, frame: { ...f, image_jpeg_base64: undefined } })).byteLength <= 65536, 'processing metadata bound')
  snapshot.frame = frame
  return { snapshot, bytes: processingJpeg(frame) }
}

async function getProcessingFrame(runId: string, signal?: AbortSignal): Promise<ProcessingSnapshot> {
  const { snapshot, bytes } = await requestPrototypeJson(runPath(runId) + '/processing-frame', { signal, timeoutMs: 15000 }, (value) => processingSnapshot(value, runId))
  if (bytes && snapshot.frame) {
    const digest = Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', bytes.buffer))).map((n) => n.toString(16).padStart(2,'0')).join('')
    ensure(digest === snapshot.frame.image_sha256, 'processing JPEG hash')
  }
  if (signal?.aborted) throw new DOMException('Processing observation cancelled', 'AbortError')
  return snapshot
}

export const api = {
  processingFrame: getProcessingFrame,
  catalog: (signal?: AbortSignal) => requestPrototypeJson('/api/prototype/catalog', {signal}, (raw): Catalog => {
    const value = object(raw)
    ensure(value.schema_version === 1, 'catalog')
    ensure(value.can_import === undefined || typeof value.can_import === 'boolean', 'recording import availability')
    const inputs = array(value.inputs).map(catalogInput)
    const onlyRecording = value.only_recording === undefined ? undefined : text(value.only_recording)
    if (onlyRecording !== undefined) ensure(inputs.length === 1 && inputs[0]?.input_id === onlyRecording, 'single recording profile')
    return { schema_version: 1, config_sha256: sha(value.config_sha256), timezone: text(value.timezone),
      ...(value.can_import === undefined ? {} : { can_import: value.can_import }),
      ...(onlyRecording === undefined ? {} : { only_recording: onlyRecording }), inputs }
  }),
  importRecording: (recording: File, signal?: AbortSignal) =>
    requestPrototypeJson('/api/prototype/inputs', { method: 'POST', recording, signal, timeoutMs: 32 * 60_000 },
      (raw) => {
        const input = catalogInput(object(raw).input)
        ensure(isImportedRecording(input.input_id) && input.origin_kind === 'test' && input.config_sha256 !== undefined,
          'recording import receipt')
        return input
      }),
  runs: (signal?: AbortSignal, cursor?: string) => requestPrototypeJson('/api/prototype/runs' +
    (cursor ? '?cursor=' + uuid(cursor) : ''), {signal}, (raw) => {
      const page = object(raw), items = array(page.items).map(run)
      const next = page.next_cursor == null ? null : uuid(page.next_cursor)
      ensure(next === null || (next !== cursor && items.at(-1)?.run_id === next), 'saved runs cursor')
      return {items, next_cursor: next}
    }),
  run: (id: string, signal?: AbortSignal) => get(runPath(id), (v) => { const r = run(object(v).run); ensure(r.run_id === id, 'run identity'); return r }, signal),
  start: (request: RunRequest, signal?: AbortSignal) => post('/api/prototype/runs', request, (v) => { const r = run(object(v).run); ensure(r.input_id === request.input_id && r.config_sha256 === request.expected_config_sha256, 'accepted run'); return r }, signal),
  stop: (id: string, signal?: AbortSignal) => post(runPath(id) + '/stop', {}, (v) => { const r = run(object(v).run); ensure(r.run_id === id, 'stopped run'); return r }, signal),
  cohort: (r: FileRun, cursor: string | null, signal?: AbortSignal, limit = 25) => get(runPath(r.run_id) + '/tracks?' + new URLSearchParams({ limit: String(limit), ...(cursor ? { cursor } : {}) }), (raw): Cohort => { const v = object(raw); ensure(v.run_id === r.run_id && v.session_id === r.session_id, 'cohort identity'); return { run_id: r.run_id, session_id: r.session_id, next_cursor: nullableText(v.next_cursor), items: array(v.items).map((item) => { const i = object(item), t = cohortTarget(i.target,r), current = i.current_review === null ? null : review(i.current_review); ensure(t.camera_id === r.camera_id && t.session_id === r.session_id && (!current || current.track_id === t.track_id), 'cohort target'); return { target: t, current_review: current, head_revision: count(i.head_revision), persisted_passages: count(i.persisted_passages), persisted_turns: count(i.persisted_turns) } }) } }, signal),
  review: (runId: string, trackId: string, signal?: AbortSignal) => get(`/api/prototype/tracks/${encodeURIComponent(trackId)}/reviews?` + new URLSearchParams({ run_id: runId }), (v) => { const h = history(v); ensure(h.target.track_id === trackId, 'target identity'); return h }, signal),
  assign: (runId: string, trackId: string, request: OperatorReviewRequest, signal?: AbortSignal) => post(`/api/prototype/tracks/${encodeURIComponent(trackId)}/reviews?` + new URLSearchParams({ run_id: runId }), operatorReviewRequest(request), (raw) => { const v = object(raw), r = review(v.review); ensure(r.track_id === trackId && r.operation_id === request.operation_id && r.target_identity_sha256 === request.target_identity_sha256 && typeof v.reattached === 'boolean', 'saved review'); return { review: r, reattached: v.reattached as boolean, head_revision: count(v.head_revision) } }, signal),
  studies: (signal?: AbortSignal) => requestPrototypeJson('/api/studies', {signal}, (v) => array(object(v).items).map(study)),
  study: (id: string, signal?: AbortSignal) => get(studyPath(id), (v) => { const s = study(object(v).study); ensure(s.study_id === id, 'study identity'); return s }, signal),
  create: (doc: PrototypeStudy, signal?: AbortSignal) => post('/api/studies', doc, (v) => { const s = study(object(v).study); ensure(s.study_id === doc.study_id, 'created study'); return s }, signal),
  save: (doc: PrototypeStudy, signal?: AbortSignal) => requestPrototypeJson(studyPath(doc.study_id), { method: 'PUT', body: { expected_revision: doc.revision, study: doc }, signal, timeoutMs: 90_000 }, (v) => { const s = study(object(v).study); ensure(s.study_id === doc.study_id && s.revision === doc.revision + 1, 'saved study revision'); return s }),
  evaluate: (s: PrototypeStudy, signal?: AbortSignal, source?: EvaluationSource) =>
    post(studyPath(s.study_id) + '/evaluate', {}, (v) => evaluation(object(v).evaluation, s, source), signal),
  package: (s: PrototypeStudy, jobId: string, signal?: AbortSignal) => post(studyPath(s.study_id) + '/package-jobs', { expected_revision: s.revision, job_id: jobId }, (v) => { const j = job(object(v).job); ensure(j.study_id === s.study_id && j.job_id === jobId && j.revision === s.revision, 'package job identity'); return j }, signal),
  job: (studyId: string, jobId: string, signal?: AbortSignal, expected?: { revision: number; inputSha256?: string }) =>
    get(studyPath(studyId) + '/package-jobs/' + encodeURIComponent(jobId), (v) => {
      const j = job(object(v).job)
      ensure(j.study_id === studyId && j.job_id === jobId, 'job identity')
      if (expected) ensure(j.revision === expected.revision
        && (expected.inputSha256 === undefined || j.input_sha256 === expected.inputSha256), 'job revision and input')
      return j
    }, signal),
}
export function packageFileUrl(m: PrototypeManifest, name: string): string {
  if (!m.files.some((f) => f.name === name)) throw new Error('File is not in the retained package inventory')
  return studioPath(studyPath(m.study_id)) + '/files/' + encodeURIComponent(m.package_id) + '/' + encodeURIComponent(name)
}
