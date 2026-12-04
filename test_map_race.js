// node test_map_race.js: check that late map responses cannot overwrite the latest selection.
const assert =require('node:assert/strict')
const fs =require('node:fs')
const vm =require('node:vm')

const pending =[]
const images =[]
const mapBody ={
    innerHTML:'empty', image:null, appendCount:0,
    appendChild(img){ this.image=img; this.appendCount++ }
}
const nodes ={
    userInput:{addEventListener(){},focus(){}},
    chatBox:{querySelector(){return null},innerHTML:'',appendChild(){},scrollTop:0},
    sendBtn:{},mapBody,mapHint:{textContent:''},
    mapLegend:{style:{},replaceChildren(){},appendChild(){}},
    sessionList:{innerHTML:'',appendChild(){}}
}
const sandbox ={
    document:{getElementById(id){return nodes[id]},createElement(){return {style:{},appendChild(){}}},
              createTextNode(text){return {textContent:text}}},
    fetch(url, options){
        if(url==='/sessions') return Promise.resolve({json:()=>Promise.resolve([])})
        return new Promise(resolve=>pending.push({url,options,resolve}))
    },
    AbortController, console,
    URL:{createObjectURL(blob){return 'blob:'+blob.name},revokeObjectURL(){}},
    Image:class {set src(value){this.source=value;images.push(this)}get src(){return this.source}}
}
const context =vm.createContext(sandbox)
vm.runInContext(fs.readFileSync('static/js/app.js','utf8'),context)
const loadMap =vm.runInContext('loadMap',context)
const resetMap =vm.runInContext('resetMap',context)
const response =name=>({ok:true,headers:{get:()=> 'image/png'},blob:()=>Promise.resolve({name})})
const flush =async()=>{for(let i=0;i<10;i++) await Promise.resolve()}

async function run(){
    loadMap('old-fetch')
    loadMap('new-fetch')
    assert.equal(pending[0].options.signal.aborted,true)
    pending[1].resolve(response('new-fetch'))
    await flush()
    images.at(-1).onload()
    pending[0].resolve(response('old-fetch'))  // Even a response that ignores abort is stale.
    await flush()
    assert.equal(mapBody.image.src,'blob:new-fetch')

    loadMap('old-decode')
    pending[2].resolve(response('old-decode'))
    await flush()
    const oldImage =images.at(-1)
    loadMap('new-decode')
    pending[3].resolve(response('new-decode'))
    await flush()
    images.at(-1).onload()
    oldImage.onload()  // An older image may finish decoding after the new image.
    assert.equal(mapBody.image.src,'blob:new-decode')

    loadMap('reset-pending')
    pending[4].resolve(response('reset-pending'))
    await flush()
    const beforeReset =mapBody.appendCount
    const resetImage =images.at(-1)
    resetMap()
    resetImage.onload()
    assert.equal(mapBody.appendCount,beforeReset)
    assert.equal(mapBody.innerHTML,'empty')
    console.log('Map race checks passed')
}
async function runMore(){
    // Multiple route segments must reach the map endpoint together.
    const renderMap =vm.runInContext('renderMap',context)
    renderMap([
        {polyline:'118,24;118.01,24'},
        {polyline:'118.01,24;118.02,24'}
    ])
    assert.equal(nodes.mapHint.textContent,'· 2 段')
    assert.equal(nodes.mapLegend.style.display,'flex')
    assert.ok(pending.at(-1).url.includes(encodeURIComponent('|')))
    // Two asynchronous session loads: late old response cannot override the new view.
    const sessions=[]
    sandbox.fetch =function(url){
        if(url==='/sessions') return Promise.resolve({json:()=>Promise.resolve([])})
        return new Promise(resolve=>sessions.push({url,resolve}))
    }
    vm.runInContext('renderMessages=function(){}',context)
    const openSession =vm.runInContext('openSession',context)
    const old =openSession('old')
    const latest =openSession('latest')
    sessions[1].resolve({json:()=>Promise.resolve({messages:[]})})
    await latest
    sessions[0].resolve({json:()=>Promise.resolve({messages:[]})})
    await old
    assert.equal(vm.runInContext('currentId',context),'latest')
    const shown=[]
    sandbox.shown=shown
    const requests=[]
    sandbox.fetch =function(url){
        if(url==='/sessions') return Promise.resolve({json:()=>Promise.resolve([])})
        return new Promise(resolve=>requests.push({url,resolve}))
    }
    vm.runInContext('addMessage=function(text,role){ shown.push({text,role});return {remove:function(){}} };addTyping=function(){return {remove:function(){}}}',context)
    nodes.userInput.value='旧行程'
    const send =vm.runInContext('sendMessage',context)()
    const switchView =openSession('newer')
    requests.find(r=>r.url==='/sessions/newer').resolve({json:()=>Promise.resolve({messages:[]})})
    await switchView
    requests.find(r=>r.url==='/chat').resolve({ok:true,json:()=>Promise.resolve({reply:'旧行程结果',routes:[],places:[],session_id:'latest'})})
    await send
    assert.equal(vm.runInContext('currentId',context),'newer')
    assert.equal(shown.some(m=>m.text==='旧行程结果'),false)
    nodes.userInput.value='新行程'
    const active=vm.runInContext('sendMessage',context)()
    nodes.userInput.value='重复点击'
    await vm.runInContext('sendMessage',context)()
    assert.equal(requests.filter(r=>r.url==='/chat').length,2)
    requests.filter(r=>r.url==='/chat').at(-1).resolve({ok:true,json:()=>Promise.resolve({
        reply:'新行程结果',routes:[],places:[],session_id:'newer'
    })})
    await active
    assert.equal(shown.filter(m=>m.text==='新行程结果').length,1)
    console.log('Multi-segment and session race checks passed')
}
run().then(runMore).catch(err=>{console.error(err);process.exitCode=1})

