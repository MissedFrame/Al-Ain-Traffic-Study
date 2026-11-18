// Production default parent and private children; generic fake hooks and explicit
// API/media boundaries. No ReactDOM/browser, SQL, camera or playback proof.
import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { webcrypto, createHash } from 'node:crypto'
import vm from 'node:vm'

const ts = createRequire(import.meta.url)('typescript')
const RUN = '11111111-1111-4111-8111-111111111111'
const SESSION = '22222222-2222-4222-8222-222222222222'
const CAMERA = '33333333-3333-4333-8333-333333333333'
const TRACK1 = '44444444-4444-4444-8444-444444444444'
const TRACK2 = '55555555-5555-4555-8555-555555555555'
const TRACK3 = '66666666-6666-4666-8666-666666666666'
const STUDY = '99999999-9999-4999-8999-999999999999'
const HASH = 'a'.repeat(64)
const ORIGIN = '2026-11-10T04:00:00.000000Z'
const JPEG = Buffer.from([0xff, 0xd8, 0xff, 0xdb, 0, 0x43, 0, ...Array(64).fill(1),
  0xff, 0xc0, 0, 0x0b, 8, 0, 1, 0, 1, 1, 1, 0x11, 0,
  0xff, 0xc4, 0, 0x26, 0, 1, ...Array(15).fill(0), 0, 0x10, 1, ...Array(15).fill(0), 0,
  0xff, 0xda, 0, 8, 1, 1, 0, 0, 0x3f, 0, 0x3f, 0xff, 0xd9])
function syntheticGrayJpeg(width, height) {
  // Baseline grayscale: each 8x8 block uses DC-zero/AC-EOB, two zero bits.
  // These synthetic pixels are not Root's retained image or decoder evidence.
  const bits = Math.ceil(width / 8) * Math.ceil(height / 8) * 2
  const entropy = Buffer.alloc(Math.ceil(bits / 8))
  if (bits % 8) entropy[entropy.length - 1] = (1 << (8 - bits % 8)) - 1
  return Buffer.concat([Buffer.from([0xff, 0xd8, 0xff, 0xdb, 0, 0x43, 0, ...Array(64).fill(1),
    0xff, 0xc0, 0, 0x0b, 8, height >> 8, height & 255, width >> 8, width & 255, 1, 1, 0x11, 0,
    0xff, 0xc4, 0, 0x26, 0, 1, ...Array(15).fill(0), 0, 0x10, 1, ...Array(15).fill(0), 0,
    0xff, 0xda, 0, 8, 1, 1, 0, 0, 0x3f, 0]), entropy, Buffer.from([0xff, 0xd9])])
}
const copy = (value) => JSON.parse(JSON.stringify(value))
function deferred() { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b }); return { promise, resolve, reject } }
function target(id) {
  return { track_id: id, camera_id: CAMERA, session_id: SESSION, source_track_id: id === TRACK1 ? 2 : id === TRACK2 ? 6 : 8,
    detector_model_id: CAMERA, target_identity_sha256: id === TRACK1 ? 'b'.repeat(64) : id === TRACK2 ? 'c'.repeat(64) : 'd'.repeat(64),
    observed_label: 'car', evidence: null, evidence_unavailable_reason: 'not_retained' }
}
function head(id, current_review = null) {
  return { target: target(id), current_review, head_revision: current_review?.review_revision ?? 0,
    items: current_review ? [current_review] : [], next_before_revision: null }
}
function queueItem(id, review = null) {
  return { target: target(id), current_review: review, head_revision: review?.review_revision ?? 0,
    persisted_passages: id === TRACK1 ? 2 : 0, persisted_turns: id === TRACK1 ? 1 : 0 }
}
function savedReview(id, request, revision = request.expected_revision + 1) {
  return { schema_version: 1, operation_id: request.operation_id, track_id: id,
    review_revision: revision, canonical_request_sha256: HASH,
    target_identity: { track_id: id, camera_id: CAMERA, session_id: SESSION,
      source_track_id: target(id).source_track_id, detector_model_id: CAMERA },
    target_identity_sha256: target(id).target_identity_sha256, study_class: request.study_class,
    status: request.study_class === null ? 'unresolved' : 'assigned', actor: request.actor.trim(),
    entry_origin: request.entry_origin, reason: request.reason.trim(), recorded_at: ORIGIN,
    observed_label: 'car', test_only: true, field_accepted: false }
}
function recordedRun() {
  return { run_id: RUN, session_id: SESSION, camera_id: CAMERA, input_id: 'recorded-test', input_sha256: HASH,
    model_id: CAMERA, model_sha256: HASH, config_sha256: HASH, run_manifest_sha256: HASH,
    state: 'completed', processed_frames: 285, accepted_frames: 285, rejected_frames: 0,
    journal_pending: 0, drain_state: 'drained', persisted_tracks: 3, persisted_passages: 2, persisted_turns: 1,
    observed_start: ORIGIN, observed_end: '2026-11-10T04:00:11.000000Z', source_epoch: `${SESSION}:source`,
    first_pts: 9009, time_base_num: 1, time_base_den: 24000, origin: ORIGIN, origin_kind: 'test',
    retention: null, error_code: null, test_only: true, field_accepted: false }
}
function summary(reviewed = 0, total = 3) {
  return { schema_version: 1, run_id: RUN, session_id: SESSION, run_manifest_sha256: HASH,
    review_basis: 'current_operator_heads', total_tracks: total, reviewed_tracks: reviewed, unreviewed_tracks: total - reviewed,
    crossings: 2, turns: 1, left: 1, through: 0, right: 0, crossing_classes: { LV: 0, MV: 0, HV: 0, MC: 0, UNKNOWN: 2 } }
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
const depsEqual = (a, b) => a !== undefined && b !== undefined && a.length === b.length && a.every((value, i) => Object.is(value, b[i]))

function mountParent({ pages = [[TRACK1, TRACK2], [TRACK3]], withEvidence = false,
  evidenceSize = null, evidenceBox = [0.1, 0.2, 0.3, 0.4] } = {}) {
  const instances = new Map(), timers = new Map(), storage = new Map([['prototype.run', JSON.stringify(RUN)]])
  const assignments = [], reviews = [], cohorts = [], media = [], violations = [], created = [], revoked = [], studyWrites = [], studyReads = [], evaluations = []
  const saved = new Map(), deferredHeads = []
  let owner = null, dirty = true, mounted = true, tree = null, studioProps = null, uuid = 0, now = 0, nextTimer = 1
  const population = pages.flat().length
  const evidenceJpeg = evidenceSize ? syntheticGrayJpeg(...evidenceSize) : JPEG
  let updatesAfterUnmount = 0, headMode = 'automatic', summaryValue = summary(0, population), studyFixture = null, cameraMounts = 0
  const forbidden = (name) => () => { violations.push(name); throw new Error(`Forbidden boundary: ${name}`) }
  const api = new Proxy({
    catalog: async () => ({ schema_version: 1, config_sha256: HASH, timezone: 'UTC', inputs: [] }),
    runs: async () => [recordedRun()], studies: async () => [copy(studyFixture)], run: async () => recordedRun(),
    cohort(run, cursor, signal) {
      assert.equal(run.run_id, RUN)
      const index = cursor === null ? 0 : Number(cursor)
      assert.ok(Number.isInteger(index) && index >= 0 && index < pages.length)
      cohorts.push({ cursor, signal })
      return Promise.resolve({ run_id: RUN, session_id: SESSION, next_cursor: index + 1 < pages.length ? String(index + 1) : null,
        items: pages[index].map((id) => {
          const item = queueItem(id, saved.get(id) ?? null)
          if (withEvidence) {
            const evidenceId = createHash('sha256').update(`retained-evidence-${id}`).digest('hex')
            item.target.evidence = { version: 1, evidence_id: evidenceId, run_id: RUN, camera_id: CAMERA, session_id: SESSION,
              source_track_id: item.target.source_track_id, frame_id: 41, frame_timestamp_utc: ORIGIN,
              utc_basis: 'declared_file_origin', origin_kind: 'test', source_time: { epoch: `${SESSION}:source`, pts: 9009, time_base_num: 1, time_base_den: 24000 },
              bbox_normalized: [...evidenceBox], source_frame_width: evidenceSize?.[0] ?? 640, source_frame_height: evidenceSize?.[1] ?? 360,
              image_sha256: createHash('sha256').update(evidenceJpeg).digest('hex'), image_bytes: evidenceJpeg.length,
              image_width: evidenceSize?.[0] ?? 1, image_height: evidenceSize?.[1] ?? 1,
              image_url: `/api/prototype/runs/${RUN}/tracks/${id}/evidence/${evidenceId}.jpg`, test_only: true, field_accepted: false }
            item.target.evidence_unavailable_reason = null
          }
          return item
        }) })
    },
    review(runId, trackId, signal) {
      assert.equal(runId, RUN)
      const request = { runId, trackId, signal, ...deferred() }; reviews.push(request)
      if (headMode === 'automatic') request.resolve(head(trackId, saved.get(trackId) ?? null))
      else deferredHeads.push(request)
      return request.promise
    },
    assign(runId, trackId, request, signal) {
      const call = { runId, trackId, request: copy(request), signal, ...deferred() }; assignments.push(call)
      return call.promise
    },
    create(document, signal) { const call = { kind: 'create', document: copy(document), signal, ...deferred() }; studyWrites.push(call); return call.promise },
    save(document, signal) { const call = { kind: 'save', document: copy(document), signal, ...deferred() }; studyWrites.push(call); return call.promise },
    study(id, signal) { assert.equal(id, STUDY); studyReads.push({ id, signal }); return Promise.resolve(copy(studyFixture)) },
    evaluate(document, signal) {
      evaluations.push({ document: copy(document), signal })
      return Promise.resolve({ schema_version: 1, report_type: 'prototype_evaluation', study_id: document.study_id,
        revision: document.revision, input_sha256: HASH, state: 'prototype_draft', field_acceptance: false,
        snapshot: {}, review_selection_sha256: 'e'.repeat(64), narrative_sha256: 'f'.repeat(64), profile: document.prototype_profile,
        run: recordedRun(), summary: { passages: 2, turning_occurrences: 1, class_counts: { LV: 0, MV: 0, HV: 0, MC: 0, UNKNOWN: 2 } },
        tables: [], turning_diagram_svg: '', limitations: ['Synthetic unit fixture'], blockers: [] })
    },
    processingFrame: async () => ({ schema_version: 1, run_id: RUN, session_id: SESSION, state: 'completed', drain_state: 'drained',
      accepted_status: { processed_frames: 285, accepted_frames: 285, rejected_frames: 0, journal_pending: 0 },
      durable: { persisted_tracks: 3, persisted_passages: 2, persisted_turns: 1, last_frame_id: 284, session_closed: true },
      frame: null, frame_unavailable_reason: 'not_retained' }),
  }, { get(object, key) { return key in object ? object[key] : forbidden(`api.${String(key)}`) } })
  const hooks = {
    useId() { const i = owner.cursor++; owner.hooks[i] ??= { kind: 'id', value: `inert-studio-${++uuid}` }; return owner.hooks[i].value },
    useRef(value) { const i = owner.cursor++; owner.hooks[i] ??= { kind: 'ref', current: value }; return owner.hooks[i] },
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
  hooks.useCallback = (fn, dependencies) => hooks.useMemo(() => fn, dependencies)
  const Fragment = Symbol('Fragment'), jsx = (type, props, key) => ({ type, props: props ?? {}, key })
  class InertURL extends URL {
    static createObjectURL(blob) { assert.equal(blob.type, 'image/jpeg'); const url = `blob:inert-review-${created.length + 1}`; created.push(url); return url }
    static revokeObjectURL(url) { revoked.push(url) }
  }
  const window = { location: { origin: 'http://127.0.0.1:18086' }, confirm: () => false,
    setTimeout(fn, delay) { const id = nextTimer++; timers.set(id, { fn, at: now + delay }); return id },
    clearTimeout(id) { timers.delete(id) } }
  const context = vm.createContext({ console, Promise, Error, DOMException, AbortController, Uint8Array, Blob, atob, btoa,
    TextEncoder, TextDecoder, URL: InertURL, window, performance: { now: () => now },
    crypto: { subtle: webcrypto.subtle, randomUUID: () => `77777777-7777-4777-8777-${String(++uuid).padStart(12, '0')}` },
    localStorage: { getItem: (key) => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value), removeItem: (key) => storage.delete(key) },
    fetch: forbidden('fetch'), navigator: { mediaDevices: { getUserMedia: forbidden('camera') } },
    Image: class { naturalWidth = 1; naturalHeight = 1; onload = null; onerror = null;
      set src(value) { this.value = value; if (value) Promise.resolve().then(() => this.onload?.()) } get src() { return this.value } },
  })
  function compile(name, imports) {
    const source = new URL(`../src/${name}`, import.meta.url)
    let sourceText = readFileSync(source, 'utf8')
    if (name === 'studyApi.ts') {
      // Vite environment is a boundary, not a change to exported newStudy logic.
      assert.equal(sourceText.split('import.meta.env.VITE_API_URL').length - 1, 1)
      sourceText = sourceText.replace('import.meta.env.VITE_API_URL', 'undefined')
    }
    const result = ts.transpileModule(sourceText, { fileName: name, reportDiagnostics: true,
      compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } })
    assert.equal(result.diagnostics?.filter((d) => d.category === ts.DiagnosticCategory.Error).length, 0)
    const module = { exports: {} }
    const wrapper = vm.runInContext(`(function(module,exports,require){${result.outputText}\n})`, context, { filename: source.pathname })
    wrapper(module, module.exports, (key) => { assert.ok(key in imports, `Unexpected runtime import ${key}`); return imports[key] })
    return module.exports
  }
  const prototype = compile('prototypeApi.ts', {})
  const prototypeBoundary = { ...prototype, api, fetchReviewImage: (...args) => {
    const request = { args, ...deferred() }; media.push(request); return request.promise
  } }
  const adapter = compile('reviewStudioApi.ts', { './prototypeApi': prototypeBoundary })
  const studioApi = { ...adapter, reviewSummary: async () => copy(summaryValue) }
  // Recorded-only compatibility: no active live owner or live network success.
  const idleCapture = Object.freeze({ phase: 'stopped', run: null, result: null, pending: null, skippedSamples: 0, error: null })
  const idleOwner = { getSnapshot: () => idleCapture, dispose() {}, stop: async () => {},
    start: forbidden('live.start'), saveGeometry: forbidden('live.geometry'), reconcilePending: forbidden('live.reconcile') }
  const liveApi = new Proxy({ listClosedSegments: async () => ({ schema_version: 1, items: [], next_cursor: null }) },
    { get(value, key) { return key in value ? value[key] : forbidden(`liveApi.${String(key)}`) } })
  const actualStudio = compile('ReviewStudio.tsx', { react: hooks, 'react/jsx-runtime': { jsx, jsxs: jsx, Fragment }, './ReviewStudio.css': {} })
  const StudioBoundary = (props) => { studioProps = props; return jsx(actualStudio.ReviewStudio, props) }
  const studyApi = compile('studyApi.ts', {})
  studyFixture = { ...studyApi.newStudy('Saved synthetic fixture', 'Fixture site', 'UTC', STUDY), schema_version: 3,
    source_selection: { camera_ids: [CAMERA], start: ORIGIN, end: '2026-11-10T04:00:12.000000Z' },
    day_comparison: { schema_version: 1, weekday_iso_days: [1, 2, 3, 4, 5], weekend_iso_days: [6, 7], excluded_local_dates: [] },
    narrative: { version: 1, methodology: 'Synthetic fixture', findings: '', recommendations: '', actor: 'Automated prototype walkthrough', entry_origin: 'automated_walkthrough' },
    prototype_profile: { version: 1, profile: 'review_assisted_prototype', run_id: RUN, run_manifest_sha256: HASH, expected_review_selection_sha256: 'e'.repeat(64) } }
  const app = compile('PrototypeApp.tsx', { react: hooks, 'react/jsx-runtime': { jsx, jsxs: jsx, Fragment },
    './prototypeApi': prototypeBoundary, './reviewStudioApi': studioApi, './ReviewStudio': { ReviewStudio: StudioBoundary },
    './studyApi': studyApi, './BrowserCameraPreview': { BrowserCameraPreview: () => { cameraMounts++; return null } },
    './liveAnalysisApi': liveApi, './liveCaptureOwner': { createLiveCaptureOwner: () => idleOwner },
    './LiveGeometryEditor': { LiveGeometryEditor: () => null,
      emptyLiveGeometry: () => ({ counting_config: {}, turning_config: {} }) } })
  function resolve(node, path, seen) {
    if (Array.isArray(node)) return node.map((child, i) => resolve(child, `${path}/${i}`, seen))
    if (!node || typeof node !== 'object') return node
    if (typeof node.type === 'function') {
      const key = `${path}:${node.type.name}:${node.key ?? ''}`
      let instance = instances.get(key)
      if (!instance) { instance = { hooks: [], pending: [], cursor: 0, alive: true }; instances.set(key, instance) }
      seen.add(key); instance.cursor = 0
      const previous = owner; owner = instance
      let result; try { result = node.type(node.props) } finally { owner = previous }
      return resolve(result, `${key}/render`, seen)
    }
    return { ...node, props: { ...node.props, children: resolve(node.props.children, `${path}/children`, seen) } }
  }
  function render() {
    let rounds = 0
    while (dirty && mounted) {
      assert.ok(++rounds < 40, 'Generic hook renderer did not settle'); dirty = false
      const seen = new Set(); tree = resolve(jsx(app.default, {}), 'root', seen)
      for (const [key, instance] of instances) if (!seen.has(key)) {
        instance.alive = false; for (const slot of instance.hooks) if (slot.kind === 'effect') slot.cleanup?.(); instances.delete(key)
      }
      for (const instance of instances.values()) for (const { i, effect, dependencies } of instance.pending.splice(0)) {
        const slot = instance.hooks[i]; slot.cleanup?.(); slot.deps = dependencies; slot.cleanup = effect()
      }
    }
  }
  async function flush() { for (let i = 0; i < 60; i++) { await Promise.resolve(); render() } }
  function invoke(fn, ...args) { assert.equal(typeof fn, 'function'); fn(...args); render() }
  function field(label) {
    const labels = nodes(tree, (node) => node.type === 'label' && text(node).startsWith(label))
    assert.equal(labels.length, 1, `Expected unique actual field ${label}`)
    const controls = nodes(labels[0], (node) => ['input', 'textarea', 'select'].includes(node.type))
    assert.equal(controls.length, 1); return controls[0]
  }
  function click(label) {
    const found = nodes(tree, (node) => node.type === 'button' && text(node) === label)
    assert.equal(found.length, 1, `Expected unique actual button ${label}`)
    assert.equal(found[0].props.disabled === true, false, `${label} must be actionable`)
    invoke(found[0].props.onClick)
  }
  function unmount() { mounted = false; for (const instance of instances.values()) { instance.alive = false; for (const slot of instance.hooks) if (slot.kind === 'effect') slot.cleanup?.() } }
  render()
  return { assignments, reviews, cohorts, media, violations, created, revoked, deferredHeads, storage, prototype, evidenceJpeg, studyWrites, studyReads, evaluations,
    get props() { assert.ok(studioProps, 'Production parent must render ReviewStudio'); return studioProps },
    get updatesAfterUnmount() { return updatesAfterUnmount }, content: () => text(tree),
    get cameraMounts() { return cameraMounts },
    elements: (predicate) => nodes(tree, predicate), flush, invoke, unmount, field, click,
    change(label, value) { invoke(field(label).props.onChange, { target: { value } }) },
    headMode(value) { headMode = value }, summary(value) { summaryValue = value },
    commit(index = 0, changes = {}) {
      const call = assignments[index], review = savedReview(call.trackId, call.request)
      saved.set(call.trackId, review); summaryValue = summary(saved.size, population)
      call.resolve({ review, reattached: false, head_revision: review.review_revision, ...changes }); return review
    },
  }
}

async function ready(h) {
  await h.flush()
  assert.equal(h.props.activeView, 'review')
  assert.ok(h.props.queue.items.some((item) => item.target.track_id === TRACK1))
  if (h.props.review.target?.track_id !== TRACK1) { h.invoke(h.props.queue.onSelect, TRACK1); await h.flush() }
  assert.equal(h.props.review.target.track_id, TRACK1)
}
function draft(h, study_class = null) {
  h.invoke(h.props.review.onDraftChange, { study_class, actor: 'Automated prototype walkthrough',
    entry_origin: 'automated_walkthrough', reason: 'Synthetic test review intent' })
}

test('Save and next commits matching ACK before head read and read failure reconciles without another POST', async (t) => {
  const h = mountParent(); t.after(h.unmount); await ready(h); draft(h)
  h.headMode('deferred')
  const save = h.props.review.onSaveNext
  h.invoke(save); h.invoke(save); await h.flush()
  assert.equal(h.assignments.length, 1, 'Duplicate clicks must share one pending operation')
  assert.equal(h.props.review.target.track_id, TRACK1)
  const review = h.commit(); await h.flush()
  assert.equal(h.props.review.target.track_id, TRACK1, 'ACK alone cannot advance before current-head read')
  assert.equal(h.deferredHeads.length, 1)
  h.deferredHeads[0].reject(new Error('inert head read unavailable')); await h.flush()
  assert.equal(h.assignments.length, 1)
  assert.equal(h.props.review.target.track_id, TRACK1)
  h.invoke(h.props.review.onReconcile); await h.flush()
  assert.equal(h.assignments.length, 1, 'Committed ACK must retry reads, never POST again')
  assert.equal(h.deferredHeads.length, 2)
  h.headMode('automatic'); h.deferredHeads[1].resolve(head(TRACK1, review)); await h.flush()
  assert.equal(h.props.review.target.track_id, TRACK2)
  assert.equal(h.props.queue.reviewed_count, 1, 'Saved UNKNOWN is reviewed independently of class')
  assert.deepEqual(copy(h.props.metrics.crossing_classes), summary(1).crossing_classes)
  assert.deepEqual(h.violations, [])
})

test('uncertain POST preserves exact operation and explicit reconciliation reattaches it without a duplicate intent', async (t) => {
  const h = mountParent(); t.after(h.unmount); await ready(h); draft(h, 'LV')
  h.invoke(h.props.review.onSaveNext); await h.flush()
  const original = copy(h.assignments[0].request)
  h.assignments[0].reject(new h.prototype.PrototypeApiError('inert response lost', null, 'lost', 'unknown'))
  await h.flush()
  assert.equal(h.props.review.target.track_id, TRACK1)
  assert.equal(h.props.review.pending, true)
  h.invoke(h.props.review.onNext); h.invoke(h.props.queue.onSelect, TRACK2); await h.flush()
  assert.equal(h.props.review.target.track_id, TRACK1)
  for (const view of ['recordings', 'results', 'reports']) { h.invoke(h.props.onNavigate, view); await h.flush(); assert.equal(h.props.activeView, 'review') }
  h.invoke(h.props.reportAction.onClick); await h.flush(); assert.equal(h.props.activeView, 'review')
  assert.equal(h.assignments.length, 1, 'Blocked pending navigation must not resubmit the operation')
  h.invoke(h.props.review.onReconcile); await h.flush()
  assert.equal(h.assignments.length, 2)
  assert.deepEqual(h.assignments[1].request, original)
  h.commit(1, { reattached: true }); await h.flush()
  assert.equal(h.props.review.target.track_id, TRACK2)
  assert.deepEqual(h.violations, [])
})

test('committed historical ACK with a newer current head is shown but never advances or overwrites', async (t) => {
  const h = mountParent(); t.after(h.unmount); await ready(h); draft(h, 'LV'); h.headMode('deferred')
  h.invoke(h.props.review.onSaveNext); await h.flush()
  const own = h.commit(0, { reattached: true, head_revision: 2 }); await h.flush()
  assert.equal(h.deferredHeads.length, 1)
  const newer = { ...own, operation_id: '88888888-8888-4888-8888-888888888888', review_revision: 2, study_class: 'MV' }
  h.deferredHeads[0].resolve(head(TRACK1, newer)); await h.flush()
  assert.equal(h.props.review.target.track_id, TRACK1)
  assert.equal(h.props.review.head_revision, 2)
  assert.equal(h.props.review.draft.study_class, 'LV', 'Supersession must preserve the retained unsaved intent until explicit discard')
  assert.match(h.props.review.message ?? h.content(), /superseded|newer/i)
  assert.equal(h.assignments.length, 1)
  assert.deepEqual(h.violations, [])
})

test('dirty review draft blocks actual track and queue navigation without discarding class or provenance', async (t) => {
  const h = mountParent(); t.after(h.unmount); await ready(h); draft(h, 'HV')
  const before = copy(h.props.review.draft)
  h.invoke(h.props.review.onNext); await h.flush()
  h.invoke(h.props.review.onPrevious); await h.flush()
  h.invoke(h.props.queue.onSelect, TRACK2); await h.flush()
  assert.equal(h.props.review.target.track_id, TRACK1)
  for (const view of ['recordings', 'results', 'reports']) { h.invoke(h.props.onNavigate, view); await h.flush(); assert.equal(h.props.activeView, 'review') }
  h.invoke(h.props.reportAction.onClick); await h.flush(); assert.equal(h.props.activeView, 'review')
  assert.deepEqual(copy(h.props.review.draft), before)
  assert.equal(h.assignments.length, 0)
  assert.deepEqual(h.violations, [])
})

test('acknowledged page-end save loads the scoped cursor before advancing and exhaustion never invents a queue row', async (t) => {
  const h = mountParent({ pages: [[TRACK1], [TRACK2]] }); t.after(h.unmount); await ready(h); draft(h)
  h.invoke(h.props.review.onSaveNext); await h.flush()
  assert.ok(!h.cohorts.some((call) => call.cursor === '1'), 'Do not page ahead of save acknowledgement')
  h.commit(); await h.flush()
  assert.ok(h.cohorts.some((call) => call.cursor === '1'))
  assert.equal(h.props.review.target.track_id, TRACK2)
  draft(h); h.invoke(h.props.review.onSaveNext); await h.flush(); h.commit(1); await h.flush()
  assert.equal(h.props.queue.next_cursor, null)
  assert.equal(h.props.queue.complete, true)
  assert.ok(h.props.review.target === null || h.props.review.target.track_id === TRACK2)
  assert.ok(h.props.queue.items.every((item) => [TRACK1, TRACK2].includes(item.target.track_id)))
  assert.equal(h.assignments.length, 2)
  assert.equal(h.props.review.locked, false, 'Queue exhaustion must not lock earlier saved targets or correction controls')
  h.invoke(h.props.queue.onSelect, TRACK1); await h.flush()
  assert.equal(h.props.review.target.track_id, TRACK1, 'An earlier actual queue row remains selectable after completion')
  assert.equal(h.props.queue.complete, false, 'Selecting an earlier target resets exhausted navigation state')
  assert.equal(h.assignments.length, 2, 'Navigating to an earlier saved target must not write another review')
  assert.deepEqual(h.violations, [])

  // Independently retain completion on the final target so a draft edit is
  // tested without weakening the completed-queue navigation assertions above.
  const edit = mountParent({ pages: [[TRACK1]] }); t.after(edit.unmount)
  await ready(edit); draft(edit)
  edit.invoke(edit.props.review.onSaveNext); await edit.flush(); edit.commit(); await edit.flush()
  assert.equal(edit.props.queue.complete, true)
  assert.equal(edit.props.review.locked, false)
  assert.equal(edit.assignments.length, 1)
  edit.invoke(edit.props.review.onDraftChange, { study_class: 'LV' }); await edit.flush()
  assert.equal(edit.props.review.draft.study_class, 'LV')
  assert.equal(edit.props.queue.complete, false, 'Explicit final-target draft edit must re-enable Save and next')
  assert.equal(edit.props.review.locked, false)
  assert.equal(edit.assignments.length, 1, 'Editing the final class must not save automatically')
  edit.invoke(edit.props.review.onSaveNext); await edit.flush()
  assert.equal(edit.assignments.length, 2, 'Only an explicit Save and next click may submit the correction')
  assert.equal(edit.assignments[1].request.study_class, 'LV')
  assert.equal(edit.assignments[1].request.expected_revision, 1)
  assert.deepEqual(edit.violations, [])
})

test('unmount fences a deferred selected-track history without rendering late identity or changing saved intent', async (t) => {
  const h = mountParent(); t.after(h.unmount); await ready(h)
  h.headMode('deferred')
  h.invoke(h.props.queue.onSelect, TRACK2); await h.flush()
  assert.equal(h.deferredHeads.length, 1)
  const before = h.storage.get('prototype.pending')
  h.unmount(); h.deferredHeads[0].resolve(head(TRACK2)); await h.flush()
  assert.equal(h.updatesAfterUnmount, 0)
  assert.equal(h.storage.get('prototype.pending'), before)
  assert.equal(h.assignments.length, 0)
  assert.deepEqual(h.violations, [])
})

test('actual retained evidence binds selected target identity and stale image resolution cannot restore prior media', async (t) => {
  const h = mountParent({ withEvidence: true }); t.after(h.unmount); await ready(h)
  assert.ok(h.media.length >= 3, 'Actual selected evidence and two actual target thumbnails must request retained images')
  for (const call of h.media) {
    const [evidence, target, runId] = call.args
    assert.equal(runId, RUN); assert.equal(evidence.run_id, RUN)
    const evidenceId = createHash('sha256').update(`retained-evidence-${target.track_id}`).digest('hex')
    assert.equal(evidence.evidence_id, evidenceId)
    assert.equal(evidence.image_url, `/api/prototype/runs/${RUN}/tracks/${target.track_id}/evidence/${evidenceId}.jpg`)
    assert.equal(target.camera_id, evidence.camera_id); assert.equal(target.session_id, evidence.session_id)
    assert.equal(target.source_track_id, evidence.source_track_id)
    assert.equal(evidence.image_sha256, createHash('sha256').update(JPEG).digest('hex'))
    assert.equal(evidence.image_bytes, JPEG.length)
    call.resolve(new Blob([JPEG], { type: 'image/jpeg' }))
  }
  await h.flush()
  const figure = () => h.elements((node) => node.type === 'figure' && node.props['aria-label'] === 'Retained vehicle review evidence')[0]
  assert.equal(figure().props['data-track-id'], TRACK1)
  const initialImage = nodes(figure(), (node) => node.type === 'img')[0]
  h.invoke(initialImage.props.onLoad, { currentTarget: { naturalWidth: 1, naturalHeight: 1 } }); await h.flush()
  assert.equal(figure().props['data-image-state'], 'ready')
  const oldUrl = initialImage.props.src
  h.invoke(h.props.queue.onSelect, TRACK2); await h.flush()
  assert.ok(h.revoked.includes(oldUrl), 'Selected target replacement must revoke its old URL')
  const pending = h.media.at(-1)
  assert.equal(pending.args[1].track_id, TRACK2)
  h.invoke(h.props.queue.onSelect, TRACK1); await h.flush()
  assert.equal(pending.args[3].aborted, true)
  const createdBeforeLate = h.created.length
  pending.resolve(new Blob([JPEG], { type: 'image/jpeg' })); await h.flush()
  assert.equal(h.created.length, createdBeforeLate, 'Obsolete target image must never create a new URL')
  assert.equal(figure().props['data-track-id'], TRACK1)
  const newSelected = h.media.at(-1)
  assert.equal(newSelected.args[1].track_id, TRACK1)
  h.unmount(); newSelected.resolve(new Blob([JPEG], { type: 'image/jpeg' })); await h.flush()
  assert.equal(h.updatesAfterUnmount, 0)
  assert.ok(h.created.every((url) => h.revoked.includes(url)), 'Every created selected/thumbnail URL must be released')
  assert.equal(h.assignments.length, 0); assert.deepEqual(h.violations, [])
})

test('selected target highlight uses the actual contained image coordinate plane at wide and narrow widths', async (t) => {
  const failures = []
  // Root's independent capture supplies this literal box, not fixture output.
  // The two JPEGs below are synthetic gray portrait/landscape counterexamples.
  const literalBox = [0.579765, 0.499851, 0.708185, 0.596349]
  for (const size of [[720, 1280], [1280, 720]]) {
  const h = mountParent({ withEvidence: true, evidenceSize: size, evidenceBox: literalBox }); t.after(h.unmount); await ready(h)
  for (const call of h.media) call.resolve(new Blob([h.evidenceJpeg], { type: 'image/jpeg' }))
  await h.flush()
  const selectedFigure = () => h.elements((node) => node.type === 'figure' && node.props['aria-label'] === 'Retained vehicle review evidence')[0]
  let figure = selectedFigure(), image = nodes(figure, (node) => node.type === 'img')[0]
  h.invoke(image.props.onLoad, { currentTarget: { naturalWidth: size[0], naturalHeight: size[1] } }); await h.flush()
  figure = selectedFigure()
  assert.equal(figure.props['data-image-state'], 'ready')
  assert.equal(figure.props['data-track-id'], TRACK1)
  const toggle = nodes(figure, (node) => node.type === 'input' && node.props.type === 'checkbox')
  assert.equal(toggle.length, 1)
  h.invoke(toggle[0].props.onChange, { target: { checked: true } }); await h.flush()
  figure = selectedFigure(); image = nodes(figure, (node) => node.type === 'img')[0]
  const planes = nodes(figure, (node) => node.type === 'div' && node.props.style?.position === 'relative'
    && nodes(node, (child) => child.type === 'img').length === 1)
  assert.equal(planes.length, 1, 'Actual image and selected-target box need one coordinate plane')
  const plane = planes[0]
  const overlay = nodes(plane, (node) => node.props.style?.position === 'absolute' && node.props.style?.pointerEvents === 'none')
  assert.equal(overlay.length, 1)
  assert.equal(image.props.style.objectFit, 'contain')
  const evidence = h.media.find((call) => call.args[1].track_id === TRACK1).args[0]
  assert.equal(evidence.image_width, size[0]); assert.equal(evidence.image_height, size[1])
  assert.equal(evidence.image_sha256, createHash('sha256').update(h.evidenceJpeg).digest('hex'))
  const css = readFileSync(new URL('../src/ReviewStudio.css', import.meta.url), 'utf8')
  const mediaRule = css.match(/\.review-studio__media\s+:is\(video,\s*img\)\s*\{([^}]+)\}/s)
  assert.ok(mediaRule, 'Read the actual media constraint rather than assume browser geometry')
  const cap = mediaRule[1].match(/max-height:\s*(\d+(?:\.\d+)?)px/)
  assert.ok(cap, 'This deterministic projection requires a finite declared media height cap')
  const heightCap = Number(cap[1])
  function length(value, available) {
    if (typeof value === 'number') return value
    if (value === '100%') return available
    const min = typeof value === 'string' && value.match(/^min\(100%,\s*(\d+(?:\.\d+)?)px\)$/)
    assert.ok(min, `Unsupported actual layout length ${value}`)
    return Math.min(available, Number(min[1]))
  }
  const percent = (value) => {
    assert.match(value, /^\d+(?:\.\d+)?%$/)
    return Number.parseFloat(value) / 100
  }
  const close = (actual, expected, label) => {
    if (Math.abs(actual - expected) >= 1e-7) failures.push(`${size.join('x')} ${label}: overlay ${actual} must match contained image target ${expected}`)
  }
  // Independently apply percentage sizing, max-height and centered object-fit:
  // contain. A full-width wrapper around a height-capped image is intentionally
  // exercised; equal percentage strings alone cannot establish alignment.
  for (const availableWidth of [953, 240]) {
    const planeStyle = plane.props.style, imageStyle = image.props.style
    const width = Math.min(length(planeStyle.width, availableWidth),
      planeStyle.maxWidth === undefined ? Infinity : length(planeStyle.maxWidth, availableWidth))
    const ratio = typeof planeStyle.aspectRatio === 'string' ? planeStyle.aspectRatio.split('/').map(Number) : null
    const declaredPlaneHeight = ratio ? width * ratio[1] / ratio[0] : null
    const imageWidth = length(imageStyle.width, width)
    const automaticHeight = imageWidth * evidence.image_height / evidence.image_width
    const effectiveHeightCap = imageStyle.maxHeight === 'none' ? Infinity : imageStyle.maxHeight ?? heightCap
    const imageHeight = Math.min(imageStyle.height === '100%' ? declaredPlaneHeight : automaticHeight, effectiveHeightCap)
    assert.ok(imageHeight > 0 && Number.isFinite(imageHeight))
    const planeHeight = declaredPlaneHeight ?? imageHeight
    const scale = Math.min(imageWidth / evidence.image_width, imageHeight / evidence.image_height)
    const contentWidth = evidence.image_width * scale, contentHeight = evidence.image_height * scale
    const leftInset = (imageWidth - contentWidth) / 2, topInset = (imageHeight - contentHeight) / 2
    const [left, top, right, bottom] = evidence.bbox_normalized, box = overlay[0].props.style
    if (availableWidth === 953) {
      // Literal independent goldens from 450px-contained portrait/landscape;
      // both differ from the historic full-width-wrapper percentage result.
      close((right - left) * contentWidth, size[0] === 720 ? 32.5063125 : 102.736, 'literal contained box width')
      close((bottom - top) * contentHeight, 43.4241, 'literal contained box height')
      assert.ok(Math.abs((right - left) * availableWidth - (right - left) * contentWidth) > 1,
        'Synthetic orientation must expose the historical wide-wrapper error')
    }
    close(percent(box.left) * width, leftInset + left * contentWidth, `left at ${availableWidth}`)
    close(percent(box.top) * planeHeight, topInset + top * contentHeight, `top at ${availableWidth}`)
    close(percent(box.width) * width, (right - left) * contentWidth, `width at ${availableWidth}`)
    close(percent(box.height) * planeHeight, (bottom - top) * contentHeight, `height at ${availableWidth}`)
  }
  assert.equal(h.assignments.length, 0); assert.deepEqual(h.violations, [])
  h.unmount(); await h.flush()
  assert.ok(h.created.every((url) => h.revoked.includes(url)))
  }
  assert.deepEqual(failures, [], 'Both synthetic orientations must align actual image and highlight geometry')
})

test('integrated parent and actual Studio mount exactly one real view without legacy escape or navigation writes', async (t) => {
  const h = mountParent(); t.after(h.unmount); await ready(h)
  assert.equal(Object.hasOwn(h.props, 'advancedContent'), false)
  assert.equal(Object.hasOwn(h.props, 'navigation'), false)
  for (const view of ['recordings', 'review', 'results', 'reports']) {
    h.click({ recordings: 'Recordings', review: 'Review', results: 'Results', reports: 'Reports' }[view]); await h.flush()
    assert.equal(h.props.activeView, view)
    const bodies = h.elements((node) => node.props['data-studio-view'] !== undefined)
    assert.equal(bodies.length, 1, 'Real Studio plus real parent must not duplicate or hide inactive bodies')
    assert.equal(bodies[0].props['data-studio-view'], view)
    assert.equal(h.elements((node) => node.props['aria-label'] === 'Processing and recovery status').length, 1)
    assert.match(h.content(), /Run completed · accepted 285/)
    assert.equal(h.elements((node) => typeof node.props.className === 'string' && /(^|\s)(shell|panel|page-header|button-row|notice)(\s|$)/.test(node.props.className)).length, 0)
    assert.doesNotMatch(h.content(), /Traffic study prototype|Recording, processing, results, report text and saved packages|1\. File/)
    assert.equal(h.elements((node) => node.type === 'button' && text(node) === 'Start CPU file processing').length, view === 'recordings' ? 1 : 0)
    assert.equal(h.elements((node) => node.type === 'input' && node.props.maxLength === 240).length, view === 'reports' ? 2 : 0)
  }
  h.click('Review'); await h.flush(); h.click('Prepare report'); await h.flush()
  assert.equal(h.props.activeView, 'reports')
  assert.equal(h.studyWrites.length, 0); assert.equal(h.evaluations.length, 0); assert.equal(h.assignments.length, 0)
  assert.equal(h.cameraMounts, 0)
  assert.doesNotMatch(readFileSync(new URL('../src/PrototypeApp.tsx', import.meta.url), 'utf8'), /import\s+['"]\.\/App\.css['"]/)
  assert.deepEqual(h.violations, [])
})

test('first unsaved study draft blocks all user view and study transitions until explicit no-write discard', async (t) => {
  const h = mountParent(); t.after(h.unmount); await ready(h)
  h.click('Prepare report'); await h.flush()
  const baseline = h.field('Study name').props.value
  h.change('Study name', 'First unsaved study edit'); await h.flush()
  for (const view of ['recordings', 'review', 'results']) {
    h.invoke(h.props.onNavigate, view); await h.flush()
    assert.equal(h.props.activeView, 'reports')
    assert.equal(h.field('Study name').props.value, 'First unsaved study edit')
  }
  h.change('Saved study for this run', STUDY); await h.flush()
  assert.equal(h.studyReads.length, 0, 'Dirty first study must not be replaced by a saved study read')
  h.invoke(h.props.queue.onSelect, TRACK2); await h.flush()
  assert.equal(h.props.review.target.track_id, TRACK1)
  assert.equal(h.studyWrites.length, 0); assert.equal(h.assignments.length, 0)
  assert.match(h.content(), /Unsaved review or study draft/)
  h.click('Discard unsaved study draft'); await h.flush()
  assert.equal(h.field('Study name').props.value, baseline)
  assert.equal(h.studyWrites.length, 0)
  h.click('Review'); await h.flush(); assert.equal(h.props.activeView, 'review')
  assert.deepEqual(h.violations, [])
})

test('matching first-study create acknowledgement establishes its own baseline despite pending dirty state', async (t) => {
  const h = mountParent(); t.after(h.unmount); await ready(h)
  h.click('Prepare report'); await h.flush()
  h.change('Study name', 'Acknowledged new study')
  h.change('Weekday ISO days', '1,2,3,4,5'); h.change('Weekend ISO days', '6,7')
  h.change('Report entry origin', 'automated_walkthrough'); h.change('Methodology', 'Explicit synthetic unit fixture')
  assert.equal(h.studyWrites.length, 0)
  h.click('Create study and save report text'); await h.flush()
  assert.equal(h.studyWrites.length, 1); assert.equal(h.studyWrites[0].kind, 'create')
  const intended = h.studyWrites[0].document
  assert.equal(intended.name, 'Acknowledged new study')
  assert.equal(intended.prototype_profile.run_id, RUN)
  h.invoke(h.props.onNavigate, 'results'); await h.flush(); assert.equal(h.props.activeView, 'reports')
  h.studyWrites[0].resolve(copy(intended)); await h.flush()
  assert.match(h.content(), /Saved study revision 1 · form matches saved state/)
  assert.equal(h.storage.has('prototype.pending'), false)
  assert.equal(h.field('Study name').props.value, intended.name)
  h.click('Results'); await h.flush(); assert.equal(h.props.activeView, 'results')
  h.click('Prepare report'); await h.flush(); assert.equal(h.props.activeView, 'reports')
  assert.equal(h.studyWrites.length, 1, 'Own ACK adoption and subsequent navigation must not save twice')
  assert.equal(h.evaluations.length, 0); assert.equal(h.assignments.length, 0)
  assert.deepEqual(h.violations, [])
})

test('Results reads the chosen saved cut and requires an explicit unfrozen save before evaluation', async (t) => {
  const h = mountParent(); t.after(h.unmount); await ready(h)
  h.click('Results'); await h.flush(); h.change('Saved study for this run', STUDY); await h.flush()
  assert.equal(h.studyReads.length, 1)
  const preview = h.elements((node) => node.type === 'button' && text(node) === 'Preview current review selection')[0]
  assert.equal(preview.props.disabled, true, 'Frozen study cut must not be silently cleared by preview')
  assert.equal(h.studyWrites.length, 0); assert.equal(h.evaluations.length, 0)
  h.click('Save new unfrozen revision'); await h.flush()
  assert.equal(h.studyWrites.length, 1); assert.equal(h.studyWrites[0].kind, 'save')
  assert.equal(h.studyWrites[0].document.prototype_profile.expected_review_selection_sha256, null)
  assert.equal(h.evaluations.length, 0)
  h.studyWrites[0].resolve({ ...copy(h.studyWrites[0].document), revision: 2 }); await h.flush()
  assert.equal(h.studyWrites.length, 1); assert.equal(h.evaluations.length, 0)
  h.click('Preview current review selection'); await h.flush()
  assert.equal(h.evaluations.length, 1); assert.equal(h.evaluations[0].document.revision, 2)
  assert.equal(h.studyWrites.length, 1, 'Evaluation must not perform a hidden save')
  assert.deepEqual(h.violations, [])
})
