import { useState } from 'react'
import { needsReference, reviewGuidance } from './desktopOverlay'
import { dubai, gapAnchors, gateTimes, labelRoute, nativeVotes, type Anchor, type Job, type Journey, type Source } from './tmc'

export default function TmcDecision({ item, job, source, reviewer, editable, busy, update, jump, session, changeSession, captureTime }: {
  item?: Journey; job: Job; source: Source; reviewer: string; editable: boolean; busy: boolean
  update(body: object): void; jump?(anchor: Anchor, side:'entry'|'exit'): void
  session?: string; changeSession?(session:string):void
  captureTime?():number|null
}) {
  const [note, describe] = useState('')
  // A second entry or a discontinuity can occupy an evidence slot. Keep
  // these markers for navigation without copying them into a correction.
  const exception = item?.kind === 'exception' && item.decision !== 'accept'
  const originalRoute = exception ? '' : item?.route_id ?? ''
  const originalEntry = exception ? '' : String(item?.entry_us ?? '')
  const originalExit = exception ? '' : String(item?.exit_us ?? '')
  const [route, setRoute] = useState(originalRoute)
  const [entry, setEntry] = useState(originalEntry)
  const [exit, setExit] = useState(originalExit)
  const [code, setCode] = useState(item?.vehicle_class ?? 'UNKNOWN')
  const [clockHelp, setClockHelp] = useState('')
  const times = exception ? gateTimes(source.clips,job.plan,item) : undefined
  const recovery = item?.recovery
  const gap = item?.recovery && gapAnchors(source.clips,item)
  const duration = job.context?.session_durations_us[item?.session_id ?? session ?? '']
  function applyFrame(side:'entry'|'exit') {
    const us = captureTime?.()
    if (us==null) { setClockHelp('Step to a loaded frame in this session to use its time.'); return }
    setClockHelp('Using the displayed frame for '+side+'. Check the crossing before saving.')
    if (side==='entry') setEntry(String(us))
    else setExit(String(us))
  }
  const dirty = !!note || code !== (item?.vehicle_class ?? 'UNKNOWN') || route !== originalRoute ||
    entry !== originalEntry || exit !== originalExit
  const allowed = job.plan.routes.filter(r => !r.blind)
  const votes = nativeVotes(item?.class_native_votes)
  const validTimes = entry !== '' && exit !== '' && Number.isSafeInteger(+entry) && Number.isSafeInteger(+exit) &&
    +entry>=0 && +entry<+exit && +exit - +entry <= job.plan.max_travel_seconds*1e6 && (duration==null || +exit<=duration)
  return <aside className="tmc-card tmc-decision" data-workspace-draft={dirty ? 'Review Studio (movement decision)' : undefined}>
    {!item && session && <><h3>Add missed journey</h3>
      <p>Check both crossings in the video. Exclude duplicates and use a single continuous session.</p>
      <label>Video session<select value={session} disabled={busy} onChange={e => changeSession?.(e.target.value)}>
        {Object.entries(job.context?.session_starts ?? {}).map(([key,start],i) =>
          <option key={key} value={key}>{i+1} · {job.context?.clock_verified ? dubai(start)+' · ' : ''}{key}</option>)}
      </select></label>
      <p>Session length · {job.context?.session_durations_us[session]} µs</p>
    </>}
    {item && <><header><h3>{item.track_id ? 'Track #'+item.track_id : 'Manual journey'} · Visit {item.ordinal}</h3>
      <p>{exception && !times ? 'Unpaired evidence' : (item.origin || '?')+' → '+(item.destination || '?')} · {item.vehicle_class} · {item.decision}</p>
      {recovery ? <div className="tmc-anchor">
        <h3>Recovery candidate · {(recovery.gap_us/1e6).toFixed(3)} s gap</h3>
        <p>Entry #{recovery.entry_track_id}{recovery.entry_class && ' · '+recovery.entry_class}</p>
        <p>Exit #{recovery.exit_track_id} (visit {recovery.exit_ordinal}){recovery.exit_class && ' · '+recovery.exit_class}</p>
        {gap && <div className="tmc-row">
          <button title={'Clip '+(gap.before.seq+1)+' · Frame '+(gap.before.index+1)}
            onClick={() => jump?.(gap.before,'entry')}>Before gap</button>
          <button title={'Clip '+(gap.after.seq+1)+' · Frame '+(gap.after.index+1)}
            onClick={() => jump?.(gap.after,'exit')}>After gap</button>
        </div>}
        {recovery.entry_class && recovery.exit_class && recovery.entry_class!==recovery.exit_class &&
          <p className="dr-warn">The track classes differ. Check both views before choosing a class.</p>}
        <p className="dr-warn">{recovery.method==='split_track' ? 'Two different track IDs.' : 'Tracking gap.'} Verify vehicle identity at both gates.
          {exception ? ' This proposal is excluded from counts until accepted.' : ' Review the linked exit and reject it if this movement covers it.'}</p>
      </div> : item.reason && <p className="dr-warn">{item.reason.replaceAll('_',' ')}</p>}
      {item.recovery_partner && <p className="dr-warn">This exit is linked to a recovery candidate on track #{item.recovery_partner.entry_track_id},
        visit {item.recovery_partner.entry_ordinal}. Only one of the two can be accepted. Reject this exit if the accepted candidate covers it.</p>}
      {item.clipped_gate && <p className="dr-warn">Only part of the track is visible near the {item.clipped_gate} gate. Check the crossing on video.</p>}
      {item.reason==='ambiguous_lane_assignment' ? <p className="dr-warn">The original detection overlaps a divider at both gates. Check the wheels and lane markings before assigning a route.{item.decision!=='accept' && ' This trip is excluded until accepted.'}</p>
        : item.lane_boundary ? <p className="dr-warn">Within 1% of a lane boundary at {item.lane_boundary==='both'?'both gates':item.lane_boundary}. Check the original lane assignment on video.</p>
        : item.unstable && <p className="dr-warn">The pair changed when the gates moved by 1%. Check both crossings.</p>}
    </header>
    {(item.recovered || item.class_proposal) && <section className="tmc-anchor" aria-label="Original recount">
      <h3>Original recount</h3>
      {item.recovered && <p><strong className="dr-warn">Recovered {item.recovered}</strong>
        {' · '}Frames at the {item.recovered==='entry' ? 'start' : 'end'} of the track show the vehicle on both sides of the gate.
        {item.decision==='pending' && ' Check both crossings before accepting.'}</p>}
      {item.class_proposal && <>
        <p>Field class · {item.field_vehicle_class ?? 'Unavailable'}</p>
        <p><strong className="dr-accent">Proposed {item.class_proposal}</strong>
          {item.class_support!=null && item.class_views!=null && ' · '+item.class_support+' of '+item.class_views+' views'}</p>
        <details>
          <summary>Classification evidence</summary>
          {item.class_method==='uvh_passenger_consensus_v1' && <p>UVH passenger car consensus across views of this track.</p>}
          {item.class_method==='uvh_route_consensus_v2' && <p>Car size and shape at both gates agree with {item.class_peer_count} other cars on this route. Check the rider votes and inspect the body before accepting.</p>}
          {votes && <p>{votes}</p>}
          {item.class_method && <p>Method · {item.class_method}</p>}
          <p>The field record stays unchanged.</p>
        </details>
      </>}
    </section>}
    {(['entry','exit'] as const).map(side => {
      const label = exception && !times ? (side==='entry' ? 'Marker A' : 'Marker B') : side==='entry' ? 'Entry' : 'Exit'
      const before = item[side==='entry'?'entry_before_clip':'exit_before_clip']
      const after = item[side==='entry'?'entry_clip':'exit_clip']
      const us = item[side==='entry'?'entry_us':'exit_us']
      const utc = item[side==='entry'?'entry_time':'exit_time']
      return <div key={side} className="tmc-anchor">
        <strong>{label} · {us == null ? 'Missing' : (us/1e6).toFixed(6)+' s'}</strong>
        {exception && us != null && <p>{(side==='entry' ? item.origin : item.destination) || 'Track'} · {us} µs</p>}
        {job.context?.clock_verified && utc && <p>{dubai(utc)} Dubai</p>}
        <div className="tmc-row">
          {before && <button onClick={() => jump?.(before,side)} aria-label={label+' before'} title={'Frame '+(before.index+1)}>Before · Clip {before.seq+1}</button>}
          {after && <button onClick={() => jump?.(after,side)} aria-label={label+' after'} title={'Frame '+(after.index+1)}>After · Clip {after.seq+1}</button>}
        </div>
      </div>
    })}
    <details>
      <summary>Evidence IDs</summary><p>Session {item.session_id}</p><p>Event {item.id}</p>
      <p>Session length · {job.context?.session_durations_us[item.session_id]} µs</p>
    </details>
    {item.reviewer && <p>{item.reviewer} · {item.note || item.decision}</p>}</>}
    {editable && job.status === 'review' ? <fieldset disabled={busy}>
      {times && <div className="tmc-row">
        <button onClick={() => {
          setEntry(String(times.entry)); setExit(String(times.exit)); setClockHelp('')
          if (!route) setRoute(times.route)
        }}>Use gate times</button>
        <small>Check the route and vehicle class before accepting.</small>
      </div>}
      <label>Route<select value={route} onChange={e => setRoute(e.target.value)}>
        <option value="">Choose a visible movement</option>{allowed.map(r => <option key={r.id} value={r.id}>{labelRoute(r)}</option>)}
      </select></label>
      <label>Vehicle class<select value={code} onChange={e => setCode(e.target.value)}>
        {source.classes.map(c => <option key={c}>{c}</option>)}
      </select></label>
      {reviewGuidance(code) && <p>{reviewGuidance(code)}</p>}
      <details open={!item || item.kind === 'exception' || undefined}>
        <summary>Correct times · session µs</summary>
        <div className="tmc-grid">
          <label>Entry<input type="number" step={1} min={0} value={entry} onChange={e => {setEntry(e.target.value); setClockHelp('')}}/></label>
          <label>Exit<input type="number" step={1} min={0} value={exit} onChange={e => {setExit(e.target.value); setClockHelp('')}}/></label>
        </div>
        {captureTime && <div className="tmc-row">
          <button onClick={() => applyFrame('entry')}>Use frame for entry</button>
          <button onClick={() => applyFrame('exit')}>Use frame for exit</button>
        </div>}
        {clockHelp && <p role="status">{clockHelp}</p>}
        {entry && exit && !validTimes && <p className="dr-warn">Enter session times in order, within {job.plan.max_travel_seconds} seconds of each other.</p>}
        <p>Verify the same vehicle at both gates. Times start from the continuous session, including preceding clips.</p>
        {exception && !times && <p className="dr-warn">Markers may indicate only a tracking issue. Enter both confirmed crossing times to add a movement.</p>}
      </details>
      <label>Reason and evidence · {reviewer}<textarea maxLength={1000} rows={3} value={note} onChange={e => describe(e.target.value)}
        placeholder={needsReference(code) ? 'Include field log or evidence reference' : 'Describe the route and supporting frames'}/></label>
      <small>{note.length}/1000{needsReference(code) && ' · Include the supporting reference'}</small>
      <div className="tmc-row">
        <button className="dr-save" disabled={!validTimes || !allowed.some(r => r.id===route) || !note.trim()}
          onClick={() => update({...(item ? {event_id:item.id,decision:'accept'} : {session_id:session}),
            vehicle_class:code,route_id:route,entry_us:+entry,exit_us:+exit,note:note.trim()})}>
          {item ? 'Accept' : 'Save missed journey'}
        </button>
        {item && <button disabled={!note.trim()} onClick={() => update({event_id:item.id,decision:'reject',note:note.trim()})}>Reject</button>}
        {item && !!item.track_id && item.decision !== 'pending' && <button onClick={() => update({event_id:item.id,decision:'pending',note:note.trim()})}>Restore original</button>}
      </div>
      {job.validation && <p className="dr-warn">Saving changes clears the previous validation result.</p>}
    </fieldset> : <p>{job.status === 'frozen' ? 'Frozen draft' : 'Read-only access'}</p>}
  </aside>
}
