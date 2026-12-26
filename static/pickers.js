'use strict';

// Native selects remain the form's source of truth. One floating list serves all fields.
let activePicker=null
const modelLists=new WeakMap()
const choiceIcons={main:'users',hold:'shield-alert',review:'scan-line',priority_mode:'list-filter',reasoning_effort:'gauge','site-switch':'globe',filter:'list-filter'}
const choiceNames={main:'生产组',hold:'隔离组',review:'独立复检组',priority_mode:'优先级策略',reasoning_effort:'推理强度','site-switch':'当前站点',filter:'筛选'}
const pickerId=el=>el.name||el.id
function mountPickers(){
 for(const el of root.querySelectorAll('select')){
   const key=pickerId(el)
   if(!choiceNames[key])continue
   const button=document.createElement('button')
   button.type='button'
   button.className='picker-trigger'
   button.dataset.picker=key
   button.setAttribute('role','combobox')
   button.setAttribute('aria-label',choiceNames[key])
   button.setAttribute('aria-haspopup','listbox')
   button.setAttribute('aria-expanded','false')
   const sync=()=>{
     const choice=el.selectedOptions[0]
     const title=choice?.dataset.name||choice?.textContent||'请选择'
     const extra=choice?.dataset.name?`<small>#${esc(choice.value)}</small>`:''
     button.innerHTML=ic(choiceIcons[key],16)+`<span>${esc(title)}</span>${extra}${ic('chevron-down',15)}`
     button.classList.toggle('muted',!choice?.value&&key!=='reasoning_effort')
     button.title=title
   }
   sync()
   el.addEventListener('input',sync)
   el.addEventListener('change',sync)
   el.addEventListener('invalid',e=>{e.preventDefault();button.focus();notice('请选择'+choiceNames[key],true)})
   button.addEventListener('click',()=>activePicker?.control===el?closePicker(true):openPicker(el,button))
   button.addEventListener('keydown',e=>{
     if(!activePicker&&['ArrowDown','ArrowUp'].includes(e.key)){
       e.preventDefault();e.stopPropagation();openPicker(el,button)
     }
   })
   el.after(button)
   el.hidden=true
 }
 const field=$('#model-input')
 if(!field)return
 const open=editing=>{
    if(activePicker?.control!==field)openPicker(field,field,editing)
 }
 field.addEventListener('click',()=>{
   if(activePicker?.control!==field&&field.value)field.select()
   open(false)
 })
 field.addEventListener('input',()=>{
   open(true)
   if(activePicker?.control===field){
      activePicker.query=field.value.trim()
      drawChoices(activePicker)
   }
 })
 field.addEventListener('keydown',e=>{
   if(!activePicker&&['ArrowDown','ArrowUp'].includes(e.key)){
     e.preventDefault();e.stopPropagation();open(false)
   }
 })
 $('#model-toggle').onclick=()=>{
   if(activePicker?.control===field)return closePicker(true)
   field.focus();field.select();open(false)
 }
 $('#model-reload').onclick=()=>{
   field.focus()
   if(activePicker?.control!==field)openPicker(field,field,false,true)
   else loadModels(activePicker,true)
 }
}

function modelField(p){
 return `<div class="field model-field">
   <div class="field-heading"><label for="model-input">检测模型</label>
   <button type="button" id="model-reload" aria-label="刷新模型列表" title="刷新模型列表">${ic('refresh-cw',13)}刷新</button></div>
   <div class="model-wrap">${ic('cpu',17)}
   <input name="model" id="model-input" value="${esc(p.model)}" role="combobox" aria-autocomplete="list" aria-expanded="false" autocomplete="off" spellcheck="false" required maxlength="120" placeholder="选择或输入模型 ID">
   <button type="button" id="model-toggle" aria-label="展开模型列表" tabindex="-1">${ic('chevron-down',15)}</button></div></div>`
}

function openPicker(control,button,editing=false,reload=false){
 closePicker()
 const key=pickerId(control),model=key==='model'
 const popup=document.createElement('div')
 popup.className='picker-popup'
 const searchable=!model&&key!=='reasoning_effort'&&(control.options.length>6||!!control.name)
 popup.innerHTML=`${searchable?`<label class="choice-search">${ic('search',15)}<input placeholder="搜索${choiceNames[key]}${control.name?'或编号':''}" aria-label="搜索${choiceNames[key]}" role="combobox" aria-expanded="true" aria-controls="choice-list" autocomplete="off"></label>`:''}
   <div class="choice-caption" role="status" hidden></div>
   <div id="choice-list" role="listbox" aria-label="${model?'检测模型':choiceNames[key]}"></div>`
 document.body.append(popup)
 button.setAttribute('aria-controls','choice-list')
 button.setAttribute('aria-expanded','true')
 const input=popup.querySelector('input')
 const pick=activePicker={control,button,popup,key,model,input,initial:control.value,anchor:model?control.parentElement:button,
   list:popup.querySelector('#choice-list'),query:editing?control.value.trim():'',index:-1}
 if(input){
   input.oninput=()=>{pick.query=input.value.trim();drawChoices(pick)}
 }
 popup.onmousedown=e=>{if(!e.target.closest('input'))e.preventDefault()}
 popup.onclick=e=>{
   const opt=e.target.closest('[role=option]')
   if(opt)chooseValue(pick,Number(opt.dataset.index))
 }
 if(model)loadModels(pick,reload)
 else drawChoices(pick)
 if(input)input.focus({preventScroll:true})
}

async function loadModels(pick,force=false){
 const form=pick.control.form,group=Number(form.elements.main.value)
 const cache=modelLists.get(form)||new Map()
 modelLists.set(form,cache)
 if(!group||demo()){
   pick.catalog={models:[],source:'no-group'}
   drawChoices(pick)
   return
 }
 let pending=cache.get(group)
 if(!pending||force&&!pending.loading){
   pending={loading:true}
   pending.result=api(site.id+'/models?group='+group).catch(()=>({models:[],source:'unavailable'}))
   cache.set(group,pending)
 }
 if(!pending.loading){
    pick.catalog=pending.data
    drawChoices(pick)
    return
 }
 pick.catalog={models:[],source:'loading'}
 drawChoices(pick)
 $('#model-reload').classList.add('loading')
 const data=await pending.result
 pending.data=data
 pending.loading=false
 if(!data.models.length&&cache.get(group)===pending)cache.delete(group)
 if(form.isConnected&&![...cache.values()].some(v=>v.loading))$('#model-reload')?.classList.remove('loading')
 if(activePicker!==pick||!form.isConnected||Number(form.elements.main.value)!==group)return
 pick.catalog=data
 drawChoices(pick)
}

function modelChoices(pick){
 const {models,source}=pick.catalog
 const history=new Set(site.logs.filter(l=>l.model&&['sample','retest','probe'].includes(l.kind)).map(l=>l.model).slice(0,100))
 const current=site.policy.model
 const choices=new Set([current,...models,...Array.from(history).slice(0,10)].filter(Boolean))
 const available=new Set(models)
 const message={
    production:`已保存的生产组密钥 · ${models.length} 个模型`,
    candidates:`分组候选 · ${models.length} 个，实际权限以密钥为准`,
    loading:'正在读取模型列表…',
    unavailable:'暂时无法读取列表，可手动输入或刷新重试',
    'no-group':'先选生产组即可读取列表，也可手动输入'
 }[source]
 const caption=pick.popup.querySelector('.choice-caption')
 caption.hidden=false
 caption.textContent=message
 return [...choices].map(value=>({value,title:value,note:available.has(value)?(value===current?'已保存':''):value===current?'已保存 · 未核实':'近期使用'}))
}

function drawChoices(pick){
 if(pick!==activePicker)return
 const {control,model,query,list}=pick
 let options=model?modelChoices(pick):[...control.options].map(o=>({
    value:o.value,title:o.dataset.name||o.textContent,note:o.dataset.name?`#${o.value} · ${o.dataset.size} 个账号`:''
 }))
 options=options.filter(o=>(o.title+' '+o.value+' '+o.note).toLowerCase().includes(query.toLowerCase()))
 if(model&&query&&!options.some(o=>o.value===query))options.push({title:query,value:query,note:'手动输入'})
 pick.options=options
 list.innerHTML=options.map(({title,value,note},i)=>`<div id="choice-${i}" role="option" data-index="${i}" aria-selected="${control.value===value}">
   <span>${esc(title)}</span>${note?`<small>${esc(note)}</small>`:''}${ic('check',15)}</div>`).join('')||
   `<div class="no-choice">${model?'可直接输入自定义模型 ID':'没有匹配项'}</div>`
 positionPicker()
 const selected=options.findIndex(o=>o.value===control.value)
 highlightChoice(pick,model&&query?-1:selected)
}

function positionPicker(){
 const p=activePicker
 if(!p)return
 if(!p.anchor.isConnected)return closePicker()
 const rect=p.anchor.getBoundingClientRect()
 const vp=window.visualViewport
 const y=vp?.offsetTop||0,bottom=y+(vp?.height||innerHeight)
 if(rect.bottom<y||rect.top>bottom)return closePicker()
 const width=Math.min(Math.max(rect.width,p.key==='filter'?172:p.key==='site-switch'?210:290),document.documentElement.clientWidth-20)
 const below=bottom-rect.bottom-14,above=rect.top-y-14,up=below<260&&above>below
 const available=Math.max(90,Math.min(352,up?above:below))
 Object.assign(p.popup.style,{width:width+'px',left:Math.max(10,Math.min(rect.left,document.documentElement.clientWidth-width-10))+'px',maxHeight:available+'px'})
 p.popup.style.top=(up?Math.max(y+6,rect.top-6-p.popup.offsetHeight):rect.bottom+6)+'px'
}

function closePicker(refocus=false){
 const p=activePicker
 if(!p)return
 activePicker=null
 p.popup.remove()
 p.button.setAttribute('aria-expanded','false')
 p.button.removeAttribute('aria-controls')
 p.button.removeAttribute('aria-activedescendant')
 if(refocus&&p.button.isConnected)p.button.focus({preventScroll:true})
}
function highlightChoice(p,i){
 p.index=i
 p.list.querySelector('.cursor')?.classList.remove('cursor')
 const item=p.list.querySelector(`[data-index="${i}"]`)
 const el=p.input||p.button
 if(!item){el.removeAttribute('aria-activedescendant');return}
 el.setAttribute('aria-activedescendant',item.id)
 item.classList.add('cursor')
 if(item.offsetTop<p.list.scrollTop)p.list.scrollTop=item.offsetTop
 else if(item.offsetTop+item.offsetHeight>p.list.scrollTop+p.list.clientHeight)
   p.list.scrollTop=item.offsetTop+item.offsetHeight-p.list.clientHeight
}
function chooseValue(p,i){
 if(p!==activePicker||!p.options[i])return
 const el=p.control
 closePicker(true)
 if(el.value===p.options[i].value)return
 el.value=p.options[i].value
 if(!p.model)el.dispatchEvent(new Event('input',{bubbles:true}))
 el.dispatchEvent(new Event('change',{bubbles:true}))
}
document.addEventListener('keydown',e=>{
 const p=activePicker
 if(!p||e.isComposing)return
 if(e.key==='Escape'){
   e.preventDefault()
   if(p.model&&p.query)p.control.value=p.initial
   closePicker(true)
 }
 else if(e.key==='Tab'){closePicker(!!p.input)}
 else if(e.key==='ArrowDown'||e.key==='ArrowUp'){
   e.preventDefault()
   const n=p.options.length
   if(n)highlightChoice(p,p.index<0?(e.key==='ArrowDown'?0:n-1):(p.index+(e.key==='ArrowDown'?1:n-1))%n)
 }else if(e.key==='Enter'){
   e.preventDefault()
   if(p.index>=0)chooseValue(p,p.index)
   else if(!p.model&&p.options.length)chooseValue(p,0)
   else closePicker(true)
 }
})
function leavePicker(e){
 const p=activePicker
 if(p&&!p.popup.contains(e.target)&&!p.anchor.contains(e.target)&&!e.target.closest('#model-reload'))closePicker()
}
document.addEventListener('pointerdown',leavePicker,true)
document.addEventListener('focusin',leavePicker)
window.addEventListener('resize',positionPicker)
window.visualViewport?.addEventListener('resize',positionPicker)
document.addEventListener('scroll',e=>{if(activePicker&&!activePicker.popup.contains(e.target))positionPicker()},true)
