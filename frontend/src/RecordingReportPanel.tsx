import { useEffect, useId, useRef, useState } from 'react'
import type { CSSProperties, PointerEvent, ReactNode } from 'react'
import { isObject, isUuid, PrototypeApiError, requestPrototypeJson } from './prototypeApi'
import type { FileRun } from './prototypeApi'
import { recordingUrl } from './reviewStudioApi'
import { ShortHash } from './ui/CopyButton'
import { Icon, VehicleIcon } from './ui/icons'
import type { StatusState } from './ui/icons'
import { StatusChip } from './ui/StatusChip'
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
type ClassificationProcessing = {frames: number; recoveryFrames: number; milliseconds: number}
type AutomaticClassification = {state: 'unavailable' | 'unverified'} | {
  state: 'exploratory'; model_id: string; policy_id?: string; classes: Array<{name: AutomaticClass; count: number}>
  processing?: ClassificationProcessing
}
interface ReportingSchemeCode { code: string; label: string; count: number }
interface AwaitingClientDefinition { captureClass: string; name: string; count: number; questionId: string; question: string }
interface ReportingScheme {
  scheme: string; name: string; status: string
  codes: ReportingSchemeCode[]; awaitingDefinition: AwaitingClientDefinition[]; noCaptureClass: number
}
interface ReportingSchemes { state: 'available'; taxonomyVersion: string; taxonomySha256: string; total: number; schemes: ReportingScheme[] }
interface RejectedReportingSchemes { state: 'rejected' }
interface ReportingSchemesSource { value: unknown; automatic: AutomaticClassification | null; motorVehicleTracks: number }
interface ClientClassListEstimatesProperties { value: ReportingSchemes | RejectedReportingSchemes }
type Preview = {
  source_label: string; facts_mode: typeof observedFactsMode; facts_sha256: string; observed_facts_sha256: string; results_sha256: string | null
  scope: Scope; summary: Summary & {observed_frames: number}; jobs: Job[]; automatic_classification: AutomaticClassification | null
  reporting_schemes: ReportingSchemes | RejectedReportingSchemes | null
}
type Position = { id: string; label: string; gate: GateDraft; setPoint(endpoint: keyof DraftGate, point: DraftPoint): void }

const wholeRange: Range = { start_us: null, end_us: null }
const observedFactsMode = 'observed_v1'
const revisedMatchingPolicy = 'uvh26_revised_matching_v1'
const studyClasses = ['LV', 'MV', 'HV', 'MC'] as const
type StudyClass = typeof studyClasses[number]
const automaticClasses = [...studyClasses, 'UNKNOWN'] as const
type AutomaticClass = typeof automaticClasses[number]
const vehicleLabels: Record<string, string> = {car:'Car', truck:'Truck', bus:'Bus', motorcycle:'Motorcycle'}
const vehiclePlurals: Record<string, string> = {car:'Cars', truck:'Trucks', bus:'Buses', motorcycle:'Motorcycles'}
const classNames: Record<AutomaticClass, string> = {LV:'Light vehicle', MV:'Medium vehicle', HV:'Heavy vehicle', MC:'Motorcycle', UNKNOWN:'No class'}
const active = (job: Job) => job.state === 'queued' || job.state === 'running'
const jobState = (job: Job): StatusState => job.state === 'completed' ? 'ok' : job.state === 'failed' ? 'critical' : job.state === 'interrupted' ? 'warning' : 'off'
const inRange = (range: Range, scope: Scope) => range.start_us === null && range.end_us === null
  ? scope.whole : range.start_us === scope.start_us && range.end_us === scope.end_us
const formatNumber = (value: number) => value.toLocaleString('en')
const percent = (part: number, whole: number) => whole > 0 ? Math.round(part / whole * 100) : 0
const fill = (part: number, whole: number) => ({'--ns-fill': whole > 0 ? Math.min(1, part / whole) : 0}) as CSSProperties
const newGate = (): GateDraft => ({ id: crypto.randomUUID(), start: [null, null], end: [null, null] })
const isPoint = (value: DraftPoint): value is Point => value[0] !== null && value[1] !== null
const isDigest = (value: unknown): value is string => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value)
const isFilledText = (value: unknown): value is string => typeof value === 'string' && value.trim().length > 0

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
  let processing: ClassificationProcessing | undefined
  if (value.policy_id === 'uvh26_query_aware_v1' || value.policy_id === revisedMatchingPolicy) {
    if (!isObject(value.processing)) return unverified
    const {first_frames, recovery_frames, first_ms, recovery_ms} = value.processing
    if (typeof first_frames !== 'number' || typeof recovery_frames !== 'number'
        || typeof first_ms !== 'number' || typeof recovery_ms !== 'number'
        || ![first_frames, recovery_frames, first_ms, recovery_ms].every((part) => Number.isSafeInteger(part) && part >= 0)
        || !Number.isSafeInteger(first_ms + recovery_ms)
        || first_frames + recovery_frames > summary.observed_frames) return unverified
    processing = {frames: first_frames + recovery_frames, recoveryFrames: recovery_frames,
      milliseconds: first_ms + recovery_ms}
  }
  return {state: 'exploratory', model_id: value.model_id, classes,
    ...(typeof value.policy_id === 'string' ? {policy_id: value.policy_id} : {}), ...(processing ? {processing} : {})}
}

function readReportingSchemes({value, automatic, motorVehicleTracks}: ReportingSchemesSource): ReportingSchemes {
  requireValue(automatic?.state === 'exploratory' && isObject(value) && Object.keys(value).length === 4
    && isFilledText(value.taxonomy_version) && isDigest(value.taxonomy_sha256) && Array.isArray(value.schemes)
    && value.schemes.length > 0)
  const total = count(value.total)
  requireValue(total === motorVehicleTracks)
  const schemes = value.schemes.map((scheme: unknown): ReportingScheme => {
    requireValue(isObject(scheme) && isFilledText(scheme.scheme) && isFilledText(scheme.name)
      && isFilledText(scheme.status) && Array.isArray(scheme.columns))
    const codes: ReportingSchemeCode[] = []
    const awaitingDefinition: AwaitingClientDefinition[] = []
    let noCaptureClass: number | null = null
    for (const column of scheme.columns as unknown[]) {
      requireValue(isObject(column) && isFilledText(column.label) && noCaptureClass === null)
      const amount = count(column.count)
      if (column.kind === 'code') {
        requireValue(isFilledText(column.code) && awaitingDefinition.length === 0)
        codes.push({code: column.code, label: column.label, count: amount})
      } else if (column.kind === 'awaiting_definition') {
        requireValue(isFilledText(column.code) && isFilledText(column.question_id) && isFilledText(column.question))
        awaitingDefinition.push({captureClass: column.code, name: column.label, count: amount,
          questionId: column.question_id, question: column.question})
      } else {
        requireValue(column.kind === 'no_capture_class' && column.code === null)
        noCaptureClass = amount
      }
    }
    requireValue(noCaptureClass !== null && codes.length > 0
      && new Set(codes.map((row) => row.code)).size === codes.length
      && new Set(awaitingDefinition.map((row) => row.captureClass)).size === awaitingDefinition.length
      && [...codes, ...awaitingDefinition].reduce((sum, row) => sum + row.count, noCaptureClass) === total)
    return {scheme: scheme.scheme, name: scheme.name, status: scheme.status, codes, awaitingDefinition, noCaptureClass}
  })
  requireValue(new Set(schemes.map((scheme) => scheme.scheme)).size === schemes.length)
  return {state: 'available', taxonomyVersion: value.taxonomy_version, taxonomySha256: value.taxonomy_sha256, total, schemes}
}

function decodeReportingSchemes(source: ReportingSchemesSource): ReportingSchemes | RejectedReportingSchemes | null {
  if (source.value === undefined) return null
  try {
    return readReportingSchemes(source)
  } catch {
    return {state: 'rejected'}
  }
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
  const automatic = decodeAutomaticClassification(value.automatic_classification, value.observed_facts_sha256, summary, scope)
  return { source_label: value.source_label, facts_mode: value.facts_mode, facts_sha256: value.facts_sha256,
    observed_facts_sha256: value.observed_facts_sha256, results_sha256: value.results_sha256 ?? null,
    scope, summary: {...summary, observed_frames: summary.observed_frames},
    jobs: value.jobs.map((job) => decodeJob(job, runId)),
    automatic_classification: automatic,
    reporting_schemes: decodeReportingSchemes({value: value.reporting_schemes, automatic,
      motorVehicleTracks: summary.motor_vehicle_tracks}) }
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
        <button type="button" className="ns-btn--danger-quiet ns-btn--sm" onClick={() => edit(setLines, lines.filter((_, at) => at !== i))}>Remove counting line {i + 1}</button>
      </fieldset>)}
      <button type="button" className="review-studio__secondary" disabled={lines.length >= 8} onClick={() => edit(setLines, [...lines, {name:'',positive_label:'',negative_label:'',gate:newGate()}])}><Icon name="plus" size={16}/>Add counting line</button>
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
        <button type="button" className="ns-btn--danger-quiet ns-btn--sm" onClick={() => {
          setRoutes(routes.filter((route) => route.from_approach !== approach.key && route.to_approach !== approach.key))
          edit(setApproaches, approaches.filter((_, at) => at !== i))
        }}>Remove turning gate {i + 1}</button>
      </fieldset>)}
      <button type="button" className="review-studio__secondary" disabled={!availableApproach} onClick={() => {
        if (availableApproach) edit(setApproaches, [...approaches, {key: availableApproach, label: '', enter_direction: '', gate: newGate()}])
      }}><Icon name="plus" size={16}/>Add turning gate</button>
      {routes.map((route, i) => <fieldset className="recording-report__gate" key={route.id}>
        <legend>Turning route {i + 1}</legend>
        <div className="recording-report__fields">
          <label>Entry gate<select value={route.from_approach} onChange={(e) => edit(setRoutes, replaceRow(routes, i, (row) => ({...row, from_approach: e.target.value as ApproachKey})))}>{routePlaces}</select></label>
          <label>Exit gate<select value={route.to_approach} onChange={(e) => edit(setRoutes, replaceRow(routes, i, (row) => ({...row, to_approach: e.target.value as ApproachKey})))}>{routePlaces}</select></label>
          <label>Movement<select value={route.turn} onChange={(e) => edit(setRoutes, replaceRow(routes, i, (row) => ({...row, turn:e.target.value as Route['turn']})))}><option value="">Select movement</option>{turnKinds.map((turn) => <option key={turn}>{turn}</option>)}</select></label>
          <button type="button" className="ns-btn--danger-quiet ns-btn--sm" onClick={() => edit(setRoutes, routes.filter((_, at) => at !== i))}>Remove turning route {i + 1}</button>
        </div>
      </fieldset>)}
      {approaches.length >= 2 && <button type="button" className="review-studio__secondary" disabled={routes.length >= 12} onClick={() => edit(setRoutes, [...routes, {
        id: crypto.randomUUID(), from_approach: approaches[0]!.key, to_approach: approaches[1]!.key, turn: '',
      }])}><Icon name="plus" size={16}/>Add turning route</button>}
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
        <button type="button" className="ns-btn--danger-quiet ns-btn--sm" onClick={() => edit(setSpeeds, speeds.filter((_, at) => at !== i))}>Remove speed section {i + 1}</button>
      </fieldset>)}
      <button type="button" className="review-studio__secondary" disabled={speeds.length >= 8} onClick={() => edit(setSpeeds, [...speeds, {
        id: crypto.randomUUID(), name:'', gate_a:newGate(), gate_b:newGate(), distance:'', reference:'',
      }])}><Icon name="plus" size={16}/>Add speed section</button>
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
    <button type="button" className="ns-btn--primary" disabled={disabled || !confirmed} onClick={() => {
      try {
        const value = measurementConfig(lines, approaches, routes, speeds)
        setError('')
        onMeasure(value)
      } catch (problem) { setError(problem instanceof Error ? problem.message : 'Check the measurement settings.') }
    }}>Calculate measurements and export</button>
  </details>
}

const fileLabels: Record<string, string> = {'report.pdf': 'Download PDF', 'study.xlsx': 'Download Excel', 'recording_summary.csv': 'Download summary CSV', 'tracks.csv': 'Download track CSV', 'recording_tracks.csv': 'Download track CSV', 'measurement_classes.csv': 'Download measurement class CSV', 'line_counts_by_minute.csv': 'Download per-minute count CSV', 'minute_coverage.csv': 'Download minute coverage CSV', 'automatic_reporting_classes.csv': 'Download client class estimate CSV'}

function MeasurementResults({value}: {value: Metrics}) {
  function section(rows: Movement[], label:string) {
    return rows.length > 0 && <div className="recording-report__table-wrap"><table className="recording-report__table">
      <caption>{label}</caption>
      <thead><tr><th scope="col">Line or route</th><th scope="col">Direction</th><th scope="col" className="recording-report__num">Count</th><th scope="col">Coverage</th></tr></thead>
      <tbody>{rows.map((item) => <tr key={JSON.stringify([item.line_or_route,item.direction])}>
        <th scope="row">{item.line_or_route}</th><td>{item.direction}</td>
        <td className="recording-report__num">{item.count === null ? 'No covered observation' : formatNumber(item.count)}</td>
        <td>{item.status === 'partial_observation' ? <StatusChip state="warning" label="Partial coverage"/>
          : item.status === 'no_observation' ? <StatusChip state="off" label="No observation"/> : <StatusChip state="ok" label="Observed"/>}</td>
      </tr>)}</tbody>
    </table></div>
  }
  function kmh(speed: number | null) { return speed === null ? '—' : speed.toFixed(1) + ' km/h' }
  return <details className="recording-report__results" open>
    <summary>Recorded measurements</summary>
    {section(value.passages, 'Directional passages')}
    {section(value.turns, 'Turning movements')}
    {value.speeds.length > 0 && <div className="recording-report__table-wrap"><table className="recording-report__table">
      <caption>Exploratory section speed</caption>
      <thead><tr><th scope="col">Section</th><th scope="col">Direction</th><th scope="col" className="recording-report__num">Samples</th>
        <th scope="col" className="recording-report__num">Mean</th><th scope="col" className="recording-report__num">P85</th></tr></thead>
      <tbody>{value.speeds.map((item) => <tr key={JSON.stringify([item.line_or_route,item.direction])}>
        <th scope="row">{item.line_or_route}</th><td>{item.direction === 'a_to_b' ? 'A to B' : 'B to A'}</td>
        <td className="recording-report__num">{formatNumber(item.n)}</td>
        <td className="recording-report__num">{item.n > 0 ? kmh(item.mean_kmh) : '—'}</td>
        <td className="recording-report__num">{item.n > 0 ? kmh(item.p85_kmh) : '—'}</td>
      </tr>)}</tbody>
    </table></div>}
  </details>
}

function SnapshotDigest({digest, label}: {digest: string; label: string}) {
  return <p className="recording-report__digest"><span>{label}</span> <ShortHash value={digest} label={label.toLowerCase()} chars={12}/></p>
}

type BarRow = {key: string; label: ReactNode; text: string; value: number; icon?: ReactNode}
/** Single-series horizontal bars: zero baseline, direct value labels, hover detail. */
function BarRows({rows, total, unit, hatched = false, label}: {rows: BarRow[]; total: number; unit: string; hatched?: boolean; label: string}) {
  const max = Math.max(1, ...rows.map((row) => row.value))
  return <ul className="recording-results__bars" aria-label={label}>
    {rows.map((row) => <li key={row.key} className="recording-results__bar-row">
      <span className="recording-results__bar-label">{row.icon}{row.label}</span>
      <span className="recording-results__bar-track" aria-hidden="true"
        data-tip={`${row.text}: ${formatNumber(row.value)} of ${formatNumber(total)} ${unit} (${percent(row.value, total)}%)`}>
        <span className={'recording-results__bar' + (hatched ? ' ns-hatch' : '') + (row.value === 0 ? ' recording-results__bar--zero' : '')}
          style={{width: `${row.value / max * 100}%`}}/>
      </span>
      <span className="recording-results__bar-value"><strong>{formatNumber(row.value)}</strong> <span className="ns-muted">{percent(row.value, total)}%</span></span>
    </li>)}
  </ul>
}

function QualityTile({label, value, detail, part, whole, status}: {
  label: string; value: string; detail?: string; part?: number; whole?: number; status?: {state: StatusState; label: string} | null
}) {
  return <div className="recording-results__tile">
    <dt><span>{label}</span>{status && <StatusChip state={status.state} label={status.label}/>}</dt>
    <dd>
      <span className="recording-results__tile-value">{value}</span>
      {detail && <span className="recording-results__tile-detail">{detail}</span>}
      {part !== undefined && whole !== undefined && <span className="ns-bar recording-results__tile-bar" aria-hidden="true"><span style={fill(part, whole)}/></span>}
    </dd>
  </div>
}

function DetectorLabelChart({summary}: {summary: Summary}) {
  const id = useId()
  const rows = Object.keys(vehicleLabels).map((key) => ({key, count: summary.detector_labels[key] ?? 0}))
    .filter((row) => row.count > 0).sort((a, b) => b.count - a.count)
  const total = rows.reduce((sum, row) => sum + row.count, 0)
  const top = rows[0]
  if (!top || total === 0) return null
  const others = Object.entries(summary.detector_labels).filter(([key, amount]) => !(key in vehicleLabels) && amount > 0)
  return <section className="ns-panel recording-results__panel" aria-labelledby={id}>
    <span className="ns-eyebrow">Detector labels</span>
    <h3 id={id}>{vehiclePlurals[top.key]} are {formatNumber(top.count)} of {formatNumber(total)} vehicle-labeled tracks ({percent(top.count, total)}%)</h3>
    <BarRows label="Vehicle-labeled tracks by detector label" total={total} unit="vehicle-labeled tracks"
      rows={rows.map((row) => ({key: row.key, label: vehicleLabels[row.key], text: vehicleLabels[row.key]!, value: row.count,
        icon: <VehicleIcon kind={row.key} size={24}/>}))}/>
    {others.length > 0 && <p className="recording-results__others">
      {others.map(([key, amount]) => `${key} ${formatNumber(amount)}`).join(' · ')} · tracked, not counted as vehicle-labeled tracks
    </p>}
    <p className="recording-results__source">Detector labels as observed. They are not study classes: no label is converted to LV, MV, HV or MC automatically, and a truck label alone does not mean HV.</p>
  </section>
}

function StudyClassChart({summary}: {summary: Summary}) {
  const id = useId()
  const classes = summary.study_classes
  if (!classes) return null
  const assigned = studyClasses.reduce((sum, code) => sum + classes[code], 0)
  return <section className="ns-panel recording-results__panel" aria-labelledby={id}>
    <span className="ns-eyebrow">Study classes · operator assigned</span>
    <h3 id={id}>{assigned === 0 ? 'No study classes assigned yet'
      : `${formatNumber(summary.operator_assigned_tracks)} of ${formatNumber(summary.motor_vehicle_tracks)} vehicle-labeled tracks have an operator-assigned class`}</h3>
    <BarRows label="Current operator study classes" total={assigned} unit="assigned tracks"
      rows={studyClasses.map((code) => ({key: code, label: <><strong>{code}</strong> <span className="ns-muted">{classNames[code]}</span></>,
        text: code, value: classes[code], icon: <VehicleIcon kind={code} size={24}/>}))}/>
    {assigned === 0 && <p className="recording-results__empty">Classes appear here as tracks are reviewed. Model estimates are shown separately and are not counted here.</p>}
  </section>
}

function RecordingFactsSummary({preview}: {preview: Preview}) {
  const {summary, scope} = preview
  const reviewStatus = summary.selected_tracks > 0 && summary.reviewed_tracks === 0 ? {state: 'warning' as const, label: 'Not started'} : null
  return <div className="recording-results__facts">
    <p className="recording-results__scope"><Icon name="clock" size={16}/>{elapsed(scope.start_us)} – {elapsed(scope.end_us)} elapsed{scope.partial ? ' · partial analysis' : ''}</p>
    {summary.observed_frames === 0 ? <p className="recording-results__empty">Track counts are unavailable. No analyzed frames fall in this range.</p> : <>
      <dl className="recording-results__tiles" aria-label="Data quality">
        <QualityTile label="Tracks in range" value={formatNumber(summary.selected_tracks)} detail={`of ${formatNumber(summary.total_tracks)}`}
          part={summary.selected_tracks} whole={summary.total_tracks}/>
        <QualityTile label="Motor-vehicle-labeled tracks" value={formatNumber(summary.motor_vehicle_tracks)} detail={`${formatNumber(summary.other_tracks)} other`}/>
        <QualityTile label="Reviewed tracks" value={formatNumber(summary.reviewed_tracks)} detail={`of ${formatNumber(summary.selected_tracks)}`}
          part={summary.reviewed_tracks} whole={summary.selected_tracks} status={reviewStatus}/>
        <QualityTile label="Operator-assigned study classes" value={formatNumber(summary.operator_assigned_tracks)} detail={`of ${formatNumber(summary.motor_vehicle_tracks)} vehicle-labeled`}
          part={summary.operator_assigned_tracks} whole={summary.motor_vehicle_tracks}/>
        <QualityTile label="Analyzed frames in range" value={formatNumber(summary.observed_frames)} detail={`of ${formatNumber(summary.accepted_frames)} accepted`}
          part={summary.observed_frames} whole={summary.accepted_frames}
          status={summary.rejected_frames > 0 ? {state: 'warning', label: `${formatNumber(summary.rejected_frames)} rejected`} : null}/>
      </dl>
      <p className="recording-results__note">{formatNumber(summary.unresolved_reviews)} unresolved reviews · {formatNumber(summary.unreviewed_tracks)} unreviewed tracks
        {summary.carry_in_tracks > 0 ? ` · ${formatNumber(summary.carry_in_tracks)} tracks with observations starting before the range` : ''}.</p>
      <div className="recording-results__charts">
        {summary.motor_vehicle_tracks > 0 && <DetectorLabelChart summary={summary}/>}
        <StudyClassChart summary={summary}/>
      </div>
    </>}
    <div className="recording-results__digests">
      <SnapshotDigest label="Observed snapshot" digest={preview.observed_facts_sha256} />
      {canPinResults(preview) && <SnapshotDigest label="Results snapshot" digest={preview.results_sha256} />}
    </div>
  </div>
}

function AutomaticClassificationPilot({value}: {value: AutomaticClassification}) {
  const total = value.state === 'exploratory' ? value.classes.reduce((sum, row) => sum + row.count, 0) : 0
  const unknown = value.state === 'exploratory' ? value.classes.find((row) => row.name === 'UNKNOWN')?.count ?? 0 : 0
  return <section aria-labelledby="recording-automatic-classification" className="ns-panel recording-results__panel">
    <div className="recording-results__panel-head">
      <div>
        <span className="ns-eyebrow">Automatic vehicle classification{value.state === 'exploratory' ? ' · model estimate' : ''}</span>
        <h3 id="recording-automatic-classification">{value.state !== 'exploratory' ? 'Automatic vehicle classification'
          : unknown > 0 ? `The model left ${formatNumber(unknown)} of ${formatNumber(total)} vehicle-labeled tracks (${percent(unknown, total)}%) without a class`
          : `The model assigned a class to all ${formatNumber(total)} vehicle-labeled tracks`}</h3>
      </div>
      {value.state === 'exploratory' && <StatusChip state="warning" label="Not validated"/>}
    </div>
    {value.state !== 'exploratory' ? <p className="recording-results__empty">{value.state === 'unavailable' ? 'Automatic class results are unavailable for this recording.'
      : 'The automatic class results could not be verified.'}</p> : <>
      <p>Exploratory predictions for motor-vehicle-labeled tracks. Field validation is pending.</p>
      <BarRows label="Automatic vehicle class counts" total={total} unit="vehicle-labeled tracks" hatched
        rows={value.classes.map(({name, count}) => ({key: name, value: count, text: name,
          label: <><strong>{name}</strong> <span className="ns-muted">{classNames[name]}</span></>,
          icon: name === 'UNKNOWN' ? <VehicleIcon kind={null} size={24}/> : <VehicleIcon kind={name} size={24}/>}))}/>
      <p className="recording-results__legend"><span className="recording-results__swatch ns-hatch" aria-hidden="true"/>Hatched = model estimate, not validated. UNKNOWN counts tracks without an automatic class.</p>
      <dl className="recording-results__meta">
        <div><dt>Model</dt><dd><code>{value.model_id}</code></dd></div>
        {value.policy_id && <div><dt>Policy</dt><dd>
          {value.policy_id === revisedMatchingPolicy && 'UVH-26 revised matching · '}
          <code>{value.policy_id}</code>
        </dd></div>}
        {value.processing && <div><dt>Processing</dt><dd>
          {formatNumber(value.processing.frames)} frames scored · {formatNumber(value.processing.recoveryFrames)} recovery frames
          {' · '}{(value.processing.milliseconds / 1000).toFixed(1)} s classification processing
        </dd></div>}
      </dl>
    </>}
  </section>
}

function ClientClassListEstimates({value}: ClientClassListEstimatesProperties) {
  const id = useId()
  return <section aria-labelledby={id} className="ns-panel recording-results__panel">
    <div className="recording-results__panel-head">
      <div>
        <span className="ns-eyebrow">Client class lists · model estimate</span>
        <h3 id={id}>Model estimate in the draft client class lists</h3>
      </div>
      {value.state === 'available' && <StatusChip state="warning"
        label={`Draft, ${[...new Set(value.schemes.map((scheme) => scheme.status))].join(', ')}`}/>}
    </div>
    {value.state === 'rejected' ? <p className="recording-results__empty">The client class list estimates could not be verified.</p> : <>
      <p>Exploratory predictions for motor-vehicle-labeled tracks, regrouped into client class lists that the client has not confirmed. They are not operator-reviewed and not crossings. Never add them to operator-reviewed counts.</p>
      {value.schemes.map((scheme) => {
        const rows = [
          ...scheme.codes.map((row) => ({key: `code:${row.code}`, code: row.code, label: row.label, detail: '', count: row.count})),
          ...scheme.awaitingDefinition.map((row) => ({key: `awaiting:${row.captureClass}`, code: '—', count: row.count,
            label: `Awaiting client definition: ${row.name}`, detail: `Open question ${row.questionId}: ${row.question}`})),
          {key: 'no-capture-class', code: '—', label: 'No capture class', count: scheme.noCaptureClass,
            detail: 'The model named no single vehicle type for the track.'},
        ]
        return <div key={scheme.scheme} className="recording-report__table-wrap"><table className="recording-report__table">
          <caption>{scheme.name} · {scheme.status} · <code>{scheme.scheme}</code></caption>
          <thead><tr><th scope="col">Code</th><th scope="col">Client class</th><th scope="col" className="recording-report__num">Tracks</th><th scope="col" className="recording-report__num">Share</th></tr></thead>
          <tbody>
            {rows.map((row) => <tr key={row.key}>
              <td>{row.code}</td><th scope="row">{row.label}{row.detail && <><br/><span className="ns-muted">{row.detail}</span></>}</th>
              <td className="recording-report__num">{formatNumber(row.count)}</td>
              <td className="recording-report__num">{percent(row.count, value.total)}%</td>
            </tr>)}
            <tr><td/><th scope="row">Total</th><td className="recording-report__num">{formatNumber(value.total)}</td><td className="recording-report__num">100%</td></tr>
          </tbody>
        </table></div>
      })}
      <dl className="recording-results__meta">
        <div><dt>Class list mapping</dt><dd><code>{value.taxonomyVersion}</code> <ShortHash value={value.taxonomySha256} label="class list mapping digest" chars={12}/></dd></div>
      </dl>
    </>}
  </section>
}

const shadowClasses = [...studyClasses, 'UNKNOWN'] as const
type ShadowCounts = Record<typeof shadowClasses[number], number>
type ShadowStatus = {state: 'ready' | 'running' | 'failed' | 'unavailable'} | {
  state: 'completed'; counts: {production: ShadowCounts; shadow: ShadowCounts}
  production_seconds: number; shadow_seconds: number; production_frames: number; shadow_frames: number
  production_replay_changes: number; gained: number; lost: number; changed: number
}

function decodeShadow(value: unknown, tracks: number): ShadowStatus {
  requireValue(isObject(value))
  const {state} = value
  if (state === 'ready' || state === 'running' || state === 'failed' || state === 'unavailable') return {state}
  requireValue(state === 'completed' && count(value.track_count) === tracks && isObject(value.counts))
  const counts = value.counts
  const profile = (raw: unknown): ShadowCounts => {
    requireValue(isObject(raw))
    const values = shadowClasses.map((label) => [label, count(raw[label])] as const)
    requireValue(values.reduce((sum, [, amount]) => sum + amount, 0) === tracks)
    return Object.fromEntries(values) as ShadowCounts
  }
  const seconds = (amount: unknown) => {
    requireValue(typeof amount === 'number' && Number.isFinite(amount) && amount >= 0)
    return amount
  }
  return {state, counts: {production: profile(counts.production), shadow: profile(counts.shadow)},
    production_seconds: seconds(value.production_seconds), shadow_seconds: seconds(value.shadow_seconds),
    production_frames: count(value.production_frames), shadow_frames: count(value.shadow_frames),
    production_replay_changes: count(value.production_replay_changes), gained: count(value.gained),
    lost: count(value.lost), changed: count(value.changed)}
}

function ShadowComparison({runId, trackCount}: {runId: string; trackCount: number}) {
  const path = `${recordingReportPath(runId)}/shadow`
  const [status, setStatus] = useState<ShadowStatus | null>(null)
  const [error, setError] = useState('')
  const [attempt, setAttempt] = useState(0)
  const [starting, setStarting] = useState(false)
  const startRequest = useRef<AbortController | null>(null)

  useEffect(() => () => startRequest.current?.abort(), [path])

  useEffect(() => {
    const abort = new AbortController()
    let next: ReturnType<typeof setTimeout> | undefined
    const check = async () => {
      try {
        const result = await requestPrototypeJson(path, {signal: abort.signal}, (value) => decodeShadow(value, trackCount))
        if (abort.signal.aborted) return
        setStatus(result)
        if (result.state === 'running') next = setTimeout(() => void check(), 1500)
      } catch (problem) {
        if (abort.signal.aborted) return
        if (problem instanceof PrototypeApiError && problem.status === 404) setStatus({state: 'unavailable'})
        else setError(errorMessage(problem, 'The shadow comparison status could not be loaded.'))
      }
    }
    void check()
    return () => { abort.abort(); clearTimeout(next) }
  }, [attempt, path, trackCount])

  async function start() {
    const abort = new AbortController()
    startRequest.current = abort
    setStarting(true)
    setError('')
    try {
      const result = await requestPrototypeJson(path, {method: 'POST', body: {}, signal: abort.signal,
        timeoutMs: 90_000}, (value) => decodeShadow(value, trackCount))
      if (abort.signal.aborted) return
      setStatus(result)
      setAttempt((value) => value + 1)
    } catch (problem) {
      if (abort.signal.aborted) return
      setError(problem instanceof PrototypeApiError && problem.code === 'analysis_busy'
        ? 'Another analysis is active. Try again after it finishes.'
        : 'The comparison could not be started. Refresh its status before retrying.')
    } finally {
      if (!abort.signal.aborted) setStarting(false)
    }
  }

  if (status?.state === 'unavailable') return null
  return <section aria-labelledby="recording-shadow-title" className="ns-panel recording-results__panel recording-report__shadow">
    <span className="ns-eyebrow">Model comparison · exploratory</span>
    <h3 id="recording-shadow-title">UVH-26 shadow comparison</h3>
    {error && <p role="alert">{error}{' '}
      <button type="button" className="review-studio__secondary" onClick={() => { setError(''); setAttempt((value) => value + 1) }}>Refresh comparison</button>
    </p>}
    {starting || status?.state === 'running' ? <p role="status">Comparing production and shadow profiles on the saved tracks…</p>
      : status?.state === 'completed' ? <>
        <div className="recording-report__table-wrap"><table className="recording-report__table recording-report__shadow-table">
          <thead><tr><th scope="col">Measure</th><th scope="col" className="recording-report__num">Production</th><th scope="col" className="recording-report__num">Shadow</th></tr></thead>
          <tbody>
            {shadowClasses.map((label) => <tr key={label}><th scope="row">{label}</th>
              <td className="recording-report__num">{formatNumber(status.counts.production[label])}</td><td className="recording-report__num">{formatNumber(status.counts.shadow[label])}</td></tr>)}
            <tr><th scope="row">Frames scored</th><td className="recording-report__num">{formatNumber(status.production_frames)}</td><td className="recording-report__num">{formatNumber(status.shadow_frames)}</td></tr>
            <tr><th scope="row">Processing time</th><td className="recording-report__num">{status.production_seconds.toFixed(1)} s</td><td className="recording-report__num">{status.shadow_seconds.toFixed(1)} s</td></tr>
          </tbody>
        </table></div>
        <p>{formatNumber(status.gained)} gained a class · {formatNumber(status.lost)} became unknown · {formatNumber(status.changed)} changed class</p>
        <p className="review-studio__subtle">Times cover classification replay on the same device and saved tracks. Counts use the saved production classifications.</p>
        {status.production_replay_changes > 0 && <p role="status">The production timing replay differed from {formatNumber(status.production_replay_changes)} saved decisions.</p>}
        <a className="recording-report__download" href={`${path}/tracks.csv`}><Icon name="download" size={16}/>Download per-track comparison</a>
      </> : status && !error ? <>
        {status.state === 'failed' && <p role="alert">The shadow comparison did not complete.</p>}
        <button type="button" onClick={() => void start()}>Run shadow comparison</button>
      </> : !error && <p role="status">Checking shadow comparison…</p>}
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

  return <div className="recording-results">
    {error ? <div className="recording-results__alert"><p role="alert">{error}</p> <button type="button" className="review-studio__secondary" onClick={() => { setError(''); setAttempt((value) => value + 1) }}>Retry results</button></div>
      : preview ? <div className="ns-enter recording-results__body">
        <p className="recording-report__source"><span className="ns-eyebrow">Source</span> {preview.source_label}</p>
        <RecordingFactsSummary preview={preview} />
        {preview.automatic_classification && <AutomaticClassificationPilot value={preview.automatic_classification} />}
        {preview.reporting_schemes && <ClientClassListEstimates value={preview.reporting_schemes} />}
        {preview.automatic_classification?.state === 'exploratory' &&
          preview.automatic_classification.policy_id === 'uvh26_saved_track_v1' &&
          <ShadowComparison key={runId} runId={runId} trackCount={preview.summary.motor_vehicle_tracks} />}
        <section className="ns-panel recording-results__panel recording-results__export" aria-label="Export">
          <div>
            <span className="ns-eyebrow">Export</span>
            <p>Reports opens with this results snapshot pinned. It produces PDF, Excel and CSV files for the range you preview there.</p>
          </div>
          {canPinResults(preview) ? <button type="button" className="ns-btn--primary" onClick={() => onOpenReports({runId, factsSha256: preview.facts_sha256, resultsSha256: preview.results_sha256})}>
            Export these results<Icon name="arrow-right" size={16}/>
          </button> : <p>Refresh these results to verify the export snapshot.{' '}
            <button type="button" className="review-studio__secondary" onClick={() => { setPreview(null); setAttempt((value) => value + 1) }}><Icon name="refresh" size={16}/>Refresh recording results</button>
          </p>}
        </section>
        <section className="recording-results__method" aria-label="What these numbers are">
          <span className="ns-eyebrow">What these numbers are</span>
          <ul>
            <li>Tracks are detector tracks in the analyzed frames and may not equal unique vehicles. Detector labels are not study classes.</li>
            <li>Study classes count only reviewer-assigned tracks. Model estimates are exploratory and not validated.</li>
            <li>Passage counts require configured counting lines. Set up video measurements in Reports.</li>
          </ul>
        </section>
      </div> : <div className="recording-results__loading">
        <p role="status">Loading recording results…</p>
        <div className="recording-results__skeleton" aria-hidden="true">
          <span className="ns-skeleton"/><span className="ns-skeleton"/><span className="ns-skeleton"/><span className="ns-skeleton"/>
        </div>
      </div>}
  </div>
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
      {preview.reporting_schemes && <ClientClassListEstimates value={preview.reporting_schemes} />}
      {!verifiedPreview && <p role="alert">Refresh the preview to verify the export snapshot.{' '}
        <button type="button" className="review-studio__secondary" disabled={busy || pending !== null} onClick={refreshPreview}>Refresh report preview</button>
      </p>}
    </>}
    {savedReport && <p><a href={`#recording-report-job-${savedReport.job_id}`}>Go to matching saved report</a></p>}
    <div className="ns-panel recording-report__generate">
      <div>
        <span className="ns-eyebrow">Standard report</span>
        <p>PDF summary, Excel workbook and CSV tables for the previewed range and snapshot.</p>
      </div>
      <button type="button" className="ns-btn--primary" disabled={!canExport} onClick={() => generate(null)}><Icon name="download" size={16}/>Generate PDF, Excel and CSV</button>
    </div>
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
        <p className="recording-report__job-head" role={active(job) ? 'status' : undefined}><StatusChip state={jobState(job)} label={job.state === 'completed' ? 'Report ready' : job.state === 'failed' ? 'Report failed' : job.state === 'interrupted' ? 'Report interrupted' : job.state === 'queued' ? 'Report queued' : job.stage === 'replay_trajectories' ? 'Calculating measurements' : 'Generating report'}/>
          <span className="recording-report__job-scope">{job.start_us === null || job.end_us === null ? 'Entire analyzed recording' : `${elapsed(job.start_us)} – ${elapsed(job.end_us)}`}{job.summary ? ` · ${formatNumber(job.summary.selected_tracks)} tracks` : ''}</span></p>
        {(job.state === 'failed' || job.state === 'interrupted') && <p role="alert">{job.error && failureMessages[job.error] || 'The report could not be generated. Review the settings and try again.'}</p>}
        {reportSnapshotChanged(job.error) && verifiedPreview && <button type="button" className="review-studio__secondary" disabled={busy || pending !== null} onClick={refreshPreview}>Refresh report preview</button>}
        {job.measurement && <MeasurementResults value={job.measurement}/>}
        {job.state === 'completed' && job.summary?.study_classes && <p className="review-studio__subtle">
          Saved study classes · {studyClasses.map((code) => `${code} ${formatNumber(job.summary!.study_classes![code])}`).join(' · ')}
        </p>}
        {job.state === 'completed' && job.observed_facts_sha256 && <SnapshotDigest label="Observed snapshot" digest={job.observed_facts_sha256} />}
        {job.state === 'completed' && job.results_sha256 && <SnapshotDigest label="Results snapshot" digest={job.results_sha256} />}
        {job.files.length > 0 && <>
          <div className="recording-report__download-links">{job.files.filter((name) => fileLabels[name]).map((name) => <a key={name} className="recording-report__download" href={`${base}/jobs/${job.job_id}/files/${encodeURIComponent(name)}`}><Icon name="download" size={16}/>{fileLabels[name]}</a>)}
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
