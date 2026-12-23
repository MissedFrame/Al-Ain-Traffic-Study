// Shared by the labelling page and its node tests. No DOM, storage or network access.
'use strict'

const STORAGE_VERSION = 1
const UNDO_LIMIT = 200

function initialState() {
  return { position: 0, labels: {}, notes: {}, undoStack: [], lastExportedCsv: '' }
}

// Track identifiers may equal inherited property names such as "constructor".
function labelOf({ state, trackId }) {
  return Object.hasOwn(state.labels, trackId) ? state.labels[trackId] : null
}

function noteOf({ state, trackId }) {
  return Object.hasOwn(state.notes, trackId) ? state.notes[trackId] : ''
}

function storageKey({ datasetId, datasetFingerprint, labeller }) {
  return ['benchmark-labelling', STORAGE_VERSION, datasetId, datasetFingerprint, labeller].join(':')
}

function isOtherBuildKey({ candidate, datasetId, datasetFingerprint, labeller }) {
  const parts = candidate.split(':')
  return parts.length === 5 && parts[0] === 'benchmark-labelling' && parts[1] === String(STORAGE_VERSION)
    && parts[2] === datasetId && parts[3] !== datasetFingerprint && parts[4] === labeller
}

function savedLabelCount({ serialised }) {
  try {
    const labels = JSON.parse(serialised).labels
    return typeof labels === 'object' && labels !== null ? Object.keys(labels).length : 0
  } catch {
    return 0
  }
}

function spreadViewIndices({ viewCount, limit }) {
  if (viewCount <= limit) return Array.from({ length: viewCount }, (unused, index) => index)
  return Array.from({ length: limit }, (unused, slot) => Math.round(slot * (viewCount - 1) / (limit - 1)))
}

function stageColumns({ viewCount, limit }) {
  return viewCount <= limit ? viewCount : Math.ceil(Math.sqrt(viewCount * 4))
}

function cropUrl({ crop }) {
  return crop.split('/').map(encodeURIComponent).join('/')
}

function labelForClass({ captureClass, statuses }) {
  return { capture_class: captureClass, status: statuses.classified, ambiguity_reason: '' }
}

function labelForNotApplicable({ statuses }) {
  return { capture_class: '', status: statuses.not_applicable, ambiguity_reason: '' }
}

function labelForUnresolved({ ambiguityReason, statuses }) {
  return { capture_class: '', status: statuses.unresolved, ambiguity_reason: ambiguityReason }
}

function labelProblem({ label, rules }) {
  if (rules.classifiedStatuses.includes(label.status)) {
    if (!rules.classCodes.includes(label.capture_class)) return 'unknown capture class "' + label.capture_class + '"'
    if (label.ambiguity_reason !== '') return 'a classified track carries no ambiguity reason'
    return null
  }
  if (!rules.unclassifiedStatuses.includes(label.status)) return 'unknown status "' + label.status + '"'
  if (label.capture_class !== '') return 'an unclassified track carries no capture class'
  if (label.status === rules.statuses.unresolved && !rules.ambiguityReasons.includes(label.ambiguity_reason))
    return 'an unresolved track needs a listed ambiguity reason'
  return null
}

function sameLabel({ first, second }) {
  if (first === null || second === null) return first === second
  return first.capture_class === second.capture_class && first.status === second.status
    && first.ambiguity_reason === second.ambiguity_reason
}

function firstUnlabelledPosition({ state, order }) {
  const position = order.findIndex((trackId) => labelOf({ state, trackId }) === null)
  return position === -1 ? order.length : position
}

function withUndoEntry({ state, previousLabels, previousNotes }) {
  const entry = { position: state.position, previousLabels, previousNotes }
  return [...state.undoStack, entry].slice(-UNDO_LIMIT)
}

function applyLabel({ state, order, label }) {
  if (state.position >= order.length) return state
  const trackId = order[state.position]
  return {
    ...state,
    labels: { ...state.labels, [trackId]: label },
    undoStack: withUndoEntry({ state, previousLabels: { [trackId]: labelOf({ state, trackId }) }, previousNotes: {} }),
    position: state.position + 1,
  }
}

function clearLabel({ state, order }) {
  const trackId = order[state.position]
  if (state.position >= order.length || labelOf({ state, trackId }) === null) return state
  const labels = { ...state.labels }
  delete labels[trackId]
  return {
    ...state,
    labels,
    undoStack: withUndoEntry({ state, previousLabels: { [trackId]: state.labels[trackId] }, previousNotes: {} }),
  }
}

function restoreEntries({ current, previous, emptyValue }) {
  const restored = { ...current }
  for (const [trackId, value] of Object.entries(previous)) {
    if (value === emptyValue) delete restored[trackId]
    else restored[trackId] = value
  }
  return restored
}

function undo({ state }) {
  const entry = state.undoStack.at(-1)
  if (entry === undefined) return state
  return {
    ...state,
    labels: restoreEntries({ current: state.labels, previous: entry.previousLabels, emptyValue: null }),
    notes: restoreEntries({ current: state.notes, previous: entry.previousNotes, emptyValue: '' }),
    undoStack: state.undoStack.slice(0, -1),
    position: entry.position,
  }
}

function moveTo({ state, order, position }) {
  return { ...state, position: Math.max(0, Math.min(order.length, position)) }
}

function setNote({ state, trackId, note }) {
  const notes = { ...state.notes }
  if (note === '') delete notes[trackId]
  else notes[trackId] = note
  return { ...state, notes }
}

function summarise({ state, order, classCodes, statuses }) {
  const countsByClass = Object.fromEntries(classCodes.map((code) => [code, 0]))
  const summary = { total: order.length, labelled: 0, notApplicable: 0, unresolved: 0, countsByClass }
  for (const trackId of order) {
    const label = labelOf({ state, trackId })
    if (label === null) continue
    summary.labelled += 1
    if (label.status === statuses.not_applicable) summary.notApplicable += 1
    else if (label.status === statuses.unresolved) summary.unresolved += 1
    else if (Object.hasOwn(countsByClass, label.capture_class)) countsByClass[label.capture_class] += 1
  }
  return summary
}

function csvField({ value }) {
  const text = String(value ?? '')
  if (/[",\r\n]/.test(text) || text !== text.trim()) return '"' + text.replaceAll('"', '""') + '"'
  return text
}

function exportCsv({ state, order, columns }) {
  const lines = [columns.join(',')]
  for (const trackId of order) {
    const label = labelOf({ state, trackId })
    if (label === null) continue
    const row = { ...label, track_id: trackId, note: noteOf({ state, trackId }).trim() }
    lines.push(columns.map((column) => csvField({ value: row[column] })).join(','))
  }
  return lines.join('\r\n') + '\r\n'
}

function hasUnexportedLabels({ state, order, columns }) {
  return Object.keys(state.labels).length > 0 && exportCsv({ state, order, columns }) !== state.lastExportedCsv
}

function markExported({ state, csv }) {
  return { ...state, lastExportedCsv: csv }
}

function parseCsv({ text }) {
  const source = text.startsWith('\uFEFF') ? text.slice(1) : text
  const rows = []
  let fields = []
  let field = ''
  let quoted = false
  let fieldWasQuoted = false
  const endField = () => {
    fields.push(field)
    field = ''
    fieldWasQuoted = false
  }
  const endRow = () => {
    const blank = fields.length === 0 && field === '' && !fieldWasQuoted
    endField()
    if (!blank) rows.push(fields)
    fields = []
  }
  for (let index = 0; index < source.length; index += 1) {
    const character = source[index]
    if (quoted) {
      if (character !== '"') field += character
      else if (source[index + 1] === '"') {
        field += '"'
        index += 1
      } else quoted = false
    } else if (character === '"' && field === '' && !fieldWasQuoted) {
      quoted = true
      fieldWasQuoted = true
    } else if (character === ',') endField()
    else if (character === '\r' || character === '\n') {
      if (character === '\r' && source[index + 1] === '\n') index += 1
      endRow()
    } else field += character
  }
  if (quoted) throw Error('The file ends inside a quoted field.')
  if (fields.length > 0 || field !== '' || fieldWasQuoted) endRow()
  return rows
}

function importCsv({ state, text, order, columns, rules }) {
  const rows = parseCsv({ text })
  if (rows.length === 0 || rows[0].join(',') !== columns.join(','))
    throw Error('Label columns must be ' + columns.join(', ') + '.')
  const knownTracks = new Set(order)
  const importedLabels = {}
  const importedNotes = {}
  rows.slice(1).forEach((fields, index) => {
    const place = 'Row ' + (index + 2) + ': '
    if (fields.length !== columns.length) throw Error(place + 'expected ' + columns.length + ' columns.')
    const row = Object.fromEntries(columns.map((column, columnIndex) => [column, fields[columnIndex]]))
    if (!knownTracks.has(row.track_id)) throw Error(place + 'unknown track "' + row.track_id + '".')
    if (Object.hasOwn(importedLabels, row.track_id)) throw Error(place + 'more than one label for track ' + row.track_id + '.')
    const label = { capture_class: row.capture_class, status: row.status, ambiguity_reason: row.ambiguity_reason }
    const problem = labelProblem({ label, rules })
    if (problem !== null) throw Error(place + problem + '.')
    importedLabels[row.track_id] = label
    importedNotes[row.track_id] = row.note
  })
  const importedTracks = Object.keys(importedLabels)
  const previousLabels = Object.fromEntries(importedTracks.map((trackId) => [trackId, labelOf({ state, trackId })]))
  const previousNotes = Object.fromEntries(importedTracks.map((trackId) => [trackId, noteOf({ state, trackId })]))
  const overwrittenCount = importedTracks.filter((trackId) => previousLabels[trackId] !== null
    && !sameLabel({ first: previousLabels[trackId], second: importedLabels[trackId] })).length
  const merged = {
    ...state,
    labels: { ...state.labels, ...importedLabels },
    notes: restoreEntries({ current: state.notes, previous: importedNotes, emptyValue: '' }),
    undoStack: withUndoEntry({ state, previousLabels, previousNotes }),
  }
  const startedEmpty = Object.keys(state.labels).length === 0
  const imported = {
    ...merged,
    position: firstUnlabelledPosition({ state: merged, order }),
    lastExportedCsv: startedEmpty ? exportCsv({ state: merged, order, columns }) : state.lastExportedCsv,
  }
  return { state: imported, importedCount: importedTracks.length, overwrittenCount }
}

function serialiseState({ state }) {
  const { position, labels, notes, lastExportedCsv } = state
  return JSON.stringify({ version: STORAGE_VERSION, position, labels, notes, lastExportedCsv })
}

function restoreState({ serialised, order, rules }) {
  if (serialised === null) return { state: initialState(), droppedCount: 0, unreadable: false }
  let saved
  try {
    saved = JSON.parse(serialised)
  } catch {
    return { state: initialState(), droppedCount: 0, unreadable: true }
  }
  const plainObject = (value) => typeof value === 'object' && value !== null && !Array.isArray(value)
  if (!plainObject(saved) || saved.version !== STORAGE_VERSION || !plainObject(saved.labels) || !plainObject(saved.notes))
    return { state: initialState(), droppedCount: 0, unreadable: true }
  const state = initialState()
  for (const trackId of order) {
    if (Object.hasOwn(saved.labels, trackId)) {
      const { capture_class, status, ambiguity_reason } = Object(saved.labels[trackId])
      const label = { capture_class, status, ambiguity_reason }
      if (labelProblem({ label, rules }) === null) state.labels[trackId] = label
    }
    if (Object.hasOwn(saved.notes, trackId) && typeof saved.notes[trackId] === 'string' && saved.notes[trackId] !== '')
      state.notes[trackId] = saved.notes[trackId]
  }
  const droppedCount = Object.keys(saved.labels).length - Object.keys(state.labels).length
  if (typeof saved.lastExportedCsv === 'string') state.lastExportedCsv = saved.lastExportedCsv
  const position = Number.isInteger(saved.position) ? saved.position : firstUnlabelledPosition({ state, order })
  return { state: moveTo({ state, order, position }), droppedCount, unreadable: false }
}

// A keyboard layout that types non-Latin characters still labels by the physical key.
function pressedKey({ key, code }) {
  if (key.length !== 1) return key
  if (/^[ -~]$/.test(key)) return key.toLowerCase()
  const physical = /^(?:Digit|Numpad|Key)([0-9A-Z])$/.exec(code ?? '')
  return physical === null ? key : physical[1].toLowerCase()
}

function actionForKey({ key, code, modifiers, repeat, mode, bindings }) {
  const none = { type: 'none' }
  const pressed = pressedKey({ key, code })
  if (modifiers.alt) return none
  if (modifiers.control || modifiers.meta)
    return pressed === bindings.undo_key && !repeat && mode === 'label' ? { type: 'undo' } : none
  if (mode === 'reason') {
    if (pressed === 'Escape') return { type: 'cancelReason' }
    if (!repeat && Object.hasOwn(bindings.reason_keys, pressed))
      return { type: 'reason', ambiguityReason: bindings.reason_keys[pressed] }
    return none
  }
  if (pressed === 'ArrowLeft') return { type: 'move', offset: -1 }
  if (pressed === 'ArrowRight') return { type: 'move', offset: 1 }
  // A held key must never label the tracks that scroll past underneath it.
  if (repeat) return none
  if (Object.hasOwn(bindings.class_keys, pressed)) return { type: 'class', captureClass: bindings.class_keys[pressed] }
  if (pressed === bindings.not_applicable_key) return { type: 'notApplicable' }
  if (pressed === bindings.unresolved_key) return { type: 'askReason' }
  if (pressed === bindings.undo_key) return { type: 'undo' }
  if (pressed === bindings.export_key) return { type: 'export' }
  if (pressed === bindings.all_views_key) return { type: 'toggleViews' }
  if (pressed === ' ') return { type: 'firstUnlabelled' }
  if (pressed === 'Enter') return { type: 'note' }
  if (pressed === 'Delete') return { type: 'clear' }
  return none
}

function isLabelAction({ action }) {
  return ['class', 'notApplicable', 'reason'].includes(action.type)
}

function applyAction({ state, action, order, statuses }) {
  if (action.type === 'class')
    return applyLabel({ state, order, label: labelForClass({ captureClass: action.captureClass, statuses }) })
  if (action.type === 'notApplicable') return applyLabel({ state, order, label: labelForNotApplicable({ statuses }) })
  if (action.type === 'reason')
    return applyLabel({ state, order, label: labelForUnresolved({ ambiguityReason: action.ambiguityReason, statuses }) })
  if (action.type === 'move') return moveTo({ state, order, position: state.position + action.offset })
  if (action.type === 'firstUnlabelled') return moveTo({ state, order, position: firstUnlabelledPosition({ state, order }) })
  if (action.type === 'undo') return undo({ state })
  if (action.type === 'clear') return clearLabel({ state, order })
  return state
}

if (typeof module !== 'undefined') {
  module.exports = {
    actionForKey, applyAction, applyLabel, clearLabel, cropUrl, exportCsv, firstUnlabelledPosition, hasUnexportedLabels,
    importCsv, initialState, isLabelAction, isOtherBuildKey, labelForClass, labelForNotApplicable, labelForUnresolved, labelOf,
    labelProblem, markExported, moveTo, noteOf, parseCsv, restoreState, savedLabelCount, serialiseState, setNote,
    spreadViewIndices, stageColumns, storageKey, summarise, undo,
  }
}
