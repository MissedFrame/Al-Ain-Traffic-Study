import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import ts from 'typescript'
import * as runtime from 'react/jsx-runtime'
import { renderToStaticMarkup } from 'react-dom/server'

const source = readFileSync(new URL('../src/desktopOverlay.ts', import.meta.url),'utf8')
const js = ts.transpileModule(source,{
  compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.CommonJS}
}).outputText
function tools(fetch) {
  const value = {}
  Function('exports','fetch','window',js)(value,fetch,{devicePixelRatio:2})
  return value
}
const lib = tools()
const clip = { epoch:'e1', seq:7, sha:'digest', frames:4 }
const packet = {
  camera:'cam05', ...clip, session_id:'s1', source:'replayed', mode:'full', pts_us:[0,11,40017,80032],
  tracks:[{track_id:7,automatic:'UNKNOWN',manual:'HV'},{track_id:9,automatic:'MC',manual:null}],
  frames:[{index:3,boxes:[[7,.1,.2,.3,.8]]},
    {index:1,boxes:[[9,.7,.1,.9,.8],[7,.2,.4,.4,.6]]}]
}
const defaults = {boxes:true, ids:true, classes:true, focus:false, reviewed:false}
const decode = (changes={}) => lib.decodeOverlay({...packet,...changes},clip,'s1','cam05')

test('ITC detail uses distinct reviewed truck classes and keeps historical coarse tracks unresolved', () => {
  assert.deepEqual(lib.detailCodes, ['MC','CAR','VAN','BUS','RIGID2','RIGID3','ARTIC3PLUS','OTHER','UNKNOWN'])
  const data = decode({tracks:[{track_id:7,automatic:'HV',manual:'RIGID2',itc_class:'RIGID2'},packet.tracks[1]]})
  assert.equal(lib.marks(data,3,7,{...defaults,itc:true})[0].text,'#7 RIGID2 edited')
  assert.equal(lib.marks(data,3,7,defaults)[0].text,'#7 HV')
  assert.equal(lib.marks(decode(),3,7,{...defaults,itc:true})[0].label,'UNKNOWN')
  assert.equal(lib.needsReference('VAN'),true)
  assert.equal(lib.needsReference('OTHER'),true)
  assert.match(lib.reviewGuidance('ARTIC3PLUS'), /axle count/)
  assert.throws(() => decode({tracks:[{...packet.tracks[0],itc_class:'HV'},packet.tracks[1]]}))
})

test('Review shows the strongest native observations first and tolerates legacy evidence', () => {
  assert.equal(lib.voteSummary('{"Bus":1,"Truck":4}'), 'Truck · 4 views / Bus · 1 view')
  assert.equal(lib.voteSummary('{}'), 'No native labels retained.')
  assert.equal(lib.voteSummary(), 'No native labels retained.')
  assert.equal(lib.voteSummary('{'), 'Native vote counts unavailable.')
})

test('Three-wheelers have a distinct review overlay color and class', () => {
  const data = decode({tracks:[{...packet.tracks[0],manual:'3W'},packet.tracks[1]]})
  assert.equal(data.tracks.get(7).manual,'3W')
  assert.ok(lib.palette['3W'])
  assert.ok(lib.legacyCodes.includes('3W'))
  assert.equal(lib.marks(data,3,7,{...defaults,reviewed:true})[0].label,'3W')
  assert.equal(lib.marks(data,3,7,{...defaults,itc:true})[0].label,'UNKNOWN')
  assert.notEqual(lib.palette['3W'],lib.palette.MC)
  assert.notEqual(lib.palette['3W'],lib.palette.UNKNOWN)
})

test('Only the exact presented PTS produces an overlay, including the 11 µs startup pair', () => {
  const pts = decode().pts_us
  assert.deepEqual(pts.map(t => lib.presentedFrame(pts,t/1e6)),[0,1,2,3])
  for (const t of [-1,NaN,Infinity,0.000001,0.000010,0.02,0.04,0.1]) assert.equal(lib.presentedFrame(pts,t),-1)
  assert.equal(lib.frameAtPosition(pts,.02),1)
  assert.equal(lib.presentedFrame([],0),-1)
})
test('Nonzero media start matches exact browser timestamps and unverified timing stays still-only', () => {
  const pts = decode({pts_us:[760000,800000,840000,880000]}).pts_us
  assert.equal(lib.presentedFrame(pts,.76),0)
  assert.equal(lib.presentedFrame(pts,.8),1)
  assert.equal(lib.presentedFrame(pts,0),-1)
  const data = decode({pts_us:[],timing_verified:false})
  assert.equal(lib.presentedFrame(data.pts_us,0),-1)
  assert.equal(lib.marks(data,1,7,defaults).length,2)
})
test('Malformed geometry and wrong identity are rejected before rendering', () => {
  for (const bad of [{epoch:'other'},{seq:6},{session_id:'other'},{sha:'not-it'},{camera:'cam04'},
    {mode:'sparse'},{source:'foreign'},{pts_us:[]},{pts_us:[0,0,1,2]},{pts_us:[0,7,1,8]},
    {pts_us:[0,1.5,2,4]},{pts_us:[-1,1,2,3]},{tracks:[]},{tracks:[...packet.tracks,packet.tracks[0]]},
    {tracks:[{track_id:7,automatic:'LV',manual:'wrong'},packet.tracks[1]]},
    {frames:[{index:4,boxes:[]}]},{frames:[packet.frames[0],packet.frames[0]]}]) {
    assert.throws(() => decode(bad))
  }
  for (const box of [[1,0,0,1,1],[7,0,0,NaN,1],[7,0,1,1,1],[7,0,0,1.1,1],[7,'0',0,1,1]]) {
    assert.throws(() => decode({frames:[{index:0,boxes:[box]}]}))
  }
})
test('Sparse evidence is only visible at observed indices, without extrapolation', () => {
  const data = decode({source:'evidence',mode:'sparse',pts_us:[]})
  assert.equal(lib.savedIndex(data,7),1)
  assert.equal(lib.savedIndex(data,1),1)
  assert.deepEqual(lib.marks(data,2,7,defaults),[])
  assert.equal(lib.marks(data,3,7,defaults)[0].text,'#7 UNKNOWN')
  assert.equal(lib.savedIndex(decode({frames:[]}),7),null)
})
test('Locate picks a confirmed observation of this vehicle only', () => {
  const data = decode()
  assert.equal(lib.locateTrack(data,7),3)
  assert.equal(lib.locateTrack(data,9),1)
  assert.equal(lib.locateTrack(data,5),null)
})
test('Selected identity, original class and explicit revision remain distinct', () => {
  const data = decode()
  const marks = (options) => lib.marks(data,1,7,{...defaults,...options})
  assert.deepEqual(marks({}).map(m => m.text),['#7 UNKNOWN','#9 MC'])
  assert.deepEqual(marks({reviewed:true}).map(m => m.text),['#7 HV edited','#9 MC'])
  assert.equal(marks({focus:true}).length,1)
  assert.equal(marks({ids:false})[0].text,'UNKNOWN')
  assert.equal(marks({classes:false})[0].text,'#7')
  assert.equal(marks({boxes:false,ids:false,classes:false}).length,0)
  assert.equal(marks({})[0].text,'#7 UNKNOWN')
})
test('CSS containment keeps source aspect under horizontal and vertical letterboxing', () => {
  assert.deepEqual(lib.containRect(800,600,1920,1080),{left:0,top:75,width:800,height:450})
  assert.deepEqual(lib.containRect(1000,400,100,200),{left:400,top:0,width:200,height:400})
})
test('Canvas paints exact geometry at native display density and clears stale marks', () => {
  const calls = []
  const context = new Proxy({measureText:text => ({width:text.length*7})},{
    get:(object,key) => object[key] ?? ((...args) => calls.push([key,...args]))
  })
  const canvas = {dataset:{},getContext:()=>context,getBoundingClientRect:()=>({width:800,height:600})}
  const data = decode()
  lib.paintOverlay(canvas,1920,1080,data,3,'playing',7,defaults)
  assert.deepEqual([canvas.width,canvas.height],[1600,1200])
  assert.deepEqual(calls.find(c=>c[0]==='translate'),['translate',0,75])
  const [,x,y,w,h] = calls.find(c=>c[0]==='strokeRect')
  assert.deepEqual([x,y,Math.round(w),Math.round(h)],[80,90,160,270])
  assert.equal(calls.find(c=>c[0]==='fillText')[1],'#7 UNKNOWN')
  assert.equal(canvas.dataset.sampleTrack,'7')
  assert.equal(canvas.dataset.sampleClass,'UNKNOWN')
  lib.paintOverlay(canvas,1920,1080,data,-1,'paused',7,defaults)
  assert.equal(canvas.dataset.trackCount,'0')
  assert.equal(canvas.dataset.sampleClass,'')
  assert.equal(calls.at(-1)[0],'clearRect')
  lib.paintOverlay(canvas,1920,1080,data,1,'step',7,{...defaults,reviewed:true})
  assert.equal(canvas.dataset.sampleClass,'HV')
  assert.equal(canvas.dataset.playback,'step')
})
test('Dense traffic keeps all IDs and boxes, with the selected label fully spelled out', () => {
  const tracks = Array.from({length:30},(_,i)=>({track_id:i+1,automatic:'UNKNOWN',manual:null}))
  const boxes = tracks.map(({track_id:id},i)=>{
    const x = .07+(i%10)*.093, y = .16+Math.floor(i/10)*.23
    return [id,x,y,x+.04,y+.09]
  })
  const data = decode({tracks,frames:[{index:1,boxes}]})
  const calls = []
  const context = new Proxy({measureText:text => ({width:text.length*6})},{
    get:(object,key) => object[key] ?? ((...args) => calls.push([key,...args]))
  })
  const canvas = {dataset:{},getContext:()=>context,getBoundingClientRect:()=>({width:640,height:360})}
  lib.paintOverlay(canvas,1920,1080,data,1,'playing',7,defaults)
  const labels = calls.filter(c=>c[0]==='fillText').map(c=>c[1])
  assert.equal(labels.length,30)
  assert.equal(labels.at(-1),'#7 UNKNOWN')
  assert.ok(labels.includes('#21 ?'))
  const chips = calls.filter(c=>c[0]==='fillRect')
  for (const [i,[,x,y,w,h]] of chips.entries()) {
    assert.ok(x>=0 && x+w<=640 && y>=0 && y+h<=360)
    for (const [,a,b,u,v] of chips.slice(0,i)) {
      assert.ok(x+w<=a || a+u<=x || y+h<=b || b+v<=y)
    }
  }
})
test('A stale fetch cannot bind after switching, including while decoding JSON',async () => {
  const url='/api/desktop/test-runs/r1/field/cam05/studio/e1/7/overlay?shift_id=s&sha=digest'
  const controller = new AbortController()
  let release
  const request = tools(async () => ({ok:true,json:() => new Promise(resolve => {release=resolve})}))
  const stale = request.readOverlay(url,clip,'s1',controller.signal)
  await new Promise(resolve=>setImmediate(resolve))
  controller.abort()
  release(packet)
  await assert.rejects(stale,{name:'AbortError'})
  const current = tools(async () => ({ok:true,json:async()=>packet}))
  assert.equal((await current.readOverlay(url,clip,'s1',new AbortController().signal)).source,'replayed')
  await assert.rejects(current.readOverlay(url.replace('cam05','cam03'),clip,'s1',new AbortController().signal))
  await assert.rejects(tools(async()=>({ok:false,status:409})).readOverlay(url,clip,'s1',new AbortController().signal))
})

const component = ts.transpileModule(readFileSync(new URL('../src/DesktopEvidence.tsx',import.meta.url),'utf8'),{
  fileName:'DesktopEvidence.tsx',
  compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.ReactJSX},
}).outputText

test('Playback offers only available clip, track and class controls', () => {
  function view(data, navigation={}) {
    let position = 0
    const modules = {
      react:{ useRef:value=>({current:value}), useEffect:()=>{}, useLayoutEffect:()=>{}, useMemo:fn=>fn(), useImperativeHandle:()=>{},
        useState:value=>[position++===0 ? data : value,()=>{}] },
      'react/jsx-runtime':runtime, './ui/icons':{Icon:'svg'}, './desktopOverlay':lib,
    }
    const exports = {}
    Function('exports','require','HTMLVideoElement',component)(exports,k=>modules[k],class Video {})
    return renderToStaticMarkup(exports.default({ clip:{...clip,duration:.12}, session:'s1', selected:7,
      cue:{seconds:0}, options:defaults, rate:1, ...navigation }))
  }
  const empty = view(decode({frames:[{index:1,boxes:[]}]}))
  assert.doesNotMatch(empty, /Previous clip|Next clip|Track IDs|Class source|Selected only/)
  assert.match(empty, /Previous frame/)
  assert.match(empty, /Next frame/)
  const itc = view(decode({tracks:packet.tracks.map(t=>({...t,manual:null,itc_class:'UNKNOWN'}))}))
  assert.match(itc,/ITC detail · draft/)
  assert.doesNotMatch(itc,/>Reviewed</)
  const recorded = view(decode(), {next:()=>{}})
  assert.doesNotMatch(recorded, /Previous clip/)
  for (const name of ['Next clip','Track IDs','Class source','Selected only','Locate selected track'])
    assert.ok(recorded.includes(name),name)
  const sparse = view(decode({source:'evidence',mode:'sparse',pts_us:[],frames:[packet.frames[0]],
    tracks:packet.tracks.map(t=>({...t,manual:null}))}))
  assert.match(sparse, /Locate selected track/)
  assert.doesNotMatch(sparse, />Saved frame<|Class source/)
})

test('The actual playback component clears during seeks and ignores stale frame callbacks', () => {
  class Video extends EventTarget {
    counter = 0
    callbacks = new Map()
    seeking = false
    paused = true
    readyState = 0
    pause() { this.paused = true }
    requestVideoFrameCallback(fn) { this.callbacks.set(++this.counter,fn); return this.counter }
    cancelVideoFrameCallback(key) { this.callbacks.delete(key) }
    next() {
      assert.equal(this.callbacks.size,1)
      const [id, fn] = this.callbacks.entries().next().value
      this.callbacks.delete(id)
      return fn
    }
    seek(value) { this.seeking = value; this.dispatchEvent(new Event(value ? 'seeking' : 'seeked')) }
  }
  class Observer { observe() {} disconnect() {} }
  const video = new Video(), canvas = {}, refs = [video,null,canvas,{}], layout = [], draws = []
  let position = 0
  const modules = {
    react:{
      useRef:value=>({current:refs.length ? refs.shift() : value}),
      useEffect:()=>{}, useMemo:fn=>fn(), useImperativeHandle:(ref,init)=>{ref.current=init()},
      useLayoutEffect:fn=>layout.push(fn),
      useState:value=>[position++===0 ? decode() : value,()=>{}],
    },
    'react/jsx-runtime':runtime, './ui/icons':{Icon:'svg'},
    './desktopOverlay':{...lib,paintOverlay:(_c,_w,_h,_data,index)=>draws.push(index)},
  }
  const exports = {}
  Function('exports','require','HTMLVideoElement','ResizeObserver',component)(exports,k=>modules[k],Video,Observer)
  const frameClock = {}
  exports.default({ clip:{...clip,duration:.12}, session:'s1', selected:7, cue:{seconds:0},options:defaults,rate:1,frameClock,sessionOffsetUs:200000 })
  const cleanup = layout.map(fn=>fn()).filter(Boolean)
  video.next()(0,{mediaTime:0.000011})
  assert.equal(frameClock.current(),null,'A displayed video frame is not a loaded stepped still')
  assert.equal(draws.at(-1),1)
  const queued = video.next()
  video.seek(true)
  assert.equal(draws.at(-1),-1)
  queued(0,{mediaTime:0})
  assert.equal(draws.at(-1),-1)
  video.next()(0,{mediaTime:.040017})
  assert.equal(draws.at(-1),-1)
  video.seek(false)
  assert.equal(draws.at(-1),2)
  const afterSwitch = video.next()
  cleanup.forEach(fn=>fn())
  const before = draws.length
  afterSwitch(0,{mediaTime:.080032})
  video.seek(true)
  assert.equal(draws.length,before)
  assert.equal(video.callbacks.size,0)
})
