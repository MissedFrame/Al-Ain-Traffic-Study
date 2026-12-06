import { useEffect, useRef, useState } from 'react'
import { createRemoteCapture, idleRemoteCapture } from './remoteCapture'
import type { RemoteCaptureSnapshot } from './remoteCapture'
import { redeemRemoteInvite } from './remoteCaptureApi'
import type { GuestAccess, RemoteRun } from './remoteCaptureApi'
import './RemoteCapture.css'

export function isGuestCapturePath() {
  return location.pathname === '/guest' || location.pathname === '/guest/'
}

let invitation: string | null = null
if (isGuestCapturePath() && location.hash) {
  const tokens = new URLSearchParams(location.hash.slice(1)).getAll('invite')
  const token = tokens[0]
  if (tokens.length === 1 && token && /^[A-Za-z0-9_-]{10,512}$/.test(token)) invitation = token
  history.replaceState(history.state, '', location.pathname + location.search)
}
const hadInvitation = invitation !== null
let redemption: Promise<GuestAccess> | null = null

function guestAccess() {
  if (invitation) {
    redemption = redeemRemoteInvite(invitation)
    invitation = null
  }
  return redemption
}

export function recordingLabel(run: RemoteRun): string {
  switch (run.recording_status) {
    case 'pending': return 'Preparing'
    case 'recording': return 'Saving video'
    case 'complete': return 'Complete'
    case 'partial': return 'Partial'
    case 'unavailable': return 'No video saved'
  }
}

export function studyOutcome(run: RemoteRun): string | null {
  switch (run.study_status) {
    case 'closing': return 'Study session close pending.'
    case 'journaled': return 'Study session close saved to the local SQLite journal.'
    case 'failed': return 'Study data is incomplete or could not be confirmed.'
    default: return null
  }
}

function captureStatus({ phase, run, previewReady }: RemoteCaptureSnapshot): string {
  switch (phase) {
    case 'permission': return 'Allow camera access in your browser to continue.'
    case 'previewing': return 'Opening the selected camera…'
    case 'starting': return 'Preparing the recording and server analysis…'
    case 'recording': return 'Recording video.'
    case 'stopping': return 'Saving recording. Keep this tab open until the host confirms the save.'
    case 'ready':
      if (previewReady) return 'Preview ready. Start recording when your camera is in position.'
      if (!run) return 'Camera is off.'
      if (run.recording_status !== 'pending' && run.recording_status !== 'recording') {
        return 'Camera is off. Recording: ' + recordingLabel(run) + '.'
      }
      return 'Camera is off. Server finalization is unconfirmed.'
  }
}

export function RemoteCapturePanel() {
  const [access, setAccess] = useState<GuestAccess | null>(null)
  const [inviteError, setInviteError] = useState<string | null>(null)
  const [snapshot, setSnapshot] = useState(idleRemoteCapture)
  const video = useRef<HTMLVideoElement>(null)
  const capture = useRef<ReturnType<typeof createRemoteCapture> | null>(null)

  useEffect(() => {
    let current = true
    void guestAccess()?.then((value) => {
      if (current) setAccess(value)
    }).catch((error: unknown) => {
      if (current) setInviteError(error instanceof Error ? error.message : 'The invitation could not be opened.')
    })
    return () => { current = false }
  }, [])

  useEffect(() => {
    if (!access || !video.current) return
    const owner = createRemoteCapture({ video: video.current, token: access.access_token, onChange: setSnapshot })
    capture.current = owner
    const pageHide = () => { owner.dispose(); capture.current = null; setSnapshot(idleRemoteCapture) }
    const pageShow = (event: PageTransitionEvent) => {
      if (event.persisted) setInviteError('This page was restored after leaving. Ask the operator for a fresh invitation.')
    }
    window.addEventListener('pagehide', pageHide)
    window.addEventListener('pageshow', pageShow)
    return () => {
      window.removeEventListener('pagehide', pageHide)
      window.removeEventListener('pageshow', pageShow)
      owner.dispose()
      capture.current = null
    }
  }, [access])

  const { phase, run, frame, error, devices, selectedDeviceId, previewReady } = snapshot
  const capturing = phase === 'recording'
  const analysisEnded = run?.analysis_status === 'failed'
  const study = run ? studyOutcome(run) : null
  const canSelect = phase === 'ready' || phase === 'previewing'
  const canStop = previewReady || (phase !== 'ready' && phase !== 'stopping')
  const stopLabel = phase === 'ready' ? 'Close preview'
    : phase === 'permission' || phase === 'previewing' || phase === 'starting' ? 'Cancel' : 'Stop recording'
  return (
    <main className="shell">
      <header className="page-header">
        <div>
          <p className="eyebrow">Al Ain · Traffic study</p>
          <h1>Traffic data collection</h1>
          <p className="lead">Browser camera contribution</p>
        </div>
      </header>
      <section className="panel" aria-labelledby="guest-capture-heading">
        <div className="panel-heading">
          <div>
            <h2 id="guest-capture-heading">Record and analyse your camera</h2>
            {access?.camera_name && !inviteError && <p className="subtle-copy">Viewpoint: <strong>{access.camera_name}</strong></p>}
          </div>
        </div>
        {!hadInvitation && <p className="notice">Open the invitation link provided by the operator.</p>}
        {hadInvitation && !access && !inviteError && <p role="status">Opening invitation…</p>}
        {inviteError && <p className="notice notice--error" role="alert">{inviteError} Ask the operator for a fresh invitation.</p>}
        {access && !inviteError && <>
          <p className="subtle-copy">Enable your camera and check the preview. Use the camera list to switch devices. The host starts saving and analysing video when you select Start recording.</p>
          <div className="remote-camera-picker">
            <button type="button" className="button button--secondary" onClick={() => capture.current?.enable()} disabled={phase !== 'ready' || previewReady}>Enable camera</button>
            <label>Camera
              <select value={selectedDeviceId} disabled={!devices.length || !canSelect} onChange={(event) => capture.current?.selectDevice(event.target.value)}>
                <option value="">Choose a camera</option>
                {devices.map((device) => <option key={device.id} value={device.id}>{device.label}</option>)}
              </select>
            </label>
          </div>
          <div className="remote-capture-actions">
            <div className="button-row">
              <button type="button" onClick={() => capture.current?.start()} disabled={phase !== 'ready' || !previewReady}>Start recording</button>
              <button type="button" className="button button--secondary" onClick={() => capture.current?.stop()} disabled={!canStop}>{stopLabel}</button>
            </div>
            <p className="subtle-copy" role="status">{captureStatus(snapshot)}</p>
          </div>
          {error && <p className="notice notice--error" role="alert">{error}</p>}
          <div role="status" aria-live="polite">
            {analysisEnded
              ? <p className="notice notice--warning">Live analysis ended early. {run.frames_analysed.toLocaleString()} frames analysed.</p>
              : snapshot.analysisNotice && <p className="notice notice--warning">{snapshot.analysisNotice}</p>}
            {study && <p className="subtle-copy">{study}</p>}
          </div>
          {run?.reason && !error && <p className="notice notice--warning">Server outcome: {run.reason.replaceAll('_', ' ')}.</p>}
          <div className="remote-media-grid">
            <section className="remote-media" aria-labelledby="guest-preview-heading">
              <h3 id="guest-preview-heading">Local camera preview</h3>
              <div className="video-frame">
                <video ref={video} aria-label="Your camera preview" muted playsInline autoPlay />
                {!previewReady && <div className="video-overlay">Camera preview is off.</div>}
              </div>
            </section>
            <section className="remote-media" aria-labelledby="guest-analysis-heading">
              <h3 id="guest-analysis-heading">{capturing && !analysisEnded && !snapshot.analysisNotice ? 'Latest analysed frame' : 'Last analysed frame'}</h3>
              <div className="analysis-image-wrap">
                {frame
                  ? <img className="analysis-image" src={'data:image/jpeg;base64,' + frame.image_jpeg_base64} alt="Camera frame with vehicle detections from the server" />
                  : <p className="analysis-placeholder">No analysed frame yet.</p>}
              </div>
              {frame && <p className="frame-meta">Sample {frame.sequence.toLocaleString()} · {frame.objects.length.toLocaleString()} detections</p>}
            </section>
          </div>
          {run && <div className="analysis-metrics remote-metrics" aria-label="Capture totals">
            <div className="analysis-metric"><span>Frames analysed</span><strong>{run.frames_analysed.toLocaleString()}</strong></div>
            <div className="analysis-metric"><span>Video chunks saved</span><strong>{run.chunks_saved.toLocaleString()}</strong></div>
            <div className="analysis-metric"><span>Bytes saved</span><strong>{run.bytes_saved.toLocaleString()}</strong></div>
            <div className="analysis-metric"><span>Recording</span><strong>{recordingLabel(run)}</strong></div>
          </div>}
        </>}
      </section>
    </main>
  )
}
