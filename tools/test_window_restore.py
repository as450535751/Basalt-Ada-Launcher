"""Offline WebView2 lifecycle checks, including activation by a second process."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from launcher import main, tray, window as win


class Event:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def fire(self, *args):
        for handler in self.handlers:
            result = handler(*args)
            if result is not None:
                return result


class SuspendTask:
    def ContinueWith(self, callback):
        self.callback = callback

    def finish(self, accepted=True):
        self.callback(SimpleNamespace(Result=accepted))


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.task = SuspendTask()
        self.core = SimpleNamespace(TrySuspendAsync=Mock(return_value=self.task), Resume=Mock())
        self.view = SimpleNamespace(CoreWebView2=self.core, Visible=True)
        self.host = SimpleNamespace(Visible=True, Activated=Event(), VisibleChanged=Event(),
                                    browser=SimpleNamespace(webview=self.view))
        self.events = SimpleNamespace(before_show=Event(), closing=Event())
        self.window = SimpleNamespace(native=self.host, events=self.events, show=Mock())
        self.user32 = Mock()
        self.user32.ShowWindow.side_effect = self.show
        self.user32.IsWindowVisible.side_effect = lambda _: self.host.Visible
        self.webview = SimpleNamespace(settings={}, create_window=Mock(return_value=self.window))
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(sys.modules, {"webview": self.webview, "System": None}))
        self.enterContext(patch.object(win.cfg, "DATA_DIR", folder))
        self.enterContext(patch.object(win.ctypes, "windll", SimpleNamespace(user32=self.user32), create=True))
        self.enterContext(patch.object(win, "_track_geometry", lambda *_: None))
        self.enterContext(patch.object(win, "_place_window", lambda *_: None))
        self.enterContext(patch.object(win, "_own_window", return_value=123))
        self.enterContext(patch.object(win, "app_windows", return_value=[123]))
        self.enterContext(patch.object(win, "_primary_monitor", return_value={
            "device": "test", "work": (0, 0, 1280, 900), "scale": 1.0}))
        self.enterContext(patch.object(win, "monitors", return_value=[]))
        self.enterContext(patch.object(win, "log"))
        self.tray = self.enterContext(patch.object(tray, "TrayIcon"))
        self.close_action = self.enterContext(patch.object(win, "_resolve_close_action", return_value="tray"))
        self.quit_request = self.enterContext(patch.object(win.urllib.request, "urlopen"))

    def show(self, hwnd, command):
        self.assertEqual(hwnd, 123)
        visible = command != 0
        if self.host.Visible != visible:
            self.host.Visible = visible
            self.host.VisibleChanged.fire(self.host, None)

    def shortcut(self):
        # The shortcut creates a process with no access to the owner's Python callbacks.
        with patch.object(win, "_WEBVIEW_RESTORE_CALLBACKS", {}), patch.object(win, "open_window") as create:
            main.show_existing_window(1234, {})
            create.assert_not_called()

    def exercise(self, check):
        def start(func, **_):
            self.events.before_show.fire()
            func()
            check()

        self.webview.start = start
        win.open_native("http://127.0.0.1:1234/", {})
        self.webview.create_window.assert_called_once()
        self.assertNotIn(123, win._WEBVIEW_RESTORE_CALLBACKS)

    def hide(self):
        self.assertFalse(self.events.closing.fire())
        self.assertFalse(self.view.Visible)
        self.assertTrue(self.host.Visible)  # parent stays up until suspension completes

    def test_show_window_from_another_process_resumes_without_activation(self):
        def check():
            self.host.Activated.fire(self.host, None)
            self.core.Resume.assert_not_called()
            self.hide()
            self.task.finish()
            self.assertFalse(self.host.Visible or self.view.Visible)
            self.host.Activated.fire(self.host, None)
            self.core.Resume.assert_not_called()
            self.shortcut()
            self.assertTrue(self.host.Visible and self.view.Visible)
            self.host.Activated.fire(self.host, None)
            self.shortcut()
            self.core.Resume.assert_called_once_with()
            self.quit_request.assert_not_called()

        self.exercise(check)

    def test_reactivate_during_suspend_cancels_delayed_hide(self):
        def check():
            self.hide()
            self.host.Activated.fire(self.host, None)
            self.assertTrue(self.view.Visible)
            self.core.Resume.assert_not_called()
            self.task.finish()
            self.assertTrue(self.host.Visible and self.view.Visible)
            self.core.Resume.assert_called_once_with()
            self.user32.ShowWindow.assert_not_called()

        self.exercise(check)

    def test_suspend_declined_still_restores_control(self):
        def check():
            self.hide()
            self.task.finish(False)
            self.shortcut()
            self.assertTrue(self.host.Visible and self.view.Visible)
            self.core.Resume.assert_not_called()

        self.exercise(check)

    def test_runtime_without_suspend_api_and_original_tray_callback(self):
        def check():
            self.core.TrySuspendAsync = None
            self.assertFalse(self.events.closing.fire())
            self.assertFalse(self.host.Visible or self.view.Visible)
            self.shortcut()
            self.assertTrue(self.host.Visible and self.view.Visible)
            self.assertFalse(self.events.closing.fire())
            self.tray.call_args.kwargs["on_open"]()
            self.assertTrue(self.host.Visible and self.view.Visible)
            self.window.show.assert_called_once()
            self.core.Resume.assert_not_called()

        self.exercise(check)

    def test_exit_during_suspend_never_reactivates(self):
        def check():
            self.hide()
            self.close_action.return_value = "exit"
            self.assertTrue(self.events.closing.fire())
            self.host.Activated.fire(self.host, None)
            self.task.finish()
            self.core.Resume.assert_not_called()
            self.quit_request.assert_called_once()

        self.exercise(check)

    def test_resume_failure_retries_when_activated(self):
        def check():
            self.hide()
            self.task.finish()
            self.core.Resume.side_effect = [RuntimeError(), None]
            self.shortcut()
            self.host.Activated.fire(self.host, None)
            self.host.Activated.fire(self.host, None)
            self.assertEqual(self.core.Resume.call_count, 2)

        self.exercise(check)


if __name__ == "__main__":
    unittest.main()
