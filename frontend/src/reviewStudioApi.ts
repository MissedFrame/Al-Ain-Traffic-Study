import { api, AUTOMATED_PROTOTYPE_ACTOR, isObject, isUuid, operatorReviewRequest, PrototypeApiError, requestPrototypeJson } from './prototypeApi'
import type { FileRun, OperatorReview, OperatorReviewRequest, PrototypeClass, ReviewHistory, TargetIdentity } from './prototypeApi'

export type ReviewSummary = {
  schema_version: 1
  run_id: string
  session_id: string
  run_manifest_sha256: string
  review_basis: 'current_operator_heads'
  total_tracks: number
  reviewed_tracks: number
  unreviewed_tracks: number
  crossings: number
  turns: number
  left: number
  through: number
  right: number
  crossing_classes: Record<PrototypeClass | 'UNKNOWN', number>
}

export type ReviewAck = { review: OperatorReview; reattached: boolean; head_revision: number }

const classes = ['LV', 'MV', 'HV', 'MC'] as const
function check(condition: unknown, label: string): asserts condition {
  if (!condition) throw new Error(`Invalid review studio ${label}.`)
}
function object(value: unknown): Record<string, unknown> { check(isObject(value), 'object'); return value }
function text(value: unknown): string { check(typeof value === 'string', 'text'); return value }
function uuid(value: unknown): string { check(isUuid(value), 'UUID'); return value }
function hash(value: unknown): string { check(typeof value === 'string' && /^[0-9a-f]{64}$/.test(value), 'SHA256'); return value }
function count(value: unknown): number { check(typeof value === 'number' && Number.isSafeInteger(value) && value >= 0, 'safe count or revision'); return value }
function nullableCount(value: unknown): number | null { return value === null ? null : count(value) }
function nullableUuid(value: unknown): string | null { return value === null ? null : uuid(value) }
function safeSum(values: number[]): number {
  let total = 0
  for (const value of values) { total += value; check(Number.isSafeInteger(total), 'safe aggregate') }
  return total
}
function input<T>(prepare: () => T): T {
  try { return prepare() } catch (error) {
    if (error instanceof PrototypeApiError) throw error
    throw new PrototypeApiError(error instanceof Error ? error.message : 'Invalid review context.', null, 'invalid_review_context', 'not_sent')
  }
}
function intent(value: OperatorReviewRequest): OperatorReviewRequest {
  const parsed = operatorReviewRequest(value)
  check(parsed.expected_revision < Number.MAX_SAFE_INTEGER, 'next review revision')
  return { ...parsed, actor: parsed.actor.trim(), reason: parsed.reason.trim() }
}
function identity(value: unknown): TargetIdentity {
  const v = object(value)
  return { track_id: uuid(v.track_id), camera_id: uuid(v.camera_id), session_id: nullableUuid(v.session_id), source_track_id: nullableCount(v.source_track_id), detector_model_id: nullableUuid(v.detector_model_id) }
}
function sameIdentity(left: TargetIdentity, right: TargetIdentity): boolean {
  return left.track_id === right.track_id && left.camera_id === right.camera_id && left.session_id === right.session_id && left.source_track_id === right.source_track_id && left.detector_model_id === right.detector_model_id
}
function review(value: unknown): OperatorReview {
  const v = object(value)
  check(v.schema_version === 1 && v.test_only === true && v.field_accepted === false, 'review provenance')
  check(v.study_class === null || classes.some((kind) => kind === v.study_class), 'study class')
  const studyClass = v.study_class as PrototypeClass | null
  const status = studyClass === null ? 'unresolved' : 'assigned'
  check(v.status === status, 'review status')
  const actor = text(v.actor), reason = text(v.reason), origin = v.entry_origin
  check(actor.trim().length > 0 && Array.from(actor).length <= 120 && reason.trim().length > 0 && Array.from(reason).length <= 1024, 'review attribution')
  check(origin === 'operator_entry' || origin === 'automated_walkthrough' || origin === 'synthetic_fixture', 'entry origin')
  check(origin !== 'automated_walkthrough' || actor === AUTOMATED_PROTOTYPE_ACTOR, 'automated attribution')
  const recordedAt = text(v.recorded_at)
  check(/(?:Z|[+-]\d\d:\d\d)$/.test(recordedAt) && Number.isFinite(Date.parse(recordedAt)), 'recorded time')
  const target = identity(v.target_identity), trackId = uuid(v.track_id), revision = count(v.review_revision)
  check(target.track_id === trackId && revision > 0, 'review target/revision')
  check(v.observed_label === null || typeof v.observed_label === 'string', 'observed label')
  return { schema_version: 1, operation_id: uuid(v.operation_id), track_id: trackId, review_revision: revision, canonical_request_sha256: hash(v.canonical_request_sha256), target_identity: target, target_identity_sha256: hash(v.target_identity_sha256), study_class: studyClass, status, actor, entry_origin: origin, reason, recorded_at: recordedAt, observed_label: v.observed_label, test_only: true, field_accepted: false }
}
function matchesIntent(saved: OperatorReview, request: OperatorReviewRequest): boolean {
  return saved.operation_id === request.operation_id && saved.target_identity_sha256 === request.target_identity_sha256 && saved.review_revision === request.expected_revision + 1 && saved.study_class === request.study_class && saved.status === (request.study_class === null ? 'unresolved' : 'assigned') && saved.actor === request.actor && saved.entry_origin === request.entry_origin && saved.reason === request.reason
}
function acknowledgement(value: unknown, request: OperatorReviewRequest, trackId?: string): ReviewAck {
  const v = object(value), saved = review(v.review), head = count(v.head_revision)
  check(typeof v.reattached === 'boolean', 'reattachment flag')
  check(matchesIntent(saved, request) && (trackId === undefined || saved.track_id === trackId), 'intended operation acknowledgement')
  check(head >= saved.review_revision && (v.reattached || head === saved.review_revision), 'acknowledged head revision')
  return { review: saved, reattached: v.reattached, head_revision: head }
}
function summary(value: unknown, runId: string): ReviewSummary {
  const v = object(value), buckets = object(v.crossing_classes)
  check(v.schema_version === 1 && v.run_id === runId && v.review_basis === 'current_operator_heads', 'summary scope')
  const result: ReviewSummary = {
    schema_version: 1, run_id: uuid(v.run_id), session_id: uuid(v.session_id), run_manifest_sha256: hash(v.run_manifest_sha256), review_basis: 'current_operator_heads',
    total_tracks: count(v.total_tracks), reviewed_tracks: count(v.reviewed_tracks), unreviewed_tracks: count(v.unreviewed_tracks), crossings: count(v.crossings), turns: count(v.turns), left: count(v.left), through: count(v.through), right: count(v.right),
    crossing_classes: { LV: count(buckets.LV), MV: count(buckets.MV), HV: count(buckets.HV), MC: count(buckets.MC), UNKNOWN: count(buckets.UNKNOWN) },
  }
  check(result.total_tracks === safeSum([result.reviewed_tracks, result.unreviewed_tracks]), 'review population reconciliation')
  check(result.turns === safeSum([result.left, result.through, result.right]), 'turn reconciliation')
  check(result.crossings === safeSum(Object.values(result.crossing_classes)), 'crossing class reconciliation')
  return result
}

/** Only the canonical read-only route; the server admits the retained recording. */
export function recordingUrl(run: FileRun): string {
  return input(() => `/api/prototype/runs/${encodeURIComponent(uuid(run.run_id))}/recording`)
}

/** Read whole-cohort heads/weights; errors and unknowns never become zero totals. */
export function reviewSummary(runId: string, signal?: AbortSignal): Promise<ReviewSummary> {
  const id = input(() => uuid(runId))
  return requestPrototypeJson(`/api/prototype/runs/${encodeURIComponent(id)}/review-summary`, { signal, timeoutMs: 15000 }, (value) => summary(value, id))
}

/** A valid ACK establishes commit before any separate history/next-page read. */
export async function saveReview(runId: string, trackId: string, request: OperatorReviewRequest, signal?: AbortSignal): Promise<ReviewAck> {
  const normalized = input(() => { uuid(runId); uuid(trackId); return intent(request) })
  const response = await api.assign(runId, trackId, normalized, signal)
  try { return acknowledgement(response, normalized, trackId) } catch {
    throw new PrototypeApiError('The intended review acknowledgement could not be confirmed. Reconcile the identical operation before another write.', 200, 'prototype_response_unconfirmed', 'unknown')
  }
}

/** Also revalidates persisted ACKs; this function never sends or retries a write. */
export function reconcileReviewHead(ack: ReviewAck, request: OperatorReviewRequest, head: ReviewHistory): 'current' | 'superseded' {
  const normalized = intent(request), committed = acknowledgement(ack, normalized), h = object(head), target = object(h.target)
  const targetIdentity = identity(target), targetHash = hash(target.target_identity_sha256), headRevision = count(h.head_revision)
  check(sameIdentity(targetIdentity, committed.review.target_identity) && targetHash === committed.review.target_identity_sha256, 'refreshed target identity')
  check(headRevision >= committed.head_revision && headRevision >= committed.review.review_revision, 'refreshed head watermark')
  const current = review(h.current_review)
  check(current.review_revision === headRevision && sameIdentity(current.target_identity, targetIdentity) && current.target_identity_sha256 === targetHash, 'current head binding')
  if (headRevision === committed.review.review_revision) {
    check(matchesIntent(current, normalized) && current.canonical_request_sha256 === committed.review.canonical_request_sha256, 'current intended operation')
    return 'current'
  }
  check(current.operation_id !== committed.review.operation_id, 'superseding operation')
  return 'superseded'
}

export type TrackingObject = {
  track_id: string
  label: string
  confidence: number
  box: [number, number, number, number]
  confirmed: boolean
  observed?: boolean
}
export type TrackingFrame = { frame_id: number; pts: number; width: number; height: number; objects: TrackingObject[] }
export type TrackingHistory = {
  schema_version: 1
  run_id: string
  camera_id: string
  session_id: string
  run_manifest_sha256: string
  final_status_sha256: string
  input_sha256: string
  retained_sha256: string
  raw_log_sha256: string
  metadata_sha256: string
  admission_basis: 'terminal_zero_rejections_per_record_reconciliation'
  source_epoch: string
  time_base_num: number
  time_base_den: number
  anchor_pts: number
  media_zero_pts: number
  media_mapping_basis: 'hash_bound_retained_stream_origin'
  frames: TrackingFrame[]
}

type TrackingContext = {
  runId: string; cameraId: string; sessionId: string; manifest: string; inputHash: string; retainedHash: string
  epoch: string; numerator: number; denominator: number; firstPts: number; acceptedFrames: number
}
function trackingSigned(value: unknown): number {
  check(typeof value === 'number' && Number.isSafeInteger(value), 'tracking signed integer')
  return value
}
function trackingArray(value: unknown): unknown[] { check(Array.isArray(value), 'tracking array'); return value }
function trackingBase(numerator: unknown, denominator: unknown): [number, number] {
  const n = count(numerator), d = count(denominator)
  check(n > 0 && d > 0, 'positive native time base')
  let left = BigInt(n), right = BigInt(d)
  while (right !== 0n) { const remainder = left % right; left = right; right = remainder }
  check(left === 1n, 'reduced native time base')
  return [n, d]
}
function trackingContext(run: FileRun): TrackingContext {
  check((run.state === 'completed' || run.state === 'stopped') && run.drain_state === 'drained' && run.journal_pending === 0, 'terminal drained tracking run')
  check(run.test_only === true && run.field_accepted === false, 'tracking prototype provenance')
  const processed = count(run.processed_frames), accepted = count(run.accepted_frames), rejected = count(run.rejected_frames)
  check(accepted > 0 && processed === accepted && rejected === 0, 'zero-rejection accepted run')
  const retained = object(run.retention), inputHash = hash(run.input_sha256), retainedHash = hash(retained.sha256)
  check(retained.mode === 'retained_input_copy' && inputHash === retainedHash, 'retained input binding')
  const epoch = text(run.source_epoch), [numerator, denominator] = trackingBase(run.time_base_num, run.time_base_den)
  check(epoch.trim().length > 0, 'source epoch')
  return { runId: uuid(run.run_id), cameraId: uuid(run.camera_id), sessionId: uuid(run.session_id), manifest: hash(run.run_manifest_sha256), inputHash, retainedHash, epoch, numerator, denominator, firstPts: trackingSigned(run.first_pts), acceptedFrames: accepted }
}
function trackingObject(value: unknown): TrackingObject {
  const v = object(value), trackId = text(v.track_id), label = text(v.label), confidence = v.confidence
  check(trackId.trim().length > 0 && label.trim().length > 0 && Array.from(label).length <= 120, 'tracking object identity/label')
  check(typeof confidence === 'number' && Number.isFinite(confidence) && confidence >= 0 && confidence <= 1, 'tracking confidence')
  check(typeof v.confirmed === 'boolean', 'actual confirmation flag')
  const rawBox = trackingArray(v.box)
  check(rawBox.length === 4 && rawBox.every((coordinate) => typeof coordinate === 'number' && Number.isFinite(coordinate) && coordinate >= 0 && coordinate <= 1), 'normalized tracking box')
  const box = rawBox as [number, number, number, number]
  // Preserve the source validator's non-reversed boxes, including zero extent.
  check(box[0] <= box[2] && box[1] <= box[3], 'tracking box extent')
  const result: TrackingObject = { track_id: trackId, label, confidence, box, confirmed: v.confirmed }
  if (Object.hasOwn(v, 'observed')) { check(typeof v.observed === 'boolean', 'actual observed flag'); result.observed = v.observed }
  return result
}
function trackingHistoryValue(value: unknown, expected: TrackingContext): TrackingHistory {
  const v = object(value)
  check(new TextEncoder().encode(JSON.stringify(v)).byteLength <= 4 * 1024 * 1024, 'tracking response byte bound')
  check(v.schema_version === 1 && v.admission_basis === 'terminal_zero_rejections_per_record_reconciliation' && v.media_mapping_basis === 'hash_bound_retained_stream_origin', 'tracking admission/mapping basis')
  const runId = uuid(v.run_id), cameraId = uuid(v.camera_id), sessionId = uuid(v.session_id)
  const manifest = hash(v.run_manifest_sha256), inputHash = hash(v.input_sha256), retainedHash = hash(v.retained_sha256)
  check(runId === expected.runId && cameraId === expected.cameraId && sessionId === expected.sessionId && manifest === expected.manifest && inputHash === expected.inputHash && retainedHash === expected.retainedHash && inputHash === retainedHash, 'selected tracking run/source binding')
  const epoch = text(v.source_epoch), [numerator, denominator] = trackingBase(v.time_base_num, v.time_base_den)
  const anchor = trackingSigned(v.anchor_pts), mediaZero = trackingSigned(v.media_zero_pts)
  check(epoch === expected.epoch && numerator === expected.numerator && denominator === expected.denominator && anchor === expected.firstPts, 'selected native clock binding')
  const rawFrames = trackingArray(v.frames)
  check(rawFrames.length > 0 && rawFrames.length <= 512 && rawFrames.length === expected.acceptedFrames, 'accepted tracking frame count')
  let previous: number | null = null
  const frames = rawFrames.map((raw, index): TrackingFrame => {
    const f = object(raw), frameId = count(f.frame_id), pts = trackingSigned(f.pts), width = count(f.width), height = count(f.height)
    check(frameId === index + 1 && width > 0 && height > 0, 'tracking frame sequence/dimensions')
    check((previous === null ? pts === anchor : pts > previous), 'strict accepted PTS order')
    previous = pts
    const delta = BigInt(pts) - BigInt(mediaZero), bound = BigInt(Number.MAX_SAFE_INTEGER)
    check(delta >= -bound && delta <= bound && Number.isFinite(Number(delta) * numerator / denominator), 'safe presentation offset')
    const objects = trackingArray(f.objects)
    check(objects.length <= 300, 'tracking object count bound')
    return { frame_id: frameId, pts, width, height, objects: objects.map(trackingObject) }
  })
  return {
    schema_version: 1, run_id: runId, camera_id: cameraId, session_id: sessionId, run_manifest_sha256: manifest,
    final_status_sha256: hash(v.final_status_sha256), input_sha256: inputHash, retained_sha256: retainedHash,
    raw_log_sha256: hash(v.raw_log_sha256), metadata_sha256: hash(v.metadata_sha256),
    admission_basis: 'terminal_zero_rejections_per_record_reconciliation', source_epoch: epoch,
    time_base_num: numerator, time_base_den: denominator, anchor_pts: anchor, media_zero_pts: mediaZero,
    media_mapping_basis: 'hash_bound_retained_stream_origin', frames,
  }
}

/** Read the bounded admitted history; media-zero comes from verified metadata, never FPS or UTC. */
export async function trackingHistory(run: FileRun, signal?: AbortSignal): Promise<TrackingHistory> {
  const expected = input(() => trackingContext(run))
  return requestPrototypeJson(`/api/prototype/runs/${encodeURIComponent(expected.runId)}/tracking-history`, { signal, timeoutMs: 15000 }, (value) => trackingHistoryValue(value, expected))
}
