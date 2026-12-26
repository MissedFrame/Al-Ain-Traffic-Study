import test from 'node:test'
import assert from 'node:assert/strict'
import tools from '../../scripts/field-reference.cjs'

const scope = { camera_id:'cam05', shift_id:'traffic-1',
  start_utc:'2026-12-20T17:47:28.870168+00:00', end_utc:'2026-12-20T17:47:51.470168+00:00' }
const clip = {start: scope.start_utc, duration:5.96}
test('Independent counts preserve fractional UTC boundaries, even on the first visible frame', () => {
  assert.equal(tools.passageTime(scope,clip,0),'2026-12-20T17:47:28.870168Z')
  assert.equal(tools.passageTime(scope,clip,0.24),'2026-12-20T17:47:29.110168Z')
  for (const offset of [-0.01,5.96,NaN,Infinity]) assert.throws(() => tools.passageTime(scope,clip,offset))
  assert.throws(() => tools.passageTime(scope,{...clip,start:scope.end_utc},0))
})
test('Manual CSV has deterministic unique IDs and preserves an uncertain class', () => {
  const mark = (direction, label, i) => tools.passage(scope,clip,0,direction,label,i)
  const rows = [mark('negative_to_positive','HV',1),mark('positive_to_negative','UNKNOWN',2)]
  const csv = tools.referenceCSV(rows)
  assert.equal(csv,'camera_id,shift_id,reference_id,crossed_utc,direction,human_class\r\n' +
    'cam05,traffic-1,P0001,2026-12-20T17:47:28.870168Z,negative_to_positive,HV\r\n' +
    'cam05,traffic-1,P0002,2026-12-20T17:47:28.870168Z,positive_to_negative,UNKNOWN\r\n')
  assert.equal(mark('negative_to_positive','3W',3)[5],'3W')
  assert.throws(() => mark('invalid','LV',3))
  assert.throws(() => mark('negative_to_positive','=1',3))
  assert.throws(() => tools.passage({...scope,shift_id:'=x'},clip,0,'negative_to_positive','LV',1))
})

test('An independent observer can distinguish detailed ITC vehicle types', () => {
  for (const code of ['MC','CAR','VAN','BUS','RIGID2','RIGID3','ARTIC3PLUS','OTHER','UNKNOWN']) {
    assert.equal(tools.passage(scope,clip,0,'negative_to_positive',code,1)[5],code)
  }
})

test('A draft is visibly distinct and fails the scorer header requirement', () => {
  const progress = new tools.ObserverProgress(2)
  const rows = [tools.passage(scope,clip,0,'negative_to_positive','LV',1)]
  const draft = progress.download(rows,true,false)
  assert.notEqual(draft.split('\r\n')[0],tools.referenceCSV(rows).split('\r\n')[0])
  assert.match(draft, /human_class,draft_status\r\n/)
  assert.match(draft, /,LV,DRAFT\r\n$/)
  assert.equal(progress.dirty,true)
  assert.equal(progress.pending,true)
  progress.verified()
  assert.equal(progress.dirty,false)
  assert.equal(progress.pending,false)
  assert.throws(() => progress.verified())
})

test('Final export requires every reviewed clip, declaration and a separate download check', () => {
  const progress = new tools.ObserverProgress(2)
  assert.throws(() => progress.review(2,true))
  progress.review(0,true)
  progress.review(0,true)
  assert.throws(() => progress.download([],false,true))
  progress.review(1,true)
  assert.throws(() => progress.download([],false,false))
  assert.equal(progress.download([],false,true),tools.referenceCSV([]))
  assert.equal(progress.dirty,true)
  progress.review(0,false)
  assert.equal(progress.pending,false)
  assert.equal(progress.dirty,true)
  assert.throws(() => progress.verified())
  assert.throws(() => progress.download([],false,true))
  progress.review(0,true)
  progress.download([],false,true)
  progress.verified()
  assert.equal(progress.dirty,false)
})
