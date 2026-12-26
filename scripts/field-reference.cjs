// Shared by the standalone observer and the local regression suite. No DOM or network access.
function instant(iso) {
  const ms = Date.parse(iso)
  const remainder = (iso.match(/\.(\d+)/)?.[1] ?? '').padEnd(6, '0').slice(3, 6)
  const value = ms * 1000 + Number(remainder)
  if (!Number.isSafeInteger(value)) throw Error('Check the recording clock.')
  return value
}
function passageTime(scope, clip, seconds) {
  if (!Number.isFinite(seconds) || seconds < 0 || seconds >= clip.duration)
    throw Error('Select a frame inside the segment.')
  const value = instant(clip.start) + Math.floor(seconds * 1000000)
  if (value < instant(scope.start_utc) || value >= instant(scope.end_utc))
    throw Error('Check the shift time range.')
  const ms = Math.floor(value / 1000)
  return new Date(ms).toISOString().slice(0, -1) + String(value-ms*1000).padStart(3,'0') + 'Z'
}
const detailedLabels = ['MC','CAR','VAN','BUS','RIGID2','RIGID3','ARTIC3PLUS','OTHER','UNKNOWN']
const legacyLabels = ['LV','MV','HV','MC','3W','UNKNOWN']
const labels = [...new Set([...detailedLabels,...legacyLabels])]
const directions = ['negative_to_positive','positive_to_negative']
function passage(scope, clip, seconds, direction, label, index) {
  const id = /^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$/
  if (!id.test(scope.camera_id) || !id.test(scope.shift_id) || !labels.includes(label)
      || !directions.includes(direction) || !Number.isSafeInteger(index) || index < 1)
    throw Error('Check the shift and direction.')
  return [scope.camera_id,scope.shift_id,'P'+String(index).padStart(4,'0'),
          passageTime(scope,clip,seconds),direction,label]
}
function referenceCSV(rows, draft=false) {
  const columns = 'camera_id,shift_id,reference_id,crossed_utc,direction,human_class'
  // A partial backup must not pass the field scorer's strict header check.
  if (draft) return [columns+',draft_status',...rows.map(row => row.join(',')+',DRAFT')].join('\r\n') + '\r\n'
  return [columns,...rows.map(row => row.join(','))].join('\r\n') + '\r\n'
}
class ObserverProgress {
  constructor(count) {
    this.count = count
    this.reviewed = new Set()
    this.dirty = this.pending = false
  }
  get complete() { return this.count > 0 && this.reviewed.size === this.count }
  review(index, checked) {
    if (!Number.isInteger(index) || index < 0 || index >= this.count) throw Error('Select a clip.')
    if (checked) this.reviewed.add(index)
    else this.reviewed.delete(index)
    this.dirty = true
    this.pending = false
  }
  download(rows, draft, confirmed) {
    if (!draft && (!this.complete || !confirmed)) throw Error('Review every clip and confirm the count.')
    this.dirty = this.pending = true
    return referenceCSV(rows, draft)
  }
  verified() {
    if (!this.pending) throw Error('Download the latest list first.')
    this.pending = this.dirty = false
  }
}
if (typeof module !== 'undefined') module.exports = {passage, referenceCSV, passageTime, ObserverProgress}
