import { useEffect, useId, useMemo, useRef, useState } from 'react'
import type { CSSProperties, KeyboardEvent, ReactNode } from 'react'
import type { CohortItem, EntryOrigin, PrototypeClass, ReviewTarget } from './prototypeApi'
import { HealthChip } from './ui/HealthChip'
import { ShortHash } from './ui/CopyButton'
import { StatusChip } from './ui/StatusChip'
import { Icon, VehicleIcon } from './ui/icons'
import type { IconName } from './ui/icons'
import './ReviewStudio.css'

export type ReviewDraft = { study_class: PrototypeClass | null; decision_made: boolean; actor: string; entry_origin: EntryOrigin; reason: string }
export type StudioView = 'recordings' | 'review' | 'results' | 'reports'
/** Real values of the selected saved run, used only for the header meta line. */
export type RunMeta = { runId: string | null; durationSeconds: number | null; acceptedFrames: number | null }
type QueueTarget = ReviewTarget & { evidence?: object | null }
export type ReviewStudioProps = {
  recording: { title: string; sourceLabel: string; dateLabel: string; durationLabel: string; statusLabel: string; selection: ReactNode; kindLabel?: string }
  modeLabel?: string
  meta?: RunMeta
  metrics: { movementCoverage?: 'unconfigured'; tracks: number | null; crossings: number | null; turns: number | null; left: number | null; through: number | null; right: number | null; crossing_classes: Record<PrototypeClass | 'UNKNOWN', number> | null; provenance: string }
  media: ReactNode
  measurements?: ReactNode
  review: { target: ReviewTarget | null; reviewed: boolean; saved_class: PrototypeClass | null; head_revision: number; draft: ReviewDraft; locked: boolean; pending: boolean; message: string | null; evidenceRequired?: boolean; detectorSuggestsNonVehicle?:boolean; historyError?: string | null; historyLoading?: boolean; onDraftChange(patch: Partial<ReviewDraft>): void; onPrevious(): void; onNext(): void; onSkip?(): void; onSaveNext(): void; onReconcile(): void; onRetryHistory?(): void }
  queue: { items: (Omit<CohortItem,'target'> & { target: QueueTarget })[]; selected_track_id: string | null; loading: boolean; loaded?: boolean; next_cursor: string | null; complete: boolean; total_tracks: number | null; reviewed_count: number | null; error: string | null; onSelect(trackId: string): void; onLoadMore(): void; onRetry?(): void }
  reportAction: { label: string; disabled: boolean; onClick(): void }
  reviewDetails: ReactNode
  activeView: StudioView
  onNavigate(view: StudioView): void
  status: ReactNode
  views: { recordings: ReactNode; results: ReactNode; reports: ReactNode }
  visitorInvitations?: ReactNode
  operations?: { active: boolean; open(): void; content: ReactNode }
}

// Night Shift v2 shell + review surface. Parent owns targets, drafts, acknowledgements, media and navigation decisions;
// everything here is presentation of the props it receives.
function RecordingIcon() { return <Icon name="runs" size={20}/> }
const classes: {value:PrototypeClass;label:string;examples:string;key:string}[]=[
  {value:'LV',label:'Light vehicle',examples:'Passenger cars, sedans, SUVs and small pickups',key:'1'},
  {value:'MV',label:'Medium vehicle',examples:'Vans, minibuses and small delivery vehicles',key:'2'},
  {value:'HV',label:'Heavy vehicle',examples:'Trucks, trailers, tankers and large buses',key:'3'},
  {value:'MC',label:'Motorcycle',examples:'Motorbikes and scooters',key:'4'},
]
const numberLabel=(value:number|null)=>value===null?'Unknown':value.toLocaleString('en')
const studioViews:{view:StudioView;label:string;icon:IconName}[]=[{view:'recordings',label:'Recordings',icon:'runs'},{view:'review',label:'Review',icon:'review'},{view:'results',label:'Results',icon:'results'},{view:'reports',label:'Reports',icon:'reports'}]
function clock(seconds:number){const whole=Math.round(seconds),m=Math.floor(whole/60),s=whole%60;return `${m}:${String(s).padStart(2,'0')}`}
function typingTarget(target:EventTarget|null){
  return target instanceof HTMLElement&&(target.isContentEditable||Boolean(target.closest('input:not([type="radio"]):not([type="checkbox"]),select,textarea,video,audio,[contenteditable]:not([contenteditable="false"])')))
}

export function ReviewStudio(props:ReviewStudioProps) {
  const {recording,metrics,review,queue,meta}=props
  const surveyOnly = props.operations !== undefined
  const sectionTitle = studioViews.find(({view})=>view===props.activeView)?.label
  const id=useId(), details=useRef<HTMLDetailsElement>(null), actorInput=useRef<HTMLInputElement>(null), reasonInput=useRef<HTMLTextAreaElement>(null), targetHeading=useRef<HTMLHeadingElement>(null)
  const previousTarget=useRef(review.target?.track_id??null)
  const [showRequirements,setShowRequirements]=useState(false)
  const [labelFilter,setLabelFilter]=useState<string|null>(null)
  const previousNonOperator=surveyOnly&&review.draft.entry_origin!=='operator_entry'
  const missingActor=previousNonOperator||!review.draft.actor.trim(), missingReason=!review.draft.reason.trim()
  const blocked=review.locked||review.pending, noTarget=review.target===null
  const historyUnavailable=Boolean(review.historyError||review.historyLoading)
  const canEditReview=!blocked&&!noTarget&&!historyUnavailable
  const needsEvidence=review.evidenceRequired&&review.draft.decision_made&&review.draft.study_class!==null
  const canSave=canEditReview&&review.draft.decision_made&&!needsEvidence&&!queue.complete
  const queueLoaded=queue.loaded??(queue.items.length>0||(queue.complete&&!queue.error))
  const hasProgress=queue.total_tracks!==null&&queue.reviewed_count!==null
  const awaiting=hasProgress?Math.max(0,queue.total_tracks!-queue.reviewed_count!):null
  const reviewedShare=hasProgress?Math.min(1,(queue.reviewed_count??0)/Math.max(1,queue.total_tracks??1)):0
  useEffect(()=>{
    const next=review.target?.track_id??null
    if(previousTarget.current!==next){setShowRequirements(false);if(next)targetHeading.current?.focus({preventScroll:true});previousTarget.current=next}
  },[review.target?.track_id])
  const labelCounts=useMemo(()=>{
    const counts=new Map<string,number>()
    for(const item of queue.items){const label=item.target.observed_label??'Unlabeled';counts.set(label,(counts.get(label)??0)+1)}
    return [...counts.entries()].sort((a,b)=>b[1]-a[1])
  },[queue.items])
  // A filter only narrows the loaded rows. It clears when the label disappears (run change) and when
  // navigation (J/K, Previous/Next) moves the selection onto a row it would hide.
  const filterValid=labelFilter!==null&&labelCounts.length>1&&labelCounts.some(([label])=>label===labelFilter)
  const activeFilter=filterValid?labelFilter:null
  useEffect(()=>{if(labelFilter!==null&&!filterValid)setLabelFilter(null)},[labelFilter,filterValid])
  const previousSelection=useRef(queue.selected_track_id)
  useEffect(()=>{
    if(previousSelection.current===queue.selected_track_id)return
    previousSelection.current=queue.selected_track_id
    const selected=queue.items.find((item)=>item.target.track_id===queue.selected_track_id)
    if(labelFilter!==null&&selected&&(selected.target.observed_label??'Unlabeled')!==labelFilter)setLabelFilter(null)
  },[queue.selected_track_id,queue.items,labelFilter])
  const visibleItems=activeFilter===null?queue.items:queue.items.filter((item)=>(item.target.observed_label??'Unlabeled')===activeFilter)
  function openReviewDetails(){if(details.current)details.current.open=true;actorInput.current?.focus()}
  function saveNext(){
    if(!canSave)return
    if(missingActor||missingReason){setShowRequirements(true);if(details.current)details.current.open=true;(missingActor?actorInput.current:reasonInput.current)?.focus();return}
    review.onSaveNext()
  }
  // Review shortcuts: scoped to the review view (never window), ignored while typing or with modifiers.
  function onReviewKey(event:KeyboardEvent<HTMLDivElement>){
    if(event.defaultPrevented||event.repeat||event.ctrlKey||event.metaKey||event.altKey||event.shiftKey||typingTarget(event.target))return
    const index=classes.findIndex((c)=>c.key===event.key)
    if(index>=0||event.key==='0'){
      if(!canEditReview)return
      event.preventDefault()
      review.onDraftChange({study_class:index>=0?classes[index]!.value:null})
      return
    }
    const key=event.key.toLowerCase()
    if((key==='j'||key==='k')&&!blocked&&!noTarget){event.preventDefault();if(key==='j')review.onNext();else review.onPrevious()}
  }
  const saveHelp=historyUnavailable?'Load track history before saving.':
    noTarget?'Select a vehicle to review.':blocked?'Resolve the pending review before saving.':
    queue.complete?'End of queue. Choose a new decision to correct this track.':
    !review.draft.decision_made?'Choose LV, MV, HV, MC, or explicitly leave the track unresolved.':
    needsEvidence?'View the verified vehicle image or use Show track in recording before saving a class.':
    missingActor?'Enter a reviewer name and reason.':missingReason?'Enter a reason for this track.':null
  const metaParts=meta?[
    meta.durationSeconds!==null&&meta.durationSeconds>0?clock(meta.durationSeconds):null,
    meta.acceptedFrames!==null?`${meta.acceptedFrames.toLocaleString('en')} frames`:null,
  ].filter((part):part is string=>part!==null):[]
  const viewTitle = surveyOnly ? props.activeView==='review' ? 'Vehicle classification' : sectionTitle : recording.title
  const crumbSource = recording.sourceLabel
  return <div className={surveyOnly ? 'review-studio review-studio--survey' : 'review-studio'}>
    <a className="ns-skip" href={`#${id}-main`} onClick={(event)=>{event.preventDefault();document.getElementById(`${id}-main`)?.focus()}}>Skip to main content</a>
    <aside className="review-studio__rail" aria-label="Application navigation">
      <div className="review-studio__brand"><Icon name="brand" size={32}/><span>Al Ain Traffic</span></div>
      <nav className="review-studio__navigation" aria-label="Study sections">
        {studioViews.map(({view,label,icon})=><button type="button" key={view} aria-current={!props.operations?.active&&props.activeView===view?'page':undefined} onClick={()=>props.onNavigate(view)}><Icon name={icon} size={22}/><span>{label}</span></button>)}
        {props.operations&&<button type="button" aria-current={props.operations.active?'page':undefined} onClick={props.operations.open}><Icon name="live" size={22}/><span>Live operations</span></button>}
      </nav>
    </aside>
    <main className="review-studio__workspace" id={`${id}-main`} tabIndex={-1}>
      {props.operations&&<div hidden={!props.operations.active}>{props.operations.content}</div>}
      <div hidden={props.operations?.active}>
      <header className="review-studio__header">
        <div className="review-studio__title-group">
          <nav className="review-studio__breadcrumb" aria-label="Breadcrumb"><ol>
            <li>Recordings</li>
            {crumbSource&&<li>{crumbSource}</li>}
            <li aria-current="page">{sectionTitle}</li>
          </ol></nav>
          <div className="review-studio__title-row">
            <h1>{viewTitle}</h1>
            {!surveyOnly && <><span className="review-studio__source-badge">{recording.sourceLabel}</span><span className="review-studio__camera-state">{props.modeLabel??'Recorded-file review'}</span></>}
          </div>
          {meta?.runId&&<p className="review-studio__meta ns-mono"><span>Run</span> <ShortHash value={meta.runId} label="run ID"/>{metaParts.map((part)=><span key={part}> · {part}</span>)}</p>}
        </div>
        <div className="review-studio__header-actions">
          {!props.operations?.active&&<HealthChip/>}
          {!surveyOnly && <>{props.activeView==='review'&&<button type="button" className="review-studio__secondary" onClick={openReviewDetails}>Details</button>}<button type="button" className="review-studio__report" disabled={props.reportAction.disabled} onClick={props.reportAction.onClick}><Icon name="reports" size={20}/>{props.reportAction.label}</button></>}
        </div>
      </header>
      {!surveyOnly && <section className="review-studio__metrics" aria-label="Recording and population summary">
        <div className="review-studio__recording"><RecordingIcon/><strong>{recording.kindLabel??'Recording'}</strong><span>{recording.dateLabel}</span><span>{recording.durationLabel}</span><span>{recording.statusLabel}</span></div>
        <div className="review-studio__metric"><VehicleIcon kind="LV" size={28}/><div><strong>{numberLabel(metrics.tracks)}</strong><span>vehicle tracks</span></div></div>
        <div className="review-studio__metric"><Icon name="line" size={24}/><div><strong>{numberLabel(metrics.crossings)}</strong><span>line crossings</span></div></div>
        <div className="review-studio__metric"><Icon name="arrow-right" size={24}/><div><strong>{numberLabel(metrics.turns)}</strong><span>turning movements</span></div></div>
        <div className="review-studio__turn-summary"><span>Turning movements</span><div><span>Left <strong>{numberLabel(metrics.left)}</strong></span><span>Through <strong>{numberLabel(metrics.through)}</strong></span><span>Right <strong>{numberLabel(metrics.right)}</strong></span></div></div>
      </section>}
      <section className="review-studio__status" aria-label="Processing and recovery status">{props.status}</section>
      {props.visitorInvitations && <div className="review-studio__visitor-invitations" hidden={props.activeView!=='recordings'}>{props.visitorInvitations}</div>}
      {props.activeView==='review'?<div className="review-studio__view review-studio__view--review" data-studio-view="review" onKeyDown={onReviewKey}>
      <div className="review-studio__recording-selection">{recording.selection}</div>
      <div className="review-studio__primary-grid">
        <section className="review-studio__media" aria-label="Recording and selected review evidence">{props.media}</section>
        <section className="review-studio__review" aria-labelledby={id+'-review-title'}>
          <div className="review-studio__review-heading"><h2 id={id+'-review-title'}>Assign vehicle class</h2>{!surveyOnly&&<span className="review-studio__awaiting">{awaiting===null?'Progress unavailable':`${numberLabel(awaiting)} awaiting review`}</span>}</div>
          <div className="review-studio__track-heading">
            <button type="button" className="review-studio__icon-button" aria-label="Previous track" data-tip="Previous track · K" disabled={blocked||noTarget} onClick={review.onPrevious}><Icon name="chevron-left" size={20}/></button>
            <h3 ref={targetHeading} tabIndex={-1}>{review.target?<>Track <span className="ns-mono">{review.target.source_track_id??review.target.track_id.slice(0,8)}</span></>:'Select a track'}</h3>
            {!historyUnavailable&&!noTarget&&<span className="review-studio__review-status">{review.reviewed?<StatusChip state="ok" label={`Reviewed · revision ${review.head_revision}`}/>:<StatusChip state="off" label="Not reviewed"/>}</span>}
            <button type="button" className="review-studio__icon-button" aria-label="Next track" data-tip="Next track · J" disabled={blocked||noTarget} onClick={review.onNext}><Icon name="chevron-right" size={20}/></button>
          </div>
          {review.target&&!historyUnavailable&&<dl className="review-studio__track-labels">
            <div><dt>Detector label</dt><dd><VehicleIcon kind={review.target.observed_label} size={24}/><span className="ns-mono">{review.target.observed_label??'Unlabeled'}</span></dd></div>
            <div><dt>Saved study decision</dt><dd>{review.reviewed?review.saved_class??'Unresolved (UNKNOWN)':'No decision'}</dd></div>
          </dl>}
          {review.target&&!historyUnavailable&&<p className="review-studio__label-note">The detector label is shown separately and is never turned into a study class.</p>}
          {review.detectorSuggestsNonVehicle&&!historyUnavailable&&<p className="review-studio__save-help">Skip actual people and bicycles. If the detector mislabeled a vehicle, use the visible evidence to assign its study class.</p>}
          {review.historyError&&<>
            <p id={id+'-history-error'} className="review-studio__message" role="alert">{review.historyError}</p>
            {review.onRetryHistory&&<button type="button" className="review-studio__secondary" disabled={blocked||review.historyLoading} aria-describedby={id+'-history-error'} onClick={review.onRetryHistory}>Retry track history</button>}
          </>}
          {review.historyLoading&&<p role="status" className="review-studio__compact-status">Loading track history…</p>}
          <fieldset className="review-studio__class-fieldset" disabled={!canEditReview}>
            <legend>New study decision</legend>
            <p className="review-studio__guide-note"><span className="ns-chip">Draft guide</span><span>No size cutoffs exist. Match the examples.</span></p>
            <div className="review-studio__class-grid">{classes.map(({value,label,examples,key})=>{
              const checked=review.draft.decision_made&&review.draft.study_class===value
              return <label className={'review-studio__class-choice'+(checked?' review-studio__class-choice--selected':'')} key={value}>
                <input type="radio" name={id+'-study-class'} value={value} checked={checked} onChange={()=>review.onDraftChange({study_class:value})}/>
                <span className="review-studio__class-top"><VehicleIcon kind={value} size={32}/><kbd className="ns-kbd" aria-hidden="true">{key}</kbd></span>
                <strong>{value}</strong><span className="review-studio__class-name">{label}</span>
                <span className="review-studio__class-examples">{examples}</span>
              </label>
            })}</div>
            <label className={'review-studio__unknown'+(review.draft.decision_made&&review.draft.study_class===null?' review-studio__unknown--selected':'')}>
              <input type="radio" name={id+'-study-class'} value="UNKNOWN" checked={review.draft.decision_made&&review.draft.study_class===null} onChange={()=>review.onDraftChange({study_class:null})}/><strong>Leave unresolved (UNKNOWN)</strong><kbd className="ns-kbd" aria-hidden="true">0</kbd>
            </label>
            <p className="review-studio__shortcuts" id={id+'-shortcuts'}><Icon name="keyboard" size={16}/><span>Keys: <kbd className="ns-kbd">1</kbd>–<kbd className="ns-kbd">4</kbd> class · <kbd className="ns-kbd">0</kbd> unresolved · <kbd className="ns-kbd">J</kbd> next · <kbd className="ns-kbd">K</kbd> previous</span></p>
          </fieldset>
          <button type="button" className="review-studio__save ns-btn--primary" disabled={!canSave} aria-describedby={id+'-save-help'} onClick={saveNext}>{review.pending?'Review request pending':'Save & next'}<Icon name="arrow-right" size={20}/></button>
          {review.onSkip&&review.target&&<button type="button" className="review-studio__secondary review-studio__skip" disabled={!canEditReview||queue.loading} onClick={review.onSkip}>Skip to next unreviewed vehicle</button>}
          <p className="review-studio__save-help" id={id+'-save-help'}>{saveHelp}</p>
          {review.message&&<p className="review-studio__message" role="status">{review.message}</p>}
          {review.pending&&<button type="button" className="review-studio__secondary review-studio__reconcile" onClick={review.onReconcile}>Reconcile saved review</button>}
          {(!surveyOnly||hasProgress)&&<div className="review-studio__progress"><div><strong>Review progress</strong><span className="ns-mono">{hasProgress?`${numberLabel(queue.reviewed_count)} of ${numberLabel(queue.total_tracks)} reviewed`:'Review progress unavailable'}</span></div>
            {hasProgress&&<><progress value={queue.reviewed_count??0} max={Math.max(1,queue.total_tracks??1)} aria-label="Reviewed vehicle tracks"/>
              <div className="ns-seg review-studio__seg" aria-hidden="true"><span className="review-studio__seg-done" style={{'--ns-fill':reviewedShare} as CSSProperties}/></div>
              <p className="review-studio__seg-legend"><span><i className="review-studio__swatch review-studio__swatch--done"/>Reviewed {numberLabel(queue.reviewed_count)}</span><span><i className="review-studio__swatch"/>Left {numberLabel(awaiting)}</span></p></>}
          </div>}
          <details className="review-studio__details" ref={details}>
            <summary>{surveyOnly?'Review record':'Review details'}</summary>
            <div className="review-studio__details-content">
              {!surveyOnly&&<p>Saved UNKNOWN counts as reviewed; a track with no saved review remains unreviewed. Attribution is declared provenance, not authenticated human validation.</p>}
              <fieldset disabled={!canEditReview}>
                {!surveyOnly&&<label>Entry origin<select value={review.draft.entry_origin} onChange={(event)=>review.onDraftChange({entry_origin:event.target.value as EntryOrigin})} required><option value="operator_entry">Operator entry</option><option value="automated_walkthrough">Automated walkthrough</option><option value="synthetic_fixture">Synthetic fixture</option></select></label>}
                <label>{surveyOnly?'Reviewer name':'Declared actor'}<input ref={actorInput} value={previousNonOperator?'':review.draft.actor} onChange={(event)=>review.onDraftChange(surveyOnly?{actor:event.target.value,entry_origin:'operator_entry'}:{actor:event.target.value})} readOnly={!surveyOnly&&review.draft.entry_origin==='automated_walkthrough'} required maxLength={120} aria-invalid={showRequirements&&missingActor||undefined} aria-describedby={showRequirements&&missingActor?id+'-actor-error':undefined}/></label>
                {showRequirements&&missingActor&&<p className="review-studio__field-error" id={id+'-actor-error'} role="alert">{surveyOnly?'Enter the reviewer’s name.':'Enter the declared actor before saving.'}</p>}
                <label>{surveyOnly?'Reason for classification':'Assignment or correction reason'}<textarea ref={reasonInput} value={review.draft.reason} onChange={(event)=>review.onDraftChange({reason:event.target.value})} required rows={3} maxLength={1024} aria-invalid={showRequirements&&missingReason||undefined} aria-describedby={showRequirements&&missingReason?id+'-reason-error':undefined}/></label>
                {showRequirements&&missingReason&&<p className="review-studio__field-error" id={id+'-reason-error'} role="alert">{surveyOnly?'Enter a reason.':'Enter a reason before saving.'}</p>}
              </fieldset>
              {props.reviewDetails}
            </div>
          </details>
          <details className="review-studio__details review-studio__class-guide">
            <summary>Slide 7 class examples</summary>
            <dl>{classes.map(({value,examples})=><div key={value}><dt>{value}</dt><dd>{examples}</dd></div>)}</dl>
            <p>Leave the class unresolved if the video does not clearly distinguish between classes.</p>
          </details>
        </section>
      </div>
      {props.measurements}
      <section className="review-studio__queue-panel" aria-label={surveyOnly?'Vehicle queue':'Vehicle queue and crossing-class summary'}>
        <div className="review-studio__queue">
          <h2>Vehicle queue <span>({numberLabel(queue.total_tracks)} tracks)</span></h2>
          {queue.error&&<>
            <p id={id+'-queue-error'} className="review-studio__message" role="alert">{queueLoaded?'Track list incomplete. ':'Vehicle queue unavailable. '}{queue.error}</p>
            {queue.onRetry&&<button type="button" className="review-studio__secondary" disabled={queue.loading||blocked} aria-describedby={id+'-queue-error'} onClick={queue.onRetry}>Retry loading tracks</button>}
          </>}
          {queue.loading&&<p role="status" className="review-studio__compact-status">Loading actual queue tracks…</p>}
          {queueLoaded&&<>
            {labelCounts.length>1&&<div className="review-studio__filters" role="group" aria-label="Filter loaded tracks by detector label">
              <button type="button" className="ns-chip" aria-pressed={activeFilter===null} onClick={()=>setLabelFilter(null)}>All loaded <span className="ns-chip__count">{numberLabel(queue.items.length)}</span></button>
              {labelCounts.map(([label,count])=><button type="button" key={label} className="ns-chip" aria-pressed={activeFilter===label} onClick={()=>setLabelFilter(label)}><VehicleIcon kind={label} size={20}/>{label} <span className="ns-chip__count">{numberLabel(count)}</span></button>)}
            </div>}
            <div className="review-studio__table-scroll" role="region" aria-label="Vehicle queue rows" tabIndex={0}><table><thead><tr><th scope="col">Track</th><th scope="col">Detector label</th><th scope="col">Snapshot</th><th scope="col">Saved study decision</th>{!surveyOnly&&<><th scope="col" className="review-studio__num">Line crossings</th><th scope="col" className="review-studio__num">Turns</th></>}</tr></thead><tbody>{visibleItems.map((item)=>{const selected=item.target.track_id===queue.selected_track_id;const hasSnapshot=Boolean(item.target.evidence);return <tr key={item.target.track_id} className={selected?'review-studio__queue-row--selected':undefined}><td><button type="button" aria-label={`Select track ${item.target.source_track_id??item.target.track_id}`} aria-current={selected?'true':undefined} disabled={blocked} onClick={()=>queue.onSelect(item.target.track_id)}>{item.target.source_track_id??item.target.track_id.slice(0,8)}</button></td><td><span className="review-studio__label-cell"><VehicleIcon kind={item.target.observed_label} size={24}/><span className="ns-mono">{item.target.observed_label??'Unlabeled'}</span></span></td><td>{hasSnapshot?<span className="review-studio__snapshot"><Icon name="camera" size={18}/><span className="ns-sr">Snapshot stored</span></span>:<span className="review-studio__snapshot review-studio__snapshot--none"><span aria-hidden="true">—</span><span className="ns-sr">No snapshot stored</span></span>}</td><td><span className="review-studio__class-badge">{item.current_review?item.current_review.study_class??'Unresolved (UNKNOWN)':'No decision'}</span><span className="review-studio__row-status">{item.current_review?'Reviewed':'Unreviewed'}</span></td>{!surveyOnly&&<><td className="review-studio__num">{numberLabel(item.persisted_passages)}</td><td className="review-studio__num">{numberLabel(item.persisted_turns)}</td></>}</tr>})}</tbody></table>
              {!queue.loading&&!queue.error&&!queue.items.length&&<div className="review-studio__empty"><strong>No queue tracks loaded</strong><span>Tracks from the selected saved run appear here once the queue loads.</span></div>}
              {queue.items.length>0&&visibleItems.length===0&&<div className="review-studio__empty"><strong>No loaded tracks match this label</strong><span>The filter only covers tracks loaded so far.</span><button type="button" className="review-studio__secondary" onClick={()=>setLabelFilter(null)}>Clear filter</button></div>}
            </div>
            <div className="review-studio__queue-footer"><span>Showing {numberLabel(visibleItems.length)} of {numberLabel(queue.total_tracks)}{activeFilter!==null?` · filtered to ${activeFilter}`:''}</span>{!queue.error&&(queue.next_cursor!==null?<button type="button" className="review-studio__secondary" disabled={queue.loading||blocked} onClick={queue.onLoadMore}>Load more tracks</button>:queue.complete?<span>End of queue</span>:null)}</div>
          </>}
        </div>
        {!surveyOnly && <div className="review-studio__class-summary"><h2>Study class summary <span>({numberLabel(metrics.crossings)} crossings)</span></h2><table><tbody>{(['UNKNOWN','LV','MV','HV','MC'] as const).map((kind)=><tr key={kind}><th scope="row">{kind==='UNKNOWN'?'UNKNOWN (unclassified)':kind}</th><td>{metrics.crossing_classes===null?'Unknown':numberLabel(metrics.crossing_classes[kind])}</td></tr>)}</tbody></table></div>}
      </section>
      </div>:<section className="review-studio__view" data-studio-view={props.activeView} aria-label={sectionTitle}>{props.views[props.activeView]}</section>}
      {!surveyOnly && <p className="review-studio__provenance">{metrics.provenance}</p>}
      </div>
    </main>
  </div>
}
