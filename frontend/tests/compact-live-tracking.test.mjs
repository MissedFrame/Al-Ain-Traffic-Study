// Recorded Section A and B2. Actual client/parent TS modules with inert transport,
// React hooks and presented-video callbacks; no browser/codec/live-camera proof.
import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { createHash } from 'node:crypto'
import vm from 'node:vm'
import { uiModules } from './uiModules.mjs'

const ts = createRequire(import.meta.url)('typescript')
const RUN = '11111111-1111-4111-8111-111111111111'
const CAMERA = '22222222-2222-4222-8222-222222222222'
const SESSION = '33333333-3333-4333-8333-333333333333'
const NEXT_RUN = '44444444-4444-4444-8444-444444444444'
const NEXT_SESSION = '55555555-5555-4555-8555-555555555555'
const HASH = 'a'.repeat(64), MANIFEST = 'b'.repeat(64), ORIGIN = '2026-11-10T04:00:00.000000Z'
const clone = (value) => JSON.parse(JSON.stringify(value))
function deferred() { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b }); return { promise, resolve, reject } }
function run(id = RUN) {
  const session = id === RUN ? SESSION : NEXT_SESSION
  return { run_id: id, session_id: session, camera_id: CAMERA, input_id: 'synthetic-recorded-fixture',
    input_sha256: HASH, model_id: CAMERA, model_sha256: 'c'.repeat(64), config_sha256: 'd'.repeat(64), run_manifest_sha256: MANIFEST,
    state: 'completed', processed_frames: 3, accepted_frames: 3, rejected_frames: 0, journal_pending: 0, drain_state: 'drained',
    persisted_tracks: 0, persisted_passages: 0, persisted_turns: 0, observed_start: ORIGIN, observed_end: '2026-11-10T04:00:00.200000Z',
    source_epoch: `${session}:source`, first_pts: 9009, time_base_num: 1, time_base_den: 24000,
    origin: ORIGIN, origin_kind: 'test', retention: { mode: 'retained_input_copy', sha256: HASH, bytes: 12000,
      duration_seconds: 0.5, duration_basis: 'measured_metadata', manifest_sha256: 'e'.repeat(64) },
    error_code: null, test_only: true, field_accepted: false }
}
function index(selected = run()) {
  return { schema_version: 1, run_id: selected.run_id, camera_id: selected.camera_id, session_id: selected.session_id,
    run_manifest_sha256: selected.run_manifest_sha256, final_status_sha256: 'f'.repeat(64), input_sha256: HASH,
    retained_sha256: HASH, raw_log_sha256: '1'.repeat(64), metadata_sha256: '2'.repeat(64),
    admission_basis: 'terminal_zero_rejections_per_record_reconciliation', source_epoch: selected.source_epoch,
    time_base_num: 1, time_base_den: 24000, anchor_pts: 9009, media_zero_pts: 8008,
    media_mapping_basis: 'hash_bound_retained_stream_origin',
    frames: [9009, 10010, 12012].map((pts, n) => ({ frame_id: n + 1, pts, width: 720, height: 1280,
      objects: n === 2 ? [] : [{ track_id: '17', label: 'car', confidence: n === 0 ? 0.9 : 0.7,
        box: [0.1, 0.2, 0.3, 0.4], confirmed: n === 0, ...(n === 1 ? { observed: false } : {}) }] })) }
}
function code(name) {
  const source = new URL(`../src/${name}`, import.meta.url)
  let input = readFileSync(source, 'utf8')
  if (name === 'studyApi.ts') {
    assert.equal(input.split('import.meta.env.VITE_API_URL').length - 1, 1)
    input = input.replace('import.meta.env.VITE_API_URL', 'undefined')
  }
  const result = ts.transpileModule(input, { fileName: name, reportDiagnostics: true,
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX } })
  assert.equal(result.diagnostics?.filter((d) => d.category === ts.DiagnosticCategory.Error).length, 0)
  return { source, javascript: result.outputText }
}
function evaluate(context, name, imports = {}) {
  // Shared src/ui modules render their actual markup with the harness JSX runtime.
  // A component's own stylesheet is inert here.
  const dependencies = name.endsWith('.tsx')
    ? { ...uiModules(imports['react/jsx-runtime'] ?? {}), [`./${name.replace(/\.tsx$/, '.css')}`]: {}, ...imports } : imports
  const compiled = code(name), module = { exports: {} }
  const wrapper = vm.runInContext(`(function(module,exports,require){${compiled.javascript}\n})`, context, { filename: compiled.source.pathname })
  wrapper(module, module.exports, (dependency) => {
    assert.ok(Object.hasOwn(dependencies, dependency), `Unexpected runtime import ${dependency}`)
    return dependencies[dependency]
  })
  return module.exports
}
function client(payload, { status = 200, digestGate = null } = {}) {
  const calls = [], timers = new Map(); let timer = 0
  const window = { location: { origin: 'http://127.0.0.1:18086' },
    setTimeout(fn, ms) { const id = ++timer; timers.set(id, { fn, ms }); return id }, clearTimeout(id) { timers.delete(id) } }
  const context = vm.createContext({ console, Error, DOMException, URL, URLSearchParams, AbortController, TextEncoder, TextDecoder,
    Uint8Array, ArrayBuffer, Blob, atob, btoa, crypto: { subtle: { digest: async (_algorithm, value) => {
      if (digestGate) { digestGate.started.resolve(); await digestGate.release.promise }
      return Uint8Array.from(createHash('sha256').update(Buffer.from(value)).digest()).buffer
    } } }, window, fetch: async (url, options) => {
      calls.push({ url: String(url), options })
      const value = typeof payload === 'function' ? payload(String(url), options) : payload
      const binary = value instanceof Uint8Array
      const bytes = binary ? value : new TextEncoder().encode(JSON.stringify(value))
      return { ok: status >= 200 && status < 300, status,
        headers: { get: (key) => key.toLowerCase() === 'content-length' ? String(bytes.length) : key.toLowerCase() === 'content-type' ? binary ? 'image/jpeg' : 'application/json' : null },
        json: async () => clone(value), body: new ReadableStream({ start(controller) { controller.enqueue(bytes); controller.close() } }) }
    } })
  const original = evaluate(context, 'prototypeApi.ts')
  const adapter = evaluate(context, 'reviewStudioApi.ts', { './prototypeApi': original })
  const live = evaluate(context, 'liveAnalysisApi.ts', { './prototypeApi': original })
  return { ...adapter, live, calls, timers, ErrorType: original.PrototypeApiError }
}

test('recorded client admits exact run and rational VFR identities without inventing observed flags or JPEG history', async () => {
  const payload = index(), c = client(payload), controller = new AbortController()
  const decoded = await c.trackingHistory(run(), controller.signal)
  assert.deepEqual(clone(decoded), payload)
  assert.equal(c.calls.length, 1)
  assert.equal(c.calls[0].url, `http://127.0.0.1:18086/api/prototype/runs/${RUN}/tracking-history`)
  assert.equal(c.calls[0].options.method, 'GET')
  assert.equal(c.calls[0].options.cache, 'no-store')
  assert.equal(Object.hasOwn(decoded.frames[0].objects[0], 'observed'), false)
  assert.equal(decoded.frames[1].objects[0].observed, false)
  assert.equal(decoded.frames[1].objects[0].confirmed, false)
  assert.equal(Object.hasOwn(decoded.frames[0], 'image_jpeg_base64'), false)
  assert.equal(c.timers.size, 0)
})

test('recorded client rejects wrong cohort hashes source clocks and frame admission joins', async () => {
  const changes = [
    (v) => { v.schema_version = 2 }, (v) => { v.run_id = NEXT_RUN },
    (v) => { v.camera_id = NEXT_RUN }, (v) => { v.session_id = NEXT_SESSION },
    (v) => { v.run_manifest_sha256 = '0'.repeat(64) }, (v) => { v.input_sha256 = '0'.repeat(64) },
    (v) => { v.retained_sha256 = '0'.repeat(64) }, (v) => { v.raw_log_sha256 = 'invalid' },
    (v) => { v.final_status_sha256 = '' }, (v) => { v.metadata_sha256 = 'x'.repeat(64) },
    (v) => { v.admission_basis = 'raw_log_only' }, (v) => { v.media_mapping_basis = 'average_fps' },
    (v) => { v.source_epoch = `${NEXT_SESSION}:source` }, (v) => { v.anchor_pts = 8008 },
    (v) => { v.time_base_num = 2; v.time_base_den = 48000 },
    (v) => { v.frames[0].frame_id = 0 }, (v) => { v.frames[1].frame_id = 3 },
    (v) => { v.frames[1].pts = v.frames[0].pts }, (v) => { v.frames[2].pts = 9000 },
    (v) => { v.frames[1].pts = 1.5 }, (v) => { v.media_zero_pts = Number.MAX_SAFE_INTEGER + 1 },
    (v) => { v.frames.pop() },
  ]
  for (const change of changes) {
    const invalid = index(); change(invalid)
    const c = client(invalid)
    await assert.rejects(c.trackingHistory(run()), (error) => error instanceof c.ErrorType)
    assert.equal(c.calls.length, 1); assert.equal(c.timers.size, 0)
  }
})

test('recorded client rejects invalid boxes object flags counts and oversized responses instead of truncating', async () => {
  const changes = [
    (v) => { v.frames[0].width = 0 }, (v) => { v.frames[0].objects[0].track_id = '' },
    (v) => { v.frames[0].objects[0].confidence = 1.01 },
    (v) => { v.frames[0].objects[0].box = [0.3, 0.2, 0.1, 0.4] },
    (v) => { v.frames[0].objects[0].box[0] = -0.01 },
    (v) => { v.frames[0].objects[0].confirmed = 'true' },
    (v) => { v.frames[0].objects[0].observed = 1 },
    (v) => { v.frames[0].objects = Array.from({ length: 301 }, () => clone(v.frames[0].objects[0])) },
    (v) => {
      v.frames = Array.from({ length: 513 }, (_, n) => ({ ...clone(v.frames[0]), frame_id: n + 1, pts: 9009 + n }))
      return { ...run(), processed_frames: 513, accepted_frames: 513 }
    },
    (v) => { v.padding = 'x'.repeat(4 * 1024 * 1024) },
  ]
  for (const change of changes) {
    const invalid = index(), selected = change(invalid) ?? run()
    const c = client(invalid)
    await assert.rejects(c.trackingHistory(selected), (error) => error instanceof c.ErrorType)
    assert.equal(c.timers.size, 0)
  }
})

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
const depsEqual = (a, b) => a !== undefined && b !== undefined && a.length === b.length && a.every((value, n) => Object.is(value, b[n]))
function mountPlayer({ callbacks = true, cancelCallback = true, nativeSize = [720, 1280], timeBase = [1, 24000], liveEnabled = false } = {}) {
  const instances = new Map(), timers = new Map(), videoNodes = [], requests = [], observers = [], violations = []
  // Inert reconciliation model: real function identities and retained host tokens.
  // This detects subtree replacement; it does not implement browser layout/paint.
  const functionIds = new WeakMap(), hosts = new Map(), commits = [], mounts = [], cleanups = [], digestWaiters = []
  let functionId = 0, hostId = 0, deferDigest = false
  function typeId(type) { if (!functionIds.has(type)) functionIds.set(type, ++functionId); return functionIds.get(type) }
  const events = new Map(), storage = new Map([['prototype.run', JSON.stringify(RUN)]])
  let owner = null, dirty = true, mounted = true, tree = null, props = null, timer = 0, frameCallback = 0, id = 0, updatesAfterUnmount = 0, now = 0
  const liveCalls = [], frameCalls = [], createdUrls = [], revokedUrls = [], acquired = { kind: 'video', label: 'Razer Kiyo X', readyState: 'live', muted: false, stopCalls: 0, stop() { this.readyState = 'ended'; this.stopCalls++ } }
  const capturedStream = { getTracks: () => [acquired], getVideoTracks: () => [acquired], getAudioTracks: () => [] }
  let currentLive = null, geometryProps = null
  let bounds = { left: 0, top: 0, width: 900, height: 506.25, right: 900, bottom: 506.25 }
  const forbidden = (name) => () => { violations.push(name); throw new Error(`Forbidden recorded boundary: ${name}`) }
  const selectedRun = (runId = RUN) => ({ ...run(runId), time_base_num: timeBase[0], time_base_den: timeBase[1] })
  function eventSurface() {
    const handlers = new Map()
    return { handlers,
      addEventListener(name, fn) { if (!handlers.has(name)) handlers.set(name, new Set()); handlers.get(name).add(fn) },
      removeEventListener(name, fn) { handlers.get(name)?.delete(fn) },
      dispatch(name) { for (const fn of [...(handlers.get(name) ?? [])]) fn() } }
  }
  function video() {
    const value = { ...eventSurface(), videoWidth: nativeSize[0], videoHeight: nativeSize[1], currentTime: 999,
      seeking: false, paused: false, readyState: 2, pauseCalls: 0, loadCalls: 0, removed: [], callbacks: new Map(), cancelled: [],
      pause() { this.pauseCalls++; this.paused = true }, play: async () => { value.paused = false }, load() { this.loadCalls++ },
      removeAttribute(name) { this.removed.push(name) }, getBoundingClientRect: () => ({ ...bounds }) }
    if (callbacks) {
      value.requestVideoFrameCallback = (fn) => { const n = ++frameCallback; value.callbacks.set(n, fn); return n }
      if (cancelCallback) value.cancelVideoFrameCallback = (n) => { value.cancelled.push(n); value.callbacks.delete(n) }
    }
    videoNodes.push(value); return value
  }
  const hooks = {
    useRef(initial) { const n = owner.cursor++; owner.slots[n] ??= { kind: 'ref', current: initial }; return owner.slots[n] },
    useId() { const n = owner.cursor++; owner.slots[n] ??= { kind: 'id', value: `inert-${++id}` }; return owner.slots[n].value },
    useState(initial) {
      const instance = owner, n = instance.cursor++
      instance.slots[n] ??= { kind: 'state', value: typeof initial === 'function' ? initial() : initial }
      return [instance.slots[n].value, (value) => {
        if (!mounted || !instance.alive) { updatesAfterUnmount++; return }
        const next = typeof value === 'function' ? value(instance.slots[n].value) : value
        if (!Object.is(next, instance.slots[n].value)) { instance.slots[n].value = next; dirty = true }
      }]
    },
    useEffect(effect, dependencies) {
      const instance = owner, n = instance.cursor++
      instance.slots[n] ??= { kind: 'effect', deps: undefined, cleanup: null }
      if (!depsEqual(instance.slots[n].deps, dependencies)) instance.effects.push({ n, effect, dependencies })
    },
    useMemo(factory, dependencies) {
      const n = owner.cursor++
      if (!owner.slots[n] || !depsEqual(owner.slots[n].deps, dependencies)) owner.slots[n] = { kind: 'memo', deps: dependencies, value: factory() }
      return owner.slots[n].value
    },
  }
  const jsx = (type, properties, key) => ({ type, props: properties ?? {}, key }), Fragment = Symbol('Fragment')
  class Observer {
    constructor(callback) { this.callback = callback; this.disconnected = false; observers.push(this) }
    observe(target) { this.target = target }
    disconnect() { this.disconnected = true }
  }
  const window = { location: { origin: 'http://127.0.0.1:18086' }, isSecureContext: true,
    setTimeout(fn, ms) { const n = ++timer; timers.set(n, { fn, ms }); return n }, clearTimeout(n) { timers.delete(n) },
    setInterval(fn, ms) { const n = ++timer; timers.set(n, { fn, ms, interval: true, at: now + ms }); return n }, clearInterval(n) { timers.delete(n) },
    addEventListener(name, fn) { if (!events.has(name)) events.set(name, new Set()); events.get(name).add(fn) },
    removeEventListener(name, fn) { events.get(name)?.delete(fn) } }
  const context = vm.createContext({ console, Error, DOMException, AbortController, URL, URLSearchParams, TextEncoder, TextDecoder,
    ArrayBuffer, DataView, Uint8Array, Blob, atob, btoa, structuredClone, ResizeObserver: Observer, window, performance: { now: () => now },
    crypto: { subtle: { digest: async (_name, bytes) => {
      const result = Uint8Array.from(createHash('sha256').update(Buffer.from(bytes)).digest()).buffer
      if (deferDigest) { const waiter = deferred(); digestWaiters.push(waiter); await waiter.promise }
      return result
    } }, randomUUID: () => '77777777-7777-4777-8777-777777777777' },
    localStorage: { getItem: (key) => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value), removeItem: (key) => storage.delete(key) },
    fetch: forbidden('network'), navigator: { mediaDevices: {
      enumerateDevices: async () => [{ kind: 'videoinput', label: 'Razer Kiyo X', deviceId: 'known-device' }],
      getUserMedia: liveEnabled ? async (constraints) => { liveCalls.push({ kind: 'permission', constraints: clone(constraints) }); return capturedStream } : forbidden('camera') } } })
  class ImageURL extends URL {
    static createObjectURL(blob) { assert.equal(blob.type, 'image/jpeg'); const value = `blob:synthetic-live-${createdUrls.length + 1}`; createdUrls.push(value); return value }
    static revokeObjectURL(value) { revokedUrls.push(value) }
  }
  context.URL = ImageURL
  context.document = { createElement(name) {
    assert.equal(name, 'canvas'); const canvas = { width: 0, height: 0,
      getContext: () => ({ drawImage() {} }),
      toBlob(done, type) { const bytes = grayJpeg(canvas.width, canvas.height); done({ type, size: bytes.length, arrayBuffer: async () => Uint8Array.from(bytes).buffer }) } }
    return canvas
  } }
  const original = evaluate(context, 'prototypeApi.ts')
  const api = new Proxy({
    catalog: async () => ({ schema_version: 1, config_sha256: 'd'.repeat(64), timezone: 'UTC', inputs: [] }),
    runs: async () => ({items:[selectedRun(), selectedRun(NEXT_RUN)],next_cursor:null}), studies: async () => [],
    run: async (runId) => selectedRun(runId),
    cohort: async (selected) => ({ run_id: selected.run_id, session_id: selected.session_id, items: [], next_cursor: null }),
    processingFrame: async (runId) => ({ schema_version: 1, run_id: runId, session_id: run(runId).session_id,
      state: 'completed', drain_state: 'drained', accepted_status: { processed_frames: 3, accepted_frames: 3, rejected_frames: 0, journal_pending: 0 },
      durable: { persisted_tracks: 0, persisted_passages: 0, persisted_turns: 0, last_frame_id: 3, session_closed: true },
      frame: null, frame_unavailable_reason: 'not_retained' }),
  }, { get(value, key) { return key in value ? value[key] : forbidden(`api.${String(key)}`) } })
  const boundary = { ...original, api, requestPrototypeJson(path, options, decode) {
    const match = path.match(/^\/api\/prototype\/runs\/([^/]+)\/tracking-history$/)
    assert.ok(match, `Unexpected recorded request ${path}`)
    const request = { path, runId: match[1], signal: options.signal, ...deferred() }; requests.push(request)
    // Ignore abort until explicitly settled to test generation fencing too.
    return request.promise.then(decode)
  } }
  const studioApi = evaluate(context, 'reviewStudioApi.ts', { './prototypeApi': boundary })
  const idleSnapshot = { phase: 'stopped', run: null, result: null, pending: null, skippedSamples: 0, error: null }
  const live = new Proxy({
    listClosedSegments: async () => ({ schema_version: 1, items: [], next_cursor: null }),
    getClosedSegment: async (runId) => { liveCalls.push({ kind: 'closed', runId }); return closedRun() },
    cohort: async (binding) => ({ run_id: binding.run_id, session_id: binding.session_id, items: [], next_cursor: null }),
    reviewSummary: async (binding) => ({ schema_version: 1, run_id: binding.run_id, session_id: binding.session_id,
      run_manifest_sha256: binding.run_manifest_sha256, review_basis: 'current_operator_heads', total_tracks: 0,
      reviewed_tracks: 0, unreviewed_tracks: 0, crossings: 0, turns: 0, left: 0, through: 0, right: 0,
      crossing_classes: { LV: 0, MV: 0, HV: 0, MC: 0, UNKNOWN: 0 } }),
    start: async (request) => { liveCalls.push({ kind: 'start', request: clone(request) }); currentLive = liveRun(request); return clone(currentLive) },
    submitFrame(request) { const call = { request: clone(request), ...deferred() }; frameCalls.push(call); return call.promise },
    get: async () => clone(currentLive), renewLease: async () => clone(currentLive),
    stop: async (expected, request) => { liveCalls.push({ kind: 'stop', expected: clone(expected), request: clone(request) }); return { ...clone(currentLive), state: 'stopped', drain_state: 'drained' } },
  }, { get(value, key) { return key in value ? value[key] : forbidden(`live.${String(key)}`) } })
  const actualOwner = liveEnabled ? evaluate(context, 'liveCaptureOwner.ts', { './liveAnalysisApi': live, './prototypeApi': boundary }) : null
  const editor = evaluate(context, 'LiveGeometryEditor.tsx', { react: hooks, 'react/jsx-runtime': { jsx, jsxs: jsx, Fragment } })
  const actualPreview = evaluate(context, 'BrowserCameraPreview.tsx', { 'react/jsx-runtime': { jsx, jsxs: jsx, Fragment } })
  const studio = evaluate(context, 'ReviewStudio.tsx', { react: hooks, 'react/jsx-runtime': { jsx, jsxs: jsx, Fragment }, './ReviewStudio.css': {} })
  const Capture = (value) => { props = value; return jsx(studio.ReviewStudio, value) }
  const app = evaluate(context, 'PrototypeApp.tsx', { react: hooks, 'react/jsx-runtime': { jsx, jsxs: jsx, Fragment },
    './prototypeApi': boundary, './reviewStudioApi': { ...studioApi, reviewSummary: async (runId) => ({ schema_version: 1,
      run_id: runId, session_id: run(runId).session_id, run_manifest_sha256: MANIFEST, review_basis: 'current_operator_heads',
      total_tracks: 0, reviewed_tracks: 0, unreviewed_tracks: 0, crossings: 0, turns: 0, left: 0, through: 0, right: 0,
      crossing_classes: { LV: 0, MV: 0, HV: 0, MC: 0, UNKNOWN: 0 } }) },
    './ReviewStudio': { ReviewStudio: Capture }, './studyApi': evaluate(context, 'studyApi.ts'),
    './BrowserCameraPreview': liveEnabled ? actualPreview : { BrowserCameraPreview: forbidden('preview mount') },
    './RecordingReportPanel': { RecordingReportPanel: () => null },
    './RecordingTrajectoryPlayer': { RecordingTrajectoryPlayer: () => null, SavedRecordingMeasurements: () => null },
    './liveAnalysisApi': live, './liveCaptureOwner': actualOwner ?? { createLiveCaptureOwner: () => ({ getSnapshot: () => idleSnapshot,
      dispose() {}, stop: async () => {}, start: forbidden('idle owner start'), saveGeometry: forbidden('idle owner geometry'), reconcilePending: forbidden('idle owner retry') }) },
    './LiveGeometryEditor': { ...editor, LiveGeometryEditor: (value) => { geometryProps = value; return jsx(editor.LiveGeometryEditor, value) } } })
  function resolve(node, path, seen) {
    if (Array.isArray(node)) return node.map((child, n) => resolve(child, `${path}/${n}`, seen))
    if (!node || typeof node !== 'object') return node
    if (typeof node.type === 'function') {
      const key = `${path}:function-${typeId(node.type)}:${node.key ?? ''}`
      let instance = instances.get(key)
      if (!instance) { instance = { slots: [], effects: [], cursor: 0, alive: true, name: node.type.name }; instances.set(key, instance); mounts.push({ key, type: node.type }) }
      instance.cursor = 0; seen.add(key)
      const previous = owner; owner = instance
      let child; try { child = node.type(node.props) } finally { owner = previous }
      return resolve(child, `${key}/render`, seen)
    }
    const hostKey = `${path}:host-${String(node.type)}:${node.key ?? ''}`
    let host = hosts.get(hostKey)
    if (!host) { host = { token: ++hostId, node: null }; hosts.set(hostKey, host) }
    host.seen = true
    if (node.props.ref && typeof node.props.ref === 'object' && !node.props.ref.current) {
      node.props.ref.current = node.type === 'video' ? video() : { getBoundingClientRect: () => ({ ...bounds }), focus() {} }
      if (node.type === 'video') node.props.ref.current.label = node.props['aria-label']
    }
    const resolved = { ...node, inertHost: host.token, props: { ...node.props, children: resolve(node.props.children, `${hostKey}/children`, seen) } }
    host.node = resolved; return resolved
  }
  function render() {
    let rounds = 0
    while (mounted && dirty) {
      assert.ok(++rounds < 30, 'Generic recorded renderer did not settle'); dirty = false
      for (const host of hosts.values()) host.seen = false
      const seen = new Set(); tree = resolve(jsx(app.default, {}), 'root', seen)
      for (const [key, instance] of instances) if (!seen.has(key)) {
        instance.alive = false; cleanups.push({ key, name: instance.name }); for (const slot of instance.slots) if (slot.kind === 'effect') slot.cleanup?.(); instances.delete(key)
      }
      for (const [key, host] of hosts) if (!host.seen) hosts.delete(key)
      commits.push({ root: nodes(tree, n => n.props.className === 'review-studio')[0]?.inertHost,
        main: nodes(tree, n => n.type === 'main')[0]?.inertHost,
        video: nodes(tree, n => n.props['aria-label'] === 'Persistent live browser source preview')[0]?.inertHost,
        stages: nodes(tree, n => n.props['data-live-stage'] === 'true').map(n => n.inertHost),
        activeView: props?.activeView, source: props?.recording.sourceLabel })
      for (const instance of instances.values()) for (const { n, effect, dependencies } of instance.effects.splice(0)) {
        const slot = instance.slots[n]; slot.cleanup?.(); slot.deps = dependencies; slot.cleanup = effect()
      }
    }
  }
  async function flush() { for (let n = 0; n < 60; n++) { await Promise.resolve(); render() } }
  function click(label) {
    const found = nodes(tree, (node) => node.type === 'button' && text(node) === label)
    assert.equal(found.length, 1); assert.notEqual(found[0].props.disabled, true); found[0].props.onClick(); render()
  }
  function invoke(fn, ...args) { fn(...args); render() }
  function unmount() { mounted = false; for (const instance of instances.values()) { instance.alive = false; for (const slot of instance.slots) if (slot.kind === 'effect') slot.cleanup?.() } }
  render()
  return { requests, videoNodes, observers, violations, liveCalls, frameCalls, acquired, timers, createdUrls, revokedUrls, commits, mounts, cleanups, digestWaiters, flush, click, invoke, unmount,
    holdImageHashes() { deferDigest = true },
    async releaseImageHashes() { deferDigest = false; for (const waiter of digestWaiters.splice(0)) waiter.resolve(); await flush() },
    presentSource(mediaTime) { const source = videoNodes.find(value => value.label === 'Persistent live browser source preview'); assert.ok(source); source.currentTime = mediaTime;
      const callback = source.callbacks.entries().next().value; assert.ok(callback); source.callbacks.delete(callback[0]); callback[1](now, { mediaTime }); render() },
    acceptSource(n = frameCalls.length - 1, change = () => {}) { const call = frameCalls[n], ack = frameAck(call.request, currentLive, n + 1); change(ack); currentLive = clone(ack.run); call.resolve(ack); return ack },
    rejectSource(n = frameCalls.length - 1) { frameCalls[n].reject(new original.PrototypeApiError('Synthetic response outcome unknown', null, 'unknown_frame', 'unknown')) },
    async changeLiveGeometryContext() { const next = liveRun({ operation_id: currentLive.start_operation_id, source_epoch: currentLive.source_epoch, capture_origin: currentLive.capture_origin }, 1);
      currentLive = { ...currentLive, segment: next.segment, last_receipt: null };
      const poll = [...timers.values()].find(value => value.interval && value.ms === 1000); assert.ok(poll); poll.fn(); await flush() },
    get geometryProps() { return geometryProps },
    async advance(ms) { now += ms; for (const value of [...timers.values()]) if (value.interval && value.at <= now) { value.at = now + value.ms; value.fn() } await flush() },
    get props() { return props }, get video() { assert.ok(videoNodes.length); return videoNodes.at(-1) },
    get updatesAfterUnmount() { return updatesAfterUnmount },
    elements: (predicate) => nodes(tree, predicate), content: () => text(tree),
    overlays: () => nodes(tree, (node) => node.props['data-tracking-frame-id'] !== undefined),
    present(mediaTime) {
      const activeVideo = videoNodes.at(-1), callback = activeVideo.callbacks.entries().next().value
      assert.ok(callback, 'Actual player must own a presented-frame callback')
      activeVideo.callbacks.delete(callback[0]); callback[1](0, { mediaTime }); render()
    },
    event(name) { const activeVideo = videoNodes.at(-1); if (name === 'seeking') activeVideo.seeking = true; if (name === 'seeked') activeVideo.seeking = false; activeVideo.dispatch(name); render() },
    selectRun(runId) {
      const selects = nodes(tree, (node) => node.type === 'select' && node.props['aria-label'] === 'Review studio saved run')
      assert.equal(selects.length, 1); assert.notEqual(selects[0].props.disabled, true)
      selects[0].props.onChange({ target: { value: runId } }); render()
    },
    resize(width, height) { bounds = { left: 0, top: 0, width, height, right: width, bottom: height }; for (const observer of observers) if (!observer.disconnected) observer.callback(); render() },
  }
}

async function openPlayback(h) { await h.flush(); h.click('Recording playback'); await h.flush(); assert.equal(h.requests.length, 1) }
async function admit(h, n = 0, payload = index(run(h.requests[n].runId))) { h.requests[n].resolve(payload); await h.flush() }
const mediaTime = (pts) => (pts - 8008) / 24000

test('actual parent aligns only presented native PTS with media-zero and exposes tentative objects truthfully', async (t) => {
  const h = mountPlayer(); t.after(h.unmount); await openPlayback(h)
  h.present(mediaTime(9009)); assert.equal(h.overlays().length, 0, 'No index means no inferred boxes')
  await admit(h); assert.equal(h.overlays().length, 0, 'Admitting history is not a presented frame')
  h.video.currentTime = mediaTime(12012)
  h.present(mediaTime(9009)); assert.equal(h.overlays()[0].props['data-tracking-frame-id'], 1)
  assert.equal(h.overlays()[0].props['data-tracking-session'], SESSION)
  assert.match(h.content(), /car · #17/)
  h.present(mediaTime(10010)); assert.equal(h.overlays()[0].props['data-tracking-frame-id'], 2)
  assert.match(h.content(), /tentative/); assert.match(h.content(), /predicted/)
  const object = nodes(h.overlays()[0], (node) => node.props['data-track-id'] === '17')[0]
  assert.equal(object.props['data-confirmed'], 'false'); assert.match(object.props.style.border, /dashed/)
  h.present(mediaTime(11011)); assert.equal(h.overlays().length, 0, 'VFR gap cannot reuse a nearest/future box')
  h.present(9009 / 24000); assert.equal(h.overlays().length, 0, 'Ignoring nonzero media origin must not match')
  h.present(mediaTime(12012)); assert.equal(h.overlays()[0].props['data-tracking-frame-id'], 3)
  assert.equal(nodes(h.overlays()[0], (node) => node.props['data-track-id'] !== undefined).length, 0)
  assert.deepEqual(h.violations, [])
})

test('seek immediately clears boxes and fences callbacks until an exact newly presented frame', async (t) => {
  const h = mountPlayer(); t.after(h.unmount); await openPlayback(h); await admit(h)
  h.present(mediaTime(10010)); assert.equal(h.overlays().length, 1)
  const stale = [...h.video.callbacks.values()][0]
  h.event('seeking'); assert.equal(h.overlays().length, 0)
  assert.equal(h.video.callbacks.size, 0)
  stale(0, { mediaTime: mediaTime(10010) }); await h.flush(); assert.equal(h.overlays().length, 0)
  h.event('seeked'); assert.equal(h.overlays().length, 0)
  h.present(mediaTime(9009)); assert.equal(h.overlays()[0].props['data-tracking-frame-id'], 1)
  h.present(mediaTime(9009) + 2e-6); assert.equal(h.overlays().length, 0, 'Outside one microsecond tolerance must not match')
  assert.deepEqual(h.violations, [])
})

test('selected-run replacement aborts old index and cancels old video work without cross-run overlay', async (t) => {
  const h = mountPlayer(); t.after(h.unmount); await openPlayback(h)
  const oldVideo = h.video, oldCallback = [...oldVideo.callbacks.values()][0]
  h.selectRun(NEXT_RUN); await h.flush()
  assert.equal(h.requests[0].signal.aborted, true)
  assert.equal(oldVideo.callbacks.size, 0); assert.ok(oldVideo.pauseCalls > 0); assert.ok(oldVideo.loadCalls > 0)
  assert.ok(oldVideo.removed.includes('src')); assert.equal([...oldVideo.handlers.values()].every((set) => set.size === 0), true)
  assert.equal(h.requests.length, 2)
  await admit(h, 0); oldCallback(0, { mediaTime: mediaTime(9009) }); await h.flush()
  assert.equal(h.overlays().length, 0)
  await admit(h, 1); h.present(mediaTime(9009))
  assert.equal(h.overlays()[0].props['data-tracking-session'], NEXT_SESSION)
  h.unmount(); await h.flush()
  assert.equal(h.video.callbacks.size, 0); assert.ok(h.observers.every((observer) => observer.disconnected))
  assert.equal(h.updatesAfterUnmount, 0); assert.deepEqual(h.violations, [])
})

test('unsupported callbacks unavailable history mismatched dimensions and media error never substitute boxes', async (t) => {
  for (const fault of ['unsupported', 'missing-cancel', 'unavailable', 'dimensions', 'error']) {
    const h = mountPlayer({ callbacks: fault !== 'unsupported', cancelCallback: fault !== 'missing-cancel',
      nativeSize: fault === 'dimensions' ? [1280, 720] : [720, 1280] })
    t.after(h.unmount); await openPlayback(h)
    if (fault === 'unavailable') { h.requests[0].reject(new Error('inert history unavailable')); await h.flush() }
    else await admit(h)
    if (fault === 'unsupported' || fault === 'missing-cancel') {
      assert.match(h.content(), /callbacks are unavailable/)
      assert.equal(h.video.callbacks.size, 0)
      h.event('seeking'); h.event('seeked'); await h.flush()
      assert.equal(h.video.callbacks.size, 0, 'Partial callback support cannot register frame work after seeking')
    }
    else {
      h.present(mediaTime(9009))
      if (fault === 'error') {
        assert.equal(h.overlays().length, 1, 'Valid image/PTS control must precede media failure')
        h.event('error'); assert.equal(h.video.callbacks.size, 0)
        assert.match(h.content(), /Recording failed|could not be played/)
      } else assert.match(h.content(), fault === 'dimensions' ? /dimensions do not match/ : /not available|unavailable/)
    }
    assert.equal(h.overlays().length, 0)
    h.unmount(); await h.flush(); assert.equal(h.updatesAfterUnmount, 0)
    assert.deepEqual(h.violations, [])
  }
})

test('two admitted frames inside the native tolerance window are ambiguous and cannot produce an overlay', async (t) => {
  const h = mountPlayer({ timeBase: [1, 10000000] }); t.after(h.unmount); await openPlayback(h)
  const payload = index(); payload.time_base_den = 10000000
  payload.frames[1].pts = 9010
  await admit(h, 0, payload)
  h.present((12012 - 8008) / 10000000)
  assert.equal(h.overlays()[0].props['data-tracking-frame-id'], 3)
  h.present((9009.5 - 8008) / 10000000)
  assert.equal(h.overlays().length, 0, 'Ambiguous exact-tolerance candidates must not pick nearest/first/future')
  assert.deepEqual(h.violations, [])
})

test('compact portrait and landscape video share the actual contained-content rectangle with normalized tracking boxes', async (t) => {
  const close = (actual, expected) => assert.ok(Math.abs(actual - expected) < 1e-7, `${actual} must equal ${expected}`)
  for (const size of [[720, 1280], [1280, 720]]) {
    const h = mountPlayer({ nativeSize: size }); t.after(h.unmount); await openPlayback(h)
    const payload = index(); for (const frame of payload.frames) { frame.width = size[0]; frame.height = size[1] }
    await admit(h, 0, payload); h.present(mediaTime(9009))
    const stage = h.elements((node) => node.props.className === 'review-studio__playback-stage')
    assert.equal(stage.length, 1)
    const video = nodes(stage[0], (node) => node.type === 'video')[0]
    assert.equal(video.props.controls, true); assert.equal(video.props.style.objectFit, 'contain')
    for (const [width, height] of [[900, 506.25], [320, 180]]) {
      h.resize(width, height); await h.flush()
      const plane = h.overlays()[0], actual = plane.props.style
      const scale = Math.min(width / size[0], height / size[1])
      const imageWidth = size[0] * scale, imageHeight = size[1] * scale
      close(actual.left, (width - imageWidth) / 2); close(actual.top, (height - imageHeight) / 2)
      close(actual.width, imageWidth); close(actual.height, imageHeight)
      const box = nodes(plane, (node) => node.props['data-track-id'] === '17')[0].props.style
      const fraction = (value) => Number.parseFloat(value) / 100
      close(actual.left + fraction(box.left) * actual.width, (width - imageWidth) / 2 + 0.1 * imageWidth)
      close(actual.top + fraction(box.top) * actual.height, (height - imageHeight) / 2 + 0.2 * imageHeight)
      close(fraction(box.width) * actual.width, 0.2 * imageWidth)
      close(fraction(box.height) * actual.height, 0.2 * imageHeight)
      if (size[0] === 720 && width === 900) {
        close(actual.width, 284.765625); close(actual.left, 307.6171875)
        close(fraction(box.width) * actual.width, 56.953125)
        assert.notEqual(fraction(box.width) * width, 56.953125, 'Full-width letterbox coordinates are the negative control')
      }
    }
    h.unmount(); assert.deepEqual(h.violations, [])
  }
  const css = readFileSync(new URL('../src/ReviewStudio.css', import.meta.url), 'utf8')
  const compact = css.match(/\.review-studio__playback-stage,\s*\.review-studio__processing-stage\s*\{([^}]+)\}/s)
  assert.ok(compact, 'Both real stage classes must share the bounded layout')
  assert.match(compact[1], /max-width:\s*900px/); assert.match(compact[1], /aspect-ratio:\s*16\s*\/\s*9/)
  assert.match(css, /\.review-studio__processing-stage\s*>\s*img\s*\{[^}]*object-fit:\s*contain/s)
  assert.match(readFileSync(new URL('../src/PrototypeApp.tsx', import.meta.url), 'utf8'), /className="review-studio__processing-stage"/)
})

// Synthetic complete baseline JPEG headers/entropy; browser codec proof is excluded.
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

function frameRequest(mediaTime = 0) {
  const bytes = grayJpeg(640, 360), state = liveRun()
  return { schema_version: 1, run_id: state.run_id, segment_run_id: state.segment.segment_run_id,
    session_id: state.segment.session_id, source_epoch: state.source_epoch, segment_revision: 0, sequence: 1,
    browser_media_time: mediaTime, source_width: 1280, source_height: 720, width: 640, height: 360,
    input_sha256: createHash('sha256').update(bytes).digest('hex'), image_jpeg_base64: bytes.toString('base64') }
}
function resizedAck(request) {
  const ack = frameAck(request, liveRun()), output = grayJpeg(320, 180)
  ack.result.image_width = 320; ack.result.image_height = 180
  ack.result.image_sha256 = createHash('sha256').update(output).digest('hex')
  ack.result.frame.image_jpeg_base64 = output.toString('base64')
  return ack
}
function closedRun() {
  return { version: 2, source_kind: 'browser_live', capture_origin: 'automated_fixture', run_id: id(14),
    run_manifest_sha256: 'b'.repeat(64), final_status_sha256: 'c'.repeat(64), camera_id: id(15), session_id: id(16),
    model_id: id(17), model_sha256: 'd'.repeat(64), config_sha256: 'e'.repeat(64), geometry_revision: 1,
    geometry_sha256: 'f'.repeat(64), geometry_effective_frame_id: 1, source_epoch: id(2), clock_basis: 'server_receive_utc',
    source_manifest_sha256: '1'.repeat(64), observed_start: ORIGIN, observed_end: '2026-11-10T04:00:01.000000Z',
    processed_frames: 3, accepted_frames: 3, rejected_frames: 0, persisted_passages: 0, persisted_turns: 0,
    state: 'stopped', drain_state: 'drained', retention: null, test_only: true, field_accepted: false }
}
function liveEvidence() {
  const binding = closedRun(), bytes = grayJpeg(320, 180), evidenceId = '2'.repeat(64)
  const target = { track_id: id(18), camera_id: binding.camera_id, session_id: binding.session_id,
    source_track_id: 1, detector_model_id: binding.model_id, target_identity_sha256: '3'.repeat(64),
    observed_label: 'car', evidence_unavailable_reason: null }
  target.evidence = { version: 2, evidence_id: evidenceId, run_id: binding.run_id, camera_id: binding.camera_id,
    session_id: binding.session_id, source_track_id: 1, frame_id: 1, frame_timestamp_utc: ORIGIN,
    clock_basis: 'server_receive_utc', capture_origin: binding.capture_origin, browser_media_time: 0.125,
    source_epoch: binding.source_epoch, geometry_revision: 1, geometry_sha256: binding.geometry_sha256,
    bbox_normalized: [0.1, 0.2, 0.3, 0.4], source_frame_width: 640, source_frame_height: 360,
    image_sha256: createHash('sha256').update(bytes).digest('hex'), image_bytes: bytes.length,
    image_width: 320, image_height: 180,
    image_url: `/api/prototype/live-segments/${binding.run_id}/tracks/${target.track_id}/evidence/${evidenceId}.jpg`,
    test_only: true, field_accepted: false }
  return { binding, target, bytes, cohort: { run_id: binding.run_id, session_id: binding.session_id,
    items: [{ target, current_review: null, head_revision: 0, persisted_passages: 0, persisted_turns: 0 }], next_cursor: null } }
}

test('live client correlates Start and Stop to exact owner epoch and preserves setup-required null totals', async () => {
  const request = { schema_version: 1, operation_id: id(1), source_epoch: id(2), source_width: 640,
    source_height: 360, capture_origin: 'browser_video', source_label: 'Synthetic known video' }
  const state = liveRun(request), c = client({ run: state })
  assert.deepEqual(clone(await c.live.start(request)), state)
  assert.equal(JSON.parse(c.calls[0].options.body).operation_id, request.operation_id)
  assert.equal(state.segment.passages, null); assert.equal(state.segment.turns, null)
  for (const change of [v => { v.start_operation_id = id(99) }, v => { v.source_epoch = id(99) },
    v => { v.segment.passages = 0 }, v => { v.origin = ORIGIN }]) {
    const invalid = clone(state); change(invalid); const bad = client({ run: invalid })
    await assert.rejects(bad.live.start(request), e => e instanceof bad.ErrorType)
  }
  const expected = { run_id: state.run_id, source_epoch: state.source_epoch }
  const stoppedState = { ...state, state: 'stopped', drain_state: 'drained' }
  const stop = client({ run: stoppedState })
  assert.equal((await stop.live.stop(expected, { schema_version: 1, operation_id: id(99), reason: 'user_stop' })).state, 'stopped')
  const wrong = client({ run: { ...stoppedState, run_id: id(98) } })
  await assert.rejects(wrong.live.stop(expected, { schema_version: 1, operation_id: id(99), reason: 'user_stop' }), e => e instanceof wrong.ErrorType)
  assert.equal(stop.timers.size, 0)
})

test('live client treats server receipt as opaque across zero fractional and exponent media times and verifies resized output JPEG independently', async () => {
  for (const time of [0, 0.125, 1e-7]) {
    const request = frameRequest(time), ack = resizedAck(request), c = client(ack)
    const result = await c.live.submitFrame(request)
    assert.equal(result.result.request_sha256, ack.result.request_sha256)
    assert.notEqual(result.result.request_sha256, createHash('sha256').update(JSON.stringify(request)).digest('hex'))
    assert.equal(result.result.frame.width, 640); assert.equal(result.result.image_width, 320)
    assert.equal(result.result.frame.height, 360); assert.equal(result.result.image_height, 180)
    assert.equal(JSON.parse(c.calls[0].options.body).browser_media_time, time)
    assert.deepEqual(clone(result.request), ack.request)
    const retry = clone(ack); retry.result.reattached = true
    assert.equal((await client(retry).live.submitFrame(request, undefined, result)).result.reattached, true)
  }
})

test('live frame client rejects stale identity clocks speeds altered bytes and inconsistent retries without converting unknown writes to success', async () => {
  const request = frameRequest()
  const changes = [v => { v.request.browser_media_time = 1 }, v => { v.result.identity.source_epoch = id(90) },
    v => { v.result.identity.segment_revision = 1 }, v => { v.result.clock_basis = 'native_pts' },
    v => { v.result.frame.source_time = { pts: 0 } }, v => { v.result.frame.speed = { measurements: [{ value: 1 }] } },
    v => { v.result.image_sha256 = '0'.repeat(64) }, v => { v.result.image_width++ },
    v => { v.result.frame.image_jpeg_base64 = grayJpeg(1, 1).toString('base64') },
    v => { v.run.last_receipt.request_sha256 = '0'.repeat(64) }]
  for (const change of changes) {
    const value = resizedAck(request); change(value); const c = client(value)
    await assert.rejects(c.live.submitFrame(request), e => e instanceof c.ErrorType && e.writeOutcome === 'unknown')
    assert.equal(c.calls.length, 1); assert.equal(c.timers.size, 0)
  }
  const requestBad = { ...request, input_sha256: '0'.repeat(64) }, unsent = client(resizedAck(request))
  await assert.rejects(unsent.live.submitFrame(requestBad), e => e instanceof unsent.ErrorType && e.writeOutcome === 'not_sent')
  assert.equal(unsent.calls.length, 0)
  const prior = resizedAck(request), changed = clone(prior)
  changed.result.request_sha256 = '9'.repeat(64); changed.run.last_receipt.request_sha256 = changed.result.request_sha256
  const retry = client(changed)
  await assert.rejects(retry.live.submitFrame(request, undefined, prior), e => e instanceof retry.ErrorType && e.writeOutcome === 'unknown')
})

test('closed live cohort and bounded evidence JPEG retain version-two receive-clock geometry identity without recorded-file coercion', async () => {
  const fixture = liveEvidence(), c = client(fixture.cohort)
  const decoded = await c.live.cohort(fixture.binding)
  assert.deepEqual(clone(decoded), fixture.cohort)
  const image = client(fixture.bytes), blob = await image.live.fetchEvidence(fixture.binding, fixture.target, fixture.target.evidence, new AbortController().signal)
  assert.equal(blob.type, 'image/jpeg'); assert.equal(blob.size, fixture.bytes.length)
  assert.deepEqual(Buffer.from(await blob.arrayBuffer()), fixture.bytes)
  assert.equal(image.calls[0].options.redirect, 'error'); assert.equal(image.timers.size, 0)
  for (const change of [v => { v.items[0].target.evidence.version = 1 },
    v => { v.items[0].target.evidence.source_time = { pts: 0 } },
    v => { v.items[0].target.evidence.geometry_sha256 = '0'.repeat(64) },
    v => { v.items[0].target.evidence.capture_origin = 'browser_video' },
    v => { v.items[0].target.evidence.image_url = '/api/prototype/runs/wrong/image.jpg' }]) {
    const invalid = clone(fixture.cohort); change(invalid); const bad = client(invalid)
    await assert.rejects(bad.live.cohort(fixture.binding), e => e instanceof bad.ErrorType)
  }
  for (const change of [v => { v.state = 'tracking' }, v => { v.drain_state = 'pending' },
    v => { v.geometry_revision = 0 }, v => { v.retention = { mode: 'retained_input_copy' } },
    v => { v.first_pts = 0 }, v => { v.accepted_frames = 0 }]) {
    const invalid = closedRun(); change(invalid); const bad = client(invalid)
    await assert.rejects(bad.live.getClosedSegment(invalid.run_id), e => e instanceof bad.ErrorType)
  }
  const tampered = Uint8Array.from(fixture.bytes); tampered[10] ^= 1
  await assert.rejects(client(tampered).live.fetchEvidence(fixture.binding, fixture.target, fixture.target.evidence, new AbortController().signal), /hash|JPEG|dimensions/i)
})

function liveEvaluation() {
  const binding = closedRun(), profile = { version: 1, profile: 'review_assisted_prototype', run_id: binding.run_id,
    run_manifest_sha256: binding.run_manifest_sha256, expected_review_selection_sha256: '4'.repeat(64) }
  const study = { schema_version: 3, study_id: id(20), revision: 2, prototype_profile: profile,
    source_selection: { camera_ids: [binding.camera_id], start: binding.observed_start, end: '2026-11-10T04:00:02.000000Z' } }
  const source = { schema_version: 1, source_kind: binding.source_kind, capture_origin: binding.capture_origin,
    clock_basis: binding.clock_basis, source_epoch: binding.source_epoch, source_manifest_sha256: binding.source_manifest_sha256,
    geometry_revision: binding.geometry_revision, geometry_sha256: binding.geometry_sha256,
    geometry_effective_frame_id: 1, config_sha256: binding.config_sha256,
    time_scope: 'partial_server_receive_operational_evidence', physical_capture_utc_verified: false,
    native_pts_available: false, retained_recording_available: false }
  const evaluation = { schema_version: 1, report_type: 'prototype_evaluation', study_id: study.study_id, revision: 2,
    input_sha256: '5'.repeat(64), state: 'prototype_draft', field_acceptance: false, snapshot: { schema_version: 5, storage: 'jsonl_spool',
      snapshot_id: id(21), study_id: study.study_id, revision: study.revision, input_sha256: '5'.repeat(64),
      manifest_ref: `data/studies/${study.study_id}/snapshots/${id(21)}/manifest.json`, manifest_sha256: '7'.repeat(64),
      provenance: { snapshot_sha256: '7'.repeat(64), authoritative: true, state: 'read_only_snapshot', transaction: 'repeatable_read_read_only',
        review_selection_sha256: profile.expected_review_selection_sha256, narrative_sha256: '6'.repeat(64), profile_sha256: '8'.repeat(64),
        selection: clone(study.source_selection), run: clone(binding), live_source: clone(source) } },
    review_selection_sha256: profile.expected_review_selection_sha256, narrative_sha256: '6'.repeat(64), profile,
    run: binding, live_source: source, summary: { passages: 0, turning_occurrences: 0, class_counts: { LV: 0, MV: 0, HV: 0, MC: 0, UNKNOWN: 0 } },
    tables: [], turning_diagram_svg: '<svg/>', limitations: ['Synthetic partial receive-clock evidence'], blockers: [] }
  return { study, evaluation }
}
test('live report adapter binds frozen revision cut camera and partial receive-clock provenance while excluding speed and heading', async () => {
  const { study, evaluation } = liveEvaluation(), c = client({ evaluation })
  const result = await c.live.evaluateLiveStudy(study)
  assert.deepEqual(clone(result.live_source), evaluation.live_source)
  assert.equal(result.run.retention, null); assert.equal(c.calls[0].options.method, 'POST')
  assert.deepEqual(JSON.parse(c.calls[0].options.body), {})
  for (const change of [v => { v.revision++ }, v => { v.review_selection_sha256 = '0'.repeat(64) },
    v => { v.run.camera_id = id(99) }, v => { v.run.first_pts = 0 },
    v => { v.live_source.physical_capture_utc_verified = true },
    v => { v.snapshot.provenance.live_source.native_pts_available = true },
    v => { v.snapshot.study_id = id(99) }, v => { v.snapshot.revision++ },
    v => { v.snapshot.input_sha256 = '0'.repeat(64) },
    v => { v.snapshot.provenance.review_selection_sha256 = '0'.repeat(64) },
    v => { v.snapshot.provenance.narrative_sha256 = '0'.repeat(64) },
    v => { v.snapshot.provenance.run.run_id = id(99) },
    v => { v.snapshot.provenance.run.geometry_sha256 = '0'.repeat(64) },
    v => { v.snapshot.provenance.selection.start = '2026-11-10T03:00:00.000000Z' },
    v => { v.snapshot.manifest_ref = 'data/studies/foreign/snapshots/foreign/manifest.json' },
    v => { v.tables = [{ name: 'heading', columns: [], rows: [], total_rows: 0, preview_limit: 100 }] },
    v => { v.speed = {} }]) {
    const invalid = clone(evaluation); change(invalid); const bad = client({ evaluation: invalid })
    await assert.rejects(bad.live.evaluateLiveStudy(study), e => e instanceof bad.ErrorType)
  }
})

test('actual geometry helpers reject blank configuration and letterboxes while mapping portrait and landscape source coordinates', () => {
  const context = vm.createContext({ console, Error })
  const editor = evaluate(context, 'LiveGeometryEditor.tsx', { react: {}, 'react/jsx-runtime': {} })
  const blank = editor.emptyLiveGeometry()
  assert.deepEqual(clone(blank.counting_config.start), [0, 0]); assert.deepEqual(clone(blank.turning_config.approaches), [])
  assert.ok(editor.liveGeometryErrors(blank).length > 5)
  const configured = geometryRequest(liveRun()), value = { counting_config: configured.counting_config, turning_config: configured.turning_config }
  assert.deepEqual(clone(editor.liveGeometryErrors(value)), [])
  for (const source of [[720, 1280], [1280, 720]]) {
    const plane = editor.geometryContentRect(320, 180, ...source)
    assert.ok(Math.abs(plane.width / plane.height - source[0] / source[1]) < 1e-10)
    const center = editor.normalizedGeometryPoint(170, 110, { left: 10, top: 20, width: 320, height: 180 }, ...source)
    assert.deepEqual(clone(center), [0.5, 0.5])
  }
  assert.equal(editor.normalizedGeometryPoint(11, 110, { left: 10, top: 20, width: 320, height: 180 }, 720, 1280), null)
  assert.equal(editor.geometryContentRect(0, 180, 720, 1280), null)
  const overlapping = clone(value); overlapping.turning_config.approaches[1].start = overlapping.turning_config.approaches[0].start
  assert.match(editor.liveGeometryErrors(overlapping).join(' '), /touch|intersect/)
  const route = clone(value); route.turning_config.routes[0].to_approach = 'west'
  assert.match(editor.liveGeometryErrors(route).join(' '), /different valid gates/)
})

test('actual Parent keeps capture across all views and recorded selection while global Stop bypasses a dirty study and geometry stays locked before decoded evidence', async (t) => {
  const h = mountPlayer({ liveEnabled: true }); t.after(h.unmount); await h.flush()
  assert.equal(h.liveCalls.length, 0)
  h.click('Recordings'); await h.flush()
  const setup = h.elements(n => n.type === 'details' && nodes(n, x => x.type === 'summary' && text(x) === 'Live analysis setup (closed by default)').length === 1)[0]
  assert.ok(setup); h.invoke(setup.props.onToggle, { currentTarget: { open: true } }); await h.flush()
  h.click('Start live tracking'); await h.flush(); await h.advance(50)
  assert.equal(h.liveCalls.filter(c => c.kind === 'permission').length, 1)
  assert.equal(h.liveCalls.filter(c => c.kind === 'start').length, 1)
  assert.equal(h.liveCalls[0].constraints.audio, false)
  assert.ok(h.geometryProps); assert.equal(h.geometryProps.locked, true)
  h.invoke(h.geometryProps.onSave); await h.flush()
  assert.equal(h.liveCalls.filter(c => c.kind === 'geometry').length, 0)
  for (const view of ['Review', 'Results', 'Reports', 'Recordings']) {
    h.click(view); await h.flush()
    assert.equal(h.acquired.stopCalls, 0, 'View unmount cannot stop the parent-owned stream')
    assert.match(h.content(), /Live owner running/)
  }
  h.click('Review'); await h.flush(); h.selectRun(NEXT_RUN); await h.flush()
  assert.equal(h.liveCalls.filter(c => c.kind === 'start').length, 1)
  assert.equal(h.acquired.stopCalls, 0)
  h.click('Reports'); await h.flush()
  const studyName = h.elements(n => n.type === 'label' && text(n).startsWith('Study name'))[0]
  const input = nodes(studyName, n => n.type === 'input')[0]
  h.invoke(input.props.onChange, { target: { value: 'Unsaved synthetic study' } }); await h.flush()
  h.click('Review'); await h.flush(); assert.equal(h.props.activeView, 'reports')
  h.click('Stop live analysis'); await h.flush()
  assert.equal(h.acquired.stopCalls, 1); assert.equal(h.liveCalls.filter(c => c.kind === 'stop').length, 1)
  assert.equal(h.liveCalls.find(c => c.kind === 'stop').request.reason, 'user_stop')
  assert.deepEqual(h.violations, [])
})

test('actual Parent selects stopped live binding with truthful badge and no recording or native index while preserving separate capture ownership', async (t) => {
  const h = mountPlayer({ liveEnabled: true }); t.after(h.unmount); await h.flush()
  const select = h.elements(n => n.type === 'select' && n.props['aria-label'] === 'Review studio closed live segment')[0]
  h.invoke(select.props.onChange, { target: { value: closedRun().run_id } }); await h.flush()
  assert.equal(h.liveCalls.filter(c => c.kind === 'closed').length, 1)
  assert.equal(h.props.modeLabel, 'Stopped live segment · server-observed time')
  assert.equal(h.props.recording.kindLabel, 'Live segment')
  assert.equal(h.elements(n => n.type === 'button' && text(n) === 'Recording playback').length, 0)
  assert.match(h.content(), /server-observed receive time|server-observed time/)
  assert.equal(h.requests.length, 0); assert.equal(h.liveCalls.filter(c => ['start', 'permission', 'stop'].includes(c.kind)).length, 0)
  h.click('Reports'); await h.flush()
  assert.match(h.content(), /report|study/i)
  assert.equal(h.props.modeLabel, 'Stopped live segment · server-observed time')
  assert.deepEqual(h.violations, [])
})

test('actual Parent unlocks geometry only after the current analyzed JPEG decodes and stale image callbacks cannot revive readiness', async (t) => {
  const h = mountPlayer({ liveEnabled: true }); t.after(h.unmount); await h.flush(); h.click('Recordings'); await h.flush()
  const setup = h.elements(n => n.type === 'details' && nodes(n, x => x.type === 'summary' && text(x) === 'Live analysis setup (closed by default)').length === 1)[0]
  h.invoke(setup.props.onToggle, { currentTarget: { open: true } }); await h.flush()
  h.click('Start live tracking'); await h.flush(); await h.advance(50)
  h.presentSource(0); await h.flush(); assert.equal(h.frameCalls.length, 1)
  const first = h.acceptSource(); await h.flush()
  const images = () => h.elements(n => n.type === 'img' && n.props['data-live-image'])
  assert.equal(images().length, 2, 'Presentation and geometry each use the acknowledged JPEG, not raw-video overlay')
  const oldPlane = images().at(-1)
  assert.equal(h.geometryProps.locked, true, 'Hash-verified bytes alone do not prove decoded source dimensions')
  h.invoke(oldPlane.props.onLoad, { currentTarget: { naturalWidth: first.result.image_width + 1, naturalHeight: first.result.image_height } })
  await h.flush(); assert.equal(h.geometryProps.locked, true)
  assert.match(h.content(), /Decoded processed JPEG dimensions do not match/)
  h.presentSource(0.1); await h.flush(); const second = h.acceptSource(); await h.flush()
  const freshPlane = images().at(-1); assert.ok(freshPlane); assert.notEqual(freshPlane.props.src, oldPlane.props.src)
  h.invoke(oldPlane.props.onLoad, { currentTarget: { naturalWidth: first.result.image_width, naturalHeight: first.result.image_height } })
  await h.flush(); assert.equal(h.geometryProps.locked, true, 'An old successful decode cannot authorize current geometry')
  h.invoke(freshPlane.props.onLoad, { currentTarget: { naturalWidth: second.result.image_width, naturalHeight: second.result.image_height } })
  await h.flush(); assert.equal(h.geometryProps.locked, false)
  h.invoke(oldPlane.props.onError); await h.flush(); assert.equal(h.geometryProps.locked, false, 'An old error cannot clear current readiness')
  h.click('Stop live analysis'); await h.flush()
  assert.equal(h.acquired.stopCalls, 1); assert.equal(images().length, 0)
  assert.ok(h.createdUrls.every(url => h.revokedUrls.includes(url)), 'Every retired acknowledged image URL is released')
  h.invoke(freshPlane.props.onLoad, { currentTarget: { naturalWidth: second.result.image_width, naturalHeight: second.result.image_height } })
  await h.flush(); assert.notEqual(h.geometryProps?.locked, false)
  assert.deepEqual(h.violations, [])
})

function editorHarness(initialValue) {
  const slots = [], effects = [], changes = [], saves = [], calls = []
  let cursor = 0, tree, dirty = true, locked = false, value = structuredClone(initialValue)
  const jsx = (type, props) => ({ type, props: props ?? {} }), Fragment = Symbol('Fragment')
  const host = { getBoundingClientRect: () => ({ left: 10, top: 20, width: 320, height: 180 }), focus() {}, setPointerCapture() {} }
  const hooks = {
    useRef(initial) { const n = cursor++; slots[n] ??= { current: initial }; return slots[n] },
    useId() { const n = cursor++; slots[n] ??= { id: `inert-editor-${n}` }; return slots[n].id },
    useState(initial) { const n = cursor++; slots[n] ??= { value: typeof initial === 'function' ? initial() : initial };
      return [slots[n].value, next => { slots[n].value = typeof next === 'function' ? next(slots[n].value) : next; dirty = true }] },
    useEffect(fn, dependencies) { const n = cursor++; slots[n] ??= { dependencies: undefined };
      if (!depsEqual(slots[n].dependencies, dependencies)) { slots[n].dependencies = dependencies; effects.push(fn) } },
  }
  const context = vm.createContext({ console, Error, structuredClone, window: { addEventListener() {}, removeEventListener() {} },
    ResizeObserver: class { observe() {} disconnect() {} } })
  const editor = evaluate(context, 'LiveGeometryEditor.tsx', { react: hooks, 'react/jsx-runtime': { jsx, jsxs: jsx, Fragment } })
  function render() {
    for (let n = 0; dirty; n++) {
      assert.ok(n < 20, 'Geometry hook boundary did not settle'); dirty = false; cursor = 0
      tree = editor.LiveGeometryEditor({ source: { width: 720, height: 1280, source_epoch: id(2) }, value, locked, message: null,
        media: jsx('img', { alt: 'Synthetic source plane' }), onChange(next) { changes.push(structuredClone(next)); value = next; dirty = true },
        onSave() { saves.push(structuredClone(value)) }, onCancel() { calls.push('cancel') } })
      for (const node of nodes(tree, n => n.props.ref && typeof n.props.ref === 'object')) node.props.ref.current = host
      for (const effect of effects.splice(0)) effect()
    }
  }
  function invoke(fn, ...args) { fn(...args); render() }
  function button(name) { const list = nodes(tree, n => n.type === 'button' && text(n) === name); assert.equal(list.length, 1); return list[0] }
  render()
  return { editor, changes, saves, calls, invoke, button, get value() { return value }, get tree() { return tree },
    replace(next) { value = structuredClone(next); dirty = true; render() },
    lock() { locked = true; dirty = true; render() } }
}

test('actual geometry editor draws only within source pixels and preserves Undo Cancel and locked draft boundaries', () => {
  const h = editorHarness({ counting_config: geometryRequest(liveRun()).counting_config, turning_config: geometryRequest(liveRun()).turning_config })
  const drawing = () => nodes(h.tree, n => n.props['aria-label'] === 'Source-image geometry drawing area')[0]
  h.invoke(drawing().props.onPointerDown, { clientX: 11, clientY: 110 })
  assert.equal(h.changes.length, 0, 'Portrait letterbox cannot become a normalized endpoint')
  h.invoke(drawing().props.onPointerDown, { clientX: 170, clientY: 65 })
  assert.deepEqual(clone(h.value.counting_config.start), [0.5, 0.25])
  h.invoke(drawing().props.onPointerDown, { clientX: 170, clientY: 155 })
  assert.deepEqual(clone(h.value.counting_config.end), [0.5, 0.75])
  assert.equal(h.saves.length, 0, 'Drawing does not activate geometry')
  h.invoke(h.button('Undo geometry edit').props.onClick)
  assert.deepEqual(clone(h.value.counting_config.end), [0.5, 0.25])
  h.invoke(h.button('Cancel geometry draft').props.onClick); assert.deepEqual(h.calls, ['cancel'])
  const changes = h.changes.length; h.lock()
  h.invoke(drawing().props.onPointerDown, { clientX: 170, clientY: 110 })
  h.invoke(h.button('Save geometry for future frames').props.onClick)
  assert.equal(h.changes.length, changes); assert.equal(h.saves.length, 0)
})

test('actual geometry editor canonicalizes label toggles and accepts server boundary policies including midnight before explicit Save', async () => {
  const request = geometryRequest(liveRun()), h = editorHarness({ counting_config: request.counting_config, turning_config: request.turning_config })
  const groups = () => nodes(h.tree, n => n.type === 'fieldset' && n.props.className === 'review-studio__geometry-labels')
  assert.equal(groups().length, 2)
  for (const groupIndex of [0, 1]) {
    const findCar = () => nodes(groups()[groupIndex], n => n.type === 'label' && text(n) === 'car')[0]
    h.invoke(nodes(findCar(), n => n.type === 'input')[0].props.onChange, { target: { checked: false } })
    h.invoke(nodes(findCar(), n => n.type === 'input')[0].props.onChange, { target: { checked: true } })
  }
  assert.deepEqual(clone(h.value.counting_config.eligible_labels), ['car', 'motorcycle', 'bus', 'truck'])
  assert.deepEqual(clone(h.value.turning_config.eligible_labels), ['car', 'motorcycle', 'bus', 'truck'])
  const valid = structuredClone(h.value)
  valid.counting_config.deadband = 0.0001; valid.counting_config.stable_observations = 10; valid.counting_config.max_gap_seconds = 0.05
  valid.turning_config.deadband = 0.1; valid.turning_config.stable_observations = 2; valid.turning_config.max_gap_seconds = 5
  valid.turning_config.max_traversal_seconds = 600; valid.turning_config.peak_periods.pm = { start: '23:00', end: '24:00' }
  h.replace(valid); h.invoke(h.button('Save geometry for future frames').props.onClick)
  assert.equal(h.saves.length, 1)
  const expected = { run_id: liveRun().run_id, source_epoch: request.source_epoch }
  const ack = { schema_version: 1, operation_id: request.operation_id, run_id: expected.run_id, source_epoch: expected.source_epoch,
    previous_segment_run_id: liveRun().segment.segment_run_id, segment_run_id: id(14), camera_id: id(15), session_id: id(16),
    geometry_revision: 1, geometry_sha256: HASH, effective_after_sequence: 2, geometry_effective_frame_id: 1, reattached: false }
  const c = client(ack), wire = { ...request, ...h.saves[0] }
  assert.equal((await c.live.saveGeometry(expected, wire)).geometry_revision, 1)
  assert.deepEqual(JSON.parse(c.calls[0].options.body).turning_config.peak_periods.pm, { start: '23:00', end: '24:00' })
  const changes = [v => { v.counting_config.deadband = 0 }, v => { v.counting_config.stable_observations = 11 },
    v => { v.counting_config.max_gap_seconds = 5.01 }, v => { v.counting_config.start = [0.5, 0.5]; v.counting_config.end = [0.505, 0.5] },
    v => { v.turning_config.max_traversal_seconds = 601 }, v => { v.turning_config.peak_periods.pm.end = '24:15' },
    v => { v.turning_config.peak_periods.pm = { start: '23:30', end: '24:00' } }]
  for (const change of changes) {
    const invalid = structuredClone(valid); change(invalid); const count = h.saves.length
    h.replace(invalid); h.invoke(h.button('Save geometry for future frames').props.onClick)
    assert.equal(h.saves.length, count, 'Out-of-contract UI values cannot dispatch activation')
    const bad = client(ack)
    await assert.rejects(async () => bad.live.saveGeometry(expected, { ...request, ...invalid }), e => e instanceof bad.ErrorType && e.writeOutcome === 'not_sent')
    assert.equal(bad.calls.length, 0)
  }
})

test('closed live evidence abort during post-body SHA verification rejects instead of returning a stale Blob', async () => {
  const fixture = liveEvidence(), digestGate = { started: deferred(), release: deferred() }
  const c = client(fixture.bytes, { digestGate }), controller = new AbortController()
  const reason = new DOMException('Synthetic selection changed during SHA verification', 'AbortError')
  const read = c.live.fetchEvidence(fixture.binding, fixture.target, fixture.target.evidence, controller.signal)
  const rejected = assert.rejects(read, error => error === reason || error.name === 'AbortError')
  await digestGate.started.promise
  assert.equal(c.calls.length, 1, 'A complete valid body must reach actual byte verification before abort')
  controller.abort(reason); digestGate.release.resolve()
  await rejected
  assert.equal(c.calls[0].options.signal.aborted, true); assert.equal(c.timers.size, 0)
})

// Host tokens below are an inert reconciliation oracle, never actual DOM/paint evidence.
async function openLivePresentation(h) {
  await h.flush(); h.click('Recordings'); await h.flush()
  const setup = h.elements(n => n.type === 'details' && nodes(n, x => x.type === 'summary' && text(x) === 'Live analysis setup (closed by default)').length === 1)[0]
  assert.ok(setup); h.invoke(setup.props.onToggle, { currentTarget: { open: true } }); await h.flush()
  h.click('Start live tracking'); await h.flush(); await h.advance(50)
}
function liveImages(h) { return h.elements(n => n.type === 'img' && n.props['data-live-image']) }
function candidates(h) { return liveImages(h).filter(n => n.props['data-live-image'] === 'candidate') }
function displayed(h) { return liveImages(h).filter(n => n.props['data-live-image'] === 'front') }
async function decodeCandidates(h, ack, wrongDimensions = false) {
  const waiting = [...candidates(h)]; assert.equal(waiting.length, 2, 'Presentation and geometry verify their own bounded image buffers')
  for (const image of waiting) h.invoke(image.props.onLoad, { currentTarget: { naturalWidth: ack.result.image_width + (wrongDimensions ? 1 : 0), naturalHeight: ack.result.image_height } })
  await h.flush(); return waiting
}
function activeUrls(h) { return h.createdUrls.filter(url => !h.revokedUrls.includes(url)) }

test('live frame verification keeps Studio source-video and host stage identities while verified front swaps atomically across two updates', async (t) => {
  const h = mountPlayer({ liveEnabled: true }); t.after(h.unmount); await openLivePresentation(h)
  h.invoke(h.props.review.onDraftChange, { actor: 'Synthetic retained draft', reason: 'Not a human validation' }); await h.flush()
  const sourceNode = h.videoNodes.find(node => node.label === 'Persistent live browser source preview')
  const baseline = h.commits.at(-1), selectedSource = h.props.recording.sourceLabel, startCount = h.liveCalls.filter(c => c.kind === 'start').length
  assert.ok(baseline.root && baseline.main && baseline.video); assert.ok(baseline.stages.length >= 1, 'Footprint exists even before the first accepted JPEG')
  const mountCount = h.mounts.length, cleanupCount = h.cleanups.length, commitStart = h.commits.length
  h.presentSource(0); await h.flush(); h.holdImageHashes(); const first = h.acceptSource(); await h.flush()
  assert.equal(h.digestWaiters.length, 2); assert.equal(displayed(h).length, 0); assert.equal(h.geometryProps.locked, true)
  await h.releaseImageHashes(); assert.equal(candidates(h).length, 2)
  await decodeCandidates(h, first)
  assert.equal(displayed(h).length, 2); assert.equal(h.geometryProps.locked, false)
  const firstUrls = displayed(h).map(image => image.props.src)
  assert.match(h.content(), /Displayed verified frame 1 · sequence 1/)
  for (const time of [0.1, 0.2]) {
    const priorUrls = displayed(h).map(image => image.props.src), priorSequence = time === 0.1 ? 1 : 2
    h.presentSource(time); await h.flush()
    assert.doesNotMatch(h.content(), /Pending frame request|Reconcile exact live operation/)
    assert.deepEqual(displayed(h).map(image => image.props.src), priorUrls)
    h.holdImageHashes(); const ack = h.acceptSource(); await h.flush()
    assert.equal(h.digestWaiters.length, 2)
    assert.deepEqual(displayed(h).map(image => image.props.src), priorUrls)
    assert.equal(h.geometryProps.locked, false, 'A decoded front remains valid for unchanged source geometry while incoming bytes verify')
    assert.match(h.content(), new RegExp(`Displayed verified frame ${priorSequence} · sequence ${priorSequence}`), 'Caption belongs to displayed receipt, not incoming ACK')
    assert.ok(priorUrls.every(url => !h.revokedUrls.includes(url)))
    await h.releaseImageHashes()
    assert.deepEqual(displayed(h).map(image => image.props.src), priorUrls, 'Hash verification alone cannot replace visible pixels')
    assert.equal(candidates(h).length, 2); assert.equal(activeUrls(h).length, 4)
    assert.equal(h.geometryProps.locked, false)
    const retired = [...displayed(h)]
    await decodeCandidates(h, ack)
    assert.equal(displayed(h).length, 2); assert.equal(candidates(h).length, 0)
    assert.equal(activeUrls(h).length, 2); assert.ok(priorUrls.every(url => h.revokedUrls.includes(url)))
    assert.match(h.content(), new RegExp(`Displayed verified frame ${ack.result.frame_id} · sequence ${ack.result.sequence}`))
    for (const image of retired) image.props.onError?.()
    await h.flush(); assert.equal(h.geometryProps.locked, false, 'Retired-image errors cannot clear the new displayed proof')
  }
  for (const commit of h.commits.slice(commitStart)) {
    assert.equal(commit.root, baseline.root); assert.equal(commit.main, baseline.main); assert.equal(commit.video, baseline.video)
    assert.deepEqual(commit.stages, baseline.stages, 'A frame transaction cannot remove/recreate the reserved processing footprint')
    assert.equal(commit.activeView, 'recordings'); assert.equal(commit.source, selectedSource)
  }
  assert.equal(h.mounts.length, mountCount, 'Function identity must stay stable; component names alone are insufficient')
  assert.equal(h.cleanups.length, cleanupCount); assert.equal(h.videoNodes.find(node => node.label === sourceNode.label), sourceNode)
  assert.equal(h.liveCalls.filter(c => c.kind === 'permission').length, 1); assert.equal(h.liveCalls.filter(c => c.kind === 'start').length, startCount)
  assert.equal(h.acquired.stopCalls, 0); assert.equal(h.props.review.draft.actor, 'Synthetic retained draft')
  assert.ok(firstUrls.every(url => h.revokedUrls.includes(url)))
  h.click('Stop live analysis'); await h.flush()
  assert.equal(displayed(h).length, 0); assert.equal(candidates(h).length, 0); assert.equal(activeUrls(h).length, 0)
  assert.equal(h.geometryProps.locked, true); assert.equal(h.acquired.stopCalls, 1)
  assert.deepEqual(h.commits.at(-1).stages, baseline.stages); assert.deepEqual(h.violations, [])
})

test('live displayed proof clears on geometry or image-plane changes and corrupted or undecodable candidates without dropping its stage', async (t) => {
  for (const fault of ['geometry', 'encoded-plane', 'input-plane', 'source-plane', 'hash', 'decode']) {
    const h = mountPlayer({ liveEnabled: true }); t.after(h.unmount); await openLivePresentation(h)
    h.presentSource(0); await h.flush(); const first = h.acceptSource(); await h.flush(); await decodeCandidates(h, first)
    const stages = h.commits.at(-1).stages, urls = displayed(h).map(image => image.props.src)
    assert.equal(h.geometryProps.locked, false)
    if (fault === 'geometry') await h.changeLiveGeometryContext()
    else {
      h.presentSource(0.1); await h.flush()
      const ack = h.acceptSource(undefined, value => {
        if (fault === 'encoded-plane') {
          const bytes = grayJpeg(360, 640); value.result.image_width = 360; value.result.image_height = 640
          value.result.image_sha256 = createHash('sha256').update(bytes).digest('hex'); value.result.frame.image_jpeg_base64 = bytes.toString('base64')
        }
        // Deliberately corrupted transport metadata: actual Parent must fence it;
        // these two negatives do not claim admission by the separate real client.
        if (fault === 'input-plane') value.result.frame.width++
        if (fault === 'source-plane') value.request.source_width++
        if (fault === 'hash') value.result.image_sha256 = '0'.repeat(64)
      })
      await h.flush()
      if (fault === 'decode') await decodeCandidates(h, ack, true)
    }
    assert.equal(displayed(h).length, 0, `${fault} cannot leave trusted pixels visible`)
    assert.equal(h.geometryProps.locked, true)
    assert.ok(urls.every(url => h.revokedUrls.includes(url)))
    assert.deepEqual(h.commits.at(-1).stages, stages)
    const stop = h.elements(n => n.type === 'button' && text(n) === 'Stop live analysis')[0]
    if (stop && !stop.props.disabled) h.click('Stop live analysis')
    await h.flush()
    assert.equal(activeUrls(h).length, 0); assert.deepEqual(h.violations, [])
  }
})

test('unknown live frame outcome still exposes exact recovery while normal frame exchange keeps recovery controls absent', async (t) => {
  const h = mountPlayer({ liveEnabled: true }); t.after(h.unmount); await openLivePresentation(h)
  h.presentSource(0); await h.flush()
  assert.doesNotMatch(h.content(), /Pending frame request|Reconcile exact live operation/)
  h.rejectSource(); await h.flush()
  assert.match(h.content(), /Pending frame request/); assert.match(h.content(), /Reconcile exact live operation/)
  const stop = h.elements(n => n.type === 'button' && text(n) === 'Stop live analysis')[0]
  assert.ok(stop); assert.notEqual(stop.props.disabled, true)
  h.click('Stop live analysis'); await h.flush(); assert.equal(h.acquired.stopCalls, 1)
})
