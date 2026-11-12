export function siteCalendarDate(timezone: string, now = new Date()): string {
  const parts = new Intl.DateTimeFormat('en-CA', {
    timeZone: timezone, year: 'numeric', month: '2-digit', day: '2-digit',
  }).formatToParts(now)
  const part = (name: Intl.DateTimeFormatPartTypes) => parts.find((item) => item.type === name)?.value ?? ''
  return `${part('year')}-${part('month')}-${part('day')}`
}

export function passageCountText(coverage: 'none' | 'partial', count: number): string {
  return coverage === 'none' ? '—' : count.toLocaleString()
}

export function passageLocalLabel(localStart: string): string {
  // Keep the supplied UTC offset; formatting through the browser timezone would
  // collapse distinct local hours during the autumn daylight-saving transition.
  return localStart.replace('T', ' ')
}

export function lineGeometryError(start: [number, number], end: [number, number]): string | null {
  if (![...start, ...end].every((value) => Number.isFinite(value) && value >= 0 && value <= 1)) {
    return 'Each coordinate must be a number between 0 and 1.'
  }
  if (Math.hypot(end[0] - start[0], end[1] - start[1]) < 0.01) return 'The line must be at least 0.01 normalized units long.'
  return null
}
