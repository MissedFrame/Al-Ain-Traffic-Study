import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import vm from 'node:vm'
import { renderToStaticMarkup } from 'react-dom/server'
import * as react from 'react'
import * as jsx from 'react/jsx-runtime'
import ts from 'typescript'
import { acceptClassSnapshot, liveMotorRows, mergeClassSnapshot, nextLiveSettings, normalizedDivider } from '../src/liveClassState.ts'
import { uiModules } from './uiModules.mjs'

const car = { track_id: 'session:42', confirmed: true, label: 'car' }
const frame = { session_id: 'session', source_time: { epoch: 'a' }, frame_id: 20, objects: [car] }
const vote = { track_id: car.track_id, epoch: 'a', frame_id: 10, revision: 2, study_class: 'LV', supporting_views: 3 }
const snapshot = { enabled: true, session_id: 'session', state: 'running', revision: 2, updates: [vote], metrics: {} }

test('live classes use their own passive GET and an explicit, JSON-encoded PUT', async t => {
  const source = (await readFile(new URL('../src/api.ts', import.meta.url), 'utf8'))
    .replace('import.meta.env.VITE_API_URL', "({ VITE_API_URL: 'http://live.test' }).VITE_API_URL")
  const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } }).outputText
  const api = await import('data:text/javascript;base64,' + Buffer.from(compiled).toString('base64'))
  const originalWindow = globalThis.window
  globalThis.window = globalThis
  t.after(() => { globalThis.window = originalWindow })
  const calls = []
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    calls.push([url, init.method ?? 'GET', init.body, init.cache])
    return { ok: true, json: async () => snapshot }
  })
  assert.deepEqual(await api.getLiveClasses(), snapshot)
  await api.setLiveClassesEnabled(true)
  await api.setLiveClassesEnabled(false)
  const url = 'http://live.test/api/analysis/live-classes'
  await api.getLiveClasses(undefined, false, snapshot)
  await api.getLiveClasses(undefined, true, snapshot)
  await api.setLiveClassesEnabled(false, {camera_id:'camera',divider:null})
  await api.setLiveClassesEnabled(true, {continuity:true})
  assert.deepEqual(calls.splice(3), [
    [url+'?after_session=session&after_revision=2','GET',undefined,'no-store'],
    [url+'?totals_only=true','GET',undefined,'no-store'],
    [url,'PUT','{"enabled":false,"camera_id":"camera","divider":null}',undefined],
    [url,'PUT','{"enabled":true,"continuity":true}',undefined],
  ])
  assert.deepEqual(calls, [[url, 'GET', undefined, 'no-store'], [url, 'PUT', '{"enabled":true}', undefined], [url, 'PUT', '{"enabled":false}', undefined]])
})

test('deltas require a matching baseline, retain latest revisions and retire old rows', () => {
  const initial={...snapshot,updates:Array.from({length:512},(_,i)=>({...vote,track_id:String(i)}))}
  const change={...snapshot,revision:3,delta:true,updates:[{...vote,track_id:'0',revision:3},vote]}
  assert.throws(()=>mergeClassSnapshot(undefined,change))
  assert.throws(()=>mergeClassSnapshot(initial,{...change,session_id:'changed'}))
  const merged=mergeClassSnapshot(initial,change)
  assert.equal(merged.updates.length,512)
  assert.equal(merged.updates[0].track_id,'2')
  assert.equal(merged.updates.at(-2).revision,3)
  assert.equal(mergeClassSnapshot(merged,{...change,updates:[]}).updates,merged.updates)
  assert.deepEqual(mergeClassSnapshot(merged,{...snapshot,updates:[],delta:false}).updates,[])
  assert.deepEqual(mergeClassSnapshot(merged,{...change,state:'unavailable'}).updates,[])
})

test('median endpoints must be finite, normalized and separated', () => {
  assert.deepEqual(normalizedDivider(['0','0','0.05','0']),[0,0,.05,0])
  assert.deepEqual(normalizedDivider(['1','1','0.5','0.2']),[1,1,.5,.2])
  for (const values of [['','','',''],['1','1','1'],['1','0','0.96','0'],['0','0','1','1.1'],['0','0','x','1']]) {
    assert.equal(normalizedDivider(values),null)
  }
})

test('preview and continuity changes preserve active divider and camera binding on full replacement PUT', () => {
  const before = {...snapshot,divider:[0,0,.5,.9],divider_camera_id:'camera',continuity:true}
  assert.deepEqual(nextLiveSettings(before,{preview_hz:10}),{camera_id:'camera',divider:before.divider,continuity:true,preview_hz:10})
  assert.deepEqual(nextLiveSettings({...before,preview_hz:10},{continuity:false}),{camera_id:'camera',divider:before.divider,continuity:false,preview_hz:10})
  assert.deepEqual(nextLiveSettings(before,{divider:null}),{camera_id:'camera',divider:null,continuity:true,preview_hz:null})
})

test('a delayed revision may update the track list on an unchanged frame without duplicating a vehicle', () => {
  const before = { ...snapshot, updates: [] }
  assert.equal(liveMotorRows(frame, before)[0].estimate, undefined)
  const revised = { ...vote, revision: 3, study_class: 'MV', frame_id: 18 }
  const current = liveMotorRows(frame, { ...snapshot, updates: [revised, vote, vote] })
  assert.deepEqual(current, [{ id: car.track_id, detector: 'car', estimate: revised }])
  assert.equal(frame.objects[0].label, 'car')
})

test('exclude future frames, stale epochs, unrelated IDs and malformed class updates', () => {
  for (const change of [
    { track_id: 'another:42' }, { epoch: 'b' }, { frame_id: 21 }, { frame_id: NaN },
    { revision: -1 }, { study_class: 'car' },
  ]) {
    const rows = liveMotorRows(frame, { ...snapshot, updates: [{ ...vote, ...change }] })
    assert.equal(rows[0].estimate, undefined)
  }
  for (const change of [{ state: 'unavailable' }, { state: 'warming' }, { enabled: false }, { session_id: 'next' }]) {
    assert.deepEqual(liveMotorRows(frame, { ...snapshot, ...change }), [])
  }
  assert.deepEqual(liveMotorRows({ ...frame, source_time: undefined }, snapshot), [])
})

test('only confirmed observed motor IDs receive a study estimate', () => {
  const objects = [
    { ...car, label: 'person' }, { ...car, label: 'bicycle' }, { ...car, confirmed: false },
    { ...car, observed: false }, { ...car, confirmed: undefined },
  ]
  assert.deepEqual(liveMotorRows({ ...frame, objects }, snapshot), [])
  for (const label of ['car', 'bus', 'truck', 'motorcycle']) {
    const rows = liveMotorRows({ ...frame, objects: [{ ...car, label }] }, { ...snapshot, state: 'degraded' })
    assert.equal(rows[0].detector, label)
  }
})

test('ignore old session or revision and tolerate unchanged revisions with new metrics', () => {
  assert.equal(acceptClassSnapshot(snapshot, 'session', 1), true)
  assert.equal(acceptClassSnapshot(snapshot, 'session', 2), true)
  assert.equal(acceptClassSnapshot(snapshot, 'session', 3), false)
  assert.equal(acceptClassSnapshot(snapshot, 'other', 0), false)
  assert.equal(acceptClassSnapshot(snapshot, null, -1), false)
  assert.equal(acceptClassSnapshot(null, 'session', 0), false)
  assert.equal(acceptClassSnapshot({ ...snapshot, updates: null }, 'session', 2), false)
  assert.equal(acceptClassSnapshot({ ...snapshot, enabled: false, session_id: null, revision: 0 }, null, -1), true)
  const stopped = { ...snapshot, state: 'stopped', session_id: null, updates: [], metrics: { rejected: 0 }, last_run: snapshot }
  assert.equal(acceptClassSnapshot(stopped, null, -1), true)
  assert.equal(acceptClassSnapshot(stopped, 'session', 2), false)
  assert.equal(acceptClassSnapshot({ ...stopped, state: 'warming', session_id: 'new', revision: 0, last_run: null }, 'new', -1), true)
  assert.equal(acceptClassSnapshot({ ...snapshot, state: 'disabled', enabled: false, updates: [] }, 'session', -1), true)
})

// Exercise the actual markup without starting camera capture or polling a server.
const imports = { react, 'react/jsx-runtime': jsx, './api': {}, './liveClassState': { liveMotorRows }, ...uiModules(jsx) }
const presentation = ts.transpileModule(await readFile(new URL('../src/LiveClasses.tsx', import.meta.url), 'utf8'), {
  fileName: 'LiveClasses.tsx',
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
})
const components = {}
vm.runInNewContext(presentation.outputText, { exports: components, require: key => imports[key] })

test('the active view removes provisional estimates for stalled or missing images and unavailable inference', () => {
  const render = (image, stalled, state, error = null) => renderToStaticMarkup(
    jsx.jsx(components.LiveClassTracks, { frame: image, view: { snapshot: { ...snapshot, state, error }, stalled } }),
  )
  assert.match(render(frame, false, 'running'), /#42.*car.*>LV</)
  assert.doesNotMatch(render(frame, true, 'running'), /#42/)
  assert.doesNotMatch(render(null, false, 'running'), /#42/)
  assert.doesNotMatch(render(frame, false, 'unavailable'), /#42/)
  for (const code of ['gpu_busy', 'runtime_missing', 'startup_failed', 'inference_failed', 'other_error']) {
    const html = render(frame, false, 'unavailable', code)
    assert.equal(html.includes(code), false)
    assert.match(html, /GPU|classifier/)
    assert.doesNotMatch(html, /#42/)
  }
})

test('event totals use persisted counts from the matching session, distinct from the current frame', () => {
  const totals = { LV: 1, MV: 0, HV: 0, MC: 0, UNKNOWN: 0, PENDING: 0, UNAVAILABLE: 1, total: 2 }
  const counts = { session_id: frame.session_id, measurement_status:{passages:'observed',turns:'observed'}, passages: totals, turns: { ...totals, LV: 0, total: 1 } }
  const render = (id, extra = {}, closed = true) => renderToStaticMarkup(jsx.jsx(components.LiveClassEvents, {
    run: { ...snapshot, state: 'stopped', session_id: id, counts, storage: { journaled: 1, pending: 2, dropped: 1, conflicts: 0 }, ...extra },
    closed,
  }))
  const html = render(frame.session_id)
  assert.match(html, /Last session.*Passages.*<strong>2<\/strong>.*Turns.*<strong>1<\/strong>/)
  assert.match(html, /Saved estimates may be incomplete/)
  assert.doesNotMatch(html, /Last session incomplete/)
  const failed = render(frame.session_id, { state: 'unavailable', error: 'gpu_busy' })
  assert.match(failed, /Last session incomplete.*Another job is using the GPU/)
  assert.doesNotMatch(failed, /gpu_busy/)
  assert.match(render(frame.session_id, { state: 'running' }), /Last session incomplete/)
  assert.match(render(frame.session_id, { metrics: { rejected: 2 } }), /2 rejected updates.*Last session incomplete/)
  assert.match(render(frame.session_id, { metrics: { rejected: 1 } }, false), /1 rejected update.*Live estimates may be incomplete/)
  assert.match(render(frame.session_id, { storage: { error: 'journal_unavailable' } }), /Check local storage/)
  assert.doesNotMatch(render('another'), /Passages/)
  const complete = {camera_id:'camera',export_eligible:true,storage:{pending:0},counts:{...counts,measurement_status:{passages:'partial',turns:'unconfigured'}}}
  const available=render(frame.session_id,complete)
  assert.match(available,/Partial coverage.*Not configured.*Download provisional report/)
  assert.doesNotMatch(available,/<strong>[12]<\/strong>/)
  assert.doesNotMatch(render(frame.session_id,{...complete,error:'interrupted'}),/Download provisional report/)
  assert.doesNotMatch(render(frame.session_id,{...complete,counts:{...counts,measurement_status:undefined}}),/<strong>/)
  assert.doesNotMatch(render(frame.session_id,complete,false),/Download provisional report/)
  assert.doesNotMatch(render(frame.session_id,{...complete,storage:{pending:1}}),/Download provisional report/)
})
