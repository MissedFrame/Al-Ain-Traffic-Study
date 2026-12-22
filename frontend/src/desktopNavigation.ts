// Match the private Windows gateway's five routes. Downloads and APIs never
// become pages, including when the user follows a link from inside a workspace.
export const desktopPanes = ['wall', 'field', 'review', 'projects', 'access'] as const
export type DesktopPane = (typeof desktopPanes)[number]

export function isDesktopPane(value: unknown): value is DesktopPane {
  return desktopPanes.some(pane => pane === value)
}

export function paneUrl(pane: DesktopPane): string {
  return '/?workspace=' + pane
}

export function paneFromUrl(href: string, origin: string): DesktopPane | null {
  try {
    const url = new URL(href, origin)
    if (url.origin !== origin || url.username || url.password || url.pathname !== '/') return null
    return desktopPanes.find(pane => paneUrl(pane) === url.pathname + url.search) ?? null
  } catch {
    return null
  }
}
