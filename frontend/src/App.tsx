import { useCallback, useEffect, useRef, useState } from 'react'
import type { CSSProperties } from 'react'
import { executionProviderLabel, getSystemStatus, sendCameraAction } from './api'
import type { AnalysisSnapshot, CameraAction, CameraSnapshot, HealthStatus, RegistryPersistenceStatus, SystemStatus } from './api'
import { AnalysisPanel } from './AnalysisPanel'
import { LiveClassControl, LiveClassEvents, LivePictureQuality, LiveTrackingControl, useLiveClasses } from './LiveClasses'
import { LiveCameraPlayer } from './LiveCameraPlayer'
import { FieldCameras } from './FieldCameras'
import { RegistryPanel } from './RegistryPanel'
import type { RegistrySummary } from './RegistryPanel'
import { PassagePanel } from './PassagePanel'
import { TurningPanel } from './TurningPanel'
import { StudyPanel } from './StudyPanel'
import type { PlaybackState } from './LiveCameraPlayer'
import { HealthChip } from './ui/HealthChip'
import { StatusChip, statusFromText } from './ui/StatusChip'
import { CopyButton } from './ui/CopyButton'
import { Icon, StatusIcon } from './ui/icons'
import type { IconName, StatusState } from './ui/icons'
import './App.css'

const pollIntervalMs = 2_000

const operationSections = [
  ['live', 'Live camera'],
  ['field', 'Field cameras'],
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

const sentence = (value: string) => value.charAt(0).toUpperCase() + value.slice(1)

function cameraState(camera: CameraSnapshot | null, unavailable: boolean): [StatusState, string] {
  if (unavailable || !camera) return ['off', 'Unknown']
  switch (camera.state) {
    case 'streaming': return ['ok', 'Streaming']
    case 'starting': return ['warning', 'Starting']
    case 'recovering': return ['warning', 'Recovering']
    case 'error': return ['critical', 'Error']
    default: return ['off', 'Stopped']
  }
}

function analysisState(analysis: AnalysisSnapshot | null, unavailable: boolean): [StatusState, string] {
  if (unavailable || !analysis) return ['off', 'Unknown']
  switch (analysis.state) {
    case 'running': return ['ok', 'Running']
    case 'starting': return ['warning', 'Starting']
    case 'waiting': return ['warning', 'Waiting']
    case 'recovering': return ['warning', 'Recovering']
    case 'error': return ['critical', 'Error']
    default: return ['off', 'Stopped']
  }
}

function persistenceState(persistence: RegistryPersistenceStatus | null | undefined, unavailable: boolean): [StatusState, string] {
  if (unavailable || !persistence) return ['off', 'Unknown']
  if (persistence.status === 'error') return ['critical', 'Error']
  if ((persistence.dropped_count ?? 0) > 0) return ['warning', 'Records dropped']
  if (persistence.status === 'pending') return ['warning', 'Writes pending']
  if (persistence.status === 'ok') return ['ok', 'Healthy']
  return ['off', sentence(persistence.status)]
}

function formatKilobytes(value: number | undefined) {
  if (value === undefined || !Number.isFinite(value)) return null
  return value < 1024 ? `${value} B` : `${Math.round(value / 1024).toLocaleString()} KB`
}

export function DashboardOperations({ visible, section, onSectionChange }: DashboardOperationsProps) {
  const [pageVisible, setPageVisible] = useState(() => !document.hidden)
  const active = visible && pageVisible
  useEffect(() => {
    const update = () => setPageVisible(!document.hidden)
    document.addEventListener('visibilitychange', update)
    return () => document.removeEventListener('visibilitychange', update)
  }, [])
  const [system, setSystem] = useState<SystemStatus | null>(null)
  const [apiUnavailable, setApiUnavailable] = useState(false)
  const [apiError, setApiError] = useState<string | null>(null)
  const [polling, setPolling] = useState(true)
  const [action, setAction] = useState<CameraAction | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)
  const [playbackState, setPlaybackState] = useState<PlaybackState>('stopped')
  const [browserPlaybackFps, setBrowserPlaybackFps] = useState<number | null>(null)
  const [registryCanStart, setRegistryCanStart] = useState(false)
  const [registrySummary, setRegistrySummary] = useState<RegistrySummary | null>(null)
  const [passageConfigBusy, setPassageConfigBusy] = useState(false)
  const [turningConfigBusy, setTurningConfigBusy] = useState(false)
  const refreshRef = useRef<(() => Promise<void>) | null>(null)
  const statusGenerationRef = useRef(0)
  const statusControllerRef = useRef<AbortController | null>(null)

  useEffect(() => {
    if (!active) return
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
  }, [active])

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
  const liveClasses = useLiveClasses(
    active && (section === 'live' || section === 'counts') && !!system && !apiUnavailable && !visitorActive,
    analysis?.session_id ?? null,
    section === 'counts',
  )
  const snapshot = liveClasses.view?.snapshot
  const classRun = pipelineStopped ? snapshot?.last_run
    : snapshot?.session_id && camera?.desired_running && analysis?.desired_running && !action ? snapshot : null
  const classEvents = classRun && (pipelineStopped || snapshot?.enabled
    ? <LiveClassEvents run={classRun} closed={pipelineStopped}/>
    : <LivePictureQuality run={classRun} closed={false} standalone/>)

  const runCameraAction = useCallback(async (requestedAction: CameraAction) => {
    if (visitorActive || action !== null || passageConfigBusy || turningConfigBusy || apiUnavailable
      || (requestedAction !== 'stop' && captureStartBlocked)
      || (requestedAction === 'start' && (!registryCanStart || !pipelineStopped || liveClasses.saving))) return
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
  }, [action, passageConfigBusy, turningConfigBusy, apiUnavailable, pipelineStopped, registryCanStart, captureStartBlocked, visitorActive, liveClasses.saving])

  const canControl = system !== null && !apiUnavailable && action === null && !passageConfigBusy && !turningConfigBusy && !visitorActive
  const cameraDesired = camera?.desired_running === true
  const liveViewVisible = active && section === 'live'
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
        apiAvailable={active && system !== null && !apiUnavailable}
        pipelineStopped={pipelineStopped}
        onStartEligibilityChange={setRegistryCanStart}
        onSummaryChange={setRegistrySummary}
      />

  // Setup checklist and pipeline: every value below is read from the polled system and registry status.
  const statusUnknown = system === null || apiUnavailable
  const siteCount = registrySummary?.sitesLoaded ? registrySummary.siteCount : null
  const activeRegistryCamera = registrySummary?.status?.active_camera ?? null
  const cameraReady = registrySummary?.activeUsable === true
  const pipelineRunning = camera?.state === 'streaming' && analysis?.state === 'running'
  const deviceDetail = camera ? [camera.name, camera.width && camera.height ? `${camera.width}×${camera.height}` : null, camera.fps ? `${camera.fps} fps` : null].filter(Boolean).join(' · ') : null
  const [cameraNodeState, cameraNodeLabel] = cameraState(camera, apiUnavailable)
  const [analysisNodeState, analysisNodeLabel] = analysisState(analysis, apiUnavailable)
  const persistence = registrySummary?.status?.persistence ?? system?.persistence ?? null
  const [saveNodeState, saveNodeLabel] = persistenceState(persistence, apiUnavailable)
  const openRegistry = () => onSectionChange('registry')
  const steps: { key: string; title: string; done: boolean | null; detail: string }[] = [
    {
      key: 'site', title: 'Add a site',
      done: siteCount === null ? null : siteCount > 0,
      detail: siteCount === null ? 'Checking registered sites…' : siteCount === 0 ? 'No sites registered yet.' : `${siteCount.toLocaleString()} ${siteCount === 1 ? 'site' : 'sites'} registered.`,
    },
    {
      key: 'camera', title: 'Register and activate the camera',
      done: registrySummary === null ? null : cameraReady,
      detail: activeRegistryCamera
        ? `${activeRegistryCamera.name} · ${activeRegistryCamera.site_name}${cameraReady ? ' · active' : ' · not eligible yet'}`
        : `${deviceDetail ? `Configured device: ${deviceDetail}. ` : ''}${registrySummary && registrySummary.cameras.length > 0 ? `${registrySummary.cameras.length} registered, none active.` : 'No camera registered yet.'}`,
    },
    {
      key: 'start', title: 'Start capture and analysis',
      done: statusUnknown ? null : pipelineRunning,
      detail: statusUnknown ? 'Status unknown until the API responds.' : `Camera ${cameraNodeLabel.toLowerCase()} · analysis ${analysisNodeLabel.toLowerCase()}${camera?.last_frame_at ? ` · last frame ${formatTime(camera.last_frame_at)}` : ' · no frames yet'}.`,
    },
  ]
  const doneCount = steps.filter((step) => step.done === true).length
  const currentStep = steps.find((step) => step.done !== true)?.key ?? null
  const pipelineNodes: { name: string; icon: IconName; state: StatusState; label: string; detail: (string | null)[] }[] = [
    { name: 'Camera', icon: 'camera', state: cameraNodeState, label: cameraNodeLabel, detail: [
      deviceDetail ?? 'Not reported',
      camera ? `restarts ${camera.restart_count}` : null,
      camera ? (camera.last_frame_at ? `last frame ${formatTime(camera.last_frame_at)}` : 'last frame: never') : null,
    ] },
    { name: 'Detect', icon: 'review', state: analysisNodeState, label: analysisNodeLabel, detail: [
      analysis?.model || 'Model not reported',
      analysis ? (analysis.device === 'cuda:0' ? 'GPU cuda:0' : analysis.device === 'cpu' ? 'CPU' : analysis.requested_device === 'cuda' ? 'CUDA requested' : analysis.requested_device === 'cpu' ? 'CPU requested' : 'device unknown') : null,
      analysis?.input_size ? `${analysis.input_size} px input` : null,
      analysis?.runtime_properties ? `${analysis.runtime_properties.requested_threads} threads requested` : null,
      analysis ? `inference ${analysis.inference_ms === null ? '—' : `${analysis.inference_ms.toFixed(1)} ms`}` : null,
    ] },
    { name: 'Track', icon: 'line', state: analysisNodeState, label: analysisNodeLabel, detail: [
      analysis?.tracker || 'Tracker not reported',
      analysis ? `${analysis.frames_processed.toLocaleString()} frames processed` : null,
    ] },
    { name: 'Save', icon: 'reports', state: saveNodeState, label: saveNodeLabel, detail: [
      persistence ? `${persistence.pending.toLocaleString()} pending` : null,
      persistence ? `${(persistence.dropped_count ?? 0).toLocaleString()} dropped` : null,
      persistence ? (formatKilobytes(persistence.outbox_disk_bytes) ? `outbox ${formatKilobytes(persistence.outbox_disk_bytes)} on disk` : null) : 'Waiting for registry status',
    ] },
  ]

  const health = <section className="panel system-panel ns-live" aria-labelledby="system-heading">
        <div className="panel-heading">
          <div>
            <h2 id="system-heading">{pipelineRunning ? 'Capture and analysis running' : 'Start live counting'}</h2>
            <p className="subtle-copy">{statusUnknown && !apiUnavailable ? 'Checking setup…' : `${doneCount} of ${steps.length} steps done`}</p>
          </div>
          <p className="checked-at">Last checked <strong className="ns-mono">{lastChecked}</strong></p>
        </div>

        {apiUnavailable && (
          <div className="ns-live__alert">
            <p className="notice notice--error" role="alert">
              API unavailable{apiError ? `: ${apiError}` : '.'} {system ? 'Showing the last received status.' : 'Waiting for the first successful status check.'}
            </p>
            <div className="ns-live__alert-actions">
              <button type="button" onClick={() => void refreshRef.current?.()}><Icon name="refresh" size={16}/>Check again</button>
              {apiError && <CopyButton value={`Live operations · /api/system/status · ${new Date().toISOString()} · ${apiError}`} label="Copy API error details"/>}
            </div>
          </div>
        )}

        {system === null && !apiUnavailable ? <div className="ns-live__skeleton" aria-busy="true" aria-label="Loading live status">
          <span className="ns-skeleton"/><span className="ns-skeleton"/><span className="ns-skeleton"/>
        </div> : <>
          <div className="ns-bar ns-live__progress" aria-hidden="true"><span style={{ '--ns-fill': doneCount / steps.length } as CSSProperties}/></div>
          <ol className="ns-live__steps" aria-label="Setup steps">
            {steps.map((step, index) => <li key={step.key} className="ns-live__step" data-current={currentStep === step.key || undefined}>
              <span className="ns-live__step-number ns-mono" aria-hidden="true">{index + 1}</span>
              <div className="ns-live__step-body">
                <h3>{step.title}</h3>
                <p>{step.detail}</p>
              </div>
              {step.done === null ? <StatusChip state="off" label="Checking"/> : step.done ? <StatusChip state="ok" label="Done"/> : <StatusChip state="off" label="To do"/>}
              {currentStep === step.key && step.key !== 'start' && <button type="button" className="ns-btn--primary" onClick={openRegistry}>Open Sites and cameras<Icon name="arrow-right" size={16}/></button>}
            </li>)}
          </ol>

          <ol className="ns-live__pipeline" aria-label="Live pipeline">
            {pipelineNodes.map((node, index) => <li key={node.name} className={`ns-live__node ns-live__node--${node.state}`}>
              {index > 0 && <Icon name="chevron-right" size={16} className="ns-live__arrow"/>}
              <div className="ns-live__node-card">
                <div className="ns-live__node-top"><Icon name={node.icon} size={20}/><h3>{node.name}</h3></div>
                <StatusChip state={node.state} label={node.label}/>
                <p className="ns-mono">{node.detail.filter(Boolean).join(' · ')}</p>
              </div>
            </li>)}
          </ol>
          <p className="subtle-copy">Set counting lines and turning gates in <button type="button" className="ns-live__link" onClick={() => onSectionChange('counts')}>Counts and movements</button>. UVH-26 estimates vehicle classes separately from detector labels.</p>
        </>}

        <details className="ns-live__services" open>
          <summary>Service details<span className="ns-muted"> · last checked {lastChecked}</span></summary>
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
        </details>

        {camera?.last_error && <p className="notice notice--error" role="alert">Last publisher message: {camera.last_error}</p>}
        {camera?.next_retry_at && camera.desired_running && (
          <p className="subtle-copy">Next automatic retry: {formatTime(camera.next_retry_at)}</p>
        )}
        {actionError && <div className="ns-live__alert">
          <p className="notice notice--error" role="alert">Camera control failed: {actionError}</p>
          <div className="ns-live__alert-actions"><CopyButton value={`Camera control · ${new Date().toISOString()} · ${actionError}`} label="Copy camera error details"/></div>
        </div>}
        {sessionClose?.state === 'pending' && <p className="notice notice--warning" role="status">The prior session is closing. Capture may already be stopped; Start remains locked until the session close is confirmed in the local journal.</p>}
        {sessionClose?.state === 'error' && <p className="notice notice--error" role="alert">The prior session close could not be confirmed in the local journal. Start remains locked.{sessionClose.error ? ` ${sessionClose.error}` : ''}</p>}
        {sessionClose?.state === 'journaled' && <p className="subtle-copy" role="status">The prior session close is recorded in the local journal. Database delivery may still be pending.</p>}
        {captureStartBlocked && sessionClose?.state !== 'pending' && sessionClose?.state !== 'error' && <p className="notice notice--warning" role="status">Start is locked while the server finishes the prior session close.</p>}

        <div className="camera-controls" aria-label="Camera controls">
          <div>
            <h3>Capture and analysis lifecycle</h3>
            {!visitorActive && !statusUnknown && <LiveClassControl control={liveClasses} allowed={canControl && pipelineStopped && !captureStartBlocked}/>}
            {visitorActive && <p className="subtle-copy" role="status">Host controls are locked while the visitor capture is active.</p>}
          </div>
          <div className="button-row ns-actions ns-actions--end">
            <button type="button" className="ns-btn--primary" aria-busy={action === 'start' || undefined} onClick={() => void runCameraAction('start')} disabled={!canControl || liveClasses.saving || !registryCanStart || !pipelineStopped || captureStartBlocked || cameraDesired || cameraStarting}>
              <Icon name="play" size={16}/>{action === 'start' ? 'Starting…' : 'Start capture + analysis'}
            </button>
            <button className="button button--secondary" type="button" onClick={() => void runCameraAction('restart')} disabled={!canControl || !cameraDesired || captureStartBlocked}>
              <Icon name="refresh" size={16}/>{action === 'restart' ? 'Restarting…' : 'Restart pipeline'}
            </button>
            <button className="ns-btn--danger-quiet ns-actions__danger" type="button" onClick={() => void runCameraAction('stop')} disabled={!canControl || !cameraDesired}>
              <Icon name="stop" size={16}/>{action === 'stop' ? 'Stopping…' : 'Stop all'}
            </button>
          </div>
        </div>
        {!visitorActive && !statusUnknown && <LiveTrackingControl control={liveClasses}
          cameraId={registrySummary?.status?.active_camera_id ?? null}
          allowed={canControl && pipelineStopped && !captureStartBlocked}/>}
      </section>

  const liveAnalysis = <AnalysisPanel
        surveyOnly
        classView={liveClasses.view}
        cameraFps={camera?.fps}
        apiAvailable={system !== null && !apiUnavailable}
        cameraDesired={previewDesired}
        analysis={analysis}
      />

  const counts = <>
      <PassagePanel surveyOnly
        apiAvailable={system !== null && !apiUnavailable && (active && section === 'counts' || passageConfigBusy)}
        pipelineStopped={pipelineStopped}
        controlPending={action !== null || turningConfigBusy}
        sessionId={analysis?.session_id ?? null}
        onConfigurationBusyChange={setPassageConfigBusy}
      />

      <TurningPanel surveyOnly
        apiAvailable={system !== null && !apiUnavailable && (active && section === 'counts' || turningConfigBusy)}
        pipelineStopped={pipelineStopped}
        controlPending={action !== null || passageConfigBusy}
        sessionId={analysis?.session_id ?? null}
        onConfigurationBusyChange={setTurningConfigBusy}
      />
  </>

  const studies = <StudyPanel apiAvailable={active && section === 'reports' && system !== null && !apiUnavailable} surveyOnly />

  const playback = <LiveCameraPlayer
        camera={camera ? { ...camera, desired_running: previewDesired } : null}
        stream={system?.stream ?? null}
        apiAvailable={system !== null && !apiUnavailable}
        onPlaybackState={setPlaybackState}
        onPlaybackFpsChange={setBrowserPlaybackFps}
      />

  const connectionState: StatusState = apiUnavailable ? 'critical' : polling && !system ? 'off' : 'ok'
  const connection = <div className={`connection-indicator ns-status ns-status--${connectionState} ${apiUnavailable ? 'connection-indicator--error' : ''}`} role="status">
    <StatusIcon state={connectionState} size={16}/>
    {apiUnavailable ? 'API unavailable' : polling && !system ? 'Checking system…' : 'API connected'}
  </div>

  return <div className="dashboard-operations ns-live-ops">
    <header className="review-studio__header ns-live-ops__header">
      <div className="review-studio__title-group">
        <p className="ns-eyebrow">Operations</p>
        <h1>Live operations</h1>
      </div>
      <div className="ns-live-ops__header-status">
        <HealthChip status={system} unavailable={apiUnavailable} error={apiError}/>
        {connection}
      </div>
    </header>
    <nav className="dashboard-operations__navigation ns-live-ops__tabs" aria-label="Live operations sections">
      {operationSections.map(([value, label]) => <button key={value} type="button"
        aria-current={section === value ? 'page' : undefined}
        onClick={() => onSectionChange(value)}>{label}</button>)}
    </nav>
    <div className="dashboard-operations__content">
      <div hidden={section !== 'live'}>{health}{liveAnalysis}{section === 'live' && classEvents}{playback}</div>
      {active && section === 'field' && <FieldCameras />}
      <div hidden={section !== 'registry'}>{registry}</div>
      <div hidden={section !== 'counts'}>{section === 'counts' && classEvents}{counts}</div>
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
  const state: StatusState = stateClass === 'health-card--ok' ? 'ok' : stateClass === 'health-card--error' ? 'critical' : statusFromText(status) === 'warning' ? 'warning' : 'off'

  return (
    <article className={`health-card ${stateClass}`}>
      <div className="health-card__top">
        <h3>{name}</h3>
        <span className={`health-value ns-status ns-status--${state}`}><StatusIcon state={state} size={16}/>{status}</span>
      </div>
      <p>{detail}</p>
    </article>
  )
}
