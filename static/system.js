'use strict';
function systemPage(){
 if(state.user?.role!=='admin')return empty('仅管理员可以管理版本')
 return `<div id="version-panel" aria-live="polite">${empty('正在读取当前版本…')}</div>`
}
function releaseRows(rows,rollback,disabled){
 return rows.map(r=>{
  const v=rollback?r.revision:r.tag, when=rollback?r.created:r.published?.slice(0,10)
  const label=!rollback&&r.name!==v?r.name:''
  return `<div class="version-row"><div><b>${esc(v)}</b>
   <small>${esc([label,when].filter(Boolean).join(' · '))}</small></div>
   ${btn(rollback?'restore-version':'install-version',rollback?'history':'arrow-down-to-line',rollback?'回退到此版本':'更新到此版本',rollback?'border':'primary',`data-version="${esc(v)}" ${disabled?'disabled':''}`)}</div>`
 }).join('')
}
function bindSystem(){
 const panel=$('#version-panel')
 if(!panel)return
 let snapshot=null,checking=false
 async function load(refresh){
   if(checking)return
   checking=true
   const check=panel.querySelector('[data-act=check-releases]')
   if(check){check.disabled=true;check.textContent='正在检查…'}
   try{
     const data=await api(refresh?'system/releases':'system/version')
     if(!panel.isConnected)return
     snapshot=data
     const repo=data.repo||'未配置更新源'
     panel.innerHTML=`<article class="version-summary">
       <div><small>${ic('server',16)}当前运行版本</small><h2>${esc(data.current)}</h2>
       <div class="release-source">${ic('globe',14)}${esc(repo)}${data.updated_at?' · '+esc(data.updated_at):''}</div></div>
       ${btn('check-releases','refresh-cw','检查更新','primary')}</article>
       ${data.reason?`<div class="warning">${ic('circle-alert')}${esc(data.reason)}</div>`:''}
       ${data.failed?.version?`<div class="warning">${ic('triangle-alert')}上次切换到 ${esc(data.failed.version)} 未通过启动检查，已恢复原版本。</div>`:''}
       <article class="versions"><h2>可用更新</h2>
       ${releaseRows(data.releases||[],false,!data.enabled)||`<p>${data.reason?'暂时无法获取新版本。':!refresh?'点击“检查更新”获取 GitHub 上已发布的正式版本。':'当前没有更高的正式版本。'}</p>`}</article>
       <article class="versions"><h2>回退版本</h2>
       ${releaseRows(data.history||[],true,!data.enabled)||'<p>首次成功更新后，这里会列出可回退的历史版本。</p>'}</article>
       <div class="version-help">${ic('shield-check',17)}<span>切换前会校验版本并备份运行数据。检测或分组变更进行中时需等待任务结束。回退保留当前站点、登录账号和检测记录。</span></div>`
   }catch(error){
     if(!panel.isConnected)return
     if(check){check.disabled=false;check.innerHTML=ic('refresh-cw',16)+'重试';notice(error.message,true)}
     else panel.innerHTML=`<div class="warning">${esc(error.message)} ${btn('check-releases','refresh-cw','重试','border')}</div>`
   }finally{checking=false}
 }
 panel.onclick=e=>{
    const control=e.target.closest('[data-act]')
    if(!control||control.disabled)return
    const action=control.dataset.act
    if(action==='check-releases')return load(true)
    if(!snapshot?.enabled||!['install-version','restore-version'].includes(action))return
    const reverting=action==='restore-version',version=control.dataset.version
    const name=reverting?'回退':'更新'
    dialog('确认'+name+'版本',`<div class="version-route"><b>${esc(snapshot.current)}</b>${ic('chevron-right')}<b>${esc(version)}</b></div>
      <p>影响所有用户。服务将短暂重启，所有人需重新登录。${reverting?'仅切换程序版本，保留最新数据。':'程序启动检查失败时会自动恢复原版本。'}</p>`,'确认'+name,async()=>{
        const result=await api(reverting?'system/rollback':'system/update',{version})
        if(!result.restarting)throw Error('版本切换未启动')
        dialog('正在重启 Pulse','<p role="status">正在验证新进程，完成后将自动返回登录页。</p>','',null,false)
        for(let attempt=0;attempt<55;attempt++){
          await new Promise(done=>setTimeout(done,1200))
          try{
            const res=await fetch('/api/auth/status',{headers:{'X-Pulse':'1'},cache:'no-store',signal:AbortSignal.timeout(3500)})
            if(res.ok&&(await res.json()).authenticated===false){location.reload();return}
          }catch{}
        }
        dialog('等待服务恢复','<p>暂时无法连接服务，请检查启动日志或刷新页面确认实际版本。</p>','刷新页面',()=>location.reload())
    })
 }
 load(false)
}
