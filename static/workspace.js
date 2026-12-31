'use strict';

let tab='all', accountFilter=0, orderBy='recent', refreshId=0, jobReceipt=null, pendingRender=false
let logRequest=0, logTimer, logPage=null
const pageMemory=new Map()
const sections={results:['检测结果','sample retest fingerprint'],alerts:['异常与复核','warn error signal skip followup'],all:['全部日志','']}
const filtersForAccounts={all:'全部账号',active:'本轮可测',watch:'需关注',blocked:'暂不可测'}
const isDue=()=>site.policy.auto&&site.holds.some(h=>h.stage==='hold'&&h.due<=time())
function resetUI(){
 limit=10;search='';filter='all';tab=page==='events'?'results':'all';orderBy='recent';accountFilter=0
 logPage=null;logRequest++;clearTimeout(logTimer)
}
function allowLeave(callback){
 if(page!=='settings'||!$('#policy')||!policyDirty())return callback()
 dialog('离开检测策略？','<p>本页还有未保存的更改。离开后会恢复到上次保存的策略。</p>','放弃更改并离开',async()=>{
   modal.close();await callback()
 })
}
function navigate(v,options){
 if(!titles[v])return
 if(page===v&&!options){
  root.classList.remove('open');modal.close();window.scrollTo(0,0)
  return
 }
 if(page==='accounts'||page==='events')pageMemory.set(page,{tab,search,filter,limit,orderBy,accountFilter,y:scrollY})
 page=v;resetUI()
 const prev=pageMemory.get(page)
 if(options) {
    if(options.status)filter=options.status
    if(options.tab)tab=options.tab
    if(options.aid)accountFilter=options.aid
 }else if(prev){
    ;({tab,search,filter,limit,orderBy,accountFilter}=prev)
 }
 modal.close()
 render()
 window.scrollTo(0,!options&&prev?prev.y:0)
}
async function chooseSite(id){
 if(site?.id===id)return
 const old=$('#site-switch')
 if(old){old.value=String(site.id);old.dispatchEvent(new Event('input'))}
 return allowLeave(()=>refresh(id,true,true))
}
let inspectorLogs=[]
function findLog(id){
 return logPage?.items.find(l=>l.id===id)||site.logs.find(l=>l.id===id)||inspectorLogs.find(l=>l.id===id)
}
function finishReceipt(){
 const current=jobReceipt
 if(!current||current.sid!==site.id||current.done||busy())return
 const fresh=site.logs.filter(l=>l.id>current.start&&(!current.id||current.id===l.aid))
 const result=fresh.find(l=>l.kind===(current.kind==='fingerprint'?'fingerprint':current.kind==='review'?'retest':'sample'))
 const skipped=fresh.find(l=>['skip','error'].includes(l.kind))
 current.done=true
 current.error=!!site.error||(!result&&!!skipped)
 current.logId=result?.id||skipped?.id
 const name=current.id?(member(current.id)?.name||'#'+current.id)+' · ':''
 current.label=site.error?'任务未完成，请查看异常信息':current.whole?
    `本轮${site.round?.state==='cancelled'?'已停止':'结束'} · 完成 ${site.round?.done??0} / ${site.round?.total??0} 个账号`:
    name+(result?(result.kind==='fingerprint'?'已生成指纹报告':result.meta?.stage==='custom'?'已收到模板回答':result.score==null?'未评分 · '+result.detail:`检测完成 · ${result.score} 分`):skipped?.detail||'任务结束')
}
function receiptBar(){
 if(!jobReceipt||jobReceipt.sid!==site.id||page==='settings')return ''
 const j=jobReceipt
 const label=j.done?j.label:`${j.id?member(j.id)?.name||'#'+j.id:site.name} · ${j.kind==='fingerprint'?'正在采集指纹':'检测中，请稍候'}`
 const action=!j.done?'':j.whole?btn('open-results','history','查看记录','link'):j.logId&&findLog(j.logId)?btn('log','arrow-up-right','查看结果','link',`data-id="${j.logId}"`):''
 return `<div class="receipt ${j.error?'amber':'teal'}" role="status">${ic(j.done?j.error?'circle-alert':'circle-check':'radar',17)}<span>${esc(label)}</span>${action}${tool('dismiss-task','x','收起任务提示')}</div>`
}
function searchAccounts(){
 const items=acctRows()
 dialog('查找账号',`<label class="search quick-input">${ic('search',18)}<input id="jump" autocomplete="off" placeholder="账号名称、编号或分组" aria-label="查找账号"></label><div class="quick-items" id="jump-items"></div>`)
 const input=$('#jump')
 let pos=0
 const draw=()=>{
   const word=input.value.toLowerCase().trim()
   const matches=items.filter(a=>matchesAccount(a,word)).slice(0,12)
   pos=0
   $('#jump-items').innerHTML=matches.map((a,i)=>btn('detail','',who(a)+status(...kinds[a.k]),'jump-item'+(!i?' marked':''),`data-id="${a.id}"`)).join('')||empty('没有找到账号')
   $('#jump-items').scrollTop=0
 }
 input.oninput=draw
 input.onkeydown=e=>{
   const items=modal.querySelectorAll('.jump-item')
   if(e.isComposing||!items.length)return
   if(e.key==='Enter'){e.preventDefault();items[pos].click();return}
   if(!['ArrowDown','ArrowUp'].includes(e.key))return
   e.preventDefault();items[pos].classList.remove('marked')
   pos=(pos+(e.key==='ArrowDown'?1:-1)+items.length)%items.length
   items[pos].classList.add('marked');items[pos].scrollIntoView({block:'nearest'})
 }
 draw();input.focus()
}
function matchesAccount(a,word){
 return !word||[a.name,'#'+a.id,a.type,...a.groups.map(group)].join(' ').toLowerCase().includes(word)
}
function changingInput(){
 return activePicker||modal.open||root.classList.contains('open')||$('#search:focus')||page==='settings'||document.hidden
}
async function refresh(id=site?.id,redraw=true,switching=false,background=false){
 const request=++refreshId
 const next=await api('state'+(id?'?site='+id:''))
 if(request!==refreshId)return
 const changed=switching||(site&&(next.site?.id||0)!==site.id)
 if(changed){
   page='dash';pageMemory.clear();jobReceipt=null;inspectorLogs=[];resetUI();modal.close();window.scrollTo(0,0)
 }
 state=next
 if(next.authRequired||next.setupRequired){site=null;root.innerHTML=authPage();return}
 site=next.site||(example??=simulate())
 finishReceipt()
 // The user may have opened the picker or mobile menu during the request.
 if(changed||(redraw&&(!background||!changingInput())))render()
 else pendingRender=true
 clearTimeout(jobTimer)
 if(busy())jobTimer=setTimeout(()=>refresh(site.id,true,false,true).catch(e=>notice(e.message,true)),1800)
}
function resumeRender(){
 if(pendingRender&&site&&!changingInput())render()
}
function taskTick(){
 if(!site||demo()||document.hidden)return
 const due=$('[data-next-time]')
 if(due){
  const diff=Math.max(0,site.due-time())
  due.textContent=busy()?'正在执行':site.budgetExhausted?'等待预算释放':diff?'下次巡检 '+Math.floor(diff/60)+' 分 '+String(diff%60).padStart(2,'0')+' 秒':'等待执行'
 }
 const review=$('[data-act=review]')
 if(review)review.disabled=!!busy()||!isDue()
 resumeRender()
}
function pageAction(a,id,val,el){
 if(a==='jump')return searchAccounts()
 if(a==='open-results')return navigate('events',{tab:'results'})
 if(a==='account-events')return allowLeave(()=>navigate('events',{aid:id,tab:'results'}))
 if(a==='clear-account')return navigate('events',{tab})
 if(a==='dismiss-task'){jobReceipt=null;el.closest('.receipt').remove();return}
 if(a==='kind')return navigate('accounts',{status:val})
 if(a==='tab'){
   filter='all';tab=val;limit=10;logPage=null;render();return
 }
 if(a==='clear-filters'){resetUI();render();return}
 if(a==='sort'){
   orderBy=val===orderBy?'recent':val
   $('#rows').innerHTML=listRows(false)
   return
 }
 if(a==='retry-logs')return loadLogs()
 if(a==='more'){
   if(page==='events'&&!demo())return loadLogs(true)
   limit+=30;$('#rows').innerHTML=listRows(page==='events')
 }
}
document.addEventListener('keydown',e=>{
 if(activePicker||modal.open||!site||e.defaultPrevented||e.isComposing)return
 if(e.key==='Escape'){
    if(e.target.id==='search'){e.target.value='';e.target.dispatchEvent(new Event('input',{bubbles:true}));e.target.blur()}
    root.classList.remove('open')
 }
 if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='k'){e.preventDefault();searchAccounts()}
})
document.addEventListener('visibilitychange',resumeRender)
window.addEventListener('beforeunload',e=>{
 if(page==='settings'&&$('#policy')&&policyDirty()){e.preventDefault();e.returnValue=true}
})
setInterval(taskTick,1000)

function roundPanel(){
 if(!['dash','accounts','queue'].includes(page))return ''
 const p=site.policy,r=site.round
 const active=precision()&&r?.state==='running',stopping=active&&r.cancel
 const pool=site.snapshot.accounts.filter(a=>productionMember(a))
 const priority=activePriority()
 const targets=precision()?pool.filter(a=>p.priority_mode==='all'||a.priority==null||a.priority===priority):pool
 if(!p.main||(!active&&page==='queue'))return ''
 const progress=active?`<div class="run-meter"><i style="width:${Math.min(100,100*r.done/Math.max(1,r.planned))}%"></i></div>`:''
 const scope=precision()?`${targets.length} 个可测账号 · ${p.priority_mode==='all'?'所有优先级':'当前优先级 '+(priority??'–')}`:`生产组 ${targets.length} 个可用`
 const last={partial:'部分完成',complete:'已完成',failed:'已中止',interrupted:'已中断',cancelled:'已取消',skipped:'已跳过'}
 const note=precision()&&!p.temporary?'需重新授权临时加组':active?`${stopping?'清理中':'本轮检测中'} ${r.done} / ${r.planned}`:scope
 return `<div class="round-panel${active?' running':''}">
 <div class="monitor-scope">${ic('radar',16)}<b>${esc(precision()?'精准巡检':'随机抽样')}</b><span>${esc(note)}</span>${progress}</div>
 ${!active&&precision()&&r?`<span class="last-run" title="开始于 ${stamp(r.started,true)} · 失败 ${r.failed} 个">上次${last[r.state]||'检测'} ${r.done}/${r.total}</span>`:''}
 ${!active&&p.enabled&&!site.network?.paused&&site.due?`<span class="next-run">${ic('timer',15)}<span data-next-time></span></span>`:''}
 ${active?btn('cancel','pause',stopping?'等待清理':'停止本轮','border',stopping?'disabled':''):''}
 ${page==='dash'?qualitySummary():''}</div>`
}

function acctRows(){
 const latest=new Map(),review=new Map(site.holds.map(h=>[h.aid,h]))
 if(!site.analytics){
   for(const l of scores())if((!l.meta||l.meta.stage==='standard'&&l.meta.confirmed)&&!latest.has(l.aid))latest.set(l.aid,l)
 }
 const priority=activePriority()
 return site.snapshot.accounts.map(a=>{
   const l=site.analytics?site.analytics.latest[a.id]:latest.get(a.id),h=review.get(a.id)
   const q=site.quality?.[a.id]
   const active=productionMember(a)&&(!precision()||site.policy.priority_mode==='all'||a.priority==null||a.priority===priority)
   const flagged=q?.stage||l?.meta?.reason||(l?.score!=null&&l.score<=50)||demo()&&l&&l.score<100
   const k=h||a.groups.includes(site.policy.hold)||a.groups.includes(site.policy.review)?'iso':!a.ready?'blocked':flagged?'watch':l?.score==null?'none':'ok'
   return {...a,l,h,k,active}
 })
}

function dashboard(){
 const stats=site.analytics,ac=acctRows(),p=site.policy
 const valid=stats?[]:scores().filter(l=>l.score!=null&&l.ts>=time()-86400)
 const avg=stats?stats.avg:mean(valid.map(l=>l.score)),n=stats?.n??valid.length
 const watch=ac.filter(a=>a.k==='watch').length,blocked=ac.filter(a=>a.k==='blocked').length
 const waiting=Object.values(site.quality||{}).filter(q=>q.stage).length
 const available=ac.filter(a=>a.active).length
 const kpi=(label,value,note,icon,tone,action,attr='',meter='')=>
   btn(action,'',`<span class="top"><span class="iconbox">${ic(icon,17)}</span>${label}${ic('arrow-up-right',15)}</span>
   <span class="value">${value}</span><small>${esc(note)}</small>${meter}`,'kpi '+tone,attr)
 const cap=site.policy.budget
 const meter=`<span class="budget-meter"><i style="width:${Math.min(100,100*site.spent/Math.max(1,cap))}%"></i></span>`
 const refs=stats?.ranges[24].map(v=>v.avg).filter(v=>v!=null)||valid.slice(0,12).map(x=>x.score).reverse()
 return `<div class="kpis">
 ${kpi('平均质量分',fmt(avg,1)+'<em>/ 100</em>',`近 24 小时 · ${fmt(n)} 次有效检测`,'gauge','teal','open-results','',mini(refs,colors.teal,'score'))}
 ${kpi('本轮可测',fmt(available)+'<em>/ '+fmt(ac.length)+' 个</em>',`${blocked} 个暂不可测 · ${site.holds.length} 个隔离任务`,'users','blue','active-list')}
 ${kpi('需关注账号',fmt(watch)+'<em>个</em>',waiting?`${waiting} 个等待复核`:'暂无待复核任务','shield-alert',watch?'amber':'teal','kind','data-val="watch"')}
 ${kpi('24 小时请求',fmt(site.spent)+'<em>/ '+fmt(cap)+'</em>',`剩余 ${fmt(Math.max(0,cap-site.spent))} 次`,'activity','slate','nav','data-val="settings"',meter)}
 </div>
 <div class="graphs"><article class="trend"><div class="panel-title"><h2>质量趋势</h2><div class="segment">${[[6,'6 小时'],[24,'24 小时'],[168,'7 天']].map(([v,l])=>btn('range','',l,v===hours?'active':'',`aria-pressed="${v===hours}" data-val="${v}"`)).join('')}</div></div>
 <div class="legend"><i></i>标准题均分<span></span>低分阈值 50</div><div id="plot" tabindex="0" aria-label="标准题均分，左右方向键查看各时段"></div></article>
 <article class="dist"><div class="panel-title"><h2>账号状态</h2>${tool('accounts','arrow-up-right','查看全部账号')}</div>${donut(ac)}</article></div>
 ${list(false,true)}`
}
function list(events=false,short=false){
 if(short)return `<article class="listing"><div class="panel-title"><h2>近期账号状态</h2>${btn('accounts','','查看全部'+ic('chevron-right',14),'link')}</div><div id="rows">${listRows(false,true)}</div></article>`
 const entries=events?null:acctRows()
 const tabs=Object.entries(events?sections:filtersForAccounts).map(([key,label])=>{
    const n=events?'':entries.filter(a=>matchesTab(a,key)).length
    return btn('tab','',(events?label[0]:label)+(events?'':`<span>${n}</span>`),tab===key?'current':'',`data-val="${key}" aria-pressed="${tab===key}"`)
 }).join('')
 const allowed=events&&sections[tab]?.[1]?.split(' ')
 const options=Object.entries(events?types:kinds).filter(([v])=>!events||!sections[tab][1]||allowed.includes(v))
 const account=events&&accountFilter?btn('clear-account','users',`<span>${esc(member(accountFilter)?.name||'#'+accountFilter)}</span>`+ic('x',14),'account-filter','title="清除账号筛选"'):''
 return `<article class="listing full-list"><div class="list-bar">
 <div class="view-tabs">${tabs}</div>
 <div class="tools"><label class="search">${ic('search',16)}<input type="search" maxlength="200" autocomplete="off" id="search" aria-label="${events?'搜索检测记录':'搜索账号'}" placeholder="${events?'账号、模型、请求 ID':'账号、编号、分组'}" value="${esc(search)}"></label>
 <select id="filter" aria-label="筛选"><option value="all">全部${events?'类型':'状态'}</option>${options.map(([v,l])=>`<option value="${v}" ${filter===v?'selected':''}>${events?l:l[0]}</option>`).join('')}</select></div></div>
 ${account?`<div class="account-pin">当前账号 ${account}</div>`:''}
 <div id="rows">${listRows(events,false)}</div></article>`
}
function matchesTab(a,key){return key==='all'||key==='active'&&a.active||a.k===key}
function shortDate(ts){
 if(!ts)return '–'
 return stamp(ts,new Date(ts*1000).toDateString()!==new Date().toDateString())
}
function accountGrid(selected,short){
 const sort=(key,text)=>short?text:btn('sort','',text+(orderBy===key?ic(key==='recent'?'chevron-down':'chevron-right',13):''),'sort'+(orderBy===key?' sorted':''),`data-val="${key}" title="${key==='recent'?'最近检测优先':key==='score'?'低分优先':'优先级数字小的在前'}"`)
 return table([sort('priority','账号'),'状态',sort('score','质量分'),'所在分组',sort('recent','最近标准检测'),'操作'],selected.map(a=>[
   who(a),accountStatus(a),qualityPoints(a),
   `<span class="cell-group" title="${esc(a.groups.map(group).join(' / '))}">${esc(a.groups.map(group).join(' / ')||'未分组')}</span>`,
   `<span class="cell-date">${shortDate(a.l?.ts)}</span>${a.l?.ms?`<small>${fmt(a.l.ms)} ms</small>`:''}`,
   preciseTools(a)+tool('detail','chevron-right','账号详情',`data-id="${a.id}"`)
 ]))
}
function eventGrid(selected){
 return table(['发生时间','检测类型','账号','质量分','结果摘要',''],selected.map(l=>[
   shortDate(l.ts),
   status(l.kind==='sample'&&l.meta?.stage?qualityStages[l.meta.stage]||types.sample:types[l.kind]||l.kind,l.kind==='error'?'rose':['warn','signal'].includes(l.kind)?'amber':l.kind==='sample'?'teal':'blue'),
   `<span class="event-name">${esc(member(l.aid)?.name||(l.aid?'#'+l.aid:'–'))}</span>`,points(l.score),
   `<div class="truncate" title="${esc(l.detail)}">${esc(l.detail)}</div>`,
   tool('log','chevron-right','记录详情',`data-id="${l.id}"`)
 ]))
}
function listRows(events,short=false){
 const word=search.trim().toLowerCase()
 let rows=[],selected,total
 if(events){
   if(!demo()){
     if(!logPage)return '<div class="empty" role="status">正在读取检测记录…</div>'
     selected=logPage.items;total=logPage.total
   }else{
     rows=site.logs.filter(l=>(!accountFilter||l.aid===accountFilter)&&(tab==='all'||sections[tab][1].split(' ').includes(l.kind))&&(filter==='all'||l.kind===filter)&&(!word||[l.detail,l.model,l.aid,l.rid,l.id,member(l.aid)?.name].join(' ').toLowerCase().includes(word)))
   }
 }else{
   const recent=(a,b)=>(b.l?.ts||0)-(a.l?.ts||0)
   rows=acctRows().filter(a=>short||matchesTab(a,tab)&&(filter==='all'||filter===a.k)&&matchesAccount(a,word)).sort((a,b)=>{
     if(short)return Number(b.k==='watch')-Number(a.k==='watch')||recent(a,b)
     if(orderBy==='priority')return (a.priority??1)-(b.priority??1)||recent(a,b)
     if(orderBy==='score')return (a.l?.score??101)-(b.l?.score??101)||recent(a,b)
     return recent(a,b)
   })
 }
 selected??=rows.slice(0,short?5:limit);total??=rows.length
 if(!total){
   const filtered=!short&&(word||filter!=='all'||accountFilter||tab!==(events?'results':'all'))
   return `<div class="empty">${ic(filtered?'search':'database',24)}${filtered?'没有符合条件的记录':events?'暂无检测结果':'暂无账号'}${filtered?btn('clear-filters','','清除筛选','link'):''}</div>`
 }
 return `<div class="${events?'event-grid':'account-grid'}">${events?eventGrid(selected):accountGrid(selected,short)}</div>`+
  (short?'':`<div class="foot"><small>已显示 ${fmt(selected.length)} / ${fmt(total)} ${events?'条记录':'个账号'}</small>${(events&&!demo()?logPage.more:selected.length<total)?btn('more','chevron-down','加载更多','link'):''}</div>`)
}
async function loadLogs(more=false){
 clearTimeout(logTimer)
 const target=$('#rows')
 if(demo()||!target||page!=='events')return
 const request=++logRequest
 const sid=site.id
 const q=new URLSearchParams({view:tab,limit:more?30:Math.min(500,Math.max(30,limit))})
 if(filter!=='all')q.set('kind',filter)
 if(accountFilter)q.set('aid',accountFilter)
 if(search.trim())q.set('q',search.trim())
 if(more&&logPage?.items.length){
    q.set('before',logPage.items.at(-1).id)
    const b=target.querySelector('[data-act=more]')
    if(b){b.disabled=true;b.textContent='正在加载…'}
 }
 const current=()=>request===logRequest&&sid===site?.id&&page==='events'&&target.isConnected
 try{
   const response=await api(`${sid}/logs?${q}`)
   if(!current())return
   const items=more?[...logPage.items,...response.logs]:response.logs
   logPage={items,total:more?logPage.total:response.total,more:response.more}
   limit=items.length
   target.innerHTML=listRows(true)
 }catch(err){
   if(current())target.innerHTML=`<div class="empty">${esc(err.message)}${btn('retry-logs','refresh-cw','重新读取','border')}</div>`
 }
}
function searchChanged(el){
 search=$('#search').value;filter=$('#filter').value;limit=10
 if(el.id==='filter'&&page==='accounts'&&filter!=='all'&&tab!=='all'){
   tab='all'
   document.querySelectorAll('.view-tabs button').forEach(b=>{
     b.classList.toggle('current',b.dataset.val===tab)
     b.setAttribute('aria-pressed',b.dataset.val===tab)
   })
 }
 if(page==='events'&&!demo()){
   logRequest++;logPage=null;clearTimeout(logTimer)
   logTimer=setTimeout(()=>loadLogs(),el.id==='search'?220:0)
 }
 $('#rows').innerHTML=listRows(page==='events')
}
async function download(el){
 const sid=site.id
 const logs=demo()?[...site.logs]:[]
 const original=el.innerHTML
 el.disabled=true
 try{
   let more=!demo()
   while(more){
     el.textContent='导出中 · '+fmt(logs.length)
     const data=await api(`${sid}/logs?limit=500${logs.length?'&before='+logs.at(-1).id:''}`)
     if(!el.isConnected||site?.id!==sid)return
     logs.push(...data.logs);more=data.more&&data.logs.length>0
   }
   const url=URL.createObjectURL(new Blob([JSON.stringify(logs,null,2)],{type:'application/json'}))
   const a=document.createElement('a');a.href=url;a.download=(demo()?'demo':'pulse')+'-logs.json';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000)
   notice(`已导出 ${fmt(logs.length)} 条记录`)
 }finally{el.disabled=false;el.innerHTML=original}
}
