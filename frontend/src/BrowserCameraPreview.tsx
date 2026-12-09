import type { ReactNode } from 'react'
import type { CaptureSnapshot } from './liveCaptureOwner'

export type BrowserCameraPreviewProps = {
  surveyOnly?: boolean
  snapshot: CaptureSnapshot
  onStart: () => void
  onStop: () => void
  rawPreview: ReactNode
  processedFrame: ReactNode
  geometry: ReactNode
}

/** View/intents only. The persistent parent owner manages consent, capture and cleanup. */
export function BrowserCameraPreview({snapshot,onStart,onStop,rawPreview,processedFrame,geometry,surveyOnly=false}:BrowserCameraPreviewProps) {
  const {phase,run,pending,error}=snapshot
  const segment=run?.segment, configured=segment?.counts_state==='configured'
  const canStart=(phase==='stopped'||phase==='failed')&&pending===null
  const canStop=phase!=='stopped'&&phase!=='stopping'
  const count=(value:number|null|undefined)=>configured?(value==null?'Unavailable':value.toLocaleString('en')):'Setup required'
  return <section className="review-studio__preview" aria-labelledby="browser-camera-title">
    <div className="review-studio__preview-heading"><h2 id="browser-camera-title">Live camera tracking</h2>{!surveyOnly&&<p className="review-studio__preview-note">Start requests normal video-only camera permission and starts detection. Counts and turns require saved line and gate configuration.</p>}</div>
    <div className="review-studio__preview-actions"><button type="button" className="ns-btn--primary" disabled={!canStart} onClick={onStart}>Start live tracking</button><button type="button" className="review-studio__preview-stop" disabled={!canStop} onClick={onStop}>Stop live tracking</button></div>
    <p role="status" className="review-studio__subtle">{phase==='stopped'?'Stopped. No automatic camera start.':phase==='requesting'?'Requesting normal browser camera permission.':phase==='connecting'?'Connecting the live detection session.':phase==='applying_geometry'?'Applying geometry. New frame admission is paused until confirmation.':phase==='stopping'?'Stopping capture; server drain is reported separately.':phase==='failed'?'Live tracking unavailable. Resolve the error and explicitly start again.':'Tracking is running and stays active across views until Stop.'}</p>
    {pending&&(pending!=='frame'||Boolean(error)||phase==='failed')&&<p className="review-studio__feedback" role="status">Pending {pending} request. The owner retains its exact identity for reconciliation.</p>}
    {error&&<p className="review-studio__feedback review-studio__feedback--error" role="alert">{error}</p>}
    <div className="review-studio__live-media" data-live-media="true">
      <div><h3>{surveyOnly?'Camera preview':'Raw camera preview'}</h3>{!surveyOnly&&<p className="review-studio__subtle">Advancing source video; no delayed detection boxes are drawn over it.</p>}{rawPreview}</div>
      <div><h3>{surveyOnly?'Processed frame':'Actual processed frame'}</h3>{processedFrame??<div className="review-studio__processing-stage"><p role="status" className="ns-muted" style={{padding:16}}>{surveyOnly?'Waiting for a processed frame.':'No current accepted processed frame.'}</p></div>}{!surveyOnly&&<p className="review-studio__subtle">This image belongs to its acknowledged input frame, not the simultaneously advancing preview. Detector labels are not automatic LV/MV/HV/MC assignments.</p>}</div>
    </div>
    {run&&!surveyOnly&&<div className="review-studio__live-status"><p>Owner {run.run_id} · source epoch {run.source_epoch} · server state {run.state} · drain {run.drain_state}.</p><p>{configured?'Geometry configured':'Geometry setup required'} · accepted frames {segment?.accepted_frames??'Unavailable'} · skipped source samples {snapshot.skippedSamples}.</p><p>Separately read durable totals: tracks {segment?.persisted_tracks??'Unavailable'} · passages {count(segment?.passages)} · turns {count(segment?.turns)} · left {count(segment?.left)} · through {count(segment?.through)} · right {count(segment?.right)}.</p><p>Geometry revision {segment?.geometry_revision??'Unavailable'} · persisted watermark {segment?.durable_last_frame_id??'Unavailable'} · journal pending {segment?.journal_pending??'Unavailable'}. Frame acceptance is not a durability claim.</p></div>}
    {geometry}
    {!surveyOnly&&<p className="review-studio__preview-note">Declared browser source and server-receive time are not authenticated hardware or physical capture UTC. Closing the page or losing the camera ends ownership through cleanup and the server lease. Navigating between views does not stop capture.</p>}
  </section>
}
