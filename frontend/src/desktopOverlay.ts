/** One sealed clip. Positions are normalized, indices local and zero based. */
export type OverlayClip = { epoch: string; seq: number; sha: string; frames: number }
export type LayerOptions = {
  boxes: boolean; ids: boolean; classes: boolean; focus: boolean; reviewed: boolean; itc?: boolean
}
export const classNames = {
  MC: 'Motorcycle', CAR: 'Car or taxi', VAN: 'Box van up to 3.5 t gross', BUS: 'Passenger bus',
  RIGID2: '2-axle rigid truck', RIGID3: '3-axle rigid truck', ARTIC3PLUS: 'Articulated truck, 3+ axles',
  OTHER: 'Other identified vehicle', UNKNOWN: 'Unknown',
  LV: 'Light vehicle', MV: 'Medium vehicle', HV: 'Heavy vehicle', '3W': 'Three-wheeler',
}
export const needsReference = (code: string) => code === 'VAN' || code === 'OTHER'
export function voteSummary(raw?: string) {
  if (!raw || raw === '{}') return 'No native labels retained.'
  try {
    const counts = Object.entries<number>(JSON.parse(raw))
    if (counts.length && counts.every(([, n]) => Number.isSafeInteger(n) && n > 0)) {
      return counts.sort((a, b) => b[1] - a[1]).map(([label, n]) =>
        label + ' · ' + n + (n === 1 ? ' view' : ' views')).join(' / ')
    }
  } catch { /* Retain access to the recording if a summary is unreadable. */ }
  return 'Native vote counts unavailable.'
}
export const reviewGuidance = (code: string) => {
  switch (code) {
    case 'VAN': return 'Cite evidence of the box body and maximum gross weight of 3.5 tonnes or less.'
    case 'OTHER': return 'Identify the vehicle type and its agreed reporting category. Leave uncertain cases UNKNOWN.'
    case 'RIGID2': case 'RIGID3': case 'ARTIC3PLUS':
      return 'Check axle count and articulation in the recording or a linked reference. Leave unclear vehicles UNKNOWN.'
    case 'BUS': return 'Confirm passenger service. Check minibuses against the agreed class list.'
    case 'LV': case 'MV': case 'HV': case '3W': return 'Legacy group only. Detailed counts will show UNKNOWN.'
    default: return 'Use UNKNOWN when the vehicle type cannot be established.'
  }
}
type Classification = keyof typeof classNames
export const codes = Object.keys(classNames) as Classification[]
const legacy = ['LV', 'MV', 'HV', '3W']
export const detailCodes = codes.filter(c => !legacy.includes(c))
export const legacyCodes = codes.filter(c => legacy.includes(c))
type Track = {
  track_id: number; automatic: Classification; manual: Classification | null; itc_class?: Classification
}
type Box = [number, number, number, number, number]
export type Overlay = {
  source: 'recorded' | 'replayed' | 'evidence'
  mode: 'full' | 'sparse'
  pts_us: number[]
  tracks: Map<number, Track>
  frames: Map<number, Box[]>
}
export const palette: Record<Classification, string> = {
  LV:'#66ead2', MV:'#91beff', HV:'#ffa67d', MC:'#dda0ff', '3W':'#fa91ba', UNKNOWN:'#ffe079', CAR:'#66ead2', VAN:'#91beff',
  BUS:'#83d4ff', RIGID2:'#ffa67d', RIGID3:'#ffc1a0', ARTIC3PLUS:'#ff929a', OTHER:'#dae0ea',
}
const validClass = (key: unknown): key is Classification =>
  typeof key === 'string' && Object.hasOwn(palette, key)

function requireValue(value: unknown): asserts value {
  if (!value) throw new Error('The overlay does not match this recording.')
}

export function decodeOverlay(raw: unknown, clip: OverlayClip, session: string, camera?: string): Overlay {
  requireValue(raw && typeof raw === 'object')
  const o = raw as Record<string, unknown>
  requireValue(o.session_id === session && o.epoch === clip.epoch && o.seq === clip.seq && o.sha === clip.sha)
  if (camera) requireValue(o.camera === camera)
  requireValue(o.mode === 'full' || o.mode === 'sparse')
  requireValue(o.source === 'recorded' || o.source === 'replayed' || o.source === 'evidence')
  requireValue((o.mode === 'sparse') === (o.source === 'evidence'))
  requireValue(Array.isArray(o.pts_us) && (o.pts_us.length === clip.frames ||
    ((o.mode === 'sparse' || o.timing_verified === false) && o.pts_us.length === 0)))
  let previous = -1
  for (const pts of o.pts_us) {
    requireValue(Number.isSafeInteger(pts) && pts > previous)
    previous = pts
  }
  requireValue(Array.isArray(o.tracks) && Array.isArray(o.frames) && o.frames.length <= clip.frames)
  const tracks = new Map<number, Track>(), frames = new Map<number, Box[]>()
  for (const t of o.tracks) {
    requireValue(t && Number.isSafeInteger(t.track_id) && t.track_id > 0 && !tracks.has(t.track_id)
      && validClass(t.automatic) && (t.manual === null || validClass(t.manual))
      && (t.itc_class === undefined || detailCodes.includes(t.itc_class)))
    tracks.set(t.track_id, t)
  }
  for (const f of o.frames) {
    requireValue(f && Number.isSafeInteger(f.index) && f.index >= 0 && f.index < clip.frames
      && !frames.has(f.index) && Array.isArray(f.boxes))
    const seen = new Set<number>()
    for (const box of f.boxes) {
      requireValue(Array.isArray(box) && box.length === 5 && tracks.has(box[0]) && !seen.has(box[0])
        && box.slice(1).every(v => Number.isFinite(v) && v >= 0 && v <= 1)
        && box[1] < box[3] && box[2] < box[4])
      seen.add(box[0])
    }
    frames.set(f.index, f.boxes)
  }
  return { mode:o.mode, source:o.source, pts_us:o.pts_us, tracks, frames }
}

export async function readOverlay(url: string, clip: OverlayClip, session: string, signal: AbortSignal) {
  const response = await fetch(url, { mode:'same-origin', cache:'no-store', redirect:'error', signal })
  signal.throwIfAborted()
  if (!response.ok) throw new Error('Track overlays unavailable.')
  const raw: unknown = await response.json()
  signal.throwIfAborted()
  const camera = url.match(/\/field\/([^/]+)\/studio\//)?.[1]
  return decodeOverlay(raw, clip, session, camera)
}

/** Floor for seek/step navigation only. Never infer displayed positions from the seek bar. */
export function frameAtPosition(pts: number[], seconds: number) {
  let lo = 0, hi = pts.length
  const target = Math.round(seconds * 1e6)
  while (lo < hi) {
    const mid = (lo + hi) >>> 1
    if (pts[mid]! <= target) lo = mid + 1
    else hi = mid
  }
  return lo - 1
}

/** Use only the exact recorded microsecond. Adjacent startup frames can be 11 µs apart. */
export function presentedFrame(pts: number[], mediaTime: number) {
  if (!Number.isFinite(mediaTime)) return -1
  const i = frameAtPosition(pts, mediaTime)
  return pts[i] === Math.round(mediaTime * 1e6) ? i : -1
}

export function locateTrack(data: Overlay, tid: number) {
  // Use a real observation near the middle of the track, avoiding entry/exit edge crops.
  const indices: number[] = []
  for (const [index, boxes] of data.frames) {
    if (boxes.some(b => b[0] === tid)) indices.push(index)
  }
  return indices.sort((a,b) => a-b)[Math.floor(indices.length/2)] ?? null
}

export function savedIndex(data: Overlay, selected: number) {
  let first = Infinity, match = Infinity
  for (const [index, boxes] of data.frames) {
    if (!boxes.length) continue
    first = Math.min(first, index)
    if (boxes.some(b => b[0] === selected)) match = Math.min(match, index)
  }
  return Number.isFinite(match) ? match : Number.isFinite(first) ? first : null
}

export function containRect(w: number, h: number, sourceWidth: number, sourceHeight: number) {
  const scale = Math.min(w / sourceWidth, h / sourceHeight)
  const width = sourceWidth * scale, height = sourceHeight * scale
  return { left:(w - width) / 2, top:(h - height) / 2, width, height }
}

export function marks(data: Overlay, index: number, selected: number, options: LayerOptions) {
  if (!options.boxes && !options.ids && !options.classes) return []
  return (data.frames.get(index) ?? []).filter(b => !options.focus || b[0] === selected).map(box => {
    const track = data.tracks.get(box[0])!
    const manual = (options.reviewed || options.itc) && track.manual !== null
    const label = options.itc ? (track.itc_class ?? 'UNKNOWN') : manual ? track.manual! : track.automatic
    return { box, selected:box[0] === selected, label, color:palette[label],
      text:[options.ids && '#' + box[0], options.classes && label, options.classes && manual && 'edited']
        .filter(Boolean).join(' ') }
  }).sort((a, b) => Number(b.selected) - Number(a.selected))
}

/** Paint in CSS pixels inside exactly the same object-fit:contain rectangle as the media. */
export function paintOverlay(canvas: HTMLCanvasElement, sourceWidth: number, sourceHeight: number,
  data: Overlay | undefined, index: number, playback: 'step' | 'paused' | 'playing',
  selected: number, options: LayerOptions) {
  const ctx = canvas.getContext('2d')
  if (!ctx) return
  const {width:w, height:h} = canvas.getBoundingClientRect()
  const ratio = window.devicePixelRatio || 1
  const width = Math.round(w * ratio), height = Math.round(h * ratio)
  if (canvas.width !== width) canvas.width = width
  if (canvas.height !== height) canvas.height = height
  ctx.setTransform(1,0,0,1,0,0)
  ctx.clearRect(0,0,width,height)
  const stats = canvas.dataset
  stats.mode = data?.mode ?? ''
  stats.source = data?.source ?? ''
  stats.playback = playback
  stats.frameIndex = String(index)
  stats.trackCount = '0'
  stats.selectedVisible = 'false'
  stats.sampleTrack = stats.sampleClass = ''
  if (!data || index < 0 || !w || !h || !sourceWidth || !sourceHeight) return
  const targets = marks(data,index,selected,options)
  if (!targets.length) return
  const rect = containRect(w,h,sourceWidth,sourceHeight)
  ctx.save()
  ctx.setTransform(width / w,0,0,height / h,0,0)
  ctx.translate(rect.left,rect.top)
  ctx.beginPath()
  ctx.rect(0,0,rect.width,rect.height)
  ctx.clip()
  // A dense overhead view can have dozens of tiny vehicles at a stop line.
  // Keep the selected label in full. Place nearby labels around the vehicles,
  // using a leader line when their nearest free position is farther away.
  const crowded = targets.length > 14 && rect.width * rect.height / targets.length < 24000
  const size = Math.max(11,Math.min(crowded ? 13 : 16,Math.round(rect.width / 83)))
  const bar = size + (crowded ? 4 : 6)
  const pad = crowded ? 3 : 5
  ctx.font = 'bold ' + size + 'px "Segoe UI", sans-serif'
  ctx.textBaseline = 'middle'
  ctx.lineJoin = 'round'
  const vehicles = targets.map(({box:[,l,t,r,b]}) => ({
    l:l*rect.width, t:t*rect.height, r:r*rect.width, b:b*rect.height,
  }))
  const chips: { x:number; y:number; length:number; text:string; color:string; selected:boolean }[] = []
  for (const [i,target] of targets.entries()) {
    if (!target.text) continue
    const text = crowded && !target.selected ? target.text.replace('UNKNOWN','?') : target.text
    const {l,t,r,b} = vehicles[i]!
    const length = Math.ceil(ctx.measureText(text).width) + 2 * pad
    const cx = (l+r)/2, cy = (t+b)/2
    let best = Infinity, x = 0, y = 0
    const consider = (left: number, top: number) => {
      const u = Math.max(0,Math.min(rect.width-length,left))
      const v = Math.max(0,Math.min(rect.height-bar,top))
      let cost = Math.abs(u + length/2 - cx) + Math.abs(v + bar/2 - cy)
      for (const chip of chips) {
        if (Math.abs(v-chip.y) < bar + 1 && u < chip.x+chip.length+1 && u+length+1 > chip.x)
          cost += 10000
      }
      if (cost >= best) return
      for (const vehicle of vehicles) {
        const dx = Math.min(u+length,vehicle.r) - Math.max(u,vehicle.l)
        const dy = Math.min(v+bar,vehicle.b) - Math.max(v,vehicle.t)
        if (dx > 0 && dy > 0) cost += dx*dy + 45
      }
      if (cost < best) { best = cost; x = u; y = v }
    }
    const center = cx - length / 2
    for (let row=0; row<=3; row++) {
      const up = t - bar - 2 - row*(bar+2)
      const down = b + 2 + row*(bar+2)
      for (const start of [center,l,r-length]) {
        consider(start,up)
        consider(start,down)
      }
      for (const edge of [l-length-3,r+3]) {
        consider(edge,cy-bar/2-row*(bar+2))
        if (row) consider(edge,cy-bar/2+row*(bar+2))
      }
      if (best < bar + (b-t)/2 + row*(bar+2)) break
    }
    const ax = Math.max(l,Math.min(r,x+length/2)), ay = Math.max(t,Math.min(b,y+bar/2))
    const bx = Math.max(x,Math.min(x+length,ax)), by = Math.max(y,Math.min(y+bar,ay))
    if (Math.abs(bx-ax)+Math.abs(by-ay)>4) {
      ctx.beginPath()
      ctx.moveTo(ax,ay)
      ctx.lineTo(bx,by)
      ctx.lineWidth = 2.5
      ctx.strokeStyle = '#061220bd'
      ctx.stroke()
      ctx.lineWidth = 1
      ctx.strokeStyle = target.color
      ctx.stroke()
    }
    chips.push({ x,y,length,text,selected:target.selected,color:target.color })
  }
  // Paint the selected target last so a surrounding vehicle cannot cover it.
  if (options.boxes) for (const {box:[,left,top,right,bottom],selected:focus,color} of [...targets].reverse()) {
    const x = left * rect.width, y = top * rect.height
    const bw = (right-left)*rect.width, bh = (bottom-top)*rect.height
    ctx.strokeStyle = '#061220d9'
    ctx.lineWidth = focus ? 6 : 3.5
    ctx.strokeRect(x,y,bw,bh)
    ctx.lineWidth = focus ? 3 : 1.6
    ctx.strokeStyle = color
    ctx.strokeRect(x,y,bw,bh)
    if (focus) {
      ctx.strokeStyle = 'white'
      ctx.lineWidth = 1
      ctx.strokeRect(x-2,y-2,bw+4,bh+4)
    }
  }
  for (const chip of chips.reverse()) {
    ctx.fillStyle = chip.selected ? chip.color : '#071521ed'
    ctx.fillRect(chip.x,chip.y,chip.length,bar)
    ctx.fillStyle = chip.selected ? '#031421' : chip.color
    ctx.fillText(chip.text,chip.x+pad,chip.y+bar/2,Math.max(1,rect.width-10))
  }
  ctx.restore()
  const sample = targets[0]!
  stats.trackCount = String(targets.length)
  stats.selectedVisible = String(sample.selected)
  stats.sampleTrack = options.ids ? String(sample.box[0]) : ''
  stats.sampleClass = options.classes ? sample.label : ''
}
