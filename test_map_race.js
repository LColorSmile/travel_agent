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
    const restoreHistory=vm.runInContext('renderMessages',context)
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
    const route={origin:'A',destination:'B',polyline:'118,24;118.01,24'}
    sandbox.route=route
    vm.runInContext("currentPlanId='old';currentRoutes=[route];renderMap(currentRoutes)",context)
    const stale=requests.at(-1)
    nodes.userInput.value='修改为一站'
    const change=vm.runInContext('sendMessage',context)()
    requests.at(-1).resolve({ok:true,json:()=>Promise.resolve({
        reply:'未完成',days:[],routes:[],places:[],is_plan:true,plan_id:'next',session_id:'newer'
    })})
    await change
    const imageCount=images.length
    stale.resolve(response('old-plan'))
    await flush()
    assert.equal(images.length,imageCount)
    assert.equal(mapBody.innerHTML,'empty')
    assert.equal(vm.runInContext("lastMapUrl==='' && currentRoutes.length===0",context),true)
    const cards=[]
    nodes.chatBox.appendChild=element=>cards.push(element)
    const oldPlan={role:'bot',routes:[route],plan_id:'old',is_plan:true}
    const count=requests.length
    restoreHistory([oldPlan,{role:'bot',routes:[],is_plan:true,plan_id:'next'}])
    assert.equal(requests.length,count)
    assert.equal(mapBody.innerHTML,'empty')
    restoreHistory([oldPlan,{role:'bot',routes:[],is_plan:false,plan_id:'weather'}])
    assert.ok(requests.at(-1).url.includes('plan_id=old'))
    vm.runInContext("currentPlanId='later'",context)
    cards.find(x=>x.className==='route-card').onclick()
    assert.ok(requests.at(-1).url.includes('plan_id=old'))
    console.log('Empty plan, history and route ownership checks passed')
}
async function checkBudget(){
    const payload=vm.runInContext('budgetPayload',context)
    const data=payload({total:'1200',lodging:'400',food:'300',transport:'100',certainty:'估算'})
    assert.equal(data.budget_yuan,1200)
    assert.equal(data.expenses.reduce((sum,e)=>sum+e.unit_price,0),800)
    assert.ok(data.expenses.every(e=>e.unit==='整趟' && e.certainty==='估算'))
    assert.equal(payload({total:'0',food:'0'}).expenses[0].unit_price,0)
    assert.equal(payload({total:'0'}).budget_yuan,0)
    assert.equal(Object.keys(payload({total:'',lodging:''})).length,0)

    const render=vm.runInContext('renderBotText',context)
    const html=render('### 第 1 天：部分完成\n- 古城（POI ID：A）；评分 0.9\n- 未完成原因：时间不足\n### 已查询候选地点\n- 公园（POI ID：B）\n### 整趟预算核对\n- 费用待确认')
    const [visible,folded]=html.split('<details')
    assert.ok(visible.includes('古城') && visible.includes('时间不足') && visible.includes('费用待确认'))
    assert.ok(!visible.includes('POI ID') && !visible.includes('公园'))
    assert.ok(folded.includes('公园') && folded.includes('POI ID：A'))

    let edit,warning='',submitted
    const total={value:'',setCustomValidity(msg){warning=msg},reportValidity(){}}
    const form={elements:{total},addEventListener(event,fn){edit=fn},
        checkValidity(){return !warning},reset(){total.value=''}}
    const fields={}
    const ui={...nodes,budgetPanel:{},budgetHint:{},budgetFields:fields,budgetForm:form,
              userInput:{...nodes.userInput,value:'泉州两日游'}}
    const test=vm.createContext({...sandbox,document:{...sandbox.document,getElementById:id=>ui[id]},
        FormData:class {constructor(){return Object.entries({total:total.value,food:'300',certainty:'估算'})}},
        async fetch(url,options){
            if(url==='/sessions') return {json:async()=>[]}
            submitted=JSON.parse(options.body)
            return {ok:true,json:async()=>({reply:'完成'})}
        }})
    vm.runInContext(fs.readFileSync('static/js/app.js','utf8'),test)
    vm.runInContext('addTyping=()=>({remove(){}});addMessage=()=>{};addTime=()=>{}',test)
    const send=vm.runInContext('sendMessage',test)
    await send()
    assert.match(warning,/总预算/)
    assert.equal(submitted,undefined)
    total.value='1200'
    edit()
    assert.equal(warning,'')
    await send()
    assert.equal(submitted.budget_yuan,1200)
    assert.equal(submitted.expenses[0].unit_price,300)
    assert.equal(total.value,'')
    assert.equal(fields.disabled,false)
    console.log('Budget validation, submission and folded details checks passed')
}
run().then(runMore).then(checkBudget).catch(err=>{console.error(err);process.exitCode=1})
