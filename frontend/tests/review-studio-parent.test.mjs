// Production default parent and private children; generic fake hooks and explicit
// API/media boundaries. No ReactDOM/browser, SQL, camera or playback proof.
import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { webcrypto, createHash } from 'node:crypto'
import vm from 'node:vm'
import { uiModules } from './uiModules.mjs'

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
  evidenceSize = null, evidenceBox = [0.1, 0.2, 0.3, 0.4], dashboard = false, canImport = false,
  failRunInitially = false, bootstrap = {}, imported = false, labels = {}, recordingReport = false, initialRunStatus = {} } = {}) {
  const instances = new Map(), timers = new Map(), storage = new Map([['prototype.run', JSON.stringify(RUN)]])
  const session = new Map()
  if (bootstrap.restoreOperation) {
    storage.set('prototype.sourceKind', JSON.stringify('recorded'))
    storage.set('prototype.pending', JSON.stringify({ kind: 'run',
      request: { operation_id: RUN, input_id: 'previous-recording', expected_config_sha256: HASH } }))
    storage.set('prototype.jobs', JSON.stringify([{ studyId: STUDY, jobId: TRACK1, revision: 1 }]))
    storage.set('other.preference', JSON.stringify('keep'))
  }
  const assignments = [], reviews = [], cohorts = [], media = [], violations = [], created = [], revoked = [], studyWrites = [], studyReads = [], evaluations = []
  const imports = [], fileStarts = [], summaryReads = [], packageWrites = [], jobReads = [], runReads = []
  const recordingReportRequests = []
  let nextEvaluationError = null, nextSummaryError = null, runStatus = initialRunStatus
  let availableRuns = null, nextRunList = null
  const currentRun = () => ({ ...recordedRun(), ...(imported ? { input_id: `import-${'a'.repeat(32)}` } : {}), ...runStatus })
  const catalogInputs = !bootstrap.emptyCatalog && (canImport || bootstrap.onlyRecording) ? [{ input_id: 'recorded-test', label: 'Existing test input', input_sha256: HASH,
    model_id: CAMERA, model_sha256: HASH, origin: ORIGIN, origin_kind: 'test', frame_limit: null }] : []
  const saved = new Map(), deferredHeads = [], queueFailures = new Map()
  let owner = null, dirty = true, mounted = true, tree = null, studioProps = null, trajectoryProps = null, uuid = 0, now = 0, nextTimer = 1
  const population = pages.flat().length
  const evidenceJpeg = evidenceSize ? syntheticGrayJpeg(...evidenceSize) : JPEG
  let updatesAfterUnmount = 0, headMode = 'automatic', summaryValue = summary(0, population), studyFixture = null, cameraMounts = 0
  const forbidden = (name) => () => { violations.push(name); throw new Error(`Forbidden boundary: ${name}`) }
  const api = new Proxy({
    catalog: async () => ({ schema_version: 1, config_sha256: HASH, timezone: 'UTC', inputs: copy(catalogInputs), can_import: canImport,
      ...(bootstrap.onlyRecording ? { only_recording: 'recorded-test' } : {}) }),
    importRecording(file, signal) {
      const call = { file, signal, ...deferred() }; imports.push(call); return call.promise
    },
    start(request, signal) {
      const call = { request: copy(request), signal, ...deferred() }; fileStarts.push(call); return call.promise
    },
    runs: async (signal, cursor) => {
      const held = nextRunList; nextRunList = null
      if(held){held.signal = signal; return {items:await held.promise,next_cursor:null}}
      if (cursor) {
        assert.equal(cursor, RUN)
        return {items:[{...currentRun(),run_id:bootstrap.olderRun},currentRun()],next_cursor:null}
      }
      return {items:availableRuns ?? (bootstrap.emptyRuns ? [] : [currentRun()]),next_cursor:bootstrap.olderRun ? RUN : null}
    },
    studies: async () => {
      if (bootstrap.studiesUnavailable) throw new Error('Studies unavailable')
      return bootstrap.emptyStudies ? [] : [copy(studyFixture)]
    },
    run: async (id, signal) => {
      runReads.push({ id, signal })
      if(failRunInitially && runReads.length===1)throw new Error('Run storage temporarily unavailable')
      return currentRun()
    },
    cohort(run, cursor, signal) {
      assert.equal(run.run_id, RUN)
      const index = cursor === null ? 0 : Number(cursor)
      assert.ok(Number.isInteger(index) && index >= 0 && index < pages.length)
      cohorts.push({ cursor, signal, runId: run.run_id, sessionId: run.session_id, manifestSha256: run.run_manifest_sha256 })
      if (queueFailures.has(cursor)) {
        const error = queueFailures.get(cursor)
        queueFailures.delete(cursor)
        return Promise.reject(error)
      }
      return Promise.resolve({ run_id: RUN, session_id: SESSION, next_cursor: index + 1 < pages.length ? String(index + 1) : null,
        items: pages[index].map((id) => {
          const item = queueItem(id, saved.get(id) ?? null)
          item.target.observed_label = labels[id] ?? item.target.observed_label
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
      if (headMode === 'automatic') {
        const current = head(trackId, saved.get(trackId) ?? null)
        current.target.observed_label = labels[trackId] ?? current.target.observed_label
        request.resolve(current)
      }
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
      if (nextEvaluationError) { const error = nextEvaluationError; nextEvaluationError = null; return Promise.reject(error) }
      return Promise.resolve({ schema_version: 1, report_type: 'prototype_evaluation', study_id: document.study_id,
        revision: document.revision, input_sha256: HASH, state: 'prototype_draft', field_acceptance: false,
        snapshot: {}, review_selection_sha256: 'e'.repeat(64), narrative_sha256: 'f'.repeat(64), profile: document.prototype_profile,
        run: recordedRun(), summary: { passages: 2, turning_occurrences: 1, class_counts: { LV: 0, MV: 0, HV: 0, MC: 0, UNKNOWN: 2 } },
        tables: [], turning_diagram_svg: '', limitations: ['Synthetic unit fixture'], blockers: [] })
    },
    package(document, jobId, signal) {
      const call = { document: copy(document), jobId, signal, ...deferred() }; packageWrites.push(call); return call.promise
    },
    job(studyId, jobId, signal, expected) {
      const call = { studyId, jobId, signal, expected: copy(expected), ...deferred() }; jobReads.push(call); return call.promise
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
    TextEncoder, TextDecoder, URL: InertURL, URLSearchParams, window, performance: { now: () => now },
    crypto: { subtle: webcrypto.subtle, randomUUID: () => `77777777-7777-4777-8777-${String(++uuid).padStart(12, '0')}` },
    localStorage: { getItem: (key) => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value), removeItem: (key) => storage.delete(key) },
    sessionStorage: { getItem: (key) => session.get(key) ?? null, setItem: (key, value) => session.set(key, value), removeItem: (key) => session.delete(key) },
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
  const studioApi = { ...adapter, reviewSummary: async (runId, signal) => {
    summaryReads.push({ runId, signal })
    if (nextSummaryError) { const error = nextSummaryError; nextSummaryError = null; throw error }
    return copy(summaryValue)
  } }
  // Recorded-only compatibility: no active live owner or live network success.
  const idleCapture = Object.freeze({ phase: 'stopped', run: null, result: null, pending: null, skippedSamples: 0, error: null })
  const idleOwner = { getSnapshot: () => idleCapture, dispose() {}, stop: async () => {},
    start: forbidden('live.start'), saveGeometry: forbidden('live.geometry'), reconcilePending: forbidden('live.reconcile') }
  const liveApi = new Proxy({ listClosedSegments: async () => ({ schema_version: 1, items: [], next_cursor: null }) },
    { get(value, key) { return key in value ? value[key] : forbidden(`liveApi.${String(key)}`) } })
  const ui = uiModules({ jsx, jsxs: jsx, Fragment })
  const actualStudio = compile('ReviewStudio.tsx', { react: hooks, 'react/jsx-runtime': { jsx, jsxs: jsx, Fragment }, './ReviewStudio.css': {}, ...ui })
  const StudioBoundary = (props) => { studioProps = props; return jsx(actualStudio.ReviewStudio, props) }
  const studyApi = compile('studyApi.ts', {})
  studyFixture = { ...studyApi.newStudy('Saved synthetic fixture', 'Fixture site', 'UTC', STUDY), schema_version: 3,
    source_selection: { camera_ids: [CAMERA], start: ORIGIN, end: '2026-11-10T04:00:12.000000Z' },
    day_comparison: { schema_version: 1, weekday_iso_days: [1, 2, 3, 4, 5], weekend_iso_days: [6, 7], excluded_local_dates: [] },
    narrative: { version: 1, methodology: 'Synthetic fixture', findings: '', recommendations: '', actor: 'Automated prototype walkthrough', entry_origin: 'automated_walkthrough' },
    prototype_profile: { version: 1, profile: 'review_assisted_prototype', run_id: RUN, run_manifest_sha256: HASH, expected_review_selection_sha256: 'e'.repeat(64) } }
  const reportsBoundary = recordingReport ? compile('RecordingReportPanel.tsx', {
    react: hooks, 'react/jsx-runtime': { jsx, jsxs: jsx, Fragment }, './RecordingReportPanel.css': {}, './reviewStudioApi': studioApi, ...ui,
    './prototypeApi': { ...prototypeBoundary, requestPrototypeJson(path, options, decode) {
      const request = deferred()
      recordingReportRequests.push({path, options, resolve: request.resolve, reject: request.reject})
      return request.promise.then(decode)
    } },
  }) : { RecordingReportPanel: () => null, RecordingResultsPanel: () => null }
  const app = compile('PrototypeApp.tsx', { react: hooks, 'react/jsx-runtime': { jsx, jsxs: jsx, Fragment }, ...ui,
    './prototypeApi': prototypeBoundary, './reviewStudioApi': studioApi, './ReviewStudio': { ReviewStudio: StudioBoundary },
    './studyApi': studyApi, './BrowserCameraPreview': { BrowserCameraPreview: () => { cameraMounts++; return null } },
    './liveAnalysisApi': liveApi, './liveCaptureOwner': { createLiveCaptureOwner: () => idleOwner },
    './RecordingReportPanel': reportsBoundary,
    './RecordingTrajectoryPlayer': { RecordingTrajectoryPlayer: (props) => { trajectoryProps = props; return null }, SavedRecordingMeasurements: () => null },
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
      const seen = new Set(); tree = resolve(jsx(app.default, dashboard ? { Operations: () => null } : {}), 'root', seen)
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
    const labels = nodes(tree, (node) => node.type === 'label' && text(node).trimStart().startsWith(label))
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
  return { assignments, reviews, cohorts, media, violations, created, revoked, deferredHeads, storage, prototype, evidenceJpeg, studyWrites, studyReads, evaluations, imports, fileStarts, summaryReads, packageWrites, jobReads, runReads, recordingReportRequests,
    get props() { assert.ok(studioProps, 'Production parent must render ReviewStudio'); return studioProps },
    get trajectory() { return trajectoryProps },
    get updatesAfterUnmount() { return updatesAfterUnmount }, content: () => text(tree),
    get cameraMounts() { return cameraMounts },
    elements: (predicate) => nodes(tree, predicate), flush, invoke, unmount, field, click,
    makeRecordingAvailable(runId, inputId, label) {
      const input = catalogInputs.find((item) => item.input_id === inputId)
      if(input)input.label = label
      else catalogInputs.push({ ...catalogInputs[0], input_id: inputId, label })
      availableRuns = [currentRun(), { ...currentRun(), run_id: runId, input_id: inputId }]
    },
    holdNextRunList() { nextRunList = deferred(); return nextRunList },
    completeRun(status = {}) {
      runStatus = status
      const poll = [...timers].find(([, timer]) => timer.at === now + 1500)
      assert.ok(poll, 'Running recording must have a status poll')
      timers.delete(poll[0]); poll[1].fn()
    },
    checkRecordingReport() {
      const poll = [...timers].find(([, timer]) => timer.at === now + 900)
      assert.ok(poll, 'A pending report must have an exact status read scheduled')
      timers.delete(poll[0]); poll[1].fn()
    },
    change(label, value) { invoke(field(label).props.onChange, { target: { value } }) },
    headMode(value) { headMode = value }, summary(value) { summaryValue = value },
    failEvaluationOnce() { nextEvaluationError = new Error('Results storage unavailable') },
    failSummaryOnce() { nextSummaryError = new Error('Review summary temporarily unavailable') },
    failQueueOnce(cursor) {
      queueFailures.set(cursor, new prototype.PrototypeApiError(
        'Prototype request failed (503): run_storage_unavailable', 503, 'run_storage_unavailable', 'rejected'))
    },
    commit(index = 0, changes = {}) {
      const call = assignments[index], review = savedReview(call.trackId, call.request)
      saved.set(call.trackId, review); summaryValue = summary(saved.size, population)
      call.resolve({ review, reattached: false, head_revision: review.review_revision, ...changes }); return review
    },
  }
}

test('full dashboard adds a selected recording explicitly and starts only its acknowledged input and configuration', async (t) => {
  const dashboard = mountParent({ dashboard: true, canImport: true }); t.after(dashboard.unmount)
  await dashboard.flush()
  dashboard.click('Recordings')
  const picker = dashboard.field('New recording (MP4)')
  assert.equal(picker.props.type, 'file')
  const file = { name: 'Road #2.mp4', size: 4096 }
  dashboard.invoke(picker.props.onChange, { currentTarget: { files: [file] } })
  assert.equal(dashboard.imports.length, 0)
  assert.equal(dashboard.fileStarts.length, 0)
  assert.equal(dashboard.elements((node) => node.type === 'button' && text(node) === 'Process recording')[0].props.disabled, true)
  dashboard.click('Add recording')
  assert.equal(dashboard.imports.length, 1)
  assert.equal(dashboard.imports[0].file, file)
  const input = { input_id: `import-${'a'.repeat(32)}`, label: 'Road #2.mp4', input_sha256: HASH,
    config_sha256: 'e'.repeat(64), model_id: CAMERA, model_sha256: HASH, origin: ORIGIN, origin_kind: 'test', frame_limit: null }
  dashboard.imports[0].resolve(input)
  await dashboard.flush()
  assert.equal(dashboard.field('Recording file').props.value, input.input_id)
  assert.equal(dashboard.fileStarts.length, 0)
  dashboard.click('Process recording')
  assert.equal(dashboard.fileStarts.length, 1)
  assert.equal(dashboard.fileStarts[0].request.input_id, input.input_id)
  assert.equal(dashboard.fileStarts[0].request.expected_config_sha256, input.config_sha256)
})

test('startup permits safe section changes before catalog reads settle, and failed studies can retry by name', async (t) => {
  const bootstrap={studiesUnavailable:true}
  const h=mountParent({dashboard:true,bootstrap});t.after(h.unmount)
  h.click('Recordings')
  assert.equal(h.props.activeView,'recordings')
  await h.flush()
  assert.match(h.content(),/Could not load studies/)
  assert.doesNotMatch(h.content(),/Finish or reconcile/)
  bootstrap.studiesUnavailable=false
  h.click('Retry saved data'); await h.flush()
  assert.doesNotMatch(h.content(),/Could not load studies/)
  assert.equal(h.fileStarts.length,0)
})

test('confirmed empty single-recording startup clears stale browser state and leaves processing explicit', async (t) => {
  const h = mountParent({ dashboard: true,
    bootstrap: { onlyRecording: true, emptyRuns: true, emptyStudies: true, restoreOperation: true } })
  t.after(h.unmount); await h.flush()
  assert.deepEqual([...h.storage.keys()], ['other.preference'])
  assert.equal(h.runReads.length, 0, 'Do not fetch a deleted restored run before detecting the profile')
  assert.doesNotMatch(h.content(), /Retained run operation|Run status unavailable/)
  h.click('Recordings')
  assert.equal(h.field('Recording file').props.value, 'recorded-test')
  assert.equal(h.fileStarts.length, 0)
  h.click('Process recording')
  assert.equal(h.fileStarts.length, 1)
  assert.equal(h.fileStarts[0].request.input_id, 'recorded-test')
})

test('normal, partially unavailable, and nonempty startup keep their retained browser operation', async (t) => {
  const cases = [
    { emptyRuns: true, emptyStudies: true },
    { onlyRecording: true, emptyRuns: true, studiesUnavailable: true },
    { onlyRecording: true, emptyRuns: true },
  ]
  for (const bootstrap of cases) {
    const h = mountParent({ dashboard: true, bootstrap: { ...bootstrap, restoreOperation: true } })
    t.after(h.unmount); await h.flush()
    assert.equal(h.storage.has('prototype.pending'), true)
    assert.equal(h.storage.has('prototype.jobs'), true)
    assert.match(h.content(), /Retained run operation/)
    assert.equal(h.fileStarts.length, 0)
  }
})

test('empty import-enabled workspace clears an archived recording selection and allows new uploads', async (t) => {
  const h = mountParent({ dashboard: true, canImport: true,
    bootstrap: { emptyCatalog: true, emptyRuns: true, emptyStudies: true, restoreOperation: true } })
  t.after(h.unmount); await h.flush()
  assert.deepEqual([...h.storage.keys()], ['other.preference'])
  assert.equal(h.runReads.length, 0)
  h.click('Recordings')
  assert.match(h.content(), /Add recording/)
  assert.equal(h.fileStarts.length, 0)
})

test('Review appends older saved recordings once and keeps the current selection', async (t) => {
  const olderRun='72222222-2222-4222-8222-222222222222'
  const h=mountParent({dashboard:true,bootstrap:{olderRun}});t.after(h.unmount);await ready(h)
  h.click('Load older recordings'); await h.flush()
  const select=h.elements(node=>node.props['aria-label']==='Review studio saved run')[0]
  assert.equal(select.props.value,RUN)
  assert.match(text(select),/72222222/)
  assert.equal(nodes(select,node=>node.type==='option'&&node.props.value===RUN).length,1)
  assert.doesNotMatch(h.content(),/Load older recordings/)
  assert.equal(h.fileStarts.length,0)
})

test('Review refreshes saved run names without replacing a selected recording or unsaved decision', async (t) => {
  const h = mountParent({ dashboard: true, canImport: true }); t.after(h.unmount)
  await ready(h)
  h.click('Recordings')
  const newRun = '72222222-2222-4222-8222-222222222222'
  const newInput = `import-${'5'.repeat(32)}`
  h.makeRecordingAvailable(newRun, newInput, 'Processed in another tab.mp4')
  h.click('Review'); await h.flush()
  const chooser = () => h.elements((node) => node.type === 'select' && node.props['aria-label'] === 'Review studio saved run')[0]
  assert.equal(chooser().props.value, RUN)
  assert.match(text(chooser()), /Processed in another tab\.mp4 · completed · 72222222/)

  const target = h.props.review.target.track_id
  h.invoke(h.props.review.onDraftChange, { study_class: 'MV' })
  h.makeRecordingAvailable(newRun, newInput, 'Updated recording name.mp4')
  h.click('Review'); await h.flush()
  assert.equal(h.props.review.target.track_id, target)
  assert.equal(h.props.review.draft.study_class, 'MV')
  assert.equal(chooser().props.value, RUN)
  assert.match(text(chooser()), /Updated recording name\.mp4 · completed · 72222222/)
  assert.equal(h.assignments.length, 0)
})

test('leaving Review aborts a pending catalog refresh before it can replace saved runs', async (t) => {
  const h = mountParent({ dashboard: true, canImport: true }); t.after(h.unmount)
  await ready(h)
  const stale = h.holdNextRunList()
  h.click('Review'); await h.flush()
  assert.equal(stale.signal.aborted, false)
  h.click('Recordings')
  assert.equal(stale.signal.aborted, true)
  stale.resolve([{ ...recordedRun(), state: 'running' }]); await h.flush()
  assert.doesNotMatch(h.content(), /File analysis [a-f0-9]{8}/)
})

test('an unknown upload keeps the existing selection and prevents processing or another upload before refresh', async (t) => {
  const dashboard = mountParent({ dashboard: true, canImport: true }); t.after(dashboard.unmount)
  await dashboard.flush()
  dashboard.click('Recordings')
  const picker = dashboard.field('New recording (MP4)')
  dashboard.invoke(picker.props.onChange, { currentTarget: { files: [{ name: 'Local.mp4', size: 4096 }] } })
  dashboard.click('Add recording')
  dashboard.imports[0].reject(new dashboard.prototype.PrototypeApiError('Lost response', null, 'lost_response', 'unknown'))
  await dashboard.flush()
  assert.match(dashboard.content(), /upload could not be confirmed/i)
  assert.equal(dashboard.field('Recording file').props.value, 'recorded-test')
  assert.ok(dashboard.elements((node) => node.type === 'button' && ['Add recording', 'Process recording'].includes(text(node)))
    .every((button) => button.props.disabled === true))
  assert.equal(dashboard.fileStarts.length, 0)
  dashboard.click('Refresh recordings')
  await dashboard.flush()
  assert.equal(dashboard.fileStarts.length, 0)
  assert.equal(dashboard.imports.length, 1)
})

test('the add-recording control requires both the full dashboard and an explicit catalog capability', async (t) => {
  for (const options of [{ dashboard: true }, { canImport: true }]) {
    const parent = mountParent(options); t.after(parent.unmount)
    await parent.flush()
    parent.click('Recordings')
    assert.equal(parent.elements((node) => node.type === 'input' && node.props.type === 'file').length, 0)
  }
})

async function ready(h) {
  await h.flush()
  assert.equal(h.props.activeView, 'review')
  assert.ok(h.props.queue.items.some((item) => item.target.track_id === TRACK1))
  if (h.props.review.target?.track_id !== TRACK1) { h.invoke(h.props.queue.onSelect, TRACK1); await h.flush() }
  assert.equal(h.props.review.target.track_id, TRACK1)
}

test('background review loading keeps the operator on recording playback', async (t) => {
  const h = mountParent()
  t.after(h.unmount)
  h.headMode('deferred')
  await h.flush()
  assert.equal(h.deferredHeads.length, 1)
  h.click('Recording playback')
  h.deferredHeads[0].resolve(head(TRACK1, null))
  await h.flush()
  assert.equal(h.props.review.target?.track_id, TRACK1)
  const playback = h.elements((node) => node.type === 'button' && text(node) === 'Recording playback')[0]
  assert.equal(playback.props['aria-pressed'], true)
})

function queueTrackIds(h) {
  return Array.from(h.props.queue.items, (item) => item.target.track_id)
}

function queueRequests(h) {
  return h.cohorts.map(({ signal: _signal, ...identity }) => identity)
}

function assertNoReviewWrites(h) {
  assert.equal(h.assignments.length, 0)
  assert.equal(h.studyWrites.length, 0)
  assert.equal(h.fileStarts.length, 0)
  assert.equal(h.imports.length, 0)
  assert.equal(h.storage.has('prototype.pending'), false)
  assert.deepEqual(h.violations, [])
}

test('initial queue failure keeps the independent summary and retries only the same first page', async (t) => {
  const h = mountParent({ dashboard: true }); t.after(h.unmount)
  h.failQueueOnce(null)
  await h.flush()
  assert.equal(h.props.queue.total_tracks, 3)
  assert.equal(h.props.metrics.tracks, 3)
  assert.deepEqual(queueTrackIds(h), [])
  assert.match(h.content(), /run_storage_unavailable/)
  assert.doesNotMatch(h.content(), /No queue tracks loaded/)
  assert.equal(h.reviews.length, 0)
  const firstRequest = { cursor: null, runId: RUN, sessionId: SESSION, manifestSha256: HASH }
  assert.deepEqual(queueRequests(h), [firstRequest])
  assert.deepEqual(h.summaryReads.map((request) => request.runId), [RUN])

  h.click('Retry loading tracks')
  await h.flush()
  assert.deepEqual(queueRequests(h), [firstRequest, firstRequest])
  assert.deepEqual(h.summaryReads.map((request) => request.runId), [RUN])
  assert.deepEqual(queueTrackIds(h), [TRACK1, TRACK2])
  assert.equal(h.props.queue.total_tracks, 3)
  assert.doesNotMatch(h.content(), /run_storage_unavailable/)
  assertNoReviewWrites(h)
})

test('later queue failure preserves settled rows and appends the exact retried page once', async (t) => {
  const h = mountParent({ dashboard: true }); t.after(h.unmount)
  await ready(h)
  h.click('Recording playback')
  h.failQueueOnce('1')

  h.click('Load more tracks')
  await h.flush()
  assert.deepEqual(queueTrackIds(h), [TRACK1, TRACK2])
  assert.equal(h.props.queue.next_cursor, '1')
  assert.equal(h.props.review.target.track_id, TRACK1)
  assert.equal(h.elements((node) => node.type === 'button' && text(node) === 'Recording playback')[0].props['aria-pressed'], true)
  assert.match(h.content(), /run_storage_unavailable/)

  h.click('Retry loading tracks')
  await h.flush()
  assert.deepEqual(queueTrackIds(h), [TRACK1, TRACK2, TRACK3])
  assert.equal(h.props.queue.next_cursor, null)
  assert.equal(h.props.review.target.track_id, TRACK1)
  assert.equal(h.elements((node) => node.type === 'button' && text(node) === 'Recording playback')[0].props['aria-pressed'], true)
  assert.doesNotMatch(h.content(), /run_storage_unavailable/)
  const request = { cursor: '1', runId: RUN, sessionId: SESSION, manifestSha256: HASH }
  assert.deepEqual(queueRequests(h).slice(1), [request, request])
  assertNoReviewWrites(h)
})

test('late failure of automatic first-track history cannot replace a successful operator selection', async (t) => {
  const h = mountParent({ dashboard: true }); t.after(h.unmount)
  h.headMode('deferred')
  await h.flush()
  assert.deepEqual(queueTrackIds(h), [TRACK1, TRACK2])
  assert.equal(h.deferredHeads.length, 1)
  assert.equal(h.deferredHeads[0].trackId, TRACK1)

  h.headMode('automatic')
  h.invoke(h.props.queue.onSelect, TRACK2)
  await h.flush()
  assert.equal(h.props.review.target.track_id, TRACK2)
  h.deferredHeads[0].reject(new Error('inert late first-track history failure'))
  await h.flush()

  assert.equal(h.props.review.target.track_id, TRACK2)
  assert.deepEqual(queueTrackIds(h), [TRACK1, TRACK2])
  assert.doesNotMatch(h.content(), /inert late first-track history failure/)
  assertNoReviewWrites(h)
})

function draft(h, study_class = null) {
  h.invoke(h.props.review.onDraftChange, { study_class, actor: 'Automated prototype walkthrough',
    entry_origin: 'automated_walkthrough', reason: 'Synthetic test review intent' })
}

test('definite imported classifications require the current exact video jump and fresh evidence after revision', async (t) => {
  const h = mountParent({ imported: true, dashboard: true, pages: [[TRACK1]] }); t.after(h.unmount); await ready(h)
  h.invoke(h.props.review.onDraftChange, { study_class: 'HV', actor: 'Reviewer', reason: 'Visible tanker body' })
  h.invoke(h.props.review.onSaveNext); await h.flush()
  assert.equal(h.assignments.length, 0)
  assert.match(h.props.review.message, /verified image or matched video frame/)
  h.click('Show track in recording'); await h.flush()
  const proof = h.trajectory
  assert.equal(proof.jump.trackId, TRACK1)
  h.invoke(proof.onTrackPresented, { ...proof.jump }); await h.flush()
  assert.equal(h.props.review.evidenceRequired, true, 'An old or unrelated jump receipt is ignored')
  h.invoke(proof.onTrackPresented, proof.jump); await h.flush()
  assert.equal(h.props.review.evidenceRequired, false)
  h.invoke(h.props.review.onSaveNext); await h.flush()
  assert.equal(h.assignments.length, 1)
  assert.equal(h.assignments[0].request.study_class, 'HV')
  assert.ok(!Object.hasOwn(h.assignments[0].request, 'decision_made'))
  h.commit(); await h.flush()
  assert.equal(h.props.review.saved_class, 'HV')
  assert.equal(h.props.review.evidenceRequired, true)
  h.invoke(proof.onTrackPresented, proof.jump); await h.flush()
  assert.equal(h.props.review.evidenceRequired, true, 'Old revision cannot attest a fresh decision')
})

test('optional reviewer reuse is limited to a name on the next unreviewed track', async (t) => {
  const h=mountParent({dashboard:true,pages:[[TRACK1,TRACK2]]}); t.after(h.unmount); await ready(h)
  const field=h.field('Keep my name for the next unreviewed track in this recording')
  h.invoke(field.props.onChange,{currentTarget:{checked:true}})
  h.invoke(h.props.review.onDraftChange,{actor:'Reviewer',study_class:null,reason:'Occluded'})
  h.invoke(h.props.review.onSaveNext); await h.flush(); h.commit(); await h.flush()
  assert.equal(h.props.review.target.track_id,TRACK2)
  assert.equal(h.props.review.draft.actor,'Reviewer')
  assert.equal(h.props.review.draft.reason,'')
  assert.equal(h.props.review.draft.decision_made,false)
  h.invoke(h.props.review.onPrevious);await h.flush()
  assert.equal(h.props.review.draft.actor,'')
})

test('unresolved is a deliberate decision and needs no unusable image', async (t) => {
  const h = mountParent({ imported: true, dashboard: true }); t.after(h.unmount); await ready(h)
  h.invoke(h.props.review.onDraftChange, { actor: 'Reviewer', reason: 'The vehicle is occluded' })
  h.invoke(h.props.review.onSaveNext); await h.flush()
  assert.equal(h.assignments.length, 0)
  h.invoke(h.props.review.onDraftChange, { study_class: null }); await h.flush()
  h.invoke(h.props.review.onSaveNext); await h.flush()
  assert.equal(h.assignments.length, 1)
  assert.equal(h.assignments[0].request.study_class, null)
})

test('an imported track thumbnail is never enough but the verified selected still unlocks classification', async (t) => {
  const h = mountParent({ imported: true, dashboard: true, withEvidence: true, pages: [[TRACK1]] }); t.after(h.unmount); await ready(h)
  const jpeg = new Blob([h.evidenceJpeg], { type: 'image/jpeg' })
  const load = { currentTarget: { naturalWidth: 1, naturalHeight: 1 } }
  for (const request of h.media) request.resolve(jpeg)
  await h.flush()
  const thumbnail = h.elements((node) => node.props['aria-label'] === 'Actual retained target evidence thumbnail')[0]
  h.invoke(nodes(thumbnail, (node) => node.type === 'img')[0].props.onLoad, load)
  await h.flush()
  assert.equal(h.props.review.evidenceRequired, true)
  h.click('Vehicle image'); await h.flush()
  for (const request of h.media) request.resolve(jpeg)
  await h.flush()
  const main = h.elements((node) => node.props['aria-label'] === 'Retained vehicle review evidence')[0]
  h.invoke(nodes(main, (node) => node.type === 'img')[0].props.onLoad, load)
  await h.flush()
  assert.equal(h.props.review.evidenceRequired, false)
})

test('skip checks one more page at a time and keeps detector nonvehicles available for correction', async (t) => {
  const h = mountParent({ pages: [[TRACK1], [TRACK2], [TRACK3]], labels: { [TRACK1]: 'person', [TRACK2]: 'bicycle' } })
  t.after(h.unmount); await ready(h)
  assert.equal(h.props.review.detectorSuggestsNonVehicle, true)
  h.invoke(h.props.review.onSkip); await h.flush()
  assert.deepEqual(h.cohorts.map((page) => page.cursor), [null, '1'])
  assert.equal(h.props.review.target.track_id, TRACK1)
  assert.ok(h.props.queue.items.some((item) => item.target.track_id === TRACK2))
  h.invoke(h.props.review.onSkip); await h.flush()
  assert.deepEqual(h.cohorts.map((page) => page.cursor), [null, '1', '2'])
  assert.equal(h.props.review.target.track_id, TRACK3)
  assert.equal(h.assignments.length, 0)
})

test('a saved decision stays confirmed when loading the next page fails', async (t) => {
  const h = mountParent({ pages: [[TRACK1], [TRACK2]] }); t.after(h.unmount); await ready(h); draft(h, 'LV')
  h.failQueueOnce('1')
  h.invoke(h.props.review.onSaveNext); await h.flush()
  h.commit(); await h.flush()
  assert.equal(h.props.review.pending, false)
  assert.equal(h.props.queue.items[0].current_review.study_class, 'LV')
  assert.match(h.props.queue.error, /run_storage_unavailable/)
  assert.equal(h.props.queue.reviewed_count, 1)
  h.invoke(h.props.queue.onRetry); await h.flush()
  assert.equal(h.props.queue.items.length, 2)
  assert.equal(h.assignments.length, 1)
})

test('a confirmed head advances even when the independent Review summary needs a retry', async (t) => {
  const h = mountParent(); t.after(h.unmount); await ready(h); draft(h, 'LV')
  h.failSummaryOnce()
  h.invoke(h.props.review.onSaveNext); await h.flush()
  h.commit(); await h.flush()
  assert.equal(h.props.review.pending, false)
  assert.equal(h.props.review.target.track_id, TRACK2)
  assert.equal(h.props.queue.items[0].current_review.study_class, 'LV')
  assert.equal(h.props.queue.reviewed_count, null)
  assert.equal(h.assignments.length, 1)
  h.click('Retry review summary'); await h.flush()
  assert.equal(h.props.queue.reviewed_count, 1)
})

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
  assert.equal(edit.props.review.draft.decision_made, false)
  assert.equal(edit.props.review.draft.actor, '')
  assert.equal(edit.props.review.draft.reason, '')
  edit.invoke(edit.props.review.onDraftChange, { study_class: 'LV' }); await edit.flush()
  assert.equal(edit.props.review.draft.study_class, 'LV')
  assert.equal(edit.props.queue.complete, false, 'Explicit final-target draft edit must re-enable Save and next')
  assert.equal(edit.props.review.locked, false)
  assert.equal(edit.assignments.length, 1, 'Editing the final class must not save automatically')
  edit.invoke(edit.props.review.onSaveNext); await edit.flush()
  assert.equal(edit.assignments.length, 1, 'Changing a saved class does not reuse the prior attribution')
  edit.invoke(edit.props.review.onDraftChange, { actor: 'New reviewer', reason: 'Clear passenger car view' }); await edit.flush()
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
    assert.equal(h.elements((node) => node.type === 'button' && text(node) === 'Start file analysis').length, view === 'recordings' ? 1 : 0)
    assert.equal(h.elements((node) => node.type === 'input' && node.props.maxLength === 240).length, view === 'reports' ? 2 : 0)
  }
  h.click('Review'); await h.flush(); h.click('Prepare report'); await h.flush()
  assert.equal(h.props.activeView, 'reports')
  assert.equal(h.studyWrites.length, 0); assert.equal(h.evaluations.length, 0); assert.equal(h.assignments.length, 0)
  assert.equal(h.cameraMounts, 0)
  assert.doesNotMatch(readFileSync(new URL('../src/PrototypeApp.tsx', import.meta.url), 'utf8'), /import\s+['"]\.\/App\.css['"]/)
  assert.deepEqual(h.violations, [])
})

function recordingPreviewFixture() {
  return {
    run_id: RUN, source_label: 'Road recording', facts_mode: 'observed_v1', facts_sha256: HASH, observed_facts_sha256: 'c'.repeat(64),
    results_sha256: 'e'.repeat(64),
    scope: {start_us: 0, end_us: 12_000_000, whole: true, partial: false}, jobs: [],
    automatic_classification: {state: 'exploratory', model_id: 'traffic-pilot-fixture', observed_facts_sha256: 'c'.repeat(64),
      counts: {LV: 1, MV: 0, HV: 0, MC: 0, UNKNOWN: 1}},
    summary: {selected_tracks: 3, total_tracks: 3, motor_vehicle_tracks: 2, other_tracks: 1,
      reviewed_tracks: 1, unreviewed_tracks: 2, operator_assigned_tracks: 1, unresolved_reviews: 0,
      carry_in_tracks: 0, accepted_frames: 285, rejected_frames: 0, observed_frames: 285, detector_labels: {car: 2, person: 1},
      study_classes: {LV: 0, MV: 1, HV: 0, MC: 0}},
  }
}

test('prepared Review playback opens while exploratory classification runs and Results waits for completion', async (t) => {
  const h = mountParent({ dashboard: true, imported: true, recordingReport: true, bootstrap: {emptyStudies: true},
    initialRunStatus: {state: 'draining', recording_completion: {review: 'preparing', classification: 'pending'}} })
  t.after(h.unmount)
  await h.flush()
  assert.match(h.content(), /Preparing track overlays/)
  assert.equal(h.trajectory, null)
  assert.equal(h.cohorts.length, 0)

  h.completeRun({state: 'draining', recording_completion: {review: 'ready', classification: 'pending'}})
  await h.flush()
  assert.match(h.content(), /Running exploratory vehicle classification/)
  assert.equal(h.trajectory.run.run_id, RUN)
  assert.equal(h.trajectory.jump.sourceTrackId, 2)
  assert.equal(h.props.queue.selected_track_id, TRACK1)
  const {run: playbackRun, jump} = h.trajectory
  h.completeRun({state: 'draining', recording_completion: {review: 'ready', classification: 'pending'}})
  await h.flush()
  assert.equal(h.trajectory.run, playbackRun)
  assert.equal(h.trajectory.jump, jump)
  assert.equal(h.cohorts.length, 1)
  assert.equal(h.props.reportAction.disabled, true)
  h.click('Reports'); await h.flush()
  assert.match(h.content(), /Recording reports will be available after processing finishes/)
  assert.equal(h.recordingReportRequests.length, 0)
  h.click('Results'); await h.flush()
  assert.match(h.content(), /Results will appear when exploratory vehicle classification finishes/)
  assert.equal(h.recordingReportRequests.length, 0)

  h.completeRun({recording_completion: {review: 'ready', classification: 'exploratory'}})
  await h.flush()
  assert.equal(h.recordingReportRequests.length, 1)
  h.recordingReportRequests[0].resolve(recordingPreviewFixture()); await h.flush()
  assert.match(h.content(), /Exploratory/)
})

test('choosing playback during initial track loading keeps the current video position', async (t) => {
  const h = mountParent({ dashboard: true, imported: true, bootstrap: {emptyStudies: true},
    initialRunStatus: {recording_completion: {review: 'ready', classification: 'exploratory'}} })
  t.after(h.unmount)
  h.headMode('deferred'); await h.flush()
  assert.equal(h.trajectory.jump, null)
  h.click('Recording playback')
  h.deferredHeads[0].resolve(head(TRACK1)); await h.flush()
  assert.equal(h.props.review.target.track_id, TRACK1)
  assert.equal(h.trajectory.jump, null)
})

test('imported recording results load on drain and Reports exports the observed preview with exact range identity', async (t) => {
  const h = mountParent({ dashboard: true, imported: true, recordingReport: true, bootstrap: {emptyStudies: true},
    initialRunStatus: {state: 'draining', drain_state: 'pending', journal_pending: 2} })
  t.after(h.unmount)
  await h.flush()
  h.click('Results')
  assert.match(h.content(), /Results will appear after recording analysis finishes saving/)
  assert.equal(h.recordingReportRequests.length, 0)

  h.completeRun()
  await h.flush()
  assert.match(h.content(), /Loading recording results/)
  const wholePath = `/api/prototype/runs/${RUN}/recording-report?facts_mode=observed_v1`
  const fixture = recordingPreviewFixture()
  const results = h.recordingReportRequests[0]
  assert.equal(results.path, wholePath)
  assert.equal(results.options.method, undefined)
  results.resolve(fixture)
  await h.flush()
  assert.match(h.content(), /Road recording/)
  assert.match(h.content(), /Motor-vehicle-labeled tracks2/)
  assert.match(h.content(), /Car2 100%/)
  assert.match(h.content(), /Observed snapshot cccccccccccc/)
  assert.match(h.content(), /Results snapshot eeeeeeeeeeee/)
  assert.match(h.content(), /Automatic vehicle classification · model estimate/)
  const [pilot] = h.elements((node) => node.props['aria-label'] === 'Automatic vehicle class counts')
  const [operatorClasses] = h.elements((node) => node.props['aria-label'] === 'Current operator study classes')
  assert.equal(text(pilot), 'LV Light vehicle1 50%MV Medium vehicle0 0%HV Heavy vehicle0 0%MC Motorcycle0 0%UNKNOWN No class1 50%')
  assert.equal(text(operatorClasses), 'LV Light vehicle0 0%MV Medium vehicle1 100%HV Heavy vehicle0 0%MC Motorcycle0 0%')
  assert.equal(h.studyWrites.length, 0)
  assert.equal(h.evaluations.length, 0)

  h.click('Export these results')
  await h.flush()
  const report = h.recordingReportRequests[1]
  assert.equal(report.path, wholePath)
  const saved = {run_id: RUN, job_id: TRACK1, state: 'completed', start_us: 0, end_us: fixture.scope.end_us,
    facts_mode: fixture.facts_mode, expected_facts_sha256: fixture.facts_sha256, observed_facts_sha256: fixture.observed_facts_sha256,
    expected_results_sha256: fixture.results_sha256, results_sha256: fixture.results_sha256,
    files: [{name: 'recording_summary.csv', sha256: HASH, bytes: 500}]}
  report.resolve({...fixture, jobs: [saved]})
  await h.flush()
  assert.match(h.content(), /Motor-vehicle-labeled tracks2/)
  assert.match(h.content(), /Observed snapshot cccccccccccc/)
  assert.match(h.content(), /Pinned to the snapshot opened from Results/)
  assert.match(h.content(), /Results snapshot eeeeeeeeeeee/)
  assert.match(h.content(), /Automatic vehicle classification · model estimate/)
  assert.equal(h.elements((node) => node.type === 'a' && text(node) === 'Go to matching saved report')[0].props.href, `#recording-report-job-${TRACK1}`)
  assert.equal(h.elements((node) => node.type === 'a' && text(node) === 'Download summary CSV').length, 1)
  assert.equal(h.recordingReportRequests.length, 2, 'Entering either view only reads the recording')
  h.click('Choose another range')
  h.recordingReportRequests[2].resolve({...fixture, jobs: [saved]})
  await h.flush()
  h.invoke(h.field('Use a custom elapsed range').props.onChange, {target: {checked: true}})
  h.change('Start (seconds)', '1')
  h.change('End, exclusive (seconds)', '8')
  h.click('Preview range')
  const trim = h.recordingReportRequests[3]
  assert.equal(trim.path, `${wholePath}&start_us=1000000&end_us=8000000`)
  const trimHash = 'f'.repeat(64)
  const trimResults = '9'.repeat(64)
  trim.resolve({...fixture, facts_sha256: trimHash, observed_facts_sha256: 'd'.repeat(64), results_sha256: trimResults,
    automatic_classification: {state: 'unavailable'},
    scope: {start_us: 1_000_000, end_us: 8_000_000, whole: false, partial: true},
    summary: {...fixture.summary, observed_frames: 0, selected_tracks: 0, motor_vehicle_tracks: 0, other_tracks: 0,
      reviewed_tracks: 0, unreviewed_tracks: 0, operator_assigned_tracks: 0, detector_labels: {},
      study_classes: {LV: 0, MV: 0, HV: 0, MC: 0}}})
  await h.flush()
  assert.match(h.content(), /Observed snapshot dddddddddddd/)
  assert.match(h.content(), /Track counts are unavailable/)
  assert.match(h.content(), /Automatic class results are unavailable for this recording/)
  h.click('Generate PDF, Excel and CSV')
  const exportRequest = h.recordingReportRequests[4]
  assert.equal(exportRequest.path, `/api/prototype/runs/${RUN}/recording-report/jobs`)
  assert.equal(exportRequest.options.method, 'POST')
  assert.deepEqual(copy(exportRequest.options.body), {start_us: 1_000_000, end_us: 8_000_000,
    operation_id: exportRequest.options.body.operation_id, facts_mode: 'observed_v1', expected_facts_sha256: trimHash,
    expected_results_sha256: trimResults, measurements: null})
  exportRequest.resolve({job: {run_id: RUN, job_id: exportRequest.options.body.operation_id, state: 'completed',
    start_us: 1_000_000, end_us: 8_000_000, facts_mode: 'observed_v1', expected_facts_sha256: trimHash,
    observed_facts_sha256: 'd'.repeat(64), expected_results_sha256: trimResults, results_sha256: trimResults,
    files: [{name: 'report.pdf', sha256: HASH, bytes: 500}]}})
  await h.flush()
  assert.match(h.content(), /Report ready/)
  assert.equal(h.elements((node) => node.type === 'a' && text(node) === 'Download PDF').length, 1)
  h.click('Results')
  h.recordingReportRequests[5].resolve({...fixture, results_sha256: 'f'.repeat(64), automatic_classification: {state: 'unavailable'}})
  await h.flush()
  assert.match(h.content(), /Automatic class results are unavailable for this recording/)
  assert.match(h.content(), /Motor-vehicle-labeled tracks2/)
  assert.equal(h.elements((node) => node.props['aria-label'] === 'Automatic vehicle class counts').length, 0)
  assert.deepEqual(h.violations, [])
})

test('recording export rejects unverified or changed snapshots and retries an unknown write with the original digest', async (t) => {
  const h = mountParent({dashboard: true, imported: true, recordingReport: true, bootstrap: {emptyStudies: true}})
  t.after(h.unmount)
  await h.flush()
  const requests = h.recordingReportRequests
  const fixture = recordingPreviewFixture()
  const changed = {...fixture, results_sha256: 'f'.repeat(64), automatic_classification: {state: 'unavailable'}}
  const controls = (label) => h.elements((node) => node.type === 'button' && text(node) === label)
  h.click('Results')
  requests[0].resolve({...fixture, automatic_classification: {...fixture.automatic_classification,
    counts: {...fixture.automatic_classification.counts, UNKNOWN: 0}}})
  await h.flush()
  assert.match(h.content(), /Motor-vehicle-labeled tracks2/)
  assert.match(h.content(), /The automatic class results could not be verified/)
  assert.equal(controls('Export these results').length, 0)

  h.click('Refresh recording results')
  requests[1].resolve(fixture)
  await h.flush()
  h.click('Export these results')
  requests[2].resolve(changed)
  await h.flush()
  assert.match(h.content(), /The results for this export changed/)
  assert.equal(controls('Generate PDF, Excel and CSV')[0].props.disabled, true)
  assert.equal(requests.filter(({options}) => options.method === 'POST').length, 0)
  assert.doesNotMatch(h.content(), /Results snapshot ffffffffffff/)

  h.click('Refresh report preview')
  requests[3].resolve(changed)
  await h.flush()
  assert.match(h.content(), /Results snapshot ffffffffffff/)
  h.click('Generate PDF, Excel and CSV')
  const first = requests[4]
  assert.equal(first.options.body.expected_results_sha256, changed.results_sha256)
  assert.equal(first.options.body.expected_facts_sha256, changed.facts_sha256)
  first.reject(new h.prototype.PrototypeApiError('Lost acknowledgement', null, 'test_lost_reply', 'unknown'))
  await h.flush()
  assert.match(h.content(), /The report request could not be confirmed/)
  h.checkRecordingReport()
  assert.equal(requests[5].path, `${first.path}/${first.options.body.operation_id}`)
  requests[5].reject(new h.prototype.PrototypeApiError('No job', 404, 'recording_report_job_not_found', 'rejected'))
  await h.flush()
  assert.match(h.content(), /No saved job was found for this request/)
  h.click('Retry same request')
  assert.deepEqual(copy(requests[6].options.body), copy(first.options.body))
  requests[6].resolve({job: {run_id: RUN, job_id: first.options.body.operation_id, state: 'failed', start_us: null, end_us: null,
    facts_mode: 'observed_v1', expected_facts_sha256: changed.facts_sha256, expected_results_sha256: changed.results_sha256,
    error: 'recording_report_results_changed', files: []}})
  await h.flush()
  assert.match(h.content(), /The recording results or pilot classification changed/)
  assert.equal(controls('Generate PDF, Excel and CSV')[0].props.disabled, true)
  assert.equal(h.elements((node) => node.type === 'a' && text(node) === 'Download summary CSV').length, 0)
  assert.equal(controls('Refresh report preview').length, 1)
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

test('failed frozen refresh retains the last verified result but blocks a new export until exact evaluation succeeds', async (t) => {
  const h = mountParent({ dashboard: true }); t.after(h.unmount); await ready(h)
  h.click('Results'); await h.flush(); h.change('Saved study for this run', STUDY); await h.flush()
  h.click('Load confirmed results'); await h.flush()
  assert.match(h.content(), /2 vehicle passages/)
  h.failEvaluationOnce()
  h.click('Load confirmed results'); await h.flush()
  assert.match(h.content(), /Results unavailable.*last verified results.*2 vehicle passages/)
  h.click('Reports'); await h.flush()
  const generate = () => h.elements((node) => node.type === 'button' && text(node) === 'Generate PDF / Excel / CSV')[0]
  assert.equal(generate().props.disabled, true)
  h.click('Results'); await h.flush(); h.click('Retry loading confirmed results'); await h.flush()
  assert.doesNotMatch(h.content(), /Results unavailable/)
  assert.deepEqual(h.evaluations.map(({ document }) => [document.study_id, document.revision,
    document.prototype_profile.run_id, document.prototype_profile.expected_review_selection_sha256]),
  Array.from({ length: 3 }, () => [STUDY, 1, RUN, 'e'.repeat(64)]))
  h.click('Reports'); await h.flush(); assert.equal(generate().props.disabled, false)
  assert.equal(h.studyWrites.length, 0)
  assert.equal(h.packageWrites.length, 0)
})

test('an unavailable restored selection can be cleared without changing saved data', async (t) => {
  const h=mountParent({dashboard:true,failRunInitially:true}); t.after(h.unmount); await h.flush()
  h.click('Clear unavailable selection');await h.flush()
  assert.doesNotMatch(h.content(),/Run status unavailable/)
  h.click('Recordings')
  assert.equal(h.props.activeView,'recordings')
  assert.equal(h.assignments.length,0)
  assert.equal(h.fileStarts.length,0)
})

test('a restored run status failure can be retried in Review without a second status fetch or a write', async (t) => {
  const h = mountParent({ dashboard: true, failRunInitially: true }); t.after(h.unmount); await h.flush()
  assert.match(h.content(), /Run status unavailable: Run storage temporarily unavailable/)
  assert.equal(h.cohorts.length, 0)
  h.click('Retry selected run status'); await h.flush()
  assert.deepEqual(h.runReads.map(({ id }) => id), [RUN, RUN])
  assert.doesNotMatch(h.content(), /Run status unavailable/)
  assert.equal(h.props.queue.items.length, 2)
  assert.equal(h.fileStarts.length, 0)
  assert.equal(h.assignments.length, 0)
})

test('export status retry reads the exact submitted job, revision and digest without repeating creation', async (t) => {
  const h = mountParent({ dashboard: true }); t.after(h.unmount); await ready(h)
  h.click('Results'); await h.flush(); h.change('Saved study for this run', STUDY); await h.flush()
  h.click('Load confirmed results'); await h.flush(); h.click('Reports'); await h.flush()
  h.click('Generate PDF / Excel / CSV'); await h.flush()
  const submitted = h.packageWrites[0], revision = submitted.document.revision
  const job = { job_id: submitted.jobId, package_id: submitted.jobId, study_id: STUDY,
    revision, input_sha256: HASH, state: 'queued', manifest: null, error: null }
  submitted.resolve(job); await h.flush()
  assert.equal(h.jobReads.length, 1)
  h.jobReads[0].reject(new Error('Temporary status read failure')); await h.flush()
  assert.match(h.content(), /Export status unavailable: Temporary status read failure/)
  h.click('Retry export status'); await h.flush()
  assert.equal(h.jobReads.length, 2)
  const retry = h.jobReads[1]
  assert.equal(retry.studyId, STUDY)
  assert.equal(retry.jobId, submitted.jobId)
  assert.equal(retry.expected.revision, revision)
  assert.equal(retry.expected.inputSha256, HASH)
  retry.resolve({ ...job, state: 'failed', error: 'Demonstration job ended' }); await h.flush()
  assert.match(h.content(), /Export failed.*Demonstration job ended/)
  assert.doesNotMatch(h.content(), /Export status unavailable/)
  assert.equal(h.packageWrites.length, 1)
  assert.equal(h.studyWrites.length, 0)
})
