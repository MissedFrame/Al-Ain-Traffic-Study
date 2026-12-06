import { useCallback, useEffect, useRef, useState } from 'react'
import { executionProviderLabel, getSystemStatus, sendCameraAction } from './api'
import type { CameraAction, CameraSnapshot, HealthStatus, SystemStatus } from './api'
import { AnalysisPanel } from './AnalysisPanel'
import { LiveCameraPlayer } from './LiveCameraPlayer'
import { RegistryPanel } from './RegistryPanel'
import { PassagePanel } from './PassagePanel'
import { TurningPanel } from './TurningPanel'
import { StudyPanel } from './StudyPanel'
import type { PlaybackState } from './LiveCameraPlayer'
import './App.css'

const pollIntervalMs = 2_000

const operationSections = [
  ['live', 'Live camera'],
  ['registry', 'Sites and cameras'],
  ['counts', 'Counts and movements'],
  ['reports', 'Capture reports'],
] as const

export type OperationsSection = typeof operationSections[number][0]
export type DashboardOperationsProps = {
  visible: boolean
  section: OperationsSection
  onSectionChange(section: OperationsSection): void
}

function formatTime(value: string | null | undefined) {
  if (!value) return 'Not reported'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : new Intl.DateTimeFormat(undefined, {
    year: 'numeric', month: 'short', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit',
  }).format(date)
}

function healthLabel(value: HealthStatus | undefined, unavailable: boolean) {
  if (unavailable) return 'Unavailable'
  return value?.status ?? 'Unknown'
}

export function DashboardOperations({ visible, section, onSectionChange }: DashboardOperationsProps) {
  const [system, setSystem] = useState<SystemStatus | null>(null)
  const [apiUnavailable, setApiUnavailable] = useState(false)
  const [apiError, setApiError] = useState<string | null>(null)
  const [polling, setPolling] = useState(true)
  const [action, setAction] = useState<CameraAction | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)
  const [playbackState, setPlaybackState] = useState<PlaybackState>('stopped')
  const [browserPlaybackFps, setBrowserPlaybackFps] = useState<number | null>(null)
  const [registryCanStart, setRegistryCanStart] = useState(false)
  const [passageConfigBusy, setPassageConfigBusy] = useState(false)
  const [turningConfigBusy, setTurningConfigBusy] = useState(false)
  const refreshRef = useRef<(() => Promise<void>) | null>(null)
  const statusGenerationRef = useRef(0)
  const statusControllerRef = useRef<AbortController | null>(null)

  useEffect(() => {
    let disposed = false
    let timer = 0
    let activeRequest: AbortController | null = null
    let finishActivePoll: (() => void) | null = null

    const poll = async () => {
      if (disposed || activeRequest) return
      setPolling(true)
      activeRequest = new AbortController()
      statusControllerRef.current = activeRequest
      const controller = activeRequest
      const requestGeneration = statusGenerationRef.current
      try {
        const result = await getSystemStatus(controller.signal)
        if (disposed || requestGeneration !== statusGenerationRef.current) return
        setSystem(result)
        setApiUnavailable(false)
        setApiError(null)
      } catch (error) {
        if (disposed || controller.signal.aborted || requestGeneration !== statusGenerationRef.current) return
        setApiUnavailable(true)
        setApiError(error instanceof Error ? error.message : 'Could not contact the local API.')
      } finally {
        if (activeRequest === controller) activeRequest = null
        if (statusControllerRef.current === controller) statusControllerRef.current = null
        finishActivePoll?.()
        finishActivePoll = null
        if (!disposed) {
          setPolling(false)
          timer = window.setTimeout(() => { void poll() }, pollIntervalMs)
        }
      }
    }

    refreshRef.current = async () => {
      if (disposed) return
      window.clearTimeout(timer)
      if (activeRequest) {
        const previousRequest = activeRequest
        const previousPollFinished = new Promise<void>((resolve) => { finishActivePoll = resolve })
        previousRequest.abort()
        await previousPollFinished
      }
      await poll()
    }
    void poll()

    return () => {
      disposed = true
      window.clearTimeout(timer)
      activeRequest?.abort()
      statusControllerRef.current = null
      finishActivePoll?.()
      refreshRef.current = null
    }
  }, [])

  const camera = system?.camera ?? null
  const analysis = system?.analysis ?? null
  const visitorActive = system?.remote_capture_active === true
  const sessionClose = analysis?.session_close ?? system?.persistence?.session_close
  const captureStartBlocked = analysis?.capture_start_blocked ?? system?.persistence?.capture_start_blocked
    ?? (sessionClose?.state === 'pending' || sessionClose?.state === 'error')
  const pipelineStopped = Boolean(
    !visitorActive && camera && analysis
    && camera.state === 'stopped' && !camera.desired_running
    && analysis.state === 'stopped' && !analysis.desired_running,
  )

  const runCameraAction = useCallback(async (requestedAction: CameraAction) => {
    if (visitorActive || action !== null || passageConfigBusy || turningConfigBusy || apiUnavailable
      || (requestedAction !== 'stop' && captureStartBlocked)
      || (requestedAction === 'start' && (!registryCanStart || !pipelineStopped))) return
    statusGenerationRef.current += 1
    statusControllerRef.current?.abort()
    setAction(requestedAction)
    setActionError(null)
    try {
      const camera: CameraSnapshot = await sendCameraAction(requestedAction)
      setSystem((current) => current ? { ...current, camera } : current)
    } catch (error) {
      setActionError(error instanceof Error ? error.message : `Could not ${requestedAction} the camera.`)
    } finally {
      setAction(null)
      void refreshRef.current?.()
    }
  }, [action, passageConfigBusy, turningConfigBusy, apiUnavailable, pipelineStopped, registryCanStart, captureStartBlocked, visitorActive])

  const canControl = system !== null && !apiUnavailable && action === null && !passageConfigBusy && !turningConfigBusy && !visitorActive
  const cameraDesired = camera?.desired_running === true
  const liveViewVisible = visible && section === 'live'
  const previewDesired = liveViewVisible && cameraDesired && action !== 'stop' && action !== 'restart'
  const cameraStarting = camera?.state === 'starting'
  const lastChecked = system?.checked_at ? formatTime(system.checked_at) : 'Never'
  const publisherStatus = camera
    ? `${camera.state}${camera.desired_running ? ' · requested on' : ' · requested off'}`
    : 'Unknown'
  const publisherDetail = camera
    ? [
        camera.last_frame_at ? `Last frame ${formatTime(camera.last_frame_at)}` : 'No publisher frames received',
        camera.width && camera.height ? `${camera.width}×${camera.height}` : null,
        camera.fps ? `${camera.fps} fps` : null,
        `recovery attempts ${camera.restart_count}`,
      ].filter(Boolean).join(' · ')
    : 'Waiting for camera status'
  const analysisStatus = analysis
    ? `${analysis.state}${analysis.desired_running ? ' · requested on' : ' · requested off'} · ${executionProviderLabel(analysis)}`
    : 'Unknown'
  const analysisDetail = analysis
    ? [
        analysis.pid !== null ? `PID ${analysis.pid}` : null,
        analysis.model || 'Model not reported',
        analysis.runtime_backend || 'runtime not reported',
        analysis.device === 'cuda:0' ? 'cuda:0' : analysis.device === 'cpu' ? 'CPU' : 'device unknown',
        `${analysis.frames_processed.toLocaleString()} frames`,
        analysis.inference_fps !== null ? `${analysis.inference_fps.toFixed(1)} fps` : null,
        analysis.frame_age_ms !== null ? `frame age ${analysis.frame_age_ms} ms` : null,
        analysis.fallback_reason ? `CPU fallback: ${analysis.fallback_reason}` : null,
      ].filter(Boolean).join(' · ')
    : 'Waiting for analysis status'

  const registry = <RegistryPanel
        surveyOnly
        apiAvailable={system !== null && !apiUnavailable}
        pipelineStopped={pipelineStopped}
        onStartEligibilityChange={setRegistryCanStart}
      />

  const health = <section className="panel system-panel" aria-labelledby="system-heading">
        <div className="panel-heading">
          <div>
            <h2 id="system-heading">System health</h2>
          </div>
          <p className="checked-at">Last checked <strong>{lastChecked}</strong></p>
        </div>

        {apiUnavailable && (
          <p className="notice notice--error" role="alert">
            API unavailable{apiError ? `: ${apiError}` : '.'} {system ? 'Showing the last received status.' : 'Waiting for the first successful status check.'}
          </p>
        )}

        <div className="health-grid">
          <HealthCard name="API" status={healthLabel(system?.api, apiUnavailable)} detail={apiUnavailable ? apiError ?? 'Could not contact the local API.' : system?.api.detail ?? 'No detail reported'} unavailable={apiUnavailable} />
          <HealthCard name="Database" status={healthLabel(system?.database, apiUnavailable)} detail={apiUnavailable ? 'Status may be stale' : system?.database.detail ?? 'No detail reported'} unavailable={apiUnavailable} />
          <HealthCard name="Media relay" status={healthLabel(system?.relay, apiUnavailable)} detail={apiUnavailable ? 'Status may be stale' : system?.relay.detail ?? 'No detail reported'} unavailable={apiUnavailable} />
          <HealthCard name="Camera publisher" status={apiUnavailable ? 'Unknown' : publisherStatus} detail={apiUnavailable ? 'API unavailable; publisher status is unknown' : publisherDetail} unavailable={apiUnavailable} />
          <HealthCard name="Detection / tracking" status={apiUnavailable ? 'Unknown' : analysisStatus} detail={apiUnavailable ? 'Status may be stale' : analysisDetail} unavailable={apiUnavailable} />
          <HealthCard
            name="Browser playback"
            status={playbackState}
            detail={playbackState === 'off'
              ? 'Raw preview is off; annotated analysis remains the primary view'
              : apiUnavailable
              ? 'API unavailable; stream readiness is unknown'
              : system?.stream.ready
              ? `HLS ready · displayed ${browserPlaybackFps === null ? '—' : `${browserPlaybackFps} fps`} (not camera FPS)`
              : 'Waiting for a ready HLS stream'}
            unavailable={apiUnavailable}
          />
        </div>

        {camera?.last_error && <p className="notice notice--error" role="alert">Last publisher message: {camera.last_error}</p>}
        {camera?.next_retry_at && camera.desired_running && (
          <p className="subtle-copy">Next automatic retry: {formatTime(camera.next_retry_at)}</p>
        )}
        {actionError && <p className="notice notice--error" role="alert">Camera control failed: {actionError}</p>}
        {sessionClose?.state === 'pending' && <p className="notice notice--warning" role="status">The prior session is closing. Capture may already be stopped; Start remains locked until the session close is confirmed in the local journal.</p>}
        {sessionClose?.state === 'error' && <p className="notice notice--error" role="alert">The prior session close could not be confirmed in the local journal. Start remains locked.{sessionClose.error ? ` ${sessionClose.error}` : ''}</p>}
        {sessionClose?.state === 'journaled' && <p className="subtle-copy" role="status">The prior session close is recorded in the local journal. Database delivery may still be pending.</p>}
        {captureStartBlocked && sessionClose?.state !== 'pending' && sessionClose?.state !== 'error' && <p className="notice notice--warning" role="status">Start is locked while the server finishes the prior session close.</p>}

        <div className="camera-controls" aria-label="Camera controls">
          <div>
            <h3>Capture and analysis lifecycle</h3>
            {visitorActive && <p className="subtle-copy" role="status">Host controls are locked while the visitor capture is active.</p>}
          </div>
          <div className="button-row">
            <button type="button" onClick={() => void runCameraAction('start')} disabled={!canControl || !registryCanStart || !pipelineStopped || captureStartBlocked || cameraDesired || cameraStarting}>
              {action === 'start' ? 'Starting…' : 'Start capture + analysis'}
            </button>
            <button className="button button--secondary" type="button" onClick={() => void runCameraAction('stop')} disabled={!canControl || !cameraDesired}>
              {action === 'stop' ? 'Stopping…' : 'Stop all'}
            </button>
            <button className="button button--secondary" type="button" onClick={() => void runCameraAction('restart')} disabled={!canControl || !cameraDesired || captureStartBlocked}>
              {action === 'restart' ? 'Restarting…' : 'Restart pipeline'}
            </button>
          </div>
        </div>
      </section>

  const liveAnalysis = <AnalysisPanel
        surveyOnly
        apiAvailable={system !== null && !apiUnavailable}
        cameraDesired={previewDesired}
        analysis={analysis}
      />

  const counts = <>
      <PassagePanel surveyOnly
        apiAvailable={system !== null && !apiUnavailable}
        pipelineStopped={pipelineStopped}
        controlPending={action !== null || turningConfigBusy}
        sessionId={analysis?.session_id ?? null}
        onConfigurationBusyChange={setPassageConfigBusy}
      />

      <TurningPanel surveyOnly
        apiAvailable={system !== null && !apiUnavailable}
        pipelineStopped={pipelineStopped}
        controlPending={action !== null || passageConfigBusy}
        sessionId={analysis?.session_id ?? null}
        onConfigurationBusyChange={setTurningConfigBusy}
      />
  </>

  const studies = <StudyPanel apiAvailable={system !== null && !apiUnavailable} surveyOnly />

  const playback = <LiveCameraPlayer
        camera={camera ? { ...camera, desired_running: previewDesired } : null}
        stream={system?.stream ?? null}
        apiAvailable={system !== null && !apiUnavailable}
        onPlaybackState={setPlaybackState}
        onPlaybackFpsChange={setBrowserPlaybackFps}
      />

  const connection = <div className={`connection-indicator ${apiUnavailable ? 'connection-indicator--error' : ''}`} role="status">
    <span className="status-dot" />
    {apiUnavailable ? 'API unavailable' : polling && !system ? 'Checking system…' : 'API connected'}
  </div>

  return <div className="dashboard-operations">
    <header className="review-studio__header">
      <div className="review-studio__title-group"><h1>Live operations</h1></div>
      {connection}
    </header>
    <nav className="dashboard-operations__navigation" aria-label="Live operations sections">
      {operationSections.map(([value, label]) => <button key={value} type="button"
        className="review-studio__secondary" aria-current={section === value ? 'page' : undefined}
        onClick={() => onSectionChange(value)}>{label}</button>)}
    </nav>
    <div className="dashboard-operations__content">
      <div hidden={section !== 'live'}>{health}{liveAnalysis}{playback}</div>
      <div hidden={section !== 'registry'}>{registry}</div>
      <div hidden={section !== 'counts'}>{counts}</div>
      <div hidden={section !== 'reports'}>{studies}</div>
    </div>
  </div>
}

type HealthCardProps = {
  name: string
  status: string
  detail: string
  unavailable?: boolean
}
function HealthCard({ name, status, detail, unavailable = false }: HealthCardProps) {
  const normalizedStatus = status.toLowerCase()
  const stateClass = normalizedStatus.includes('ok') || normalizedStatus === 'live' || normalizedStatus.includes('streaming') || normalizedStatus.includes('running')
    ? 'health-card--ok'
    : unavailable || normalizedStatus.includes('error') || normalizedStatus.includes('unavailable')
      ? 'health-card--error'
      : 'health-card--neutral'

  return (
    <article className={`health-card ${stateClass}`}>
      <div className="health-card__top">
        <h3>{name}</h3>
        <span className="health-value">{status}</span>
      </div>
      <p>{detail}</p>
    </article>
  )
}
