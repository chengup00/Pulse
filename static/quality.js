'use strict';

const qualityStages={standard:'标准质量题',quick:'快速复核',deep:'深度检测',review:'隔离复检',custom:'自定义模板',fingerprint:'指纹检测'}
const effortOptions=[['','上游默认'],['low','低 · low'],['medium','中 · medium'],['high','高 · high'],['xhigh','极高 · xhigh']]
function effortField(p){
 return `<div class="field effort-field"><span>推理强度</span>
 <select name="reasoning_effort" aria-label="推理强度">${effortOptions.map(([v,label])=>
   `<option value="${v}" ${(p.reasoning_effort||'')===v?'selected':''}>${label}</option>`).join('')}</select></div>`
}
function qualitySettings(p){
 return `<article class="settings-card quality-settings"><h2>${ic('activity',18)}异常监测与复核</h2>
 ${toggle('passive','被动监测',p.passive!==false)}
 <p class="policy-help">核对生产组用量记录中的模型和推理强度变化，不消耗模型请求额度。</p>
 <p class="policy-help" id="random-review-note">随机抽样只提示异常。自动复核需要逐账号精准巡检。</p>
 <section id="rapid-options">
 ${toggle('rapid','自动快速复核',p.rapid!==false)}
 <p class="policy-help">精准定时巡检发现异常，约 60 秒后复核。若仍异常，再等 60 秒做深度检测。手动检测不追加请求。</p>
 <div id="fingerprint-option">
 ${toggle('auto_fingerprint','追加指纹检测',!!p.auto_fingerprint)}
 <p class="policy-help">深度检测仍异常且预算充足时，最多再采样 3 次。指纹结果仅供参考。</p>
 </div></section></article>`
}

function qualitySummary(){
 const p=site.passive,enabled=site.policy.passive!==false
 const queued=Object.values(site.quality||{}).filter(q=>q.stage).length
 if(demo()||(!p&&!queued))return ''
 const state=!enabled?'被动监测已关闭':p?.error?'监测读取失败':!p?.checked?'被动监测待同步':
   p.alerts?`24 小时内 ${fmt(p.alerts)} 条异常`:`24 小时内核对 ${fmt(p.seen||0)} 条`
 const label=state+(queued?` · ${queued} 个待复核`:'')
 return btn('quality-summary','activity',esc(label)+ic('chevron-right',14),
   'quality-summary '+(queued||(enabled&&(p?.error||p?.alerts))?'amber':'teal'),'aria-haspopup="dialog"')
}
function qualityDialog(){
 const p=site.passive||{},enabled=site.policy.passive!==false
 const jobs=Object.entries(site.quality||{}).filter(([,q])=>q.stage).sort(([,a],[,b])=>a.due-b.due)
 const summary=!enabled?'被动监测已关闭。':p.checked?
   `近 24 小时核对 ${fmt(p.seen||0)} 条用量记录，发现 ${fmt(p.alerts||0)} 条异常。上次同步 ${stamp(p.checked,true)}。`:
   '等待首次同步，可在账号列表点击“同步账号”。'
 const entry=(id,ts,desc)=>`<li><strong>${esc(member(+id)?.name||'#'+id)}</strong><time>${stamp(ts,true)}</time><span>${esc(desc)}</span></li>`
 const latest=enabled?p.latest||[]:[]
 dialog('监测与复核',`<p class="monitor-caption">${esc(summary)}</p>
 ${enabled&&p.error?`<div class="warning">${esc(p.error)}</div>`:''}
 ${latest.length?`<h3>近期被动异常</h3><ul class="signal-list">${latest.map(r=>entry(r.aid,r.ts,r.reason)).join('')}</ul>`:''}
 <h3>待复核 · ${jobs.length} 个</h3>
 ${jobs.length?`<ul class="signal-list">${jobs.map(([id,q])=>entry(id,q.due,qualityStages[q.stage]+(q.reason?' · '+q.reason:''))).join('')}</ul>`:''}
 <small>队列时间为最早执行时间。限流、预算不足或任务占用可能延迟复核。单次被动异常或指纹差异不会触发隔离。</small>`)
}

function qualityPoints(a){
 const q=site.quality?.[a.id]
 const refs=[]
 if(q?.baseline!=null)refs.push('基线 '+fmt(q.baseline,1))
 if(q?.peer_score!=null)refs.push('同题 '+fmt(q.peer_score,1))
 return points(a.l?.score)+(refs.length?`<small class="quality-ref">${esc(refs.join(' · '))}</small>`:'')
}
function qualityDetail(aid){
 const q=site.quality?.[aid]||{}
 const current=q.score==null?'暂无标准分':fmt(q.score)+' 分'
 const baseline=q.baseline==null?'积累中':fmt(q.baseline,1)+' 分'
 const peer=q.peer_score==null?'暂无对照':fmt(q.peer_score,1)+' 分'
 const recent=site.policy.passive!==false&&site.passive?.latest?.find(r=>r.aid===aid)
 const stat=(title,value,desc)=>`<div><small>${title}</small><b>${esc(value)}</b><small>${esc(desc)}</small></div>`
 return `<section class="quality-facts">
 ${stat('最近标准题',current,'新版题库')}
 ${stat('历史基线',baseline,q.baseline==null?`已积累 ${q.n||0} / 5 次`:`${q.n} 次样本`)}
 ${stat('同题中位数',peer,`${q.peers||0} 个其他账号`)}</section>
 <small>基线取近 7 天最多 30 次可比标准题的均分。同题对比仅统计同轮模型和推理强度一致的其他账号。得分 ≤ 50 或比参考值低至少 25 分时提示异常。</small>
 ${q.stage?`<div class="message">待复核 · ${esc(qualityStages[q.stage])} · 最早 ${stamp(q.due,true)}</div>`:''}
 ${q.reason?`<p>最近异常 · ${esc(q.reason)}</p>`:''}
 ${recent?`<p>被动监测 · ${stamp(recent.ts,true)} · ${esc(recent.reason)}</p>`:''}`
}
function logQuality(meta){
 if(!meta)return {}
 const tested=meta.stage==='standard'
 const matched=meta.upstream_model_mismatch
 return {
  '检测阶段':qualityStages[meta.stage],'题库版本':meta.version,
  '转发模型':meta.upstream_model,'上游声明':meta.upstream_response_model,
  '模型核对':matched==null?'':matched?'与转发模型不一致':'与转发模型一致',
  '请求推理强度':meta.reasoning_effort||('reasoning_effort' in meta?'上游默认':''),
  '转发推理强度':meta.upstream_reasoning_effort,
  '历史基线':meta.baseline!=null?`${fmt(meta.baseline,1)} 分 · ${meta.n} 次样本`:tested&&meta.n!=null?`积累中 · ${meta.n}/5`:'',
  '同题中位数':meta.peer_score!=null?`${fmt(meta.peer_score,1)} 分 · ${meta.peers} 个其他账号`:'',
  '复核原因':meta.trigger,'异常原因':meta.reason
 }
}
