import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import vm from 'node:vm'
import ts from 'typescript'

const path = new URL('../src/RecordingTrajectoryPlayer.tsx', import.meta.url)
const source = ts.transpileModule(readFileSync(path, 'utf8'), {
  fileName: 'RecordingTrajectoryPlayer.tsx',
  compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2022 },
}).outputText
function loadPlayer(modules = {}) {
  const exports = {}
  vm.runInNewContext(source, {
    exports, AbortController,
    require(name) {
      if (name === './prototypeApi') return {
        isObject: (value) => value !== null && typeof value === 'object' && !Array.isArray(value),
        isUuid: (value) => typeof value === 'string' && /^[0-9a-f-]{36}$/.test(value),
        ...modules[name],
      }
      if (['react','react/jsx-runtime','./reviewStudioApi'].includes(name)) return modules[name] ?? {}
      throw new Error('Unexpected module '+name)
    },
  })
  return exports
}
const { decodeTrajectoryWindow, decodeTrajectoryTarget, matchTrajectoryFrame, decodeReviewMeasurementJobs,
  recordingFrameSeekTime, seekPresentationMatches } = loadPlayer()
const id = 'e068ba7a-da4e-4626-967b-54f3efe1f914'
const session = '440fcd79-ff80-4ed0-8b67-d62554b6e904'
const digest = 'a'.repeat(64), manifest = 'b'.repeat(64)
const trackId = '000aef29-3137-490f-b031-80b786c7f26b'
const run = {run_id:id,session_id:session,input_sha256:digest,run_manifest_sha256:manifest,
  source_epoch:session+':source',time_base_num:1,time_base_den:30000,first_pts:0,accepted_frames:46482,retention:{sha256:digest}}
const binding = {schema_version:1,run_id:id,session_id:session,input_sha256:digest,run_manifest_sha256:manifest,
  source_epoch:run.source_epoch,time_base_num:1,time_base_den:30000,media_zero_pts:0,width:1920,height:1080,
  trajectory_sha256:'c'.repeat(64)}
const car = {source_track_id:1868,label:'car',box:[0.2,0.3,0.4,0.5]}
const frame = {frame_id:182,pts:180001,objects:[car]}

test('bounded windows bind to the exact retained run and use native bucket boundaries', () => {
  const window = {...binding,window:1,frames:[frame]}
  const decoded = decodeTrajectoryWindow(window,run,1)
  assert.equal(decoded.frames[0].objects[0].source_track_id,1868)
  assert.throws(()=>decodeTrajectoryWindow({...window,session_id:id},run,1))
  assert.throws(()=>decodeTrajectoryWindow({...window,input_sha256:manifest},run,1))
  assert.throws(()=>decodeTrajectoryWindow({...window,frames:[{...frame,pts:240000}]},run,1))
  assert.throws(()=>decodeTrajectoryWindow({...window,frames:[{...frame,objects:[car,car]}]},run,1))
  assert.equal(decodeTrajectoryWindow({...window,frames:[]},run,1).frames.length,0)
})

test('track anchors require the selected database and source track on the saved frame', () => {
  const jump = {trackId,sourceTrackId:1868,serial:1}
  const target = {...binding,track_id:trackId,source_track_id:1868,frame}
  assert.equal(decodeTrajectoryTarget(target,run,jump).frame.pts,180001)
  assert.throws(()=>decodeTrajectoryTarget({...target,track_id:id},run,jump))
  assert.throws(()=>decodeTrajectoryTarget({...target,frame:{...frame,objects:[]}},run,jump))
})

test('frame matching uses the reported presentation timestamp and rejects drift or ambiguity', () => {
  assert.equal(matchTrajectoryFrame(binding,[frame],180001/30000)?.frame_id,182)
  assert.equal(matchTrajectoryFrame(binding,[frame],180001/30000+0.000002),null)
  const first={...frame,pts:100000000,frame_id:1}
  const second={...first,pts:100000001,frame_id:2}
  const fine={...binding,media_zero_pts:100000000,time_base_den:1000000}
  assert.equal(matchTrajectoryFrame(fine,[first,second],0.0000005),null)
})

test('selected tracks seek inside the native frame without accepting the previous frame', () => {
  const anchor = {frame_id:26604,pts:26808410,objects:[car]}
  const native = anchor.pts/30000
  const seek = recordingFrameSeekTime(native,1561.324)
  assert.ok(Math.floor(seek*1e6)/1e6>native)
  assert.ok(seek<native+0.032)
  assert.ok(recordingFrameSeekTime(0.9995,1)<1)
  assert.equal(matchTrajectoryFrame(binding,[anchor],893.5815),null)
  assert.equal(matchTrajectoryFrame(binding,[anchor],893.613667)?.frame_id,26604)
})

test('Chrome paused seeks can present before seeked and stale seek positions are fenced', () => {
  assert.equal(seekPresentationMatches(620.337,620.337,620.318267),true)
  assert.equal(seekPresentationMatches(1540.220,1540.220,1540.203533),true)
  assert.equal(seekPresentationMatches(620.337,1540.220,620.318267),false)
  assert.equal(seekPresentationMatches(1540.220,1540.220,620.318267),false)
  assert.equal(seekPresentationMatches(null,1540.220,1540.203533),false)
})

test('manual playback cancels a dispatched automatic seek before its target or metadata arrives', async () => {
  function mount(automatic, duration = Number.NaN, visible = true) {
    const effects = [], listeners = new Map()
    const video = {currentTime: 42, duration, readyState: 0, videoWidth: 1920, videoHeight: 1080, pauseCalls: 0,
      addEventListener(name, fn) {listeners.set(name, fn)}, removeEventListener(name) {listeners.delete(name)},
      pause() {this.pauseCalls++}}
    const target = {...binding,track_id:trackId,source_track_id:1868,frame}
    let refs = 0, resolveTarget, requestSignal
    const {RecordingTrajectoryPlayer} = loadPlayer({
      react: {
        useEffect(effect) {effects.push(effect)}, useRef(value) {return {current: refs++ === 0 ? video : value}},
        useState(value) {return [value, () => {}]},
      },
      'react/jsx-runtime': {jsx() {}, jsxs() {}},
      './reviewStudioApi': {recordingUrl: () => '/test/recording'},
      './prototypeApi': {requestPrototypeJson(path, {signal}, decode) {
        assert.equal(path, '/test/tracking-target/' + trackId)
        requestSignal = signal
        return new Promise((resolve) => {resolveTarget = () => resolve(decode(target))})
      }},
    })
    RecordingTrajectoryPlayer({run,visible,focusedTrack:1868,jump:{trackId,sourceTrackId:1868,serial:1,automaticSignal:automatic?.signal}})
    const cleanup = effects.map((effect) => effect())
    return {video,requestSignal,resolveTarget,loadedMetadata: () => listeners.get('loadedmetadata')(),
      close: () => cleanup.forEach((dispose) => dispose?.())}
  }
  const settle = () => new Promise(setImmediate)

  const hidden = mount(null, 120, false)
  assert.equal(hidden.video.pauseCalls, 1)
  assert.equal(hidden.video.currentTime, 42)
  assert.equal(hidden.requestSignal, undefined)
  hidden.close()

  const loading = new AbortController(), waitingForTarget = mount(loading, 120)
  loading.abort()
  assert.equal(waitingForTarget.requestSignal.aborted, true)
  waitingForTarget.resolveTarget(); await settle()
  assert.equal(waitingForTarget.video.currentTime, 42)
  assert.equal(waitingForTarget.video.pauseCalls, 0)
  waitingForTarget.close()

  const deferred = new AbortController(), waitingForMetadata = mount(deferred)
  waitingForMetadata.resolveTarget(); await settle()
  deferred.abort()
  waitingForMetadata.video.duration = 120
  waitingForMetadata.loadedMetadata()
  assert.equal(waitingForMetadata.video.currentTime, 42)
  assert.equal(waitingForMetadata.video.pauseCalls, 0)
  waitingForMetadata.close()

  const explicit = mount(null)
  explicit.resolveTarget(); await settle()
  explicit.video.duration = 120
  explicit.loadedMetadata()
  assert.equal(explicit.video.currentTime, recordingFrameSeekTime(frame.pts/30000,120))
  assert.equal(explicit.video.pauseCalls, 1)
  explicit.close()
})

test('measurement jobs keep line and route windows separate and preserve zero and partial unknown', () => {
  const passage={line_or_route:'Test line',direction:'Image-down',count:0,status:'observed'}
  const route={line_or_route:'Foreground road → Upper visible road',direction:'through',count:187,status:'observed'}
  function job(jobId,from,to,passages,turns){
    return {job_id:jobId,start_us:from,end_us:to,geometry_sha256:digest,field_accepted:false,
      measurement_summary:{passages,turns,speeds:[]}}
  }
  const value={run_id:id,input_sha256:digest,run_manifest_sha256:manifest,unverified_jobs:0,measurements:[
    job(id,0,1561323568,[passage,{...passage,direction:'Image-up',count:null,status:'partial_observation'}],[]),
    job(session,0,1500000000,[],[route]),
  ]}
  const decoded=decodeReviewMeasurementJobs(value,run)
  assert.equal(decoded.jobs[0].rows[0].count,0)
  assert.equal(decoded.jobs[0].rows[1].count,null)
  assert.equal(decoded.jobs[1].rows[0].count,187)
  assert.notEqual(decoded.jobs[0].end,decoded.jobs[1].end)
  assert.throws(()=>decodeReviewMeasurementJobs({...value,run_manifest_sha256:digest},run))
})
