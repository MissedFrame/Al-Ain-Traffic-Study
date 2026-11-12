import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import ts from 'typescript'

const source = (await readFile(new URL('../src/studyApi.ts', import.meta.url), 'utf8'))
  .replace('import.meta.env.VITE_API_URL', "({ VITE_API_URL: 'http://study.test' }).VITE_API_URL")
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } }).outputText
const api = await import(`data:text/javascript;base64,${Buffer.from(compiled).toString('base64')}`)
const study = () => api.newStudy('Site pilot', 'Test site', 'Asia/Dubai', '86fe0dfc-f524-4d7f-ac02-fee8975fbb18')

test('new study never invents calibration, source scope, permissions or accepted thresholds', () => {
  const doc = study()
  assert.deepEqual(doc.source_selection, { camera_ids: [], start: null, end: null })
  assert.equal(doc.protocol.thresholds, null)
  assert.equal(doc.protocol.approved_by, null)
  assert.equal(doc.survey.required_hours, 72)
  for (const key of ['permissions', 'references', 'predictions', 'recording_segments', 'calibrations', 'speed_samples']) assert.deepEqual(doc[key], [])
})
test('evidence editor preserves identity, optimistic revision and renderable source selection', () => {
  const saved = study()
  assert.deepEqual(api.parseStudy(JSON.stringify(saved), saved), saved)
  for (const bad of [{ ...saved, study_id: 'another' }, { ...saved, revision: 2 }, { ...saved, source_selection: null },
    { ...saved, source_selection: {} }, { ...saved, source_selection: { camera_ids: [3], start: null, end: null } }]) {
    assert.throws(() => api.parseStudy(JSON.stringify(bad), saved))
  }
  assert.throws(() => api.parseStudy('{', saved))
  assert.throws(() => api.parseStudy(' '.repeat(4 * 1024 * 1024 + 1), saved), /4 MiB/)
})
test('unknown metrics remain unknown while a measured zero remains visible', () => {
  for (const value of [null, undefined, NaN, Infinity, '0']) assert.equal(api.metric(value), 'Not established')
  assert.equal(api.metric(0), '0.0%')
  assert.equal(api.metric(0.85), '85.0%')
})
test('late stale catalog cannot remove a created study or overwrite a newer revision', () => {
  const newer = { ...study(), revision: 4, name: 'Reviewed newer name' }
  const second = { ...study(), study_id: 'second' }
  assert.deepEqual(api.mergeStudies([newer, second], [study()]), [newer, second])
  assert.deepEqual(api.mergeStudies([study()], [newer]), [newer])
})
test('pending package recovery preserves the original job identity and revision across reloads', () => {
  const request = { study_id: study().study_id, job_id: '86fe0dfc-f524-4d7f-ac02-fee8975fbb18', expected_revision: 7, pending: true }
  assert.deepEqual(api.readPendingPackageRequest(JSON.stringify(request), study().study_id), request)
  for (const value of [null, '{', JSON.stringify({ ...request, study_id: 'other' }), JSON.stringify({ ...request, expected_revision: 0 }),
    JSON.stringify({ ...request, job_id: '../job' }), JSON.stringify({ ...request, pending: 'yes' })]) {
    assert.equal(api.readPendingPackageRequest(value, study().study_id), null)
  }
})
test('study API keeps version, file and source boundaries and never starts capture', async () => {
  const original = globalThis.fetch
  const calls = []
  globalThis.fetch = async (url, init) => { calls.push({ url, init }); return { ok: true, json: async () => ({ study: study() }) } }
  try {
    await api.createStudy(study())
    await api.saveStudy(study(), 3)
    await api.evaluateStudy('scope/id')
    await api.packageStudy('scope/id')
    await api.recordStudyFile(study(), 'output/test.mp4', '2026-11-11T04:00:00Z', 60)
    await api.importRecordingManifest(study(), 'data/recordings/test/state.json')
    await api.rehearseStudyRecovery(study().study_id)
    await api.importSpeedObservations(study(), 'output/trace.jsonl', 'calibration-v1')
    await api.startStudyPackageJob(study(), 'job-test')
    await api.getStudyPackageJob(study().study_id, 'job/test')
    assert.deepEqual(JSON.parse(calls[1].init.body), { expected_revision: 3, study: study() })
    assert.deepEqual(JSON.parse(calls[4].init.body), { expected_revision: 1, source: 'output/test.mp4', started_at: '2026-11-11T04:00:00Z', duration_seconds: 60 })
    assert.equal(calls[2].url, 'http://study.test/api/studies/scope%2Fid/evaluate')
    assert.deepEqual(JSON.parse(calls[5].init.body), { expected_revision: 1, manifest_ref: 'data/recordings/test/state.json' })
    assert.ok(calls[5].url.endsWith('/recording-manifest'))
    assert.ok(calls[6].url.endsWith('/recovery'))
    assert.deepEqual(JSON.parse(calls[7].init.body), { expected_revision: 1, trace_ref: 'output/trace.jsonl', calibration_id: 'calibration-v1' })
    assert.deepEqual(JSON.parse(calls[8].init.body), { expected_revision: 1, job_id: 'job-test' })
    assert.ok(calls[9].url.endsWith('/package-jobs/job%2Ftest'))
    assert.equal(calls[9].init.method, 'GET')
    assert.ok(calls.every(({ url, init }) => !url.includes('/camera/') && init.cache === 'no-store' && (init.method === 'GET' || init.headers['Content-Type'] === 'application/json')))
    assert.equal(api.studyFileUrl('study/id', 'package/id', '../file.csv'), 'http://study.test/api/studies/study%2Fid/files/package%2Fid/..%2Ffile.csv')
  } finally { globalThis.fetch = original }
})
test('failed and aborted study requests never fabricate successful results or retry', async () => {
  const original = globalThis.fetch
  try {
    let count = 0
    globalThis.fetch = async () => { count++; return { ok: false, status: 409, json: async () => ({ detail: 'Study revision changed' }) } }
    await assert.rejects(api.saveStudy(study(), 1), /revision changed/)
    assert.equal(count, 1)
    globalThis.fetch = async () => ({ ok: true, json: async () => null })
    await assert.rejects(api.getStudy('x'), /confirmed/)
    globalThis.fetch = async (_url, { signal }) => new Promise((_resolve, reject) => {
      if (signal.aborted) reject(signal.reason)
      else signal.addEventListener('abort', () => reject(signal.reason), { once: true })
    })
    const controller = new AbortController()
    const pending = api.getStudy('x', controller.signal)
    controller.abort(new DOMException('Changed study', 'AbortError'))
    await assert.rejects(pending, { name: 'AbortError' })
  } finally { globalThis.fetch = original }
})
