import { AUTOMATED_PROTOTYPE_ACTOR, isObject, isUuid, PROTOTYPE_CLASSES, PrototypeApiError, requestPrototypeJson } from './prototypeApi'
import type { CohortItem, CohortTarget, Evaluation, OperatorReview, PrototypeStudy, ReviewEvidence, ReviewTarget, TargetIdentity } from './prototypeApi'
import type { ReviewSummary } from './reviewStudioApi'

export type CaptureOrigin = 'browser_video' | 'automated_fixture'
export type ExpectedLiveOwner = { run_id: string; source_epoch: string }
export type StartRequest = { schema_version: 1; operation_id: string; source_epoch: string; source_width: number; source_height: number; capture_origin: CaptureOrigin; source_label: string }
export type LeaseRequest = { schema_version: 1; source_epoch: string }
export type StopRequest = { schema_version: 1; operation_id: string; reason: 'user_stop' | 'camera_lost' | 'page_closed' }
export type LiveIdentity = { run_id: string; segment_run_id: string; camera_id: string; session_id: string; source_epoch: string; segment_revision: number; capture_origin: CaptureOrigin; geometry_sha256: string | null }
export type LiveFrameRequest = { schema_version: 1; run_id: string; segment_run_id: string; session_id: string; source_epoch: string; segment_revision: number; sequence: number; browser_media_time: number; source_width: number; source_height: number; width: number; height: number; input_sha256: string; image_jpeg_base64: string }
export type LiveTrackingObject = { track_id: string; label: string; confidence: number; box: [number, number, number, number]; confirmed: boolean; observed?: boolean; track_hits: number; first_frame_id: number; first_seen_at: string }
export type LiveAnalyzedFrame = { type: 'frame'; session_id: string; frame_id: number; timestamp: string; width: number; height: number; inference_ms: number; inference_fps: number; image_jpeg_base64: string; objects: LiveTrackingObject[]; tracking: { algorithm: 'motion_v1' | 'motion_v2'; min_hits: number; max_lost_seconds: number; ended_ids: string[] } }
export type LiveFrameResult = { schema_version: 1; identity: LiveIdentity; sequence: number; request_sha256: string; input_sha256: string; frame_id: number; server_received_utc: string; clock_basis: 'server_receive_utc'; browser_media_time: number; reattached: boolean; image_width: number; image_height: number; image_sha256: string; frame: LiveAnalyzedFrame }
export type LiveSegmentState = { segment_run_id: string; camera_id: string; session_id: string; geometry_revision: number; geometry_sha256: string | null; counts_state: 'setup_required' | 'configured'; accepted_frames: number; journal_pending: number | null; durable_last_frame_id: number | null; persisted_tracks: number; passages: number | null; turns: number | null; left: number | null; through: number | null; right: number | null }
export type LiveRunView = { schema_version: 1; run_id: string; start_operation_id: string; source_epoch: string; capture_origin: CaptureOrigin; state: 'preparing' | 'tracking' | 'applying_geometry' | 'stopping' | 'stopped' | 'expired' | 'failed'; lease_seconds_remaining: number; segment: LiveSegmentState | null; drain_state: 'pending' | 'drained' | 'failed' | 'unknown'; last_receipt: { sequence: number; request_sha256: string; input_sha256: string; frame_id: number } | null; error_code: string | null; test_only: true; field_accepted: false }
export type LiveFrameAck = { request: Omit<LiveFrameRequest, 'image_jpeg_base64'>; result: LiveFrameResult; ingress: { accepted: boolean; journal_pending: number | null }; run: LiveRunView }
export type Point = [number, number]
export type CountingLineConfig = { algorithm: 'line_crossing_v1'; anchor: 'bottom_center'; start: Point; end: Point; deadband: number; stable_observations: number; max_gap_seconds: number; timezone_name: string; positive_label: string; negative_label: string; eligible_labels: string[]; repeat_policy: 'every_stable_crossing' }
export type ApproachKey = 'north' | 'east' | 'south' | 'west'
export type TurningApproach = { key: ApproachKey; label: string; start: Point; end: Point; enter_direction: 'negative_to_positive' | 'positive_to_negative' }
export type TurningRoute = { from_approach: ApproachKey; to_approach: ApproachKey; turn: 'left' | 'through' | 'right' }
export type TurningConfig = { version: 1; algorithm: 'ordered_approaches_v1'; anchor: 'bottom_center'; timezone_name: string; deadband: number; stable_observations: number; max_gap_seconds: number; max_traversal_seconds: number; eligible_labels: string[]; repeat_policy: 'every_ordered_pair'; aggregation_time: 'entry'; approaches: TurningApproach[]; routes: TurningRoute[]; peak_periods: { am: { start: string; end: string }; pm: { start: string; end: string } }; peak_step_minutes: 15 | 60 }
export type GeometryRequest = { schema_version: 1; operation_id: string; expected_segment_revision: number; source_epoch: string; source_width: number; source_height: number; counting_config: CountingLineConfig; turning_config: TurningConfig }
export type GeometryAck = { schema_version: 1; operation_id: string; run_id: string; source_epoch: string; previous_segment_run_id: string; segment_run_id: string; camera_id: string; session_id: string; geometry_revision: number; geometry_sha256: string; effective_after_sequence: number; geometry_effective_frame_id: 1; reattached: boolean }
export type ClosedLiveRunBinding = { version: 2; source_kind: 'browser_live'; capture_origin: CaptureOrigin; run_id: string; run_manifest_sha256: string; final_status_sha256: string; camera_id: string; session_id: string; model_id: string; model_sha256: string; config_sha256: string; geometry_revision: number; geometry_sha256: string; geometry_effective_frame_id: number; source_epoch: string; clock_basis: 'server_receive_utc'; source_manifest_sha256: string; observed_start: string | null; observed_end: string | null; processed_frames: number; accepted_frames: number; rejected_frames: number; persisted_passages: number; persisted_turns: number; state: 'completed' | 'stopped'; drain_state: 'drained'; retention: null; test_only: true; field_accepted: false }
export type ClosedSegmentsPage = { schema_version: 1; items: ClosedLiveRunBinding[]; next_cursor: string | null }
export type LiveReviewEvidenceV2 = Omit<ReviewEvidence, 'version' | 'utc_basis' | 'origin_kind' | 'source_time'> & { version: 2; clock_basis: 'server_receive_utc'; capture_origin: CaptureOrigin; browser_media_time: number; source_epoch: string; geometry_revision: number; geometry_sha256: string }
export type LiveReviewEvidence = LiveReviewEvidenceV2
export type LiveCohortTarget = Omit<CohortTarget, 'evidence'> & { evidence: LiveReviewEvidenceV2 | null }
export type LiveCohort = { run_id: string; session_id: string; items: (Omit<CohortItem, 'target'> & { target: LiveCohortTarget })[]; next_cursor: string | null }
export type LiveSourceProvenance = { schema_version: 1; source_kind: 'browser_live'; capture_origin: CaptureOrigin; clock_basis: 'server_receive_utc'; source_epoch: string; source_manifest_sha256: string; geometry_revision: number; geometry_sha256: string; geometry_effective_frame_id: number; config_sha256: string; time_scope: 'partial_server_receive_operational_evidence'; physical_capture_utc_verified: false; native_pts_available: false; retained_recording_available: false }
export type LiveEvaluation = Omit<Evaluation, 'run'> & { run: ClosedLiveRunBinding; live_source: LiveSourceProvenance }

const MAX_IMAGE = 1048576
const FRAME_FIELDS = ['schema_version', 'run_id', 'segment_run_id', 'session_id', 'source_epoch', 'segment_revision', 'sequence', 'browser_media_time', 'source_width', 'source_height', 'width', 'height', 'input_sha256', 'image_jpeg_base64']
const ECHO_FIELDS = FRAME_FIELDS.filter((key) => key !== 'image_jpeg_base64')
const ORIGINS = ['browser_video', 'automated_fixture'] as const
const APPROACHES = ['north', 'east', 'south', 'west'] as const
const VEHICLES = ['car', 'motorcycle', 'bus', 'truck']
function check(value: unknown, label: string): asserts value { if (!value) throw new Error(`Invalid live ${label}.`) }
function object(value: unknown): Record<string, unknown> { check(isObject(value), 'object'); return value }
function keys(value: Record<string, unknown>, fields: readonly string[]) { check(Object.keys(value).length === fields.length && fields.every((key) => Object.hasOwn(value, key)), 'fields') }
function text(value: unknown): string { check(typeof value === 'string', 'text'); return value }
function uuid(value: unknown): string { check(isUuid(value), 'UUID'); return value }
function hash(value: unknown): string { check(typeof value === 'string' && /^[0-9a-f]{64}$/.test(value), 'SHA256'); return value }
function integer(value: unknown, min = 0, max = Number.MAX_SAFE_INTEGER): number { check(typeof value === 'number' && Number.isSafeInteger(value) && value >= min && value <= max, 'integer'); return value }
function finite(value: unknown, min = 0, max = Infinity): number { check(typeof value === 'number' && Number.isFinite(value) && value >= min && value <= max, 'number'); return value }
function bool(value: unknown): boolean { check(typeof value === 'boolean', 'boolean'); return value }
function list(value: unknown, max: number): unknown[] { check(Array.isArray(value) && value.length <= max, 'array bound'); return value }
function nullableCount(value: unknown): number | null { return value === null ? null : integer(value) }
function nullableText(value: unknown): string | null { return value === null ? null : text(value) }
function utc(value: unknown): string { const v = text(value), parsed = Date.parse(v); check(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)$/.test(v) && Number.isFinite(parsed) && new Date(parsed).toISOString().slice(0, 19) === v.slice(0, 19), 'receive UTC'); return v }
function origin(value: unknown): CaptureOrigin { check(ORIGINS.some((v) => v === value), 'capture origin'); return value as CaptureOrigin }
function flags(v: Record<string, unknown>) { check(v.test_only === true && v.field_accepted === false, 'test provenance') }
function sum(values: number[]): number { const n = values.reduce((a, b) => a + b, 0); return integer(n) }
function bound(value: unknown, max: number) { check(new TextEncoder().encode(JSON.stringify(value)).byteLength <= max, 'byte bound') }
function noFileClock(v: Record<string, unknown>) { for (const key of ['input_id', 'input_sha256', 'origin', 'origin_kind', 'first_pts', 'time_base_num', 'time_base_den', 'source_time', 'observation_anchor', 'utc_basis']) check(!Object.hasOwn(v, key), 'source-specific binding') }
function prepare<T>(fn: () => T): T { try { return fn() } catch (e) { if (e instanceof PrototypeApiError) throw e; throw new PrototypeApiError(e instanceof Error ? e.message : 'Invalid live request.', null, 'invalid_live_request', 'not_sent') } }
function expectedOwner(value: ExpectedLiveOwner): ExpectedLiveOwner { return { run_id: uuid(value.run_id), source_epoch: uuid(value.source_epoch) } }
function ownerPath(id: string) { return `/api/prototype/live-runs/${encodeURIComponent(uuid(id))}` }
function segmentPath(id: string) { return `/api/prototype/live-segments/${encodeURIComponent(uuid(id))}` }
function clone<T>(v: T): T { return JSON.parse(JSON.stringify(v)) as T }
function shape(width: unknown, height: unknown, max: number, pixels: number): [number, number] { const w = integer(width, 1, max), h = integer(height, 1, max); check(w * h <= pixels, 'image plane'); return [w, h] }

function identity(value: unknown): LiveIdentity {
  const v = object(value)
  const revision = integer(v.segment_revision), geometry = v.geometry_sha256 === null ? null : hash(v.geometry_sha256)
  check(revision === 0 ? geometry === null : geometry !== null, 'geometry identity')
  return { run_id: uuid(v.run_id), segment_run_id: uuid(v.segment_run_id), camera_id: uuid(v.camera_id), session_id: uuid(v.session_id), source_epoch: uuid(v.source_epoch), segment_revision: revision, capture_origin: origin(v.capture_origin), geometry_sha256: geometry }
}
function segmentState(value: unknown): LiveSegmentState {
  const v = object(value), revision = integer(v.geometry_revision), geometry = v.geometry_sha256 === null ? null : hash(v.geometry_sha256)
  const counts: [number | null, number | null, number | null, number | null, number | null] = [nullableCount(v.passages), nullableCount(v.turns), nullableCount(v.left), nullableCount(v.through), nullableCount(v.right)]
  check(revision === 0 ? geometry === null && v.counts_state === 'setup_required' && counts.every((n) => n === null) : geometry !== null && v.counts_state === 'configured' && counts.every((n) => n !== null), 'configured counts')
  if (revision > 0) check(counts[1] === sum([counts[2]!, counts[3]!, counts[4]!]), 'turn conservation')
  return { segment_run_id: uuid(v.segment_run_id), camera_id: uuid(v.camera_id), session_id: uuid(v.session_id), geometry_revision: revision, geometry_sha256: geometry, counts_state: v.counts_state as LiveSegmentState['counts_state'], accepted_frames: integer(v.accepted_frames), journal_pending: nullableCount(v.journal_pending), durable_last_frame_id: nullableCount(v.durable_last_frame_id), persisted_tracks: integer(v.persisted_tracks), passages: counts[0], turns: counts[1], left: counts[2], through: counts[3], right: counts[4] }
}
function runView(value: unknown, expected?: ExpectedLiveOwner): LiveRunView {
  const v = object(value); flags(v); noFileClock(v)
  check(v.schema_version === 1 && ['preparing', 'tracking', 'applying_geometry', 'stopping', 'stopped', 'expired', 'failed'].includes(text(v.state)) && ['pending', 'drained', 'failed', 'unknown'].includes(text(v.drain_state)), 'owner state')
  const id = uuid(v.run_id), epoch = uuid(v.source_epoch)
  if (expected) check(id === expected.run_id && epoch === expected.source_epoch, 'expected owner/epoch')
  const receipt = v.last_receipt === null ? null : object(v.last_receipt)
  return { schema_version: 1, run_id: id, start_operation_id: uuid(v.start_operation_id), source_epoch: epoch, capture_origin: origin(v.capture_origin), state: v.state as LiveRunView['state'], lease_seconds_remaining: finite(v.lease_seconds_remaining, 0, 30), segment: v.segment === null ? null : segmentState(v.segment), drain_state: v.drain_state as LiveRunView['drain_state'], last_receipt: receipt === null ? null : { sequence: integer(receipt.sequence, 1), request_sha256: hash(receipt.request_sha256), input_sha256: hash(receipt.input_sha256), frame_id: integer(receipt.frame_id, 1) }, error_code: nullableText(v.error_code), test_only: true, field_accepted: false }
}

/** Bounded header inspection before image decode/display. Pixel decoding remains the browser's job. */
function jpeg(data: Uint8Array): { width: number; height: number } {
  check(data.length >= 4 && data.length <= MAX_IMAGE && data[0] === 255 && data[1] === 216 && data[data.length - 2] === 255 && data[data.length - 1] === 217, 'JPEG signature/size')
  let p = 2, dimensions: { width: number; height: number } | null = null
  while (p < data.length - 2) {
    check(data[p] === 255, 'JPEG marker'); while (data[p] === 255) p++
    const marker = data[p++]; check(marker !== undefined && ![0, 216, 217].includes(marker), 'JPEG marker')
    if (marker === 1 || marker >= 208 && marker <= 215) continue
    check(p + 2 <= data.length, 'JPEG segment'); const size = data[p]! * 256 + data[p + 1]!
    check(size >= 2 && p + size <= data.length - 2, 'JPEG segment bound')
    check(marker !== 225 && !(marker === 238 && String.fromCharCode(...data.slice(p + 2, p + 7)) === 'Adobe'), 'JPEG orientation')
    if ([192, 193, 194].includes(marker)) {
      const components = data[p + 7]!
      check(dimensions === null && size >= 8 && data[p + 2] === 8 && [1, 3].includes(components) && size === 8 + 3 * components, 'JPEG frame')
      const [width, height] = shape(data[p + 5]! * 256 + data[p + 6]!, data[p + 3]! * 256 + data[p + 4]!, 1280, 1638400)
      dimensions = { width, height }
    } else check(!(marker >= 192 && marker <= 207 && ![196, 200, 204].includes(marker)), 'JPEG coding')
    if (marker === 218) { check(dimensions !== null && size >= 6, 'JPEG scan'); return dimensions }
    p += size
  }
  throw new Error('Invalid live JPEG dimensions.')
}
function base64(value: unknown): Uint8Array {
  const encoded = text(value); check(encoded.length <= 4 * Math.ceil(MAX_IMAGE / 3), 'JPEG base64 bound')
  const raw = atob(encoded); check(btoa(raw) === encoded && raw.length <= MAX_IMAGE, 'canonical JPEG base64')
  return Uint8Array.from(raw, (c) => c.charCodeAt(0))
}
async function digest(data: Uint8Array): Promise<string> { return Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', new Uint8Array(data).buffer))).map((n) => n.toString(16).padStart(2, '0')).join('') }
async function verifyImage(data: Uint8Array, width: number, height: number, sha: string) { const d = jpeg(data); check(d.width === width && d.height === height && await digest(data) === sha, 'JPEG dimensions/hash') }
function frameRequest(value: LiveFrameRequest): LiveFrameRequest {
  const v = object(value); keys(v, FRAME_FIELDS); check(v.schema_version === 1, 'frame schema')
  const [sw, sh] = shape(v.source_width, v.source_height, 4096, 8388608), [w, h] = shape(v.width, v.height, 1280, 1638400)
  check(sw * h === sh * w, 'uncropped source aspect')
  const result: LiveFrameRequest = { schema_version: 1, run_id: uuid(v.run_id), segment_run_id: uuid(v.segment_run_id), session_id: uuid(v.session_id), source_epoch: uuid(v.source_epoch), segment_revision: integer(v.segment_revision), sequence: integer(v.sequence, 1), browser_media_time: finite(v.browser_media_time), source_width: sw, source_height: sh, width: w, height: h, input_sha256: hash(v.input_sha256), image_jpeg_base64: text(v.image_jpeg_base64) }
  bound(result, 2 * 1024 * 1024); jpeg(base64(result.image_jpeg_base64)); return result
}
function trackId(value: unknown, session: string): string { const id = text(value), suffix = id.slice(session.length + 1); check(id.startsWith(session + ':') && /^[1-9][0-9]{0,18}$/.test(suffix) && BigInt(suffix) < 2n ** 63n, 'tracking identity'); return id }
function box(value: unknown): [number, number, number, number] { const raw = list(value, 4); check(raw.length === 4, 'box length'); const b: [number, number, number, number] = [finite(raw[0], 0, 1), finite(raw[1], 0, 1), finite(raw[2], 0, 1), finite(raw[3], 0, 1)]; check(b[0] <= b[2] && b[1] <= b[3], 'box'); return b }
function analyzedFrame(value: unknown, id: LiveIdentity, request: LiveFrameRequest, frameId: number, timestamp: string): LiveAnalyzedFrame {
  const v = object(value), tracking = object(v.tracking)
  check(v.type === 'frame' && v.session_id === id.session_id && v.frame_id === frameId && v.timestamp === timestamp && v.width === request.width && v.height === request.height && (v.source_time === undefined || v.source_time === null) && !Object.hasOwn(v, 'observation_anchor'), 'processed frame binding')
  if (v.speed !== undefined && v.speed !== null) { const speed = object(v.speed); check(speed.measurements === undefined || list(speed.measurements, 0).length === 0, 'speed exclusion') }
  const minHits = integer(tracking.min_hits, 2, 10)
  check(['motion_v1', 'motion_v2'].includes(text(tracking.algorithm)), 'tracker')
  const ended = list(tracking.ended_ids, 512).map((n) => trackId(n, id.session_id)); check(new Set(ended).size === ended.length, 'ended IDs')
  const seen = new Set<string>()
  const objects = list(v.objects, 300).map((raw): LiveTrackingObject => {
    const o = object(raw), tid = trackId(o.track_id, id.session_id), label = text(o.label)
    check(!seen.has(tid) && !ended.includes(tid) && Array.from(label).length >= 1 && Array.from(label).length <= 120, 'tracking object'); seen.add(tid)
    const first = integer(o.first_frame_id, 0, frameId), hits = integer(o.track_hits, 1, frameId - first + 1), confirmed = bool(o.confirmed), firstSeen = utc(o.first_seen_at)
    check(confirmed === (hits >= minHits) && Date.parse(firstSeen) <= Date.parse(timestamp), 'tracking stability')
    return { track_id: tid, label, confidence: finite(o.confidence, 0, 1), box: box(o.box), confirmed, ...(Object.hasOwn(o, 'observed') ? { observed: bool(o.observed) } : {}), track_hits: hits, first_frame_id: first, first_seen_at: firstSeen }
  })
  const result: LiveAnalyzedFrame = { type: 'frame', session_id: id.session_id, frame_id: frameId, timestamp, width: request.width, height: request.height, inference_ms: finite(v.inference_ms), inference_fps: finite(v.inference_fps), image_jpeg_base64: text(v.image_jpeg_base64), objects, tracking: { algorithm: tracking.algorithm as 'motion_v1' | 'motion_v2', min_hits: minHits, max_lost_seconds: finite(tracking.max_lost_seconds, .1, 5), ended_ids: ended } }
  bound(Object.fromEntries(Object.entries(v).filter(([key]) => key !== 'objects' && key !== 'image_jpeg_base64')), 65536); bound(tracking, 65536); return result
}
function frameAck(value: unknown, request: LiveFrameRequest, prior?: LiveFrameAck): LiveFrameAck {
  const v = object(value), echo = object(v.request); keys(echo, ECHO_FIELDS)
  const submitted = request as unknown as Record<string, unknown>
  check(ECHO_FIELDS.every((key) => echo[key] === submitted[key]), 'frozen request echo')
  const r = object(v.result), id = identity(r.identity), fid = integer(r.frame_id, 1), stamp = utc(r.server_received_utc)
  check(r.schema_version === 1 && r.clock_basis === 'server_receive_utc' && id.run_id === request.run_id && id.segment_run_id === request.segment_run_id && id.session_id === request.session_id && id.source_epoch === request.source_epoch && id.segment_revision === request.segment_revision && r.sequence === request.sequence && r.input_sha256 === request.input_sha256 && r.browser_media_time === request.browser_media_time, 'result request identity')
  const result: LiveFrameResult = { schema_version: 1, identity: id, sequence: request.sequence, request_sha256: hash(r.request_sha256), input_sha256: request.input_sha256, frame_id: fid, server_received_utc: stamp, clock_basis: 'server_receive_utc', browser_media_time: request.browser_media_time, reattached: bool(r.reattached), image_width: integer(r.image_width, 1, 1280), image_height: integer(r.image_height, 1, 1280), image_sha256: hash(r.image_sha256), frame: analyzedFrame(r.frame, id, request, fid, stamp) }
  const run = runView(v.run, request), segment = run.segment, ingress = object(v.ingress)
  check(segment !== null && segment.segment_run_id === id.segment_run_id && segment.camera_id === id.camera_id && segment.session_id === id.session_id && segment.geometry_revision === id.segment_revision && segment.geometry_sha256 === id.geometry_sha256 && run.capture_origin === id.capture_origin, 'ACK current segment')
  const accepted = bool(ingress.accepted)
  if (accepted) check(segment.accepted_frames >= fid && run.last_receipt !== null && run.last_receipt.sequence === request.sequence && run.last_receipt.request_sha256 === result.request_sha256 && run.last_receipt.input_sha256 === request.input_sha256 && run.last_receipt.frame_id === fid, 'accepted receipt')
  if (prior) {
    check(ECHO_FIELDS.every((key) => (prior.request as unknown as Record<string, unknown>)[key] === submitted[key]), 'retry frozen request')
    check(prior.result.request_sha256 === result.request_sha256 && prior.result.frame_id === fid && prior.result.server_received_utc === stamp && prior.result.image_sha256 === result.image_sha256, 'retry-consistent opaque receipt')
  }
  return { request: { schema_version: 1, run_id: request.run_id, segment_run_id: request.segment_run_id, session_id: request.session_id, source_epoch: request.source_epoch, segment_revision: request.segment_revision, sequence: request.sequence, browser_media_time: request.browser_media_time, source_width: request.source_width, source_height: request.source_height, width: request.width, height: request.height, input_sha256: request.input_sha256 }, result, ingress: { accepted, journal_pending: nullableCount(ingress.journal_pending) }, run }
}

function lineConfig(value: unknown): CountingLineConfig {
  const v = object(value); keys(v, ['algorithm', 'anchor', 'start', 'end', 'deadband', 'stable_observations', 'max_gap_seconds', 'timezone_name', 'positive_label', 'negative_label', 'eligible_labels', 'repeat_policy'])
  check(v.algorithm === 'line_crossing_v1' && v.anchor === 'bottom_center' && v.repeat_policy === 'every_stable_crossing' && JSON.stringify(v.eligible_labels) === JSON.stringify(VEHICLES), 'counting policy')
  const point = (raw: unknown): Point => { const a = list(raw, 2).map((n) => finite(n, 0, 1)); check(a.length === 2, 'point'); return a as Point }
  const start = point(v.start), end = point(v.end); check(Math.hypot(end[0] - start[0], end[1] - start[1]) >= .01, 'counting line')
  const label = (raw: unknown) => { const s = text(raw).trim(); check(Array.from(s).length >= 1 && Array.from(s).length <= 80 && !/[\x00-\x1f]/.test(s), 'geometry label'); return s }
  const zone = text(v.timezone_name); check(zone.length <= 64, 'timezone'); new Intl.DateTimeFormat('en', { timeZone: zone })
  return { algorithm: 'line_crossing_v1', anchor: 'bottom_center', start, end, deadband: finite(v.deadband, .0001, .1), stable_observations: integer(v.stable_observations, 2, 10), max_gap_seconds: finite(v.max_gap_seconds, .05, 5), timezone_name: zone, positive_label: label(v.positive_label), negative_label: label(v.negative_label), eligible_labels: [...VEHICLES], repeat_policy: 'every_stable_crossing' }
}
function geometryRequest(value: GeometryRequest): GeometryRequest {
  const v = object(value); keys(v, ['schema_version', 'operation_id', 'expected_segment_revision', 'source_epoch', 'source_width', 'source_height', 'counting_config', 'turning_config']); check(v.schema_version === 1, 'geometry schema')
  const [sw, sh] = shape(v.source_width, v.source_height, 4096, 8388608), counting = lineConfig(v.counting_config), t = object(v.turning_config)
  keys(t, ['version', 'algorithm', 'anchor', 'timezone_name', 'deadband', 'stable_observations', 'max_gap_seconds', 'max_traversal_seconds', 'eligible_labels', 'repeat_policy', 'aggregation_time', 'approaches', 'routes', 'peak_periods', 'peak_step_minutes'])
  check(t.version === 1 && t.algorithm === 'ordered_approaches_v1' && t.anchor === 'bottom_center' && t.repeat_policy === 'every_ordered_pair' && t.aggregation_time === 'entry', 'turning policy')
  const approaches = list(t.approaches, 4); check(approaches.length >= 2, 'approach count')
  const seen = new Set<string>()
  for (const raw of approaches) {
    const a = object(raw); keys(a, ['key', 'label', 'start', 'end', 'enter_direction'])
    check(APPROACHES.some((k) => k === a.key) && !seen.has(text(a.key)) && ['negative_to_positive', 'positive_to_negative'].includes(text(a.enter_direction)), 'approach identity'); seen.add(text(a.key))
    lineConfig({ algorithm: 'line_crossing_v1', anchor: 'bottom_center', start: a.start, end: a.end, deadband: t.deadband, stable_observations: t.stable_observations, max_gap_seconds: t.max_gap_seconds, timezone_name: t.timezone_name, positive_label: a.label, negative_label: a.label, eligible_labels: t.eligible_labels, repeat_policy: 'every_stable_crossing' })
  }
  const routes = list(t.routes, 12), pairs = new Set<string>(); check(routes.length >= 1, 'route count')
  for (const raw of routes) { const r = object(raw); keys(r, ['from_approach', 'to_approach', 'turn']); const pair = `${text(r.from_approach)}/${text(r.to_approach)}`; check(seen.has(text(r.from_approach)) && seen.has(text(r.to_approach)) && r.from_approach !== r.to_approach && !pairs.has(pair) && ['left', 'through', 'right'].includes(text(r.turn)), 'route'); pairs.add(pair) }
  finite(t.max_traversal_seconds, Math.max(1, finite(t.max_gap_seconds, .05, 5)), 600)
  check(t.peak_step_minutes === 15 || t.peak_step_minutes === 60, 'peak policy')
  const periods = object(t.peak_periods); keys(periods, ['am', 'pm'])
  const minute = (raw: unknown) => { const s = text(raw); check(/^(?:[01][0-9]|2[0-4]):[0-5][0-9]$/.test(s), 'peak time'); const parts = s.split(':'), h = Number(parts[0]), m = Number(parts[1]); check((h < 24 || m === 0) && m % 15 === 0, 'quarter hour'); return h * 60 + m }
  for (const raw of Object.values(periods)) { const p = object(raw); keys(p, ['start', 'end']); check(minute(p.end) - minute(p.start) >= 60, 'peak period') }
  const result: GeometryRequest = { schema_version: 1, operation_id: uuid(v.operation_id), expected_segment_revision: integer(v.expected_segment_revision, 0, Number.MAX_SAFE_INTEGER - 1), source_epoch: uuid(v.source_epoch), source_width: sw, source_height: sh, counting_config: counting, turning_config: clone(value.turning_config) }
  bound(result, 16384); return result
}

export function start(request: StartRequest, signal?: AbortSignal): Promise<LiveRunView> {
  const wire = prepare(() => { const v = object(request); keys(v, ['schema_version', 'operation_id', 'source_epoch', 'source_width', 'source_height', 'capture_origin', 'source_label']); check(v.schema_version === 1, 'start schema'); const [w, h] = shape(v.source_width, v.source_height, 4096, 8388608); const label = text(v.source_label).trim(); check(label.length > 0 && Array.from(label).length <= 120, 'source label'); return { schema_version: 1 as const, operation_id: uuid(v.operation_id), source_epoch: uuid(v.source_epoch), source_width: w, source_height: h, capture_origin: origin(v.capture_origin), source_label: label } })
  return requestPrototypeJson('/api/prototype/live-runs', { method: 'POST', body: wire, signal, timeoutMs: 65000 }, (value) => { const run = runView(object(value).run); check(run.start_operation_id === wire.operation_id && run.source_epoch === wire.source_epoch && run.capture_origin === wire.capture_origin, 'start acknowledgement'); return run })
}
export function get(expected: ExpectedLiveOwner, signal?: AbortSignal): Promise<LiveRunView> { const owner = prepare(() => expectedOwner(expected)); return requestPrototypeJson(ownerPath(owner.run_id), { signal, timeoutMs: 15000 }, (v) => runView(object(v).run, owner)) }
export function renewLease(expected: ExpectedLiveOwner, signal?: AbortSignal): Promise<LiveRunView> { const owner = prepare(() => expectedOwner(expected)); const body: LeaseRequest = { schema_version: 1, source_epoch: owner.source_epoch }; return requestPrototypeJson(ownerPath(owner.run_id) + '/lease', { method: 'POST', body, signal, timeoutMs: 15000 }, (v) => runView(object(v).run, owner)) }
export function stop(expected: ExpectedLiveOwner, request: StopRequest, signal?: AbortSignal): Promise<LiveRunView> {
  const owner = prepare(() => expectedOwner(expected)), wire = prepare(() => { const v = object(request); keys(v, ['schema_version', 'operation_id', 'reason']); check(v.schema_version === 1 && ['user_stop', 'camera_lost', 'page_closed'].includes(text(v.reason)), 'stop request'); return { schema_version: 1 as const, operation_id: uuid(v.operation_id), reason: v.reason as StopRequest['reason'] } })
  return requestPrototypeJson(ownerPath(owner.run_id) + '/stop', { method: 'POST', body: wire, signal, timeoutMs: 35000 }, (v) => { const run = runView(object(v).run, owner); check(['stopping', 'stopped', 'expired', 'failed'].includes(run.state), 'stop admission'); return run })
}
export async function submitFrame(request: LiveFrameRequest, signal?: AbortSignal, priorAck?: LiveFrameAck): Promise<LiveFrameAck> {
  const wire = prepare(() => frameRequest(request)), prior = priorAck === undefined ? undefined : prepare(() => frameAck(clone(priorAck), wire))
  try { await verifyImage(base64(wire.image_jpeg_base64), wire.width, wire.height, wire.input_sha256) } catch (e) { throw new PrototypeApiError(e instanceof Error ? e.message : 'Invalid frame image.', null, 'invalid_live_request', 'not_sent') }
  const response = await requestPrototypeJson(ownerPath(wire.run_id) + '/frames', { method: 'POST', body: wire, signal, timeoutMs: 20000 }, (v) => v)
  try { const ack = frameAck(response, wire, prior); await verifyImage(base64(ack.result.frame.image_jpeg_base64), ack.result.image_width, ack.result.image_height, ack.result.image_sha256); return ack } catch { throw new PrototypeApiError('Live frame acknowledgement could not be confirmed. Preserve and reconcile the identical request.', 200, 'live_response_unconfirmed', 'unknown') }
}
export function saveGeometry(expected: ExpectedLiveOwner, request: GeometryRequest, signal?: AbortSignal): Promise<GeometryAck> {
  const owner = prepare(() => expectedOwner(expected)), wire = prepare(() => geometryRequest(request)); prepare(() => check(wire.source_epoch === owner.source_epoch, 'geometry owner epoch'))
  return requestPrototypeJson(ownerPath(owner.run_id) + '/geometry', { method: 'POST', body: wire, signal, timeoutMs: 45000 }, (raw): GeometryAck => {
    const v = object(raw); check(v.schema_version === 1 && v.operation_id === wire.operation_id && v.run_id === owner.run_id && v.source_epoch === owner.source_epoch && v.geometry_effective_frame_id === 1, 'geometry acknowledgement')
    const revision = integer(v.geometry_revision, 1); check(revision === wire.expected_segment_revision + 1, 'geometry revision')
    const previous = uuid(v.previous_segment_run_id), segment = uuid(v.segment_run_id); check(previous !== segment, 'new segment')
    return { schema_version: 1, operation_id: wire.operation_id, run_id: owner.run_id, source_epoch: owner.source_epoch, previous_segment_run_id: previous, segment_run_id: segment, camera_id: uuid(v.camera_id), session_id: uuid(v.session_id), geometry_revision: revision, geometry_sha256: hash(v.geometry_sha256), effective_after_sequence: integer(v.effective_after_sequence), geometry_effective_frame_id: 1, reattached: bool(v.reattached) }
  })
}

function closedBinding(value: unknown): ClosedLiveRunBinding {
  const v = object(value); noFileClock(v); flags(v)
  keys(v, ['version', 'source_kind', 'capture_origin', 'run_id', 'run_manifest_sha256', 'final_status_sha256', 'camera_id', 'session_id', 'model_id', 'model_sha256', 'config_sha256', 'geometry_revision', 'geometry_sha256', 'geometry_effective_frame_id', 'source_epoch', 'clock_basis', 'source_manifest_sha256', 'observed_start', 'observed_end', 'processed_frames', 'accepted_frames', 'rejected_frames', 'persisted_passages', 'persisted_turns', 'state', 'drain_state', 'retention', 'test_only', 'field_accepted'])
  check(v.version === 2 && v.source_kind === 'browser_live' && v.clock_basis === 'server_receive_utc' && ['completed', 'stopped'].includes(text(v.state)) && v.drain_state === 'drained' && v.retention === null, 'closed live source')
  const processed = integer(v.processed_frames), accepted = integer(v.accepted_frames, 1), rejected = integer(v.rejected_frames)
  check(processed === sum([accepted, rejected]), 'closed frame accounting')
  const first = v.observed_start === null ? null : utc(v.observed_start), last = v.observed_end === null ? null : utc(v.observed_end)
  check(first !== null && last !== null && Date.parse(first) <= Date.parse(last), 'closed observed interval')
  return { version: 2, source_kind: 'browser_live', capture_origin: origin(v.capture_origin), run_id: uuid(v.run_id), run_manifest_sha256: hash(v.run_manifest_sha256), final_status_sha256: hash(v.final_status_sha256), camera_id: uuid(v.camera_id), session_id: uuid(v.session_id), model_id: uuid(v.model_id), model_sha256: hash(v.model_sha256), config_sha256: hash(v.config_sha256), geometry_revision: integer(v.geometry_revision, 1), geometry_sha256: hash(v.geometry_sha256), geometry_effective_frame_id: integer(v.geometry_effective_frame_id, 1), source_epoch: uuid(v.source_epoch), clock_basis: 'server_receive_utc', source_manifest_sha256: hash(v.source_manifest_sha256), observed_start: first, observed_end: last, processed_frames: processed, accepted_frames: accepted, rejected_frames: rejected, persisted_passages: integer(v.persisted_passages), persisted_turns: integer(v.persisted_turns), state: v.state as 'completed' | 'stopped', drain_state: 'drained', retention: null, test_only: true, field_accepted: false }
}
export function getClosedSegment(id: string, signal?: AbortSignal): Promise<ClosedLiveRunBinding> { const runId = prepare(() => uuid(id)); return requestPrototypeJson(segmentPath(runId), { signal }, (v) => { const result = closedBinding(v); check(result.run_id === runId, 'selected closed segment'); return result }) }
export function listClosedSegments(options: { limit?: number; cursor?: string | null } = {}, signal?: AbortSignal): Promise<ClosedSegmentsPage> {
  const { limit, cursor } = prepare(() => ({ limit: integer(options.limit ?? 25, 1, 100), cursor: options.cursor == null ? null : uuid(options.cursor) })), query = new URLSearchParams({ limit: String(limit), ...(cursor === null ? {} : { cursor }) })
  return requestPrototypeJson('/api/prototype/live-segments?' + query, { signal }, (raw): ClosedSegmentsPage => { const v = object(raw); check(v.schema_version === 1, 'closed catalog'); const items = list(v.items, limit).map(closedBinding); let previous = cursor; for (const item of items) { check(previous === null || item.run_id > previous, 'exclusive ascending segment cursor'); previous = item.run_id } const next = v.next_cursor === null ? null : uuid(v.next_cursor); check(next === null || items.length > 0 && next === items.at(-1)?.run_id, 'closed next cursor'); return { schema_version: 1, items, next_cursor: next } })
}
function targetIdentity(v: Record<string, unknown>): TargetIdentity { return { track_id: uuid(v.track_id), camera_id: uuid(v.camera_id), session_id: v.session_id === null ? null : uuid(v.session_id), source_track_id: v.source_track_id === null ? null : integer(v.source_track_id, 1), detector_model_id: v.detector_model_id === null ? null : uuid(v.detector_model_id) } }
function sameTarget(a: TargetIdentity, b: TargetIdentity) { return a.track_id === b.track_id && a.camera_id === b.camera_id && a.session_id === b.session_id && a.source_track_id === b.source_track_id && a.detector_model_id === b.detector_model_id }
function review(value: unknown, target: ReviewTarget): OperatorReview {
  const v = object(value); flags(v); const id = targetIdentity(object(v.target_identity)), revision = integer(v.review_revision, 1)
  check(v.schema_version === 1 && sameTarget(id, target) && v.track_id === target.track_id && v.target_identity_sha256 === target.target_identity_sha256, 'closed review target')
  check(v.study_class === null || PROTOTYPE_CLASSES.some((c) => c === v.study_class), 'review class'); check(v.status === (v.study_class === null ? 'unresolved' : 'assigned'), 'review status')
  const actor = text(v.actor), reason = text(v.reason), entry = text(v.entry_origin); check(actor.trim().length > 0 && Array.from(actor).length <= 120 && reason.trim().length > 0 && Array.from(reason).length <= 1024 && ['operator_entry', 'automated_walkthrough', 'synthetic_fixture'].includes(entry) && (entry !== 'automated_walkthrough' || actor === AUTOMATED_PROTOTYPE_ACTOR), 'review provenance')
  return { schema_version: 1, operation_id: uuid(v.operation_id), track_id: target.track_id, review_revision: revision, canonical_request_sha256: hash(v.canonical_request_sha256), target_identity: id, target_identity_sha256: target.target_identity_sha256, study_class: v.study_class as OperatorReview['study_class'], status: v.status as OperatorReview['status'], actor, entry_origin: entry as OperatorReview['entry_origin'], reason, recorded_at: utc(v.recorded_at), observed_label: nullableText(v.observed_label), test_only: true, field_accepted: false }
}
function evidencePath(binding: ClosedLiveRunBinding, target: ReviewTarget, evidenceId: string) { return `${segmentPath(binding.run_id)}/tracks/${encodeURIComponent(uuid(target.track_id))}/evidence/${hash(evidenceId)}.jpg` }
function evidence(value: unknown, binding: ClosedLiveRunBinding, target: ReviewTarget): LiveReviewEvidenceV2 {
  const v = object(value); flags(v); noFileClock(v)
  check(v.version === 2 && v.run_id === binding.run_id && v.camera_id === binding.camera_id && v.session_id === binding.session_id && v.source_track_id === target.source_track_id && v.clock_basis === 'server_receive_utc' && v.capture_origin === binding.capture_origin && v.source_epoch === binding.source_epoch && v.geometry_revision === binding.geometry_revision && v.geometry_sha256 === binding.geometry_sha256, 'live evidence binding')
  const eid = hash(v.evidence_id); check(v.image_url === evidencePath(binding, target, eid), 'live evidence URL')
  const [sw, sh] = shape(v.source_frame_width, v.source_frame_height, 4096, 8388608), [w, h] = shape(v.image_width, v.image_height, 1280, 1638400), b = box(v.bbox_normalized); check(b[0] < b[2] && b[1] < b[3], 'evidence box')
  return { version: 2, evidence_id: eid, run_id: binding.run_id, camera_id: binding.camera_id, session_id: binding.session_id, source_track_id: integer(v.source_track_id, 1), frame_id: integer(v.frame_id, 1, binding.accepted_frames), frame_timestamp_utc: utc(v.frame_timestamp_utc), clock_basis: 'server_receive_utc', capture_origin: binding.capture_origin, browser_media_time: finite(v.browser_media_time), source_epoch: binding.source_epoch, geometry_revision: binding.geometry_revision, geometry_sha256: binding.geometry_sha256, bbox_normalized: b, source_frame_width: sw, source_frame_height: sh, image_sha256: hash(v.image_sha256), image_bytes: integer(v.image_bytes, 1, MAX_IMAGE), image_width: w, image_height: h, image_url: text(v.image_url), test_only: true, field_accepted: false }
}
export function cohort(binding: ClosedLiveRunBinding, cursor: string | null = null, signal?: AbortSignal): Promise<LiveCohort> {
  const selected = prepare(() => closedBinding(binding)), query = new URLSearchParams({ limit: '25', ...(cursor === null ? {} : { cursor: prepare(() => uuid(cursor)) }) })
  return requestPrototypeJson(segmentPath(selected.run_id) + '/tracks?' + query, { signal }, (raw): LiveCohort => {
    const v = object(raw); check(v.run_id === selected.run_id && v.session_id === selected.session_id, 'closed cohort')
    const seen = new Set<string>(); let previous = cursor
    const items = list(v.items, 25).map((rawItem) => {
      const item = object(rawItem), t = object(item.target), id = targetIdentity(t); check(id.camera_id === selected.camera_id && id.session_id === selected.session_id && id.detector_model_id === selected.model_id && !seen.has(id.track_id) && (previous === null || id.track_id > previous), 'cohort source/cursor'); seen.add(id.track_id); previous = id.track_id
      const target: LiveCohortTarget = { ...id, target_identity_sha256: hash(t.target_identity_sha256), observed_label: nullableText(t.observed_label), evidence: null, evidence_unavailable_reason: nullableText(t.evidence_unavailable_reason) }
      target.evidence = t.evidence === null ? null : evidence(t.evidence, selected, target)
      const head = integer(item.head_revision), current = item.current_review === null ? null : review(item.current_review, target); check(current === null ? head === 0 : head === current.review_revision, 'saved versus unreviewed head')
      return { target, current_review: current, head_revision: head, persisted_passages: integer(item.persisted_passages), persisted_turns: integer(item.persisted_turns) }
    })
    const next = v.next_cursor === null ? null : uuid(v.next_cursor)
    check(next === null || items.length > 0 && next === items.at(-1)?.target.track_id, 'cohort next cursor')
    return { run_id: selected.run_id, session_id: selected.session_id, items, next_cursor: next }
  })
}
export function reviewSummary(binding: ClosedLiveRunBinding, signal?: AbortSignal): Promise<ReviewSummary> {
  const selected = prepare(() => closedBinding(binding))
  return requestPrototypeJson(segmentPath(selected.run_id) + '/review-summary', { signal }, (raw): ReviewSummary => {
    const v = object(raw), c = object(v.crossing_classes); check(v.schema_version === 1 && v.run_id === selected.run_id && v.session_id === selected.session_id && v.run_manifest_sha256 === selected.run_manifest_sha256 && v.review_basis === 'current_operator_heads', 'summary identity')
    const total = integer(v.total_tracks), reviewed = integer(v.reviewed_tracks), unreviewed = integer(v.unreviewed_tracks), turns = integer(v.turns), left = integer(v.left), through = integer(v.through), right = integer(v.right), crossings = integer(v.crossings), classes = { LV: integer(c.LV), MV: integer(c.MV), HV: integer(c.HV), MC: integer(c.MC), UNKNOWN: integer(c.UNKNOWN) }
    check(total === sum([reviewed, unreviewed]) && turns === sum([left, through, right]) && crossings === sum(Object.values(classes)) && crossings === selected.persisted_passages && turns === selected.persisted_turns, 'summary populations')
    return { schema_version: 1, run_id: selected.run_id, session_id: selected.session_id, run_manifest_sha256: selected.run_manifest_sha256, review_basis: 'current_operator_heads', total_tracks: total, reviewed_tracks: reviewed, unreviewed_tracks: unreviewed, crossings, turns, left, through, right, crossing_classes: classes }
  })
}
export async function fetchEvidence(binding: ClosedLiveRunBinding, target: LiveCohortTarget, value: LiveReviewEvidenceV2, signal: AbortSignal): Promise<Blob> {
  const selected = prepare(() => closedBinding(binding)), t = prepare(() => { const id = targetIdentity(object(target)); check(id.camera_id === selected.camera_id && id.session_id === selected.session_id && id.detector_model_id === selected.model_id, 'evidence target'); return { ...id, target_identity_sha256: hash(target.target_identity_sha256), observed_label: nullableText(target.observed_label) } }), e = prepare(() => evidence(value, selected, t))
  const controller = new AbortController(), abort = () => controller.abort(signal.reason)
  if (signal.aborted) abort(); else signal.addEventListener('abort', abort, { once: true })
  const timeout = window.setTimeout(() => controller.abort(), 15000)
  try {
    const response = await fetch(e.image_url, { credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal: controller.signal })
    check(response.ok && response.headers.get('content-type')?.split(';')[0] === 'image/jpeg' && response.body !== null, 'evidence response')
    const length = response.headers.get('content-length'); if (length !== null) check(/^\d+$/.test(length) && Number(length) === e.image_bytes, 'evidence content length')
    const reader = response.body!.getReader(), chunks: Uint8Array[] = []; let total = 0
    try { while (true) { const part = await reader.read(); if (part.done) break; total += part.value.byteLength; if (total > e.image_bytes || total > MAX_IMAGE) { await reader.cancel(); throw new Error('Live evidence exceeds its byte bound.') } chunks.push(part.value) } } finally { reader.releaseLock() }
    check(total === e.image_bytes, 'evidence byte length'); const data = new Uint8Array(total); let p = 0; for (const chunk of chunks) { data.set(chunk, p); p += chunk.length }
    await verifyImage(data, e.image_width, e.image_height, e.image_sha256)
    if (controller.signal.aborted) throw controller.signal.reason ?? new DOMException('Live evidence request was cancelled.', 'AbortError')
    return new Blob([data.buffer], { type: 'image/jpeg' })
  } finally { controller.abort();window.clearTimeout(timeout);signal.removeEventListener('abort', abort) }
}
export function evaluateLiveStudy(study: PrototypeStudy, signal?: AbortSignal): Promise<LiveEvaluation> {
  const frozen = prepare(() => { const v = clone(study); check(v.schema_version === 3 && v.prototype_profile.version === 1 && v.prototype_profile.profile === 'review_assisted_prototype', 'study profile'); uuid(v.study_id); integer(v.revision, 1); uuid(v.prototype_profile.run_id); hash(v.prototype_profile.run_manifest_sha256); return v })
  return requestPrototypeJson(`/api/studies/${encodeURIComponent(frozen.study_id)}/evaluate`, { method: 'POST', body: {}, signal, timeoutMs: 90000 }, (raw): LiveEvaluation => {
    const v = object(object(raw).evaluation), p = object(v.profile), run = closedBinding(v.run), s = object(v.summary), c = object(s.class_counts)
    check(v.schema_version === 1 && v.report_type === 'prototype_evaluation' && v.state === 'prototype_draft' && v.field_acceptance === false && !Object.hasOwn(v, 'speed') && v.study_id === frozen.study_id && v.revision === frozen.revision, 'evaluation identity/profile')
    check(p.version === 1 && p.profile === 'review_assisted_prototype' && p.run_id === frozen.prototype_profile.run_id && p.run_manifest_sha256 === frozen.prototype_profile.run_manifest_sha256 && p.expected_review_selection_sha256 === frozen.prototype_profile.expected_review_selection_sha256 && run.run_id === p.run_id && run.run_manifest_sha256 === p.run_manifest_sha256 && frozen.source_selection.camera_ids.length === 1 && frozen.source_selection.camera_ids[0] === run.camera_id, 'evaluation live source')
    const cut = hash(v.review_selection_sha256); check(frozen.prototype_profile.expected_review_selection_sha256 === null || cut === frozen.prototype_profile.expected_review_selection_sha256, 'frozen review cut')
    const classes = { LV: integer(c.LV), MV: integer(c.MV), HV: integer(c.HV), MC: integer(c.MC), UNKNOWN: integer(c.UNKNOWN) }, passages = integer(s.passages); check(sum(Object.values(classes)) === passages, 'evaluation class conservation')
    const tables = list(v.tables, 64).map((rawTable) => { const t = object(rawTable), name = text(t.name); check(!/speed|heading/i.test(name), 'table profile'); const columns = list(t.columns, 512).map(text), rows = list(t.rows, 100).map((rawRow) => { const cells = list(rawRow, columns.length); check(cells.length === columns.length, 'table shape'); return cells.map((cell) => { check(cell === null || typeof cell === 'string' || typeof cell === 'boolean' || typeof cell === 'number' && Number.isFinite(cell) && (!Number.isInteger(cell) || Number.isSafeInteger(cell)), 'table cell'); return cell as string | number | boolean | null }) }); check(t.preview_limit === 100, 'preview limit'); return { name, columns, rows, total_rows: integer(t.total_rows), preview_limit: 100 as const } })
    const source = liveProvenance(v.live_source, run), snapshot = object(v.snapshot), provenance = object(snapshot.provenance)
    const inputSha = hash(v.input_sha256), narrativeSha = hash(v.narrative_sha256)
    check(snapshot.schema_version === 5 && snapshot.storage === 'jsonl_spool' && snapshot.study_id === frozen.study_id && snapshot.revision === frozen.revision && snapshot.input_sha256 === inputSha, 'snapshot study/revision/input')
    const snapshotId = uuid(snapshot.snapshot_id), manifestSha = hash(snapshot.manifest_sha256)
    check(snapshot.manifest_ref === `data/studies/${frozen.study_id}/snapshots/${snapshotId}/manifest.json` && provenance.snapshot_sha256 === manifestSha, 'snapshot manifest binding')
    check(provenance.authoritative === true && provenance.state === 'read_only_snapshot' && provenance.transaction === 'repeatable_read_read_only' && provenance.review_selection_sha256 === cut && provenance.narrative_sha256 === narrativeSha, 'snapshot review/narrative provenance')
    hash(provenance.profile_sha256)
    const selection = object(provenance.selection), cameras = list(selection.camera_ids, 1)
    check(cameras.length === 1 && cameras[0] === run.camera_id && selection.start === frozen.source_selection.start && selection.end === frozen.source_selection.end, 'snapshot source selection')
    const snapshotRun = closedBinding(provenance.run)
    for (const key of Object.keys(run) as (keyof ClosedLiveRunBinding)[]) check(snapshotRun[key] === run[key], 'snapshot exact closed run')
    liveProvenance(provenance.live_source, run)
    return { schema_version: 1, report_type: 'prototype_evaluation', study_id: frozen.study_id, revision: frozen.revision, input_sha256: inputSha, state: 'prototype_draft', field_acceptance: false, snapshot, review_selection_sha256: cut, narrative_sha256: narrativeSha, profile: clone(frozen.prototype_profile), run, live_source: source, summary: { passages, turning_occurrences: integer(s.turning_occurrences), class_counts: classes }, tables, turning_diagram_svg: text(v.turning_diagram_svg), limitations: list(v.limitations, 1024).map(text), blockers: list(v.blockers, 1024).map(text) }
  })
}

function liveProvenance(value: unknown, run: ClosedLiveRunBinding): LiveSourceProvenance {
  const v = object(value)
  keys(v, ['schema_version', 'source_kind', 'capture_origin', 'clock_basis', 'source_epoch', 'source_manifest_sha256', 'geometry_revision', 'geometry_sha256', 'geometry_effective_frame_id', 'config_sha256', 'time_scope', 'physical_capture_utc_verified', 'native_pts_available', 'retained_recording_available'])
  check(v.schema_version === 1 && v.time_scope === 'partial_server_receive_operational_evidence' && v.physical_capture_utc_verified === false && v.native_pts_available === false && v.retained_recording_available === false, 'live time limitations')
  for (const key of ['source_kind', 'capture_origin', 'clock_basis', 'source_epoch', 'source_manifest_sha256', 'geometry_revision', 'geometry_sha256', 'geometry_effective_frame_id', 'config_sha256'] as const) check(v[key] === run[key], 'frozen live provenance')
  return { schema_version: 1, source_kind: run.source_kind, capture_origin: run.capture_origin, clock_basis: run.clock_basis, source_epoch: run.source_epoch, source_manifest_sha256: run.source_manifest_sha256, geometry_revision: run.geometry_revision, geometry_sha256: run.geometry_sha256, geometry_effective_frame_id: run.geometry_effective_frame_id, config_sha256: run.config_sha256, time_scope: 'partial_server_receive_operational_evidence', physical_capture_utc_verified: false, native_pts_available: false, retained_recording_available: false }
}
