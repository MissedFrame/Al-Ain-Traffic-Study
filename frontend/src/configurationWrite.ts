import type { CountingLine, CountingLineInput, CountingLinesResponse } from './api'

export type PassageWriteIntent = { cameraId: string } & (
  { kind: 'create'; input: CountingLineInput; previousIds: string[] }
  | { kind: 'enabled'; lineId: string; enabled: boolean }
)
export type PassageWriteRecovery = { intent: PassageWriteIntent; reviewedCatalog: boolean }

export function writeRequiresReconciliation(dispatched: boolean, confirmed: boolean, rejectedStatus?: number): boolean {
  // A timeout, transport failure, malformed success or 5xx may follow a commit.
  return dispatched && !confirmed && !(rejectedStatus !== undefined && rejectedStatus >= 400 && rejectedStatus < 500 && rejectedStatus !== 408)
}

export function passageCatalogMatches(cameraId: string, catalog: CountingLinesResponse): boolean {
  return catalog.camera_id === cameraId && catalog.items.every((item) => item.camera_id === cameraId)
}

export function reconcilePassageWrite(intent: PassageWriteIntent, catalog: CountingLinesResponse): CountingLine | null {
  if (!passageCatalogMatches(intent.cameraId, catalog)) return null
  if (intent.kind === 'enabled') return catalog.items.find((item) => item.id === intent.lineId && item.enabled === intent.enabled) ?? null
  return catalog.items.find((item) => !intent.previousIds.includes(item.id)
    && item.name === intent.input.name
    && (Object.keys(intent.input) as (keyof CountingLineInput)[]).every((key) => key === 'name'
      || JSON.stringify(item.config[key]) === JSON.stringify(intent.input[key]))) ?? null
}
