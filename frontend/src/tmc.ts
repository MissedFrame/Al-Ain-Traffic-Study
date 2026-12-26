/** Review Studio contracts. All image coordinates are normalized in the source view.
 * Frame indices refer to one sealed clip, times to a single continuous session. */
export type Point = [number, number]
export type Gate = {
  name: string; arm: string; line: number[]; role: 'entry'|'exit'|'both'
  enter_direction: 'negative_to_positive'|'positive_to_negative'
}
export type Route = { id: string; origin: string; destination: string; turn: string; blind: boolean }
export type Plan = {
  kind: 'turning'|'weaving'; gates: Gate[]; routes: Route[]; max_travel_seconds: number
  perspective: Point[] | null; clock_offset_ms: number; clock_verified: boolean
}
export type Clip = {
  epoch: string; seq: number; sha: string; started: string; frames: number; duration: number
  session_id: string; offset_frames: number; origin: string; start_us: number
}
export type Anchor = Pick<Clip,'epoch'|'seq'|'sha'> & { index: number; seek?: number }
export type ItcScope = {
  site: null | {
    id:string; reference:string; section:string; area:string
    easting:number; northing:number; kind:Plan['kind']
    confirmed?:boolean; crs?:string|null; confirmation?:string|null
  }
  dates:string[]; project_id:string | null
}
export type ItcAssessment = ItcScope & {
  status:'held'|'review'; expected_quarters:number; covered_quarters:number; eligible_starts:string[]
  checks:{key:string; label:string; ok:boolean; detail:string}[]
  mapping:Record<string,string>
}
export type Source = {
  itc?: ItcScope
  source_id: string; continuous: boolean; clips: Clip[]; classes: string[]; plan: Plan | null
  jobs: { job_id: string; status: string; revision: number; created: string; queued?:boolean }[]
}
export type Journey = {
  id: string; session_id: string; track_id: number; ordinal: number; kind: 'movement'|'exception'
  route_id: string | null; origin: string | null; destination: string | null
  entry_us: number | null; exit_us: number | null; entry_time: string | null; exit_time: string | null
  entry_clip: Anchor | null; exit_clip: Anchor | null; entry_before_clip: Anchor | null; exit_before_clip: Anchor | null
  decision: 'pending'|'accept'|'reject'; note: string; vehicle_class: string
  reviewer: string | null; path: Point[]; unstable: boolean; reason: string
  clipped_gate?: 'entry'|'exit'
  lane_boundary?: 'entry'|'exit'|'both'
  // Original recount evidence persists when a reviewer changes a class, route or time.
  recovery?: {method:string; entry_track_id:number; exit_track_id:number; exit_ordinal:number; gap_us:number
    entry_class?:string; exit_class?:string; entry_last_frame?:number; exit_first_frame?:number}
  recovery_partner?: {entry_track_id:number; entry_ordinal:number}
  recovered?: 'entry'|'exit'; field_vehicle_class?: string; class_proposal?: string
  class_method?: string; class_peer_count?: number; class_support?: number; class_views?: number; class_native_votes?: string
}
export function nativeVotes(raw?:string):string {
  if (!raw) return ''
  try {
    const votes=JSON.parse(raw)
    if (!votes || typeof votes!=='object' || Array.isArray(votes)) return ''
    const entries=Object.entries<number>(votes)
    if (entries.some(([,n])=>!Number.isSafeInteger(n) || n<=0)) return ''
    return entries.sort((a,b)=>b[1]-a[1]).map(([name,n])=>name+' × '+n).join(' · ')
  } catch { return '' }
}
export type Events = { items: Journey[]; total: number; next_cursor: number | null; revision:number }
type Period = { start: string; coverage: string; total: number | null; candidates: number }
type Summary = {
  total: number; unknown: number; warnings: string[]; pending: number; exceptions: number; rejected: number
  weaving_gates?: {gate:string; arm:string; side:'entry'|'exit'; routes:number; blind:number
    paired:number|null; reviewed:number|null; sensitive:number|null; open:number}[]
  counts: (Omit<Route,'id'> & { route_id: string; approach: string; departure: string; total: number; classes: Record<string, number> })[]
  coverage: string; quarters: Period[]; hours: Period[]
  peak: { start: string; total: number } | null
  peaks: { period: string; start: string | null; total: number | null; coverage: string }[]
}
type Score = {
  precision: number | null; recall: number | null; matched: number; missed: number; extra: number
  possible_wrong_routes: number; ambiguous: number; class_correct: number; class_unresolved: number; class_wrong: number
  quarter_shifts: number | null; wape: number | null
  tolerance_ms: number; reference_sha256: string; bin_basis: string; missed_rows: number[]; extra_ids: string[]
  wrong_examples: { row:number; reference:string; predicted:string; event_id:string }[]
  routes: { route_id: string; reference: number; predicted: number; matched: number; missed: number; extra: number }[]
}
export type Job = {
  itc?: ItcAssessment
  created: string
  queued?: boolean
  job_id: string; status: 'running'|'review'|'frozen'|'failed'; revision: number; plan: Plan; error?: string | null
  quality: Record<string,number>; summary: Summary | null; validation: Score | null; progress: number; sensitivity: boolean
  context: { clock_verified: boolean; continuous: boolean; start: string; end: string; duration_us: number
    session_starts: Record<string,string>; session_durations_us: Record<string,number>
    reopened_from?: {job_id:string; revision:number; frozen_digest:string} } | null
}
export function canEditTmc(permissions:string[]) {
  return permissions.some(p => p==='setup' || p==='review' || p==='operate')
}
export const emptyPlan = (): Plan => ({
  kind: 'turning', gates: [], routes: [], perspective: null,
  max_travel_seconds: 120, clock_verified: false, clock_offset_ms: 0,
})
export const dubai = (iso: string) => new Date(iso).toLocaleString('en-GB', {
  timeZone:'Asia/Dubai', day:'2-digit', month:'short', year:'numeric', hour:'2-digit', minute:'2-digit', second:'2-digit', hour12:false,
})
export const labelRoute = (r: Route) => r.id + ' · ' + r.origin + ' → ' + r.destination + ' · ' + r.turn
export const percent = (value: number | null) => value == null ? '—' : (value * 100).toFixed(1) + '%'

/** Dubai survey windows from HSR Table 1. Only count server-eligible quarter starts.
 * A local timeline with a complete hour says nothing about site or route eligibility. */
export const hsrPeriods = [
  {label:'AM', start:'06:00', end:'09:00'},
  {label:'Midday', start:'12:00', end:'15:00'},
  {label:'PM', start:'17:00', end:'20:00'},
]
export function shiftCoverage(itc: ItcAssessment) {
  const eligible = new Set(itc.eligible_starts.map(value => Date.parse(value)))
  return itc.dates.map(date => ({
    date,
    day: new Date(date+'T12:00:00+04:00').toLocaleDateString('en-GB',{
      timeZone:'Asia/Dubai',weekday:'short',day:'2-digit',month:'short',year:'numeric',
    }),
    periods: hsrPeriods.map(p => {
      const start = Date.parse(date+'T'+p.start+':00+04:00')
      const slots = Array.from({length:12},(_,i) => {
        const time = start + i*900_000
        return {
          covered:Number.isFinite(time) && eligible.has(time),
          label:String(Number(p.start.slice(0,2))+Math.floor(i/4)).padStart(2,'0')+':'+String((i%4)*15).padStart(2,'0'),
        }
      })
      return {...p, slots, count:slots.filter(s => s.covered).length}
    }),
  }))
}
export function itcStatus(itc?: ItcAssessment) {
  if (!itc?.checks.length) return 'HSR checks unavailable'
  const count = itc.checks.filter(c => !c.ok).length
  if (count) return 'Shift on hold · '+count+' open check'+(count===1 ? '' : 's')
  return itc.status==='review' ? 'Shift ready for handover review' : 'Shift on hold'
}
export function tmcUrl(base: string, shift: string, path: string, params: Record<string,string> = {}) {
  return base + '/tmc/' + path + '?' + new URLSearchParams({ shift_id:shift, ...params })
}
export async function tmcRequest<T>(url: string, body?: object, signal?: AbortSignal): Promise<T> {
  const timeout = AbortSignal.timeout(180000)
  const response = await fetch(url, {
    mode:'same-origin', redirect:'error', cache:'no-store', signal:signal ? AbortSignal.any([signal,timeout]) : timeout,
    ...(body && {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)}),
  })
  const data = await response.json()
  if (!response.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : 'Check the selected shift and TMC settings.')
  return data
}
export function clipFor(clips: Clip[], session: string, anchor: Anchor) {
  return clips.findIndex(c => c.session_id === session && c.epoch === anchor.epoch && c.seq === anchor.seq &&
    c.sha === anchor.sha && Number.isInteger(anchor.index) && anchor.index >= 0 && anchor.index < c.frames)
}
/** Recovery observations use one-based session frame numbers. Resolve only
 * unambiguous frames in the event's own session, without estimating a seek time. */
export function gapAnchors(clips:Clip[], item:Journey) {
  const before = item.recovery?.entry_last_frame, after = item.recovery?.exit_first_frame
  if (before==null || after==null || !Number.isSafeInteger(before) || !Number.isSafeInteger(after) ||
    before<1 || before>=after) return
  function locate(frame:number):Anchor|undefined {
    const matches = clips.filter(c => c.session_id===item.session_id && Number.isSafeInteger(c.offset_frames) &&
      c.offset_frames>=0 && frame>c.offset_frames && frame<=c.offset_frames+c.frames)
    if (matches.length!==1) return
    const {epoch,seq,sha,offset_frames} = matches[0]!
    return {epoch,seq,sha,index:frame-offset_frames-1}
  }
  const left=locate(before), right=locate(after)
  if (left && right) return {before:left,after:right}
}
/** Some exceptions store a second entry or a tracking break as the exit.
 * Offer times only for gate pairs backed by both original frame brackets. */
export function gateTimes(clips:Clip[], plan:Plan, item:Journey) {
  if (item.kind!=='exception' || item.decision==='accept' ||
    !(item.recovery?.method || ['possible_identity_jump_at_gate','fragmented_traversal','ambiguous_lane_assignment'].includes(item.reason))) return
  const {entry_us:entry, exit_us:exit, route_id:route} = item
  if (entry==null || exit==null || !Number.isSafeInteger(entry) || !Number.isSafeInteger(exit) ||
    entry<0 || entry>=exit || exit-entry > plan.max_travel_seconds*1e6 || !route ||
    !plan.routes.some(r=>r.id===route && !r.blind && r.origin===item.origin && r.destination===item.destination)) return
  const frames:number[] = []
  for (const anchor of [item.entry_before_clip,item.entry_clip,item.exit_before_clip,item.exit_clip]) {
    if (!anchor) return
    const clip = clips[clipFor(clips,item.session_id,anchor)]
    if (!clip) return
    frames.push(clip.offset_frames+anchor.index)
  }
  if (frames[0]!<frames[1]! && frames[1]!<=frames[2]! && frames[2]!<frames[3]!) return {entry,exit,route}
}
export function clipUrl(base: string, shift: string, clip: Clip, index?: number) {
  const params = new URLSearchParams({shift_id:shift,sha:clip.sha})
  if (index != null) params.set('index', String(index))
  return base + '/studio/' + encodeURIComponent(clip.epoch) + '/' + clip.seq + (index == null ? '' : '/frame') + '?' + params
}
export function nextKey(prefix: string, taken: string[]) {
  const names = new Set(taken.map(s => s.toLowerCase()))
  let i = 1
  while (names.has((prefix+i).toLowerCase())) i++
  return prefix+i
}
export function removeGate(plan: Plan, index: number): Plan {
  const name = plan.gates[index]!.name
  return { ...plan, gates:plan.gates.filter((_,i) => i !== index),
    routes:plan.routes.filter(r => r.origin !== name && r.destination !== name) }
}
export function newRoute(plan: Plan): Route | null {
  const pairs = new Set(plan.routes.map(r => r.origin+'/'+r.destination))
  for (const a of plan.gates.filter(g => g.role !== 'exit')) {
    const candidates = plan.gates.filter(g => g.role !== 'entry' && a !== g)
    if (a.role === 'both') candidates.push(a)
    for (const b of candidates) {
      if (!pairs.has(a.name+'/'+b.name)) {
        return {id:nextKey('R',plan.routes.map(r => r.id)),origin:a.name,destination:b.name,
          turn:plan.kind === 'weaving' ? 'Weaving' : a.arm === b.arm ? 'U-turn' : 'Through',blind:false}
      }
    }
  }
  return null
}
const id = (s: unknown) => typeof s === 'string' && /^[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}$/.test(s) && s === s.trim()
const validLabel = (s: unknown) => typeof s === 'string' && s.trim().length > 0 && s.length <= 64
const normalized = (points: number[], count: number) => Array.isArray(points) && points.length === count &&
  points.every(v => Number.isFinite(v) && v >= 0 && v <= 1)

/** Import and form checks. The server owns full geometry and projection validation. */
export function planIssue(p: Plan): string {
  if (!p || !['turning','weaving'].includes(p.kind)) return 'Select turning or weaving.'
  if (!Array.isArray(p.gates) || p.gates.length < 2) return 'Draw at least 2 gates.'
  if (!p.gates.every(g => g && id(g.name) && validLabel(g.arm) && normalized(g.line,4) &&
    ['entry','exit','both'].includes(g.role) && ['negative_to_positive','positive_to_negative'].includes(g.enter_direction)))
    return 'Check the gate IDs, road arms, directions and coordinates.'
  if (new Set(p.gates.map(g => g.name.toLowerCase())).size !== p.gates.length) return 'Give each gate a unique ID.'
  if (!Array.isArray(p.routes) || p.routes.length < 1) return 'Map at least one permitted route.'
  const entries = new Set(p.gates.filter(g => g.role !== 'exit').map(g => g.name))
  const exits = new Set(p.gates.filter(g => g.role !== 'entry').map(g => g.name))
  const routes = new Set<string>(), pairs = new Set<string>()
  for (const r of p.routes) {
    if (!r || !id(r.id) || !validLabel(r.turn) || typeof r.blind !== 'boolean' || routes.has(r.id.toLowerCase()))
      return 'Each route needs a unique ID and a movement label.'
    const pair = r.origin + '/' + r.destination
    if (pairs.has(pair)) return 'Duplicate gate pair on ' + r.id + '.'
    if (!entries.has(r.origin) || !exits.has(r.destination)) return 'Fix the gate roles for ' + r.id + '.'
    routes.add(r.id.toLowerCase()); pairs.add(pair)
  }
  if (!Number.isFinite(p.max_travel_seconds) || p.max_travel_seconds < .1 || p.max_travel_seconds > 86400)
    return 'Use a travel limit between 0.1 and 86,400 seconds.'
  if (typeof p.clock_verified !== 'boolean' || !Number.isInteger(p.clock_offset_ms) || Math.abs(p.clock_offset_ms) > 86400000)
    return 'Enter a clock correction in whole milliseconds within one day.'
  if (p.perspective !== null && (!Array.isArray(p.perspective) || p.perspective.length !== 4 || !p.perspective.every(p => normalized(p,2))))
    return 'Choose all four corners for perspective correction.'
  return ''
}

export function referenceRows(text: string) {
  const rows = JSON.parse(text)
  if (!Array.isArray(rows)) throw new Error('The reference must be a JSON array of observed journeys.')
  if (rows.length > 100000)
    throw new Error('The reference exceeds 100,000 journeys. Verify that the file covers one complete shift and has no duplicate imports. Keep every distinct journey.')
  for (const [i,row] of rows.entries()) {
    if (row && typeof row==='object' && Object.keys(row).length>5)
      throw new Error('Remove extra fields at row '+(i+1)+'. Keep the five fields in the reference format for every journey.')
    if (!row || !id(row.route_id) || typeof row.session_id !== 'string' || !row.session_id ||
      !Number.isSafeInteger(row.entry_us) || !Number.isSafeInteger(row.exit_us) || row.entry_us < 0 ||
      row.exit_us <= row.entry_us || typeof row.vehicle_class !== 'string' || !row.vehicle_class)
      throw new Error('Invalid reference journey at row ' + (i+1) + '. Check IDs, class and session microseconds.')
  }
  return rows
}
export async function observerReference(file:Pick<File,'size'|'text'>, tolerance_ms:number, revision:number) {
  if (file.size>64*1024*1024)
    throw new Error('The reference file exceeds 64 MiB. Compact whitespace and check the shift scope. Keep every observed journey.')
  const reference = referenceRows((await file.text()).replace(/^\uFEFF/,''))
  const payload = {reference,tolerance_ms,fully_reviewed:true}
  // Measure the same UTF-8 envelope action() sends, including its revision.
  const bytes = new TextEncoder().encode(JSON.stringify({...payload,revision})).byteLength
  if (bytes>32*1024*1024)
    throw new Error('The compact request exceeds 32 MiB. Check the IDs and confirm a single complete shift. Keep every observed journey.')
  return payload
}
export function downloadBlob(name: string, data: Blob) {
  const a = document.createElement('a')
  const url = URL.createObjectURL(data)
  a.href = url; a.download = name
  document.body.appendChild(a)
  try { a.click() } finally {
    a.remove()
    setTimeout(() => URL.revokeObjectURL(url), 30000)
  }
}
export function downloadJson(name: string, data: unknown) {
  downloadBlob(name,new Blob([JSON.stringify(data,null,2)], {type:'application/json'}))
}

/** The desktop gateway authenticates same-origin fetches. Serve only the
 * expected response type as a local blob, never a server error document. */
export async function downloadReport(url: string, kind: 'export'|'ledger', job: string) {
  const response = await fetch(url,{mode:'same-origin',cache:'no-store',redirect:'error',signal:AbortSignal.timeout(180000)})
  if (!response.ok) {
    const error = await response.json().catch(() => null)
    throw new Error('Download failed (HTTP '+response.status+'). '+
      (typeof error?.detail==='string' ? error.detail : 'Check access and reload the recount.'))
  }
  const extension = kind==='export' ? 'xlsx' : 'json'
  const type = kind==='export' ? 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' : 'application/json'
  if (response.headers.get('Content-Type')?.split(';')[0]?.trim()!==type) throw new Error('Unexpected response format. Reload the recount.')
  const name = response.headers.get('Content-Disposition')?.match(/filename="([\w.-]+)"/i)?.[1]
  const blob = await response.blob()
  if (!blob.size) throw new Error('The server returned an empty file. Reload the recount.')
  downloadBlob(name?.endsWith('.'+extension) ? name : 'TMC-'+job.slice(0,12)+'-draft.'+extension,blob)
}
