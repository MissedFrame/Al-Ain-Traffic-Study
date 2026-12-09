import type { SVGProps } from 'react'

// Inline stroke icons for Night Shift v2. All are decorative (aria-hidden); pair them with text.
type Base = Omit<SVGProps<SVGSVGElement>, 'children'> & { size?: number }
function Svg({ size = 24, viewBox = '0 0 24 24', children, ...rest }: Base & { viewBox?: string; children: React.ReactNode }) {
  return <svg width={size} height={size} viewBox={viewBox} fill="none" stroke="currentColor" strokeWidth={1.5}
    strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false" {...rest}>{children}</svg>
}

export type VehicleKind = 'LV' | 'MV' | 'HV' | 'MC' | 'person' | 'bicycle' | 'car' | 'truck' | 'bus' | 'motorcycle'

/** Side-view pictograms. Detector labels map to the closest drawing only; this is not a class mapping. */
export function VehicleIcon({ kind, ...rest }: Base & { kind: VehicleKind | string | null | undefined }) {
  const k = (kind ?? '').toString()
  const shape = k === 'LV' || k === 'car' ? 'car'
    : k === 'MV' ? 'van'
    : k === 'HV' || k === 'truck' ? 'truck'
    : k === 'bus' ? 'bus'
    : k === 'MC' || k === 'motorcycle' ? 'motorbike'
    : k === 'bicycle' ? 'bicycle'
    : k === 'person' ? 'person' : 'unknown'
  return <Svg viewBox="0 0 32 24" {...rest}>
    {shape === 'car' && <><path d="M4 16v-3l3-5h12l5 5h3a1 1 0 0 1 1 1v2"/><path d="M4 16h3m6 0h7m6 0h2"/><path d="M9 8.5 8 13h15"/><circle cx="10" cy="16.5" r="2.5"/><circle cx="23" cy="16.5" r="2.5"/></>}
    {shape === 'van' && <><path d="M3 16V6h17l5 5h3v5"/><path d="M3 16h4m6 0h8m6 0h1"/><path d="M20 6v5h5"/><circle cx="10" cy="16.5" r="2.5"/><circle cx="24" cy="16.5" r="2.5"/></>}
    {shape === 'truck' && <><path d="M2 16V5h17v11"/><path d="M19 9h6l4 4v3"/><path d="M2 16h3m5 0h6m5 0h3m5 0h0"/><circle cx="7.5" cy="16.5" r="2.5"/><circle cx="13.5" cy="16.5" r="2.5"/><circle cx="25.5" cy="16.5" r="2.5"/></>}
    {shape === 'bus' && <><rect x="2" y="5" width="27" height="11" rx="2"/><path d="M2 10h27M7 5v5m6-5v5m6-5v5m6-5v5"/><circle cx="8" cy="16.5" r="2.5"/><circle cx="23" cy="16.5" r="2.5"/></>}
    {shape === 'motorbike' && <><circle cx="7" cy="16" r="4"/><circle cx="25" cy="16" r="4"/><path d="M7 16 12 9h7l6 7M12 9l3 7h4m0-7 2-3h3"/></>}
    {shape === 'bicycle' && <><circle cx="7" cy="16" r="4"/><circle cx="25" cy="16" r="4"/><path d="m7 16 5-8h8l5 8M12 8l4 8 4-8M11 5h3"/></>}
    {shape === 'person' && <><circle cx="16" cy="5" r="2.5"/><path d="M16 8v8m0-6-4 3m4-3 4 3m-4 3-3 6m3-6 3 6"/></>}
    {shape === 'unknown' && <><rect x="4" y="6" width="24" height="12" rx="3" strokeDasharray="3 3"/><path d="M14.5 10a1.5 1.5 0 1 1 2 1.4V13m0 2.5v.01"/></>}
  </Svg>
}

export type StatusState = 'ok' | 'warning' | 'critical' | 'off'
/** ISA-101 status glyphs: shape differs per state so colour is never the only cue. */
export function StatusIcon({ state, ...rest }: Base & { state: StatusState }) {
  return <Svg {...rest}>
    {state === 'ok' && <><circle cx="12" cy="12" r="9"/><path d="m8 12 3 3 5-6"/></>}
    {state === 'warning' && <><path d="M12 3 2 20h20L12 3Z"/><path d="M12 10v4m0 3v.01"/></>}
    {state === 'critical' && <><path d="M8 3h8l5 5v8l-5 5H8l-5-5V8l5-5Z"/><path d="m9 9 6 6m0-6-6 6"/></>}
    {state === 'off' && <><circle cx="12" cy="12" r="9"/><path d="M8 12h8"/></>}
  </Svg>
}

export type IconName = 'runs' | 'review' | 'results' | 'reports' | 'live' | 'setup' | 'camera' | 'nocamera' | 'copy' | 'check'
  | 'chevron-left' | 'chevron-right' | 'chevron-down' | 'keyboard' | 'info' | 'close' | 'play' | 'filter' | 'clock' | 'line'
  | 'arrow-right' | 'download' | 'refresh' | 'brand' | 'plus' | 'stop' | 'upload'
export function Icon({ name, ...rest }: Base & { name: IconName }) {
  switch (name) {
    case 'brand': return <Svg viewBox="0 0 32 32" {...rest}><path d="M5 28 13 4m14 24L19 4M16 26v-5m0-5v-4m0-5V5"/></Svg>
    case 'runs': return <Svg {...rest}><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M7 4v16M17 4v16M3 9h4m-4 6h4m10-6h4m-4 6h4"/><path d="m10.5 9.5 4 2.5-4 2.5z"/></Svg>
    case 'review': return <Svg {...rest}><rect x="3" y="5" width="18" height="12" rx="2"/><rect x="8" y="8" width="6" height="5" strokeDasharray="2 2"/><path d="M8 21h8"/></Svg>
    case 'results': return <Svg {...rest}><path d="M4 20V4M4 20h16"/><path d="M8 16v-4m4 4V8m4 8v-6"/></Svg>
    case 'reports': return <Svg {...rest}><path d="M6 3h9l4 4v14H6z"/><path d="M14 3v5h5M9 12h7m-7 4h7"/></Svg>
    case 'live': return <Svg {...rest}><rect x="3" y="6" width="13" height="12" rx="2"/><path d="m16 10 5-3v10l-5-3"/><circle cx="7.5" cy="10" r="1" fill="currentColor"/></Svg>
    case 'setup': return <Svg {...rest}><path d="M4 7h10m4 0h2M4 17h4m4 0h8"/><circle cx="16" cy="7" r="2"/><circle cx="10" cy="17" r="2"/></Svg>
    case 'camera': return <Svg {...rest}><path d="M4 8h3l2-3h6l2 3h3v11H4z"/><circle cx="12" cy="13" r="3.5"/></Svg>
    case 'nocamera': return <Svg {...rest}><path d="M4 8h3l2-3h6l2 3h3v11H4z" strokeDasharray="3 2"/><path d="m3 3 18 18"/></Svg>
    case 'copy': return <Svg {...rest}><rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V5a1 1 0 0 0-1-1H5a1 1 0 0 0-1 1v10a1 1 0 0 0 1 1h3"/></Svg>
    case 'check': return <Svg {...rest}><path d="m5 12 5 5 9-10"/></Svg>
    case 'chevron-left': return <Svg {...rest}><path d="m14 6-6 6 6 6"/></Svg>
    case 'chevron-right': return <Svg {...rest}><path d="m10 6 6 6-6 6"/></Svg>
    case 'chevron-down': return <Svg {...rest}><path d="m6 10 6 6 6-6"/></Svg>
    case 'keyboard': return <Svg {...rest}><rect x="2" y="6" width="20" height="12" rx="2"/><path d="M6 10h.01M10 10h.01M14 10h.01M18 10h.01M7 14h10"/></Svg>
    case 'info': return <Svg {...rest}><circle cx="12" cy="12" r="9"/><path d="M12 11v6m0-9v.01"/></Svg>
    case 'close': return <Svg {...rest}><path d="m6 6 12 12M18 6 6 18"/></Svg>
    case 'play': return <Svg {...rest}><path d="M7 5v14l12-7z"/></Svg>
    case 'filter': return <Svg {...rest}><path d="M4 5h16l-6 8v6l-4-2v-4z"/></Svg>
    case 'clock': return <Svg {...rest}><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></Svg>
    case 'line': return <Svg {...rest}><path d="M4 18 20 6"/><circle cx="4" cy="18" r="2"/><circle cx="20" cy="6" r="2"/></Svg>
    case 'arrow-right': return <Svg {...rest}><path d="M5 12h14m-5-5 5 5-5 5"/></Svg>
    case 'download': return <Svg {...rest}><path d="M12 4v11m-5-5 5 5 5-5M5 20h14"/></Svg>
    case 'refresh': return <Svg {...rest}><path d="M20 11a8 8 0 1 0-2.3 5.7M20 4v7h-7"/></Svg>
    case 'plus': return <Svg {...rest}><path d="M12 5v14M5 12h14"/></Svg>
    case 'stop': return <Svg {...rest}><rect x="6" y="6" width="12" height="12" rx="1.5"/></Svg>
    case 'upload': return <Svg {...rest}><path d="M12 16V5m-5 5 5-5 5 5M5 20h14"/></Svg>
  }
}
