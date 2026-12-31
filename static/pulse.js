'use strict';
const $=q=>document.querySelector(q), root=$('#root'), modal=$('#modal');
const esc=x=>String(x??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const ic=(name,w=18)=>`<svg class="ic" width="${w}" height="${w}" aria-hidden="true"><use href="/static/icons.svg#${name}"></use></svg>`;
const btn=(act,icon,name,cls='',attr='')=>`<button type="button" data-act="${act}" class="${cls}" ${attr}>${icon?ic(icon,16):''}${name}</button>`;
const tool=(act,icon,title,extra='')=>btn(act,icon,'','tool',`aria-label="${title}" title="${title}" ${extra}`);
const fmt=(n,d=0)=>n==null?'–':n.toLocaleString('zh-CN',{maximumFractionDigits:d,minimumFractionDigits:d});
const stamp=(v,day=false)=>v?new Date(v*1000).toLocaleString('zh-CN',{...(day?{month:'2-digit',day:'2-digit'}:{}),hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false}):'–';
const time=()=>Math.floor(Date.now()/1000);
const mean=a=>a.length?a.reduce((total,v)=>total+v,0)/a.length:null;
const authName=a=>a==='key'?'管理员 API Key':'管理员账号密码';
const colors={teal:'#079983',blue:'#5572eb',amber:'#e9a12e',rose:'#df6071',slate:'#a2aec0'};
const titles={admin:['用户管理','users'],system:['版本管理','arrow-down-to-line'],dash:['监控总览','layout-dashboard'],accounts:['账号列表','users'],queue:['隔离复检','scan-line'],events:['检测记录','history'],sites:['站点管理','server'],templates:['检测模板','notepad-text'],settings:['检测策略','settings-2']};
const types={signal:'被动异常',followup:'复核队列',skip:'跳过检测',target:'临时加组',detach:'清理核对',fingerprint:'指纹结果',probe:'指纹样本',sample:'质量检测',retest:'独立复检',sync:'同步账号',intent:'迁移准备',move:'分组迁移',error:'检测异常',warn:'质量告警',config:'配置变更',reset:'状态变更'};
let state={},site=null,page='dash',hours=24,search='',filter='all',limit=10,jobTimer,toastTimer,example;
const demo=()=>site?.id===0;
const busy=()=>state.sites?.find(s=>s.id===site?.id)?.busy;
const status=(name,color='teal')=>`<span class="tag ${color}"><i></i>${esc(name)}</span>`;
function notice(text,fail=false){
 if(fail&&modal.open&&modal.querySelector('.form-error')){const error=modal.querySelector('.form-error');error.textContent=text;error.scrollIntoView({block:'nearest'});return}
 const t=$('#toast');clearTimeout(toastTimer);t.textContent=text;t.className=fail?'on danger':'on';toastTimer=setTimeout(()=>t.className='',4300)
}
function simulate(){
 const groups=['日常使用','降智隔离','独立复检'].map((name,i)=>({id:i+1,name,status:'active',platform:'openai'}))
 const accounts=Array.from({length:24},(_,i)=>({id:i+1,name:['North','Delta','Orbit','Cloud','Nova','Atlas'][i%6]+'-'+String(i+1).padStart(2,'0'),groups:[i===3||i===10?2:1],type:i%3?'oauth':'apikey',platform:'openai',ready:true}))
 const logs=[],clock=time()
 let seed=56789
 function random(){seed=seed*16807%2147483647;return seed/2147483647}
 for(let i=0;i<2016;i++){
   const aid=(i*7%24)+1,hr=Math.floor(i/12),ts=clock-i*300-32;
   const risk=aid===4||aid===11;
   let score=risk?50:random()<(.18+.13*Math.sin(hr*1.7)+.15*Math.cos(hr*.68))?75:100
   if(i<24&&!risk)score=[3,6,14].includes(aid)?75:100;
   logs.push({id:2016-i,ts,kind:risk&&i<24?'retest':'sample',aid,score,model:'gpt-5.4',ms:Math.round(600+random()*1380),detail:score===100?'五项全部通过':score===75?'未通过 逻辑推理':'未通过 逻辑推理、代码推理'})
 }
 return {id:0,name:'示例工作区',auth:'key',url:'',snapshot:{groups,accounts,usage:true,synced:clock-32},
   policy:{main:1,hold:2,review:3,model:'gpt-5.4',enabled:true,interval:5,budget:400,recheck:10,floor:2,auto:false},logs,spent:288,
   holds:[{aid:4,stage:'hold',original:1,due:clock+188,passed:0},{aid:11,stage:'hold',original:1,due:clock+486,passed:1}]}
}
async function api(path,body){
 const r=await fetch('/api/'+path,{method:body?'POST':'GET',headers:{'Content-Type':'application/json','X-Pulse':'1'},body:body?JSON.stringify(body):undefined});
 const d=await r.json();
 if(d.locked){if(d.account){modal.close();closePicker();state={authRequired:true};site=null;page='dash';jobReceipt=null;pageMemory.clear();resetUI();clearTimeout(jobTimer);root.innerHTML=authPage()}else unlock();throw Error('请登录 Pulse')}
 if(!r.ok)throw Error(d.error||'请求失败')
 return d
}
function authPage(){
 const setup=state.setupRequired
 return `<main class="auth-screen"><section class="auth-card"><div class="brand"><b>${ic('activity',25)}</b>Pulse<small>模型监控</small></div>
 <h1>${setup?'创建 Pulse 管理员':'登录 Pulse'}</h1><p>${setup?'首个账号将成为系统管理员，可创建登录账号、管理版本，并接管尚未分配的站点。':'请使用管理员分配的账号登录。每位用户独立管理自己的站点和记录。'}</p>
 <form id="auth-form"><label class="field"><span>用户名</span><input name="username" autocomplete="username" required minlength="3" maxlength="40" pattern="[A-Za-z0-9][A-Za-z0-9_.\\-]{2,39}"></label>
 <label class="field"><span>密码</span><input name="password" type="password" autocomplete="${setup?'new-password':'current-password'}" required minlength="6" maxlength="256"></label>
 ${setup&&state.setupPasswordRequired?field('部署时设置的初始化口令','setup_password','','password','required'):''}
 <div class="form-error" role="alert"></div><button class="primary" type="submit">${setup?'创建管理员并登录':'登录'}</button></form></section></main>`

}
function scores(){return site.logs.filter(l=>l.kind==='sample'||l.kind==='retest')}
function member(id){return site.snapshot.accounts.find(a=>a.id===id)}
function group(id){return site.snapshot.groups.find(g=>g.id===id)?.name||'#'+id}
function networkNotice(){
 const net=site.network
 if(!net||!['dash','accounts','queue','settings'].includes(page))return ''
 const reason=net.reason?' · '+esc(net.reason):''
 if(!net.paused)return `<div class="warning" role="status">${ic('triangle-alert')}<span>连续 ${esc(net.failures)} 轮连接失败${reason}。将按原计划继续巡检。</span></div>`
 const next=page!=='settings'&&net.next_retry>time()?'下次检查 '+stamp(net.next_retry)+'。':''
 return `<div class="warning network-notice" role="status">${ic('network')}
 <div><strong>网络异常，巡检暂时中断${reason}</strong>
 <div>每分钟只读检查一次，不消耗模型额度。${next}连接恢复后自动继续，手动暂停可取消自动恢复。</div></div>
 ${page==='settings'?'':btn('pause','pause','暂停自动任务','border',busy()?'disabled':'')}</div>`
}
function shell(){
 const nav=key=>btn('nav',titles[key][1],titles[key][0],key===page?'nav selected':'nav',`data-val="${key}" ${key===page?'aria-current="page"':''}`)
 const opts=(demo()?[site]:state.sites).map(s=>`<option value="${s.id}" ${site.id===s.id?'selected':''}>${esc(s.name)}</option>`).join('')
 const dock=['dash','accounts','events','settings'].map((k,i)=>btn('nav',titles[k][1],['总览','账号','记录','策略'][i],page===k?'selected':'',`data-val="${k}"`)).join('')
 return `<aside><div class="brand"><b>${ic('activity',24)}</b>Pulse<small>模型监控</small></div>
 <div class="switch"><select aria-label="当前站点" id="site-switch">${opts}</select></div>
 <h5>监控中心</h5>${['dash','accounts','events','queue'].map(nav).join('')}
 <h5>管理配置</h5>${nav('settings')}${nav('templates')}${nav('sites')}
 ${state.user?.role==='admin'?'<h5>系统管理</h5>'+nav('admin')+nav('system'):''}
 <div class="spacer"></div>
 <div class="aside-state">${ic('radio',17)}<div><b>${demo()?'本机演示':site.network?.paused?'巡检暂时中断':busy()?'正在执行任务':site.policy.enabled?'自动巡检已开启':'手动检测'}</b><small>${demo()?'无外部请求':site.network?.paused?'等待网络恢复':site.policy.auto?'允许自动迁移':'自动迁移已关闭'}</small></div></div>
 </aside><div class="overlay" data-act="menu"></div>
 <main><header>${tool('menu','menu','打开导航')}<strong class="mobile-site">${esc(site.name)}</strong>
 ${btn('jump','search','<span>查找账号</span><kbd>Ctrl K</kbd>','global-search','aria-label="查找账号" aria-keyshortcuts="Control+k"')}
 <div class="spacer"></div>
 ${demo()?status('演示数据','amber'):`<span class="last-sync">${site.error?status('需关注','rose'):site.network?status(site.network.paused?'等待重连':'连接不稳','amber'):status(busy()?'执行中':'已连接')}<span>同步于 ${stamp(site.snapshot.synced)}</span></span>`}
 ${btn('add','plus','<span>接入站点</span>','border add-site','aria-label="接入站点"')}${state.user?
   btn('account-info','',`<b>${esc(state.user.username[0].toUpperCase())}</b><span>${esc(state.user.username)}</span>${ic('chevron-down',14)}`,'account-trigger','aria-haspopup="dialog" title="查看账号信息" aria-label="查看账号信息"'):
   state.lockable?tool('lock','lock','锁定平台'):''}</header><div class="content" id="content"></div></main>
 <nav class="mobile-nav" aria-label="常用页面">${dock}${btn('menu','menu','更多',['sites','templates','queue','admin','system'].includes(page)?'selected':'')}</nav>`
}
function render(){
 pendingRender=false
 closePicker()
 root.classList.remove('open')
 root.innerHTML=shell()
 const p=site.policy,wait=busy()?'disabled':''
 const detect=btn('sample','play',busy()?'执行中':precision()?'检测整轮':'立即检测','primary',wait)
 const action=({
 dash:tool('reload','refresh-cw','刷新总览')+detect,
 queue:btn('sync','refresh-cw','同步账号','border',wait)+btn('review','play','执行到期复检','primary',wait||!isDue()?'disabled title="暂无可执行的复检任务"':''),
 events:btn('download','file-down','导出全部','border','title="导出本站全部日志，包含明文题目和回答"'),
 accounts:btn('sync','refresh-cw','同步账号','border',wait)+(precision()?detect:btn('fingerprint','scan-line','指纹检测','primary',wait))
 })[page]||''
 const context=['dash','accounts'].includes(page)&&p.main?
    `<div class="scope-info"><span>${ic('cpu',14)}${esc(p.model)}</span><span>${ic('network',14)}${esc(group(p.main))}</span>${p.enabled&&!site.network?.paused?`<span>${ic('clock-3',14)}每 ${p.interval} 分钟</span>`:''}</div>`:''
 $('#content').innerHTML=`<div class="title"><div><h1>${titles[page][0]}</h1>${context}</div><div class="actions">${action}</div></div>
 ${site.error?`<div class="warning">${ic('triangle-alert')}${esc(site.error)}</div>`:''}
 ${networkNotice()}
 ${p.circuit_until>time()?`<div class="warning">${ic('shield-alert')}模型级熔断中，暂停自动隔离至 ${esc(stamp(p.circuit_until,true))}。${esc(p.circuit_reason||'')}</div>`:''}
 ${!demo()&&site.budgetExhausted?`<div class="warning">${ic('circle-alert')}近 24 小时检测预算已用尽，预算释放后会自动恢复。</div>`:''}
 ${!demo()&&!site.snapshot.usage?'<div class="warning">缺少 usage.read 权限，已禁止账号质量判定。</div>':''}
 ${!demo()&&!p.main&&page==='dash'?`<div class="message">尚未设置检测模型和生产组 ${btn('nav','settings-2','设置策略','link','data-val="settings"')}</div>`:''}
 ${pendingPanel()}${receiptBar()}${roundPanel()}
 <section id="view"></section>`
 $('#view').innerHTML=({dash:dashboard,accounts:()=>list(),queue:queueView,events:()=>list(true),sites:sitePage,templates:templatePage,settings:policyPage,admin:adminPage,system:systemPage})[page]()
 if(page==='admin')bindAdmin()
 if(page==='system')bindSystem()
 if(page==='dash')bindChart()
 if(page==='events')loadLogs()
 if(page==='settings')modeFields($('#policy'),true)
 mountPickers()
 if(page==='settings')bindPolicy($('#policy'))
 taskTick()
}
function linePath(points){
 return points.map(([x,y],i)=>{
   if(!i)return 'M'+x+','+y
   const [px,py]=points[i-1],v=(px+x)/2;
   return `C${v},${py} ${v},${y} ${x},${y}`
 }).join(' ')
}
function mini(vals,color,key){
 if(vals.length<2)return ''
 const min=Math.min(...vals),max=Math.max(...vals)
 const d=linePath(vals.map((v,i)=>[i*94/(vals.length-1),max===min?17:30-(v-min)*26/(max-min)]))
 return `<svg viewBox="0 0 96 38" class="mini" aria-hidden="true"><defs><linearGradient id="m${key}" x2="0%" y2="100%"><stop stop-color="${color}" stop-opacity=".19"/><stop offset="1" stop-color="${color}" stop-opacity="0"/></linearGradient></defs><path d="${d} L94 38 L0 38Z" fill="url(#m${key})"/><path d="${d}" stroke="${color}" stroke-width="2" fill="none"/></svg>`
}
const kinds={ok:['正常','teal'],watch:['需关注','amber'],iso:['隔离 / 复检','rose'],none:['待评估','slate'],blocked:['暂不可测','blue']}
function donut(ac){
 let sum=0
 const vals=Object.entries(kinds).map(([id,[name,tone]])=>{
   const n=ac.filter(x=>x.k===id).length,pct=n/(ac.length||1)*100,start=sum
   sum+=pct
   return {id,name,tone,n,pct,start}
 })
 return `<div class="donut"><svg viewBox="0 0 120 120"><circle cx="60" cy="60" r="49" stroke="#f1f3f7" fill="none" stroke-width="14"/>${vals.filter(v=>v.n).map(v=>`<circle transform="rotate(-90 60 60)" cx="60" cy="60" r="49" fill="none" stroke="${colors[v.tone]}" stroke-width="14" pathLength="100" stroke-dasharray="${Math.max(.2,v.pct-(v.pct===100?0:.7))} 100" stroke-dashoffset="${-v.start}"/>`).join('')}</svg><div><b>${ac.length}</b><small>全部账号</small></div></div>
 <div class="dist-grid">${vals.map(v=>`<button data-act="kind" data-val="${v.id}"><i style="background:${colors[v.tone]}"></i>${v.name}<b>${v.n}</b></button>`).join('')}</div>`
}
function bindChart(){
 const p=$('#plot'),end=time(),size=hours===6?12:hours===24?24:14,step=hours*3600/size
 const vals=scores().filter(l=>l.score!=null&&l.ts>end-hours*3600)
 const data=site.analytics?.ranges[hours]
 const arr=data?.map(r=>r.avg)??Array.from({length:size},(_,i)=>mean(vals.filter(l=>Math.floor((end-l.ts)/step)===size-1-i).map(l=>l.score)))
 const labels=arr.map((_,i)=>{const t=new Date((end-(size-i-1)*step)*1000);return hours===168?(t.getMonth()+1)+'/'+t.getDate():stamp(t/1000).slice(0,5)})
 const y=v=>198-v*1.85,x=i=>i*600/(size-1)
 let runs=[],cur=[]
 arr.forEach((v,i)=>{if(v==null){cur=[];return}if(!cur.length)runs.push(cur);cur.push([x(i),y(v)])})
 const paths=runs.map(points=>{const d=linePath(points);return `<path d="${d} L${points.at(-1)[0]} 198 L${points[0][0]} 198Z" fill="url(#area)"/><path d="${d}" stroke="#089b87" stroke-width="2.7" vector-effect="non-scaling-stroke" fill="none"/>${points.length===1?`<circle cx="${points[0][0]}" cy="${points[0][1]}" r="4" fill="#089b87"/>`:''}`}).join('')
 p.innerHTML=`<svg viewBox="0 0 600 205" preserveAspectRatio="none"><defs><linearGradient id="area" x2="0%" y2="100%"><stop stop-color="#13bc9e" stop-opacity=".22"/><stop offset="1" stop-color="#13bc9e" stop-opacity=".015"/></linearGradient></defs>
 ${[0,25,50,75,100].map(v=>`<path d="M0,${y(v)}H600" stroke="${v===50?'#efa36d':'#dfe5ed'}" stroke-dasharray="4 4" />`).join('')}${paths}</svg>
 ${[0,25,50,75,100].map(v=>`<small class="yt" style="top:${y(v)*100/205}%">${v}</small>`).join('')}
 ${Array.from({length:p.offsetWidth<410?4:6},(_,i)=>{const j=Math.round(i*(size-1)/(p.offsetWidth<410?3:5));return `<small class="xt" style="left:${x(j)/6}%">${labels[j]}</small>`}).join('')}
 ${!arr.some(v=>v!=null)?'<span class="plot-empty">暂无有效样本</span>':''}<div id="tip"></div>`
 let idx=size-1
 const show=()=>{
 const tip=$('#tip');tip.style.left='clamp(84px,'+(x(idx)/6)+'%,calc(100% - 84px))';tip.textContent=labels[idx]+' · '+(arr[idx]==null?'无样本':fmt(arr[idx],1)+' 分')+(data?.[idx]?.n?' · '+data[idx].n+' 次':'');p.style.setProperty('--cursor',x(idx)/6+'%');p.classList.add('peek');tip.hidden=false;tip.style.display='block'}
 p.onpointermove=e=>{idx=Math.max(0,Math.min(size-1,Math.round((e.clientX-p.getBoundingClientRect().left)/p.offsetWidth*(size-1))));show()}
 p.onpointerleave=p.onblur=()=>{p.classList.remove('peek');p.querySelector('#tip').style.display='none'}
 p.onfocus=show
 p.onkeydown=e=>{if(['ArrowLeft','ArrowRight'].includes(e.key)){e.preventDefault();idx=Math.min(size-1,Math.max(0,idx+(e.key==='ArrowLeft'?-1:1)));show()}}
}

function empty(s){return `<div class="empty">${ic('database',25)}${esc(s)}</div>`}
function table(head,rows){return rows.length?`<div class="scroll ${head.length>=5?'adaptive':''}"><table><thead><tr>${head.map(h=>`<th>${h}</th>`).join('')}</tr></thead><tbody>${rows.map(r=>`<tr>${r.map((t,i)=>`<td data-label="${esc(head[i])}">${t}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`:empty('暂无符合条件的记录')}
function who(a){
 return `<div class="who"><b>${ic(a.type==='oauth'?'cpu':'key-round',16)}</b><div><strong>${esc(a.name)}</strong><small>#${a.id} · ${a.type==='oauth'?'OAuth':esc(a.type)} · 优先级 ${a.priority||1}</small></div></div>`
}
function points(v){
 if(v==null)return '–'
 return `<div class="points"><b>${v}</b><div><i style="width:${v}%;background:${v<=50?colors.rose:v<100?colors.amber:colors.teal}"></i></div></div>`
}
function accountStatus(a){
 const badge=a.k&&a.k!=='blocked'?status(...kinds[a.k]):''
 const q=site.quality?.[a.id]
 const pending=q?.stage?`<small class="quality-ref">${esc(qualityStages[q.stage])} · ${stamp(q.due)}</small>`:''
 if(a.ready)return (badge||status('可用'))+pending
 const note=a.until?(a.until>time()?'预计解限 '+stamp(a.until,true):'已到预计时间，待同步'):''
 return badge+status(a.reason||'暂不可测','blue')+(note?`<small class="reset-note">${esc(note)}</small>`:'')+pending
}
function queueView(){
 const p=site.policy,scheduled=p.auto&&p.enabled&&!site.network?.paused
 const tracked=new Set(site.holds.map(h=>h.aid))
 const others=site.snapshot.accounts.filter(a=>p.hold&&a.groups.includes(p.hold)&&!tracked.has(a.id))
 const rows=site.holds.map(h=>{
   const a=member(h.aid)
   const state=h.stage!=='hold'?status('待核查','rose'):a&&!a.ready?accountStatus(a):status(scheduled?'等待复检':'定时复检已暂停','amber')
   return [a?who(a):'#'+h.aid,esc(group(h.original)),h.passed+' / 2',stamp(h.due,true),state,
     demo()?tool('detail','chevron-right','账号详情',`data-id="${h.aid}"`):btn('handoff','','移交人工','link',`data-id="${h.aid}"`)]
 })
 return `<article><div class="panel-title"><h2>复检队列</h2>${status(scheduled?'定时复检已开启':p.auto?'仅手动复检':'自动迁移已关闭',scheduled?'teal':'blue')}</div>
 <p class="queue-note">只复检由 Pulse 自动隔离的账号。限流期间推迟复检，账号留在隔离组。</p>
 ${table(['账号','来源','进度','最早复检','任务状态',''],rows)}</article>
 ${others.length?`<article class="untracked"><div class="panel-title"><h2>未纳入复检</h2>${status(others.length+' 个账号','slate')}</div>
 <p class="queue-note">这些账号在隔离组中，但没有 Pulse 隔离记录。平台不会自动复检或将其移回生产组。</p>
 ${table(['账号','所在分组','调度状态','复检状态',''],others.map(a=>[who(a),esc(a.groups.map(group).join(' / ')),accountStatus(a),status('未纳入复检','slate'),tool('detail','chevron-right','账号详情',`data-id="${a.id}"`)]))}</article>`:''}`
}
function sitePage(){
 if(demo())return `<article class="blank">${ic('server',34)}<h2>尚未接入 Sub2API 站点</h2>${btn('add','plus','添加首个站点','primary')}</article>`
 return `<article><div class="panel-title"><h2>已接入站点</h2><small>${state.sites.length} 个</small></div>${table(['站点名称','URL','管理认证','连接状态','操作'],state.sites.map(s=>[btn('choose','globe',esc(s.name),'link',`data-id="${s.id}"`),esc(s.url),authName(s.auth),s.error?status('需关注','rose'):status('已认证'),tool('edit','pencil','重新认证 / 切换方式',`data-id="${s.id}"`)+tool('remove','trash-2','移除站点',`data-id="${s.id}"`)]))}</article>`
}
function templatePage(){
 if(demo())return `<article class="blank">${ic('notepad-text',34)}<h2>请先接入真实站点</h2><p>检测模板会按站点独立保存，并在账号列表的单账号检测中使用。</p>${btn('add','plus','接入首个站点','primary')}</article>`
 const rows=site.templates||[]
 const cards=rows.map(t=>{
   const actions=tool('template-edit','pencil','编辑模板',`data-id="${t.id}"`)+tool('template-delete','trash-2','删除模板',`data-id="${t.id}"`)
   return `<article class="template-card"><div class="template-card-head"><div><h3>${esc(t.name)}</h3><small>自定义 Prompt</small></div>${actions}</div><pre>${esc(t.prompt)}</pre><small>账号列表单独检测时可选择</small></article>`
 }).join('')
 return `<article class="template-page"><div class="panel-title"><div><h2>检测模板</h2><small>自定义模板只用于账号列表的单账号检测，不影响定时巡检。</small></div>${btn('template-add','plus','新建模板','primary')}</div>
 <div class="template-standard"><div><b>${ic('check',17)}标准质量题 · 动态题库 v2</b><small>每次生成五项任务，自动评分。逻辑推理 25 分、代码预测 25 分、数学 20 分、指令遵循 15 分、数据处理 15 分。</small></div><span class="tag teal"><i></i>内置</span></div>
 ${cards||`<div class="empty template-empty">${ic('notepad-text',25)}还没有自定义模板</div>`}</article>`
}
function field(label,name,value='',type='text',extra=''){
 return `<label class="field"><span>${label}</span><input type="${type}" name="${name}" value="${esc(value)}" autocomplete="off" ${extra}></label>`
}
function toggle(key,label,checked){
 return `<label class="toggle"><input type="checkbox" name="${key}" ${checked?'checked':''}><span></span>${label}</label>`
}
function dialog(title,content,send='',callback=null,closable=true){
 modal.classList.remove('inspector');modal.removeAttribute('aria-labelledby');modal.scrollTop=0
 modal.innerHTML=`<form id="dialog"><div class="panel-title"><h2>${esc(title)}</h2>${closable?tool('close','x','关闭'):''}</div><div class="dialog-body">${content}<div class="form-error" role="alert"></div></div>
 ${send?`<div class="foot">${closable?btn('close','','取消','border'):''}<button class="primary" type="submit">${esc(send)}</button></div>`:''}</form>`
 if(!modal.open)modal.showModal();else modal.querySelector('button')?.focus({preventScroll:true})
 modal.oncancel=e=>{if(!closable||$('#dialog [type=submit]')?.disabled)e.preventDefault()}
 $('#dialog').onsubmit=async e=>{
    e.preventDefault()
    const b=e.target.querySelector('[type=submit]')
    if(!callback||!b||b.disabled)return
    b.disabled=true;b.textContent='处理中…'
    try{await callback(Object.fromEntries(new FormData(e.target)))}
    catch(ex){modal.querySelector('.form-error').textContent=ex.message}
    finally{b.disabled=false;b.textContent=send}
 }
}
function accountInfo(){
 const user=state.user
 if(!user)return
 dialog('我的账号',`<dl><dt>用户名</dt><dd>${esc(user.username)}</dd>
   <dt>角色</dt><dd>${user.role==='admin'?'管理员':'普通用户'}</dd>
   <dt>已接入站点</dt><dd>${state.sites.length} 个</dd>
   <dt>注册时间</dt><dd>${new Date(user.created*1000).toLocaleString('zh-CN',{hour12:false})}</dd></dl>
   <div class="account-actions">${btn('change-password','key-round','修改密码','link')}${btn('close','','关闭','border')}${btn('account-logout','','退出登录','border')}</div>`)
}
function unlock(){
 dialog('解锁 Pulse',field('平台访问口令','password','','password','required'),'登录',async d=>{await api('unlock',d);modal.close();await refresh()},false)
}
function connect(id,mode,values={}){
 const orig=state.sites.find(s=>s.id===id)
 mode=mode||orig?.auth||'key'
 const name=values.name??orig?.name??(state.sites.length?'':'主力站点')
 const url=values.url??orig?.url??''
 const body=field('站点名称','name',name,'text','required maxlength="50"')+field('站点地址','url',url,'url',`placeholder="https://…" required ${orig?'readonly':''}`)+
 `<div class="segment auth">${btn('method','key-round','管理员 API Key',mode==='key'?'active':'',`data-val="key" data-id="${id}"`)}${btn('method','mail','账号密码',mode==='login'?'active':'',`data-val="login" data-id="${id}"`)}</div>`+
 (mode==='key'?field('管理员 API Key','key','','password','required placeholder="仅限管理密钥"'):field('管理员邮箱','email','','email','required')+field('密码','password','','password','required'))+
 `<small>${ic('lock',14)} ${mode==='key'?'密钥仅在本机后端加密保存':'只保存加密会话，不保存登录密码'}</small>`+
 (orig?'<div class="warning">重新认证后将暂停自动任务，保留检测记录和模型密钥。</div>':'')
 const submit=async d=>{
    const r=await api('connect',{...d,sid:id,auth:mode})
    if(r.challenge){
      dialog('两步验证',field('动态验证码','otp','','text','required inputmode="numeric" pattern="[0-9]{6}" maxlength="6"'),'验证登录',v=>submit({otp:v.otp,challenge:r.challenge,name:d.name,url:d.url}))
      return
    }
    modal.close();await refresh(r.id,true,true);navigate('settings');notice('已接入站点，未启用自动迁移')
 }
 dialog(orig?'重新认证':'接入 Sub2API 站点',body,'验证并接入',submit)
}
function templateDialog(id){
 const item=(site.templates||[]).find(t=>t.id===id)
 const body=field('模板名称','name',item?.name||'','text','required maxlength="80"')+
   `<label class="field"><span>Prompt 内容</span><textarea name="prompt" rows="10" maxlength="5000" required placeholder="输入账号单独检测时发送给模型的题目">${esc(item?.prompt||'')}</textarea><small>回答会完整保存到检测记录。模板不会用于定时巡检，也不会自动评分或触发自动隔离。</small></label>`
 dialog(item?'编辑检测模板':'新建检测模板',body,item?'保存修改':'创建模板',async d=>{
   await api(site.id+'/templates',{...(item?{id}:{}),name:d.name,prompt:d.prompt})
   modal.close();await refresh(site.id);navigate('templates');notice(item?'检测模板已更新':'检测模板已创建')
 })
}
async function act(el){
 const {act:a,val}=el.dataset,id=Number(el.dataset.id)
 if(a==='menu'){root.classList.toggle('open');return}
 if(a==='change-password')return adminPassword()
 if(a==='account-info')return accountInfo()
 if(a==='quality-summary')return qualityDialog()
 if(a==='account-logout'){
   el.disabled=true
   try{await api('lock',{});location.reload()}
   catch(err){el.disabled=false;modal.querySelector('.form-error').textContent=err.message}
   return
 }
 if(a==='close'){if(!$('#dialog [type=submit]')?.disabled)modal.close();return}
 if(a==='nav')return allowLeave(()=>navigate(val))
 if(a==='accounts')return navigate('accounts',{})
 if(a==='active-list')return navigate('accounts',{tab:'active'})
 if(a==='range'){
   hours=+val
   for(const b of document.querySelectorAll('[data-act=range]')){
     b.classList.toggle('active',b===el);b.setAttribute('aria-pressed',b===el)
   }
   bindChart();return
 }
 if(['kind','jump','dismiss-task','open-results','account-events','clear-account','tab','clear-filters','sort','retry-logs','more'].includes(a))return pageAction(a,id,val,el)
 if(a==='detail')return detail(id)
 if(a==='log')return showLog(id)
 if(a==='download')return download(el)
 if(a==='template-add')return templateDialog(0)
 if(a==='template-edit')return templateDialog(id)
 if(a==='template-delete'){
   const t=(site.templates||[]).find(x=>x.id===id)
   return dialog('删除检测模板',`<div class="warning">将删除模板“${esc(t?.name||id)}”。已有检测记录不会被删除。</div>`,'确认删除',async()=>{await api(site.id+'/templates/delete',{id});modal.close();await refresh(site.id);navigate('templates');notice('检测模板已删除')})
 }
 if(a==='add')return allowLeave(()=>connect(0))
 if(a==='edit')return connect(id)
 if(a==='method')return connect(id,val,Object.fromEntries(new FormData($('#dialog'))))
 if(a==='choose')return id===site.id?navigate('dash'):chooseSite(id)
 if(a==='lock'){await api('lock',{});location.reload();return}
 if(a==='reload'){el.disabled=true;try{await refresh();notice('总览已刷新')}finally{el.disabled=false}return}
 if(a==='cancel'){
   await api(site.id+'/cancel',{});await refresh();return notice('本轮停止派发，进行中的账号将在检测结束后清理')
 }
 if(a==='cleanup'){
   const sid=site.id
   return dialog('核查临时分组','<p>重新读取待核查账号，仅在当前分组完全等于原分组加本次临时组时，移除临时关联。人工变更将保留。</p>','核查并清理',async()=>{
      await api(sid+'/run',{mode:'cleanup'});modal.close();await refresh(sid)
   })
 }
 if(a==='remove'){
   const s=state.sites.find(s=>s.id===id)
   return dialog('移除站点',`<div class="warning">将永久删除本站在 Pulse 内的凭据、策略和记录，不改动 Sub2API。</div>`+field('确认站点名称 · '+esc(s.name),'confirm','','text','required'),'确认移除',async d=>{await api(id+'/remove',d);modal.close();await refresh()})
 }
 if(demo()){
   if(a==='fingerprint'){site.logs.unshift({id:site.logs[0].id+1,ts:time(),kind:'fingerprint',aid:id||2,model:site.policy.model,detail:'示例 · 参考库内排名，不作为迁移条件'});navigate('events');return notice('模拟指纹检测完成，未发送真实请求')}
   if(a==='sample'){
     site.logs.unshift({kind:'sample',aid:id||2,id:site.logs[0].id+1,ts:time(),score:100,ms:825,detail:'示例 · 五项全部通过',model:site.policy.model})
     site.spent++;site.snapshot.synced=time();modal.close();render();return notice('模拟检测完成，未发送真实请求')
   }
   return notice('演示数据不执行远端操作，请先接入站点')
 }
 if(a==='handoff')return dialog('移交人工处理',`<div class="warning">此账号将退出自动复检，全部自动任务暂停。远端分组保持原状。</div>`+field('确认账号编号 '+id,'confirm','','text','required'),'确认移交',async d=>{await api(site.id+'/handoff',{aid:id,...d});modal.close();await refresh()})
 if(a==='pause')return dialog('暂停自动任务？',`<p>暂停定时检测和自动迁移，清空待复核队列。现有分组保持不变。${site.network?.paused?'即使网络恢复，也需手动重新开启定时检测。':''}</p>`+(policyDirty()?'<div class="warning">当前未保存的修改将丢失。</div>':''),'确认暂停',async()=>{await api(site.id+'/pause',{});modal.close();await refresh();notice('已暂停自动任务')})
 if(['sync','sample','review','fingerprint'].includes(a)){
   if(a!=='sync'&&!site.policy.main)return navigate('settings')
   const sid=site.id
   const strategy=site.policy.mode||'random'
   const run=async({template_id,confirmed_group}={})=>{
     const start=site.logs[0]?.id||0
     await api(sid+'/run',{mode:a,strategy,...(id?{aid:id}:{}),template_id,confirmed_group})
     if(site?.id!==sid)return
     jobReceipt=a==='sync'?null:{kind:a,id,sid,start,whole:!id&&a==='sample'&&precision()}
     modal.close();await refresh(sid);if(a==='sync')notice('已提交同步任务')
   }
   if(a==='sample'&&(id||precision()))return targetDialog(a,id,run)
   if(precision()&&a==='fingerprint')return targetDialog(a,id,run)
   if(a==='fingerprint')return dialog('指纹检测','<p>本次最多消耗三次生产组请求。只有三个样本属于同一账号才会离线评分。结果仅记录，不改变分组。</p>','开始检测',async()=>{await run();navigate('events')})
   if(a!=='sync')return dialog(a==='review'?'执行独立复检':'立即检测',`<p>${esc(site.name)} · ${esc(site.policy.model)}</p><div class="warning">将消耗一次真实模型请求。${site.policy.auto?'已授权自动迁移，本次检测可改变分组。':'观察模式不修改分组。'}</div>`,'确认执行',run)
   return run()
 }
}
document.addEventListener('click',e=>{const el=e.target.closest('[data-act]')||(!window.getSelection()?.toString()&&e.target.closest('.listing tbody tr')?.querySelector('[data-act=detail],[data-act=log]'));if(el&&!el.disabled)act(el).catch(err=>notice(err.message,true))})
document.addEventListener('input',e=>{
 if(e.target.id==='search'||e.target.id==='filter')searchChanged(e.target)
 if(e.target.name==='auto')$('#migration').hidden=!e.target.checked
 if(e.target.form?.id==='policy'){
  if(e.target.name==='mode'){
     for(const key of ['enabled','auto','verified'])e.target.form.elements[key].checked=false
     $('#migration').hidden=true
  }
  if(['mode','main','hold','review'].includes(e.target.name)){
     e.target.form.elements.temporary.checked=false;modeFields(e.target.form)
   }else{
     if(e.target.name==='lane')e.target.form.elements.temporary.checked=false
     forecast(e.target.form)
   }
 }
})
document.addEventListener('change',e=>{
 if(e.target.id==='site-switch')Promise.resolve(chooseSite(+e.target.value)).catch(err=>notice(err.message,true))
})
document.addEventListener('submit',async e=>{
 if(e.target.id==='auth-form'){
   e.preventDefault();const data=Object.fromEntries(new FormData(e.target));const setup=state.setupRequired
   try{const creating=setup;await api(setup?'auth/setup':'auth/login',data);await refresh();notice(creating?'账号已创建':'登录成功')}
   catch(err){e.target.querySelector('.form-error').textContent=err.message}
   return
 }
 if(e.target.id!=='policy')return
 e.preventDefault();if(demo())return
 const d=Object.fromEntries(new FormData(e.target))
 for(const k of ['interval','recheck','budget','floor','main','hold','review'])d[k]=Number(d[k])
 for(const k of ['auto','enabled','verified','passive','rapid','auto_fingerprint'])d[k]=!!d[k]
 targetFormData(e.target,d)
 try{await api(site.id+'/policy',d);await refresh(site.id,false);navigate('dash');notice('检测策略已保存')}
 catch(err){policyError(err.message)}
})
setInterval(()=>{if(site&&!demo()&&['dash','accounts','queue'].includes(page)&&!busy()&&!changingInput())refresh(site.id,true,false,true).catch(e=>notice(e.message,true))},30000)
modal.addEventListener('close',()=>{if(!modal.open){modal.classList.remove('inspector');resumeRender()}})
refresh().catch(e=>{if(!modal.open)notice(e.message,true)})
