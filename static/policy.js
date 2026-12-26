'use strict';

const policyInitial = new WeakMap()
const policySections = [
  ['source','network','模型分组'], ['schedule','timer','定时预算'],
  ['checks','activity','异常复核'], ['restore','shield-check','隔离恢复']
]

function policyPage(){
 const p=site.policy, counts=new Map()
 for(const a of site.snapshot.accounts)for(const gid of a.groups)counts.set(gid,(counts.get(gid)||0)+1)
 const groups=site.snapshot.groups.filter(g=>g.platform==='openai'&&g.status==='active')
 const select=(name,label)=>`<div class="field"><span>${label}</span>
   <select name="${name}" aria-label="${label}" ${name==='main'?'required':''}>
   <option value="">${name==='main'?'请选择生产组':'未选择'}</option>
   ${groups.map(g=>`<option value="${g.id}" data-name="${esc(g.name)}" data-size="${counts.get(g.id)||0}" ${p[name]===g.id?'selected':''}>${esc(g.name)} · #${g.id}</option>`).join('')}
   </select></div>`
 const key=(name,label,saved)=>field(`<span class="key-label">${ic('key-round',14)}${label}</span>`,name,'','password',
   `placeholder="${saved?'已加密保存，留空保留':'普通模型 API Key'}"`)
 const quantity=(name,label,unit,min,max)=>`<label class="field">
   <span ${name==='interval'?'id="freq-name"':''}>${label}</span>
   <div class="unit-field"><input type="number" inputmode="numeric" name="${name}" value="${p[name]}" required min="${min}" max="${max}"><em>${unit}</em></div></label>`
 return `<form id="policy" class="policy" novalidate>
   <div class="policy-jumps" role="navigation" aria-label="快速定位检测策略">
     ${policySections.map(([id,icon,text])=>`<button type="button" aria-controls="policy-${id}" data-policy-jump="${id}">${ic(icon,16)}${text}</button>`).join('')}
     <small>${ic('lock',14)}密钥在本机加密保存</small>
   </div>
   <fieldset ${demo()?'disabled':''}>
    <div class="policy-layout">
     <div class="policy-stack">
      <article class="settings-card" id="policy-source">
       <p class="policy-help" id="policy-mode-note" role="status" hidden>切换方式会取消勾选定时检测和自动迁移，请在保存前核对这两个开关。</p>
       ${extraModeSettings()}
       <h2>${ic('network',18)}模型与分组</h2>
       <div class="form-grid">
        ${select('main','生产组')}${modelField(p)}${effortField(p)}
        ${key('primary','生产组检测密钥',site.hasMain)}${priorityField(p)}
       </div>
       <div class="model-hint">${ic('circle-alert',15)}<span id="model-note"></span></div>
       ${laneSettings()}
      </article>
      <article class="settings-card" id="policy-restore">
       <h2>${ic('shield-check',18)}隔离与恢复</h2>
       ${toggle('auto','允许自动迁移账号',p.auto)}
       <p class="policy-help">同一账号在同一路由上 1 小时内连续 3 次得分 ≤ 50，且通过保护检查后才隔离。连续 2 次复检满分后恢复。手动移入隔离组的账号不会自动加入复检。</p>
       <div class="form-grid">
        ${select('hold','隔离组')}${select('review','独立复检组')}
        ${key('secondary','独立复检密钥',site.hasReview)}
        ${quantity('recheck','隔离复检间隔','分钟',3,1440)}${quantity('floor','生产组最低保留','个',1,5000)}
       </div>
       <p class="policy-help" id="policy-review-note">要在随机模式下指定生产组中的某个账号检测，可在这里配置独立复检组及其专用密钥。</p>
       <section id="migration" ${p.auto?'':'hidden'}>
        <div class="warning">${ic('triangle-alert',16)}手动标准检测也可能触发迁移。首次开启前，请在关闭自动迁移时保存策略并完成一次有效检测。</div>
        <label class="accept"><input type="checkbox" name="verified" ${p.verified?'checked':''}>已核实分组隔离与密钥归属、无跨组回退、授权覆盖所有关联分组，复检组仅供平台使用。</label>
       </section>
      </article>
     </div>
     <div class="policy-stack">
      <article class="settings-card" id="policy-schedule">
       <h2>${ic('timer',18)}定时与预算</h2>
       ${toggle('enabled','启用定时检测',p.enabled)}
       <div class="form-grid">
        ${quantity('interval','抽样间隔','分钟',1,1440)}
        ${quantity('budget','24 小时请求上限','次',1,5000)}
       </div>
       <div class="policy-intervals" role="group" aria-label="快速设置检测间隔">
        ${[5,15,30,60].map(n=>`<button type="button" data-policy-minutes="${n}">${n} 分钟</button>`).join('')}
       </div>
       <div class="estimate" id="estimate">
        <div>每日预计请求<b id="day-count"></b></div>
        <span><i id="day-meter"></i></span><small id="forecast"></small>
       </div>
       <p class="policy-help">近 24 小时已用 ${fmt(site.spent||0)} 次，手动检测与自动任务共用上限。</p>
      </article>
      ${qualitySettings(p)}
     </div>
    </div>
   </fieldset>
   <div class="foot">
    <div class="policy-error" role="alert" hidden></div>
    <div class="policy-status" role="status"></div>
    ${demo()?btn('add','plus','接入真实站点','primary'):
      btn('pause','pause','暂停自动任务','border')+`<button class="primary" type="submit">${ic('check',16)}保存策略</button>`}
   </div>
 </form>`
}

function policyDirty(){
 const form=$('#policy')
 return !!form && policyInitial.has(form) && !demo() && policyInitial.get(form)!==JSON.stringify([...new FormData(form)])
}

function policyUpdate(form){
 const dirty=policyDirty()
 const status=form.querySelector('.policy-status')
 status.classList.toggle('pending',dirty)
 const state=demo()?'演示模式':dirty?'有未保存的更改':site.policy.main?'已保存':'待配置'
 if(status.textContent!==state)status.innerHTML=ic(dirty?'pencil':demo()?'flask-conical':site.policy.main?'circle-check':'settings-2',15)+state
 for(const b of form.querySelectorAll('[data-policy-minutes]')){
   b.setAttribute('aria-pressed',b.dataset.policyMinutes===form.elements.interval.value)
 }
 $('#policy-review-note').hidden=form.elements.mode.value==='precise'||form.elements.auto.checked
}

function policyError(message,control=null){
 const form=$('#policy')
 if(!form)return
 const save=form.querySelector('[type=submit]')
 if(save&&save.disabled){
   save.disabled=false
   save.innerHTML=ic('check',16)+'保存策略'
   form.querySelector('fieldset').inert=false
   form.querySelector('[data-act=pause]').disabled=false
   form.removeAttribute('aria-busy')
 }
 const box=form.querySelector('.policy-error')
 box.hidden=!message
 box.textContent=message||''
 for(const el of form.querySelectorAll('[aria-invalid]')){
   el.removeAttribute('aria-invalid')
   el.removeAttribute('aria-describedby')
 }
 if(!control)return
 const target=control.hidden?form.querySelector(`[data-picker="${control.name}"]`):control
 box.id='policy-error'
 target.setAttribute('aria-invalid','true')
 target.setAttribute('aria-describedby',box.id)
 target.focus({preventScroll:true})
 target.scrollIntoView({block:'center'})
}

function policyIssue(form){
 const f=form.elements, precise=f.mode.value==='precise', auto=f.auto.checked
 const hasKey=(name,group,saved)=>f[name].value.trim()||(saved&&+f[group].value===site.policy[group])
 if(!f.main.value)return ['请选择生产组。',f.main]
 if(!f.model.value.trim())return ['请选择或输入检测模型。',f.model]
 if(!precise&&!hasKey('primary','main',site.hasMain))return ['请填写生产组的普通模型密钥。',f.primary]
 if(f.hold.value===f.main.value)return ['隔离组和生产组不能相同。',f.hold]
 if(f.review.value&&[f.main.value,f.hold.value].includes(f.review.value))return ['独立复检组需要与生产组和隔离组分开。',f.review]
 const lanes=[...form.querySelectorAll('[name=lane]:checked')]
 if(precise){
   if(lanes.length<1||lanes.length>5)return ['请选择 1 至 5 个空闲检测组。',form.querySelector('[name=lane]:enabled')||f.temporary]
   for(const lane of lanes){
     const secret=f['lane-'+lane.value]
     if(secret&&!secret.value.trim()&&!site.savedSlots?.includes(lane.value))return ['请填写检测组 #'+lane.value+' 的专用密钥。',secret]
   }
   if(!f.temporary.checked)return ['请先核实检测组配置并确认临时加组授权。',f.temporary]
 }
 if(auto&&!f.hold.value)return ['自动迁移需要选择隔离组。',f.hold]
 if(auto&&!f.review.value)return ['自动迁移需要选择独立复检组。',f.review]
 if((auto||(precise&&lanes.some(l=>l.value===f.review.value)))&&!hasKey('secondary','review',site.hasReview)){
   return ['请填写独立复检组的专用密钥。',f.secondary]
 }
 if(auto&&!f.verified.checked)return ['请核实并确认分组隔离和密钥归属。',f.verified]
 for(const el of form.querySelectorAll('input[type=number]')){
   if(!el.validity.valid)return [el.closest('label').querySelector('span').textContent+'应为 '+el.min+' 至 '+el.max+' 的整数。',el]
 }
}

function bindPolicy(form){
 if(!form||policyInitial.has(form))return
 form.querySelector('.quality-settings').id='policy-checks'
 for(const [id] of policySections)$('#policy-'+id).tabIndex=-1
 policyInitial.set(form,JSON.stringify([...new FormData(form)]))
 const refresh=()=>queueMicrotask(()=>{if(form.isConnected)policyUpdate(form)})
 const update=()=>{if(!form.hasAttribute('aria-busy'))policyError('');refresh()}
 form.addEventListener('input',e=>{
   if(e.target.name==='mode')$('#policy-mode-note').hidden=false
   update()
 })
 form.addEventListener('change',update)
 form.addEventListener('keydown',e=>{if(e.key==='Escape')requestAnimationFrame(refresh)})
 form.addEventListener('click',e=>{
   const item=e.target.closest('[data-policy-jump],[data-policy-minutes]')
   if(!item)return
   if(item.dataset.policyJump){
     const section=$('#policy-'+item.dataset.policyJump)
     section.focus({preventScroll:true})
     section.scrollIntoView({block:'start',behavior:matchMedia('(prefers-reduced-motion: reduce)').matches?'instant':'smooth'})
   }else{
     form.elements.interval.value=item.dataset.policyMinutes
     form.elements.interval.dispatchEvent(new Event('input',{bubbles:true}))
   }
 })
 form.addEventListener('submit',e=>{
   const issue=policyIssue(form)
   if(issue||demo()||form.hasAttribute('aria-busy')){
     e.preventDefault()
     e.stopPropagation()
     if(issue&&!demo())policyError(...issue)
     return
   }
   policyError('')
   form.setAttribute('aria-busy','true')
   form.querySelector('fieldset').inert=true
   form.querySelector('[data-act=pause]').disabled=true
   const button=form.querySelector('[type=submit]')
   button.disabled=true
   button.innerHTML=ic('refresh-cw',16)+'保存中'
 })
 policyUpdate(form)
}
