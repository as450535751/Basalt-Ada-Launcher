"""Offline, deterministic scheduler tests; no delay, subprocess, model or GPU is needed."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from launcher import engine, listeners, model_idle as idle, settings as cfg


def status():
    return dict(service='basalt', model='demo', loaded=True, loading=False, external_sleep=False, asleep=False,
                models=[{'id': 'demo', 'status': {'value': 'loaded'}}], auto_load=True,
                activity={'requests': 2, 'last_request_at': 123, 'in_flight': 0})


def schema():
    req = {'properties': {'model': {'type': 'string'}}}
    ref = {'$ref': '#/components/schemas/ControlRequest'}
    return {'components': {'schemas': {'ControlRequest': req}}, 'paths': {
        path: {'post': {'operationId': op, 'requestBody': {'content': {'application/json': {'schema': ref}}}}}
        for path, op in [('/v1/unload', 'unloadModel'), ('/sleep', 'sleep'), ('/v1/load', 'loadModel')]}}


class Scheduling(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.object(cfg, 'DATA_DIR', Path(temp.name)))
        self.enterContext(patch.object(idle, 'CHECKPOINT', False))
        self.manager = engine.EngineManager()
        self.manager.proc = Mock(pid=400)
        self.manager.proc.poll.return_value = None
        self.manager._instance = 'managed'
        self.manager.phase, self.manager.port, self.manager.model_name = 'loaded', 8001, 'demo'
        self.manager._panel = {'mode': 'split', 'port': 8002}
        self.lookup = self.enterContext(patch.object(listeners, 'lookup', side_effect=lambda p: listeners.Listener(p, '127.0.0.1', 400, 10)))
        self.http = self.enterContext(patch.object(engine, 'http_json', side_effect=self.request))
        self.history = self.enterContext(patch.object(idle.model_presets, 'record'))
        self.data, self.clock, self.sent = status(), 0, []
        self.control = idle.Controller(self.manager, clock=lambda:self.clock)
        self.control.load()
        self.reply = None
        self.spec = schema()
        self.before_read = None
        self.alerts = self.enterContext(patch('launcher.tray.notify_idle'))

    def request(self, url, *args, payload=None, **kwargs):
        if url.endswith('/v1/status'):
            self.assertIn(':8001/', url)
            if self.before_read:
                self.before_read()
            return copy.deepcopy(self.data)
        self.assertIn(':8002/', url)
        if url.endswith('openapi.json'):
            return self.spec
        self.assertEqual(payload, {'model':'demo'})
        self.sent.append(url.split('/')[-1])
        if self.reply is not None:
            return self.reply
        action = self.sent[-1]
        self.data.update(loaded=action!='unload', asleep=action=='sleep')
        self.data['models'][0]['status']['value'] = 'loaded' if self.data['loaded'] else 'unloaded'
        return {'status':{'load':'loaded','unload':'unloaded','sleep':'asleep'}[action]}

    def configure(self, **overrides):
        options = dict(idle.DEFAULT, mode='custom', unload=1, automatic=True)
        options.update(overrides)
        self.control.command('configure', {'options':options, 'revision':self.control.view()['revision']})
        self.control.tick()

    def advance(self, n):
        for _ in range(n//4):
            self.clock += 4
            self.control.tick()

    def command(self, action):
        self.control.command(action, {'ticket':self.control.view()['ticket']})

    def test_default_off_and_manual_roundtrip(self):
        self.advance(240)
        self.assertFalse(self.sent)
        self.command('unload')
        self.advance(4)
        self.assertEqual(self.control.view()['actions'], ['load'])
        self.command('load')
        self.assertEqual(self.sent, ['unload','load'])
        self.assertTrue(self.manager.running())

    def test_verified_auto_release_and_notice_once(self):
        self.configure()
        self.advance(56)
        self.alerts.assert_called_once()
        self.assertFalse(self.sent)
        self.advance(4)
        self.assertEqual(self.sent,['unload'])
        self.advance(120)
        self.assertEqual(self.sent,['unload'])

    def test_new_request_resets_timer_even_between_samples(self):
        self.configure()
        self.advance(56)
        old = self.control.view()['ticket']
        self.data['activity']['requests'] += 1
        self.advance(4)
        self.assertFalse(self.sent)
        with self.assertRaises(idle.Refused):
            self.control.command('unload', {'ticket':old})
        self.advance(60)
        self.assertEqual(self.sent,['unload'])

    def test_final_reread_prevents_racing_request(self):
        self.configure()
        self.advance(56)
        count = 0
        def on_read():
            nonlocal count
            count += 1
            if count == 2:
                self.data['activity']['in_flight'] = 1
        self.before_read = on_read
        self.advance(4)
        self.assertEqual(count,2)
        self.assertFalse(self.sent)

    def test_no_action_on_incomplete_or_busy_state(self):
        for change in (dict(loading=True), dict(paused=True), dict(swap={'to':'b'}), dict(loaded=None),
                       dict(external_sleep=True), dict(auto_load=False), dict(activity={}), dict(activity=None),
                       dict(model='other'), dict(queue_limits={'waiting':1}),dict(models=[]),
                       dict(activity={'requests':1,'in_flight':1,'last_request_at':1}), dict(queue_limits={}),
                       dict(models=status()['models']+[{'id':'second'}]), dict(vram={'pending':{'reserve_mib':8}})):
            with self.subTest(keys=list(change)):
                self.data = dict(status(), **change)
                self.configure()
                self.advance(64)
                self.assertFalse(self.control.view()['actions'])
                self.assertFalse(self.sent)

    def test_deferral_and_skip(self):
        self.configure()
        self.advance(48)
        self.command('defer')
        self.advance(4)
        self.assertEqual(self.control.view()['seconds'], 908)
        self.advance(892)
        self.assertFalse(self.sent)
        self.command('skip')
        self.data['paused'] = True
        self.advance(20)
        self.data['paused'] = False
        self.advance(160)
        self.assertFalse(self.sent)
        self.data['activity']['last_request_at'] += 1
        self.advance(64)
        self.assertEqual(self.sent, ['unload'])

    def test_lost_observation_and_manual_stop_do_not_restart(self):
        self.configure()
        self.advance(56)
        self.clock += 300
        self.assertFalse(self.control.view()['actions'])
        self.advance(4)
        self.assertFalse(self.sent)
        self.manager.proc = None
        self.advance(120)
        self.assertFalse(self.sent)
        self.assertFalse(self.control.view()['actions'])

    def test_listener_mismatch_and_new_process(self):
        self.configure()
        self.manager._instance = 'other'
        with self.assertRaises(idle.Refused):
            self.command('unload')
        self.lookup.side_effect=lambda port: listeners.Listener(port, '127.0.0.1', 400, port)
        self.advance(88)
        self.assertFalse(self.sent)
        self.assertFalse(self.control.view()['actions'])

    def test_old_engine_and_pool(self):
        self.spec['components']={}
        self.configure()
        self.advance(80)
        self.assertFalse(self.control.view()['actions'])
        self.spec=schema()
        self.manager.active_config={'models':[{'gpu-mode':'pool'}]}
        self.manager._instance='pool'
        self.advance(80)
        self.assertFalse(self.control.view()['actions'])
        self.assertFalse(self.sent)

    def test_native_timer_and_reminder_do_not_double_schedule(self):
        self.manager.native_idle = True
        self.configure()
        self.advance(100)
        self.manager.native_idle = False
        self.configure(automatic=False)
        self.advance(36)
        self.assertTrue(self.control.view()['notice'])
        self.advance(64)
        self.assertFalse(self.sent)
        self.assertIsNone(self.control.view()['notice'])

    def test_unconfirmed_auto_action_is_not_replayed(self):
        self.configure()
        self.reply = {'status':'busy'}
        self.advance(240)
        self.assertEqual(self.sent,['unload'])
        self.data['activity']['requests'] += 1
        self.reply = None
        self.advance(68)
        self.assertEqual(self.sent,['unload','unload'])

    def test_malformed_or_inconsistent_snapshot(self):
        self.configure()
        for wrong in ({'asleep':True}, {'external_sleep':True}, {'auto_load':False}, {'loading':True}, {'paused':True}):
            self.data = status()
            self.data['models'][0].update(wrong)
            self.advance(72)
            self.assertFalse(self.control.view()['actions'])
        self.assertFalse(self.sent)

    def test_shutdown_during_last_probe(self):
        self.configure()
        self.before_read = self.control.close
        with self.assertRaises(idle.Refused):
            self.command('unload')
        self.assertFalse(self.sent)

    def test_game_mode_is_explicit_and_uses_original_ticket(self):
        self.configure()
        view = self.control.view()
        opts = dict(idle.DEFAULT, mode='game')
        self.data['activity']['requests'] += 1
        with self.assertRaises(idle.Refused):
            self.control.command('game',dict(options=opts,revision=view['revision'],ticket=view['ticket']))
        self.assertFalse(self.sent)
        self.control.tick()
        self.control.command('game',dict(options=opts,revision=view['revision'],ticket=self.control.view()['ticket']))
        self.assertEqual(self.sent,['unload'])
        self.assertEqual(self.control.view()['options'],opts)

    def test_tray_accept_cancel_and_defer(self):
        from launcher import tray
        self.configure()
        fake = Mock()
        fake.CreatePopupMenu.return_value = 101
        icon = object.__new__(tray.TrayIcon)
        icon._language = 'zh-CN'
        def sync_thread(*args, target, **kwargs):
            return Mock(start=target)
        with patch.object(idle, 'controller', self.control), patch.object(tray,'user32',fake), \
                patch.object(tray.threading,'Thread',side_effect=sync_thread):
            fake.TrackPopupMenu.return_value = 3
            fake.MessageBoxW.return_value = 7
            icon._show_menu(1)
            self.assertFalse(self.sent)
            fake.TrackPopupMenu.return_value = 4
            icon._show_menu(1)
            self.control.tick()
            self.assertEqual(self.control.view()['seconds'],960)
            fake.TrackPopupMenu.return_value = 3
            fake.MessageBoxW.return_value = 6
            icon._show_menu(1)
            self.assertEqual(self.sent,['unload'])
            self.assertEqual(fake.DestroyMenu.call_count,3)

    def test_windows_balanced_skips_sleep(self):
        self.configure(mode='balanced',sleep=10,unload=30)
        self.assertEqual(self.control.view()['next'],'unload')
        self.assertEqual(self.control.view()['seconds'],1800)
        self.assertNotIn('sleep',self.control.view()['actions'])

    def test_sleep_then_unload_when_supported(self):
        with patch.object(idle,'CHECKPOINT',True):
            self.configure(sleep=1,unload=2)
            self.advance(120)
        self.assertEqual(self.sent,['sleep','unload'])

    def test_unsupported_reply_not_success(self):
        self.configure()
        self.reply={'status':'unsupported'}
        with self.assertRaises(idle.Refused):
            self.command('unload')
        self.assertFalse(self.control.view()['actions'])

    def test_only_ready_verified_launch_is_recorded(self):
        self.manager.launch_snapshot={'demo':1}
        self.data.update(loading=True)
        self.advance(4)
        self.history.assert_not_called()
        self.data.update(loading=False)
        self.advance(16)
        self.history.assert_called_once()
        self.assertTrue(self.history.call_args.kwargs['ready'])
        self.data['activity']['requests'] += 1
        self.advance(4)
        self.assertFalse(self.history.call_args.kwargs['ready'])

    def test_preferences_validate_restore_and_corrupt(self):
        previous = self.control.view()['revision']
        self.configure()
        restored = idle.Controller(self.manager)
        restored.load()
        self.assertEqual(restored.view()['options'],self.control.view()['options'])
        with self.assertRaises(idle.Refused):
            self.control.command('configure',{'revision':previous,'options':idle.DEFAULT})
        for values in (dict(unload=True),dict(sleep=2),dict(unload=1441),dict(mode='bad'),dict(notify='yes')):
            with self.assertRaises(ValueError):
                self.configure(**values)
        (cfg.DATA_DIR/'model-idle.json').write_text(json.dumps({'unload':1}))
        restored.load()
        self.assertTrue(restored.view()['config_error'])
        self.assertEqual(restored.view()['options'], idle.DEFAULT)


if __name__ == '__main__':
    unittest.main()
