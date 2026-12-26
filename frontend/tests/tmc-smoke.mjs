// After a production frontend build, run node frontend/tests/tmc-smoke.mjs from the repository root.
// Uses the project's local Playwright and MP4 test fixture. No server or field data is needed.
import {chromium} from '../../.toolchain/browser-check/node_modules/playwright-core/index.mjs'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'

const browser = await chromium.launch({channel:'msedge',headless:true})
const page = await browser.newPage({viewport:{width:1320,height:865}})
page.setDefaultTimeout(5000)
const errors=[], seen=[], writes=[]
const ui = process.env.TMC_UI_DIR || 'frontend/dist'
const fixture=fs.readFileSync('.toolchain/browser-check/studio-smoke.mp4')
const source='2026-01-07T03:00:00Z'
const clips=[0,1,2,3].map(seq=>({
  seq,epoch:'episode',sha:'sha'+seq,started:source,frames:2,duration:.2,session_id:'session',start_us:seq*200000,offset_frames:seq*2,
}))
const anchor=(i,frame)=>({...clips[i],index:frame,seek:frame/10})
const event={id:'event',session_id:'session',track_id:7,ordinal:1,kind:'movement',route_id:'R1',
  entry_clip:anchor(1,0),exit_clip:anchor(3,0),entry_before_clip:anchor(0,1),exit_before_clip:anchor(2,1),
  entry_us:150000,exit_us:550000,origin:'North',destination:'South',vehicle_class:'CAR',
  recovered:'entry',class_proposal:'CAR',field_vehicle_class:'UNKNOWN',class_method:'uvh_passenger_consensus_v1',
  class_support:10,class_views:11,class_native_votes:'{"Sedan":10,"Two-wheeler":1}',
  decision:'pending',note:'',path:[[.5,.2],[.5,.7]],unstable:false}
const summary={counts:[{route_id:'R1',origin:'North',destination:'South',turn:'Through',total:1,classes:{CAR:1},approach:'North',departure:'South',blind:false}],
  total:1,pending:1,unknown:0,rejected:0,exceptions:0,coverage:'unverified',warnings:['Clock unverified.'],quarters:[],hours:[],peaks:[]}
const scope={project_id:'fixture',site:{id:'F09-TMC-1',reference:'TMC-7',area:'E311 at E75',section:'1B3',
  easting:298924.02,northing:2750350.43,kind:'weaving'},dates:['2026-01-06','2026-01-07']}
const itc={...scope,status:'held',expected_quarters:72,covered_quarters:0,eligible_starts:[],mapping:{CAR:'Car'},
  checks:[{key:'clock',label:'Recording clock',ok:false,detail:'Check the date and time before handover.'}]}
const proposal={...event,id:'candidate',kind:'exception',vehicle_class:'UNKNOWN',reason:'entry_without_exit',
  recovery:{method:'split_track',entry_track_id:7,exit_track_id:18,exit_ordinal:1,gap_us:180000,entry_class:'UNKNOWN',exit_class:'CAR',
    entry_last_frame:4,exit_first_frame:5}}
const job={job_id:'job1',created:source,revision:0,progress:45,status:'running',summary:null,quality:{recovered_entry:1,class_proposals:1,recovery_candidates:1},itc,
  context:{session_starts:{session:source},session_durations_us:{session:800000},clock_verified:false},sensitivity:true}
const jobs={job1:job}
const mock={classes:['CAR','UNKNOWN'],jobs:[],plan:null,source_id:'fixture',clips,continuous:true,itc:scope}
const answer=(route,data)=>route.fulfill({json:data})
let polls=0
page.on('pageerror',e=>errors.push(e.message))
page.on('dialog',d=>d.accept())
await page.route('**/*',async route=>{
  const req=route.request(),url=new URL(req.url()),file=url.pathname
  if(url.origin!=='http://127.0.0.1:8383')return route.abort()
  if(file==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync(path.join(ui,'index.html'),'utf8')
    .replace('<head>','<head><meta name="al-ain-desktop" content="1">')})
  if(file.startsWith('/assets/'))return route.fulfill({path:path.join(ui,'assets',path.basename(file))})
  if(file==='/api/desktop/me')return answer(route,{permissions:['setup','review','view','export'],reviewer:'Reviewer'})
  if(file==='/api/desktop/test-runs'||file==='/api/desktop/imports')return answer(route,{entries:[],skipped:0})
  if(file==='/api/field')return answer(route,{hsr_project:true,cameras:[{camera_id:'cam01',name:'Junction 01'}]})
  if(file.startsWith('/api/field/hsr/tmc')){
    if(file.endsWith('/package')){
      assert.equal(url.searchParams.get('selection'),'0,2')
      return url.searchParams.get('media')==='true'
        ? route.fulfill({contentType:'application/zip',body:Buffer.from('PK-stream-test')})
        : route.fulfill({status:409,json:{detail:'The selected draft changed.'}})
    }
    const checked=file.endsWith('/check')
    if(checked)assert.equal(url.searchParams.get('selection'),'0,2')
    const baseline={status:'held',complete:checked?24:0,expected:576,blockers:['Missing shifts'],issues:[],field_evidence_gaps:['Site 3'],
      sites:Array.from({length:8},(_,i)=>({id:'Site '+(i+1),reference:'TMC-'+(i+1),kind:i<6?'turning':'weaving',
        camera:'cam0'+(i+1),first_gap:'2026-01-06T06:00:00+04:00',expected:72,complete:checked&&i===0?24:0,
        missing:checked&&i===0?48:72,duplicate:0,held:0,issue:''}))}
    return answer(route,checked?baseline:{name:'Campaign test',project_id:'SYNTHETIC',snapshot:'d'.repeat(64),
      days:['2026-01-06','2026-01-07'],extra:[],baseline,jobs:[0,1,1].map((shift,i)=>({
        job_id:'job'+i,shift,camera:'cam01',site:'Site 1',start:source,end:source,clips:4,revision:i+1}))})
  }
  if(file.endsWith('/shifts'))return answer(route,{items:[{shift_id:'shift/1',segments:4,incomplete:0,start_utc:source}]})
  if(url.searchParams.get('shift_id')!=='shift/1')errors.push('Shift missing on '+file)
  if(file.endsWith('/studio'))return answer(route,{scope:{shift_id:'shift/1',camera_id:'cam01',tracks:0},items:[]})
  const part=file.match(/studio\/episode\/(\d)(.*)$/)
  if(part){
    const c=clips[+part[1]]
    if(url.searchParams.get('sha')!==c.sha)errors.push('Digest missing on '+file)
    if(part[2]==='/frame'){
      seen.push([c.seq,+url.searchParams.get('index')])
      return route.fulfill({contentType:'image/svg+xml',body:'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 800 450"><rect width="800" height="450" fill="#41617b"/></svg>'})
    }
    if(part[2]==='/overlay'){
      const track_id=c.seq<2?7:18
      return answer(route,{...c,camera:'cam01',source:'recorded',mode:'full',pts_us:[0,100000],
        tracks:[{track_id,automatic:'CAR',manual:null}],
        frames:[0,1].map(index=>({index,boxes:[[track_id,.42,.42,.48,.50]]}))})
    }
    return route.fulfill({contentType:'video/mp4',body:fixture})
  }
  if(file.endsWith('/tmc/source'))return answer(route,mock)
  if(file.endsWith('/tmc/suggest'))return answer(route,{session_id:'session',suggestions:[
    {name:'North',arm:'North',enter_direction:'negative_to_positive',line:[.1,.3,.9,.3],role:'entry'},
    {name:'South',arm:'South',enter_direction:'positive_to_negative',line:[.1,.7,.9,.7],role:'exit'},
  ]})
  if(file.endsWith('/jobs')){
    const {plan,request_id}=req.postDataJSON()
    if(request_id){
      jobs.job3={...job,plan,job_id:'job3',status:'failed',revision:0,summary:null,error:'Worker interrupted'}
      return answer(route,jobs.job3)
    }
    job.plan=plan
    return answer(route,job)
  }
  if(file.endsWith('/jobs/job1')){
    if(++polls===2)Object.assign(job,{status:'review',summary,progress:100})
    return answer(route,job)
  }
  const active=jobs[file.match(/\/jobs\/(job\d+)/)?.[1]]
  if(active && file.endsWith('/'+active.job_id))return answer(route,active)
  if(file.endsWith('/events'))return answer(route,{
    items:[url.searchParams.get('filter')==='recovery'?proposal:event],total:1,next_cursor:null,revision:active.revision})
  if(file.endsWith('/export'))return route.fulfill({
    contentType:'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',body:'fake worksheet',
    headers:{'Content-Disposition':'attachment; filename="TMC-cam01-report.xlsx"'},
  })
  if(file.endsWith('/ledger'))return route.fulfill({json:{events:[event]}})
  if(req.method()==='POST'){
    const data=req.postDataJSON()
    writes.push(data)
    if(file.endsWith('/reopen')){
      jobs.job2={...job,job_id:'job2',status:'review',revision:job.revision+1,validation:null,
        context:{...job.context,reopened_from:{job_id:job.job_id,revision:job.revision}}}
      return answer(route,{job_id:'job2',revision:jobs.job2.revision,status:'review'})
    }
    if(file.endsWith('/retry')){
      Object.assign(active,{status:'running',error:null,queued:true})
      return answer(route,{job_id:active.job_id,revision:active.revision,status:'running'})
    }
    if(file.endsWith('/decisions'))Object.assign(data.event_id===proposal.id?proposal:event,data,{reviewer:'Reviewer'})
    else if(file.endsWith('/manual')){summary.total++;summary.unknown++}
    else if(file.endsWith('/validate'))job.validation={matched:1,missed:0,extra:0,precision:1,recall:1,routes:[],wape:0}
    else if(file.endsWith('/freeze'))job.status='frozen'
    else errors.push(file)
    return answer(route,{revision:++active.revision})
  }
  errors.push(file)
  return route.abort()
})
const button=name=>page.getByRole('button',{name,exact:true})
const screenshot=async name=>{
  if(process.env.TMC_SCREENSHOTS)await page.screenshot({path:path.join(process.env.TMC_SCREENSHOTS,name+'.png'),fullPage:true})
}
try{
  await page.goto('http://127.0.0.1:8383/?workspace=review')
  await button('TMC campaign').click()
  const panel=page.getByRole('dialog',{name:'TMC campaign'})
  await panel.getByText('0 / 576').waitFor()
  await button('Select unambiguous shifts').click()
  assert.equal(await panel.getByRole('link').count(),0)
  const options=panel.locator('.tc-choices input')
  assert.equal(await options.nth(0).isChecked(),true)
  assert.equal(await options.nth(1).isChecked(),false)
  await options.nth(1).check()
  await options.nth(2).check()
  assert.equal(await options.nth(1).isChecked(),false)
  await button('Check selected').click()
  await panel.getByText('24 / 576').waitFor()
  const download=panel.getByRole('link',{name:'Download campaign ZIP'})
  assert.match(await download.getAttribute('href'),/selection=0,2&media=false/)
  await download.click()
  await panel.getByText('The selected draft changed.').waitFor()
  await panel.getByLabel('Include original videos').check()
  await page.evaluate(() => {
    window.showSaveFilePicker = async () => ({
      createWritable:async () => new WritableStream({write(data){window.receivedBytes=(window.receivedBytes||0)+data.length}}),
    })
  })
  await button('Stream large ZIP to disk').click()
  await page.waitForFunction(() => window.receivedBytes===14)
  assert.match(await download.getAttribute('href'),/selection=0,2&media=true/)
  await screenshot('campaign')
  await button('Clear').click()
  await panel.getByText('0 / 576').waitFor()
  await panel.getByRole('button',{name:'Close',exact:true}).click()
  await button('Recount saved tracks').click()
  assert.equal(await page.getByLabel('Study type').inputValue(),'weaving')
  await button('Suggest gates').click()
  await button('Add all').click()
  await button('Add route').click()
  await button('Redraw North').click()
  const svg=page.locator('.tmc-overlay')
  await svg.waitFor()
  // Leave letterboxing out of the gate coordinates even in a compact player.
  for(const x of [.25,.75]){
    const position=await svg.evaluate((el,x)=>{
      const rect=el.getBoundingClientRect(),box=el.viewBox.baseVal
      const p=new DOMPoint(box.width*x,box.height*.4).matrixTransform(el.getScreenCTM())
      return {x:p.x-rect.left,y:p.y-rect.top}
    },x)
    await svg.click({position})
  }
  await screenshot('layout')
  await button('Run recount').click()
  await button('Entry after').waitFor()
  assert.ok(polls>=2)
  assert.equal(job.plan.routes[0].destination,'South')
  assert.notDeepEqual(job.plan.gates[0].line,[.1,.3,.9,.3])
  const original=page.getByRole('region',{name:'Original recount'})
  await original.getByText('Recovered entry').waitFor()
  await original.getByText('Field class · UNKNOWN').waitFor()
  await original.getByText('10 of 11 views',{exact:false}).waitFor()
  await original.getByText('Classification evidence').click()
  await original.getByText('Sedan × 10',{exact:false}).waitFor()
  await screenshot('classification')
  await original.getByText('Classification evidence').click()
  for(const [label,seq,index] of [['Entry before',0,1],['Entry after',1,0],['Exit before',2,1],['Exit after',3,0]]){
    await button(label).click()
    await page.locator('.dr-screen img[src*="/episode/'+seq+'/frame"]').waitFor()
    await page.waitForFunction(()=>document.querySelector('.dr-screen img')?.naturalWidth>0)
    assert.ok(seen.some(([a,b])=>a===seq&&b===index))
  }
  await screenshot('review')
  assert.equal(await button('Accept').isDisabled(),true)
  await page.locator('.tmc-decision textarea').fill('Both crossings visible')
  await button('Accept').click()
  await page.getByText('Decision saved',{exact:false}).waitFor()
  assert.equal(writes[0].decision,'accept')
  assert.equal(writes[0].revision,0)
  await button('Add missed journey').click()
  assert.equal(await button('Save missed journey').isDisabled(),true)
  await page.locator('.tmc-decision').getByLabel('Route').selectOption('R1')
  await page.locator('.tmc-decision').getByLabel('Entry').fill('600000')
  await page.locator('.tmc-decision').getByLabel('Exit').fill('790000')
  await page.locator('.tmc-decision textarea').fill('Clear untracked journey')
  await button('Save missed journey').click()
  await page.getByText('Missed journey saved',{exact:false}).waitFor()
  assert.equal(writes[1].revision,1)
  assert.equal(writes[1].session_id,'session')
  assert.equal(writes[1].entry_us,600000)
  assert.ok(!('event_id' in writes[1]))
  for(const [name,filter] of [['1 recovered crossing','recovered'],['1 class proposal','proposed']]){
    await button('Reports').click()
    const request=page.waitForRequest(req=>req.url().includes('/events?') && new URL(req.url()).searchParams.get('filter')===filter)
    await button(name).click()
    await request
    assert.equal(await page.getByLabel('Event filter').inputValue(),filter)
    await original.getByText('Proposed CAR').waitFor()
  }
  await button('Reports').click()
  await button('View ITC checks').click()
  await page.getByText('Check the date and time before handover.').waitFor()
  assert.equal(await page.locator('.tmc-period span[data-covered=false]').count(),72)
  await screenshot('itc-checks')
  const unknown=page.waitForRequest(req=>req.url().includes('/events?') && new URL(req.url()).searchParams.get('filter')==='unknown')
  await button('Review 1 unclassified movement').click()
  await unknown
  assert.equal(await page.getByLabel('Event filter').inputValue(),'unknown')
  await button('Reports').click()
  await page.locator('.tmc-reports input[type=file]').setInputFiles({name:'ref.json',mimeType:'application/json',buffer:Buffer.from(JSON.stringify([
    {entry_us:150000,exit_us:550000,session_id:'session',vehicle_class:'CAR',route_id:'R1'},
  ]).padStart(4*1024*1024+1))})
  await page.locator('.tmc-reports input[type=number]').fill('250')
  assert.equal(await button('Compare journeys').isDisabled(),true)
  await page.locator('.tmc-reports input[type=checkbox]').check()
  await button('Compare journeys').click()
  await page.getByText('100.0% precision').waitFor()
  assert.equal(writes[2].fully_reviewed,true)
  assert.equal(writes[2].revision,2)
  await button('Freeze draft').click()
  await page.getByText('Frozen draft · Revision 4').waitFor()
  assert.equal(writes[3].revision,3)
  await screenshot('reports')
  assert.match(await page.getByText('Excel workbook').getAttribute('href'),/jobs\/job1\/export\?shift_id=shift%2F1$/)
  for(const [title,file] of [['Excel workbook','TMC-cam01-report.xlsx'],['Event ledger','TMC-job1-draft.json']]){
    const [download]=await Promise.all([page.waitForEvent('download'),page.getByText(title).click()])
    assert.equal(download.suggestedFilename(),file)
    assert.equal(await download.failure(),null)
  }
  await page.setViewportSize({width:395,height:790})
  for(const tab of ['Reports','ITC checks','Review','Layout']){
    await button(tab).click()
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false)
  }
  await page.setViewportSize({width:1320,height:865})
  assert.equal(await page.getByLabel('New independent draft').isChecked(),true)
  await button('Reports').click()
  await button('1 recovery candidate').click()
  await page.getByText('Recovery candidate · 0.180 s gap').waitFor()
  await page.getByText('Entry #7 · UNKNOWN').waitFor()
  await page.getByText('Exit #18 (visit 1) · CAR').waitFor()
  await page.getByText('The track classes differ.',{exact:false}).waitFor()
  await screenshot('candidate')
  assert.equal(await button('Use gate times').count(),0)
  await button('Reopen for editing').click()
  await button('Use gate times').waitFor()
  assert.equal(await page.getByLabel('Saved recount').inputValue(),'job2')
  assert.equal(await page.getByLabel('Event filter').inputValue(),'recovery')
  assert.equal(writes[4].revision,4)
  assert.match(writes[4].request_id,/^[a-f0-9-]{36}$/)
  assert.equal(job.status,'frozen')
  const form=page.locator('.tmc-decision')
  assert.equal(await form.getByLabel('Entry',{exact:true}).inputValue(),'')
  for(const [name,seq,index,track] of [['Before gap',1,1,7],['After gap',2,0,18]]){
    await button(name).click()
    await page.locator('.dr-screen img[src*="/episode/'+seq+'/frame"][src*="index='+index+'"]').waitFor()
    await page.locator('.dr-track-canvas[data-selected-visible="true"][data-frame-index="'+index+'"][data-sample-track="'+track+'"]').waitFor()
    await page.getByText('Focus #'+track,{exact:true}).waitFor()
  }
  assert.equal(await form.getByLabel('Entry',{exact:true}).inputValue(),'')
  assert.equal(await form.getByLabel('Exit',{exact:true}).inputValue(),'')
  await screenshot('gap')
  await button('Exit after').click()
  await page.getByText('Focus #18').waitFor()
  await page.getByText('Session ≈ 600000 µs').waitFor()
  await page.waitForFunction(()=>document.querySelector('.dr-screen img')?.naturalWidth>0)
  await button('Use frame for exit').click()
  assert.equal(await form.getByLabel('Exit',{exact:true}).inputValue(),'600000')
  await button('Entry before').click()
  await page.getByText('Focus #7').waitFor()
  await page.getByText('Session ≈ 100000 µs').waitFor()
  await page.waitForFunction(()=>document.querySelector('.dr-screen img')?.naturalWidth>0)
  await button('Use frame for entry').click()
  assert.equal(await form.getByLabel('Entry',{exact:true}).inputValue(),'100000')
  await button('Use gate times').click()
  assert.equal(await form.getByLabel('Entry',{exact:true}).inputValue(),'150000')
  assert.equal(await form.getByLabel('Exit',{exact:true}).inputValue(),'550000')
  assert.equal(await form.getByLabel('Route').inputValue(),'R1')
  assert.equal(await button('Accept').isDisabled(),true)
  await form.getByLabel('Vehicle class').selectOption('CAR')
  await form.locator('textarea').fill('Same car at both gates. '+ 'Supporting observations. '.repeat(8))
  await screenshot('recovery')
  await button('Accept').click()
  await page.getByText('Decision saved · Revision 6').waitFor()
  assert.equal(writes[5].revision,5)
  assert.equal(writes[5].event_id,'candidate')
  assert.equal(writes[5].vehicle_class,'CAR')
  assert.ok(writes[5].note.length>160)
  assert.equal(job.revision,4)
  await button('Layout').click()
  await page.getByLabel('New independent draft').check()
  await button('Run recount').click()
  await page.getByText('Worker interrupted').waitFor()
  await button('Retry recount').click()
  await page.getByText('Recount queued',{exact:true}).waitFor()
  assert.deepEqual(writes[6],{revision:0})
  await button('Draw gate').click()
  await button('Cancel drawing').click()
  await page.getByLabel('Saved recount').selectOption('job2')
  await button('Entry after').waitFor()
  await page.getByLabel('Saved recount').selectOption('job1')
  await button('Reopen for editing').waitFor()
  await button('Layout').click()
  const gates=Array.from({length:13},(_,i)=>({...job.plan.gates[0],name:'G'+i,role:'both',line:[.1,(i+1)/14,.9,(i+1)/14]}))
  const routes=gates.flatMap((a,i)=>gates.map((b,j)=>({...job.plan.routes[0],id:'R'+(13*i+j+1),origin:a.name,destination:b.name})))
  const large={...job.plan,gates,routes,max_travel_seconds:1800}
  await page.getByLabel('Load TMC layout').setInputFiles({name:'large.json',mimeType:'application/json',buffer:Buffer.from(JSON.stringify(large))})
  await page.getByText('Permitted routes · 169').waitFor()
  assert.equal(await button('Run recount').isEnabled(),true)
  assert.equal(await button('Draw gate').isEnabled(),true)
  assert.equal(await button('Add route').isDisabled(),true)
  await button('Next routes').click()
  await page.getByLabel('R25 movement').fill('Left')
  await button('Previous routes').click()
  assert.equal(await page.getByLabel('R1 movement').inputValue(),routes[0].turn)
  await button('Next routes').click()
  assert.equal(await page.getByLabel('R25 movement').inputValue(),'Left')
  await button('Remove R25').click()
  await button('Add route').click()
  await page.getByText('169–169 of 169').waitFor()
  assert.equal(await page.getByLabel('R25 origin').inputValue(),routes[24].origin)
  assert.equal(await page.getByLabel('R25 destination').inputValue(),routes[24].destination)
  assert.deepEqual(errors,[])
  console.log('TMC smoke passed. Campaign selection, download errors, streaming, gates, evidence, decisions, HSR, observer score, responsive views, freeze, reopen, recovery, cross-clip gap frames and track focus, frame times, retry, switching queued drafts and 169 routes.')
} catch(e){
  console.error(errors,await page.locator('body').innerText())
  await screenshot('failure')
  throw e
}finally{await browser.close()}
