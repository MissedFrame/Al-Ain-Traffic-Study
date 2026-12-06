import {
  getRemoteRun, postRemoteChunk, postRemoteFrame, RemoteRequestError, renewRemoteRun, startRemoteRun, stopRemoteRun,
} from './remoteCaptureApi'
import type { RemoteFrame, RemoteFrameInput, RemoteRun } from './remoteCaptureApi'

type Phase = 'ready' | 'permission' | 'previewing' | 'starting' | 'recording' | 'stopping'
type CameraChoice = { id: string; label: string }
export type RemoteCaptureSnapshot = {
  phase: Phase
  run: RemoteRun | null
  frame: RemoteFrame | null
  error: string | null
  analysisNotice: string | null
  devices: CameraChoice[]
  selectedDeviceId: string
  previewReady: boolean
}
export const idleRemoteCapture: RemoteCaptureSnapshot = {
  phase: 'ready', run: null, frame: null, error: null, analysisNotice: null,
  devices: [], selectedDeviceId: '', previewReady: false,
}

const recorderMime = 'video/webm;codecs=vp8'
const browserCameraId = 'default'
const previewConstraints: MediaTrackConstraints = {
  width: { ideal: 1280, max: 1280 }, height: { ideal: 720, max: 1280 },
  frameRate: { ideal: 24, max: 30 },
}
const chunkLimit = 2 * 1024 * 1024
const batchTargetBytes = 1024 * 1024
const recorderSliceMs = 2_000
const frameLimit = 1024 * 1024
const queueLimit = 6 * 1024 * 1024
const sampleIntervalMs = 500
const heartbeatIntervalMs = 4_000
const mediaRetryWindowMs = 24_000
const uploadIdleLimitMs = 30_000
const stateOrder = { starting: 0, recording: 1, stopping: 2, stopped: 3, failed: 3 }

type Take = {
  lifecycle: AbortController
  startup: AbortController
  frames: AbortController
  uploads: AbortController
  admission?: Promise<RemoteRun>
  run: RemoteRun | null
  stream: MediaStream | null
  recorder: MediaRecorder | null
  recorderDone: Promise<void> | null
  recorderStarted: boolean
  receivingChunks: boolean
  stopTask: Promise<void> | null
  stopSubmitted: boolean
  failure: string | null
  uploadFailure: boolean
  uploadQueue: Promise<void>
  pendingChunks: Blob[]
  queuedBytes: number
  chunkSequence: number
  savedSequence: number
  frameSequence: number
  framePending: boolean
  analysisBlocked: boolean
  lastMediaTime: number
  lastMediaAdvance: number
  leaseTimer: number
  frameTimer: number
  renewing: boolean
}

function isTerminal(run: RemoteRun) { return run.state === 'stopped' || run.state === 'failed' }
function hasRecordingOutcome(run: RemoteRun) {
  return run.recording_status === 'complete' || run.recording_status === 'partial' || run.recording_status === 'unavailable'
}
function isFinishedSaving(run: RemoteRun) { return isTerminal(run) || hasRecordingOutcome(run) }
function text(error: unknown) { return error instanceof Error ? error.message : 'The camera operation could not complete.' }
function timedOut(error: unknown) {
  return ((error instanceof DOMException || error instanceof Error) && error.name === 'TimeoutError')
    || (error instanceof RemoteRequestError && error.status === 408)
}
function cameraError(error: unknown) {
  switch (error instanceof DOMException || error instanceof Error ? error.name : '') {
    case 'NotAllowedError': return 'Camera access was blocked. Allow camera access for this site and in your system settings, then try again.'
    case 'NotReadableError': return 'Chrome or Edge could not open this device. Choose another camera from the list, or check your browser’s default camera and try again.'
    case 'NotFoundError': return 'No camera was found. Connect a camera and try again.'
    case 'OverconstrainedError': return 'This camera could not supply a supported video size or frame rate. Try another camera.'
    default: return text(error)
  }
}
function retryable(error: unknown) {
  return timedOut(error) || error instanceof TypeError
    || (error instanceof RemoteRequestError
      && (error.status === 429 || error.status >= 500 || (error.status === 409 && error.code === 'operation_in_progress')))
}
function pause(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    signal.throwIfAborted()
    const cancel = () => { window.clearTimeout(timer); reject(signal.reason) }
    const timer = window.setTimeout(() => { signal.removeEventListener('abort', cancel); resolve() }, ms)
    signal.addEventListener('abort', cancel, { once: true })
  })
}

async function retry<T>(call: () => Promise<T>, signal: AbortSignal, until: number, onRetry?: () => void): Promise<T> {
  let delay = 350
  while (true) {
    signal.throwIfAborted()
    try { return await call() } catch (error) {
      if (!retryable(error) || performance.now() + delay >= until) throw error
      if (signal.aborted) throw signal.reason
      onRetry?.()
      await pause(delay, signal)
      delay = Math.min(delay * 2, 1_400)
    }
  }
}

async function settledWithin(work: Promise<void>, ms: number): Promise<boolean> {
  let timer = 0
  try {
    return await Promise.race([
      work.then(() => true, () => false),
      new Promise<boolean>((resolve) => { timer = window.setTimeout(() => resolve(false), ms) }),
    ])
  } finally { window.clearTimeout(timer) }
}

function clearTracks(stream: MediaStream | null) {
  for (const track of stream?.getTracks() ?? []) {
    track.onended = null
    track.onmute = null
    track.stop()
  }
}

async function toBase64(blob: Blob): Promise<string> {
  const bytes = new Uint8Array(await blob.arrayBuffer())
  const parts: string[] = []
  for (let offset = 0; offset < bytes.length; offset += 32768) {
    parts.push(String.fromCharCode(...bytes.subarray(offset, offset + 32768)))
  }
  return btoa(parts.join(''))
}

function stepSize(width: number, height: number): number {
  while (height > 0) [width, height] = [height, width % height]
  return width
}

function framePlane(width: number, height: number) {
  const divisor = stepSize(width, height)
  const unitWidth = width / divisor
  const unitHeight = height / divisor
  const steps = Math.max(1, Math.floor(Math.min(1, 640 / Math.max(width, height)) * divisor))
  return { width: unitWidth * steps, height: unitHeight * steps }
}

function jpeg(canvas: HTMLCanvasElement): Promise<Blob> {
  return new Promise((resolve, reject) => {
    canvas.toBlob((blob) => {
      if (!blob || blob.type !== 'image/jpeg' || blob.size > frameLimit) reject(new Error('The camera sample could not be encoded within the analysis frame limit.'))
      else resolve(blob)
    }, 'image/jpeg', 0.72)
  })
}

/** Guest preview and server recording have separate controls. */
export function createRemoteCapture({ video, token, onChange }: {
  video: HTMLVideoElement
  token: string
  onChange: (snapshot: RemoteCaptureSnapshot) => void
}) {
  let current: Take | null = null
  let disposed = false
  let view = idleRemoteCapture
  let previewGeneration = 0
  let previewStream: MediaStream | null = null
  let watchingDevices = false

  const owns = (take: Take) => current === take && !disposed
  function publish(patch: Partial<RemoteCaptureSnapshot>) {
    view = { ...view, ...patch }
    if (!disposed) onChange(view)
  }

  function clearPreview() {
    previewGeneration += 1
    clearTracks(previewStream)
    previewStream = null
    if (!current) {
      video.pause()
      video.srcObject = null
    }
  }

  function currentPreview(generation: number) {
    return !disposed && !current && generation === previewGeneration
  }

  function previewFailed(generation: number, message: string) {
    if (!currentPreview(generation)) return
    clearPreview()
    publish({ phase: 'ready', selectedDeviceId: '', previewReady: false, error: message })
    handleDeviceChange()
  }

  async function cameraChoices() {
    const devices = await navigator.mediaDevices.enumerateDevices()
    return devices.filter((device) => device.kind === 'videoinput' && device.deviceId
      && device.deviceId !== 'default' && device.deviceId !== 'communications').map((device, index) => ({
      id: device.deviceId, label: device.label || 'Camera ' + (index + 1),
    }))
  }

  function handleDeviceChange() {
    const generation = previewGeneration
    void cameraChoices().then((devices) => {
      if (disposed || generation !== previewGeneration) return
      // The device list can hide identifiers while the granted stream remains live.
      const selected = view.devices.find((device) => device.id === view.selectedDeviceId)
      if (selected && !devices.some((device) => device.id === selected.id)) devices.unshift(selected)
      publish({ devices })
    }).catch(() => {
      // An enumeration failure alone does not identify which track was lost.
    })
  }

  async function previewDevice(generation: number, id?: string) {
    if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) {
      throw new Error('Camera access requires the secure invitation URL.')
    }
    if (typeof MediaRecorder === 'undefined' || !MediaRecorder.isTypeSupported(recorderMime)) {
      throw new Error('Open the invitation in Chrome or Edge with VP8 WebM recording support.')
    }
    const exactId = id && id !== browserCameraId ? id : undefined
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: false,
      video: exactId ? { ...previewConstraints, deviceId: { exact: exactId } } : previewConstraints,
    })
    if (!currentPreview(generation)) {
      clearTracks(stream)
      return
    }
    previewStream = stream
    const track = stream.getVideoTracks()[0]
    const actualId = track?.getSettings().deviceId
    if (!track || track.readyState !== 'live' || (exactId && actualId && actualId !== exactId)) {
      throw new Error('The selected camera did not provide a live preview.')
    }
    const selectedDeviceId = actualId || exactId || browserCameraId
    const devices = view.devices.some((device) => device.id === selectedDeviceId) ? view.devices
      : [{ id: selectedDeviceId, label: track.label || 'Browser camera' }, ...view.devices]
    track.onended = () => previewFailed(generation, 'The camera disconnected or permission was withdrawn. Choose or enable a camera to continue.')
    if (!watchingDevices) {
      navigator.mediaDevices.addEventListener?.('devicechange', handleDeviceChange)
      watchingDevices = true
    }
    publish({ phase: 'previewing', selectedDeviceId, devices })
    handleDeviceChange()
    video.srcObject = stream
    const playing = await settledWithin(video.play(), 12_000)
    if (!currentPreview(generation)) return
    if (!playing || track.readyState !== 'live' || video.readyState < 2 || !video.videoWidth || !video.videoHeight) {
      throw new Error('The camera preview did not start. Keep this tab visible and try another camera if available.')
    }
    publish({ phase: 'ready', previewReady: true })
  }

  function enable() {
    if (disposed || current || view.phase === 'permission') return
    clearPreview()
    const generation = previewGeneration
    publish({ ...idleRemoteCapture, phase: 'permission' })
    void previewDevice(generation).catch((error: unknown) => previewFailed(generation, cameraError(error)))
  }

  function selectDevice(id: string) {
    if (disposed || current || view.phase === 'permission') return
    clearPreview()
    if (!view.devices.some((device) => device.id === id)) {
      publish({ phase: 'ready', selectedDeviceId: '', previewReady: false })
      return
    }
    const generation = previewGeneration
    publish({ phase: 'previewing', selectedDeviceId: id, previewReady: false, error: null })
    void previewDevice(generation, id).catch((error: unknown) => previewFailed(generation, cameraError(error)))
  }

  function update(take: Take, incoming: RemoteRun) {
    if (!owns(take)) return
    const previous = take.run
    if (previous && (incoming.id !== previous.id || (previous.session_id && incoming.session_id !== previous.session_id))) {
      throw new Error('The capture changed server identity. Please start again.')
    }
    if (previous && stateOrder[incoming.state] < stateOrder[previous.state]) return
    const run = { ...incoming }
    if (previous) {
      run.frames_analysed = Math.max(previous.frames_analysed, run.frames_analysed)
      run.chunks_saved = Math.max(previous.chunks_saved, run.chunks_saved)
      run.bytes_saved = Math.max(previous.bytes_saved, run.bytes_saved)
      if (hasRecordingOutcome(previous)) {
        run.recording_status = previous.recording_status
        run.download_available = previous.download_available
      }
      if (previous.analysis_status === 'failed' || (previous.analysis_status === 'stopped' && run.analysis_status !== 'failed')) {
        run.analysis_status = previous.analysis_status
        run.analysis_reason = previous.analysis_reason
      }
      const studyRecovered = previous.study_reason === 'study_session_close_failed' && run.study_status === 'journaled'
      if (previous.study_status === 'journaled' || (previous.study_status === 'failed' && !studyRecovered)) {
        run.study_status = previous.study_status
        run.study_reason = previous.study_reason
      }
    }
    take.run = run
    if (take.run.state !== 'starting') take.startup.abort()
    publish({ run: take.run })
    if (run.analysis_status === 'failed' && !take.analysisBlocked) {
      stopAnalysis(take, 'Live analysis stopped. Video recording is still active.')
    }
  }

  function releaseSource(take: Take) {
    clearTracks(take.stream)
    take.stream = null
    if (current === take) {
      video.pause()
      video.srcObject = null
    }
  }

  function stopSamples(take: Take) {
    window.clearInterval(take.frameTimer)
    take.frames.abort()
  }

  function stopAnalysis(take: Take, message: string) {
    take.analysisBlocked = true
    take.frames.abort()
    if (!take.stopTask) publish({ analysisNotice: message })
  }

  function clean(take: Take) {
    stopSamples(take)
    window.clearInterval(take.leaseTimer)
    take.startup.abort()
    take.lifecycle.abort()
    take.uploads.abort()
    if (take.recorder) {
      take.recorder.ondataavailable = null
      take.recorder.onstop = null
      take.recorder.onerror = null
    }
    releaseSource(take)
  }

  function fail(take: Take, reason: string) {
    if (!owns(take)) return
    take.failure ??= reason
    publish({ error: take.failure })
    end(take, false)
  }

  function saveChunk(take: Take, blob: Blob) {
    if (!owns(take) || !take.run || !take.receivingChunks || take.uploadFailure || take.uploads.signal.aborted || blob.size === 0) return
    if (blob.size > chunkLimit || take.queuedBytes + blob.size > queueLimit) {
      take.uploadFailure = true
      fail(take, 'Recording uploads fell behind. The server may retain a partial recording.')
      return
    }
    const id = take.run.id
    take.pendingChunks.push(blob)
    take.queuedBytes += blob.size
    take.uploadQueue = take.uploadQueue.then(async () => {
      const signal = take.uploads.signal
      const first = take.pendingChunks.shift()
      if (!first || signal.aborted) return
      const parts = [first]
      let bytes = first.size
      let next = take.pendingChunks[0]
      while (next && bytes + next.size <= batchTargetBytes) {
        take.pendingChunks.shift()
        parts.push(next)
        bytes += next.size
        next = take.pendingChunks[0]
      }
      const sequence = ++take.chunkSequence
      try {
        // Group unsent recorder blobs without changing their concatenated WebM bytes.
        const data = await toBase64(parts.length === 1 ? first : new Blob(parts))
        const run = await retry(() => postRemoteChunk(token, id, sequence, data, signal), signal,
          performance.now() + mediaRetryWindowMs)
        take.savedSequence = sequence
        update(take, run)
        if (run.state === 'stopping' || isTerminal(run)) fail(take, run.reason ?? 'The server ended capture.')
      } finally {
        take.queuedBytes -= bytes
      }
    }).catch((error: unknown) => {
      if (take.uploads.signal.aborted) return
      take.uploadFailure = true
      take.uploads.abort()
      fail(take, timedOut(error)
        ? 'The video upload timed out. The host may have saved part of the recording.'
        : text(error))
    })
  }

  async function sendSample(take: Take, canvas: HTMLCanvasElement, mediaTime: number, sourceWidth: number, sourceHeight: number) {
    const signal = take.frames.signal
    take.framePending = true
    try {
      const context = canvas.getContext('2d')
      if (!context) throw new Error('Browser frame sampling is unavailable.')
      context.drawImage(video, 0, 0, canvas.width, canvas.height)
      const data = await toBase64(await jpeg(canvas))
      if (!owns(take) || signal.aborted || !take.run) return
      const id = take.run.id
      const payload: RemoteFrameInput = {
        sequence: ++take.frameSequence, browser_media_time: mediaTime,
        source_width: sourceWidth, source_height: sourceHeight, width: canvas.width, height: canvas.height,
        image_jpeg_base64: data,
      }
      const result = await retry(() => postRemoteFrame(token, id, payload, signal), signal, Infinity, () => {
        if (owns(take) && !view.analysisNotice) {
          publish({ analysisNotice: 'Reconnecting live analysis. Video recording is still active.' })
        }
      })
      if (!owns(take) || signal.aborted) return
      update(take, result.run)
      if (take.run.state === 'recording' && !signal.aborted) publish({ frame: result.frame, analysisNotice: null })
      else if (take.run.state === 'stopping' || isTerminal(take.run)) fail(take, take.run.reason ?? 'The server ended capture.')
    } catch (error) {
      if (!signal.aborted && owns(take)) {
        if (error instanceof RemoteRequestError
          && ([401, 403, 404].includes(error.status) || error.code === 'run_not_recording')) {
          fail(take, text(error))
        } else {
          // A rejected analysis sequence cannot be replaced by a different frame.
          stopAnalysis(take, 'Live analysis stopped. Video recording is still active. ' + text(error))
        }
      }
    } finally { take.framePending = false }
  }

  function sample(take: Take) {
    const sourceWidth = video.videoWidth
    const sourceHeight = video.videoHeight
    if (sourceWidth <= 0 || sourceHeight <= 0 || sourceWidth > 1280 || sourceHeight > 1280) {
      throw new Error('The browser camera did not provide a supported video size.')
    }
    const size = framePlane(sourceWidth, sourceHeight)
    const canvas = document.createElement('canvas')
    canvas.width = size.width
    canvas.height = size.height
    take.lastMediaAdvance = performance.now()
    take.frameTimer = window.setInterval(() => {
      if (!owns(take)) return
      if (video.videoWidth !== sourceWidth || video.videoHeight !== sourceHeight) {
        fail(take, 'The camera video size changed. Start another capture to use the new size.')
        return
      }
      const mediaTime = video.currentTime
      if (video.readyState < 2 || !Number.isFinite(mediaTime) || mediaTime <= take.lastMediaTime) {
        if (performance.now() - take.lastMediaAdvance > 10_000) fail(take, 'The camera stopped delivering new video.')
        return
      }
      take.lastMediaAdvance = performance.now()
      take.lastMediaTime = mediaTime
      if (take.framePending || take.analysisBlocked) return
      void sendSample(take, canvas, mediaTime, sourceWidth, sourceHeight)
    }, sampleIntervalMs)
  }

  function renew(take: Take) {
    let lastRenewal = performance.now()
    take.leaseTimer = window.setInterval(() => {
      if (!owns(take) || take.renewing || !take.run || take.run.state === 'stopping' || isTerminal(take.run)) return
      take.renewing = true
      void renewRemoteRun(token, take.run.id, take.lifecycle.signal).then((run) => {
        if (!owns(take)) return
        lastRenewal = performance.now()
        update(take, run)
        if (!take.stopTask && (run.state === 'stopping' || isTerminal(run))) {
          fail(take, run.reason ?? 'The server ended capture.')
        }
      }).catch((error: unknown) => {
        if (!owns(take) || take.stopTask) return
        if (!retryable(error) || performance.now() - lastRenewal > 34_000) {
          fail(take, timedOut(error) ? 'The connection to the host timed out. Check the host’s recent recordings.' : text(error))
        }
      }).finally(() => { take.renewing = false })
    }, heartbeatIntervalMs)
  }

  async function open(take: Take) {
    const stream = take.stream
    if (!stream) throw new Error('Choose a camera and wait for its preview first.')
    const track = stream.getVideoTracks()[0]
    if (!track || track.readyState !== 'live') throw new Error('No live video camera was granted.')
    track.onended = () => fail(take, 'The browser camera was disconnected or permission was withdrawn.')
    track.onmute = () => fail(take, 'The browser camera stopped providing video.')
    const recorder = new MediaRecorder(stream, { mimeType: recorderMime, videoBitsPerSecond: 1_200_000 })
    take.recorder = recorder
    take.recorderDone = new Promise((resolve) => {
      recorder.onstop = () => {
        resolve()
        if (!take.stopTask) fail(take, 'The browser stopped recording the camera.')
      }
    })
    recorder.ondataavailable = (event) => saveChunk(take, event.data)
    recorder.onerror = () => fail(take, 'The browser could not continue recording video.')
    publish({ phase: 'starting' })
    const requestId = crypto.randomUUID()
    const signal = take.lifecycle.signal
    take.admission = retry(() => startRemoteRun(token, requestId, signal), signal,
      performance.now() + mediaRetryWindowMs)
    update(take, await take.admission)
    if (!owns(take) || take.stopTask || !take.run) return
    renew(take)
    const deadline = performance.now() + 90_000
    const startupSignal = take.startup.signal
    while (owns(take) && !take.stopTask && take.run.state === 'starting') {
      if (performance.now() > deadline) throw new Error('The server did not start analysis in time.')
      try {
        await pause(800, startupSignal)
        startupSignal.throwIfAborted()
        const run = await getRemoteRun(token, take.run.id, startupSignal)
        startupSignal.throwIfAborted()
        update(take, run)
      } catch (error) {
        if (startupSignal.aborted) break
        if (!retryable(error)) throw error
      }
    }
    if (!owns(take) || take.stopTask) return
    if (take.run.state !== 'recording') throw new Error(take.run.reason ?? 'The server could not start capture.')
    take.receivingChunks = true
    recorder.start(recorderSliceMs)
    take.recorderStarted = true
    sample(take)
    publish({ phase: 'recording' })
  }

  async function confirmStop(take: Take, runId: string, finalSequence: number, complete: boolean) {
    const signal = take.lifecycle.signal
    const deadline = performance.now() + 210_000
    while (owns(take) && take.run && !isFinishedSaving(take.run)) {
      if (performance.now() >= deadline) {
        throw new Error('The host did not confirm the recording status. Check Recent recordings on the host.')
      }
      if (take.run.state !== 'stopping') {
        try { update(take, await stopRemoteRun(token, runId, finalSequence, complete, signal)) }
        catch (error) { if (!retryable(error) || signal.aborted) throw error }
      }
      if (!owns(take) || !take.run || isFinishedSaving(take.run)) return
      await pause(1_500, signal)
      try { update(take, await getRemoteRun(token, runId, signal, true)) }
      catch (error) { if (!retryable(error) || signal.aborted) throw error }
    }
  }

  async function finalize(take: Take, tryComplete: boolean) {
    try {
      let recorderDrained = false
      if (take.recorderStarted && take.recorder && take.recorderDone) {
        if (take.recorder.state !== 'inactive') take.recorder.stop()
        recorderDrained = await settledWithin(take.recorderDone, 2_000)
      }
      take.receivingChunks = false
      releaseSource(take)
      if (take.admission && !take.run) {
        try { update(take, await take.admission) }
        catch (error) {
          if (owns(take) && retryable(error)) {
            publish({ error: view.error ?? 'The camera is off. Server admission could not be confirmed. The operator can check for a remaining run.' })
          }
        }
      }
      if (!owns(take)) return
      let acknowledged = take.savedSequence
      while (!await settledWithin(take.uploadQueue, uploadIdleLimitMs)) {
        if (!owns(take)) return
        if (take.savedSequence === acknowledged) {
          take.uploadFailure = true
          take.uploads.abort()
          break
        }
        acknowledged = take.savedSequence
      }
      if (!take.run || isFinishedSaving(take.run)) return
      const { id } = take.run
      const complete = tryComplete && !take.failure && recorderDrained && !take.uploadFailure
        && take.pendingChunks.length === 0 && take.savedSequence > 0 && take.savedSequence === take.chunkSequence
      const finalSequence = take.savedSequence
      take.stopSubmitted = true
      await confirmStop(take, id, finalSequence, complete)
    } catch (error) {
      if (owns(take)) publish({ error: view.error ?? (timedOut(error)
        ? 'The host did not confirm the recording status. Check Recent recordings on the host.'
        : text(error)) })
    } finally {
      clean(take)
      if (owns(take)) {
        current = null
        publish({ phase: 'ready', previewReady: false, selectedDeviceId: '' })
      }
    }
  }

  function end(take: Take, tryComplete: boolean) {
    if (take.stopTask) return
    take.stopTask = Promise.resolve().then(() => finalize(take, tryComplete))
    take.startup.abort()
    stopSamples(take)
    publish({ phase: 'stopping', previewReady: false, analysisNotice: null })
  }

  function start() {
    if (disposed || current || !previewStream || !view.previewReady) return
    const stream = previewStream
    previewStream = null
    previewGeneration += 1
    const take: Take = {
      lifecycle: new AbortController(), startup: new AbortController(),
      frames: new AbortController(), uploads: new AbortController(),
      run: null, stream, recorder: null, recorderDone: null,
      recorderStarted: false, receivingChunks: false,
      stopTask: null, stopSubmitted: false, failure: null, uploadFailure: false,
      uploadQueue: Promise.resolve(), pendingChunks: [], queuedBytes: 0, chunkSequence: 0, savedSequence: 0,
      frameSequence: 0, framePending: false, analysisBlocked: false, lastMediaTime: -1, lastMediaAdvance: 0,
      leaseTimer: 0, frameTimer: 0, renewing: false,
    }
    current = take
    publish({ phase: 'starting', run: null, frame: null, error: null, analysisNotice: null })
    void open(take).catch((error: unknown) => { if (!take.stopTask) fail(take, text(error)) })
  }

  return {
    enable,
    selectDevice,
    start,
    stop() {
      if (current) { end(current, true); return }
      clearPreview()
      publish({ phase: 'ready', previewReady: false, selectedDeviceId: '' })
    },
    dispose() {
      if (disposed) return
      disposed = true
      if (watchingDevices) navigator.mediaDevices.removeEventListener?.('devicechange', handleDeviceChange)
      clearPreview()
      if (!current) return
      const take = current
      if (take.recorder && take.recorder.state !== 'inactive') take.recorder.stop()
      if (take.run && !isTerminal(take.run) && !take.stopSubmitted) {
        void stopRemoteRun(token, take.run.id, take.savedSequence, false, undefined, true).catch(() => {
          // If the browser closes before delivery, the server lease ends the run.
        })
      }
      clean(take)
      current = null
    },
  }
}
