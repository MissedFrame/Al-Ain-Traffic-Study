// B2 controlled view and real persistent capture owner with inert browser/API
// boundaries. No ReactDOM, physical camera, real codec or server drain proof.
import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { createHash } from 'node:crypto'
import vm from 'node:vm'

const ts = createRequire(import.meta.url)('typescript')
const jsx = (type, props, key) => ({ type, props: props ?? {}, key }), Fragment = Symbol('Fragment')
function compile(name) {
  const source = new URL(`../src/${name}`, import.meta.url)
  const result = ts.transpileModule(readFileSync(source, 'utf8'), { fileName: name, reportDiagnostics: true,
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } })
  assert.equal(result.diagnostics?.filter((d) => d.category === ts.DiagnosticCategory.Error).length, 0)
  return { source, code: result.outputText }
}
function evaluate(context, name, imports = {}) {
  const compiled = compile(name), module = { exports: {} }
  const wrapper = vm.runInContext(`(function(module,exports,require){${compiled.code}\n})`, context, { filename: compiled.source.pathname })
  wrapper(module, module.exports, (key) => { assert.ok(Object.hasOwn(imports, key), `Unexpected module ${key}`); return imports[key] })
  return module.exports
}
function text(node) {
  if (node === null || node === undefined || typeof node === 'boolean') return ''
  if (Array.isArray(node)) return node.map(text).join('')
  return typeof node === 'object' ? text(node.props?.children) : String(node)
}
function nodes(node, predicate, found = []) {
  if (Array.isArray(node)) { for (const child of node) nodes(child, predicate, found); return found }
  if (!node || typeof node !== 'object') return found
  if (predicate(node)) found.push(node)
  nodes(node.props?.children, predicate, found)
  return found
}
function button(tree, name) {
  const found = nodes(tree, (node) => node.type === 'button' && text(node) === name)
  assert.equal(found.length, 1, `Expected unique ${name}`); return found[0]
}
const id = (n) => `00000000-0000-4000-8000-${String(n).padStart(12, '0')}`
const stopped = () => ({ phase: 'stopped', run: null, result: null, pending: null, skippedSamples: 0, error: null })
function liveRun(start = { operation_id: id(1), source_epoch: id(2), capture_origin: 'browser_video' }, revision = 0) {
  return { schema_version: 1, run_id: id(3), start_operation_id: start.operation_id, source_epoch: start.source_epoch,
    capture_origin: start.capture_origin, state: 'tracking', lease_seconds_remaining: 30,
    segment: { segment_run_id: id(revision ? 14 : 4), camera_id: id(revision ? 15 : 5), session_id: id(revision ? 16 : 6),
      geometry_revision: revision, geometry_sha256: revision ? 'a'.repeat(64) : null,
      counts_state: revision ? 'configured' : 'setup_required', accepted_frames: 0, journal_pending: 0,
      durable_last_frame_id: null, persisted_tracks: 0, passages: revision ? 0 : null,
      turns: revision ? 0 : null, left: revision ? 0 : null, through: revision ? 0 : null, right: revision ? 0 : null },
    drain_state: 'pending', last_receipt: null, error_code: null, test_only: true, field_accepted: false }
}
function grayJpeg(width, height) {
  const bits = Math.ceil(width / 8) * Math.ceil(height / 8) * 2, entropy = Buffer.alloc(Math.ceil(bits / 8))
  if (bits % 8) entropy[entropy.length - 1] = (1 << (8 - bits % 8)) - 1
  return Buffer.concat([Buffer.from([255, 216, 255, 219, 0, 67, 0, ...Array(64).fill(1),
    255, 192, 0, 11, 8, height >> 8, height & 255, width >> 8, width & 255, 1, 1, 17, 0,
    255, 196, 0, 38, 0, 1, ...Array(15).fill(0), 0, 16, 1, ...Array(15).fill(0), 0,
    255, 218, 0, 8, 1, 1, 0, 0, 63, 0]), entropy, Buffer.from([255, 217])])
}
function frameAck(request, run, frameId = 1) {
  const { image_jpeg_base64: unused, ...echo } = request
  const bytes = grayJpeg(request.width, request.height), timestamp = '2026-11-17T10:00:00.000000Z'
  const identity = { run_id: request.run_id, segment_run_id: request.segment_run_id, camera_id: run.segment.camera_id,
    session_id: request.session_id, source_epoch: request.source_epoch, segment_revision: request.segment_revision,
    capture_origin: run.capture_origin, geometry_sha256: run.segment.geometry_sha256 }
  const receipt = createHash('sha256').update(`opaque-server-receipt-${request.sequence}-${frameId}`).digest('hex')
  const ackRun = structuredClone(run)
  ackRun.segment.accepted_frames = Math.max(ackRun.segment.accepted_frames, frameId)
  ackRun.last_receipt = { sequence: request.sequence, request_sha256: receipt, input_sha256: request.input_sha256, frame_id: frameId }
  return { request: echo, result: { schema_version: 1, identity, sequence: request.sequence, request_sha256: receipt,
    input_sha256: request.input_sha256, frame_id: frameId, server_received_utc: timestamp, clock_basis: 'server_receive_utc',
    browser_media_time: request.browser_media_time, reattached: false, image_width: request.width, image_height: request.height,
    image_sha256: createHash('sha256').update(bytes).digest('hex'),
    frame: { type: 'frame', session_id: request.session_id, frame_id: frameId, timestamp, width: request.width, height: request.height,
      source_time: null, inference_ms: 1, inference_fps: 1, objects: [], tracking: { algorithm: 'motion_v1', min_hits: 3, max_lost_seconds: 1, ended_ids: [] },
      image_jpeg_base64: bytes.toString('base64') } }, ingress: { accepted: true, journal_pending: 0 }, run: ackRun }
}
function view() {
  const actions = [], violations = []
  const forbidden = (name) => () => { violations.push(name); throw new Error(name) }
  const context = vm.createContext({ Error, navigator: { mediaDevices: { getUserMedia: forbidden('permission') } },
    fetch: forbidden('fetch') })
  const module = evaluate(context, 'BrowserCameraPreview.tsx', { 'react/jsx-runtime': { jsx, jsxs: jsx, Fragment } })
  const props = { snapshot: stopped(), onStart: () => actions.push('start'), onStop: () => actions.push('stop'),
    rawPreview: jsx('div', { children: 'RAW_PIXELS_SLOT' }), processedFrame: jsx('div', { children: 'PROCESSED_PIXELS_SLOT' }),
    geometry: jsx('div', { children: 'GEOMETRY_SLOT' }) }
  return { props, actions, violations, render: () => module.BrowserCameraPreview(props) }
}

test('controlled preview requests no permission or API and dispatches Start and Stop only on operator intent', () => {
  const h = view(); let tree = h.render()
  assert.equal(button(tree, 'Start live tracking').props.disabled, false)
  assert.equal(button(tree, 'Stop live tracking').props.disabled, true)
  assert.deepEqual(h.actions, []); assert.deepEqual(h.violations, [])
  button(tree, 'Start live tracking').props.onClick(); assert.deepEqual(h.actions, ['start'])
  h.props.snapshot = { ...stopped(), phase: 'running', run: liveRun() }; tree = h.render()
  assert.equal(button(tree, 'Start live tracking').props.disabled, true)
  button(tree, 'Stop live tracking').props.onClick(); assert.deepEqual(h.actions, ['start', 'stop'])
  h.render(); h.render(); assert.deepEqual(h.actions, ['start', 'stop'], 'Re-render/view disposal is not a Stop action')
  assert.deepEqual(h.violations, [])
})

test('unconfigured geometry stays setup-required and processed pixels are separate from advancing raw preview', () => {
  const h = view(); h.props.snapshot = { ...stopped(), phase: 'running', run: liveRun() }
  let tree = h.render(), content = text(tree)
  assert.match(content, /Setup required/); assert.doesNotMatch(content, /passages 0/)
  assert.match(content, /RAW_PIXELS_SLOT/); assert.match(content, /PROCESSED_PIXELS_SLOT/)
  assert.equal(content.split('PROCESSED_PIXELS_SLOT').length - 1, 1, 'The processed component owns its persistent loading/error/Stop stage')
  const configured = liveRun(undefined, 1), bytes = grayJpeg(640, 360)
  const request = { schema_version: 1, run_id: configured.run_id, segment_run_id: configured.segment.segment_run_id,
    session_id: configured.segment.session_id, source_epoch: configured.source_epoch, segment_revision: 1, sequence: 1,
    browser_media_time: 0, source_width: 640, source_height: 360, width: 640, height: 360,
    input_sha256: createHash('sha256').update(bytes).digest('hex'), image_jpeg_base64: bytes.toString('base64') }
  h.props.snapshot = { ...h.props.snapshot, run: configured, result: frameAck(request, configured) }
  tree = h.render(); content = text(tree)
  assert.match(content, /passages 0 · turns 0/)
  assert.match(content, /PROCESSED_PIXELS_SLOT/); assert.match(content, /not the simultaneously advancing preview/)
  assert.match(content, /GEOMETRY_SLOT/)
  assert.deepEqual(h.actions, []); assert.deepEqual(h.violations, [])
})

test('pending geometry and failure states remain explicit with globally actionable Stop and manual retry', () => {
  const h = view(); h.props.snapshot = { ...stopped(), phase: 'applying_geometry', pending: 'geometry', run: liveRun(), error: 'Inert uncertain geometry' }
  let tree = h.render()
  assert.match(text(tree), /New frame admission is paused/); assert.match(text(tree), /Pending geometry/)
  assert.equal(button(tree, 'Start live tracking').props.disabled, true)
  assert.equal(button(tree, 'Stop live tracking').props.disabled, false)
  assert.equal(nodes(tree, (node) => node.props.role === 'alert').length, 1)
  h.props.snapshot = { ...stopped(), phase: 'failed', error: 'Explicit permission failure' }; tree = h.render()
  assert.equal(button(tree, 'Start live tracking').props.disabled, false)
  assert.match(text(tree), /explicitly start again/)
  assert.deepEqual(h.actions, []); assert.deepEqual(h.violations, [])
})

test('ordinary frame exchange preserves preview structure while uncertain frame recovery remains visible', () => {
  const h = view(), snapshot = { ...stopped(), phase: 'running', run: liveRun() }
  h.props.snapshot = snapshot
  const baseline = h.render()
  const structure = tree => nodes(tree, node => ['section', 'button', 'h2', 'h3'].includes(node.type)).map(node => [node.type, node.props.className ?? null, node.type === 'button' ? text(node) : null])
  const statuses = nodes(baseline, node => node.props.role === 'status').length
  for (const pending of ['frame', null, 'frame', null]) {
    h.props.snapshot = { ...snapshot, pending }; const tree = h.render()
    assert.deepEqual(structure(tree), structure(baseline))
    assert.equal(nodes(tree, node => node.props.role === 'status').length, statuses)
    assert.doesNotMatch(text(tree), /Pending frame request/)
    assert.match(text(tree), /PROCESSED_PIXELS_SLOT/)
  }
  h.props.snapshot = { ...snapshot, pending: 'frame', error: 'Uncertain accepted response; reconcile original bytes' }
  const uncertain = h.render()
  assert.match(text(uncertain), /Pending frame request/)
  assert.equal(nodes(uncertain, node => node.props.role === 'alert').length, 1)
  assert.equal(button(uncertain, 'Stop live tracking').props.disabled, false)
  assert.deepEqual(h.actions, []); assert.deepEqual(h.violations, [])
})

const clone = (value) => structuredClone(value)
function deferred() { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b }); return { promise, resolve, reject } }
function track(label = 'Razer Kiyo X', kind = 'video') {
  return { label, kind, readyState: 'live', stopCalls: 0, onended: null, onmute: null,
    stop() { this.stopCalls++; this.readyState = 'ended' } }
}
function stream(...tracks) { return { getTracks: () => tracks, getVideoTracks: () => tracks.filter((t) => t.kind === 'video'), getAudioTracks: () => tracks.filter((t) => t.kind === 'audio') } }
function ownerHarness({ frameCallbacks = true, autoEncode = true, secure = true, deferredLease = false } = {}) {
  const permissions = [], starts = [], frames = [], geometries = [], stops = [], leases = [], polls = [], encodes = [], snapshots = []
  const timers = new Map(), events = new Map(), videoEvents = new Map(), callbacks = new Map()
  let now = 0, timer = 0, callback = 0, uuid = 100, serverRun = null
  class ApiError extends Error { constructor(message, status = null, code = 'fixture', writeOutcome = 'unknown') { super(message); this.status = status; this.code = code; this.writeOutcome = writeOutcome } }
  const video = { videoWidth: 640, videoHeight: 360, readyState: 2, currentTime: 0, paused: true, srcObject: null, muted: false,
    play: async () => { video.paused = false }, pause() { this.paused = true },
    addEventListener(name, fn) { if (!videoEvents.has(name)) videoEvents.set(name, new Set()); videoEvents.get(name).add(fn) },
    removeEventListener(name, fn) { videoEvents.get(name)?.delete(fn) } }
  if (frameCallbacks) {
    video.requestVideoFrameCallback = (fn) => { const n = ++callback; callbacks.set(n, fn); return n }
    video.cancelVideoFrameCallback = (n) => callbacks.delete(n)
  }
  const window = { isSecureContext: secure,
    setInterval(fn, delay) { const n = ++timer; timers.set(n, { fn, delay, at: now + delay }); return n },
    clearInterval(n) { timers.delete(n) },
    addEventListener(name, fn) { if (!events.has(name)) events.set(name, new Set()); events.get(name).add(fn) },
    removeEventListener(name, fn) { events.get(name)?.delete(fn) } }
  class CanvasBlob {
    constructor(parts, options) { this.bytes = Buffer.concat(parts.map((part) => Buffer.from(part))); this.type = options.type; this.size = this.bytes.length }
    async arrayBuffer() { return Uint8Array.from(this.bytes).buffer }
  }
  const api = {
    start(request, signal) { const call = { request: clone(request), signal, ...deferred() }; starts.push(call); return call.promise },
    submitFrame(request, signal, prior) { const call = { request: clone(request), original: request, signal, prior, ...deferred() }; frames.push(call); return call.promise },
    saveGeometry(expected, request, signal) { const call = { expected: clone(expected), request: clone(request), signal, ...deferred() }; geometries.push(call); return call.promise },
    get: async (expected) => { polls.push(clone(expected)); return clone(serverRun) },
    renewLease: async (expected) => { const call = { expected: clone(expected), ...deferred() }; leases.push(call); return deferredLease ? call.promise : clone(serverRun) },
    stop: async (expected, request) => {
      stops.push({ expected: clone(expected), request: clone(request) })
      const stoppedRun = { ...(serverRun ?? liveRun()), state: 'stopped', drain_state: 'drained' }
      stoppedRun.run_id = expected.run_id; stoppedRun.source_epoch = expected.source_epoch
      serverRun = stoppedRun; return clone(stoppedRun)
    },
  }
  const context = vm.createContext({ console, Promise, Error, DOMException, AbortController, Uint8Array, Blob, structuredClone, btoa,
    window, navigator: { mediaDevices: { enumerateDevices: async () => [{ kind: 'videoinput', label: 'Razer Kiyo X', deviceId: 'known-device' }],
      getUserMedia(constraints) { const call = { constraints: clone(constraints), ...deferred() }; permissions.push(call); return call.promise } } },
    performance: { now: () => now }, crypto: { randomUUID: () => id(++uuid), subtle: { digest: async (_algorithm, data) => {
      const bytes = createHash('sha256').update(Buffer.from(data)).digest(); return bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength)
    } } },
    document: { createElement(name) {
      assert.equal(name, 'canvas')
      const canvas = { width: 0, height: 0,
        getContext: () => ({ drawImage(source, x, y, width, height) { assert.equal(source, video); encodes.push({ mediaTime: source.currentTime, width, height }) } }),
        toBlob(fn, type) { assert.equal(type, 'image/jpeg'); const done = () => fn(new CanvasBlob([grayJpeg(canvas.width, canvas.height)], { type }));
          encodes.at(-1).finish = done; if (autoEncode) Promise.resolve().then(done) } }
      return canvas
    } },
  })
  const module = evaluate(context, 'liveCaptureOwner.ts', { './liveAnalysisApi': api, './prototypeApi': { PrototypeApiError: ApiError } })
  const owner = module.createLiveCaptureOwner({ sourceVideo: video, onChange: (snapshot) => snapshots.push(snapshot) })
  async function flush() { for (let n = 0; n < 80; n++) await Promise.resolve() }
  async function advance(ms) {
    const until = now + ms
    for (let n = 0; ; n++) {
      assert.ok(n < 10000, 'Fake timer did not settle')
      const next = [...timers].filter(([, value]) => value.at <= until).sort((a, b) => a[1].at - b[1].at)[0]
      if (!next) break
      now = next[1].at; next[1].at += next[1].delay; next[1].fn(); await flush()
    }
    now = until; await flush()
  }
  return { owner, video, permissions, starts, frames, geometries, stops, leases, polls, encodes, snapshots, timers, callbacks, events, ApiError, flush, advance,
    async begin(value = stream(track())) {
      const pending = owner.start(); await flush(); assert.equal(permissions.length, 1)
      permissions[0].resolve(value); await flush(); await advance(50)
      assert.equal(starts.length, 1); serverRun = liveRun(starts[0].request)
      starts[0].resolve(clone(serverRun)); await pending; await flush(); return value
    },
    present(mediaTime) {
      video.currentTime = mediaTime; const next = callbacks.entries().next().value
      assert.ok(next, 'Expected one owned source callback'); callbacks.delete(next[0]); next[1](now, { mediaTime })
    },
    acknowledge(n = frames.length - 1, changes = {}) {
      const call = frames[n], frameId = (serverRun.segment.accepted_frames ?? 0) + 1
      serverRun = clone(serverRun); serverRun.segment.accepted_frames = frameId
      const ack = frameAck(call.request, clone(serverRun), frameId); Object.assign(ack, changes); call.resolve(ack); return ack
    },
    server(value) { serverRun = clone(value) },
    fire(name) { for (const fn of [...(events.get(name) ?? [])]) fn() },
  }
}
function geometryRequest(run) {
  const policy = { deadband: 0.01, stable_observations: 2, max_gap_seconds: 1, timezone_name: 'UTC', eligible_labels: ['car', 'motorcycle', 'bus', 'truck'] }
  return { schema_version: 1, operation_id: id(900), expected_segment_revision: run.segment.geometry_revision,
    source_epoch: run.source_epoch, source_width: 640, source_height: 360,
    counting_config: { ...policy, algorithm: 'line_crossing_v1', anchor: 'bottom_center', start: [0.5, 0.1], end: [0.5, 0.9],
      positive_label: 'Synthetic positive', negative_label: 'Synthetic negative', repeat_policy: 'every_stable_crossing' },
    turning_config: { ...policy, version: 1, algorithm: 'ordered_approaches_v1', anchor: 'bottom_center', max_traversal_seconds: 60,
      repeat_policy: 'every_ordered_pair', aggregation_time: 'entry', approaches: [
        { key: 'west', label: 'Synthetic entry', start: [0.1, 0.1], end: [0.1, 0.9], enter_direction: 'negative_to_positive' },
        { key: 'east', label: 'Synthetic exit', start: [0.9, 0.1], end: [0.9, 0.9], enter_direction: 'positive_to_negative' }],
      routes: [{ from_approach: 'west', to_approach: 'east', turn: 'through' }], peak_periods: { am: { start: '07:00', end: '10:00' }, pm: { start: '16:00', end: '19:00' } }, peak_step_minutes: 15 } }
}

test('owner construction stays idle and user Start requests only the known video source', async (t) => {
  const h = ownerHarness(); t.after(() => h.owner.dispose())
  assert.equal(h.owner.getSnapshot().phase, 'stopped'); assert.equal(h.permissions.length, 0); assert.equal(h.starts.length, 0)
  const value = await h.begin()
  assert.deepEqual(h.permissions[0].constraints, { audio: false, video: { deviceId: { exact: 'known-device' } } })
  assert.equal(h.video.srcObject, value); assert.equal(h.owner.getSnapshot().phase, 'running')
  assert.equal(h.owner.getSnapshot().run.segment.passages, null)
  assert.equal(h.owner.getSnapshot().run.segment.turns, null)
  await assert.rejects(h.owner.start(), /Stop or reconcile/)
  assert.equal(h.permissions.length, 1)
  await h.owner.stop(); assert.equal(h.video.srcObject, null); assert.ok(value.getTracks().every((item) => item.readyState === 'ended'))
  assert.equal(h.callbacks.size, 0); assert.equal(h.timers.size, 0)
})

test('Stop fences late permission and late successful Start without reviving capture', async () => {
  const permission = ownerHarness(), value = stream(track())
  const starting = permission.owner.start(); await permission.flush(); await permission.owner.stop()
  permission.permissions[0].resolve(value); await starting
  assert.ok(value.getTracks().every((item) => item.readyState === 'ended')); assert.equal(permission.starts.length, 0)
  permission.owner.dispose()
  const h = ownerHarness(), lateStream = stream(track())
  const start = h.owner.start(); await h.flush(); h.permissions[0].resolve(lateStream); await h.flush(); await h.advance(50)
  assert.equal(h.starts.length, 1)
  await h.owner.stop(); assert.equal(h.video.srcObject, null)
  const run = liveRun(h.starts[0].request); h.server(run); h.starts[0].resolve(clone(run)); await start; await h.flush()
  assert.equal(h.stops.length, 1); assert.equal(h.stops[0].expected.run_id, run.run_id)
  assert.notEqual(h.owner.getSnapshot().phase, 'running')
  assert.ok(lateStream.getTracks().every((item) => item.readyState === 'ended')); h.owner.dispose()
})

test('denied or unverified streams never start analysis and all acquired tracks are released', async () => {
  for (const fault of ['denied', 'wrong-label', 'audio', 'multiple']) {
    const h = ownerHarness(), start = h.owner.start(); await h.flush()
    let value
    if (fault === 'denied') h.permissions[0].reject(new DOMException('Inert denied', 'NotAllowedError'))
    else {
      value = fault === 'wrong-label' ? stream(track('Unrelated source')) : fault === 'audio' ? stream(track(), track('Microphone', 'audio')) : stream(track(), track())
      h.permissions[0].resolve(value)
    }
    await start; await h.flush()
    assert.equal(h.starts.length, 0); assert.equal(h.video.srcObject, null)
    assert.equal(h.owner.getSnapshot().phase, 'failed')
    if (value) assert.ok(value.getTracks().every((item) => item.readyState === 'ended'))
    h.owner.dispose()
  }
})

test('one-flight capture freezes pixels and uncertain frame retry preserves sequence mediaTime and bytes', async (t) => {
  const h = ownerHarness(); t.after(() => h.owner.dispose()); await h.begin()
  h.present(0); await h.flush(); assert.equal(h.frames.length, 1)
  const body = clone(h.frames[0].request)
  assert.equal(body.browser_media_time, 0); assert.equal(body.sequence, 1)
  h.present(0.1); h.present(0.2); await h.flush(); assert.equal(h.frames.length, 1)
  h.frames[0].reject(new h.ApiError('Inert unknown outcome')); await h.flush()
  assert.equal(h.owner.getSnapshot().pending, 'frame')
  const retry = h.owner.reconcilePending(); await h.flush()
  assert.equal(h.frames.length, 2); assert.deepEqual(h.frames[1].request, body)
  assert.equal(Object.isFrozen(h.frames[1].original), true)
  h.acknowledge(1); await retry; await h.flush()
  assert.equal(h.owner.getSnapshot().pending, null)
  assert.equal(h.owner.getSnapshot().result.request.browser_media_time, 0)
  h.present(0.3); await h.flush(); assert.equal(h.frames[2].request.sequence, 2)
  assert.equal(h.frames[2].request.browser_media_time, 0.3)
})

test('fallback sampling remains bounded across view-free owner lifetime and stale source stops lease ownership', async () => {
  const h = ownerHarness({ frameCallbacks: false }); const value = await h.begin()
  h.video.currentTime = 0; await h.advance(100); assert.equal(h.frames.length, 1)
  for (let n = 1; n <= 5; n++) { h.video.currentTime = n / 10; await h.advance(100) }
  assert.equal(h.frames.length, 1, 'Slow inference must not create a sample backlog')
  assert.ok(h.owner.getSnapshot().skippedSamples >= 1)
  h.acknowledge(); await h.flush(); h.video.currentTime = 0.6; await h.advance(100)
  assert.equal(h.frames.length, 2)
  await h.advance(5000)
  assert.ok(value.getTracks().every((item) => item.readyState === 'ended'))
  assert.equal(h.video.srcObject, null); assert.ok(h.stops.some((call) => call.request.reason === 'camera_lost'))
  assert.equal(h.timers.size, 0); h.owner.dispose()
})

test('geometry activation waits for in-flight acceptance and resumes fresh pixels in a new segment without backfill', async (t) => {
  const h = ownerHarness(); t.after(() => h.owner.dispose()); await h.begin(); h.present(0); await h.flush()
  const before = h.owner.getSnapshot().run, request = geometryRequest(before)
  const applying = h.owner.saveGeometry(request); await h.flush()
  assert.equal(h.geometries.length, 0, 'Frame acceptance must settle before activation')
  h.present(0.1); await h.flush(); assert.equal(h.frames.length, 1)
  h.acknowledge(); await h.flush(); assert.equal(h.geometries.length, 1)
  h.present(0.2); await h.flush(); assert.equal(h.frames.length, 1)
  const configured = liveRun(h.starts[0].request, 1); h.server(configured)
  const ack = { schema_version: 1, operation_id: request.operation_id, run_id: configured.run_id, source_epoch: configured.source_epoch,
    previous_segment_run_id: before.segment.segment_run_id, segment_run_id: configured.segment.segment_run_id, camera_id: configured.segment.camera_id,
    session_id: configured.segment.session_id, geometry_revision: 1, geometry_sha256: configured.segment.geometry_sha256,
    effective_after_sequence: 1, geometry_effective_frame_id: 1, reattached: false }
  h.geometries[0].resolve(ack); await applying; await h.flush()
  assert.equal(h.owner.getSnapshot().run.segment.counts_state, 'configured')
  assert.equal(h.owner.getSnapshot().run.segment.passages, 0)
  h.present(0.2); await h.flush(); assert.equal(h.frames.length, 1, 'Cutover cannot reuse pre-ACK pixels')
  h.present(0.3); await h.flush(); assert.equal(h.frames.length, 2)
  assert.equal(h.frames[1].request.sequence, 2); assert.equal(h.frames[1].request.segment_revision, 1)
  assert.notEqual(h.frames[1].request.session_id, before.segment.session_id)
  assert.notEqual(h.frames[1].request.segment_run_id, before.segment.segment_run_id)
})

test('page loss and track ending release owned tracks and send Stop while view presentation cannot own cleanup', async () => {
  for (const event of ['pagehide', 'beforeunload', 'track']) {
    const h = ownerHarness(), value = await h.begin()
    if (event === 'track') value.getVideoTracks()[0].onended()
    else h.fire(event)
    await h.flush()
    assert.ok(value.getTracks().every((item) => item.readyState === 'ended'))
    assert.equal(h.video.srcObject, null); assert.equal(h.callbacks.size, 0)
    assert.ok(h.stops.some((call) => call.request.reason === (event === 'track' ? 'camera_lost' : 'page_closed')))
    h.owner.dispose(); assert.ok([...h.events.values()].every((set) => set.size === 0))
  }
})

test('Stop during encoding frame exchange and geometry cannot publish late results or resume the old owner', async () => {
  const encoding = ownerHarness({ autoEncode: false }); const encodedStream = await encoding.begin()
  encoding.present(0); await encoding.flush(); assert.equal(encoding.encodes.length, 1); assert.equal(encoding.frames.length, 0)
  await encoding.owner.stop(); encoding.encodes[0].finish(); await encoding.flush()
  assert.equal(encoding.frames.length, 0); assert.equal(encoding.owner.getSnapshot().result, null)
  assert.ok(encodedStream.getTracks().every((item) => item.readyState === 'ended')); encoding.owner.dispose()
  const h = ownerHarness(); await h.begin(); h.present(0); await h.flush()
  const before = clone(h.owner.getSnapshot().run), late = frameAck(h.frames[0].request, before)
  await h.owner.stop(); assert.equal(h.frames[0].signal.aborted, true)
  h.frames[0].resolve(late); await h.flush()
  assert.equal(h.owner.getSnapshot().result, null); assert.notEqual(h.owner.getSnapshot().phase, 'running'); h.owner.dispose()
  const geometry = ownerHarness(); await geometry.begin()
  const old = geometry.owner.getSnapshot().run, request = geometryRequest(old)
  const pending = geometry.owner.saveGeometry(request), rejected = assert.rejects(pending, /cancelled/)
  await geometry.flush(); assert.equal(geometry.geometries.length, 1)
  await geometry.owner.stop()
  geometry.geometries[0].resolve({ schema_version: 1, operation_id: request.operation_id, run_id: old.run_id,
    source_epoch: old.source_epoch, previous_segment_run_id: old.segment.segment_run_id, segment_run_id: id(14),
    camera_id: id(15), session_id: id(16), geometry_revision: 1, geometry_sha256: 'a'.repeat(64),
    effective_after_sequence: 0, geometry_effective_frame_id: 1, reattached: false })
  await rejected; await geometry.flush()
  assert.notEqual(geometry.owner.getSnapshot().phase, 'running'); assert.equal(geometry.frames.length, 0)
  assert.equal(geometry.owner.getSnapshot().result, null); geometry.owner.dispose()
})

test('foreign geometry acknowledgement remains fenced and reconciliation retains the identical operation', async (t) => {
  const h = ownerHarness(); t.after(() => h.owner.dispose()); await h.begin()
  const before = h.owner.getSnapshot().run, request = geometryRequest(before)
  const pending = h.owner.saveGeometry(request), rejected = assert.rejects(pending, /acknowledgement/)
  await h.flush()
  const configured = liveRun(h.starts[0].request, 1)
  const ack = { schema_version: 1, operation_id: request.operation_id, run_id: before.run_id, source_epoch: before.source_epoch,
    previous_segment_run_id: before.segment.segment_run_id, segment_run_id: configured.segment.segment_run_id,
    camera_id: configured.segment.camera_id, session_id: configured.segment.session_id, geometry_revision: 1,
    geometry_sha256: configured.segment.geometry_sha256, effective_after_sequence: 0, geometry_effective_frame_id: 1, reattached: false }
  h.geometries[0].resolve({ ...ack, source_epoch: id(999) }); await rejected
  assert.equal(h.owner.getSnapshot().pending, 'geometry')
  h.present(0.1); await h.flush(); assert.equal(h.frames.length, 0)
  const retry = h.owner.reconcilePending(); await h.flush()
  assert.deepEqual(h.geometries[1].request, h.geometries[0].request)
  h.server(configured); h.geometries[1].resolve({ ...ack, reattached: true }); await retry
  assert.equal(h.owner.getSnapshot().run.segment.geometry_revision, 1)
  h.present(0.2); await h.flush(); assert.equal(h.frames[0].request.segment_run_id, configured.segment.segment_run_id)
})

test('terminal status fences already-settling frame and lease successes and retains browser teardown', async () => {
  for (const late of ['frame', 'lease']) {
    const h = ownerHarness({ deferredLease: true }), source = track()
    await h.begin(stream(source))
    const active = clone(h.owner.getSnapshot().run)
    if (late === 'frame') { h.present(0); await h.flush(); assert.equal(h.frames.length, 1) }
    else {
      const heartbeat = [...h.timers.values()].find(value => value.delay === 5000)
      assert.ok(heartbeat); heartbeat.fn(); await h.flush(); assert.equal(h.leases.length, 1)
    }
    h.server({ ...active, state: 'stopped', drain_state: 'drained' })
    const poll = [...h.timers.values()].find(value => value.delay === 1000)
    assert.ok(poll); poll.fn(); await h.flush()
    assert.equal(h.owner.getSnapshot().phase, 'stopped')
    assert.equal(source.stopCalls, 1); assert.equal(h.video.srcObject, null)
    assert.equal(h.callbacks.size, 0); assert.equal(h.timers.size, 0)
    if (late === 'frame') h.frames[0].resolve(frameAck(h.frames[0].request, active))
    else h.leases[0].resolve(active)
    await h.flush()
    assert.equal(h.owner.getSnapshot().phase, 'stopped')
    assert.equal(h.owner.getSnapshot().run.state, 'stopped')
    assert.equal(h.owner.getSnapshot().result, null)
    assert.equal(h.video.srcObject, null); assert.equal(h.callbacks.size, 0); assert.equal(h.timers.size, 0)
    h.owner.dispose(); await h.flush()
  }
})
