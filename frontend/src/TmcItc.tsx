import { hsrPeriods, itcStatus, shiftCoverage, type ItcAssessment, type ItcScope, type Job, type Plan } from './tmc'

function isAdr(site: ItcScope['site']) {
  return site?.reference==='TMC-1' || site?.reference==='TMC-2'
}

function referenceOnly(scope?:ItcScope | ItcAssessment) {
  return !scope?.dates.length || ('checks' in scope && scope.checks.some(c=>c.key==='project' && !c.ok))
}

export function siteReference(scope?:ItcScope | ItcAssessment) {
  if (!scope?.site) return 'HSR'
  const prefix = referenceOnly(scope) ? 'Reference only · ' : scope.site.confirmed===false ? 'Provisional · ' : ''
  return prefix+scope.site.reference
}

function WeavingLayout({ plan }: { plan:Plan }) {
  const arms = new Map(plan.gates.map(g=>[g.name,g.arm.trim() || g.name]))
  const branches = new Map<string,Set<string>>()
  for (const route of plan.routes) {
    const origin=arms.get(route.origin), exit=arms.get(route.destination)
    if (!origin || !exit) continue
    const choices=branches.get(origin) ?? new Set<string>()
    if (!route.blind && route.origin!==route.destination) choices.add(exit)
    branches.set(origin,choices)
  }
  const limited=Array.from(branches.keys()).filter(arm=>branches.get(arm)!.size<2)
  return <>
    <p>Map each permitted origin and destination across the weaving segment. Keep independent entry and exit checks.</p>
    {branches.size<2 && <p className="dr-warn">Map at least two different origin arms for a weaving distribution.</p>}
    {limited.length>0 && <p className="dr-warn">Fewer than two visible exits from {limited.join(', ')}. Parallel gates on one exit arm count as one choice. Check the physical routes before reporting a split.</p>}
  </>
}

export function LayoutScope({ scope, plan }: { scope?:ItcScope; plan:Plan }) {
  const site = scope?.site
  return <div className="tmc-scope">
    {site ? <>
      <strong>{siteReference(scope)}{!referenceOnly(scope) && ' · '+site.area}</strong>
      {site.kind!==plan.kind && <p className="dr-warn">The assigned survey requires {site.kind==='weaving' ? 'Weaving' : 'Turning'}. Check the study type and routes.</p>}
    </> : <p>HSR site unassigned. This recount can be used for draft review.</p>}
    {(site?.kind==='weaving' || plan.kind==='weaving') && <WeavingLayout plan={plan}/>}
    <details>
      <summary>HSR survey schedule · Dubai</summary>
      <p>Tuesday and Wednesday · {hsrPeriods.map(p => p.start+'–'+p.end).join(' · ')}</p>
      {scope?.dates.length ? <p>Project dates · {scope.dates.join(', ')}</p> : null}
      {isAdr(site ?? null) && <p>Confirm any additional Reem Island weekend with ITC.</p>}
      <p>Use typical school days outside public holidays. Allow lead-in footage and verify the recording clock before reporting by quarter.</p>
    </details>
  </div>
}

function Schedule({ itc }: { itc?:ItcAssessment }) {
  const days = itc ? shiftCoverage(itc) : []
  return <section aria-label="Survey schedule" className="tmc-checklist">
    <h3>15-minute coverage · Dubai</h3>
    <p>Tuesday and Wednesday · Nine hours each day · 72 quarters per site before any agreed extra days.</p>
    {days.length>0 && itc ? <>
      <strong>{itc.covered_quarters} of {itc.expected_quarters} required quarters covered by this shift</strong>
      {days.map(d => <section key={d.date} className="tmc-scope">
        <strong>{d.day}</strong>
        {d.periods.map(p => <div key={p.label} className="tmc-period">
          <span>{p.start}–{p.end}</span>
          <div role="img" aria-label={p.label+' · '+p.count+' of 12 covered. Covered starts · '+
            (p.slots.filter(s=>s.covered).map(s=>s.label).join(', ') || 'None')}>
            {p.slots.map(s => <span key={s.label} data-covered={s.covered}
              title={s.label+' · '+(s.covered ? 'Covered' : 'Outside this shift or ineligible')}/>)}
          </div>
          <span>{p.count}/12</span>
        </div>)}
      </section>)}
      <p>Filled blocks are eligible quarters. Empty blocks include other shifts and periods that failed checks. Only the campaign check combines shifts.</p>
    </> : <>
      <p>{hsrPeriods.map(p=>p.label+' '+p.start+'–'+p.end).join(' · ')}</p>
      <p className="dr-warn">No project dates available. Check the HSR schedule and camera assignment.</p>
    </>}
    <p>Verify a typical school term weekday outside public holidays. {(!itc?.site || isAdr(itc.site)) &&
      'Include additional Reem Island weekend counts only as agreed with ITC.'}</p>
  </section>
}

type Inspect = (route:string, filter?:string)=>void
export default function TmcItc({ job, inspect, layout, reports, busy }: {
  job:Job; inspect:Inspect; layout():void; reports():void; busy:boolean
}) {
  const {itc,summary} = job
  const site = itc?.site
  const blind = job.plan.routes.filter(r=>r.blind)
  const weaving = site?.kind==='weaving' || job.plan.kind==='weaving'
  const checks = itc?.checks ?? []
  const ready = itc?.status==='review' && checks.length>0 && checks.every(c=>c.ok)
  return <div className="tmc-reports tmc-itc">
    <section className="tmc-card" aria-label="HSR shift checks">
      <header className="tmc-row">
        <h3>HSR shift review · Revision {job.revision}</h3>
        <strong className={ready?'dr-accent':'dr-warn'}>{itcStatus(itc)}</strong>
      </header>
      <div className="tmc-scope">
        {site && referenceOnly(itc) ? <>
          <strong>{siteReference(itc)}</strong>
          <p>Use this draft to check the workflow. This recording has no confirmed field survey assignment.</p>
        </> : site ? <>
          <strong>{siteReference(itc)} · {site.area}</strong>
          <p>{site.id} · Section {site.section} · {site.kind==='weaving' ? 'Weaving OD' : 'Turning movements'}</p>
          <p>Register coordinates · Easting {site.easting.toFixed(2)} · Northing {site.northing.toFixed(2)}</p>
          {site.crs && <p>Coordinate system · {site.crs}</p>}
          {site.confirmed===false && <p className="dr-warn">Verify the camera location against the register before assigning this footage.</p>}
          {site.confirmation && <p>Location reference · {site.confirmation}</p>}
        </> : <p className="dr-warn">No HSR site linked to this recording. Verify the camera assignment in the survey plan.</p>}
        {itc?.project_id && <p>Project · {itc.project_id}</p>}
      </div>
      {!checks.length && <p className="dr-warn">No assessment for this revision. Reload the recount to check the project evidence.</p>}
      {!!checks.length && <ul className="tmc-assessment">
        {[...checks.filter(c=>!c.ok),...checks.filter(c=>c.ok)].map(c => <li key={c.key}>
          <span className={c.ok ? 'dr-accent' : 'dr-warn'}>{c.ok?'Checked':'Open'}</span>
          <div><strong>{c.label}</strong><p>{c.detail}</p></div>
        </li>)}
      </ul>}
      <h3>Route and vehicle review</h3>
      {weaving && <p>Check the origin–destination distribution for this weaving segment against independent entry and exit counts. Review each of TMC-7 and TMC-8 separately.</p>}
      {blind.length>0 && <p className="dr-warn">Blind routes · {blind.map(r=>r.id).join(', ')}. Supply independent coverage before reporting these movements.</p>}
      <div className="tmc-row">
        <button disabled={busy} onClick={layout}>Inspect layout</button>
        {!!summary?.unknown && <button disabled={busy} onClick={()=>inspect('','unknown')}>Review {summary.unknown} unclassified {summary.unknown===1?'movement':'movements'}</button>}
        {!!summary?.pending && <button disabled={busy} onClick={()=>inspect('','pending')}>Review pending items</button>}
        {!!summary?.exceptions && <button disabled={busy} onClick={()=>inspect('','exception')}>Inspect exceptions</button>}
        <button disabled={busy} onClick={reports}>Reports and validation</button>
      </div>
      {itc && Object.keys(itc.mapping).length>0 ? <details>
        <summary>Project vehicle class mapping</summary>
        <div className="tmc-table"><table>
          <thead><tr><th>Source code</th><th>Project label</th></tr></thead>
          <tbody>{Object.entries(itc.mapping).map(([code,label])=><tr key={code}>
            <th>{code}</th><td>{label}</td>
          </tr>)}</tbody>
        </table></div>
      </details> : <p>Vehicle classes use internal codes. Confirm the project mapping and resolve uncertain vehicles from the original video.</p>}
    </section>
    <aside className="tmc-card">
      <Schedule itc={itc}/>
      <section className="tmc-section tmc-checklist">
        <h3>Project handover</h3>
        <p>Retain the source video, raw observations and review history. Include each movement by vehicle class and quarter in the agreed electronic format.</p>
        <p>Run the separate campaign check across all eight sites. Use the HSR survey workflow to prepare the raw evidence package.</p>
        <p>These checks apply to this draft only. ITC decides acceptance.</p>
      </section>
    </aside>
  </div>
}
