import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { ApiHttpError, createTurningConfiguration, getRegistryCameras, getRegistryStatus, getTurningConfigurations, getTurningTotals, setTurningConfigurationEnabled } from './api'
import type { ApproachKey, PassageLabel, RegistryCamera, TurningBucket, TurningConfiguration, TurningConfigurationInput, TurningConfigurationsResponse, TurningPeak, TurningTotals } from './api'
import { siteCalendarDate } from './passagePresentation'
import { approachKeys, draftFromConfiguration, emptyTurningDraft, reconcileTurningWrite, turningCount, turningInput, turningScopeMatches, turningWriteRequiresReconciliation } from './turningPresentation'
import type { TurningDraft, TurningWriteIntent, TurningWriteRecovery } from './turningPresentation'
import { TurningDiagram } from './TurningDiagram'
import { Icon } from './ui/icons'
import { StatusChip } from './ui/StatusChip'
import './TurningPanel.css'

type Props = { surveyOnly?: boolean; apiAvailable: boolean; pipelineStopped: boolean; controlPending: boolean; sessionId: string | null; onConfigurationBusyChange: (busy: boolean) => void }
const labels: PassageLabel[] = ['car', 'motorcycle', 'bus', 'truck']
const message = (error: unknown) => error instanceof Error ? error.message : 'Request failed. Refresh and retry.'
const localTime = (iso: string, timezone: string) => new Intl.DateTimeFormat('en-GB', { timeZone: timezone, dateStyle: 'short', timeStyle: 'long' }).format(new Date(iso))

export function TurningPanel({ surveyOnly = false, apiAvailable, pipelineStopped, controlPending, sessionId, onConfigurationBusyChange }: Props) {
  const [cameras, setCameras] = useState<RegistryCamera[] | null>(null)
  const [cameraId, setCameraId] = useState('')
  const [cameraError, setCameraError] = useState<string | null>(null)
  const [catalog, setCatalog] = useState<TurningConfigurationsResponse | null>(null)
  const [catalogError, setCatalogError] = useState<string | null>(null)
  const [catalogLoading, setCatalogLoading] = useState(false)
  const [selection, setSelection] = useState<{ camera: string; id: string } | null>(null)
  const [day, setDay] = useState<{ camera: string; timezone: string; date: string } | null>(null)
  const [totals, setTotals] = useState<TurningTotals | null>(null)
  const [totalsLoading, setTotalsLoading] = useState(false)
  const [totalsError, setTotalsError] = useState<string | null>(null)
  const [drafts, setDrafts] = useState<Record<string, TurningDraft>>({})
  const [formError, setFormError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [mutation, setMutation] = useState<string | null>(null)
  const [recoveries, setRecoveries] = useState<Record<string, TurningWriteRecovery>>({})
  const recoveryRef = useRef<Record<string, TurningWriteRecovery>>({})
  const [refresh, setRefresh] = useState(0)
  const [visible, setVisible] = useState(() => !document.hidden)
  const mounted = useRef(true)
  const mutationController = useRef<AbortController | null>(null)
  const camera = cameras?.find((item) => item.id === cameraId) ?? null
  const currentCatalog = catalog?.camera_id === cameraId ? catalog : null
  const selected = selection?.camera === cameraId ? currentCatalog?.items.find((item) => item.id === selection.id) ?? null : null
  const timezone = selected?.config.timezone_name ?? currentCatalog?.timezone_name ?? null
  const date = day?.camera === cameraId && day.timezone === timezone ? day.date : ''
  const shownTotals = totals && selected && turningScopeMatches(totals, cameraId, selected.id, date) ? totals : null
  const draft = drafts[cameraId] ?? emptyTurningDraft()
  const recovery = recoveries[cameraId]
  const canConfigure = apiAvailable && pipelineStopped && !controlPending && visible && camera !== null && !cameraError && !catalogError && !recovery && currentCatalog?.configurable === true
  const ownership = useRef({ cameraId, canConfigure })
  ownership.current = { cameraId, canConfigure }
  const updateDraft = (value: TurningDraft) => setDrafts((current) => ({ ...current, [cameraId]: value }))
  const updateRecovery = (id: string, value: TurningWriteRecovery | null) => {
    const next = { ...recoveryRef.current }
    if (value) next[id] = value
    else delete next[id]
    recoveryRef.current = next
    setRecoveries(next)
  }

  useEffect(() => {
    mounted.current = true
    const changed = () => setVisible(!document.hidden)
    document.addEventListener('visibilitychange', changed)
    return () => { mounted.current = false; mutationController.current?.abort(); document.removeEventListener('visibilitychange', changed) }
  }, [])
  useEffect(() => { onConfigurationBusyChange(mutation !== null); return () => onConfigurationBusyChange(false) }, [mutation, onConfigurationBusyChange])
  useEffect(() => { setFormError(null); setNotice(null); return () => mutationController.current?.abort() }, [cameraId])
  useEffect(() => { if (!canConfigure) mutationController.current?.abort() }, [canConfigure])
  useEffect(() => {
    if (!cameraId || !timezone) return
    setDay((current) => current?.camera === cameraId && current.timezone === timezone ? current : { camera: cameraId, timezone, date: siteCalendarDate(timezone) })
  }, [cameraId, timezone])

  useEffect(() => {
    if (!apiAvailable || !visible || mutation) return
    let active = true
    let timer = 0
    const controller = new AbortController()
    const load = async () => {
      try {
        const result = await getRegistryCameras(controller.signal)
        if (!active) return
        setCameras(result.items)
        setCameraId((current) => result.items.some((item) => item.id === current) ? current : result.active_camera_id && result.items.some((item) => item.id === result.active_camera_id) ? result.active_camera_id : result.items[0]?.id ?? '')
        setCameraError(null)
      } catch (error) { if (active && !controller.signal.aborted) setCameraError(message(error)) }
      finally { if (active) timer = window.setTimeout(() => { void load() }, 5_000) }
    }
    void load()
    return () => { active = false; controller.abort(); window.clearTimeout(timer) }
  }, [apiAvailable, visible, mutation, refresh])

  useEffect(() => {
    if (!apiAvailable || !visible || !cameraId || mutation) { setCatalogLoading(false); return }
    let active = true
    let timer = 0
    const controller = new AbortController()
    setCatalogError(null)
    const load = async () => {
      setCatalogLoading(true)
      try {
        const result = await getTurningConfigurations(cameraId, controller.signal)
        if (!active) return
        if (result.camera_id !== cameraId || result.items.some((item) => item.camera_id !== cameraId)) throw new Error('Configuration response belongs to another camera. Refresh before continuing.')
        siteCalendarDate(result.timezone_name)
        setCatalog(result)
        setSelection((current) => current?.camera === cameraId && result.items.some((item) => item.id === current.id) ? current : { camera: cameraId, id: (result.items.find((item) => item.enabled) ?? result.items[0])?.id ?? '' })
        const pending = recoveryRef.current[cameraId]
        if (pending) {
          const confirmed = reconcileTurningWrite(pending.intent, result)
          if (confirmed) {
            updateRecovery(cameraId, null)
            setSelection({ camera: cameraId, id: confirmed.id })
            setFormError(null)
            setNotice('The dispatched change is now confirmed in refreshed server state. Your draft is preserved; it was not submitted again.')
          } else if (!pending.reviewedCatalog) updateRecovery(cameraId, { ...pending, reviewedCatalog: true })
        }
        setCatalogError(null)
      } catch (error) { if (active && !controller.signal.aborted) setCatalogError(message(error)) }
      finally { if (active) { setCatalogLoading(false); timer = window.setTimeout(() => { void load() }, 5_000) } }
    }
    void load()
    return () => { active = false; controller.abort(); window.clearTimeout(timer) }
  }, [apiAvailable, visible, cameraId, pipelineStopped, controlPending, mutation, refresh])

  const configurationId = selected?.id ?? ''
  useEffect(() => {
    setTotals(null); setTotalsError(null); setTotalsLoading(false)
    if (!apiAvailable || !visible || !cameraId || !configurationId || !date || mutation) return
    let active = true
    let timer = 0
    const controller = new AbortController()
    const load = async () => {
      setTotalsLoading(true)
      try {
        const result = await getTurningTotals(configurationId, date, controller.signal)
        if (!active) return
        if (!turningScopeMatches(result, cameraId, configurationId, date)) throw new Error('Totals do not match this camera, revision and day. Refresh before continuing.')
        setTotals(result); setTotalsError(null)
      } catch (error) { if (active && !controller.signal.aborted) setTotalsError(message(error)) }
      finally { if (active) { setTotalsLoading(false); timer = window.setTimeout(() => { void load() }, 5_000) } }
    }
    void load()
    return () => { active = false; controller.abort(); window.clearTimeout(timer) }
  }, [apiAvailable, visible, cameraId, configurationId, date, sessionId, mutation, refresh])

  const mutate = async (description: string, intent: TurningWriteIntent, operation: (signal: AbortSignal) => Promise<{ configuration: TurningConfiguration }>) => {
    if (!canConfigure || mutationController.current) return
    const requestCamera = cameraId
    const controller = new AbortController()
    mutationController.current = controller
    setMutation(description); setFormError(null); setNotice(null)
    let dispatched = false
    let writeResponded = false
    let confirmed = false
    let rejectedStatus: number | undefined
    try {
      const status = await getRegistryStatus(controller.signal)
      if (controller.signal.aborted || !mounted.current || ownership.current.cameraId !== requestCamera || !ownership.current.canConfigure) return
      if (status.pipeline_running) throw new Error('Capture or analysis is running. Stop both before changing configuration.')
      dispatched = true
      const result = await operation(controller.signal)
      writeResponded = true
      if (controller.signal.aborted || !mounted.current || ownership.current.cameraId !== requestCamera || !ownership.current.canConfigure) return
      if (result.configuration.camera_id !== requestCamera) throw new Error('Saved response belongs to another camera. Refresh to confirm its state.')
      const refreshed = await getTurningConfigurations(requestCamera, controller.signal)
      if (controller.signal.aborted || !mounted.current || ownership.current.cameraId !== requestCamera) return
      if (refreshed.camera_id !== requestCamera || !refreshed.items.some((item) => item.id === result.configuration.id)) throw new Error('Saved revision could not be confirmed in the camera configuration list.')
      confirmed = true
      setCatalog(refreshed); setSelection({ camera: requestCamera, id: result.configuration.id })
      setNotice('Configuration confirmed by the server. Future sessions use the enabled revision. Capture remains stopped.')
    } catch (error) {
      rejectedStatus = !writeResponded && error instanceof ApiHttpError ? error.status : undefined
      if (mounted.current && ownership.current.cameraId === requestCamera) setFormError(turningWriteRequiresReconciliation(dispatched, confirmed, rejectedStatus) ? 'Write outcome uncertain: the server may have committed the change before its response was lost. Further writes are locked while refreshed configuration is checked. Your draft is preserved.' : message(error))
    } finally {
      if (mounted.current && turningWriteRequiresReconciliation(dispatched, confirmed, rejectedStatus)) updateRecovery(requestCamera, { intent, reviewedCatalog: false })
      if (mutationController.current === controller) { mutationController.current = null; if (mounted.current) { setMutation(null); setRefresh((value) => value + 1) } }
    }
  }
  const save = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    let input: TurningConfigurationInput
    try { input = turningInput(draft) } catch (error) { setFormError(message(error)); return }
    void mutate('Saving revision…', { cameraId, kind: 'create', input, previousIds: currentCatalog?.items.map((item) => item.id) ?? [] }, (signal) => createTurningConfiguration(cameraId, input, signal))
  }

  return <section className="panel turning-panel" aria-labelledby="turning-heading">
    <div className="panel-heading"><div><p className="eyebrow">Configured junction traversals</p><h2 id="turning-heading">Turning movements</h2></div><button type="button" className="button--secondary turning-refresh" disabled={!apiAvailable || catalogLoading || mutation !== null} onClick={() => setRefresh((value) => value + 1)}><Icon name="refresh" size={16} />Refresh turning report</button></div>
    <p className="turning-note">Observed entry → exit pairs count when an exit is confirmed and are assigned to their entry time. Generic classes at completion; LV/MV/HV not validated. Unresolved traversals are not confirmed zero.</p>
    {!apiAvailable && <p className="notice notice--error" role="status">API unavailable. Any retained report is stale; configuration is locked. Your draft is preserved.</p>}
    {!visible && <p role="status">Updates paused while this tab is hidden. Retained values may be stale.</p>}
    {cameraError && <p className="notice notice--error" role="alert">Camera list could not refresh: {cameraError}. Retained selection may be stale.</p>}
    {!cameras && apiAvailable && !cameraError && <p role="status">Loading registered cameras…</p>}
    {cameras?.length === 0 && <p role="status">No registered cameras. Register a camera before configuring turning movements.</p>}
    {cameras && cameras.length > 0 && <>
      <label>Report camera · includes inactive and historical cameras<select value={cameraId} disabled={mutation !== null} onChange={(event) => setCameraId(event.target.value)}>{cameras.map((item) => <option key={item.id} value={item.id}>{item.site_name} · {item.name} · {item.is_active ? 'active for capture' : 'inactive'}{!item.is_enabled ? ' · disabled' : ''}</option>)}</select></label>
      <p className="turning-note">This selection only changes the report. Camera activation remains in Sites and cameras; no geometry or capture is configured automatically.</p>
      {catalogLoading && !currentCatalog && <p role="status">Loading turning configurations…</p>}
      {catalogError && <p className="notice notice--error" role="alert">Configuration list could not refresh: {catalogError}. Retained configuration may be stale; editing is locked.</p>}
      {currentCatalog && <>
        <p className="turning-scope"><strong>{camera?.site_name} · {camera?.name}</strong> · Camera ID: {cameraId} · Site timezone: {timezone}</p>
        {notice && <p className="notice" role="status">{notice}</p>}
        {formError && <p id="turning-form-error" className="notice notice--error" role="alert">{formError}</p>}
        {recovery && <div className="notice notice--warning" role="status"><strong><StatusChip state="warning" label="Write outcome uncertain · further writes locked." /></strong><p>The dispatched request may have committed. Refresh the configuration list to check the revision and enabled state; the draft has not been resubmitted.</p>{recovery.reviewedCatalog ? <><p>A fresh list was received, but no matching change is confirmed. Review the revisions above before allowing another write. The original request may still finish.</p><button type="button" className="button--secondary" disabled={!apiAvailable || catalogLoading || catalogError !== null} onClick={() => { updateRecovery(cameraId, null); setFormError(null); setNotice('You acknowledged the refreshed configuration list. No request was retried; review the draft before saving another revision.') }}>I reviewed the refreshed list; allow another write</button></> : <p>Waiting for a fresh authoritative configuration list…</p>}</div>}
        {currentCatalog.items.length === 0 && <p className="notice" role="status">Unconfigured: this camera has no turning revision. No turning counts are available.</p>}
        {currentCatalog.items.length > 0 && <>
          <div className="turning-controls"><label>Turning configuration revision<select value={configurationId} disabled={mutation !== null} onChange={(event) => setSelection({ camera: cameraId, id: event.target.value })}>{currentCatalog.items.map((item) => <option key={item.id} value={item.id}>{item.name} · v{item.version} · {item.enabled ? 'Enabled' : 'Disabled'}</option>)}</select></label><label>Site calendar date · {timezone}<input type="date" required value={date} onChange={(event) => setDay({ camera: cameraId, timezone: timezone!, date: event.target.value })} /></label></div>
          {selected && <>
            <div className="turning-summary"><h3>{selected.name} · v{selected.version}</h3><StatusChip state={selected.enabled ? 'ok' : 'off'} label={selected.enabled ? 'Enabled for future sessions' : 'Disabled; historical report available'} /><button type="button" className="button--secondary" disabled={!canConfigure || mutation !== null} onClick={() => void mutate('Updating revision…', { cameraId, kind: 'enabled', configurationId: selected.id, enabled: !selected.enabled }, (signal) => setTurningConfigurationEnabled(selected.id, !selected.enabled, signal))}>{selected.enabled ? 'Disable revision' : 'Enable revision'}</button></div>
            <p className="turning-note">{!surveyOnly && <>Revision ID: {selected.id} · SHA256: {selected.config_sha256}<br /></>}AM {selected.config.peak_periods.am.start}–{selected.config.peak_periods.am.end} · PM {selected.config.peak_periods.pm.start}–{selected.config.peak_periods.pm.end} · {selected.config.peak_step_minutes === 15 ? 'Rolling 60-minute candidates, stepping 15 minutes' : 'Fixed clock-hour candidates, stepping 60 minutes'} · {selected.config.timezone_name}</p>
          </>}
          {!date && <p role="status">Choose a site calendar date to load this revision’s report.</p>}
          {totalsLoading && <p className="turning-note" role="status">Refreshing committed turning counts…</p>}
          {totalsError && <p className="notice notice--error" role="alert">Counts could not refresh: {totalsError}. Any retained values below are stale.</p>}
          {shownTotals && <TurningResults key={`${configurationId}:${date}`} totals={shownTotals} />}
        </>}
        <details className="turning-config"><summary>{surveyOnly ? 'Set turning gates' : 'Configure a new immutable turning revision'}</summary>
          <p className="turning-note">Select 2–4 approaches, enter one finite bidirectional gate for each, and assign explicit routes. Keys are operator schematic labels, not camera-derived compass bearings. Gates cannot touch or overlap. Saving creates an enabled revision and disables the previous enabled revision for this camera. Existing sessions retain their pinned revision. Saving never starts capture.</p>
          {!canConfigure && <p role="status">Configuration locked: capture and analysis must be stopped, no control action may be pending, and the local server must allow changes.</p>}
          <form onSubmit={save} aria-describedby={formError ? 'turning-form-error' : 'turning-coordinate-help'}>
            <fieldset disabled={!canConfigure || mutation !== null}><legend>Revision and approach gates</legend>
              {selected && <button type="button" className="button--secondary" onClick={() => { updateDraft(draftFromConfiguration(selected)); setFormError(null) }}>Copy selected revision into draft</button>}
              <label>Configuration name<input required maxLength={120} value={draft.name} onChange={(event) => updateDraft({ ...draft, name: event.target.value })} /></label>
              <p id="turning-coordinate-help" className="turning-note">Camera image coordinates: x is left (0) → right (1); y is top (0) → bottom (1). A → B orients the gate. Entering direction is the signed-side crossing into the junction; the opposite direction is exiting. Each gate must be at least 0.01 normalized units long.</p>
              {approachKeys.map((key) => {
                const a = draft.approaches[key]
                const updateApproach = (change: Partial<typeof a>) => updateDraft({ ...draft, approaches: { ...draft.approaches, [key]: { ...a, ...change } } })
                return <fieldset key={key}><legend>{key} approach</legend><label className="turning-checkbox"><input type="checkbox" checked={a.included} onChange={(event) => updateApproach({ included: event.target.checked })} />Include {key} approach</label>
                  {a.included && <><label>{key} road label<input required maxLength={80} value={a.label} onChange={(event) => updateApproach({ label: event.target.value })} /></label><div className="turning-coordinates">{(['startX', 'startY', 'endX', 'endY'] as const).map((coordinate, index) => <label key={coordinate}>{key} · {['A x', 'A y', 'B x', 'B y'][index]}<input type="number" required min="0" max="1" step="any" value={a[coordinate]} onChange={(event) => updateApproach({ [coordinate]: event.target.value })} /></label>)}</div><label>{key} entering direction<select required value={a.direction} onChange={(event) => updateApproach({ direction: event.target.value as typeof a.direction })}><option value="">Choose entering direction</option><option value="negative_to_positive">Negative → positive (exit is positive → negative)</option><option value="positive_to_negative">Positive → negative (exit is negative → positive)</option></select></label></>}
                </fieldset>
              })}
            </fieldset>
            <fieldset disabled={!canConfigure || mutation !== null}><legend>Explicit directed routes · maximum 12 · no U-turns</legend>
              <p className="turning-note">Only assigned routes are counted. Left, through and right semantics come from the operator; they are never inferred from the schematic.</p>
              {approachKeys.filter((key) => draft.approaches[key].included).flatMap((from) => approachKeys.filter((to) => to !== from && draft.approaches[to].included).map((to) => <label key={`${from}:${to}`}>{from} → {to}<select value={draft.routes[`${from}:${to}`] ?? ''} onChange={(event) => updateDraft({ ...draft, routes: { ...draft.routes, [`${from}:${to}`]: event.target.value as '' | 'left' | 'through' | 'right' } })}><option value="">Not configured</option><option value="left">Left</option><option value="through">Through</option><option value="right">Right</option></select></label>))}
            </fieldset>
            <fieldset disabled={!canConfigure || mutation !== null}><legend>{surveyOnly ? 'Peak periods · site local time' : 'Stability and peak periods · site local time'}</legend><div className="turning-controls">
              {!surveyOnly && ([{ key: 'deadband', label: 'Deadband (normalized)', min: .0001, max: .1, step: 'any' }, { key: 'stable', label: 'Stable observations', min: 2, max: 10, step: '1' }, { key: 'gap', label: 'Maximum observation gap (seconds)', min: .05, max: 5, step: 'any' }, { key: 'traversal', label: 'Maximum traversal (seconds)', min: 1, max: 600, step: 'any' }] as const).map((field) => <label key={field.key}>{field.label}<input type="number" required min={field.min} max={field.max} step={field.step} value={draft[field.key]} onChange={(event) => updateDraft({ ...draft, [field.key]: event.target.value })} /></label>)}
              {([{ key: 'amStart', label: 'AM period start' }, { key: 'amEnd', label: 'AM period end' }, { key: 'pmStart', label: 'PM period start' }, { key: 'pmEnd', label: 'PM period end' }] as const).map((field) => <label key={field.key}>{field.label} · HH:MM<input type="text" inputMode="numeric" placeholder={field.key.endsWith('End') ? 'HH:MM (24:00 allowed)' : 'HH:MM'} required maxLength={5} value={draft[field.key]} onChange={(event) => updateDraft({ ...draft, [field.key]: event.target.value })} /></label>)}
              {!surveyOnly && <label>Peak candidate stepping<select required value={draft.peakStep} onChange={(event) => updateDraft({ ...draft, peakStep: event.target.value as TurningDraft['peakStep'] })}><option value="15">Rolling 60-minute windows · step 15 minutes (default)</option><option value="60">Advanced: fixed clock-hour windows · step 60 minutes</option></select></label>}
            </div><p className="turning-note">Confirmed default: rolling 60-minute windows stepped every 15 minutes. Periods use quarter-hour boundaries (00, 15, 30 or 45 minutes), span at least 60 minutes within one local day, and may end at 24:00. A candidate must fit entirely inside its period and have observations in every constituent 15-minute interval. Candidates remain provisional. Site searches this camera’s junction over its local day.</p></fieldset>
            <button type="submit" className="ns-btn--primary" disabled={!canConfigure || mutation !== null}>{mutation ?? 'Save new enabled revision'}</button>
          </form>
        </details>
      </>}
    </>}
  </section>
}

function TurningResults({ totals }: { totals: TurningTotals }) {
  const [scope, setScope] = useState('daily')
  const [entry, setEntry] = useState<ApproachKey | 'all'>('all')
  let bucket: TurningBucket | TurningPeak = totals.daily
  if (scope.startsWith('peak:')) bucket = totals.peaks[scope.slice(5) as 'am' | 'pm' | 'site']
  if (scope.startsWith('hour:')) bucket = totals.hourly[Number(scope.slice(5))] ?? totals.daily
  if (scope.startsWith('atom:')) bucket = totals.intervals_15m[Number(scope.slice(5))] ?? totals.daily
  const peak = 'status' in bucket ? bucket : null
  const start = peak ? peak.window_start : (bucket as TurningBucket).start
  const end = peak ? peak.window_end : (bucket as TurningBucket).end
  const config = totals.configuration
  const road = (key: ApproachKey) => config.config.approaches.find((item) => item.key === key)?.label ?? key
  const routes = config.config.routes.filter((route) => entry === 'all' || route.from_approach === entry)
  return <div className="turning-results">
    <p className="notice notice--warning"><strong>Provisional · {bucket.coverage === 'none' ? 'no observed coverage' : 'partial observed coverage'}.</strong> Missing intervals are unavailable (—), never inferred zeros. Observed zero means no completed events in observed frames. Gaps and late confirmations can revise counts and candidates; no true peak is certified.</p>
    <p className="turning-note">{totals.date} · {totals.timezone_name} · snapshot as of {totals.as_of} · Counted at entry time. All bounds are start-inclusive and end-exclusive. Generic model classes at completion, unvalidated for LV/MV/HV.</p>
    <div className="turning-controls"><label>Displayed report window<select value={scope} onChange={(event) => setScope(event.target.value)}><option value="daily">Daily movements</option><optgroup label="Provisional 60-minute peak candidates"><option value="peak:am">AM candidate · {config.config.peak_periods.am.start}–{config.config.peak_periods.am.end}</option><option value="peak:pm">PM candidate · {config.config.peak_periods.pm.start}–{config.config.peak_periods.pm.end}</option><option value="peak:site">Site candidate · this camera’s local day</option></optgroup><optgroup label="Hourly windows">{totals.hourly.map((item, index) => <option key={item.start} value={`hour:${index}`}>{item.local_start}</option>)}</optgroup><optgroup label="15-minute windows">{totals.intervals_15m.map((item, index) => <option key={item.start} value={`atom:${index}`}>{item.local_start}</option>)}</optgroup></select></label><label>Junction overview or entry detail<select value={entry} onChange={(event) => setEntry(event.target.value as ApproachKey | 'all')}><option value="all">Whole junction · all configured approaches and routes</option>{config.config.approaches.map((a) => <option key={a.key} value={a.key}>{a.key} · {a.label}</option>)}</select></label></div>
    {peak?.status === 'no_candidate' ? <p className="notice" role="status">No eligible {peak.period.toUpperCase()} candidate · Count: — · Window: unavailable. {peak.reason ?? 'Insufficient observed intervals for a full 60-minute candidate.'}</p> : <p className="turning-scope"><strong>{peak ? `Provisional ${peak.period.toUpperCase()} candidate` : 'Selected window'} · Total {turningCount(bucket.coverage, bucket.observed_count)}</strong><br />{start && end ? <>{localTime(start, totals.timezone_name)} → {localTime(end, totals.timezone_name)} · {totals.timezone_name}<br />Exact bounds: [{start}, {end})</> : 'Window unavailable'}</p>}
    <div className={`turning-route-layout ${entry === 'all' ? 'turning-route-layout--overview' : ''}`}><div className={entry === 'all' ? 'turning-diagram-grid' : ''}>{(entry === 'all' ? config.config.approaches.map((a) => a.key) : [entry]).map((key) => <TurningDiagram key={key} configuration={config} routes={bucket.routes} entry={key} coverage={peak?.status === 'no_candidate' ? 'none' : bucket.coverage} />)}</div><div className="turning-table-wrap" role="region" aria-label="Turning route counts" tabIndex={0}><table className="turning-table turning-table--counts"><caption>{entry === 'all' ? 'Whole junction · all configured routes' : `Routes entering from ${entry} · ${road(entry)}`} · {peak?.status === 'no_candidate' ? 'no eligible candidate' : `${bucket.coverage} coverage`}</caption><thead><tr><th scope="col">Route / turn</th><th scope="col">Observed</th>{labels.map((label) => <th scope="col" key={label}>{label}</th>)}</tr></thead><tbody>{routes.map((route) => {
      const count = bucket.routes.find((item) => item.from_approach === route.from_approach && item.to_approach === route.to_approach)
      const available = peak?.status !== 'no_candidate' && bucket.coverage !== 'none'
      return <tr key={`${route.from_approach}:${route.to_approach}`}><th scope="row">{route.from_approach} → {route.to_approach} · {route.turn}<small>{road(route.from_approach)} → {road(route.to_approach)}</small></th><td>{turningCount(available ? 'partial' : 'none', count?.observed_count ?? null)}</td>{labels.map((label) => <td key={label}>{turningCount(available ? 'partial' : 'none', count?.by_label[label] ?? null)}</td>)}</tr>
    })}</tbody></table>{routes.length === 0 && <p className="turning-note">No routes are configured from this entry approach.</p>}</div></div>
    <details><summary>Road labels and gate definitions · accessible schematic equivalent</summary><div className="turning-table-wrap" role="region" aria-label="Approach definitions" tabIndex={0}><table className="turning-table"><caption>Operator labels, not geographic calibration</caption><thead><tr><th scope="col">Key / road label</th><th scope="col">Finite gate A → B</th><th scope="col">Entering / exiting</th></tr></thead><tbody>{config.config.approaches.map((a) => <tr key={a.key}><th scope="row">{a.key}<small>{a.label}</small></th><td>[{a.start.join(', ')}] → [{a.end.join(', ')}]</td><td>{a.enter_direction === 'negative_to_positive' ? 'Enter − → +; exit + → −' : 'Enter + → −; exit − → +'}</td></tr>)}</tbody></table></div></details>
    <details><summary>All hourly totals</summary><IntervalTable title="Hourly movement totals" buckets={totals.hourly} /></details>
    <details><summary>All 15-minute totals · missing intervals remain explicit</summary><IntervalTable title="15-minute movement totals" buckets={totals.intervals_15m} /></details>
  </div>
}

function IntervalTable({ title, buckets }: { title: string; buckets: TurningBucket[] }) {
  return <div className="turning-table-wrap" role="region" aria-label={title} tabIndex={0}><table className="turning-table turning-table--intervals"><caption>{title} · entry-time bounds [start, end)</caption><thead><tr><th scope="col">Local start / exact bounds</th><th scope="col">Coverage / frames</th><th scope="col">Observed</th>{labels.map((label) => <th scope="col" key={label}>{label}</th>)}</tr></thead><tbody>{buckets.map((bucket) => <tr key={bucket.start}><th scope="row">{bucket.local_start}<small>[{bucket.start}, {bucket.end})</small></th><td>{bucket.coverage === 'none' ? 'None · unavailable' : 'Partial'}<small>{bucket.analysed_frames.toLocaleString()} analysed frames</small></td><td>{turningCount(bucket.coverage, bucket.observed_count)}</td>{labels.map((label) => <td key={label}>{turningCount(bucket.coverage, bucket.by_label[label])}</td>)}</tr>)}</tbody></table></div>
}
