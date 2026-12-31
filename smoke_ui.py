"""Optional smoke test with a temporary database, synthetic account and Playwright."""
import tempfile, threading, os
from urllib.parse import parse_qs, urlsplit
from werkzeug.serving import make_server
from playwright.sync_api import sync_playwright
import subapi, app
from test_pulse import Fake
from unittest.mock import patch
from contextlib import ExitStack
import logging
logging.getLogger("werkzeug").setLevel(logging.ERROR)
mock=Fake()
usage={}
writes=[]
await_cancel = threading.Event()
first_probe = threading.Event()
resume_probe = threading.Event()
limited=set()
catalog=[]
catalog_error=False
def remote(url, path, headers=None, data=None, method=None):
    query = parse_qs(urlsplit(path).query)
    def row(x):
        r=dict(x,group_ids=x["groups"],schedulable=True,status="active",priority=50 if x["id"]==2 else 1)
        if x["id"] in limited:
            r["rate_limit_reset_at"]="2099-01-01T00:00:00Z"
        return r
    if path.endswith("auth/login"):
        return {"requires_2fa":True, "temp_token":"otp"}
    if path.endswith("login/2fa"):
        assert data["totp_code"]=="012345"
        return {"access_token":"test-admin","refresh_token":"test-refresh"}
    if path.endswith("groups/all"):return mock.snapshot()["groups"]
    if "/model-allowlist-candidates" in path:
        catalog.append("candidates")
        if catalog_error:
            raise subapi.RemoteError(403)
        return {"models":["model","model-mini","model-large"]}
    if path=="/v1/models":
        assert headers=={"Authorization":"Bearer key-demo1"}
        catalog.append("production")
        if catalog_error:
            raise subapi.RemoteError(403)
        return {"data":[{"id":i} for i in ("model","model-mini","model-large","model-preview-"+"x"*96)]},""
    if "/admin/accounts?" in path:
        gid=int(query.get("group",[0])[0])
        return {"items":[row(x) for x in mock.snapshot()["accounts"] if not gid or gid in x["groups"]],"pages":1}
    if "/admin/accounts/" in path:
        aid=int(path.split("/")[-1])
        if method=="PUT":
            assert set(data)=={"group_ids"}
            writes.append((aid,data["group_ids"]))
            mock.groups[aid]=data["group_ids"]
        return row(next(x for x in mock.snapshot()["accounts"] if x["id"]==aid))
    if path=="/v1/responses":
        if await_cancel.is_set():
            first_probe.set()
            assert resume_probe.wait(15), "cancel response timed out"
        gid={"Bearer key-demo1":11, "Bearer key-demo2":13}[headers["Authorization"]]
        members=[i for i,g in mock.groups.items() if gid in g]
        if gid==13:
            assert len(members)==1
        cid=f"demo-{len(usage)}"
        rid="client:"+cid
        usage[rid]=dict(account_id=members[0],group_id=gid,model=data["model"],request_id=rid,
                        reasoning_effort=data.get("reasoning",{}).get("effort"),
                        upstream_reasoning_effort="low",upstream_model="model-alias",
                        upstream_response_model="model-alias",upstream_model_mismatch=False)
        return {"status":"completed","output":[{"type":"message","content":[
            {"type":"output_text","text":'{"a":"A","b":2,"c":3,"d":"d","e":[5]}'}]}]},cid
    if "/admin/usage?" in path:
        match=usage.get(query.get("request_id",[""])[0])
        return {"items":[match] if match else [], "total":int(bool(match))}
    raise AssertionError(path)
with ExitStack() as stack:
    stack.enter_context(patch.dict(os.environ, {'PULSE_PASSWORD':'','PULSE_KEY':''}))
    base=stack.enter_context(tempfile.TemporaryDirectory())
    stack.enter_context(patch("subapi.request",remote))
    stack.enter_context(patch("subapi.challenge",return_value=("test",["A",1,1,"x",[1]])))
    srv=make_server('127.0.0.1',0,app.create_app(base),threaded=True)
    threading.Thread(target=srv.serve_forever,daemon=True).start()
    w=stack.enter_context(sync_playwright())
    b=w.chromium.launch(headless=True)
    errors=[]
    p=b.new_page(viewport={"width":1290,"height":870})
    p.on('pageerror',lambda e:errors.append(str(e)))
    logout_requests=[]
    p.on('request',lambda req:logout_requests.append(req.method) if urlsplit(req.url).path=='/api/lock' else None)
    p.set_default_timeout(4500)
    p.goto("http://127.0.0.1:"+str(srv.server_port))
    click=lambda sel:p.locator(sel).first.click()
    fill=lambda name,v:p.locator('[name="'+name+'"]').fill(v)
    p.wait_for_selector('#auth-form, [data-act=add]')
    if p.locator('#auth-form').count():
        fill('username','tester')
        fill('password','test-password-123')
        click('#auth-form [type=submit]')
        p.wait_for_selector('#content')
    assert p.locator('[data-act=auth-register]').count()==0
    click('aside [data-val=admin]')
    p.wait_for_selector('.users-row')
    click('[data-act=admin-create]')
    fill('username','friend')
    fill('password','123456')
    fill('confirm','123456')
    click('dialog [type=submit]')
    p.wait_for_selector('.users-row:has-text("friend")')
    click('aside [data-val=system]')
    p.wait_for_selector('.version-summary')
    assert 'v1.' in p.locator('.version-summary h2').inner_text() or p.locator('.version-summary h2').inner_text().startswith('v')
    click('header [data-act=account-info]')
    click('.account-actions [data-act=account-logout]')
    p.wait_for_selector('#auth-form')
    assert not p.locator('[data-act=auth-register]').count()
    fill('username','friend')
    fill('password','123456')
    click('#auth-form [type=submit]')
    p.wait_for_selector('header')
    assert not p.locator('aside [data-val=admin],aside [data-val=system]').count()
    click('header [data-act=account-info]')
    click('.account-actions [data-act=account-logout]')
    p.wait_for_selector('#auth-form')
    fill('username','tester')
    fill('password','test-password-123')
    click('#auth-form [type=submit]')
    p.wait_for_selector('header')
    logout_requests.clear()
    print('admin-managed login, restricted navigation and versions verified')
    click('header [data-act=account-info]')
    assert 'tester' in p.locator('#modal dl').inner_text()
    assert '0 个' in p.locator('#modal dl').inner_text()
    p.keyboard.press('Escape')
    p.wait_for_selector('#modal',state='hidden')
    assert not logout_requests
    click('[data-act=add]')
    assert p.locator('[name="url"]').input_value()==''
    fill('url','https://demo.example.org')
    fill('key','test-admin-only')
    click('dialog [type=submit]')
    p.wait_for_selector('#policy')
    assert p.locator('[name=passive]').is_checked()
    assert not p.locator('#rapid-options').is_visible()
    assert p.locator('[name=reasoning_effort]').input_value()==''
    click('[data-picker=reasoning_effort]')
    click('#choice-list [role=option]:has-text("high")')
    assert p.locator('[name=reasoning_effort]').input_value()=='high'
    p.click("#model-toggle")
    assert '先选生产组' in p.locator('.choice-caption').inner_text()
    p.keyboard.press("Escape")
    assert not catalog
    for field, v in [('main','11'),('hold','12'),('review','13')]:
        click('[data-picker='+field+']')
        p.locator('.choice-search input').fill('#'+v)
        assert p.locator('#choice-list [role=option]').count()==1
        if field=='main':
            p.keyboard.press('ArrowDown')
            p.keyboard.press('Enter')
        else:
            click('#choice-list [role=option]')
        assert p.locator('[name='+field+']').input_value()==v
    click('#model-toggle')
    p.wait_for_selector('.choice-caption:has-text("分组候选")')
    fill('model','mini')
    click('#choice-list [role=option]')
    assert p.locator('#model-input').input_value()=='model-mini'
    fill("model","local-custom")
    p.keyboard.press('Enter')
    assert p.locator('#model-input').input_value()=='local-custom'
    fill('model','model')
    p.keyboard.press('Enter')
    assert catalog==["candidates"] and not usage and not writes
    fill('primary','key-demo1')
    fill('secondary','key-demo2')
    click('#policy [type=submit]')
    p.wait_for_selector('#plot')
    p.wait_for_function("() => site.policy.reasoning_effort==='high' && site.policy.passive")
    click('[data-act=sample]')
    click('dialog [type=submit]')
    p.wait_for_function("() => document.querySelector('.points b')?.textContent==='25'")
    assert list(usage.values())[0]['reasoning_effort']=='high'
    print('sample verified')
    click('[data-val=accounts]')
    assert p.locator('button[data-act=sample][data-id]').count()==3
    click('[data-val=settings]')
    click('#model-toggle')
    p.wait_for_selector('.choice-caption:has-text("生产组密钥")')
    assert p.locator('#choice-list [role=option]').count()==4
    click('#model-reload')
    p.wait_for_function("() => !document.querySelector('#model-reload').classList.contains('loading')")
    p.keyboard.press("Escape")
    assert catalog==['candidates','production','production'] and len(usage)==1
    catalog_error=True
    click('#model-reload')
    p.wait_for_selector('.choice-caption:has-text("暂时无法读取")')
    assert p.locator('#model-input').input_value()=='model'
    fill('model','search-fragment')
    p.keyboard.press('Escape')
    assert p.locator('#model-input').input_value()=='model'
    assert len(usage)==1 and not writes
    catalog_error=False
    print('search, model sources, custom ID, refresh, keyboard and read-only checks verified')
    click('[data-val=templates]')
    assert '动态题库 v2' in p.locator('.template-standard').inner_text()
    click('[data-act=template-add]')
    fill('name','自定义回答检查')
    fill('prompt','请用一句话说明你当前使用的模型。')
    click('dialog [type=submit]')
    p.wait_for_selector('.template-card')
    assert '自定义回答检查' in p.locator('.template-card').inner_text()
    print('template module verified')
    click('[data-val=accounts]')
    click('button[data-act=sample][data-id="2"]')
    assert '优先级' not in p.locator('dialog').inner_text()
    assert p.locator('[name=template_id]').input_value()==''
    p.locator('[name=template_id]').select_option(index=1)
    assert '不评分' in p.locator('#test-outcome').inner_text()
    click('dialog [type=submit]')
    assert p.locator('[name=confirmed_group]:invalid').count()==1
    assert not writes and len(usage)==1
    click('[name=confirmed_group]')
    click('dialog [type=submit]')
    p.wait_for_function("() => !busy() && site.logs.some(l=>l.kind==='sample' && l.aid===2 && l.prompt==='请用一句话说明你当前使用的模型。' && l.score===null)",timeout=12000)
    assert writes==[(2,[11,13]),(2,[11])]
    assert p.evaluate("site.policy.mode==='random' && !site.policy.temporary && !site.bindings.length")
    assert mock.groups==Fake().groups
    writes.clear()
    print('manual priority 50 via one-time group in random mode verified')
    click('[data-val=sites]')
    click('[data-act=edit]')
    click('[data-val=login]')
    fill('email','tester@example.org')
    fill('password','test-not-retained')
    click('dialog [type=submit]')
    fill('otp','012345')
    click('dialog [type=submit]')
    p.wait_for_selector('#policy')
    assert not p.locator('[name=auto]').is_checked()
    assert 'test-not-retained' not in p.content()
    print('auth switch, OTP, policy reset verified')
    click('[name=enabled]')
    click('[name=mode][value=precise]')
    assert not p.locator('[name=enabled]').is_checked()
    assert p.locator('[name=lane][value="13"]').is_checked()
    assert not p.locator('[name=primary]').is_visible()
    assert '576' in p.locator('#day-count').inner_text()
    assert p.locator('[name=rapid]').is_checked()
    assert not p.locator('[name=auto_fingerprint]').is_checked()
    click('[name=rapid]')
    assert not p.locator('[name=auto_fingerprint]').is_visible()
    click('[name=rapid]')
    click('[name=auto_fingerprint]')
    click('[name=passive]')
    fill('budget','900')
    assert '追加 5 次' in p.locator('#forecast').inner_text()
    click('[name=temporary]')
    click('#policy [type=submit]')
    p.wait_for_selector('.round-panel')
    assert p.evaluate("!site.policy.passive && site.policy.rapid && site.policy.auto_fingerprint")
    click('[data-val=settings]')
    click('[data-policy-minutes="15"]')
    assert '未保存' in p.locator('.policy-status').inner_text()
    click('[data-val=accounts]')
    assert '离开检测策略' in p.locator('#dialog').inner_text()
    click('#modal .foot [data-act=close]')
    assert p.locator('[name=interval]').input_value()=='15'
    click('[data-val=dash]')
    click('#dialog [type=submit]')
    assert p.evaluate("site.policy.interval") == 5
    click('[data-act=quality-summary]')
    assert '被动监测已关闭' in p.locator('#modal').inner_text()
    click('[data-act=close]')
    click('[data-val=accounts]')
    click('[data-picker=filter]')
    click('#choice-list [role=option]:has-text("待评估")')
    assert p.locator('#filter').input_value()=='none'
    click('[data-picker=filter]')
    click('#choice-list [role=option]:has-text("全部状态")')
    assert p.locator('button[data-act=fingerprint][data-id]').count()==3
    click('button[data-act=sample][data-id="2"]')
    assert 'Test 2' in p.locator('dialog').inner_text()
    assert p.locator('[name=confirmed_group]').count()==0
    assert '优先级' not in p.locator('dialog').inner_text()
    assert p.locator('[name=template_id] option').count()==2
    click('dialog [type=submit]')
    p.wait_for_function("() => site.round?.state==='complete' && !busy()", timeout=12000)
    assert p.evaluate("site.logs.find(l=>l.kind==='sample').aid") == 2
    assert p.evaluate("site.quality[2].score===25 && !site.quality[2].stage")
    assert p.evaluate("site.bindings.length") == 0
    assert writes==[(2,[11,13]),(2,[11])]
    assert mock.groups==Fake().groups
    click('button[data-act=sample][data-id="2"]')
    p.locator('[name=template_id]').select_option(label='自定义回答检查 · 自定义回答')
    click('dialog [type=submit]')
    p.wait_for_function("() => !busy() && site.logs.filter(l=>l.kind==='sample' && l.aid===2 && l.prompt==='请用一句话说明你当前使用的模型。').length===2", timeout=12000)
    click('.receipt [data-act=log]')
    assert '请用一句话说明你当前使用的模型。' in p.locator('#modal').inner_text()
    p.keyboard.press('Escape')
    click('.receipt [data-act=dismiss-task]')
    custom_log=p.evaluate("site.logs.find(l=>l.kind==='sample' && l.prompt==='请用一句话说明你当前使用的模型。')")
    assert custom_log['answer'].startswith('{') and custom_log['score'] is None
    click('[data-val=events]')
    click('[data-act=log]')
    assert '请用一句话说明你当前使用的模型。' in p.locator('dialog').inner_text()
    assert '{"a":"A"' in p.locator('dialog').inner_text()
    assert '转发推理强度' in p.locator('dialog').inner_text()
    assert 'model-alias' in p.locator('dialog').inner_text()
    click('[data-act=close]')
    p.keyboard.press('Control+k')
    p.fill('#jump','Test 2')
    p.keyboard.press('Enter')
    p.wait_for_selector('.inspector-form')
    click('[data-inspector-log]')
    assert '响应答案' in p.locator('dialog').inner_text()
    click('.inspector-back')
    click('[data-act=account-events]')
    p.wait_for_selector('.account-filter')
    assert 'Test 2' in p.locator('.account-filter').inner_text()
    click('[data-act=clear-account]')
    click('.view-tabs [data-val=all]')
    p.fill('#search','#'+str(custom_log['id']))
    p.wait_for_selector('#rows tbody tr')
    assert p.locator('#rows tbody tr').count()==1
    p.keyboard.press('Escape')
    click('.view-tabs [data-val=results]')
    print('direct result, account finder, inspector, query, draft protection verified')
    click('[data-val=dash]')
    click('.actions [data-act=sample]')
    assert '2 个可测账号' in p.locator('dialog').inner_text()
    # Cancel during the first in-flight probe, independently of browser poll timing.
    await_cancel.set()
    try:
        click('dialog [type=submit]')
        assert first_probe.wait(10), "first probe did not start"
        with p.expect_response(lambda r: urlsplit(r.url).path.endswith('/cancel')) as response:
            click('[data-act=cancel]')
        assert response.value.ok
    finally:
        await_cancel.clear()
        resume_probe.set()
    p.wait_for_function("() => site.round?.state==='cancelled' && !busy()", timeout=12000)
    assert p.evaluate("site.bindings.length") == 0
    assert mock.groups==Fake().groups
    assert len(writes)==6
    print("round cancellation and cleanup verified")
    click('[data-val=events]')
    click('[data-act=log]')
    click('[data-act=close]')
    click('[data-val=accounts]')
    fill_search=p.locator('#search')
    fill_search.fill("Test 2")
    assert p.locator('tbody tr').count()==1
    click('[data-act=detail]')
    assert '历史基线' in p.locator('.quality-facts').inner_text()
    assert '同题中位数' in p.locator('.quality-facts').inner_text()
    click('[data-act=close]')
    fill_search.fill("")
    before=(len(writes),len(usage))
    limited.add(1)
    mock.groups[3]=[12]
    click('[data-act=sync]')
    p.wait_for_selector('.reset-note')
    p.wait_for_function('() => !busy()', timeout=12000)
    assert '账号限流' in p.locator('#rows').inner_text()
    assert '预计解限' in p.locator('#rows').inner_text()
    assert '当前优先级 50' in p.locator('.round-panel').inner_text()
    assert p.locator('button[data-act=sample][data-id="1"]').count()==0
    assert p.locator('button[data-act=sample][data-id="2"]').count()==1
    click('[data-val=queue]')
    assert 'Test 3' in p.locator('.untracked').inner_text()
    assert '未纳入复检' in p.locator('.untracked').inner_text()
    assert p.locator('button[data-act=review]').is_disabled()
    assert before==(len(writes),len(usage))
    print('rate limits, priority fallback and untracked quarantine verified')
    p.set_viewport_size({"width":375,"height":800})
    # Render populated summaries on a narrow screen without scheduling a real follow-up.
    p.evaluate("""() => {
        const original=site
        try {
            site={...site,policy:{...site.policy,passive:true},
                  passive:{checked:time(),alerts:1,seen:18,latest:[{aid:2,ts:time(),reason:'推理强度下降'}]},
                  quality:{2:{stage:'quick',due:time()+60,score:25,baseline:92.5,n:7,peer_score:95,
                              peers:2,reason:'比同题中位数低 70 分'}}}
            qualityDialog()
            if(!modal.innerText.includes('推理强度下降') || !modal.innerText.includes('快速复核'))
                throw new Error('Signal or follow-up missing')
            modal.close()
            detail(2)
        } finally { site=original }
    }""")
    assert '92.5 分' in p.locator('.quality-facts').inner_text()
    assert '95.0 分' in p.locator('.quality-facts').inner_text()
    assert '比同题中位数低 70 分' in p.locator('#modal').inner_text()
    assert p.locator('#modal .scroll').evaluate("el=>el.scrollWidth<=el.clientWidth")
    click('[data-act=close]')
    print('passive signals, quick follow-up and peer references verified')
    site_id=p.evaluate("site.id")
    srv.app.store.execute("INSERT INTO network_state VALUES(?,3,strftime('%s','now')+60,?)",site_id,'管理接口连接超时')
    p.evaluate("() => refresh()")
    assert '每分钟' in p.locator('.network-notice').inner_text()
    assert p.evaluate("document.body.scrollWidth<=375")
    click('.network-notice [data-act=pause]')
    assert '需手动重新开启' in p.locator('#modal').inner_text()
    click('#modal [data-act=close]')
    srv.app.store.execute("DELETE FROM network_state WHERE site=?",site_id)
    p.evaluate("() => refresh()")
    assert not p.locator('.network-notice').count()
    for view in ['dash','queue','accounts','events','templates','settings','admin','system','sites']:
        click('button[data-act=menu]')
        if view=='dash':
            p.evaluate("() => refresh(site.id,true,false,true)")
            assert p.evaluate("root.classList.contains('open')")
            click('[data-picker=site-switch]')
            assert p.locator('#choice-list [aria-selected=true]').count()==1
            p.keyboard.press('Escape')
        click('[data-val='+view+']')
        assert p.evaluate("document.body.scrollWidth<=375"),view
        if view=='settings':
            click('#model-toggle')
            p.wait_for_selector('.choice-caption:has-text("生产组密钥")')
            assert p.evaluate("document.querySelector('.picker-popup').getBoundingClientRect().right<=375")
            assert p.evaluate("document.querySelector('#choice-list').scrollWidth<=document.querySelector('#choice-list').clientWidth")
            p.keyboard.press('Escape')
    click('[data-act=add]')
    click('[data-val=login]')
    assert p.evaluate('document.querySelector("dialog").scrollWidth<=document.querySelector("dialog").clientWidth')
    click('[data-act=close]')
    click('header [data-act=account-info]')
    assert '1 个' in p.locator('#modal dl').inner_text()
    click('.account-actions [data-act=close]')
    assert not logout_requests
    p.reload()
    click('header [data-act=account-info]')
    assert not logout_requests
    click('.account-actions [data-act=account-logout]')
    p.wait_for_selector('#auth-form')
    assert logout_requests==['POST']
    fill('username','tester')
    fill('password','test-password-123')
    click('#auth-form [type=submit]')
    p.wait_for_selector('header [data-act=account-info]')
    assert p.evaluate("state.user.username==='tester' && state.sites.length===1")
    print('account details, dismiss, explicit sign-out and sign-in verified')
    click('.mobile-nav [data-val=accounts]')
    p.wait_for_selector('#search')
    click('.view-tabs [data-val=active]')
    p.fill('#search','Test 2')
    assert p.locator('#rows tbody tr').count()==1
    click('.mobile-nav [data-val=events]')
    click('.mobile-nav [data-val=accounts]')
    assert p.locator('#search').input_value()=='Test 2'
    print('9 mobile views, dialogs and filters verified',errors)
    assert not errors
    b.close()
    srv.shutdown()
    srv.server_close()
