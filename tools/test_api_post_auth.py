"""POST 鉴权与增量配置写盘的离线单元测试。"""
from __future__ import annotations

from email.message import Message
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from launcher import api  # noqa: E402
from launcher import settings as cfg  # noqa: E402


class PostAuthTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = root
        self.data = root / "data"
        self.data.mkdir()
        self.enterContext(patch.multiple(
            cfg,
            APP_DIR=root,
            DATA_DIR=self.data,
            LOG_DIR=self.data / "logs",
            RUN_DIR=self.data / "runs",
            SETTINGS_FILE=self.data / "settings.json",
            MODELS_FILE=self.data / "models.json",
        ))
        self._write({"engine_dir": str(root), "web_lan": True, "web_token": ""})
        self.login = self.enterContext(patch.object(api.login, "session_valid", return_value=False))
        self.enterContext(patch.object(api.eng.manager, "stop_target", return_value=None))

    def _write(self, payload: dict) -> None:
        cfg.SETTINGS_FILE.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    def _read(self) -> dict:
        return json.loads(cfg.SETTINGS_FILE.read_text(encoding="utf-8"))

    def _request(self, path: str, body: dict | None = None, *, remote: bool = True,
                 authenticated: bool = False) -> tuple[int, dict, BytesIO]:
        self.login.return_value = authenticated
        handler = object.__new__(api.Handler)
        handler.path = path
        handler.client_address = ("192.0.2.1" if remote else "127.0.0.1", 50000)
        handler.server = SimpleNamespace(server_address=("127.0.0.1", 8799))
        handler.headers = Message()
        raw = json.dumps(body or {}).encode()
        handler.headers["Content-Length"] = str(len(raw))
        handler.rfile = BytesIO(raw)
        replies: list[tuple[int, dict]] = []
        handler._json = lambda payload, code=200: replies.append((code, payload))
        handler.send_error = lambda code, message: replies.append((code, {"ok": False, "error": message}))
        handler.do_POST()
        self.assertEqual(len(replies), 1)
        return replies[0][0], replies[0][1], handler.rfile

    def test_remote_unauthenticated_posts_are_rejected_before_body_read(self) -> None:
        for path in ("/api/shutdown", "/api/engine/stop", "/api/settings", "/api/web"):
            with self.subTest(path=path):
                code, payload, stream = self._request(path, {"enabled": True, "settings": {"theme": "dark"}})
                self.assertEqual(code, 403)
                self.assertTrue(payload["auth_required"])
                self.assertEqual(stream.tell(), 0)

    def test_authenticated_remote_shutdown_is_still_forbidden(self) -> None:
        code, payload, _ = self._request("/api/shutdown", authenticated=True)
        self.assertEqual(code, 403)
        self.assertFalse(payload["ok"])
        self.assertIn("仅本机", payload["error"])

    def test_login_remains_a_public_post_entry(self) -> None:
        code, payload, stream = self._request(
            "/api/login", {})
        self.assertEqual(code, 401)
        self.assertTrue(payload["auth_required"])
        self.assertGreater(stream.tell(), 0)

    def test_web_update_rereads_latest_settings_and_preserves_extensions(self) -> None:
        self._write({
            "engine_dir": str(self.root),
            "web_lan": False,
            "web_token": "",
            "window_close_action": "tray",
            "port": 9091,
            "custom_extension": {"keep": True},
        })
        stale = dict(cfg.DEFAULTS, engine_dir=str(self.root), window_close_action="ask", port=8080)
        handler = object.__new__(api.Handler)
        handler.client_address = ("127.0.0.1", 50000)
        handler.server = SimpleNamespace(server_address=("127.0.0.1", 8799))
        handler._json = lambda payload, code=200: setattr(handler, "reply", (code, payload))
        with patch.object(cfg, "load", return_value=stale), \
                patch.object(api, "rebind", return_value=(True, "")):
            api.Handler._post(handler, "/api/web", {"enabled": True})

        self.assertEqual(handler.reply[0], 200)
        saved = self._read()
        self.assertEqual(saved["web_lan"], True)
        self.assertTrue(saved["web_token"])
        self.assertEqual(saved["window_close_action"], "tray")
        self.assertEqual(saved["port"], 9091)
        self.assertEqual(saved["custom_extension"], {"keep": True})

    def test_settings_update_rereads_latest_settings_and_preserves_extensions(self) -> None:
        self._write({
            "engine_dir": str(self.root),
            "window_close_action": "tray",
            "port": 9091,
            "theme": "auto",
            "custom_extension": "keep-me",
        })
        stale = dict(cfg.DEFAULTS, engine_dir=str(self.root), window_close_action="ask", port=8080)
        handler = object.__new__(api.Handler)
        handler.client_address = ("127.0.0.1", 50000)
        handler.server = SimpleNamespace(server_address=("127.0.0.1", 8799))
        handler._json = lambda payload, code=200: setattr(handler, "reply", (code, payload))
        with patch.object(cfg, "load", return_value=stale), \
                patch.object(api.autostart, "enabled", return_value=False):
            api.Handler._post(handler, "/api/settings", {"settings": {"theme": "dark"}})

        self.assertEqual(handler.reply[0], 200)
        saved = self._read()
        self.assertEqual(saved["theme"], "dark")
        self.assertEqual(saved["window_close_action"], "tray")
        self.assertEqual(saved["port"], 9091)
        self.assertEqual(saved["custom_extension"], "keep-me")


if __name__ == "__main__":
    unittest.main(verbosity=2)
