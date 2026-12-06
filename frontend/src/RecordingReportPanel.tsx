import { useEffect, useRef, useState } from 'react'
import type { PointerEvent, ReactNode } from 'react'
import { isObject, isUuid, PrototypeApiError, requestPrototypeJson } from './prototypeApi'
import type { FileRun } from './prototypeApi'
import { recordingUrl } from './reviewStudioApi'
import './RecordingReportPanel.css'

type Point = [number, number]
type DraftPoint = [number | null, number | null]
type Gate = { start: Point; end: Point }
type DraftGate = { start: DraftPoint; end: DraftPoint }
type GateDraft = DraftGate & { id: string }
type Line = { name: string; positive_label: string; negative_label: string; gate: GateDraft }
const approachKeys = ['north', 'east', 'south', 'west'] as const
type ApproachKey = typeof approachKeys[number]
type GateDirection = 'negative_to_positive' | 'positive_to_negative'
type Approach = { key: ApproachKey; label: string; enter_direction: GateDirection | ''; gate: GateDraft }
const turnKinds = ['left', 'through', 'right'] as const
type Turn = typeof turnKinds[number]
type Route = { id: string; from_approach: ApproachKey; to_approach: ApproachKey; turn: Turn | '' }
type Speed = { id: string; name: string; gate_a: GateDraft; gate_b: GateDraft; distance: string; reference: string }
type Measurements = {
  lines: Array<Omit<Line, 'gate'> & Gate>
  turns: null | { approaches: Array<Omit<Approach, 'gate' | 'enter_direction'> & Gate & {enter_direction: GateDirection}>
    routes: Array<Omit<Route, 'id' | 'turn'> & {turn: Turn}> }
  speeds: Array<{ name: string; gate_a: Gate; gate_b: Gate; distance_m: number; reference: string }>
}
type Range = { start_us: number | null; end_us: number | null }
type Intent = Range & {
  operation_id: string; expected_facts_sha256: string; expected_results_sha256?: string; facts_mode?: typeof observedFactsMode
  measurements: Measurements | null; source_job_id?: string
}
export type RecordingExportPin = {runId: string; factsSha256: string; resultsSha256: string}
type Scope = { start_us: number; end_us: number; whole: boolean; partial: boolean }
type Summary = {
  selected_tracks: number; total_tracks: number; motor_vehicle_tracks: number; other_tracks: number
  reviewed_tracks: number; unreviewed_tracks: number; operator_assigned_tracks: number; unresolved_reviews: number
  carry_in_tracks: number; accepted_frames: number; rejected_frames: number; observed_frames: number | null
  detector_labels: Record<string, number>
  study_classes: Record<StudyClass, number> | null
}
type Job = {
  job_id: string; start_us: number | null; end_us: number | null
  state: 'queued' | 'running' | 'completed' | 'failed' | 'interrupted'
  stage: string | null; error: string | null; files: string[]; summary: Summary | null; measurement: Metrics | null
  observed_facts_sha256: string | null; expected_results_sha256: string | null; results_sha256: string | null
}
type Movement = {line_or_route: string; direction: string; count: number | null; status: string}
type SpeedMetric = {line_or_route: string; direction: string; n: number; mean_kmh: number | null; p85_kmh: number | null}
type Metrics = {passages: Movement[]; turns: Movement[]; speeds: SpeedMetric[]}
type AutomaticClassification = {state: 'unavailable' | 'unverified'} | {
  state: 'exploratory'; model_id: string; policy_id?: string; classes: Array<{name: AutomaticClass; count: number}>
}
type Preview = {
  source_label: string; facts_mode: typeof observedFactsMode; facts_sha256: string; observed_facts_sha256: string; results_sha256: string | null
  scope: Scope; summary: Summary & {observed_frames: number}; jobs: Job[]; automatic_classification: AutomaticClassification | null
}
type Position = { id: string; label: string; gate: GateDraft; setPoint(endpoint: keyof DraftGate, point: DraftPoint): void }

const wholeRange: Range = { start_us: null, end_us: null }
const observedFactsMode = 'observed_v1'
const studyClasses = ['LV', 'MV', 'HV', 'MC'] as const
type StudyClass = typeof studyClasses[number]
const automaticClasses = [...studyClasses, 'UNKNOWN'] as const
type AutomaticClass = typeof automaticClasses[number]
const vehicleLabels: Record<string, string> = {car:'Car', truck:'Truck', bus:'Bus', motorcycle:'Motorcycle'}
const active = (job: Job) => job.state === 'queued' || job.state === 'running'
const inRange = (range: Range, scope: Scope) => range.start_us === null && range.end_us === null
  ? scope.whole : range.start_us === scope.start_us && range.end_us === scope.end_us
const formatNumber = (value: number) => value.toLocaleString('en')
const newGate = (): GateDraft => ({ id: crypto.randomUUID(), start: [null, null], end: [null, null] })
const isPoint = (value: DraftPoint): value is Point => value[0] !== null && value[1] !== null
const isDigest = (value: unknown): value is string => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value)

function requireValue(condition: unknown): asserts condition {
  if (!condition) throw new Error('Invalid recording report response.')
}

function count(value: unknown): number {
  requireValue(typeof value === 'number' && Number.isSafeInteger(value) && value >= 0)
  return value
}

function counts(value: unknown): Record<string, number> {
  requireValue(isObject(value))
  return Object.fromEntries(Object.entries(value).map(([key, amount]) => [key, count(amount)]))
}

function decodeSummary(value: unknown): Summary {
  requireValue(isObject(value))
  const classes = value.study_classes
  requireValue(classes === undefined || isObject(classes))
  const result: Summary = {
    selected_tracks: count(value.selected_tracks), total_tracks: count(value.total_tracks),
    motor_vehicle_tracks: count(value.motor_vehicle_tracks), other_tracks: count(value.other_tracks),
    reviewed_tracks: count(value.reviewed_tracks), unreviewed_tracks: count(value.unreviewed_tracks),
    operator_assigned_tracks: count(value.operator_assigned_tracks), unresolved_reviews: count(value.unresolved_reviews),
    carry_in_tracks: count(value.carry_in_tracks), accepted_frames: count(value.accepted_frames),
    rejected_frames: count(value.rejected_frames),
    observed_frames: value.observed_frames === undefined ? null : count(value.observed_frames),
    detector_labels: counts(value.detector_labels),
    study_classes: classes === undefined ? null : {
      LV: count(classes.LV), MV: count(classes.MV), HV: count(classes.HV), MC: count(classes.MC),
    },
  }
  requireValue(result.selected_tracks <= result.total_tracks && result.carry_in_tracks <= result.selected_tracks
    && result.motor_vehicle_tracks + result.other_tracks === result.selected_tracks
    && result.reviewed_tracks + result.unreviewed_tracks === result.selected_tracks
    && result.operator_assigned_tracks + result.unresolved_reviews <= result.reviewed_tracks
    && (!result.study_classes || studyClasses.reduce((sum, code) => sum + result.study_classes![code], 0) === result.operator_assigned_tracks))
  if (result.observed_frames !== null) requireValue(result.observed_frames <= result.accepted_frames
    && (result.observed_frames > 0 || result.selected_tracks === 0))
  return result
}

function decodeMetrics(value: unknown): Metrics {
  requireValue(isObject(value) && Array.isArray(value.passages) && Array.isArray(value.turns) && Array.isArray(value.speeds))
  function heading(row: unknown) {
    requireValue(isObject(row) && typeof row.line_or_route === 'string' && typeof row.direction === 'string')
    return {line_or_route: row.line_or_route, direction: row.direction}
  }
  function movement(row: unknown): Movement {
    const identity = heading(row)
    requireValue(isObject(row) && (row.status === 'observed' || row.status === 'partial_observation' || row.status === 'no_observation'))
    return {...identity, count: row.count === null ? null : count(row.count), status: row.status}
  }
  function speed(value: unknown) {
    requireValue(value === null || typeof value === 'number' && Number.isFinite(value) && value >= 0)
    return value
  }
  return {
    passages: value.passages.map(movement), turns: value.turns.map(movement),
    speeds: value.speeds.map((row: unknown) => {
      const identity = heading(row)
      requireValue(isObject(row))
      return {...identity, n: count(row.n), mean_kmh: speed(row.mean_kmh), p85_kmh: speed(row.p85_kmh)}
    }),
  }
}

function decodeJob(value: unknown, runId: string, expected?: string, intent?: Intent, previousResults?: string): Job {
  requireValue(isObject(value) && isUuid(value.job_id) && (!expected || expected === value.job_id)
    && value.run_id === runId
    && (value.state === 'queued' || value.state === 'running' || value.state === 'completed' || value.state === 'failed' || value.state === 'interrupted'))
  const start = value.start_us === null ? null : count(value.start_us)
  const end = value.end_us === null ? null : count(value.end_us)
  requireValue((start !== null && end !== null && start < end || (start === null && end === null && value.state !== 'completed'))
    && Array.isArray(value.files))
  const files = value.files.map((file: unknown) => {
    requireValue(isObject(file) && typeof file.name === 'string' && /^[a-z0-9][a-z0-9._-]{0,127}$/i.test(file.name)
      && isDigest(file.sha256) && count(file.bytes) > 0)
    return file.name
  })
  requireValue(new Set(files).size === files.length
    && (value.state === 'completed' ? files.length > 0 : files.length === 0))
  requireValue(value.facts_mode === undefined || value.facts_mode === observedFactsMode)
  if (intent?.facts_mode === observedFactsMode) requireValue(value.facts_mode === observedFactsMode
    && value.expected_facts_sha256 === intent.expected_facts_sha256)
  const observedDigest = value.observed_facts_sha256
  requireValue(observedDigest === undefined || value.facts_mode === observedFactsMode && isDigest(observedDigest))
  if (value.state === 'completed' && value.facts_mode === observedFactsMode) requireValue(isDigest(observedDigest))
  const expectedResults = value.expected_results_sha256, results = value.results_sha256
  requireValue(expectedResults === undefined || value.facts_mode === observedFactsMode && isDigest(expectedResults))
  const boundResults = intent?.expected_results_sha256 ?? previousResults
  if (boundResults !== undefined) requireValue(expectedResults === boundResults)
  requireValue(results === undefined || isDigest(results) && results === expectedResults)
  if (value.state === 'completed' && expectedResults !== undefined) requireValue(isDigest(results))
  return {
    job_id: value.job_id, state: value.state, start_us: start, end_us: end,
    stage: typeof value.stage === 'string' ? value.stage : null,
    error: typeof value.error === 'string' && /^[a-z0-9_]{1,80}$/.test(value.error) ? value.error : null,
    files, summary: value.summary == null ? null : decodeSummary(value.summary),
    measurement: value.measurement_summary == null ? null : decodeMetrics(value.measurement_summary),
    observed_facts_sha256: observedDigest ?? null,
    expected_results_sha256: expectedResults ?? null,
    results_sha256: results ?? null,
  }
}

function decodeAutomaticClassification(value: unknown, observedDigest: string, summary: Summary, scope: Scope): AutomaticClassification | null {
  if (value === undefined) return null
  if (isObject(value) && value.state === 'unavailable' && Object.keys(value).length === 1) return {state: 'unavailable'}
  const unverified = {state: 'unverified'} as const
  if (!scope.whole || !summary.observed_frames || summary.motor_vehicle_tracks === 0
    || !isObject(value) || value.state !== 'exploratory' || value.observed_facts_sha256 !== observedDigest
    || typeof value.model_id !== 'string' || !value.model_id.trim()
    || (value.policy_id !== undefined && (typeof value.policy_id !== 'string' || !value.policy_id.trim()))
    || !isObject(value.counts) || Object.keys(value.counts).length !== automaticClasses.length) return unverified

  const classes: Array<{name: AutomaticClass; count: number}> = []
  for (const name of automaticClasses) {
    const count = value.counts[name]
    if (!Object.hasOwn(value.counts, name) || typeof count !== 'number' || !Number.isSafeInteger(count) || count < 0) return unverified
    classes.push({name, count})
  }
  if (classes.reduce((total, row) => total + row.count, 0) !== summary.motor_vehicle_tracks) return unverified
  return {state: 'exploratory', model_id: value.model_id, classes,
    ...(typeof value.policy_id === 'string' ? {policy_id: value.policy_id} : {})}
}

function decodePreview(value: unknown, runId: string, range: Range): Preview {
  requireValue(isObject(value) && value.run_id === runId && typeof value.source_label === 'string'
    && value.facts_mode === observedFactsMode && isDigest(value.facts_sha256) && isDigest(value.observed_facts_sha256)
    && (value.results_sha256 === undefined || isDigest(value.results_sha256)) && isObject(value.scope) && Array.isArray(value.jobs))
  const rawScope = value.scope, start = count(rawScope.start_us), end = count(rawScope.end_us)
  requireValue(start < end && typeof rawScope.whole === 'boolean')
  const scope = { start_us: start, end_us: end, whole: rawScope.whole, partial: rawScope.partial === true }
  requireValue(inRange(range, scope))
  const summary = decodeSummary(value.summary)
  requireValue(summary.observed_frames !== null)
  return { source_label: value.source_label, facts_mode: value.facts_mode, facts_sha256: value.facts_sha256,
    observed_facts_sha256: value.observed_facts_sha256, results_sha256: value.results_sha256 ?? null,
    scope, summary: {...summary, observed_frames: summary.observed_frames},
    jobs: value.jobs.map((job) => decodeJob(job, runId)),
    automatic_classification: decodeAutomaticClassification(value.automatic_classification, value.observed_facts_sha256, summary, scope) }
}

function canPinResults(preview: Preview): preview is Preview & {results_sha256: string} {
  return preview.results_sha256 !== null && (preview.automatic_classification?.state === 'exploratory'
    || preview.automatic_classification?.state === 'unavailable')
}

function recordingReportPath(runId: string) {
  return `/api/prototype/runs/${encodeURIComponent(runId)}/recording-report`
}

function requestPreview(runId: string, range: Range, signal: AbortSignal) {
  const params = new URLSearchParams({facts_mode: observedFactsMode})
  if (range.start_us !== null && range.end_us !== null) {
    params.set('start_us', String(range.start_us))
    params.set('end_us', String(range.end_us))
  }
  return requestPrototypeJson(`${recordingReportPath(runId)}?${params}`, {signal, timeoutMs: 90_000}, (value) => decodePreview(value, runId, range))
}

function secondsText(microseconds: number) {
  return (microseconds / 1_000_000).toFixed(6).replace(/\.?0+$/, '')
}

function elapsed(microseconds: number) {
  const milliseconds = Math.floor(microseconds / 1000)
  return `${Math.floor(milliseconds / 60_000)}:${String(Math.floor(milliseconds / 1000) % 60).padStart(2, '0')}.${String(milliseconds % 1000).padStart(3, '0')}`
}

function parseSeconds(value: string): number | null {
  if (!/^\d{1,9}(?:\.\d{1,6})?$/.test(value)) return null
  const [seconds, fraction = ''] = value.split('.')
  const result = Number(seconds) * 1_000_000 + Number(fraction.padEnd(6, '0'))
  return Number.isSafeInteger(result) ? result : null
}

function readIntent(key: string): Intent | null {
  try {
    const raw = sessionStorage.getItem(key)
    if (!raw || raw.length > 24_000) return null
    const data: unknown = JSON.parse(raw)
    if (!isObject(data) || !isUuid(data.operation_id) || !isDigest(data.expected_facts_sha256)) return null
    if (data.facts_mode !== undefined && data.facts_mode !== observedFactsMode) return null
    if (data.expected_results_sha256 !== undefined && (data.facts_mode !== observedFactsMode || !isDigest(data.expected_results_sha256))) return null
    if (data.start_us !== null || data.end_us !== null) {
      const start = count(data.start_us), end = count(data.end_us)
      if (start >= end) return null
    }
    const settings = data.measurements
    if (settings !== null && (!isObject(settings) || !Array.isArray(settings.lines) || !Array.isArray(settings.speeds))) return null
    if (data.source_job_id !== undefined && (!isUuid(data.source_job_id) || data.source_job_id === data.operation_id || settings !== null)) return null
    return data as Intent
  } catch { return null }
}

function rememberIntent(key: string, value: Intent | null) {
  try {
    if (value) sessionStorage.setItem(key, JSON.stringify(value))
    else sessionStorage.removeItem(key)
  } catch { /* The in-memory operation remains available in this tab. */ }
}

const failureMessages: Record<string, string> = {
  recording_report_worker_busy: 'A report is already running. Check its progress before starting another.',
  analysis_busy: 'Another analysis is active. Try report measurements when it finishes.',
  invalid_recording_report_range: 'Choose a range within the analyzed recording.',
  invalid_recording_report_range_or_facts: 'Choose a range within the analyzed recording.',
  recording_report_unavailable: 'This run has no completed recording analysis to export.',
  recording_report_observed_facts_unavailable: 'The saved frame observations could not be verified for this recording.',
  invalid_recording_measurement_geometry: 'Check the lines, gate directions, and route settings.',
  recording_trajectory_validation_failed: 'The saved trajectories could not be verified. The recording analysis report can still be exported.',
  recording_report_preview_changed: 'The saved results changed since you previewed them. Refresh the preview before generating a report.',
  recording_report_results_changed: 'The recording results or pilot classification changed. Refresh the preview before generating a report.',
  recording_report_source_job_not_found: 'The source report is no longer available.',
  recording_report_source_job_unavailable: 'Only a completed measurement report can be regenerated.',
  recording_report_source_scope_conflict: 'Preview the same elapsed range as the saved measurement report.',
  recording_report_source_integrity_conflict: 'The saved report settings could not be verified.',
  recording_report_interrupted: 'The report job was interrupted. Generate a new report to try again.',
}

function reportSnapshotChanged(code: string | null) {
  return code === 'recording_report_preview_changed' || code === 'recording_report_results_changed'
}

function errorMessage(error: unknown, fallback: string) {
  return error instanceof PrototypeApiError ? failureMessages[error.code] ?? fallback : fallback
}

function replaceRow<T>(rows: T[], index: number, change: (row: T) => T) {
  return rows.map((row, at) => at === index ? change(row) : row)
}

function SpotInputs({position, onDraw}: {position: Position; onDraw(): void}) {
  return <div className="recording-report__points">
    {(['start', 'end'] as const).map((endpoint, index) =>
      <fieldset key={endpoint} className="recording-report__point">
        <legend>{position.label} point {index === 0 ? 'A' : 'B'}</legend>
        {(['X', 'Y'] as const).map((axis, axisIndex) =>
          <label key={axis}>{axis}<input type="number" min="0" max="1" step="0.0001"
            aria-label={`${position.label} point ${index === 0 ? 'A' : 'B'} ${axis}`} value={position.gate[endpoint][axisIndex] ?? ''}
            onChange={(event) => {
              const value = event.currentTarget.valueAsNumber
              if (event.currentTarget.value !== '' && (!Number.isFinite(value) || value < 0 || value > 1)) return
              const point: DraftPoint = [...position.gate[endpoint]]
              point[axisIndex] = Number.isFinite(value) ? value : null
              position.setPoint(endpoint, point)
            }}/></label>)}
      </fieldset>)}
    <button type="button" className="review-studio__secondary" onClick={onDraw}>Draw {position.label}</button>
  </div>
}

function gateValue(value: DraftGate): Gate {
  if (!isPoint(value.start) || !isPoint(value.end) || value.start.every((axis, i) => axis === value.end[i]))
    throw new Error('Set two distinct endpoints for every line or gate.')
  return { start: value.start, end: value.end }
}

function requiredText(value: string, error: string) {
  const text = value.trim()
  if (!text) throw new Error(error)
  return text
}

function measurementConfig(lines: Line[], approaches: Approach[], routes: Route[], speeds: Speed[]): Measurements {
  if (lines.length + routes.length + speeds.length === 0) throw new Error('Add at least one counting line, turning route, or speed section.')
  if (approaches.length && !routes.length) throw new Error('Map a turning route or remove the unused turning gates.')
  return {
    lines: lines.map((line) => ({
      ...gateValue(line.gate), name: requiredText(line.name, 'Name each counting line.'),
      positive_label: requiredText(line.positive_label, 'Provide both direction labels.'),
      negative_label: requiredText(line.negative_label, 'Provide both direction labels.'),
    })),
    turns: routes.length ? {
      approaches: approaches.map((approach) => {
        if (!approach.enter_direction) throw new Error('Choose the direction into the junction for every turning gate.')
        return {
          ...gateValue(approach.gate), key: approach.key, label: requiredText(approach.label, 'Name each turning gate.'),
          enter_direction: approach.enter_direction,
        }
      }),
      routes: routes.map(({from_approach, to_approach, turn}) => {
        if (from_approach === to_approach) throw new Error('Entry and exit gates must differ.')
        if (!turn) throw new Error('Choose a movement for every turning route.')
        return {from_approach, to_approach, turn}
      }),
    } : null,
    speeds: speeds.map((speed) => {
      const distance = Number(speed.distance)
      if (!Number.isFinite(distance) || distance < 0.01 || distance > 10_000) throw new Error('Enter a measured distance between 0.01 and 10,000 metres for each speed section.')
      return {
        name: requiredText(speed.name, 'Name each speed section.'),
        gate_a: gateValue(speed.gate_a), gate_b: gateValue(speed.gate_b), distance_m: distance,
        reference: requiredText(speed.reference, 'Enter the measured distance reference for each speed section.'),
      }
    }),
  }
}

function MeasurementEditor({run, scopeKey, disabled, onMeasure}: {
  run: FileRun; scopeKey: string; disabled: boolean; onMeasure(value: Measurements): void
}) {
  const [lines, setLines] = useState<Line[]>([])
  const [approaches, setApproaches] = useState<Approach[]>([])
  const [routes, setRoutes] = useState<Route[]>([])
  const [speeds, setSpeeds] = useState<Speed[]>([])
  const [loadVideo, setLoadVideo] = useState(false)
  const [size, setSize] = useState<[number, number] | null>(null)
  const [ready, setReady] = useState(false)
  const [videoError, setVideoError] = useState(false)
  const [seek, setSeek] = useState('')
  const [current, setCurrent] = useState(0)
  const [drawing, setDrawing] = useState<{ id: string; endpoint: keyof DraftGate } | null>(null)
  const [error, setError] = useState('')
  const [confirmedScope, setConfirmedScope] = useState('')
  const confirmed = scopeKey !== '' && confirmedScope === scopeKey
  const video = useRef<HTMLVideoElement>(null)
  const frame = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (drawing?.id) frame.current?.scrollIntoView?.({block:'nearest'})
  }, [drawing?.id])

  const positions: Position[] = []
  function position(gate: GateDraft, label: string, update: (next: GateDraft) => void): Position {
    const entry: Position = {
      id: gate.id, label, gate, setPoint: (endpoint, point) => {
        update({ ...gate, [endpoint]: point })
        setConfirmedScope('')
      },
    }
    positions.push(entry)
    return entry
  }
  function edit<T>(setter: (value: T[]) => void, value: T[]) {
    setter(value)
    setDrawing(null)
    setConfirmedScope('')
    setError('')
  }
  function controls(entry: Position) {
    return <SpotInputs position={entry} onDraw={() => {
      setLoadVideo(true)
      video.current?.pause()
      setDrawing({id: entry.id, endpoint: 'start'})
    }}/>
  }
  function editGate(event: PointerEvent<SVGSVGElement>) {
    const entry = positions.find((position) => position.id === drawing?.id)
    if (!entry || !drawing || !ready || disabled || event.button !== 0) return
    const bounds = event.currentTarget.getBoundingClientRect()
    if (bounds.width <= 0 || bounds.height <= 0) return
    const normalized = (value: number) => Math.round(Math.min(1, Math.max(0, value)) * 10_000) / 10_000
    entry.setPoint(drawing.endpoint, [normalized((event.clientX - bounds.left) / bounds.width), normalized((event.clientY - bounds.top) / bounds.height)])
    setDrawing(drawing.endpoint === 'start' ? {id: drawing.id, endpoint: 'end'} : null)
  }
  function seekFrame() {
    const value = parseSeconds(seek)
    if (value === null || !video.current || !Number.isFinite(video.current.duration) || value / 1e6 >= video.current.duration) {
      setError('Enter an elapsed seek time within the video.')
      return
    }
    video.current.pause()
    video.current.currentTime = value / 1e6
    setError('')
  }
  const availableApproach = approachKeys.find((key) => !approaches.some((approach) => approach.key === key))
  const routePlaces = approaches.map((approach) => <option key={approach.key} value={approach.key}>{approach.label || approach.key}</option>)
  const gateGroups: ReactNode = <>
    <fieldset disabled={disabled}>
      <legend>Vehicle passage counts</legend>
      {lines.map((line, i) => <fieldset className="recording-report__gate" key={line.gate.id}>
        <legend>Counting line {i + 1}</legend>
        <div className="recording-report__fields">
          <label>Line name<input maxLength={80} value={line.name} onChange={(e) => edit(setLines, replaceRow(lines, i, (row) => ({ ...row, name:e.target.value })))}/></label>
          <label>Negative to positive label<input maxLength={80} value={line.positive_label} onChange={(e) => edit(setLines, replaceRow(lines, i, (row) => ({ ...row, positive_label:e.target.value })))}/></label>
          <label>Positive to negative label<input maxLength={80} value={line.negative_label} onChange={(e) => edit(setLines, replaceRow(lines, i, (row) => ({ ...row, negative_label:e.target.value })))}/></label>
        </div>
        {controls(position(line.gate, `line ${i + 1}`, (gate) => setLines(replaceRow(lines, i, (row) => ({ ...row, gate })))))}
        <button type="button" className="review-studio__secondary" onClick={() => edit(setLines, lines.filter((_, at) => at !== i))}>Remove counting line {i + 1}</button>
      </fieldset>)}
      <button type="button" className="review-studio__secondary" disabled={lines.length >= 8} onClick={() => edit(setLines, [...lines, {name:'',positive_label:'',negative_label:'',gate:newGate()}])}>Add counting line</button>
    </fieldset>
    <fieldset disabled={disabled}>
      <legend>Turning movements</legend>
      {approaches.map((approach, i) => <fieldset className="recording-report__gate" key={approach.gate.id}>
        <legend>Turning gate {i + 1}</legend>
        <div className="recording-report__fields">
          <label>Approach<select value={approach.key} onChange={(e) => {
            const key = e.target.value as ApproachKey
            setRoutes(routes.map((route) => ({
              ...route, from_approach: route.from_approach === approach.key ? key : route.from_approach,
              to_approach: route.to_approach === approach.key ? key : route.to_approach,
            })))
            edit(setApproaches, replaceRow(approaches, i, (row) => ({ ...row, key })))
          }}>{approachKeys.filter((key) => key === approach.key || !approaches.some((row) => row.key === key)).map((key) => <option key={key}>{key}</option>)}</select></label>
          <label>Gate name<input maxLength={80} value={approach.label} onChange={(e) => edit(setApproaches, replaceRow(approaches, i, (row) => ({ ...row, label:e.target.value })))}/></label>
          <label>Direction into junction<select value={approach.enter_direction} onChange={(e) => {
            const enter_direction = e.target.value as Approach['enter_direction']
            edit(setApproaches, replaceRow(approaches, i, (row) => ({ ...row, enter_direction })))
          }}><option value="">Select direction</option><option value="negative_to_positive">Negative to positive</option><option value="positive_to_negative">Positive to negative</option></select></label>
        </div>
        {controls(position(approach.gate, `turning gate ${i + 1}`, (gate) => setApproaches(replaceRow(approaches, i, (row) => ({ ...row, gate })))))}
        <button type="button" className="review-studio__secondary" onClick={() => {
          setRoutes(routes.filter((route) => route.from_approach !== approach.key && route.to_approach !== approach.key))
          edit(setApproaches, approaches.filter((_, at) => at !== i))
        }}>Remove turning gate {i + 1}</button>
      </fieldset>)}
      <button type="button" className="review-studio__secondary" disabled={!availableApproach} onClick={() => {
        if (availableApproach) edit(setApproaches, [...approaches, {key: availableApproach, label: '', enter_direction: '', gate: newGate()}])
      }}>Add turning gate</button>
      {routes.map((route, i) => <fieldset className="recording-report__gate" key={route.id}>
        <legend>Turning route {i + 1}</legend>
        <div className="recording-report__fields">
          <label>Entry gate<select value={route.from_approach} onChange={(e) => edit(setRoutes, replaceRow(routes, i, (row) => ({...row, from_approach: e.target.value as ApproachKey})))}>{routePlaces}</select></label>
          <label>Exit gate<select value={route.to_approach} onChange={(e) => edit(setRoutes, replaceRow(routes, i, (row) => ({...row, to_approach: e.target.value as ApproachKey})))}>{routePlaces}</select></label>
          <label>Movement<select value={route.turn} onChange={(e) => edit(setRoutes, replaceRow(routes, i, (row) => ({...row, turn:e.target.value as Route['turn']})))}><option value="">Select movement</option>{turnKinds.map((turn) => <option key={turn}>{turn}</option>)}</select></label>
          <button type="button" className="review-studio__secondary" onClick={() => edit(setRoutes, routes.filter((_, at) => at !== i))}>Remove turning route {i + 1}</button>
        </div>
      </fieldset>)}
      {approaches.length >= 2 && <button type="button" className="review-studio__secondary" disabled={routes.length >= 12} onClick={() => edit(setRoutes, [...routes, {
        id: crypto.randomUUID(), from_approach: approaches[0]!.key, to_approach: approaches[1]!.key, turn: '',
      }])}>Add turning route</button>}
    </fieldset>
    <fieldset disabled={disabled}>
      <legend>Calibrated section speed</legend>
      {speeds.map((speed, i) => <fieldset className="recording-report__gate" key={speed.id}>
        <legend>Speed section {i + 1}</legend>
        <div className="recording-report__fields">
          <label>Section name<input maxLength={80} value={speed.name} onChange={(e) => edit(setSpeeds, replaceRow(speeds, i, (row) => ({ ...row, name:e.target.value })))}/></label>
          <label>Measured lane distance (m)<input type="number" min="0.01" max="10000" step="0.001" value={speed.distance} onChange={(e) => edit(setSpeeds, replaceRow(speeds, i, (row) => ({ ...row, distance:e.target.value })))}/></label>
          <label>Distance measurement reference<input maxLength={240} value={speed.reference} onChange={(e) => edit(setSpeeds, replaceRow(speeds, i, (row) => ({ ...row, reference:e.target.value })))}/></label>
        </div>
        {controls(position(speed.gate_a, `speed section ${i + 1} gate A`, (gate_a) => setSpeeds(replaceRow(speeds, i, (row) => ({ ...row, gate_a })))))}
        {controls(position(speed.gate_b, `speed section ${i + 1} gate B`, (gate_b) => setSpeeds(replaceRow(speeds, i, (row) => ({ ...row, gate_b })))))}
        <button type="button" className="review-studio__secondary" onClick={() => edit(setSpeeds, speeds.filter((_, at) => at !== i))}>Remove speed section {i + 1}</button>
      </fieldset>)}
      <button type="button" className="review-studio__secondary" disabled={speeds.length >= 8} onClick={() => edit(setSpeeds, [...speeds, {
        id: crypto.randomUUID(), name:'', gate_a:newGate(), gate_b:newGate(), distance:'', reference:'',
      }])}>Add speed section</button>
    </fieldset>
  </>
  const target = positions.find((item) => item.id === drawing?.id)
  const canMeasure = lines.length + routes.length + speeds.length > 0
  return <details className="recording-report__measurements">
    <summary>Set up video measurements</summary>
    <p>Draw on a fixed view with visible approaches. Direction signs refer to the oriented line from point A to B. For a line drawn left to right, positive is below the line.</p>
    {!loadVideo ? <button type="button" disabled={disabled} className="review-studio__secondary" onClick={() => setLoadVideo(true)}>Load reference video</button> :
      <>
        <div ref={frame} className="recording-report__frame" style={{aspectRatio: size ? `${size[0]} / ${size[1]}` : '16 / 9'}}>
          <video ref={video} controls playsInline muted preload="metadata" src={recordingUrl(run)}
            aria-label="Recording reference video"
            onLoadedMetadata={(e) => {
              const node = e.currentTarget
              if (node.videoWidth > 0 && node.videoHeight > 0) setSize([node.videoWidth, node.videoHeight])
            }}
            onLoadedData={(e) => setReady(e.currentTarget.paused)}
            onPlay={() => { setReady(false); setDrawing(null) }}
            onPause={(e) => setReady(e.currentTarget.readyState >= 2 && !e.currentTarget.seeking)}
            onSeeking={() => setReady(false)}
            onSeeked={(e) => setReady(e.currentTarget.paused && e.currentTarget.readyState >= 2)}
            onTimeUpdate={(e) => setCurrent(e.currentTarget.currentTime)}
            onError={() => { setVideoError(true); setReady(false) }}/>
          {size && <svg viewBox="0 0 1000 1000" preserveAspectRatio="none" aria-hidden="true" onPointerDown={editGate}
            className={drawing && ready && !disabled ? 'recording-report__overlay recording-report__overlay--drawing' : 'recording-report__overlay'}>
            {positions.map(({id,gate}) => {
              const {start, end} = gate
              const className = id === target?.id ? 'recording-report__gate-line--active' : 'recording-report__gate-line'
              return <g key={id} className={className}>
                {isPoint(start) && isPoint(end) && <line x1={start[0]*1000} y1={start[1]*1000} x2={end[0]*1000} y2={end[1]*1000} vectorEffect="non-scaling-stroke"/>}
                {isPoint(start) && <circle cx={start[0]*1000} cy={start[1]*1000} r="5" vectorEffect="non-scaling-stroke"/>}
                {isPoint(end) && <circle cx={end[0]*1000} cy={end[1]*1000} r="5" vectorEffect="non-scaling-stroke"/>}
              </g>
            })}
          </svg>}
        </div>
        <div className="recording-report__row">
          <label>Jump to elapsed seconds<input type="number" min="0" step="0.001" value={seek} onChange={(e) => setSeek(e.target.value)} /></label>
          <button type="button" className="review-studio__secondary" disabled={!size || disabled} onClick={seekFrame}>Seek video</button>
          <span>Playback {elapsed(Math.max(0, Math.round(current*1e6)))}</span>
        </div>
        {videoError && <p role="alert">The reference video did not load. You can enter endpoints using the coordinate fields.</p>}
        {target && <p role="status">{ready ? `Click point ${drawing?.endpoint === 'start' ? 'A' : 'B'} of ${target.label} on the paused frame.` : 'Wait for the reference frame to load.'} <button type="button" className="review-studio__secondary" onClick={() => setDrawing(null)}>Finish drawing</button></p>}
      </>}
    <p className="review-studio__subtle">Endpoint coordinates run from 0 to 1 across the video. Speed requires a measured lane distance and remains exploratory until checked against reference speeds.</p>
    {gateGroups}
    <label className="recording-report__check"><input type="checkbox" checked={confirmed} disabled={disabled || !canMeasure} onChange={(e) => setConfirmedScope(e.target.checked ? scopeKey : '')} />
      I checked that the configured paths are visible in the selected recording range.
    </label>
    {error && <p className="review-studio__feedback review-studio__feedback--error" role="alert">{error}</p>}
    <button type="button" disabled={disabled || !confirmed} onClick={() => {
      try {
        const value = measurementConfig(lines, approaches, routes, speeds)
        setError('')
        onMeasure(value)
      } catch (problem) { setError(problem instanceof Error ? problem.message : 'Check the measurement settings.') }
    }}>Calculate measurements and export</button>
  </details>
}

const fileLabels: Record<string, string> = {'report.pdf': 'Download PDF', 'study.xlsx': 'Download Excel', 'recording_summary.csv': 'Download summary CSV', 'tracks.csv': 'Download track CSV', 'recording_tracks.csv': 'Download track CSV', 'measurement_classes.csv': 'Download measurement class CSV'}

function MeasurementResults({value}: {value: Metrics}) {
  function section(rows: Movement[], label:string) {
    return rows.length > 0 && <div><h4>{label}</h4><ul>{rows.map((item) => <li key={JSON.stringify([item.line_or_route,item.direction])}>
      {item.line_or_route} · {item.direction}: {item.count === null ? 'No covered observation' : formatNumber(item.count)}
      {item.status === 'partial_observation' && ' · partial coverage'}
    </li>)}</ul></div>
  }
  function kmh(speed: number | null) { return speed === null ? '—' : speed.toFixed(1) + ' km/h' }
  return <details className="recording-report__results" open>
    <summary>Recorded measurements</summary>
    {section(value.passages, 'Directional passages')}
    {section(value.turns, 'Turning movements')}
    {value.speeds.length > 0 && <div><h4>Exploratory section speed</h4><ul>{value.speeds.map((item) => <li key={JSON.stringify([item.line_or_route,item.direction])}>
      {item.line_or_route} · {item.direction === 'a_to_b' ? 'A to B' : 'B to A'}: {formatNumber(item.n)} samples
      {item.n > 0 && ` · mean ${kmh(item.mean_kmh)} · P85 ${kmh(item.p85_kmh)}`}
    </li>)}</ul></div>}
  </details>
}

function SnapshotDigest({digest, label}: {digest: string; label: string}) {
  return <p className="review-studio__subtle">{label} <code title={digest}>{digest.slice(0, 12)}</code></p>
}

function RecordingFactsSummary({preview}: {preview: Preview}) {
  const {summary, scope} = preview
  return <>
    <p>{elapsed(scope.start_us)} – {elapsed(scope.end_us)} elapsed{scope.partial ? ' · partial analysis' : ''}</p>
    <SnapshotDigest label="Observed snapshot" digest={preview.observed_facts_sha256} />
    {canPinResults(preview) && <SnapshotDigest label="Results snapshot" digest={preview.results_sha256} />}
    {summary.observed_frames === 0 ? <p>Track counts are unavailable. No analyzed frames fall in this range.</p> : <>
      <dl className="recording-report__metrics">
        <div><dt>Tracks in range</dt><dd>{formatNumber(summary.selected_tracks)} of {formatNumber(summary.total_tracks)}</dd></div>
        <div><dt>Motor-vehicle-labeled tracks</dt><dd>{formatNumber(summary.motor_vehicle_tracks)}</dd></div>
        <div><dt>Operator-assigned study classes</dt><dd>{formatNumber(summary.operator_assigned_tracks)}</dd></div>
        <div><dt>Analyzed frames in range</dt><dd>{formatNumber(summary.observed_frames)} of {formatNumber(summary.accepted_frames)}</dd></div>
      </dl>
      {summary.study_classes && <dl className="recording-report__metrics" aria-label="Current operator study classes">
        {studyClasses.map((code) => <div key={code}><dt>{code}</dt><dd>{formatNumber(summary.study_classes![code])}</dd></div>)}
      </dl>}
      <p className="review-studio__subtle">{formatNumber(summary.unresolved_reviews)} unresolved reviews · {formatNumber(summary.unreviewed_tracks)} unreviewed tracks
        {summary.carry_in_tracks > 0 ? ` · ${formatNumber(summary.carry_in_tracks)} tracks with observations starting before the range` : ''}.</p>
      {summary.motor_vehicle_tracks > 0 && <p className="review-studio__subtle">
        {Object.entries(vehicleLabels).filter(([key]) => (summary.detector_labels[key] ?? 0) > 0)
          .map(([key, label]) => label + ' ' + formatNumber(summary.detector_labels[key]!)).join(' · ')}
      </p>}
    </>}
  </>
}

function AutomaticClassificationPilot({value}: {value: AutomaticClassification}) {
  return <section aria-labelledby="recording-automatic-classification">
    <h3 id="recording-automatic-classification">Automatic classification (pilot)</h3>
    {value.state !== 'exploratory' ? <p>{value.state === 'unavailable' ? 'Automatic class results are unavailable for this recording.'
      : 'The automatic class results could not be verified.'}</p> : <>
      <p>Exploratory predictions for motor-vehicle-labeled tracks. Field validation is pending.</p>
      <p className="review-studio__subtle">Model <code style={{overflowWrap: 'anywhere'}}>{value.model_id}</code></p>
      {value.policy_id && <p className="review-studio__subtle">
        Policy <code style={{overflowWrap: 'anywhere'}}>{value.policy_id}</code>
      </p>}
      <dl className="recording-report__metrics" aria-label="Automatic pilot class counts">
        {value.classes.map(({name, count}) => <div key={name}><dt>{name}</dt><dd>{formatNumber(count)}</dd></div>)}
      </dl>
      <p className="review-studio__subtle">UNKNOWN counts tracks without an automatic class.</p>
    </>}
  </section>
}

export function RecordingResultsPanel({runId, onOpenReports}: {runId: string; onOpenReports(pin: RecordingExportPin): void}) {
  const [preview, setPreview] = useState<Preview | null>(null)
  const [error, setError] = useState('')
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    const abort = new AbortController()
    void requestPreview(runId, wholeRange, abort.signal).then((value) => {
      if (!abort.signal.aborted) setPreview(value)
    }).catch((problem: unknown) => {
      if (!abort.signal.aborted) setError(errorMessage(problem, 'Recording results could not be loaded.'))
    })
    return () => abort.abort()
  }, [runId, attempt])

  return <>
    {error ? <p role="alert">{error} <button type="button" className="review-studio__secondary" onClick={() => { setError(''); setAttempt((value) => value + 1) }}>Retry results</button></p>
      : preview ? <>
        <p className="recording-report__source">{preview.source_label}</p>
        <RecordingFactsSummary preview={preview} />
        {preview.automatic_classification && <AutomaticClassificationPilot value={preview.automatic_classification} />}
        {canPinResults(preview) ? <button type="button" onClick={() => onOpenReports({runId, factsSha256: preview.facts_sha256, resultsSha256: preview.results_sha256})}>
          Export these results
        </button> : <p>Refresh these results to verify the export snapshot.{' '}
          <button type="button" className="review-studio__secondary" onClick={() => { setPreview(null); setAttempt((value) => value + 1) }}>Refresh recording results</button>
        </p>}
        <p className="review-studio__subtle">Passage counts require configured counting lines. Set up video measurements in Reports.</p>
      </> : <p role="status">Loading recording results…</p>}
  </>
}

export function RecordingReportPanel({run, pinnedResults, onReleasePin, onOpenReview}: {
  run: FileRun; pinnedResults: RecordingExportPin | null; onReleasePin(): void; onOpenReview(): void
}) {
  const base = recordingReportPath(run.run_id)
  const storageKey = `al-ain-recording-report-pending-${run.run_id}`
  const [preview, setPreview] = useState<Preview | null>(null)
  const [trim, setTrim] = useState(false)
  const [start, setStart] = useState('')
  const [end, setEnd] = useState('')
  const [range, setRange] = useState<Range>(wholeRange)
  const [previewAttempt, setPreviewAttempt] = useState(0)
  const [previewBusy, setPreviewBusy] = useState(true)
  const [previewError, setPreviewError] = useState('')
  const [staleDigest, setStaleDigest] = useState<string | null>(null)
  const [error, setError] = useState('')
  const [jobs, setJobs] = useState<Job[]>([])
  const [pending, setPending] = useState<Intent | null>(() => readIntent(storageKey))
  const [submitting, setSubmitting] = useState(false)
  const [pollAttempt, setPollAttempt] = useState(0)
  const [pollError, setPollError] = useState('')
  const currentWrite = useRef<AbortController | null>(null)
  const mounted = useRef(false)

  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false; currentWrite.current?.abort() }
  }, [])

  function updateJob(job: Job) {
    if (reportSnapshotChanged(job.error) && job.expected_results_sha256) setStaleDigest(job.expected_results_sha256)
    setJobs((previous) => [job, ...previous.filter((entry) => entry.job_id !== job.job_id)])
  }

  useEffect(() => {
    const abort = new AbortController()
    setPreviewBusy(true)
    setPreviewError('')
    void requestPreview(run.run_id, range, abort.signal)
      .then((value) => {
        if (abort.signal.aborted) return
        setPreview(value)
        setJobs((previous) => {
          const updates = new Map(value.jobs.map((job) => [job.job_id, job]))
          for (const job of previous) {
            const received = updates.get(job.job_id)
            if (!received || (!active(job) && active(received))) updates.set(job.job_id, job)
          }
          return [...updates.values()]
        })
      })
      .catch((problem: unknown) => {
        if (!abort.signal.aborted) setPreviewError(errorMessage(problem, 'The report preview did not load.'))
      })
      .finally(() => { if (!abort.signal.aborted) setPreviewBusy(false) })
    return () => abort.abort()
  }, [previewAttempt, range, run.run_id])

  const activeJob = jobs.find(active)
  const openId = submitting ? '' : activeJob?.job_id ?? pending?.operation_id ?? ''
  const activeResults = activeJob?.expected_results_sha256 ?? undefined
  useEffect(() => {
    if (!openId) return
    const controller = new AbortController()
    let timer = 0
    async function poll() {
      try {
        const job = await requestPrototypeJson(`${base}/jobs/${openId}`, {signal: controller.signal}, (value) => {
          requireValue(isObject(value))
          return decodeJob(value.job, run.run_id, openId, pending?.operation_id === openId ? pending : undefined, activeResults)
        })
        if (controller.signal.aborted) return
        setPollError('')
        updateJob(job)
        if (pending?.operation_id === openId) {
          rememberIntent(storageKey, null)
          setPending(null)
        }
        if (active(job)) timer = window.setTimeout(() => { void poll() }, 1250)
      } catch (problem) {
        if (controller.signal.aborted) return
        if (problem instanceof PrototypeApiError && problem.code === 'recording_report_job_not_found' && pending?.operation_id === openId) {
          setPollError('No saved job was found for this request. Retry the same request to preserve its snapshot.')
          return
        }
        setPollError(errorMessage(problem, 'The latest job status could not be confirmed.'))
      }
    }
    timer = window.setTimeout(() => { void poll() }, 900)
    return () => { controller.abort(); window.clearTimeout(timer) }
  }, [activeResults, base, openId, pending, pollAttempt, run.run_id, storageKey])

  const chosenStart = parseSeconds(start), chosenEnd = parseSeconds(end)
  const validTrim = chosenStart !== null && chosenEnd !== null && chosenStart < chosenEnd
  const chosenRange: Range | null = !trim ? wholeRange : validTrim ? {start_us: chosenStart, end_us: chosenEnd} : null
  const matchesPreview = preview && chosenRange && inRange(chosenRange, preview.scope) && !previewBusy && !previewError
  const snapshotChanged = Boolean(matchesPreview && (staleDigest !== null && preview.results_sha256 === staleDigest
    || pinnedResults && (preview.results_sha256 !== pinnedResults.resultsSha256 || preview.facts_sha256 !== pinnedResults.factsSha256)))
  const verifiedPreview = matchesPreview && !snapshotChanged && canPinResults(preview) ? preview : null
  const savedReport = verifiedPreview && jobs.find((job) => job.state === 'completed' && job.measurement === null
    && job.results_sha256 === verifiedPreview.results_sha256)
  const busy = submitting || jobs.some(active)
  const canExport = Boolean(verifiedPreview && !busy && pending === null)

  function refreshPreview() {
    onReleasePin()
    setStaleDigest(null)
    setPreviewBusy(true)
    setError('')
    setPreviewAttempt((value) => value + 1)
  }

  async function submit(intent: Intent) {
    if (currentWrite.current) return
    const controller = new AbortController()
    currentWrite.current = controller
    rememberIntent(storageKey, intent)
    setPending(intent)
    setSubmitting(true)
    setError('')
    setPollError('')
    try {
      const job = await requestPrototypeJson(`${base}/jobs`, {method:'POST', body:intent, signal:controller.signal}, (value) => {
        requireValue(isObject(value))
        return decodeJob(value.job, run.run_id, intent.operation_id, intent)
      })
      if (controller.signal.aborted || !mounted.current) return
      updateJob(job)
      rememberIntent(storageKey, null)
      setPending(null)
    } catch (problem) {
      if (controller.signal.aborted || !mounted.current) return
      if (problem instanceof PrototypeApiError && problem.writeOutcome !== 'unknown') {
        if (reportSnapshotChanged(problem.code)) setStaleDigest(intent.expected_results_sha256 ?? null)
        rememberIntent(storageKey, null)
        setPending(null)
        setError(errorMessage(problem, 'The report request was rejected. Check the selected range and measurement settings.'))
      } else {
        setError('The report request could not be confirmed. Check the saved status or retry the same request.')
      }
    } finally {
      currentWrite.current = null
      if (!controller.signal.aborted && mounted.current) setSubmitting(false)
    }
  }

  function generate(measurements: Measurements | null) {
    if (canExport && chosenRange && verifiedPreview) void submit({
      ...chosenRange, operation_id: crypto.randomUUID(), facts_mode: verifiedPreview.facts_mode,
      expected_facts_sha256: verifiedPreview.facts_sha256, expected_results_sha256: verifiedPreview.results_sha256, measurements,
    })
  }

  function canRefresh(job: Job) {
    return canExport && job.state === 'completed' && job.measurement !== null && preview !== null
      && job.start_us === preview.scope.start_us && job.end_us === preview.scope.end_us
  }

  function previewJobRange(job: Job) {
    if (job.start_us === null || job.end_us === null) return
    setTrim(true)
    setStart(secondsText(job.start_us))
    setEnd(secondsText(job.end_us))
    setRange({start_us:job.start_us,end_us:job.end_us})
  }

  function refreshClasses(job: Job) {
    if (canRefresh(job) && chosenRange && verifiedPreview) void submit({
      ...chosenRange, operation_id: crypto.randomUUID(), facts_mode: verifiedPreview.facts_mode, expected_facts_sha256: verifiedPreview.facts_sha256,
      expected_results_sha256: verifiedPreview.results_sha256, measurements: null, source_job_id: job.job_id,
    })
  }

  return <section className="review-studio__section recording-report" aria-labelledby="recording-report-title">
    <div className="review-studio__section-heading"><h2 id="recording-report-title">Recording analysis report</h2></div>
    {preview?.source_label && <p className="recording-report__source">{preview.source_label}</p>}
    <fieldset disabled={busy || pending !== null || pinnedResults !== null} className="recording-report__range">
      <legend>Report range</legend>
      <label className="recording-report__check"><input type="checkbox" checked={trim} onChange={(e) => {
        setTrim(e.target.checked)
        if (e.target.checked && preview) { setStart(secondsText(preview.scope.start_us)); setEnd(secondsText(preview.scope.end_us)) }
        if (!e.target.checked) setRange(wholeRange)
      }} /> Use a custom elapsed range</label>
      {trim && <div className="recording-report__row">
        <label>Start (seconds)<input type="number" min="0" step="0.000001" value={start} onChange={(e) => setStart(e.target.value)}/></label>
        <label>End, exclusive (seconds)<input type="number" min="0" step="0.000001" value={end} onChange={(e) => setEnd(e.target.value)}/></label>
        <button type="button" className="review-studio__secondary" disabled={!validTrim || previewBusy} onClick={() => { if (chosenRange) setRange(chosenRange) }}>Preview range</button>
      </div>}
    </fieldset>
    {previewBusy && <p role="status">Loading report preview…</p>}
    {previewError && <p role="alert">{previewError} <button type="button" className="review-studio__secondary" onClick={() => setPreviewAttempt((n) => n + 1)}>Retry preview</button></p>}
    {!previewBusy && !previewError && !matchesPreview && <p role="status">Preview the current range before exporting.</p>}
    {snapshotChanged && <div className="review-studio__feedback review-studio__feedback--error">
      <p role="alert">The results for this export changed. Refresh the preview and review the new snapshot before exporting.</p>
      <button type="button" className="review-studio__secondary" disabled={busy || pending !== null} onClick={refreshPreview}>Refresh report preview</button>
    </div>}
    {matchesPreview && !snapshotChanged && <>
      {pinnedResults && <p role="status">Pinned to the snapshot opened from Results.{' '}
        <button type="button" className="review-studio__secondary" disabled={busy || pending !== null} onClick={refreshPreview}>Choose another range</button>
      </p>}
      <RecordingFactsSummary preview={preview} />
      {preview.automatic_classification && <AutomaticClassificationPilot value={preview.automatic_classification} />}
      {!verifiedPreview && <p role="alert">Refresh the preview to verify the export snapshot.{' '}
        <button type="button" className="review-studio__secondary" disabled={busy || pending !== null} onClick={refreshPreview}>Refresh report preview</button>
      </p>}
    </>}
    {savedReport && <p><a href={`#recording-report-job-${savedReport.job_id}`}>Go to matching saved report</a></p>}
    <button type="button" disabled={!canExport} onClick={() => generate(null)}>Generate PDF, Excel and CSV</button>
    <MeasurementEditor run={run} scopeKey={matchesPreview && preview ? `${preview.scope.start_us}:${preview.scope.end_us}` : ''} disabled={!canExport} onMeasure={generate}/>
    {submitting && <p role="status">Submitting report job…</p>}
    {error && <p className="review-studio__feedback review-studio__feedback--error" role="alert">{error}</p>}
    {pollError && <p role="alert">{pollError}</p>}
    {pending && !submitting && <div className="recording-report__row">
      <button type="button" className="review-studio__secondary" onClick={() => setPollAttempt((n) => n + 1)}>Check saved request</button>
      <button type="button" className="review-studio__secondary" onClick={() => void submit(pending)}>Retry same request</button>
    </div>}
    {pollError && !pending && <button type="button" className="review-studio__secondary" onClick={() => setPollAttempt((n) => n + 1)}>Retry job status</button>}
    {jobs.length > 0 && <div className="recording-report__jobs">
      <h3>Recording report downloads</h3>
      <ul>{jobs.map((job) => <li key={job.job_id} id={`recording-report-job-${job.job_id}`}>
        <p role={active(job) ? 'status' : undefined}><strong>{job.state === 'completed' ? 'Report ready' : job.state === 'failed' ? 'Report failed' : job.state === 'interrupted' ? 'Report interrupted' : job.state === 'queued' ? 'Report queued' : job.stage === 'replay_trajectories' ? 'Calculating measurements' : 'Generating report'}</strong>
          {' · '}{job.start_us === null || job.end_us === null ? 'Entire analyzed recording' : `${elapsed(job.start_us)} – ${elapsed(job.end_us)}`}{job.summary ? ` · ${formatNumber(job.summary.selected_tracks)} tracks` : ''}</p>
        {(job.state === 'failed' || job.state === 'interrupted') && <p role="alert">{job.error && failureMessages[job.error] || 'The report could not be generated. Review the settings and try again.'}</p>}
        {reportSnapshotChanged(job.error) && verifiedPreview && <button type="button" className="review-studio__secondary" disabled={busy || pending !== null} onClick={refreshPreview}>Refresh report preview</button>}
        {job.measurement && <MeasurementResults value={job.measurement}/>}
        {job.state === 'completed' && job.summary?.study_classes && <p className="review-studio__subtle">
          Saved study classes · {studyClasses.map((code) => `${code} ${formatNumber(job.summary!.study_classes![code])}`).join(' · ')}
        </p>}
        {job.state === 'completed' && job.observed_facts_sha256 && <SnapshotDigest label="Observed snapshot" digest={job.observed_facts_sha256} />}
        {job.state === 'completed' && job.results_sha256 && <SnapshotDigest label="Results snapshot" digest={job.results_sha256} />}
        {job.files.length > 0 && <>
          <div className="recording-report__download-links">{job.files.filter((name) => fileLabels[name]).map((name) => <a key={name} href={`${base}/jobs/${job.job_id}/files/${encodeURIComponent(name)}`}>{fileLabels[name]}</a>)}
            <button type="button" className="review-studio__secondary" onClick={onOpenReview}>Open in Review</button>
            {job.measurement && <>{matchesPreview && (job.start_us !== preview.scope.start_us || job.end_us !== preview.scope.end_us)
              ? <button type="button" className="review-studio__secondary" disabled={!canExport} onClick={() => previewJobRange(job)}>
                Preview this report’s range
              </button>
              : <button type="button" className="review-studio__secondary" disabled={!canRefresh(job)}
                aria-label={`Regenerate with latest classes for report ${job.job_id.slice(0, 8)}`} onClick={() => refreshClasses(job)}>
                Regenerate with latest classes
              </button>}</>}
          </div>
          {job.files.some((name) => !fileLabels[name]) && <details><summary>Additional files and provenance</summary><ul>{job.files.filter((name) => !fileLabels[name]).map((name) =>
            <li key={name}><a href={`${base}/jobs/${job.job_id}/files/${encodeURIComponent(name)}`}>{name}</a></li>)}</ul></details>}
        </>}
      </li>)}</ul>
    </div>}
  </section>
}
