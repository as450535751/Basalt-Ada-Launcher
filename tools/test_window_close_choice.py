"""窗口关闭弹窗“记住选择”并发配置安全性的离线单元测试（不启动真实窗口或引擎）。

    python tools/test_window_close_choice.py
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from launcher import settings as cfg  # noqa: E402
from launcher import tray as tray_mod  # noqa: E402
from launcher import window  # noqa: E402


class _FakeEvents:
    def __init__(self) -> None:
        self.closing = _EventSlot()


class _EventSlot:
    def __init__(self) -> None:
        self.handlers: list = []

    def __iadd__(self, fn):
        self.handlers.append(fn)
        return self


class _FakeWindow:
    def __init__(self) -> None:
        self.events = _FakeEvents()
        self.shown = False
        self.destroyed = False

    def show(self) -> None:
        self.shown = True

    def destroy(self) -> None:
        self.destroyed = True


class WindowCloseChoiceTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data_dir = self.root / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings_file = self.data_dir / "settings.json"
        self.enterContext(patch.object(cfg, "DATA_DIR", self.data_dir))
        self.enterContext(patch.object(cfg, "LOG_DIR", self.data_dir / "logs"))
        self.enterContext(patch.object(cfg, "RUN_DIR", self.data_dir / "runs"))
        self.enterContext(patch.object(cfg, "SETTINGS_FILE", self.settings_file))
        self.enterContext(patch.object(cfg, "MODELS_FILE", self.data_dir / "models.json"))

    def _write_raw(self, payload: dict) -> None:
        self.settings_file.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def _read_raw(self) -> dict:
        return json.loads(self.settings_file.read_text(encoding="utf-8"))

    def test_remember_preserves_concurrent_updates_tray(self) -> None:
        initial = {
            "port": 8080,
            "max_context": 131072,
            "kv": "int8",
            "theme": "light",
            "locale": "zh-CN",
            "window_close_action": "ask",
        }
        self._write_raw(initial)
        logs: list[str] = []

        def fake_ask(hwnd, lang, *, log=None, icon_path=None, theme=None):
            self.assertEqual(hwnd, 42)
            self.assertEqual(lang, "zh-CN")
            self.assertEqual(theme, "light")
            # 模拟弹窗阻塞期间并发保存新配置（如端口、模型参数及自定义扩展字段）
            concurrent = dict(initial)
            concurrent.update({
                "port": 9091,
                "max_context": 65536,
                "kv": "fp16",
                "model_profiles": {"demo-model": {"port": 9092, "spec": 4}},
                "custom_extension": "keep-me",
            })
            self._write_raw(concurrent)
            return "tray", True

        action = window._resolve_close_action(
            initial,
            parent_hwnd=lambda: 42,
            icon_path=self.root / "icon.ico",
            ask_fn=fake_ask,
            log_fn=logs.append,
        )

        self.assertEqual(action, "tray")
        saved = self._read_raw()
        self.assertEqual(saved["window_close_action"], "tray")
        self.assertEqual(saved["port"], 9091)
        self.assertEqual(saved["max_context"], 65536)
        self.assertEqual(saved["kv"], "fp16")
        self.assertEqual(saved["model_profiles"], {"demo-model": {"port": 9092, "spec": 4}})
        self.assertEqual(saved["custom_extension"], "keep-me")
        self.assertTrue(any("关闭窗口行为已记住" in line for line in logs))

    def test_remember_preserves_concurrent_thread_save_exit(self) -> None:
        initial = {
            "port": 8080,
            "max_context": 32768,
            "window_close_action": "ask",
        }
        self._write_raw(initial)
        logs: list[str] = []

        def fake_ask(_hwnd, _lang, **_kwargs):
            done = threading.Event()

            def writer() -> None:
                with cfg.LOCK:
                    latest = cfg.read_stored()
                    latest["port"] = 18080
                    latest["max_context"] = 131072
                    cfg._write_json(cfg.SETTINGS_FILE, latest)
                done.set()

            thread = threading.Thread(target=writer)
            thread.start()
            thread.join(timeout=5)
            self.assertTrue(done.is_set())
            return "exit", True

        action = window._resolve_close_action(
            initial,
            parent_hwnd=0,
            ask_fn=fake_ask,
            log_fn=logs.append,
        )

        self.assertEqual(action, "exit")
        saved = self._read_raw()
        self.assertEqual(saved["window_close_action"], "exit")
        self.assertEqual(saved["port"], 18080)
        self.assertEqual(saved["max_context"], 131072)
        self.assertTrue(any("退出并停止引擎" in line for line in logs))

    def test_unchecked_remember_does_not_write_disk(self) -> None:
        initial = {
            "port": 8080,
            "window_close_action": "ask",
        }
        self._write_raw(initial)
        before_bytes = self.settings_file.read_bytes()
        logs: list[str] = []

        with patch.object(cfg, "_write_json", wraps=cfg._write_json) as spy_write, \
                patch.object(cfg, "save", wraps=cfg.save) as spy_save:
            action = window._resolve_close_action(
                initial,
                parent_hwnd=0,
                ask_fn=lambda *_args, **_kwargs: ("tray", False),
                log_fn=logs.append,
            )

        self.assertEqual(action, "tray")
        self.assertEqual(spy_write.call_count, 0)
        self.assertEqual(spy_save.call_count, 0)
        self.assertEqual(self.settings_file.read_bytes(), before_bytes)
        self.assertFalse(any("关闭窗口行为已记住" in line for line in logs))

    def test_cancel_does_not_write_disk_even_if_remember_true(self) -> None:
        initial = {
            "port": 8080,
            "window_close_action": "ask",
        }
        self._write_raw(initial)
        before_bytes = self.settings_file.read_bytes()
        logs: list[str] = []

        for result in ((None, False), (None, True), ("", True)):
            with self.subTest(result=result):
                with patch.object(cfg, "_write_json", wraps=cfg._write_json) as spy_write, \
                        patch.object(cfg, "save", wraps=cfg.save) as spy_save:
                    action = window._resolve_close_action(
                        initial,
                        parent_hwnd=0,
                        ask_fn=lambda *_args, _res=result, **_kwargs: _res,
                        log_fn=logs.append,
                    )
                self.assertIsNone(action)
                self.assertEqual(spy_write.call_count, 0)
                self.assertEqual(spy_save.call_count, 0)
                self.assertEqual(self.settings_file.read_bytes(), before_bytes)

    def test_corrupted_file_during_dialog_not_overwritten(self) -> None:
        initial = {
            "port": 8080,
            "window_close_action": "ask",
        }
        corrupted_samples = [
            b"{broken-json",
            b"",
            b"[1, 2, 3]\n",
            b"null\n",
        ]
        for raw_bytes in corrupted_samples:
            with self.subTest(raw_bytes=raw_bytes):
                self._write_raw(initial)
                logs: list[str] = []

                def fake_ask(_hwnd, _lang, _bad=raw_bytes, **_kwargs):
                    self.settings_file.write_bytes(_bad)
                    return "exit", True

                with patch.object(cfg, "_write_json", wraps=cfg._write_json) as spy_write:
                    action = window._resolve_close_action(
                        initial,
                        parent_hwnd=0,
                        ask_fn=fake_ask,
                        log_fn=logs.append,
                    )

                self.assertEqual(action, "exit")
                self.assertEqual(spy_write.call_count, 0)
                self.assertEqual(self.settings_file.read_bytes(), raw_bytes)
                self.assertTrue(any("保存关闭窗口行为失败" in line for line in logs))
                self.assertFalse(any("关闭窗口行为已记住" in line for line in logs))

    def test_preexisting_corrupted_file_not_overwritten(self) -> None:
        raw_bytes = b'{"port": 8080, broken'
        self.settings_file.write_bytes(raw_bytes)
        fallback = {"port": 8080, "window_close_action": "ask", "theme": "dark", "locale": "en"}
        logs: list[str] = []

        with patch.object(cfg, "_write_json", wraps=cfg._write_json) as spy_write:
            action = window._resolve_close_action(
                fallback,
                parent_hwnd=0,
                ask_fn=lambda *_args, **_kwargs: ("tray", True),
                log_fn=logs.append,
            )

        self.assertEqual(action, "tray")
        self.assertEqual(spy_write.call_count, 0)
        self.assertEqual(self.settings_file.read_bytes(), raw_bytes)
        self.assertTrue(any("保存关闭窗口行为失败" in line for line in logs))

    def test_read_stored_oserror_does_not_overwrite(self) -> None:
        initial = {"port": 9000, "window_close_action": "ask"}
        self._write_raw(initial)
        before_bytes = self.settings_file.read_bytes()
        logs: list[str] = []

        def fake_ask(_hwnd, _lang, **_kwargs):
            return "exit", True

        # 第一次读取用于判定动作，第二次在记住写盘时模拟读取权限失败
        orig_read_stored = cfg.read_stored
        calls = {"n": 0}

        def flaky_read():
            calls["n"] += 1
            if calls["n"] >= 2:
                raise PermissionError("simulated permission denied")
            return orig_read_stored()

        with patch.object(cfg, "read_stored", side_effect=flaky_read), \
                patch.object(cfg, "_write_json", wraps=cfg._write_json) as spy_write:
            action = window._resolve_close_action(
                initial,
                parent_hwnd=0,
                ask_fn=fake_ask,
                log_fn=logs.append,
            )

        self.assertEqual(action, "exit")
        self.assertEqual(spy_write.call_count, 0)
        self.assertEqual(self.settings_file.read_bytes(), before_bytes)
        self.assertTrue(any("保存关闭窗口行为失败" in line for line in logs))

    def test_geometry_save_preserves_concurrent_updates_and_extensions(self) -> None:
        self._write_raw({
            "port": 9091,
            "window_close_action": "tray",
            "custom_extension": {"keep": True},
        })

        window._save_window_geometry({"x": 12, "y": 34, "width": 1280, "height": 720})

        saved = self._read_raw()
        self.assertEqual(saved["window_geometry"], {"x": 12, "y": 34, "width": 1280, "height": 720})
        self.assertEqual(saved["port"], 9091)
        self.assertEqual(saved["window_close_action"], "tray")
        self.assertEqual(saved["custom_extension"], {"keep": True})

    def test_geometry_save_does_not_overwrite_corrupted_settings(self) -> None:
        raw_bytes = b'{"port": 8080, broken'
        self.settings_file.write_bytes(raw_bytes)

        with patch.object(cfg, "_write_json", wraps=cfg._write_json) as spy_write:
            with self.assertRaises(OSError):
                window._save_window_geometry({"x": 1, "y": 2, "width": 800, "height": 600})

        self.assertEqual(spy_write.call_count, 0)
        self.assertEqual(self.settings_file.read_bytes(), raw_bytes)

    def test_missing_settings_file_behavior(self) -> None:
        fallback = {"window_close_action": "ask"}
        logs: list[str] = []

        # 取消与不记住均不创建文件
        self.assertIsNone(window._resolve_close_action(
            fallback, ask_fn=lambda *_a, **_k: (None, False), log_fn=logs.append))
        self.assertFalse(self.settings_file.exists())

        self.assertEqual(window._resolve_close_action(
            fallback, ask_fn=lambda *_a, **_k: ("exit", False), log_fn=logs.append), "exit")
        self.assertFalse(self.settings_file.exists())

        # 勾选记住时仅写入 window_close_action
        self.assertEqual(window._resolve_close_action(
            fallback, ask_fn=lambda *_a, **_k: ("tray", True), log_fn=logs.append), "tray")
        self.assertEqual(self._read_raw(), {"window_close_action": "tray"})

    def test_non_ask_action_skips_dialog_and_write(self) -> None:
        self._write_raw({"port": 8088, "window_close_action": "tray"})
        before_bytes = self.settings_file.read_bytes()
        asked = {"dialog": False, "hwnd": False}

        def fail_hwnd():
            asked["hwnd"] = True
            return 1

        def fail_ask(*_args, **_kwargs):
            asked["dialog"] = True
            return "exit", True

        action = window._resolve_close_action(
            {"window_close_action": "ask"},
            parent_hwnd=fail_hwnd,
            ask_fn=fail_ask,
            log_fn=lambda _m: None,
        )

        self.assertEqual(action, "tray")
        self.assertFalse(asked["dialog"])
        self.assertFalse(asked["hwnd"])
        self.assertEqual(self.settings_file.read_bytes(), before_bytes)

    def test_open_native_closing_callback_end_to_end_offline(self) -> None:
        """离线 stub pywebview，验证 open_native 注册的真实 _on_closing 回调。"""
        initial = {"port": 8080, "max_context": 32768, "window_close_action": "ask"}
        self._write_raw(initial)
        fake_win = _FakeWindow()
        outcomes: list[bool] = []
        quit_requests: list[str] = []

        fake_wv = types.SimpleNamespace(
            settings={},
            create_window=lambda *_args, **_kwargs: fake_win,
        )

        def fake_start(**_kwargs):
            self.assertEqual(len(fake_win.events.closing.handlers), 1)
            on_closing = fake_win.events.closing.handlers[0]
            # 1) 取消不关闭、不写盘
            with patch.object(tray_mod, "ask_close_action", return_value=(None, False)):
                outcomes.append(on_closing())
            # 2) 弹窗期间并发更新配置并勾选记住退出
            def ask_with_race(*_args, **_kwargs):
                self._write_raw({
                    "port": 9999,
                    "max_context": 131072,
                    "window_close_action": "ask",
                })
                return "exit", True

            with patch.object(tray_mod, "ask_close_action", side_effect=ask_with_race):
                outcomes.append(on_closing())

        fake_wv.start = fake_start

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b"{}"

        def fake_urlopen(req, timeout=4):
            quit_requests.append(req.full_url)
            return _FakeResp()

        with patch.dict(sys.modules, {"webview": fake_wv}), \
                patch.object(window, "monitors", return_value=[{
                    "device": "TEST", "primary": True,
                    "bounds": (0, 0, 1920, 1080), "work": (0, 0, 1920, 1040),
                    "dpi": 96, "scale": 1.0,
                }]), \
                patch.object(window, "_own_window", return_value=0), \
                patch.object(window, "_track_geometry", lambda *_args: None), \
                patch.object(window, "log", lambda _msg: None), \
                patch.object(window.urllib.request, "urlopen", side_effect=fake_urlopen):
            window.open_native("http://127.0.0.1:8799", initial, start_in_tray=False)

        self.assertEqual(outcomes, [False, True])
        self.assertEqual(quit_requests, ["http://127.0.0.1:8799/api/launcher/quit"])
        saved = self._read_raw()
        self.assertEqual(saved["window_close_action"], "exit")
        self.assertEqual(saved["port"], 9999)
        self.assertEqual(saved["max_context"], 131072)


if __name__ == "__main__":
    unittest.main(verbosity=2)
