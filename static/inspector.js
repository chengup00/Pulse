'use strict';

// Keep the native modal focus trap and the original page's return target when drilling down.
function inspectorOpen(title, content, back=null){
 dialog(title,content)
 modal.classList.add('inspector')
 const form=modal.querySelector('#dialog'),heading=form.querySelector('h2')
 form.classList.add('inspector-form')
 heading.id='inspector-heading'
 heading.tabIndex=-1
 modal.setAttribute('aria-labelledby',heading.id)
 modal.addEventListener('close',inspectorCleanup)
 if(back){
   const button=document.createElement('button')
   button.type='button'
   button.className='inspector-back'
   button.innerHTML=ic('chevron-left',16)+'返回账号'
   button.onclick=back
   heading.before(button)
 }
 modal.scrollTop=0
 const initial=back?form.querySelector('.inspector-back'):heading
 initial.focus({preventScroll:true})
 return form
}

function inspectorCleanup(){
 // A previously closed dialog can dispatch its close event after a new one opens.
 if(modal.open)return
 modal.removeEventListener('close',inspectorCleanup)
 if(modal.getAttribute('aria-labelledby')==='inspector-heading')modal.removeAttribute('aria-labelledby')
 modal.querySelector('.inspector-form')?.remove()
}

function inspectorScore(score){
 const tone=score<=50?'rose':score<100?'amber':'teal'
 return score==null?'<span class="inspector-no-score">未评分</span>':
   `<strong class="inspector-score ${tone}">${esc(fmt(score))} 分</strong>`
}

function inspectorHistory(r){
 const stage=qualityStages[r.meta?.stage]||types[r.kind]||r.kind
 return `<li><button type="button" data-inspector-log="${esc(r.id)}">
   <span class="inspector-log-label"><span><b>${esc(stage)}</b><time>${stamp(r.ts,true)}</time></span>
     <small>${esc(r.detail||r.model||'暂无说明')}</small></span>
   ${inspectorScore(r.score)}${ic('chevron-right',16)}
 </button></li>`
}

function detail(aid){
 const a=acctRows().find(row=>row.id===aid)
 if(!a)return
 const entries=scores().filter(r=>r.aid===aid).slice(0,10)
 const tools=preciseTools(a)
 const groups=a.groups.map(group).join(' / ')||'未分组'
 const hold=a.h
 const review=hold?(hold.stage!=='hold'?'分组迁移待核查':
   `复检通过 ${hold.passed||0} / 2 次 · ${site.policy.auto&&site.policy.enabled&&!site.network?.paused?'最早 '+stamp(hold.due,true)+' 复检':'定时复检已暂停'}`):
   site.policy.hold&&a.groups.includes(site.policy.hold)?'未纳入自动复检':''
 const content=`<section class="inspector-account">
   <div class="inspector-identity">${who(a)}<div class="inspector-state">${accountStatus(a)}</div></div>
   <div class="inspector-account-actions">
     <span>${ic('network',15)}${esc(groups)}</span>
     ${tools?`<div>${tools}</div>`:''}
   </div>
   ${review?`<p class="inspector-review">${ic('shield-alert',15)}${esc(review)}</p>`:''}
 </section>
 ${demo()&&!site.quality?.[aid]?'':`<section class="inspector-reference">
   <h3>${ic('gauge',17)}质量对照</h3>${qualityDetail(aid)}
 </section>`}
 <section class="inspector-history">
   <div class="inspector-heading"><h3>${ic('history',17)}最近检测</h3>
     ${btn('account-events','','全部记录'+ic('arrow-up-right',15),'link',`data-id="${aid}"`)}
   </div>
   <div class="scroll">${entries.length?`<ul>${entries.map(inspectorHistory).join('')}</ul>`:
      '<p class="inspector-empty">当前记录中没有此账号的质量检测</p>'}</div>
 </section>`
 const form=inspectorOpen('账号详情',content)
 const history=form.querySelector('.inspector-history .scroll')
 history.onclick=e=>{
   const row=e.target.closest('[data-inspector-log]')
   if(row)showLog(Number(row.dataset.inspectorLog),aid)
 }
 // The quick snapshot includes only 300 mixed events, which can hide a quiet account.
 if(!demo()&&site.logs_more&&entries.length<10){
   const sid=site.id
   api(`${sid}/logs?aid=${aid}&view=results&limit=10`).then(data=>{
     if(sid!==site?.id||!form.isConnected||!modal.open||!data.logs.length)return
     inspectorLogs=data.logs
     history.innerHTML='<ul>'+data.logs.map(inspectorHistory).join('')+'</ul>'
   }).catch(()=>{})
 }
}

function inspectorText(label,icon,key){
 return `<section class="inspector-text" aria-labelledby="inspector-${key}">
   <div class="inspector-heading">
     <h3 id="inspector-${key}">${ic(icon,17)}${label}</h3>
     <span class="inspector-feedback" role="status"></span>
     <button type="button" data-inspector-copy="${key}" aria-label="复制${label}">复制</button>
   </div>
   <pre class="log-copy" tabindex="0" aria-labelledby="inspector-${key}"></pre>
 </section>`
}

async function inspectorCopy(button,block){
 const feedback=button.previousElementSibling
 const text=block.textContent
 try{
   await navigator.clipboard.writeText(text)
 }catch{
   if(!block.isConnected||!modal.open)return
   const selection=window.getSelection()
   selection.selectAllChildren(block)
   let copied=false
   try{copied=document.execCommand('copy')}catch{}
   if(!copied){
     feedback.textContent='已选中，请手动复制'
     return
   }
   selection.removeAllRanges()
 }
 feedback.textContent='已复制'
 setTimeout(()=>{feedback.textContent=''},2000)
}

function showLog(id,fromAid=null){
 const r=findLog(id)
 if(!r)return
 const previous=modal.querySelector('.inspector-form .dialog-body')?.scrollTop||0
 const back=fromAid===r.aid&&member(fromAid)?()=>{
   detail(fromAid)
   const body=modal.querySelector('.dialog-body')
   body.scrollTop=previous
   const row=body.querySelector(`[data-inspector-log="${id}"]`)
   row?.focus({preventScroll:true})
   row?.scrollIntoView({block:'nearest'})
 }:null
 const event=types[r.kind]||r.kind
 const account=member(r.aid)?.name||(r.aid?'#'+r.aid:'')
 const fields={
   '检测分组':r.group_id?group(r.group_id)+' · #'+r.group_id:'',
   '请求模型':r.model,'返回模型':r.meta?.upstream_response_model===r.reported?'':r.reported,
   ...logQuality(r.meta),'请求 ID':r.rid
 }
 const metadata=Object.entries(fields).filter(([,v])=>v!==''&&v!=null)
   .map(([k,v])=>`<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join('')
 const scored=r.score!=null||['sample','retest'].includes(r.kind)
 const content=`<section class="inspector-result">
   <div class="inspector-heading"><h3>${ic('logs',17)}${esc(event)}</h3>
     ${scored?inspectorScore(r.score):''}</div>
   <div class="inspector-context">
     <time aria-label="发生时间">${ic('calendar-days',14)}${stamp(r.ts,true)}</time>
     ${r.ms!=null?`<span aria-label="耗时">${ic('timer',14)}${fmt(r.ms)} ms</span>`:''}
     ${account?`<span aria-label="账号">${ic('users',14)}${esc(account)}</span>`:''}
   </div>
   ${r.detail?`<p aria-label="记录">${esc(r.detail)}</p>`:''}
 </section>
 ${r.prompt?inspectorText('发送题目','notepad-text','prompt'):''}
 ${r.answer?inspectorText('响应答案','activity','answer'):''}
 ${metadata?`<section class="inspector-meta"><h3>${ic('network',17)}请求信息</h3><dl>${metadata}</dl></section>`:''}`
 const form=inspectorOpen('记录详情',content,back)
 for(const button of form.querySelectorAll('[data-inspector-copy]')){
   const block=button.closest('section').querySelector('pre')
   block.textContent=r[button.dataset.inspectorCopy]
   button.onclick=()=>inspectorCopy(button,block)
 }
}
