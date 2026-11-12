import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import ts from 'typescript'
const source=(await readFile(new URL('../src/api.ts',import.meta.url),'utf8')).replace('import.meta.env.VITE_API_URL',"({VITE_API_URL:'http://speed.test'}).VITE_API_URL")
const compiled=ts.transpileModule(source,{compilerOptions:{module:ts.ModuleKind.ESNext,target:ts.ScriptTarget.ES2022}}).outputText
const api=await import(`data:text/javascript;base64,${Buffer.from(compiled).toString('base64')}`)
globalThis.window=globalThis
const scope={camera_id:'camera/test',session_id:'session',calculation_sha256:'hash'}
const summary={sample_count:0,mean_kmh:null,p85_kmh:null,field_accepted:false,test_only:true}

test('speed summary uses explicit scope, scalar-only response and cancellation signal',async()=>{
  const original=globalThis.fetch,controller=new AbortController()
  globalThis.fetch=async(url,options)=>{
    assert.equal(url,'http://speed.test/api/cameras/camera%2Ftest/speed-measurements?session_id=session&calculation_sha256=hash&summary_only=true')
    assert.equal(options.signal.aborted,false);assert.equal(options.cache,'no-store')
    return {ok:true,json:async()=>({scope,summary})}
  }
  try{assert.deepEqual(await api.getSpeedSummary('camera/test','session','hash',controller.signal),summary)}finally{globalThis.fetch=original}
})

test('speed summary rejects different scope, acceptance claims and HTTP failures',async()=>{
  const original=globalThis.fetch,signal=new AbortController().signal
  try{
    for(const changes of [{scope:{...scope,session_id:'old'}},{summary:{...summary,field_accepted:true}},{summary:{...summary,test_only:false}}]){
      globalThis.fetch=async()=>({ok:true,json:async()=>({scope,summary,...changes})})
      await assert.rejects(api.getSpeedSummary('camera/test','session','hash',signal),/scope/)
    }
    globalThis.fetch=async()=>({ok:false,status:503,json:async()=>({})})
    await assert.rejects(api.getSpeedSummary('camera/test','session','hash',signal),/503/)
  }finally{globalThis.fetch=original}
})

test('hung summary requests time out instead of retaining statistics indefinitely',async()=>{
  const originalFetch=globalThis.fetch,originalWindow=globalThis.window
  globalThis.window={setTimeout:(callback)=>{queueMicrotask(callback);return 1},clearTimeout:()=>{}}
  globalThis.fetch=async(_url,options)=>new Promise((_resolve,reject)=>options.signal.addEventListener('abort',()=>reject(options.signal.reason),{once:true}))
  try{await assert.rejects(api.getSpeedSummary('camera/test','session','hash',new AbortController().signal),{name:'TimeoutError'})}
  finally{globalThis.fetch=originalFetch;globalThis.window=originalWindow}
})

test('changing analysis scope aborts the in-flight request',async()=>{
  const original=globalThis.fetch,controller=new AbortController()
  globalThis.fetch=async(_url,options)=>new Promise((_resolve,reject)=>options.signal.addEventListener('abort',()=>reject(options.signal.reason),{once:true}))
  try{
    const pending=api.getSpeedSummary('camera/test','session','hash',controller.signal)
    controller.abort(new DOMException('Analysis changed','AbortError'))
    await assert.rejects(pending,{name:'AbortError'})
  }finally{globalThis.fetch=original}
})
