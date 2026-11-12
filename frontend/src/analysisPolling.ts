const minimumPollIntervalMs = 25
const maximumPollIntervalMs = 500
const defaultPollIntervalMs = 200
const outputOversampling = 1.6
const unchangedGracePolls = 2

export function analysisPollIntervalMs(fps: number | null | undefined, unchangedPolls = 0) {
  const baseInterval = fps !== null && fps !== undefined && Number.isFinite(fps) && fps > 0
    ? Math.max(minimumPollIntervalMs, Math.min(maximumPollIntervalMs, 1000 / (fps * outputOversampling)))
    : defaultPollIntervalMs

  // Repeated frames are expected when polling faster than the worker produces them.
  // Back off only after a sustained stall, then reset on the next new frame.
  const safeUnchangedPolls = Number.isFinite(unchangedPolls) ? unchangedPolls : 0
  const backoffSteps = Math.max(0, Math.min(8, safeUnchangedPolls - unchangedGracePolls))
  return Math.min(maximumPollIntervalMs, baseInterval * Math.pow(1.5, backoffSteps))
}

export function analysisNextPollDelayMs(fps: number | null | undefined, elapsedMs: number, unchangedPolls = 0) {
  const elapsed = Number.isFinite(elapsedMs) ? Math.max(0, elapsedMs) : 0
  // Response time already contributes to the interval. Yield once when it uses
  // the entire budget, without adding another fixed wait after a slow response.
  return Math.max(1, analysisPollIntervalMs(fps, unchangedPolls) - elapsed)
}
