import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'
import ts from 'typescript'

const source = readFileSync(new URL('../src/fieldWallState.ts', import.meta.url), 'utf8')
const code = ts.transpileModule(source, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
}).outputText
const monitor = {}
Function('exports', code)(monitor)
const { observe, acknowledge, emptyMonitor, layout } = monitor
const now = Date.parse('2026-12-19T12:00:00+04:00')
function camera(overrides = {}) {
  return {
    camera_id: 'cam01', gaps: 0, desired_running: true, state: 'recording', preview: true,
    last_frame_at: new Date(now).toISOString(), preview_at: new Date(now).toISOString(),
    segment_seconds: 5, archive_remaining_seconds: 7200, analysis: { enabled: true, pending: 1 },
    ...overrides,
  }
}
const ready = (...cameras) => ({ online: true, configured: true, cameras })
const problems = (c, at = now) => observe(emptyMonitor, ready(c), at).incidents.map(i => i.id)

test('Fleet alerts distinguish an unavailable worker from a warming worker after reassignment', () => {
  const analysis = { enabled: true, pending: 0, worker_state: 'ready', worker_pool_size: 3, worker_pool_unavailable: 1 }
  const state = observe(emptyMonitor, ready(camera({analysis}), camera({camera_id:'cam02',analysis})), now)
  assert.deepEqual(state.incidents.map(i => i.id), ['workers'])
  assert.equal(state.incidents[0].severity, 'warning')
  const restored = observe(state, ready(camera({analysis:{...analysis, worker_pool_unavailable:0,worker_state:'warming'}})), now + 1)
  assert.deepEqual(restored.incidents, [])
  assert.equal(restored.history[0].id, 'workers')
  assert.deepEqual(problems(camera({analysis:{...analysis,enabled:false}})), [])
})

test('One through 22 cameras fit standard and compact layouts', () => {
  for (let i = 1; i <= 22; i++) {
    for (const compact of [true, false]) {
      const { columns, rows, spare } = layout(i, compact)
      assert.equal(columns * rows - spare, i)
      assert(spare >= 0 && spare < columns)
    }
  }
  assert.deepEqual(layout(8, false), { columns: 3, rows: 3, spare: 1 })
  assert.deepEqual(layout(8, true), { columns: 4, rows: 2, spare: 0 })
  assert.deepEqual(layout(10, false), { columns: 4, rows: 3, spare: 2 })
  assert.deepEqual(layout(10, true), { columns: 5, rows: 2, spare: 0 })
  assert.deepEqual(layout(22, false), { columns: 5, rows: 5, spare: 3 })
  assert.deepEqual(layout(22, true), { columns: 6, rows: 4, spare: 2 })
})

test('Preview expiry and image failures are independent from main capture', () => {
  assert.deepEqual(problems(camera(), now + 4999), [])
  assert.deepEqual(problems(camera(), now + 5000), ['cam01/preview'])
  assert.deepEqual(problems(camera({ preview: false, preview_configured: false })), [])
  const failed = observe(emptyMonitor, ready(camera()), now, new Set(['cam01']))
  assert.deepEqual(failed.incidents.map(i => i.id), ['cam01/preview'])
  assert.equal(failed.data.cameras[0].state, 'recording')
  assert.deepEqual(problems(camera({ state: 'reconnecting', preview: false })), ['cam01/capture'])
  assert.deepEqual(problems(camera({ state: 'stopped', desired_running: false, preview: false })), [])
  assert.deepEqual(problems(camera({ state: 'stopped', desired_running: false, until: now / 1000 + 30 })), ['cam01/capture'])
})

test('Detect stale capture, clips, queue, failed analysis and shared storage independently', () => {
  const old = new Date(now - 20000).toISOString()
  assert.deepEqual(problems(camera({ last_frame_at: old })), ['cam01/stalled'])
  assert.deepEqual(problems(camera({ latest_clip: { started: old } })), ['cam01/stalled'])
  const behind = { enabled: true, pending: 1, oldest_pending_seconds: 21 }
  assert.deepEqual(problems(camera({ analysis: behind })), ['cam01/behind'])
  assert.deepEqual(problems(camera({ analysis: { ...behind, enabled: false } })), [])
  assert.deepEqual(problems(camera({ analysis: { ...behind, failed: 1 } })), ['cam01/worker'])
  const low = ready(camera({ archive_remaining_seconds: 0 }), camera({ camera_id: 'cam02', archive_remaining_seconds: 123 }))
  assert.deepEqual(observe(emptyMonitor, low, now).incidents.map(i => i.id), ['storage'])
  assert.deepEqual(problems(camera({ until: now / 1000 + 7300 })), ['storage'])
  assert.deepEqual(problems(camera({ gaps: 2 })), ['cam01/gaps/2'])
})

test('Growing delayed queues require a working lane, a late result and measurements from one epoch', () => {
  const data = (change = {}, capture = {}) => ready(camera({ epoch: 'one', preview_configured: false,
    analysis: { worker_state: 'active', worker_id: 'local', state: 'processing', enabled: true,
      pending: 6, oldest_pending_seconds: 27, result_delay_seconds: 19, ...change }, ...capture }))
  const first = observe(emptyMonitor, data(), now)
  assert.equal(first.incidents[0].title, 'Analysis behind')
  const growth = { pending: 7, oldest_pending_seconds: 32 }
  const next = (change, capture) => observe(first, data({ ...growth, ...change }, capture), now + 1)
  const affected = next({ processing_fps: 60 })
  assert.equal(affected.incidents[0].title, 'Possible analysis overload')
  assert.match(affected.incidents[0].detail, /queue has grown.*Oldest clip 32 s.*Last result delay 19 s.*Pause analysis.*Start analysis/)
  for (const change of [{ result_delay_seconds: null }, { result_delay_seconds: 15 }, { pending: 6 },
    { oldest_pending_seconds: 31 }, { worker_id: 'new' }, { worker_state: null }]) {
    assert.equal(next({ processing_fps: 1, ...change }).incidents[0].title, 'Analysis behind')
  }
  assert.equal(next({}, { epoch: 'new' }).incidents[0].title, 'Analysis behind')
  const lost = observe(affected, undefined, now + 2)
  assert.deepEqual(lost.delays, {})
  assert.equal(observe(lost, data(growth), now + 3).incidents[0].title, 'Analysis behind')
  assert.equal(next({ oldest_pending_seconds: 20 }).incidents.length, 0)
  assert.equal(next({ pending: 0 }).incidents.length, 0)
})

test('Intentionally deferred work, recovery, standby and inactive capture never trigger queue warnings', () => {
  const analysis = { enabled: true, pending: 5, oldest_pending_seconds: 200, worker_state: 'ready', state: 'queued' }
  for (const change of [{ enabled: false }, { worker_pool_online: 0 }, { state: 'paused' }, { state: 'offline' },
    { state: 'deferred' }, { worker_message: 'New analysis waits for recording to finish.' },
    { worker_state: 'warming' }, { worker_state: 'cold' }, { worker_state: 'recovering' }, { recovery_pending: 1 }]) {
    assert.deepEqual(problems(camera({ analysis: { ...analysis, ...change } })), [])
  }
  assert.deepEqual(problems(camera({ state: 'stopped', desired_running: false, analysis })), [])
  assert.deepEqual(problems(camera({ analysis: { ...analysis, worker_state: 'unavailable' } })), ['cam01/worker'])
})

test('Contact loss masks live state, preserves prior episodes and cannot resolve a fault', () => {
  const active = observe(emptyMonitor, ready(camera({ preview: false })), now)
  const ack = acknowledge(active, 'cam01/preview', now, now + 1)
  const unavailable = observe(ack, undefined, now + 2)
  assert.equal(unavailable.live, false)
  assert.equal(unavailable.confirmed, now)
  assert.equal(unavailable.samples.length, 0)
  assert.equal(unavailable.incidents[0].id, 'contact')
  assert.equal(unavailable.incidents[1].acknowledged, now + 1)
  const offline = observe(unavailable, { online: false, configured: true, cameras: [] }, now + 3)
  assert.equal(offline.incidents.length, 2)
  assert.equal(offline.history.length, 0)
  assert.deepEqual(offline.data, active.data)
  const restored = observe(offline, ready(camera()), now + 4)
  assert.equal(restored.incidents.length, 0)
  assert.equal(restored.history.length, 2)
  const recurrence = observe(restored, ready(camera({ preview: false })), now + 5)
  assert.equal(acknowledge(recurrence, 'cam01/preview', now, now + 6).incidents[0].acknowledged, undefined)
})

test('Deque bounds apply even with recurring faults and a permanently open wall', () => {
  let state = emptyMonitor
  for (let i = 0; i < 150; i++) state = observe(state, ready(camera({ gaps: i })), now + i)
  assert.equal(state.history.length, 50)
  assert.equal(state.samples.length, 60)
  assert.equal(state.samples.at(-1).queued, 1)
})

test('Setup, service notices and missing camera heartbeats do not imply successful capture', () => {
  const setup = { configured: false, online: false, cameras: [] }
  assert.equal(observe(emptyMonitor, setup, now).incidents.length, 0)
  const warning = observe(emptyMonitor, { ...ready(camera()), message: 'Worker stopped' }, now)
  assert.equal(warning.incidents[0].detail, 'Worker stopped')
  assert.equal(observe(warning, setup, now + 1).incidents[0].id, 'contact')
  assert.equal(observe(warning, ready(), now + 1).live, false)
})
