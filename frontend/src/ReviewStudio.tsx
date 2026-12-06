import { useEffect, useId, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import type { CohortItem, EntryOrigin, PrototypeClass, ReviewTarget } from './prototypeApi'
import './ReviewStudio.css'

export type ReviewDraft = { study_class: PrototypeClass | null; decision_made: boolean; actor: string; entry_origin: EntryOrigin; reason: string }
export type StudioView = 'recordings' | 'review' | 'results' | 'reports'
export type ReviewStudioProps = {
  recording: { title: string; sourceLabel: string; dateLabel: string; durationLabel: string; statusLabel: string; selection: ReactNode; kindLabel?: string }
  modeLabel?: string
  metrics: { movementCoverage?: 'unconfigured'; tracks: number | null; crossings: number | null; turns: number | null; left: number | null; through: number | null; right: number | null; crossing_classes: Record<PrototypeClass | 'UNKNOWN', number> | null; provenance: string }
  media: ReactNode
  measurements?: ReactNode
  review: { target: ReviewTarget | null; reviewed: boolean; saved_class: PrototypeClass | null; head_revision: number; draft: ReviewDraft; locked: boolean; pending: boolean; message: string | null; evidenceRequired?: boolean; detectorSuggestsNonVehicle?:boolean; historyError?: string | null; historyLoading?: boolean; onDraftChange(patch: Partial<ReviewDraft>): void; onPrevious(): void; onNext(): void; onSkip?(): void; onSaveNext(): void; onReconcile(): void; onRetryHistory?(): void }
  queue: { items: (Omit<CohortItem,'target'> & { target: ReviewTarget })[]; selected_track_id: string | null; loading: boolean; loaded?: boolean; next_cursor: string | null; complete: boolean; total_tracks: number | null; reviewed_count: number | null; error: string | null; onSelect(trackId: string): void; onLoadMore(): void; onRetry?(): void }
  reportAction: { label: string; disabled: boolean; onClick(): void }
  reviewDetails: ReactNode
  activeView: StudioView
  onNavigate(view: StudioView): void
  status: ReactNode
  views: { recordings: ReactNode; results: ReactNode; reports: ReactNode }
  visitorInvitations?: ReactNode
  operations?: { active: boolean; open(): void; content: ReactNode }
}

// Approved761B / palette-v2 / A11E: an Operate surface, not illustrative data.
// Parent owns targets, drafts, acknowledgements, media and navigation decisions.
function VehicleIcon({kind}:{kind:PrototypeClass}) {
  return <svg viewBox="0 0 40 28" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false">
    {kind==='LV'?<><path d="m7 15 4-8h16l5 8M5 15h30v8H5zM13 7l-2 8m14-8 4 8M5 18h4m22 0h4"/><circle cx="11" cy="23" r="2.5"/><circle cx="29" cy="23" r="2.5"/></>:kind==='MC'?<><circle cx="10" cy="21" r="6"/><circle cx="31" cy="21" r="6"/><path d="m10 21 8-12 6 12H10m14 0 4-14h-6m6 0 3 14M14 9h7m-2-4 3 2"/></>:<><path d={kind==='HV'?'M3 5h22v17H3zM25 12h8l5 6v4H25M28 13v6h9':'M4 6h20v16H4zM24 12h8l5 6v4H24M27 13v6h9'}/><circle cx="10" cy="23" r="2.5"/><circle cx="31" cy="23" r="2.5"/>{kind==='HV'&&<circle cx="18" cy="23" r="2.5"/>}</>}
  </svg>
}
function Arrow({direction}:{direction:'left'|'right'}) { return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false"><path d={direction==='left'?'m14 5-7 7 7 7':'m10 5 7 7-7 7'}/></svg> }
function RecordingIcon() { return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false"><rect x="3" y="3" width="18" height="18" rx="1"/><path d="M7 3v18M17 3v18M3 8h4m-4 8h4m10-8h4m-4 8h4m-11-6 5 3-5 3z"/></svg> }
const classes: {value:PrototypeClass;label:string;examples:string}[]=[
  {value:'LV',label:'Light vehicle',examples:'Passenger cars, sedans, SUVs and small pickups'},
  {value:'MV',label:'Medium vehicle',examples:'Vans, minibuses and small delivery vehicles'},
  {value:'HV',label:'Heavy vehicle',examples:'Trucks, trailers, tankers and large buses'},
  {value:'MC',label:'Motorcycle',examples:'Motorbikes and scooters'},
]
const numberLabel=(value:number|null)=>value===null?'Unknown':value.toLocaleString('en')
const studioViews:{view:StudioView;label:string}[]=[{view:'recordings',label:'Recordings'},{view:'review',label:'Review'},{view:'results',label:'Results'},{view:'reports',label:'Reports'}]

export function ReviewStudio(props:ReviewStudioProps) {
  const {recording,metrics,review,queue}=props
  const surveyOnly = props.operations !== undefined
  const sectionTitle = studioViews.find(({view})=>view===props.activeView)?.label
  const id=useId(), details=useRef<HTMLDetailsElement>(null), actorInput=useRef<HTMLInputElement>(null), reasonInput=useRef<HTMLTextAreaElement>(null), targetHeading=useRef<HTMLHeadingElement>(null)
  const previousTarget=useRef(review.target?.track_id??null)
  const [showRequirements,setShowRequirements]=useState(false)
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
  useEffect(()=>{
    const next=review.target?.track_id??null
    if(previousTarget.current!==next){setShowRequirements(false);if(next)targetHeading.current?.focus({preventScroll:true});previousTarget.current=next}
  },[review.target?.track_id])
  function openReviewDetails(){if(details.current)details.current.open=true;actorInput.current?.focus()}
  function saveNext(){
    if(!canSave)return
    if(missingActor||missingReason){setShowRequirements(true);if(details.current)details.current.open=true;(missingActor?actorInput.current:reasonInput.current)?.focus();return}
    review.onSaveNext()
  }
  const saveHelp=historyUnavailable?'Load track history before saving.':
    noTarget?'Select a vehicle to review.':blocked?'Resolve the pending review before saving.':
    queue.complete?'End of queue. Choose a new decision to correct this track.':
    !review.draft.decision_made?'Choose LV, MV, HV, MC, or explicitly leave the track unresolved.':
    needsEvidence?'View the verified vehicle image or use Show track in recording before saving a class.':
    missingActor||missingReason?'A fresh reviewer name and reason are required.':null
  return <div className={surveyOnly ? 'review-studio review-studio--survey' : 'review-studio'}>
    <aside className="review-studio__rail" aria-label="Application navigation">
      <div className="review-studio__brand"><svg viewBox="0 0 44 36" fill="none" stroke="currentColor" strokeWidth="3" aria-hidden="true" focusable="false"><path d="M6 32 17 4m21 28L27 4M22 30v-8m0-6V8"/></svg><span>Al Ain Traffic</span></div>
      <nav className="review-studio__navigation" aria-label="Study sections">
        {studioViews.map(({view,label})=><button type="button" key={view} aria-current={!props.operations?.active&&props.activeView===view?'page':undefined} onClick={()=>props.onNavigate(view)}>{label}</button>)}
        {props.operations&&<button type="button" aria-current={props.operations.active?'page':undefined} onClick={props.operations.open}>Live operations</button>}
      </nav>
    </aside>
    <main className="review-studio__workspace">
      {props.operations&&<div hidden={!props.operations.active}>{props.operations.content}</div>}
      <div hidden={props.operations?.active}>
      <header className="review-studio__header">
        <div className="review-studio__title-group">
          <h1>{surveyOnly ? props.activeView==='review' ? 'Vehicle classification' : sectionTitle : recording.title}</h1>
          {!surveyOnly && <><span className="review-studio__source-badge">{recording.sourceLabel}</span><span className="review-studio__camera-state">{props.modeLabel??'Recorded-file review'}</span></>}
        </div>
        {!surveyOnly && <div className="review-studio__header-actions">{props.activeView==='review'&&<button type="button" className="review-studio__secondary" onClick={openReviewDetails}>Details</button>}<button type="button" className="review-studio__report" disabled={props.reportAction.disabled} onClick={props.reportAction.onClick}><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" aria-hidden="true" focusable="false"><path d="M5 3h10l4 4v14H5zM14 3v5h5M8 12h8m-8 4h8"/></svg>{props.reportAction.label}</button></div>}
      </header>
      {!surveyOnly && <section className="review-studio__metrics" aria-label="Recording and population summary">
        <div className="review-studio__recording"><RecordingIcon/><strong>{recording.kindLabel??'Recording'}</strong><span>{recording.dateLabel}</span><span>{recording.durationLabel}</span><span>{recording.statusLabel}</span></div>
        <div className="review-studio__metric"><VehicleIcon kind="LV"/><div><strong>{numberLabel(metrics.tracks)}</strong><span>vehicle tracks</span></div></div>
        <div className="review-studio__metric"><svg viewBox="0 0 28 24" fill="none" stroke="currentColor" strokeWidth="1.7" aria-hidden="true" focusable="false"><path d="M3 18h22M6 14l3-9m2 9 2-9m3 9 1-9m4 9-1-9M4 21h20"/></svg><div><strong>{numberLabel(metrics.crossings)}</strong><span>line crossings</span></div></div>
        <div className="review-studio__metric"><svg viewBox="0 0 28 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false"><path d="M14 22V3m-4 4 4-4 4 4M11 20v-8c0-4-6-4-8-4m3-3L3 8l3 3m11 9v-8c0-4 6-4 8-4m-3-3 3 3-3 3"/></svg><div><strong>{numberLabel(metrics.turns)}</strong><span>turning movements</span></div></div>
        <div className="review-studio__turn-summary"><span>Turning movements</span><div><span>Left <strong>{numberLabel(metrics.left)}</strong></span><span>Through <strong>{numberLabel(metrics.through)}</strong></span><span>Right <strong>{numberLabel(metrics.right)}</strong></span></div></div>
      </section>}
      <section className="review-studio__status" aria-label="Processing and recovery status">{props.status}</section>
      {props.visitorInvitations && <div className="review-studio__visitor-invitations" hidden={props.activeView!=='recordings'}>{props.visitorInvitations}</div>}
      {props.activeView==='review'?<div className="review-studio__view review-studio__view--review" data-studio-view="review">
      <div className="review-studio__recording-selection">{recording.selection}</div>
      <div className="review-studio__primary-grid">
        <section className="review-studio__media" aria-label="Recording and selected review evidence">{props.media}</section>
        <section className="review-studio__review" aria-labelledby={id+'-review-title'}>
          <div className="review-studio__review-heading"><h2 id={id+'-review-title'}>Assign vehicle class</h2>{!surveyOnly&&<span className="review-studio__awaiting">{awaiting===null?'Progress unavailable':`${numberLabel(awaiting)} awaiting review`}</span>}</div>
          <div className="review-studio__track-heading"><button type="button" className="review-studio__icon-button" aria-label="Previous track" disabled={blocked||noTarget} onClick={review.onPrevious}><Arrow direction="left"/></button><h3 ref={targetHeading} tabIndex={-1}>{review.target?`Track ${review.target.source_track_id??review.target.track_id.slice(0,8)}`:'Select a track'}</h3>{!historyUnavailable&&!noTarget&&<span className="review-studio__review-status">{review.reviewed?`Reviewed · revision ${review.head_revision}`:'Not reviewed'}</span>}<button type="button" className="review-studio__icon-button" aria-label="Next track" disabled={blocked||noTarget} onClick={review.onNext}><Arrow direction="right"/></button></div>
          {review.target&&!historyUnavailable&&<dl className="review-studio__track-labels">
            <div><dt>Detector label</dt><dd>{review.target.observed_label??'Unlabeled'}</dd></div>
            <div><dt>Saved study decision</dt><dd>{review.reviewed?review.saved_class??'Unresolved (UNKNOWN)':'No decision'}</dd></div>
          </dl>}
          {review.detectorSuggestsNonVehicle&&!historyUnavailable&&<p className="review-studio__save-help">Skip actual people and bicycles. If the detector mislabeled a vehicle, use the visible evidence to assign its study class.</p>}
          {review.historyError&&<>
            <p id={id+'-history-error'} className="review-studio__message" role="alert">{review.historyError}</p>
            {review.onRetryHistory&&<button type="button" className="review-studio__secondary" disabled={blocked||review.historyLoading} aria-describedby={id+'-history-error'} onClick={review.onRetryHistory}>Retry track history</button>}
          </>}
          {review.historyLoading&&<p role="status" className="review-studio__compact-status">Loading track history…</p>}
          <fieldset className="review-studio__class-fieldset" disabled={!canEditReview}>
            <legend>New study decision</legend>
            <div className="review-studio__class-grid">{classes.map(({value,label})=>{
              const checked=review.draft.decision_made&&review.draft.study_class===value
              return <label className={'review-studio__class-choice'+(checked?' review-studio__class-choice--selected':'')} key={value}>
                <input type="radio" name={id+'-study-class'} value={value} checked={checked} onChange={()=>review.onDraftChange({study_class:value})}/><VehicleIcon kind={value}/><strong>{value}</strong><span>{label}</span>
              </label>
            })}</div>
            <label className={'review-studio__unknown'+(review.draft.decision_made&&review.draft.study_class===null?' review-studio__unknown--selected':'')}>
              <input type="radio" name={id+'-study-class'} value="UNKNOWN" checked={review.draft.decision_made&&review.draft.study_class===null} onChange={()=>review.onDraftChange({study_class:null})}/><strong>Leave unresolved (UNKNOWN)</strong>
            </label>
          </fieldset>
          <button type="button" className="review-studio__save" disabled={!canSave} aria-describedby={id+'-save-help'} onClick={saveNext}>{review.pending?'Review request pending':'Save & next'}<Arrow direction="right"/></button>
          {review.onSkip&&review.target&&<button type="button" className="review-studio__secondary review-studio__skip" disabled={!canEditReview||queue.loading} onClick={review.onSkip}>Skip to next unreviewed vehicle</button>}
          <p className="review-studio__save-help" id={id+'-save-help'}>{saveHelp}</p>
          {review.message&&<p className="review-studio__message" role="status">{review.message}</p>}
          {review.pending&&<button type="button" className="review-studio__secondary review-studio__reconcile" onClick={review.onReconcile}>Reconcile saved review</button>}
          {(!surveyOnly||hasProgress)&&<div className="review-studio__progress"><div><strong>Review progress</strong><span>{hasProgress?`${numberLabel(queue.reviewed_count)} of ${numberLabel(queue.total_tracks)} reviewed`:'Review progress unavailable'}</span></div>{hasProgress&&<progress value={queue.reviewed_count??0} max={Math.max(1,queue.total_tracks??1)} aria-label="Reviewed vehicle tracks"/>}</div>}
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
            <div className="review-studio__table-scroll" role="region" aria-label="Vehicle queue rows" tabIndex={0}><table><thead><tr><th scope="col">Track</th><th scope="col">Detector label</th><th scope="col">Saved study decision</th>{!surveyOnly&&<><th scope="col">Line crossings</th><th scope="col">Turns</th></>}</tr></thead><tbody>{queue.items.map((item)=>{const selected=item.target.track_id===queue.selected_track_id;return <tr key={item.target.track_id} className={selected?'review-studio__queue-row--selected':undefined}><td><button type="button" aria-label={`Select track ${item.target.source_track_id??item.target.track_id}`} aria-current={selected?'true':undefined} disabled={blocked} onClick={()=>queue.onSelect(item.target.track_id)}>{item.target.source_track_id??item.target.track_id.slice(0,8)}</button></td><td>{item.target.observed_label??'Unlabeled'}</td><td><span className="review-studio__class-badge">{item.current_review?item.current_review.study_class??'Unresolved (UNKNOWN)':'No decision'}</span><span className="review-studio__row-status">{item.current_review?'Reviewed':'Unreviewed'}</span></td>{!surveyOnly&&<><td>{numberLabel(item.persisted_passages)}</td><td>{numberLabel(item.persisted_turns)}</td></>}</tr>})}</tbody></table>
              {!queue.loading&&!queue.error&&!queue.items.length&&<p className="review-studio__empty">No queue tracks loaded.</p>}
            </div>
            <div className="review-studio__queue-footer"><span>Showing {numberLabel(queue.items.length)} of {numberLabel(queue.total_tracks)}</span>{!queue.error&&(queue.next_cursor!==null?<button type="button" className="review-studio__secondary" disabled={queue.loading||blocked} onClick={queue.onLoadMore}>Load more tracks</button>:queue.complete?<span>End of queue</span>:null)}</div>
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
