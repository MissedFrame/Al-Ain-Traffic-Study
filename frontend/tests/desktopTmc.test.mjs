import {test} from 'node:test'
import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import * as runtime from 'react/jsx-runtime'
import {renderToStaticMarkup} from 'react-dom/server'
import ts from 'typescript'

function compile(name, modules={}) {
  const js=ts.transpileModule(readFileSync(new URL('../src/'+name,import.meta.url),'utf-8'),{
    fileName:name, compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX},
  }).outputText
  const exports={}
  Function('exports','require',js)(exports,key=>modules[key])
  return exports
}
const tmc=compile('tmc.ts')
const {placePoint}=compile('TmcLayout.tsx',{'./tmc':tmc})
const north={name:'A',arm:'North',line:[.1,.3,.9,.3],enter_direction:'negative_to_positive',role:'entry'}
const south={name:'B',arm:'South',line:[.1,.7,.9,.7],enter_direction:'positive_to_negative',role:'exit'}
const base={...tmc.emptyPlan(),gates:[north,south]}
const plan={...base,routes:[tmc.newRoute(base)]}
const reactStub={useState:v=>[v,()=>{}]}
const decision=compile('TmcDecision.tsx',{'./tmc':tmc,'react/jsx-runtime':runtime,react:reactStub}).default
function review(item) {
  return renderToStaticMarkup(runtime.jsx(decision,{
    job:{status:'frozen',plan},item:{kind:'movement',decision:'pending',vehicle_class:'CAR',...item},
  }))
}
test('Recovered crossings identify the observed endpoint and preserve the original method after review',()=>{
  const entry=review({recovered:'entry'})
  assert.ok(entry.includes('Recovered entry') && entry.includes('start of the track'))
  assert.ok(entry.includes('Check both crossings'))
  const exit=review({recovered:'exit',decision:'accept'})
  assert.ok(exit.includes('Original recount') && exit.includes('Recovered exit') && exit.includes('end of the track'))
  assert.ok(!exit.includes('before accepting'))
  assert.ok(!review({}).includes('Original recount'))
})
test('A reviewed class stays distinct from field evidence and the original model proposal',()=>{
  const html=review({decision:'accept',vehicle_class:'BUS',field_vehicle_class:'UNKNOWN',class_proposal:'CAR',
    class_support:11,class_views:12,class_method:'uvh_passenger_consensus_v1',
    class_native_votes:JSON.stringify({'Two-wheeler':1,Sedan:10,Hatchback:1})})
  for (const text of ['BUS · accept','Field class · UNKNOWN','Proposed CAR','11 of 12 views',
    'UVH passenger car consensus','Sedan × 10','Two-wheeler × 1','uvh_passenger_consensus_v1']) {
    assert.ok(html.includes(text),text)
  }
  assert.equal(tmc.nativeVotes('{"SUV":1,"Sedan":8}'),'Sedan × 8 · SUV × 1')
  for(const raw of ['bad','null','[]','{"Sedan":-1}','{"Sedan":"10"}',undefined])assert.equal(tmc.nativeVotes(raw),'')
})
test('Reports open filtered lists for original recoveries and proposals',()=>{
  const reports=compile('TmcReports.tsx',{'./tmc':tmc,'react/jsx-runtime':runtime,react:reactStub,
    './TmcItc':{siteReference:()=>''}}).default
  const filters=[]
  const tree=reports({job:{summary:{counts:[],warnings:[],quarters:[]},plan,
    quality:{recovered_entry:2,recovered_exit:1,class_proposals:1,recovery_candidates:3}},
    source:{classes:[]},permissions:[],inspect:(...args)=>filters.push(args)})
  function visit(node){
    if(Array.isArray(node))return node.forEach(visit)
    if(!node?.props)return
    if(node.type==='button' && /recovery candidate|recovered crossing|class proposal/.test(renderToStaticMarkup(node))){
      node.props.onClick()
    }
    visit(node.props.children)
  }
  visit(tree)
  assert.deepEqual(filters,[['','recovery'],['','recovered'],['','proposed']])
})
const {LayoutScope,default:Itc}=compile('TmcItc.tsx',{'./tmc':tmc,'react/jsx-runtime':runtime})
const itc={
  site:{reference:'TMC-7',id:'F09-TMC-1',area:'E311 at E75',section:'1B3',easting:298924.02,northing:2750350.43,kind:'weaving'},
  status:'held',project_id:'test',dates:['2026-01-06','2026-01-07'],covered_quarters:2,expected_quarters:72,
  eligible_starts:['2026-01-06T06:00:00+04:00','2026-01-07T19:45:00+04:00'],
  checks:[{key:'site',ok:true,label:'Location',detail:'TMC-7'},{key:'review',ok:false,label:'Journeys',detail:'Movement review pending.'}],
  mapping:{CAR:'Passenger car'},
}

test('HSR schedule counts exact eligible starts in Dubai across all three daily periods',()=>{
  const days=tmc.shiftCoverage({...itc,dates:[...itc.dates,'2026-01-10'],eligible_starts:[...itc.eligible_starts,
    '2026-01-06T02:00:00Z','2026-01-06T06:03:00+04:00','2026-01-06T09:00:00+04:00',
    '2026-01-06T12:00:00+04:00','2026-01-07T15:00:00+04:00','2026-01-07T20:00:00+04:00',
    '2026-01-10T17:00:00+04:00',
  ]})
  assert.deepEqual(days.map(d=>d.periods.map(p=>p.count)),[[1,1,0],[0,0,1],[0,0,1]])
  assert.deepEqual(days[0].periods.map(p=>[p.slots.length,p.slots[0].label,p.slots.at(-1).label]),
    [[12,'06:00','08:45'],[12,'12:00','14:45'],[12,'17:00','19:45']])
  assert.equal(days[1].periods[2].slots[11].covered,true)
  assert.deepEqual(tmc.shiftCoverage({...itc,dates:[]}),[])
})

test('Held or missing HSR evidence cannot appear ready for handover review',()=>{
  assert.equal(tmc.itcStatus(),'HSR checks unavailable')
  assert.equal(tmc.itcStatus({...itc,status:'review'}),'Shift on hold · 1 open check')
  assert.equal(tmc.itcStatus({...itc,checks:[itc.checks[0]]}),'Shift on hold')
  assert.equal(tmc.itcStatus({...itc,status:'review',checks:[itc.checks[0]]}),'Shift ready for handover review')
  const html=renderToStaticMarkup(runtime.jsx(Itc,{job:{itc,summary:{unknown:5},plan,revision:2}}))
  assert.ok(html.includes('2 of 72 required quarters'))
  assert.equal((html.match(/data-covered="true"/g)||[]).length,2)
  assert.ok(html.indexOf('Movement review pending.')<html.indexOf('Location'))
  for(const label of ['TMC-7','Easting 298924.02','Northing 2750350.43','Passenger car','Review 5 unclassified movements',
    'origin–destination','ITC decides acceptance'])assert.ok(html.includes(label),label)
  const old=renderToStaticMarkup(runtime.jsx(Itc,{job:{plan,revision:1}}))
  assert.ok(old.includes('No HSR site linked'))
  assert.ok(old.includes('No project dates available'))
  assert.ok(!old.includes('required quarters covered'))
  assert.ok(!html.includes('Coordinate system'))
  const provisional=renderToStaticMarkup(runtime.jsx(Itc,{job:{plan,revision:2,
    itc:{...itc,site:{...itc.site,confirmed:false,crs:'Survey grid',confirmation:'log-1'}}}}))
  for(const label of ['Provisional · TMC-7','Coordinate system · Survey grid','Location reference · log-1'])
    assert.ok(provisional.includes(label),label)
  for(const pilot of [{...itc,dates:[]},{...itc,checks:[{key:'project',ok:false,label:'Campaign',detail:'Simulation'}]}]){
    const html=renderToStaticMarkup(runtime.jsx(Itc,{job:{plan,revision:2,itc:pilot}}))
    assert.ok(html.includes('Reference only · TMC-7'))
    assert.ok(!html.includes('Easting'))
    assert.ok(!html.includes('E311 at E75'))
  }
})

test('Layout flags a weaving site mismatch and explains conditional ADR weekend counts',()=>{
  const layout=scope=>renderToStaticMarkup(runtime.jsx(LayoutScope,{scope,plan}))
  assert.ok(layout(itc).includes('assigned survey requires Weaving'))
  const adr=layout({...itc,site:{...itc.site,kind:'turning',reference:'TMC-2'}})
  assert.ok(adr.includes('Reem Island weekend with ITC'))
  assert.ok(!adr.includes('requires Weaving'))
  assert.ok(layout(null).includes('HSR site unassigned'))
})

test('TMC paths stay inside the selected test run and named shift even on frame zero',()=>{
  const path='/api/desktop/test-runs/run-2/field/cam01'
  assert.equal(tmc.tmcUrl(path,'shift/A','jobs/J/events',{route_id:'R 2'}),
    path+'/tmc/jobs/J/events?shift_id=shift%2FA&route_id=R+2')
  assert.equal(tmc.clipUrl(path,'shift/A',{epoch:'s',seq:4,sha:'hash'},0),
    path+'/studio/s/4/frame?shift_id=shift%2FA&sha=hash&index=0')
})
test('A claimed evidence bracket must match the whole clip identity and frame range',()=>{
  const a={epoch:'epoch',seq:3,sha:'digest',session_id:'A',frames:2}
  const b={...a,seq:4}
  assert.equal(tmc.clipFor([a,b],'A',{...b,index:0}),1)
  for(const bad of [{index:2},{index:-1},{index:.5},{epoch:'new'},{sha:'bad'},{seq:20}])
    assert.equal(tmc.clipFor([a,b],'A',{...a,index:1,...bad}),-1)
  assert.equal(tmc.clipFor([a,b],'B',{...a,index:0}),-1)
})
test('Disjoint route roles constrain new pair creation and edits preserve IDs',()=>{
  assert.equal(tmc.planIssue(plan),'')
  assert.deepEqual(plan.routes,[{origin:'A',destination:'B',id:'R1',turn:'Through',blind:false}])
  assert.equal(tmc.newRoute(plan),null)
  const repaint=placePoint(plan,{target:0,points:[[.2,.2]]},[.8,.2]).plan
  assert.deepEqual(repaint.routes,plan.routes)
  assert.deepEqual(repaint.gates[0].line,[.2,.2,.8,.2])
  assert.deepEqual(plan.gates[0].line,[.1,.3,.9,.3])
  assert.deepEqual(tmc.removeGate(plan,0).routes,[])
  assert.equal(tmc.newRoute({...base,gates:[north,{...south,arm:'North'}]}).turn,'U-turn')
})
test('Four projection corners use the original camera coordinates without changing the gate plan',()=>{
  let result={drawing:{target:'projection',points:[]}}
  const quad=[[.13,.08],[.9,.07],[.99,.9],[.01,.91]]
  for(const p of quad)result=placePoint(plan,result.drawing,p)
  assert.equal(result.drawing,null)
  assert.deepEqual(result.plan.perspective,quad)
  assert.deepEqual(result.plan.gates,plan.gates)
  assert.equal(tmc.planIssue(result.plan),'')
})
test('TMC draft editors include operators and reviewers while read-only users stay read-only',()=>{
  for(const role of ['operate','review','setup']) assert.equal(tmc.canEditTmc(['view',role]),true)
  for(const permissions of [[],['view'],['view','export']]) assert.equal(tmc.canEditTmc(permissions),false)
})
test('Large layouts allow every unique gate pair and longer journeys',()=>{
  const gates=Array.from({length:13},(_,i)=>({...north,name:'G'+i,role:'both'}))
  const all={...base,gates,routes:[],max_travel_seconds:86400}
  for(let i=0;i<169;i++){
    const next=tmc.newRoute(all)
    assert.ok(next)
    all.routes.push(next)
  }
  assert.equal(tmc.planIssue(all),'')
  assert.equal(tmc.newRoute(all),null)
  const removed=all.routes.splice(120,1)[0]
  assert.deepEqual(tmc.newRoute(all),removed)
})
test('Gap jumps use one-based session frames and exact clip identities on both sides of a boundary',()=>{
  const clip={epoch:'e',seq:7,sha:'one',frames:4,offset_frames:0,session_id:'S'}
  const clips=[{...clip,session_id:'earlier',frames:80},clip,{...clip,seq:8,sha:'two',offset_frames:4}]
  const pair=(before,after,session_id='S',source=clips)=>tmc.gapAnchors(source,{
    session_id,recovery:{entry_last_frame:before,exit_first_frame:after}})
  assert.deepEqual(pair(4,5),{before:{epoch:'e',seq:7,sha:'one',index:3},after:{epoch:'e',seq:8,sha:'two',index:0}})
  assert.equal(tmc.clipFor(clips,'S',pair(1,2).before),1)
  assert.equal(pair(1,2).before.index,0)
  assert.equal(pair(1,8).after.index,3)
  for(const ids of [[1,9],[0,5],[1,2.5],[undefined,5],[6,3],[3,3],[1,2,'absent'],[4,5,'S',[...clips,clip]]])
    assert.equal(pair(...ids),undefined)
})
test('Gate time prefill requires a paired exception, a matching visible route and four ordered anchors',()=>{
  const clip={epoch:'e',seq:1,sha:'one',frames:4,offset_frames:0,session_id:'S'}
  const clips=[clip,{...clip,seq:2,sha:'two',offset_frames:4}]
  const anchor=(index,part=0)=>({...clips[part],index})
  const paired={kind:'exception',decision:'pending',reason:'possible_identity_jump_at_gate',
    session_id:'S',route_id:'R1',origin:'A',destination:'B',entry_us:0,exit_us:550000,
    entry_before_clip:anchor(0),entry_clip:anchor(1),exit_before_clip:anchor(3),exit_clip:anchor(0,1)}
  const times={entry:0,exit:550000,route:'R1'}
  const check=(changes={})=>tmc.gateTimes(clips,plan,{...paired,...changes})
  assert.deepEqual(check(),times)
  assert.deepEqual(check({reason:'fragmented_traversal'}),times)
  assert.deepEqual(check({reason:'entry_without_exit',recovery:{method:'split_track'}}),times)
  for(const change of [{entry_us:null},{exit_us:0},{entry_us:0.2},{exit_us:120000001},{route_id:'missing'},
    {origin:'B'},{decision:'accept'},{kind:'movement'},{reason:'competing_entries'},{reason:'entry_without_exit'},
    {entry_before_clip:null},{entry_clip:anchor(0)},{exit_clip:anchor(4)},{exit_before_clip:anchor(0)},
    {exit_clip:{...anchor(0,1),sha:'stale'}},{session_id:'other'}])assert.equal(check(change),undefined)
  assert.equal(tmc.gateTimes(clips,{...plan,routes:[{...plan.routes[0],blind:true}]},paired),undefined)
})
test('Invalid imports and ambiguous plans cannot be submitted',()=>{
  const r=plan.routes[0]
  for (const change of [
    {routes:[]},{routes:[r,{...r,id:'R2'}]},{routes:[{...r,origin:'B'}]},{routes:[{...r,turn:''}]},
    {gates:[north,{...south,line:[.1,1.2,.7,.4]}]},{clock_offset_ms:NaN},{max_travel_seconds:86401},
    {kind:'count'},{gates:[null,{}]},{perspective:[null,null,null,null]},
  ])assert.ok(tmc.planIssue({...plan,...change}))
})
test('Independent observation import rejects unordered and fractional session microseconds',()=>{
  const row={route_id:'R1',session_id:'s',entry_us:0,exit_us:300000,vehicle_class:'UNKNOWN'}
  assert.deepEqual(tmc.referenceRows(JSON.stringify([row])),[row])
  assert.deepEqual(tmc.referenceRows('[]'),[])
  for(const changes of [{entry_us:-1},{entry_us:1.1},{exit_us:0},{route_id:' '},{session_id:''}])
    assert.throws(()=>tmc.referenceRows(JSON.stringify([{...row,...changes}])))
  assert.throws(()=>tmc.referenceRows(JSON.stringify([{...row,extra:true}])),/five fields/)
})
test('Independent validation keeps the full 100,000 journeys and checks the raw file before reading',async()=>{
  const row={route_id:'R1',session_id:'s',entry_us:0,exit_us:300000,vehicle_class:'UNKNOWN'}
  const text='['+(JSON.stringify(row)+',').repeat(99999)+JSON.stringify({...row,route_id:'R2'})+']'
  assert.ok(Buffer.byteLength(text)>4*1024*1024)
  const payload=await tmc.observerReference({size:Buffer.byteLength(text),text:async()=>text},250,4)
  assert.equal(payload.reference.length,100000)
  assert.equal(payload.reference.at(-1).route_id,'R2')
  assert.equal(payload.tolerance_ms,250)
  assert.equal(payload.fully_reviewed,true)
  assert.throws(()=>tmc.referenceRows('['+'null,'.repeat(100000)+'null]'),/100,000/)
  await assert.rejects(tmc.observerReference({size:64*1024*1024+1,text:()=>assert.fail('oversized file read')},250,4),/64 MiB/)
  assert.deepEqual((await tmc.observerReference({size:64*1024*1024,text:async()=>'\uFEFF []'},250,4)).reference,[])
})
test('Observer upload counts UTF-8 bytes including confirmation, tolerance and revision',async()=>{
  const limit=32*1024*1024
  const row={route_id:'R1',session_id:'',entry_us:0,exit_us:1,vehicle_class:'CAR'}
  const overhead=Buffer.byteLength(JSON.stringify({reference:[row],tolerance_ms:250,fully_reviewed:true,revision:4}))
  row.session_id='é'.repeat(Math.ceil((limit-overhead+1)/2))
  const body=JSON.stringify([row])
  assert.ok(Buffer.byteLength(body)<limit)
  await assert.rejects(tmc.observerReference({size:Buffer.byteLength(body),text:async()=>body},250,4),/32 MiB/)
})
test('A reviewer must select a route, enter a missing time, and provide evidence before accepting an exception',()=>{
  const state=[]
  let i
  const modules={'./tmc':tmc,'react/jsx-runtime':runtime,'./desktopOverlay':{reviewGuidance:()=>'',needsReference:()=>false},
    react:{useState(v){const j=i++;if(j>=state.length)state.push(v);return [state[j],x=>state[j]=x]}}}
  const component=compile('TmcDecision.tsx',modules).default
  const item={id:'k',kind:'exception',session_id:'s',entry_us:1600,vehicle_class:'CAR',decision:'pending'}
  let saved
  function view() {
    i=0
    return component({job:{status:'review',plan},source:{classes:['CAR']},item,editable:true,update:value=>saved=value})
  }
  function find(node,pred) {
    if (Array.isArray(node)) return node.map(n=>find(n,pred)).find(Boolean)
    if (!node?.props) return
    return pred(node) ? node.props : find(node.props.children,pred)
  }
  const accept=()=>find(view(),n=>n.type==='button'&&n.props.children==='Accept')
  assert.equal(accept().disabled,true)
  find(view(),n=>n.type==='select').onChange({target:{value:'R1'}})
  find(view(),n=>n.type==='input'&&n.props.value==='').onChange({target:{value:'1600'}})
  find(view(),n=>n.type==='input'&&n.props.value==='').onChange({target:{value:'200000'}})
  assert.equal(accept().disabled,true)
  find(view(),n=>n.type==='textarea').onChange({target:{value:'       Matched both gates  '}})
  assert.equal(accept().disabled,false)
  accept().onClick()
  assert.deepEqual(saved,{event_id:'k',decision:'accept',entry_us:1600,exit_us:200000,route_id:'R1',vehicle_class:'CAR',note:'Matched both gates'})
})
test('Weaving lane splits preserve direction, existing route rules and independent branch IDs',()=>{
  const initial={...plan,kind:'weaving',clock_verified:true,
    routes:plan.routes.map(r=>({...r,blind:true}))}
  const step=placePoint(initial,{target:{split:0},points:[]},[.4,.299])
  assert.equal(step.plan.gates.length,3)
  assert.equal(step.plan.gates[2].enter_direction,north.enter_direction)
  assert.ok(step.plan.gates[0].line[2]<step.plan.gates[2].line[0])
  assert.equal(step.plan.gates[2].line[1],.3)
  assert.equal(step.plan.clock_verified,false)
  assert.deepEqual(initial.gates[0].line,[.1,.3,.9,.3])
  const {plan:next}=placePoint(step.plan,{target:{split:1},points:[]},[.5,.7])
  assert.equal(tmc.planIssue(next),'')
  assert.equal(next.routes.length,4)
  assert.equal(new Set(next.gates.map(g=>g.arm)).size,4)
  assert.ok(next.routes.every(r=>r.blind))
  assert.equal(next.gates[3].enter_direction,south.enter_direction)
  for (const pt of [[.89,.7],[.45,.88]]) {
    const invalid=placePoint(initial,{target:{split:1},points:[]},pt)
    assert.ok(invalid.error)
    assert.ok(invalid.drawing)
    assert.equal(invalid.plan,undefined)
  }
  assert.ok(placePoint(plan,{target:{split:1},points:[]},[.55,.7]).error)
})
