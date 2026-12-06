import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import test from 'node:test'
import vm from 'node:vm'

const ts = createRequire(import.meta.url)('typescript')
const token = 'synthetic-guest-access'
const runId = '00000000-0000-4000-8000-000000000001'
const sessionId = '00000000-0000-4000-8000-000000000002'
const requestId = '00000000-0000-4000-8000-000000000003'
const discoveryId = 'discovery-camera'
const selectedId = 'selected-camera'
const turn = () => new Promise(setImmediate)

async function previewSelectedCamera(h) {
  h.owner.enable()
  await turn()
  h.owner.selectDevice(selectedId)
  await turn()
}

function deferred() {
  let resolve, reject
  const promise = new Promise((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}

function virtualClock() {
  let now = 0
  let nextId = 0
  const timers = new Map()
  function add(fn, delay, interval = 0) {
    const id = ++nextId
    timers.set(id, { fn, at: now + delay, interval })
    return id
  }
  return {
    now: () => now,
    setTimeout: add,
    setInterval: (fn, delay) => add(fn, delay, delay),
    clearTimeout: (id) => timers.delete(id),
    clearInterval: (id) => timers.delete(id),
    async advance(ms) {
      const until = now + ms
      while (true) {
        const next = [...timers].sort((a, b) => a[1].at - b[1].at)[0]
        if (!next || next[1].at > until) break
        const [id, entry] = next
        now = entry.at
        if (entry.interval) entry.at += entry.interval
        else timers.delete(id)
        entry.fn()
        await turn()
      }
      now = until
      await turn()
    },
  }
}

function harness({ enumerateDevices, grantedId = discoveryId, permissionError, defaultCameraError,
  lostStopResponses = 0, stopCommitsBeforeTimeout = false, lostFrameResponses, lostChunkResponses = 0,
  chunkAckDelayMs = 0, pollStartup, leaseStatus = (run) => run, stopStatus = (run) => run, frameFault = false } = {}) {
  const clock = virtualClock()
  const media = []
  const uploads = []
  const frameAttempts = []
  const stops = []
  const snapshots = []
  const staleFrame = deferred()
  const firstTail = deferred()
  const retryTail = deferred()
  function fakeSource(id) {
    const track = {
      kind: 'video', readyState: 'live',
      getSettings: () => ({ deviceId: id }),
      stop() { this.readyState = 'ended' },
    }
    return { track, stream: { getTracks: () => [track], getVideoTracks: () => [track], getAudioTracks: () => [] } }
  }
  const discovery = fakeSource(grantedId)
  const { track, stream } = fakeSource(selectedId)
  const video = {
    srcObject: null, currentTime: 0, videoWidth: 640, videoHeight: 360, readyState: 4,
    paused: true, play: async () => { video.paused = false }, pause() { video.paused = true },
  }
  let recorder
  class Recorder {
    static isTypeSupported(type) { return type === 'video/webm;codecs=vp8' }
    state = 'inactive'
    startCount = 0
    constructor(source) { assert.equal(source, stream); recorder = this }
    start() { this.startCount++; this.state = 'recording' }
    stop() { this.state = 'inactive' }
    emitChunk(data) { this.ondataavailable({ data: new Blob([data]) }) }
    emitStop() { this.onstop() }
  }

  const baseRun = {
    id: runId, session_id: sessionId, state: 'recording', recording_status: 'recording',
    analysis_status: 'running', analysis_reason: null, study_status: 'not_assigned', study_reason: null,
    frames_analysed: 0, chunks_saved: 0, bytes_saved: 0, reason: null,
  }
  const savedHead = { ...baseRun, chunks_saved: 1, bytes_saved: 4 }
  const savedTail = { ...baseRun, chunks_saved: 2, bytes_saved: 8 }
  let frameRequest
  let starts = 0
  const stoppedRun = { ...savedHead, state: 'stopped', recording_status: 'complete', analysis_status: 'stopped' }
  class RequestError extends Error {
    constructor(status, code, message) { super(message); this.status = status; this.code = code }
  }
  const api = {
    RemoteRequestError: RequestError,
    startRemoteRun: async () => {
      starts++
      return pollStartup ? { ...baseRun, state: 'starting', recording_status: 'pending', analysis_status: 'starting' } : baseRun
    },
    getRemoteRun: async (_token, _id, signal, confirmingStop) => {
      if (pollStartup && !confirmingStop) return pollStartup(baseRun, signal)
      return stopCommitsBeforeTimeout && stops.length ? stoppedRun : baseRun
    },
    renewRemoteRun: async (_token, _id, signal) => leaseStatus(baseRun, signal),
    async postRemoteFrame(_token, _id, frame, signal) {
      frameAttempts.push(frame)
      if (frameFault) throw new RequestError(409, 'analysis_unavailable', 'Live CPU analysis stopped.')
      if (lostFrameResponses !== undefined) {
        if (frameAttempts.length <= lostFrameResponses) throw new DOMException('signal timed out', 'TimeoutError')
        return {
          run: { ...savedHead, frames_analysed: frame.sequence },
          frame: { sequence: frame.sequence, session_id: sessionId, frame_id: frame.sequence,
            image_jpeg_base64: '/9j/2Q==', objects: [] },
        }
      }
      assert.equal(frameRequest, undefined, 'At most one JPEG should be in flight')
      frameRequest = { frame, signal }
      return staleFrame.promise
    },
    async postRemoteChunk(guestToken, id, sequence, data) {
      uploads.push({ guestToken, id, sequence, data })
      if (uploads.length <= lostChunkResponses) throw new DOMException('signal timed out', 'TimeoutError')
      if (chunkAckDelayMs) {
        await new Promise((resolve) => clock.setTimeout(resolve, chunkAckDelayMs))
        return { ...baseRun, chunks_saved: sequence, bytes_saved: sequence * 4 }
      }
      if (sequence === 1) return Promise.resolve(savedHead)
      return uploads.length === 2 ? firstTail.promise : retryTail.promise
    },
    async stopRemoteRun(guestToken, id, finalSequence, complete) {
      stops.push({ guestToken, id, finalSequence, complete })
      if (stops.length <= lostStopResponses) throw new DOMException('signal timed out', 'TimeoutError')
      return stopStatus({ ...baseRun, chunks_saved: finalSequence, bytes_saved: finalSequence * 4,
        state: 'stopped', analysis_status: 'stopped',
        recording_status: complete ? 'complete' : finalSequence > 0 ? 'partial' : 'unavailable' })
    },
  }

  const window = { ...clock, isSecureContext: true, addEventListener() {}, removeEventListener() {} }
  const context = vm.createContext({
    window, isSecureContext: true, Blob, btoa, AbortController, DOMException, TypeError, Uint8Array,
    MediaRecorder: Recorder, performance: { now: clock.now }, crypto: { randomUUID: () => requestId },
    navigator: { mediaDevices: {
      enumerateDevices: enumerateDevices ?? (async () => [
        { kind: 'videoinput', deviceId: discoveryId, label: 'Permission camera' },
        { kind: 'videoinput', deviceId: selectedId, label: 'Selected camera' },
      ]),
      getUserMedia: async (constraints) => {
        media.push(constraints)
        if (permissionError) throw new DOMException('Fixture blocked the camera', permissionError)
        if (constraints.video?.deviceId?.exact === selectedId) return stream
        if (defaultCameraError) throw new DOMException('Fixture could not open the default camera', defaultCameraError)
        return discovery.stream
      },
    } },
    document: { createElement(name) {
      assert.equal(name, 'canvas')
      return {
        getContext: () => ({ drawImage(source) { assert.equal(source, video) } }),
        toBlob: (callback) => callback(new Blob([Uint8Array.of(255, 216, 255, 217)], { type: 'image/jpeg' })),
      }
    } },
  })
  const source = new URL('../src/remoteCapture.ts', import.meta.url)
  const { outputText } = ts.transpileModule(readFileSync(source, 'utf8'), {
    fileName: source.pathname,
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
  })
  const module = { exports: {} }
  const evaluate = vm.runInContext('(function (module, exports, require) {' + outputText + '\n})', context)
  evaluate(module, module.exports, (name) => {
    assert.equal(name, './remoteCaptureApi')
    return api
  })
  const owner = module.exports.createRemoteCapture({ video, token, onChange: (snapshot) => snapshots.push(snapshot) })
  return {
    owner, media, uploads, stops, snapshots, discovery, stream, track, video, clock, firstTail, retryTail,
    savedTail, frameAttempts,
    get starts() { return starts },
    get recorder() { return recorder },
    get frameRequest() { return frameRequest },
    get snapshot() { return snapshots.at(-1) },
    deliverLateFrame() {
      staleFrame.resolve({
        run: { ...baseRun, frames_analysed: 1 },
        frame: { sequence: 1, session_id: sessionId, frame_id: 1, image_jpeg_base64: '/9j/2Q==', objects: [] },
      })
    },
  }
}

test('the granted camera can preview immediately even if the device list never returns', async (t) => {
  const pending = deferred()
  const h = harness({ enumerateDevices: () => pending.promise })
  t.after(() => h.owner.dispose())
  h.owner.enable()
  await turn()

  assert.equal(h.snapshot.previewReady, true)
  assert.equal(h.snapshot.selectedDeviceId, discoveryId)
  assert.equal(h.snapshot.devices[0].id, discoveryId)
  assert.equal(h.video.srcObject, h.discovery.stream)
  assert.equal(h.discovery.track.readyState, 'live')
  assert.equal(h.starts, 0)

  h.owner.stop()
  pending.resolve([{ kind: 'videoinput', deviceId: selectedId, label: 'Selected camera' }])
  await turn()
  assert.equal(h.discovery.track.readyState, 'ended')
  assert.equal(h.snapshot.previewReady, false)
  assert.equal(h.snapshot.selectedDeviceId, '')
})

test('a granted stream without a disclosed identifier remains available as Browser camera', async (t) => {
  const h = harness({ grantedId: '', enumerateDevices: async () => [{ kind: 'videoinput', deviceId: '', label: '' }] })
  t.after(() => h.owner.dispose())
  h.owner.enable()
  await turn()

  assert.equal(h.snapshot.previewReady, true)
  assert.equal(h.snapshot.selectedDeviceId, 'default')
  assert.deepEqual(Array.from(h.snapshot.devices, ({ id, label }) => [id, label]), [['default', 'Browser camera']])
  assert.equal(h.starts, 0)
})

test('permission denial describes how to retry and leaves recording disabled', async (t) => {
  const h = harness({ permissionError: 'NotAllowedError' })
  t.after(() => h.owner.dispose())
  h.owner.enable()
  await turn()
  h.owner.start()

  assert.equal(h.snapshot.phase, 'ready')
  assert.equal(h.snapshot.previewReady, false)
  assert.match(h.snapshot.error, /Allow camera access/)
  assert.equal(h.starts, 0)
})

test('a failing default camera leaves the device list available for selecting a working camera', async (t) => {
  const h = harness({ defaultCameraError: 'NotReadableError' })
  t.after(() => h.owner.dispose())
  h.owner.enable()
  await turn()

  assert.equal(h.snapshot.phase, 'ready')
  assert.equal(h.snapshot.previewReady, false)
  assert.match(h.snapshot.error, /Choose another camera from the list/)
  assert.ok(h.snapshot.devices.some(({ id }) => id === selectedId))

  h.owner.selectDevice(selectedId)
  await turn()
  assert.equal(h.media[1].video.deviceId.exact, selectedId)
  assert.equal(h.snapshot.previewReady, true)
  assert.equal(h.snapshot.error, null)
  assert.equal(h.starts, 0)
  h.owner.stop()
  assert.equal(h.track.readyState, 'ended')
})

test('a camera that never previews is released and can be retried', async (t) => {
  const h = harness()
  const playback = deferred()
  t.after(() => h.owner.dispose())
  h.video.play = () => playback.promise
  h.owner.enable()
  await turn()
  await h.clock.advance(13_000)

  assert.equal(h.snapshot.phase, 'ready')
  assert.equal(h.snapshot.previewReady, false)
  assert.match(h.snapshot.error, /camera preview did not start/i)
  assert.equal(h.discovery.track.readyState, 'ended')
  assert.equal(h.video.srcObject, null)
})

test('a recording lease wakes startup before a stalled status poll responds', async (t) => {
  let pollSignal
  const h = harness({
    pollStartup(_run, signal) {
      pollSignal = signal
      return new Promise((_resolve, reject) => {
        signal.addEventListener('abort', () => reject(signal.reason), { once: true })
      })
    },
  })
  t.after(() => h.owner.dispose())
  await previewSelectedCamera(h)
  h.owner.start()
  await turn()
  await h.clock.advance(800)
  assert.equal(pollSignal.aborted, false)
  assert.equal(h.snapshot.phase, 'starting')
  assert.equal(h.recorder.startCount, 0)

  await h.clock.advance(3_200)
  assert.equal(pollSignal.aborted, true)
  assert.equal(h.snapshot.phase, 'recording')
  assert.equal(h.recorder.startCount, 1)
  assert.equal(h.starts, 1)
  h.recorder.emitChunk('head')
  await turn()
  assert.equal(h.snapshot.run.chunks_saved, 1)
})

test('Cancel releases the camera and a late startup poll cannot start the recorder', async (t) => {
  const lateStatus = deferred()
  let pollSignal
  let readyRun
  const h = harness({
    pollStartup(run, signal) {
      readyRun = run
      pollSignal = signal
      return lateStatus.promise
    },
  })
  t.after(() => h.owner.dispose())
  await previewSelectedCamera(h)
  h.owner.start()
  await turn()
  await h.clock.advance(800)
  assert.equal(h.snapshot.phase, 'starting')

  h.owner.stop()
  await turn()
  assert.equal(pollSignal.aborted, true)
  assert.equal(h.track.readyState, 'ended')
  assert.equal(h.snapshot.phase, 'ready')
  assert.deepEqual(h.stops, [{ guestToken: token, id: runId, finalSequence: 0, complete: false }])
  lateStatus.resolve(readyRun)
  await h.clock.advance(4_000)
  assert.equal(h.recorder.startCount, 0)
  assert.equal(h.snapshot.phase, 'ready')
  assert.equal(h.snapshot.run.recording_status, 'unavailable')
  assert.equal(h.stops.length, 1)
})

test('Stop waits for the same acknowledged final video chunk and rejects stale analysis', async (t) => {
  const h = harness()
  t.after(() => h.owner.dispose())
  assert.equal(h.media.length, 0)
  h.owner.enable()
  await turn()
  assert.equal(h.media.length, 1)
  assert.equal(h.media[0].audio, false)
  assert.equal(h.discovery.track.readyState, 'live')
  assert.equal(h.video.srcObject, h.discovery.stream)

  h.owner.selectDevice(selectedId)
  await turn()
  assert.equal(h.media.length, 2)
  assert.equal(h.discovery.track.readyState, 'ended')
  assert.equal(h.media[1].video.deviceId.exact, selectedId)
  assert.equal(h.media[1].audio, false)
  assert.equal(h.video.srcObject, h.stream)
  assert.equal(h.snapshot.previewReady, true)
  assert.equal(h.starts, 0, 'Preview does not admit a server run')
  assert.equal(h.recorder, undefined, 'Preview does not create a recorder')

  h.owner.start()
  await turn()
  assert.equal(h.starts, 1)
  assert.equal(h.media.length, 2, 'Start uses the exact selected preview stream')
  assert.equal(h.snapshot.phase, 'recording')

  h.recorder.emitChunk('head')
  await turn()
  assert.equal(h.uploads.length, 1)
  h.video.currentTime = 1
  await h.clock.advance(550)
  assert.equal(h.frameRequest?.frame.sequence, 1)

  const postStop = h.snapshots.length
  h.owner.stop()
  await turn()
  assert.equal(h.snapshot.phase, 'stopping')
  assert.equal(h.stops.length, 0, 'Stop does not precede the recorder’s final event')

  h.deliverLateFrame()
  await turn()
  assert.equal(h.snapshot.phase, 'stopping')
  assert.equal(h.snapshot.frame, null)
  assert.equal(h.snapshot.run.frames_analysed, 0)

  h.recorder.emitChunk('tail')
  h.recorder.emitStop()
  await turn()
  assert.equal(h.track.readyState, 'ended', 'The device is released while upload is pending')
  assert.equal(h.uploads.length, 2)
  assert.equal(h.stops.length, 0, 'Stop does not precede the final upload acknowledgement')

  h.firstTail.reject(new TypeError('Ambiguous simulated transport loss'))
  await turn()
  await h.clock.advance(1000)
  assert.equal(h.uploads.length, 3)
  assert.deepEqual(h.uploads[2], h.uploads[1])
  assert.equal(h.uploads[2].sequence, 2)
  assert.equal(h.uploads[2].data, Buffer.from('tail').toString('base64'))
  assert.equal(h.stops.length, 0, 'The retry must be acknowledged before Stop')
  assert.notEqual(h.snapshot.run.recording_status, 'complete')

  h.retryTail.resolve(h.savedTail)
  await turn()
  assert.deepEqual(h.stops, [{ guestToken: token, id: runId, finalSequence: 2, complete: true }])
  assert.equal(h.snapshot.run.state, 'stopped')
  assert.equal(h.snapshot.run.recording_status, 'complete')
  assert.ok(h.snapshots.slice(postStop).every(({ phase, frame }) => phase !== 'recording' && frame === null))
})

test('late native recorder events cannot turn an incomplete final drain into Complete', async (t) => {
  const h = harness({ chunkAckDelayMs: 2_500 })
  t.after(() => h.owner.dispose())
  await previewSelectedCamera(h)
  h.owner.start()
  await turn()
  h.recorder.emitChunk('head')
  await turn()
  h.owner.stop()
  await turn()
  await h.clock.advance(2_001)
  assert.equal(h.track.readyState, 'ended')
  assert.equal(h.stops.length, 0)

  h.recorder.emitChunk('late tail')
  h.recorder.emitStop()
  await h.clock.advance(499)
  assert.equal(h.uploads.length, 1)
  assert.deepEqual(h.stops, [{ guestToken: token, id: runId, finalSequence: 1, complete: false }])
  assert.equal(h.snapshot.run.recording_status, 'partial')
})

for (const [scenario, lostStopResponses, stopCommitsBeforeTimeout, expectedAttempts] of [
  ['retries the original stop request when the host is still recording', 2, false, 3],
  ['accepts a completed recording when only the stop response was lost', 1, true, 1],
]) {
  test(scenario, async (t) => {
    const h = harness({ lostStopResponses, stopCommitsBeforeTimeout })
    t.after(() => h.owner.dispose())
    h.owner.enable()
    await turn()
    h.owner.selectDevice(selectedId)
    await turn()
    h.owner.start()
    await turn()
    h.recorder.emitChunk('head')
    await turn()
    h.owner.stop()
    await turn()
    h.recorder.emitStop()
    await turn()

    assert.equal(h.track.readyState, 'ended')
    assert.equal(h.snapshot.phase, 'stopping')
    assert.equal(h.stops.length, 1)

    await h.clock.advance(3000)

    const stop = { guestToken: token, id: runId, finalSequence: 1, complete: true }
    assert.deepEqual(h.stops, Array.from({ length: expectedAttempts }, () => stop))
    assert.equal(h.snapshot.run.state, 'stopped')
    assert.equal(h.snapshot.run.recording_status, 'complete')
    assert.equal(h.snapshot.error, null)
  })
}

test('recovering the same analysis frame after multiple lost responses leaves video recording active', async (t) => {
  const h = harness({ lostFrameResponses: 3 })
  t.after(() => h.owner.dispose())
  h.owner.enable()
  await turn()
  h.owner.selectDevice(selectedId)
  await turn()
  h.owner.start()
  await turn()
  h.video.currentTime = 0.5
  await h.clock.advance(500)
  assert.match(h.snapshot.analysisNotice, /Reconnecting/)
  h.recorder.emitChunk('head')
  await turn()
  assert.equal(h.snapshot.run.chunks_saved, 1)
  assert.equal(h.recorder.state, 'recording')
  h.video.currentTime = 1
  await h.clock.advance(2450)
  assert.equal(h.frameAttempts.length, 4)
  assert.ok(h.frameAttempts.every((attempt) => attempt === h.frameAttempts[0]))
  assert.equal(h.frameAttempts[0].browser_media_time, 0.5)
  assert.equal(h.snapshot.run.frames_analysed, 1)
  assert.equal(h.snapshot.analysisNotice, null)
  h.video.currentTime = 1.5
  await h.clock.advance(400)
  assert.equal(h.frameAttempts[4].sequence, 2)
  assert.equal(h.frameAttempts[4].browser_media_time, 1.5)
})

test('an authoritative analysis failure aborts the pending sample without stopping video or camera checks', async (t) => {
  const failure = 'analysis_worker_failed'
  const h = harness({
    leaseStatus: (run) => ({ ...run, analysis_status: 'failed', analysis_reason: failure }),
  })
  t.after(() => h.owner.dispose())
  await previewSelectedCamera(h)
  h.owner.start()
  await turn()
  h.video.currentTime = 0.5
  await h.clock.advance(500)
  assert.equal(h.frameRequest.signal.aborted, false)

  h.video.currentTime = 1
  await h.clock.advance(3_500)
  assert.equal(h.frameRequest.signal.aborted, true)
  assert.equal(h.recorder.state, 'recording')
  assert.equal(h.snapshot.run.analysis_status, 'failed')
  assert.match(h.snapshot.analysisNotice, /Video recording is still active/)
  h.deliverLateFrame()
  h.recorder.emitChunk('head')
  await turn()
  assert.equal(h.snapshot.frame, null)
  assert.equal(h.snapshot.run.chunks_saved, 1)
  assert.equal(h.snapshot.run.analysis_reason, failure)
  assert.equal(h.frameAttempts.length, 1)
  assert.equal(h.stops.length, 0)

  await h.clock.advance(11_000)
  assert.equal(h.recorder.state, 'inactive')
  assert.match(h.snapshot.error, /camera stopped delivering new video/i)
})

test('a frame-only server fault still allows the video recording to complete', async (t) => {
  const h = harness({ frameFault: true })
  t.after(() => h.owner.dispose())
  await previewSelectedCamera(h)
  h.owner.start()
  await turn()
  h.video.currentTime = 0.5
  await h.clock.advance(500)
  assert.equal(h.recorder.state, 'recording')
  assert.match(h.snapshot.analysisNotice, /Live analysis stopped/)
  assert.equal(h.snapshot.error, null)
  h.video.currentTime = 1
  await h.clock.advance(500)
  assert.equal(h.frameAttempts.length, 1)

  h.owner.stop()
  await turn()
  h.recorder.emitChunk('head')
  h.recorder.emitStop()
  await turn()
  assert.deepEqual(h.stops, [{ guestToken: token, id: runId, finalSequence: 1, complete: true }])
  assert.equal(h.snapshot.run.recording_status, 'complete')
})

test('Stop shows an authoritative video outcome while host slot cleanup is pending', async (t) => {
  const h = harness({
    stopStatus: (run) => ({ ...run, state: 'stopping', download_available: true, study_status: 'closing' }),
  })
  t.after(() => h.owner.dispose())
  await previewSelectedCamera(h)
  h.owner.start()
  await turn()
  h.owner.stop()
  await turn()
  h.recorder.emitChunk('head')
  h.recorder.emitStop()
  await turn()
  assert.equal(h.track.readyState, 'ended')
  assert.equal(h.stops.length, 1)
  assert.equal(h.snapshot.phase, 'ready')
  assert.equal(h.snapshot.run.state, 'stopping')
  assert.equal(h.snapshot.run.recording_status, 'complete')
  assert.equal(h.snapshot.run.download_available, true)
  await h.clock.advance(5_000)
  assert.equal(h.stops.length, 1)
})

test('Stop retries the same upload through repeated timeouts before marking the video complete', async (t) => {
  const h = harness({ lostChunkResponses: 3 })
  t.after(() => h.owner.dispose())
  h.owner.enable()
  await turn()
  h.owner.selectDevice(selectedId)
  await turn()
  h.owner.start()
  await turn()
  h.owner.stop()
  await turn()
  h.recorder.emitChunk('head')
  h.recorder.emitStop()
  await turn()
  assert.equal(h.track.readyState, 'ended')
  assert.equal(h.stops.length, 0)
  await h.clock.advance(2450)
  assert.equal(h.uploads.length, 4)
  for (const upload of h.uploads) assert.deepEqual(upload, h.uploads[0])
  assert.deepEqual(h.stops, [{ guestToken: token, id: runId, finalSequence: 1, complete: true }])
  assert.equal(h.snapshot.run.recording_status, 'complete')
})

test('a frozen source still stops capture while an analysis response is pending', async (t) => {
  const h = harness({ lostFrameResponses: Infinity })
  t.after(() => h.owner.dispose())
  h.owner.enable()
  await turn()
  h.owner.selectDevice(selectedId)
  await turn()
  h.owner.start()
  await turn()
  h.video.currentTime = 0.5
  await h.clock.advance(500)
  h.video.currentTime = 0.75
  await h.clock.advance(11_500)
  assert.equal(h.recorder.state, 'inactive')
  assert.match(h.snapshot.error, /camera stopped delivering new video/i)
})

test('Stop keeps draining while the host continues acknowledging queued uploads', async (t) => {
  const h = harness({ chunkAckDelayMs: 13_000 })
  t.after(() => h.owner.dispose())
  h.owner.enable()
  await turn()
  h.owner.selectDevice(selectedId)
  await turn()
  h.owner.start()
  await turn()
  h.owner.stop()
  await turn()
  for (let n = 0; n < 4; n++) h.recorder.emitChunk(new Uint8Array(1_100_000))
  h.recorder.emitStop()
  await turn()
  assert.equal(h.track.readyState, 'ended')
  await h.clock.advance(46_000)
  assert.equal(h.snapshot.run.chunks_saved, 3)
  assert.equal(h.stops.length, 0)
  await h.clock.advance(6_000)
  assert.deepEqual(h.stops, [{ guestToken: token, id: runId, finalSequence: 4, complete: true }])
  assert.equal(h.snapshot.run.recording_status, 'complete')
})

test('only unsent video blobs are coalesced, in order, with the same bytes on replay', async (t) => {
  const h = harness()
  t.after(() => h.owner.dispose())
  h.owner.enable()
  await turn()
  h.owner.selectDevice(selectedId)
  await turn()
  h.owner.start()
  await turn()
  h.recorder.emitChunk('head')
  await turn()
  h.recorder.emitChunk('mid1')
  h.recorder.emitChunk('mid2')
  await turn()
  const combined = { guestToken: token, id: runId, sequence: 2, data: Buffer.from('mid1mid2').toString('base64') }
  assert.equal(h.uploads.length, 2)
  assert.deepEqual(h.uploads[1], combined)
  h.owner.stop()
  await turn()
  h.recorder.emitStop()
  await turn()
  h.firstTail.reject(new DOMException('signal timed out', 'TimeoutError'))
  await turn()
  await h.clock.advance(350)
  assert.deepEqual(h.uploads[2], combined)
  h.retryTail.resolve(h.savedTail)
  await turn()
  assert.deepEqual(h.stops, [{ guestToken: token, id: runId, finalSequence: 2, complete: true }])
})

test('a disconnected successful response body preserves the transport error for an exact retry', async () => {
  const url = new URL('../src/remoteCaptureApi.ts', import.meta.url)
  const { outputText } = ts.transpileModule(readFileSync(url, 'utf8'), {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
  })
  const transport = new TypeError('Connection closed during acknowledgement')
  const response = new Response(new ReadableStream({ start: (controller) => controller.error(transport) }))
  const exports = {}
  vm.runInNewContext(outputText, { exports, Headers, AbortSignal, TypeError, fetch: async () => response })
  await assert.rejects(exports.postRemoteChunk(token, runId, 1, 'abcd', new AbortController().signal),
    (error) => error === transport)
})
