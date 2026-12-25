import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import test from 'node:test'
import vm from 'node:vm'
import { uiModules } from './uiModules.mjs'

const ts = createRequire(import.meta.url)('typescript')
const path = new URL('../src/RecordingReportPanel.tsx', import.meta.url)
const source = readFileSync(path, 'utf8') + '\nexport const testContract = { decodePreview, decodeJob, canPinResults, readIntent, measurementConfig, parseSeconds };'
const compiled = ts.transpileModule(source, {
  fileName: 'RecordingReportPanel.tsx',
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
})
const module = { exports: {} }
const isUuid = (value) => typeof value === 'string' && /^[0-9a-f-]{36}$/.test(value)
const isObject = (value) => value !== null && typeof value === 'object' && !Array.isArray(value)
let retainedIntent = null
const ui = uiModules({})
vm.runInNewContext(compiled.outputText, {
  exports: module.exports,
  sessionStorage: {getItem: () => retainedIntent},
  require(name) {
    if (name === './prototypeApi') return { isObject, isUuid }
    if (Object.hasOwn(ui, name)) return ui[name]
    if (['react', 'react/jsx-runtime', './reviewStudioApi', './RecordingReportPanel.css'].includes(name)) return {}
    throw new Error('Unexpected import ' + name)
  },
})
const { decodePreview, decodeJob, canPinResults, readIntent, measurementConfig, parseSeconds } = module.exports.testContract
const run = '11111111-1111-4111-8111-111111111111'
const job = '22222222-2222-4222-8222-222222222222'
const hash = 'e'.repeat(64)
const whole = {start_us: null, end_us: null}
const end = 1_561_323_568
const summary = {
  selected_tracks: 1837, total_tracks: 1837, motor_vehicle_tracks: 1568, other_tracks: 269,
  reviewed_tracks: 2, unreviewed_tracks: 1835, operator_assigned_tracks: 0, unresolved_reviews: 1,
  carry_in_tracks: 0, accepted_frames: 46482, rejected_frames: 0, observed_frames: 46482,
  detector_labels: {car:1502, truck:36, bus:30, person:269},
}
const preview = {
  run_id: run, source_label: 'Test recording', facts_mode: 'observed_v1', facts_sha256: hash, observed_facts_sha256: 'a'.repeat(64),
  scope: {start_us:0, end_us:end, whole:true, partial:false}, summary, jobs:[],
}
const queued = {run_id:run, job_id:job, state:'queued', stage:'freeze_tracks', ...whole, files:[], error:null}

test('whole recording depends on its frozen range, digest and reconciled track population', () => {
  const value = decodePreview(preview, run, whole)
  assert.equal(value.scope.end_us, end)
  assert.equal(value.summary.motor_vehicle_tracks, 1568)
  assert.equal(value.facts_sha256, hash)
  assert.throws(() => decodePreview({...preview, facts_mode: undefined}, run, whole))
  assert.throws(() => decodePreview({...preview, observed_facts_sha256: null}, run, whole))
  assert.throws(() => decodePreview({...preview, summary: {...summary, observed_frames: 0}}, run, whole))
  assert.throws(() => decodePreview({...preview, facts_sha256: null}, run, whole))
  assert.throws(() => decodePreview({...preview, scope:{...preview.scope, whole:false}}, run, whole))
  assert.throws(() => decodePreview(preview, run, {start_us:0, end_us:1_544_000}))
  assert.equal(parseSeconds('1.544'), 1_544_000)
  assert.equal(parseSeconds('1561.323568'), end)
  assert.equal(parseSeconds('1.0000001'), null)
})

test('pilot classes require the same observed motor cohort and preserve genuine UNKNOWN', () => {
  const automatic = {state: 'exploratory', model_id: 'pilot-v1', observed_facts_sha256: preview.observed_facts_sha256,
    counts: {LV: 1498, MV: 0, HV: 35, MC: 0, UNKNOWN: 35}}
  const read = (value) => decodePreview({...preview, automatic_classification: value}, run, whole)
  const valid = read(automatic).automatic_classification
  assert.equal(valid.state, 'exploratory')
  assert.equal(valid.model_id, 'pilot-v1')
  assert.equal(valid.policy_id, undefined)
  assert.equal(read({...automatic, policy_id: 'quality_and_temporal_vehicle_crops_v1'})
    .automatic_classification.policy_id, 'quality_and_temporal_vehicle_crops_v1')
  assert.equal(valid.classes.find((row) => row.name === 'UNKNOWN').count, 35)
  assert.equal(valid.classes.find((row) => row.name === 'MV').count, 0)
  assert.equal(decodePreview(preview, run, whole).automatic_classification, null)
  assert.equal(canPinResults(read(automatic)), false, 'Legacy previews lack the results digest')
  const combined = (value) => decodePreview({...preview, results_sha256: hash, automatic_classification: value}, run, whole)
  assert.equal(canPinResults(combined(automatic)), true)
  assert.equal(canPinResults(combined({state: 'unavailable'})), true)
  assert.equal(canPinResults(combined(undefined)), false)
  for (const invalid of [
    {state: 'unavailable', counts: automatic.counts},
    {...automatic, observed_facts_sha256: hash},
    {...automatic, model_id: '  '},
    {...automatic, policy_id: '  '},
    {...automatic, policy_id: false},
    {...automatic, counts: {...automatic.counts, UNKNOWN: -1}},
    {...automatic, counts: {...automatic.counts, UNKNOWN: 34.5}},
    {...automatic, counts: {...automatic.counts, UNKNOWN: 34}},
    {...automatic, counts: {...automatic.counts, OTHER: 0}},
    {...automatic, counts: {LV: 1533, MV: 0, HV: 35, MC: 0}},
  ]) {
    const unavailable = combined(invalid)
    assert.equal(unavailable.automatic_classification.state, 'unverified')
    assert.equal(unavailable.summary.motor_vehicle_tracks, 1568)
    assert.equal('classes' in unavailable.automatic_classification, false)
    assert.equal(canPinResults(unavailable), false)
  }
})

test('client class lists are shown only when every column is accounted for and sums to the motor cohort', () => {
  const automatic = {state: 'exploratory', model_id: 'google/siglip2-base-patch16-256', policy_id: 'zero_shot_track_v2',
    observed_facts_sha256: preview.observed_facts_sha256, counts: {LV: 1498, MV: 0, HV: 35, MC: 0, UNKNOWN: 35}}
  const pickup = {kind: 'awaiting_definition', code: 'PICKUP', label: 'Pickup', count: 98, question_id: 'pickup_class',
    question: 'Is a pickup reported with cars or with light goods vehicles, and does cab type change the answer?'}
  const none = {kind: 'no_capture_class', code: null, label: 'No capture class', count: 35}
  const sevenClass = {scheme: 'itc-7-class-v1-draft', name: 'Seven classes reported for automatic counts', status: 'unverified',
    columns: [{kind: 'code', code: '2', label: 'Cars and taxis', count: 1400},
      {kind: 'code', code: '7', label: 'Articulated, three or more axles', count: 35}, pickup, none]}
  const sixGroup = {scheme: 'itc-6-group-v1-draft', name: 'Six default groups unless otherwise agreed', status: 'unverified',
    columns: [{kind: 'code', code: 'PASSENGER_CARS', label: 'Passenger cars', count: 1400},
      {kind: 'code', code: 'HGV', label: 'Heavy goods vehicles', count: 35}, pickup, none]}
  const block = {taxonomy_version: 'vehicle-capture-classes-v1-draft', taxonomy_sha256: 'b'.repeat(64), total: 1568,
    schemes: [sevenClass, sixGroup]}
  const read = (reporting_schemes, classification = automatic) => decodePreview(
    {...preview, results_sha256: hash, automatic_classification: classification, reporting_schemes}, run, whole)

  assert.equal(read(undefined).reporting_schemes, null)
  const accepted = read(block)
  const lists = accepted.reporting_schemes
  assert.equal(lists.state, 'available')
  assert.equal(lists.taxonomyVersion, 'vehicle-capture-classes-v1-draft')
  assert.equal(lists.taxonomySha256, 'b'.repeat(64))
  assert.equal(lists.total, 1568)
  const sameRealm = (value) => JSON.parse(JSON.stringify(value))
  assert.deepEqual(sameRealm(lists.schemes.map((scheme) => [scheme.scheme, scheme.name, scheme.status])),
    [['itc-7-class-v1-draft', sevenClass.name, 'unverified'], ['itc-6-group-v1-draft', sixGroup.name, 'unverified']])
  assert.deepEqual(sameRealm(lists.schemes[0].codes),
    [{code: '2', label: 'Cars and taxis', count: 1400}, {code: '7', label: 'Articulated, three or more axles', count: 35}])
  assert.deepEqual(sameRealm(lists.schemes[1].awaitingDefinition), [{captureClass: 'PICKUP', name: 'Pickup',
    count: 98, questionId: 'pickup_class', question: pickup.question}])
  assert.equal(lists.schemes[1].noCaptureClass, 35)
  assert.equal(canPinResults(accepted), true)

  const withColumns = (columns) => ({...block, schemes: [{...sevenClass, columns}, sixGroup]})
  const [cars, articulated] = sevenClass.columns
  for (const invalid of [
    null,
    {...block, total: 1567},
    {...block, taxonomy_sha256: 'short'},
    {...block, taxonomy_version: ' '},
    {...block, schemes: []},
    {...block, schemes: [sevenClass, sevenClass]},
    {...block, schemes: [{...sevenClass, status: ''}, sixGroup]},
    {...block, note: 'unexpected'},
    withColumns([{...cars, count: 1401}, articulated, pickup, none]),
    withColumns([{...cars, count: 1399.5}, articulated, pickup, none]),
    withColumns([cars, articulated, pickup]),
    withColumns([cars, articulated, {...pickup, count: 133}]),
    withColumns([cars, articulated, none, pickup]),
    withColumns([pickup, cars, articulated, none]),
    withColumns([{...cars, count: 700}, {...cars, count: 735}, pickup, none]),
    withColumns([cars, articulated, {...pickup, question: ''}, none]),
    withColumns([cars, articulated, {...pickup, question_id: undefined}, none]),
    withColumns([cars, articulated, pickup, {...none, code: 'NONE'}]),
    withColumns([cars, articulated, {...pickup, kind: 'guessed'}, none]),
  ]) {
    const rejected = read(invalid)
    assert.equal(rejected.reporting_schemes.state, 'rejected')
    assert.equal('schemes' in rejected.reporting_schemes, false)
    assert.equal(rejected.automatic_classification.state, 'exploratory')
  }
  assert.equal(read(block, {state: 'unavailable'}).reporting_schemes.state, 'rejected')
  assert.equal(read(block, {...automatic, counts: {...automatic.counts, UNKNOWN: 34}}).reporting_schemes.state, 'rejected')
})

test('Revised and previous UVH-26 reports require valid processing evidence before export', () => {
  for (const policy_id of ['uvh26_revised_matching_v1', 'uvh26_query_aware_v1']) {
    const read = processing => decodePreview({ ...preview, results_sha256: hash, automatic_classification: {
      state: 'exploratory', model_id: 'uvh26', policy_id, observed_facts_sha256: preview.observed_facts_sha256,
      counts: { LV: 1498, MV: 0, HV: 35, MC: 0, UNKNOWN: 35 }, processing,
    } }, run, whole)
    const evidence = { first_frames: 42, recovery_frames: 13, first_ms: 400, recovery_ms: 200 }
    const result = read(evidence)
    assert.equal(result.automatic_classification.policy_id, policy_id)
    assert.deepEqual({ ...result.automatic_classification.processing }, { frames: 55, recoveryFrames: 13, milliseconds: 600 })
    assert.equal(canPinResults(result), true)
    for (const invalid of [undefined, {}, { ...evidence, recovery_ms: -10 }, { ...evidence, first_ms: Number.MAX_SAFE_INTEGER },
      { ...evidence, first_frames: 3.2 }, { ...evidence, recovery_frames: summary.observed_frames }]) {
      const unavailable = read(invalid)
      assert.equal(unavailable.automatic_classification.state, 'unverified')
      assert.equal(canPinResults(unavailable), false)
    }
  }
})

test('whole-range jobs reconcile unresolved, interrupted and frozen responses without widening download scope', () => {
  assert.equal(decodeJob(queued, run, job).start_us, null)
  assert.equal(decodeJob({...queued, state:'interrupted', error:'recording_report_interrupted'}, run, job).state, 'interrupted')
  const file = {name:'report.pdf', sha256:hash, bytes:100}
  const completed = {...queued, state:'completed', start_us:0, end_us:end, summary, files:[file]}
  assert.equal(decodeJob(completed, run, job).files[0], 'report.pdf')
  assert.throws(() => decodeJob({...completed, ...whole}, run, job))
  assert.throws(() => decodeJob({...completed, files:[{...file, name:'../report.pdf'}]}, run, job))
  assert.throws(() => decodeJob({...completed, run_id:job}, run, job))
})

test('an exact export verifies its requested and final digests while retained legacy intents stay byte-for-byte equivalent', () => {
  const legacy = {...whole, operation_id: job, expected_facts_sha256: hash, facts_mode: 'observed_v1', measurements: null}
  retainedIntent = JSON.stringify(legacy)
  assert.equal(JSON.stringify(readIntent('pending')), retainedIntent)

  const expectedResults = '3'.repeat(64)
  const intent = {...legacy, expected_results_sha256: expectedResults}
  retainedIntent = JSON.stringify(intent)
  assert.equal(JSON.stringify(readIntent('pending')), retainedIntent)
  const accepted = {...queued, facts_mode: intent.facts_mode, expected_facts_sha256: hash, expected_results_sha256: expectedResults}
  assert.equal(decodeJob(accepted, run, job, intent).results_sha256, null)
  assert.throws(() => decodeJob({...accepted, expected_results_sha256: undefined}, run, job, intent))
  const completed = {...accepted, state: 'completed', start_us: 0, end_us: end,
    observed_facts_sha256: preview.observed_facts_sha256, files: [{name: 'recording_summary.csv', sha256: hash, bytes: 100}]}
  assert.throws(() => decodeJob(completed, run, job, undefined, expectedResults))
  assert.throws(() => decodeJob({...completed, results_sha256: hash}, run, job, undefined, expectedResults))
  assert.equal(decodeJob({...completed, results_sha256: expectedResults}, run, job, undefined, expectedResults).results_sha256, expectedResults)
})

test('measurement geometry needs complete coordinates and explicit turning decisions', () => {
  const gate = {start:[.12,.2], end:[.31,.4]}
  const line = {name:'Visible approach', positive_label:'Toward junction', negative_label:'Away from junction', gate}
  const configured = measurementConfig([line], [], [], [])
  assert.equal(configured.lines[0].start[0], .12)
  assert.equal(configured.turns, null)
  assert.throws(() => measurementConfig([{...line, gate:{...gate, start:[.12,null]}}], [], [], []), /two distinct endpoints/)
  const north = {key:'north', label:'North gate', enter_direction:'', gate}
  const east = {key:'east', label:'East gate', enter_direction:'positive_to_negative', gate}
  const route = {from_approach:'north', to_approach:'east', turn:'right'}
  assert.throws(() => measurementConfig([], [north, east], [route], []), /Choose the direction/)
  assert.throws(() => measurementConfig([], [{...north, enter_direction:'positive_to_negative'}, east], [{...route, turn:''}], []), /Choose a movement/)
})
