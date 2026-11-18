// Actual client decoder/getter; inert HTTP and optional digest boundary only.
// Complete minimal grayscale JPEG: one zero-DC/EOB block => one gray pixel.
import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { createHash, webcrypto } from 'node:crypto'
import vm from 'node:vm'

const ts = createRequire(import.meta.url)('typescript')
const compiled = ts.transpileModule(readFileSync(new URL('../src/prototypeApi.ts', import.meta.url), 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 }, reportDiagnostics: true,
})
assert.equal(compiled.diagnostics?.filter((d) => d.category === ts.DiagnosticCategory.Error).length, 0)
const jpeg = Buffer.concat([
  Buffer.from('ffd8ffdb004300', 'hex'), Buffer.alloc(64, 1), Buffer.from('ffc0000b080001000101011100ffc40026', 'hex'),
  Buffer.from([0, 1, ...Array(15).fill(0), 0, 16, 1, ...Array(15).fill(0), 0]),
  Buffer.from('ffda0008010100003f003fffd9', 'hex'),
])
assert.equal(jpeg.length, 137)
const id = (n) => `00000000-0000-0000-0000-${String(n).padStart(12, '0')}`
const runId = id(1), sessionId = id(2)
const clone = (value) => JSON.parse(JSON.stringify(value))
function snapshot() {
  return {
    schema_version: 1, run_id: runId, session_id: sessionId, state: 'running', drain_state: 'pending',
    accepted_status: { processed_frames: 3, accepted_frames: 2, rejected_frames: 1, journal_pending: 1 },
    durable: { persisted_tracks: 0, persisted_passages: 0, persisted_turns: 0, last_frame_id: null, session_closed: false },
    frame_unavailable_reason: null,
    frame: { frame_id: 41, timestamp: '2026-11-09T08:00:00.030000Z', camera_id: id(3), session_id: sessionId,
      utc_basis: 'declared_file_origin', origin_kind: 'test', test_only: true, field_accepted: false,
      source_time: { epoch: 'synthetic-native-clock', pts: -470, time_base_num: 1, time_base_den: 1000 },
      source_frame_width: 640, source_frame_height: 360, image_width: 1, image_height: 1,
      image_sha256: createHash('sha256').update(jpeg).digest('hex'), image_bytes: jpeg.length, image_jpeg_base64: jpeg.toString('base64') },
  }
}
function client(payload = snapshot(), { status = 200, fetchError = null, crypto = webcrypto } = {}) {
  const calls = [], timers = new Map(); let next = 1
  const module = { exports: {} }
  const context = vm.createContext({ module, exports: module.exports, URL, URLSearchParams, AbortController,
    DOMException, Error, TextEncoder, Uint8Array, ArrayBuffer, DataView, atob, btoa, crypto,
    window: { location: { origin: 'http://127.0.0.1:18086' }, setTimeout(fn, delay) { const id = next++; timers.set(id, { fn, delay }); return id }, clearTimeout(id) { timers.delete(id) } },
    fetch: async (url, options) => {
      calls.push({ url: String(url), options })
      if (fetchError) throw fetchError
      return { ok: status >= 200 && status < 300, status, json: async () => clone(payload) }
    },
  })
  vm.runInContext(compiled.outputText, context, { filename: 'actual-prototypeApi.ts' })
  return { api: module.exports.api, calls, timers, ErrorType: module.exports.PrototypeApiError }
}

test('read-only same-origin getter preserves exact image/native identity and independently sampled counters', async () => {
  const input = snapshot(), c = client(input), controller = new AbortController()
  const value = await c.api.processingFrame(runId, controller.signal)
  assert.deepEqual(clone(value), input)
  assert.equal(value.frame.frame_id, 41) // Native frame ID is not processed-frame count3.
  assert.equal(value.durable.persisted_passages, 0); assert.equal(value.durable.last_frame_id, null)
  assert.equal(value.frame.source_time.pts, -470)
  assert.equal(c.calls.length, 1); const call = c.calls[0]
  assert.equal(call.url, `http://127.0.0.1:18086/api/prototype/runs/${runId}/processing-frame`)
  assert.equal(call.options.method, 'GET'); assert.equal(call.options.body, undefined)
  assert.equal(call.options.credentials, 'same-origin'); assert.equal(call.options.cache, 'no-store')
  assert.equal(call.options.headers.Accept, 'application/json'); assert.equal(c.timers.size, 0)
  value.frame.source_time.pts = 7; assert.equal(input.frame.source_time.pts, -470)
})

test('all unavailable states remain explicit; independently newer durable samples need not match frame progress', async () => {
  for (const reason of ['awaiting_accepted_frame', 'not_retained', 'image_invalid']) {
    const input = snapshot(); input.frame = null; input.frame_unavailable_reason = reason
    input.accepted_status = { processed_frames: 0, accepted_frames: 0, rejected_frames: 0, journal_pending: null }
    input.durable = { persisted_tracks: 9, persisted_passages: 5, persisted_turns: 6, last_frame_id: 49, session_closed: true }
    input.state = 'stopped'; input.drain_state = 'drained'
    assert.deepEqual(clone(await client(input).api.processingFrame(runId)), input)
  }
})

test('identity/provenance/safe-integer/availability contradictions fail closed without fallback', async () => {
  const mutations = [
    (v) => { v.run_id = id(99) }, (v) => { v.frame.session_id = id(99) },
    (v) => { v.frame.camera_id = 'not-a-uuid' }, (v) => { v.frame.origin_kind = 'recorded' },
    (v) => { v.frame.utc_basis = 'physical_utc' }, (v) => { v.frame.test_only = false },
    (v) => { v.frame.field_accepted = true }, (v) => { v.frame.timestamp = '2026-11-09T08:00:00' },
    (v) => { v.frame.source_time.pts = Number.MAX_SAFE_INTEGER + 1 },
    (v) => { v.frame.source_time.pts = -Number.MAX_SAFE_INTEGER - 1 },
    (v) => { v.frame.frame_id = Number.MAX_SAFE_INTEGER + 1 },
    (v) => { v.accepted_status.accepted_frames = -1 }, (v) => { v.durable.persisted_tracks = null },
    (v) => { v.durable.session_closed = 'false' }, (v) => { v.frame.source_time.time_base_den = 0 },
    (v) => { v.frame.source_time.epoch = '' }, (v) => { v.frame.source_frame_width = 0 },
    (v) => { v.frame_unavailable_reason = 'image_invalid' },
    (v) => { v.frame = null }, (v) => { v.state = 'live_camera' },
    (v) => { v.extra_metadata = 'x'.repeat(65537) },
  ]
  for (const mutate of mutations) {
    const value = snapshot(); mutate(value); const c = client(value)
    await assert.rejects(c.api.processingFrame(runId))
    assert.equal(c.calls.length, 1); assert.equal(c.calls[0].options.method, 'GET'); assert.equal(c.timers.size, 0)
  }
})

test('JPEG bytes/hash/header dimensions/base64 and bounds are verified rather than trusted', async () => {
  const mutations = [
    (v) => { v.frame.image_sha256 = '0'.repeat(64) }, (v) => { v.frame.image_height = 2 },
    (v) => { v.frame.image_width = 2 }, (v) => { v.frame.image_bytes++ },
    (v) => { v.frame.image_bytes = 1048577 }, (v) => { v.frame.image_jpeg_base64 = '%%%%' },
    (v) => { v.frame.image_jpeg_base64 = `${v.frame.image_jpeg_base64}\n` },
    (v) => { v.frame.image_jpeg_base64 = 'A'.repeat(1398108) },
    (v) => {
      const bad = Buffer.from(jpeg); bad[0] = 0
      v.frame.image_jpeg_base64 = bad.toString('base64'); v.frame.image_sha256 = createHash('sha256').update(bad).digest('hex')
    },
  ]
  for (const mutate of mutations) { const input = snapshot(); mutate(input); await assert.rejects(client(input).api.processingFrame(runId)) }
})

test('403/404/503 and transport failure stay errors; reads never synthesize zero snapshots or send mutations', async () => {
  for (const [status, code] of [[403, 'prototype_origin_mismatch'], [404, 'run_not_found'], [503, 'run_storage_unavailable']]) {
    const c = client({ detail: { code } }, { status })
    await assert.rejects(c.api.processingFrame(runId), (error) => error instanceof c.ErrorType && error.status === status && error.code === code)
    assert.equal(c.calls.length, 1); assert.equal(c.calls[0].options.method, 'GET'); assert.equal(c.timers.size, 0)
  }
  const c = client(null, { fetchError: new Error('inert unavailable private transport') })
  await assert.rejects(c.api.processingFrame(runId), (error) => error instanceof c.ErrorType && !error.message.includes('private transport'))
  assert.equal(c.timers.size, 0)
})

test('cancellation during asynchronous digest cannot publish a formerly valid response', async () => {
  let release, entered
  const atDigest = new Promise((resolve) => { entered = resolve })
  const digest = new Promise((resolve) => { release = resolve })
  const c = client(snapshot(), { crypto: { subtle: { digest() { entered(); return digest } } } })
  const controller = new AbortController(), pending = c.api.processingFrame(runId, controller.signal)
  const rejected = assert.rejects(pending, (error) => error.name === 'AbortError')
  await atDigest; controller.abort()
  const hash = createHash('sha256').update(jpeg).digest()
  release(hash.buffer.slice(hash.byteOffset, hash.byteOffset + hash.byteLength))
  await rejected; assert.equal(c.calls.length, 1); assert.equal(c.timers.size, 0)
})
