import { useEffect, useRef, useState } from 'react'
import './TmcCampaign.css'
import { downloadBlob } from './tmc'

type SavePicker = {showSaveFilePicker?: (options: {suggestedName:string}) => Promise<FileSystemFileHandle>}
const files = window as Window & SavePicker

type Draft = {
  job_id: string; camera: string; shift: string; revision: number; created: string
  site: string | null; start: string | null; end: string | null; clips: number
}
type Site = {
  id: string; reference: string; kind: string; camera: string | null; issue: string; first_gap: string | null
  expected: number; complete: number; missing: number; duplicate: number; held: number
}
type Result = {
  status: 'review' | 'held'; expected: number; complete: number; sites: Site[]; blockers: string[]
  issues: {job_id: string; label: string; detail: string}[]; field_evidence_gaps: string[]
}
type Inventory = {
  name: string; project_id: string; snapshot: string; days: string[]; extra: string[]; pilot: boolean
  jobs: Draft[]; baseline: Result
}
const endpoint = '/api/field/hsr/tmc'
const stamp = (s: string | null) => s?.slice(0,16).replace('T',' ') || '—'
const recording = (r: Draft) => r.camera + '/' + r.shift

function Coverage({report}: {report: Result}) {
  return <>
    <div className="tc-grid" role="region" tabIndex={0} aria-label="Coverage by TTM site">
      <table>
        <thead><tr><th>TTM / HSR site</th><th>Survey</th><th>Camera</th><th>Complete</th><th>Missing</th>
          <th>Held</th><th>Duplicate</th><th>First gap · Dubai</th></tr></thead>
        <tbody>{report.sites.map(s => <tr key={s.id}>
          <td><b>{s.reference}</b> · {s.id}{s.issue && <span className="dr-warn"> *</span>}</td>
          <td>{s.kind === 'weaving' ? 'Weaving OD' : 'Turning'}</td><td>{s.camera || 'Unassigned'}</td>
          <td className={s.expected===s.complete ? 'dr-accent' : ''}>{s.complete} / {s.expected}</td>
          <td>{s.missing}</td><td>{s.held}</td><td>{s.duplicate}</td><td>{stamp(s.first_gap)}</td>
        </tr>)}</tbody>
      </table>
    </div>
    {report.sites.some(s => s.issue) && <details className="tc-notes">
      <summary className="dr-warn">* Check the site assignments and survey grid</summary>
      {report.sites.filter(s => s.issue).map(s => <p key={s.id}><b>{s.id}</b> · {s.issue}</p>)}
    </details>}
    {!!report.field_evidence_gaps.length && <details className="tc-notes">
      <summary className="dr-warn">Independent classified field samples outstanding ({report.field_evidence_gaps.length} sites)</summary>
      <p>{report.field_evidence_gaps.join(' · ')}</p>
      <p>Supply the field samples through the HSR evidence form. The separate journey checks cover each recording.</p>
    </details>}
    {!!(report.blockers.length || report.issues.length) && <details className="tc-notes">
      <summary>Review gaps and corrections ({report.blockers.length + report.issues.length})</summary>
      {report.blockers.map((b,i) => <p key={i}>{b}</p>)}
      {report.issues.map((r,i) => <p key={i}><b>{r.job_id.slice(0,10)} · {r.label}</b> — {r.detail}</p>)}
    </details>}
  </>
}

export default function TmcCampaign({canExport, disabled}: {canExport:boolean; disabled:boolean}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const pending = useRef<AbortController | null>(null)
  const [inventory, setInventory] = useState<Inventory>()
  const [chosen, choose] = useState<number[]>([])
  const [result, report] = useState<Result>()
  const [media, include] = useState(false)
  const [checking, setBusy] = useState(false)
  const [saving, setSaving] = useState(false)
  const busy = checking || saving
  const [error, fail] = useState('')
  const query = '?snapshot=' + inventory?.snapshot + '&selection=' + chosen.join(',')
  const jobs = inventory?.jobs ?? []
  const counts = new Map<string, number>()
  for (const j of jobs) counts.set(recording(j), (counts.get(recording(j)) || 0) + 1)
  const singles = jobs.flatMap((j,i) => counts.get(recording(j)) === 1 ? [i] : [])
  function select(indices: number[]) {
    choose(indices)
    report(indices.length ? undefined : inventory?.baseline)
    fail('')
  }
  useEffect(() => () => pending.current?.abort(), [])

  async function save(stream: boolean) {
    if (busy || !canExport || !result) return
    const token = new AbortController()
    pending.current = token
    setSaving(true); fail('')
    try {
      const videos = media && !!chosen.length
      const name = videos ? 'TMC-review-with-video.zip' : 'TMC-review.zip'
      const handle = stream ? await files.showSaveFilePicker?.({suggestedName:name}) : undefined
      const response = await fetch(endpoint + '/package' + query + '&media=' + videos, {
        mode:'same-origin', redirect:'error', cache:'no-store', signal:token.signal,
      })
      if (!response.ok) {
        const error = await response.json().catch(() => null)
        throw new Error(typeof error?.detail === 'string' ? error.detail : 'Cannot prepare this ZIP. Check storage and access.')
      }
      if (response.headers.get('Content-Type')?.split(';')[0] !== 'application/zip' || !response.body)
        throw new Error('Unexpected archive format. Refresh the campaign.')
      if (handle) {
        await response.body.pipeTo(await handle.createWritable(), {signal:token.signal})
      } else {
        const data = await response.blob()
        if (!data.size || data.size !== Number(response.headers.get('Content-Length')))
          throw new Error('Incomplete archive. Check disk space or use the command line for large campaigns.')
        if (!token.signal.aborted) downloadBlob(name,data)
      }
    } catch (e) {
      if (!token.signal.aborted && !(e instanceof DOMException && e.name === 'AbortError'))
        fail(e instanceof Error ? e.message : 'Check local space and download permission.')
    } finally { if (pending.current === token) setSaving(false) }
  }

  async function check(refresh: boolean) {
    pending.current?.abort()
    const token = new AbortController()
    pending.current = token
    setSaving(false); setBusy(true); fail(''); report(undefined)
    if (refresh) { setInventory(undefined); choose([]); include(false) }
    try {
      // Verifying an entire video archive can outlast a single-shift request.
      const response = await fetch(endpoint + (refresh ? '' : '/check' + query), {
        mode:'same-origin', redirect:'error', cache:'no-store', signal:token.signal,
      })
      const data = await response.json()
      if (token.signal.aborted) return
      if (!response.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : 'Refresh the survey and check the selection.')
      if (refresh) { setInventory(data); report(data.baseline) }
      else report(data)
    } catch (e) {
      if (!token.signal.aborted) fail(e instanceof Error ? e.message : 'Unable to check this survey.')
    } finally { if (pending.current === token) setBusy(false) }
  }

  return <>
    <button type="button" disabled={disabled} className="dr-accent"
      onClick={() => { dialog.current?.showModal(); void check(true) }}>TMC campaign</button>
    <dialog ref={dialog} className="tc-panel" aria-labelledby="tc-heading" onClose={() => pending.current?.abort()}>
      <header>
        <div><h2 id="tc-heading">TMC campaign</h2>
          {inventory && <p>{inventory.name} · {inventory.project_id}</p>}</div>
        <button type="button" disabled={busy} onClick={() => void check(true)}>Refresh campaign</button>
        <button type="button" onClick={() => dialog.current?.close()}>Close</button>
      </header>
      <div className="tc-main">
        {!result && error && <p className="dr-alert" role="alert">{error}</p>}
        {inventory && <>
          {inventory.pilot && <p className="dr-alert">Rehearsal only. Simulation dates cannot satisfy survey coverage.</p>}
          <p>{inventory.days.join(' and ')} · 06:00–09:00, 12:00–15:00 and 17:00–20:00 Dubai time
            {!!inventory.extra.length && <> · Additional ADR dates {inventory.extra.join(', ')}</>}</p>
          <div className="tc-actions">
            <h3>Frozen drafts · {chosen.length} of {jobs.length} selected</h3>
            {!!jobs.length && <>
              <button disabled={busy || !singles.length} onClick={() => select([...new Set([...chosen,...singles])])}>Select unambiguous shifts</button>
              <button disabled={busy || !chosen.length} onClick={() => select([])}>Clear</button>
              <button disabled={busy || !chosen.length} className="dr-accent" onClick={() => void check(false)}>Check selected</button>
            </>}
          </div>
          {!jobs.length ? <p>Open Recount saved tracks for each shift and freeze a reviewed draft. The empty register lists all required quarters.</p> :
            <details className="tc-choices" open>
              <summary>Choose one draft per recording. Check the site and revision before export.</summary>
              <div>{jobs.map((r,i) =>
                <label key={r.job_id} title={r.job_id}>
                  <input type="checkbox" disabled={busy} checked={chosen.includes(i)} onChange={e => {
                    const rest = chosen.filter(n => recording(jobs[n]!) !== recording(r))
                    select(e.target.checked ? [...rest,i] : rest)
                  }}/>
                  <span>{r.site || 'Unassigned'} · {r.camera}</span>
                  <span>{stamp(r.start)} – {stamp(r.end)}</span>
                  <span>Rev {r.revision} · {r.job_id.slice(0,10)}</span>
                  <span className={counts.get(recording(r))! > 1 ? 'dr-warn' : ''}>
                    {counts.get(recording(r))! > 1 ? 'Multiple drafts' : r.clips + ' clips'}</span>
                </label>)}</div>
            </details>}
        </>}
        <div role="status" className="tc-status">
          {checking ? (inventory ? 'Checking frozen counts and source videos. Large recordings may take several minutes.' : 'Reading survey plan…') :
            result ? <><b>{result.complete} / {result.expected}</b> complete 15-minute intervals
              <strong className={result.status==='review' ? 'dr-accent' : 'dr-warn'}>
                {result.status==='review' ? 'Counts ready for review' : 'Counts on hold'}</strong></> :
            !error && 'Selection changed. Check selected drafts to see coverage and export.'}
        </div>
        {result && <Coverage report={result}/>}
      </div>
      {result && <footer>
        {error && <p className="dr-alert" role="alert">{error}</p>}
        {saving && <p role="status">Verifying evidence and preparing the ZIP. Keep this window open.</p>}
        {canExport && <div className="tc-actions">
          {!!chosen.length && <label><input type="checkbox" disabled={busy} checked={media} onChange={e => include(e.target.checked)}/> Include original videos</label>}
          {media && !!chosen.length && !!files.showSaveFilePicker &&
            <button type="button" disabled={busy} onClick={() => void save(true)}>Stream large ZIP to disk</button>}
          <a href={endpoint + '/package' + query + '&media=' + (media && !!chosen.length)} download className="dr-accent"
            onClick={e => { e.preventDefault(); void save(false) }} aria-disabled={busy}>
            {chosen.length ? 'Download campaign ZIP' : 'Download gap register ZIP'}</a>
        </div>}
        <p>{!canExport ? 'Export permission is required. ' : media && chosen.length ? 'Allow local space for the archive and the downloaded copy. ' :
          'Without the original videos the ZIP stays on hold. '}Keep the HSR field return and signed evidence separately. ITC acceptance is external.</p>
      </footer>}
    </dialog>
  </>
}
