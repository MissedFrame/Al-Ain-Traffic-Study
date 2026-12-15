// Full production parent and its private observer, with generic inert hook/API
// boundaries. No ReactDOM/browser, camera, native inference or JPEG decode proof.
import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { createHash } from 'node:crypto'
import vm from 'node:vm'
import { uiModules } from './uiModules.mjs'

const ts = createRequire(import.meta.url)('typescript')
const sourceUrl = new URL('../src/PrototypeApp.tsx', import.meta.url)
const compiled = ts.transpileModule(readFileSync(sourceUrl, 'utf8'), {
  fileName: 'PrototypeApp.tsx', reportDiagnostics: true,
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
})
assert.equal(compiled.diagnostics?.filter((d) => d.category === ts.DiagnosticCategory.Error).length, 0)
const RUN = '11111111-1111-4111-8111-111111111111'
const SESSION = '22222222-2222-4222-8222-222222222222'
const CAMERA = '33333333-3333-4333-8333-333333333333'
const NEXT_RUN = '55555555-5555-4555-8555-555555555555'
const NEXT_SESSION = '66666666-6666-4666-8666-666666666666'
const EPOCH = `${SESSION}:source`
// Complete baseline grayscale 1x1 JPEG: one DC-zero and AC-EOB code, padded
// entropy byte. Codec behavior is mocked here; Root's actual UI proves decoding.
const JPEG = Buffer.from([
  0xff, 0xd8, 0xff, 0xdb, 0, 0x43, 0, ...Array(64).fill(1),
  0xff, 0xc0, 0, 0x0b, 8, 0, 1, 0, 1, 1, 1, 0x11, 0,
  0xff, 0xc4, 0, 0x26, 0, 1, ...Array(15).fill(0), 0,
  0x10, 1, ...Array(15).fill(0), 0,
  0xff, 0xda, 0, 8, 1, 1, 0, 0, 0x3f, 0, 0x3f, 0xff, 0xd9,
])
const depsEqual = (a, b) => a !== undefined && b !== undefined && a.length === b.length && a.every((v, i) => Object.is(v, b[i]))
function deferred() {
  let resolve, reject
  const promise = new Promise((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}
function text(node) {
  if (node === null || node === undefined || typeof node === 'boolean') return ''
  if (Array.isArray(node)) return node.map(text).join('')
  return typeof node === 'object' ? text(node.props?.children) : String(node)
}
function elements(node, predicate, found = []) {
  if (Array.isArray(node)) { for (const child of node) elements(child, predicate, found); return found }
  if (!node || typeof node !== 'object') return found
  if (predicate(node)) found.push(node)
  elements(node.props?.children, predicate, found)
  return found
}
function run(state = 'running') {
  const done = state === 'completed'
  return { run_id: RUN, session_id: SESSION, camera_id: CAMERA, input_id: 'recorded-fixture',
    input_sha256: 'a'.repeat(64), model_id: CAMERA, model_sha256: 'b'.repeat(64),
    config_sha256: 'c'.repeat(64), run_manifest_sha256: 'd'.repeat(64), state,
    processed_frames: done ? 7 : 3, accepted_frames: done ? 7 : 3, rejected_frames: 0,
    journal_pending: done ? 0 : 2, drain_state: done ? 'drained' : 'pending',
    persisted_tracks: done ? 4 : 1, persisted_passages: done ? 2 : 0, persisted_turns: done ? 1 : 0,
    observed_start: '2026-11-10T04:00:00.000000Z', observed_end: done ? '2026-11-10T04:00:01.000000Z' : null,
    source_epoch: EPOCH, first_pts: 9009, time_base_num: 1, time_base_den: 24000,
    origin: '2026-11-10T04:00:00.000000Z', origin_kind: 'test', retention: null,
    error_code: null, test_only: true, field_accepted: false }
}
function snapshot(frameId, state = 'running') {
  const r = run(state)
  return { schema_version: 1, run_id: RUN, session_id: SESSION, state, drain_state: r.drain_state,
    accepted_status: { processed_frames: r.processed_frames, accepted_frames: r.accepted_frames,
      rejected_frames: 0, journal_pending: r.journal_pending },
    durable: { persisted_tracks: r.persisted_tracks, persisted_passages: r.persisted_passages,
      persisted_turns: r.persisted_turns, last_frame_id: state === 'completed' ? 49 : 40,
      session_closed: state === 'completed' },
    frame: { frame_id: frameId, timestamp: '2026-11-10T04:00:00.375375Z', camera_id: CAMERA,
      session_id: SESSION, utc_basis: 'declared_file_origin', origin_kind: 'test', test_only: true,
      field_accepted: false, source_time: { epoch: EPOCH, pts: 9009, time_base_num: 1, time_base_den: 24000 },
      source_frame_width: 640, source_frame_height: 360, image_width: 1, image_height: 1,
      image_sha256: createHash('sha256').update(JPEG).digest('hex'), image_bytes: JPEG.length,
      image_jpeg_base64: JPEG.toString('base64') },
    frame_unavailable_reason: null }
}

function mountParent({ autoDecode = true } = {}) {
  const instances = new Map(), timers = new Map(), processing = [], runRequests = [], stopRequests = [], decodes = []
  const created = [], revoked = [], liveUrls = new Set(), violations = []
  let owner = null, dirty = true, tree = null, mounted = true, now = 0, nextTimer = 1, nextUrl = 1
  let studioProps = null, selectedRecordings = false
  let updatesAfterUnmount = 0, maximumInFlight = 0, inFlight = 0
  const forbidden = (name) => () => { violations.push(name); throw new Error(`Forbidden boundary: ${name}`) }
  const api = new Proxy({
    catalog: async () => ({ schema_version: 1, config_sha256: 'c'.repeat(64), timezone: 'UTC', inputs: [] }),
    runs: async () => ({items:[run()],next_cursor:null}), studies: async () => [],
    cohort(selected) { return Promise.resolve({ run_id: selected.run_id, session_id: selected.session_id, items: [], next_cursor: null }) },
    run(id, signal) {
      assert.ok(id === RUN || id === NEXT_RUN)
      if (!runRequests.length) { runRequests.push({ signal, initial: true }); return Promise.resolve(run()) }
      const request = { id, signal, ...deferred() }; runRequests.push(request); return request.promise
    },
    stop(id, signal) {
      assert.equal(id, RUN)
      const request = { id, signal, ...deferred() }; stopRequests.push(request); return request.promise
    },
    processingFrame(id, signal) {
      assert.ok(id === RUN || id === NEXT_RUN); assert.equal(signal.aborted, false)
      const request = { id, signal, at: now, ...deferred() }
      processing.push(request); inFlight++; maximumInFlight = Math.max(maximumInFlight, inFlight)
      // Deliberately ignore abort until explicitly settled: production fencing
      // must reject obsolete results independently of cooperative transport.
      return request.promise.finally(() => { inFlight-- })
    },
  }, { get(target, key) { return key in target ? target[key] : forbidden(`api.${String(key)}`) } })
  const hooks = {
    useRef(initial) { const i = owner.cursor++; owner.hooks[i] ??= { kind: 'ref', current: initial }; return owner.hooks[i] },
    useState(initial) {
      const instance = owner, i = instance.cursor++
      instance.hooks[i] ??= { kind: 'state', value: typeof initial === 'function' ? initial() : initial }
      return [instance.hooks[i].value, (value) => {
        if (!mounted || !instance.alive) { updatesAfterUnmount++; return }
        const next = typeof value === 'function' ? value(instance.hooks[i].value) : value
        if (!Object.is(next, instance.hooks[i].value)) { instance.hooks[i].value = next; dirty = true }
      }]
    },
    useEffect(effect, dependencies) {
      const instance = owner, i = instance.cursor++
      instance.hooks[i] ??= { kind: 'effect', deps: undefined, cleanup: null }
      if (!depsEqual(instance.hooks[i].deps, dependencies)) instance.pending.push({ i, effect, dependencies })
    },
    useMemo(factory, dependencies) {
      const i = owner.cursor++
      if (!owner.hooks[i] || !depsEqual(owner.hooks[i].deps, dependencies)) owner.hooks[i] = { kind: 'memo', deps: dependencies, value: factory() }
      return owner.hooks[i].value
    },
  }
  const Fragment = Symbol('Fragment'), jsx = (type, props, key) => ({ type, props: props ?? {}, key })
  const ui = uiModules({ jsx, jsxs: jsx, Fragment })
  const window = {
    setTimeout(fn, delay) { const id = nextTimer++; timers.set(id, { fn, at: now + delay }); return id },
    clearTimeout(id) { timers.delete(id) },
  }
  class FakeImage {
    naturalWidth = 1; naturalHeight = 1; onload = null; onerror = null
    set src(value) {
      this.value = value
      if (value) { decodes.push(this); if (autoDecode) Promise.resolve().then(() => this.onload?.()) }
    }
    get src() { return this.value }
  }
  const module = { exports: {} }
  const storage = new Map([['prototype.run', JSON.stringify(RUN)]])
  class StubApiError extends Error {}
  const context = vm.createContext({
    module, exports: module.exports, console, Promise, Error, DOMException, AbortController,
    Uint8Array, Blob, atob, Image: FakeImage, performance: { now: () => now }, window,
    crypto: { randomUUID: () => '44444444-4444-4444-8444-444444444444' },
    localStorage: { getItem: (key) => storage.get(key) ?? null,
      setItem(key, value) { assert.ok(['prototype.run', 'prototype.sourceKind'].includes(key)); storage.set(key, value) },
      removeItem: forbidden('storage.remove') },
    fetch: forbidden('fetch'), navigator: { mediaDevices: { getUserMedia: forbidden('camera') } },
    URL: {
      createObjectURL(blob) { assert.equal(blob.type, 'image/jpeg'); const url = `blob:inert-${nextUrl++}`; created.push(url); liveUrls.add(url); return url },
      revokeObjectURL(url) { revoked.push(url); liveUrls.delete(url) },
    },
    require(name) {
      if (name === 'react') return hooks
      if (name === 'react/jsx-runtime') return { jsx, jsxs: jsx, Fragment }
      if (name === './prototypeApi') return { api, isObject: (x) => x !== null && typeof x === 'object',
        isImportedRecording: () => false,
        isUuid: (x) => typeof x === 'string' && /^[0-9a-f-]{36}$/.test(x), PrototypeApiError: StubApiError,
        PROTOTYPE_CLASSES: ['LV', 'MV', 'HV', 'MC'], AUTOMATED_PROTOTYPE_ACTOR: 'Automated prototype walkthrough' }
      if (name === './studyApi') return { newStudy: forbidden('newStudy') }
      if (name === './ReviewStudio') return { ReviewStudio: (props) => {
        studioProps = props
        return jsx('div', { children: [props.status,
          props.activeView === 'review' ? [props.media, props.reviewDetails] : props.views[props.activeView]] })
      } }
      if (name === './reviewStudioApi') return {
        recordingUrl: (selected) => `/api/prototype/runs/${selected.run_id}/recording`,
        reviewSummary: async (id) => ({ schema_version: 1, run_id: id, session_id: id === NEXT_RUN ? NEXT_SESSION : SESSION,
          run_manifest_sha256: 'd'.repeat(64), review_basis: 'current_operator_heads', total_tracks: 0, reviewed_tracks: 0, unreviewed_tracks: 0,
          crossings: 0, turns: 0, left: 0, through: 0, right: 0, crossing_classes: { LV: 0, MV: 0, HV: 0, MC: 0, UNKNOWN: 0 } }),
        saveReview: forbidden('studio.saveReview'), reconcileReviewHead: forbidden('studio.reconcileReviewHead'),
      }
      if (name === './BrowserCameraPreview') return { BrowserCameraPreview: () => null }
      if (name === './liveAnalysisApi') return new Proxy({ listClosedSegments: async () => ({ schema_version: 1, items: [], next_cursor: null }) },
        { get(value, key) { return key in value ? value[key] : forbidden(`liveApi.${String(key)}`) } })
      if (name === './liveCaptureOwner') return { createLiveCaptureOwner: () => ({
        getSnapshot: () => Object.freeze({ phase: 'stopped', run: null, result: null, pending: null, skippedSamples: 0, error: null }),
        dispose() {}, stop: async () => {}, start: forbidden('live.start'),
        saveGeometry: forbidden('live.geometry'), reconcilePending: forbidden('live.reconcile'),
      }) }
      if (name === './LiveGeometryEditor') return { LiveGeometryEditor: () => null,
        emptyLiveGeometry: () => ({ counting_config: {}, turning_config: {} }) }
      if (name === './RecordingReportPanel') return { RecordingReportPanel: () => null }
      if (name === './RecordingTrajectoryPlayer') return { RecordingTrajectoryPlayer: () => null, SavedRecordingMeasurements: () => null }
      if (Object.hasOwn(ui, name)) return ui[name]
      throw new Error(`Unexpected production import: ${name}`)
    },
  })
  vm.runInContext(compiled.outputText, context, { filename: sourceUrl.pathname })
  const Parent = module.exports.default
  assert.equal(typeof Parent, 'function')
  function resolve(node, path, seen) {
    if (Array.isArray(node)) return node.map((child, i) => resolve(child, `${path}/${i}`, seen))
    if (!node || typeof node !== 'object') return node
    if (typeof node.type === 'function') {
      const key = `${path}:${node.type.name}:${node.key ?? ''}`
      let instance = instances.get(key)
      if (!instance) { instance = { hooks: [], pending: [], cursor: 0, alive: true }; instances.set(key, instance) }
      seen.add(key); instance.cursor = 0
      const previous = owner; owner = instance
      let result
      try { result = node.type(node.props) } finally { owner = previous }
      return resolve(result, `${key}/render`, seen)
    }
    return { ...node, props: { ...node.props, children: resolve(node.props.children, `${path}/children`, seen) } }
  }
  function render() {
    let rounds = 0
    while (dirty && mounted) {
      assert.ok(++rounds < 30, 'Generic hook renderer failed to settle')
      dirty = false
      const seen = new Set()
      tree = resolve(jsx(Parent, {}), 'root', seen)
      for (const [key, instance] of instances) if (!seen.has(key)) {
        instance.alive = false
        for (const slot of instance.hooks) if (slot.kind === 'effect') slot.cleanup?.()
        instances.delete(key)
      }
      for (const instance of instances.values()) for (const { i, effect, dependencies } of instance.pending.splice(0)) {
        const slot = instance.hooks[i]; slot.cleanup?.(); slot.deps = dependencies; slot.cleanup = effect()
      }
    }
  }
  async function flush() {
    for (let i = 0; i < 40; i++) { await Promise.resolve(); render() }
    if (mounted && !selectedRecordings) {
      assert.ok(studioProps, 'Production parent must expose the actual four-view seam')
      studioProps.onNavigate('recordings'); render()
      assert.equal(studioProps.activeView, 'recordings', 'Observer tests must actually select Recordings')
      selectedRecordings = true
      for (let i = 0; i < 40; i++) { await Promise.resolve(); render() }
    }
  }
  async function advance(ms) {
    const target = now + ms
    for (let turns = 0; ; turns++) {
      assert.ok(turns < 100, 'Unexpected timer loop')
      const due = [...timers].filter(([, value]) => value.at <= target).sort((a, b) => a[1].at - b[1].at)[0]
      if (!due) break
      now = due[1].at; timers.delete(due[0]); due[1].fn(); await flush()
    }
    now = target; await flush()
  }
  function observer() {
    const section = elements(tree, (n) => n.type === 'section' && n.props['aria-labelledby'] === 'recorded-processing-title')
    assert.equal(section.length, 1, 'Actual parent must render its private processing observer')
    return section[0]
  }
  function unmount() {
    mounted = false
    for (const instance of instances.values()) { instance.alive = false; for (const slot of instance.hooks) if (slot.kind === 'effect') slot.cleanup?.() }
    tree = null
  }
  function click(label) {
    const buttons = elements(tree, (node) => node.type === 'button' && text(node) === label)
    assert.equal(buttons.length, 1); assert.equal(buttons[0].props.disabled, false)
    buttons[0].props.onClick(); render()
  }
  function selectSavedRun(id) {
    const labels = elements(tree, (node) => node.type === 'label' && text(node).startsWith('Saved file run'))
    assert.equal(labels.length, 1)
    const selects = elements(labels[0], (node) => node.type === 'select')
    assert.equal(selects.length, 1); assert.equal(selects[0].props.disabled, false)
    selects[0].props.onChange({ target: { value: id } }); render()
  }
  render()
  return { processing, runRequests, stopRequests, decodes, created, revoked, liveUrls, violations, flush, advance, click, selectSavedRun,
    navigate(view) { studioProps.onNavigate(view); render(); assert.equal(studioProps.activeView, view) },
    controls(label) { return elements(tree, (node) => node.type === 'button' && text(node) === label) },
    content: () => text(observer()), images: () => elements(observer(), (n) => n.type === 'img'),
    get maximumInFlight() { return maximumInFlight }, get updatesAfterUnmount() { return updatesAfterUnmount },
    get timers() { return timers }, unmount }
}

test('parent terminal transition during an active response requires one final refresh and image URL cleanup', async (t) => {
  const h = mountParent(); t.after(h.unmount)
  await h.flush()
  assert.equal(h.processing.length, 1)
  h.processing[0].resolve(snapshot(41)); await h.flush()
  assert.match(h.content(), /Accepted processing progress: processed 3 · accepted 3/)
  assert.match(h.content(), /Independently read durable totals: tracks 1 · passages 0/)
  assert.match(h.content(), /frame 41/)
  assert.equal(h.images().length, 1)
  const firstUrl = h.images()[0].props.src
  assert.ok(h.liveUrls.has(firstUrl), 'Positive image control must precede race')

  await h.advance(1000)
  assert.equal(h.processing.length, 2, 'Second active request must remain pending')
  await h.advance(500)
  assert.equal(h.runRequests.length, 2)
  h.runRequests[1].resolve(run('completed')); await h.flush()
  h.processing[1].resolve(snapshot(42)); await h.flush()
  await h.advance(2000)
  assert.equal(h.processing.length, 3,
    'Parent terminal transition must request one final observer snapshot after the pending active response')
  assert.equal(h.maximumInFlight, 1)
  h.processing[2].resolve(snapshot(49, 'completed')); await h.flush()
  assert.match(h.content(), /Last accepted frame \(processing terminal\) · frame 49/)
  assert.match(h.content(), /Accepted processing progress: processed 7 · accepted 7/)
  assert.match(h.content(), /tracks 4 · passages 2 · turning occurrences 1 · last persisted frame 49 · session closed · delivery drained/)
  assert.equal(h.images().length, 1)
  assert.ok(h.revoked.includes(firstUrl), 'Previous image URL must be revoked')
  const finalUrl = h.images()[0].props.src
  assert.ok(h.liveUrls.has(finalUrl))
  await h.advance(5000)
  assert.equal(h.processing.length, 3, 'Terminal refresh must not become continued polling')
  h.unmount(); await h.flush()
  assert.ok(h.revoked.includes(finalUrl)); assert.equal(h.liveUrls.size, 0)
  assert.equal(h.timers.size, 0); assert.equal(h.updatesAfterUnmount, 0)
  assert.deepEqual(h.violations, [])
})

test('slow observation remains single flight and subsequent requests are at most one per second', async (t) => {
  const h = mountParent(); t.after(h.unmount)
  await h.flush(); assert.equal(h.processing.length, 1)
  await h.advance(4000)
  assert.equal(h.processing.length, 1, 'Slow response must not accumulate polls')
  assert.match(h.content(), /Waiting for a confirmed processing observation/)
  h.processing[0].resolve(snapshot(41)); await h.flush()
  assert.match(h.content(), /frame 41/)
  await h.advance(999); assert.equal(h.processing.length, 1)
  await h.advance(1); assert.equal(h.processing.length, 2)
  h.processing[1].resolve(snapshot(42)); await h.flush()
  await h.advance(1000); assert.equal(h.processing.length, 3)
  assert.equal(h.maximumInFlight, 1)
  for (let i = 1; i < h.processing.length; i++) assert.ok(h.processing[i].at - h.processing[i - 1].at >= 1000)
  h.unmount(); h.processing[2].resolve(snapshot(43)); await h.flush()
  assert.equal(h.liveUrls.size, 0); assert.equal(h.timers.size, 0)
  assert.equal(h.updatesAfterUnmount, 0); assert.deepEqual(h.violations, [])
})

test('actual saved-run selection fences old pending responses and only displays the new run image', async (t) => {
  const h = mountParent(); t.after(h.unmount)
  await h.flush(); h.processing[0].resolve(snapshot(41)); await h.flush()
  const oldUrl = h.images()[0].props.src
  await h.advance(1000); assert.equal(h.processing.length, 2)
  h.selectSavedRun(NEXT_RUN); await h.flush()
  assert.equal(h.processing[1].signal.aborted, true)
  assert.ok(h.revoked.includes(oldUrl)); assert.equal(h.liveUrls.size, 0)
  const nextRequest = h.runRequests.find((request) => request.id === NEXT_RUN)
  assert.ok(nextRequest, 'Selection must call actual parent run loader')
  const nextRun = { ...run(), run_id: NEXT_RUN, session_id: NEXT_SESSION, source_epoch: `${NEXT_SESSION}:source` }
  nextRequest.resolve(nextRun); await h.flush()
  assert.equal(h.processing.at(-1).id, NEXT_RUN)
  const nextSnapshot = snapshot(99)
  nextSnapshot.run_id = NEXT_RUN; nextSnapshot.session_id = NEXT_SESSION
  nextSnapshot.frame.session_id = NEXT_SESSION; nextSnapshot.frame.source_time.epoch = `${NEXT_SESSION}:source`
  h.processing.at(-1).resolve(nextSnapshot); await h.flush()
  const nextUrl = h.images()[0].props.src
  assert.match(h.content(), new RegExp(`Run ${NEXT_RUN} · session ${NEXT_SESSION}`))
  h.processing[1].resolve(snapshot(42)); await h.flush()
  assert.equal(h.images()[0].props.src, nextUrl)
  assert.doesNotMatch(h.content(), /frame 42/)
  assert.match(h.content(), /frame 99/)
  h.unmount(); await h.flush()
  assert.equal(h.liveUrls.size, 0); assert.equal(h.updatesAfterUnmount, 0)
  assert.deepEqual(h.violations, [])
})

test('actual parent Stop pauses observation and a late active response cannot overwrite the final stopped snapshot', async (t) => {
  const h = mountParent(); t.after(h.unmount)
  await h.flush(); h.processing[0].resolve(snapshot(41)); await h.flush()
  const oldUrl = h.images()[0].props.src
  await h.advance(1000); assert.equal(h.processing.length, 2)
  h.click('Stop selected run'); await h.flush()
  assert.equal(h.stopRequests.length, 1)
  assert.equal(h.processing[1].signal.aborted, true)
  assert.equal(h.images().length, 0); assert.ok(h.revoked.includes(oldUrl))
  assert.match(h.content(), /observation paused/)
  h.stopRequests[0].resolve({ ...run('completed'), state: 'stopped' }); await h.flush()
  h.processing[1].resolve(snapshot(42)); await h.flush()
  await h.advance(1000)
  assert.equal(h.processing.length, 3); assert.equal(h.maximumInFlight, 1)
  const stopped = snapshot(49, 'completed'); stopped.state = 'stopped'
  h.processing[2].resolve(stopped); await h.flush()
  assert.match(h.content(), /Last accepted frame \(processing terminal\) · frame 49/)
  assert.match(h.content(), /session closed · delivery drained/)
  assert.doesNotMatch(h.content(), /frame 42/)
  await h.advance(5000); assert.equal(h.processing.length, 3)
  h.unmount(); assert.equal(h.liveUrls.size, 0); assert.equal(h.timers.size, 0)
  assert.deepEqual(h.violations, [])
})

test('unmount during pending image decode revokes the pending URL and ignores late decode and API callbacks', async (t) => {
  const h = mountParent({ autoDecode: false }); t.after(h.unmount)
  await h.flush(); h.processing[0].resolve(snapshot(41)); await h.flush()
  assert.equal(h.decodes.length, 1); assert.equal(h.images().length, 0)
  const lateLoad = h.decodes[0].onload, pendingUrl = h.decodes[0].src
  assert.ok(h.liveUrls.has(pendingUrl))
  await h.advance(1200); assert.equal(h.processing.length, 1, 'Decode is part of the single observation flight')
  h.unmount(); lateLoad(); await h.flush()
  assert.equal(h.processing[0].signal.aborted, true)
  assert.ok(h.revoked.includes(pendingUrl)); assert.equal(h.liveUrls.size, 0)
  assert.equal(h.decodes[0].onload, null); assert.equal(h.decodes[0].onerror, null)
  assert.equal(h.timers.size, 0); assert.equal(h.updatesAfterUnmount, 0)
  assert.deepEqual(h.violations, [])
})

test('unavailable and failed observations remove prior pixels and never substitute invented zero counts', async (t) => {
  const h = mountParent(); t.after(h.unmount)
  await h.flush(); h.processing[0].resolve(snapshot(41)); await h.flush()
  const first = h.images()[0].props.src
  await h.advance(1000)
  const absent = snapshot(42); absent.frame = null; absent.frame_unavailable_reason = 'not_retained'
  h.processing[1].resolve(absent); await h.flush()
  assert.equal(h.images().length, 0); assert.ok(h.revoked.includes(first))
  assert.match(h.content(), /Accepted image unavailable: not_retained/)
  assert.match(h.content(), /tracks 1 · passages 0/)
  await h.advance(1000)
  h.processing[2].reject(new Error('inert storage unavailable')); await h.flush()
  assert.equal(h.images().length, 0)
  assert.match(h.content(), /Processing observation unavailable: inert storage unavailable/)
  assert.match(h.content(), /No previous image or zero counts are substituted/)
  assert.doesNotMatch(h.content(), /Accepted processing progress:|Independently read durable totals:/)
  assert.equal(h.liveUrls.size, 0); assert.deepEqual(h.violations, [])
})

test('mismatched frame identity or decoded dimensions fail closed after a valid image control', async (t) => {
  for (const fault of ['session', 'dimensions']) {
    const h = mountParent(); t.after(h.unmount)
    await h.flush(); h.processing[0].resolve(snapshot(41)); await h.flush()
    assert.equal(h.images().length, 1)
    const prior = h.images()[0].props.src
    await h.advance(1000)
    const invalid = snapshot(42)
    if (fault === 'session') invalid.frame.session_id = NEXT_SESSION
    else invalid.frame.image_width = 2
    h.processing[1].resolve(invalid); await h.flush()
    assert.equal(h.images().length, 0); assert.ok(h.revoked.includes(prior))
    assert.equal(h.liveUrls.size, 0)
    assert.match(h.content(), fault === 'session' ? /does not match the selected run/ : /dimensions do not match/)
    assert.doesNotMatch(h.content(), /Accepted processing progress:/)
    h.unmount(); assert.equal(h.timers.size, 0); assert.deepEqual(h.violations, [])
  }
})

test('leaving actual Recordings unmounts its only observer and return reads a fresh image', async (t) => {
  const h = mountParent(); t.after(h.unmount)
  await h.flush(); h.processing[0].resolve(snapshot(41)); await h.flush()
  const oldUrl = h.images()[0].props.src
  await h.advance(1000); assert.equal(h.processing.length, 2)
  h.navigate('review'); await h.flush()
  assert.equal(h.controls('Stop selected run').length, 1, 'Owned Stop remains globally discoverable outside Recordings')
  assert.equal(h.controls('Stop selected run')[0].props.disabled, false)
  assert.equal(h.processing[1].signal.aborted, true)
  assert.ok(h.revoked.includes(oldUrl)); assert.equal(h.liveUrls.size, 0)
  const beforeLate = h.created.length
  h.processing[1].resolve(snapshot(42)); await h.flush()
  assert.equal(h.created.length, beforeLate, 'Inactive view must not attach a late observer image')
  h.navigate('recordings'); await h.flush()
  assert.equal(h.processing.length, 3, 'Returning mounts a fresh observer read')
  h.processing[2].resolve(snapshot(49)); await h.flush()
  assert.match(h.content(), /frame 49/); assert.doesNotMatch(h.content(), /frame 42/)
  assert.notEqual(h.images()[0].props.src, oldUrl)
  assert.equal(h.maximumInFlight, 1)
  h.unmount(); assert.equal(h.liveUrls.size, 0); assert.deepEqual(h.violations, [])
})
