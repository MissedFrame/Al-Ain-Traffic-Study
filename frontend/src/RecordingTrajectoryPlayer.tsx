import { useEffect, useRef, useState } from 'react'
import { isObject, isUuid, PrototypeApiError, requestPrototypeJson } from './prototypeApi'
import type { FileRun } from './prototypeApi'
import { recordingUrl } from './reviewStudioApi'

const WINDOW_SECONDS = 4
const MAX_WINDOWS = 4
const SEEK_INSIDE_FRAME_SECONDS = 0.001
const MAX_SEEK_FRAME_LAG_SECONDS = 0.125
type Box = [number, number, number, number]
type Track = {source_track_id:number;label:string;box:Box}
type Frame = {frame_id:number;pts:number;objects:Track[]}
type Binding = {media_zero_pts:number;time_base_num:number;time_base_den:number;width:number;height:number;trajectory_sha256:string}
type Window = Binding & {window:number;frames:Frame[]}
type Target = Binding & {track_id:string;source_track_id:number;frame:Frame}
export type RecordingTrackJump = {trackId:string;sourceTrackId:number;serial:number;automaticSignal?:AbortSignal}
type JumpTarget = Target & {jump:RecordingTrackJump}
type Presentation = {binding:Binding;frame:Frame}
const digest = (value:unknown):value is string => typeof value==='string'&&/^[a-f0-9]{64}$/.test(value)
const signed = (value:unknown):value is number => typeof value==='number'&&Number.isSafeInteger(value)
const positive = (value:unknown):value is number => signed(value)&&value>0
const count = (value:unknown):value is number => signed(value)&&value>=0

function requireValue(condition:unknown):asserts condition {
  if(!condition)throw new Error('Invalid saved recording evidence.')
}

function sameBinding(a:Binding,b:Binding){
  return a.trajectory_sha256===b.trajectory_sha256&&a.media_zero_pts===b.media_zero_pts&&
    a.time_base_num===b.time_base_num&&a.time_base_den===b.time_base_den&&a.width===b.width&&a.height===b.height
}

function decodeBinding(value:unknown,run:FileRun):Binding {
  requireValue(isObject(value)&&value.schema_version===1&&value.run_id===run.run_id&&
    value.session_id===run.session_id&&value.run_manifest_sha256===run.run_manifest_sha256&&
    value.input_sha256===run.input_sha256&&value.input_sha256===run.retention?.sha256&&
    typeof value.source_epoch==='string'&&value.source_epoch===run.source_epoch&&
    positive(value.time_base_num)&&value.time_base_num===run.time_base_num&&
    positive(value.time_base_den)&&value.time_base_den===run.time_base_den&&
    signed(value.media_zero_pts)&&digest(value.trajectory_sha256)&&positive(value.width)&&positive(value.height)&&
    value.width<=8192&&value.height<=8192)
  return {media_zero_pts:value.media_zero_pts,time_base_num:value.time_base_num,time_base_den:value.time_base_den,
    width:value.width,height:value.height,trajectory_sha256:value.trajectory_sha256}
}

function decodeFrame(value:unknown,run:FileRun,binding:Binding):Frame {
  requireValue(isObject(value)&&positive(value.frame_id)&&value.frame_id<=run.accepted_frames&&
    signed(value.pts)&&value.pts>=binding.media_zero_pts&&Array.isArray(value.objects)&&value.objects.length<=512)
  if(run.first_pts!==null)requireValue(value.pts>=run.first_pts)
  const ids=new Set<number>()
  const objects=value.objects.map((item:unknown):Track=>{
    requireValue(isObject(item)&&positive(item.source_track_id)&&!ids.has(item.source_track_id)&&
      typeof item.label==='string'&&item.label.trim().length>0&&item.label.length<=120&&
      Array.isArray(item.box)&&item.box.length===4&&item.box.every((n:unknown)=>typeof n==='number'&&Number.isFinite(n)&&n>=0&&n<=1))
    const box=item.box as Box
    requireValue(box[0]<=box[2]&&box[1]<=box[3])
    ids.add(item.source_track_id)
    return {source_track_id:item.source_track_id,label:item.label,box}
  })
  return {frame_id:value.frame_id,pts:value.pts,objects}
}

function nativeNumerator(binding:Binding,pts:number) {
  return (BigInt(pts)-BigInt(binding.media_zero_pts))*BigInt(binding.time_base_num)
}
function mediaSeconds(binding:Binding,pts:number) {
  return Number(nativeNumerator(binding,pts))/binding.time_base_den
}
const bucketAt=(time:number)=>Math.floor(Math.max(0,time)/WINDOW_SECONDS)

export function recordingFrameSeekTime(time:number,duration:number):number {
  // Chrome may truncate a fractional-microsecond seek to the previous frame.
  return time+Math.min(SEEK_INSIDE_FRAME_SECONDS,(duration-time)/2)
}

export function seekPresentationMatches(requested:number|null,current:number,presented:number):boolean {
  return requested!==null&&Math.abs(current-requested)<=0.000001&&
    Math.abs(presented-requested)<=MAX_SEEK_FRAME_LAG_SECONDS
}

export function decodeTrajectoryWindow(value:unknown,run:FileRun,expected:number):Window {
  requireValue(isObject(value)&&value.window===expected&&count(expected)&&Array.isArray(value.frames)&&value.frames.length<=512)
  const binding=decodeBinding(value,run),base=BigInt(binding.time_base_den)
  const left=BigInt(expected)*BigInt(WINDOW_SECONDS)*base
  const right=left+BigInt(WINDOW_SECONDS)*base
  let lastId=0,lastPts=-Infinity
  const frames=value.frames.map((raw:unknown)=>{
    const frame=decodeFrame(raw,run,binding),native=nativeNumerator(binding,frame.pts)
    requireValue(frame.frame_id>lastId&&frame.pts>lastPts&&native>=left&&native<right)
    lastId=frame.frame_id;lastPts=frame.pts
    return frame
  })
  return {...binding,window:expected,frames}
}

export function decodeTrajectoryTarget(value:unknown,run:FileRun,jump:RecordingTrackJump):Target {
  requireValue(isObject(value)&&isUuid(jump.trackId)&&value.track_id===jump.trackId&&
    positive(jump.sourceTrackId)&&value.source_track_id===jump.sourceTrackId)
  const binding=decodeBinding(value,run),frame=decodeFrame(value.frame,run,binding)
  requireValue(frame.objects.some((object)=>object.source_track_id===jump.sourceTrackId))
  return {...binding,track_id:jump.trackId,source_track_id:jump.sourceTrackId,frame}
}

/** Match the presented frame's IEEE-754 media time to rational native PTS. */
export function matchTrajectoryFrame(binding:Binding,frames:Frame[],time:number):Frame|null {
  if(!Number.isFinite(time)||time<0)return null
  const bits=new DataView(new ArrayBuffer(8))
  bits.setFloat64(0,time,false)
  const high=bits.getUint32(0,false),low=bits.getUint32(4,false),exponent=(high>>>20)&2047
  let numerator=(BigInt(high&1048575)<<32n)|BigInt(low),denominator=1n
  const power=exponent===0?-1074:exponent-1023-52
  if(exponent!==0)numerator|=1n<<52n
  if(power>=0)numerator<<=BigInt(power);else denominator<<=BigInt(-power)
  const base=BigInt(binding.time_base_den),target=numerator*base,tolerance=denominator*base
  let candidate:Frame|null=null
  for(const frame of frames){
    const difference=nativeNumerator(binding,frame.pts)*denominator-target
    if((difference<0n?-difference:difference)*1000000n>tolerance)continue
    if(candidate!==null&&candidate.frame_id!==frame.frame_id)return null
    candidate=candidate??frame
  }
  return candidate
}

function retryPreparation(signal:AbortSignal):Promise<void> {
  return new Promise((resolve,reject)=>{
    if(signal.aborted){reject(signal.reason);return}
    const timer=window.setTimeout(()=>{signal.removeEventListener('abort',stop);resolve()},350)
    function stop(){window.clearTimeout(timer);reject(signal.reason)}
    signal.addEventListener('abort',stop,{once:true})
  })
}

async function readTracking<T>(path:string,signal:AbortSignal,decode:(value:unknown)=>T):Promise<T> {
  for(let attempt=0;;attempt++){
    try{return await requestPrototypeJson(path,{signal,timeoutMs:60_000},decode)}
    catch(error){
      if(attempt>=12||!(error instanceof PrototypeApiError)||error.code!=='recording_tracking_index_preparing')throw error
      await retryPreparation(signal)
    }
  }
}

export function RecordingTrajectoryPlayer({run,jump,focusedTrack,onTrackPresented,visible=true}:{
  run:FileRun;jump:RecordingTrackJump|null;focusedTrack:number|null;onTrackPresented?(jump:RecordingTrackJump):void;visible?:boolean
}) {
  const video=useRef<HTMLVideoElement|null>(null)
  const runtime=useRef<{seek(target:JumpTarget):boolean;clearJump():void;retry():void}|null>(null)
  const [appearance,setAppearance]=useState<{width:number;height:number}|null>(null)
  const [shown,setShown]=useState<Presentation|null>(null)
  const [status,setStatus]=useState('Loading saved track overlays…')
  const [jumpMessage,setJumpMessage]=useState('')
  const [videoFailed,setVideoFailed]=useState(false)
  const [overlayFailed,setOverlayFailed]=useState(false)
  const [presentedJump,setPresentedJump]=useState<{jump:RecordingTrackJump;frameId:number}|null>(null)
  const completedJump=useRef<RecordingTrackJump|null>(null)

  useEffect(()=>{
    if(visible&&jump===presentedJump?.jump&&!jump?.automaticSignal?.aborted&&shown?.frame.frame_id===presentedJump.frameId&&!videoFailed){
      completedJump.current=jump
      onTrackPresented?.(jump)
    }
  },[jump,presentedJump,shown?.frame.frame_id,videoFailed,onTrackPresented,visible])

  useEffect(()=>{
    const node=video.current
    if(!node)return
    if(!visible){node.pause();return}
    const base=recordingUrl(run).replace(/\/recording$/,'')
    const cache=new Map<number,Window>(),requests=new Map<number,AbortController>(),errors=new Map<number,string>()
    let disposed=false,callback:number|null=null,presented:number|null=null,duringSeek:number|null=null
    let seekPosition:number|null=null
    let binding:Binding|null=null,pinned:JumpTarget|null=null,seekPending:JumpTarget|null=null
    let seekGeneration=0,jumpMatched=false
    const clear=(message:string)=>{setShown(null);setStatus(message)}
    const supported=typeof node.requestVideoFrameCallback==='function'&&typeof node.cancelVideoFrameCallback==='function'
    function admit(next:Binding){
      if(binding&&!sameBinding(binding,next))throw new Error('The saved trajectory changed.')
      binding=next
    }

    function show(time:number) {
      if(disposed||node!.seeking)return
      const window=bucketAt(time),source=cache.get(window)
      setOverlayFailed(errors.has(window))
      // Near a bucket edge a native frame within tolerance can come from an adjacent bucket.
      const near=Math.abs(time-Math.round(time/WINDOW_SECONDS)*WINDOW_SECONDS)<=0.000001
      const extra=near?(cache.get(window-1)?.frames??[]).concat(cache.get(window+1)?.frames??[]):[]
      const known=source??pinned
      const frames=source?[...source.frames,...extra]:extra
      if(pinned)frames.push(pinned.frame)
      const matched=known?matchTrajectoryFrame(known,frames,time):null
      if(matched&&known){
        if(node!.videoWidth!==known.width||node!.videoHeight!==known.height){
          clear('Source dimensions differ from the saved track overlay.')
          return
        }
        setShown({binding:known,frame:matched})
        setStatus(matched.objects.length?'Saved tracks aligned to this video frame.':'No confirmed tracks on this video frame.')
        if(pinned?.frame.frame_id===matched.frame_id){
          jumpMatched=true
          setJumpMessage('Track '+pinned.source_track_id+' matched to this video frame.')
          const targetJump=pinned.jump
          if(matched.objects.some((object)=>object.source_track_id===targetJump.sourceTrackId&&object.box[2]>object.box[0]&&object.box[3]>object.box[1])){
            setPresentedJump((previous)=>previous?.jump===targetJump&&previous.frameId===matched.frame_id?previous:{jump:targetJump,frameId:matched.frame_id})
          }
        }else if(jumpMatched){
          setJumpMessage('')
          jumpMatched=false
        }
      }else if(errors.has(window))clear(errors.get(window)!)
      else clear(source?'This video frame has no matching saved track frame.':'Loading saved track overlays…')
      if(!source)load(window)
      if(binding&&(time%WINDOW_SECONDS>=WINDOW_SECONDS-1||near))load(window+1)
      if(binding&&near&&window>0)load(window-1)
    }

    function load(window:number) {
      if(!supported||disposed||!count(window)||cache.has(window)||requests.has(window)||errors.has(window))return
      const abort=new AbortController()
      requests.set(window,abort)
      void readTracking(base+'/tracking-window?window='+window,abort.signal,
        (value)=>decodeTrajectoryWindow(value,run,window)).then((value)=>{
        if(disposed||abort.signal.aborted)return
        admit(value)
        cache.set(window,value)
        if(cache.size>MAX_WINDOWS){
          const active=bucketAt(presented??node!.currentTime)
          const victim=[...cache.keys()].sort((a,b)=>Math.abs(b-active)-Math.abs(a-active))[0]
          if(victim!==undefined)cache.delete(victim)
        }
        if(presented!==null)show(presented)
      }).catch((error)=>{
        if(disposed||abort.signal.aborted)return
        const detail=error instanceof PrototypeApiError&&error.code==='recording_tracking_index_unprepared'
          ?'Track overlays have not been prepared. The recording is still playable.'
          :'Track overlays could not load. The recording is still playable.'
        errors.set(window,detail)
        if(bucketAt(presented??node!.currentTime)===window){
          setOverlayFailed(true)
          if(presented!==null)show(presented)
          else clear(detail)
        }
      }).finally(()=>{if(requests.get(window)===abort)requests.delete(window)})
    }

    function requestFrame(){
      if(!supported||disposed||callback!==null)return
      const ticket=seekGeneration
      callback=node!.requestVideoFrameCallback((_now,info)=>{
        if(ticket!==seekGeneration)return
        callback=null
        if(disposed)return
        const time=info.mediaTime
        if(Number.isFinite(time)&&time>=0){
          if(node!.seeking){
            if(seekPresentationMatches(seekPosition,node!.currentTime,time))duringSeek=time
          }
          else{presented=time;show(time)}
        }
        requestFrame()
      })
    }
    function size(){
      if(node!.videoWidth>0&&node!.videoHeight>0)setAppearance({width:node!.videoWidth,height:node!.videoHeight})
      if(seekPending){
        const target=seekPending
        seekPending=null
        if(!target.jump.automaticSignal?.aborted&&!seek(target))setJumpMessage('The saved track time falls outside playback.')
      }
    }
    function seeking(){
      seekGeneration++
      if(callback!==null&&supported)node!.cancelVideoFrameCallback(callback)
      callback=null
      presented=null;duringSeek=null
      seekPosition=node!.currentTime
      const window=bucketAt(seekPosition)
      for(const [key,abort] of requests)if(Math.abs(key-window)>1){abort.abort();requests.delete(key)}
      clear(supported?'Seeking recording…':'Seeking recording without track overlays.')
      load(window)
      requestFrame()
    }
    function seeked(){
      // Some browsers submit the paused frame just before firing seeked.
      if(duringSeek!==null&&seekPresentationMatches(seekPosition,node!.currentTime,duringSeek)){
        presented=duringSeek
        show(presented)
      }else if(presented===null&&supported)clear('Waiting for the sought video frame…')
      duringSeek=null
      seekPosition=null
      requestFrame()
    }
    function seek(target:JumpTarget){
      admit(target)
      pinned=target
      if(!Number.isFinite(node!.duration)){seekPending=target;return true}
      const seconds=mediaSeconds(target,target.frame.pts)
      if(seconds<0||seconds>=node!.duration)return false
      node!.pause()
      if(presented!==null&&matchTrajectoryFrame(target,[target.frame],presented)){
        show(presented)
        return true
      }
      load(bucketAt(seconds))
      requestFrame()
      node!.currentTime=recordingFrameSeekTime(seconds,node!.duration)
      return true
    }

    runtime.current={seek,clearJump(){
      pinned=null;seekPending=null;duringSeek=null;jumpMatched=false
    },retry(){
      errors.clear()
      setOverlayFailed(false)
      clear('Loading saved track overlays…')
      load(bucketAt(presented??node.currentTime))
    }}
    if(supported){requestFrame();load(bucketAt(node.currentTime))}
    else clear('This browser supports playback without frame-matched track overlays.')
    if(node.readyState>=1)size()
    for(const [name,handler] of [['loadedmetadata',size],['resize',size],['seeking',seeking],['seeked',seeked]] as const)node.addEventListener(name,handler)
    return ()=>{
      disposed=true;runtime.current=null
      requests.forEach((request)=>request.abort())
      if(callback!==null&&supported)node.cancelVideoFrameCallback(callback)
      for(const [name,handler] of [['loadedmetadata',size],['resize',size],['seeking',seeking],['seeked',seeked]] as const)node.removeEventListener(name,handler)
    }
  },[run,visible])

  useEffect(()=>{
    runtime.current?.clearJump()
    if(!visible||(jump&&completedJump.current===jump))return
    if(!jump||jump.automaticSignal?.aborted){setJumpMessage('');return}
    const abort=new AbortController(),base=recordingUrl(run).replace(/\/recording$/,'')
    const cancelAutomatic=()=>{abort.abort();runtime.current?.clearJump()}
    jump.automaticSignal?.addEventListener('abort',cancelAutomatic,{once:true})
    setJumpMessage('Finding the selected track in the recording…')
    void readTracking(base+'/tracking-target/'+encodeURIComponent(jump.trackId),abort.signal,
      (value)=>decodeTrajectoryTarget(value,run,jump)).then((target)=>{
      if(abort.signal.aborted)return
      setJumpMessage('Seeking to a saved observation of track '+target.source_track_id+'…')
      const ok=runtime.current?.seek({...target,jump})
      if(ok===false)setJumpMessage('The saved track time falls outside playback.')
    }).catch(()=>{
      if(!abort.signal.aborted)setJumpMessage('This track could not be located. You can still use recording playback.')
    })
    return()=>{jump.automaticSignal?.removeEventListener('abort',cancelAutomatic);abort.abort()}
  },[run,jump,visible])

  const frame=videoFailed?null:shown?.frame
  return <figure className="review-studio__trajectory">
    <div className="review-studio__playback-stage" style={appearance?{aspectRatio:appearance.width+'/'+appearance.height}:undefined}>
      <video ref={video} aria-label="Saved recording playback" className="review-studio__playback-video"
        controls preload="metadata" playsInline src={recordingUrl(run)}
        onError={()=>{setVideoFailed(true);setShown(null)}} onLoadedData={()=>setVideoFailed(false)}/>
      {frame&&frame.objects.length>0&&<div className="review-studio__playback-overlay" data-tracking-frame-id={frame.frame_id}
        aria-label={'Saved tracks for video frame '+frame.frame_id}>
        {frame.objects.filter((object)=>object.box[2]>object.box[0]&&object.box[3]>object.box[1]).map((object)=>
          <div key={object.source_track_id} data-source-track-id={object.source_track_id}
            className={'review-studio__trajectory-box'+(object.source_track_id===focusedTrack?' review-studio__trajectory-box--selected':'')}
            style={{left:object.box[0]*100+'%',top:object.box[1]*100+'%',width:(object.box[2]-object.box[0])*100+'%',height:(object.box[3]-object.box[1])*100+'%'}}>
            <span>{object.label} · #{object.source_track_id}</span>
          </div>)}
      </div>}
    </div>
    {videoFailed?<p role="alert">The saved recording could not be played.</p>:<figcaption>{status}</figcaption>}
    {jumpMessage&&<p role="status">{jumpMessage}</p>}
    {overlayFailed&&<button type="button" className="review-studio__secondary" onClick={()=>runtime.current?.retry()}>Retry track overlay</button>}
  </figure>
}

type Measurement = {kind:'Passages'|'Turning movements';name:string;direction:string;count:number|null;status:string}
type MeasurementJob = {id:string;start:number;end:number;rows:Measurement[]}
type SavedMeasurements = {jobs:MeasurementJob[];unverified:number}
export function decodeReviewMeasurementJobs(value:unknown,run:FileRun):SavedMeasurements {
  requireValue(isObject(value)&&value.run_id===run.run_id&&value.input_sha256===run.input_sha256&&
    value.run_manifest_sha256===run.run_manifest_sha256&&Array.isArray(value.measurements)&&value.measurements.length<=200&&count(value.unverified_jobs))
  const jobs:MeasurementJob[]=[],seen=new Set<string>()
  for(const job of value.measurements){
    requireValue(isObject(job)&&isUuid(job.job_id)&&!seen.has(job.job_id)&&
      count(job.start_us)&&positive(job.end_us)&&job.start_us<job.end_us&&job.field_accepted===false&&
      digest(job.geometry_sha256)&&isObject(job.measurement_summary))
    seen.add(job.job_id)
    const rows:Measurement[]=[]
    for(const [key,kind] of [['passages','Passages'],['turns','Turning movements']] as const){
      const measures=job.measurement_summary[key]
      requireValue(Array.isArray(measures)&&measures.length<=120)
      for(const row of measures){
        requireValue(isObject(row)&&typeof row.line_or_route==='string'&&row.line_or_route.trim().length>0&&
          typeof row.direction==='string'&&row.direction.trim().length>0&&(row.count===null||count(row.count))&&
          (row.status==='observed'||row.status==='partial_observation'||row.status==='no_observation'))
        requireValue(row.status==='no_observation'?row.count===null:row.status!=='observed'||row.count!==null)
        rows.push({kind,name:row.line_or_route,direction:row.direction,count:row.count,status:row.status})
      }
    }
    if(rows.length>0)jobs.push({id:job.job_id,start:job.start_us,end:job.end_us,rows})
  }
  return {jobs,unverified:value.unverified_jobs}
}
function elapsed(value:number) {
  const seconds=Math.floor(value/1000000)
  return Math.floor(seconds/60)+':'+String(seconds%60).padStart(2,'0')+'.'+String(Math.floor(value/1000)%1000).padStart(3,'0')
}

export function SavedRecordingMeasurements({run,onReports}:{run:FileRun;onReports():void}) {
  const [saved,setSaved]=useState<SavedMeasurements|null>(null),[failed,setFailed]=useState(false),[retry,setRetry]=useState(0)
  useEffect(()=>{
    const abort=new AbortController()
    setFailed(false)
    void requestPrototypeJson('/api/prototype/runs/'+encodeURIComponent(run.run_id)+'/recording-report/measurements',
      {signal:abort.signal},(value)=>decodeReviewMeasurementJobs(value,run)).then((value)=>{
      if(!abort.signal.aborted)setSaved(value)
    }).catch(()=>{if(!abort.signal.aborted)setFailed(true)})
    return()=>abort.abort()
  },[run,retry])
  const jobs=saved?.jobs??[]
  return <section className="review-studio__saved-measurements" aria-label="Saved recording measurements">
    <h2>Saved recording measurements</h2>
    {jobs.length>0?<ul>{jobs.map((job)=><li key={job.id}>
      <span className="review-studio__measurement-range">{elapsed(job.start)}–{elapsed(job.end)} elapsed</span>
      <dl>{job.rows.map((value,index)=><div key={index}>
        <dt>{value.kind} · {value.name} · {value.direction}</dt>
        <dd>{value.count===null?(value.status==='partial_observation'?'Count not confirmed':'No observed coverage'):
          value.count.toLocaleString('en')+(value.status==='partial_observation'?' (partial)':'')}</dd>
      </div>)}</dl>
    </li>)}</ul>:null}
    {saved&&saved.unverified>0&&<p role="status">Some saved measurement packages could not be verified.</p>}
    {failed?<p role="alert">Saved measurements could not be loaded. <button type="button" className="review-studio__secondary" onClick={()=>setRetry((n)=>n+1)}>Retry measurements</button></p>:
      saved===null?<p role="status">Loading saved measurements…</p>:jobs.length===0&&saved.unverified===0?<p>No saved passage or turning measurements for this recording.</p>:null}
    {jobs.length>0?<p className="review-studio__subtle">Exploratory results for each configured line or route and time range.</p>:null}
    <button type="button" className="review-studio__secondary" onClick={onReports}>Open recording reports</button>
  </section>
}
