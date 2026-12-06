// Actual studio adapter + existing transport/DTO validators; only HTTP is inert.
import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { createHash } from 'node:crypto'
import vm from 'node:vm'

const ts = createRequire(import.meta.url)('typescript')
const compile = (name) => {
  const result = ts.transpileModule(readFileSync(new URL(`../src/${name}`, import.meta.url), 'utf8'), {
    reportDiagnostics: true, compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  })
  assert.equal(result.diagnostics?.filter((d) => d.category === ts.DiagnosticCategory.Error).length, 0)
  return result.outputText
}
const prototypeCode = compile('prototypeApi.ts'), studioCode = compile('reviewStudioApi.ts')
const id = (n) => `00000000-0000-0000-0000-${String(n).padStart(12, '0')}`
const runId = id(1), trackId = id(4)
const clone = (value) => JSON.parse(JSON.stringify(value))
const digest = (value) => createHash('sha256').update(JSON.stringify(Object.fromEntries(Object.entries(value).sort(([a], [b]) => a.localeCompare(b))))).digest('hex')
const identity = () => ({ track_id: trackId, camera_id: id(2), session_id: id(3), source_track_id: 7, detector_model_id: id(5) })
function request(overrides = {}) {
  return { schema_version: 1, operation_id: id(6), expected_revision: 2, target_identity_sha256: digest(identity()),
    study_class: 'MV', actor: '  Synthetic declared operator  ', entry_origin: 'operator_entry', reason: '  Literal test explanation  ', ...overrides }
}
const normalized = (value) => ({ ...value, actor: value.actor.trim(), reason: value.reason.trim() })
function ack(input = request(), overrides = {}) {
  const intended = normalized(input)
  return { review: { schema_version: 1, operation_id: input.operation_id, track_id: trackId,
    review_revision: input.expected_revision + 1, canonical_request_sha256: digest({ track_id: trackId, ...intended }),
    target_identity: identity(), target_identity_sha256: input.target_identity_sha256,
    study_class: input.study_class, status: input.study_class === null ? 'unresolved' : 'assigned',
    actor: intended.actor, entry_origin: input.entry_origin, reason: intended.reason,
    recorded_at: '2026-11-17T08:00:00.000000Z', observed_label: 'car', test_only: true, field_accepted: false },
    reattached: false, head_revision: input.expected_revision + 1, ...overrides }
}
function history(value) {
  return { target: { ...identity(), target_identity_sha256: value.review.target_identity_sha256, observed_label: 'car' },
    current_review: clone(value.review), head_revision: value.review.review_revision, items: [clone(value.review)], next_before_revision: null }
}
function summary() {
  // Three tracks: A currentLV/repeated2crossings; B savedUNKNOWN/1crossing;
  // C no head/1crossing. Reviewed heads2 are NOT nonnull classes1.
  return { schema_version: 1, run_id: runId, session_id: id(3), run_manifest_sha256: 'a'.repeat(64),
    review_basis: 'current_operator_heads', total_tracks: 3, reviewed_tracks: 2, unreviewed_tracks: 1,
    crossings: 4, turns: 3, left: 1, through: 1, right: 1,
    crossing_classes: { LV: 2, MV: 0, HV: 0, MC: 0, UNKNOWN: 2 } }
}
function client(payload, { status = 200, failure = null, ownerDashboard = false } = {}) {
  const calls = [], timers = new Map(); let timer = 1
  const window = { location: { origin: ownerDashboard ? 'http://127.0.0.1:8000' : 'http://127.0.0.1:18086' },
    setTimeout(fn, delay) { const n = timer++; timers.set(n, { fn, delay }); return n }, clearTimeout(n) { timers.delete(n) } }
  const fetch = async (url, options) => {
    calls.push({ url: String(url), options })
    if (failure) throw failure
    return { ok: status >= 200 && status < 300, status, json: async () => clone(payload) }
  }
  function evaluate(code, dependencies = {}) {
    const module = { exports: {} }
    const context = vm.createContext({ module, exports: module.exports, URL, URLSearchParams, AbortController,
      DOMException, Error, TextEncoder, window, fetch,
      ...(ownerDashboard ? { document: { querySelector: () => ({ getAttribute: () => '1' }) } } : {}),
      require(name) { assert.ok(Object.hasOwn(dependencies, name), `Unexpected module ${name}`); return dependencies[name] } })
    vm.runInContext(code, context, { filename: 'actual-review-studio-module.js' })
    return module.exports
  }
  const original = evaluate(prototypeCode)
  const studio = evaluate(studioCode, { './prototypeApi': original })
  return { ...studio, calls, timers, api: original.api, PrototypeApiError: original.PrototypeApiError }
}

test('recording completion is optional and carries only recognized statuses on a drained import', async () => {
  const clock = '2026-11-17T08:00:00.000000Z', sha = 'a'.repeat(64)
  const run = {run_id: runId, session_id: id(3), camera_id: id(2), input_id: `import-${'a'.repeat(32)}`,
    input_sha256: sha, model_id: id(5), model_sha256: sha, config_sha256: sha, run_manifest_sha256: sha,
    origin: clock, observed_start: clock, observed_end: clock, origin_kind: 'test', source_epoch: null,
    error_code: null, journal_pending: 0, time_base_num: null, time_base_den: null, first_pts: null,
    processed_frames: 1, accepted_frames: 1, rejected_frames: 0, persisted_tracks: 1,
    persisted_passages: 0, persisted_turns: 0, state: 'draining', drain_state: 'drained',
    retention: null, test_only: true, field_accepted: false}
  const completion = {review: 'ready', classification: 'pending'}
  assert.equal((await client({run}).api.run(runId)).recording_completion, undefined)
  const preparing = client({run: {...run, recording_completion: completion}})
  assert.deepEqual(clone((await preparing.api.run(runId)).recording_completion), completion)
  for(const item of [{...run, recording_completion: {review: 'forged', classification: 'pending'}},
    {...run, recording_completion: {review: 'ready', classification: 'validated'}},
    {...run, state: 'running', recording_completion: completion},
    {...run, drain_state: 'pending', recording_completion: completion}]){
    await assert.rejects(client({run: item}).api.run(runId), {code: 'prototype_response_unconfirmed'})
  }
})

test('owner recording import sends unmodified bytes to the same origin and validates the input receipt', async () => {
  const file = new File(['synthetic media bytes'], 'Road #2.mp4', { type: 'video/mp4' })
  const input = { input_id: `import-${'a'.repeat(32)}`, input_sha256: 'a'.repeat(64), label: 'Road #2.mp4',
    model_id: id(5), model_sha256: 'b'.repeat(64), config_sha256: 'c'.repeat(64),
    origin: '2026-11-17T08:00:00.000000Z', origin_kind: 'test', frame_limit: null }
  const owner = client({ input }, { status: 201, ownerDashboard: true })
  assert.deepEqual(clone(await owner.api.importRecording(file)), input)
  assert.equal(owner.calls.length, 1)
  const [{ url, options }] = owner.calls
  assert.equal(url, 'http://127.0.0.1:8000/api/prototype/inputs')
  assert.equal(options.body, file)
  assert.equal(options.headers['Content-Type'], 'video/mp4')
  assert.equal(options.headers['X-Recording-Name'], 'Road%20%232.mp4')
  assert.equal(options.redirect, 'error')
  assert.equal(owner.timers.size, 0)

  const legacy = client({ input })
  await assert.rejects(legacy.api.importRecording(file), (error) => error.writeOutcome === 'not_sent')
  assert.equal(legacy.calls.length, 0)
  for (const overrides of [{ input_sha256: 'invalid' }, { input_id: 'import-recorder-archive' },
    { origin_kind: 'recorded' }, { config_sha256: null }]) {
    const invalid = client({ input: { ...input, ...overrides } }, { ownerDashboard: true })
    await assert.rejects(invalid.api.importRecording(file), (error) => error.writeOutcome === 'unknown')
  }
})

test('frozen recorded reports use the shortened run binding and reserve unavailable coverage for canonical imports', async () => {
  const inputId = `import-${'a'.repeat(32)}`
  const manifest = 'a'.repeat(64)
  const profile = { version: 1, profile: 'review_assisted_prototype', run_id: runId,
    run_manifest_sha256: manifest, expected_review_selection_sha256: null }
  const study = { study_id: id(8), revision: 1, prototype_profile: profile,
    source_selection: { camera_ids: [id(2)], start: '2000-01-01T00:00:00Z', end: '2000-01-01T00:00:30Z' } }
  const binding = { version: 1, run_id: runId, camera_id: id(2), session_id: id(3),
    run_manifest_sha256: manifest, final_status_sha256: 'b'.repeat(64), input_id: inputId,
    input_sha256: 'c'.repeat(64), model_id: id(5), model_sha256: 'd'.repeat(64), config_sha256: 'e'.repeat(64),
    origin: '2000-01-01T00:00:00Z', origin_kind: 'test', source_epoch: 'recording',
    first_pts: 0, time_base_num: 1, time_base_den: 30, observed_start: null, observed_end: null,
    processed_frames: 1, accepted_frames: 1, rejected_frames: 0, persisted_passages: 0, persisted_turns: 0,
    state: 'completed', drain_state: 'drained', retention: null, test_only: true, field_accepted: false }
  const unconfigured = { coverage_state: 'unconfigured', passages: null, turning_occurrences: null,
    class_counts: { LV: null, MV: null, HV: null, MC: null, UNKNOWN: null }, selected_tracks: 2, reviewed_tracks: 1 }
  const evaluation = { schema_version: 1, report_type: 'prototype_evaluation', study_id: study.study_id, revision: study.revision,
    input_sha256: 'a'.repeat(64), state: 'prototype_draft', field_acceptance: false, snapshot: {},
    review_selection_sha256: 'f'.repeat(64), narrative_sha256: 'f'.repeat(64), profile, run: binding,
    summary: unconfigured, tables: [], turning_diagram_svg: '', limitations: [], blockers: [] }
  const imported = client({ evaluation })
  assert.deepEqual(clone((await imported.api.evaluate(study, undefined, binding)).summary), unconfigured)
  const impossibleTrackCount = client({ evaluation: { ...evaluation, summary: { ...unconfigured, reviewed_tracks: 3 } } })
  await assert.rejects(impossibleTrackCount.api.evaluate(study), (error) => error.writeOutcome === 'unknown')
  const movedBinding = client({ evaluation: { ...evaluation, run: { ...binding, run_manifest_sha256: 'c'.repeat(64) } } })
  await assert.rejects(movedBinding.api.evaluate(study), (error) => error.writeOutcome === 'unknown')
  const configured = { passages: 2, turning_occurrences: 1, class_counts: { LV: 1, MV: 0, HV: 0, MC: 0, UNKNOWN: 1 } }
  const configuredRun = { ...binding, input_id: 'import-recorder-archive' }
  const configuredEvaluation = { ...evaluation, run: configuredRun, summary: configured }
  const alias = client({ evaluation: configuredEvaluation })
  assert.deepEqual(clone((await alias.api.evaluate(study, undefined, configuredRun)).summary), configured)

  const mismatches = [
    { run: { ...configuredRun, run_id: id(9) } },
    { run: { ...configuredRun, run_manifest_sha256: 'c'.repeat(64) } },
    { run: { ...configuredRun, camera_id: id(9) } },
    { run: { ...configuredRun, session_id: id(9) } },
    { run: { ...configuredRun, input_id: 'another-configured-file' } },
    { run: { ...configuredRun, input_sha256: 'd'.repeat(64) } },
    { run: { ...configuredRun, version: 2 } },
    { live_source: {} },
    { profile: { ...profile, run_manifest_sha256: 'c'.repeat(64) } },
    { profile: { ...profile, expected_review_selection_sha256: 'f'.repeat(64) } },
  ]
  for (const mismatch of mismatches) {
    const invalid = client({ evaluation: { ...configuredEvaluation, ...mismatch } })
    await assert.rejects(invalid.api.evaluate(study, undefined, configuredRun), { code: 'prototype_response_unconfirmed' })
  }
  await assert.rejects(alias.api.evaluate({ ...study, source_selection: { ...study.source_selection, camera_ids: [id(2), id(9)] } }),
    { code: 'prototype_response_unconfirmed' })
})

test('only-recording catalog mode binds the declared recording to its sole entry', async () => {
  const input = { input_id: 'recorded-test', input_sha256: 'a'.repeat(64), label: 'Recording',
    model_id: id(5), model_sha256: 'b'.repeat(64), origin: '2026-11-17T08:00:00.000000Z',
    origin_kind: 'test', frame_limit: null }
  const base = { schema_version: 1, config_sha256: 'c'.repeat(64), timezone: 'UTC', inputs: [input] }
  assert.deepEqual(clone(await client(base).api.catalog()), base)
  const marked = { ...base, only_recording: input.input_id }
  assert.deepEqual(clone(await client(marked).api.catalog()), marked)
  for (const malformed of [{ ...marked, only_recording: 'other' }, { ...marked, inputs: [] },
    { ...marked, inputs: [input, { ...input, input_id: 'other' }] }]) {
    await assert.rejects(client(malformed).api.catalog(), (error) => error.code === 'prototype_response_unconfirmed')
  }
})

test('package job recovery confirms the requested revision and known digest before returning a completed manifest', async () => {
  const studyId = id(8), jobId = id(9), inputSha256 = 'a'.repeat(64), revision = 2
  const manifest = { schema_version: 2, report_type: 'review_assisted_prototype', study_id: studyId, revision,
    input_sha256: inputSha256, package_id: jobId, files: [{ name: 'report.pdf' }], prototype_outputs: {} }
  const job = { study_id: studyId, job_id: jobId, package_id: jobId, revision, input_sha256: inputSha256,
    state: 'completed', manifest, error: null }
  const c = client({ job })
  assert.deepEqual(clone(await c.api.job(studyId, jobId)), job)
  assert.deepEqual(clone(await c.api.job(studyId, jobId, undefined, { revision })), job)
  assert.deepEqual(clone(await c.api.job(studyId, jobId, undefined, { revision, inputSha256 })), job)
  await assert.rejects(c.api.job(studyId, jobId, undefined, { revision: 1, inputSha256 }),
    { code: 'prototype_response_unconfirmed' })
  await assert.rejects(c.api.job(studyId, jobId, undefined, { revision, inputSha256: 'b'.repeat(64) }),
    { code: 'prototype_response_unconfirmed' })
})

test('complete normalized intended acknowledgement is required and original draft/request is not mutated', async () => {
  const input = request(), before = clone(input), response = ack(input), c = client(response)
  const saved = await c.saveReview(runId, trackId, input)
  assert.deepEqual(clone(saved), response); assert.deepEqual(input, before)
  assert.equal(c.calls.length, 1)
  const { url, options } = c.calls[0]
  assert.equal(url, `http://127.0.0.1:18086/api/prototype/tracks/${trackId}/reviews?run_id=${runId}`)
  assert.equal(options.method, 'POST'); assert.equal(options.credentials, 'same-origin')
  assert.equal(options.cache, 'no-store'); assert.deepEqual(normalized(JSON.parse(options.body)), normalized(input))
  assert.equal(c.timers.size, 0)
})

test('explicit UNKNOWN and exact automated attribution are valid acknowledgements, not absent review heads', async () => {
  const input = request({ study_class: null, actor: 'Automated prototype walkthrough', entry_origin: 'automated_walkthrough' })
  const c = client(ack(input)), saved = await c.saveReview(runId, trackId, input)
  assert.equal(saved.review.study_class, null); assert.equal(saved.review.status, 'unresolved')
  assert.equal(saved.review.actor, input.actor); assert.equal(saved.review.entry_origin, input.entry_origin)
  assert.equal(saved.review.review_revision, 3); assert.equal(c.reconcileReviewHead(saved, input, history(saved)), 'current')
})

test('wrong intent or revision/head acknowledgement is rejected without an automatic retry', async () => {
  const mutations = [
    (a) => { a.review.study_class = 'LV' }, (a) => { a.review.actor = 'Another declared actor' },
    (a) => { a.review.reason = 'Different reason' }, (a) => { a.review.entry_origin = 'synthetic_fixture' },
    (a) => { a.review.operation_id = id(99) }, (a) => { a.review.track_id = id(99); a.review.target_identity.track_id = id(99) },
    (a) => { a.review.target_identity_sha256 = '0'.repeat(64) },
    (a) => { a.review.review_revision = 4; a.head_revision = 4 },
    (a) => { a.head_revision = 4 }, (a) => { a.reattached = true; a.head_revision = 2 },
    (a) => { a.review.schema_version = 2 }, (a) => { a.review.field_accepted = true },
    (a) => { a.review.test_only = false }, (a) => { a.review.status = 'unresolved' },
    (a) => { a.head_revision = Number.MAX_SAFE_INTEGER + 1 },
  ]
  for (const mutate of mutations) {
    const response = ack(); mutate(response); const c = client(response)
    await assert.rejects(c.saveReview(runId, trackId, request()))
    assert.equal(c.calls.length, 1); assert.equal(c.timers.size, 0)
  }
})

test('invalid unsent intent does not dispatch, and transport uncertainty preserves the caller operation', async () => {
  for (const changes of [{ study_class: 'UNKNOWN' }, { actor: '' }, { reason: '' }, { expected_revision: -1 },
    { expected_revision: Number.MAX_SAFE_INTEGER + 1 }, { entry_origin: 'automated_walkthrough', actor: 'Not the automated actor' }]) {
    const c = client(ack())
    await assert.rejects(c.saveReview(runId, trackId, request(changes)))
    assert.equal(c.calls.length, 0)
  }
  const input = request(), before = clone(input), c = client(null, { failure: new Error('inert lost response') })
  await assert.rejects(c.saveReview(runId, trackId, input), (error) => error instanceof c.PrototypeApiError && error.writeOutcome === 'unknown')
  assert.deepEqual(input, before); assert.equal(c.calls.length, 1)
  assert.equal(JSON.parse(c.calls[0].options.body).operation_id, input.operation_id)
})

test('current versus superseded head reconciliation is pure and historical reattachment cannot imply advance', () => {
  const input = request(), a = ack(input), c = client(null)
  assert.equal(c.reconcileReviewHead(a, input, history(a)), 'current')
  const historical = ack(input, { reattached: true, head_revision: 4 })
  const newer = history(historical)
  newer.head_revision = 4; newer.current_review.operation_id = id(7); newer.current_review.review_revision = 4
  newer.current_review.study_class = 'HV'; newer.items.unshift(clone(newer.current_review))
  assert.equal(c.reconcileReviewHead(historical, input, newer), 'superseded')
  for (const mutate of [
    (h) => { h.target.camera_id = id(99) }, (h) => { h.target.target_identity_sha256 = '0'.repeat(64) },
    (h) => { h.current_review = null }, (h) => { h.head_revision = 2 },
    (h) => { h.current_review.operation_id = id(99) },
  ]) {
    const changed = history(a); mutate(changed)
    assert.throws(() => c.reconcileReviewHead(a, input, changed))
  }
  assert.equal(c.calls.length, 0)
})

test('summary uses all-cohort track/review grain and separate crossing/turn reconciliations', async () => {
  const expected = summary(), c = client(expected), value = await c.reviewSummary(runId)
  assert.deepEqual(clone(value), expected)
  assert.equal(value.reviewed_tracks, 2); assert.equal(value.crossing_classes.UNKNOWN, 2)
  assert.equal(value.crossing_classes.LV, 2); assert.equal(value.total_tracks, 3)
  assert.equal(c.calls[0].url, `http://127.0.0.1:18086/api/prototype/runs/${runId}/review-summary`)
  assert.equal(c.calls[0].options.method, 'GET'); assert.equal(c.calls[0].options.body, undefined)
  for (const mutate of [
    (s) => { s.run_id = id(99) }, (s) => { s.session_id = 'invalid' },
    (s) => { s.run_manifest_sha256 = 'invalid' }, (s) => { s.review_basis = 'model_predictions' },
    (s) => { s.reviewed_tracks = 1 }, (s) => { s.crossing_classes.UNKNOWN = 1 },
    (s) => { delete s.crossing_classes.MC }, (s) => { s.turns = 4 },
    (s) => { s.total_tracks = Number.MAX_SAFE_INTEGER + 1 }, (s) => { s.crossings = null },
  ]) { const bad = summary(); mutate(bad); await assert.rejects(client(bad).reviewSummary(runId)) }
  await assert.rejects(client({ detail: { code: 'run_storage_unavailable' } }, { status: 503 }).reviewSummary(runId))
})

test('recording URL contains only canonical same-origin run identity and no filesystem path or source fallback', () => {
  const run = { run_id: runId, state: 'completed', drain_state: 'drained', journal_pending: 0 }
  const c = client(null)
  assert.equal(c.recordingUrl(run), `/api/prototype/runs/${runId}/recording`)
  assert.throws(() => c.recordingUrl({ ...run, run_id: '../not-a-run' }))
  assert.equal(c.calls.length, 0)
})
