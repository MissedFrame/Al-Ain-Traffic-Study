import { useEffect, useState } from 'react'
import './ProfileComparison.css'

type Counts = Record<string, number>
type Leg = {
  policy_id?: string
  p95_host_ms?: number
  fps: number; processed: number; replaced: number; p95_decision_ms: number | null; classes: Counts
  coverage_gaps: number; max_gap_ms: number; wall_seconds: number; source_frames: number; scored: number
}
type Changes = { paired: number; paired_changes: Counts; review_suggestions: Counts }
type Clip = {
  label: string
  production: Leg
  previous?: Leg & Changes
  matching?: Leg & Changes
  candidate: Leg
  full_alternative: Counts
  evidence_review?: {
    profile: string; methods: Counts; postprocess_seconds: number
    frame_comparison?: { shared_frames: number; shared_samples: number | null }
    selection?: { queue_frames: number; deferred: number; replacements: { original: number; selected: number }[] }
    opinions: { seconds: number; track_id: string; production: string | null; alternative: string; method: string; successor: string | null; supporting_views: number; support_span_us: number }[]
  }
  roi: Counts
  training: { status: string; reason: string; views: number; tracks_scored: number; accepted_opinions: number }
  recording?: {
    evidence_review?: boolean; timing_groups?: Counts; eligible_unknowns?: Counts
    candidate_recovery_frames?: number; recovery_frames?: number; candidate_recovery_tracks?: number
    methods?: Counts; gained?: number; tracks: number; eligible_tracks: number; baseline: Counts
    previous?: Counts; query_only?: Counts; alternative: Counts; suggestions: Counts
    standalone?: Counts; standalone_withdrawals?: number; standalone_switched?: number; guarded?: number; guards?: Counts
    withdrawals: number; switched: number; error?: string; seconds: number
  }
} & Changes
type CoverageRun = {
  frames: number; tracks: number; total_tracks: number; replaced: number; lookahead: boolean
  tracking_fps: number; tracking_seconds: number; scoring_seconds: number; wall_seconds: number; fps: number
  counts: Counts; proposed_counts: Counts; first_frames: number; recovery_frames: number
  suggestions: { source_track_id: number; study_class: string; method: string; supporting_views: number; support_span_us: number }[]
  temporal_candidates: number; fragment_candidates: number; timing_limited: number
  timing_groups?: Counts; tentative_timing_candidates?: number
  temporal_preview?: { track: number; leader: string; views: number }[]
  fragment_preview?: { track: number; successor: number; gap_ms: number }[]
}
type CoverageClip = {
  label: string
  coverage_review: {
    production: CoverageRun; candidate: CoverageRun; matching_frames: number
    changed_labels: number; changed_reasons: number; withdrawals: number; switches: number
  }
}
type Job = {
  state: string; id?: string; stage?: string; detail?: string; progress?: number; message?: string
  source?: string; coverage_review?: boolean; profile_id?: string; serial_reference?: boolean; clips?: (Clip | CoverageClip)[]
}
type Source = { id: string; label: string; coverage_eligible?: boolean }
const endpoint = '/api/profile-comparison'
const sum = (counts: Counts) => Object.values(counts).reduce((n, count) => n + count, 0)

async function request(path = '', body?: object) {
  const response = await fetch(endpoint + path, body ? {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  } : { cache: 'no-store' })
  const data = await response.json()
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Could not load the comparison.')
  return data
}

function CoverageResults({ clip }: { clip: CoverageClip }) {
  const review = clip.coverage_review
  const { production, candidate } = review
  // Archived v1 reports also use the production slot for their serial reference.
  const serial = production.lookahead === false
  const baselineName = serial ? 'Previous serial baseline' : 'Production · parallel'
  const trackingMatches = review.matching_frames === production.frames && production.frames === candidate.frames
    && production.total_tracks === candidate.total_tracks && production.tracks === candidate.tracks
    && production.replaced === 0 && candidate.replaced === 0
  const classDrift = review.changed_labels || review.changed_reasons || review.withdrawals || review.switches
  const speedChange = production.fps > 0 ? 100 * (candidate.fps / production.fps - 1) : null
  function speedRow(name: string, run: CoverageRun) {
    return <tr><th scope="row">{name}</th>
      <td>{run.fps.toFixed(2)}</td><td>{run.wall_seconds.toFixed(1)} s</td>
      <td>{run.tracking_fps.toFixed(2)}</td><td>{run.tracking_seconds.toFixed(1)} s</td>
      <td>{run.scoring_seconds.toFixed(1)} s</td><td>{run.first_frames}</td><td>{run.recovery_frames}</td>
    </tr>
  }
  function classesRow(name: string, counts: Counts, proposed = false) {
    const total = sum(counts)
    return <tr className={proposed ? 'profile-comparison__full' : undefined}>
      <th scope="row">{name}</th><td>{total}</td>
      {['LV', 'MV', 'HV', 'MC', 'UNKNOWN'].map(key => <td key={key}>{counts[key] ?? 0}</td>)}
      <td>{total ? ((counts.UNKNOWN ?? 0) * 100 / total).toFixed(2) + '%' : '—'}</td>
    </tr>
  }
  return <article className="profile-comparison__coverage">
    <h4>{clip.label} · Coverage &amp; speed · recordings</h4>
    <dl className="profile-comparison__metrics">
      <div><dt>Combined FPS</dt><dd>{production.fps.toFixed(2)} → {candidate.fps.toFixed(2)}</dd>
        {speedChange !== null && <dd>{speedChange > 0 ? '+' : ''}{speedChange.toFixed(1)}% vs {serial ? 'serial baseline' : 'production'}</dd>}</div>
      <div><dt>Matching frames</dt><dd>{review.matching_frames} / {production.frames}</dd>
        <dd>{candidate.tracks} motor tracks of {candidate.total_tracks} total</dd></div>
      <div><dt>Automatic unknowns</dt><dd>{production.counts.UNKNOWN ?? 0} → {candidate.counts.UNKNOWN ?? 0}</dd>
        <dd>{candidate.timing_limited} lack enough spaced views</dd></div>
      <div><dt>Proposed for review</dt><dd>{candidate.suggestions.length}</dd>
        <dd>{candidate.proposed_counts.UNKNOWN ?? 0} unknown if all approved</dd></div>
    </dl>
    {!trackingMatches && <p role="alert">Tracking differed between runs. Review the evidence before comparing class counts.</p>}
    <p>{serial ? 'The previous serial baseline' : 'Production'} processed {production.frames} frames with {production.replaced} replaced. Coverage review processed {candidate.frames} with {candidate.replaced} replaced.</p>
    <div className="profile-comparison__scroll" tabIndex={0}>
      <table><caption>Processing time and UVH-26 samples</caption>
        <thead><tr>{['Profile', 'Combined FPS', 'Elapsed', 'Tracking FPS', 'Tracking', 'UVH-26', 'First pass', 'Recovery'].map(key => <th key={key} scope="col">{key}</th>)}</tr></thead>
        <tbody>{speedRow(baselineName, production)}{speedRow('Coverage review · parallel', candidate)}</tbody>
      </table>
    </div>
    <p>{serial
      ? 'The serial baseline prepares one frame at a time. The review pass adds both parallel preprocessing and UVH-26 review. Use tracking FPS to compare preprocessing schedules.'
      : 'Both passes use parallel preprocessing. Coverage review reallocates recovery frames and checks possible track fragments.'}</p>
    <p>Tracking FPS includes decoding, detection, tracking and frame checks. Combined FPS divides source frames by elapsed time including startup, tracking and UVH-26 scoring. It excludes preview, database writes and exports.</p>
    <div className="profile-comparison__scroll" tabIndex={0}>
      <table><caption>Motor tracks by class</caption>
        <thead><tr>{['Profile', 'Total', 'LV', 'MV', 'HV', 'MC', 'Unknown', 'Unknown rate'].map(key => <th key={key} scope="col">{key}</th>)}</tr></thead>
        <tbody>{classesRow(baselineName, production.counts)}
          {classesRow('Coverage · automatic', candidate.counts)}
          {classesRow('If all proposals are approved', candidate.proposed_counts, true)}</tbody>
      </table>
    </div>
    <p role={classDrift ? 'alert' : undefined}>Automatic decisions · Class changes {review.changed_labels} · Reason changes {review.changed_reasons} · Withdrawals {review.withdrawals} · Switches {review.switches}.</p>
    <p>Tracks with recurring class evidence · {candidate.temporal_candidates}. Possible fragments · {candidate.fragment_candidates}. All track IDs stay separate.</p>
    {candidate.timing_groups && <div className="profile-comparison__diagnostics">
      <strong>Why tracks lack enough evidence</strong>
      <p>Fewer than three observations · {candidate.timing_groups.too_few_observations ?? 0} &nbsp; Under 500 ms · {candidate.timing_groups.too_short ?? 0} &nbsp; Too close together · {candidate.timing_groups.insufficient_spacing ?? 0}</p>
      <p>Including observations before confirmation would make {candidate.tentative_timing_candidates ?? 0} more tracks eligible. These observations stay out of automatic voting.</p>
      {!!candidate.temporal_preview?.length && <>
        <strong>Recurring class evidence · {candidate.temporal_preview.length} of {candidate.temporal_candidates} tracks</strong>
        <p>{candidate.temporal_preview.map(t => '#' + t.track + ' · ' + t.leader + ' in ' + t.views + ' independent views').join('  /  ')}</p>
      </>}
      {!!candidate.fragment_preview?.length && <>
        <strong>Possible continuations · {candidate.fragment_preview.length} of {candidate.fragment_candidates} pairs</strong>
        <p>{candidate.fragment_preview.map(t => '#' + t.track + ' → #' + t.successor + ' · ' + t.gap_ms.toFixed(0) + ' ms gap').join('  /  ')}</p>
      </>}
      <p>These checks help prioritize manual inspection. They do not count as additional classifications.</p>
    </div>}
    {candidate.suggestions.length > 0 && <div className="profile-comparison__scroll" tabIndex={0}>
      <table><caption>Suggestions for human review · saved labels remain unchanged</caption>
        <thead><tr>{['Track', 'Proposed class', 'Evidence', 'Views', 'Span'].map(key => <th key={key} scope="col">{key}</th>)}</tr></thead>
        <tbody>{candidate.suggestions.map(suggestion => <tr key={suggestion.source_track_id}>
          <th scope="row">#{suggestion.source_track_id}</th><td>{suggestion.study_class}</td>
          <td>{suggestion.method === 'unanimous_endpoint' ? 'Longer support' : suggestion.method === 'supplemental_views' ? 'Additional observations' : suggestion.method.replaceAll('_', ' ')}</td>
          <td>{suggestion.supporting_views}</td><td>{(suggestion.support_span_us / 1000).toFixed(0)} ms</td></tr>)}</tbody>
      </table>
    </div>}
  </article>
}

export function ComparisonResults({ clip }: { clip: Clip | CoverageClip }) {
  if ('coverage_review' in clip) return <CoverageResults clip={clip} />
  const { production, candidate, full_alternative, recording, training } = clip
  const revised = production.policy_id === 'uvh26_live_query_aware_v3'
  const previous = revised && clip.previous
  const matching = !revised && clip.matching
  const productionName = revised ? 'Production · revised matching' : 'Production'
  const review = clip.evidence_review
  const comparisonName = review ? 'Evidence review · proposed' : revised ? 'Experimental' : 'Comparison'
  function row(name: string, counts: Counts, leg?: Leg, recorded = false) {
    return <tr className={name === comparisonName ? 'profile-comparison__full' : undefined}><th scope="row">{name}</th><td>{sum(counts)}</td>
      {['LV', 'MV', 'HV', 'MC', 'UNKNOWN', 'UNSAMPLED'].map(key => <td key={key}>{counts[key] ?? 0}</td>)}
      {!recorded && <><td>{leg?.fps.toFixed(2) ?? '—'}</td><td>{leg?.replaced ?? '—'}</td><td>{leg?.p95_decision_ms ?? '—'}</td></>}</tr>
  }
  const columns = ['Profile', 'Total', 'LV', 'MV', 'HV', 'MC', 'Unknown', 'Unsampled']
  const legs: [string, Leg][] = []
  if (previous) legs.push(['Previous production', previous])
  legs.push([productionName, production])
  if (matching) legs.push(['Revised matching only', matching])
  legs.push([comparisonName, candidate])
  const gaps = legs.filter(([, leg]) => leg.coverage_gaps > 0)
  const missing = legs.some(([, leg]) => !leg.scored)
  function changes(direction: string, result: Changes) {
    const delta = result.paired_changes
    const suggestions = sum(result.review_suggestions)
    return <p>{direction} · {result.paired} matched crossings · {delta.gained ?? 0} gained a class · {delta.lost ?? 0} lost a class · {delta.known_switch ?? 0} switched class · {suggestions} review {suggestions === 1 ? 'suggestion' : 'suggestions'}.</p>
  }
  return <article>
    <h4>{clip.label}</h4>
    {!revised && <p>Archived comparison. Production used the previous matching policy for this replay.</p>}
    {(gaps.length > 0 || missing) && <div role="alert">
      {missing && <p>Live classifications cannot be compared. {legs.map(([name, leg]) => `${name} scored ${leg.scored} frames.`).join(' ')} A zero here means no classification evidence.</p>}
      {gaps.length > 0 && <p>Incomplete live coverage. {gaps.map(([name, leg]) => `${name} had ${leg.coverage_gaps} ${leg.coverage_gaps === 1 ? 'gap' : 'gaps'} (longest ${leg.max_gap_ms} ms).`).join(' ')} Missed crossings can distort these totals.</p>}
    </div>}
    <div className="profile-comparison__scroll" tabIndex={0}>
      <table><caption>Simulated live crossings · fixed test line</caption>
        <thead><tr>{[...columns, 'FPS', 'Replaced', 'Score P95 (ms)'].map(k => <th key={k}>{k}</th>)}</tr></thead>
        <tbody>{previous && row('Previous production', previous.classes, previous)}
          {row(productionName, production.classes, production)}
          {matching && row('Revised matching only', matching.classes, matching)}
          {row(comparisonName, full_alternative, candidate)}
          {row(review ? 'Same replay before review' : 'Production voting on experimental tracks', candidate.classes)}</tbody>
      </table>
    </div>
    {previous && changes('Previous production → Production', previous)}
    {matching && changes('Production → Revised matching only', matching)}
    {changes(`Production → ${comparisonName}`, clip)}
    {review ? <>
      {review.selection && review.frame_comparison && <>
        <p>Same review frames · {candidate.classes.UNKNOWN ?? 0} unknown before suggestions · {full_alternative.UNKNOWN ?? 0} after. The two timed runs share {review.frame_comparison.shared_frames} processed frames{review.frame_comparison.shared_samples != null ? ` and ${review.frame_comparison.shared_samples} UVH-26 samples` : ''}.</p>
        <p>Review queue · {review.selection.queue_frames} frames maximum · Samples held for one more view {review.selection.deferred} · Later frames selected {review.selection.replacements.length}. P95 delay from decoding to server · {production.p95_host_ms} ms production · {candidate.p95_host_ms} ms review.</p>
      </>}
      <p>Review only · {review.methods.truck_consensus ?? 0} truck decisions · {review.methods.fragment_link ?? 0} track links · {review.methods.span_extension ?? 0} timing adjustments. Original crossings and accepted classes stay unchanged.</p>
      {review.opinions.length > 0 && <div className="profile-comparison__scroll" tabIndex={0}>
        <table><caption>Suggested changes on this replay</caption>
          <thead><tr>{['Time', 'Track', 'Production run', 'Proposal', 'Evidence', 'Views', 'Span'].map(col => <th key={col} scope="col">{col}</th>)}</tr></thead>
          <tbody>{review.opinions.map((op,i) => <tr key={i}><th scope="row">{op.seconds.toFixed(2)} s</th>
            <td>#{op.track_id.split(':').pop()}</td><td>{op.production ?? 'Unpaired'}</td><td>{op.alternative}</td>
            <td>{op.method === 'fragment_link' ? 'Continuation #' + op.successor?.split(':').pop() : op.method === 'truck_consensus' ? 'Strong truck views' : 'Longer support'}</td>
            <td>{op.supporting_views}</td><td>{(op.support_span_us / 1000).toFixed(0)} ms</td></tr>)}</tbody>
        </table>
      </div>}
    </> : <p>{clip.roi.accepted ?? 0} extra motorcycle detections across {clip.roi.passes ?? 0} checks · {clip.roi.deferred ?? 0} checks deferred under load. Multiple detections may represent one vehicle.</p>}
    {legs.map(([name, leg]) => <p key={name}>{name} processed {leg.processed} of {leg.source_frames} frames in {leg.wall_seconds.toFixed(1)} s. UVH-26 scored {leg.scored} frames.</p>)}
    <p>FPS follows the video clock. Wall time includes startup. Score P95 measures the delay from frame admission to UVH-26 scoring, including queue time. Experimental classes are finalized at the end of each track.</p>
    {review ? <p>The last live row shows the same frames and tracks before suggestions. The replay uses standard tracking and motorcycle detection. Checking continuations and assembling evidence took {review.postprocess_seconds.toFixed(2)} s after playback.</p>
      : <p>The last row applies production voting to the same experimental frames and tracks, so it shares the experimental replay timings.</p>}
    {recording && (recording.error ? <p role="alert">{recording.error}</p> : <>
      <div className="profile-comparison__scroll" tabIndex={0}>
        <table><caption>Saved recording · {recording.tracks} fixed tracks</caption>
          <thead><tr>{columns.map(k => <th key={k}>{k}</th>)}</tr></thead>
          <tbody>{revised && recording.previous && row('Previous production', recording.previous, undefined, true)}
            {row(productionName, recording.baseline, undefined, true)}
            {!revised && recording.query_only && row('Revised matching only', recording.query_only, undefined, true)}
            {row(comparisonName, recording.alternative, undefined, true)}</tbody>
        </table>
      </div>
      <p>Review suggestions {sum(recording.suggestions)} · Withdrawals {recording.withdrawals} · Class switches {recording.switched} · {recording.seconds.toFixed(1)} s for shared inference.</p>
      {recording.evidence_review ? <>
        {recording.standalone && <p>Before safeguards · Unknown {recording.standalone.UNKNOWN ?? 0} · Withdrawals {recording.standalone_withdrawals} · Switches {recording.standalone_switched}. Changes blocked {recording.guarded ?? 0} · Unsupported gains {recording.guards?.unsupported_gain ?? 0}.</p>}
        <p>Recovery targeted {recording.candidate_recovery_tracks} unresolved tracks on {recording.candidate_recovery_frames} frames. Production used {recording.recovery_frames} recovery frames. Both profiles share first-pass inference.</p>
        <p>Gained {recording.gained ?? 0} classes · {recording.methods?.span_extension ?? 0} timing adjustments · {recording.methods?.truck_consensus ?? 0} truck decisions.</p>
      </> : <p>The experimental profile also selects higher-quality frames. Revised matching keeps the previous frame selection.</p>}
      {recording.timing_groups && recording.eligible_unknowns ? <>
        <p>Timing eligibility · {recording.eligible_tracks} eligible · {recording.timing_groups.too_few_observations ?? 0} with fewer than three observations · {recording.timing_groups.too_short ?? 0} shorter than 500 ms · {recording.timing_groups.insufficient_spacing ?? 0} with insufficient spacing.</p>
        <p>Unknown among eligible tracks · {recording.eligible_unknowns.baseline} in production · {recording.eligible_unknowns.alternative} proposed. All tracks remain in the totals.</p>
      </> : <p>{recording.tracks - recording.eligible_tracks} tracks lack enough spaced observations to qualify for a class, even with perfect matching.</p>}
    </>)}
    <p>Blind review worksheet · {training.views} views. {training.status === 'scored'
      ? `Local model scored ${training.tracks_scored} tracks and suggested ${training.accepted_opinions} classes.`
      : training.reason === 'no_unresolved_views' ? 'No unresolved crossings with usable views.'
      : training.reason === 'calibrated_run_required' ? 'No calibrated local model configured.'
      : 'Local scoring unavailable · ' + training.reason.replaceAll('_', ' ')}</p>
  </article>
}

export function ProfileComparison({ disabled }: { disabled: boolean }) {
  const [open, setOpen] = useState(false)
  const [sources, setSources] = useState<Source[]>([])
  const [source, setSource] = useState('')
  const [profile, setProfile] = useState('experimental')
  const [includePrevious, setIncludePrevious] = useState(false)
  const [serialReference, setSerialReference] = useState(false)
  const [job, setJob] = useState<Job>()
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const [revision, setRevision] = useState(0)
  const running = job?.state === 'running'
  const coverageReview = profile === 'coverage'
  const options = coverageReview ? sources.filter(s => s.coverage_eligible) : sources
  const selected = options.some(s => s.id === source) ? source : ''

  useEffect(() => {
    if (!open || pending) return
    let active = true
    let timer = 0
    const failure = (err: Error) => { if (active) setError(err.message) }
    request('/sources').then((options: Source[]) => {
      if (!active) return
      const demos = options.filter(s => s.id === '90' || s.id === '180')
      if (demos.length === 2)
        options.unshift({ id: 'both', label: 'Both demos · 90 s and 180 s', coverage_eligible: demos.every(s => s.coverage_eligible) })
      setSources(options)
      setSource(prev => options.some(o => o.id === prev) ? prev : options[0]?.id ?? '')
    }).catch(failure)
    async function refresh() {
      try {
        const result: Job = await request()
        if (!active) return
        setJob(result)
        if (result.state === 'running') {
          if (result.coverage_review) {
            setProfile('coverage')
            setSerialReference(result.serial_reference ?? (result.profile_id === 'recording_coverage_v1'))
            if (result.source) setSource(result.source)
          }
          timer = window.setTimeout(refresh, 2000)
        }
      } catch (err) { failure(err as Error) }
    }
    void refresh()
    return () => { active = false; clearTimeout(timer) }
  }, [open, pending, revision])

  async function submit() {
    setPending(true)
    setError('')
    try {
      if (running) setJob(await request('/' + job.id + '/stop', {}))
      else if (selected) {
        const selection = { source: selected, include_previous: !coverageReview && includePrevious,
          ...(profile === 'evidence' ? { evidence_review: true } : {}),
          ...(coverageReview ? { coverage_review: true } : {}),
          ...(coverageReview && serialReference ? { serial_reference: true } : {}) }
        setJob({ ...await request('', selection), state: 'running' })
      }
    } catch (err) { setError((err as Error).message) }
    finally { setPending(false) }
  }

  return <details className="profile-comparison" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>Production vs experimental · isolated replay</summary>
    <p>Production uses revised UVH-26 matching. Choose a comparison for the next run. Saved tracks are rescored when available. This leaves saved runs and default settings unchanged.</p>
    <label className="profile-comparison__choice">Comparison profile
      <select disabled={pending || running} value={profile} onChange={event => setProfile(event.target.value)}>
        <option value="experimental">Experimental tracker and motorcycle checks</option>
        <option value="evidence">Evidence review · standard tracker</option>
        <option value="coverage">Coverage &amp; speed · recordings</option>
      </select>
    </label>
    {coverageReview ? <>
      <p>Run two full recording passes on CUDA. Production prepares the next frame on the CPU during GPU detection. Coverage review uses the same parallel processing and recovery budget, selects better-spaced views and flags recurring class evidence and possible track fragments.</p>
      <label className="profile-comparison__option"><input type="checkbox" checked={serialReference}
        disabled={pending || running} onChange={event => setSerialReference(event.target.checked)} /> Use previous serial baseline</label>
      {serialReference && <p>The previous serial baseline replaces the production pass for this comparison. Coverage review stays parallel. Compare tracking FPS to see how preprocessing affects speed.</p>}
      <p>Choose a recording processed with revised UVH-26 matching or a demo with a matching saved run. Finish other analyses first. Suggestions leave saved labels unchanged.</p>
    </> : <>
      {profile === 'evidence'
        ? <p>Review truck votes and possible track continuations. A two-frame queue absorbs brief delays. The classifier can wait one frame for a missing truck within the same sample interval. Saved comparisons preserve accepted classes and flag unsupported changes.</p>
        : <p>The experimental replay changes bus and truck tracking, adds motorcycle checks and uses adaptive voting.</p>}
      <label className="profile-comparison__option"><input type="checkbox" checked={includePrevious}
        disabled={pending || running} onChange={event => setIncludePrevious(event.target.checked)} /> Include previous production</label>
      <p>This adds a separate 10 Hz live replay using the previous matching policy and standard tracking.</p>
      <p>Requires CUDA. Finish other analyses first. Each video plays {includePrevious ? 'three times' : 'twice'} at source speed. Both demos take at least {includePrevious ? '13 minutes 30 seconds' : '9 minutes'} plus model startup and saved-track scoring.</p>
    </>}
    <div className="review-studio__actions">
      <label>Comparison source <select value={selected} disabled={pending || running} onChange={event => setSource(event.target.value)}>
        {!selected && <option value="">{options.length ? 'Choose an eligible recording' : 'No eligible recordings'}</option>}
        {options.map(option => <option key={option.id} value={option.id}>{option.label}</option>)}
      </select></label>
      <button type="button" className={running ? 'review-studio__secondary' : 'ns-btn--primary'}
        disabled={pending || !job || (!running && (disabled || !selected))} onClick={() => void submit()}>
        {running ? 'Stop comparison' : 'Start comparison'}</button>
      <button type="button" className="review-studio__secondary" disabled={pending}
        onClick={() => { setError(''); setRevision(n => n + 1) }}>Refresh comparison</button>
    </div>
    {error && <p role="alert">{error}</p>}
    {running && <div role="status"><p>{job.stage ?? 'Preparing comparison…'}</p>
      {job.coverage_review && <p>{serialReference ? 'Previous serial baseline' : 'Production · parallel'} vs coverage review · parallel</p>}
      {job.detail && <p>{job.detail}</p>}
      <progress aria-label="Comparison progress" value={job.progress} max={100} /></div>}
    {job?.state === 'failed' && <p role="alert">{job.message ?? 'Comparison failed. Check the job log in output/vision/profile-comparisons.'} {job.id}</p>}
    {job?.state === 'cancelled' && <p role="status">Comparison stopped.</p>}
    {job?.state === 'complete' && <p role="status"><a href={endpoint + '/' + job.id + '/download'} download>Download comparison evidence</a> · {job.coverage_review ? 'Includes per-track evidence and timing checks.' : 'Includes per-track support and uncalibrated scores.'} Accuracy requires human labels.</p>}
    {job?.clips?.map(clip => <ComparisonResults key={clip.label} clip={clip} />)}
  </details>
}
