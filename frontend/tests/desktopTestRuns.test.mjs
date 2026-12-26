import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import * as runtime from 'react/jsx-runtime'
import { renderToStaticMarkup } from 'react-dom/server'
import ts from 'typescript'

const js = ts.transpileModule(readFileSync(new URL('../src/DesktopReview.tsx',import.meta.url),'utf8'),{
  fileName:'DesktopReview.tsx',
  compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.ReactJSX},
}).outputText
const root='/api/desktop/test-runs'
const tick=()=>new Promise(resolve=>setImmediate(resolve))
function find(node,label) {
  if (Array.isArray(node)) return node.map(child=>find(child,label)).find(Boolean)
  if (!node?.props) return
  if (node.props.id===label || node.props['aria-label']===label) return node.props
  return find(node.props.children,label)
}

async function workspace(configured=false, tracks=0, next_cursor=null, shifts=1) {
  const state=[], effects=[], paths=[]
  let i=0
  const hooks={
    useState(value) {
      const k=i++
      if(k>=state.length)state.push(value)
      return [state[k],v=>{state[k]=v}]
    },
    useRef(value){return hooks.useState({current:value})[0]},
    useEffect(callback){effects.push(callback)},
  }
  const modules={'react':hooks,'react/jsx-runtime':runtime,'./ui/icons':{Icon:'svg'},
    './DesktopImports':{default:'div'},'./DesktopReview.css':{}}
  const compiled={}
  const camera=camera_id=>({camera_id,name:camera_id})
  async function fetch(url) {
    paths.push(url)
    let data
    if(url===root)data={entries:['A','B','C'].map((id,order)=>({id,order,name:id,tracks:3,crossings:2,unknown_crossings:1})),skipped:0}
    else if(url==='/api/desktop/me')data={permissions:['view']}
    else if(url==='/api/field')data={configured,cameras:configured?[camera('cam03')]:[]}
    else if(url.endsWith('/field'))data={cameras:url.includes('/C/')?[camera('cam08')]:[camera('cam01'),camera('cam05')]}
    else if(url.endsWith('/shifts'))data={items:Array.from({length:shifts},(_,i)=>({
      shift_id:i?'other':'shift',segments:1,start_utc:'2026-01-01T00:00:00Z',
    }))}
    else if(url.includes('/studio?'))data={scope:{camera_id:url.split('/').at(-2),shift_id:'shift',tracks},items:[],total:tracks,cursor:0,next_cursor}
    else throw Error(url)
    return {ok:true,json:async()=>data}
  }
  Function('exports','require','fetch',js)(compiled,k=>modules[k],fetch)
  function render(){i=0;return compiled.default({permissions:['view']})}
  render()
  let disconnect = effects[0]()
  await tick()
  return {paths,get:key=>find(render(),key),async revisit(){
    // React reconnects effects when a hidden workspace becomes visible.
    disconnect?.()
    render()
    disconnect = effects.at(-1)()
    await tick()
  },async change(key,value){
    find(render(),key).onChange({target:{value}})
    await tick()
  }}
}

test('Opening a populated field project never selects a simulation automatically',async()=>{
  const w=await workspace(true)
  assert.equal(w.get('Recording source').value,'')
  assert.match(w.paths.at(-1),/^\/api\/field\/cam03\/studio/)
})
test('Revisiting Review Studio retains the chosen source and camera without a second initial load',async()=>{
  const w=await workspace()
  await w.change('Recording source','B')
  await w.change('review-camera','cam05')
  const previous=[...w.paths]
  await w.revisit()
  assert.equal(w.get('Recording source').value,'B')
  assert.equal(w.get('review-camera').value,'cam05')
  assert.deepEqual(w.paths,previous)
})
test('Test runs switch cameras and scope media to the correct copy',async()=>{
  const w=await workspace()
  assert.equal(w.get('Recording source').value,'A')
  await w.change('review-camera','cam05')
  await w.change('Recording source','B')
  assert.equal(w.get('review-camera').value,'cam05')
  assert.ok(w.paths.at(-1).startsWith(root+'/B/field/cam05/studio?'))
  await w.change('Recording source','C')
  assert.equal(w.get('review-camera').value,'cam08')
  assert.ok(w.paths.at(-1).startsWith(root+'/C/field/cam08/studio?'))
  await w.change('Recording source','')
  assert.equal(w.get('Recording source').value,'')
  assert.equal(w.get('review-camera'), undefined)
  assert.equal(w.get('review-shift'), undefined)
  assert.equal(w.get('review-filter'), undefined)
  assert.ok(w.paths.includes('/api/field'))
})

test('An empty shift hides the filter and a single page hides the pager',async()=>{
  const empty = await workspace(true)
  assert.equal(empty.get('review-filter'),undefined)
  const single = await workspace(true,1)
  assert.equal(single.get('review-shift'),undefined)
  const choices = await workspace(true,1,null,2)
  assert.equal(choices.get('review-shift').value,'shift')
  assert.ok(single.get('review-filter'))
  assert.equal(single.get('Next page'),undefined)
  assert.equal(single.get('Previous page'),undefined)
  const many = await workspace(true,13,12)
  assert.equal(many.get('Next page').disabled,false)
  assert.equal(many.get('Previous page').disabled,true)
})

test('Decisions retain unknowns, explain conflicts and require evidence and review access',()=>{
  const state=[], saved=[]
  let i=0
  const hooks={
    useRef:()=>({current:null}),
    useState(initial) {
      const key=i++
      if(key>=state.length) state.push(initial)
      return [state[key],value=>{state[key]=value}]
    },
  }
  const overlay = {}
  const source = ts.transpileModule(readFileSync(new URL('../src/desktopOverlay.ts',import.meta.url),'utf8'),{
    compilerOptions:{target:ts.ScriptTarget.ES2022,module:ts.ModuleKind.CommonJS},
  }).outputText
  Function('exports',source)(overlay)
  const modules={'react':hooks,'react/jsx-runtime':runtime,'./desktopOverlay':overlay}
  const Decision=Function('exports','require',js+'\nreturn Decision')({},k=>modules[k])
  const item={session_id:'s1',track_id:3,automatic:'UNKNOWN',manual:null,eligible:1,frame:{box:[1,2,3,4]},
    revisions:[],revision:0,conflict:1,reason:'weak_match',support:2,repeat_crossing:1}
  const user={permissions:['review'],reviewer:'Operator'}
  function render(changes={}) {
    i=0
    return Decision({item,user,base:'/api/field/cam01',shift:'test',busy:false,blocked:false,
      save:label=>saved.push(label),...changes})
  }
  const view=render()
  const html=renderToStaticMarkup(view)
  assert.match(html,/Conflicting evidence/)
  assert.match(html,/Repeat crossing/)
  assert.doesNotMatch(html,/Reviewed class|Current class|Movements/)
  for(const label of ['LV','MV','HV','MC','3W','CAR','VAN','BUS','RIGID2','RIGID3','ARTIC3PLUS','OTHER','UNKNOWN']) assert.ok(html.includes('value="'+label+'"'),label)
  assert.match(html,/Three-wheeler/)
  assert.equal(find(view,'review-save').disabled,true)
  find(view,'review-label').onChange({target:{value:'UNKNOWN'}})
  assert.equal(find(render(),'review-save').disabled,true)
  find(view,'Enlarge evidence').children[0].props.onLoad()
  const ready=render()
  assert.ok(ready.props['data-workspace-draft'])
  assert.equal(find(ready,'review-save').disabled,false)
  find(ready,'review-save').onClick()
  assert.deepEqual(saved,['UNKNOWN'])
  find(ready,'review-label').onChange({target:{value:'VAN'}})
  assert.equal(find(render(),'review-save').disabled,true)
  find(render(),'review-reference').onChange({target:{value:'  field-log-9  '}})
  const van = render({save:(label,evidence)=>saved.push([label,evidence])})
  assert.equal(find(van,'review-save').disabled,false)
  find(van,'review-save').onClick()
  assert.deepEqual(saved.at(-1),['VAN','field-log-9'])
  find(van,'review-label').onChange({target:{value:'OTHER'}})
  assert.equal(find(render(),'review-reference').value,'')
  assert.equal(find(render(),'review-save').disabled,true)
  find(render(),'review-label').onChange({target:{value:'3W'}})
  assert.equal(find(render(),'review-save').disabled,false)
  assert.equal(find(render({blocked:true}),'review-save').disabled,true)
  assert.equal(find(render({user:{permissions:['view']}}),'review-save'),undefined)
  const edited=renderToStaticMarkup(render({item:{...item,manual:'3W',revision:1,itc_class:'UNKNOWN',
    itc_auto:'UNKNOWN',native_votes:'{"Truck":2}',revisions:[{revision:1,label:'3W',reviewer:'Operator',
    saved:'2026-12-01T00:00:00Z',reviewer_evidence:'reference-1'}]}}))
  assert.match(edited,/reference-1/)
  assert.match(edited,/Truck · 2 views/)
  assert.match(edited,/Reviewed class/)
  assert.match(edited,/Automatic class/)
})
