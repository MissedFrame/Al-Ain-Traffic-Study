import assert from 'node:assert/strict'
import test from 'node:test'
import { speedNotice } from '../src/speedPresentation.ts'

test('missing and disabled speed states explain setup without inventing a value', () => {
  assert.match(speedNotice(undefined), /Speed disabled/)
  assert.match(speedNotice({status:'disabled'}), /configure two measurement lines/)
})

test('timing failure is distinguished from missing calibration', () => {
  const message=speedNotice({status:'unavailable',diagnostics:[{reason:'source_pts_invalid'}]})
  assert.match(message,/source pts invalid/)
  assert.match(message,/No speed is being estimated/)
  assert.doesNotMatch(message,/configure/)
})

test('empty failure diagnostics remain explicitly unavailable', () => {
  assert.match(speedNotice({status:'unavailable',diagnostics:[]}),/source timing or observed motion tracking is unavailable/)
})

test('experimental output keeps test warning and calibration version', () => {
  assert.equal(speedNotice({status:'experimental',calibration_id:'test',calibration_version:2}), 'TEST ONLY · test · version 2')
})
