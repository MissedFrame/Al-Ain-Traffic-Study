import { useEffect, useState } from 'react'
import { getRegistryCameras } from './api'
import type { RegistryCamera } from './api'
import { RemoteInvitesPanel } from './RemoteInvitesPanel'

export function StudioInvitations({ visible, onOpenRegistry }: { visible: boolean; onOpenRegistry?: () => void }) {
  const [cameras, setCameras] = useState<RegistryCamera[]>([])
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState(false)
  const [refresh, setRefresh] = useState(0)

  useEffect(() => {
    if (!visible) return
    const controller = new AbortController()
    setLoading(true)
    setLoadError(false)
    void getRegistryCameras(controller.signal).then(({ items }) => {
      if (controller.signal.aborted) return
      setCameras(items.filter((camera) => camera.is_enabled))
      setLoading(false)
    }).catch(() => {
      if (controller.signal.aborted) return
      setLoadError(true)
      setLoading(false)
    })
    return () => controller.abort()
  }, [visible, refresh])

  const usableCameras = loading || loadError ? [] : cameras
  return <RemoteInvitesPanel apiAvailable cameras={usableCameras} studio visible={visible}>
    {loading && <p className="review-studio__subtle" role="status">Loading registered viewpoints…</p>}
    {loadError && <div className="review-studio__actions">
      <p className="review-studio__feedback review-studio__feedback--error" role="alert">Registered viewpoints could not be loaded.</p>
      <button className="review-studio__secondary" type="button" onClick={() => setRefresh((value) => value + 1)}>Retry viewpoints</button>
    </div>}
    {!loading && !loadError && cameras.length === 0 &&
      <p className="review-studio__subtle">There are no enabled viewpoints.{!onOpenRegistry && <> <a href="/">Open the full dashboard to manage viewpoints.</a></>}</p>}
    {onOpenRegistry && <div className="review-studio__actions">
      <button className="review-studio__secondary" type="button" onClick={onOpenRegistry}>Manage viewpoints</button>
    </div>}
  </RemoteInvitesPanel>
}
