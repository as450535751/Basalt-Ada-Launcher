"""Windows desktop tests: temporary PE headers, isolated data and fake dispatch."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import ctypes as ct
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from launcher import settings, workbenches as wb


def image(path, *, machine=0x8664, magic=0x20b, flags=2, subsystem=2):
    # Only PE headers, no code or entry point.
    data = bytearray(1024)
    struct.pack_into('<2s58xI', data, 0, b'MZ', 128)
    struct.pack_into('<4sHH12xHHH66xH', data, 128, b'PE\0\0', machine, 1, 240, flags, magic, subsystem)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def shortcut(path, target, extra=0):
    header = bytearray(76)
    header[:20] = bytes.fromhex('4c000000 01140200 00000000 c0000000 00000046')
    struct.pack_into('<I', header, 20, 0x83 | extra)
    target = (str(target) + '\0').encode('utf-16-le')
    info = struct.pack('<9I', 40 + len(target), 36, 1, 0, 36, 0, 37, 38, 38 + len(target))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + b'\x02\0\0\0' + info + b'\0\0' + target + b'\0\0')


class Isolated(unittest.TestCase):
    def setUp(self):
        if os.name != 'nt':
            self.skipTest('Windows desktop APIs')
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data = self.root / 'data'
        self.file = self.data / 'workbenches.json'
        self.enterContext(patch.object(settings, 'DATA_DIR', self.data))
        self.enterContext(patch.object(settings, 'load', side_effect=AssertionError('unexpected settings read')))
        self.enterContext(patch.object(settings, 'save', side_effect=AssertionError('unexpected settings write')))


class WindowsBoundary(Isolated):
    def setUp(self):
        super().setUp()
        self.popen = self.enterContext(patch.object(subprocess, 'Popen'))
        self.dialog = self.enterContext(patch.object(ct.windll, 'comdlg32'))
        self.variables = {'APPDATA': str(self.root / 'roaming'), 'LOCALAPPDATA': str(self.root / 'local'),
                          'ProgramFiles': str(self.root / 'Program Files'), 'PATH': str(self.root / 'ignore')}
        self.enterContext(patch.object(os, 'environ', self.variables))
        self.menu = self.root / 'roaming/Microsoft/Windows/Start Menu/Programs'

    def test_controlled_directories_and_shortcuts_only(self):
        desktop = image(self.root / '其他位置' / 'opencode-desktop.exe')
        shortcut(self.menu / 'OpenCode.lnk', desktop)
        shortcut(self.menu / 'OpenCode/OpenCode.lnk', desktop)
        code = image(self.root / 'local/Programs/Microsoft VS Code/Code.exe')
        cursor = image(self.root / 'Program Files/Cursor/Cursor.exe')
        image(self.root / 'ignore/Windsurf.exe')
        image(self.root / 'local/OpenCode/opencode.exe')
        image(self.root / 'local/Programs/Zed/Zed.exe', subsystem=3)
        with patch.object(Path, 'rglob', side_effect=AssertionError('recursive search')):
            self.assertEqual(wb._discover(), [('OpenCode Desktop', str(desktop)),
                                              ('Visual Studio Code', str(code)), ('Cursor', str(cursor))])
        self.assertFalse(self.data.exists())
        self.dialog.GetOpenFileNameW.assert_not_called()
        self.popen.assert_not_called()

    def test_cli_malformed_links_and_argument_shortcuts_rejected(self):
        link = self.menu / 'OpenCode.lnk'
        shortcut(link, image(self.root / 'opencode.exe'))
        self.assertEqual(wb._discover(), [])
        desktop = image(self.root / 'opencode-desktop.exe')
        for extra in (0x20, 0x2000, 0x200, 0x1000):
            shortcut(link, desktop, extra)
            self.assertEqual(wb._discover(), [])
        link.write_bytes(link.read_bytes()[:77])
        self.assertEqual(wb._discover(), [])
        self.popen.assert_not_called()

    def test_native_unicode_single_file_picker_cancel_and_error(self):
        path = str(self.root / '测试 Editor.exe')

        def select(ptr):
            dialog = ptr._obj
            self.assertEqual(dialog.lStructSize, 152 if ct.sizeof(ct.c_void_p) == 8 else 88)
            self.assertIn('*.exe', dialog.lpstrFilter)
            self.assertFalse(dialog.Flags & 0x200)  # OFN_ALLOWMULTISELECT
            self.assertEqual(dialog.Flags & 0x101808, 0x101808)
            self.assertGreater(dialog.nMaxFile, len(path))
            source = ct.create_unicode_buffer(path)
            ct.memmove(dialog.lpstrFile, source, ct.sizeof(source))
            return 1

        self.dialog.GetOpenFileNameW.side_effect = select
        self.assertEqual(wb._pick(), path)
        self.dialog.GetOpenFileNameW.side_effect = None
        self.dialog.GetOpenFileNameW.return_value = 0
        self.dialog.CommDlgExtendedError.return_value = 0
        self.assertEqual(wb._pick(), '')
        self.dialog.CommDlgExtendedError.return_value = 1
        with self.assertRaises(OSError):
            wb._pick()
        self.popen.assert_not_called()

    def test_dispatch_uses_one_executable_and_sanitized_environment(self):
        path = self.root / '测试 & Editor.exe'
        self.variables.update(PATH='bundle;normal;engine', SYSTEMROOT='system', BASALT_FIX_DIR='engine',
                              BASALT_MODEL='fixture', CUDA_VISIBLE_DEVICES='fixture', CUSTOM_KEY='fixture',
                              PYTHONPATH='fixture', _PYI_APPLICATION_HOME_DIR='fixture')
        with patch.object(sys, '_MEIPASS', 'bundle', create=True):
            wb._launch(str(path))
        self.popen.assert_called_once()
        args, kw = self.popen.call_args
        self.assertEqual(args, ([str(path)],))
        self.assertEqual(kw['executable'], str(path))
        self.assertEqual(kw['cwd'], str(self.root))
        self.assertIs(kw['shell'], False)
        self.assertIs(kw['close_fds'], True)
        self.assertEqual(kw['env']['PATH'], 'normal')
        self.assertEqual(kw['env']['SYSTEMROOT'], 'system')
        self.assertFalse(any(v == 'fixture' for v in kw['env'].values()))
        self.assertEqual({kw[k] for k in ('stdin', 'stdout', 'stderr')}, {subprocess.DEVNULL})


class Workbenches(Isolated):
    def setUp(self):
        super().setUp()
        self.launch = self.enterContext(patch.object(wb, '_launch'))
        self.picker = self.enterContext(patch.object(wb, '_pick', return_value=''))
        self.scan = self.enterContext(patch.object(wb, '_discover', return_value=[]))
        self.first = image(self.root / '模拟安装' / 'opencode-desktop.exe')
        self.second = image(self.root / '便携 Editor.exe', machine=0x14c, magic=0x10b)

    def pick(self, path):
        self.picker.return_value = str(path)
        return wb.apply('pick', {})['items'][-1]['id']

    def enable(self, path=None):
        key = self.pick(path or self.first)
        wb.apply('default', {'id': key})
        result = wb.apply('auto', {'enabled': True})
        self.assertEqual((result['default_id'], result['auto_open']), (key, True))
        return key

    def stored(self):
        return json.loads(self.file.read_bytes())

    def test_empty_list_and_cancel_do_not_write(self):
        empty = dict(ok=True, items=[], default_id='', auto_open=False)
        self.assertEqual(wb.snapshot(), empty)
        self.assertEqual(wb.apply('pick', {}), dict(empty, cancelled=True))
        self.assertEqual(wb.auto_target(), '')
        self.assertFalse(wb.open_if_enabled('unknown'))
        self.assertFalse(self.data.exists())
        self.scan.assert_not_called()
        self.launch.assert_not_called()

    def test_registered_list_is_read_only_and_does_not_hash_the_program(self):
        key = self.enable()
        self.picker.reset_mock()
        with patch.object(wb, '_digest', side_effect=AssertionError('unexpected full-file read')), \
                patch.object(wb, '_save', side_effect=AssertionError('unexpected write')):
            current = wb.snapshot()
        self.assertEqual(current['default_id'], key)
        self.assertTrue(current['items'][0]['available'])
        self.assertTrue(current['auto_open'])
        self.scan.assert_not_called()
        self.picker.assert_not_called()
        self.launch.assert_not_called()

    def test_one_busy_candidate_does_not_cancel_the_whole_scan(self):
        self.scan.return_value = [('Busy', str(self.first)), ('Available', str(self.second))]
        original = wb._read_exclusive

        def busy(path):
            if path == self.first:
                raise PermissionError('fixture busy')
            return original(path)

        with patch.object(wb, '_read_exclusive', side_effect=busy):
            current = wb.apply('scan', {})
            with self.assertRaises(OSError):
                self.pick(self.first)
        self.assertEqual([i['name'] for i in current['items']], ['Available'])
        self.assertEqual(wb.snapshot(), current)
        self.assertEqual(len(wb.apply('scan', {})['items']), 2)
        self.launch.assert_not_called()

    def test_duplicate_scan_and_rename_preserve_preferences(self):
        key = self.enable(self.second)
        item, = wb.snapshot()['items']
        self.assertEqual(item, dict(id=key, name='便携 Editor', path=str(self.second), source='custom', available=True))
        self.assertNotIn('Editor', key)
        wb.apply('rename', {'id': key, 'name': '  开发 & <本机>  '})
        self.scan.return_value = [('OpenCode Desktop', str(self.first)), ('重复', str(self.first).upper()),
                                  ('同一文件', self.second.as_posix()), ('已删除', str(self.root / 'gone.exe'))]
        result = wb.apply('scan', {})
        custom, detected = result['items']
        self.assertEqual(custom, dict(item, name='开发 & <本机>'))
        self.assertEqual(detected['source'], 'detected')
        self.assertEqual((result['default_id'], result['auto_open']), (key, True))
        self.assertEqual(wb.apply('scan', {}), result)
        self.picker.return_value = str(self.first).upper()
        self.assertEqual(wb.apply('pick', {}), result)
        before = self.file.read_bytes()
        self.picker.return_value = ''
        self.assertEqual(wb.apply('pick', {}), dict(result, cancelled=True))
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(set(result), {'ok', 'items', 'default_id', 'auto_open'})
        self.launch.assert_not_called()

    def test_manual_open_does_not_change_default_or_auto(self):
        first = self.enable()
        second = self.pick(self.second)
        before = self.file.read_bytes()
        result = wb.apply('open', {'id': second})
        self.assertEqual((result['default_id'], result['auto_open']), (first, True))
        self.launch.assert_called_once_with(str(self.second))
        self.assertEqual(self.file.read_bytes(), before)
        self.assertFalse(wb.open_if_enabled(second))
        self.assertFalse(wb.open_if_enabled(str(self.first)))
        self.assertTrue(wb.open_if_enabled(wb.auto_target()))
        self.assertEqual(self.launch.call_args.args, (str(self.first),))
        self.assertEqual(self.launch.call_count, 2)

    def test_change_clear_remove_default_and_rescan(self):
        with self.assertRaises(ValueError):
            wb.apply('auto', {'enabled': True})
        first = self.enable()
        second = self.pick(self.second)
        self.assertTrue(wb.apply('default', {'id': first})['auto_open'])
        self.assertFalse(wb.apply('default', {'id': second})['auto_open'])
        self.assertFalse(wb.open_if_enabled(first))
        wb.apply('auto', {'enabled': True})
        self.assertFalse(wb.apply('default', {'id': ''})['auto_open'])
        self.assertEqual(wb.auto_target(), '')
        wb.apply('default', {'id': first})
        wb.apply('auto', {'enabled': True})
        self.assertTrue(wb.apply('remove', {'id': second})['auto_open'])
        result = wb.apply('remove', {'id': first})
        self.assertEqual(result, dict(ok=True, items=[], default_id='', auto_open=False))
        self.assertTrue(self.first.is_file())
        self.assertFalse(wb.open_if_enabled(first))
        self.scan.return_value = [('OpenCode Desktop', str(self.first))]
        restored = wb.apply('scan', {})
        self.assertEqual(restored['items'][0]['id'], first)
        self.assertEqual(restored['default_id'], '')
        self.assertFalse(restored['auto_open'])
        self.launch.assert_not_called()

    def test_disable_after_capturing_auto_target(self):
        self.enable()
        captured = wb.auto_target()
        self.assertTrue(captured)
        wb.apply('auto', {'enabled': False})
        self.assertEqual(wb.auto_target(), '')
        self.assertFalse(wb.open_if_enabled(captured))
        self.assertFalse(wb.open_if_enabled(''))
        self.launch.assert_not_called()

    def test_missing_program_retained_but_not_opened(self):
        key = self.enable()
        before = self.file.read_bytes()
        self.first.unlink()
        current = wb.snapshot()
        self.assertFalse(current['items'][0]['available'])
        self.assertFalse(current['auto_open'])
        self.assertEqual(current['default_id'], key)
        self.assertEqual(wb.auto_target(), '')
        self.assertFalse(wb.open_if_enabled(key))
        for action in ('open', 'default'):
            with self.assertRaises(ValueError):
                wb.apply(action, {'id': key})
        with self.assertRaises(ValueError):
            wb.apply('auto', {'enabled': True})
        self.assertEqual(wb.apply('scan', {}), current)
        self.assertTrue(self.file.read_bytes() == before)
        self.assertFalse(wb.apply('remove', {'id': key})['items'])
        self.assertEqual(self.stored()['default_id'], '')
        self.assertFalse(self.stored()['consent'])
        self.launch.assert_not_called()

    def test_other_writes_preserve_missing_default_until_original_returns(self):
        key = self.enable()
        other = self.pick(self.second)
        consent = self.stored()['consent']
        offline = self.first.rename(self.root / 'disconnected.exe')
        self.scan.return_value = [('Missing', str(self.first)), ('Detected', str(image(self.root / 'third.exe')))]
        self.picker.return_value = str(image(self.root / 'fourth.exe'))
        for action, body in [('rename', {'id': other, 'name': 'Renamed'}), ('scan', {}), ('pick', {}),
                             ('remove', {'id': other})]:
            with self.subTest(action=action):
                result = wb.apply(action, body)
                db = self.stored()
                self.assertEqual(db['default_id'], key)
                self.assertTrue(db['consent'] == consent)
                self.assertEqual((result['default_id'], result['auto_open']), (key, False))
                self.assertEqual(wb.auto_target(), '')
                self.assertFalse(wb.open_if_enabled(key))
        offline.rename(self.first)
        self.assertEqual(wb.auto_target(), key)
        self.assertTrue(wb.snapshot()['auto_open'])
        self.launch.assert_not_called()
        self.assertTrue(wb.open_if_enabled(key))
        self.launch.assert_called_once_with(str(self.first))

    def test_explicit_changes_while_missing_revoke_consent(self):
        key = self.pick(self.first)
        other = self.pick(self.second)
        for action, body, expected in [('auto', {'enabled': False}, key), ('default', {'id': ''}, ''),
                                       ('default', {'id': other}, other)]:
            with self.subTest(action=action, body=body):
                wb.apply('default', {'id': key})
                wb.apply('auto', {'enabled': True})
                offline = self.first.rename(self.root / 'disconnected.exe')
                result = wb.apply(action, body)
                offline.rename(self.first)
                self.assertEqual((result['default_id'], result['auto_open']), (expected, False))
                self.assertEqual(self.stored()['default_id'], expected)
                self.assertFalse(self.stored()['consent'])
                self.assertEqual(wb.auto_target(), '')
                self.assertFalse(wb.open_if_enabled(key))
        self.launch.assert_not_called()

    def test_rescan_of_updated_default_requires_fresh_consent(self):
        key = self.enable()
        consent = self.stored()['consent']
        with self.first.open('ab') as stream:
            stream.write(b'update')
        self.assertFalse(wb.snapshot()['items'][0]['available'])
        self.assertFalse(wb.open_if_enabled(key))
        self.scan.return_value = [('Updated', str(self.first))]
        result = wb.apply('scan', {})
        self.assertTrue(result['items'][0]['available'])
        self.assertEqual((result['default_id'], result['auto_open']), (key, False))
        self.assertTrue(self.stored()['consent'] == consent)
        self.assertEqual(wb.auto_target(), '')
        self.assertFalse(wb.open_if_enabled(key))
        self.launch.assert_not_called()
        self.assertTrue(wb.apply('auto', {'enabled': True})['auto_open'])
        self.assertEqual(wb.auto_target(), key)
        self.assertTrue(wb.open_if_enabled(key))
        self.launch.assert_called_once_with(str(self.first))

    def test_changed_binary_still_blocked_with_same_size_and_mtime(self):
        key = self.enable()
        previous = self.stored()['consent']
        stamp = self.first.stat()
        self.first.write_bytes(self.first.read_bytes()[:-1] + b'!')
        os.utime(self.first, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        with self.assertRaises(ValueError):
            wb.apply('open', {'id': key})
        self.assertFalse(wb.open_if_enabled(key))
        self.assertEqual(self.pick(self.first), key)
        self.assertEqual(wb.snapshot()['default_id'], key)
        self.assertFalse(wb.snapshot()['auto_open'])
        self.assertEqual(wb.auto_target(), '')
        # Restoring a copied preference must not confirm a new registration at that path.
        wb.apply('auto', {'enabled': True})
        self.assertEqual(wb.auto_target(), key)
        self.file.write_text(json.dumps(dict(self.stored(), default_id=key, consent=previous)), encoding='utf-8')
        self.assertFalse(wb.open_if_enabled(key))
        self.launch.assert_not_called()

    def test_foreign_portable_preferences_are_inert(self):
        key = self.enable()
        other = self.root / 'portable'
        other.mkdir()
        (other / 'workbenches.json').write_bytes(self.file.read_bytes())
        with patch.object(settings, 'DATA_DIR', other):
            self.assertFalse(wb.snapshot()['items'][0]['available'])
            self.assertEqual(wb.auto_target(), '')
            self.assertFalse(wb.open_if_enabled(key))
            with self.assertRaises(ValueError):
                wb.apply('open', {'id': key})
            self.assertEqual(self.pick(self.first), key)
            self.assertTrue(wb.snapshot()['items'][0]['available'])
            self.assertEqual(wb.auto_target(), '')
        self.assertEqual(wb.auto_target(), key)
        self.launch.assert_not_called()

    def test_edited_path_id_and_copied_consent_cannot_authorize_launch(self):
        self.enable()
        db = self.stored()
        new_key = wb._key(str(self.second))
        db['items'][0].update(id=new_key, path=str(self.second), source='detected')
        db['default_id'] = new_key
        self.file.write_text(json.dumps(db), encoding='utf-8')
        with self.assertRaises(ValueError):
            wb.apply('open', {'id': new_key})
        self.assertFalse(wb.open_if_enabled(new_key))
        self.pick(self.second)
        self.file.write_text(json.dumps(dict(self.stored(), default_id=new_key, consent=db['consent'])), encoding='utf-8')
        self.assertFalse(wb.open_if_enabled(new_key))
        self.launch.assert_not_called()

    def test_invalid_input_and_unregistered_paths_never_reach_system(self):
        key = self.pick(self.first)
        self.picker.reset_mock()
        cases = [('unknown', {}), ('pick', {'path': str(self.second)}), ('scan', None), ('open', {}),
                 ('open', {'id': str(self.first)}), ('open', {'id': key, 'args': []}), ('remove', {'id': ''}),
                 ('open', {'id': True}), ('default', {'id': 1}), ('default', {'id': 'missing'}),
                 ('rename', {'name': 'missing'})]
        cases += [('auto', {'enabled': value}) for value in ('false', 0, 1, None, {}, [])]
        cases += [('rename', {'id': key, 'name': v}) for v in (' ', 'x' * 81, 'a\nb', '\ud800', None, 3)]
        before = self.file.read_bytes()
        for action, body in cases:
            with self.subTest(action=action), self.assertRaises(ValueError):
                wb.apply(action, body)
        self.assertEqual(before, self.file.read_bytes())
        self.launch.assert_not_called()
        self.scan.assert_not_called()
        self.picker.assert_not_called()

    def test_reject_non_desktop_nonlocal_and_non_file(self):
        fake = self.root / 'fake.exe'
        fake.write_bytes(b'MZ')
        folder = self.root / 'directory.exe'
        folder.mkdir()
        bad = [fake, folder, 'relative.exe', r'\\invalid.example\fixture\a.exe', r'\\?\C:\fixture.exe',
               str(self.first) + ':alt.exe', str(self.first) + ' --arg', '"' + str(self.first) + '"',
               self.root / 'missing.exe', image(self.root / 'opencode.exe'), image(self.root / 'test.cmd'),
               image(self.root / 'test.lnk'), image(self.root / 'console.exe', subsystem=3),
               image(self.root / 'wrong.exe', machine=0xaa64), image(self.root / 'dll.exe', flags=0x2002)]
        for index, path in enumerate(bad):
            with self.subTest(case=index), self.assertRaises(ValueError):
                self.pick(path)
        with patch.object(ct.windll.kernel32, 'GetDriveTypeW', return_value=4), self.assertRaises(ValueError):
            self.pick(self.first)
        self.assertFalse(self.file.exists())
        self.launch.assert_not_called()

    def test_parent_reparse_point_rejected_before_reading_child(self):
        original = Path.lstat

        def lstat(path):
            if path == self.first.parent:
                return Mock(st_file_attributes=0x400)
            if path == self.first:
                self.fail('followed a junction')
            return original(path)

        with patch.object(Path, 'lstat', lstat), self.assertRaises(ValueError):
            self.pick(self.first)
        self.assertFalse(self.data.exists())

    def test_bad_or_oversize_registry_preserved(self):
        key = self.enable()
        valid = self.stored()
        row = valid['items'][0]
        invalid = [b'{', b'[]', b'\xff', b' ' * (wb._MAX_BYTES + 1), b'{"items":[],"items":[]}',
                   json.dumps(dict(valid, items=[row, row])).encode(), json.dumps(dict(valid, version=True)).encode(),
                   json.dumps(dict(valid, default_id='ghost')).encode(), json.dumps(dict(valid, consent=True)).encode(),
                   json.dumps(dict(valid, items=[dict(row, path=str(self.second))])).encode()]
        self.scan.return_value = [('Second', str(self.second))]
        for index, content in enumerate(invalid):
            self.file.write_bytes(content)
            for call in (wb.snapshot, lambda: wb.apply('scan', {}), lambda: wb.open_if_enabled(key)):
                with self.subTest(case=index), self.assertRaises(OSError):
                    call()
            self.assertEqual(content, self.file.read_bytes())
        self.launch.assert_not_called()

    def test_atomic_failure_keeps_previous_file_and_short_errors(self):
        key = self.enable()
        before = self.file.read_bytes()
        with patch.object(os, 'replace', side_effect=OSError('PRIVATE-FIXTURE')):
            with self.assertRaises(OSError) as err:
                wb.apply('remove', {'id': key})
        self.assertNotIn('PRIVATE-FIXTURE', str(err.exception))
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(list(self.data.iterdir()), [self.file])
        self.launch.side_effect = OSError('PRIVATE-FIXTURE')
        with self.assertRaises(OSError) as err:
            wb.apply('open', {'id': key})
        self.assertNotIn('PRIVATE-FIXTURE', str(err.exception))
        self.assertEqual(wb.auto_target(), key)

    def test_writer_cannot_replace_during_launch(self):
        key = self.enable()

        def blocked(path):
            with self.assertRaises(OSError):
                Path(path).write_bytes(b'changed')
            with self.assertRaises(OSError):
                os.replace(self.second, path)

        self.launch.side_effect = blocked
        self.assertTrue(wb.open_if_enabled(key))
        self.first.unlink()  # handle released after dispatch

    def test_slow_picker_allows_rename_but_no_second_dialog(self):
        first = self.pick(self.first)
        entered, release = threading.Event(), threading.Event()

        def wait_for_user():
            entered.set()
            self.assertTrue(release.wait(5))
            return str(self.second)

        self.picker.side_effect = wait_for_user
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(wb.apply, 'pick', {})
            try:
                self.assertTrue(entered.wait(3))
                with self.assertRaises(ValueError):
                    wb.apply('pick', {})
                wb.apply('rename', {'id': first, 'name': '保留'})
            finally:
                release.set()
            self.assertEqual([v['name'] for v in result.result()['items']], ['保留', '便携 Editor'])

    def test_concurrent_scans_are_merged(self):
        barrier = threading.Barrier(8)

        def candidate():
            number = barrier.wait(5)
            path = image(self.root / f'fixture{number}.exe')
            return [(path.stem, str(path))]

        self.scan.side_effect = candidate
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(lambda _: wb.apply('scan', {}), range(8)))
        self.assertEqual(sorted(len(r['items']) for r in results), list(range(1, 9)))
        self.assertEqual(len({r['id'] for r in wb.snapshot()['items']}), 8)
        self.launch.assert_not_called()

    def test_preferences_survive_fresh_python_process_and_parallel_writers(self):
        key = self.enable()
        paths = [image(self.root / f'worker{i}.exe') for i in range(4)]
        child = '''
import sys
from pathlib import Path
from unittest.mock import patch
from launcher import settings, workbenches as wb
settings.DATA_DIR = Path(sys.argv[1])
with patch.object(wb, '_pick', return_value=sys.argv[2]), patch.object(wb, '_launch') as start:
    assert wb.auto_target() == sys.argv[3]
    wb.apply('pick', {})
    start.assert_not_called()
'''

        def worker(path):
            return subprocess.run([sys.executable, '-B', '-c', child, str(self.data), str(path), key],
                                  cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=20).returncode

        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(list(pool.map(worker, paths)), [0] * len(paths))
        current = wb.snapshot()
        self.assertEqual(len(current['items']), len(paths) + 1)
        self.assertEqual((current['default_id'], current['auto_open']), (key, True))


if __name__ == '__main__':
    unittest.main()
