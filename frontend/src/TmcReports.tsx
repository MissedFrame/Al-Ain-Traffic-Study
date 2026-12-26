import { useState } from 'react'
import { siteReference } from './TmcItc'
import { downloadJson, downloadReport, dubai, itcStatus, observerReference, percent, type Job, type Source } from './tmc'

type Props = {
  job: Job; source: Source; busy: boolean; permissions: string[]
  action(endpoint: string, body: object): void
  href(path: string): string; inspect(route: string, filter?:string): void; checks():void
}

function Validation({ job, source, busy, permissions, action }: Props) {
  const [file,setFile] = useState<File>()
  const [tolerance,setTolerance] = useState('')
  const [confirmed,confirm] = useState(false)
  const [issue,warn] = useState('')
  const [reading,read] = useState(false)
  const score = job.validation
  const canScore = permissions.includes('review') && job.status === 'review'
  async function validate() {
    if (!file || !confirmed || busy || reading) return
    read(true); warn('')
    try {
      const payload = await observerReference(file,+tolerance,job.revision)
      if (!payload.reference.length && !window.confirm('Confirm a fully observed shift with zero traffic on all routes?')) return
      action('validate',payload)
      confirm(false)
    } catch (e) { warn(e instanceof Error ? e.message : 'Check the reference data.') }
    finally { read(false) }
  }
  return <section className="tmc-card">
    <header className="tmc-row"><h3>Independent validation</h3>
      {permissions.includes('export') && <button onClick={() => downloadJson('tmc-observer-kit.json',{
        source_id:source.source_id,plan:job.plan,sessions:job.context?.session_durations_us,classes:source.classes,
        clips:source.clips.map(({session_id,start_us,frames,seq,sha,epoch}) => ({session_id,start_us,frames,seq,sha,epoch})),
        instructions:'Record every journey independently. Return only a JSON array with the five keys below. Use integer microseconds from the start of each session.',
        row_format:{session_id:'',route_id:'',entry_us:0,exit_us:0,vehicle_class:'UNKNOWN'},
      })}>Download blind observer kit</button>}
    </header>
    <p>Have observers review the entire shift without model results. Resolve disagreements before scoring. The kit contains route definitions and session clocks only.</p>
    {canScore && <fieldset disabled={reading || busy}>
      <details><summary>Reference format</summary>
        <p>Upload a JSON array of journeys, one per physical traversal, with integer times in microseconds relative to the start of that session. Use the operator-approved tolerance at both gates.</p>
        <p>Include the complete shift. Up to 100,000 journeys, 64 MiB on disk and 32 MiB as compact UTF-8 JSON.</p>
        <pre>{JSON.stringify([{session_id:source.clips[0]?.session_id,route_id:job.plan.routes[0]?.id,entry_us:1200000,exit_us:3500000,vehicle_class:'UNKNOWN'}],null,2)}</pre>
        <p>Vehicle classes · {source.classes.join(', ')}</p>
      </details>
      <div className="tmc-row">
        <label>Observer reference<input type="file" accept=".json,application/json" onChange={e => {
          setFile(e.currentTarget.files?.[0]); confirm(false); warn('')
        }}/></label>
        <label>Tolerance (ms)<input type="number" min={0} max={5000} step={1} placeholder="0–5000"
          value={tolerance} onChange={e => { setTolerance(e.target.value); confirm(false) }}/></label>
      </div>
      <label className="tmc-check"><input type="checkbox" checked={confirmed}
        onChange={e => confirm(e.target.checked)}/>The reference covers every permitted route for this full shift, including observed zeros.</label>
      <button className="dr-save" disabled={!file || !confirmed || !tolerance || !Number.isInteger(+tolerance) || +tolerance<0 || +tolerance>5000}
        onClick={() => void validate()}>Compare journeys</button>
      {issue && <p className="dr-alert" role="alert">{issue}</p>}
    </fieldset>}
    {score ? <>
      <div className="tmc-strip">
        <b>{percent(score.precision)} precision</b><b>{percent(score.recall)} recall</b>
        <span>{score.matched} matched</span><span>{score.missed} missed</span><span>{score.extra} extra</span>
        <span>{score.possible_wrong_routes} possible wrong routes</span><span>{score.ambiguous} ambiguous</span>
        <span>{percent(score.wape)} weighted error</span><span>{score.quarter_shifts ?? '—'} quarter shifts</span>
      </div>
      <p>Classes · {score.class_correct} correct · {score.class_wrong} wrong · {score.class_unresolved} unresolved</p>
      <p>Clock · {score.bin_basis} · ±{score.tolerance_ms} ms · Reference {score.reference_sha256}</p>
      <div className="tmc-table"><table>
        <thead><tr><th>Route</th><th>Reference</th><th>Predicted</th><th>Matched</th><th>Missed</th><th>Extra</th></tr></thead>
        <tbody>{score.routes.map(r => <tr key={r.route_id}>
          <th>{r.route_id}</th><td>{r.reference}</td><td>{r.predicted}</td><td>{r.matched}</td><td>{r.missed}</td><td>{r.extra}</td>
        </tr>)}</tbody>
      </table></div>
      {(score.missed>0 || score.extra>0) && <details><summary>Discrepancies · first 100 per list</summary>
        <p>Missing reference rows · {score.missed_rows.join(', ') || 'None'}</p>
        <p>Extra event IDs · {score.extra_ids.join(', ') || 'None'}</p>
        {score.wrong_examples.map(x => <p key={x.row}>Row {x.row} · expected {x.reference}, predicted {x.predicted} · {x.event_id}</p>)}
      </details>}
    </> : <p className="dr-warn">No independent comparison on this revision.</p>}
  </section>
}

export default function TmcReports(props: Props) {
  const { job, source, busy, permissions, action, href, inspect } = props
  const [downloading, setDownload] = useState(false)
  const [error, setError] = useState('')
  async function save(kind: 'export'|'ledger') {
    if (downloading || busy) return
    setDownload(true); setError('')
    try { await downloadReport(href(kind),kind,job.job_id) }
    catch (e) { setError(e instanceof Error ? e.message : 'Unable to download this report.') }
    finally { setDownload(false) }
  }
  const [period,setPeriod] = useState<'quarters'|'hours'|'peaks'>('quarters')
  const s = job.summary
  if (!s) return null
  const recovered = (job.quality.recovered_entry ?? 0) + (job.quality.recovered_exit ?? 0)
  const candidates = job.quality.recovery_candidates ?? 0
  const proposed = job.quality.class_proposals ?? 0
  const classes = Array.from(new Set([...source.classes,...s.counts.flatMap(c => Object.keys(c.classes))]))
  return <div className="tmc-reports">
    <section className="tmc-card">
      <div className="tmc-row">
        <h3>{job.status === 'frozen' ? 'Frozen draft' : 'Draft results'} · Revision {job.revision}</h3>
        {permissions.includes('export') && <>
          <a download href={href('export')} aria-disabled={downloading || busy}
            onClick={e => { e.preventDefault(); void save('export') }}>Excel workbook</a>
          <a download href={href('ledger')} aria-disabled={downloading || busy}
            onClick={e => { e.preventDefault(); void save('ledger') }}>Event ledger</a>
        </>}
        {job.status === 'review' && permissions.includes('setup') &&
          <button disabled={busy} onClick={() => {
            if (window.confirm('Freeze this draft at revision '+job.revision+'? You can reopen an editable copy with the same decisions and history. Pending items and warnings remain in the draft. Freezing does not confer ITC approval.')) action('freeze',{})
          }}>Freeze draft</button>}
      </div>
      {job.context?.reopened_from && <p>Reopened from {job.context.reopened_from.job_id.slice(0,6)} · Revision {job.context.reopened_from.revision}. The original frozen draft is preserved.</p>}
      {downloading && <p role="status">Verifying archive and preparing download…</p>}
      {error && <p className="dr-alert" role="alert">{error}</p>}
      <div className="tmc-row tmc-assessment-link">
        <strong>{siteReference(job.itc)} · {itcStatus(job.itc)}</strong>
        <button disabled={busy} onClick={props.checks}>View ITC checks</button>
      </div>
      <div className="tmc-strip">
        <b>{s.total} draft {s.total===1?'movement':'movements'}</b><span>{s.pending} pending</span><span>{s.exceptions} open {s.exceptions===1?'exception':'exceptions'}</span>
        <span>{s.rejected} rejected</span>
        {s.unknown ? <button disabled={busy} onClick={()=>inspect('','unknown')}>{s.unknown} unclassified · Review</button>
          : <span>0 unclassified</span>}
        <span>Coverage · {s.coverage}</span>
      </div>
      <p>Drafts include pending movements and exclude open exceptions. Counts use exit times and internal vehicle codes. Verify blind or incomplete coverage separately.</p>
      {(recovered>0 || proposed>0 || candidates>0) && <div className="tmc-row">
        <strong>Original recount</strong>
        {candidates>0 && <button disabled={busy} onClick={()=>inspect('','recovery')}>
          {candidates} recovery {candidates===1?'candidate':'candidates'}</button>}
        {recovered>0 && <button disabled={busy} onClick={()=>inspect('','recovered')}>
          {recovered} recovered {recovered===1?'crossing':'crossings'}</button>}
        {proposed>0 && <button disabled={busy} onClick={()=>inspect('','proposed')}>
          {proposed} class {proposed===1?'proposal':'proposals'}</button>}
        <small>Includes events already reviewed.</small>
      </div>}
      {s.warnings.map((message,i) => <p key={i} className="dr-warn">{message}</p>)}
      {s.weaving_gates && <section aria-label="Weaving gate review">
        <div className="tmc-row">
          <h3>Weaving gate review</h3>
          {(job.quality.ambiguous_lane_assignment ?? 0)>0 && <button disabled={busy} onClick={()=>inspect('','lane_review')}>Check lane assignments</button>}
          {s.exceptions>0 && <button disabled={busy} onClick={()=>inspect('','exception')}>Review all exceptions</button>}
          {s.weaving_gates.some(g=>g.sensitive) && <button disabled={busy} onClick={()=>inspect('','unstable')}>Review sensitive movements</button>}
        </div>
        <p>Compare entries and exits separately. Each pair appears at two gates. Open markers include unmatched crossings and both ends of uncertain lane assignments. They can belong to the same vehicle.</p>
        <div className="tmc-table"><table>
          <thead><tr><th>Gate</th><th>Arm</th><th>Direction</th><th>Draft pairs</th><th>Accepted</th><th>Sensitive</th><th>Open markers</th></tr></thead>
          <tbody>{s.weaving_gates.map(g => <tr key={g.gate+':'+g.side}>
            <th>{g.gate}</th><td>{g.arm}</td><td>{g.side==='entry' ? 'Entry' : 'Exit'}</td>
            <td>{!g.routes ? 'Unmapped' : g.blind===g.routes ? 'Blind' : g.paired}</td>
            <td>{g.routes>g.blind ? g.reviewed : '—'}</td>
            <td>{job.sensitivity && g.routes>g.blind ? g.sensitive : '—'}</td>
            <td className={g.open ? 'dr-warn' : undefined}>{g.open}</td>
          </tr>)}</tbody>
        </table></div>
        {!job.sensitivity && <small>Run the gate shift test to identify sensitive movements.</small>}
      </section>}
      <div className="tmc-table"><table>
        <thead><tr><th>Route</th><th>{job.plan.kind==='weaving' ? 'Origin → destination' : 'Approach → exit'}</th><th>Movement</th><th>Draft</th>{classes.map(c => <th key={c} title={job.itc?.mapping[c]}>{c}</th>)}</tr></thead>
        <tbody>{s.counts.map(c => <tr key={c.route_id}>
          <th><button onClick={() => inspect(c.route_id)}>{c.route_id}</button></th>
          <td>{c.approach} → {c.departure}</td><td>{c.turn}</td><td>{c.blind ? 'Blind' : c.total}</td>
          {classes.map(k => <td key={k}>{c.blind ? '—' : c.classes[k] ?? 0}</td>)}
        </tr>)}</tbody>
      </table></div>
      <div className="tmc-row"><h3>Exit intervals</h3>
        <select aria-label="Exit intervals" value={period} onChange={e => setPeriod(e.target.value as typeof period)}>
          <option value="quarters">15 minutes</option><option value="hours">Hourly</option><option value="peaks">Peak hours</option>
        </select>
        {s.peak && <strong>Highest peak · {dubai(s.peak.start)} · {s.peak.total}</strong>}
      </div>
      <div className="tmc-table"><table>
        <thead><tr><th>{job.context?.clock_verified ? 'Start · Dubai' : 'Elapsed time'}</th><th>Coverage</th><th>Candidates</th><th>Total</th></tr></thead>
        <tbody>{s[period].map((p,i) => <tr key={i}>
          <th>{'period' in p && p.period+' · '}{p.start ? job.context?.clock_verified ? dubai(p.start) : p.start : '—'}</th>
          <td>{p.coverage}</td><td>{'candidates' in p ? p.candidates : '—'}</td><td>{p.total ?? '—'}</td>
        </tr>)}</tbody>
      </table></div>
      {!s[period].length && <p>No reportable intervals. Check coverage and clock verification.</p>}
    </section>
    <Validation {...props}/>
  </div>
}
