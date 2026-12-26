'use strict';

// Login accounts control access to Pulse. Site credentials stay with each owner.
function adminPage(){
 if(state.user?.role!=='admin')return empty('仅管理员可访问用户管理')
 return `<article class="users-panel" id="admin-users">
   <div class="panel-title"><div>
    <h2>登录账号 <span id="admin-total"></span></h2>
    <small>公开注册已关闭。创建账号后，请将用户名和初始密码私下交给用户。每人管理自己的站点。</small>
   </div>${btn('admin-create','plus','新建用户','primary')}</div>
   <div class="users-tools">
    <div role="group" aria-label="筛选用户" class="segment">
     <button type="button" data-state="all" class="active" aria-pressed="true">全部</button>
     <button type="button" data-state="enabled" aria-pressed="false">已启用</button>
     <button type="button" data-state="disabled" aria-pressed="false">已停用</button>
    </div>
    <label class="search">${ic('search',15)}<input type="search" id="admin-search" aria-label="搜索用户名" placeholder="搜索用户名" maxlength="40" autocomplete="off"></label>
    ${tool('admin-refresh','refresh-cw','刷新用户列表')}
   </div>
   <div id="admin-list" aria-live="polite"></div>
 </article>`
}

function adminWhen(stamp,otherwise='–'){
 if(!stamp)return otherwise
 return new Date(stamp*1000).toLocaleString('zh-CN',{year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false})
}

function adminRow(user){
 const self=user.id===state.user.id,admin=user.role==='admin'
 const count=Number(user.sites)||0
 const tag=`data-id="${user.id}"`
 const stop=user.enabled?'停用':'启用'
 const actions=self?btn('admin-password','lock','修改密码','link'):admin?'':[
    btn('admin-reset','key-round','重置密码','link',tag),
    btn('admin-switch','',stop,'border',tag),
    tool('admin-delete','trash-2',count?'用户仍有站点，无法删除':'删除空用户',`${tag} ${count?'disabled':''}`)
 ].join('')
 return `<div class="users-row" role="row">
   <div role="cell" class="users-name">
    <span aria-hidden="true">${esc(user.username[0].toUpperCase())}</span>
    <div><b title="${esc(user.username)}">${esc(user.username)}</b><small>${admin?'管理员':'普通用户'}${self?' · 当前账号':''}</small></div>
   </div>
   <div role="cell" class="users-status">${user.enabled?status('已启用','teal'):status('已停用','slate')}</div>
   <div role="cell" data-label="站点">${fmt(count)} 个</div>
   <div role="cell" data-label="最近登录">${adminWhen(user.last_login,'尚未登录')}<small>创建于 ${adminWhen(user.created)}</small></div>
   <div role="cell" class="users-actions">${actions}</div>
 </div>`
}

function bindAdmin(){
 const panel=$('#admin-users')
 if(!panel||state.user?.role!=='admin')return
 const list=panel.querySelector('#admin-list')
 const search=panel.querySelector('#admin-search')
 const refreshButton=panel.querySelector('[data-act="admin-refresh"]')
 const segments=panel.querySelectorAll('[data-state]')
 const total=panel.querySelector('#admin-total')
 let users=[],filter='all',loading=false
 const draw=()=>{
    if(loading)return
    const q=search.value.trim().toLowerCase()
    const matches=users.filter(u=>(filter==='all'||u.enabled===(filter==='enabled'))&&u.username.toLowerCase().includes(q))
    total.textContent=matches.length===users.length?`${users.length} 人`:`${matches.length} / ${users.length} 人`
    list.innerHTML=matches.length?`<div role="table" aria-label="用户列表">
     <div role="row" class="users-row users-heading">${['用户名','状态','站点','登录与创建时间','操作'].map(label=>`<div role="columnheader">${label}</div>`).join('')}</div>
     ${matches.map(adminRow).join('')}</div>`:
     `<div class="empty">未找到符合条件的用户${btn('admin-clear','','清除筛选','link')}</div>`
 }
 const setFilter=next=>{
    filter=next
    for(const item of segments){
      item.classList.toggle('active',item.dataset.state===filter)
      item.setAttribute('aria-pressed',String(item.dataset.state===filter))
    }
    draw()
 }
 const load=async()=>{
    if(!panel.isConnected||loading)return
    refreshButton.disabled=loading=true
    list.innerHTML='<div class="empty">正在读取用户列表…</div>'
    try{
      const result=await api('admin/users')
      if(!panel.isConnected)return
      users=result.users
      loading=false
      draw()
    }catch(err){
      if(!panel.isConnected)return
      users=[]
      total.textContent=''
      list.innerHTML=`<div class="empty">${esc(err.message)}${btn('admin-refresh','refresh-cw','重新加载','border')}</div>`
    }finally{refreshButton.disabled=loading=false}
 }
 const save=async(id,data,note)=>{
    await api('admin/users'+(id?'/'+id:''),data)
    modal.close()
    notice(note)
    if(!id||data.enabled!=null){
      if(!id)search.value=''
      setFilter('all')
    }
    await load()
 }
 search.oninput=draw
 panel.onclick=e=>{
    const el=e.target.closest('button')
    if(!el||el.disabled)return
    const {act,id}=el.dataset
    if(el.dataset.state)return setFilter(el.dataset.state)
    if(act==='admin-clear'){search.value='';setFilter('all');search.focus();return}
    if(act==='admin-refresh')return load()
    if(act==='admin-create')return adminCredentialForm('create',null,save)
    if(act==='admin-password')return adminPassword()
    const user=users.find(u=>u.id===Number(id))
    if(!user||user.role==='admin')return
    if(act==='admin-reset')return adminCredentialForm('reset',user,save)
    const name=`<b>${esc(user.username)}</b>`
    if(act==='admin-switch'){
       const label=user.enabled?'停用':'启用'
       dialog(label+'用户',user.enabled?
          `<p>停用 ${name} 后，该用户将退出登录，且无法再次登录。</p><div class="warning">该用户的定时巡检和自动迁移会继续运行。需要暂停时，请先由用户在检测策略中暂停。</div>`:
          `<p>允许 ${name} 重新登录，继续管理自己的站点。</p>`,
          '确认'+label,()=>save(user.id,{enabled:!user.enabled},`已${label}用户 ${user.username}`))
    }
    if(act==='admin-delete'&&!user.sites){
       dialog('删除空用户',`<div class="warning">用户 ${name} 没有已接入的站点。删除登录账号后无法恢复。</div>`+
          field('输入用户名确认删除','confirm','','text','required maxlength="40"'),'确认删除',async d=>{
             if(d.confirm!==user.username)throw Error('输入的用户名不一致')
             await save(user.id,{delete:true,confirm:d.confirm},'已删除用户 '+user.username)
          })
       modal.querySelector('[type=submit]').classList.add('users-danger')
    }
 }
 load()
}

function adminPassword(){
 if(state.user)adminCredentialForm('self',state.user)
}

function adminCredentialForm(kind,user,save){
 const creating=kind==='create',self=kind==='self'
 const label=creating?'新建用户':self?'修改密码':'重置密码'
 const summary=creating?
    `<label class="field"><span>用户名</span><input name="username" required minlength="3" maxlength="40" autocomplete="off" autocapitalize="none" spellcheck="false">
      <small>3 至 40 位，字母或数字开头，可包含点、下划线和短横线。</small></label>`:
    `<div class="users-credential">${ic('users',17)}<b>${esc(user.username)}</b></div>`
 const password=(title,name,autofill)=>`<label class="field"><span>${title}</span>
    <div class="users-password"><input type="password" required name="${name}" autocomplete="${autofill}" minlength="6" maxlength="256" placeholder="至少 6 位">
    <button type="button" aria-label="显示${title}" data-password="${name}">${ic('eye',16)}</button></div></label>`
 const note=creating?'新用户登录后可以在“我的账号”中修改密码。':
    self?'修改后仅保留当前登录，其他会话将失效。':'重置后该用户的现有登录将失效。请私下告知用户新密码。'
 dialog(label,summary+(self?password('当前密码','current_password','current-password'):'')+
    password(creating?'初始密码':'新密码','password','new-password')+
    password('确认密码','confirm','new-password')+`<small>${note}</small>`,
    creating?'创建用户':self?'保存密码':'确认重置',async d=>{
      if(d.password!==d.confirm)throw Error('两次输入的密码不一致')
      if(self){
         await api('auth/password',{current_password:d.current_password,password:d.password})
         modal.close()
         notice('密码已修改，其他会话已退出')
      }else if(creating){
         await save(null,{username:d.username.trim(),password:d.password},'已创建用户 '+d.username.trim())
      }else{
         await save(user.id,{password:d.password},'已重置 '+user.username+' 的密码')
      }
    })
 const form=modal.querySelector('#dialog')
 for(const button of form.querySelectorAll('[data-password]')){
   const input=button.previousElementSibling
   const name=button.getAttribute('aria-label').slice(2)
   button.onclick=e=>{
      e.preventDefault()
      input.type=input.type==='password'?'text':'password'
      button.setAttribute('aria-label',(input.type==='password'?'显示':'隐藏')+name)
      button.innerHTML=ic(input.type==='password'?'eye':'eye-off',16)
   }
 }
 modal.addEventListener('close',()=>form.reset(),{once:true})
 form.querySelector('input').focus()
}
