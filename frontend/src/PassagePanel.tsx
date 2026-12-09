import { useEffect, useId, useRef, useState } from 'react'
import { ApiHttpError, createCountingLine, getCountingLines, getPassageTotals, getRegistryStatus, setCountingLineEnabled } from './api'
import type { CountingLine, CountingLineInput, CountingLinesResponse, PassageBucket, PassageLabel, PassageTotals, RegistryCamera } from './api'
import { lineGeometryError, passageCountText, passageLocalLabel, siteCalendarDate } from './passagePresentation'
import { passageCatalogMatches, reconcilePassageWrite, writeRequiresReconciliation } from './configurationWrite'
import type { PassageWriteIntent, PassageWriteRecovery } from './configurationWrite'
import { Icon } from './ui/icons'
import { StatusChip } from './ui/StatusChip'
import './PassagePanel.css'

type Props = {
  surveyOnly?: boolean
  apiAvailable: boolean
  pipelineStopped: boolean
  controlPending: boolean
  sessionId: string | null
  onConfigurationBusyChange: (busy: boolean) => void
}
type Catalog = { camera: RegistryCamera | null; lines: CountingLinesResponse | null }
type ScopedSelection = { cameraId: string; lineId: string }
type ScopedDate = { cameraId: string; timezone: string; date: string }
const labels: PassageLabel[] = ['car', 'motorcycle', 'bus', 'truck']
const emptyForm = {
  name: '', startX: '', startY: '', endX: '', endY: '', deadband: '0.01', stable: '2', gap: '0.5',
  positive: 'Side 1 to Side 2', negative: 'Side 2 to Side 1',
}
const errorMessage = (error: unknown) => error instanceof Error ? error.message : 'Request failed. Please retry.'

export function PassagePanel({ surveyOnly = false, apiAvailable, pipelineStopped, controlPending, sessionId, onConfigurationBusyChange }: Props) {
  const [catalog, setCatalog] = useState<Catalog | null>(null)
  const [catalogError, setCatalogError] = useState<string | null>(null)
  const [catalogFresh, setCatalogFresh] = useState(false)
  const [loading, setLoading] = useState(false)
  const [selection, setSelection] = useState<ScopedSelection | null>(null)
  const [day, setDay] = useState<ScopedDate | null>(null)
  const [totals, setTotals] = useState<PassageTotals | null>(null)
  const [totalsError, setTotalsError] = useState<string | null>(null)
  const [totalsLoading, setTotalsLoading] = useState(false)
  const [drafts, setDrafts] = useState<Record<string, typeof emptyForm>>({})
  const [recoveries, setRecoveries] = useState<Record<string, PassageWriteRecovery>>({})
  const recoveryRef = useRef<Record<string, PassageWriteRecovery>>({})
  const [formError, setFormError] = useState<string | null>(null)
  const [mutation, setMutation] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [refresh, setRefresh] = useState(0)
  const [visible, setVisible] = useState(() => !document.hidden)
  const mutationController = useRef<AbortController | null>(null)
  const mounted = useRef(true)
  const cameraId = catalog?.camera?.id ?? null
  const form = cameraId ? drafts[cameraId] ?? emptyForm : emptyForm
  const recovery = cameraId ? recoveries[cameraId] : undefined
  const setForm = (value: typeof emptyForm) => {
    if (cameraId) setDrafts((current) => ({ ...current, [cameraId]: value }))
  }
  const updateRecovery = (id: string, value: PassageWriteRecovery | null) => {
    const next = { ...recoveryRef.current }
    if (value) next[id] = value
    else delete next[id]
    recoveryRef.current = next
    setRecoveries(next)
  }
  const selectedLine = selection?.cameraId === cameraId
    ? catalog?.lines?.items.find((line) => line.id === selection.lineId) ?? null : null
  const timezone = selectedLine?.config.timezone_name ?? catalog?.lines?.timezone_name ?? null
  const lineId = selectedLine?.id ?? null
  const date = day?.cameraId === cameraId && day?.timezone === timezone ? day?.date ?? '' : ''
  const shownTotals = totals?.line.id === lineId && totals?.line.camera_id === cameraId && totals?.date === date ? totals : null
  const canConfigure = apiAvailable && pipelineStopped && !controlPending && visible
    && !recovery && catalogFresh && catalogError === null && catalog?.lines?.configurable === true && cameraId !== null
  const ownership = useRef({ cameraId, canConfigure })
  ownership.current = { cameraId, canConfigure }

  useEffect(() => {
    mounted.current = true
    const visibilityChanged = () => setVisible(!document.hidden)
    document.addEventListener('visibilitychange', visibilityChanged)
    return () => {
      mounted.current = false
      mutationController.current?.abort()
      document.removeEventListener('visibilitychange', visibilityChanged)
    }
  }, [])

  useEffect(() => {
    onConfigurationBusyChange(mutation !== null)
    return () => onConfigurationBusyChange(false)
  }, [mutation, onConfigurationBusyChange])

  useEffect(() => {
    setFormError(null)
    setNotice(null)
    return () => mutationController.current?.abort()
  }, [cameraId])

  useEffect(() => {
    if (!apiAvailable || !pipelineStopped || controlPending || !visible) mutationController.current?.abort()
  }, [apiAvailable, pipelineStopped, controlPending, visible])

  useEffect(() => {
    if (!cameraId || !timezone) { setDay(null); return }
    setDay((current) => current?.cameraId === cameraId && current.timezone === timezone
      ? current : { cameraId, timezone, date: siteCalendarDate(timezone) })
  }, [cameraId, timezone])

  useEffect(() => {
    if (!apiAvailable) {
      setCatalogFresh(false)
      setCatalogError(null)
      setLoading(false)
      return
    }
    if (!visible || mutation !== null) return
    let active = true
    let timer = 0
    const controller = new AbortController()
    const load = async () => {
      setLoading(true)
      try {
        const registry = await getRegistryStatus(controller.signal)
        if (!active) return
        const camera = registry.active_camera
        if (!camera || camera.id !== registry.active_camera_id) {
          setCatalogFresh(false)
          setCatalog({ camera: null, lines: null })
          setSelection(null)
          setDay(null)
        } else {
          const lines = await getCountingLines(camera.id, controller.signal)
          if (!active) return
          if (!passageCatalogMatches(camera.id, lines)) throw new Error('Counting-line response belongs to another camera. Retry to refresh the selection.')
          siteCalendarDate(lines.timezone_name)
          setCatalog({ camera, lines })
          setCatalogFresh(true)
          const pending = recoveryRef.current[camera.id]
          if (pending) {
            const confirmed = reconcilePassageWrite(pending.intent, lines)
            if (confirmed) {
              updateRecovery(camera.id, null)
              setSelection({ cameraId: camera.id, lineId: confirmed.id })
              setFormError(null)
              setNotice('The dispatched change is confirmed in refreshed server state. Your draft is preserved; it was not submitted again.')
            } else if (!pending.reviewedCatalog) updateRecovery(camera.id, { ...pending, reviewedCatalog: true })
          }
          setSelection((current) => current?.cameraId === camera.id && lines.items.some((line) => line.id === current.lineId)
            ? current : { cameraId: camera.id, lineId: (lines.items.find((line) => line.enabled) ?? lines.items[0])?.id ?? '' })
        }
        setCatalogError(null)
      } catch (error) {
        if (active && !controller.signal.aborted) {
          setCatalogFresh(false)
          setCatalogError(errorMessage(error))
        }
      } finally {
        if (active) {
          setLoading(false)
          timer = window.setTimeout(() => { void load() }, 5_000)
        }
      }
    }
    void load()
    return () => { active = false; controller.abort(); window.clearTimeout(timer) }
  }, [apiAvailable, pipelineStopped, controlPending, visible, mutation, refresh])

  useEffect(() => {
    setTotals(null)
    setTotalsError(null)
    setTotalsLoading(false)
    if (!apiAvailable || !visible || !cameraId || !lineId || !date || mutation !== null) return
    let active = true
    let timer = 0
    const controller = new AbortController()
    const load = async () => {
      setTotalsLoading(true)
      try {
        const result = await getPassageTotals(lineId, date, controller.signal)
        if (!active) return
        if (result.line.id !== lineId || result.line.camera_id !== cameraId || result.date !== date) {
          throw new Error('Passage totals do not match the selected camera, revision and date. Retry to refresh.')
        }
        setTotals(result)
        setTotalsError(null)
      } catch (error) {
        if (active && !controller.signal.aborted) { setTotals(null); setTotalsError(errorMessage(error)) }
      } finally {
        if (active) {
          setTotalsLoading(false)
          timer = window.setTimeout(() => { void load() }, 5_000)
        }
      }
    }
    void load()
    return () => { active = false; controller.abort(); window.clearTimeout(timer) }
  }, [apiAvailable, cameraId, lineId, date, sessionId, visible, mutation, refresh])

  const mutate = async (description: string, intent: PassageWriteIntent, operation: (signal: AbortSignal) => Promise<string | null>) => {
    if (!canConfigure || !cameraId || recoveryRef.current[cameraId] || mutationController.current) return
    const requestCameraId = cameraId
    const controller = new AbortController()
    mutationController.current = controller
    setMutation(description)
    setNotice(null)
    setFormError(null)
    let dispatched = false
    let writeResponded = false
    let confirmed = false
    let rejectedStatus: number | undefined
    try {
      const registry = await getRegistryStatus(controller.signal)
      if (controller.signal.aborted || !mounted.current || ownership.current.cameraId !== requestCameraId || !ownership.current.canConfigure) return
      if (registry.active_camera_id !== requestCameraId || registry.pipeline_running) throw new Error('The active camera or pipeline state changed. Refresh before configuring a line.')
      dispatched = true
      const newLineId = await operation(controller.signal)
      writeResponded = true
      if (controller.signal.aborted || !mounted.current || ownership.current.cameraId !== requestCameraId || !ownership.current.canConfigure) return
      const lines = await getCountingLines(requestCameraId, controller.signal)
      if (controller.signal.aborted || !mounted.current || ownership.current.cameraId !== requestCameraId || !ownership.current.canConfigure) return
      const saved = reconcilePassageWrite(intent, lines)
      if (!saved || (newLineId && saved.id !== newLineId)) throw new Error('The dispatched change could not be confirmed in the refreshed camera line list.')
      confirmed = true
      setCatalog((current) => current?.camera?.id === requestCameraId ? { ...current, lines } : current)
      setSelection({ cameraId: requestCameraId, lineId: saved.id })
      setNotice('Configuration confirmed by the server. It applies to future capture sessions; capture has not been started.')
    } catch (error) {
      rejectedStatus = !writeResponded && error instanceof ApiHttpError ? error.status : undefined
      if (mounted.current && ownership.current.cameraId === requestCameraId) {
        setFormError(writeRequiresReconciliation(dispatched, confirmed, rejectedStatus)
          ? 'Write outcome uncertain: the server may have committed the change before its response was lost. Further writes are locked while refreshed configuration is checked. Your draft is preserved.'
          : errorMessage(error))
      }
    } finally {
      if (mounted.current && writeRequiresReconciliation(dispatched, confirmed, rejectedStatus)) updateRecovery(requestCameraId, { intent, reviewedCatalog: false })
      if (mutationController.current === controller) {
        mutationController.current = null
        if (mounted.current) { setMutation(null); setRefresh((current) => current + 1) }
      }
    }
  }

  const saveLine = (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (['startX', 'startY', 'endX', 'endY'].some((key) => !form[key as keyof typeof form].trim())) {
      setFormError('Enter all four normalized coordinates. No line is configured automatically.')
      return
    }
    const start: [number, number] = [Number(form.startX), Number(form.startY)]
    const end: [number, number] = [Number(form.endX), Number(form.endY)]
    const invalid = lineGeometryError(start, end)
    if (invalid) { setFormError(invalid); return }
    const input: CountingLineInput = {
      name: form.name.trim(), start, end, deadband: Number(form.deadband), stable_observations: Number(form.stable),
      max_gap_seconds: Number(form.gap), positive_label: form.positive.trim(), negative_label: form.negative.trim(),
    }
    void mutate('Saving revision…', { cameraId: cameraId!, kind: 'create', input, previousIds: catalog?.lines?.items.map((line) => line.id) ?? [] }, async (signal) => {
      const result = await createCountingLine(cameraId!, input, signal)
      if (result.line.camera_id !== cameraId) throw new Error('Saved line response belongs to another camera. Refresh before continuing.')
      return result.line.id
    })
  }

  const copySelected = () => {
    if (!selectedLine) return
    const config = selectedLine.config
    setForm({ name: selectedLine.name, startX: String(config.start[0]), startY: String(config.start[1]), endX: String(config.end[0]), endY: String(config.end[1]),
      deadband: String(config.deadband), stable: String(config.stable_observations), gap: String(config.max_gap_seconds), positive: config.positive_label, negative: config.negative_label })
    setFormError(null)
  }
  const previewStart: [number, number] = [form.startX.trim() ? Number(form.startX) : NaN, form.startY.trim() ? Number(form.startY) : NaN]
  const previewEnd: [number, number] = [form.endX.trim() ? Number(form.endX) : NaN, form.endY.trim() ? Number(form.endY) : NaN]
  const previewValid = lineGeometryError(previewStart, previewEnd) === null

  return (
    <section className="panel passage-panel" aria-labelledby="passage-heading">
      <div className="panel-heading">
        <div><p className="eyebrow">Configured line crossings</p><h2 id="passage-heading">Vehicle passages</h2></div>
        <button className="button button--secondary passage-refresh" type="button" disabled={!apiAvailable || loading || mutation !== null} onClick={() => setRefresh((value) => value + 1)}><Icon name="refresh" size={16} />Refresh passages</button>
      </div>
      <p className="passage-note">Every stable crossing counts, including return crossings. Passage events are not unique vehicles, turning movements, or validated LV/MV/HV classes.</p>
      <details className="passage-rules">
        <summary>How crossings are counted</summary>
        <ul>
          <li>A crossing is measured at the bottom-centre of each vehicle box as it passes the line.</li>
          <li>Only <span className="ns-mono">car</span>, <span className="ns-mono">motorcycle</span>, <span className="ns-mono">bus</span> and <span className="ns-mono">truck</span> detections count. People and bicycles are still tracked but never counted.</li>
          {!surveyOnly && <li>A crossing needs <strong className="ns-mono">{selectedLine?.config.stable_observations ?? form.stable}</strong> stable observations, a deadband of <strong className="ns-mono">{selectedLine?.config.deadband ?? form.deadband}</strong> normalized units and at most <strong className="ns-mono">{selectedLine?.config.max_gap_seconds ?? form.gap} s</strong> between observations.</li>}
          <li>Every stable crossing counts, so a vehicle that comes back is counted again.</li>
          <li>Passages are not unique vehicles, turning movements or LV/MV/HV study classes.</li>
        </ul>
        {!surveyOnly && <p className="passage-note">{selectedLine ? `Values from the selected revision, ${selectedLine.name} v${selectedLine.version}.` : 'Values from the new-line form below; nothing is saved until you save a revision.'}</p>}
      </details>
      {!apiAvailable && <p role="status">API unavailable. Passage configuration and counts are unknown. Your camera drafts are preserved; editing is locked.</p>}
      {catalogError && <p className="notice notice--error" role="alert">Could not refresh passage configuration: {catalogError}. Retained configuration may be stale; editing is locked. Your camera drafts are preserved.</p>}
      {!catalog ? apiAvailable && !catalogError && <p role="status">Loading passage configuration…</p>
            : !catalog.camera ? <p role="status">Activate a registered camera to configure a counting line. No line is created automatically.</p>
              : <>
                <p className="passage-scope"><strong>{catalog.camera.site_name} · {catalog.camera.name}</strong> · Site timezone: {catalog.lines?.timezone_name}</p>
                {notice && <p className="notice" role="status">{notice}</p>}
                {formError && <p id="passage-form-error" className="notice notice--error" role="alert">{formError}</p>}
                {recovery && <div className="notice notice--warning" role="status"><strong><StatusChip state="warning" label="Write outcome uncertain · further writes locked." /></strong><p>The dispatched configuration may have committed. Refresh the line list to check its revision and enabled state. Your draft has not been resubmitted.</p>{recovery.reviewedCatalog ? <><p>A fresh list was received, but no matching change is confirmed. Review the revisions before allowing another write. The original request may still finish.</p><button className="button button--secondary" type="button" disabled={!apiAvailable || !catalogFresh || loading || catalogError !== null || !visible || !pipelineStopped || controlPending} onClick={() => { updateRecovery(cameraId!, null); setFormError(null); setNotice('You acknowledged the refreshed line list. No request was retried; review the draft before saving another revision.') }}>I reviewed the refreshed list; allow another write</button></> : <p>Waiting for a fresh authoritative line list…</p>}</div>}
                {catalog.lines?.items.length === 0 && <p className="notice" role="status">Unconfigured: this camera has no counting line. No passage counts are available.</p>}
                {catalog.lines && catalog.lines.items.length > 0 && <>
                  <div className="passage-controls">
                    <label>Line revision<select value={lineId ?? ''} onChange={(event) => setSelection({ cameraId: cameraId!, lineId: event.target.value })} disabled={mutation !== null}>
                      {catalog.lines.items.map((line) => <option key={line.id} value={line.id}>{line.name} · v{line.version} · {line.enabled ? 'Enabled' : 'Disabled'}</option>)}
                    </select></label>
                    <label>Site calendar date · {timezone}<input type="date" value={date} required onChange={(event) => setDay({ cameraId: cameraId!, timezone: timezone!, date: event.target.value })} /></label>
                  </div>
                  {selectedLine && <div className="passage-line-summary">
                    <LineSchematic start={selectedLine.config.start} end={selectedLine.config.end} />
                    <div><div className="passage-line-title"><h3>{selectedLine.name} · version {selectedLine.version}</h3><StatusChip state={selectedLine.enabled ? 'ok' : 'off'} label={selectedLine.enabled ? 'Enabled' : 'Disabled'} /></div>
                      <p>Negative → positive: <strong>{selectedLine.config.positive_label}</strong><br />Positive → negative: <strong>{selectedLine.config.negative_label}</strong></p>
                      {!surveyOnly && <p>Bottom-center anchor · {selectedLine.config.stable_observations} stable observations · deadband {selectedLine.config.deadband} · maximum observation gap {selectedLine.config.max_gap_seconds} s. Revision timezone: {selectedLine.config.timezone_name}.</p>}
                      <p>{selectedLine.enabled ? 'Enabled for future sessions.' : 'Disabled for future sessions; historical counts remain scoped to this revision.'}</p>
                      <button className="button button--secondary" type="button" disabled={!canConfigure || mutation !== null} onClick={() => void mutate('Updating enabled state…', { cameraId: cameraId!, kind: 'enabled', lineId: selectedLine.id, enabled: !selectedLine.enabled }, async (signal) => {
                        await setCountingLineEnabled(selectedLine.id, !selectedLine.enabled, signal)
                        return selectedLine.id
                      })}>{selectedLine.enabled ? 'Disable revision' : 'Enable revision'}</button>
                    </div>
                  </div>}
                  {!date && <p role="status">Choose a site calendar date to view counts.</p>}
                  {totalsLoading && <p className="passage-note" role="status">Refreshing passage counts…</p>}
                  {totalsError && <p className="notice notice--error" role="alert">Could not load passage counts: {totalsError}</p>}
                  {shownTotals && <div className="passage-results">
                    <p className="notice notice--warning"><strong>Provisional · {shownTotals.daily.coverage === 'none' ? 'no observed coverage' : 'partial observed coverage'}.</strong> An observed zero is not a verified zero for the whole interval. Stopped capture, interruptions and work not yet committed can leave gaps; late events can revise counts.</p>
                    <p className="passage-note">{shownTotals.date} · {shownTotals.timezone_name} · as of {shownTotals.as_of}. All intervals are start-inclusive and end-exclusive. Local offsets and UTC bounds distinguish repeated daylight-saving hours.</p>
                    <PassageTable title="Daily passages" buckets={[shownTotals.daily]} line={shownTotals.line} />
                    <details><summary>Hourly passages</summary><PassageTable title="Hourly passages" buckets={shownTotals.hourly} line={shownTotals.line} /></details>
                    <details><summary>15-minute passages</summary><PassageTable title="15-minute passages" buckets={shownTotals.intervals_15m} line={shownTotals.line} /></details>
                  </div>}
                </>}
                <details className="passage-config"><summary>{surveyOnly ? 'Set counting line' : 'Configure a new immutable line revision'}</summary>
                  <p className="passage-note">Saving the same name creates a new version and replaces its enabled revision. Existing sessions and counts retain their original version. At most eight lines can be enabled. Saving never starts capture.</p>
                  {!canConfigure && <p role="status">Configuration is locked. Capture and analysis must be stopped, with no control action pending, and the server must allow configuration.</p>}
                  <form onSubmit={saveLine} aria-describedby={formError ? 'passage-form-error' : 'passage-coordinate-help'}>
                    <fieldset disabled={!canConfigure || mutation !== null}>
                      <legend>{surveyOnly ? 'Counting line and directions' : 'Directed line geometry and stability'}</legend>
                      {selectedLine && <button className="button button--secondary" type="button" onClick={copySelected}>Copy selected revision into form</button>}
                      <label>Line name<input required maxLength={120} value={form.name} onChange={(event) => setForm({ ...form, name: event.target.value })} /></label>
                      <p id="passage-coordinate-help" className="passage-note">Normalized coordinates: x runs left (0) to right (1); y runs top (0) to bottom (1). A → B sets the line orientation; a counted crossing moves between the labelled sides. The line must be at least 0.01 units long. This schematic is not a camera image; choose geometry for the actual camera view.</p>
                      <div className="passage-coordinates">{(['startX', 'startY', 'endX', 'endY'] as const).map((key, index) => <label key={key}>{['A · start x', 'A · start y', 'B · end x', 'B · end y'][index]}<input type="number" required min="0" max="1" step="any" value={form[key]} onChange={(event) => setForm({ ...form, [key]: event.target.value })} /></label>)}</div>
                      {previewValid && <LineSchematic start={previewStart} end={previewEnd} />}
                      <div className="passage-controls">
                        <label>Negative → positive label<input required maxLength={80} value={form.positive} onChange={(event) => setForm({ ...form, positive: event.target.value })} /></label>
                        <label>Positive → negative label<input required maxLength={80} value={form.negative} onChange={(event) => setForm({ ...form, negative: event.target.value })} /></label>
                        {!surveyOnly && <><label>Deadband (normalized)<input type="number" required min="0.0001" max="0.1" step="any" value={form.deadband} onChange={(event) => setForm({ ...form, deadband: event.target.value })} /></label>
                        <label>Stable observations<input type="number" required min="2" max="10" step="1" value={form.stable} onChange={(event) => setForm({ ...form, stable: event.target.value })} /></label>
                        <label>Maximum observation gap (seconds)<input type="number" required min="0.05" max="5" step="any" value={form.gap} onChange={(event) => setForm({ ...form, gap: event.target.value })} /></label></>}
                      </div>
                      <p className="passage-note">Eligible generic labels: car, motorcycle, bus, truck. Every stable repeat crossing counts. No LV/MV/HV mapping is applied.</p>
                      <button type="submit" className="ns-btn--primary">{mutation ?? 'Save new revision'}</button>
                    </fieldset>
                  </form>
                </details>
              </>}
      {!visible && <p className="passage-note" role="status">Passage refresh is paused while this tab is hidden.</p>}
    </section>
  )
}

function LineSchematic({ start, end }: { start: [number, number]; end: [number, number] }) {
  const id = useId().replaceAll(':', '')
  const dx = end[0] - start[0]
  const dy = end[1] - start[1]
  const length = Math.hypot(dx, dy)
  const center = [(start[0] + end[0]) * 50, (start[1] + end[1]) * 50]
  const inside = (value: number) => Math.max(7, Math.min(93, value))
  return <figure className="passage-schematic"><svg viewBox="-8 -8 116 116" role="img" aria-label={`Line orientation from A (${start.join(', ')}) to B (${end.join(', ')}); positive and negative sides are shown. Crossings move between these sides.`}>
    <defs><marker id={id} markerWidth="5" markerHeight="5" refX="4" refY="2.5" orient="auto"><path d="M0,0 L5,2.5 L0,5 Z" fill="currentColor" /></marker></defs>
    <rect className="passage-schematic__frame" width="100" height="100" />
    <path className="passage-schematic__grid" d="M50 0V100 M0 50H100" strokeDasharray="2 3" />
    <line className="passage-schematic__line" x1={start[0] * 100} y1={start[1] * 100} x2={end[0] * 100} y2={end[1] * 100} stroke="currentColor" strokeWidth="1.7" strokeDasharray="4 3" markerEnd={`url(#${id})`} />
    <text x={start[0] * 100} y={start[1] * 100 - 3}>A</text><text x={end[0] * 100} y={end[1] * 100 - 3}>B</text>
    <text className="passage-schematic__side" x={inside(center[0]! - dy / length * 17)} y={inside(center[1]! + dx / length * 17)}>+ side</text>
    <text className="passage-schematic__side" x={inside(center[0]! + dy / length * 17)} y={inside(center[1]! - dx / length * 17)}>− side</text>
  </svg><figcaption>Schematic only · A → B line orientation</figcaption></figure>
}

function PassageTable({ title, buckets, line }: { title: string; buckets: PassageBucket[]; line: CountingLine }) {
  return <div className="passage-table-wrap"><table className="passage-table"><caption>{title} · provisional observed crossings</caption>
    <thead><tr><th scope="col">Site start / UTC bounds</th><th scope="col">Coverage</th><th scope="col">Passages</th><th scope="col">− → +<small>{line.config.positive_label}</small></th><th scope="col">+ → −<small>{line.config.negative_label}</small></th>{labels.map((label) => <th scope="col" key={label}>{label}</th>)}<th scope="col">Analysed frames</th></tr></thead>
    <tbody>{buckets.map((bucket) => <tr key={bucket.start}>
      <th scope="row">{passageLocalLabel(bucket.local_start)}<small>UTC [{bucket.start}, {bucket.end})</small></th>
      <td>{bucket.coverage === 'none' ? 'No observations' : 'Partial · provisional'}</td>
      <td>{passageCountText(bucket.coverage, bucket.observed_count)}</td>
      <td>{passageCountText(bucket.coverage, bucket.directions.negative_to_positive)}</td><td>{passageCountText(bucket.coverage, bucket.directions.positive_to_negative)}</td>
      {labels.map((label) => <td key={label}>{passageCountText(bucket.coverage, bucket.by_label[label])}</td>)}
      <td>{bucket.analysed_frames.toLocaleString()}</td>
    </tr>)}</tbody>
  </table></div>
}
