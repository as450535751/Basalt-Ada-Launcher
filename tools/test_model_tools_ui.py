"""Edge + the real launcher HTTP server + a loopback-only synthetic Basalt control service."""
from __future__ import annotations

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from test_model_idle import schema, status
from launcher import api, engine, listeners, model_idle, model_presets, profiles, settings as cfg


class SyntheticEngine(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, data, code=200):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        s = self.server.state
        if self.path == '/v1/status':
            self.send(s)
        elif self.path == '/health':
            self.send(dict(status='ok', service='basalt', model='demo', loaded=s['loaded']))
        elif self.path == '/v1/models':
            self.send({'data':s['models']})
        elif self.path == '/openapi.json':
            self.send(schema())
        else:
            self.send({},404)

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.path == '/v1/chat/completions' and payload.get('model') == 'demo':
            self.server.calls.append(self.path)
            self.server.state['loaded'] = True
            self.server.state['models'][0]['status']['value'] = 'loaded'
            self.server.state['activity']['requests'] += 1
            return self.send({'choices':[{'message':{'role':'assistant','content':'demo'}}]})
        if self.path not in ('/v1/load', '/v1/unload') or payload != {'model':'demo'}:
            return self.send({},400)
        self.server.calls.append(self.path)
        if self.server.busy:
            return self.send({'status':'busy'},409)
        loaded = self.path == '/v1/load'
        result = 'loaded' if loaded else 'unloaded'
        self.server.state['loaded'] = loaded
        self.server.state['models'][0]['status']['value'] = result
        self.send(dict(status=result, model='demo'))


class Integration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pw = cls.enterClassContext(sync_playwright())
        cls.browser = pw.chromium.launch(channel='msedge', headless=True, args=[
            '--disable-gpu', '--disable-background-networking', '--disable-sync', '--no-proxy-server',
            '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'])
        cls.addClassCleanup(cls.browser.close)

    def server(self, server_type, handler):
        srv = self.enterContext(server_type(('127.0.0.1', 0), handler))
        thread = threading.Thread(target=srv.serve_forever, args=(.05,), daemon=True)
        thread.start()
        self.addCleanup(thread.join,3)
        self.addCleanup(srv.shutdown)
        return srv

    def stub(self, obj, **kwargs):
        self.enterContext(patch.multiple(obj, **kwargs))

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, CUDA_VISIBLE_DEVICES='0'))
        self.stub(cfg, APP_DIR=root, DATA_DIR=root, RUN_DIR=root, LOG_DIR=root,
                  SETTINGS_FILE=root/'settings.json', MODELS_FILE=root/'models.json', _PREVIEW={}, local_ipv4=lambda: [])
        self.remote = False
        self.accept = True
        self.error = []
        self.fixture = self.server(ThreadingHTTPServer, SyntheticEngine)
        self.fixture.state = dict(status(), engine='0.12.0',last_timings={'at':1234,'predicted_per_second':60.5})
        self.fixture.calls = []
        self.fixture.busy = False
        self.model = str(root/'demo.basalt')
        Path(self.model).touch()
        cfg.save(dict(last_model=self.model, models_dirs=[str(root)], locale='zh-CN', engine_dir=str(root),
                      engine_auto_check=False, port=self.fixture.server_port, port_manual=True))
        cfg.save_models([{'path':self.model}])
        manager = engine.EngineManager()
        manager.model_name, manager.model_path, manager.port = 'demo', self.model, self.fixture.server_port
        manager._instance, manager.phase, manager._panel = 'demo-1','loaded',{'mode':'off'}
        manager.proc = Mock(pid=os.getpid())
        manager.proc.poll.return_value = None
        manager.launch_snapshot = model_presets.capture(profiles.select(cfg.load()))
        self.stub(engine, manager=manager, subprocess=Mock(spec=[]))
        self.clock = 0
        self.idle = model_idle.Controller(manager, clock=lambda:self.clock)
        self.stub(model_idle, controller=self.idle)
        self.idle.tick()
        self.assertEqual(self.idle.view()['actions'],['unload'],self.idle.view()['reason'])
        cards = [dict(index=0,name='Demo',compute='8.9',vram_total_mib=16384,vram_used_mib=2048)]
        self.stub(api, _MACHINE_CACHE={'t':0, 'data':None}, display_meta=lambda *args:{})
        self.stub(api.probe, gpu_list=lambda:cards, cpu_name=lambda:'Demo', memory_info=lambda:dict(total=32<<30,available=20<<30))
        self.stub(api.engm, active_engine=lambda *a:{'source':'ada'},cached_update=lambda *a:{},update_badge=lambda *a:False)
        self.stub(api.hub, hot_models=Mock(return_value={'models':[]}))
        self.stub(api.autostart, enabled=lambda:False,current=lambda:'')
        self.stub(api.pyenv,resolve=Mock(return_value={}))
        self.stub(api.telemetry, snapshot=Mock(return_value={'gpus':cards,'memory':{},'cpu':{},'disk':{}}))
        self.stub(api.mod, scan=lambda *a:[dict(id='a',path=self.model,name='demo',size=1024,version=2,valid=True)])
        self.stub(api.Handler, _remote=lambda handler:self.remote)
        self.srv = self.server(api.LauncherServer,api.Handler)
        self.stub(api,_SERVER=self.srv)
        self.origin = listeners.url(self.srv.server_port)
        self.context = self.browser.new_context(locale='zh-CN',service_workers='block',viewport={'width':1220,'height':850})
        self.addCleanup(self.context.close)
        self.page = self.context.new_page()
        self.page.on('pageerror',lambda e:self.error.append(str(e)))
        self.page.on('dialog',lambda d:d.accept() if self.accept else d.dismiss())
        self.page.set_default_timeout(5000)
        self.page.add_init_script('window.setInterval=()=>0;')
        self.context.route('**/*',self.route)
        self.loc = self.page.locator

    def route(self, route):
        url = route.request.url
        path = urlsplit(url).path
        if not url.startswith(self.origin+'/'):
            return route.abort()
        if path in ('/api/planning/quick', '/api/engine-stats','/api/hot-models','/api/logs') or path.startswith('/api/workbenches'):
            return route.fulfill(json={'ok':False})
        return route.continue_()

    def refresh(self):
        with self.page.expect_response(self.origin+'/api/state*'):
            self.page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        self.page.evaluate('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))')

    def tearDown(self):
        self.assertFalse(self.error)

    def open(self, tool):
        self.page.goto(self.origin+'/#run')
        self.loc('#'+tool+'-toggle').click()
        expect(self.loc('#'+tool+'-panel')).to_be_visible()

    def test_schedule_save_cancel_manual_reload_and_race(self):
        self.open('mi')
        loc = self.loc
        expect(loc('#mi-mode')).to_have_value('performance')
        expect(loc('#mi-windows')).to_be_visible()
        expect(loc('#mi-sleep')).to_be_hidden()
        loc('#mi-mode').select_option('balanced')
        loc('#mi-auto').check()
        self.refresh()
        expect(loc('#mi-unload-time')).to_have_value('30')
        loc('#mi-save').click()
        expect(loc('#mi-save')).to_be_disabled()
        expect(loc('#mi-status')).to_contain_text('已保存')
        self.idle.tick()
        self.refresh()
        expect(loc('#mi-summary')).to_contain_text('30:00')
        loc('#mi-skip').click()
        expect(loc('#mi-status')).to_contain_text('已取消')
        self.idle.tick()
        self.refresh()
        self.accept = False
        loc('#mi-unload').click()
        self.assertFalse(self.fixture.calls)
        self.accept = True
        self.fixture.busy = True
        loc('#mi-unload').click()
        expect(loc('#mi-status')).to_contain_text('正忙')
        self.fixture.busy = False
        self.idle.tick()
        self.refresh()
        loc('#mi-unload').click()
        expect(loc('#mi-status')).to_contain_text('重新确认')
        self.idle.tick()
        self.refresh()
        expect(loc('#mi-load')).to_be_enabled()
        with self.page.expect_response(self.origin+'/api/model-idle/load') as response:
            loc('#mi-load').click()
        self.assertEqual(response.value.status, 200)
        expect(loc('#mi-load')).to_be_disabled()
        self.assertEqual(self.fixture.calls,['/v1/unload','/v1/unload','/v1/load'])
        self.assertTrue(self.fixture.state['loaded'])
        self.page.reload()
        loc('#mi-toggle').click()
        expect(loc('#mi-mode')).to_have_value('balanced')
        expect(loc('#mi-auto')).to_be_checked()

    def test_presets_diff_export_import_restore(self):
        self.open('mp')
        loc = self.loc
        expect(loc('#mp-choice')).to_have_value('last-good')
        loc('#mp-name').fill('初始 <b>')
        loc('#mp-create').click()
        expect(loc('#mp-choice option')).to_have_count(2)
        loc('#mp-history').locator('..').locator('summary').click()
        expect(loc('#mp-history')).to_contain_text('60.5')
        with self.page.expect_response(self.origin+'/api/model-presets/export') as response:
            loc('#mp-export').click()
        expect(loc('#mp-reveal')).to_be_visible()
        file = cfg.DATA_DIR/'preset-exports'/response.value.json()['file']
        doc = json.loads(file.read_bytes())
        self.assertEqual(set(doc),{'name','format','overrides'})
        self.assertNotIn(self.model,file.read_text('utf-8'))
        loc('#mp-name').fill('导入副本')
        loc('#mp-file').set_input_files(file)
        expect(loc('#mp-choice option')).to_have_count(3)
        loc('#mp-name').fill('新名称')
        loc('#mp-rename').click()
        expect(loc('#mp-choice option:checked')).to_have_text('新名称')
        loc('#mp-delete').click()
        expect(loc('#mp-choice option')).to_have_count(2)
        with self.page.expect_response(self.origin+'/api/settings'):
            loc('#run-spec').fill('2')
        expect(loc('#mp-apply')).to_be_enabled()
        expect(loc('#mp-table')).to_contain_text('spec')
        loc('#mp-name').fill('新方案')
        loc('#mp-create').click()
        expect(loc('#mp-choice option')).to_have_count(3)
        loc('#mp-against').select_option(index=1)
        expect(loc('#mp-apply')).to_be_disabled()
        loc('#mp-choice').select_option('last-good')
        self.accept = False
        loc('#mp-apply').click()
        expect(loc('#run-spec')).to_have_value('2')
        self.accept = True
        loc('#mp-apply').click()
        expect(loc('#run-spec')).to_have_value('8')
        expect(loc('#mp-status')).to_contain_text('当前服务保持不变')
        self.assertFalse(self.fixture.calls)
        self.assertTrue(engine.manager.running())

    def test_failure_recovery_keeps_service_and_exact_names(self):
        self.open('mp')
        loc = self.loc
        expect(loc('#mp-choice')).to_have_value('last-good')
        loc('#mp-name').fill('性能优先')
        loc('#mp-create').click()
        expect(loc('#mp-choice option')).to_have_count(2)
        self.page.evaluate("I18N.setLocale('en',{persist:false})")
        expect(loc('#mp-choice option:checked')).to_have_text('性能优先')
        self.page.evaluate("I18N.setLocale('zh-CN',{persist:false})")
        loc('#mp-toggle').click()
        with self.page.expect_response(self.origin+'/api/settings'):
            loc('#run-spec').fill('2')
            loc('#run-spec').blur()
        # A live router can still answer /health when its model failed to load.
        self.fixture.state.update(loaded=False, models=[{'id':'demo','status':{'value':'failed'}}])
        self.refresh()
        expect(loc('#run-service-state')).to_contain_text('出错')
        loc('#mp-recover').click()
        expect(loc('#mp-choice')).to_have_value('last-good')
        loc('#mp-apply').click()
        expect(loc('#run-spec')).to_have_value('8')
        self.assertFalse(self.fixture.calls)
        self.assertTrue(engine.manager.running())

    def test_game_confirmation_and_demand_reload(self):
        self.open('mi')
        loc = self.loc
        loc('#mi-mode').select_option('game')
        expect(loc('#mi-save')).to_have_text('保存并释放显存')
        self.accept = False
        loc('#mi-save').click()
        self.assertFalse(self.fixture.calls)
        self.assertEqual(self.idle.view()['options']['mode'],'performance')
        self.accept = True
        with self.page.expect_response(self.origin+'/api/model-idle/game'):
            loc('#mi-save').click()
        self.assertEqual(self.fixture.calls,['/v1/unload'])
        self.assertTrue(engine.manager.running())
        args = [cfg.load(), {'messages':[{'role':'user','content':'demo'}]}, 5,'demo','demo-1']
        with self.assertRaisesRegex(ValueError,'确认本次加载'):
            engine.manager.chat(*args)
        engine.manager.chat(*args,allow_load=True)
        self.assertEqual(self.fixture.calls,['/v1/unload','/v1/chat/completions'])
        self.assertTrue(self.fixture.state['loaded'])

    def test_automatic_release_survives_closed_page_and_new_clients(self):
        self.open('mi')
        loc = self.loc
        loc('#mi-mode').select_option('custom')
        loc('#mi-unload-time').fill('1')
        loc('#mi-auto').check()
        loc('#mi-notify').uncheck()
        with self.page.expect_response(self.origin+'/api/model-idle/configure'):
            loc('#mi-save').click()
        self.page.close()
        for self.clock in range(0,60,4):
            self.idle.tick()
        self.fixture.state['activity']['requests'] += 1
        for self.clock in range(60,120,4):
            self.idle.tick()
        self.assertFalse(self.fixture.calls)
        self.clock=120
        self.idle.tick()
        self.assertEqual(self.fixture.calls,['/v1/unload'])
        self.assertFalse(self.fixture.state['loaded'])
        self.assertTrue(engine.manager.running())

    def test_wrong_origin_wrong_type_and_stale_control_do_not_release(self):
        opts={'ticket':self.idle.view()['ticket']}
        for headers, payload, expected in [
                ({'Content-Type':'application/json'},opts,403),
                ({'Content-Type':'application/json','Origin':'https://example.invalid'},opts,403),
                ({'Content-Type':'text/plain','Origin':self.origin},opts,403),
                ({'Content-Type':'application/json','Origin':self.origin},{'ticket':'expired'},409),
                ({'Content-Type':'application/json','Origin':self.origin},{'padding':'x'*100000},413)]:
            conn = http.client.HTTPConnection(*self.srv.server_address, timeout=5)
            try:
                conn.request('POST','/api/model-idle/unload',json.dumps(payload),headers)
                self.assertEqual(conn.getresponse().status,expected)
            finally:
                conn.close()
        self.assertFalse(self.fixture.calls)

    def test_layout_language_and_local_only(self):
        self.open('mp')
        loc=self.loc
        expect(loc('#mp-choice')).to_have_value('last-good')
        loc('#mp-all').check()
        for width,theme,lang,label in ((430,'dark','en','Model presets'),(1060,'light','ja','モデル設定プリセット'),
                                       (800,'dark','zh-TW','模型設定方案'),(1200,'light','zh-CN','模型配置方案')):
            self.page.set_viewport_size({'width':width,'height':760})
            self.page.evaluate('([theme,lang])=>{document.documentElement.dataset.theme=theme;return I18N.setLocale(lang,{persist:false})}',[theme,lang])
            expect(loc('#mp-toggle')).to_have_text(label)
            for panel in ('mp','mi'):
                if loc(f'#{panel}-panel').is_hidden():
                    loc(f'#{panel}-toggle').click()
                self.assertTrue(loc('#model-tools').evaluate('x=>x.scrollWidth<=x.clientWidth+1'),(panel,width))
        self.remote = True
        self.refresh()
        expect(loc('#model-tools')).to_be_hidden()
        for path, body in [('/api/model-presets',None),('/api/model-presets/create',{}),('/api/model-idle/unload',{})]:
            conn = http.client.HTTPConnection(*self.srv.server_address, timeout=5)
            try:
                conn.request('GET' if body is None else 'POST',path,None if body is None else json.dumps(body),
                             {'Origin':self.origin,'Content-Type':'application/json'})
                self.assertEqual(conn.getresponse().status,403)
            finally:
                conn.close()
        self.assertFalse(self.fixture.calls)


if __name__ == '__main__':
    unittest.main()
