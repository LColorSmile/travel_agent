const userInput =document.getElementById('userInput')
const chatBox =document.getElementById('chatBox')
const sendBtn =document.getElementById('sendBtn')
const mapBody =document.getElementById('mapBody')
const mapHint =document.getElementById('mapHint')
const mapLegend =document.getElementById('mapLegend')
const sessionList =document.getElementById('sessionList')

const API_URL ="/chat"
//当前这次回答查到的所有路线，点卡片可以用它重新出图
let currentRoutes =[]
let currentPlanId =''
//当前会话 id。为空表示还没建会话，发第一条消息时后端会自动建一个
let currentId =''
let chatViewId =0  // 会话切换时废弃旧响应，包括过期的地图渲染
let pendingChatRequest =null
//先把初始的空态存下来，之后「新建对话」直接用它还原
const welcomeTpl =chatBox.querySelector('.welcome')
const mapEmptyHtml =mapBody.innerHTML

const budgetForm =document.getElementById('budgetForm')
const budgetPanel =document.getElementById('budgetPanel')
const budgetFields =document.getElementById('budgetFields')
const budgetHint =document.getElementById('budgetHint')
const expenseLabels ={lodging:'住宿',food:'餐饮',transport:'交通'}

function budgetPayload(values){
    const result ={}
    const entries =[]
    for(const [name,category] of Object.entries(expenseLabels)){
        if(!values[name]) continue
        entries.push({category,label:category+'合计',unit:'整趟',unit_price:Number(values[name]),
            certainty:values.certainty,source:'用户'})
    }
    if(entries.length) result.expenses=entries
    if(values.total) result.budget_yuan=Number(values.total)
    return result
}

function resetBudget(){
    if(!budgetForm) return
    budgetForm.reset()
    budgetForm.elements.total.setCustomValidity('')
    budgetFields.disabled=false
    budgetPanel.open=false
    budgetHint.textContent='可选 · 按整趟费用填写'
}
if(budgetForm) budgetForm.addEventListener('input',()=>{
    budgetForm.elements.total.setCustomValidity('')
    const amount=budgetForm.elements.total.value
    budgetHint.textContent=amount ? '本次总预算 '+amount+' 元' : '可选 · 按整趟费用填写'
})

async function sendMessage()
{
    if(pendingChatRequest && pendingChatRequest.view===chatViewId) return
    const text =userInput.value.trim()
    if(!text) return
    let budget={}
    if(budgetForm){
        budgetForm.elements.total.setCustomValidity('')
        if(!budgetForm.checkValidity()){
            budgetPanel.open=true
            budgetForm.reportValidity()
            return
        }
        budget=budgetPayload(Object.fromEntries(new FormData(budgetForm)))
        if(budget.expenses && budget.budget_yuan==null && !/预算(?:为|是|约|[:：])?\s*\d/.test(text)){
            budgetPanel.open=true
            budgetForm.elements.total.setCustomValidity('请填写整趟总预算，或在消息中写明预算金额。')
            budgetForm.elements.total.reportValidity()
            return
        }
        budgetFields.disabled=true
    }
    //第一条消息发出去后，把欢迎语和快捷问题收起来
    const welcome =chatBox.querySelector('.welcome')
    if(welcome) welcome.remove()

    addMessage(text,'user')
    userInput.value=''
    sendBtn.disabled=true

    const loading =addTyping()
    const viewAtSend =chatViewId
    const requestToken ={view:viewAtSend}
    pendingChatRequest =requestToken
    const sessionAtSend =currentId
    const start =Date.now()
    try{
        const res =await fetch(API_URL,{
            method:'POST',
            headers:{"Content-Type":"application/json"},
            body:JSON.stringify({message:text,user_id:'web_user',session_id:currentId,...budget})
        })
        const data =await res.json()
        if(!res.ok) throw new Error(data.detail || 'HTTP '+res.status)
        if(viewAtSend!==chatViewId || sessionAtSend!==currentId) return
        //后端返回的是 {reply: "..."}，内容通常是 Markdown，所以要渲染一下
        loading.remove()
        resetBudget()
        addMessage(data.reply || JSON.stringify(data),'bot')
        addPlaceGallery(data.places || [])
        //后端单独捞出来的路线数据，画成卡片，并渲染到左边的地图上
        // Every planning response supersedes the map, even a failed/one-stop plan.
        // Ordinary weather/food follow-ups leave the last route and its owner intact.
        if(data.is_plan || data.replaces_plan_id || (data.is_plan == null && Array.isArray(data.days))){
            resetMap()
        }
        if(data.routes && data.routes.length){
            currentPlanId =data.plan_id || ''
            currentRoutes =data.routes
            addRoutes(data.routes)
            renderMap(data.routes)
        }
        addTime(((Date.now()-start)/1000).toFixed(1))
        //第一条消息会让后端自动建会话，把 id 记下来，后面的消息就接着存进去
        if(data.session_id){
            currentId =data.session_id
            loadSessions()      //刷新左侧列表，标题和排序都会更新
        }
    }catch(err){
        loading.remove()
        if(viewAtSend!==chatViewId) return
        addMessage('请求失败：'+err.message,'err')
    }finally{
        if(pendingChatRequest===requestToken){
            pendingChatRequest =null
            if(budgetFields) budgetFields.disabled=false
            sendBtn.disabled=false
            userInput.focus()
        }
    }
}

//点快捷问题时直接把它填进输入框再发送
function quick(text){
    userInput.value =text
    sendMessage()
}

/* ---------- 地图 ---------- */
const ROUTE_COLORS =['#2563eb','#ff9500','#10b981','#d4537e','#7f77dd',
    '#0891b2','#dc2626','#ca8a04','#4f46e5','#16a34a']

// 用所有路线的边界计算地图中心，避免点多的短路线把中心拉偏。
function routeBounds(routes){
    let minLng =Infinity, maxLng =-Infinity, minLat =Infinity, maxLat =-Infinity
    routes.forEach(function(r){
        (r.polyline || '').split(';').forEach(function(p){
            if(p.indexOf(',') < 0) return
            const xy =p.split(',')
            const lng =parseFloat(xy[0]), lat =parseFloat(xy[1])
            if(Number.isFinite(lng) && Number.isFinite(lat)){
                minLng =Math.min(minLng,lng); maxLng =Math.max(maxLng,lng)
                minLat =Math.min(minLat,lat); maxLat =Math.max(maxLat,lat)
            }
        })
    })
    return Number.isFinite(minLng) ? {minLng,maxLng,minLat,maxLat} : null
}

function centerOf(bounds){
    return ((bounds.minLng+bounds.maxLng)/2).toFixed(6)+','+
        ((bounds.minLat+bounds.maxLat)/2).toFixed(6)
}

// 按实际图片宽高选缩放级别，四周留出约 9% 边距。
function pickZoom(bounds){
    const mercatorY =function(lat){
        const rad =lat*Math.PI/180
        return (1-Math.asinh(Math.tan(rad))/Math.PI)/2
    }
    const spanX =(bounds.maxLng-bounds.minLng)/360
    const spanY =Math.abs(mercatorY(bounds.maxLat)-mercatorY(bounds.minLat))
    for(let zoom=17;zoom>=1;zoom--){
        const world =512*Math.pow(2,zoom)
        if(world*spanX <= 520*.82 && world*spanY <= 760*.82) return zoom
    }
    return 1
}

//用后端代理出图，Key 不会出现在浏览器里
//改成先 fetch 再转 blob：好处是失败时能拿到真实 HTTP 状态 / 高德返回的错误，
//不会再像过去那样把所有加载失败都笼统地说成「检查 AMAP_KEY」
let lastMapUrl =''   //记下上次请求的地址，点「重试」能重发
let mapRequestId =0
let activeMapController =null

function cancelMapLoad(){
    mapRequestId++
    if(activeMapController){
        activeMapController.abort()
        activeMapController =null
    }
}

function renderMap(routes,colorOffset=0,planId=currentPlanId){
    const usable =routes.filter(function(r){ return r.polyline })
    if(!usable.length){
        cancelMapLoad()
        lastMapUrl =''
        mapBody.innerHTML ='<div class="map-empty"><span class="ico">◎</span>这次没有查到路线坐标</div>'
        return
    }
    const bounds =routeBounds(usable)
    if(!bounds){
        cancelMapLoad()
        lastMapUrl =''
        mapBody.innerHTML ='<div class="map-empty">这次没有有效的路线坐标</div>'
        return
    }
    const location =centerOf(bounds)
    const zoom =pickZoom(bounds)
    const polylines =usable.map(function(r){ return r.polyline }).join('|')

    mapHint.textContent ='· '+usable.length+' 段'
    mapLegend.replaceChildren()
    usable.forEach(function(route,index){
        const label =document.createElement('span')
        const dot =document.createElement('i')
        dot.style.background =ROUTE_COLORS[(index+colorOffset)%ROUTE_COLORS.length]
        label.appendChild(dot)
        label.appendChild(document.createTextNode('第 '+(index+1+colorOffset)+' 段'))
        mapLegend.appendChild(label)
    })
    mapLegend.style.display =usable.length > 1 ? 'flex' : 'none'
    mapBody.innerHTML ='<div class="map-loading">地图加载中...</div>'

    const url ='/map?location='+encodeURIComponent(location)
        +'&zoom='+zoom
        +'&width=520&height=760'
        +'&polylines='+encodeURIComponent(polylines)
        +'&color_offset='+colorOffset
        +'&plan_id='+encodeURIComponent(planId)
    loadMap(url)
}

function loadMap(url){
    cancelMapLoad()
    const requestId =mapRequestId
    const controller =new AbortController()
    activeMapController =controller
    lastMapUrl =url
    fetch(url,{signal:controller.signal}).then(function(res){
        if(!res.ok) return res.text().then(function(body){
            let detail =body
            try{ detail =JSON.parse(body).detail || body }catch(e){}
            throw new Error(detail || '地图请求失败（HTTP '+res.status+'）')
        })
        const ct =res.headers.get('Content-Type') || ''
        if(ct.indexOf('image') < 0) throw new Error("\u5730\u56fe\u670d\u52a1\u672a\u8fd4\u56de\u56fe\u7247\uff0c\u8bf7\u91cd\u8bd5")
        return res.blob()
    }).then(function(blob){
        if(requestId!==mapRequestId) return
        const img =new Image()
        img.alt ='路线地图'
        const objectUrl =URL.createObjectURL(blob)
        img.onload =function(){
            URL.revokeObjectURL(objectUrl)
            if(requestId!==mapRequestId) return
            mapBody.innerHTML =''
            mapBody.appendChild(img)
        }
        img.onerror =function(){
            URL.revokeObjectURL(objectUrl)
            if(requestId===mapRequestId) showMapError('图片解码失败', url)
        }
        img.src =objectUrl
    }).catch(function(err){
        if(requestId===mapRequestId && err.name!=='AbortError') showMapError(err.message, url)
    }).finally(function(){
        if(requestId===mapRequestId) activeMapController =null
    })
}

//加载失败时给出真实原因 + 重试按钮，并把细节打到控制台
function showMapError(msg, url){
    console.error('[地图] 加载失败：', msg, url)
    mapBody.innerHTML ='<div class="map-empty">'
        +'<span class="ico">◎</span>地图加载失败'
        +'<div style="font-size:12px;color:#a32d2d;margin-top:8px;word-break:break-all">'+escapeHtml(msg)+'</div>'
        +'<button class="retry" onclick="retryMap()">重试</button>'
        +'</div>'
}
function retryMap(){
    if(!lastMapUrl) return
    mapBody.innerHTML ='<div class="map-loading">地图加载中...</div>'
    loadMap(lastMapUrl)
}

//点路线卡片时，单独把这一段的线画出来
//routes 由卡片自己带过来，这样翻历史会话时点旧卡片也不会画错
function focusRoute(idx,routes,planId=currentPlanId){
    const list =(routes && routes.length) ? routes : currentRoutes
    if(!list.length) return
    const picked =list[idx]
    if(!picked || !picked.polyline) return
    renderMap([picked],idx,planId)
    mapHint.textContent ='· 只看第 '+(idx+1)+' 段'
    mapLegend.style.display ='none'
}

//地图回到初始空态
function resetMap(){
    cancelMapLoad()
    lastMapUrl =''
    mapBody.innerHTML =mapEmptyHtml
    mapHint.textContent =''
    mapLegend.style.display ='none'
    currentRoutes =[]
    currentPlanId =''
}

//把一条消息塞进 #chatBox，who 决定它显示在左边还是右边
function renderBotText(text){
    // Collapse only POI metadata. Never hide unresolved constraints or budget warnings.
    const main=[], extra=[]
    const itinerary=/^### 第 \d+ 天/m.test(text)
    let candidates=false
    for(const line of text.split('\n')){
        if(itinerary && line.startsWith('### 已查询候选地点')){
            candidates=true
            continue
        }
        if(line.startsWith('#')) candidates=false
        const marker=line.indexOf('POI ID：')
        if(marker<0 || !line.startsWith('- ')){
            main.push(line)
            continue
        }
        const open=line.lastIndexOf('（',marker)
        if(open<0){ main.push(line); continue }
        if(!candidates) main.push(line.slice(0,open))
        extra.push(line)
    }
    const summary=mdToHtml(main.join('\n'))
    if(!extra.length) return summary
    return summary+'<details class="message-extra"><summary>查看地点编号、评分与备选信息</summary>'+
        mdToHtml(extra.join('\n'))+'</details>'
}

function addMessage(text,who){
    const div =document.createElement('div')
    div.className ='message '+who
    //用户消息当纯文本显示；智能体回答是 Markdown，转成 HTML 再显示
    if(who==='bot'){
        div.innerHTML =renderBotText(text)
    }else{
        div.textContent =text
    }
    chatBox.appendChild(div)
    scrollToBottom()
    return div
}

//回答下面加一行很小的耗时提示
function addTime(sec){
    const div =document.createElement('div')
    div.className ='time bot'
    div.textContent ='用时 '+sec+'s'
    chatBox.appendChild(div)
    scrollToBottom()
}

//路线卡片。用 DOM API 逐个拼装（不用 innerHTML 拼字符串），避免内容里的特殊字符出问题
function addRoutes(routes,planId=currentPlanId){
    routes.forEach(function(r,idx){
        const card =document.createElement('div')
        card.className ='route-card'
        card.style.cursor ='pointer'
        card.title ='点击只看这一段'
        //点卡片就让地图只显示这一段
        card.onclick =function(){ focusRoute(idx,routes,planId) }

        const head =document.createElement('div')
        head.className ='route-head'
        const mode =document.createElement('span')
        mode.className ='route-mode'
        //每段用不同颜色标记，和地图上的线对应起来
        mode.style.color =ROUTE_COLORS[idx % ROUTE_COLORS.length]
        mode.style.background =ROUTE_COLORS[idx % ROUTE_COLORS.length]+'1a'
        mode.textContent =r.mode || '路线'
        head.appendChild(mode)
        head.appendChild(document.createTextNode(r.origin || '起点'))
        const arrow =document.createElement('span')
        arrow.className ='route-arrow'
        arrow.textContent =' → '
        head.appendChild(arrow)
        head.appendChild(document.createTextNode(r.destination || '终点'))
        card.appendChild(head)

        const meta =document.createElement('div')
        meta.className ='route-meta'
        const d1 =document.createElement('span')
        d1.textContent ='距离 '
        d1.appendChild(bold(r.distance))
        const d2 =document.createElement('span')
        d2.textContent ='预计 '
        d2.appendChild(bold(r.duration))
        meta.appendChild(d1)
        meta.appendChild(d2)
        card.appendChild(meta)

        if(r.steps){
            const directions=document.createElement('details')
            const title=document.createElement('summary')
            title.textContent='详细导航'
            directions.appendChild(title)
            directions.onclick=event=>event.stopPropagation()
            const ol =document.createElement('ol')
            ol.className ='route-steps'
            r.steps.split('\n').filter(function(s){return s.trim()}).forEach(function(s){
                const li =document.createElement('li')
                li.textContent =s
                ol.appendChild(li)
            })
            directions.appendChild(ol)
            card.appendChild(directions)
        }

        chatBox.appendChild(card)
        scrollToBottom()
    })
}

// 地点照片来自本轮高德地点查询；展开某个地点时才下载图片。
function addPlaceGallery(places){
    if(!Array.isArray(places) || !places.length) return
    const gallery =document.createElement('section')
    gallery.className ='place-gallery'
    const header =document.createElement('div')
    header.className ='place-gallery-head'
    header.textContent ='地点图片 · '+places.length+' 处'
    gallery.appendChild(header)
    const grid =document.createElement('div')
    grid.className ='place-gallery-grid'

    places.forEach(function(place){
        const card =document.createElement('article')
        card.className ='place-photo-card'
        const heading =document.createElement('h4')
        heading.textContent =place.name || '地点'
        card.appendChild(heading)
        const photos =Array.isArray(place.photos) ? place.photos.filter(function(photo){
            try{
                const url =new URL(photo.url)
                return url.protocol==='https:' &&
                    (url.hostname.endsWith('.amap.com') || url.hostname.endsWith('.autonavi.com'))
            }catch(e){ return false }
        }) : []
        if(!photos.length){
            const empty =document.createElement('p')
            empty.className ='place-photo-empty'
            empty.textContent ='暂无可用照片'
            card.appendChild(empty)
        }else{
            const details =document.createElement('details')
            const summary =document.createElement('summary')
            summary.textContent ='查看照片（'+photos.length+' 张）'
            details.appendChild(summary)
            const images =document.createElement('div')
            images.className ='place-photo-images'
            photos.forEach(function(photo,index){
                const link =document.createElement('a')
                link.href =photo.url
                link.target ='_blank'
                link.rel ='noopener noreferrer'
                link.title ='打开大图：'+(photo.title || place.name)
                const img =document.createElement('img')
                img.alt =place.name+'照片 '+(index+1)
                img.loading ='lazy'
                img.dataset.src =photo.url
                img.onerror =function(){
                    img.remove()
                    link.textContent ='照片暂时无法加载'
                }
                link.appendChild(img)
                images.appendChild(link)
            })
            details.appendChild(images)
            details.addEventListener('toggle',function(){
                if(!details.open) return
                images.querySelectorAll('img[data-src]').forEach(function(img){
                    img.src =img.dataset.src
                    delete img.dataset.src
                })
            })
            card.appendChild(details)
        }
        grid.appendChild(card)
    })
    gallery.appendChild(grid)
    const source =document.createElement('p')
    source.className ='place-photo-source'
    source.textContent ='图片来源：高德地图 · 点击照片可查看大图'
    gallery.appendChild(source)
    chatBox.appendChild(gallery)
    scrollToBottom()
}

function bold(text){
    const b =document.createElement('b')
    b.textContent =text
    return b
}

//等待期间显示的三点跳动
function addTyping(){
    const div =document.createElement('div')
    div.className ='message bot typing'
    div.innerHTML ='<span>思考中</span><i></i><i></i><i></i>'
    chatBox.appendChild(div)
    scrollToBottom()
    return div
}

function scrollToBottom(){
    chatBox.scrollTop =chatBox.scrollHeight
}

/* ---------- 极简 Markdown 渲染 ---------- */
//智能体返回的内容里可能有 HTML 特殊字符，先转义再解析，避免被当成标签执行
function escapeHtml(s){
    return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;')
}

//行内语法：加粗、斜体、代码
function inline(s){
    return s
        .replace(/\*\*(.+?)\*\*/g,'<strong>$1</strong>')
        .replace(/(^|[^*])\*([^*]+)\*/g,'$1<em>$2</em>')
        .replace(/`([^`]+)`/g,'<code>$1</code>')
}

function isTableSplit(line){
    return /^\|[\s:|-]+\|$/.test(line)
}

function cellsOf(line){
    return line.replace(/^\|/,'').replace(/\|\s*$/,'').split('|').map(function(c){return c.trim()})
}

function mdToHtml(md){
    if(!md) return ''
    const lines =escapeHtml(md).split('\n')
    let html =''
    let listType =null      //当前是否在列表里：'ul' 或 'ol'
    let table =[]           //攒着的表格行

    function closeList(){
        if(listType){ html +='</'+listType+'>'; listType =null }
    }
    function flushTable(){
        const rows =table.filter(function(r){ return !isTableSplit(r) })
        if(rows.length){
            let t ='<table>'
            rows.forEach(function(r,i){
                if(i===0){
                    const head =cellsOf(r).map(function(c){return '<th>'+c+'</th>'}).join('')
                    t +='<thead><tr>'+head+'</tr></thead><tbody>'
                }else{
                    const cells =cellsOf(r).map(function(c){return '<td>'+c+'</td>'}).join('')
                    t +='<tr>'+cells+'</tr>'
                }
            })
            html +=t+'</tbody></table>'
        }
        table =[]
    }

    lines.forEach(function(raw){
        const line =raw.trim()

        if(/^\|.*\|$/.test(line)){          //表格行
            closeList()
            table.push(line)
            return
        }
        flushTable()

        if(line===''){ closeList(); return }
        if(/^-{3,}$/.test(line)){ closeList(); html +='<hr>'; return }

        let m
        if((m =line.match(/^(#{1,4})\s+(.*)$/))){       //标题
            closeList()
            const lv =Math.min(m[1].length+1,4)
            html +='<h'+lv+'>'+inline(m[2])+'</h'+lv+'>'
            return
        }
        if((m =line.match(/^[-*]\s+(.*)$/))){           //无序列表
            if(listType!=='ul'){ closeList(); html +='<ul>'; listType ='ul' }
            html +='<li>'+inline(m[1])+'</li>'
            return
        }
        if((m =line.match(/^\d+[.、)]\s+(.*)$/))){      //有序列表
            if(listType!=='ol'){ closeList(); html +='<ol>'; listType ='ol' }
            html +='<li>'+inline(m[1])+'</li>'
            return
        }
        if((m =line.match(/^&gt;\s?(.*)$/))){           //引用
            closeList()
            html +='<blockquote>'+inline(m[1])+'</blockquote>'
            return
        }

        closeList()
        html +='<p>'+inline(line)+'</p>'
    })

    closeList()
    flushTable()
    return html
}

/* ---------- 会话：新建 / 列表 / 切换 / 删除 ---------- */

//时间戳转成 "09-30 14:20" 这样的短格式
function fmtTime(ts){
    if(!ts) return ''
    const d =new Date(ts*1000)
    const p =function(n){ return n<10 ? '0'+n : ''+n }
    return p(d.getMonth()+1)+'-'+p(d.getDate())+' '+p(d.getHours())+':'+p(d.getMinutes())
}

async function loadSessions(autoOpen){
    let list =[]
    try{
        const res =await fetch('/sessions')
        list =await res.json()
    }catch(err){
        sessionList.innerHTML ='<div class="side-empty">会话列表加载失败</div>'
        return
    }
    renderSessionList(list)
    //刚打开页面时，自动接着上次那个会话聊；一条都没有就停在欢迎页
    if(autoOpen && !currentId && list.length){
        openSession(list[0].id)
    }
}

//列表用 DOM API 拼，标题是模型/用户生成的内容，不能直接拼进 innerHTML
function renderSessionList(list){
    const rows =list || []
    sessionList.innerHTML =''
    if(!rows.length){
        const tip =document.createElement('div')
        tip.className ='side-empty'
        tip.textContent ='还没有历史对话，发一条消息就会自动存下来'
        sessionList.appendChild(tip)
        return
    }
    rows.forEach(function(s){
        const item =document.createElement('div')
        item.className ='session-item'+(s.id===currentId ? ' active' : '')
        item.title =s.title
        item.onclick =function(){ openSession(s.id) }

        const t =document.createElement('span')
        t.className ='t'
        t.textContent =s.title || '新对话'
        item.appendChild(t)

        const d =document.createElement('span')
        d.className ='d'
        d.textContent =fmtTime(s.updated_at)
        item.appendChild(d)

        const x =document.createElement('span')
        x.className ='x'
        x.textContent ='×'
        x.title ='删除这个会话'
        //阻止冒泡，否则点删除会顺带触发打开会话
        x.onclick =function(e){ e.stopPropagation(); delSession(s.id) }
        item.appendChild(x)

        sessionList.appendChild(item)
    })
}

async function newChat(){
    resetBudget()
    const requestedView =++chatViewId
    pendingChatRequest =null
    sendBtn.disabled=false
    resetMap()
    try{
        const res =await fetch('/sessions',{method:'POST'})
        const s =await res.json()
        if(requestedView!==chatViewId) return
        currentId =s.id
    }catch(err){
        if(requestedView!==chatViewId) return
        currentId =''
    }
    showWelcome()
    resetMap()
    chatBox.scrollTop =0
    userInput.focus()
    await loadSessions()
}

async function openSession(id){
    resetBudget()
    const requestedView =++chatViewId
    pendingChatRequest =null
    sendBtn.disabled=false
    resetMap()
    let s
    try{
        const res =await fetch('/sessions/'+encodeURIComponent(id))
        s =await res.json()
        if(requestedView!==chatViewId) return
    }catch(err){
        if(requestedView!==chatViewId) return
        addMessage('打开会话失败：'+err.message,'err')
        return
    }
    currentId =id
    renderMessages(s.messages || [])
    //重新拉一次列表，让高亮落在刚点开的这一条上
    const res2 =await fetch('/sessions')
    const list =await res2.json()
    if(requestedView!==chatViewId) return
    renderSessionList(list)
    userInput.focus()
}

//把历史消息重新画出来：用户消息是纯文本，智能体消息要过一遍 Markdown
function renderMessages(msgs){
    chatBox.innerHTML =''
    currentRoutes =[]
    let lastRoutes =null
    msgs.forEach(function(m){
        if(m.role==='user'){
            addMessage(m.content,'user')
        }else{
            addMessage(m.content,'bot')
            addPlaceGallery(m.places || [])
            if(m.is_plan || m.replaces_plan_id || (m.selected_days && m.selected_days.length)){
                lastRoutes =null
            }
            if(m.routes && m.routes.length){
                addRoutes(m.routes,m.plan_id || '')
                lastRoutes =m.routes
                currentPlanId =m.plan_id || ''
            }
        }
    })
    //整段会话里可能规划过好几次路线，默认展示最近那次，点旧卡片可以切
    if(lastRoutes){
        currentRoutes =lastRoutes
        renderMap(lastRoutes)
    }else{
        resetMap()
    }
    scrollToBottom()
}

async function delSession(id){
    await fetch('/sessions/'+encodeURIComponent(id),{method:'DELETE'})
    //删掉的正好是当前会话时，回到空状态
    if(currentId===id){
        chatViewId++
        pendingChatRequest =null
        sendBtn.disabled=false
        currentId =''
        resetBudget()
        showWelcome()
        resetMap()
    }
    await loadSessions()
}

//回到欢迎页（用初始那份模板还原，不重复写一遍文案）
function showWelcome(){
    chatBox.innerHTML =''
    if(welcomeTpl){
        chatBox.appendChild(welcomeTpl.cloneNode(true))
    }
}

//输入框里按回车也能发送
userInput.addEventListener('keydown',function(e){
    if(e.key==='Enter'){
        sendMessage()
    }
})

//页面一打开就把历史会话拉回来
loadSessions(true)
