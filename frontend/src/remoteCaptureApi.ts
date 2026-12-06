export type RemoteRunState = 'starting' | 'recording' | 'stopping' | 'stopped' | 'failed'
export type RecordingStatus = 'pending' | 'recording' | 'complete' | 'partial' | 'unavailable'
export type AnalysisStatus = 'unknown' | 'starting' | 'running' | 'failed' | 'stopped'
export type StudyStatus = 'unknown' | 'not_assigned' | 'pending' | 'active' | 'closing' | 'journaled' | 'failed'
export type RemoteRun = {
  id: string
  session_id: string | null
  state: RemoteRunState
  frames_analysed: number
  chunks_saved: number
  bytes_saved: number
  recording_status: RecordingStatus
  analysis_status: AnalysisStatus
  analysis_reason: string | null
  study_status: StudyStatus
  study_reason: string | null
  reason: string | null
  download_available?: boolean
}
export type RemoteFrame = {
  sequence: number
  session_id: string
  frame_id: number
  image_jpeg_base64: string
  objects: unknown[]
}
export type RemoteFrameInput = {
  sequence: number
  browser_media_time: number
  source_width: number
  source_height: number
  width: number
  height: number
  image_jpeg_base64: string
}
type Invite = { invite_id: string; camera_id: string | null; expires_at: string; state: string }
export type RemoteInviteList = { invites: Invite[]; active_run: RemoteRun | null; recent_runs?: RemoteRun[] }
export type GuestAccess = { access_token: string; camera_name: string | null }

const guestPath = '/api/remote'
const adminPath = '/api/remote-admin'
const requestTimeoutMs = 10_000
const mediaAttemptTimeoutMs = 5_000
const runStates: RemoteRunState[] = ['starting', 'recording', 'stopping', 'stopped', 'failed']
const recordingStates: RecordingStatus[] = ['pending', 'recording', 'complete', 'partial', 'unavailable']
const analysisStates: AnalysisStatus[] = ['unknown', 'starting', 'running', 'failed', 'stopped']
const studyStates: StudyStatus[] = ['unknown', 'not_assigned', 'pending', 'active', 'closing', 'journaled', 'failed']
const uuid = /^[\da-f]{8}-[\da-f]{4}-[\da-f]{4}-[\da-f]{4}-[\da-f]{12}$/i
const base64 = /^[A-Za-z0-9+/]+={0,2}$/

export class RemoteRequestError extends Error {
  constructor(readonly status: number, readonly code: string, message: string) { super(message) }
}

function object(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('The capture server returned an invalid response.')
  return value as Record<string, unknown>
}

function serverCount(value: unknown): number {
  if (typeof value !== 'number' || !Number.isSafeInteger(value) || value < 0) throw new Error('The capture server returned an invalid total.')
  return value
}

function serverRun(value: unknown, expectedId?: string): RemoteRun {
  const item = object(value)
  const { id, session_id, state, recording_status, reason, download_available,
    analysis_status = 'unknown', analysis_reason = null, study_status = 'unknown', study_reason = null } = item
  if (typeof id !== 'string' || !uuid.test(id) || (expectedId !== undefined && id !== expectedId)
    || (session_id !== null && (typeof session_id !== 'string' || !uuid.test(session_id)))
    || !runStates.includes(state as RemoteRunState) || !recordingStates.includes(recording_status as RecordingStatus)
    || !analysisStates.includes(analysis_status as AnalysisStatus) || !studyStates.includes(study_status as StudyStatus)
    || (analysis_reason !== null && typeof analysis_reason !== 'string')
    || (study_reason !== null && typeof study_reason !== 'string')
    || (reason !== null && typeof reason !== 'string')) throw new Error('The capture server returned an invalid run.')
  return {
    id, session_id, state: state as RemoteRunState, recording_status: recording_status as RecordingStatus, reason,
    analysis_status: analysis_status as AnalysisStatus, analysis_reason,
    study_status: study_status as StudyStatus, study_reason,
    frames_analysed: serverCount(item.frames_analysed), chunks_saved: serverCount(item.chunks_saved),
    bytes_saved: serverCount(item.bytes_saved), download_available: download_available === true,
  }
}

async function request(path: string, {
  token, body, method, signal, keepalive, timeoutMs = requestTimeoutMs,
}: { token?: string; body?: unknown; method?: 'POST' | 'DELETE'; signal?: AbortSignal; keepalive?: boolean; timeoutMs?: number } = {}): Promise<unknown> {
  const headers = new Headers({ Accept: 'application/json' })
  if (token) headers.set('Authorization', 'Bearer ' + token)
  if (body !== undefined) headers.set('Content-Type', 'application/json')
  const timeout = AbortSignal.timeout(timeoutMs)
  const requestSignal = signal ? AbortSignal.any([signal, timeout]) : timeout
  const response = await fetch(path, {
    method: method ?? 'GET',
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
    signal: requestSignal,
    cache: 'no-store',
    credentials: 'omit',
    redirect: 'error',
    keepalive,
  })
  if (response.status === 204) return null
  const json = await response.json().catch((error: unknown) => {
    requestSignal.throwIfAborted()
    if (response.ok && error instanceof TypeError) throw error
    return null
  })
  if (!response.ok) {
    const detail = json?.detail
    const code = typeof detail?.code === 'string' ? detail.code : ''
    const message = typeof detail?.message === 'string' ? detail.message : 'The capture request failed (' + response.status + ').'
    throw new RemoteRequestError(response.status, code, message)
  }
  return json
}

function runPath(id: string) { return guestPath + '/runs/' + encodeURIComponent(id) }

export async function redeemRemoteInvite(invitation: string): Promise<GuestAccess> {
  const result = object(await request(guestPath + '/redeem', { method: 'POST', body: { token: invitation } }))
  if (typeof result.access_token !== 'string' || !result.access_token
    || (result.camera_name !== null && (typeof result.camera_name !== 'string' || !result.camera_name))) {
    throw new Error('The capture server returned an invalid invitation.')
  }
  return { access_token: result.access_token, camera_name: result.camera_name }
}

export async function startRemoteRun(token: string, requestId: string, signal: AbortSignal): Promise<RemoteRun> {
  const result = object(await request(guestPath + '/start', { token, method: 'POST', body: { request_id: requestId }, signal }))
  return serverRun(result.run)
}

export async function getRemoteRun(token: string, id: string, signal: AbortSignal, confirmingStop = false): Promise<RemoteRun> {
  const result = object(await request(runPath(id), {
    token, signal, timeoutMs: confirmingStop ? mediaAttemptTimeoutMs : requestTimeoutMs,
  }))
  return serverRun(result.run, id)
}

export async function renewRemoteRun(token: string, id: string, signal: AbortSignal): Promise<RemoteRun> {
  const result = object(await request(runPath(id) + '/lease', {
    token, method: 'POST', body: {}, signal, timeoutMs: mediaAttemptTimeoutMs,
  }))
  return serverRun(result.run, id)
}

export async function postRemoteChunk(token: string, id: string, sequence: number, videoBase64: string, signal: AbortSignal): Promise<RemoteRun> {
  const result = object(await request(runPath(id) + '/chunk', {
    token, method: 'POST', body: { sequence, video_base64: videoBase64 }, signal, timeoutMs: mediaAttemptTimeoutMs,
  }))
  const run = serverRun(result.run, id)
  if (run.chunks_saved < sequence) throw new Error('The server did not acknowledge the recording chunk.')
  return run
}

export async function postRemoteFrame(token: string, id: string, payload: RemoteFrameInput, signal: AbortSignal): Promise<{ run: RemoteRun; frame: RemoteFrame }> {
  const result = object(await request(runPath(id) + '/frame', {
    token, method: 'POST', body: payload, signal, timeoutMs: payload.sequence === 1 ? mediaAttemptTimeoutMs : 3_000,
  }))
  const run = serverRun(result.run, id)
  const image = object(result.frame)
  if (result.sequence !== payload.sequence || image.sequence !== payload.sequence || image.session_id !== run.session_id
    || typeof image.session_id !== 'string' || !uuid.test(image.session_id)
    || typeof image.image_jpeg_base64 !== 'string' || !image.image_jpeg_base64.startsWith('/9j/')
    || image.image_jpeg_base64.length > 1_398_104 || !base64.test(image.image_jpeg_base64)
    || !Array.isArray(image.objects) || image.objects.length > 1000) throw new Error('The server returned an invalid analysed frame.')
  return { run, frame: {
    sequence: payload.sequence, session_id: image.session_id, frame_id: serverCount(image.frame_id),
    image_jpeg_base64: image.image_jpeg_base64, objects: image.objects,
  } }
}

export async function stopRemoteRun(token: string, id: string, sequence: number, complete: boolean, signal?: AbortSignal, keepalive = false): Promise<RemoteRun> {
  const result = object(await request(runPath(id) + '/stop', {
    token, method: 'POST', body: { final_sequence: sequence, complete }, signal, keepalive,
    timeoutMs: mediaAttemptTimeoutMs,
  }))
  return serverRun(result.run, id)
}

export async function listRemoteInvites(signal: AbortSignal): Promise<RemoteInviteList> {
  const result = object(await request(adminPath + '/invites', { signal }))
  if (!Array.isArray(result.invites)) throw new Error('The capture server returned an invalid invitation list.')
  return {
    invites: result.invites as Invite[],
    active_run: result.active_run === null ? null : serverRun(result.active_run),
    recent_runs: Array.isArray(result.recent_runs) ? result.recent_runs.map((run) => serverRun(run)) : [],
  }
}

export async function createRemoteInvite(cameraId?: string): Promise<{ invite_id: string; token: string; expires_at: string }> {
  const result = object(await request(adminPath + '/invites', {
    method: 'POST', body: cameraId === undefined ? {} : { camera_id: cameraId, confirm_viewpoint: true },
  }))
  if (typeof result.invite_id !== 'string' || !uuid.test(result.invite_id)
    || typeof result.token !== 'string' || !result.token || typeof result.expires_at !== 'string') {
    throw new Error('The capture server returned an invalid invitation.')
  }
  return { invite_id: result.invite_id, token: result.token, expires_at: result.expires_at }
}

export async function revokeRemoteInvite(id: string): Promise<void> {
  await request(adminPath + '/invites/' + encodeURIComponent(id), { method: 'DELETE' })
}

export function remoteRecordingUrl(id: string) {
  return adminPath + '/runs/' + encodeURIComponent(id) + '/recording'
}
