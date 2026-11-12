import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import ts from 'typescript'
import { emptyTurningDraft, reconcileTurningWrite, turningWriteRequiresReconciliation } from '../src/turningPresentation.ts'

// Real typed client, isolated fetch. No API, camera or database is contacted.
const source = (await readFile(new URL('../src/api.ts', import.meta.url), 'utf8')).replace('import.meta.env.VITE_API_URL', "({ VITE_API_URL: 'http://turning.test' }).VITE_API_URL")
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } }).outputText
const api = await import(`data:text/javascript;base64,${Buffer.from(compiled).toString('base64')}`)

test('turning calls retain historical camera/revision/day scope and exact required peak policy', async () => {
  const originalFetch = globalThis.fetch; const originalWindow = globalThis.window
  const calls = []
  globalThis.window = globalThis
  globalThis.fetch = async (url, init) => { calls.push({ url, init }); return { ok: true, json: async () => ({ accepted: true }) } }
  try {
    const input = { name: 'Test-only revision', approaches: [], routes: [], peak_step_minutes: 60, peak_periods: { am: { start: '07:00', end: '09:00' }, pm: { start: '16:00', end: '19:00' } }, deadband: .01, stable_observations: 2, max_gap_seconds: .5, max_traversal_seconds: 120 }
    await api.getTurningConfigurations('inactive/camera')
    await api.createTurningConfiguration('inactive/camera', input)
    await api.setTurningConfigurationEnabled('revision/test', false)
    await api.getTurningTotals('revision/test', '2026-11-10')
    assert.deepEqual(calls.map((call) => call.url), [
      'http://turning.test/api/cameras/inactive%2Fcamera/turning-configurations',
      'http://turning.test/api/cameras/inactive%2Fcamera/turning-configurations',
      'http://turning.test/api/turning-configurations/revision%2Ftest/enabled',
      'http://turning.test/api/turning-configurations/revision%2Ftest/totals?date=2026-11-10',
    ])
    assert.deepEqual(JSON.parse(calls[1].init.body), input)
    assert.deepEqual(JSON.parse(calls[2].init.body), { enabled: false })
    assert.ok(calls.every((call) => call.init.cache === 'no-store' && !call.url.includes('/activate') && !call.url.includes('/start')))
  } finally { globalThis.fetch = originalFetch; globalThis.window = originalWindow }
})

test('turning cancellation propagates and stopped-only failures never become success', async () => {
  const originalFetch = globalThis.fetch; const originalWindow = globalThis.window
  globalThis.window = globalThis
  try {
    globalThis.fetch = async (_url, init) => new Promise((_resolve, reject) => init.signal.addEventListener('abort', () => reject(init.signal.reason), { once: true }))
    const controller = new AbortController()
    const pending = api.getTurningTotals('revision', '2026-11-10', controller.signal)
    controller.abort(new DOMException('Selection changed', 'AbortError'))
    await assert.rejects(pending, { name: 'AbortError' })
    globalThis.fetch = async () => ({ ok: false, status: 409, json: async () => ({ detail: 'Stop capture and analysis before configuring turning movements.' }) })
    await assert.rejects(api.setTurningConfigurationEnabled('revision', true), /Stop capture and analysis/)
  } finally { globalThis.fetch = originalFetch; globalThis.window = originalWindow }
})

for (const failure of ['network loss', 'private timeout']) test(`committed create with ${failure} locks retry until fresh readback confirms it`, async () => {
  const originalFetch = globalThis.fetch; const originalWindow = globalThis.window
  const stored = []
  let posts = 0
  const externalController = new AbortController()
  const input = { name: 'Test-only uncertain write', approaches: [], routes: [], deadband: .01, stable_observations: 2, max_gap_seconds: .5, max_traversal_seconds: 120, peak_step_minutes: 15, peak_periods: { am: { start: '07:00', end: '09:00' }, pm: { start: '16:00', end: '19:00' } } }
  const draft = emptyTurningDraft(); draft.name = input.name
  const beforeDraft = structuredClone(draft)
  const intent = { cameraId: 'camera', kind: 'create', input, previousIds: [] }
  globalThis.window = { setTimeout: (fn) => setTimeout(fn, 0), clearTimeout }
  globalThis.fetch = async (_url, init) => {
    if (init.method === 'POST') {
      posts += 1
      stored.push({ id: 'committed-revision', camera_id: 'camera', name: input.name, enabled: true, config: { ...input } })
      if (failure === 'network loss') throw new TypeError('Failed to fetch after commit')
      return new Promise((_resolve, reject) => init.signal.addEventListener('abort', () => reject(init.signal.reason), { once: true }))
    }
    return { ok: true, json: async () => ({ camera_id: 'camera', items: stored }) }
  }
  try {
    let writeError
    try { await api.createTurningConfiguration('camera', input, externalController.signal) } catch (error) { writeError = error }
    assert.ok(writeError)
    assert.equal(writeError instanceof api.ApiHttpError, false)
    assert.equal(externalController.signal.aborted, false, 'private timeout must not be mistaken for an external cancel')
    let locked = turningWriteRequiresReconciliation(true, false, writeError instanceof api.ApiHttpError ? writeError.status : undefined)
    assert.equal(locked, true)
    assert.equal(reconcileTurningWrite(intent, { camera_id: 'camera', items: [] }), null)
    const refreshed = await api.getTurningConfigurations('camera')
    const confirmed = reconcileTurningWrite(intent, refreshed)
    if (confirmed) locked = false
    assert.equal(confirmed.id, 'committed-revision')
    assert.equal(locked, false)
    assert.equal(posts, 1, 'reconciliation must read rather than retry the committed write')
    assert.deepEqual(draft, beforeDraft)
  } finally { globalThis.fetch = originalFetch; globalThis.window = originalWindow }
})

test('authoritative HTTP 422 preserves the draft and allows correction without uncertain-write recovery', async () => {
  const originalFetch = globalThis.fetch; const originalWindow = globalThis.window
  globalThis.window = globalThis
  const draft = emptyTurningDraft(); draft.name = 'Preserved draft'
  const beforeDraft = structuredClone(draft)
  globalThis.fetch = async () => ({ ok: false, status: 422, json: async () => ({ detail: 'Gate geometry is invalid.' }) })
  try {
    let writeError
    try { await api.createTurningConfiguration('camera', { name: draft.name }) } catch (error) { writeError = error }
    assert.ok(writeError instanceof api.ApiHttpError)
    assert.equal(writeError.status, 422)
    assert.equal(writeError.message, 'Gate geometry is invalid.')
    assert.equal(turningWriteRequiresReconciliation(true, false, writeError.status), false)
    assert.deepEqual(draft, beforeDraft)
  } finally { globalThis.fetch = originalFetch; globalThis.window = originalWindow }
})
