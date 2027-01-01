"""Listener, panel, log isolation and metrics tests. No real network, GPU or launcher mutex."""
from email.message import Message
from io import BytesIO
from pathlib import Path
import sys
import unittest
import urllib.error
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from launcher import engine, listeners, main, profiles, telemetry


class Page(BytesIO):
    status = 200
    headers = Message()
    headers["Content-Type"] = "text/html"


class Listeners(unittest.TestCase):
    def setUp(self):
        self.m = engine.EngineManager()
        self.settings = {"port": 8092, "alias": "Demo", "last_model": "Demo.basalt"}
        self.listener = listeners.Listener(8092, listeners.LOCAL, 33, 10.0)
        self.lookup = self.replace(listeners, "lookup", return_value=self.listener)
        self.http = self.replace(engine, "http_json")
        self.pages = self.replace(engine._local_http, "open", side_effect=OSError)
        self.free = self.replace(engine, "port_free", return_value=False)
        self.health = {"service": "basalt", "loaded": False}
        self.models = {"data": [{"id": "Demo", "status": {"value": "unloaded"}}]}
        self.page = b'<title>Basalt-Ada</title><link href="web/favicon.svg">'
        self.split = self.page + b'<script>window.BT_API_ORIGIN = location.protocol + "//" + location.hostname + ":8092/";</script>'

    def replace(self, obj, key, **kwargs):
        mock = patch.object(obj, key, **kwargs)
        self.addCleanup(mock.stop)
        return mock.start()

    def owned(self):
        self.m.proc = Mock(pid=33)
        self.m.proc.poll.return_value = None
        self.m.phase, self.m.port, self.m.model_name = "loaded", 8092, "Demo"
        self.m._instance = "run1"
        self.m._panel = profiles.panel_options(self.settings)

    def test_ui_bind_race_reservations_and_wrap(self):
        settings = dict(self.settings, extra_args="--web-port 8093")
        with patch.object(main.api, "serve", side_effect=[OSError(), None, None]) as serve:
            self.assertEqual(main.start_ui(8091, listeners.LOCAL, settings), 8094)
            self.assertEqual([c.args[1] for c in serve.call_args_list], [8091, 8094])
            self.assertEqual(main.start_ui(65535, listeners.LOCAL, dict(settings, port=65535)), 8799)
        with self.assertRaises(SystemExit):
            main.start_ui(65536, listeners.LOCAL, settings)

    def test_wrong_launcher_identity(self):
        self.http.return_value = {"ok": True}
        self.assertFalse(main.http_ok(8799))
        self.http.return_value.update(local=True, launcher_version="demo")
        self.assertTrue(main.http_ok(8799))

    def test_control_flags_and_validation(self):
        for text in ["--web-host localhost", "--no-ui --web-port 8094", "--web-port 8092",
                     "--web-port 8799", "--web-port", "--web-port 0", "--web-port=65536",
                     "--no-ui --open", "--web-port 8093 --web-port 8094", "--listen-fd 3"]:
            with self.subTest(text=text), self.assertRaises(ValueError):
                profiles.panel_options(dict(self.settings, extra_args=text), 8799)
        opts = profiles.panel_options(dict(self.settings, lan=True, extra_args="--web-port=8094"))
        self.assertEqual((opts["port"], opts["host"]), (8094, listeners.LOCAL))

    def test_wildcard_is_not_a_link(self):
        self.lookup.return_value = listeners.Listener(8092, listeners.ANY, 33, 10.0)
        self.http.side_effect = [self.health, self.models]
        self.pages.side_effect = [Page(self.page)]
        with patch.object(engine.cfg, "local_ipv4", return_value=["192.0.2.2"]):
            s = self.m.status(self.settings)
        self.assertEqual(s["host"], listeners.ANY)
        self.assertEqual(s["api_url"], "http://127.0.0.1:8092/v1")
        self.assertEqual(s["panel"]["url"], "http://127.0.0.1:8092/")
        self.assertEqual(s["lan_urls"], ["http://192.0.2.2:8092/v1"])

    def test_web_only_is_not_an_api(self):
        self.http.side_effect = [self.health, urllib.error.HTTPError("", 404, "", {}, BytesIO())]
        s = self.m.status(self.settings)
        self.assertEqual(s["phase"], "conflict")
        self.assertFalse(s["online"] or s["running"] or s["api_url"] or s["panel"]["available"])
        self.pages.assert_not_called()

    def test_split_peer_requires_correct_origin_and_basalt(self):
        self.lookup.return_value = listeners.Listener(8092, listeners.LOCAL, 33, 10, ((8094, listeners.LOCAL),))
        for html, ok in [(self.page, False), (self.split.replace(b"8092", b"8091"), False), (self.split, True)]:
            self.http.side_effect = [self.health, self.models, self.health]
            self.pages.side_effect = [OSError(), Page(html)]
            s = self.m.status(self.settings)
            self.assertTrue(s["online"])
            self.assertEqual(s["panel"]["available"], ok)
            if ok:
                self.assertEqual(s["panel"]["port"], 8094)
        self.http.side_effect = [self.health, self.models, {"service": "other"}]
        self.pages.side_effect = [OSError(), Page(self.split)]
        self.assertFalse(self.m.status(self.settings)["panel"]["available"])

    def test_starting_and_auth_block_inference(self):
        for response in [401, 403, 503]:
            self.http.side_effect = [self.health, urllib.error.HTTPError("", response, "", {}, BytesIO())]
            state = self.m.status(self.settings)
            self.assertFalse(state["online"] or state.get("request_model") or state["api_url"])
            self.assertEqual(state["phase"], "starting" if response == 503 else "error")

    def test_managed_flags_do_not_fake_readiness(self):
        self.owned()
        self.http.side_effect = [ValueError(), {"service": "other"}]
        self.assertFalse(self.m.status(self.settings)["loaded"])
        with self.assertRaises(ValueError):
            self.m.chat(self.settings, {}, 1)
        self.assertTrue(all(call.args[0].endswith("/health") for call in self.http.call_args_list))
        self.m.phase = "stopping"
        self.assertFalse(self.m.status(self.settings)["online"])

    def test_foreign_pid_cannot_be_managed(self):
        self.owned()
        with patch.object(listeners.Listener, "belongs_to", return_value=False):
            self.assertEqual(self.m.status(self.settings)["phase"], "error")
        self.http.assert_not_called()

    def test_off_managed_console_is_independent(self):
        self.owned()
        self.m._panel = {"mode": "off"}
        self.http.side_effect = [self.health, self.models]
        state = self.m.status(self.settings)
        self.assertEqual(state["request_model"], "Demo")
        self.assertFalse(state["panel"]["available"])
        self.pages.assert_not_called()
        self.m._append("first")
        self.assertTrue(self.m.logs(8, "run1")["reset"])
        self.assertTrue(self.m.logs(1, "previous")["reset"])
        self.assertEqual(self.m.console(self.settings, 1, "run1")["lines"], [])

    def test_no_old_output_on_external_and_port_switch(self):
        self.m._append("old")
        self.http.side_effect = [self.health, self.models] * 2
        self.assertFalse(self.m.console(self.settings, 0, "", external=True)["lines"])
        self.assertFalse(self.m.console(self.settings, 0, "run1")["lines"])
        self.lookup.return_value = None
        self.free.return_value = True
        self.assertFalse(self.m.console(dict(self.settings, port=8093), 0, "")["lines"])

    def test_external_cursor_reset_and_consent(self):
        self.pages.side_effect = [Page(self.page), Page(self.page)]
        self.http.side_effect = [self.health, self.models, self.health, self.models, {"lines": [], "last": 1},
                                 {"lines": [{"id": 1, "msg": "new", "lvl": "warn"}], "last": 1}]
        self.assertFalse(self.m.console(self.settings, 0, self.listener.instance)["lines"])
        self.assertEqual(self.http.call_count, 2)
        result = self.m.console(self.settings, 10, self.listener.instance, external=True)
        self.assertTrue(result["reset"])
        self.assertEqual(result["lines"], [{"n": 1, "text": "new", "kind": "warn"}])
        self.assertEqual(result["next"], 1)

    def test_sensitive_log_line_is_hidden(self):
        self.assertIn("隐藏", engine._display_line("Authorization: " + "demo"))
        self.assertIn("隐藏", engine._display_line("--api-key " + "demo"))
        self.assertEqual(engine._display_line("\x1b[33mready\x1b[0m"), "ready")

    def test_swap_blocks_stale_stats_and_requests(self):
        health = dict(self.health, model="Demo", loaded=True, swap={"status": "switching"})
        self.http.side_effect = [health, {"data": [{"id": "Demo", "status": {"value": "loaded"}}]}]
        s = self.m.status(self.settings)
        self.assertTrue(s["online"] and s["loading"])
        self.assertFalse(s.get("request_model") or s["live"]["last"]["decode_tps"])
        self.assertEqual(self.http.call_count, 2)

    def test_same_alias_different_instance_blocks_chat(self):
        self.http.side_effect = [self.health, self.models]
        with self.assertRaisesRegex(ValueError, "实例"):
            self.m.chat(self.settings, {}, 1, "Demo", "previous")
        self.assertEqual(self.http.call_count, 2)

    def test_metrics_model_filter_and_no_raw_payload(self):
        state = {"loaded": True, "model": "A/B", "live": {"model": "A/B"}}
        self.pages.side_effect = [Page(b'{"engine":{"model":"B"}}'),
                                  Page(b'{"engine":{"model":"A/B"},"live":{"tok_s":9}}'),
                                  Page(b'basalt_decode_tokens_per_second 4')]
        self.assertNotIn("metrics", telemetry.engine_metrics(listeners.url(8092), "", state))
        data = telemetry.engine_metrics(listeners.url(8092), "", state)
        self.assertIn("?model=A%2FB", self.pages.call_args.args[0].full_url)
        self.assertEqual(data["metrics"]["decode_tps"], 9)
        self.assertNotIn("raw", data)
        self.assertEqual(telemetry.engine_metrics(listeners.url(8092), "", state)["metrics"]["decode_tps"], 4)


if __name__ == "__main__":
    unittest.main()
