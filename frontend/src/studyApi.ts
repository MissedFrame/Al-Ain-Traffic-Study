export type StudyDocument = Record<string, unknown> & {
  schema_version: number; study_id: string; revision: number; name: string; site: string; timezone: string
  data_kind: 'real' | 'synthetic'; source_selection: { camera_ids: string[]; start: string | null; end: string | null }
}
export type StudyEvaluation = {
  study_id: string; revision: number; field_acceptance: false; state: string; blockers: string[]
  references: Record<string, unknown>; pipeline: Record<string, unknown>; recording: Record<string, unknown>
  speed: Record<string, unknown>; snapshot: Record<string, unknown> | null; limitations: string[]
  gates?: { id: string; state: string; reasons: string[] }[]; preflight?: Record<string, unknown>
}
export type StudyPackage = Record<string, unknown>
export type StudyPackageJob = {
  job_id: string; study_id: string; revision: number; input_sha256: string
  state: 'queued' | 'running' | 'completed' | 'failed' | 'interrupted'
  manifest: StudyPackage | null; error: string | null
}
export type PendingPackageRequest = { study_id: string; job_id: string; expected_revision: number; pending: boolean }
export function readPendingPackageRequest(raw: string | null, studyId: string): PendingPackageRequest | null {
  try {
    const value = JSON.parse(raw ?? 'null')
    if (!value || value.study_id !== studyId || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(value.job_id)
      || !Number.isInteger(value.expected_revision) || value.expected_revision < 1 || typeof value.pending !== 'boolean') return null
    return value
  } catch { return null }
}
const base = import.meta.env.VITE_API_URL ?? 'http://127.0.0.1:8000'
export class StudyApiError extends Error {
  constructor(public status: number, message: string) { super(message) }
}
export function newStudy(name: string, site: string, timezone: string, id: string): StudyDocument {
  return { schema_version: 1, study_id: id, revision: 1, name, site, timezone, data_kind: 'real',
    protocol: { version: 'draft-v1', approved_by: null, approved_at: null, time_tolerance_seconds: null, thresholds: null },
    permissions: [], references: [], predictions: [], recording_segments: [], calibrations: [], speed_samples: [],
    survey: { start: null, end: null, approved_by: null, approved_at: null, required_hours: 72 },
    source_selection: { camera_ids: [], start: null, end: null },
    readiness_request: 'config/validation/release-request.example.json' }
}
export function parseStudy(text: string, expected: StudyDocument): StudyDocument {
  if (new TextEncoder().encode(text).length > 4 * 1024 * 1024) throw new Error('Study evidence exceeds the 4 MiB limit.')
  const value = JSON.parse(text)
  if (!value || Array.isArray(value) || value.study_id !== expected.study_id || value.revision !== expected.revision) {
    throw new Error('Keep the saved study ID and revision. Reload saved state to resolve a version conflict.')
  }
  const selection = value.source_selection
  if (!selection || !Array.isArray(selection.camera_ids) || selection.camera_ids.some((id: unknown) => typeof id !== 'string')
    || ![selection.start, selection.end].every((time) => time === null || typeof time === 'string')) {
    throw new Error('Source selection requires camera_ids and start/end timestamps or null values.')
  }
  return value as StudyDocument // The API validates the complete evidence schema.
}
async function request<T>(path: string, method = 'GET', body?: unknown, signal?: AbortSignal): Promise<T> {
  const controller = new AbortController()
  const abort = () => controller.abort(signal?.reason)
  if (signal?.aborted) abort(); else signal?.addEventListener('abort', abort, { once: true })
  const timer = setTimeout(() => controller.abort(new DOMException('Request timed out', 'TimeoutError')), 90_000)
  try {
    const response = await fetch(base + path, { method, signal: controller.signal, cache: 'no-store',
      headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body) })
    const data = await response.json().catch(() => null)
    if (!response.ok) throw new StudyApiError(response.status,
      typeof data?.detail === 'string' ? data.detail : data?.detail?.message ?? `Study request failed (${response.status})`)
    if (!data || typeof data !== 'object') throw new Error('The server did not return a confirmed study result.')
    return data as T
  } finally { clearTimeout(timer); signal?.removeEventListener('abort', abort) }
}
const path = (id: string) => `/api/studies/${encodeURIComponent(id)}`
export const listStudies = (signal?: AbortSignal) => request<{ items: StudyDocument[] }>('/api/studies', 'GET', undefined, signal)
export const getStudy = (id: string, signal?: AbortSignal) => request<{ study: StudyDocument }>(path(id), 'GET', undefined, signal)
export const createStudy = (study: StudyDocument, signal?: AbortSignal) => request<{ study: StudyDocument }>('/api/studies', 'POST', study, signal)
export const saveStudy = (study: StudyDocument, expectedRevision: number, signal?: AbortSignal) =>
  request<{ study: StudyDocument }>(path(study.study_id), 'PUT', { expected_revision: expectedRevision, study }, signal)
export const evaluateStudy = (id: string, signal?: AbortSignal) =>
  request<{ evaluation: StudyEvaluation }>(path(id) + '/evaluate', 'POST', {}, signal)
export const packageStudy = (id: string, signal?: AbortSignal) =>
  request<{ manifest: StudyPackage }>(path(id) + '/package', 'POST', {}, signal)
export const startStudyPackageJob = (study: StudyDocument, jobId: string, signal?: AbortSignal) =>
  request<{ job: StudyPackageJob }>(path(study.study_id) + '/package-jobs', 'POST',
    { expected_revision: study.revision, job_id: jobId }, signal)
export const getStudyPackageJob = (id: string, jobId: string, signal?: AbortSignal) =>
  request<{ job: StudyPackageJob }>(path(id) + `/package-jobs/${encodeURIComponent(jobId)}`, 'GET', undefined, signal)
export const rehearseStudyRecovery = (id: string, signal?: AbortSignal) =>
  request<{ recovery: Record<string, unknown> }>(path(id) + '/recovery', 'POST', {}, signal)
export const recordStudyFile = (study: StudyDocument, source: string, startedAt: string, duration: number, signal?: AbortSignal) =>
  request<{ study: StudyDocument; segment: unknown }>(path(study.study_id) + '/recording', 'POST',
    { expected_revision: study.revision, source, started_at: startedAt, duration_seconds: duration }, signal)
export const importRecordingManifest = (study: StudyDocument, manifestRef: string, signal?: AbortSignal) =>
  request<{ study: StudyDocument; imported_segments: number; manifest_ref: string }>(path(study.study_id) + '/recording-manifest', 'POST',
    { expected_revision: study.revision, manifest_ref: manifestRef }, signal)
export const importSpeedObservations = (study: StudyDocument, traceRef: string, calibrationId: string, signal?: AbortSignal) =>
  request<{ study: StudyDocument; imported_samples: number; excluded: unknown; provenance: unknown }>(path(study.study_id) + '/speed-observations', 'POST',
    { expected_revision: study.revision, trace_ref: traceRef, calibration_id: calibrationId }, signal)
export const studyFileUrl = (id: string, packageId: string, filename: string) =>
  base + path(id) + `/files/${encodeURIComponent(packageId)}/${encodeURIComponent(filename)}`

export function metric(value: unknown): string {
  return typeof value === 'number' && Number.isFinite(value) ? `${(value * 100).toFixed(1)}%` : 'Not established'
}
export function mergeStudies(current: StudyDocument[], incoming: StudyDocument[]): StudyDocument[] {
  const items = new Map(current.map((item) => [item.study_id, item]))
  for (const item of incoming) {
    const saved = items.get(item.study_id)
    if (!saved || item.revision >= saved.revision) items.set(item.study_id, item)
  }
  return [...items.values()]
}
