import { get, renewLease, saveGeometry as sendGeometry, start as startRun, stop as stopRun, submitFrame } from './liveAnalysisApi'
import type { ExpectedLiveOwner, GeometryAck, GeometryRequest, LiveFrameAck, LiveFrameRequest, LiveRunView, StartRequest, StopRequest } from './liveAnalysisApi'
import { PrototypeApiError } from './prototypeApi'

export type CaptureSnapshot = Readonly<{
  phase: 'stopped' | 'requesting' | 'connecting' | 'running' | 'applying_geometry' | 'stopping' | 'failed'
  run: LiveRunView | null
  result: LiveFrameAck | null
  pending: 'start' | 'frame' | 'geometry' | 'stop' | null
  skippedSamples: number
  error: string | null
}>

export interface LiveCaptureOwner {
  start(options?: { knownDeviceId?: string }): Promise<void>
  stop(reason?: StopRequest['reason']): Promise<void>
  saveGeometry(request: GeometryRequest): Promise<GeometryAck>
  reconcilePending(): Promise<void>
  getSnapshot(): CaptureSnapshot
  dispose(): void
}

const knownCamera = (label: string) => /\brazer\s+kiyo\s*x\b|\busb\s+video\s+device\b/i.test(label)
const terminal = (run: LiveRunView) => ['stopped', 'expired', 'failed'].includes(run.state)
const message = (error: unknown) => error instanceof Error ? error.message : 'Live capture did not complete.'
const unknownWrite = (error: unknown) => !(error instanceof PrototypeApiError) || error.writeOutcome === 'unknown'
const requireValue = (condition: unknown, label: string): void => { if (!condition) throw new Error(label) }

function freeze<T>(value: T): T {
  if (value && typeof value === 'object' && !Object.isFrozen(value)) {
    Object.freeze(value)
    for (const child of Object.values(value)) freeze(child)
  }
  return value
}

function stopTracks(stream: MediaStream | null): void {
  for (const track of stream?.getTracks() ?? []) {
    track.onended = null
    track.onmute = null
    track.stop()
  }
}

function base64(bytes: Uint8Array): string {
  const chunks: string[] = []
  for (let offset = 0; offset < bytes.length; offset += 32768) chunks.push(String.fromCharCode(...bytes.subarray(offset, offset + 32768)))
  return btoa(chunks.join(''))
}

/** One parent-lifetime owner. Constructing it never requests a camera or starts analysis. */
export function createLiveCaptureOwner({ sourceVideo: video, onChange }: {
  sourceVideo: HTMLVideoElement
  onChange(snapshot: CaptureSnapshot): void
}): LiveCaptureOwner {
  let snapshot: CaptureSnapshot = freeze({ phase: 'stopped', run: null, result: null, pending: null, skippedSamples: 0, error: null })
  let disposed = false, generation = 0, segmentGeneration = 0, stopping = false, paused = true, geometryPreparing = false, reconciling = false
  let stream: MediaStream | null = null, canvas: HTMLCanvasElement | null = null
  let sourceWidth = 0, sourceHeight = 0, sourceEpoch = ''
  let observedMedia = -1, capturedMedia = -1, sequence = 0, lastSourceAdvance = 0, lastCallback = -Infinity
  let frameCallback: number | null = null, sampleTimer = 0, leaseTimer = 0, statusTimer = 0
  let frameTask: Promise<void> | null = null, startTask: Promise<void> | null = null, geometryTask: Promise<GeometryAck> | null = null
  let stopTask: Promise<void> | null = null, leaseBusy = false, statusBusy = false
  let leaseRequest = 0, statusRequest = 0
  let startIntent: StartRequest | null = null, geometryIntent: GeometryRequest | null = null, stopIntent: StopRequest | null = null
  let geometryPrevious: NonNullable<LiveRunView['segment']> | null = null
  let pendingFrame: { request: LiveFrameRequest; priorAck?: LiveFrameAck } | null = null
  const controllers = new Set<AbortController>()

  const current = (epoch: number) => !disposed && !stopping && epoch === generation
  const expected = (): ExpectedLiveOwner => {
    if (!snapshot.run) throw new Error('No live capture owner has been acknowledged.')
    return { run_id: snapshot.run.run_id, source_epoch: snapshot.run.source_epoch }
  }
  function publish(patch: Partial<CaptureSnapshot>): void {
    snapshot = freeze({ ...snapshot, ...patch })
    if (!disposed) onChange(snapshot)
  }
  async function request<T>(call: (signal: AbortSignal) => Promise<T>): Promise<T> {
    const controller = new AbortController()
    controllers.add(controller)
    try { return await call(controller.signal) } finally { controllers.delete(controller) }
  }
  function assertOwner(run: LiveRunView): void {
    requireValue(run.source_epoch === sourceEpoch && (!snapshot.run || run.run_id === snapshot.run.run_id), 'Live response belongs to another capture owner.')
  }
  function updateRun(run: LiveRunView): void {
    assertOwner(run)
    const phase: CaptureSnapshot['phase'] = stopping ? 'stopping' : geometryIntent || geometryPreparing ? 'applying_geometry' : run.state === 'preparing' ? 'connecting' : run.state === 'tracking' ? 'running' : run.state === 'applying_geometry' ? 'applying_geometry' : run.state === 'stopping' ? 'stopping' : run.state === 'failed' || run.state === 'expired' ? 'failed' : 'stopped'
    publish({ run, phase })
  }
  function clearTimers(): void {
    window.clearInterval(sampleTimer); sampleTimer = 0
    window.clearInterval(leaseTimer); leaseTimer = 0
    window.clearInterval(statusTimer); statusTimer = 0
    if (frameCallback !== null && typeof video.cancelVideoFrameCallback === 'function') video.cancelVideoFrameCallback(frameCallback)
    frameCallback = null
  }
  function releaseBrowser(): void {
    clearTimers()
    for (const controller of controllers) controller.abort()
    controllers.clear()
    leaseRequest++; statusRequest++; leaseBusy = false; statusBusy = false
    stopTracks(stream); stream = null
    video.pause(); video.srcObject = null
    canvas = null
  }
  async function bestEffortStop(run: LiveRunView, intent: StopRequest): Promise<LiveRunView> {
    return stopRun({ run_id: run.run_id, source_epoch: run.source_epoch }, intent)
  }
  function fail(error: unknown): void {
    publish({ error: message(error), result: null })
    void stop('camera_lost').catch(() => { /* The retained Stop intent and server lease are separate recovery paths. */ })
  }
  async function pollStatus(): Promise<void> {
    if (disposed || statusBusy || !snapshot.run || terminal(snapshot.run)) return
    statusBusy = true
    const token = ++statusRequest
    const epoch = generation, cut = segmentGeneration, owner = expected()
    try {
      const run = await request((signal) => get(owner, signal))
      if (disposed || epoch !== generation || cut !== segmentGeneration) return
      updateRun(run)
      if (terminal(run)) {
        // Abort cannot fence a response whose promise is already settling.
        generation++; segmentGeneration++
        paused = true; releaseBrowser(); stopping = false
        pendingFrame = null; geometryIntent = null; stopIntent = null
        publish({ phase: run.state === 'stopped' ? 'stopped' : 'failed', pending: null, result: null, error: run.error_code ?? snapshot.error })
      }
    } catch (error) {
      if (!disposed && epoch === generation && cut === segmentGeneration && !stopping) fail(error)
    } finally { if (token === statusRequest) statusBusy = false }
  }
  function startStatusTimer(): void {
    window.clearInterval(statusTimer)
    if (!disposed) statusTimer = window.setInterval(() => { void pollStatus() }, 1000)
  }
  function startOwnerTimers(epoch: number): void {
    startStatusTimer()
    leaseTimer = window.setInterval(() => {
      if (!current(epoch) || leaseBusy || !snapshot.run || terminal(snapshot.run)) return
      leaseBusy = true
      const token = ++leaseRequest
      const owner = expected(), cut = segmentGeneration
      void request((signal) => renewLease(owner, signal)).then((run) => {
        if (!current(epoch) || cut !== segmentGeneration) return
        assertOwner(run)
        requireValue(!terminal(run) && run.lease_seconds_remaining > 0, 'The live capture lease ended.')
        updateRun(run)
      }).catch((error) => { if (current(epoch) && cut === segmentGeneration) fail(error) }).finally(() => { if (token === leaseRequest) leaseBusy = false })
    }, 5000)
  }
  function sourceDimensions(): { width: number; height: number } {
    const width = video.videoWidth, height = video.videoHeight
    requireValue(Number.isSafeInteger(width) && Number.isSafeInteger(height) && width > 0 && height > 0 && width <= 4096 && height <= 4096 && width * height <= 8388608, 'Camera source dimensions are unavailable or exceed the live bound.')
    return { width, height }
  }
  function sourceUsable(): boolean {
    const track = stream?.getVideoTracks()[0]
    return !!track && track.readyState === 'live' && !track.muted && video.readyState >= 2 && !video.paused
  }
  function assertFrameAck(ack: LiveFrameAck, frozen: LiveFrameRequest, prior?: LiveFrameAck): void {
    const keys: (keyof Omit<LiveFrameRequest, 'image_jpeg_base64'>)[] = ['schema_version', 'run_id', 'segment_run_id', 'session_id', 'source_epoch', 'segment_revision', 'sequence', 'browser_media_time', 'source_width', 'source_height', 'width', 'height', 'input_sha256']
    requireValue(keys.every((key) => ack.request[key] === frozen[key]), 'Live frame acknowledgement does not echo the frozen input.')
    const identity = ack.result.identity, segment = snapshot.run?.segment
    requireValue(segment !== null && segment !== undefined && identity.run_id === frozen.run_id && identity.segment_run_id === frozen.segment_run_id && identity.session_id === frozen.session_id && identity.source_epoch === frozen.source_epoch && identity.segment_revision === frozen.segment_revision && identity.camera_id === segment.camera_id && identity.geometry_sha256 === segment.geometry_sha256, 'Live frame result belongs to another source or geometry segment.')
    requireValue(ack.result.sequence === frozen.sequence && ack.result.input_sha256 === frozen.input_sha256 && ack.result.browser_media_time === frozen.browser_media_time && /^[0-9a-f]{64}$/.test(ack.result.request_sha256), 'Live frame receipt does not match the frozen input.')
    requireValue(!prior || ack.result.request_sha256 === prior.result.request_sha256, 'A retried frame changed its opaque server receipt identity.')
    assertOwner(ack.run)
  }
  async function sendFrozenFrame(epoch: number, cut: number): Promise<void> {
    const frozen = pendingFrame
    if (!frozen) return
    try {
      const ack = await request((signal) => submitFrame(frozen.request, signal, frozen.priorAck))
      if (!current(epoch) || cut !== segmentGeneration) return
      try { assertFrameAck(ack, frozen.request, frozen.priorAck) } catch (error) { fail(error); return }
      frozen.priorAck = ack
      if (!ack.ingress.accepted) {
        paused = true
        publish({ pending: 'frame', result: null, error: 'The processed frame is not writer-accepted. Reconcile the same frozen request or Stop.' })
        return
      }
      sequence = frozen.request.sequence
      pendingFrame = null
      updateRun(ack.run)
      publish({ pending: geometryIntent || geometryPreparing ? 'geometry' : null, result: ack, error: null })
    } catch (error) {
      if (!current(epoch) || cut !== segmentGeneration) return
      paused = true
      // Never replace an uncertain sequence with newly captured pixels.
      publish({ pending: 'frame', result: null, error: `${message(error)} Reconcile the same frozen frame or Stop.` })
      if (error instanceof PrototypeApiError && error.writeOutcome === 'rejected' && error.status !== 429) fail(error)
    }
  }
  async function capture(mediaTime: number, epoch: number): Promise<void> {
    const run = snapshot.run, segment = run?.segment
    if (!run || !segment || !current(epoch) || !sourceUsable() || paused || frameTask || pendingFrame || run.state !== 'tracking') return
    const cut = segmentGeneration
    publish({ pending: 'frame' })
    const task = (async () => {
      const source = sourceDimensions()
      requireValue(source.width === sourceWidth && source.height === sourceHeight, 'Camera source shape changed; start a new capture before reusing geometry.')
      requireValue(mediaTime > capturedMedia && Number.isFinite(mediaTime) && mediaTime >= 0, 'Camera media clock did not advance.')
      requireValue(sequence < Number.MAX_SAFE_INTEGER, 'Live frame sequence exhausted its safe integer bound.')
      let a = source.width, b = source.height
      while (b) { const remainder = a % b; a = b; b = remainder }
      const unitWidth = source.width / a, unitHeight = source.height / a
      const multiple = Math.min(a, Math.floor(1280 / unitWidth), Math.floor(1280 / unitHeight))
      requireValue(multiple >= 1, 'Source aspect cannot be represented within the bounded JPEG plane without cropping.')
      const width = unitWidth * multiple, height = unitHeight * multiple
      canvas ??= document.createElement('canvas')
      canvas.width = width; canvas.height = height
      const context = canvas.getContext('2d')
      requireValue(context, 'A source-image canvas is unavailable.')
      // drawImage freezes the exact source pixels before any asynchronous encoding.
      context!.drawImage(video, 0, 0, width, height)
      capturedMedia = mediaTime
      const blob = await new Promise<Blob>((resolve, reject) => canvas!.toBlob((value) => value ? resolve(value) : reject(new Error('Camera JPEG encoding failed.')), 'image/jpeg', 0.8))
      if (!current(epoch) || cut !== segmentGeneration) return
      requireValue(blob.type === 'image/jpeg' && blob.size > 0 && blob.size <= 1048576, 'Encoded camera JPEG exceeds the live image bound.')
      const bytes = new Uint8Array(await blob.arrayBuffer())
      const digest = await crypto.subtle.digest('SHA-256', bytes)
      if (!current(epoch) || cut !== segmentGeneration) return
      const inputHash = Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, '0')).join('')
      const body: LiveFrameRequest = freeze({ schema_version: 1, run_id: run.run_id, segment_run_id: segment.segment_run_id, session_id: segment.session_id, source_epoch: sourceEpoch, segment_revision: segment.geometry_revision, sequence: sequence + 1, browser_media_time: mediaTime, source_width: sourceWidth, source_height: sourceHeight, width, height, input_sha256: inputHash, image_jpeg_base64: base64(bytes) })
      pendingFrame = { request: body }
      await sendFrozenFrame(epoch, cut)
    })()
    frameTask = task
    try { await task } catch (error) { if (current(epoch)) fail(error) } finally { if (frameTask === task) frameTask = null }
  }
  function considerSample(mediaTime: number, epoch: number): void {
    if (!current(epoch) || !sourceUsable() || !Number.isFinite(mediaTime) || mediaTime < 0 || mediaTime <= observedMedia) return
    observedMedia = mediaTime; lastSourceAdvance = performance.now()
    if (paused || frameTask || pendingFrame || snapshot.run?.state !== 'tracking') {
      snapshot = freeze({ ...snapshot, skippedSamples: snapshot.skippedSamples + 1 })
      return
    }
    void capture(mediaTime, epoch)
  }
  function watchSource(epoch: number): void {
    lastSourceAdvance = performance.now()
    const onFrame: VideoFrameRequestCallback = (_now, metadata) => {
      if (!current(epoch)) return
      lastCallback = performance.now()
      considerSample(metadata.mediaTime, epoch)
      frameCallback = video.requestVideoFrameCallback(onFrame)
    }
    if (typeof video.requestVideoFrameCallback === 'function') frameCallback = video.requestVideoFrameCallback(onFrame)
    // This is diagnostic browser media time, never native PTS or capture UTC.
    sampleTimer = window.setInterval(() => {
      if (!current(epoch)) return
      const now = performance.now()
      if (video.readyState >= 2 && (video.videoWidth !== sourceWidth || video.videoHeight !== sourceHeight)) { fail(new Error('Camera source shape changed; capture and geometry were fenced.')); return }
      if (sourceUsable() && now - lastCallback >= 250) considerSample(video.currentTime, epoch)
      if (now - lastSourceAdvance >= 5000) fail(new Error('No usable advancing camera source for five seconds. Capture stopped; retry explicitly.'))
    }, 100)
  }
  async function waitForDimensions(epoch: number): Promise<void> {
    await new Promise<void>((resolve, reject) => {
      let timer = 0
      const finish = (error?: Error) => { window.clearInterval(timer); error ? reject(error) : resolve() }
      const began = performance.now()
      timer = window.setInterval(() => {
        if (!current(epoch)) { finish(new Error('Camera start was cancelled.')); return }
        if (video.readyState >= 2 && video.videoWidth > 0 && video.videoHeight > 0) { finish(); return }
        if (performance.now() - began >= 5000) finish(new Error('Camera did not supply decoded source dimensions.'))
      }, 50)
    })
  }
  async function acceptStart(intent: StartRequest, epoch: number): Promise<void> {
    const run = await request((signal) => startRun(intent, signal))
    requireValue(run.source_epoch === intent.source_epoch && run.start_operation_id === intent.operation_id && run.capture_origin === 'browser_video', 'Live Start acknowledgement does not match the intended capture.')
    if (!current(epoch) || !stream) {
      const closed = await bestEffortStop(run, stopIntent ?? { schema_version: 1, operation_id: crypto.randomUUID(), reason: 'user_stop' })
      if (!disposed && sourceEpoch === intent.source_epoch && !stream) {
        requireValue(closed.run_id === run.run_id && closed.source_epoch === intent.source_epoch, 'Cancelled Start cleanup returned another owner.')
        startIntent = null
        publish({ run: closed, phase: terminal(closed) ? (closed.state === 'stopped' ? 'stopped' : 'failed') : 'stopping', pending: null })
        if (terminal(closed)) { stopping = false; stopIntent = null } else startStatusTimer()
      }
      return
    }
    requireValue(!terminal(run), 'The acknowledged capture owner has already ended; no camera restart is implied.')
    startIntent = null
    updateRun(run)
    publish({ pending: null, error: null })
    paused = false
    startOwnerTimers(epoch)
  }
  async function start(options?: { knownDeviceId?: string }): Promise<void> {
    if (disposed) throw new Error('This capture owner has been disposed.')
    if (stream || startTask || stopping || startIntent || stopIntent || (snapshot.run && !terminal(snapshot.run))) throw new Error('Stop or reconcile the existing capture before starting another.')
    requireValue(window.isSecureContext && navigator.mediaDevices?.getUserMedia, 'Camera permission is unavailable in this browser/context.')
    const epoch = ++generation
    segmentGeneration++; stopping = false; paused = true
    sourceEpoch = crypto.randomUUID(); sequence = 0; observedMedia = -1; capturedMedia = -1; lastCallback = -Infinity
    pendingFrame = null; geometryIntent = null; geometryPrevious = null
    publish({ phase: 'requesting', run: null, result: null, pending: 'start', skippedSamples: 0, error: null })
    const task = (async () => {
      let granted: MediaStream | null = null
      try {
        let deviceId: string | undefined
        try {
          const devices = (await navigator.mediaDevices.enumerateDevices()).filter((device) => device.kind === 'videoinput' && knownCamera(device.label))
          deviceId = devices.find((device) => device.deviceId === options?.knownDeviceId)?.deviceId ?? (devices.length === 1 ? devices[0]?.deviceId : undefined)
        } catch { /* Normal consent may be needed before labels become available. */ }
        if (!current(epoch)) return
        granted = await navigator.mediaDevices.getUserMedia({ audio: false, video: deviceId ? { deviceId: { exact: deviceId } } : true })
        if (!current(epoch)) { stopTracks(granted); return }
        const tracks = granted.getVideoTracks(), track = tracks[0]
        requireValue(granted.getAudioTracks().length === 0 && tracks.length === 1 && track && knownCamera(track.label) && track.readyState === 'live', 'Granted camera is not the known video-only source; stream stopped.')
        stream = granted
        track!.onended = () => { if (current(epoch)) fail(new Error('Camera ended or permission was lost.')) }
        video.muted = true; video.playsInline = true; video.srcObject = stream
        publish({ phase: 'connecting' })
        await video.play()
        if (!current(epoch)) return
        await waitForDimensions(epoch)
        if (!current(epoch)) return
        const source = sourceDimensions(); sourceWidth = source.width; sourceHeight = source.height
        watchSource(epoch)
        startIntent = freeze({ schema_version: 1, operation_id: crypto.randomUUID(), source_epoch: sourceEpoch, source_width: sourceWidth, source_height: sourceHeight, capture_origin: 'browser_video', source_label: track!.label.slice(0, 120) })
        await acceptStart(startIntent, epoch)
      } catch (error) {
        stopTracks(granted)
        if (!current(epoch)) return
        paused = true; releaseBrowser()
        if (!unknownWrite(error)) startIntent = null
        publish({ phase: 'failed', pending: startIntent ? 'start' : null, result: null, error: message(error) })
      }
    })()
    startTask = task
    try { await task } finally { if (startTask === task) startTask = null }
  }
  async function stop(reason: StopRequest['reason'] = 'user_stop'): Promise<void> {
    if (stopTask) return stopTask
    const owner = snapshot.run
    generation++; segmentGeneration++; stopping = true; paused = true
    stopIntent ??= freeze({ schema_version: 1, operation_id: crypto.randomUUID(), reason })
    releaseBrowser()
    publish({ phase: owner || startIntent ? 'stopping' : 'stopped', pending: owner || startIntent ? 'stop' : null, result: null })
    if (!owner) {
      if (!startIntent) { stopping = false; stopIntent = null; publish({ pending: null }) }
      return
    }
    const task = (async () => {
      try {
        const run = await bestEffortStop(owner, stopIntent!)
        if (disposed) return
        assertOwner(run)
        publish({ run, phase: terminal(run) ? (run.state === 'stopped' ? 'stopped' : 'failed') : 'stopping', pending: null })
        if (terminal(run)) {
          stopping = false; stopIntent = null; pendingFrame = null; geometryIntent = null
        } else startStatusTimer()
      } catch (error) { publish({ phase: 'failed', pending: 'stop', error: `${message(error)} Browser tracks are released; reconcile Stop or wait for server lease cleanup.` }) }
    })()
    stopTask = task
    try { await task } finally { if (stopTask === task) stopTask = null }
  }
  async function finishGeometry(epoch: number): Promise<GeometryAck> {
    const intent = geometryIntent, previous = geometryPrevious
    if (!intent || !previous) throw new Error('No exact geometry request is retained.')
    const owner = expected()
    const ack = await request((signal) => sendGeometry(owner, intent, signal))
    if (!current(epoch)) throw new Error('Geometry activation was cancelled.')
    requireValue(ack.run_id === owner.run_id && ack.source_epoch === owner.source_epoch && ack.operation_id === intent.operation_id && ack.previous_segment_run_id === previous.segment_run_id && ack.geometry_revision === previous.geometry_revision + 1 && ack.effective_after_sequence === sequence && ack.geometry_effective_frame_id === 1 && ack.segment_run_id !== previous.segment_run_id && ack.session_id !== previous.session_id && ack.camera_id !== previous.camera_id, 'Geometry acknowledgement does not match the intended new segment.')
    const run = await request((signal) => get(owner, signal))
    if (!current(epoch)) throw new Error('Geometry status confirmation was cancelled.')
    const next = run.segment
    requireValue(run.state === 'tracking' && run.lease_seconds_remaining > 0 && next?.segment_run_id === ack.segment_run_id && next.camera_id === ack.camera_id && next.session_id === ack.session_id && next.geometry_revision === ack.geometry_revision && next.geometry_sha256 === ack.geometry_sha256 && next.counts_state === 'configured', 'Current live status has not confirmed this geometry acknowledgement.')
    geometryIntent = null; geometryPrevious = null; pendingFrame = null
    segmentGeneration++
    updateRun(run)
    publish({ phase: 'running', pending: null, result: null, error: null })
    paused = false
    // Never reuse a pre-save encoded image. The next callback captures fresh pixels.
    capturedMedia = Math.max(capturedMedia, observedMedia)
    return ack
  }
  async function saveGeometry(requestBody: GeometryRequest): Promise<GeometryAck> {
    if (disposed || stopping || geometryIntent || geometryTask || geometryPreparing || !snapshot.run?.segment || snapshot.run.state !== 'tracking') throw new Error('Live capture is not ready for a new geometry operation.')
    const segment = snapshot.run.segment, epoch = generation
    requireValue(requestBody.source_epoch === sourceEpoch && requestBody.source_width === sourceWidth && requestBody.source_height === sourceHeight && requestBody.expected_segment_revision === segment.geometry_revision, 'Geometry draft belongs to another source or segment revision.')
    geometryPreparing = true; paused = true
    publish({ phase: 'applying_geometry', pending: 'geometry', error: null })
    try {
      if (frameTask) await frameTask
      if (!current(epoch)) throw new Error('Geometry save was cancelled.')
      if (pendingFrame) throw new Error('Reconcile the frozen frame before saving geometry; sampling stays paused.')
      geometryIntent = freeze(structuredClone(requestBody)); geometryPrevious = segment
      publish({ phase: 'applying_geometry', pending: 'geometry', result: null, error: null })
      const task = finishGeometry(epoch)
      geometryTask = task
      try { return await task } catch (error) {
        if (current(epoch)) publish({ phase: 'applying_geometry', pending: 'geometry', error: `${message(error)} Geometry remains fenced; reconcile the identical operation or Stop.` })
        throw error
      } finally { if (geometryTask === task) geometryTask = null }
    } finally { geometryPreparing = false }
  }
  async function reconcilePending(): Promise<void> {
    if (disposed) throw new Error('This capture owner has been disposed.')
    if (frameTask || geometryTask || geometryPreparing || startTask || stopTask || reconciling) throw new Error('The current operation has not finished yet.')
    reconciling = true
    try {
    if (snapshot.pending === 'stop' || stopping || startIntent) {
      stopping = true
      publish({ pending: 'stop' })
      if (!snapshot.run && startIntent) {
        const intent = startIntent
        const run = await request((signal) => startRun(intent, signal))
        requireValue(run.start_operation_id === intent.operation_id && run.source_epoch === intent.source_epoch && run.capture_origin === 'browser_video', 'Reconciled Start does not match its original intent.')
        publish({ run }); startIntent = null
      }
      await stop(stopIntent?.reason ?? 'user_stop'); return
    }
    if (geometryIntent) {
      const task = finishGeometry(generation); geometryTask = task
      try { await task } finally { if (geometryTask === task) geometryTask = null }
      return
    }
    if (pendingFrame) {
      const epoch = generation, cut = segmentGeneration
      const task = sendFrozenFrame(epoch, cut); frameTask = task
      try { await task } finally { if (frameTask === task) frameTask = null }
      if (!pendingFrame && current(epoch)) paused = false
      return
    }
    await pollStatus()
    } finally { reconciling = false }
  }
  const leave = () => { void stop('page_closed').catch(() => { /* Lease expiry independently fences a missed unload request. */ }) }
  const videoError = () => { if (stream) fail(new Error('The live source video failed.')) }
  window.addEventListener('pagehide', leave)
  window.addEventListener('beforeunload', leave)
  video.addEventListener('error', videoError)
  return {
    start, stop, saveGeometry, reconcilePending,
    getSnapshot: () => snapshot,
    dispose: () => {
      if (disposed) return
      disposed = true
      window.removeEventListener('pagehide', leave)
      window.removeEventListener('beforeunload', leave)
      video.removeEventListener('error', videoError)
      void stop('page_closed').catch(() => { /* No background camera is retained; server lease is finite. */ })
    },
  }
}
