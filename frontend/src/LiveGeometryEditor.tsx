import { useEffect, useId, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import type { GeometryRequest } from './liveAnalysisApi'
import { Icon } from './ui/icons'
import './LiveGeometryEditor.css'

export type LiveGeometryValue = Pick<GeometryRequest,'counting_config'|'turning_config'>
export type LiveGeometryEditorProps = {
  source: { width: number; height: number; source_epoch: string }
  value: LiveGeometryValue
  locked: boolean
  message: string | null
  media: ReactNode
  onChange: (value: LiveGeometryValue) => void
  onSave: () => void
  onCancel: () => void
}
type Point = [number,number]
type Gate = LiveGeometryValue['turning_config']['approaches'][number]
type GateKey = Gate['key']
type Route = LiveGeometryValue['turning_config']['routes'][number]
type Rect = { left: number; top: number; width: number; height: number }
const gateKeys: GateKey[] = ['north','east','south','west']
const eligibleLabels = ['car','motorcycle','bus','truck']

/** Schema constants only; all geometry and required site policy begin invalid/empty. */
export function emptyLiveGeometry(): LiveGeometryValue {
  return {
    counting_config: { algorithm:'line_crossing_v1',anchor:'bottom_center',start:[0,0],end:[0,0],deadband:0,stable_observations:0,max_gap_seconds:0,timezone_name:'',positive_label:'',negative_label:'',eligible_labels:[],repeat_policy:'every_stable_crossing' },
    turning_config: { version:1,algorithm:'ordered_approaches_v1',anchor:'bottom_center',timezone_name:'',deadband:0,stable_observations:0,max_gap_seconds:0,max_traversal_seconds:0,eligible_labels:[],repeat_policy:'every_ordered_pair',aggregation_time:'entry',approaches:[],routes:[],peak_periods:{am:{start:'',end:''},pm:{start:'',end:''}},peak_step_minutes:15 },
  }
}
export function geometryContentRect(width:number,height:number,sourceWidth:number,sourceHeight:number):Rect|null {
  if (![width,height,sourceWidth,sourceHeight].every((n)=>Number.isFinite(n)&&n>0)) return null
  const scale=Math.min(width/sourceWidth,height/sourceHeight),w=sourceWidth*scale,h=sourceHeight*scale
  return {left:(width-w)/2,top:(height-h)/2,width:w,height:h}
}
export function normalizedGeometryPoint(clientX:number,clientY:number,rect:Rect,sourceWidth:number,sourceHeight:number):Point|null {
  const plane=geometryContentRect(rect.width,rect.height,sourceWidth,sourceHeight)
  if(!plane||!Number.isFinite(clientX)||!Number.isFinite(clientY))return null
  const x=clientX-rect.left-plane.left,y=clientY-rect.top-plane.top
  if(x<0||y<0||x>plane.width||y>plane.height)return null
  return [x/plane.width,y/plane.height]
}
const pointValid=(point:Point)=>point.every((n)=>Number.isFinite(n)&&n>=0&&n<=1)
const distinct=(a:Point,b:Point)=>Math.hypot(a[0]-b[0],a[1]-b[1])>1e-6
const cross=(a:Point,b:Point,c:Point)=>(b[0]-a[0])*(c[1]-a[1])-(b[1]-a[1])*(c[0]-a[0])
function touching(a:Point,b:Point,c:Point,d:Point):boolean {
  const within=(p:Point,q:Point,r:Point)=>Math.abs(cross(p,q,r))<1e-10&&r[0]>=Math.min(p[0],q[0])-1e-10&&r[0]<=Math.max(p[0],q[0])+1e-10&&r[1]>=Math.min(p[1],q[1])-1e-10&&r[1]<=Math.max(p[1],q[1])+1e-10
  return (cross(a,b,c)*cross(a,b,d)<0&&cross(c,d,a)*cross(c,d,b)<0)||within(a,b,c)||within(a,b,d)||within(c,d,a)||within(c,d,b)
}
export function liveGeometryErrors(value:LiveGeometryValue):string[] {
  const c=value.counting_config,t=value.turning_config,errors:string[]=[]
  const labelValid=(label:string)=>Array.from(label.trim()).length>=1&&Array.from(label.trim()).length<=80&&!/[\x00-\x1f]/.test(label)
  const lineValid=(start:Point,end:Point)=>pointValid(start)&&pointValid(end)&&Math.hypot(start[0]-end[0],start[1]-end[1])>=.01
  if(c.algorithm!=='line_crossing_v1'||c.anchor!=='bottom_center'||c.repeat_policy!=='every_stable_crossing')errors.push('Counting policy must use the supported line-crossing algorithm, anchor and repeat policy.')
  if(t.version!==1||t.algorithm!=='ordered_approaches_v1'||t.anchor!=='bottom_center'||t.repeat_policy!=='every_ordered_pair'||t.aggregation_time!=='entry')errors.push('Turning policy must use the supported ordered-approach algorithm, anchor, repeat and entry aggregation.')
  if(!lineValid(c.start,c.end))errors.push('Counting line endpoints must be inside the image and at least 1% of its normalized span apart.')
  if(!labelValid(c.positive_label)||!labelValid(c.negative_label))errors.push('Crossing labels must contain 1–80 plain-text characters.')
  for(const [label,config] of [['Counting',c],['Turning',t]] as const){
    if(!Number.isFinite(config.deadband)||config.deadband<.0001||config.deadband>.1)errors.push(`${label} deadband must be 0.0001–0.1.`)
    if(!Number.isSafeInteger(config.stable_observations)||config.stable_observations<2||config.stable_observations>10)errors.push(`${label} stable observations must be an integer from 2 to 10.`)
    if(!Number.isFinite(config.max_gap_seconds)||config.max_gap_seconds<.05||config.max_gap_seconds>5)errors.push(`${label} maximum gap must be 0.05–5 seconds.`)
    try{if(!config.timezone_name.trim()||config.timezone_name.length>64)throw new Error();new Intl.DateTimeFormat('en',{timeZone:config.timezone_name})}catch{errors.push(`${label} timezone must be an explicit valid timezone of at most 64 characters.`)}
    if(JSON.stringify(config.eligible_labels)!==JSON.stringify(eligibleLabels))errors.push(`${label} policy requires all four detector labels in canonical order: car, motorcycle, bus, truck.`)
  }
  if(t.approaches.length<2||t.approaches.length>4||new Set(t.approaches.map((gate)=>gate.key)).size!==t.approaches.length)errors.push('Define two to four distinct approach gates.')
  for(const gate of t.approaches)if(!gateKeys.includes(gate.key)||!labelValid(gate.label)||!lineValid(gate.start,gate.end)||!['negative_to_positive','positive_to_negative'].includes(gate.enter_direction))errors.push(`Gate ${gate.key} needs a 1–80 character plain-text label, at least 1% endpoint span and explicit entry direction.`)
  for(let i=0;i<t.approaches.length;i++)for(let j=i+1;j<t.approaches.length;j++){const a=t.approaches[i],b=t.approaches[j];if(a&&b&&touching(a.start,a.end,b.start,b.end))errors.push(`Gates ${a.label} and ${b.label} cannot touch or intersect.`)}
  const keys=new Set(t.approaches.map((gate)=>gate.key)),pairs=new Set<string>()
  if(t.routes.length<1||t.routes.length>12)errors.push('Add one to twelve explicit from-gate/to-gate turn mappings.')
  for(const route of t.routes){const pair=route.from_approach+'/'+route.to_approach;if(!keys.has(route.from_approach)||!keys.has(route.to_approach)||route.from_approach===route.to_approach||pairs.has(pair)||!['left','through','right'].includes(route.turn))errors.push('Turn mappings need different valid gates, a unique pair and an explicit turn.');pairs.add(pair)}
  if(!Number.isFinite(t.max_traversal_seconds)||t.max_traversal_seconds<Math.max(1,t.max_gap_seconds)||t.max_traversal_seconds>600)errors.push('Maximum traversal must be 1–600 seconds and at least the turning observation gap.')
  if(t.peak_step_minutes!==15&&t.peak_step_minutes!==60)errors.push('Peak step must be 15 or 60 minutes.')
  const minute=(time:string)=>{if(!/^(?:[01][0-9]|2[0-4]):[0-5][0-9]$/.test(time))return null;const hour=Number(time.slice(0,2)),m=Number(time.slice(3));return (hour===24&&m!==0)||m%15!==0?null:hour*60+m}
  for(const period of ['am','pm'] as const){const p=t.peak_periods[period],start=minute(p.start),end=minute(p.end);if(start===null||end===null||end-start<60)errors.push(`Set a ${period.toUpperCase()} peak window of at least one hour on quarter-hour boundaries; 24:00 is allowed at day end.`)}
  return errors
}

export function LiveGeometryEditor({source,value,locked,message,media,onChange,onSave,onCancel}:LiveGeometryEditorProps) {
  const host=useRef<HTMLDivElement>(null),current=useRef(value),drag=useRef<{key:'line'|GateKey;end:0|1}|null>(null)
  const [size,setSize]=useState({width:0,height:0}),[tool,setTool]=useState<'line'|GateKey>('line'),[endpoint,setEndpoint]=useState<0|1>(0)
  const [history,setHistory]=useState<LiveGeometryValue[]>([]),[feedback,setFeedback]=useState(''),[showErrors,setShowErrors]=useState(false)
  const [gateLabel,setGateLabel]=useState(''),[gateDirection,setGateDirection]=useState<Gate['enter_direction']|''>('')
  const [routeFrom,setRouteFrom]=useState<GateKey|''>(''),[routeTo,setRouteTo]=useState<GateKey|''>(''),[routeTurn,setRouteTurn]=useState<Route['turn']|''>('')
  const policy=useRef<HTMLDetailsElement>(null)
  const markerId='geometry-'+useId().replace(/:/g,'')
  current.current=value
  useEffect(()=>{
    const measure=()=>{const rect=host.current?.getBoundingClientRect();if(rect)setSize({width:rect.width,height:rect.height})}
    measure();const observer=typeof ResizeObserver==='function'?new ResizeObserver(measure):null
    if(host.current)observer?.observe(host.current)
    window.addEventListener('resize',measure)
    return()=>{observer?.disconnect();window.removeEventListener('resize',measure)}
  },[source.width,source.height,source.source_epoch])
  useEffect(()=>{drag.current=null;setHistory([]);setTool('line');setEndpoint(0);setFeedback('');setShowErrors(false);setGateLabel('');setGateDirection('');setRouteFrom('');setRouteTo('');setRouteTurn('')},[source.source_epoch])
  const plane=geometryContentRect(size.width,size.height,source.width,source.height)
  const sourceReady=[source.width,source.height].every((n)=>Number.isSafeInteger(n)&&n>0&&n<=4096)&&source.width*source.height<=8388608&&source.source_epoch.length>0
  const errors=liveGeometryErrors(value)
  function commit(next:LiveGeometryValue,remember=true){
    if(locked)return
    if(remember)setHistory((items)=>[...items.slice(-39),structuredClone(current.current)])
    current.current=next;onChange(next)
  }
  function counting(patch:Partial<LiveGeometryValue['counting_config']>){commit({...current.current,counting_config:{...current.current.counting_config,...patch}})}
  function turning(patch:Partial<LiveGeometryValue['turning_config']>){commit({...current.current,turning_config:{...current.current.turning_config,...patch}})}
  function gatePatch(key:GateKey,patch:Partial<Gate>){turning({approaches:current.current.turning_config.approaches.map((gate)=>gate.key===key?{...gate,...patch}:gate)})}
  function pointChange(key:'line'|GateKey,end:0|1,point:Point,remember=true){
    const previous=current.current
    if(key==='line')commit({...previous,counting_config:{...previous.counting_config,[end===0?'start':'end']:point}},remember)
    else commit({...previous,turning_config:{...previous.turning_config,approaches:previous.turning_config.approaches.map((gate)=>gate.key===key?{...gate,[end===0?'start':'end']:point}:gate)}},remember)
  }
  function pointerPoint(clientX:number,clientY:number):Point|null {
    const rect=host.current?.getBoundingClientRect()
    return rect?normalizedGeometryPoint(clientX,clientY,rect,source.width,source.height):null
  }
  function draw(clientX:number,clientY:number){
    if(locked||!sourceReady)return
    const point=pointerPoint(clientX,clientY)
    if(!point){setFeedback('Choose a point inside the actual source image; black letterbox areas are not geometry.');return}
    if(tool!=='line'&&!current.current.turning_config.approaches.some((gate)=>gate.key===tool)){setFeedback('Add an approach gate before drawing it.');return}
    const before=current.current
    if(endpoint===0){
      const next=structuredClone(before)
      if(tool==='line'){next.counting_config.start=point;next.counting_config.end=[...point]}
      else{const gate=next.turning_config.approaches.find((gate)=>gate.key===tool);if(gate){gate.start=point;gate.end=[...point]}}
      commit(next);setEndpoint(1);setFeedback('First endpoint placed. Choose the second endpoint, or use the numeric fields.')
    }else{pointChange(tool,1,point);setEndpoint(0);setFeedback('Draft line updated. Configuration is not active until Save is acknowledged.')}
  }
  function addGate(){
    if(locked||!gateLabel.trim()||!gateDirection)return
    const key=gateKeys.find((key)=>!current.current.turning_config.approaches.some((gate)=>gate.key===key))
    if(!key)return
    turning({approaches:[...current.current.turning_config.approaches,{key,label:gateLabel.trim(),start:[0,0],end:[0,0],enter_direction:gateDirection}]})
    setTool(key);setEndpoint(0);setGateLabel('');setGateDirection('');setFeedback('Gate added as an incomplete draft. Draw its two endpoints inside the image.')
  }
  function addRoute(){
    if(locked||!routeFrom||!routeTo||!routeTurn||routeFrom===routeTo)return
    if(current.current.turning_config.routes.some((route)=>route.from_approach===routeFrom&&route.to_approach===routeTo)){setFeedback('That gate pair already has a turn mapping.');return}
    turning({routes:[...current.current.turning_config.routes,{from_approach:routeFrom,to_approach:routeTo,turn:routeTurn}]});setRouteFrom('');setRouteTo('');setRouteTurn('')
  }
  function save(){
    if(locked)return
    if(!sourceReady||errors.length){setShowErrors(true);setFeedback('Complete the configuration before saving. No activation request was sent.');if(policy.current)policy.current.open=true;return}
    onSave()
  }
  function pointInputs(label:string,point:Point,change:(point:Point)=>void){return <fieldset className="review-studio__geometry-point"><legend>{label}</legend>{([0,1] as const).map((axis)=><label key={axis}>{axis===0?'X':'Y'}<input type="number" min={0} max={1} step={0.001} value={Number.isFinite(point[axis])?point[axis]:''} onChange={(event)=>{const number=event.currentTarget.valueAsNumber;if(Number.isFinite(number)){const next:Point=[...point];next[axis]=number;change(next)}}}/></label>)}</fieldset>}
  function numeric(label:string,number:number,change:(number:number)=>void,min=0,step:number|'any'='any',max?:number){return <label className="review-studio__field">{label}<input type="number" min={min} max={max} step={step} value={Number.isFinite(number)?number:''} onChange={(event)=>{const n=event.currentTarget.valueAsNumber;if(Number.isFinite(n))change(n)}}/></label>}
  function labelChoices(selected:string[],change:(labels:string[])=>void){return <fieldset className="review-studio__geometry-labels"><legend>Eligible detector labels (all four required)</legend>{eligibleLabels.map((label)=><label key={label}><input type="checkbox" checked={selected.includes(label)} onChange={(event)=>{const next=event.target.checked?[...selected,label]:selected.filter((item)=>item!==label);change(eligibleLabels.filter((item)=>next.includes(item)))}}/>{label}</label>)}</fieldset>}
  function handles(key:'line'|GateKey,start:Point,end:Point,label:string){
    if(!plane||!pointValid(start)||!pointValid(end))return null
    // Presentation: 44px hit target (r=22), A→B orientation arrow, dark label boxes.
    return <g key={key} className={key==='line'?'review-studio__geometry-line':'review-studio__geometry-gate'}><line x1={start[0]*plane.width} y1={start[1]*plane.height} x2={end[0]*plane.width} y2={end[1]*plane.height} markerEnd={`url(#${markerId}-${key==='line'?'line':'gate'})`}/>{([start,end] as const).map((point,index)=>{const tx=Math.min(Math.max(6,point[0]*plane.width+10),Math.max(6,plane.width-74)),ty=Math.max(18,point[1]*plane.height-12),text=`${label} ${index===0?'A':'B'}`;return <g key={index}><circle className="review-studio__geometry-handle-target" cx={point[0]*plane.width} cy={point[1]*plane.height} r={16} onPointerDown={(event)=>{if(locked)return;event.stopPropagation();setHistory((items)=>[...items.slice(-39),structuredClone(current.current)]);drag.current={key,end:index===0?0:1};host.current?.setPointerCapture(event.pointerId)}}/><circle className="review-studio__geometry-handle" cx={point[0]*plane.width} cy={point[1]*plane.height} r={6}/><rect className="review-studio__geometry-label-box" x={tx-4} y={ty-13} width={Math.max(28,Array.from(text).length*7+8)} height={18} rx={4}/><text x={tx} y={ty}>{text}</text></g>})}</g>
  }
  const c=value.counting_config,t=value.turning_config
  return <section className="review-studio__geometry" aria-labelledby="live-geometry-title">
    <div className="review-studio__section-heading review-studio__geometry-heading">
      <div><p className="ns-eyebrow">Setup · counting lines</p><h3 id="live-geometry-title">Counting line and approach gates</h3></div>
      <span className={`ns-status ${locked?'ns-status--off':errors.length||!sourceReady?'ns-status--warning':'ns-status--ok'}`}>{locked?'Locked':errors.length||!sourceReady?`Draft · ${errors.length+(sourceReady?0:1)} to complete`:'Draft ready to save'}</span>
    </div>
    <p className="review-studio__subtle">Draw on the source image or edit normalized coordinates with the keyboard. A to B defines line orientation; positive is the left side of A to B. Gate keys are internal identifiers, not physical compass bearings. No geometry is inferred from the scene.</p>
    <div className="review-studio__geometry-tools" role="group" aria-label="Drawing tool"><span className="ns-eyebrow">Draw</span><button type="button" className="ns-chip review-studio__geometry-tool review-studio__geometry-tool--line" aria-pressed={tool==='line'} disabled={locked} onClick={()=>{setTool('line');setEndpoint(0)}}><Icon name="line" size={16}/>Draw counting line</button>{t.approaches.map((gate)=><button type="button" key={gate.key} className="ns-chip review-studio__geometry-tool review-studio__geometry-tool--gate" aria-pressed={tool===gate.key} disabled={locked} onClick={()=>{setTool(gate.key);setEndpoint(0)}}><Icon name="line" size={16}/>Draw gate {gate.label}</button>)}</div>
    <div ref={host} className="review-studio__geometry-stage" data-locked={locked?'true':'false'} aria-label="Source-image geometry drawing area" onPointerDown={(event)=>draw(event.clientX,event.clientY)} onPointerMove={(event)=>{if(locked||!drag.current)return;const point=pointerPoint(event.clientX,event.clientY);if(point)pointChange(drag.current.key,drag.current.end,point,false)}} onPointerUp={()=>{drag.current=null}} onPointerCancel={()=>{drag.current=null}}>
      {plane&&<div className="review-studio__geometry-content" style={{left:plane.left,top:plane.top,width:plane.width,height:plane.height}}><div className="review-studio__geometry-media">{media}</div><svg className="review-studio__geometry-svg" viewBox={`0 0 ${plane.width} ${plane.height}`} aria-hidden="true"><defs>{(['line','gate'] as const).map((kind)=><marker key={kind} id={`${markerId}-${kind}`} className={`review-studio__geometry-marker--${kind}`} viewBox="0 0 10 10" refX="9" refY="5" markerWidth="5" markerHeight="5" orient="auto"><path d="M0 0 10 5 0 10z" fill="currentColor"/></marker>)}</defs>{distinct(c.start,c.end)&&handles('line',c.start,c.end,'Line')}{t.approaches.map((gate)=>distinct(gate.start,gate.end)?handles(gate.key,gate.start,gate.end,gate.label):null)}</svg></div>}
      {!sourceReady&&<p className="review-studio__geometry-placeholder">A current source image is required before drawing.</p>}
    </div>
    <ul className="review-studio__geometry-legend" aria-label="Drawing legend"><li><span className="review-studio__geometry-swatch review-studio__geometry-swatch--line" aria-hidden="true"/>Counting line (A → B)</li><li><span className="review-studio__geometry-swatch review-studio__geometry-swatch--gate" aria-hidden="true"/>Approach gate</li><li className="ns-muted">Arrow points from A to B. Drag an endpoint to move it.</li></ul>
    <p className="review-studio__subtle review-studio__geometry-feedback" role="status">{feedback||`Drawing ${tool==='line'?'counting line':`gate ${tool}`}, endpoint ${endpoint===0?'A':'B'}. Draft changes do not activate counting.`}</p>
    {message&&<p role="status" className="review-studio__feedback">{message}</p>}
    {showErrors&&<ul className="review-studio__feedback review-studio__feedback--warning" aria-label="Geometry requirements">{!sourceReady&&<li>A current source identity and dimensions are required.</li>}{errors.map((error,index)=><li key={index}>{error}</li>)}</ul>}
    <fieldset disabled={locked} className="review-studio__geometry-form">
      <h4 className="review-studio__geometry-subhead review-studio__geometry-subhead--line">Counting line</h4>
      <p className="review-studio__subtle">Coordinates are normalized: 0 is the left or top edge, 1 the right or bottom edge.</p>
      <div className="review-studio__geometry-coordinates">{pointInputs('Counting line A',c.start,(point)=>counting({start:point}))}{pointInputs('Counting line B',c.end,(point)=>counting({end:point}))}</div>
      <h4 className="review-studio__geometry-subhead review-studio__geometry-subhead--gate">Approach gates (two to four)</h4>
      {t.approaches.map((gate)=><article key={gate.key} className="review-studio__geometry-gate-fields"><div className="review-studio__geometry-fields"><label className="review-studio__field">Gate label ({gate.key})<input value={gate.label} maxLength={160} onChange={(event)=>gatePatch(gate.key,{label:event.target.value})}/></label><label className="review-studio__field">Entry direction for {gate.label}<select value={gate.enter_direction} onChange={(event)=>gatePatch(gate.key,{enter_direction:event.target.value as Gate['enter_direction']})}><option value="negative_to_positive">Negative side to positive side</option><option value="positive_to_negative">Positive side to negative side</option></select></label></div><div className="review-studio__geometry-coordinates">{pointInputs(`${gate.label} A`,gate.start,(point)=>gatePatch(gate.key,{start:point}))}{pointInputs(`${gate.label} B`,gate.end,(point)=>gatePatch(gate.key,{end:point}))}</div><button type="button" className="review-studio__secondary ns-btn--danger-quiet" onClick={()=>turning({approaches:t.approaches.filter((item)=>item.key!==gate.key),routes:t.routes.filter((route)=>route.from_approach!==gate.key&&route.to_approach!==gate.key)})}>Remove gate {gate.label}</button></article>)}
      <div className="review-studio__geometry-fields"><label className="review-studio__field">New gate label<input value={gateLabel} maxLength={160} onChange={(event)=>setGateLabel(event.target.value)}/></label><label className="review-studio__field">New gate entry direction<select value={gateDirection} onChange={(event)=>setGateDirection(event.target.value as Gate['enter_direction']|'')}><option value="">Choose entry direction</option><option value="negative_to_positive">Negative side to positive side</option><option value="positive_to_negative">Positive side to negative side</option></select></label></div><button type="button" className="review-studio__secondary" disabled={t.approaches.length>=4||!gateLabel.trim()||!gateDirection} onClick={addGate}>Add approach gate</button>
      <h4 className="review-studio__geometry-subhead">Explicit turning routes</h4><p className="review-studio__subtle">Choose the observed entry/exit pair and the intended left, through or right meaning. Screen angle never determines turn kind.</p>
      <div className="review-studio__table-wrap"><table className="review-studio__table"><thead><tr><th>From gate</th><th>To gate</th><th>Turn meaning</th><th>Action</th></tr></thead><tbody>{t.routes.map((route,index)=><tr key={route.from_approach+'/'+route.to_approach}><td>{t.approaches.find((gate)=>gate.key===route.from_approach)?.label??route.from_approach}</td><td>{t.approaches.find((gate)=>gate.key===route.to_approach)?.label??route.to_approach}</td><td>{route.turn}</td><td><button type="button" className="review-studio__secondary ns-btn--danger-quiet" onClick={()=>turning({routes:t.routes.filter((_,i)=>i!==index)})}>Remove route {index+1}</button></td></tr>)}</tbody></table>{t.routes.length===0&&<p className="review-studio__empty">No turning routes yet. Add an entry gate, exit gate and turn meaning below.</p>}</div>
      <div className="review-studio__geometry-fields"><label className="review-studio__field">Route from gate<select value={routeFrom} onChange={(event)=>setRouteFrom(event.target.value as GateKey|'')}><option value="">Choose entry gate</option>{t.approaches.map((gate)=><option key={gate.key} value={gate.key}>{gate.label}</option>)}</select></label><label className="review-studio__field">Route to gate<select value={routeTo} onChange={(event)=>setRouteTo(event.target.value as GateKey|'')}><option value="">Choose exit gate</option>{t.approaches.map((gate)=><option key={gate.key} value={gate.key}>{gate.label}</option>)}</select></label><label className="review-studio__field">Route turn meaning<select value={routeTurn} onChange={(event)=>setRouteTurn(event.target.value as Route['turn']|'')}><option value="">Choose turn</option><option value="left">Left</option><option value="through">Through</option><option value="right">Right</option></select></label></div><button type="button" className="review-studio__secondary" disabled={!routeFrom||!routeTo||!routeTurn||routeFrom===routeTo||t.routes.length>=12} onClick={addRoute}>Add turning route</button>
      <details ref={policy} className="review-studio__geometry-policy"><summary>Required counting, timing and peak policies</summary><p className="review-studio__subtle">These values are explicit configuration, not field calibration. Algorithm: line_crossing_v1 / ordered_approaches_v1; bottom-center anchor; every stable crossing / ordered pair; turn aggregation at entry. The peak-step schema starts at 15 minutes; verify all policy choices before saving.</p><h4>Counting policy</h4><div className="review-studio__geometry-fields"><label className="review-studio__field">Positive crossing label<input value={c.positive_label} onChange={(event)=>counting({positive_label:event.target.value})}/></label><label className="review-studio__field">Negative crossing label<input value={c.negative_label} onChange={(event)=>counting({negative_label:event.target.value})}/></label><label className="review-studio__field">Counting timezone<input value={c.timezone_name} placeholder="IANA timezone" onChange={(event)=>counting({timezone_name:event.target.value})}/></label>{numeric('Counting deadband',c.deadband,(n)=>counting({deadband:n}),.0001,'any',.1)}{numeric('Counting stable observations',c.stable_observations,(n)=>counting({stable_observations:n}),2,1,10)}{numeric('Counting maximum gap seconds',c.max_gap_seconds,(n)=>counting({max_gap_seconds:n}),.05,'any',5)}</div>{labelChoices(c.eligible_labels,(labels)=>counting({eligible_labels:labels}))}<h4>Turning policy</h4><div className="review-studio__geometry-fields"><label className="review-studio__field">Turning timezone<input value={t.timezone_name} placeholder="IANA timezone" onChange={(event)=>turning({timezone_name:event.target.value})}/></label>{numeric('Turning deadband',t.deadband,(n)=>turning({deadband:n}),.0001,'any',.1)}{numeric('Turning stable observations',t.stable_observations,(n)=>turning({stable_observations:n}),2,1,10)}{numeric('Turning maximum gap seconds',t.max_gap_seconds,(n)=>turning({max_gap_seconds:n}),.05,'any',5)}{numeric('Maximum traversal seconds',t.max_traversal_seconds,(n)=>turning({max_traversal_seconds:n}),Math.max(1,t.max_gap_seconds),'any',600)}<label className="review-studio__field">Peak step minutes<select value={t.peak_step_minutes} onChange={(event)=>turning({peak_step_minutes:Number(event.target.value) as 15|60})}><option value={15}>15 minutes</option><option value={60}>60 minutes</option></select></label>{(['am','pm'] as const).map((period)=><fieldset key={period}><legend>{period.toUpperCase()} peak window</legend>{(['start','end'] as const).map((edge)=><label key={edge}>{edge}<input type="text" inputMode="text" maxLength={5} placeholder="HH:MM, including 24:00" value={t.peak_periods[period][edge]} onChange={(event)=>turning({peak_periods:{...t.peak_periods,[period]:{...t.peak_periods[period],[edge]:event.target.value}}})}/></label>)}</fieldset>)}</div>{labelChoices(t.eligible_labels,(labels)=>turning({eligible_labels:labels}))}</details>
    </fieldset>
    <div className="review-studio__actions"><button type="button" disabled={locked||!history.length} className="review-studio__secondary" onClick={()=>{const previous=history[history.length-1];if(previous){setHistory((items)=>items.slice(0,-1));current.current=previous;onChange(previous);setEndpoint(0)}}}>Undo geometry edit</button><button type="button" disabled={locked} className="review-studio__secondary" onClick={()=>{setHistory([]);setEndpoint(0);setFeedback('Draft cancellation requested. No configuration write occurred.');onCancel()}}>Cancel geometry draft</button><button type="button" className="ns-btn--primary" disabled={locked} onClick={save}>Save geometry for future frames</button></div>
    <p className="review-studio__subtle">Saving starts a new configuration segment only after acknowledgement. Earlier detection frames are not backfilled into counts. Source {source.width}×{source.height}; epoch {source.source_epoch||'unavailable'}.</p>
  </section>
}
