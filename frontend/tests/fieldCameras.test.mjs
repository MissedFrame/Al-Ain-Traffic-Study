import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { renderToStaticMarkup } from 'react-dom/server'
import * as jsxRuntime from 'react/jsx-runtime'
import { uiModules } from './uiModules.mjs'

const require = createRequire(import.meta.url)
const ts = require('typescript')
const ui = uiModules(jsxRuntime)
const compile = fileName => ts.transpileModule(readFileSync(new URL('../src/' + fileName, import.meta.url), 'utf8'), {
  fileName,
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
}).outputText
const code = compile('FieldCameras.tsx')
const surveyCode = compile('HsrSurvey.tsx')
const overlay = {}
Function('exports', compile('desktopOverlay.ts'))(overlay)
const wall = {}
Function('exports', compile('fieldWallState.ts'))(wall)
const readiness = {}
Function('require', 'exports', compile('SurveyReadiness.tsx'))(require, readiness)
function load(hooks, fetch, window) {
  const components = {}
  const resolve = name => name === 'react' ? hooks : name === './HsrSurvey' ? components
    : name === './desktopOverlay' ? overlay
    : name === './fieldWallState' ? wall
    : name === './SurveyReadiness' ? readiness : name.endsWith('.css') ? {} : ui[name] ?? require(name)
  Function('require', 'exports', surveyCode)(resolve, components)
  Function('require', 'exports', 'fetch', 'window', code)(resolve, components, fetch, window)
  return components
}

const { FieldOverview, validFieldStatus, parseFieldStatus } = load(require('react'))
function camera(id = 'cam01') {
  return {
    camera_id: id, name: 'Junction ' + id, state: 'recording', desired_running: true, epoch: 'epoch1',
    segments: 20, bytes: 1024 ** 2, free_bytes: 1024 ** 3, gaps: 3, restarts: 4, error: null,
    last_segment_at: '2026-01-01T12:02:15Z', last_frame_at: '2026-01-01T12:02:19Z', preview: true,
    analysis: { enabled: true, state: 'running', pending: 12, session_id: 'one', error: null,
      lag_seconds: 90, frames: 38, tracks: 11, crossings: 0, counts: { LV: 7, MV: 1, HV: 2, UNKNOWN: 1 }, uvh_samples: 23 },
  }
}
function idle(id) {
  const row = camera(id)
  return { ...row, preview: false, desired_running: false, state: 'stopped', analysis: { ...row.analysis, enabled: false, state: 'paused' } }
}
function status(...cameras) { return { configured: true, online: true, message: null, cameras } }
const render = (data, stale = false, permissions) => renderToStaticMarkup(jsxRuntime.jsx(FieldOverview, {
  data, stale, permissions, disabled: false, send() { throw new Error('Rendering must never issue a command') },
}))

test('Estimates use measured worker rates, shared queues and parallel workers only when online', () => {
  const rows = ['one', 'two', 'three'].map(id => {
    const row = camera(id)
    Object.assign(row.analysis, { worker_state: 'active', worker_id: id === 'three' ? 'b' : 'a',
      worker_seconds_per_video_second: 0.5, backlog_seconds: 32 })
    return row
  })
  assert.match(render(status(...rows)), /~32 s<\/strong> to process current queue/)
  assert.doesNotMatch(render(status(...rows), true), /process current queue/)
  rows[0].analysis.enabled = false
  assert.doesNotMatch(render(status(...rows)), /process current queue/)
  rows[0].analysis.worker_seconds_per_video_second = -1
  assert.equal(validFieldStatus(status(...rows)), false)
  const prepared = idle('cam01')
  Object.assign(prepared.analysis, { enabled: true, worker_prepared: true, worker_state: 'ready', pending: 0 })
  assert.match(render(status(prepared)), /Analysis ready for recording/)
  assert.doesNotMatch(render(status(prepared), true), /Analysis ready for recording/)
})

const archived = id => ({
  camera_id: id, name: 'Restored ' + id, catalog_only: true, segments: 5,
  state: 'stopped', desired_running: false, preview: false, until: null,
  analysis: { enabled: false, state: 'offline' },
})

test('An offline restore offers Review Studio without manufacturing camera telemetry or controls', () => {
  const cameras = Array.from({ length: 8 }, (_, i) => archived('cam0' + (i + 1)))
  const data = parseFieldStatus({ ...status(...cameras), online: false })
  assert.equal(data.online, false)
  assert.deepEqual(data.cameras, [])
  assert.deepEqual(data.archived.map(c => c.camera_id), cameras.map(c => c.camera_id))
  const view = render(data, false, ['view', 'operate'])
  assert.match(view, /offline catalog lists recordings for 8 cameras/)
  assert.match(view, /href="\/\?workspace=review"/)
  assert.doesNotMatch(view, /Start recording|All field cameras|capture gaps|FPS|0 B|<img/)
  assert.doesNotMatch(render(data), /workspace=review/)
  const normal = parseFieldStatus(status(camera()))
  assert.equal(normal.online, true)
  assert.equal(normal.cameras[0].state, 'recording')
  assert.deepEqual(normal.archived, [])
})

test('Catalog entries must be offline, disarmed and uniquely identified with actual clips', () => {
  const row = archived('cam01')
  const offline = (...entries) => parseFieldStatus({ ...status(...entries), online: false })
  assert.equal(parseFieldStatus(status(row)), undefined)
  assert.equal(offline(row, camera()), undefined)
  for (const invalid of [{ segments: 0 }, { camera_id: 'other' }, { preview: true },
    { desired_running: true }, { state: 'recording' }, { until: 10 }, { analysis: { enabled: true } }]) {
    assert.equal(offline({ ...row, ...invalid }), undefined)
  }
})

test('Dense recovery and shared worker rates are explicit and stale telemetry stays hidden', () => {
  const c = camera()
  Object.assign(c.analysis, { scene_profile: 'dense_recovery', requests: 3, batch_size: 1, worker_id: 'lane1',
    worker_processing_fps: 38.312, worker_pool_size: 3, worker_pool_online: 2, worker_pool_unavailable: 1, worker_camera_count: 4 })
  assert.equal(validFieldStatus(status(c)), true)
  assert.match(render(status(c)), /Workers ready · 2\/3.*1 unavailable.*Worker average 38.31 FPS.*Dense recovery/)
  assert.doesNotMatch(render({...status(c), online: false}), /Workers ready|Worker average/)
  for (const invalid of [{worker_processing_fps: -1}, {worker_camera_count: 0.1}, {scene_profile:'toString'}]) {
    assert.equal(validFieldStatus(status({...c, analysis: {...c.analysis, ...invalid}})), false)
  }
})

test('An all-unknown session warns the operator without flagging empty or mixed sessions', () => {
  const c = camera()
  const warning = /All tracks in this session are unclassified/
  assert.doesNotMatch(render(status(c)), warning)
  Object.assign(c.analysis, { counts: { UNKNOWN: 11 }, scene_profile: 'overhead_precision' })
  assert.match(render(status(c)), warning)
  c.analysis.session_id = null
  assert.doesNotMatch(render(status(c)), warning)
  Object.assign(c.analysis, { session_id: 'two', tracks: 0, counts: {} })
  assert.doesNotMatch(render(status(c)), warning)
})

test('Desktop field controls keep project and review links in the current window and exports as downloads', () => {
  const setup = render({ ...status(), configured: false, online: false }, false, ['view'])
  assert.match(setup, /href="\/\?workspace=projects"/)
  const ready = render(status(camera()), false, ['view', 'export'])
  assert.match(ready, /Review unknown classes/)
  const known = camera()
  known.analysis.counts.UNKNOWN = 0
  assert.doesNotMatch(render(status(known), false, ['view']), /Review unknown classes/)
  assert.match(ready, /href="\/\?workspace=review"/)
  assert.match(ready, /href="[^"]+\/export" download/)
  assert.doesNotMatch(setup + ready, /target="_blank"/)
  assert.doesNotMatch(render(status(camera())), /href="\/\?workspace=review"/)
})

test('Eight desktop cameras share a review shortcut and keep diagnostics folded away from stop controls', () => {
  const cameras = Array.from({ length: 8 }, (_, n) => camera('cam0' + (n + 1)))
  const running = status(...cameras)
  const view = render(running, false, ['view', 'operate', 'export'])
  assert.equal((view.match(/workspace=review/g) ?? []).length, 1)
  assert.equal((view.match(/<summary>Camera details/g) ?? []).length, 8)
  assert.equal((view.match(/Download analysis evidence · cam/g) ?? []).length, 8)
  const visible = view.replace(/<details\b[^>]*>.*?<\/details>/gs, '')
  assert.equal((visible.match(/Stop recording · cam/g) ?? []).length, 8)
  assert.equal((visible.match(/Pause analysis · cam/g) ?? []).length, 8)
  assert.match(visible, /Stop all recordings.*Pause all analysis/)
  assert.doesNotMatch(visible, /Start recording|Record and analyze|Last clip FPS|Inference settings|Review group action/)
  assert.doesNotMatch(render(running, false, ['view']), /<button|\/export"|All field cameras/)
})

test('Idle cameras prioritize recording and keep analysis opt-in', () => {
  const view = render(status(idle('cam01'), idle('cam02')))
  assert.match(view, /Record and analyze all/)
  assert.match(view, /<summary>Analysis options<\/summary>.*Start analysis · cam01.*Record and analyze · cam01/)
  const visible = view.replace(/<details\b[^>]*>.*?<\/details>/gs, '')
  assert.doesNotMatch(visible, /field-camera__preview|Recording stopped/)
  assert.match(view, /Last frame/)
  assert.match(render(status(camera())), /field-camera__preview/)
  assert.match(visible, /Start recording on all/)
  assert.match(visible, /Start recording · cam01/)
  assert.doesNotMatch(visible, /Record and analyze|Start analysis|Stop recording|Pause analysis/)
  assert.doesNotMatch(render(status(idle('cam01'))), /All field cameras/)
})

test('Owner setup is distinguishable from a stopped service with no snapshots', () => {
  const empty = render({ configured: false, online: false, message: null, cameras: [] })
  assert.match(empty, /No field cameras configured.*data\/field\/cameras.json.*Start Field Cameras/)
  assert.doesNotMatch(empty, /CPU requests|UVH-26|two-request profile/)
  assert.doesNotMatch(empty, /<button|<img/)
  const offline = render({ ...status(), online: false, message: 'Start Field Cameras in VS Code.' })
  assert.match(offline, /Field service offline.*Start Field Cameras/)
  assert.doesNotMatch(offline, /No field cameras configured/)
})

test('Ten camera tiles display independent class counts, timing and same-origin evidence paths', () => {
  const all = status(...Array.from({ length: 10 }, (_, n) => camera('cam' + String(n + 1).padStart(2, '0'))))
  all.cameras[1].analysis.crossings = null
  all.cameras[1].analysis.failed = 4
  all.cameras[1].analysis.lag_seconds = null
  assert.equal(validFieldStatus(all), true)
  const html = render(all)
  assert.equal((html.match(/<article /g) ?? []).length, 10)
  assert.equal((html.match(/<img /g) ?? []).length, 10)
  assert.match(html, /10 \/ 10.*120<\/strong> queued clips.*30<\/strong> capture gaps/)
  assert.match(html, /src="\/api\/field\/cam10\/preview\?v=/)
  assert.match(html, /href="\/api\/field\/cam01\/export"/)
  assert.match(html, /Capture gaps<\/dt><dd[^>]*>3<\/dd>/)
  assert.match(html, /Crossings<\/dt><dd>0<\/dd>/)
  assert.match(html, /Crossings<\/dt><dd>—<\/dd>/)
  assert.match(html, /LV<\/dt><dd>7.*Unknown<\/dt><dd>1/)
  assert.match(html, /1.5 min/)
  assert.match(html, /Segments that failed analysis · 4/)
  assert.doesNotMatch(html, /NaN|undefined|rtsp:/)
})

test('All 22 cameras fit the wall, controls and worker telemetry without duplicate shortcuts', () => {
  const all = status(...Array.from({length: 22}, (_, i) => camera('cam' + String(i + 1).padStart(2, '0'))))
  all.cameras[21].analysis.worker_camera_count = 22
  assert.equal(parseFieldStatus(all).cameras.length, 22)
  const view = renderWall(all)
  assert.equal(view.match(/data-camera-id=/g).length, 22)
  assert.equal(view.match(/aria-keyshortcuts="[0-9]"/g).length, 10)
  assert.match(view, /data-camera-id="cam22"/)
  assert.match(render(all), /href="\/api\/field\/cam22\/export"/)
  all.cameras[21].analysis.worker_camera_count = 23
  assert.equal(parseFieldStatus(all), undefined)
})

test('Invalid IDs, duplicates, missing analysis, malformed counters and excess camera count fail closed', () => {
  for (const id of ['../cam01', 'cam00', 'cam23', 'cam1', 'all', 'cam02?secret', 'https://invalid.host/']) {
    assert.equal(validFieldStatus(status(camera(id))), false)
  }
  assert.equal(validFieldStatus(status(camera(), camera())), false)
  assert.equal(validFieldStatus(status({ ...camera(), analysis: null })), false)
  assert.equal(validFieldStatus(status({ ...camera(), gaps: -1 })), false)
  assert.equal(validFieldStatus(status(...Array(23).fill(camera()))), false)
})

test('Wall metadata accepts only valid sealed clip IDs, timestamps and finite capacity', () => {
  const row = camera()
  row.latest_clip = { id: 21, started: row.last_segment_at, seconds: 5 }
  row.archive_remaining_seconds = 0
  row.preview_configured = true
  row.preview_at = row.last_frame_at
  row.segment_seconds = 5
  assert.equal(validFieldStatus(status(row)), true)
  for (const patch of [
    { id: '../cam02/focus' }, { id: 1.2 }, { id: -1 }, { started: 'bad date' }, { seconds: -2 },
  ]) assert.equal(validFieldStatus(status({ ...row, latest_clip: { ...row.latest_clip, ...patch } })), false)
  for (const patch of [
    { preview_configured: 'yes' }, { preview_at: 123 }, { segment_seconds: 0 }, { archive_remaining_seconds: Infinity },
  ]) assert.equal(validFieldStatus(status({ ...row, ...patch })), false)
})

test('Offline and failed polls suppress preview, disable controls and preserve evidence access', () => {
  for (const stale of [true, false]) {
    const html = render({ ...status(camera()), online: stale }, stale)
    assert.match(html, /Last known/)
    assert.match(html, /href="\/api\/field\/cam01\/export"/)
    assert.doesNotMatch(html, /<img|All field cameras|<button(?![^>]*disabled)/)
  }
})

test('A command receipt cannot confirm a stopped, stale or refused recording', () => {
  const { confirmation } = load(require('react'))
  const intent = { action: 'record_analyze', requestId: 'abc' }
  const row = { ...camera(), state: 'stopped', desired_running: false, until: Date.now()/1000 + 60,
    command: { request_id: 'abc', action: 'record_analyze' } }
  assert.equal(confirmation(intent, row), 'waiting')
  assert.equal(confirmation(intent, { ...row, state: 'error' }), 'failed')
  assert.equal(confirmation(intent, camera()), 'pending')
  assert.equal(confirmation(intent, { ...camera(), command: row.command }), 'applied')
})

test('Live results, backfilled segments, assignments and shift tools are distinct', () => {
  const row = idle('cam01')
  Object.assign(row.analysis, { worker_id: 'gpu02', batch_size: 4, requests: 2, crossing_review: true,
    latest_live_at: '2026-04-01T12:00:00Z', latest_recovery_at: '2026-04-01T09:30:00Z', recovery_pending: 3 })
  const html = render(status(row))
  assert.match(html, /Worker gpu02.*2 CPU requests · UVH-26 batch 4 · Crossing review on/)
  assert.doesNotMatch(html, /Production default/)
  assert.match(render(status(idle('cam02'))), /Inference settings unavailable/)
  assert.match(html, /Live results.*Latest recovery.*3 recovery clips queued/)
  assert.match(html, /Review shifts · cam01/)
  assert.doesNotMatch(render(status(camera())), /Review shifts · cam01/)
})

test('Model startup is a temporary status and genuine analysis errors take priority', () => {
  const row = camera()
  const message = 'Loading shared detector and UVH-26.'
  Object.assign(row.analysis, { state: 'processing', worker_message: message })
  assert.equal(validFieldStatus(status(row)), true)
  const warmup = render(status(row))
  assert.match(warmup, /ns-status--warning.*Processing/)
  assert.match(warmup, /role="status">Loading shared detector and UVH-26\./)
  assert.doesNotMatch(warmup, /ns-status--critical|field-camera__error/)
  assert.doesNotMatch(render(status(row), true), /Loading shared detector/)
  row.analysis.error = 'Worker failed'
  const failed = render(status(row))
  assert.match(failed, /ns-status--critical.*Processing.*field-camera__error">Worker failed/)
  assert.doesNotMatch(failed, /Loading shared detector/)
  Object.assign(row.analysis, { worker_message: null, error: null })
  assert.match(render(status(row)), /ns-status--ok.*Processing/)
  row.analysis.worker_message = {}
  assert.equal(validFieldStatus(status(row)), false)
})

test('Older two-request field settings remain a fallback and keep historical result labels', () => {
  const row = idle('cam01')
  const defaults = { batch_size: 1, requests: 2, crossing_review: false }
  Object.assign(row.analysis, defaults, { worker_id: 'local', latest_result_profile: defaults })
  assert.equal(validFieldStatus(status(row)), true)
  const html = render(status(row))
  assert.match(html, /Worker local.*Previous default · Two-request fallback.*2 CPU requests · UVH-26 batch 1 · Crossing review off/)
  assert.doesNotMatch(html, /Latest result ·|Production default/)
  row.analysis.requests = 1
  const legacy = render(status(row))
  assert.match(legacy, /1 CPU request · UVH-26 batch 1/)
  assert.match(legacy, /Latest result · 2 CPU requests · UVH-26 batch 1/)
  assert.doesNotMatch(legacy, /Production default/)
  row.analysis.latest_result_profile = null
  assert.equal(validFieldStatus(status(row)), true)
  assert.doesNotMatch(render(status(row)), /Latest result ·/)
  row.analysis.requests = 2
  row.analysis.crossing_review = true
  assert.doesNotMatch(render(status(row)), /Production default/)
  for (const invalid of [{ batch_size: 2 }, { requests: 0 }, { requests: '2' }, { crossing_review: 'on' }]) {
    row.analysis.latest_result_profile = invalid
    assert.equal(validFieldStatus(status(row)), false)
    assert.equal(validFieldStatus(status({ ...row, analysis: { ...row.analysis, latest_result_profile: null, ...invalid } })), false)
  }
})

test('Fleet backlog totals queued media, uses the oldest pending camera and never adds per-clip FPS', () => {
  const rows = Array.from({ length: 10 }, (_, n) => camera('cam' + String(n + 1).padStart(2, '0')))
  for (const [n, row] of rows.entries()) {
    Object.assign(row.analysis, { pending: 2, backlog_seconds: 8, oldest_pending_seconds: n + 1,
      result_delay_seconds: 1.23, processing_fps: 33.375 })
  }
  const data = status(...rows)
  assert.equal(validFieldStatus(data), true)
  const html = render(data)
  assert.match(html, /20<\/strong> queued clips.*1\.3 min<\/strong> video queued.*10 s<\/strong> oldest · cam10/)
  assert.match(html, /Video queued<\/dt><dd>8 s.*Oldest clip<\/dt><dd>1 s/)
  assert.match(html, /Last clip FPS<\/dt><dd>33\.38.*Result delay<\/dt><dd>1\.2 s/)
  assert.doesNotMatch(html, /333\.75|1\.5 min/)
  rows[9].analysis.oldest_pending_seconds = null
  rows[9].analysis.backlog_seconds = null
  assert.doesNotMatch(render(data), /<\/strong> oldest ·|<\/strong> video queued/)
  rows[9].analysis.pending = 0
  assert.match(render(data), /1\.2 min<\/strong> video queued.*9 s<\/strong> oldest · cam09/)
  assert.doesNotMatch(render(data, true), /<\/strong> oldest ·|<\/strong> video queued/)
})

test('A drained queue, missing telemetry and a real zero delay stay distinguishable', () => {
  const row = idle('cam01')
  Object.assign(row.analysis, { pending: 0, backlog_seconds: 0, oldest_pending_seconds: null,
    processing_fps: null, result_delay_seconds: 0 })
  const html = render(status(row))
  assert.match(html, /Video queued<\/dt><dd>0 s.*Oldest clip<\/dt><dd>—/)
  assert.match(html, /Last clip FPS<\/dt><dd>—.*Result delay<\/dt><dd>0 s/)
  assert.doesNotMatch(html, /<\/strong> oldest ·|<\/strong> video queued/)
  row.analysis.result_delay_seconds = 0.02
  assert.match(render(status(row)), /Result delay<\/dt><dd>&lt;0.1 s/)
})

test('Comparison keeps ten workers and camera metrics aligned without exposing stale speeds as live', () => {
  const rows = Array.from({ length: 10 }, (_, n) => {
    const row = camera('cam' + String(n + 1).padStart(2, '0'))
    Object.assign(row.analysis, { worker_state: 'active', worker_id: 'lane' + n,
      processing_fps: 23 + n, oldest_pending_seconds: 12 + n, backlog_seconds: 34 + n, result_delay_seconds: 3 + n })
    return row
  })
  const html = render(status(...rows))
  assert.match(html, /Compare camera performance \(10\)/)
  const table = html.split('<table aria-label="Live camera performance">')[1].split('</table>')[0]
  const body = table.split('<tbody>')[1].split('</tr>').filter(row => row.includes('scope="row"'))
  assert.equal(body.length, 10)
  assert.match(body[9], /cam10.*lane9.*Active.*43 s.*21 s.*32\.00.*12 s/)
  assert.equal(render(status(...rows), true).includes('Live camera performance'), false)
  assert.equal(render(status(camera())).includes('Live camera performance'), false)
})

test('Only the complete three-request profile is marked as the production default', () => {
  const row = camera()
  const production = { requests: 3, batch_size: 1, crossing_review: false, compact_prepare: true, capacity_profile: true }
  for (const detector_backend of ['openvino', undefined]) {
    Object.assign(row.analysis, production, { detector_backend })
    assert.match(render(status(row)), /Production default · OpenVINO.*3 CPU requests · UVH-26 batch 1 · Parallel preparation · Crossing review off/)
  }
  for (const changes of [{ requests: 2 }, { batch_size: 4 }, { detector_backend: 'cuda' }, { crossing_review: true },
    { compact_prepare: false }, { capacity_profile: false }, { compact_prepare: undefined },
    { capacity_profile: undefined }, { crossing_review: undefined }, { requests: undefined }, { batch_size: undefined }]) {
    Object.assign(row.analysis, production, { detector_backend: 'openvino' }, changes)
    assert.doesNotMatch(render(status(row)), /Production default|Two-request fallback/)
  }
  Object.assign(row.analysis, { requests: 2, batch_size: 1, crossing_review: false, compact_prepare: false,
    capacity_profile: false, latest_result_profile: { requests: 3, batch_size: 1, crossing_review: false, compact_prepare: true } })
  assert.match(render(status(row)), /Two-request fallback.*Latest result · 3 CPU requests · UVH-26 batch 1 · Parallel preparation/)
})

test('Capacity settings and CUDA detection stay distinct from saved CPU results and production', () => {
  const row = camera()
  const previous = { requests: 2, batch_size: 1, crossing_review: false }
  Object.assign(row.analysis, previous, { latest_result_profile: previous, capacity_profile: true })
  assert.match(render(status(row)), /Capacity trial/)
  assert.doesNotMatch(render(status(row)), /Production default|Latest result ·/)
  Object.assign(row.analysis, { requests: 3, compact_prepare: true, detector_backend: 'openvino' })
  assert.equal(validFieldStatus(status(row)), true)
  assert.match(render(status(row)), /Production default.*3 CPU requests · UVH-26 batch 1 · Parallel preparation.*Latest result · 2 CPU requests/)
  Object.assign(row.analysis, { requests: 1, detector_backend: 'cuda' })
  assert.equal(validFieldStatus(status(row)), true)
  assert.match(render(status(row)), /Capacity trial.*CUDA detector · UVH-26 batch 1 · Parallel preparation/)
  assert.doesNotMatch(render(status(row)), /1 CPU request|Production default/)
  row.analysis.latest_result_profile = { requests: 1, batch_size: 1, crossing_review: false, detector_backend: 'cuda' }
  assert.match(render(status(row)), /Latest result · CUDA detector · UVH-26 batch 1 · Crossing review off/)
})

test('Worker readiness and tracking replay are independent of backfilled footage and disappear when stale', () => {
  const row = camera()
  Object.assign(row.analysis, { worker_id: null, worker_state: 'cold', worker_mode: 'local' })
  assert.match(render(status(row)), /Worker local.*Unassigned/)
  assert.doesNotMatch(render(status(row)), /Not loaded/)
  Object.assign(row.analysis, { worker_id: 'north', state: 'queued', worker_state: 'warming' })
  assert.match(render(status(row)), /Worker north.*Warming up/)
  Object.assign(row.analysis, { recovered_segments: 17, worker_state: 'recovering', recovery_pending: 2 })
  const html = render(status(row))
  assert.match(html, /Worker north.*Restoring tracking.*Clips replayed by this worker · 17/)
  assert.match(html, /Awaiting recovered results.*2 recovery clips queued/)
  assert.doesNotMatch(html, /Only recovered results available|ns-status--critical/)
  assert.doesNotMatch(render(status(row), true), /Restoring tracking|Clips replayed by this worker/)
  row.analysis.worker_state = 'unavailable'
  assert.match(render(status(row)), /ns-status--critical.*Worker north.*Unavailable/)
})

test('Scene comparisons show the selected and last completed camera profiles separately', () => {
  const row = camera()
  const common = { requests: 3, batch_size: 1, compact_prepare: true, capacity_profile: true, crossing_review: false }
  for (const [scene_profile, label] of [['dense', 'Dense traffic'], ['overhead', 'Overhead · VisDrone'], ['coverage', 'Extra UVH views'], ['hsr_precision', 'HSR precision'], ['dense_precision', 'Dense precision'], ['parallel_precision', 'Parallel inference'], ['overhead_precision', 'Overhead precision'], ['overhead_consensus', 'Overhead consensus']]) {
    Object.assign(row.analysis, common, { scene_profile, latest_result_profile: common })
    assert.ok(validFieldStatus(status(row)))
    const html = render(status(row))
    assert.ok(html.includes(label))
    assert.match(html, /Scene comparison · OpenVINO/)
    assert.doesNotMatch(html, /Production default/)
  }
  row.analysis.scene_profile = 'misspelled'
  assert.equal(validFieldStatus(status(row)), false)
})

test('Invalid profile extensions and telemetry fail closed', () => {
  for (const value of [{ compact_prepare: 1 }, { detector_backend: 'gpu' }, { requests: 4 }, { requests: '3' }]) {
    const row = camera()
    row.analysis.latest_result_profile = value
    assert.equal(validFieldStatus(status(row)), false)
    Object.assign(row.analysis, { latest_result_profile: null }, value)
    assert.equal(validFieldStatus(status(row)), false)
  }
  for (const bad of [{ worker_state: 'constructor' }, { worker_pool_size: 12 }, { capacity_profile: 1 }, { recovered_segments: 1.5 },
    { backlog_seconds: -1 }, { oldest_pending_seconds: '0' }, { result_delay_seconds: -1 },
    { processing_fps: Infinity }, { processing_fps: '12' }, { lag_seconds: -1 }]) {
    const row = camera()
    Object.assign(row.analysis, bad)
    assert.equal(validFieldStatus(status(row)), false)
  }
})

// A minimal hook harness records requests and schedules the next poll only after the current one settles.
async function panel(data, postStatus = 202, survey, failSurveyWrite = false, permissions, shifts = ['morning']) {
  let effect, cleanup, cursor = 0
  const slots = [], requests = [], timers = new Map()
  const tick = () => new Promise(resolve => setImmediate(resolve))
  const hooks = {
    useState(value) {
      const i = cursor++
      if (!(i in slots)) slots[i] = value
      return [slots[i], next => { slots[i] = typeof next === 'function' ? next(slots[i]) : next }]
    },
    useRef(value) {
      const i = cursor++
      return slots[i] ??= { current: value }
    },
    useEffect(start) { effect = start },
  }
  const window = {
    setTimeout(fn) { timers.set(1, fn); return 1 },
    clearTimeout(id) { timers.delete(id) },
  }
  const fetch = async (path, options) => {
    requests.push({ path, ...options })
    if (path.startsWith('/api/field/hsr')) {
      if (options.method === 'POST') return { ok: !failSurveyWrite, json: async () => failSurveyWrite
        ? { detail: 'Clock check failed' } : { message: 'Request received' } }
      return { ok: true, json: async () => survey }
    }
    if (path.endsWith('/shifts')) return { ok: true, json: async () => ({ items: shifts.map(shift_id => ({
      shift_id, start_utc: '2027-01-12T02:00:00Z', segments: 1, incomplete: 0,
    })) }) }
    if (path.includes('/review?')) return { ok: true, json: async () => ({
      scope: { shift_id: new URLSearchParams(path.split('?')[1]).get('shift_id'), sessions: 1, tracks: 1, events: 0, line: null },
      total: 1, reviewed: 0, crossing_classes: {}, next_cursor: null,
      items: [{ session_id: 'session', track_id: 10, revision: 0, automatic: 'LV', manual: null,
        conflict: 0, reason: 'survey_movement', crossings: 0, movements: 1, frame: null,
        origin: 'live', started: '2027-01-12T02:00:00Z', reviewer: null }],
    }) }
    if (options.method === 'POST') return { status: postStatus, json: async () => ({ accepted: postStatus === 202, request_id: 'issued' }) }
    return { ok: true, json: async () => data }
  }
  const { FieldCameras } = load(hooks, fetch, window)
  function tree() {
    cursor = 0
    const nodes = []
    function visit(node) {
      if (Array.isArray(node)) return node.forEach(visit)
      if (!node?.props) return
      if (typeof node.type === 'function') return visit(node.type(node.props))
      nodes.push(node)
      visit(node.props.children)
    }
    visit(FieldCameras({ permissions }))
    return nodes
  }
  async function poll() {
    cleanup?.()
    tree()
    cleanup = effect()
    await tick()
  }
  function button(label) {
    return tree().find(({ type, props }) => type === 'button' &&
      (props['aria-label'] === label || props.children === label))?.props
  }
  function choose(action) { tree().find(n => n.type === 'select').props.onChange({ target: { value: action } }) }
  await poll()
  return { requests, tick, poll, button, choose, timers, tree, close() { cleanup?.() } }
}

test('Field controls identify queue growth across polls and give reversible advice without sending commands', async () => {
  const row = { ...camera(), segment_seconds: 6 }
  Object.assign(row.analysis, { state: 'processing', worker_state: 'active', worker_id: 'cpu',
    pending: 7, oldest_pending_seconds: 26, result_delay_seconds: 22, processing_fps: 75 })
  const data = status(row)
  const first = render(data)
  assert.match(first, /role="status">Analysis behind on cam01/)
  assert.match(first, /Oldest clip 26 s.*Last result delay 22 s/)
  assert.match(first, /Recording runs independently.*Pause analysis.*queued clips.*Start analysis/)
  assert.doesNotMatch(first, /Possible analysis overload/)
  assert.doesNotMatch(render(data, true), /Analysis behind|Possible analysis overload/)
  const view = await panel(data)
  const warning = () => view.tree().filter(n => n.props.role === 'status')
    .some(n => renderToStaticMarkup(n).includes('Possible analysis overload on cam01'))
  assert.equal(warning(), false)
  Object.assign(row.analysis, { oldest_pending_seconds: 33, pending: 9 })
  await view.timers.get(1)()
  assert.equal(warning(), true)
  row.analysis.enabled = false
  await view.timers.get(1)()
  assert.equal(warning(), false)
  assert.ok(view.requests.every(r => !r.method))
  view.close()
})

test('Only the browser needs a wall link and healthy automatic polling needs no manual retry', async () => {
  for (const permissions of [undefined, ['view', 'operate']]) {
    const view = await panel(status(camera()), 202, undefined, false, permissions)
    assert.equal(view.tree().some(n => n.props.href === '/?workspace=wall'), !permissions)
    assert.equal(view.button('Retry now'), undefined)
    assert.equal(view.requests.length, 1)
    view.close()
  }
})

test('Desktop setup prioritizes Projects and keeps survey disarm available without cameras', async () => {
  const view = await panel({ configured: false, online: false, cameras: [] }, 202,
    { configured: false, scheduler_enabled: true }, false, ['view', 'operate'])
  const nodes = view.tree()
  const setup = nodes.findIndex(n => n.props.href === '/?workspace=projects' && n.props.children === 'Open Projects')
  assert.ok(setup >= 0 && setup < nodes.findIndex(n => n.type === 'button' && n.props['aria-label'] === 'HSR traffic survey'))
  view.button('HSR traffic survey').onClick()
  await view.tick()
  assert.equal(view.button('Disable schedule').disabled, false)
  assert.equal(view.tree().filter(n => n.props.href === '/?workspace=projects').length, 1)
  assert.equal(view.tree().some(n => n.type === 'code'), false)
  assert.equal(posts(view).length, 0)
  view.close()
})

test('Opening and refreshing only read status. Closing cancels the next poll.', async () => {
  const view = await panel(status(idle('cam01')))
  assert.equal(view.timers.size, 1)
  await view.timers.get(1)()
  assert.equal(view.requests.length, 2)
  assert.ok(view.requests.every(r => r.path === '/api/field' && !r.method && r.mode === 'same-origin' && r.cache === 'no-store'))
  view.close()
  assert.equal(view.timers.size, 0)
  assert.ok(view.requests.every(r => r.signal.aborted))
})

test('All-camera actions require explicit confirmation, support cancel and reject double clicks', async () => {
  const actions = {
    record: 'Start recording on all', record_analyze: 'Record and analyze all', analyze: 'Start analysis on all',
    stop: 'Stop all recordings', pause: 'Pause all analysis',
  }
  for (const [action, label] of Object.entries(actions)) {
    const view = await panel(status(idle('cam01'), camera('cam02')))
    assert.equal(view.button('Confirm for all cameras'), undefined)
    view.button(label).onClick()
    view.button('Cancel').onClick()
    assert.equal(view.requests.length, 1)
    view.button(label).onClick()
    const confirm = view.button('Confirm for all cameras')
    assert.equal(confirm.disabled, false)
    confirm.onClick()
    confirm.onClick()
    await view.tick()
    const writes = view.requests.filter(r => r.method === 'POST')
    assert.equal(writes.length, 1)
    assert.equal(writes[0].path, '/api/field/control')
    assert.deepEqual(JSON.parse(writes[0].body), { camera_id: 'all', action })
    assert.equal(view.button(label).disabled, true)
    view.close()
  }
})

test('An individual command targets only that camera. 202 remains pending until confirmed by status.', async () => {
  const data = status(idle('cam01'), idle('cam02'))
  const view = await panel(data)
  view.button('Record and analyze · cam02').onClick()
  await view.tick()
  await view.poll()
  assert.deepEqual(JSON.parse(view.requests[1].body), { camera_id: 'cam02', action: 'record_analyze' })
  assert.equal(view.button('Start recording · cam02').disabled, true)
  data.cameras[1] = { ...camera('cam02'), command: { request_id: 'stale', action: 'record_analyze' } }
  await view.poll()
  assert.equal(view.button('Stop recording · cam02').disabled, true)
  data.cameras[1].command.request_id = 'issued'
  await view.poll()
  assert.equal(view.button('Stop recording · cam02').disabled, false)
  assert.equal(view.button('Pause analysis · cam02').disabled, false)
  assert.equal(view.button('Start recording · cam01').disabled, false)
  assert.equal(view.requests.filter(r => r.method === 'POST').length, 1)
  view.close()
})

test('A scheduled recording can be canceled while a relay outage keeps the recorder stopped', async () => {
  const row = { ...idle('cam01'), until: Date.now() / 1000 + 180 }
  const data = status(row)
  assert.equal(validFieldStatus(data), true)
  assert.match(render(data), /Waiting to record.*Recording requested until/)
  const view = await panel(data)
  assert.equal(view.button('Stop all recordings'), undefined)
  assert.equal(view.button('Stop recording · cam01').disabled, false)
  assert.equal(view.button('Start recording · cam01'), undefined)
  view.button('Stop recording · cam01').onClick()
  await view.tick()
  await view.poll()
  assert.deepEqual(JSON.parse(view.requests[1].body), { camera_id: 'cam01', action: 'stop' })
  assert.equal(view.button('Stop recording · cam01').disabled, true)
  row.until = null
  row.command = { request_id: 'issued', action: 'stop' }
  await view.poll()
  assert.equal(view.button('Start recording · cam01').disabled, false)
  view.close()
})

test('A rejected recording request is never replayed by status polling', async () => {
  const view = await panel(status(idle('cam01')), 409)
  view.button('Start recording · cam01').onClick()
  await view.tick()
  assert.equal(view.button('Start recording · cam01'), undefined)
  view.button('Retry now').onClick()
  await view.poll()
  assert.equal(view.button('Start recording · cam01').disabled, false)
  await view.poll()
  assert.equal(view.requests.filter(r => r.method === 'POST').length, 1)
  view.close()
})

const plan = {
  configured: true, name: 'HSR traffic survey', status: 'Provisional', scheduler_enabled: false,
  mapping_verified: false, service_online: true, schedule_ready: true, can_export: true,
  sites: [
    { id: 'T1', kind: 'TMC', name: 'Junction', camera_id: 'cam01', expected: 72, complete: 1, missing: 71,
      issues: ['Check calibration.'], calibrated: false, unresolved: 2, next_window: '2027-01-12T06:00:00+04:00' },
    { id: 'A1', kind: 'ATC', name: 'Link', expected: 672, complete: 0, directions: ['east', 'west'] },
    { id: 'W1', kind: 'OD', name: 'Weave', expected: 72, complete: 72, clock_offset_ms: -30 },
  ],
  windows: [{ start: '2027-01-12T02:00:00Z', end: '2027-01-12T05:00:00Z' }], tube_classes: ['LV', 'HV'],
}
async function surveyView(survey, failWrite = false) {
  const view = await panel({ configured: false, online: false, cameras: [] }, 202, survey, failWrite)
  assert.equal(view.requests.length, 1)
  view.button('HSR traffic survey').onClick()
  await view.tick()
  assert.equal(view.requests[1].path, '/api/field/hsr')
  return view
}
const posts = view => view.requests.filter(r => r.method === 'POST')

test('ITC evidence form only posts a selected file after confirmation on a disarmed plan', async () => {
  const data = { ...plan, classification_scheme: 'Detailed', video_classes: { BUS: 'BUS', UNKNOWN: 'UNKNOWN' },
    counter_classes: { Truck: 'RIGID2' }, count_checks: 1, field_logs: 0, excluded_quarters: 0 }
  const view = await surveyView(data)
  assert.ok(view.tree().some(n => n.props.href === '/api/field/hsr/evidence'))
  const select = view.tree().find(n => n.props.type === 'file')
  const content = '{"project_id":"test"}'
  select.props.onChange({ target: { files: [new File([content], 'review.json')] } })
  view.button('Review update').onClick()
  assert.equal(posts(view).length, 0)
  view.button('Apply evidence').onClick()
  await view.tick()
  assert.equal(posts(view)[0].path, '/api/field/hsr/evidence')
  assert.deepEqual(JSON.parse(posts(view)[0].body), { content })
  view.close()
  const armed = await surveyView({ ...data, scheduler_enabled: true })
  assert.equal(armed.tree().find(n => n.props.type === 'file').props.disabled, true)
  armed.close()
})

test('Recording shortfall disables arming but preserves disarm and distinguishes export shortfalls', async () => {
  const storage = {
    status: 'insufficient', planned_bytes: 100, existing_bytes: 10, recording_bytes: 90,
    recording_shortfall_bytes: 15, staged_zip_bytes: 100, destination_bytes: 100, reserve_bytes: 2,
    volumes: [{ roles: ['recording', 'staging', 'destination'], required_bytes: 292, free_bytes: 77, shortfall_bytes: 215 }],
    issues: ['Choose storage'],
  }
  for (const [armed, gap] of [[false, 15], [true, 15], [false, 0]]) {
    const view = await surveyView({ ...plan, scheduler_enabled: armed, storage: { ...storage, recording_shortfall_bytes: gap } })
    assert.equal(view.button(armed ? 'Disable schedule' : 'Enable schedule').disabled, !armed && gap > 0)
    assert.ok(view.tree().some(n => n.props.children === 'Choose storage'))
    view.close()
  }
  assert.equal(readiness.validStorage({ ...storage, volumes: [{ roles: [], required_bytes: -1 }] }), false)
})

test('Appending a measured correction requires a timezone, explicit confirmation and a disarmed schedule', async () => {
  const view = await surveyView(plan)
  const edit = (label, value) => view.tree().find(n => n.props['aria-label'] === label).props.onChange({ target: { value } })
  edit('Clock camera', 'cam01')
  edit('Clock timestamp', '2027-01-16T05:30:00')
  edit('Clock correction', '-75')
  edit('Clock uncertainty', '0')
  edit('Clock reference', 'markers-A')
  assert.equal(view.button('Review clock check').disabled, true)
  edit('Clock timestamp', '2027-01-16T05:30:00+04:00')
  assert.equal(view.button('Review clock check').disabled, false)
  view.button('Review clock check').onClick()
  assert.equal(posts(view).length, 0)
  edit('Clock correction', '-70')
  assert.equal(view.button('Confirm clock check'), undefined)
  view.button('Review clock check').onClick()
  view.button('Confirm clock check').onClick()
  await view.tick()
  assert.equal(posts(view).length, 1)
  assert.equal(posts(view)[0].path, '/api/field/hsr/clock-check')
  assert.deepEqual(JSON.parse(posts(view)[0].body), {
    camera_id: 'cam01', sync_checked_at: '2027-01-16T05:30:00+04:00',
    clock_offset_ms: -70, sync_uncertainty_ms: 0, reference: 'markers-A',
  })
  view.close()
  const armed = await surveyView({ ...plan, scheduler_enabled: true })
  assert.equal(armed.tree().find(n => n.props['aria-label'] === 'Clock camera').props.disabled, true)
  armed.close()
})

test('Survey is available without field cameras and has no active controls with missing or malformed plans', async () => {
  for (const survey of [{ configured: false }, { ...plan, sites: [{}] }, { ...plan, schedule_ready: 'false' }]) {
    const view = await surveyView(survey)
    assert.equal(view.button('Enable schedule'), undefined)
    assert.equal(view.button('Import counts'), undefined)
    assert.equal(view.tree().some(n => n.props.href), false)
    assert.equal(posts(view).length, 0)
    view.close()
  }
})

test('Survey checks dates and service readiness, requires confirmation and never replays a failed write', async () => {
  for (const survey of [{ ...plan, schedule_ready: false }, { ...plan, service_online: false }]) {
    const view = await surveyView(survey)
    assert.equal(view.button('Enable schedule').disabled, true)
    view.close()
  }
  for (const armed of [false, true]) {
    const view = await surveyView({ ...plan, scheduler_enabled: armed, service_online: !armed, schedule_ready: !armed }, true)
    const start = armed ? 'Disable schedule' : 'Enable schedule'
    assert.equal(view.button(start).disabled, false)
    view.button(start).onClick()
    view.button('Cancel').onClick()
    assert.equal(posts(view).length, 0)
    view.button(start).onClick()
    const confirm = view.button(armed ? 'Confirm disable' : 'Confirm record and analyze')
    confirm.onClick()
    confirm.onClick()
    await view.tick()
    assert.equal(posts(view).length, 1)
    assert.equal(posts(view)[0].path, '/api/field/hsr/schedule')
    assert.deepEqual(JSON.parse(posts(view)[0].body), { enabled: !armed })
    assert.equal(view.requests.at(-1).path, '/api/field/hsr')
    assert.ok(view.tree().some(n => n.props.children === 'Clock check failed · Check survey status before retrying.'))
    view.close()
  }
  const stale = await surveyView({ configured: false, scheduler_enabled: true })
  assert.equal(stale.button('Disable schedule').disabled, false)
  stale.close()
})

test('Survey viewers see coverage and schedule state without unauthorized actions or empty filters', async () => {
  const oneKind = { ...plan, sites: plan.sites.filter(site => site.kind === 'ATC') }
  const view = await panel(status(camera()), 202, oneKind, false, ['view'])
  view.button('HSR traffic survey').onClick()
  await view.tick()
  assert.ok(view.tree().some(n => n.props.scope === 'row'))
  assert.equal(view.tree().some(n => n.type === 'select' || n.props.download), false)
  assert.equal(view.button('Enable schedule'), undefined)
  assert.equal(view.button('Import counts'), undefined)
  assert.equal(posts(view).length, 0)
  view.close()
})

test('Survey coverage filters by kind, and downloading raw media requires explicit opt-in', async () => {
  const volumes = [{ roles: ['recording', 'staging', 'destination'], required_bytes: 85, free_bytes: 100, shortfall_bytes: 0 }]
  const storage = {
    status: 'insufficient', planned_bytes: 60, existing_bytes: 10, recording_bytes: 70,
    recording_shortfall_bytes: 0, staged_zip_bytes: 65, destination_bytes: 65, reserve_bytes: 5,
    volumes: [{ ...volumes[0], required_bytes: 205, shortfall_bytes: 105 }], issues: [],
    index_delivery: { status: 'estimated', scratch_bytes: 4, zip_limit_bytes: 3, includes_video: false, volumes },
  }
  assert.equal(readiness.validStorage(storage), true)
  assert.equal(readiness.validStorage({ ...storage, index_delivery: { ...storage.index_delivery, includes_video: true } }), false)
  const view = await surveyView({ ...plan, storage })
  assert.equal(view.tree().filter(n => n.props.scope === 'row').length, 3)
  assert.ok(view.tree().some(n => n.props.children === 'Check calibration.'))
  assert.ok(view.tree().some(n => n.type === 'li' && typeof n.props.children[0] === 'string' && n.props.children[0].includes('06:00')))
  view.choose('OD')
  assert.equal(view.tree().filter(n => n.props.scope === 'row').length, 1)
  const archive = () => view.tree().find(n => n.type === 'a' && n.props.download).props.href
  assert.equal(archive(), '/api/field/hsr/package')
  const select = value => view.tree().find(n => n.props['aria-label'] === 'Draft contents').props.onChange({ target: { value } })
  select('index')
  assert.equal(archive(), '/api/field/hsr/package?index=true')
  assert.ok(view.tree().some(n => typeof n.props.children === 'string' && n.props.children.includes('ZIP excludes video')))
  select('media')
  assert.equal(archive(), '/api/field/hsr/package?media=true')
  assert.equal(posts(view).length, 0)
  view.close()
})

test('Tube import rejects oversized and invalid UTF-8 input, preserves original bytes and sends only the selected link', async () => {
  const view = await surveyView(plan)
  const file = value => view.tree().find(n => n.props.type === 'file').props.onChange({ target: { files: [value] } })
  assert.equal(view.button('Import counts').disabled, true)
  view.tree().filter(n => n.type === 'select')[1].props.onChange({ target: { value: 'A1' } })
  file({ size: 16 * 1024 * 1024 + 1 })
  assert.equal(view.button('Import counts').disabled, true)
  file(new File([Uint8Array.of(255)], 'bad.csv'))
  view.button('Import counts').onClick()
  await view.tick()
  assert.equal(posts(view).length, 0)
  const csv = '\ufefflink_id,start_local,direction,vehicle_class,count\r\nA1,2027-01-11T00:00:00,east,LV,0\r\n'
  file(new File([csv], 'counts.csv'))
  view.button('Import counts').onClick()
  await view.tick()
  assert.equal(posts(view).length, 1)
  assert.equal(posts(view)[0].path, '/api/field/hsr/tubes')
  assert.equal(posts(view)[0].mode, 'same-origin')
  assert.deepEqual(JSON.parse(posts(view)[0].body), { site_id: 'A1', filename: 'counts.csv', csv })
  view.close()
})

test('HSR counter profile is bounded and posted with the exact CSV and BOM', async () => {
  const view = await surveyView({ ...plan, submission: { status: 'draft', certified: false, blockers: {
    authority: 'External review required',
  } } })
  assert.ok(view.tree().some(n => n.type === 'li' && n.props.children === 'External review required'))
  view.tree().filter(n => n.type === 'select')[1].props.onChange({ target: { value: 'A1' } })
  const file = (i, value) => view.tree().filter(n => n.props.type === 'file')[i].props.onChange({ target: { files: [value] } })
  const csv = '\ufeffSite,Total\r\nA1,4\r\n'
  const profile = '\ufeff{"schema_version":1}'
  file(0, new File([csv], 'device.csv'))
  file(1, { size: 65537 })
  assert.equal(view.button('Import counts').disabled, true)
  file(1, new File([profile], 'device.json'))
  view.button('Import counts').onClick()
  await view.tick()
  assert.deepEqual(JSON.parse(posts(view)[0].body), { site_id: 'A1', filename: 'device.csv', csv, profile })
  view.close()
})

test('Movement counters keep unresolved entries distinct from paired movements', () => {
  const row = camera()
  Object.assign(row.analysis, { movement_kind: 'weaving', movements: 9, movement_quality: {
    pending_entries: 1, unmatched_entries: 2, unmatched_exits: 3, unmapped_routes: 4,
  } })
  assert.equal(validFieldStatus(status(row)), true)
  assert.match(render(status(row)), /Weaving OD pairs · 9.*1 pending · 2 unmatched entries · 3 unmatched exits · 4 unmapped routes/)
  row.analysis.movement_quality.pending_entries = -1
  assert.equal(validFieldStatus(status(row)), false)
})

test('Opening or changing a shift loads its summary and keeps downloads and refresh scoped to it', async () => {
  const view = await panel(status(idle('cam01')), 202, undefined, false, undefined, ['morning', 'evening'])
  view.button('Review shifts · cam01').onClick()
  await view.tick()
  assert.equal(view.requests.at(-1).path, '/api/field/cam01/review?shift_id=morning&cursor=0')
  view.tree().find(n => n.type === 'select' && n.props.value === 'morning').props.onChange({ target: { value: 'evening' } })
  await view.tick()
  assert.equal(view.requests.at(-1).path, '/api/field/cam01/review?shift_id=evening&cursor=0')
  view.button('Refresh shifts · cam01').onClick()
  await view.tick()
  assert.equal(view.requests.at(-1).path, '/api/field/cam01/review?shift_id=evening&cursor=0')
  assert.ok(view.tree().some(n => n.props.href === '/api/field/cam01/package?shift_id=evening' && n.props.download))
  assert.equal(posts(view).length, 0)
  view.close()
})

test('A movement can be selected for human review even without a line crossing or unknown class', async () => {
  const view = await panel(status(idle('cam01')))
  view.button('Review shifts · cam01').onClick()
  await view.tick()
  assert.equal(view.button('Load shift summary'), undefined)
  assert.ok(view.tree().some(n => n.type === 'p' && n.props.children.includes?.('1 clip')))
  assert.ok(view.tree().some(n => n.type === 'strong' && n.props.children.join?.('') === '1 session · 1 track'))
  assert.ok(view.tree().some(n => n.type === 'option' && n.props.children.includes(' · 1 movement')))
  assert.equal(view.button('Previous'), undefined)
  assert.equal(view.button('Next'), undefined)
  view.tree().filter(n => n.type === 'select').at(-1).props.onChange({ target: { value: '0' } })
  assert.equal(view.button('Save decision').disabled, true)
  for (const code of ['MC','CAR','VAN','RIGID2','3W','UNKNOWN']) {
    assert.ok(view.tree().some(n => n.type === 'option' && n.props.value === code))
  }
  assert.ok(view.tree().some(n => n.props.src?.includes('/review/frame?shift_id=morning&session_id=session&track_id=10')))
  assert.equal(posts(view).length, 0)
  view.close()
})

const wallCode = compile('CameraWall.tsx')
function renderWall(data, { desktop = true, view = 'wall', incidents = [], history = [] } = {}) {
  const state = { ...wall.emptyMonitor, data, live: data.online, checked: Date.now(), incidents, history }
  const hooks = {
    useRef: current => ({current}), useEffect() {},
    useState: initial => [initial === wall.emptyMonitor ? state : initial === 'wall' ? view
      : typeof initial === 'function' ? initial() : initial, () => {}],
  }
  const components = {}
  const dependencies = { react: hooks, './FieldCameras': load(require('react')), './fieldWallState': wall, ...ui }
  Function('require', 'exports', wallCode)(name => name.endsWith('.css') ? {} : dependencies[name] ?? require(name), components)
  return renderToStaticMarkup(jsxRuntime.jsx(components.CameraWall, { desktop }))
}

test('An unconfigured wall shows one setup route for its host', () => {
  const empty = { configured:false, online:false, message:null, cameras:[] }
  const desktop = renderWall(empty)
  assert.match(desktop, /Open Projects/)
  assert.doesNotMatch(desktop, /VS Code|cameras.json|Open field controls|Fleet health|Alerts|Refresh/)
  const browser = renderWall(empty, { desktop:false })
  assert.match(browser, /Open field controls/)
  assert.doesNotMatch(browser, /Open Projects/)
})

test('Eight cameras share one toolbar, one focus action and one way back', () => {
  const data = status(...Array.from({ length:8 }, (_,i) => camera('cam0' + (i+1))))
  const view = renderWall(data)
  assert.equal(view.match(/data-camera-id=/g).length, 8)
  assert.equal(view.match(/Fleet health/g).length, 1)
  assert.equal(view.match(/Focus camera/g).length, 1)
  assert.match(view, /Analysis details/)
  assert.match(view, /Capture gaps/)
  assert.match(view, /Archive free/)
  assert.match(view, /Compact grid/)
  assert.doesNotMatch(view, /Refresh status|Alert history|Back to wall/)
  const focus = renderWall(data, {view:'focus'})
  assert.equal(focus.match(/Back to wall/g).length, 1)
  assert.doesNotMatch(focus, /Compact grid|Focus camera|Show preview/)
  data.cameras[0].latest_clip = {id:1, seconds:5, started:'2026-12-02T01:23:45Z'}
  assert.match(renderWall(data, {view:'focus'}), /Show preview/)
})

test('Alert access remains available for faults and cleared history', () => {
  const incident = { id:'gap', camera:'cam01', severity:'critical', title:'Gap', detail:'Check footage', since:1 }
  const data = status(camera())
  assert.match(renderWall(data, { incidents:[incident] }), /1 alert/)
  assert.match(renderWall(data, { history:[incident] }), /Alert history/)
  assert.match(renderWall({...data,online:false}), /Contact lost/)
  assert.doesNotMatch(renderWall(data), /Compact grid|Alert history|[0-9] alerts/)
})
