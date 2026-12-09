import { useEffect, useRef, useState } from 'react'
import { Icon } from './icons'

/** Copies a value to the clipboard and confirms inline (announced politely). */
export function CopyButton({ value, label }: { value: string; label: string }) {
  const [state, setState] = useState<'idle' | 'copied' | 'failed'>('idle')
  const timer = useRef(0)
  useEffect(() => () => window.clearTimeout(timer.current), [])
  async function copy() {
    try { await navigator.clipboard.writeText(value); setState('copied') } catch { setState('failed') }
    window.clearTimeout(timer.current)
    timer.current = window.setTimeout(() => setState('idle'), 2000)
  }
  return <span className="ns-copy">
    <button type="button" className="ns-btn--quiet ns-copy__button" aria-label={label} data-tip={label} onClick={() => void copy()}>
      <Icon name={state === 'copied' ? 'check' : 'copy'} size={16}/>
    </button>
    <span className="ns-copy__status" role="status">{state === 'copied' ? 'Copied' : state === 'failed' ? 'Copy failed' : ''}</span>
  </span>
}

/** First `chars` characters (default 8) in mono with a copy button for the full value. */
export function ShortHash({ value, label, chars = 8 }: { value: string; label: string; chars?: number }) {
  return <span className="ns-hash">
    <span className="ns-mono" title={value}>{value.slice(0, chars)}</span>
    <CopyButton value={value} label={`Copy ${label}`}/>
  </span>
}
