"""Offline launch profile, routing and ownership regression tests."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from launcher import api, engine, profiles, settings as cfg


class Profiles(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        for name, value in {
            "APP_DIR": root, "DATA_DIR": root, "RUN_DIR": root, "LOG_DIR": root,
            "MODELS_FILE": root / "models.json", "SETTINGS_FILE": root / "settings.json",
        }.items():
            replace = patch.object(cfg, name, value)
            replace.start()
            self.addCleanup(replace.stop)
        self.paths = [str(root / f"model-{idx}.basalt") for idx in (1, 2)]
        for path in self.paths:
            Path(path).touch()
        cfg.save_models([{"path": path, "id": i} for i, path in enumerate(self.paths)])
        self.config = root / "configs/basalt.json"
        self.data = dict(version=2, server={"port": 8091, "host": "0.0.0.0"}, engine={"kv": "nvfp4"},
                         models=[{"model": "../model-1.basalt", "alias": "First", "max-context": 262144,
                                  "spec": 8, "resident-experts": True, "extra-args": "--mock-engine"},
                                 {"model": "../model-2.basalt", "alias": "Second", "max-context": 196608,
                                  "spec": 16, "vram-reserve-mib": 64}])
        cfg._write_json(self.config, self.data)
        cfg._write_json(self.config.with_name("totals.json"), dict(self.data, server={"port": 9010}))
        self.initial = {"port": 8080, "engine_dir": str(root)}
        cfg._write_json(cfg.SETTINGS_FILE, self.initial)
        self.manager = engine.EngineManager()
        lookup = patch.object(engine.listeners, "lookup", return_value=None)
        lookup.start()
        self.addCleanup(lookup.stop)

    def test_legacy_port_and_explicit_default(self):
        settings = cfg.load()
        self.assertEqual(settings["port"], 8091)
        self.assertEqual(settings["last_model"], self.paths[0])
        self.assertFalse(settings["lan"])
        self.assertFalse(profiles.select(settings)["extra_args"])
        profiles.update(settings, {"port": 8080}, 8799)
        cfg.save(settings)
        self.assertEqual(cfg.load()["port"], 8080)
        cfg._write_json(cfg.SETTINGS_FILE, dict(self.initial, port=8123))
        self.assertEqual(cfg.load()["port"], 8123)

    def test_legacy_custom_values_belong_to_previous_model(self):
        cfg._write_json(cfg.SETTINGS_FILE, dict(self.initial, last_model=self.paths[1], spec=0))
        settings = cfg.load()
        self.assertEqual(profiles.select(settings)["spec"], 0)
        self.assertEqual(profiles.select(settings, self.paths[0])["spec"], 8)

    def test_path_identity_and_config_whitelist(self):
        self.data["models"] = [{"model": "../elsewhere/model-1.basalt", "alias": "First"}]
        cfg._write_json(self.config, self.data)
        self.assertEqual(cfg.load()["port"], 8080)
        self.config.write_text("not json")
        self.assertFalse(cfg.load()["_local"])

    def test_switch_reset_and_preview(self):
        before = self.config.read_bytes()
        settings = cfg.load()
        profiles.update(settings, dict(spec=0, alias="Custom", max_context=65536, kv="fp16",
                                       vram_reserve_mib=0, ram_reserve_mib=0, expert_cache=0), 8799)
        profiles.update(settings, dict(last_model=self.paths[1]), 8799)
        other = profiles.select(settings)
        self.assertEqual((other["alias"], other["max_context"], other["spec"], other["vram_reserve_mib"]),
                         ("Second", 196608, 16, 64))
        self.assertNotIn("ple-io", self.manager.config_payload(other, self.paths[1])["engine"])
        profiles.update(settings, dict(last_model=self.paths[0]), 8799)
        cfg.save(settings)
        public = api.public_settings(cfg.load())
        self.assertNotIn("_local", public)
        self.assertNotIn("model_profiles", public)
        output = self.manager.build_config(public, self.paths[0])
        payload = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(payload, public["preview"])
        self.assertEqual(payload["models"][0]["alias"], "Custom")
        self.assertEqual(payload["models"][0]["kv"], "fp16")
        self.assertEqual(payload["models"][0]["max-context"], 65536)
        for key in ("spec", "expert-cache", "vram-reserve-mib", "ram-reserve-mib"):
            self.assertEqual(payload["engine"][key], 0)
        profiles.update(settings, {}, 8799, reset=True)
        self.assertEqual(profiles.select(settings)["alias"], "First")
        self.assertEqual(self.config.read_bytes(), before)

    def test_bad_settings(self):
        for value in [0, 65536, 8799, -1, 1.5, ""]:
            with self.assertRaises(ValueError):
                profiles.update(cfg.load(), {"port": value}, 8799)
        for option in ["--port 8123", "--model=bad", '--config "other.json"', "--spec 5"]:
            with self.assertRaises(ValueError):
                profiles.update(cfg.load(), {"extra_args": option}, 8799)
        with self.assertRaises(ValueError):
            profiles.update(cfg.load(), {"spec": 17}, 8799)

    def test_vram_message_is_classified_without_exposing_server_body(self):
        self.assertTrue(engine._vram_shortage(b"need 10 MiB VRAM, available 9 MiB"))
        self.assertFalse(engine._vram_shortage("waiting for a model"))

    @patch.object(engine, "port_free", return_value=False)
    @patch.object(engine, "http_json")
    def test_unloaded_and_stale_status(self, http, free):
        settings = cfg.load()
        def probe(url, *args, **kwargs):
            if url.endswith("/health"):
                return {"service": "basalt", "loaded": False, "model": "First"}
            if url.endswith("/models"):
                return {"data": [{"id": "First", "status": {"value": "unloaded"}},
                                 {"id": "Second", "status": {"value": value}}]}
            if url.endswith("/status"):
                return {"loaded": False, "model": "First", "context": {"max_positions": 999}}
            return {"choices": [{"message": {"content": "OK"}}]}
        http.side_effect = probe
        value = "unloaded"
        empty = self.manager.status(settings)
        self.assertTrue(empty["external"])
        self.assertFalse(empty["loaded"])
        self.assertFalse(empty["model"])
        self.assertFalse(api.display_meta(settings, empty)["path"])
        self.assertEqual(empty["request_model"], "First")
        value = "loaded"
        state = self.manager.status(settings, fresh=True)
        self.assertEqual(state["model"], "Second")
        self.assertEqual(state["model_path"], self.paths[1])
        self.assertEqual(api.display_meta(settings, state)["max_context"], 196608)
        self.assertFalse(state["live"]["context"])
        self.assertTrue(self.manager.test_request(settings)["ok"])
        self.assertEqual(http.call_args.kwargs["payload"]["model"], "Second")
        self.assertIn(":8091/", http.call_args.args[0])
        with self.assertRaises(ValueError):
            self.manager.chat(settings, {}, 1, expected="First")

    @patch.object(engine, "port_free", return_value=False)
    @patch.object(engine, "http_json")
    def test_loading_and_failed_models_are_not_request_targets(self, http, free):
        settings = cfg.load()
        for phase in ("starting", "loading", "failed"):
            http.side_effect = [{"service": "basalt", "loaded": False},
                                {"data": [{"id": "First", "status": {"value": phase}}]}]
            state = self.manager.status(settings, fresh=True)
            self.assertTrue(state["external"])
            self.assertFalse(state.get("request_model"))
            self.assertEqual(bool(state["error"]), phase == "failed")
            self.assertEqual(state["loading"], phase != "failed")

    @patch.object(engine, "port_free", return_value=False)
    @patch.object(engine, "http_json")
    def test_external_meta_uses_service_values_before_local_configuration(self, http, free):
        settings = cfg.load()
        http.side_effect = [{"service": "basalt", "model": "Second", "loaded": True},
                            {"data": [{"id": "Second", "status": {"value": "loaded"},
                                       "basalt": {"kv": "fp16"}, "context_length": 32768}]},
                            {"model": "First", "loaded": False}]
        current = api.display_meta(settings, self.manager.status(settings))
        self.assertEqual(current["max_context"], 32768)
        self.assertEqual(current["kv"], "fp16")

    @patch.object(engine, "port_free", return_value=False)
    @patch.object(engine, "http_json")
    def test_cache_and_foreign_openai_service(self, http, free):
        settings = cfg.load()
        http.side_effect = [{"service": "basalt", "loaded": False}, {"data": []},
                            {"service": "other"}, {"service": "other"}]
        self.assertTrue(self.manager.status(settings)["external"])
        settings["port"] = 8080
        self.assertFalse(self.manager.status(settings)["running"])
        self.assertFalse(self.manager.test_request(settings)["ok"])
        self.assertEqual(http.call_count, 4)
        for call in http.call_args_list[-2:]:
            self.assertTrue(call.args[0].endswith(":8080/health"))
            self.assertEqual(len(call.args), 1)

    @patch.object(engine.subprocess, "run")
    def test_external_stop_restart_never_kills(self, execute):
        settings = cfg.load()
        self.manager._external_info = {"port": 8091, "external": True}
        self.assertFalse(self.manager.stop(settings)[0])
        self.assertFalse(self.manager.start(settings, self.paths[0], restart=True)[0])
        execute.assert_not_called()

    @patch.object(engine, "http_json", return_value={"loaded": True})
    @patch.object(engine, "port_free", return_value=True)
    def test_running_snapshot_and_idle_port(self, free, http):
        settings = cfg.load()
        m = self.manager
        m.proc = Mock(pid=42)
        m.proc.poll.return_value = None
        m.port, m.phase, m.model_name, m.model_path = 8041, "loaded", "First", self.paths[0]
        m.active_config = m.config_payload(profiles.select(settings), self.paths[0])
        profiles.update(settings, dict(last_model=self.paths[1], port=8042), 8799)
        state = m.status(settings)
        self.assertEqual(state["port"], 8041)
        self.assertEqual(api.display_meta(settings, state)["max_context"], 262144)
        with patch.object(engine.subprocess, "run", side_effect=lambda *a, **k: setattr(m.proc.poll, "return_value", 0)):
            self.assertTrue(m.stop(settings)[0])
        state = m.status(settings)
        self.assertEqual(state["port"], 8042)
        self.assertFalse(state["model_path"])
        self.assertIsNone(state["active_config"])
        self.assertEqual(api.display_meta(settings, state)["max_context"], 196608)


if __name__ == "__main__":
    unittest.main()
