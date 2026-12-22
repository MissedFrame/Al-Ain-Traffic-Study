/** Ordinary page navigation keeps the mounted workspace. Opening a different
 * project, recording or home creates a fresh isolated session instead. */
export function canReturnHome() {
  return !!document.querySelector('meta[name="al-ain-return-home"][content="1"]')
}

export function confirmWorkspaceSwitch() {
  // Hidden pages can still hold drafts. Markers name the form only, never its contents.
  const draft = document.querySelector<HTMLElement>('[data-workspace-draft]')
  return !draft || window.confirm(
    'Switch workspaces and discard unsaved changes? You have unfinished work in ' +
    draft.dataset.workspaceDraft + '. Saved recordings stay on this computer.',
  )
}
