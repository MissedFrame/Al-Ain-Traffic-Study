import { useEffect, useRef, useState } from 'react'
import { downloadLiveClasses, getLiveClasses, setLiveClassesEnabled } from './api'
import type { AnnotatedFrame, Divider, LiveClassRun, LiveClassSnapshot, LiveExportReason, LiveSettings } from './api'
import { acceptClassSnapshot, liveMotorRows, matchesLiveSettings, mergeClassSnapshot, nextLiveSettings, normalizedDivider } from './liveClassState'
import { StatusChip, statusFromText } from './ui/StatusChip'

type View = { snapshot: LiveClassSnapshot; stalled: boolean }
type Selection = LiveSettings & {enabled: boolean}

// Poll separately from the JPEG cursor so a late vote can update an unchanged
// frame. Retire the entire request generation on a session change or a PUT.
export function useLiveClasses(visible: boolean, session: string | null, totalsOnly = false) {
  const [view, setView] = useState<View | null>(null)
  const [requested, setRequested] = useState<Selection | null>(null)
  const unconfirmed = useRef<Selection | null>(null)
  // A failed poll discards the delta baseline, never the highest confirmed
  // revision. A temporary disconnect or tab change may hide the same session.
  const latest = useRef<{session:string; revision:number} | null>(null)
  const saving = requested !== null
  const [changeError, setChangeError] = useState<string | null>(null)
  const [readError, setReadError] = useState(false)
  const active = visible && !saving
  useEffect(() => {
    if (!active) {
      if (!visible) setView(null)
      return
    }
    const controller = new AbortController()
    let timer = 0
    let previous: LiveClassSnapshot | undefined
    let scored = -1
    let lastProgress = performance.now()
    const poll = async () => {
      let delay = 2_000
      try {
        const next = await getLiveClasses(controller.signal, totalsOnly, previous)
        if (controller.signal.aborted) return
        const minimum = latest.current?.session === session ? latest.current.revision : -1
        if (!acceptClassSnapshot(next, session, minimum)) throw new Error('Session or revision changed')
        const snapshot = mergeClassSnapshot(previous, next)
        previous = snapshot
        if (session) latest.current = {session, revision:snapshot.revision}
        if (unconfirmed.current && matchesLiveSettings(snapshot, unconfirmed.current)) {
          unconfirmed.current = null
          setChangeError(null)
        }
        if (scored !== snapshot.metrics.scored || snapshot.state === 'warming') {
          lastProgress = performance.now()
          scored = snapshot.metrics.scored ?? -1
        }
        setView({ snapshot, stalled: performance.now() - lastProgress > 3_000 })
        setReadError(false)
        if (snapshot.enabled && session) delay = totalsOnly ? 1000 : 250
      } catch {
        if (controller.signal.aborted) return
        previous = undefined
        setView(null)
        setReadError(true)
      }
      timer = window.setTimeout(poll, delay)
    }
    void poll()
    return () => {
      controller.abort()
      window.clearTimeout(timer)
      setReadError(false)
    }
  }, [active, session, totalsOnly])

  async function change(enabled: boolean, settings?: LiveSettings) {
    if (saving || !view) return
    const replacement = nextLiveSettings(view.snapshot, settings)
    const intent = {enabled, ...replacement}
    setRequested(intent)
    unconfirmed.current = null
    setChangeError(null)
    try {
      const snapshot = await setLiveClassesEnabled(enabled, replacement)
      if (!acceptClassSnapshot(snapshot, null, -1) || !matchesLiveSettings(snapshot,intent)) {
        throw new Error('The server did not confirm the requested settings.')
      }
      setView({ snapshot, stalled: false })
    } catch (error) {
      unconfirmed.current = intent
      setChangeError(error instanceof Error ? error.message : 'Could not confirm the requested live settings.')
    } finally {
      // Re-read after both success and timeout. A lost response may have applied.
      setRequested(null)
    }
  }
  return {
    view: visible && view?.snapshot.session_id === session ? view : null,
    readError, changeError, saving, requested, change,
  }
}

function DividerEditor({ cameraId, divider, save }: {
  cameraId: string
  divider: Divider | null
  save: (value: Divider | null) => void
}) {
  const [values, setValues] = useState(() => divider?.map(String) ?? ['', '', '', ''])
  const [image, setImage] = useState('')
  const [first, setFirst] = useState(true)
  useEffect(() => () => { if (image) URL.revokeObjectURL(image) }, [image])
  const coordinates = normalizedDivider(values)
  return <div className="live-divider">
    <p>Use only where a continuous physical median separates traffic. This prevents matching vehicles across the divider. It does not count crossings.</p>
    <label>Optional still from this camera
      <input type="file" accept="image/jpeg,image/png" onChange={event => {
        const file = event.currentTarget.files?.[0]
        setImage(file && ['image/png','image/jpeg'].includes(file.type) ? URL.createObjectURL(file) : '')
        setFirst(true)
      }}/>
    </label>
    {image && <>
      <p>Click the {first ? 'first' : 'second'} endpoint on the still. This image stays in your browser.</p>
      <div className="live-divider__image" onClick={event => {
        const box = event.currentTarget.getBoundingClientRect()
        const point = [(event.clientX-box.left)/box.width,(event.clientY-box.top)/box.height].map(value => value.toFixed(4))
        setValues(first ? [...point, '', ''] : [...values.slice(0,2), ...point])
        setFirst(!first)
      }}>
        <img src={image} alt="Selected camera still" onError={() => setImage('')}/>
        <svg aria-hidden="true" viewBox="0 0 1 1" preserveAspectRatio="none">
          {coordinates && <line x1={coordinates[0]} y1={coordinates[1]} x2={coordinates[2]} y2={coordinates[3]}
            stroke="#ffca42" strokeWidth={4} vectorEffect="non-scaling-stroke"/>}
          {[0,2].map(i => values[i] && values[i+1] && <circle key={i} cx={Number(values[i])} cy={Number(values[i+1])} r={.01} fill="#ffca42"/>)}
        </svg>
      </div>
    </>}
    <p>Enter coordinates from 0 to 1, measured from the top left. Endpoints must be at least 0.05 apart.</p>
    <div className="live-divider__fields">{['Start X','Start Y','End X','End Y'].map((name,i) =>
      <label key={name}>{name}<input type="number" min="0" max="1" step="any" value={values[i]}
        onChange={event => { setValues(values.map((value,j) => i===j ? event.currentTarget.value : value)); setFirst(true) }}/></label>
    )}</div>
    <div className="button-row">
      <button type="button" disabled={!coordinates || coordinates.join()===divider?.join()} onClick={() => save(coordinates)}>Save divider</button>
      <button type="button" disabled={!divider} onClick={() => save(null)}>Clear divider</button>
    </div>
    <p>Saved for this camera · {divider ? divider.join(', ') : 'No divider'} · {cameraId.slice(0,8)}</p>
  </div>
}

export function LiveTrackingControl({ control, cameraId, allowed }: {
  control: ReturnType<typeof useLiveClasses>
  cameraId: string | null
  allowed: boolean
}) {
  const snapshot = control.view?.snapshot
  const divider = snapshot?.divider_camera_id === cameraId ? snapshot.divider : null
  return <details className="ns-live__services live-tracking">
    <summary>Experimental tracking options · {snapshot?.continuity ? 'Continuity on' : 'Continuity off'} · {divider ? 'Median set' : 'No median'}</summary>
    <p>Independent of live class estimates. Change these settings while capture is stopped.</p>
    <label><input type="checkbox" checked={control.requested?.continuity ?? !!snapshot?.continuity} disabled={!allowed || !snapshot || control.saving}
      onChange={event => snapshot && void control.change(snapshot.enabled,{continuity:event.currentTarget.checked})}/>
      Keep the same track ID through brief changes between car, bus and truck labels</label>
    <label><input type="checkbox" checked={(control.requested?.preview_hz === undefined ? snapshot?.preview_hz : control.requested.preview_hz) === 10} disabled={!allowed || !snapshot || control.saving}
      onChange={event => snapshot && void control.change(snapshot.enabled,{preview_hz:event.currentTarget.checked ? 10 : null})}/>
      Limit JPEG preview to 10 frames per second</label>
    <p>Only the annotated preview is limited. Tracking continues at the analysis rate.</p>
    {snapshot?.divider && !divider && <p role="status">The saved median belongs to another camera. Clear or replace it before starting.{' '}
      <button type="button" disabled={!allowed || control.saving} onClick={() => void control.change(snapshot.enabled,{divider:null})}>Clear previous divider</button>
    </p>}
    {allowed && snapshot && cameraId && <fieldset disabled={control.saving}>
      <legend>Physical median</legend>
      <DividerEditor key={cameraId + '/' + divider?.join()} cameraId={cameraId} divider={divider}
        save={value => void control.change(snapshot.enabled,{divider:value,camera_id:cameraId})}/>
    </fieldset>}
    {!cameraId && <p>Select a registered camera to set a divider.</p>}
  </details>
}

export function LiveClassControl({ control, allowed }: {
  control: ReturnType<typeof useLiveClasses>
  allowed: boolean
}) {
  return <div className="live-class-control">
    <label>
      <input type="checkbox" checked={control.requested?.enabled ?? control.view?.snapshot.enabled ?? false}
        disabled={!allowed || !control.view || control.saving}
        onChange={event => void control.change(event.currentTarget.checked)}/>
      Live class estimates (UVH-26)
    </label>
    <span role="status">{control.saving ? 'Saving…' : control.readError ? 'Estimates unavailable.'
      : !control.view ? 'Checking settings…' : allowed ? 'Optional GPU preview' : 'Change while stopped'}</span>
    {control.changeError && <p className="notice notice--error" role="alert">{control.changeError}</p>}
  </div>
}

const format = (n: number | undefined, unit = '', digits = 0) =>
  n === undefined || !Number.isFinite(n) ? '—' : n.toFixed(digits) + unit
const names = { LV: 'LV', MV: 'MV', HV: 'HV', MC: 'MC', UNKNOWN: 'Unknown', PENDING: 'Pending', UNAVAILABLE: 'Unavailable' }
const buckets = Object.keys(names) as (keyof typeof names)[]

function estimateError(code: string) {
  switch (code) {
    case 'frame_writer_rejected': return 'Some observations could not be verified or stored.'
    case 'interrupted': return 'Analysis ended before the worker finished.'
    case 'gpu_busy': return 'Another job is using the GPU. Wait for it to finish before restarting live analysis.'
    case 'runtime_missing': return 'The UVH-26 runtime or model files are missing. Check the local GPU setup.'
    case 'startup_failed': return 'The GPU classifier could not start. Check the UVH-26 setup and available GPU memory.'
    case 'inference_failed': return 'The GPU stopped producing class estimates. Restart live analysis when ready.'
    default: return 'The classifier could not produce live estimates.'
  }
}

function storageError(code: string) {
  switch (code) {
    case 'journal_unavailable': return 'The server could not save class updates. Check local storage.'
    case 'invalid_revision': return 'The server received an invalid class update.'
    case 'session_receipt_unavailable': return 'The session could not be sealed. Check the saved class journal.'
    case 'event_counts_unavailable': return 'The server could not read saved events.'
    default: return 'Check the local class journal and event database.'
  }
}

export function LiveClassTracks({ frame, view }: { frame: AnnotatedFrame | null; view: View }) {
  const { snapshot, stalled } = view
  const { metrics } = snapshot
  const rows = frame ? liveMotorRows(frame, snapshot) : []
  const delayed = stalled && rows.length > 0
  const state = delayed ? 'degraded' : snapshot.state
  const message = snapshot.error ? estimateError(snapshot.error) : (state === 'warming' ? 'Loading the GPU model. Tracking can continue.'
    : state === 'unavailable' ? 'Live estimates are unavailable.'
    : !frame ? 'Waiting for a current analyzed image.'
    : !frame.source_time?.epoch ? 'Waiting for valid video timestamps.'
    : delayed ? 'No recent GPU results. Estimates hidden until scoring resumes.'
    : !rows.length ? 'Waiting for confirmed motor vehicles.' : null)
  return <section className="live-class-tracks" aria-label="Live class estimates">
    <div className="live-class-heading">
      <h3>UVH-26 estimates</h3>
      <StatusChip state={statusFromText(state)} label={state === 'warming' ? 'Warming up' : state}/>
    </div>
    <dl className="live-class-metrics">
      <div><dt>Samples/s</dt><dd>{format(stalled ? 0 : metrics.scored_hz, '', 1)}</dd></div>
      <div><dt>Latency</dt><dd>{format(metrics.latency_ms, ' ms')}</dd></div>
      <div><dt>Queue wait</dt><dd>{format(metrics.queue_ms, ' ms')}</dd></div>
      <div><dt>Dropped</dt><dd>{format(metrics.dropped)}</dd></div>
    </dl>
    {message ? <p className="empty-copy" role="status">{message}</p> : <>
      <div className="live-class-table live-class-table--tracks" tabIndex={0} role="region" aria-label="Current motor vehicles">
        <table>
          <thead><tr><th>Track</th><th>Detector</th><th>Estimate</th><th>Views</th></tr></thead>
          <tbody>{rows.map(({ id, detector, estimate }) => <tr key={id}>
            <th scope="row">#{id.split(':').at(-1)}</th>
            <td>{detector}</td>
            <td title={estimate?.reason?.replaceAll('_', ' ')}>{names[estimate?.study_class ?? 'PENDING']}</td>
            <td>{estimate ? format(estimate.supporting_views) : '—'}</td>
          </tr>)}</tbody>
        </table>
      </div>
      <p className="analysis-disclaimer">Provisional classes for confirmed tracks in the current frame. Views count supporting images.</p>
    </>}
  </section>
}

function LiveExport({ camera, session }: { camera:string; session:string }) {
  const [pending, setPending] = useState<AbortController | null>(null)
  const [error, setError] = useState('')
  useEffect(() => () => pending?.abort(), [pending])
  async function download() {
    if (pending) return
    const controller = new AbortController()
    setPending(controller)
    setError('')
    try {
      await downloadLiveClasses(camera, session, controller.signal)
    } catch (problem) {
      if (!controller.signal.aborted) setError(problem instanceof Error ? problem.message : 'Download failed. Retry the export.')
    } finally {
      if (!controller.signal.aborted) setPending(null)
    }
  }
  return <>
    <button type="button" className="review-studio__secondary" disabled={!!pending} onClick={download}>
      {pending ? 'Preparing ZIP…' : 'Download provisional report (ZIP)'}
    </button>
    {error && <p role="alert">{error}</p>}
  </>
}

const coverageText = { observed:'Observed', partial:'Partial coverage', unconfigured:'Not configured', no_coverage:'No coverage', unavailable:'Unavailable' }

const exportMessages: Record<LiveExportReason, string> = {
  verification_pending: 'Checking the saved session before enabling the download.',
  session_open: 'Waiting for the session to close.',
  journal_unavailable: 'The saved class journal is unavailable. Check local storage.',
  journal_integrity_failed: 'The saved class history could not be verified.',
  journal_unsealed: 'The class journal has no verified closing record.',
  journal_incomplete: 'Some class updates are missing from the saved session.',
  event_counts_unavailable: 'Saved event totals could not be verified.',
  frame_mismatch: 'The saved frames and coverage records do not match.',
}

const pictureLabels = {
  blackout:'Dark image', whiteout:'Overexposed image', frozen:'Still image', obstructed:'Possible obstruction',
  gap:'Source gap', ok:'No current warning', unknown:'Awaiting samples',
}

function intervalStart(value: string) {
  const time = Date.parse(value)
  return Number.isFinite(time) ? new Date(time).toISOString().slice(0,16).replace('T',' ') : 'Unavailable'
}

export function LivePictureQuality({ run, closed, standalone }: { run: LiveClassRun; closed: boolean; standalone?: boolean }) {
  const { metrics, picture_quality: quality } = run
  const gaps = metrics.gaps_over_500ms ?? 0
  if (!quality && !gaps) return null
  const warning = quality && ['blackout','whiteout','frozen','obstructed'].includes(quality.state)
  const intervals = Array.isArray(quality?.intervals) ? quality.intervals.slice(-96) : []
  return <section className={standalone ? 'live-class-events live-picture' : 'live-picture'} aria-label="Picture quality and source gaps">
    {quality && <>
      <div className="live-class-heading">
        <strong>{closed ? 'Final picture check' : 'Live picture check'}</strong>
        <StatusChip state={warning ? 'warning' : quality.state === 'ok' ? 'ok' : 'off'}
          label={closed && quality.state==='unknown' ? 'No assessment' : pictureLabels[quality.state] ?? 'Unavailable'}/>
      </div>
      {warning && <p className="notice notice--warning" role="status">
        {closed ? 'Review the affected video before using the totals.' : 'Check the camera view and feed.'} Image checks can flag a quiet scene or changing light.
      </p>}
      {quality.samples > 0
        ? <p>{format(quality.samples)} samples · {format(quality.impaired_ms / 1000, ' s', 1)} of observed video flagged this session, excluding source gaps.</p>
        : <p>No image samples available to assess picture quality.</p>}
    </>}
    {gaps > 0 && <p className="notice notice--warning" role="status">
      {gaps} source {gaps === 1 ? 'gap' : 'gaps'} over 500 ms. Longest gap {format(metrics.max_gap_ms, ' ms')}. Check coverage before using totals.
    </p>}
    {intervals.length > 0 && <details>
      <summary>Flagged 15-minute intervals · {quality?.truncated ? 'latest ' : ''}{intervals.length}</summary>
      <div className="live-class-table" tabIndex={0} role="region" aria-label="Flagged 15-minute intervals">
        <table>
          <thead><tr><th>Start (UTC)</th><th>Signal</th><th>Flagged video</th><th>Longest gap</th></tr></thead>
          <tbody>{intervals.map(interval => <tr key={interval.start_utc}>
            <th scope="row">{intervalStart(interval.start_utc)}</th>
            <td>{interval.issues.map(issue => pictureLabels[issue] ?? 'Other').join(', ') || '—'}</td>
            <td>{quality?.samples ? format(interval.impaired_ms / 1000, ' s', 1) : '—'}</td>
            <td>{format(interval.max_gap_ms, ' ms')}</td>
          </tr>)}</tbody>
        </table>
      </div>
      <p>{quality?.truncated && 'Older flagged intervals are omitted. '}Unlisted intervals do not establish continuous coverage.</p>
    </details>}
  </section>
}

export function LiveClassEvents({ run, closed }: { run: LiveClassRun; closed: boolean }) {
  const { storage, metrics } = run
  const rejected = metrics.rejected ?? 0
  const interrupted = closed && (run.state !== 'stopped' || !!run.error)
  const counts = run.counts?.session_id === run.session_id ? run.counts : null
  return <section className="live-class-events" aria-label="Provisional event classes">
    <h3>{closed ? 'Last session' : 'Current session'} · provisional event classes</h3>
    <p>Session {run.session_id?.slice(0, 8)} · {format(metrics.scored)} frames scored · {format(metrics.dropped)} samples dropped · {format(rejected)} rejected {rejected === 1 ? 'update' : 'updates'}</p>
    <LivePictureQuality run={run} closed={closed}/>
    {(interrupted || rejected > 0) && <p role="status" className="notice notice--warning">
      {closed ? 'Last session incomplete.' : 'Live estimates may be incomplete.'}{' '}
      {interrupted && (run.error ? estimateError(run.error) : 'The classifier did not finish processing before the session ended.')}
      {rejected > 0 && ' The server excluded class updates it could not verify.'}
    </p>}
    {counts ? <>
      <div className="live-class-table" tabIndex={0} role="region" aria-label="Saved events by class">
        <table>
          <thead><tr><th>Saved events</th>{buckets.map(key => <th key={key}>{names[key]}</th>)}<th>Total</th></tr></thead>
          <tbody>{(['passages', 'turns'] as const).map(key => {
            const status = counts.measurement_status?.[key]
            const measured = status === 'observed'
            return <tr key={key}>
            <th scope="row">{key === 'passages' ? 'Passages' : 'Turns'}<small>{status ? coverageText[status] : 'Unavailable'}</small></th>
            {measured ? <>
            {buckets.map(field => <td key={field}>{format(counts[key][field])}</td>)}
            <td><strong>{format(counts[key].total)}</strong></td>
            </> : <td colSpan={buckets.length+1}>—</td>}
          </tr>})}</tbody>
        </table>
      </div>
      <p>LV light vehicles · MV medium vehicles · HV heavy vehicles · MC motorcycles. {closed ? 'Preliminary counts for review.' : 'Estimates can change as evidence arrives.'}</p>
    </> : <p>Saved event breakdown unavailable.</p>}
    {storage && <>
      <p>Class updates since server start · {format(storage.journaled)} journaled · {format(storage.pending)} pending · {format(storage.dropped)} dropped · {format(storage.conflicts)} conflicts</p>
      {(storage.error || storage.dropped > 0 || storage.conflicts > 0) && <p role="status" className="notice notice--warning">
        Saved estimates may be incomplete. {storage.error && storageError(storage.error)}
      </p>}
    </>}
    {closed && !interrupted && !rejected && run.camera_id && run.session_id && (
      run.export_eligible === true && !run.export_reason && !storage?.pending
        ? <LiveExport key={run.camera_id + run.session_id} camera={run.camera_id} session={run.session_id} />
        : <p role="status">{run.export_reason && exportMessages[run.export_reason] || 'Export eligibility has not been confirmed for this session.'}</p>
    )}
  </section>
}
