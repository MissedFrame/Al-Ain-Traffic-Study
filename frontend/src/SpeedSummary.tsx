import { useEffect, useState } from 'react'
import { getSpeedSummary } from './api'
import type { AnnotatedFrame, SpeedSummary as Summary } from './api'
import { StatusChip } from './ui/StatusChip'

export function SpeedSummary({frame}:{frame:AnnotatedFrame|null}) {
  const speed=frame?.speed
  const camera=speed?.camera_id
  const session=frame?.session_id
  const calculation=speed?.calibration_calculation_sha256
  const enabled=speed?.status==='experimental' && !!camera && !!session && !!calculation
  const key=enabled?`${camera}/${session}/${calculation}`:null
  const [state,setState]=useState<{key:string;summary:Summary|null;error:string|null}|null>(null)
  useEffect(()=>{
    if(!key || !camera || !session || !calculation) return
    let active=true,timer=0
    const controller=new AbortController()
    const poll=async()=>{
      try {
        const summary=await getSpeedSummary(camera,session,calculation,controller.signal)
        if(active)setState({key,summary,error:null})
      } catch(error) {
        if(active&&!controller.signal.aborted)setState({key,summary:null,error:error instanceof Error?error.message:'Speed summary unavailable.'})
      }
      if(active)timer=window.setTimeout(poll,5000)
    }
    void poll()
    return ()=>{active=false;controller.abort();window.clearTimeout(timer)}
  },[key,camera,session,calculation])
  if(!enabled)return null
  const current=state?.key===key?state:null
  const number=(value:number|null|undefined)=>value==null?'—':value.toFixed(1)
  return <div aria-label="Current session speed statistics">
    <p style={{display:'flex',flexWrap:'wrap',alignItems:'center',gap:8}}>
      <StatusChip state="warning" label="TEST ONLY"/><strong>Saved section traversals</strong>
    </p>
    {current?.error?<p role="status">{current.error}</p>:<p className="ns-mono">Samples: {current?.summary?.sample_count??'—'} · Mean: {number(current?.summary?.mean_kmh)} km/h · P85: {number(current?.summary?.p85_kmh)} km/h</p>}
    <p className="analysis-disclaimer">Current camera, analysis session and calibration only · both directions pooled · refreshes every 5 seconds after saving. Missing speeds are excluded; zero samples have no mean or P85.</p>
  </div>
}
