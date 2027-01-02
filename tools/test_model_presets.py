"""Offline coverage of named profiles, inheritance, stale changes and launch recovery."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from launcher import model_presets as presets, profiles, settings as cfg


class Library(unittest.TestCase):
    gpus = [{"index": 0}, {"index": 1}]

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        self.enterContext(patch.multiple(cfg, DATA_DIR=root, APP_DIR=root, LOG_DIR=root, RUN_DIR=root,
                                         MODELS_FILE=root/'models.json', SETTINGS_FILE=root/'settings.json', _PREVIEW={}))
        self.enterContext(patch.dict(os.environ, CUDA_VISIBLE_DEVICES="0,1"))
        self.paths = []
        for name in ("模型 A", "模型 B"):
            model = root / name / 'Example.basalt'
            model.parent.mkdir()
            model.touch()
            self.paths.append(str(model))
        cfg.save_models([{"path": p} for p in self.paths])
        cfg.save(dict(engine_dir=str(root), last_model=self.paths[0]))

    def edit(self, **fields):
        s = cfg.load()
        profiles.update(s, fields, 8799, gpus=self.gpus)
        cfg.save(s)

    def view(self):
        return presets.snapshot(cfg.load(), self.gpus)

    def change(self, action, view=None, **args):
        meta = self.view() if view is None else view
        return presets.change(action, {**{k: meta[k] for k in ('path', 'revision', 'profile_revision')}, **args}, self.gpus)

    def create(self, name="极速"):
        return self.change('create', name=name)['id']

    def export(self, key):
        name = self.change('export', id=key)['file']
        self.assertRegex(name, r'^basalt-\d{8}-\d{6}-[a-f0-9]{8}\.json$')
        return json.loads((cfg.DATA_DIR/'preset-exports'/name).read_text('utf-8'))

    def test_two_schemes_survive_reopen_and_model_switch(self):
        self.edit(max_context=32768, spec=0, resident_experts=False, gpu='1,0', gpu_mode='split', gpu_share='3,1')
        fast = self.create()
        self.edit(max_context=131072, spec=4, resident_experts=True, gpu='0', gpu_mode='', gpu_share='')
        long = self.create('文档')
        self.edit(last_model=self.paths[1])
        self.assertFalse(self.view()['items'])
        self.create()
        self.edit(last_model=self.paths[0])
        self.change('apply', id=fast)
        self.assertEqual([row['same'] for row in self.view()['items']], [True, False])
        a = profiles.select(cfg.load())
        self.assertEqual((a['spec'], a['max_context'], a['gpu'], a['gpu_share']), (0, 32768, '1,0', '3,1'))
        self.assertIs(a['resident_experts'], False)
        self.change('apply', id=long)
        self.assertEqual(profiles.select(cfg.load())['max_context'], 131072)

    def test_names_overwrite_delete(self):
        id1 = self.create(' One ')
        for name in ('one', ' ', 'a'*49, 'aa\nbb'):
            with self.assertRaises(ValueError):
                self.create(name)
        id2 = self.create('Two')
        with self.assertRaises(ValueError):
            self.change('rename', id=id2, name='ONE')
        self.change('rename', id=id1, name='Three')
        self.edit(spec=3)
        self.change('overwrite', id=id1)
        self.change('delete', id=id2)
        self.assertEqual([(r['name'], r['same']) for r in self.view()['items']], [('Three', True)])
        self.change('delete', id=id1)
        self.assertEqual(profiles.select(cfg.load())['spec'], 3)

    def test_deployment_inherited_and_explicit_empty(self):
        deployment = Path(self.paths[0]).parent/'configs/basalt.json'
        def deploy(ctx):
            cfg._write_json(deployment, dict(version=2, models=[{'model': '../Example.basalt', 'max-context':ctx,
                                                                 'spec': 4, 'kv-resident': 40960}]))
        deploy(32768)
        self.edit(spec=0, kv_resident=None)
        first = self.create()
        self.edit(spec=4, kv_resident=40960, max_context=65536)
        deploy(131072)
        self.change('apply', id=first)
        s = profiles.select(cfg.load())
        self.assertIsNone(s['kv_resident'])
        self.assertEqual(s['spec'], 0)
        self.assertEqual(s['max_context'], 131072)
        self.assertNotIn('max_context', s['_overrides'])

    def test_portable_export_excludes_network_and_commands(self):
        self.edit(extra_args='--web-port 8888', port=8001, max_context=65536)
        key = self.create('../untouched')
        doc = self.export(key)
        self.assertEqual(self.export(key), doc)
        self.assertEqual(len(list((cfg.DATA_DIR/'preset-exports').glob('*.json'))), 2)
        self.assertEqual(doc['overrides'], {'max_context':65536})
        self.assertEqual(set(doc), {'format', 'name', 'overrides'})
        self.edit(extra_args='--no-ui', max_context=8192, port=8100)
        imported = self.change('import', document=json.dumps(doc), name='副本')['id']
        self.assertEqual(profiles.select(cfg.load())['max_context'], 8192)
        self.change('apply', id=imported)
        s = profiles.select(cfg.load())
        self.assertEqual((s['extra_args'], s['port'], s['max_context']), ('--no-ui', 8100, 65536))

    def test_invalid_imports_do_not_write(self):
        def doc(**fields):
            return json.dumps(dict(format=presets.FORMAT, name='x', overrides=fields))
        for value in (doc(extra_args='--no-ui'), doc(port=8891), doc(lan=True), doc(model='x'), doc(spec=17),
                      doc(gpu='1,1'), doc(gpu='2'), doc(vision=[]), doc(fit_max_tokens=1), doc(kv_pool=False),
                      doc(gpu_mode='split',gpu='0'), doc(alias='--help'), doc(spec={'x':1}), '{', '[]',
                      '{}' * 9000, '{"a":2,"a":3}', doc().replace(presets.FORMAT,'other')):
            with self.subTest(value=value[:70]), self.assertRaises(ValueError):
                self.change('import', name='x', document=value)
        self.assertEqual(self.view()['items'], [])

    def test_stale_tabs_and_wrong_model(self):
        key = self.create()
        old = self.view()
        self.create('新方案')
        with self.assertRaises(presets.Changed):
            self.change('delete', old, id=key)
        old = self.view()
        self.edit(spec=3)
        with self.assertRaises(presets.Changed):
            self.change('apply', old, id=key)
        self.edit(last_model=self.paths[1])
        with self.assertRaises(presets.Changed):
            self.change('apply', old, id=key)

    def test_good_launch_and_metrics_follow_actual_snapshot(self):
        self.edit(max_context=65536, spec=4)
        self.create()
        launch = presets.capture(profiles.select(cfg.load()))
        self.edit(max_context=8192)
        self.create('另一个')
        status = dict(model='Example', engine='0.12.0', last_timings=dict(predicted_per_second=71, at=123,
                      prompt_ms=1000, prompt_n=50, ttft_ms=12), input='not for storage')
        presets.record(launch, status, ready=True)
        old = self.view()
        for i in range(10):
            status['last_timings']['at'] += 1
            presets.record(launch, status, ready=False)
        a, b, last = self.view()['items']
        self.assertFalse(b['history'])
        self.assertEqual(len(a['history']), 5)
        self.assertEqual(a['history'][0]['ttft_ms'], 12)
        self.assertEqual(a['history'][0]['prompt_tps'], 50)
        self.assertEqual(a['history'], last['history'])
        self.assertNotIn('not for storage', presets._file(self.paths[0]).read_text('utf-8'))
        self.change('apply', old, id=presets.LAST)
        self.assertEqual(profiles.select(cfg.load())['max_context'],65536)
        with self.assertRaises(ValueError):
            self.change('delete', id=presets.LAST)

    def test_legacy_profile_and_corrupt_library(self):
        cfg._write_json(cfg.SETTINGS_FILE, {'last_model':self.paths[0], 'engine_dir':str(cfg.DATA_DIR),
                                           'spec':0, 'custom_extension':{'label':'legacy'}})
        key = self.create()
        self.assertEqual(self.export(key)['overrides']['spec'], 0)
        self.change('apply',id=key)
        self.assertEqual(cfg.read_stored()['custom_extension'], {'label':'legacy'})
        self.assertEqual(profiles.select(cfg.load())['spec'], 0)
        self.assertEqual(profiles.select(cfg.load(), self.paths[1])['spec'], cfg.DEFAULTS['spec'])
        file = presets._file(self.paths[0])
        file.write_text('{oops', encoding='utf-8')
        with self.assertRaises(ValueError):
            self.view()
        self.assertEqual(file.read_text('utf-8'), '{oops')

    def test_last_success_freezes_effective_values_after_deployment_change(self):
        file = Path(self.paths[0]).parent/'configs/basalt.json'
        def deploy(ctx):
            cfg._write_json(file, dict(version=2, models=[{'model':'../Example.basalt', 'max-context':ctx}]))
        deploy(8192)
        launch = presets.capture(profiles.select(cfg.load()))
        presets.record(launch, dict(model='Example'),ready=True)
        deploy(32768)
        self.change('apply',id=presets.LAST)
        self.assertEqual(profiles.select(cfg.load())['max_context'],8192)
        self.assertEqual(profiles.select(cfg.load(),deployed=True)['max_context'],32768)

    def test_stale_hardware_and_write_failure_do_not_change_current_settings(self):
        self.edit(gpu='1')
        key = self.create()
        self.edit(gpu='0')
        before = cfg.SETTINGS_FILE.read_bytes()
        with patch.object(self,'gpus',[{'index':0}]), patch.dict(os.environ,CUDA_VISIBLE_DEVICES='0'):
            with self.assertRaises(ValueError):
                self.change('apply',id=key)
        with patch.object(cfg,'_write_json',side_effect=OSError):
            with self.assertRaises(OSError):
                self.change('apply',id=key)
        self.assertEqual(before,cfg.SETTINGS_FILE.read_bytes())


if __name__ == '__main__':
    unittest.main()
