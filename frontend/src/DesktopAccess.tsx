import { useEffect, useState } from 'react'
import './DesktopAccess.css'

const roles = {
  viewer: ['Viewer', 'Monitor cameras, open projects and inspect recorded evidence.'],
  operator: ['Field operator', 'Viewer access plus camera controls, recorder startup and survey scheduling.'],
  reviewer: ['Reviewer', 'Viewer access plus vehicle classification decisions.'],
  lead: ['Survey lead', 'Operate and review, set up projects, import tube counts, export evidence and read the audit log.'],
  admin: ['Administrator', 'Survey lead permissions plus account management.'],
  disabled: ['Disabled', 'No project, recording or review access.'],
  unassigned: ['Awaiting access', 'Ask an administrator to register your Windows security identifier.'],
} as const

type Role = keyof typeof roles
type Identity = { sid: string; name: string; role: Role; reviewer: string; permissions: string[] }
type Assignment = Pick<Identity, 'sid' | 'name' | 'role'> & { revision: number }
type User = Assignment & { updated: string }
type Audit = Pick<Identity, 'sid' | 'name' | 'role'> & {
  id: number; utc: string; project: string; action: string; outcome: string; subject: string
  status: number | null; operation: string
}
type Page = { items: Audit[]; next: number | null }
type Data = { me: Identity; users: User[]; audit?: Page }
const blank: Assignment = { sid: '', name: '', role: 'viewer', revision: 0 }
const stamp = (utc: string) => new Date(utc).toLocaleString(undefined, { hour12: false })
const actions: Record<string, string> = {
  'session.open': 'Open workstation', 'access.bootstrap': 'First administrator', 'access.update': 'Update account',
  'access.role': 'Role changed', 'review.save': 'Review decision', 'camera.control': 'Camera command',
  'survey.tubes': 'Import tube counts', 'survey.schedule': 'Change schedule', 'project.open': 'Open project',
  'project.create': 'Create project', 'project.validate': 'Validate project', 'recorder.start': 'Start recorder',
  'recorder.stop': 'Stop recorder', 'export.survey': 'Survey export', 'export.shift': 'Shift export',
  'export.counts': 'Counts export',
}

async function request<T>(path: string, body?: Assignment, signal?: AbortSignal): Promise<T> {
  const response = await fetch('/api/desktop/' + path, {
    mode: 'same-origin', redirect: 'error', cache: 'no-store',
    signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(12000)]) : AbortSignal.timeout(12000),
    ...(body ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {}),
  })
  if (!response.ok) {
    const error = await response.json().catch(() => null)
    throw new Error(typeof error?.detail === 'string' ? error.detail : 'Account data is unavailable.')
  }
  return response.json()
}

function AuditTable({ page, older, newest, busy }: {
  page: Page; older: () => void; newest?: () => void; busy: boolean
}) {
  return <section className="da-panel">
    <div className="da-line">
      <h2>Audit history</h2>
      <div className="da-buttons">
        {newest && <button disabled={busy} onClick={newest}>Newest</button>}
        {page.next != null && <button disabled={busy} onClick={older}>Older entries</button>}
      </div>
    </div>
    {page.items.some(event => event.outcome === 'started') &&
      <p>Match each start to its outcome by operation ID. A start alone does not confirm completion.</p>}
    {!page.items.length ? <p>No audit entries.</p> : <div className="da-scroll"><table>
      <thead><tr><th>Local time</th><th>Account</th><th>Project</th><th>Action and target</th><th>Outcome</th><th>Operation ID</th></tr></thead>
      <tbody>{page.items.map(event => <tr key={event.id}>
        <td>{stamp(event.utc)}</td>
        <td title={event.sid}>{event.name}<small>{roles[event.role]?.[0]}</small></td>
        <td>{event.project}</td>
        <td>{actions[event.action] ?? event.action}<small>{event.subject}</small></td>
        <td><span className="da-tag" data-status={event.outcome}>{event.outcome}</span>{event.status && <small>HTTP {event.status}</small>}</td>
        <td><code title={event.operation}>{event.operation.slice(0, 8)}</code></td>
      </tr>)}</tbody>
    </table></div>}
  </section>
}

function Editor({ item, dismiss, submit, busy }: {
  item: Assignment; dismiss: () => void; submit: (data: Assignment) => void; busy: boolean
}) {
  const [draft, setDraft] = useState<Assignment>(item)
  const [confirm, setConfirm] = useState(false)
  const dirty = draft.name !== item.name || draft.sid !== item.sid || draft.role !== item.role
  return <form className="da-panel da-editor" data-workspace-draft={dirty ? 'Workstation access' : undefined} onSubmit={e => {
    e.preventDefault()
    if (busy || !dirty) return
    if (confirm) submit(draft)
    else setConfirm(true)
  }}>
    <h2>{item.revision ? 'Edit account' : 'Add a Windows account'}</h2>
    {!item.revision && <p>Find the Windows SID under the user’s account details or run <code>whoami /user</code> in their session.</p>}
    <fieldset disabled={busy || confirm}>
      <label>Display name
        <input required maxLength={128} value={draft.name} autoComplete="off"
          onChange={e => setDraft({ ...draft, name: e.target.value })}/>
      </label>
      <label>Windows SID
        <input required maxLength={184} readOnly={!!item.revision} autoComplete="off"
          pattern="S-1-[0-9]{1,15}(-[0-9]{1,10}){1,15}" value={draft.sid}
          onChange={e => setDraft({ ...draft, sid: e.target.value.trim().toUpperCase() })}/>
      </label>
      <label>Workstation role
        <select value={draft.role} onChange={e => setDraft({ ...draft, role: e.target.value as Role })}>
          {(Object.keys(roles) as Role[]).filter(r => r !== 'unassigned').map(r =>
            <option value={r} key={r}>{roles[r][0]}</option>)}
        </select>
      </label>
    </fieldset>
    <p>{roles[draft.role][1]}</p>
    {confirm && <p className="da-attention" role="status">
      Set {draft.name} to {roles[draft.role][0]} for all workstation projects? This change applies immediately.
    </p>}
    <div className="da-buttons">
      <button type="submit" className="da-primary" disabled={busy || !dirty}>{confirm ? 'Confirm change' : 'Review change'}</button>
      {confirm && <button type="button" disabled={busy} onClick={() => setConfirm(false)}>Edit</button>}
      <button type="button" disabled={busy} onClick={dismiss}>Cancel</button>
    </div>
  </form>
}

export default function DesktopAccess() {
  const [data, setData] = useState<Data>()
  const [edit, setEdit] = useState<Assignment>()
  const [before, setBefore] = useState<number>()
  const [refresh, setRefresh] = useState(0)
  const [busy, setBusy] = useState(true)
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  function reload(cursor?: number) {
    setEdit(undefined)
    setBefore(cursor)
    setRefresh(v => v + 1)
  }
  useEffect(() => {
    const controller = new AbortController()
    const signal = controller.signal
    async function load() {
      setBusy(true)
      setError('')
      try {
        const me = await request<Identity>('me', undefined, signal)
        const users = me.permissions.includes('manage')
          ? (await request<{items: User[]}>('access/users', undefined, signal)).items : []
        const audit = me.permissions.includes('audit')
          ? await request<Page>('access/audit' + (before ? '?before=' + before : ''), undefined, signal) : undefined
        if (!signal.aborted) setData({ me, users, audit })
      } catch {
        if (!signal.aborted) {
          setData(undefined)
          setError('Unable to load account details. Check the local connection and permissions, then refresh.')
        }
      } finally { if (!signal.aborted) setBusy(false) }
    }
    void load()
    return () => controller.abort()
  }, [refresh, before])

  async function save(item: Assignment) {
    if (busy) return
    setBusy(true)
    setMessage('')
    setError('')
    try {
      await request('access/users', item)
      setMessage('Role updated for ' + item.name + '.')
      reload()
    } catch (err) {
      setError((err instanceof Error ? err.message : 'Change unconfirmed.') + ' Cancel and refresh to check the saved role.')
    } finally {
      setBusy(false)
    }
  }

  return <main data-workspace="access" className="da">
    <header className="da-line">
      <h1>Access &amp; audit</h1>
      {data && <div className="da-buttons da-who">
        <strong>{data.me.name}</strong><span className="da-tag">{roles[data.me.role][0]}</span>
      </div>}
      {!edit && <button disabled={busy} onClick={() => { setMessage(''); reload() }}>Refresh</button>}
    </header>
    {error && <p className="da-attention" role="alert">{error}</p>}
    {message && <p role="status">{message}</p>}
    {!data && busy && <p role="status">Checking Windows account…</p>}
    {data && <>
      {data.me.permissions.includes('view') ? <details className="da-details">
        <summary>My account details</summary>
        <p>{roles[data.me.role][1]}</p>
        <p>Windows SID · <code>{data.me.sid}</code></p>
      </details> : <section className="da-panel da-identity">
        <p>{roles[data.me.role][1]}</p>
        <code>{data.me.sid}</code>
      </section>}
      {data.me.permissions.includes('manage') && (edit ?
        <Editor key={edit.sid} item={edit} busy={busy} dismiss={() => setEdit(undefined)} submit={save}/> :
        <section className="da-panel">
          <div className="da-line"><h2>Windows accounts · {data.users.length}</h2>
            <button className="da-primary" disabled={busy} onClick={() => setEdit(blank)}>Add account</button></div>
          <p>Roles apply to all projects on this workstation.</p>
          <div className="da-scroll"><table>
            <thead><tr><th>Account</th><th>Role</th><th>Last updated</th><th>Action</th></tr></thead>
            <tbody>{data.users.map(user => <tr key={user.sid}>
              <td>{user.name}{user.sid === data.me.sid && ' · You'}<small>{user.sid}</small></td>
              <td>{roles[user.role]?.[0]}</td><td>{stamp(user.updated)}</td>
              <td><button disabled={busy} onClick={() => setEdit({
                sid: user.sid, role: user.role, name: user.name, revision: user.revision,
              })}>Edit role</button></td>
            </tr>)}</tbody>
          </table></div>
        </section>)}
      {data.audit && !edit && <AuditTable page={data.audit} busy={busy}
        newest={before ? () => reload() : undefined} older={() => reload(data.audit!.next ?? undefined)}/>}
    </>}
  </main>
}
