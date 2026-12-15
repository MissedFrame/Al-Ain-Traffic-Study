import { useEffect, useMemo, useRef, useState } from 'react'
import { executionProviderLabel, getLatestAnalysis } from './api'
import { analysisNextPollDelayMs } from './analysisPolling'
import { analysisFrameAgeMs, staleAnalysisFrameNotice } from './analysisFrameTime'
import { speedNotice } from './speedPresentation'
import { SpeedSummary } from './SpeedSummary'
import { LiveClassTracks } from './LiveClasses'
import type { useLiveClasses } from './LiveClasses'
import type { AnalysisSnapshot, AnnotatedFrame, LatestAnalysisResponse, LatestFrameCursor } from './api'
import { Icon, StatusIcon, VehicleIcon } from './ui/icons'
import type { StatusState } from './ui/icons'

function analysisStatusState(state: string, apiAvailable: boolean): StatusState {
  if (!apiAvailable) return 'off'
  if (state === 'running') return 'ok'
  if (state === 'error') return 'critical'
  if (state === 'starting' || state === 'waiting' || state === 'recovering') return 'warning'
  return 'off'
}

type Props = {
  surveyOnly?: boolean
  classView?: ReturnType<typeof useLiveClasses>['view']
  cameraFps?: number | null
  apiAvailable: boolean
  cameraDesired: boolean
  analysis: AnalysisSnapshot | null
}

const maxFrameAgeMs = 8_000
const activeStates = new Set(['starting', 'waiting', 'running', 'recovering'])
const knownLabels = ['person', 'bicycle', 'car', 'motorcycle', 'bus', 'truck']

function formatNumber(value: number | null | undefined, decimals = 1) {
  return value === null || value === undefined || !Number.isFinite(value) ? '—' : value.toFixed(decimals)
}

function formatFrameTime(value: string) {
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : new Intl.DateTimeFormat(undefined, {
    hour: '2-digit', minute: '2-digit', second: '2-digit', fractionalSecondDigits: 3,
  }).format(date)
}

function sameDisplayedStatus(left: AnalysisSnapshot | null, right: AnalysisSnapshot) {
  if (left === null) return false
  const leftRuntime = left.runtime_properties
  const rightRuntime = right.runtime_properties
  const sameRuntime = leftRuntime === rightRuntime || (leftRuntime !== null && leftRuntime !== undefined
    && rightRuntime !== null && rightRuntime !== undefined
    && leftRuntime.requested_threads === rightRuntime.requested_threads
    && leftRuntime.effective_threads === rightRuntime.effective_threads
    && leftRuntime.core_type === rightRuntime.core_type
    && leftRuntime.num_streams === rightRuntime.num_streams
    && leftRuntime.precision === rightRuntime.precision)
  const leftStages = left.stages_ms ?? null
  const rightStages = right.stages_ms ?? null
  const sameStages = leftStages === rightStages || (leftStages !== null && rightStages !== null
    && Object.keys(leftStages).length === Object.keys(rightStages).length
    && Object.keys(leftStages).every((key) => leftStages[key as keyof typeof leftStages] === rightStages[key as keyof typeof rightStages]))
  return sameRuntime && sameStages
    && left.desired_running === right.desired_running
    && left.state === right.state
    && left.pid === right.pid
    && left.session_id === right.session_id
    && left.last_frame_at === right.last_frame_at
    && left.last_error === right.last_error
    && left.restart_count === right.restart_count
    && left.frames_processed === right.frames_processed
    && left.inference_ms === right.inference_ms
    && left.inference_fps === right.inference_fps
    && left.model === right.model
    && left.tracker === right.tracker
    && left.detection_profile === right.detection_profile
    && left.input_size === right.input_size
    && left.input_height === right.input_height
    && left.review_evidence === right.review_evidence
    && left.device === right.device
    && left.runtime_backend === right.runtime_backend
    && left.execution_provider === right.execution_provider
    && left.requested_device === right.requested_device
    && left.fallback_reason === right.fallback_reason
    && left.source_frames_decoded === right.source_frames_decoded
    && left.frames_replaced === right.frames_replaced
    && left.decode_age_ms === right.decode_age_ms
}

function friendlyCoreType(value: string | null | undefined) {
  if (!value) return null
  const normalized = value.toLowerCase().replaceAll('_', ' ')
  if (normalized.includes('p core') || normalized.includes('performance')) return 'performance cores'
  if (normalized.includes('e core') || normalized.includes('efficiency')) return 'efficiency cores'
  if (normalized.includes('any') || normalized.includes('all')) return 'available CPU cores'
  return normalized
}

const stageLabels: Record<string, string> = {
  decode_conversion: 'Convert frame',
  preprocess: 'Prepare frame',
  forward: 'Model',
  postprocess: 'Filter detections',
  tracking: 'Track objects',
  speed: 'Measure section speed',
  annotate: 'Draw boxes',
  jpeg: 'Compress image',
  output_queue_wait: 'Send queue wait',
}

export function AnalysisPanel({ apiAvailable, cameraDesired, analysis, surveyOnly = false, classView, cameraFps }: Props) {
  const [frame, setFrame] = useState<AnnotatedFrame | null>(null)
  const [latestStatus, setLatestStatus] = useState<AnalysisSnapshot | null>(null)
  const [pollError, setPollError] = useState<string | null>(null)
  const [frameNotice, setFrameNotice] = useState('Waiting for an annotated frame.')
  const [pageVisible, setPageVisible] = useState(() => !document.hidden)
  const [displayRate, setDisplayRate] = useState<{ sessionId: string; fps: number } | null>(null)
  const frameRef = useRef<AnnotatedFrame | null>(null)
  const cursorRef = useRef<LatestFrameCursor>(null)
  const loadedFrameRef = useRef<string | null>(null)
  const displayedAtRef = useRef<number[]>([])

  const analysisDesired = analysis?.desired_running === true
  const sessionId = analysis?.session_id ?? null
  const previewLimit = classView?.snapshot.preview_hz
  const shouldPoll = pageVisible && apiAvailable && cameraDesired && analysisDesired && activeStates.has(analysis?.state ?? '')
  const displayFrame = shouldPoll && sessionId !== null && frame?.session_id === sessionId ? frame : null

  useEffect(() => {
    const updateVisibility = () => setPageVisible(!document.hidden)
    document.addEventListener('visibilitychange', updateVisibility)
    return () => document.removeEventListener('visibilitychange', updateVisibility)
  }, [])

  useEffect(() => {
    if (!shouldPoll) {
      setFrame(null)
      frameRef.current = null
      cursorRef.current = null
      setLatestStatus(null)
      setPollError(null)
      setDisplayRate(null)
      loadedFrameRef.current = null
      displayedAtRef.current = []
      setFrameNotice(!apiAvailable
        ? 'API unavailable. Analysis and frame status are unknown.'
      : !cameraDesired
        ? 'Camera is stopped. Analysis preview is cleared.'
        : !pageVisible
          ? 'Analysis preview paused while this tab is hidden.'
          : !analysisDesired || analysis?.state === 'stopped'
            ? 'Analysis is stopped. Start the camera and analysis to see annotated frames.'
            : analysis?.state === 'error'
              ? 'Analysis failed. No frame is being displayed.'
              : 'Waiting for analysis to become active.')
      return
    }

    let active = true
    let timer = 0
    let controller: AbortController | null = null
    let unchangedPolls = 0

    const poll = async () => {
      if (!active) return
      const startedAt = performance.now()
      let observedFps = analysis?.inference_fps ?? latestStatus?.inference_fps ?? null
      controller = new AbortController()
      const currentController = controller
      const requestCursor = cursorRef.current
      try {
        const result: LatestAnalysisResponse = await getLatestAnalysis(currentController.signal, requestCursor)
        if (!active) return
        observedFps = result.status.inference_fps
        setPollError(null)
        setLatestStatus((current) => sameDisplayedStatus(current, result.status) ? current : result.status)

        const candidate = result.frame
        if (result.unchanged || !candidate) unchangedPolls += 1
        else unchangedPolls = 0
        const statusActiveAndFresh = result.status.desired_running
          && activeStates.has(result.status.state)
          && result.status.session_id !== null
          && result.status.frame_age_ms !== null
          && result.status.frame_age_ms <= maxFrameAgeMs
        const statusFresh = statusActiveAndFresh && result.status.session_id === sessionId

        if (result.unchanged) {
          const retained = frameRef.current
          const retainedMatchesCursor = retained !== null
            && requestCursor !== null
            && retained.session_id === requestCursor.sessionId
            && retained.frame_id === requestCursor.frameId
          const retainedIsFresh = retained !== null && analysisFrameAgeMs(retained) <= maxFrameAgeMs
          if (!candidate && statusFresh && retainedMatchesCursor && retainedIsFresh) {
            setFrame(retained)
            setFrameNotice('')
          } else {
            setFrame(null)
            frameRef.current = null
            const awaitingStatusSession = statusActiveAndFresh
              && result.status.session_id !== sessionId
              && requestCursor?.sessionId === result.status.session_id
            cursorRef.current = awaitingStatusSession ? requestCursor : null
            setFrameNotice(awaitingStatusSession
              ? 'Waiting for the system status to confirm the new analysis session.'
              : 'Latest frame or analysis session is no longer fresh; waiting for a new frame.')
          }
        } else if (!candidate) {
          setFrame(null)
          frameRef.current = null
          if (result.status.session_id !== sessionId || !result.status.desired_running) cursorRef.current = null
          setFrameNotice(result.status.state === 'error'
            ? result.status.last_error || 'Analysis reported an error.'
            : 'Waiting for the first annotated frame.')
        } else if (!statusActiveAndFresh) {
          setFrame(null)
          frameRef.current = null
          cursorRef.current = null
          setFrameNotice(result.status.last_error || 'Analysis status is stale or belongs to a different session.')
        } else if (!candidate.session_id || candidate.session_id !== result.status.session_id) {
          setFrame(null)
          frameRef.current = null
          cursorRef.current = null
          setFrameNotice('Discarded a frame from a different analysis session.')
        } else if (analysisFrameAgeMs(candidate) > maxFrameAgeMs) {
          setFrame(null)
          frameRef.current = null
          cursorRef.current = { sessionId: candidate.session_id, frameId: candidate.frame_id }
          setFrameNotice(staleAnalysisFrameNotice(candidate))
        } else if (!statusFresh || candidate.session_id !== sessionId) {
          setFrame(null)
          frameRef.current = null
          cursorRef.current = { sessionId: candidate.session_id, frameId: candidate.frame_id }
          setFrameNotice('Waiting for the system status to confirm the new analysis session.')
        } else {
          cursorRef.current = { sessionId: candidate.session_id, frameId: candidate.frame_id }
          frameRef.current = candidate
          setFrame(candidate)
          setFrameNotice('')
        }
      } catch (error) {
        if (active && !currentController.signal.aborted) {
          unchangedPolls += 1
          setFrame(null)
          frameRef.current = null
          cursorRef.current = null
          setPollError(error instanceof Error ? error.message : 'Could not retrieve the latest analysis frame.')
          setFrameNotice('Annotated frame unavailable. Retrying…')
        }
      } finally {
        if (controller === currentController) controller = null
        if (active) {
          const elapsed = performance.now() - startedAt
          const previewFps = previewLimit ? Math.min(observedFps ?? previewLimit, previewLimit) : observedFps
          const delay = analysisNextPollDelayMs(previewFps, elapsed, unchangedPolls)
          timer = window.setTimeout(() => { void poll() }, delay)
        }
      }
    }

    frameRef.current = null
    cursorRef.current = null
    setFrame(null)
    setLatestStatus(null)
    setPollError(null)
    setDisplayRate(null)
    loadedFrameRef.current = null
    displayedAtRef.current = []
    setFrameNotice('Connecting to the analysis worker…')
    void poll()

    return () => {
      active = false
      window.clearTimeout(timer)
      controller?.abort()
      setFrame(null)
      frameRef.current = null
      cursorRef.current = null
      setLatestStatus(null)
    }
  }, [analysis?.state, analysisDesired, apiAvailable, cameraDesired, sessionId, shouldPoll, previewLimit])

  const recordDisplayedFrame = (loaded: AnnotatedFrame) => {
    const current = frameRef.current
    if (!current || current.session_id !== loaded.session_id || current.frame_id !== loaded.frame_id) return
    const frameKey = `${loaded.session_id}:${loaded.frame_id}`
    if (loadedFrameRef.current === frameKey) return
    loadedFrameRef.current = frameKey
    const now = performance.now()
    displayedAtRef.current = [...displayedAtRef.current.filter((at) => now - at <= 1_000), now]
  }

  useEffect(() => {
    if (!shouldPoll || !sessionId) return
    const timer = window.setInterval(() => {
      const currentFrame = frameRef.current
      const now = performance.now()
      displayedAtRef.current = displayedAtRef.current.filter((at) => now - at <= 1_000)

      if (!currentFrame || currentFrame.session_id !== sessionId) {
        setDisplayRate((current) => current === null ? current : null)
        return
      }

      if (analysisFrameAgeMs(currentFrame) > maxFrameAgeMs) {
        setFrame(null)
        frameRef.current = null
        cursorRef.current = null
        setDisplayRate(null)
        loadedFrameRef.current = null
        displayedAtRef.current = []
        setFrameNotice(staleAnalysisFrameNotice(currentFrame))
      } else {
        const fps = displayedAtRef.current.length
        setDisplayRate((current) => current?.sessionId === sessionId && current.fps === fps
          ? current
          : { sessionId, fps })
      }
    }, 500)
    return () => window.clearInterval(timer)
  }, [shouldPoll, sessionId])

  const frameAgeMs = displayFrame ? analysisFrameAgeMs(displayFrame) : null
  const counts = useMemo(() => {
    const result = new Map<string, number>()
    for (const label of knownLabels) result.set(label, 0)
    for (const object of displayFrame?.objects ?? []) result.set(object.label, (result.get(object.label) ?? 0) + 1)
    return [...result.entries()].filter(([, count]) => count > 0)
  }, [displayFrame])

  const status = latestStatus ?? analysis
  const providerLabel = executionProviderLabel(status)
  const stateText = apiAvailable ? status?.state ?? 'unknown' : 'unknown'
  const imageSrc = displayFrame ? `data:image/jpeg;base64,${displayFrame.image_jpeg_base64}` : undefined
  const imageAgeText = frameAgeMs === null ? 'No current frame' : `${(frameAgeMs / 1000).toFixed(1)} sec old`
  const measuredDisplayRate = displayFrame && displayRate?.sessionId === displayFrame.session_id ? displayRate.fps : null
  const visibleFrameNotice = !shouldPoll
    ? !apiAvailable
      ? 'API unavailable. Analysis and frame status are unknown.'
      : !cameraDesired
        ? 'Camera is stopped. Analysis preview is cleared.'
        : !pageVisible
          ? 'Analysis preview paused while this tab is hidden.'
        : analysis?.state === 'error'
          ? 'Analysis failed. No frame is being displayed.'
          : 'Analysis is stopped. Start the capture and analysis pipeline to see annotated frames.'
    : !sessionId
      ? 'Waiting for the current analysis session ID.'
      : frame && !displayFrame
        ? 'Waiting for a frame from the current analysis session.'
        : frameNotice

  const runtime = status?.runtime_properties
  const threadDetail = runtime
    ? runtime.effective_threads !== null
      ? runtime.effective_threads === runtime.requested_threads
        ? `${runtime.effective_threads} CPU threads`
        : `${runtime.effective_threads} active · ${runtime.requested_threads} requested`
      : `${runtime.requested_threads} requested CPU threads`
    : null
  const coreDetail = friendlyCoreType(runtime?.core_type)
  const runtimeDetail = [
    threadDetail,
    coreDetail,
    runtime?.precision,
    runtime?.num_streams !== null && runtime?.num_streams !== undefined
      ? `${runtime.num_streams} ${runtime.num_streams === 1 ? 'processing stream' : 'processing streams'}`
      : null,
  ].filter((value): value is string => Boolean(value))
  const stageDetails = Object.entries(status?.stages_ms ?? {})
    .filter((entry): entry is [string, number] => typeof entry[1] === 'number' && Number.isFinite(entry[1]))
    .map(([name, value]) => `${stageLabels[name] ?? name}: ${formatNumber(value)} ms`)
  const sourceDetails = [
    status?.source_frames_decoded !== null && status?.source_frames_decoded !== undefined
      ? `${status.source_frames_decoded.toLocaleString()} frames read` : null,
    status?.frames_replaced !== null && status?.frames_replaced !== undefined
      ? `${status.frames_replaced.toLocaleString()} older frames skipped` : null,
    status?.decode_age_ms !== null && status?.decode_age_ms !== undefined
      ? `Latest camera frame ${formatNumber(status.decode_age_ms, 0)} ms old` : null,
  ].filter((value): value is string => Boolean(value))

  return (
    <section className="panel analysis-panel" aria-labelledby="analysis-heading">
      <div className="panel-heading">
        <div>
          {!surveyOnly && <p className="eyebrow">Frame-by-frame detection</p>}
          <h2 id="analysis-heading">Live analysis</h2>
        </div>
        <span className={`analysis-state analysis-state--${stateText} ns-status ns-status--${analysisStatusState(stateText, apiAvailable)}`} role="status" aria-live="polite">
          <StatusIcon state={analysisStatusState(stateText, apiAvailable)} size={16}/>{apiAvailable ? `Analysis ${stateText}` : 'Analysis status unknown'}
        </span>
      </div>

      {(pollError || status?.last_error) && (
        <p className="notice notice--error" role="alert">{pollError ? `Latest frame request failed: ${pollError}` : status?.last_error}</p>
      )}
      {apiAvailable && status?.fallback_reason && (
        <p className="notice notice--warning" role="status">
          GPU acceleration was requested, but inference is using CPU fallback: {status.fallback_reason}
        </p>
      )}

      <div className="analysis-grid">
        <div className="analysis-image-wrap" aria-live="polite" style={displayFrame && displayFrame.width > 0 && displayFrame.height > 0 ? { aspectRatio: `${displayFrame.width} / ${displayFrame.height}` } : undefined}>
          {imageSrc ? (
            <img
              className="analysis-image"
              data-frame-id={displayFrame?.frame_id}
              data-session-id={displayFrame?.session_id}
              src={imageSrc}
              alt={`Annotated traffic frame ${displayFrame?.frame_id ?? ''}, ${displayFrame?.objects.length ?? 0} detections, source/event time ${displayFrame ? formatFrameTime(displayFrame.timestamp) : ''}`}
              onLoad={() => { if (displayFrame) recordDisplayedFrame(displayFrame) }}
            />
          ) : (
            <div className="analysis-placeholder" role="status">
              <Icon name="live" size={32} className="analysis-placeholder__icon"/>
              <span>{visibleFrameNotice}</span>
            </div>
          )}
        </div>

        <div className="analysis-details">
          {surveyOnly && shouldPoll && <>
            <dl className="live-class-metrics" aria-label="Analysis rates">
              <div><dt>Camera setting</dt><dd>{formatNumber(cameraFps)} fps</dd></div>
              <div><dt>Tracked output</dt><dd>{formatNumber(displayFrame?.inference_fps)} fps</dd></div>
              <div><dt>Image age</dt><dd>{formatNumber(frameAgeMs, 0)} ms</dd></div>
              <div><dt>Frames skipped</dt><dd>{status?.frames_replaced?.toLocaleString() ?? '—'}</dd></div>
            </dl>
            {classView?.snapshot.enabled && classView.snapshot.session_id === sessionId
              ? <LiveClassTracks view={classView} frame={status?.state === 'running' ? displayFrame : null}/>
              : counts.length > 0 && <ul className="class-counts" aria-label="Detector labels in this frame">
                  {counts.map(([label, count]) => <li key={label}><VehicleIcon kind={label} size={18}/>{label} <strong>{count}</strong></li>)}
                </ul>}
          </>}
          {!surveyOnly && <><div className="analysis-metrics" aria-label="Analysis metrics">
            <Metric label="Frame age" value={imageAgeText} />
            <Metric label="Frame processing latency" value={`${formatNumber(displayFrame?.inference_ms ?? (shouldPoll ? status?.inference_ms : null))} ms`} />
            <Metric label="Encoded output rate" value={`${formatNumber(displayFrame?.inference_fps ?? (shouldPoll ? status?.inference_fps : null))} fps`} />
            <Metric label="Annotated image updates · last 1s" value={`${formatNumber(measuredDisplayRate)} / sec`} />
            <Metric label="Frames processed" value={status?.frames_processed?.toLocaleString() ?? '—'} />
          </div>

          <div className="analysis-model-row">
            <span><strong>Model</strong> {status?.model || 'Not reported'}</span>
            <span><strong>Model input (W × H)</strong> {status?.input_size ? `${status.input_size} × ${status.input_height ?? status.input_size}` : 'Not reported'}</span>
            {status?.review_evidence && <span><strong>UVH review</strong> Second opinions in closed-session exports</span>}
            <span><strong>Detection mode</strong> {status?.detection_profile === 'standard' ? 'Full frame · single pass' : 'Not reported'}</span>
            <span><strong>Tracker</strong> {status?.tracker || 'Not reported'}</span>
            <span><strong>Execution provider</strong> {apiAvailable ? providerLabel : 'Unknown · API unavailable'}</span>
            <span><strong>Device</strong> {status?.device === 'cuda:0' ? 'cuda:0' : status?.device === 'cpu' ? 'CPU' : 'Unknown'}</span>
            <span><strong>Runtime</strong> {status?.runtime_backend || 'Not reported'}</span>
          </div>

          {(runtimeDetail.length > 0 || stageDetails.length > 0 || sourceDetails.length > 0) && (
            <details className="analysis-performance">
              <summary>Performance details</summary>
              {runtimeDetail.length > 0 && <p><strong>Compute</strong> {runtimeDetail.join(' · ')}</p>}
              {stageDetails.length > 0 && <p><strong>Frame timing</strong> {stageDetails.join(' · ')}</p>}
              {sourceDetails.length > 0 && <p><strong>Camera input</strong> {sourceDetails.join(' · ')}</p>}
            </details>
          )}</>}

          <div className="detection-section">
            <div className="speed-status" aria-label="Vehicle section speed">
              <h3>Vehicle section speed</h3>
              <p>{displayFrame ? speedNotice(displayFrame.speed) : 'Speed unavailable · waiting for a current analysed frame.'}</p>
              {displayFrame?.speed?.status === 'experimental' && <p className="analysis-disclaimer">Average speed between the two lines, using source video time. Distance and accuracy are unverified. Missing or incomplete traversals have no speed.</p>}
              <SpeedSummary frame={displayFrame}/>
            </div>
            {!surveyOnly && <><div className="detection-heading">
              <h3>Objects in current frame</h3>
              <span>{displayFrame ? `${displayFrame.objects.length} detections` : 'No current frame'}</span>
            </div>
            {counts.length > 0 ? (
              <ul className="class-counts" aria-label="Current-frame class counts">
                {counts.map(([label, count]) => <li key={label}><VehicleIcon kind={label} size={20}/><span>{label}</span><strong>{count}</strong></li>)}
              </ul>
            ) : <p className="empty-copy">{displayFrame ? 'No road users detected in this frame.' : 'Current-frame counts will appear with a fresh frame.'}</p>}

            <div className="object-list" aria-label="Tracked objects in current frame">
              {(displayFrame?.objects ?? []).map((object) => (
                <div className="object-row" key={`${displayFrame?.session_id}-${object.track_id}`}>
                  <span className="object-label">{object.label}</span>
                  <span>{object.confirmed === false ? 'Tentative · not saved yet' : `Track ${object.track_id}`}</span>
                  <span title="Model confidence, not measured classification accuracy">Confidence {(object.confidence * 100).toFixed(0)}%</span>
                  <span className="object-box">box {object.box.map((coordinate) => `${(coordinate * 100).toFixed(0)}%`).join(', ')}</span>
                  {displayFrame?.speed?.status === 'experimental' && <span>{displayFrame.speed.tracks[object.track_id]?.speed_kmh != null
                    ? `TEST ${formatNumber(displayFrame?.speed?.tracks[object.track_id]?.speed_kmh)} km/h · section average`
                    : `Speed unavailable · ${(displayFrame.speed.tracks[object.track_id]?.reason ?? 'awaiting observations').replaceAll('_', ' ')}`}</span>}
                </div>
              ))}
            </div>
            </>}
          </div>

          {!surveyOnly && <><p className="analysis-disclaimer">
            Baseline generic classes: person, bicycle, car, motorcycle, bus, truck. These detections are not locally validated and do not distinguish light, medium, or heavy vehicles.
          </p>
          <p className="analysis-disclaimer">Tentative detections remain visible. Saving starts after three matched observations; short occlusions can retain the same ID. Long absences and new sessions can create a new ID.</p>
          <p className="analysis-disclaimer">
            Processing latency includes detection, tracking, annotation, queue wait, and JPEG encoding. Encoded output rate is measured before API delivery; neither metric is camera FPS.
          </p>
          <p className="analysis-disclaimer">Object totals above describe this displayed frame only; they are not traffic volumes.</p>
          {displayFrame && <p className="frame-meta">Frame {displayFrame.frame_id} · {displayFrame.width}×{displayFrame.height} · source/event time {formatFrameTime(displayFrame.timestamp)} · session {displayFrame.session_id}</p>}</>}
        </div>
      </div>
    </section>
  )
}

function Metric({ label, value }: { label: string; value: string }) {
  return (
    <div className="analysis-metric">
      <span>{label}</span>
      <strong>{value}</strong>
    </div>
  )
}
