import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import vm from 'node:vm'
import * as react from 'react'
import * as jsx from 'react/jsx-runtime'
import { renderToStaticMarkup } from 'react-dom/server'
import ts from 'typescript'
import * as state from '../src/liveClassState.ts'
import { uiModules } from './uiModules.mjs'

const source = readFileSync(new URL('../src/LiveClasses.tsx', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, {
  fileName: 'LiveClasses.tsx',
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
}).outputText
const ui = uiModules(jsx)

function load(hooks = react, api = {}, globals = {}) {
  const imports = { react: hooks, 'react/jsx-runtime': jsx, './api': api, './liveClassState': state, ...ui }
  const components = {}
  vm.runInNewContext(compiled, { exports: components, require: key => imports[key], AbortController, ...globals })
  return components
}

const snapshot = {
  session_id: 'first', enabled: true, state: 'running', revision: 10, metrics: { scored: 5 },
  updates: [{ epoch: 'road', frame_id: 1, track_id: 'first:1', revision: 2, study_class: 'LV' }],
}
const stopped = { ...snapshot, session_id: null, state: 'stopped', updates: [], enabled: false,
  divider: [0.25, 0.1, 0.25, 0.8], divider_camera_id: 'camera', continuity: true, preview_hz: 10 }
const frame = { session_id: 'first', source_time: { epoch: 'road' }, frame_id: 2,
  objects: [{ track_id: 'first:1', confirmed: true, label: 'car' }] }

// Drive the real production hook with an explicit clock. Resolve requests even
// after an abort to exercise the generation checks independently of fetch.
function mount(t, session = 'first') {
  const reads = [], writes = [], values = [], timers = new Map()
  let now = 0, nextTimer = 0, cursor, effect, cleanup, dependencies
  let props = [true, session, false]
  function request(list, details) {
    const pending = Promise.withResolvers()
    list.push({ ...details, ...pending })
    return pending.promise
  }
  const api = {
    getLiveClasses: (signal, totals, previous) => request(reads, { signal, totals, previous }),
    setLiveClassesEnabled: (enabled, settings) => request(writes, { enabled, settings }),
  }
  const hooks = {
    useRef(initial) {
      const slot = cursor++
      return values[slot] ??= { current: initial }
    },
    useState(initial) {
      const slot = cursor++
      if (!(slot in values)) values[slot] = typeof initial === 'function' ? initial() : initial
      return [values[slot], value => { values[slot] = typeof value === 'function' ? value(values[slot]) : value }]
    },
    useEffect(fn, deps) {
      if (!dependencies || deps.some((value, i) => value !== dependencies[i])) {
        dependencies = deps
        effect = fn
      }
    },
  }
  const { useLiveClasses } = load(hooks, api, {
    performance: { now: () => now },
    window: {
      setTimeout(callback, delay) { timers.set(++nextTimer, { callback, delay }); return nextTimer },
      clearTimeout(id) { timers.delete(id) },
    },
  })
  function render(...next) {
    if (next.length) props = next
    cursor = 0
    const view = useLiveClasses(...props)
    if (effect) {
      cleanup?.()
      cleanup = effect()
      effect = null
    }
    return view
  }
  render()
  t.after(() => { cleanup?.(); assert.equal(timers.size, 0) })
  return {
    reads, writes, render,
    tick(elapsed) {
      assert.equal(timers.size, 1, 'No overlapping polls or orphaned timers')
      const [id, timer] = [...timers.entries()][0]
      timers.delete(id)
      now += elapsed ?? timer.delay
      void timer.callback()
      return timer.delay
    },
    async flush() { await new Promise(setImmediate); return render() },
  }
}

test('a delayed response from a retired session cannot overwrite a newer session', async t => {
  const h = mount(t)
  h.render(true, 'second', false)
  assert.equal(h.reads[0].signal.aborted, true)
  h.reads[1].resolve({ ...snapshot, session_id: 'second', revision: 0, updates: [] })
  await h.flush()
  h.reads[0].resolve(snapshot)
  const current = (await h.flush()).view.snapshot
  assert.equal(current.session_id, 'second')
  assert.deepEqual(current.updates, [])
  assert.equal(h.tick(), 250)
  assert.equal(h.reads[2].previous, current)
})

test('switching to Counts retires the row cursor and hidden views stop reads', async t => {
  const h = mount(t)
  h.reads[0].resolve(snapshot)
  await h.flush()
  h.tick()
  h.render(true, 'first', true)
  assert.equal(h.reads[1].signal.aborted, true)
  assert.equal(h.reads[2].previous, undefined)
  assert.equal(h.reads[2].totals, true)
  h.reads[2].resolve({ ...snapshot, updates: [] })
  await h.flush()
  assert.equal(h.tick(), 1000)
  h.render(false, 'first', true)
  assert.equal(h.reads[3].signal.aborted, true)
  h.reads[1].resolve(snapshot)
  h.reads[3].resolve(snapshot)
  assert.equal((await h.flush()).view, null)
  h.render(true, 'first', false)
  assert.equal(h.reads.length, 5)
  assert.equal(h.reads[4].previous, undefined)
})

test('a dropped GET, stale revision or orphaned delta forces a fresh read without replaying a write', async t => {
  const h = mount(t)
  h.reads[0].resolve(snapshot)
  await h.flush()
  h.tick()
  h.reads[1].resolve({ ...snapshot, revision: 9 })
  assert.equal((await h.flush()).view, null)
  assert.equal(h.tick(), 2000)
  assert.equal(h.reads[2].previous, undefined)
  h.reads[2].resolve({ ...snapshot, delta: true })
  assert.equal((await h.flush()).readError, true)
  h.tick()
  h.reads[3].reject(new Error('offline'))
  assert.equal((await h.flush()).view, null)
  h.tick()
  assert.equal(h.reads[4].previous, undefined)
  h.reads[4].resolve({ ...snapshot, revision: 12 })
  const recovered = await h.flush()
  assert.equal(recovered.readError, false)
  assert.equal(recovered.view.snapshot.revision, 12)
  assert.equal(h.writes.length, 0)
})

test('a second stale full response is rejected even after disconnect and navigating to Counts', async t => {
  const h = mount(t)
  h.reads[0].resolve(snapshot)
  await h.flush()
  const old = { ...snapshot, revision: 7, delta: false,
    updates: [{...snapshot.updates[0], study_class: 'HV', revision: 1}] }
  for (let i=1; i<=2; i++) {
    h.tick()
    h.reads[i].resolve(old)
    const stale = await h.flush()
    assert.equal(stale.view, null)
    assert.equal(stale.readError, true)
  }
  assert.equal(h.reads[2].previous, undefined)
  h.render(false, null, false)
  h.render(true, 'first', true)
  h.reads[3].resolve(old)
  assert.equal((await h.flush()).view, null)
  h.tick()
  h.reads[4].resolve({ ...snapshot, revision: 11, updates: [] })
  assert.equal((await h.flush()).view.snapshot.revision, 11)
  h.render(true, 'second', false)
  h.reads[5].resolve({ ...snapshot, session_id:'second', revision:0, updates:[] })
  assert.equal((await h.flush()).view.snapshot.revision, 0)
})

test('worker progress, not a changing poll revision, clears a stalled display', async t => {
  const h = mount(t)
  h.reads[0].resolve(snapshot)
  await h.flush()
  h.tick(3001)
  h.reads[1].resolve({ ...snapshot, revision: 11, delta: true, updates: [] })
  assert.equal((await h.flush()).view.stalled, true)
  h.tick()
  h.reads[2].resolve({ ...snapshot, revision: 12, delta: true, updates: [], metrics: { scored: 6 } })
  assert.equal((await h.flush()).view.stalled, false)
})

test('a lost settings acknowledgement is followed by one GET and never another PUT', async t => {
  const h = mount(t, null)
  h.reads[0].resolve(stopped)
  const before = await h.flush()
  h.tick()
  const saving = before.change(true)
  const blocked = h.render()
  assert.equal(blocked.saving, true)
  await blocked.change(false)
  assert.equal(h.reads[1].signal.aborted, true)
  assert.deepEqual(h.writes[0].settings, { camera_id: 'camera', divider: stopped.divider, continuity: true, preview_hz: 10 })
  h.writes[0].reject(new Error('lost acknowledgement'))
  await saving
  assert.equal(h.render().saving, false)
  h.reads[2].resolve({ ...stopped, enabled: true })
  h.reads[1].resolve(stopped)
  const after = await h.flush()
  assert.equal(after.view.snapshot.enabled, true)
  assert.equal(after.changeError, null)
  assert.equal(h.writes.length, 1)
  assert.equal(h.reads.length, 3)
})

test('a lost acknowledgement clears only when the entire applied configuration matches', async t => {
  const h = mount(t, null)
  h.reads[0].resolve(stopped)
  const before = await h.flush()
  const writing = before.change(false, {preview_hz:null})
  h.render()
  h.writes[0].reject(new Error('connection reset'))
  await writing
  const failure = h.render().changeError
  assert.ok(failure)
  const applied = {...stopped, preview_hz:null}
  for (const mismatch of [{enabled:true},{preview_hz:10},{continuity:false},{divider_camera_id:'other'},{divider:[0,0,.2,.7]}]) {
    h.reads.at(-1).resolve({...applied,...mismatch})
    assert.equal((await h.flush()).changeError, failure)
    h.tick()
  }
  h.reads.at(-1).resolve(applied)
  assert.equal((await h.flush()).changeError, null)
  assert.equal(h.writes.length, 1)
  assert.equal(state.matchesLiveSettings({...applied,divider:null,divider_camera_id:null},
    {enabled:false,continuity:true,preview_hz:null,divider:null,camera_id:'camera'}), true)
})

test('out-of-order row revisions, future frames and reused IDs never relabel the wrong image', () => {
  const vote = snapshot.updates[0]
  const newer = { ...vote, revision: 4, study_class: 'MV', frame_id: 3 }
  const merged = state.mergeClassSnapshot(snapshot, { ...snapshot, delta: true, revision: 12,
    updates: [newer, { ...vote, revision: 3, study_class: 'HV' }, vote] })
  assert.equal(state.liveMotorRows(frame, merged)[0].estimate, undefined)
  assert.equal(state.liveMotorRows({ ...frame, frame_id: 3 }, merged)[0].estimate.study_class, 'MV')
  const reset = state.mergeClassSnapshot(merged, { ...snapshot, revision: 13,
    updates: [{ ...vote, epoch: 'reconnected', revision: 1, study_class: 'MC' }] })
  assert.equal(state.liveMotorRows(frame, reset)[0].estimate, undefined)
  assert.equal(state.liveMotorRows({ ...frame, source_time: { epoch: 'reconnected' } }, reset)[0].estimate.study_class, 'MC')
})

const { LiveClassEvents, LivePictureQuality } = load()
const zero = { total: 0, LV: 0, MV: 0, HV: 0, MC: 0, UNKNOWN: 0, PENDING: 0, UNAVAILABLE: 0 }
function summary(status, extra = {}) {
  const run = { ...snapshot, state: 'stopped', camera_id: 'camera', storage: { pending: 0 }, ...extra,
    counts: { session_id: 'first', passages: zero, turns: zero, measurement_status: { passages: status, turns: 'observed' } } }
  return renderToStaticMarkup(jsx.jsx(LiveClassEvents, { run, closed: true }))
}

test('missing or incomplete coverage is distinct from a measured zero in adjacent rows', () => {
  for (const status of [undefined, 'unavailable', 'partial', 'no_coverage', 'unconfigured']) {
    const html = summary(status)
    assert.doesNotMatch(html.split('Turns')[0], /<strong>0/)
    assert.match(html, /Turns.*Observed.*<strong>0/)
  }
  assert.equal(summary('observed').match(/<strong>0/g).length, 2)
})

test('closed source gaps, rejected updates, interruptions and journal failures are visible', () => {
  const gaps = summary('observed', { metrics: { gaps_over_500ms: 2, max_gap_ms: 700, rejected: 3 } })
  assert.match(gaps, /2 source gaps over 500 ms.*700 ms.*Last session incomplete/)
  for (const error of ['interrupted', 'frame_writer_rejected']) {
    const html = summary('observed', { error })
    assert.match(html, /Last session incomplete/)
    assert.doesNotMatch(html, /Download provisional report/)
  }
  assert.doesNotMatch(gaps, /Download provisional report/)
  assert.match(summary('observed', { storage: { error: 'session_receipt_unavailable' } }), /could not be sealed/)
})

test('download requires a positive session verification, independent of older journal drops', () => {
  const download = /Download provisional report/
  assert.doesNotMatch(summary('observed'), download)
  const unsealed = summary('observed', { export_eligible:false, export_reason:'journal_unsealed',
    storage:{pending:0,dropped:1,error:'session_receipt_unavailable'} })
  assert.match(unsealed, /no verified closing record/)
  assert.doesNotMatch(unsealed, download)
  for (const reason of ['verification_pending','session_open','journal_unavailable','journal_integrity_failed',
    'journal_incomplete','event_counts_unavailable','frame_mismatch']) {
    const markup = summary('observed', {export_eligible:true, export_reason:reason})
    assert.doesNotMatch(markup, download)
    assert.equal(markup.includes(reason), false)
  }
  assert.match(summary('observed', {export_eligible:true,export_reason:null,storage:{pending:0,dropped:1}}), download)
  assert.doesNotMatch(summary('observed', {export_eligible:true,error:'interrupted'}), download)
  assert.doesNotMatch(summary('observed', {export_eligible:true,metrics:{rejected:1}}), download)
})

test('live and final quality warnings report observed time and UTC intervals, even with UVH disabled', () => {
  const quality = {state:'obstructed', samples:35, impaired_ms:1700, truncated:true, intervals:[
    {start_utc:'2026-12-15T12:45:00+04:00',impaired_ms:1700,max_gap_ms:801,issues:['obstructed','gap']},
  ]}
  const metrics = {gaps_over_500ms:1,max_gap_ms:801}
  const render = (picture_quality, closed=false) => renderToStaticMarkup(jsx.jsx(LivePictureQuality,
    {run:{enabled:false,picture_quality,metrics},closed,standalone:true}))
  const live = render(quality)
  assert.match(live, /Live picture check.*Possible obstruction.*Check the camera view/)
  assert.match(live, /35 samples.*1.7 s.*excluding source gaps/)
  assert.match(live, /1 source gap over 500 ms.*801 ms.*15-minute intervals/)
  assert.match(live, /2026-12-15 08:45.*Possible obstruction, Source gap.*Older flagged intervals are omitted/)
  assert.match(render(quality,true), /Final picture check.*Review the affected video/)
  for (const signal of ['blackout','whiteout','frozen']) {
    assert.match(render({...quality,state:signal}), /Check the camera view/)
  }
  assert.doesNotMatch(render({...quality,state:'ok'}), /Check the camera view/)
  const unsampled = render({...quality,state:'unknown',samples:0,impaired_ms:0},true)
  assert.match(unsampled, /No assessment.*No image samples available.*801 ms/)
  assert.doesNotMatch(unsampled, /0\.0 s|1\.7 s/)
  assert.match(render(undefined), /Longest gap 801 ms/)
  assert.doesNotMatch(summary('observed'), /Final picture check/)
})
