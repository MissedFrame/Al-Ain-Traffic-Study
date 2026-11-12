import type { AnnotatedFrame } from './api'

type FrameClock = Pick<AnnotatedFrame, 'timestamp' | 'received_at'>

export function analysisFrameAgeMs(frame: FrameClock, now = Date.now()): number {
  // Only absent receipt telemetry uses the legacy source-time clock. Invalid
  // supplied receipt telemetry cannot make a stale frame look fresh.
  const value = frame.received_at === undefined ? frame.timestamp : frame.received_at
  const time = typeof value === 'string' && value.trim() ? Date.parse(value) : NaN
  // Preserve the existing behavior for a server clock ahead of the browser.
  return Number.isFinite(time) ? Math.max(0, now - time) : Number.POSITIVE_INFINITY
}

export function staleAnalysisFrameNotice(frame: FrameClock): string {
  return !Number.isFinite(analysisFrameAgeMs(frame))
    ? 'Latest annotated frame has an invalid freshness timestamp; waiting for a fresh frame.'
    : 'Latest annotated frame is older than 8 seconds; waiting for a fresh frame.'
}
