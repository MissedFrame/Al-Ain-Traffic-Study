import { useEffect, useRef, useState } from 'react'
import type { CSSProperties, ReactNode } from 'react'
import { api, AUTOMATED_PROTOTYPE_ACTOR, fetchReviewImage, isObject, isUuid, operatorReviewRequest, packageFileUrl, PROTOTYPE_CLASSES, PrototypeApiError, sameReviewTarget, study as decodeStudy } from './prototypeApi'
import type { Catalog, Cohort, CohortTarget, EntryOrigin, Evaluation, FileRun, Narrative, OperatorReviewRequest, PackageJob, ProcessingSnapshot, PrototypeClass, PrototypeStudy, ReviewHistory, RunRequest, TablePreview } from './prototypeApi'
import { newStudy } from './studyApi'
import { BrowserCameraPreview } from './BrowserCameraPreview'
import { ReviewStudio } from './ReviewStudio'
import type { ReviewDraft, StudioView } from './ReviewStudio'
import { recordingUrl, reviewSummary, saveReview, reconcileReviewHead, trackingHistory } from './reviewStudioApi'
import type { ReviewAck, ReviewSummary, TrackingHistory, TrackingFrame } from './reviewStudioApi'
import * as liveApi from './liveAnalysisApi'
import type { ClosedLiveRunBinding, LiveCohort, LiveCohortTarget, LiveEvaluation, GeometryRequest, GeometryAck, LiveFrameAck, LiveRunView } from './liveAnalysisApi'
import { createLiveCaptureOwner } from './liveCaptureOwner'
import type { CaptureSnapshot, LiveCaptureOwner } from './liveCaptureOwner'
import { LiveGeometryEditor, emptyLiveGeometry } from './LiveGeometryEditor'

const grid: CSSProperties = { display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(min(100%,240px),1fr))', gap: 16 }
const field: CSSProperties = { display: 'grid', gap: 6, minWidth: 0, marginBottom: 12, fontSize: '.9rem' }
const control: CSSProperties = { width: '100%', minWidth: 0, padding: '10px 12px', border: '1px solid #cbd9dc', borderRadius: 8, font: 'inherit', background: '#fff', color: '#253b47' }
const wrap: CSSProperties = { overflowX: 'auto', maxWidth: '100%', marginTop: 16 }
const cell: CSSProperties = { padding: '9px 12px', borderBottom: '1px solid #e1e9eb', textAlign: 'left', verticalAlign: 'top', overflowWrap: 'anywhere' }
const word: CSSProperties = { overflowWrap: 'anywhere' }
const blankNarrative: Narrative = { version: 1, methodology: '', findings: '', recommendations: '', actor: '', entry_origin: 'operator_entry' }
const activeStates = new Set(['preparing','running','stopping','draining'])
type JobRef = { studyId: string; jobId: string; revision: number }
type StudyEditor = { name:string; site:string; timezone:string; start:string; end:string; weekdays:string; weekends:string; excludedDates:string; narrative:Narrative }
type ReviewIntent = { kind: 'review'; runId: string; trackId: string; request: OperatorReviewRequest; draft: ReviewDraft; advance: boolean; ack?: ReviewAck }
type PendingWrite = { kind: 'run'; request: RunRequest } | ReviewIntent | { kind: 'study'; document: PrototypeStudy; create: boolean } | { kind: 'package'; study: PrototypeStudy; jobId: string }
type SavedRun = FileRun | ClosedLiveRunBinding
type SelectedSource = {kind:'recorded';run:FileRun} | {kind:'live_segment';binding:ClosedLiveRunBinding}
type ReviewQueue = {run_id:string;session_id:string;items:(Cohort['items'][number]|LiveCohort['items'][number])[];next_cursor:string|null}
type EvidenceTarget = CohortTarget | LiveCohortTarget
type GeometryDraft = Pick<GeometryRequest,'counting_config'|'turning_config'>
const stoppedCapture:CaptureSnapshot={phase:'stopped',run:null,result:null,pending:null,skippedSamples:0,error:null}
function isLiveRun(value:SavedRun):value is ClosedLiveRunBinding{return 'version' in value&&value.version===2}
function closedSource(value:SavedRun|null):value is SavedRun{return value!==null&&(value.state==='completed'||value.state==='stopped')&&value.drain_state==='drained'}
function readQueue(selected:SavedRun,cursor:string|null,signal:AbortSignal):Promise<Cohort|LiveCohort>{return isLiveRun(selected)?liveApi.cohort(selected,cursor,signal):api.cohort(selected,cursor,signal)}
function readSummary(selected:SavedRun,signal:AbortSignal):Promise<ReviewSummary>{return isLiveRun(selected)?liveApi.reviewSummary(selected,signal):reviewSummary(selected.run_id,signal)}
function evaluateStudy(selected:SavedRun,document:PrototypeStudy,signal:AbortSignal):Promise<Evaluation|LiveEvaluation>{return isLiveRun(selected)?liveApi.evaluateLiveStudy(document,signal):api.evaluate(document,signal)}
function currentLiveFrameKey(ack:LiveFrameAck|null,currentRun:LiveRunView|null):string|null{
  const segment=currentRun?.segment,identity=ack?.result.identity
  if(!ack||!currentRun||!segment||!identity||!ack.ingress.accepted||identity.run_id!==currentRun.run_id||identity.source_epoch!==currentRun.source_epoch||identity.segment_run_id!==segment.segment_run_id||identity.session_id!==segment.session_id||identity.camera_id!==segment.camera_id||identity.segment_revision!==segment.geometry_revision||identity.geometry_sha256!==segment.geometry_sha256)return null
  return `${identity.run_id}/${identity.source_epoch}/${identity.segment_run_id}/${identity.session_id}/${ack.result.sequence}/${ack.result.image_sha256}`
}
type LiveSourceSize={width:number;height:number}
function liveFrameContext(ack:LiveFrameAck|null,currentRun:LiveRunView|null,source:LiveSourceSize):string|null{
  if(!ack||!currentRun||currentRun.state!=='tracking'||!currentLiveFrameKey(ack,currentRun))return null
  const {request,result}=ack,identity=result.identity,frame=result.frame
  if(source.width!==request.source_width||source.height!==request.source_height||request.width!==frame.width||request.height!==frame.height)return null
  const planes=[source.width,source.height,request.width,request.height,frame.width,frame.height,result.image_width,result.image_height]
  if(!planes.every((n)=>Number.isSafeInteger(n)&&n>0))return null
  return [identity.run_id,identity.source_epoch,identity.camera_id,identity.segment_run_id,identity.session_id,identity.segment_revision,identity.geometry_sha256??'unconfigured',...planes].join('/')
}
function displayedLiveGeometry(front:LiveFrameAck|null,incoming:LiveFrameAck|null,currentRun:LiveRunView|null,source:LiveSourceSize):boolean{
  const context=liveFrameContext(front,currentRun,source)
  return context!==null&&context===liveFrameContext(incoming,currentRun,source)
}

function readStored(key: string): unknown { try { return JSON.parse(localStorage.getItem('prototype.' + key) ?? 'null') } catch { return null } }
function store(key: string, value: unknown) { localStorage.setItem('prototype.' + key, JSON.stringify(value)) }
function readPending(): PendingWrite | null {
  try {
    const p = readStored('pending'); if (!isObject(p)) return null
    if (p.kind === 'review' && isUuid(p.runId) && isUuid(p.trackId)) {
      const request=operatorReviewRequest(p.request)
      const d=p.draft
      const draft:ReviewDraft=isObject(d)&&(d.study_class===null||PROTOTYPE_CLASSES.includes(d.study_class as PrototypeClass))&&typeof d.actor==='string'&&typeof d.reason==='string'&&['operator_entry','automated_walkthrough','synthetic_fixture'].includes(String(d.entry_origin))
        ?d as ReviewDraft:{study_class:request.study_class,actor:request.actor,entry_origin:request.entry_origin,reason:request.reason}
      // A stored ACK is not trusted here. The adapter revalidates it against the
      // exact request and a fresh server head; presence forbids another POST.
      return {kind:'review',runId:p.runId,trackId:p.trackId,request,draft,advance:p.advance===true,...(Object.hasOwn(p,'ack')?{ack:p.ack as ReviewAck}:{})}
    }
    if (p.kind === 'study' && typeof p.create === 'boolean') return { kind: 'study', document: decodeStudy(p.document), create: p.create }
    if (p.kind === 'package' && isUuid(p.jobId)) return { kind: 'package', study: decodeStudy(p.study), jobId: p.jobId }
    if (p.kind === 'run' && isObject(p.request) && isUuid(p.request.operation_id) && typeof p.request.input_id === 'string' && typeof p.request.expected_config_sha256 === 'string' && /^[0-9a-f]{64}$/.test(p.request.expected_config_sha256)) return { kind: 'run', request: p.request as RunRequest }
  } catch { /* Invalid local records never become requests. */ }
  return null
}
function readJobs(): JobRef[] { const v = readStored('jobs'); return Array.isArray(v) ? v.filter((x): x is JobRef => isObject(x) && isUuid(x.studyId) && isUuid(x.jobId) && typeof x.revision === 'number' && Number.isSafeInteger(x.revision) && x.revision > 0) : [] }
function message(e: unknown) { return e instanceof Error ? e.message : 'The operation did not complete.' }
function terminal(r: FileRun | null): r is FileRun { return r !== null && (r.state === 'completed' || r.state === 'stopped') && r.drain_state === 'drained' }
function initialReviewDraft():ReviewDraft { const p=readPending();return p?.kind==='review'?p.draft:{study_class:null,actor:'',entry_origin:'operator_entry',reason:''} }
function days(value: string): number[] { const a = value.split(',').map((s) => s.trim()).filter(Boolean).map(Number).sort((x,y) => x-y); if (!a.length || new Set(a).size !== a.length || a.some((n) => !Number.isInteger(n) || n < 1 || n > 7)) throw new Error('Enter unique ISO day numbers 1–7 separated by commas.'); return a }
function StudioSection({id,title,children}:{id:string;title:string;children:ReactNode}) { return <section className="review-studio__section" aria-labelledby={id}><div className="review-studio__section-heading"><h2 id={id}>{title}</h2></div>{children}</section> }

export default function PrototypeApp() {
  const [cameraPreviewOpen,setCameraPreviewOpen] = useState(false)
  const [catalog,setCatalog] = useState<Catalog|null>(null), [runs,setRuns] = useState<FileRun[]>([]), [inputId,setInputId] = useState('')
  const activeFileOwner=runs.find((item)=>activeStates.has(item.state))??null
  const [runId,setRunId] = useState(() => { const p=readPending(), s=readStored('run'); return p?.kind==='review'?p.runId:p?.kind==='study'?p.document.prototype_profile.run_id:p?.kind==='package'?p.study.prototype_profile.run_id:isUuid(s)?s:'' })
  const [run,setRun] = useState<FileRun|null>(null), [cohort,setCohort] = useState<ReviewQueue|null>(null), [review,setReview] = useState<ReviewHistory|null>(null)
  const [selectedKind,setSelectedKind]=useState<'recorded'|'live_segment'>(()=>readStored('sourceKind')==='live_segment'?'live_segment':'recorded')
  const [closedLive,setClosedLive]=useState<ClosedLiveRunBinding|null>(null),[closedSegments,setClosedSegments]=useState<ClosedLiveRunBinding[]>([]),[closedCursor,setClosedCursor]=useState<string|null>(null)
  const selectedSource:SelectedSource|null=selectedKind==='live_segment'?(closedLive?{kind:'live_segment',binding:closedLive}:null):(run?{kind:'recorded',run}:null)
  const selectedRun:SavedRun|null=selectedSource?.kind==='live_segment'?selectedSource.binding:selectedSource?.run??null
  const [evidenceTarget,setEvidenceTarget] = useState<EvidenceTarget|null>(null)
  const sourceVideo=useRef<HTMLVideoElement|null>(null),captureOwner=useRef<LiveCaptureOwner|null>(null),captureGeneration=useRef(0)
  const [capture,setCapture]=useState<CaptureSnapshot>(stoppedCapture),[sourceSize,setSourceSize]=useState({width:0,height:0})
  const [geometryDraft,setGeometryDraft]=useState<GeometryDraft>(emptyLiveGeometry),[geometryDirty,setGeometryDirty]=useState(false),[geometryMessage,setGeometryMessage]=useState<string|null>(null)
  const [geometryFront,setGeometryFront]=useState<LiveFrameAck|null>(null)
  const geometryIntent=useRef<GeometryRequest|null>(null),geometryBaseline=useRef<GeometryDraft|null>(null),geometryEpoch=useRef<string|null>(null)
  const geometryPrevious=useRef<{owner:string;segment:string;session:string;camera:string}|null>(null)
  const [reviewClass,setReviewClass] = useState<PrototypeClass|null>(()=>initialReviewDraft().study_class), [actor,setActor] = useState(()=>initialReviewDraft().actor), [origin,setOrigin] = useState<EntryOrigin>(()=>initialReviewDraft().entry_origin), [reason,setReason] = useState(()=>initialReviewDraft().reason)
  const [reviewBaseline,setReviewBaseline]=useState<ReviewDraft|null>(null),[reviewMessage,setReviewMessage]=useState<string|null>(null)
  const [supersededHead,setSupersededHead]=useState<ReviewHistory|null>(null),[summary,setSummary]=useState<ReviewSummary|null>(null)
  const [summaryError,setSummaryError]=useState<string|null>(null),[queueError,setQueueError]=useState<string|null>(null),[queueLoading,setQueueLoading]=useState(false),[queueComplete,setQueueComplete]=useState(false)
  const [mediaMode,setMediaMode]=useState<'evidence'|'recording'>('evidence')
  const [activeView,setActiveView]=useState<StudioView>('review')
  const [studies,setStudies] = useState<PrototypeStudy[]>([]), [saved,setSaved] = useState<PrototypeStudy|null>(null)
  const [name,setName] = useState('Prototype traffic study'), [site,setSite] = useState('Local file demonstration'), [timezone,setTimezone] = useState('')
  const [start,setStart] = useState(''), [end,setEnd] = useState(''), [weekdays,setWeekdays] = useState(''), [weekends,setWeekends] = useState(''), [excludedDates,setExcludedDates] = useState('')
  const [narrative,setNarrative] = useState<Narrative>({...blankNarrative}), [evaluation,setEvaluation] = useState<Evaluation|LiveEvaluation|null>(null)
  const [studyTouched,setStudyTouched]=useState(false)
  const [job,setJob] = useState<PackageJob|null>(null), [jobRefs,setJobRefs] = useState<JobRef[]>(readJobs), [packages,setPackages] = useState<PackageJob[]>([])
  const [pending,setPending] = useState<PendingWrite|null>(readPending), [reviewedPending,setReviewedPending] = useState(false)
  const [busy,setBusy] = useState<string|null>(null), [loading,setLoading] = useState(true), [error,setError] = useState<string|null>(null), [notice,setNotice] = useState<string|null>(null)
  const [runError,setRunError] = useState<string|null>(null), [jobError,setJobError] = useState<string|null>(null)
  const mounted=useRef(true), acting=useRef(false), generation=useRef(0), actionController=useRef<AbortController|null>(null)
  const reviewGeneration=useRef(0),reviewIntent=useRef<ReviewIntent|null>(null)
  const studyEdited=useRef(false),newStudyBaseline=useRef<StudyEditor|null>(null)
  const createId=useRef(crypto.randomUUID())
  const capturePending=(capture.pending!==null&&(capture.pending!=='frame'||capture.error!==null))||geometryIntent.current!==null
  const captureActive=!['stopped','failed'].includes(capture.phase)
  const disabled=loading||busy!==null, locked=disabled||pending!==null||runError!==null||capturePending
  const dirty=saved!==null?(name!==saved.name||site!==saved.site||timezone!==saved.timezone||start!==saved.source_selection.start||end!==saved.source_selection.end||weekdays!==saved.day_comparison.weekday_iso_days.join(',')||weekends!==saved.day_comparison.weekend_iso_days.join(',')||excludedDates!==saved.day_comparison.excluded_local_dates.join(',')||JSON.stringify(narrative)!==JSON.stringify(saved.narrative)):studyTouched
  const reviewDraft:ReviewDraft={study_class:reviewClass,actor,entry_origin:origin,reason}
  const reviewDirty=reviewBaseline!==null&&JSON.stringify(reviewDraft)!==JSON.stringify(reviewBaseline)
  const navigationLocked=locked||reviewDirty||dirty||geometryDirty

  useEffect(()=>{mounted.current=true;return()=>{mounted.current=false;generation.current++;actionController.current?.abort()}},[])
  useEffect(()=>{
    const video=sourceVideo.current;if(!video)return
    const epoch=++captureGeneration.current
    const owner=createLiveCaptureOwner({sourceVideo:video,onChange:(snapshot)=>{
      if(!mounted.current||captureGeneration.current!==epoch)return
      setCapture(snapshot)
      const dimensions={width:video.videoWidth,height:video.videoHeight}
      setGeometryFront((previous)=>displayedLiveGeometry(previous,snapshot.result,snapshot.run,dimensions)?previous:null)
      if(snapshot.run&&geometryEpoch.current!==snapshot.run.source_epoch){
        geometryEpoch.current=snapshot.run.source_epoch;geometryBaseline.current=null;geometryIntent.current=null;geometryPrevious.current=null
        setGeometryDraft(emptyLiveGeometry());setGeometryDirty(false);setGeometryMessage(null)
      }
      if(video.videoWidth>0&&video.videoHeight>0)setSourceSize((previous)=>previous.width===video.videoWidth&&previous.height===video.videoHeight?previous:dimensions)
    }})
    captureOwner.current=owner
    return()=>{captureGeneration.current++;if(captureOwner.current===owner)captureOwner.current=null;owner.dispose()}
  },[])
  useEffect(()=>{
    let disposed=false;const controller=new AbortController();setLoading(true)
    void Promise.allSettled([api.catalog(controller.signal),api.runs(controller.signal),api.studies(controller.signal)]).then(([c,r,s])=>{
      if(disposed)return
      if(c.status==='fulfilled'){setCatalog(c.value);setInputId(c.value.inputs[0]?.input_id??'');setTimezone(c.value.timezone)}
      if(r.status==='fulfilled')setRuns(r.value)
      if(s.status==='fulfilled')setStudies(s.value)
      if([c,r,s].some((x)=>x.status==='rejected'))setError('Some saved data could not be loaded. Refresh available files and saved runs to retry.')
      setLoading(false)
    });return()=>{disposed=true;controller.abort()}
  },[])

  function acceptRun(r:FileRun){setRun(r);setRuns((old)=>[r,...old.filter((x)=>x.run_id!==r.run_id)]);setRunError(null)}
  function adoptRun(r:FileRun){studyEdited.current=false;newStudyBaseline.current=null;setStudyTouched(false);generation.current++;setSelectedKind('recorded');setClosedLive(null);setRunId(r.run_id);setCohort(null);setReview(null);setEvidenceTarget(null);setSaved(null);setEvaluation(null);setJob(null);setStart('');setEnd('');acceptRun(r);try{store('run',r.run_id);store('sourceKind','recorded')}catch{/* Visible ID remains available. */}}
  function selectRun(id:string,kind:'recorded'|'live_segment'='recorded'){if(!allowUserTransition())return;studyEdited.current=false;newStudyBaseline.current=null;setStudyTouched(false);generation.current++;reviewGeneration.current++;setSelectedKind(kind);setClosedLive(null);setRunId(id);setRun(null);setRunError(null);setCohort(null);setReview(null);setEvidenceTarget(null);setReviewBaseline(null);setSummary(null);setSummaryError(null);setQueueError(null);setQueueComplete(false);setSaved(null);setEvaluation(null);setJob(null);setStart('');setEnd('');try{store('run',id);store('sourceKind',kind)}catch{setNotice('Run selection could not be retained locally; server data is unchanged.')}}
  useEffect(()=>{
    if(!runId||busy||selectedKind!=='recorded')return
    let disposed=false,timer=0;const controller=new AbortController(),epoch=generation.current
    const poll=async()=>{try{const r=await api.run(runId,controller.signal);if(disposed||epoch!==generation.current)return;acceptRun(r);if(!studyEdited.current){setStart((old)=>old||r.observed_start||r.origin);if(r.observed_end)setEnd((old)=>old||new Date(Date.parse(r.observed_end!)+1000).toISOString())}if(activeStates.has(r.state))timer=window.setTimeout(()=>void poll(),1500)}catch(e){if(!disposed&&!controller.signal.aborted)setRunError(message(e))}};void poll()
    return()=>{disposed=true;controller.abort();window.clearTimeout(timer)}
  },[runId,busy,selectedKind])
  useEffect(()=>{
    if(!activeFileOwner||selectedKind==='recorded'&&activeFileOwner.run_id===runId)return
    let disposed=false,timer=0;const controller=new AbortController(),id=activeFileOwner.run_id
    const poll=async()=>{try{const value=await api.run(id,controller.signal);if(disposed)return;setRuns((old)=>[value,...old.filter((item)=>item.run_id!==id)]);if(activeStates.has(value.state))timer=window.setTimeout(()=>void poll(),1500)}catch(e){if(!disposed&&!controller.signal.aborted)setNotice('Active file owner status unavailable: '+message(e))}}
    void poll();return()=>{disposed=true;controller.abort();window.clearTimeout(timer)}
  },[activeFileOwner?.run_id,runId,selectedKind])
  useEffect(()=>{
    if(!runId||busy||selectedKind!=='live_segment')return
    const controller=new AbortController(),epoch=generation.current;let disposed=false
    void liveApi.getClosedSegment(runId,controller.signal).then((binding)=>{
      if(disposed||epoch!==generation.current)return
      setClosedLive(binding);setRunError(null)
      if(!studyEdited.current){setStart((old)=>old||binding.observed_start||'');if(binding.observed_end)setEnd((old)=>old||new Date(Date.parse(binding.observed_end!)+1000).toISOString())}
    }).catch((e)=>{if(!disposed&&!controller.signal.aborted)setRunError(message(e))})
    return()=>{disposed=true;controller.abort()}
  },[runId,busy,selectedKind])

  async function action<T>(label:string,task:(signal:AbortSignal)=>Promise<T>,accept:(value:T)=>void,write?:PendingWrite){
    if(acting.current||loading||(write&&pending&&JSON.stringify(write)!==JSON.stringify(pending)))return
    if(write&&write.kind!=='review'&&reviewDirty){setReviewMessage('Save or explicitly discard the unsaved review draft first.');return}
    acting.current=true;setBusy(label);setError(null);setNotice(null)
    const epoch=generation.current,controller=new AbortController();actionController.current=controller;let dispatched=false
    try{
      if(write){store('pending',write);setPending(write);setReviewedPending(false)}
      dispatched=true;const value=await task(controller.signal)
      if(!mounted.current||epoch!==generation.current)return
      accept(value)
      if(write){localStorage.removeItem('prototype.pending');setPending(null)}
    }catch(e){if(mounted.current&&epoch===generation.current){setError(message(e));if(write&&e instanceof PrototypeApiError&&e.writeOutcome==='rejected'){localStorage.removeItem('prototype.pending');setPending(null)}else if(write&&dispatched)setNotice('This write may have completed. Further writes are locked; reconcile the exact request below. Draft input is retained.')}}
    finally{acting.current=false;if(mounted.current)setBusy(null);if(actionController.current===controller)actionController.current=null}
  }
  function applyReview(h:ReviewHistory,target?:EvidenceTarget){const run=selectedRun;if(!run||h.target.camera_id!==run.camera_id||h.target.session_id!==run.session_id)throw new Error('Review target does not match the selected run.');if(target&&!sameReviewTarget(target,h.target))throw new Error('Queue target and review identity differ.');const candidate=target??(cohort?.run_id===run.run_id?cohort.items.find((item)=>sameReviewTarget(item.target,h.target))?.target:null);setEvidenceTarget((previous)=>candidate??(previous&&sameReviewTarget(previous,h.target)&&(!previous.evidence||previous.evidence.run_id===run.run_id)?previous:null));const draft={study_class:h.current_review?.study_class??null,actor:h.current_review?.actor??actor,entry_origin:h.current_review?.entry_origin??origin,reason:h.current_review?.reason??''};setReview(h);setReviewClass(draft.study_class);setActor(draft.actor);setOrigin(draft.entry_origin);setReason(draft.reason);setReviewBaseline(draft);setReviewMessage(null);setSupersededHead(null);setMediaMode('evidence');setQueueComplete(false);setEvaluation(null)}
  function applyStudy(s:PrototypeStudy){const run=selectedRun;if(s.prototype_profile.run_id!==runId||(run&&!s.source_selection.camera_ids.includes(run.camera_id)))throw new Error('Saved study does not match the selected run.');studyEdited.current=false;newStudyBaseline.current=null;setStudyTouched(false);setSaved(s);setStudies((old)=>[s,...old.filter((x)=>x.study_id!==s.study_id)]);setName(s.name);setSite(s.site);setTimezone(s.timezone);setStart(s.source_selection.start);setEnd(s.source_selection.end);setWeekdays(s.day_comparison.weekday_iso_days.join(','));setWeekends(s.day_comparison.weekend_iso_days.join(','));setExcludedDates(s.day_comparison.excluded_local_dates.join(','));setNarrative(s.narrative);setEvaluation(null)}
  function acceptJob(j:PackageJob){setJob(j);setJobError(null);setJobRefs((old)=>{const next=[{studyId:j.study_id,jobId:j.job_id,revision:j.revision},...old.filter((x)=>x.jobId!==j.job_id)].slice(0,50);try{store('jobs',next)}catch{/* Visible IDs still permit explicit recovery. */}return next});if(j.state==='completed'&&j.manifest)setPackages((old)=>[j,...old.filter((x)=>x.job_id!==j.job_id)])}
  useEffect(()=>{
    if(!job||!['queued','running'].includes(job.state)||busy)return
    let disposed=false,timer=0;const controller=new AbortController()
    const poll=async()=>{try{const j=await api.job(job.study_id,job.job_id,controller.signal);if(disposed)return;acceptJob(j);if(j.state==='queued'||j.state==='running')timer=window.setTimeout(()=>void poll(),1500)}catch(e){if(!disposed&&!controller.signal.aborted)setJobError(message(e))}};void poll()
    return()=>{disposed=true;controller.abort();window.clearTimeout(timer)}
  },[job?.job_id,job?.state,busy])

  function checkSummary(value:ReviewSummary,selected:SavedRun){
    if(value.run_id!==selected.run_id||value.session_id!==selected.session_id||value.run_manifest_sha256!==selected.run_manifest_sha256)throw new Error('Review summary does not match the selected run/session/manifest.')
    return value
  }
  async function queueThrough(selected:SavedRun,signal:AbortSignal,targetId?:string,needNext=false):Promise<ReviewQueue>{
    let cursor:string|null=null,result:ReviewQueue|null=null;const cursors=new Set<string>(),ids=new Set<string>()
    const accumulated:ReviewQueue['items']=[]
    do{
      const page=await readQueue(selected,cursor,signal)
      if(page.run_id!==selected.run_id||page.session_id!==selected.session_id)throw new Error('Queue belongs to a different run/session.')
      for(const item of page.items){if(ids.has(item.target.track_id))throw new Error('Repeated target in queue pagination.');ids.add(item.target.track_id)}
      accumulated.push(...page.items)
      result={run_id:page.run_id,session_id:page.session_id,items:[...accumulated],next_cursor:page.next_cursor}
      const index=targetId?result.items.findIndex((item)=>item.target.track_id===targetId):-1
      if(!targetId||index>=0&&(!needNext||index<result.items.length-1)||!page.next_cursor)break
      if(cursors.has(page.next_cursor))throw new Error('Repeated queue cursor; pagination stopped.')
      cursors.add(page.next_cursor);cursor=page.next_cursor
    }while(cursor)
    if(!result)throw new Error('Queue could not be read.')
    if(targetId&&!result.items.some((item)=>item.target.track_id===targetId))throw new Error('The saved target is absent from the current run queue.')
    return result
  }
  useEffect(()=>{
    const run=selectedRun
    if(!closedSource(run))return
    let disposed=false;const controller=new AbortController(),epoch=generation.current,targetEpoch=reviewGeneration.current,selected=run
    setSummary(null);setSummaryError(null);setQueueLoading(true);setQueueError(null)
    const current=()=>!disposed&&!controller.signal.aborted&&epoch===generation.current
    void Promise.allSettled([readSummary(selected,controller.signal),readQueue(selected,null,controller.signal)]).then(async([s,q])=>{
      if(!current())return
      if(s.status==='fulfilled'){try{setSummary(checkSummary(s.value,selected))}catch(e){setSummaryError(message(e))}}else setSummaryError(message(s.reason))
      if(q.status==='rejected'){setQueueError(message(q.reason));setQueueLoading(false);return}
      if(q.value.run_id!==selected.run_id||q.value.session_id!==selected.session_id){setQueueError('Queue belongs to another session.');setQueueLoading(false);return}
      setCohort(q.value);setQueueLoading(false)
      const p=readPending(),first=p?.kind==='review'&&p.runId===selected.run_id?p.trackId:q.value.items[0]?.target.track_id
      if(!first||reviewGeneration.current!==targetEpoch)return
      try{
        const h=await api.review(selected.run_id,first,controller.signal)
        if(!current()||reviewGeneration.current!==targetEpoch)return
        const target=q.value.items.find((item)=>sameReviewTarget(item.target,h.target))?.target
        if(p?.kind==='review'){
          if(h.target.camera_id!==selected.camera_id||h.target.session_id!==selected.session_id||h.target.target_identity_sha256!==p.request.target_identity_sha256)throw new Error('Pending target identity changed.')
          setReview(h);setEvidenceTarget(target??null);reviewIntent.current=p
          setReviewMessage('Retained review intent is locked until explicit reconciliation; no request has been retried.')
        }else applyReview(h,target)
      }catch(e){if(current())setQueueError(message(e))}
    })
    return()=>{disposed=true;controller.abort()}
  },[runId,selectedRun?.state,selectedRun?.drain_state,selectedRun?.session_id,selectedKind])

  function allowReviewNavigation(){
    return allowUserTransition()
  }
  function chooseTarget(trackId:string){
    const run=selectedRun
    if(!run||!cohort||!allowReviewNavigation())return
    const item=cohort.items.find((row)=>row.target.track_id===trackId)
    if(!item){setQueueError('This target is not in the loaded actual queue.');return}
    reviewGeneration.current++;setReview(null);setEvidenceTarget(null);setReviewBaseline(null);setQueueComplete(false)
    void action('Loading selected review',(s)=>api.review(run.run_id,trackId,s),(h)=>applyReview(h,item.target))
  }
  function loadMoreQueue(){
    const run=selectedRun
    if(!run||!cohort?.next_cursor||!allowReviewNavigation())return
    const selected=run,old=cohort,cursor=cohort.next_cursor
    void action('Loading next actual queue page',(s)=>readQueue(selected,cursor,s),(page)=>{
      if(page.run_id!==selected.run_id||page.session_id!==selected.session_id)throw new Error('Queue session changed.')
      const ids=new Set(old.items.map((item)=>item.target.track_id))
      if(page.items.some((item)=>ids.has(item.target.track_id))||page.next_cursor===cursor)throw new Error('Repeated queue target/cursor.')
      setCohort({...page,items:[...old.items,...page.items]});setQueueError(null)
    })
  }
  function stepTarget(direction:-1|1){
    const run=selectedRun
    if(!run||!cohort||!review||!allowReviewNavigation())return
    const index=cohort.items.findIndex((item)=>item.target.track_id===review.target.track_id),next=cohort.items[index+direction]
    if(next){chooseTarget(next.target.track_id);return}
    if(direction<0||!cohort.next_cursor){setReviewMessage(direction<0?'This is the first loaded target.':'No further queue targets.');return}
    const selected=run,old=cohort,cursor=cohort.next_cursor
    reviewGeneration.current++
    void action('Reading next queue target',async(s)=>{const page=await readQueue(selected,cursor,s);const target=page.items[0]?.target;return{page,target,head:target?await api.review(selected.run_id,target.track_id,s):null}},({page,target,head})=>{
      if(page.run_id!==selected.run_id||page.session_id!==selected.session_id||page.next_cursor===cursor)throw new Error('Queue page identity/cursor mismatch.')
      const ids=new Set(old.items.map((item)=>item.target.track_id));if(page.items.some((item)=>ids.has(item.target.track_id)))throw new Error('Repeated queue target.')
      setCohort({...page,items:[...old.items,...page.items]})
      if(target&&head)applyReview(head,target);else setReviewMessage('Queue page returned no target; no selection was invented.')
    })
  }
  function changeReviewDraft(patch:Partial<ReviewDraft>){
    if(locked)return
    setQueueComplete(false)
    if(patch.study_class!==undefined)setReviewClass(patch.study_class)
    if(patch.actor!==undefined)setActor(patch.actor)
    if(patch.entry_origin!==undefined){setOrigin(patch.entry_origin);if(patch.entry_origin==='automated_walkthrough')setActor(AUTOMATED_PROTOTYPE_ACTOR);else if(actor===AUTOMATED_PROTOTYPE_ACTOR&&patch.actor===undefined)setActor('')}
    if(patch.reason!==undefined)setReason(patch.reason)
    setReviewMessage(null)
  }
  function discardReviewDraft(){
    if(pending||acting.current||!reviewBaseline)return
    setReviewClass(reviewBaseline.study_class);setActor(reviewBaseline.actor);setOrigin(reviewBaseline.entry_origin);setReason(reviewBaseline.reason);setReviewMessage('Unsaved review draft explicitly discarded; no server write occurred.')
  }
  async function performReview(original:ReviewIntent){
    const run=selectedRun
    if(acting.current||loading||!run||run.run_id!==original.runId)return
    if(pending&&(pending.kind!=='review'||pending.runId!==original.runId||pending.trackId!==original.trackId||JSON.stringify(pending.request)!==JSON.stringify(original.request)))return
    acting.current=true;setBusy('Saving and reconciling review');setError(null);setNotice(null);setSummary(null);setSummaryError(null);setQueueComplete(false)
    const epoch=generation.current,selected=run,controller=new AbortController();actionController.current=controller;let intent=original,dispatched=false
    const current=()=>mounted.current&&epoch===generation.current&&!controller.signal.aborted
    try{
      store('pending',intent);setPending(intent);reviewIntent.current=intent
      if(!Object.hasOwn(intent,'ack')){
        dispatched=true
        const ack=await saveReview(intent.runId,intent.trackId,intent.request,controller.signal)
        intent={...intent,ack};reviewIntent.current=intent
        // A known commit is recorded before any GET. Failure below must never
        // become another save, even after a read error or page reload.
        store('pending',intent)
        if(!current())return
        setPending(intent);setEvaluation(null)
      }
      const head=await api.review(intent.runId,intent.trackId,controller.signal)
      if(!current())return
      if(head.target.camera_id!==selected.camera_id||head.target.session_id!==selected.session_id||head.target.target_identity_sha256!==intent.request.target_identity_sha256)throw new Error('Current head belongs to another target identity.')
      const outcome=reconcileReviewHead(intent.ack!,intent.request,head)
      setEvaluation(null)
      if(outcome==='superseded'){
        setReview(head);setSupersededHead(head);setReviewMessage('Your operation committed, but a newer saved head supersedes it. No advance or overwrite occurred. Review the newer head before explicitly discarding the retained draft.');return
      }
      applyReview(head)
      const queue=await queueThrough(selected,controller.signal,intent.trackId,intent.advance)
      const freshSummary=checkSummary(await readSummary(selected,controller.signal),selected)
      const index=queue.items.findIndex((item)=>item.target.track_id===intent.trackId),next=intent.advance?queue.items[index+1]:undefined
      const nextHead=next?await api.review(selected.run_id,next.target.track_id,controller.signal):null
      if(!current())return
      if(next&&nextHead&&!sameReviewTarget(next.target,nextHead.target))throw new Error('Next review identity differs from its actual queue target.')
      localStorage.removeItem('prototype.pending');setPending(null);reviewIntent.current=null;setCohort(queue);setSummary(freshSummary);setSummaryError(null);setQueueError(null)
      if(next&&nextHead){reviewGeneration.current++;applyReview(nextHead,next.target);setNotice('Intended review acknowledged and current head confirmed. Advanced to the next actual target.')}
      else{setQueueComplete(intent.advance&&!queue.next_cursor);setReviewMessage(intent.advance?'Saved and confirmed. The actual queue is exhausted; review progress remains the server summary.':'Original operation reconciled; current head confirmed.');setNotice('Review confirmed. Existing frozen reports remain unchanged.')}
    }catch(e){
      if(!current())return
      setError(message(e))
      if(!Object.hasOwn(intent,'ack')&&e instanceof PrototypeApiError&&e.writeOutcome!=='unknown'){
        try{localStorage.removeItem('prototype.pending')}catch{/* The visible draft remains; an exact old operation is still safe to reconcile. */}
        setPending(null);reviewIntent.current=null;setReviewMessage('Review was not accepted. Draft retained; no advance or automatic overwrite occurred.')
      }else if(Object.hasOwn(intent,'ack'))setReviewMessage('The intended operation is committed. Current/next data could not be confirmed; reconcile to retry reads only. No save or advance is repeated.')
      else if(dispatched)setReviewMessage('Save outcome is unknown. The exact operation and draft are retained; reconcile that operation before navigation.')
      setSummary(null);setSummaryError('Current summary unavailable until reconciliation/readback succeeds.')
    }finally{acting.current=false;if(mounted.current)setBusy(null);if(actionController.current===controller)actionController.current=null}
  }
  function saveAndNext(){
    const run=selectedRun
    if(locked||dirty||queueComplete||!run||!review)return
    try{
      const request=operatorReviewRequest({schema_version:1,operation_id:crypto.randomUUID(),expected_revision:review.head_revision,target_identity_sha256:review.target.target_identity_sha256,...reviewDraft})
      void performReview({kind:'review',runId:run.run_id,trackId:review.target.track_id,request,draft:{...reviewDraft},advance:true})
    }catch(e){setError(message(e));setReviewMessage(message(e))}
  }
  function acceptSupersedingHead(){
    if(acting.current||!supersededHead)return
    try{localStorage.removeItem('prototype.pending');setPending(null);reviewIntent.current=null;applyReview(supersededHead);setNotice('Newer saved head loaded after explicit draft discard. No write or advance occurred.')}catch(e){setError(message(e))}
  }
  function allowUserTransition(){
    if(acting.current||loading||busy!==null||pending||capturePending){setNotice('Finish or reconcile the current operation before changing views or selections.');return false}
    if(reviewDirty||dirty){setNotice('Unsaved review or study draft: save it or use the explicit discard control before navigating.');return false}
    if(geometryDirty){setNotice('Unsaved geometry draft: save it or use the explicit discard control before navigating.');return false}
    if(runError){setNotice('Reload the selected run before changing its context.');return false}
    return true
  }
  function navigate(view:StudioView){if(view===activeView)return;if(!allowUserTransition())return;setCameraPreviewOpen(false);setActiveView(view)}
  function editorSnapshot():StudyEditor{return{name,site,timezone,start,end,weekdays,weekends,excludedDates,narrative:{...narrative}}}
  function touchStudy(){if(locked)return false;if(!saved&&!studyEdited.current)newStudyBaseline.current=editorSnapshot();studyEdited.current=true;setStudyTouched(true);setEvaluation(null);return true}
  function restoreEditor(value:StudyEditor){setName(value.name);setSite(value.site);setTimezone(value.timezone);setStart(value.start);setEnd(value.end);setWeekdays(value.weekdays);setWeekends(value.weekends);setExcludedDates(value.excludedDates);setNarrative({...value.narrative});setEvaluation(null)}
  function discardStudyDraft(){if(pending||acting.current)return;if(saved)applyStudy(saved);else if(newStudyBaseline.current)restoreEditor(newStudyBaseline.current);studyEdited.current=false;newStudyBaseline.current=null;setStudyTouched(false);setNotice('Study draft explicitly discarded without a server write.')}
  function chooseStudy(id:string){if(!id||!allowUserTransition())return;void action('Loading saved study',(signal)=>api.study(id,signal),applyStudy)}
  function newStudyDraft(){if(!allowUserTransition())return;const selected=selectedRun;setSaved(null);createId.current=crypto.randomUUID();restoreEditor({name:'Prototype traffic study',site:selected&&isLiveRun(selected)?'Browser-frame segment':'Local file demonstration',timezone:catalog?.timezone??timezone,start:selected?.observed_start??(selected&&!isLiveRun(selected)?selected.origin:''),end:selected?.observed_end?new Date(Date.parse(selected.observed_end)+1000).toISOString():'',weekdays:'',weekends:'',excludedDates:'',narrative:{...blankNarrative}});studyEdited.current=false;newStudyBaseline.current=null;setStudyTouched(false);setNotice('New local study draft; nothing has been saved.')}
  function studySelector(){return <label className="review-studio__study-selector" style={field}>Saved study for this run<select style={control} disabled={navigationLocked||!selectedRun} value={saved?.study_id??''} onChange={(event)=>chooseStudy(event.target.value)}><option value="">Select a saved study</option>{studies.filter((item)=>item.prototype_profile.run_id===runId).map((item)=><option key={item.study_id} value={item.study_id}>{item.name} · revision {item.revision}</option>)}</select></label>}
  const liveOwnsSlot=captureActive||capturePending||Boolean(capture.run&&capture.run.drain_state!=='drained')
  function startFileRun(){if(liveOwnsSlot){setNotice('Stop live analysis and wait for its real drain before starting file processing.');return}if(!catalog||!inputId||!allowUserTransition())return;const request={operation_id:crypto.randomUUID(),input_id:inputId,expected_config_sha256:catalog.config_sha256};void action('Starting CPU file processing',(signal)=>api.start(request,signal),adoptRun,{kind:'run',request})}
  function stopOwnedRun(){if(!run||!activeStates.has(run.state)||acting.current)return;void action('Requesting owned stop',(signal)=>api.stop(run.run_id,signal),acceptRun)}
  async function stopFileOwner(){const owner=activeFileOwner;if(!owner)return;try{const value=await api.stop(owner.run_id);if(!mounted.current)return;setRuns((old)=>[value,...old.filter((item)=>item.run_id!==value.run_id)]);if(selectedKind==='recorded'&&runId===value.run_id)setRun(value)}catch(e){if(mounted.current)setNotice('File Stop could not be confirmed: '+message(e))}}
  async function startLive(){
    if(!allowUserTransition())return
    if(runs.some((item)=>activeStates.has(item.state))){setNotice('Stop file processing and wait for drain before starting live analysis.');return}
    const owner=captureOwner.current;if(!owner)return
    try{setGeometryMessage(null);await owner.start();if(!mounted.current||captureOwner.current!==owner)await owner.stop('page_closed')}
    catch(e){if(mounted.current)setNotice(message(e))}
  }
  async function stopLive(){try{const owner=captureOwner.current;await owner?.stop('user_stop');if(owner&&!owner.getSnapshot().pending&&['stopped','failed'].includes(owner.getSnapshot().phase)){geometryIntent.current=null;geometryPrevious.current=null;setGeometryMessage('Capture stopped; any unsaved geometry draft is retained locally. Closed-segment eligibility is verified separately.')}}catch(e){if(mounted.current)setNotice(message(e))}}
  function acceptGeometryCompletion(owner:LiveCaptureOwner,request:GeometryRequest,ack?:GeometryAck){
    const fresh=owner.getSnapshot().run,segment=fresh?.segment,previous=geometryPrevious.current
    if(!fresh||!segment||!previous||fresh.run_id!==previous.owner||fresh.source_epoch!==request.source_epoch||segment.segment_run_id===previous.segment||segment.session_id===previous.session||segment.camera_id===previous.camera||segment.geometry_revision!==request.expected_segment_revision+1||segment.counts_state!=='configured'||!segment.geometry_sha256)throw new Error('Current live status has not confirmed the retained geometry transition.')
    if(ack&&(ack.operation_id!==request.operation_id||ack.run_id!==fresh.run_id||ack.source_epoch!==request.source_epoch||ack.previous_segment_run_id!==previous.segment||ack.segment_run_id!==segment.segment_run_id||ack.camera_id!==segment.camera_id||ack.session_id!==segment.session_id||ack.geometry_revision!==segment.geometry_revision||ack.geometry_sha256!==segment.geometry_sha256||ack.geometry_effective_frame_id!==1))throw new Error('Geometry ACK/current segment could not be reconciled; admission stays fenced.')
    geometryIntent.current=null;geometryPrevious.current=null;geometryBaseline.current={counting_config:structuredClone(request.counting_config),turning_config:structuredClone(request.turning_config)}
    setGeometryDraft(geometryBaseline.current);setGeometryDirty(false);setGeometryMessage('Geometry confirmed for the new session. Only fresh subsequently accepted frames contribute; no earlier tracking is backfilled.')
  }
  async function reconcileLive(){try{const owner=captureOwner.current;if(!owner)return;await owner.reconcilePending();if(!mounted.current||captureOwner.current!==owner)return;const snapshot=owner.getSnapshot(),intent=geometryIntent.current;if(intent&&!snapshot.pending){if(snapshot.phase==='running'){const previous=geometryPrevious.current;let ack:GeometryAck|undefined;if(previous&&snapshot.run?.segment?.segment_run_id===previous.segment&&snapshot.run.segment.geometry_revision===intent.expected_segment_revision)ack=await owner.saveGeometry(intent);if(mounted.current&&captureOwner.current===owner)acceptGeometryCompletion(owner,intent,ack)}else if(['stopped','failed'].includes(snapshot.phase)){geometryIntent.current=null;geometryPrevious.current=null;setGeometryMessage('Capture operation closed; no geometry resume was inferred.')}}}catch(e){if(mounted.current)setGeometryMessage(message(e))}}
  async function saveLiveGeometry(){
    const owner=captureOwner.current,current=owner?.getSnapshot().run
    if(!owner||!current?.segment||acting.current||pending||dirty||reviewDirty||!displayedLiveGeometry(geometryFront,capture.result,current,{width:sourceVideo.current?.videoWidth??0,height:sourceVideo.current?.videoHeight??0}))return
    if(geometryIntent.current)return
    const request=geometryIntent.current??{schema_version:1 as const,operation_id:crypto.randomUUID(),expected_segment_revision:current.segment.geometry_revision,source_epoch:current.source_epoch,source_width:sourceVideo.current?.videoWidth??0,source_height:sourceVideo.current?.videoHeight??0,counting_config:structuredClone(geometryDraft.counting_config),turning_config:structuredClone(geometryDraft.turning_config)}
    geometryPrevious.current={owner:current.run_id,segment:current.segment.segment_run_id,session:current.segment.session_id,camera:current.segment.camera_id}
    geometryIntent.current=request;setGeometryMessage('Applying geometry: admission is paused until the exact operation and new session are confirmed.')
    try{
      const ack:GeometryAck=await owner.saveGeometry(request)
      if(!mounted.current||captureOwner.current!==owner)return
      acceptGeometryCompletion(owner,request,ack)
    }catch(e){if(mounted.current){setGeometryMessage(message(e)+' Retained exact geometry operation; reconcile or Stop.');setCapture(owner.getSnapshot())}}
  }
  function changeGeometry(value:GeometryDraft){if(locked||capture.phase==='applying_geometry'||!capture.run||!displayedLiveGeometry(geometryFront,capture.result,capture.run,sourceSize))return;setGeometryDraft(value);setGeometryDirty(true);setGeometryMessage('Unsaved source-plane geometry; counts remain tied to the current activated revision.')}
  function cancelGeometry(){if(capturePending)return;setGeometryDraft(geometryBaseline.current??emptyLiveGeometry());setGeometryDirty(false);setGeometryMessage('Unsaved geometry explicitly discarded; active configuration is unchanged.')}
  function refreshClosedSegments(more=false){if(!allowUserTransition())return;const cursor=more?closedCursor:null;void action('Reading closed live segments',(signal)=>liveApi.listClosedSegments({limit:25,cursor},signal),(page)=>{if(more){const ids=new Set(closedSegments.map((item)=>item.run_id));if(page.items.some((item)=>ids.has(item.run_id))||page.next_cursor===cursor)throw new Error('Repeated closed-segment pagination.')}setClosedSegments(more?[...closedSegments,...page.items]:page.items);setClosedCursor(page.next_cursor)})}
  function prepareUnfrozenRevision(){if(!saved||locked||dirty||reviewDirty)return;const doc={...saved,prototype_profile:{...saved.prototype_profile,expected_review_selection_sha256:null}};void action('Saving a new unfrozen study revision',(signal)=>api.save(doc,signal),(value)=>{applyStudy(value);setNotice('Unfrozen revision saved. Preview is now a separate explicit evaluation action.')},{kind:'study',document:doc,create:false})}

  function buildStudy():PrototypeStudy{
    const run=selectedRun
    if(!closedSource(run))throw new Error('A terminal, drained run is required before saving study evidence.')
    const wd=days(weekdays),we=days(weekends)
    if(new Set([...wd,...we]).size!==7||wd.some((d)=>we.includes(d)))throw new Error('Weekday/weekend definitions must be disjoint and cover all seven ISO days.')
    const dates=excludedDates.split(/[\s,]+/).filter(Boolean).sort()
    if(new Set(dates).size!==dates.length||dates.some((d)=>!/^\d{4}-\d{2}-\d{2}$/.test(d)||!Number.isFinite(Date.parse(d))||new Date(d).toISOString().slice(0,10)!==d))throw new Error('Excluded dates require unique YYYY-MM-DD dates.')
    if(!/(Z|[+-]\d\d:\d\d)$/.test(start)||!/(Z|[+-]\d\d:\d\d)$/.test(end)||!(Date.parse(start)<Date.parse(end)))throw new Error('Use an increasing start/end interval with explicit UTC offset.')
    if(!narrative.actor.trim()||(narrative.entry_origin==='automated_walkthrough'&&narrative.actor!==AUTOMATED_PROTOTYPE_ACTOR))throw new Error('Declare report-text attribution; automated walkthrough actor must be explicit.')
    return{...(saved??newStudy(name,site,timezone,createId.current)),schema_version:3,name,site,timezone,data_kind:saved?.data_kind??'real',source_selection:{camera_ids:[run.camera_id],start,end},day_comparison:{schema_version:1,weekday_iso_days:wd,weekend_iso_days:we,excluded_local_dates:dates},narrative:{...narrative},prototype_profile:{version:1,profile:'review_assisted_prototype',run_id:run.run_id,run_manifest_sha256:run.run_manifest_sha256,expected_review_selection_sha256:null}} as PrototypeStudy
  }
  function saveText(){try{const doc=buildStudy(),create=saved===null;void action(create?'Creating study':'Saving study revision',(s)=>create?api.create(doc,s):api.save(doc,s),(d)=>{applyStudy(d);createId.current=crypto.randomUUID();setNotice('Study and report text saved. Preview then freeze the current review selection.')},{kind:'study',document:doc,create})}catch(e){setError(message(e))}}
  function preview(){
    if(!saved||locked||dirty||reviewDirty)return;setEvaluation(null)
    if(saved.prototype_profile.expected_review_selection_sha256){setNotice('Save a new unfrozen revision explicitly before previewing a current review selection.');return}
    if(!selectedRun)return
    void action('Evaluating saved study',(s)=>evaluateStudy(selectedRun,saved,s),(e)=>{setEvaluation(e);setNotice('Preview only. Freeze this review selection before generating a package.')})
  }
  function freeze(){if(!saved||!evaluation)return;const doc={...saved,prototype_profile:{...saved.prototype_profile,expected_review_selection_sha256:evaluation.review_selection_sha256}};void action('Saving review selection',(s)=>api.save(doc,s),(d)=>{applyStudy(d);setNotice('Review selection saved. Evaluate this frozen revision before generating a package.')},{kind:'study',document:doc,create:false})}
  function evaluateFrozen(){if(!saved||!selectedRun)return;setEvaluation(null);void action('Evaluating frozen study revision',(s)=>evaluateStudy(selectedRun,saved,s),setEvaluation)}
  function reconcile(){
    if(!pending)return
    if(pending.kind==='run'){const p=pending;void action('Reattaching file request',(s)=>api.start(p.request,s),adoptRun,p)}
    else if(pending.kind==='review'){void performReview(reviewIntent.current??pending)}
    else if(pending.kind==='package'){const p=pending;void action('Reattaching package job',(s)=>api.package(p.study,p.jobId,s),acceptJob,p)}
    else{const p=pending;void action('Reloading affected study',(s)=>api.study(p.document.study_id,s),(d)=>{applyStudy(d);setReviewedPending(true);setNotice('Saved state reloaded. Review it before explicitly unlocking; no save was retried.')})}
  }

  const recordingsView=<div className="review-studio__view-content">
    <StudioSection id="prototype-source" title="File processing">
      <div style={grid}><label style={field}>Configured local file<select style={control} disabled={locked||!catalog} value={inputId} onChange={(e)=>{if(allowUserTransition())setInputId(e.target.value)}}><option value="">Select a declared file</option>{catalog?.inputs.map((i)=><option key={i.input_id} value={i.input_id}>{i.label}</option>)}</select></label><label style={field}>Saved file run<select style={control} disabled={navigationLocked||dirty} value={runId} onChange={(e)=>selectRun(e.target.value)}><option value="">Select saved run</option>{runs.map((r)=><option key={r.run_id} value={r.run_id}>{r.input_id} · {r.state} · {r.run_id}</option>)}</select></label></div>
      <div className="review-studio__actions"><button type="button" disabled={navigationLocked||!catalog||!inputId||runs.some((r)=>activeStates.has(r.state))||dirty||liveOwnsSlot} onClick={startFileRun}>Start CPU file processing</button><button type="button" className="review-studio__secondary" disabled={disabled} onClick={()=>{if(!allowUserTransition())return;void action('Refreshing files and saved runs',async(s)=>({c:await api.catalog(s),r:await api.runs(s),d:await api.studies(s)}),({c,r,d})=>{setCatalog(c);setRuns(r);setStudies(d);setNotice('Files and saved runs refreshed. No processing started.')})}}>Refresh available files and saved runs</button><button type="button" className="review-studio__secondary" disabled={disabled||!runId||selectedKind!=='recorded'} onClick={()=>void action('Reloading saved run',(s)=>api.run(runId,s),acceptRun)}>Reload saved run</button></div>
      {runError&&<p className="review-studio__feedback review-studio__feedback--error" role="alert">Run status unavailable/stale: {runError}</p>}
      {run&&<><p role="status">Run <strong>{run.state}</strong> · delivery {run.drain_state} · processed {run.processed_frames}, accepted {run.accepted_frames}, rejected {run.rejected_frames}, journal pending {run.journal_pending??'unknown'}.</p><p>Saved tracks {run.persisted_tracks} · passages {run.persisted_passages} · turns {run.persisted_turns} (separate populations).</p><details><summary>Run and input identity</summary><p style={word}>Run {run.run_id}<br/>Camera {run.camera_id}<br/>Session {run.session_id}<br/>Input SHA256 {run.input_sha256}<br/>Model SHA256 {run.model_sha256}<br/>Declared origin {run.origin} ({run.origin_kind})</p></details>{run.error_code&&<p role="alert" className="review-studio__feedback review-studio__feedback--error">Run failure: {run.error_code}. Retained accepted data is not erased.</p>}</>}
      {run&&<ProcessingObserver run={run} paused={busy!==null}/>}
    </StudioSection>
    <StudioSection id="studio-camera-preview" title="Optional browser-camera analysis"><details onToggle={(event)=>setCameraPreviewOpen(event.currentTarget.open)}><summary>Live analysis setup (closed by default)</summary>{cameraPreviewOpen&&<BrowserCameraPreview snapshot={capture} onStart={()=>void startLive()} onStop={()=>void stopLive()} rawPreview={<p className="review-studio__subtle"><a href="#live-capture-source">Persistent raw source preview</a> stays above all four views. It is unannotated; only the separately processed JPEG contains detector annotations.</p>} processedFrame={<LiveProcessedFrame ack={capture.result} currentRun={capture.run} source={sourceSize}/>} geometry={capture.run&&sourceSize.width>0&&sourceSize.height>0?<LiveGeometryEditor source={{...sourceSize,source_epoch:capture.run.source_epoch}} value={geometryDraft} locked={locked||capture.phase!=='running'||!displayedLiveGeometry(geometryFront,capture.result,capture.run,sourceSize)} message={geometryMessage} media={<LiveProcessedFrame planeOnly ack={capture.result} currentRun={capture.run} source={sourceSize} onDecoded={setGeometryFront}/>} onChange={changeGeometry} onSave={()=>void saveLiveGeometry()} onCancel={cancelGeometry}/>:<p>Geometry setup becomes available after actual source dimensions and an analyzed source frame are confirmed. Counts remain unavailable until a valid configuration is explicitly saved.</p>}/>}</details></StudioSection>
    <StudioSection id="studio-closed-live" title="Closed live segments">
      <p>Only configured, closed, drained segments with accepted frames can be selected for manual review and reports. Active capture is separate.</p>
      <div className="review-studio__actions"><button type="button" disabled={navigationLocked} onClick={()=>refreshClosedSegments()}>Refresh closed live segments</button>{closedCursor&&<button type="button" disabled={navigationLocked} onClick={()=>refreshClosedSegments(true)}>Load more closed segments</button>}</div>
      <label style={field}>Saved closed live segment<select style={control} disabled={navigationLocked} value={selectedKind==='live_segment'?runId:''} onChange={(event)=>selectRun(event.target.value,'live_segment')}><option value="">Select a closed live segment</option>{closedLive&&!closedSegments.some((item)=>item.run_id===closedLive.run_id)&&<option value={closedLive.run_id}>{closedLive.run_id} · geometry {closedLive.geometry_revision}</option>}{closedSegments.map((item)=><option key={item.run_id} value={item.run_id}>{item.run_id.slice(0,8)} · geometry {item.geometry_revision} · {item.capture_origin} · server-observed {item.observed_start??'unknown'}</option>)}</select></label>
      {closedLive&&<p style={word}>Selected closed segment {closedLive.run_id} · session {closedLive.session_id} · geometry {closedLive.geometry_revision}. Server receive clock; declared {closedLive.capture_origin}. No recording or physical UTC claim.</p>}
    </StudioSection>
    <StudioSection id="prototype-coverage" title="Recording and coverage">
      {!run?<p>No saved run selected.</p>:<><p>Observed timestamp span: {run.observed_start??'unknown'} → {run.observed_end??'unknown'} (partial), distinct from retained duration.</p>{run.retention?<><p>Retention {run.retention.mode} · {run.retention.bytes} bytes · duration {run.retention.duration_seconds??'unknown'} seconds ({run.retention.duration_basis}).</p><p style={word}>Retained SHA256 {run.retention.sha256} · manifest {run.retention.manifest_sha256}</p></>:<p>No retained-source record confirmed.</p>}<p className="review-studio__subtle">A retained input copy is not a new camera recording. Declared/unknown duration and a short file do not establish continuous 72-hour coverage or physical UTC. Coverage/gap tables retain their measured, declared and unknown states.</p></>}
    </StudioSection>
  </div>
  const resultsView=<div className="review-studio__view-content">
    <StudioSection id="prototype-results" title="Counts, classes, turning movements and comparisons">
      {studySelector()}
      <div className="review-studio__actions"><button type="button" disabled={locked||!saved||dirty||reviewDirty||!saved.prototype_profile.expected_review_selection_sha256} onClick={prepareUnfrozenRevision}>Save new unfrozen revision</button><button type="button" disabled={locked||!saved||dirty||reviewDirty||Boolean(saved.prototype_profile.expected_review_selection_sha256)} onClick={preview}>Preview current review selection</button><button type="button" className="review-studio__secondary" disabled={locked||!saved||dirty||!evaluation||saved.prototype_profile.expected_review_selection_sha256===evaluation.review_selection_sha256} onClick={freeze}>Freeze current review selection</button><button type="button" className="review-studio__secondary" disabled={locked||!saved||dirty||!saved.prototype_profile.expected_review_selection_sha256} onClick={evaluateFrozen}>Evaluate frozen study revision</button></div>
      {!evaluation?<p>No current evaluation displayed. Save changes and preview; failed rechecks do not retain apparently current results.</p>:<><p style={word}>Study {evaluation.study_id} · saved revision {evaluation.revision} · review cut {evaluation.review_selection_sha256}<br/>Narrative hash {evaluation.narrative_sha256}</p><p>Passages {evaluation.summary.passages} = {PROTOTYPE_CLASSES.map((c)=>`${c} ${evaluation.summary.class_counts[c]}`).join(' + ')} + UNKNOWN {evaluation.summary.class_counts.UNKNOWN}. Turning occurrences {evaluation.summary.turning_occurrences} (separate).</p><ul>{[...evaluation.limitations,...evaluation.blockers].map((s,i)=><li key={i}>{s}</li>)}</ul>{evaluation.turning_diagram_svg&&<img alt="Left, through and right turning movement diagram" style={{width:'100%',height:'auto'}} src={'data:image/svg+xml;charset=utf-8,'+encodeURIComponent(evaluation.turning_diagram_svg)}/>}<p className="review-studio__subtle">AM/PM/site candidates and day comparisons remain provisional. Complete populations are in editable files; previews show at most 100 rows.</p>{evaluation.tables.map((t)=><PreviewTable key={t.name} table={t}/>)}</>}
    </StudioSection>
  </div>
  const reportsView=<div className="review-studio__view-content">
    <StudioSection id="prototype-narrative" title="Study window, day definitions and report text">
      {studySelector()}<button type="button" disabled={navigationLocked||!selectedRun} onClick={newStudyDraft}>New study draft</button>
      <fieldset disabled={locked} style={{border:0,padding:0,margin:0,minWidth:0}}><div style={grid}><label style={field}>Study name<input style={control} maxLength={240} value={name} onChange={(e)=>{if(!touchStudy())return;setName(e.target.value);setEvaluation(null)}}/></label><label style={field}>Site label<input style={control} maxLength={240} value={site} onChange={(e)=>{if(!touchStudy())return;setSite(e.target.value);setEvaluation(null)}}/></label><label style={field}>Site timezone<input style={control} value={timezone} onChange={(e)=>{if(!touchStudy())return;setTimezone(e.target.value);setEvaluation(null)}}/></label><label style={field}>Report start, inclusive (ISO with offset)<input style={control} value={start} onChange={(e)=>{if(!touchStudy())return;setStart(e.target.value);setEvaluation(null)}}/></label><label style={field}>Report end, exclusive (ISO with offset)<input style={control} value={end} onChange={(e)=>{if(!touchStudy())return;setEnd(e.target.value);setEvaluation(null)}}/></label><label style={field}>Weekday ISO days (comma separated)<input style={control} placeholder="Explicitly choose days 1–7" value={weekdays} onChange={(e)=>{if(!touchStudy())return;setWeekdays(e.target.value);setEvaluation(null)}}/></label><label style={field}>Weekend ISO days (comma separated)<input style={control} value={weekends} onChange={(e)=>{if(!touchStudy())return;setWeekends(e.target.value);setEvaluation(null)}}/></label><label style={field}>Excluded local dates<input style={control} placeholder="YYYY-MM-DD, …" value={excludedDates} onChange={(e)=>{if(!touchStudy())return;setExcludedDates(e.target.value);setEvaluation(null)}}/></label></div><p className="review-studio__subtle">ISO 1=Monday through 7=Sunday; no weekend definition is inferred. Suggested end is one second after the last observed timestamp. Edit the explicit selection as needed; it does not extend measured coverage.</p><div style={grid}><label style={field}>Report entry origin<select style={control} value={narrative.entry_origin} onChange={(e)=>{if(!touchStudy())return;const o=e.target.value as EntryOrigin;setNarrative((n)=>({...n,entry_origin:o,actor:o==='automated_walkthrough'?AUTOMATED_PROTOTYPE_ACTOR:n.actor===AUTOMATED_PROTOTYPE_ACTOR?'':n.actor}));setEvaluation(null)}}><OriginOptions/></select></label><label style={field}>Report declared actor<input style={control} maxLength={120} readOnly={narrative.entry_origin==='automated_walkthrough'} value={narrative.actor} onChange={(e)=>{if(!touchStudy())return;setNarrative((n)=>({...n,actor:e.target.value}));setEvaluation(null)}}/></label></div>{(['methodology','findings','recommendations'] as const).map((key)=><label style={field} key={key}>{key.charAt(0).toUpperCase()+key.slice(1)}<textarea style={control} rows={4} maxLength={16000} value={narrative[key]} onChange={(e)=>{if(!touchStudy())return;setNarrative((n)=>({...n,[key]:e.target.value}));setEvaluation(null)}}/></label>)}</fieldset>
      <p role="status">{saved?`Saved study revision ${saved.revision}${dirty?' · unsaved changes':' · form matches saved state'}`:'No saved study yet; text is an unsaved local draft.'}</p><div className="review-studio__actions"><button type="button" disabled={locked||!closedSource(selectedRun)||!name.trim()||!site.trim()} onClick={saveText}>{saved?'Save study and report text':'Create study and save report text'}</button><button type="button" className="review-studio__secondary" disabled={disabled||!saved} onClick={()=>{if(saved&&allowUserTransition())void action('Reloading saved study',(s)=>api.study(saved.study_id,s),applyStudy)}}>Reload saved study</button></div>
    </StudioSection>
    <StudioSection id="prototype-exports" title="Saved report packages">
      <button type="button" disabled={locked||dirty||!saved||!evaluation||!saved.prototype_profile.expected_review_selection_sha256||evaluation.review_selection_sha256!==saved.prototype_profile.expected_review_selection_sha256||evaluation.revision!==saved.revision} onClick={()=>{if(!saved)return;const jobId=crypto.randomUUID();void action('Submitting frozen package',(s)=>api.package(saved,jobId,s),acceptJob,{kind:'package',study:saved,jobId})}}>Generate PDF / Excel / CSV</button>
      {job&&<p role="status">Package job {job.job_id}: {job.state} · source study revision {job.revision}{job.error?` · ${job.error}`:''}. Closing the page stops polling, not the server job.</p>}{jobError&&<p className="review-studio__feedback review-studio__feedback--error" role="alert">Package status unavailable: {jobError}</p>}{jobRefs.length>0&&<details open><summary>Retained package requests and history</summary>{jobRefs.map((ref)=><p key={ref.jobId} style={word}>Study {ref.studyId} · revision {ref.revision} · job {ref.jobId} <button type="button" className="review-studio__secondary" disabled={disabled} onClick={()=>void action('Reloading retained package',(s)=>api.job(ref.studyId,ref.jobId,s),acceptJob)}>Check package {ref.jobId.slice(0,8)}</button></p>)}</details>}
      {packages.map((p)=>p.manifest&&<article key={p.job_id} style={{borderTop:'1px solid #dce5e7',marginTop:16,paddingTop:16}}><h3>Frozen report · saved study revision {p.revision}</h3><p style={word}>Package {p.manifest.package_id} · study {p.study_id}. Later corrections or text do not rewrite this package.</p><ul>{p.manifest.files.map((f)=><li key={f.name}><a href={packageFileUrl(p.manifest!,f.name)}>{f.name}</a></li>)}</ul></article>)}<p className="review-studio__subtle">Every prototype file uses the review-assisted profile. No output is field accepted; old frozen reports retain their original review and narrative provenance.</p>
    </StudioSection>
  </div>
  const globalStatus=<div className="review-studio__status-controls">
    <div id="live-capture-source" className="review-studio__live-source" style={{display:captureActive?'block':'none',maxWidth:360,width:'100%'}}>
      <p className="review-studio__subtle">Live raw source · unannotated browser preview. Capture continues across views until Stop; page/camera loss triggers cleanup and a separate server lease fence.</p>
      <video ref={sourceVideo} autoPlay muted playsInline aria-label="Persistent live browser source preview" style={{display:'block',width:'100%',aspectRatio:'16 / 9',objectFit:'contain',background:'#12252c'}} onLoadedMetadata={(event)=>{const node=event.currentTarget;if(node.videoWidth>0&&node.videoHeight>0)setSourceSize({width:node.videoWidth,height:node.videoHeight})}}/>
    </div>
    {(capture.run||capture.phase!=='stopped')&&<div className="review-studio__feedback" aria-label="Live capture ownership and progress">
      <p role="status">Live owner {capture.phase} · pending {capturePending?(capture.pending??'geometry'):'none'} · skipped browser samples {capture.skippedSamples}. {capture.run?.capture_origin??'Browser source pending'} · TEST_ONLY, not field accepted.</p>
      {capture.run&&<><p style={word}>Owner {capture.run.run_id} · epoch {capture.run.source_epoch} · lease remaining {capture.run.lease_seconds_remaining}s · delivery {capture.run.drain_state}.</p><p>Current geometry {capture.run.segment?.geometry_revision??'unavailable'} · accepted {capture.run.segment?.accepted_frames??'unknown'} · journal {capture.run.segment?.journal_pending??'unknown'} · independently read durable last frame {capture.run.segment?.durable_last_frame_id??'unknown'}.</p><p>{capture.run.segment?.counts_state==='configured'?<>Current configured segment only: saved tracks {capture.run.segment.persisted_tracks} · passages {capture.run.segment.passages??'unknown'} · turns {capture.run.segment.turns??'unknown'} · left {capture.run.segment.left??'unknown'} / through {capture.run.segment.through??'unknown'} / right {capture.run.segment.right??'unknown'}.</>:<>Geometry setup required: passage and turning totals are unavailable, not zero. Detector tracking may proceed.</>}</p></>}
      {(capture.error||capture.run?.error_code)&&<p role="alert">Live analysis: {capture.error??capture.run?.error_code}. No recorded-source totals or previous processed image are substituted.</p>}
      <div className="review-studio__actions"><button type="button" disabled={!captureOwner.current||capture.phase==='stopped'&&!capture.pending} onClick={()=>void stopLive()}>Stop live analysis</button>{capturePending&&<button type="button" className="review-studio__secondary" onClick={()=>void reconcileLive()}>Reconcile exact live operation</button>}</div>
    </div>}
    {geometryMessage&&<p role="status">{geometryMessage}</p>}{geometryDirty&&!capturePending&&<button type="button" className="review-studio__secondary" onClick={cancelGeometry}>Discard unsaved geometry draft</button>}
    {activeFileOwner&&<div className="review-studio__actions"><span role="status">File CPU owner {activeFileOwner.run_id.slice(0,8)} · {activeFileOwner.state} · {activeFileOwner.drain_state}. Capture ownership is independent of the saved review selection.</span><button type="button" onClick={()=>void stopFileOwner()}>Stop active file analysis</button></div>}
    {loading&&<p role="status">Loading declared inputs and saved data…</p>}{busy&&<p role="status">{busy}…</p>}
    {error&&<p className="review-studio__feedback review-studio__feedback--error" role="alert">{error}</p>}{notice&&<p className="review-studio__feedback" role="status">{notice}</p>}
    {runError&&<p className="review-studio__feedback review-studio__feedback--error" role="alert">Run status unavailable: {runError}</p>}
    {run?.error_code&&<p className="review-studio__feedback review-studio__feedback--error" role="alert">Run failure: {run.error_code}. Retained accepted data is not erased.</p>}
    {summaryError&&<p role="status">Review summary unavailable: {summaryError}</p>}{queueError&&<p role="status">Queue unavailable: {queueError}</p>}{jobError&&<p role="alert">Package status unavailable: {jobError}</p>}
    {reviewMessage&&<p className="review-studio__feedback" role="status">{reviewMessage}</p>}
    {selectedKind==='recorded'&&run&&<div className="review-studio__actions"><span role="status">Run {run.state} · accepted {run.accepted_frames} / processed {run.processed_frames} · rejected {run.rejected_frames} · pending journal {run.journal_pending??'unknown'} · {run.drain_state}. File analysis only; partial TEST_ONLY.</span>
      <button type="button" disabled={disabled||!activeStates.has(run.state)} onClick={stopOwnedRun}>Stop selected run</button>
      <button type="button" className="review-studio__secondary" disabled={disabled} onClick={()=>void action('Reloading saved run',(signal)=>api.run(run.run_id,signal),acceptRun)}>Reload run status</button>
    </div>}
    {selectedKind==='live_segment'&&closedLive&&<p role="status">Saved closed live selection {closedLive.run_id.slice(0,8)} · {closedLive.accepted_frames} accepted frames · {closedLive.persisted_passages} passages · {closedLive.persisted_turns} turns · drained. This saved source is separate from any current capture owner.</p>}
    {dirty&&!pending&&<button type="button" className="review-studio__secondary" disabled={disabled} onClick={discardStudyDraft}>Discard unsaved study draft</button>}
    {reviewDirty&&!pending&&<button type="button" className="review-studio__secondary" disabled={disabled} onClick={discardReviewDraft}>Discard unsaved review draft</button>}
    {supersededHead&&<button type="button" className="review-studio__secondary" disabled={disabled} onClick={acceptSupersedingHead}>Use newer saved head and discard retained draft</button>}
    {pending&&<div className="review-studio__feedback review-studio__feedback--warning"><p>Retained {pending.kind} operation. {pending.kind==='review'&&Object.hasOwn(pending,'ack')?'Known committed ACK: reconciliation retries reads only.':'The exact original request is retained; further context changes are locked.'}</p>
      <button type="button" disabled={disabled} onClick={reconcile}>Reconcile original request</button>
      {pending.kind==='study'&&<><button type="button" disabled={disabled} onClick={()=>{const p=pending;void action('Retrying exact retained study request',(signal)=>p.create?api.create(p.document,signal):api.save(p.document,signal),applyStudy,p)}}>Retry original study request</button><button type="button" disabled={disabled||!reviewedPending} onClick={()=>{try{localStorage.removeItem('prototype.pending');setPending(null);setReviewedPending(false);setNotice('Saved state explicitly acknowledged; no automatic save was performed.')}catch(e){setError(message(e))}}}>I reviewed saved state; unlock writes</button></>}
    </div>}
  </div>
  const currentSummary=summary?.run_id===runId&&summary.session_id===selectedRun?.session_id&&summary.run_manifest_sha256===selectedRun?.run_manifest_sha256?summary:null
  const selectedEvidence=evidenceTarget&&review&&sameReviewTarget(evidenceTarget,review.target)?evidenceTarget:null
  const media=<>
    <div role="group" aria-label="Recording and retained target evidence" className="review-studio__media-tabs">
      <button type="button" aria-pressed={mediaMode==='evidence'} onClick={()=>setMediaMode('evidence')}>Selected target evidence</button>
      {selectedKind==='recorded'&&<button type="button" aria-pressed={mediaMode==='recording'} onClick={()=>setMediaMode('recording')}>Recording playback</button>}
    </div>
    {selectedKind==='recorded'&&mediaMode==='recording'?<RecordingPlayer key={run?.run_id??'none'} run={run}/>:<EvidenceViewer key={runId+'/'+(review?.target.track_id??'none')} runId={runId} target={selectedEvidence} liveBinding={closedLive}/>}
    <p className="review-studio__subtle">{selectedKind==='live_segment'?'Closed live target JPEGs use server-observed receive time and browser diagnostic media time, not native PTS or a retained recording.':'Retained target evidence is separate. Recording playback uses only admitted, exactly frame-matched tracking.'}</p>
    <div role="list" aria-label="Actual retained target evidence thumbnails" className="review-studio__evidence-strip">
      {(cohort?.run_id===runId?cohort.items:[]).slice(0,6).map((item)=><div role="listitem" className="review-studio__evidence-card" key={item.target.track_id}>
        <EvidenceViewer compact runId={runId} target={item.target} liveBinding={closedLive}/>
        <button type="button" disabled={navigationLocked} aria-pressed={review?.target.track_id===item.target.track_id} onClick={()=>chooseTarget(item.target.track_id)}>Track #{item.target.source_track_id??'unknown'}</button>
      </div>)}
    </div>
  </>
  const reviewDetails=<>
    {loading&&<p role="status">Loading saved runs…</p>}{busy&&<p role="status">{busy}…</p>}{error&&<p role="alert">{error}</p>}{notice&&<p role="status">{notice}</p>}
    <p>Actor labels are declared, not authenticated human validation. Automated walkthrough entries must identify “Automated prototype walkthrough”. No classifier confidence is invented.</p>
    {reviewDirty&&!pending&&<button type="button" disabled={disabled} onClick={discardReviewDraft}>Discard unsaved review draft</button>}
    {supersededHead&&<button type="button" disabled={disabled} onClick={acceptSupersedingHead}>Use newer saved head and discard retained draft</button>}
    {pending&&<p role="status">Retained {pending.kind} operation. {pending.kind==='review'&&Object.hasOwn(pending,'ack')?'Known committed ACK; reconciliation retries reads only.':'Further writes and target navigation remain locked.'}</p>}
    {review&&<><p style={word}>Run {runId} · track {review.target.track_id} · session {review.target.session_id??'unknown'} · raw label {review.target.observed_label??'unknown'} · head {review.head_revision}</p>
      <h4>Saved assignment history</h4>{review.items.map((r)=><p key={r.operation_id}>Revision {r.review_revision}: {r.study_class??'UNKNOWN'} · {r.actor} · {r.entry_origin} · {r.recorded_at}<br/>{r.reason}</p>)}
    </>}
    <button type="button" disabled={disabled||pending!==null||reviewDirty||!review||!selectedRun} onClick={()=>{const run=selectedRun;if(run&&review)void action('Reloading review history',(s)=>api.review(run.run_id,review.target.track_id,s),applyReview)}}>Reload saved review history</button>
    <button type="button" disabled={disabled||pending!==null||reviewDirty||!closedSource(selectedRun)} onClick={()=>{const run=selectedRun;if(!run||!allowUserTransition())return;void action('Refreshing current queue and summary',async(s)=>({q:await queueThrough(run,s,review?.target.track_id),m:checkSummary(await readSummary(run,s),run)}),({q,m})=>{setCohort(q);setSummary(m);setSummaryError(null);setQueueError(null)})}}>Refresh queue and review summary</button>
  </>
  return <ReviewStudio
    modeLabel={selectedKind==='live_segment'?'Stopped live segment · server-observed time':undefined}
    recording={{title:saved?.name??(selectedKind==='live_segment'?'Stopped live segment review':'Traffic recording review'),kindLabel:selectedKind==='live_segment'?'Live segment':undefined,sourceLabel:selectedKind==='live_segment'?(closedLive?`Closed browser segment · ${closedLive.capture_origin}`:'Select a closed live segment'):(catalog?.inputs.find((item)=>item.input_id===run?.input_id)?.label??run?.input_id??'Select a saved recorded run'),dateLabel:selectedKind==='live_segment'?(closedLive?.observed_start?'Server-observed '+closedLive.observed_start.split('T')[0]:'Server-observed date unavailable'):(run?'Declared '+run.origin.split('T')[0]:'Date unavailable'),durationLabel:selectedKind==='live_segment'?'Partial receive-clock evidence':run?.retention?.duration_seconds!=null?`${run.retention.duration_seconds.toFixed(1)}s ${run.retention.duration_basis==='measured_metadata'?'measured':run.retention.duration_basis==='declared'?'declared':'(basis unknown)'}`:'Duration unavailable',statusLabel:selectedRun?`${selectedRun.state} · partial TEST_ONLY`:'No saved source selected',selection:<div className="review-studio__actions"><label className="review-studio__run-select"><span>Saved recording</span><select aria-label="Review studio saved run" disabled={navigationLocked||dirty} value={selectedKind==='recorded'?runId:''} onChange={(event)=>selectRun(event.target.value)}><option value="">Select saved run</option>{runs.map((r)=><option key={r.run_id} value={r.run_id}>{r.input_id} · {r.state} · {r.run_id.slice(0,8)}</option>)}</select></label><label className="review-studio__run-select"><span>Closed live segment</span><select aria-label="Review studio closed live segment" disabled={navigationLocked} value={selectedKind==='live_segment'?runId:''} onChange={(event)=>selectRun(event.target.value,'live_segment')}><option value="">Select closed segment</option>{closedLive&&!closedSegments.some((item)=>item.run_id===closedLive.run_id)&&<option value={closedLive.run_id}>{closedLive.run_id.slice(0,8)} · geometry {closedLive.geometry_revision}</option>}{closedSegments.map((item)=><option key={item.run_id} value={item.run_id}>{item.run_id.slice(0,8)} · geometry {item.geometry_revision} · {item.capture_origin}</option>)}</select></label><button type="button" className="review-studio__secondary" disabled={navigationLocked} onClick={()=>refreshClosedSegments()}>Refresh closed segments</button>{closedCursor&&<button type="button" disabled={navigationLocked} onClick={()=>refreshClosedSegments(true)}>More closed segments</button>}</div>}}
    metrics={{tracks:currentSummary?.total_tracks??null,crossings:currentSummary?.crossings??null,turns:currentSummary?.turns??null,left:currentSummary?.left??null,through:currentSummary?.through??null,right:currentSummary?.right??null,crossing_classes:currentSummary?.crossing_classes??null,provenance:summaryError??(selectedKind==='live_segment'?'Saved closed live segment only; current operator heads, separate passage/turn populations. Partial server receive clock and declared browser/fixture origin, not physical capture UTC or field acceptance.':'Actual current operator heads; tracks, crossings and turns are separate populations. Recorded test geometry and declared clock, not field acceptance.')}}
    media={media}
    review={{target:review?.target??null,reviewed:review?.current_review!==null&&review?.current_review!==undefined,head_revision:review?.head_revision??0,draft:reviewDraft,locked:locked,pending:pending?.kind==='review',message:reviewMessage??error??busy??notice,onDraftChange:changeReviewDraft,onPrevious:()=>stepTarget(-1),onNext:()=>stepTarget(1),onSaveNext:saveAndNext,onReconcile:reconcile}}
    queue={{items:cohort?.run_id===runId?cohort.items:[],selected_track_id:review?.target.track_id??null,loading:queueLoading,next_cursor:cohort?.run_id===runId?cohort.next_cursor:null,complete:queueComplete,total_tracks:currentSummary?.total_tracks??null,reviewed_count:currentSummary?.reviewed_tracks??null,error:queueError,onSelect:chooseTarget,onLoadMore:loadMoreQueue}}
    reportAction={{label:'Prepare report',disabled:disabled,onClick:()=>navigate('reports')}}
    activeView={activeView} onNavigate={navigate} status={globalStatus} views={{recordings:recordingsView,results:resultsView,reports:reportsView}}
    reviewDetails={reviewDetails}/>
}

function OriginOptions(){return <><option value="operator_entry">Operator entry</option><option value="automated_walkthrough">Automated walkthrough</option><option value="synthetic_fixture">Synthetic fixture</option></>}
type VerifiedLiveImage={key:string;context:string;url:string;ack:LiveFrameAck}
function LiveProcessedFrame({ack,currentRun,source,planeOnly=false,onDecoded}:{ack:LiveFrameAck|null;currentRun:LiveRunView|null;source:LiveSourceSize;planeOnly?:boolean;onDecoded?:(front:LiveFrameAck|null)=>void}){
  const [front,setFront]=useState<VerifiedLiveImage|null>(null),[candidate,setCandidate]=useState<VerifiedLiveImage|null>(null),[failure,setFailure]=useState<{context:string;message:string}|null>(null)
  const context=liveFrameContext(ack,currentRun,source),key=context?currentLiveFrameKey(ack,currentRun):null
  const frontRef=useRef<VerifiedLiveImage|null>(null),candidateRef=useRef<VerifiedLiveImage|null>(null),retiredUrl=useRef<string|null>(null)
  const latest=useRef({key,context}),decodeGeneration=useRef(0)
  latest.current={key,context}
  function releaseRetired(){if(retiredUrl.current){URL.revokeObjectURL(retiredUrl.current);retiredUrl.current=null}}
  function clearPresentation(){
    for(const url of new Set([frontRef.current?.url,candidateRef.current?.url,retiredUrl.current]))if(url)URL.revokeObjectURL(url)
    frontRef.current=null;candidateRef.current=null;retiredUrl.current=null
    setFront(null);setCandidate(null);onDecoded?.(null)
  }
  useEffect(()=>()=>{
    decodeGeneration.current++
    for(const url of new Set([frontRef.current?.url,candidateRef.current?.url,retiredUrl.current]))if(url)URL.revokeObjectURL(url)
    frontRef.current=null;candidateRef.current=null;retiredUrl.current=null;onDecoded?.(null)
  },[])
  // The old front remains alive until React commits the verified replacement.
  useEffect(()=>{releaseRetired()},[front?.url])
  useEffect(()=>{
    const generation=++decodeGeneration.current;let disposed=false
    releaseRetired()
    if(candidateRef.current){URL.revokeObjectURL(candidateRef.current.url);candidateRef.current=null;setCandidate(null)}
    if(!context||!key||!ack){clearPresentation();setFailure(null);return()=>{disposed=true}}
    if(frontRef.current&&frontRef.current.context!==context)clearPresentation()
    setFailure(null)
    const current=()=>!disposed&&decodeGeneration.current===generation&&latest.current.key===key&&latest.current.context===context
    void(async()=>{
      const result=ack.result,bytes=Uint8Array.from(atob(result.frame.image_jpeg_base64),(character)=>character.charCodeAt(0))
      const digest=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',bytes.buffer)),(n)=>n.toString(16).padStart(2,'0')).join('')
      if(!current())return
      if(digest!==result.image_sha256)throw new Error('Processed JPEG bytes do not match their receipt.')
      // An effect runs after the previous front's commit; no third URL is kept.
      releaseRetired()
      const image:VerifiedLiveImage={key,context,ack,url:URL.createObjectURL(new Blob([bytes.buffer],{type:'image/jpeg'}))}
      candidateRef.current=image;setCandidate(image)
    })().catch((error)=>{if(current()){clearPresentation();setFailure({context,message:message(error)})}})
    return()=>{
      disposed=true
      if(candidateRef.current?.key===key){URL.revokeObjectURL(candidateRef.current.url);candidateRef.current=null;setCandidate(null)}
    }
  },[key,context])
  const displayed=front?.context===context?front:null,pending=candidate?.context===context&&candidate.key===key?candidate:null
  const error=failure?.context===context?failure.message:null
  function candidateCurrent(image:VerifiedLiveImage){return latest.current.context===image.context&&latest.current.key===image.key&&candidateRef.current?.url===image.url}
  function rejectImage(image:VerifiedLiveImage,reason:string){
    if(!candidateCurrent(image))return
    clearPresentation();setFailure({context:image.context,message:reason})
  }
  const imageStyle:CSSProperties={position:'absolute',inset:0,display:'block',width:'100%',height:'100%',maxHeight:'none',objectFit:'contain'}
  const stage=<div className={planeOnly?'review-studio__geometry-frame':'review-studio__processing-stage'} data-live-stage="true" style={planeOnly?{position:'relative',width:'100%',height:'100%',overflow:'hidden',background:'#080b0d'}:undefined}>
    {displayed&&<img data-live-image="front" data-live-sequence={displayed.ack.result.sequence} src={displayed.url} alt={`Verified displayed live analyzed frame ${displayed.ack.result.frame_id}, sequence ${displayed.ack.result.sequence}`} style={imageStyle} onError={()=>{if(frontRef.current?.url!==displayed.url||latest.current.context!==displayed.context)return;clearPresentation();setFailure({context:displayed.context,message:'Displayed processed JPEG could not be decoded.'})}}/>}
    {pending&&<img data-live-image="candidate" src={pending.url} alt="" aria-hidden="true" style={{...imageStyle,visibility:'hidden',pointerEvents:'none'}} onLoad={(event)=>{
      if(!candidateCurrent(pending))return
      const result=pending.ack.result
      if(event.currentTarget.naturalWidth!==result.image_width||event.currentTarget.naturalHeight!==result.image_height){rejectImage(pending,'Decoded processed JPEG dimensions do not match the receipt.');return}
      releaseRetired();retiredUrl.current=frontRef.current?.url??null
      frontRef.current=pending;candidateRef.current=null;setFront(pending);setCandidate(null);setFailure(null);onDecoded?.(pending.ack)
    }} onError={()=>rejectImage(pending,'Processed JPEG could not be decoded.')}/>}
    {!displayed&&<p role={error?'alert':'status'} style={{position:'absolute',inset:0,display:'grid',placeItems:'center',margin:0,padding:16,color:'#edf5f5',textAlign:'center'}}>{error?'Processed image unavailable: '+error:context?'Verifying processed source image…':'No current verified processed frame. No previous-source image is substituted.'}</p>}
  </div>
  if(planeOnly)return stage
  const result=displayed?.ack.result
  return <figure style={{margin:0}} data-live-segment={result?.identity.segment_run_id} data-live-sequence={result?.sequence}>
    {stage}
    <figcaption style={{minHeight:'2.8em'}}>{result?`Displayed verified frame ${result.frame_id} · sequence ${result.sequence} · writer accepted; durability is reported separately.`:'No verified processed frame displayed. Media space is reserved while unavailable.'}</figcaption>
    <details><summary>Processed source details</summary>{result?<p style={word}>Displayed frame's server receive UTC {result.server_received_utc} · browser media time {result.browser_media_time}s (diagnostic), not physical capture UTC or native PTS.<br/>Declared source {result.identity.capture_origin} · session {result.identity.session_id} · geometry {result.identity.segment_revision}<br/>JPEG {result.image_width}×{result.image_height} · SHA256 {result.image_sha256}</p>:<p>No displayed frame receipt. A prior source or failed image does not establish geometry readiness.</p>}</details>
  </figure>
}
function matchPresentedTrackingFrame(history:TrackingHistory,mediaTime:number):TrackingFrame|null{
  if(!Number.isFinite(mediaTime)||mediaTime<0)return null
  // Compare the actual presented IEEE-754 time to native rational PTS. This
  // avoids FPS/ordinal guesses and unsafe products of otherwise safe integers.
  const bits=new DataView(new ArrayBuffer(8));bits.setFloat64(0,mediaTime,false)
  const high=bits.getUint32(0,false),low=bits.getUint32(4,false),exponent=(high>>>20)&2047
  let numerator=(BigInt(high&1048575)<<32n)|BigInt(low),denominator=1n
  const power=exponent===0?-1074:exponent-1023-52
  if(exponent!==0)numerator|=1n<<52n
  if(power>=0)numerator<<=BigInt(power);else denominator<<=BigInt(-power)
  const nativeDenominator=BigInt(history.time_base_den),nativeBase=BigInt(history.time_base_num),zero=BigInt(history.media_zero_pts)
  let match:TrackingFrame|null=null
  for(const frame of history.frames){
    const nativeNumerator=(BigInt(frame.pts)-zero)*nativeBase
    const difference=nativeNumerator*denominator-numerator*nativeDenominator
    const absolute=difference<0n?-difference:difference
    if(nativeNumerator>=0n&&absolute*1000000n<=denominator*nativeDenominator){
      if(match!==null)return null // An ambiguous tolerance window is not a match.
      match=frame
    }
  }
  return match
}
function RecordingPlayer({run}:{run:FileRun|null}){
  const video=useRef<HTMLVideoElement|null>(null),stage=useRef<HTMLDivElement|null>(null),generation=useRef(0)
  const [failed,setFailed]=useState(false),[history,setHistory]=useState<TrackingHistory|null>(null)
  const [trackingMessage,setTrackingMessage]=useState('Loading accepted tracking history…')
  const [shown,setShown]=useState<{run_id:string;session_id:string;manifest:string;frame:TrackingFrame;mediaTime:number}|null>(null)
  const [content,setContent]=useState<{left:number;top:number;width:number;height:number}|null>(null)
  useEffect(()=>{
    const node=video.current,holder=stage.current,epoch=++generation.current,controller=new AbortController()
    let disposed=false,callback:number|null=null,seekGeneration=0,mediaBroken=false,index:TrackingHistory|null=null
    const current=()=>!disposed&&generation.current===epoch&&!controller.signal.aborted
    const clear=(text:string)=>{if(current()){setShown(null);setTrackingMessage(text)}}
    const cancel=()=>{if(callback!==null&&node&&typeof node.cancelVideoFrameCallback==='function')node.cancelVideoFrameCallback(callback);callback=null}
    const measure=()=>{
      if(!current()||!node||!holder)return
      const bounds=holder.getBoundingClientRect(),width=node.videoWidth,height=node.videoHeight
      if(!(bounds.width>0&&bounds.height>0&&width>0&&height>0)){setContent(null);return}
      const scale=Math.min(bounds.width/width,bounds.height/height),w=width*scale,h=height*scale
      setContent({left:(bounds.width-w)/2,top:(bounds.height-h)/2,width:w,height:h})
    }
    const requestPresented=()=>{
      if(!current()||!node||mediaBroken||node.seeking||typeof node.requestVideoFrameCallback!=='function'||typeof node.cancelVideoFrameCallback!=='function')return
      const ticket=seekGeneration
      const requested=node.requestVideoFrameCallback((_now,metadata)=>{
        if(callback===requested)callback=null
        if(!current()||ticket!==seekGeneration)return
        if(node.seeking||mediaBroken)clear('Seeking: boxes cleared until a new matching frame is presented.')
        else if(index){
          const frame=matchPresentedTrackingFrame(index,metadata.mediaTime)
          if(frame&&node.videoWidth===frame.width&&node.videoHeight===frame.height){
            setShown({run_id:index.run_id,session_id:index.session_id,manifest:index.run_manifest_sha256,frame,mediaTime:metadata.mediaTime})
            setTrackingMessage('Actual accepted tracking aligned to this presented frame.')
          }else clear(frame?'Source dimensions do not match this video; boxes are unavailable.':'This presented frame has no exact admitted PTS match; boxes are cleared.')
        }else clear('Accepted tracking history is not available for this presented frame.')
        requestPresented()
      })
      callback=requested
    }
    const onSeeking=()=>{seekGeneration++;cancel();clear('Seeking: boxes cleared until a new matching frame is presented.')}
    const onSeeked=()=>{cancel();clear('Waiting for a new presented-frame callback after seeking.');measure();requestPresented()}
    const onError=()=>{mediaBroken=true;seekGeneration++;cancel();if(current()){setFailed(true);setShown(null);setTrackingMessage('Recording failed; no tracking boxes or alternate media are substituted.')}}
    const onMetadata=()=>{measure()}
    setFailed(false);setHistory(null);setShown(null);setContent(null);setTrackingMessage('Loading accepted tracking history…')
    if(!node||!holder||!terminal(run))return()=>{disposed=true;controller.abort();generation.current++}
    node.addEventListener('seeking',onSeeking);node.addEventListener('seeked',onSeeked);node.addEventListener('error',onError);node.addEventListener('loadedmetadata',onMetadata)
    const observer=typeof ResizeObserver==='function'?new ResizeObserver(measure):null
    observer?.observe(holder);window.addEventListener('resize',measure);measure()
    const callbacksSupported=typeof node.requestVideoFrameCallback==='function'&&typeof node.cancelVideoFrameCallback==='function'
    if(callbacksSupported)requestPresented();else clear('Presented-frame callbacks are unavailable. Recording playback has no tracking overlay.')
    void trackingHistory(run,controller.signal).then((value)=>{
      if(!current())return
      if(value.run_id!==run.run_id||value.camera_id!==run.camera_id||value.session_id!==run.session_id||value.run_manifest_sha256!==run.run_manifest_sha256||value.input_sha256!==run.input_sha256||value.retained_sha256!==run.retention?.sha256)throw new Error('Tracking history does not bind to this retained run.')
      index=value;setHistory(value)
      if(callbacksSupported)clear('Tracking admitted. Waiting for a new matching presented frame; no currentTime/FPS interpolation is used.')
    }).catch((e)=>{if(current()){index=null;setHistory(null);clear('Tracking unavailable: '+message(e)+'. Recording can play without boxes.')}})
    return()=>{
      disposed=true;generation.current++;controller.abort();seekGeneration++;cancel();observer?.disconnect();window.removeEventListener('resize',measure)
      node.removeEventListener('seeking',onSeeking);node.removeEventListener('seeked',onSeeked);node.removeEventListener('error',onError);node.removeEventListener('loadedmetadata',onMetadata)
      node.pause();node.removeAttribute('src');node.load()
    }
  },[run?.run_id,run?.session_id,run?.run_manifest_sha256,run?.input_sha256,run?.state,run?.drain_state])
  if(!terminal(run))return <p role="status">Recording playback requires a terminal, drained saved run. Processing observations remain in Recordings.</p>
  let url:string
  try{url=recordingUrl(run)}catch(e){return <p role="alert">Recording unavailable: {message(e)}</p>}
  const frame=shown?.run_id===run.run_id&&shown.session_id===run.session_id&&shown.manifest===run.run_manifest_sha256?shown.frame:null
  return <figure style={{margin:0}}>
    <div ref={stage} className="review-studio__playback-stage">
      <video ref={video} controls preload="metadata" src={url} aria-label="Verified retained recording with frame-matched tracking" className="review-studio__playback-video" style={{position:'absolute',inset:0,width:'100%',height:'100%',maxHeight:'none',objectFit:'contain'}}/>
      {!failed&&frame&&content&&<div className="review-studio__playback-content" data-tracking-frame-id={frame.frame_id} data-tracking-session={run.session_id} style={{position:'absolute',left:content.left,top:content.top,width:content.width,height:content.height,pointerEvents:'none'}}>
        <div className="review-studio__playback-overlay" aria-label={`Actual tracking boxes for accepted frame ${frame.frame_id}`}>
          {frame.objects.map((object,index)=><div key={object.track_id+'/'+index} data-track-id={object.track_id} data-confirmed={String(object.confirmed)} style={{position:'absolute',left:`${object.box[0]*100}%`,top:`${object.box[1]*100}%`,width:`${(object.box[2]-object.box[0])*100}%`,height:`${(object.box[3]-object.box[1])*100}%`,border:`2px ${object.confirmed?'solid':'dashed'} ${object.confirmed?'#168253':'#b67a13'}`,boxSizing:'border-box'}}>
            <span title={object.track_id} style={{position:'absolute',left:0,top:0,maxWidth:'100%',fontSize:11,lineHeight:1.2,padding:'2px 3px',background:'#0b1f28',color:'#fff',overflow:'hidden',whiteSpace:'nowrap',textOverflow:'ellipsis'}}>{object.label} · #{object.track_id.split(':').pop()}{!object.confirmed?' · tentative':''}{object.observed===false?' · predicted':''}</span>
          </div>)}
        </div>
      </div>}
    </div>
    {failed&&<p role="alert">Retained recording could not be played. No alternate or previous-run media is substituted.</p>}
    <figcaption>{frame?`Presented accepted frame ${frame.frame_id} · ${frame.objects.length} actual tracking objects`:'Retained recording · no matched tracking frame displayed.'}</figcaption>
    <p className="review-studio__subtle">{trackingMessage} Detector track IDs/labels are not operator LV/MV/HV/MC assignments. Dashed boxes are tentative.</p>
    <details><summary>Frame details</summary><p>Playback boxes come only from the admitted accepted-frame index and the browser's presented media time, with at most1microsecond native-PTS tolerance. Missing/unsupported/seek states have no boxes; review JPEGs never supply playback history. File playback only.</p><p style={word}>Retained SHA256 {run.retention?.sha256??'unavailable'} · declared origin {run.origin} ({run.origin_kind}), not authenticated capture UTC.</p>{history&&<p style={word}>Session {history.session_id} · epoch {history.source_epoch} · source base {history.time_base_num}/{history.time_base_den} · media zero PTS {history.media_zero_pts}<br/>Raw log SHA256 {history.raw_log_sha256}<br/>Timeline metadata SHA256 {history.metadata_sha256}</p>}</details>
  </figure>
}
function ProcessingObserver({run,paused}:{run:FileRun;paused:boolean}) {
  const [view,setView]=useState<{snapshot:ProcessingSnapshot|null;url:string|null;error:string|null}>({snapshot:null,url:null,error:null})
  const latestRun=useRef(run), generation=useRef(0), lastRequest=useRef(-Infinity), flight=useRef<Promise<void>|null>(null)
  const urls=useRef<{shown:string|null;pending:string|null}>({shown:null,pending:null})
  latestRun.current=run
  useEffect(()=>{
    const epoch=++generation.current, controller=new AbortController();let disposed=false,timer=0
    const current=()=>!disposed&&generation.current===epoch&&!controller.signal.aborted
    const clearImages=()=>{for(const url of [urls.current.shown,urls.current.pending])if(url)URL.revokeObjectURL(url);urls.current={shown:null,pending:null}}
    const binding=(snapshot:ProcessingSnapshot)=>{
      const selected=latestRun.current, frame=snapshot.frame
      if(snapshot.run_id!==selected.run_id||snapshot.session_id!==selected.session_id||(frame&&(frame.camera_id!==selected.camera_id||frame.session_id!==selected.session_id||(selected.source_epoch!==null&&frame.source_time.epoch!==selected.source_epoch))))throw new Error('Processing response does not match the selected run/camera/session/source.')
    }
    const decodeImage=(url:string,frame:NonNullable<ProcessingSnapshot['frame']>)=>new Promise<void>((resolve,reject)=>{
      const image=new Image();let finished=false
      const done=(error?:Error)=>{if(finished)return;finished=true;window.clearTimeout(timeout);controller.signal.removeEventListener('abort',abort);image.onload=null;image.onerror=null;if(error){image.src='';reject(error)}else resolve()}
      const abort=()=>done(new Error('Processing image cancelled.'))
      const timeout=window.setTimeout(()=>done(new Error('Processing image decode timed out.')),10000)
      image.onload=()=>done(image.naturalWidth===frame.image_width&&image.naturalHeight===frame.image_height?undefined:new Error('Decoded processing image dimensions do not match.'))
      image.onerror=()=>done(new Error('Accepted processing JPEG could not be decoded.'))
      if(controller.signal.aborted){abort();return}
      controller.signal.addEventListener('abort',abort,{once:true});image.src=url
    })
    clearImages();setView({snapshot:null,url:null,error:null})
    const poll=()=>{
      const previous=flight.current
      const task=(async()=>{
        if(previous)await previous.catch(()=>undefined)
        if(!current())return
        const wait=Math.max(0,1000-(performance.now()-lastRequest.current))
        if(wait>0){timer=window.setTimeout(poll,wait);return}
        lastRequest.current=performance.now()
        let again=activeStates.has(latestRun.current.state)
        try{
          const snapshot=await api.processingFrame(run.run_id,controller.signal)
          if(!current())return
          binding(snapshot)
          let url:string|null=null
          if(snapshot.frame){
            const bytes=Uint8Array.from(atob(snapshot.frame.image_jpeg_base64),(character)=>character.charCodeAt(0))
            url=URL.createObjectURL(new Blob([bytes.buffer],{type:'image/jpeg'}));urls.current.pending=url
            await decodeImage(url,snapshot.frame)
            if(!current())return
            binding(snapshot)
          }
          if(urls.current.shown)URL.revokeObjectURL(urls.current.shown)
          urls.current={shown:url,pending:null};setView({snapshot,url,error:null})
          again=activeStates.has(snapshot.state)&&activeStates.has(latestRun.current.state)
        }catch(error){
          if(!current())return
          clearImages();setView({snapshot:null,url:null,error:message(error)})
        }finally{if(current()&&again)timer=window.setTimeout(poll,1000)}
      })()
      flight.current=task
    }
    if(!paused)poll()
    return()=>{disposed=true;generation.current++;controller.abort();window.clearTimeout(timer);clearImages()}
  },[run.run_id,run.camera_id,run.session_id,run.state,run.drain_state,paused])
  const snapshot=!paused&&view.snapshot?.run_id===run.run_id&&view.snapshot.session_id===run.session_id?view.snapshot:null
  const frame=snapshot?.frame, lastAccepted=!activeStates.has(run.state)||(snapshot!==null&&!activeStates.has(snapshot.state))
  return <section aria-labelledby="recorded-processing-title" style={{marginTop:20}}>
    <h3 id="recorded-processing-title">Recorded CPU processing</h3>
    <p className="review-studio__subtle">TEST_ONLY recorded traffic clip and diagnostic geometry, not a live camera or field-accepted analysis. Start/Stop selected run controls processing; this observer only reads accepted results.</p>
    {paused?<p role="status">Processing observation paused during the current operation.</p>:view.error?<p role="alert" className="review-studio__feedback review-studio__feedback--error">Processing observation unavailable: {view.error} No previous image or zero counts are substituted.</p>:!snapshot?<p role="status">Waiting for a confirmed processing observation.</p>:<>
      <p>Accepted processing progress: processed {snapshot.accepted_status.processed_frames} · accepted {snapshot.accepted_status.accepted_frames} · rejected {snapshot.accepted_status.rejected_frames} · journal pending {snapshot.accepted_status.journal_pending??'unknown'}.</p>
      <p>Independently read durable totals: tracks {snapshot.durable.persisted_tracks} · passages {snapshot.durable.persisted_passages} · turning occurrences {snapshot.durable.persisted_turns} · last persisted frame {snapshot.durable.last_frame_id??'unknown'} · session {snapshot.durable.session_closed?'closed':'open'} · delivery {snapshot.drain_state}.</p>
      <p className="review-studio__subtle">Durable totals are not an atomic count cut for the displayed frame. Tracks, passages and turns are separate populations. Generic detector annotations are not automatic LV/MV/HV/MC assignments; review saved tracks below.</p>
      {frame&&view.url?<figure style={{margin:0}}><div className="review-studio__processing-stage"><img src={view.url} alt="Accepted annotated CPU frame from the selected recorded run" style={{display:'block',width:'100%',height:'100%',objectFit:'contain'}} onError={()=>{if(view.url&&urls.current.shown===view.url){URL.revokeObjectURL(view.url);urls.current.shown=null;setView({snapshot:null,url:null,error:'Displayed processing image failed.'})}}}/></div><figcaption style={word}>{lastAccepted?'Last accepted frame (processing terminal)':'Latest accepted analyzed frame (sampled at most once per second)'} · frame {frame.frame_id}<br/>Run {snapshot.run_id} · session {snapshot.session_id} · camera {frame.camera_id}<br/>Declared file-origin time {frame.timestamp} · native PTS {frame.source_time.pts} × {frame.source_time.time_base_num}/{frame.source_time.time_base_den} · epoch {frame.source_time.epoch}<br/>JPEG {frame.image_width}×{frame.image_height} · source {frame.source_frame_width}×{frame.source_frame_height} · SHA256 {frame.image_sha256}</figcaption></figure>:<p role="status">Accepted image unavailable: {snapshot.frame_unavailable_reason??'not_retained'}. No old-run image is substituted.</p>}
    </>}
  </section>
}

function EvidenceViewer({runId,target,compact=false,liveBinding=null}:{runId:string;target:EvidenceTarget|null;compact?:boolean;liveBinding?:ClosedLiveRunBinding|null}) {
  const evidence=target?.evidence??null
  const key=evidence&&target?`${runId}/${target.track_id}/${evidence.evidence_id}`:null
  const [image,setImage]=useState<{key:string;url:string|null;state:'loading'|'decoding'|'ready'|'failed';error:string|null}|null>(null)
  const [focus,setFocus]=useState(false)
  useEffect(()=>{
    if(!key||!evidence||!target)return
    let disposed=false,objectUrl:string|null=null
    const controller=new AbortController();setFocus(false);setImage({key,url:null,state:'loading',error:null})
    const load=()=>{
      if(evidence.version===2){if(!liveBinding||liveBinding.run_id!==runId)throw new Error('Closed live evidence has no matching selected source binding.');return liveApi.fetchEvidence(liveBinding,{...target,evidence},evidence,controller.signal)}
      return fetchReviewImage(evidence,target,runId,controller.signal)
    }
    void Promise.resolve().then(load).then((blob)=>{
      if(disposed)return
      objectUrl=URL.createObjectURL(blob);setImage({key,url:objectUrl,state:'decoding',error:null})
    }).catch((e)=>{if(!disposed&&!controller.signal.aborted)setImage({key,url:null,state:'failed',error:message(e)})})
    return()=>{disposed=true;controller.abort();if(objectUrl)URL.revokeObjectURL(objectUrl)}
  },[key,liveBinding?.run_manifest_sha256])
  if(!target)return <p className="review-studio__feedback" role="status">Review-image metadata is not loaded for this target. Reload the saved cohort; no previous target image is used.</p>
  if(!evidence||!key)return <p className="review-studio__feedback" role="status">Representative image unavailable: {target.evidence_unavailable_reason??'unknown'}. Missing or capped images do not imply an assignment; keep the target unresolved when evidence is unclear.</p>
  const current=image?.key===key?image:null,box=evidence.bbox_normalized
  const imageAspect=evidence.image_width/evidence.image_height,imageHeightLimit=compact?85:450
  return <figure style={{margin:0}} aria-label={compact?'Actual retained target evidence thumbnail':'Retained vehicle review evidence'} data-run-id={runId} data-track-id={target.track_id} data-evidence-id={evidence.evidence_id} data-image-state={current?.state??'loading'}>
    {(!current||current.state==='loading'||current.state==='decoding')&&<p role="status">Loading and verifying this target’s retained image…</p>}
    {current?.state==='failed'&&<p className="review-studio__feedback review-studio__feedback--error" role="alert">Image unavailable: {current.error}. No substitute or previous-target photo is shown.</p>}
    {current?.url&&current.state!=='failed'&&<div className="review-studio__frame-content" data-image-content="true" data-image-aspect={`${evidence.image_width}/${evidence.image_height}`} style={{position:'relative',width:`min(100%, ${imageHeightLimit*imageAspect}px)`,maxWidth:'100%',aspectRatio:`${evidence.image_width} / ${evidence.image_height}`,marginInline:'auto'}}>
      <img key={key} className="review-studio__frame-image" src={current.url} alt={`Actual worker frame ${evidence.frame_id}, selected source track ${evidence.source_track_id}`} style={{display:'block',width:'100%',height:'100%',maxHeight:'none',objectFit:'contain',visibility:current.state==='ready'?'visible':'hidden'}} onLoad={(event)=>{const valid=event.currentTarget.naturalWidth===evidence.image_width&&event.currentTarget.naturalHeight===evidence.image_height;setImage((old)=>old?.key===key?{...old,state:valid?'ready':'failed',error:valid?null:'Encoded dimensions do not match retained evidence.'}:old)}} onError={()=>setImage((old)=>old?.key===key?{...old,state:'failed',error:'The retained JPEG could not be decoded.'}:old)}/>
      {focus&&current.state==='ready'&&<div aria-hidden="true" style={{position:'absolute',pointerEvents:'none',border:'3px solid #ffcf40',boxShadow:'0 0 0 1px #152833',left:`${box[0]*100}%`,top:`${box[1]*100}%`,width:`${(box[2]-box[0])*100}%`,height:`${(box[3]-box[1])*100}%`}}/>}
    </div>}
    {!compact&&current?.state==='ready'&&<label style={{display:'inline-flex',alignItems:'center',gap:8,marginTop:8}}><input type="checkbox" checked={focus} onChange={(event)=>setFocus(event.target.checked)}/>Highlight selected target’s retained bounding box</label>}
    <figcaption style={{...word,fontSize:'.85rem',marginTop:4}}>{compact?`Frame ${evidence.frame_id}`:`Retained evidence · frame ${evidence.frame_id} · track #${evidence.source_track_id}`}</figcaption>
    {!compact&&<details><summary>Frame details</summary><p style={word}>{evidence.version===2?<>Server receive UTC: {evidence.frame_timestamp_utc}; browser media time {evidence.browser_media_time}s (diagnostic).<br/>Declared origin {evidence.capture_origin} · epoch {evidence.source_epoch} · geometry revision {evidence.geometry_revision}<br/>Geometry SHA256 {evidence.geometry_sha256}; not physical camera capture UTC or native PTS.</>:<>Declared file-origin UTC: {evidence.frame_timestamp_utc} ({evidence.origin_kind}); not authenticated camera capture time.<br/>PTS {evidence.source_time.pts} × {evidence.source_time.time_base_num}/{evidence.source_time.time_base_den} · epoch {evidence.source_time.epoch}</>}<br/>Source dimensions {evidence.source_frame_width}×{evidence.source_frame_height}; retained JPEG {evidence.image_width}×{evidence.image_height}. Raw detector annotations are not operator class confidence.<br/>Run {runId}<br/>Camera {evidence.camera_id}<br/>Session {evidence.session_id}<br/>Track {target.track_id}<br/>Evidence {evidence.evidence_id}<br/>JPEG SHA256 {evidence.image_sha256} · {evidence.image_bytes} bytes</p><p>Private retained evidence, not a continuous timeline or verified seek-to-target mapping. Availability does not prove human review or field accuracy; automated walkthrough entries remain automated.</p></details>}
  </figure>
}
function PreviewTable({table}:{table:TablePreview}){return <details><summary>{table.name} · {table.total_rows} retained rows · preview {table.rows.length}</summary><div style={wrap} role="region" aria-label={table.name} tabIndex={0}><table style={{borderCollapse:'collapse',width:'100%'}}><thead><tr>{table.columns.map((c)=><th key={c} scope="col" style={cell}>{c}</th>)}</tr></thead><tbody>{table.rows.map((row,i)=><tr key={i}>{row.map((v,j)=><td key={j} style={cell}>{v===null?'Unknown':String(v)}</td>)}</tr>)}</tbody></table>{table.rows.length===0&&<p>No rows returned; missing/unknown coverage is not inferred zero.</p>}</div></details>}
