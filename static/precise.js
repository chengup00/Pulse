'use strict';

function precision(){ return site.policy.mode==='precise' }
function productionMember(a,p=site.policy){
 const excluded=[p.hold,p.review,...(p.slots||[])].filter(Boolean)
 return a.ready&&a.platform==='openai'&&a.groups.includes(p.main)&&!a.groups.some(g=>excluded.includes(g))
}
function activePriority(p=site.policy){
 const pool=site.snapshot.accounts.filter(a=>productionMember(a,p))
 return pool.length?Math.min(...pool.map(a=>a.priority||1)):null
}
function preciseMember(a,p=site.policy){
 return productionMember(a,p)&&(p.priority_mode==='all'||a.priority==null||a.priority===activePriority(p))
}
function preciseTools(a){
 if(!productionMember(a))return ''
 const extra=`data-id="${a.id}" ${busy()||site.bindings?.length?'disabled':''}`
 const single=btn('sample','play','单独检测','link single-test',extra)
 return single+(precision()?tool('fingerprint','scan-line','检测此账号模型指纹',extra):'')
}
function pendingPanel(){
 const leases=site.bindings||[]
 if(!leases.length)return ''
 return `<div class="bind-panel ${busy()?'message':'warning'}"><span>${busy()?'临时检测任务':'待核查的临时关联'} · ${leases.map(h=>`账号 #${h.aid} → 组 #${h.gid}`).join('，')}</span>
 ${busy()?'':btn('cleanup','shield-check','核查清理','border')}</div>`
}
function extraModeSettings(){
 const p=site.policy
 return `<h2>${ic('radar',18)}检测方式</h2><div class="pick-mode">
 ${[['random','随机抽样','activity','每次随机检测一个账号'],['precise','逐账号精准检测','scan-line','逐个检测或指定账号']].map(([v,t,i,note])=>`<label><input type="radio" name="mode" value="${v}" ${(p.mode||'random')===v?'checked':''}><span>${ic(i,18)} ${t}<i></i><small>${note}</small></span></label>`).join('')}
 </div><hr>`
}
function priorityField(p){
 return `<div class="field priority-field" id="priority-field">
   <span>整轮检测优先级</span>
   <select name="priority_mode" aria-label="整轮检测优先级">
    <option value="active" ${p.priority_mode!=='all'?'selected':''}>当前生效优先级 · 推荐</option>
    <option value="all" ${p.priority_mode==='all'?'selected':''}>所有优先级</option>
   </select>
   <small>先排除限流等不可用账号，再按优先级巡检。手动单独检测可直接选择可用的备用账号。</small>
 </div>`
}
function laneSettings(){
 const p=site.policy
 return `<section id="lane-settings" ${precision()?'':'hidden'}><hr>
 <div class="lane-head"><h2>独立检测组</h2><small>单组串行 · 最多 5 组并行</small></div>
 <small>检测期间保留原分组。即使关闭自动迁移，也会临时加入和退出所选组，需 accounts.groups 权限。</small>
 <div id="lanes"></div>
 <label class="accept"><input type="checkbox" name="temporary" ${p.temporary?'checked':''}>允许临时加组和清理。已确认组间隔离、无回退、检测组仅供本平台使用，管理权限覆盖相关分组。</label>
 </section>`
}
function modeFields(form,initial=false){
 const read=k=>form.elements[k].value
 const targeted=read('mode')==='precise'
 const main=+read('main'),hold=+read('hold'),review=+read('review')
 $('#lane-settings').hidden=!targeted
 $('#priority-field').hidden=!targeted
 $('#rapid-options').hidden=!targeted
 $('#random-review-note').hidden=targeted
 form.elements.primary.closest('label').hidden=targeted
 $('#freq-name').textContent=targeted?'每轮起始间隔':'抽样间隔'
 $('#model-note').textContent=targeted?'模型列表参考生产组。精准检测使用独立检测组密钥，请确认该组也能调用所选模型。':'选择生产组后可展开模型列表，支持搜索和直接输入自定义模型 ID。'
 for(const [field,key,saved] of [['primary','main',site.hasMain],['secondary','review',site.hasReview]]){
   form.elements[field].placeholder=saved&&+read(key)===site.policy[key]?'已加密保存，留空保留':'普通模型 API Key'
 }
 const base=site.snapshot.groups.filter(g=>g.status==='active'&&g.platform==='openai'&&g.id!==main&&g.id!==hold)
 const before=Array.from(form.querySelectorAll('[name=lane]:checked'),e=>Number(e.value))
 const chosen=initial?site.policy.slots||[]:before.filter(id=>base.some(g=>g.id===id))
 const keep=new Map([...form.querySelectorAll('.slot-secret')].map(el=>[el.name,el.value]))
 const ready=base.filter(g=>!g.fallback&&!site.snapshot.accounts.some(a=>a.groups.includes(g.id)))
 const selected=chosen.length?chosen:[ready.find(g=>g.id===review)?.id]
 $('#lanes').innerHTML=base.map(g=>{
   const count=site.snapshot.accounts.filter(a=>a.groups.includes(g.id)).length
   const id=g.id,blocked=count||g.fallback,checked=!blocked&&selected.includes(id)
   const known=site.savedSlots?.includes(String(id))
   return `<div class="lane">
    <label class="lane-pick"><input type="checkbox" name="lane" value="${id}" ${checked?'checked':''} ${blocked?'disabled':''}>
     <span>${esc(g.name)} <small>#${id} · ${count?'已有 '+count+' 个账号':'空闲'}</small></span></label>
    ${blocked?status(g.fallback?'跨组回退':'已占用','amber'):id===review?'<small>复用独立复检密钥</small>':`<input aria-label="检测组 ${id} 密钥" class="slot-secret" type="password" autocomplete="off" name="lane-${id}" placeholder="${known?'已加密保存，留空保留':'本组专用普通 API Key'}">`}
   </div>`
 }).join('')||'<div class="warning">暂无可用检测组</div>'
 for(const el of form.querySelectorAll('.slot-secret'))el.value=keep.get(el.name)||''
 forecast(form)
}
function forecast(form){
 const val=k=>Number(form.elements[k].value)
 const slots=[...form.querySelectorAll('[name=lane]:checked')].map(e=>+e.value)
 for(const el of form.querySelectorAll('.slot-secret'))el.disabled=!slots.includes(+el.name.slice(5))
 const rule={main:val('main'),hold:val('hold'),review:val('review'),slots,priority_mode:form.elements.priority_mode.value}
 const count=site.snapshot.accounts.filter(a=>preciseMember(a,rule)).length
 const targeted=form.elements.mode.value==='precise'
 const rapid=targeted&&form.elements.rapid.checked
 $('#fingerprint-option').hidden=!rapid
 const daily=(targeted?count:1)*Math.ceil(1440/Math.max(1,val('interval')))
 const budget=val('budget'),box=$('#forecast')
 const invalid=targeted&&(!slots.length||slots.length>5)
 $('#estimate').classList.toggle('limited',daily>budget||invalid)
 $('#day-count').textContent=fmt(daily)+' 次'
 $('#day-meter').style.width=Math.min(100,100*daily/Math.max(1,budget))+'%'
 const warn=daily>budget?`高于 ${fmt(budget)} 次上限，额度用完将暂停。`:
   rapid?`不含隔离复检和异常复核。每次异常最多追加 ${form.elements.auto_fingerprint.checked?5:2} 次请求。`:'未计入指纹和复检请求。'
 box.textContent=(targeted?`${count} 个可测账号 · ${slots.length} 个检测组。`:'按当前间隔定时运行。')+(invalid?'请选择 1 至 5 个检测组。':warn)
}
function targetFormData(form,d){
 const names=d.mode==='precise'?[...form.querySelectorAll('[name=lane]:checked')].map(e=>e.value):[]
 if(d.mode==='precise')delete d.primary
 d.slots=names.map(Number)
 d.slotKeys=Object.fromEntries(names.map(k=>[k,d['lane-'+k]||'']))
 for(const k of Object.keys(d))if(k.startsWith('lane'))delete d[k]
 d.temporary=d.mode==='precise'&&!!d.temporary
}
function targetDialog(kind,id,run){
 const p=site.policy
 if(precision()&&!p.temporary)return notice('请先在检测策略中确认临时分组授权',true)
 if(site.bindings?.length)return notice('请先核查未清理的临时关联',true)
 const finger=kind==='fingerprint'
 const target=id?member(id):null
 if(id&&(!target||!productionMember(target)))return notice('该账号当前不可检测，请同步账号后重试',true)
 const total=target?1:site.snapshot.accounts.filter(a=>preciseMember(a)).length
 if(!total)return notice('暂时没有符合条件的账号',true)
 const cost=finger?3:Math.min(total,Math.max(0,p.budget-site.spent))
 if(!cost||cost>p.budget-site.spent)return notice('近 24 小时剩余预算不足',true)
 const name=target?esc(target.name)+' · #'+id:'生产组 '+total+' 个可测账号'+(p.priority_mode==='all'?' · 所有优先级':` · 当前优先级 ${activePriority()}`)
 let route='检测时保留原组，临时加入检测组，结束后清理。'
 let consent=''
 if(target&&!precision()){
   const {groups,accounts}=site.snapshot
   const main=groups.find(g=>g.id===p.main)
   const shared=accounts.some(a=>a.id!==id&&a.groups.includes(p.main))
   if(!shared&&main&&!main.fallback){
     route='生产组只有此账号，直接使用生产组检测。'
   }else{
     const review=groups.find(g=>g.id===p.review)
     if(!site.hasReview||!review||review.fallback||review.status!=='active'){
       return notice('请在检测策略中配置无跨组回退的独立复检组和专用密钥，无需切换巡检模式',true)
     }
     if(accounts.some(a=>a.groups.includes(p.review)))return notice('独立复检组已被占用，未发起检测',true)
     route=`仅本次临时加入独立复检组「${esc(review.name)}」(#${p.review})，保留原分组，结束后清理。`
     consent=`<label class="accept"><input type="checkbox" required name="confirmed_group" value="${p.review}">确认复检组专用、密钥独立且无跨组回退，允许本次临时加组和清理。</label>`
   }
 }
 const outcome=finger?'指纹排名仅供参考。':p.auto?'标准题连续低分可能触发自动隔离。':'不会自动隔离账号。'
 const choices=!finger&&target?`<label class="field"><span>检测模板</span><select name="template_id"><option value="">标准质量题 · 自动评分</option>${(site.templates||[]).map(t=>`<option value="${t.id}">${esc(t.name)} · 自定义回答</option>`).join('')}</select></label>`:''
 dialog(finger?'指定账号指纹检测':target?'单独检测此账号':'开始逐账号检测',
   `<div><div class="test-recap"><strong>${name}</strong><span>最多 ${cost} 次真实模型请求</span></div>
    <div class="test-meta">${ic('cpu',15)}<span>${esc(p.model)}</span> · 推理强度 ${esc(p.reasoning_effort||'上游默认')}</div></div>
    ${choices}${choices?'<div class="template-preview"><small>题目预览</small><pre>五道动态题将在检测时生成，涵盖逻辑、代码、数学、指令和数据处理。</pre></div>':''}
    <div class="warning"><div>${route}<br><span id="test-outcome">${outcome}</span></div></div>${consent}`,
   finger?'检测指纹':'开始检测',async form=>{
     await run({template_id:Number(form.template_id)||undefined,confirmed_group:Number(form.confirmed_group)||undefined})
     if(!target||finger)navigate(finger?'events':'dash')
   })
 if(choices)$('#dialog [name=template_id]').onchange=e=>{
   $('#dialog .template-preview pre').textContent=site.templates?.find(t=>t.id===Number(e.target.value))?.prompt||'五道动态题将在检测时生成，涵盖逻辑、代码、数学、指令和数据处理。'
   $('#test-outcome').textContent=e.target.value?'自定义模板只记录回答，不评分、不自动隔离。':outcome
 }
}
