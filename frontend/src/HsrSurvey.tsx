import { useRef, useState } from 'react'
import { Icon } from './ui/icons'
import { StatusChip } from './ui/StatusChip'
import { DraftChecks, StorageEstimate, validStorage, type StoragePlan, type Submission } from './SurveyReadiness'

const endpoint = '/api/field/hsr'
const maxTubeBytes = 16 * 1024 * 1024
const siteKinds = { ATC: 'Tube counts', TMC: 'Turning movements', OD: 'Weaving OD' }
type ClockWindow = {
  start: string; end: string; valid: boolean; sync_checked_at: string | null
  clock_offset_ms: number | null; sync_uncertainty_ms: number | null; reference: string | null
}
type Site = {
  id: string; name: string; kind: keyof typeof siteKinds; camera_id?: string | null
  expected: number; complete: number; missing?: number; issues?: string[]
  next_window?: string | null; unresolved?: number | null; clock_offset_ms?: number | null
  calibrated?: boolean | null; sync_uncertainty_ms?: number | null; directions?: string[]; tube_classes?: string[]
  clock_windows?: ClockWindow[]
}
type Survey = {
  configured: boolean; name?: string; message?: string; status?: string; mapping_verified?: boolean
  can_export?: boolean; scheduler_enabled?: boolean; service_online?: boolean; schedule_ready?: boolean
  submission?: Submission; storage?: StoragePlan
  mapping_reference_entered?: boolean; mapping_observations_checked?: boolean
  classification_scheme?: 'Detailed' | 'Legacy'
  video_classes?: Record<string,string>; counter_classes?: Record<string,string>
  count_checks?: number; field_logs?: number; excluded_quarters?: number
  sites?: Site[]; windows?: { start: string; end: string }[]; tube_classes?: string[]
}
type Props = {
  permissions?: string[]
  request(path: string, body?: object): Promise<unknown>; cameras: string[]; disabled: boolean
  setScheduling(busy: boolean): void
}

export function validSurvey(value: unknown): value is Survey {
  const data = value as Survey
  const count = (n: number) => Number.isSafeInteger(n) && n >= 0
  const text = (s: unknown) => s == null || typeof s === 'string'
  const list = (items?: string[]) => items == null || Array.isArray(items) && items.every(s => typeof s === 'string')
  return !!data && typeof data.configured === 'boolean' && [data.name, data.message, data.status].every(text)
    && [data.field_logs ?? 0, data.count_checks ?? 0, data.excluded_quarters ?? 0].every(count)
    && (data.classification_scheme == null || ['Detailed','Legacy'].includes(data.classification_scheme))
    && [data.video_classes, data.counter_classes].every(map => map == null || typeof map === 'object'
      && !Array.isArray(map) && Object.values(map).every(v => typeof v === 'string'))
    && [data.mapping_verified, data.mapping_reference_entered, data.mapping_observations_checked,
      data.can_export, data.scheduler_enabled, data.service_online, data.schedule_ready]
      .every(flag => flag == null || typeof flag === 'boolean')
    && (data.storage == null || validStorage(data.storage))
    && (data.submission == null || data.submission.status === 'draft' && data.submission.certified === false
      && !!data.submission.blockers && typeof data.submission.blockers === 'object'
      && !Array.isArray(data.submission.blockers) && Object.values(data.submission.blockers).every(s => typeof s === 'string'))
    && list(data.tube_classes) && (data.windows == null || Array.isArray(data.windows)
      && data.windows.every(w => w && typeof w.start === 'string' && typeof w.end === 'string'))
    && (!data.configured || Array.isArray(data.sites) && data.sites.every(site => site
      && typeof site.id === 'string' && site.id && typeof site.name === 'string' && Object.hasOwn(siteKinds, site.kind)
      && text(site.camera_id) && text(site.next_window) && list(site.issues) && list(site.directions) && list(site.tube_classes)
      && (site.clock_windows == null || Array.isArray(site.clock_windows) && site.clock_windows.every(w =>
        w && typeof w.start === 'string' && typeof w.end === 'string' && typeof w.valid === 'boolean'
        && text(w.sync_checked_at) && text(w.reference) && Number.isSafeInteger(w.clock_offset_ms ?? 0)
        && count(w.sync_uncertainty_ms ?? 0)))
      && (site.calibrated == null || typeof site.calibrated === 'boolean') && Number.isFinite(site.clock_offset_ms ?? 0)
      && [site.expected, site.complete, site.missing ?? 0, site.unresolved ?? 0, site.sync_uncertainty_ms ?? 0].every(count)
      && site.complete + (site.missing ?? 0) <= site.expected))
}

function dubai(timestamp: string) {
  if (!/(Z|[+-]\d\d:\d\d)$/i.test(timestamp) || !Number.isFinite(Date.parse(timestamp))) return timestamp
  return new Date(timestamp).toLocaleString('en-GB', {
    timeZone: 'Asia/Dubai', day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit',
  })
}

function Coverage({ sites, cameras }: { sites: Site[]; cameras: string[] }) {
  const [kind, setKind] = useState('')
  const groups = Object.entries(siteKinds).filter(([key]) => sites.some(site => site.kind === key))
  const filter = groups.some(([key]) => key === kind) ? kind : ''
  const visible = sites.filter(s => !filter || s.kind === filter)
  return <>
    <div className="field-cameras__actions">
      {groups.length > 1 ? <label>Site coverage
        <select aria-label="Site coverage" value={filter} onChange={e => setKind(e.target.value)}>
          <option value="">All sites ({sites.length})</option>
          {groups.map(([key, title]) => <option key={key} value={key}>
            {title} ({sites.filter(site => site.kind === key).length})
          </option>)}
        </select>
      </label> : <strong>Site coverage</strong>}
      <span className="field-cameras__help">15-minute intervals · Dubai time · Missing intervals excluded</span>
    </div>
    <div className="field-survey__scroll" role="region" aria-label="Survey coverage by site" tabIndex={0}>
      <table>
        <thead><tr><th scope="col">Site</th><th scope="col">Complete / expected</th><th scope="col">Source</th><th scope="col">Checks and review</th></tr></thead>
        <tbody>{visible.map(site => <tr key={site.kind + '-' + site.id}>
          <th scope="row">{site.kind} · {site.id}<small>{site.name}</small></th>
          <td>{site.complete} / {site.expected}
            {site.expected > 0 && <progress value={site.complete} max={site.expected} aria-label={'Completed intervals for ' + site.id} />}
            {!!site.missing && <small>{site.missing} missing</small>}
            {site.missing != null && site.expected > site.complete + site.missing &&
              <small>{site.expected - site.complete - site.missing} partial</small>}
          </td>
          <td>{site.kind === 'ATC' ? 'Tube CSV' : <>
            {site.camera_id && cameras.includes(site.camera_id)
              ? <a href={'#tile-' + site.camera_id}>{site.camera_id}</a> : site.camera_id || 'Camera unassigned'}
            {site.clock_windows?.length ? <details>
              <summary>Clock checks · {site.clock_windows.filter(w => w.valid).length} / {site.clock_windows.length} windows covered</summary>
              {site.clock_windows.map(w => <small key={w.start}>
                {dubai(w.start)} · {w.valid ? w.clock_offset_ms + ' ± ' + w.sync_uncertainty_ms + ' ms' : 'Check required'}
                {w.sync_checked_at && ' · Measured ' + dubai(w.sync_checked_at)}
                {w.reference && ' · ' + w.reference}
              </small>)}
            </details> : <small>{site.calibrated ? 'Calibrated' : 'Check calibration'} · {site.clock_offset_ms == null ? 'Check clock' : 'Offset ' + site.clock_offset_ms + ' ms'}
              {site.sync_uncertainty_ms != null && ' ± ' + site.sync_uncertainty_ms + ' ms'}</small>}
          </>}</td>
          <td>{site.unresolved != null && <span>{site.unresolved} unresolved</span>}
            {site.next_window && <small>Next · {dubai(site.next_window)}</small>}
            {site.issues?.map((issue, i) => <div key={i} className="field-camera__warning">{issue.replaceAll('_', ' ')}</div>)}
          </td>
        </tr>)}</tbody>
      </table>
      {!visible.length && <p>No sites in this group.</p>}
    </div>
  </>
}

type Action = () => Promise<{ path: string; body: object }>
function EvidenceForm({ survey, disabled, setup, submit }: {
  survey: Survey; disabled: boolean; setup: boolean; submit(action: Action): void
}) {
  const [file, choose] = useState<File>()
  const [confirm, review] = useState(false)
  const legacy = survey.classification_scheme === 'Legacy'
  const valid = !!file && file.size > 0 && file.size <= 8 * 1024 * 1024
  return <details className="field-survey__block" data-workspace-draft={file ? 'Field controls (survey evidence)' : undefined}>
    <summary>Classification and field evidence · {legacy ? 'Legacy codes' : 'Detailed codes'}</summary>
    {legacy && <p className="field-camera__warning">Legacy LV, MV, HV and 3W totals cannot be split into detailed counts. Check the original footage or obtain a new observation.</p>}
    {!legacy && <p>MC covers motorcycles, CAR covers cars and taxis, VAN covers boxed vans up to 3.5 t gross and BUS covers passenger buses. RIGID2 and RIGID3 require two and three axles respectively. ARTIC3PLUS requires articulation and at least three axles. Use OTHER for an identified exception and UNKNOWN for unresolved evidence.</p>}
    <p>ITC acceptance is external. Source codes and references entered here are declarations for review.</p>
    <div className="field-cameras__actions">
      <strong>{survey.field_logs ?? 0} daily site logs</strong>
      <strong>{survey.count_checks ?? 0} independent count samples</strong>
      <strong>{survey.excluded_quarters ?? 0} excluded counter intervals</strong>
    </div>
    <div className="field-survey__scroll" role="region" aria-label="Survey classification codes" tabIndex={0}>
      <table><thead><tr><th>Source</th><th>Code</th><th>Reported as</th></tr></thead>
        <tbody>{[survey.video_classes, survey.counter_classes].flatMap((map, i) =>
          Object.entries(map ?? {}).map(([from,to]) => <tr key={i + '/' + from}>
            <td>{i ? 'Tube' : 'Video'}</td><td>{from}</td><td>{to}</td></tr>))}</tbody>
      </table>
    </div>
    {setup && <>
      <p>Download the current JSON form. Enter site logs, independent counts, equipment outages and reviewer references. For each video site, enter the confirmed TTM reference, survey grid (CRS), evidence reference and any gate-to-arm assignments in <code>locations[site].tmc_point</code>. Preserve all existing records. Stop cameras and disarm before applying changes.</p>
      <div className="field-cameras__actions">
        <a href={endpoint + '/evidence'} download>Download evidence form</a>
        <label>Updated evidence form<input type="file" accept=".json,application/json" disabled={disabled}
          onChange={e => { choose(e.target.files?.[0]); review(false) }} /></label>
        {!confirm ? <button type="button" disabled={disabled || !valid} onClick={() => review(true)}>Review update</button>
          : <><span>Replace this survey’s evidence and mappings from {file?.name}? The previous plan is backed up.</span>
            <button type="button" disabled={disabled || !valid} onClick={() => file && submit(async () => ({
              path: '/evidence', body: { content: new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer()) },
            }))}>Apply evidence</button>
            <button type="button" onClick={() => review(false)}>Cancel</button></>}
      </div>
      {file && !valid && <p role="alert">Choose a nonempty JSON file up to 8 MiB.</p>}
    </>}
  </details>
}

function ClockUpdate({ sites, disabled, submit }: { sites: Site[]; disabled: boolean; submit(action: Action): void }) {
  const blank = { camera_id: '', sync_checked_at: '', clock_offset_ms: '', sync_uncertainty_ms: '', reference: '' }
  const [form, setForm] = useState(blank)
  const [confirm, setConfirm] = useState(false)
  const edit = (key: keyof typeof blank, value: string) => {
    setForm({ ...form, [key]: value })
    setConfirm(false)
  }
  const stamp = form.sync_checked_at.trim()
  const offset = Number(form.clock_offset_ms)
  const uncertainty = Number(form.sync_uncertainty_ms)
  const valid = sites.some(s => s.camera_id === form.camera_id) && form.reference.trim()
    && /(Z|[+-]\d\d:\d\d)$/i.test(stamp) && Number.isFinite(Date.parse(stamp))
    && form.clock_offset_ms.trim() && Number.isInteger(offset) && Math.abs(offset) <= 86400000
    && form.sync_uncertainty_ms.trim() && Number.isInteger(uncertainty) && uncertainty >= 0 && uncertainty <= 10000
  return <details className="field-survey__block"
    data-workspace-draft={Object.values(form).some(Boolean) ? 'Field controls (clock check)' : undefined}>
    <summary>Add a clock check</summary>
    <p>Disable the schedule and stop all cameras first. Use marker report values for future windows. Keep the original calibration.</p>
    <div className="field-survey__clock">
      <label>Camera<select aria-label="Clock camera" disabled={disabled} value={form.camera_id} onChange={e => edit('camera_id', e.target.value)}>
        <option value="">Choose camera</option>
        {sites.map(s => <option key={s.id} value={s.camera_id!}>{s.camera_id} · {s.id}</option>)}
      </select></label>
      <label>Measured at (include UTC offset)<input aria-label="Clock timestamp" value={form.sync_checked_at} disabled={disabled}
        maxLength={48} placeholder="2027-01-16T05:30:00+04:00" onChange={e => edit('sync_checked_at', e.target.value)} /></label>
      <label>Correction (ms)<input aria-label="Clock correction" type="number" value={form.clock_offset_ms} disabled={disabled}
        onChange={e => edit('clock_offset_ms', e.target.value)} /></label>
      <label>Uncertainty (ms)<input aria-label="Clock uncertainty" type="number" min={0} value={form.sync_uncertainty_ms} disabled={disabled}
        onChange={e => edit('sync_uncertainty_ms', e.target.value)} /></label>
      <label>Marker report ID<input aria-label="Clock reference" value={form.reference} disabled={disabled} maxLength={120}
        onChange={e => edit('reference', e.target.value)} /></label>
    </div>
    {!confirm ? <button type="button" disabled={!valid || disabled} onClick={() => setConfirm(true)}>Review clock check</button>
      : <div className="field-cameras__actions">
        <p>Append {offset} ± {uncertainty} ms for {form.camera_id} measured {dubai(stamp)} Dubai time? Review the affected windows before re-arming.</p>
        <button type="button" disabled={!valid || disabled} onClick={() => {
          setConfirm(false)
          submit(async () => ({ path: '/clock-check', body: {
            camera_id: form.camera_id, sync_checked_at: stamp, clock_offset_ms: offset,
            sync_uncertainty_ms: uncertainty, reference: form.reference.trim(),
          } }))
        }}>Confirm clock check</button>
        <button type="button" disabled={disabled} onClick={() => setConfirm(false)}>Cancel clock check</button>
      </div>}
  </details>
}

function TubeImport({ links, disabled, submit }: { links: Site[]; disabled: boolean; submit(action: Action): void }) {
  const [id, setId] = useState('')
  const [file, setFile] = useState<File>()
  const [profile, setProfile] = useState<File>()
  const site = links.find(row => row.id === id)
  return <details className="field-survey__block" data-workspace-draft={file || profile ? 'Field controls (tube counts)' : undefined}>
    <summary>Import tube counts</summary>
    <div className="field-cameras__actions">
      <label>ATC link<select aria-label="ATC link" disabled={disabled} value={id} onChange={e => { setId(e.target.value); setFile(undefined); setProfile(undefined) }}>
        <option value="">Select a link</option>
        {links.map(row => <option key={row.id} value={row.id}>{row.id} · {row.name}</option>)}
      </select></label>
      <label>UTF-8 CSV<input type="file" accept=".csv,text/csv" key={id} disabled={disabled || !site}
        onChange={e => setFile(e.target.files?.[0])} /></label>
      <label>Counter profile (optional JSON)<input type="file" accept=".json,application/json" key={'profile-' + id}
        disabled={disabled || !site} onChange={e => setProfile(e.target.files?.[0])} /></label>
      <button type="button" aria-label="Import counts" disabled={disabled || !!profile && (!profile.size || profile.size > 65536) || !file || !site || !file.size || file.size > maxTubeBytes} onClick={() => site && file && submit(async () => {
        // Preserve a UTF-8 BOM so the archived source has the same bytes as the selected file.
        const csv = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(await file.arrayBuffer())
        const mapping = profile && new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(await profile.arrayBuffer())
        return { path: '/tubes', body: { site_id: site.id, filename: file.name, csv, ...(mapping ? { profile: mapping } : {}) } }
      })}><Icon name="upload" size={16}/>Import counts</button>
    </div>
    {file && (!file.size || file.size > maxTubeBytes) && <p role="alert">Choose a nonempty CSV up to 16 MiB.</p>}
    {profile && (!profile.size || profile.size > 65536) && <p role="alert">Choose a nonempty JSON profile up to 64 KiB.</p>}
    <p className="field-cameras__help">Device CSVs need a matching clock, direction and class profile. Attach original device files from the command line.</p>
    <p className="field-cameras__help">Standard CSV · <code>link_id,start_local,direction,vehicle_class,count</code>. Use Dubai quarter-hour ISO timestamps and include observed zeros.</p>
    {site && <p>Directions · {site.directions?.join(', ') || 'forward, reverse'} &nbsp; Classes · {site.tube_classes?.join(', ') || 'LV, MV, HV, MC'}</p>}
  </details>
}

export function HsrSurvey({ request, cameras, disabled, setScheduling, permissions }: Props) {
  const [open, setOpen] = useState(false)
  const [survey, setSurvey] = useState<Survey>()
  const [confirm, setConfirm] = useState(false)
  const [delivery, setDelivery] = useState('reports')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [uploaded, setUploaded] = useState(0)
  const inFlight = useRef(false)
  const armed = survey?.scheduler_enabled === true
  const locked = busy || disabled
  const short = (survey?.storage?.recording_shortfall_bytes ?? 0) > 0
  const canOperate = !permissions || permissions.includes('operate')
  const canExport = !permissions || permissions.includes('export')
  const blocked = locked || !canOperate || (!armed && (short || !survey?.schedule_ready || !survey.service_online))
  const sites = survey?.sites ?? []
  const video = sites.filter(site => site.camera_id)
  const links = sites.filter(s => s.kind === 'ATC').map(site => ({ ...site, tube_classes: site.tube_classes ?? survey?.tube_classes }))

  async function refresh(action?: Action) {
    if (inFlight.current || (action && disabled)) return
    inFlight.current = true
    setBusy(true)
    setError('')
    setNotice('')
    setConfirm(false)
    setDelivery('reports')
    try {
      if (action) {
        try {
          const { path, body } = await action()
          if (path === '/schedule') setScheduling(true)
          const result = await request(endpoint + path, body) as { message?: string; rows?: number }
          if (path === '/tubes' || path === '/clock-check' || path === '/evidence') setUploaded(n => n + 1)
          setNotice(typeof result.message === 'string' ? result.message : result.rows != null ? 'Rows imported · ' + result.rows : 'Request accepted.')
        } catch (reason) {
          const detail = reason instanceof Error ? reason.message : 'Unable to confirm the request.'
          setError(detail + ' · Check survey status before retrying.')
        } finally {
          setScheduling(false)
        }
      }
      const data = await request(endpoint)
      if (!validSurvey(data)) throw new Error()
      setSurvey(data)
    } catch {
      setSurvey(undefined)
      setError(previous => (previous ? previous + ' ' : '') + 'Survey status unavailable. Refresh before taking further action.')
    } finally {
      inFlight.current = false
      setBusy(false)
    }
  }

  return <section className="field-survey" aria-label="HSR traffic survey" data-open={open}>
    <div className="field-cameras__heading">
      <button type="button" aria-label="HSR traffic survey" aria-expanded={open} disabled={busy} onClick={() => {
        setOpen(!open)
        if (!open) void refresh()
        else setSurvey(undefined)
      }}><Icon name={open ? 'chevron-down' : 'chevron-right'} size={16}/>HSR traffic survey</button>
      {open && <button type="button" disabled={busy} onClick={() => void refresh()}>Refresh survey</button>}
    </div>
    {open && <>
      {busy && <p role="status">Updating survey…</p>}
      {error && <p role="alert" className="field-camera__error">{error}</p>}
      {notice && <p role="status">{notice}</p>}
      {survey?.configured === false && <div className="field-survey__block">
        <strong>{survey.message || 'No survey plan configured.'}</strong>
        {permissions ? !!cameras.length && <p>Create or select a survey in <a href="/?workspace=projects">Projects</a>.</p> :
          <details>
            <summary>Set up a survey plan</summary>
            <p>Generate a template with <code>scripts/hsr-survey.py init --home &lt;new-directory&gt; --monday YYYY-MM-DD</code>.</p>
            <p>Check dates and assignments in <code>data/field/hsr.json</code> and <code>data/field/cameras.json</code>. Preserve existing camera settings.</p>
          </details>}
      </div>}
      {survey?.configured && <>
        <div className="field-cameras__actions">
          {survey.name && survey.name !== 'HSR traffic survey' && <h3>{survey.name}</h3>}
          {survey.status && <span>{survey.status.replaceAll('_', ' ')}</span>}
          <StatusChip state={survey.mapping_observations_checked ? 'off' : 'warning'} label={
            survey.mapping_observations_checked ? 'Observed codes matched to mapping'
              : (survey.mapping_reference_entered ?? survey.mapping_verified) ? 'Reference entered · Check observed codes' : 'ITC mapping unverified'} />
        </div>
        {survey.message && <p className="field-cameras__notice">{survey.message}</p>}
        <p>{sites.reduce((n, s) => n + s.expected - s.complete, 0).toLocaleString('en-US')} incomplete 15-minute intervals</p>
        <DraftChecks submission={survey.submission}/>
        {survey.classification_scheme && <EvidenceForm key={'evidence-' + uploaded} survey={survey}
          disabled={locked || confirm || armed} setup={!permissions || permissions.includes('setup')} submit={refresh} />}
        <StorageEstimate plan={survey.storage}/>
      </>}
      {survey && (survey.configured || armed) &&
        <div className="field-survey__block">
          <div className="field-cameras__actions">
            <StatusChip state={armed ? survey.service_online && survey.schedule_ready ? 'ok' : 'warning' : 'off'} label={armed ? 'Schedule enabled' : 'Schedule disabled'} />
            {canOperate && !confirm && <button type="button" disabled={blocked} onClick={() => setConfirm(true)}>{armed ? 'Disable schedule' : 'Enable schedule'}</button>}
            {!survey.service_online && <span className="field-camera__warning">Field service offline</span>}
            {!survey.schedule_ready && <span>Check survey dates, available storage, camera geometry and clock synchronization.</span>}
          </div>
          {!!survey.windows?.length && <details><summary>Survey windows in Dubai time ({survey.windows.length})</summary>
            <ul>{survey.windows.map((w, i) => <li key={i}>{dubai(w.start)} – {dubai(w.end)}</li>)}</ul>
          </details>}
          {armed && <p>After a field service restart, re-enable the schedule to resume recording.</p>}
          {confirm && <div className="field-cameras__confirm" role="group" aria-label="Confirm survey schedule">
            <p>{armed ? 'Stop future starts and active recordings started by this schedule? Manual recordings continue.'
              : 'Automatically record and analyze assigned cameras? Capture starts one maximum journey time plus 30 seconds early and ends 30 seconds after each window. Recording may start immediately. Existing manual recordings continue.'}</p>
            <div className="field-cameras__actions">
              <button type="button" disabled={blocked} onClick={() => void refresh(async () => ({ path: '/schedule', body: { enabled: !armed } }))}>
                {armed ? 'Confirm disable' : 'Confirm record and analyze'}
              </button>
              <button type="button" onClick={() => setConfirm(false)}>Cancel</button>
            </div>
          </div>}
        </div>}
      {survey?.configured && <>
        <Coverage sites={sites} cameras={cameras} />
        {!!links.length && (!permissions || permissions.includes('setup')) && <TubeImport key={uploaded} links={links} disabled={locked || confirm} submit={refresh} />}
        {!!video.length && (!permissions || permissions.includes('setup')) &&
          <ClockUpdate key={'clock-' + uploaded} sites={video} disabled={locked || confirm || armed} submit={refresh} />}
        {canExport && <div className="field-cameras__actions">
          {survey.can_export ? <>
            {!!video.length && <label>Draft contents
              <select aria-label="Draft contents" value={delivery} disabled={locked} onChange={e => setDelivery(e.target.value)}>
                <option value="reports">Reports only</option>
                {survey.storage?.index_delivery && <option value="index">Reports and verified video index</option>}
                <option value="media">Reports and original video</option>
              </select>
            </label>}
            {!locked && <a href={endpoint + '/package' + (delivery === 'media' ? '?media=true' : delivery === 'index' ? '?index=true' : '')} download>
              <Icon name="download" size={16}/>{delivery === 'index' ? 'Verify and download index' : 'Download draft package'}</a>}
            {delivery === 'index' && <span>Checks each original against its saved SHA-256. Keep the originals. This ZIP excludes video.</span>}
            {delivery === 'media' && <span className="field-camera__warning">Allow space for the full ZIP and a temporary copy.</span>}
          </> : <span>Survey download unavailable.</span>}
        </div>}
      </>}
    </>}
  </section>
}
