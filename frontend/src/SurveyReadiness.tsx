type Volume = {
  roles: string[]
  required_bytes: number
  free_bytes: number | null
  shortfall_bytes: number | null
}

export type StoragePlan = {
  status: 'estimated' | 'unverified' | 'insufficient'
  planned_bytes: number
  existing_bytes: number
  recording_bytes: number
  recording_shortfall_bytes: number | null
  staged_zip_bytes: number
  destination_bytes: number
  reserve_bytes: number
  backup_video_bytes?: number | null
  retention_notice?: string
  volumes: Volume[]
  index_delivery?: {
    status: 'estimated' | 'unverified' | 'insufficient'
    volumes: Volume[]
    scratch_bytes: number
    zip_limit_bytes: number
    includes_video: false
  }
  issues: string[]
}

export type Submission = { status: 'draft'; certified: false; blockers: Record<string, string> }

const bytes = (n: number) => Number.isSafeInteger(n) && n >= 0
const measured = (n: number | null) => n === null || bytes(n)
const messages = (v: unknown) => Array.isArray(v) && v.every(s => typeof s === 'string')
const gb = (n: number | null) => n === null ? 'unknown' : n > 0 && n < 1e8 ? '<0.1 GB' : (n / 1e9).toFixed(1) + ' GB'

const validVolumes = (list: Volume[]) => Array.isArray(list) && list.length > 0 &&
  list.every(v => v && messages(v.roles) && bytes(v.required_bytes) && measured(v.free_bytes) && measured(v.shortfall_bytes))

export function validStorage(s: StoragePlan) {
  return !!s && ['estimated', 'unverified', 'insufficient'].includes(s.status)
    && [s.planned_bytes, s.existing_bytes, s.recording_bytes, s.staged_zip_bytes,
      s.destination_bytes, s.reserve_bytes].every(bytes) && measured(s.recording_shortfall_bytes)
    && (s.backup_video_bytes === undefined || measured(s.backup_video_bytes))
    && (s.retention_notice === undefined || typeof s.retention_notice === "string")
    && messages(s.issues) && validVolumes(s.volumes)
    && (s.index_delivery === undefined || !!s.index_delivery && s.index_delivery.includes_video === false
      && ['estimated', 'unverified', 'insufficient'].includes(s.index_delivery.status)
      && bytes(s.index_delivery.scratch_bytes) && bytes(s.index_delivery.zip_limit_bytes)
      && validVolumes(s.index_delivery.volumes))
}

function Volumes({ list }: { list: Volume[] }) {
  return <ul>{list.map((volume, i) => <li key={i}>
    <strong>{volume.roles.join(' + ')}</strong> · {gb(volume.required_bytes)} required · {gb(volume.free_bytes)} free
    {!!volume.shortfall_bytes && <strong> · Short by {gb(volume.shortfall_bytes)}</strong>}
  </li>)}</ul>
}

export function StorageEstimate({ plan }: { plan?: StoragePlan }) {
  if (!plan || !validStorage(plan)) return <p>Campaign storage unverified. Check each drive before recording or exporting.</p>
  const short = (plan.recording_shortfall_bytes ?? 0) > 0
  const index = plan.index_delivery
  const title = short ? 'Recording space short by ' + gb(plan.recording_shortfall_bytes)
    : plan.status === 'insufficient' ? 'Full video ZIP exceeds available space'
    : plan.status === 'unverified' ? 'Storage needs confirmation' : 'Estimated campaign storage'
  return <details className="dp-checks field-survey__block" open={plan.status === 'insufficient' || short}>
    <summary>{title}</summary>
    <p>Planned video {gb(plan.planned_bytes)} · Recorded {gb(plan.existing_bytes)} · Remaining allowance {gb(plan.recording_bytes)} · Reserve {gb(plan.reserve_bytes)}</p>
    {index && <>
      <p><strong>Recording and verified video index</strong> · Originals stay in the archive. The ZIP contains no video.</p>
      <Volumes list={index.volumes}/>
      <p>Includes {gb(index.scratch_bytes)} for work files and up to {gb(index.zip_limit_bytes)} per ZIP copy.</p>
    </>}
    <p><strong>Recording and full video ZIP</strong> · Staging {gb(plan.staged_zip_bytes)} · Delivery {gb(plan.destination_bytes)}</p>
    <Volumes list={plan.volumes}/>
    {plan.issues.map((issue, i) => <p key={i}>{issue}</p>)}
    {plan.backup_video_bytes !== undefined && <p>Separate video backup estimate {gb(plan.backup_video_bytes)}. {plan.retention_notice}</p>}
    <p>Estimates do not reserve disk space. No automatic deletion. Stop all recording and disarm the schedule before exporting.</p>
  </details>
}

export function DraftChecks({ submission }: { submission?: Submission }) {
  if (!submission) return <p>Draft delivery checks unavailable. Refresh before handover.</p>
  const rows = Object.entries(submission.blockers)
  return <details className="dp-checks field-survey__block">
    <summary>Draft delivery · {rows.length} checks outstanding</summary>
    <ul>{rows.map(([key, message]) => <li key={key}>{message}</li>)}</ul>
    <p>Check the exported Submission sheet for counter evidence, original video and independent weaving counts. A draft still requires reviewer approval.</p>
  </details>
}
