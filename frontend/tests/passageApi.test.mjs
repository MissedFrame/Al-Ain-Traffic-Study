import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import ts from 'typescript'

// Use the real API functions with a fixed test origin and mocked fetch. No
// browser, server, camera, or public database is contacted by these checks.
const source = (await readFile(new URL('../src/api.ts', import.meta.url), 'utf8'))
  .replace('import.meta.env.VITE_API_URL', "({ VITE_API_URL: 'http://passage.test' }).VITE_API_URL")
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } }).outputText
const api = await import(`data:text/javascript;base64,${Buffer.from(compiled).toString('base64')}`)

test('passage API calls preserve explicit camera/revision/date scope and exact mutation payloads', async () => {
  const originalFetch = globalThis.fetch
  const originalWindow = globalThis.window
  const calls = []
  globalThis.window = globalThis
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init })
    return { ok: true, json: async () => ({ accepted: true }) }
  }
  try {
    const input = { name: 'Exit', start: [0.2, 0.5], end: [0.8, 0.5], deadband: 0.01, stable_observations: 2, max_gap_seconds: 0.5, positive_label: 'Entering', negative_label: 'Leaving' }
    await api.getCountingLines('camera/test')
    await api.createCountingLine('camera/test', input)
    await api.setCountingLineEnabled('revision/test', false)
    await api.getPassageTotals('revision/test', '2026-11-09')
    assert.deepEqual(calls.map(({ url }) => url), [
      'http://passage.test/api/cameras/camera%2Ftest/counting-lines',
      'http://passage.test/api/cameras/camera%2Ftest/counting-lines',
      'http://passage.test/api/counting-lines/revision%2Ftest/enabled',
      'http://passage.test/api/counting-lines/revision%2Ftest/totals?date=2026-11-09',
    ])
    assert.deepEqual(JSON.parse(calls[1].init.body), input)
    assert.deepEqual(JSON.parse(calls[2].init.body), { enabled: false })
    assert.equal(calls[1].init.method, 'POST')
    assert.equal(calls[2].init.method, 'POST')
    assert.ok(calls.every(({ url }) => !url.includes('/start')))
  } finally { globalThis.fetch = originalFetch; globalThis.window = originalWindow }
})

test('passage requests propagate aborts and report server errors without success', async () => {
  const originalFetch = globalThis.fetch
  const originalWindow = globalThis.window
  globalThis.window = globalThis
  try {
    globalThis.fetch = async (_url, init) => new Promise((_resolve, reject) => {
      init.signal.addEventListener('abort', () => reject(init.signal.reason), { once: true })
    })
    const controller = new AbortController()
    const pending = api.getPassageTotals('revision', '2026-11-09', controller.signal)
    controller.abort(new DOMException('Selection changed', 'AbortError'))
    await assert.rejects(pending, { name: 'AbortError' })
    globalThis.fetch = async () => ({ ok: false, status: 409, json: async () => ({ detail: 'Stop capture and analysis before configuring a line.' }) })
    await assert.rejects(api.setCountingLineEnabled('revision', true), /Stop capture and analysis/)
  } finally { globalThis.fetch = originalFetch; globalThis.window = originalWindow }
})
