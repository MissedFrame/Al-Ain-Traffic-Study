import assert from 'node:assert/strict'
import test from 'node:test'
import { analysisNextPollDelayMs, analysisPollIntervalMs } from '../src/analysisPolling.ts'

test('polls faster than encoded output while bounding request cadence', () => {
  assert.equal(analysisPollIntervalMs(20), 31.25)
  assert.equal(analysisPollIntervalMs(25), 25)
  assert.equal(analysisPollIntervalMs(30), 25)
  assert.equal(analysisPollIntervalMs(0.1), 500)
  assert.equal(analysisPollIntervalMs(Number.MAX_VALUE), 25)
})

test('unknown or invalid output rate retains the 200 ms default', () => {
  for (const fps of [null, undefined, 0, -5, NaN, Infinity, -Infinity]) {
    assert.equal(analysisPollIntervalMs(fps), 200)
  }
})

test('ordinary unchanged responses do not reduce oversampling cadence', () => {
  for (const fps of [5, 20, 25]) {
    for (const unchangedPolls of [0, 1, 2]) {
      assert.equal(analysisPollIntervalMs(fps, unchangedPolls), analysisPollIntervalMs(fps))
    }
  }
})

test('sustained stalls back off to 500 ms and new output restores cadence', () => {
  assert.equal(analysisPollIntervalMs(25, 3), 37.5)
  assert.equal(analysisPollIntervalMs(25, 4), 56.25)
  assert.equal(analysisPollIntervalMs(25, 20), 500)
  assert.equal(analysisPollIntervalMs(null, 20), 500)
  assert.equal(analysisPollIntervalMs(25, 0), 25)
})

test('25 FPS output with normal duplicate polls delivers every available frame', () => {
  const framePeriodMs = 40
  const durationMs = 5_000
  let nextPollAt = 0
  let cursor = -1
  let unchangedPolls = 0
  const receivedFrames = new Set()

  while (nextPollAt < durationMs) {
    const frameId = Math.floor(nextPollAt / framePeriodMs)
    unchangedPolls = frameId === cursor ? unchangedPolls + 1 : 0
    receivedFrames.add(frameId)
    cursor = frameId
    nextPollAt += analysisPollIntervalMs(25, unchangedPolls)
  }

  assert.equal(receivedFrames.size, durationMs / framePeriodMs)
})

test('fast response time counts toward the target interval and stall backoff', () => {
  assert.equal(analysisNextPollDelayMs(25, 5), 20)
  assert.equal(analysisNextPollDelayMs(25, 20), 5)
  assert.equal(analysisNextPollDelayMs(25, 5, 3), 32.5)
  assert.equal(analysisNextPollDelayMs(null, 5), 195)
})

test('slow responses yield for 1 ms without adding a fixed 20 ms wait', () => {
  assert.equal(analysisNextPollDelayMs(25, 25), 1)
  assert.equal(analysisNextPollDelayMs(25, 30), 1)
  assert.equal(analysisNextPollDelayMs(25, 5_000), 1)
})

test('invalid timing inputs never schedule a zero or NaN delay', () => {
  for (const elapsedMs of [NaN, Infinity, -Infinity, -10]) {
    assert.equal(analysisNextPollDelayMs(25, elapsedMs), 25)
  }
  for (const unchangedPolls of [NaN, Infinity, -Infinity]) {
    assert.equal(analysisNextPollDelayMs(25, 0, unchangedPolls), 25)
  }
})

test('serial polling with 30 ms responses avoids the old extra-wait throughput loss', () => {
  function simulate(forceOldWait) {
    const receivedFrames = new Set()
    let startedAt = 0
    let cursor = -1
    let unchangedPolls = 0
    while (startedAt < 5_000) {
      // The server snapshots its latest 25 FPS frame at request start. The next
      // request cannot start until this response and its timer have completed.
      const frameId = Math.floor(startedAt / 40)
      unchangedPolls = frameId === cursor ? unchangedPolls + 1 : 0
      cursor = frameId
      receivedFrames.add(frameId)
      const responseCostMs = 30
      const delay = forceOldWait
        ? Math.max(20, analysisPollIntervalMs(25, unchangedPolls) - responseCostMs)
        : analysisNextPollDelayMs(25, responseCostMs, unchangedPolls)
      startedAt += responseCostMs + delay
    }
    return receivedFrames.size
  }

  assert.equal(simulate(true), 100)
  assert.equal(simulate(false), 125)
})
