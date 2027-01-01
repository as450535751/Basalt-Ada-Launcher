"""Offline service and request routing tests. All endpoints and listeners are fictional."""
from contextlib import ExitStack
from io import BytesIO
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from launcher import api, engine, listeners, probe, service


def row(name, state="loaded", **fields):
    return dict(id=name, status={"value": state}, **fields)


class Demo(ExitStack):
    """Run the real request handlers in memory. Shared with the browser test."""
    def __init__(self):
        super().__init__()
        self.manager = engine.EngineManager()
        self.settings = dict(api.cfg.DEFAULTS, port=8111, alias="Alpha", last_model="", locale="zh-CN")
        self.local = {"version": "0.11.0-ada.2", "source": "ada"}
        self.listener = listeners.Listener(8111, listeners.LOCAL, 101, 10.0)
        self.health = dict(service="basalt", model="Alpha", status="ok", loaded=True, images=True)
        self.rows = [
            row("Alpha", context_length=4096, basalt={"kv": "fp16"},
                architecture={"input_modalities": ["text", "image"]},
                reasoning={"supported_efforts": ["none", "high"], "default_effort": "high"}),
            row("Demo/Beta +", context_length=8192, basalt={"kv": "int8"},
                kv={"supported": ["nvfp4", "int8"], "default": "nvfp4", "experimental": ["int8"]},
                architecture={"input_modalities": ["text"]},
                reasoning={"supported_efforts": ["low", "max"], "default_effort": "low"}),
        ]
        self.status = dict(engine="0.12.0", service="basalt", model="Alpha", loaded=True,
                           context={"max_positions": 4096}, vision={"enabled": True, "available": True},
                           last_timings={"predicted_per_second": 42})
        self.reads = []
        self.posts = []
        self.stats = []
        self.replace(engine, "manager", self.manager)
        self.lookup = self.replace(listeners, "lookup", side_effect=lambda port: self.listener)
        self.replace(engine, "port_free", False)
        self.replace(engine, "http_json", side_effect=self.http)
        self.replace(engine._local_http, "open", side_effect=OSError)
        self.replace(api.cfg, "load", self.settings)
        self.replace(api.engm, "active_engine", self.local)
        self.replace(api.engm, "cached_update", {})
        self.replace(api.engm, "update_badge", False)
        self.replace(api.pyenv, "resolve", {})
        self.replace(api, "machine_info", {})
        self.replace(api.autostart, "enabled", False)
        self.replace(api.autostart, "current", "")
        self.replace(api.telemetry, "engine_metrics", side_effect=self.metrics)
        self.replace(api.cfg, "DATA_DIR", Path("demo"))
        self.replace(api.mod, "file_info", side_effect=AssertionError("unexpected file access"))

    def replace(self, obj, name, value=None, **kwargs):
        if name in ("manager", "DATA_DIR"):
            return self.enter_context(patch.object(obj, name, value))
        return self.enter_context(patch.object(obj, name, return_value=value, **kwargs))

    def http(self, url, *args, payload=None, **kwargs):
        parsed = urlsplit(url)
        assert parsed.netloc == f"127.0.0.1:{self.settings['port']}"
        if payload is not None:
            assert parsed.path == "/v1/chat/completions"
            self.posts.append(payload)
            return {"choices": [{"message": {"content": "Demo reply"}}], "usage": {}}
        self.reads.append(parsed)
        if parsed.path == "/health":
            return self.health
        if parsed.path == "/v1/models":
            return {"data": self.rows}
        if parsed.path == "/v1/status":
            if isinstance(self.status, Exception):
                raise self.status
            return self.status
        raise AssertionError("unexpected endpoint")

    def metrics(self, base, key, state):
        self.stats.append(state["model"])
        return {"status": state["live"]}

    def request(self, path, body=None):
        handler = object.__new__(api.Handler)
        handler.path = path
        handler.server = Mock(server_address=(listeners.LOCAL, 8799))
        handler._require_auth = lambda: True
        handler._remote = lambda: False
        result = []
        handler._json = lambda data, code=200: result.append((code, data))
        if body is None:
            handler.do_GET()
        else:
            handler._post(path, body)
        assert len(result) == 1
        return result[0]

    def state(self, target="", instance=""):
        return self.manager.status(self.settings, target=target, target_instance=instance)

    def chat(self, name, **options):
        body = dict(model=name, instance=self.listener.instance, messages=[dict(role="user", content="Demo")])
        return self.request("/api/chat", {**body, **options})


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.s = Demo()
        self.addCleanup(self.s.close)

    def test_local_online_and_unknown_branch_are_independent(self):
        s = self.s
        s.settings["engine_source"] = "official"
        data = s.request("/api/state")[1]
        self.assertEqual((data["engine_version"], data["engine_variant"]), ("0.11.0-ada.2", "ada"))
        self.assertEqual(data["engine"]["service_version"], "0.12.0")
        self.assertEqual(data["engine"]["service_variant"], "unknown")
        s.local["source"] = "unknown"
        s.settings["engine_source"] = "ada"
        s.status["engine"] = "v0.13.0-ada.4"
        data = s.request("/api/state")[1]
        self.assertEqual(data["engine_variant"], "unknown")
        self.assertEqual(data["engine"]["service_variant"], "ada")
        self.assertEqual(data["engine"]["service_version"], "0.13.0-ada.4")
        self.assertEqual(probe.gpu_check([dict(index=0, name="Demo", compute="8.9", driver="demo",
                                               temp_c=25, vram_total_mib=4096)], None)["status"], "warn")

    def test_missing_or_malformed_status_never_inherits_a_version(self):
        s = self.s
        for status in (None, [], {"engine": "invalid"}, OSError(), HTTPError("", 404, "", {}, BytesIO())):
            s.status = status
            data = s.request("/api/state")[1]
            self.assertEqual(data["engine"]["service_version"], "")
            self.assertEqual(data["engine"]["request_model"], "Alpha")
        s.health["version"] = "0.9.1"
        self.assertEqual(s.state()["service_version"], "0.9.1")

    def test_two_services_same_alias_different_version(self):
        s = self.s
        first = s.state()
        s.listener = listeners.Listener(8222, listeners.LOCAL, 202, 20.0)
        s.settings["port"] = 8222
        s.status = {"model": "Alpha", "engine": "0.10.0", "loaded": True}
        second = s.state("Demo/Beta +", first["instance"])
        self.assertNotEqual(first["instance"], second["instance"])
        self.assertEqual(second["service_version"], "0.10.0")
        self.assertEqual(second["request_model"], "Alpha")
        self.assertFalse(second["live"]["last"]["decode_tps"])
        self.assertEqual(s.chat("Alpha", instance=first["instance"])[0], 409)
        self.assertFalse(s.posts)

    def test_per_page_target_and_same_id_only_for_live_data(self):
        s = self.s
        name = s.rows[1]["id"]
        query = "?instance=" + s.listener.instance + "&target=Demo%2FBeta+%2B"
        data = s.request("/api/state" + query)[1]
        e = data["engine"]
        self.assertEqual(e["current_model"], "Alpha")
        self.assertEqual((e["model"], e["request_model"], e["live"]["model"]), (name, name, name))
        self.assertEqual(parse_qs(s.reads[-1].query)["model"], [name])
        self.assertEqual(e["live"]["context"], {})
        self.assertEqual(e["live"]["vision"], {})
        self.assertFalse(e["live"]["last"]["decode_tps"])
        self.assertEqual((data["model_meta"]["kv"], data["model_meta"]["max_context"]), ("int8", 8192))
        self.assertIsNone(data["model_meta"]["vision"])
        caps = e["capabilities"]
        self.assertEqual((caps["kv"], caps["kv_default"], caps["kv_experimental"]), ("int8", "nvfp4", ["int8"]))
        self.assertEqual(caps["kv_supported"], ["nvfp4", "int8"])
        self.assertEqual(caps["input_modalities"], ["text"])
        self.assertEqual(caps["efforts"], ["low", "max"])
        self.assertEqual(caps["default_effort"], "low")
        self.assertEqual(s.request("/api/state")[1]["engine"]["request_model"], "Alpha")
        self.assertEqual(s.request("/api/engine-stats" + query)[1]["model"], name)
        self.assertEqual(s.stats, [name])
        self.assertFalse(s.posts)
        self.assertEqual(s.settings["alias"], "Alpha")

    def test_status_honors_query_and_matching_limits(self):
        s = self.s
        name = s.rows[1]["id"]
        s.status.update(model=name, vision=dict(enabled=False, available=False, error="private"),
                        context={"max_positions": 7000, "other": "private"},
                        machine={"gpu": {"power_w": 100, "extra": "private"}}, last_timings={"prompt_ms": 25})
        e = s.state(name)
        self.assertEqual(e["live"]["context"], {"max_positions": 7000})
        self.assertEqual(e["live"]["gpu"]["power_w"], 100)
        self.assertIs(e["capabilities"]["vision_enabled"], False)
        self.assertNotIn("private", json.dumps(e))

    def test_last_timings_must_belong_to_the_same_model(self):
        s = self.s
        s.status["last_timings"] = dict(model=s.rows[1]["id"], predicted_per_second=51, prompt_ms=33)
        self.assertFalse(s.state("Alpha")["live"]["last"]["decode_tps"])
        self.assertEqual(service.snapshot(s.health, s.rows, s.status, "Alpha")["_live"]["last_timings"], {})
        s.status.update(state="idle", last_timings=dict(model="Alpha", ttft_s=.75, prompt_tokens=1000,
                                                         prompt_ms=200, reused=900, hit_rate=.25, extra=999))
        live = service.snapshot(s.health, s.rows, s.status, "Alpha")["_live"]
        self.assertEqual(live["state"], "idle")
        self.assertEqual(live["last_timings"], dict(ttft_s=.75, prompt_tokens=1000, prompt_ms=200,
                                                    reused=900, hit_rate=.25))

    def test_alternate_nested_status_is_matched_by_id(self):
        s = self.s
        name = s.rows[1]["id"]
        nested = dict(loaded=True, context={"max_positions": 8000},
                      last_timings={"predicted_per_second": 7}, vision={"available": False})
        for rows in ([dict(nested, id=name)], [dict(nested, model=name)], {name: nested}):
            s.status["models"] = rows
            e = s.state(name)
            self.assertEqual(e["live"]["context"]["max_positions"], 8000)
            self.assertEqual(e["live"]["last"]["decode_tps"], 7)
            self.assertIs(e["capabilities"]["vision_available"], False)
        s.status["models"] = [dict(nested, id=name, model="Alpha")]
        self.assertFalse(s.state(name)["live"]["context"])

    def test_stale_loaded_row_cannot_authorize_a_load(self):
        s = self.s
        s.rows.pop()
        self.assertTrue(s.state()["loaded"])
        s.status.update(loaded=False, auto_load=True)
        self.assertFalse(s.state()["loaded"])
        self.assertEqual(s.chat("Alpha")[0], 409)
        self.assertFalse(s.posts)
        self.assertEqual(s.chat("Alpha", allow_load=True)[0], 200)

    def test_textual_status_prevents_unconfirmed_reload(self):
        s = self.s
        s.rows.pop()
        for label, expected in (("unloaded", "unloaded"), ("unloading", "loading"),
                                ("asleep", "asleep"), ("sleeping", "asleep"), ("failed", "failed")):
            for value in (label, {"value": label}):
                with self.subTest(value=value):
                    s.status = dict(model="Alpha", status=value)
                    state = s.state()
                    self.assertFalse(state["loaded"])
                    self.assertEqual(state["model_state"], expected)
                    self.assertEqual(s.chat("Alpha")[0], 409)
                    if label != "unloaded":
                        self.assertEqual(s.chat("Alpha", allow_load=True)[0], 409)
        self.assertFalse(s.posts)

    def test_load_opt_out_is_scoped_and_respected_with_partial_status(self):
        s = self.s
        s.health.update(loaded=False)
        s.rows = [row("Alpha", "unloaded")]
        for source in ("health", "catalog", "unnamed", "named", "detail"):
            with self.subTest(source=source):
                s.status = {"model": "Alpha"}
                if source == "unnamed":
                    s.status = {}
                elif source == "detail":
                    s.status["models"] = {"Alpha": {"auto_load": False}}
                data = {"catalog": s.rows[0], "health": s.health}.get(source, s.status)
                if source != "detail":
                    data["auto_load"] = False
                self.assertFalse(s.state()["request_model"])
                self.assertEqual(s.chat("Alpha", allow_load=True)[0], 409)
                data.pop("auto_load", None)
        self.assertFalse(s.posts)
        s.rows.append(row("Beta", "unloaded"))
        self.assertEqual(s.chat("Beta", allow_load=True)[0], 200)
        self.assertEqual(s.posts[0]["model"], "Beta")

    def test_ready_row_does_not_inherit_loading_or_status_from_another_model(self):
        s = self.s
        s.rows = [row("Alpha", "loading"), row("Beta", "ready", loaded=False)]
        s.health.update(status="loading", loading=True)
        s.status.update(loading=True, loaded=False)
        e = s.state("Beta")
        self.assertEqual(e["request_model"], "Beta")
        self.assertFalse(e["loading"] or e["loaded"])
        self.assertFalse(e["live"]["context"])
        self.assertEqual(s.chat("Beta")[0], 409)
        self.assertEqual(s.chat("Beta", allow_load=True)[0], 200)

    def test_only_nested_status_identifies_residents_without_a_default(self):
        s = self.s
        s.settings["alias"] = "Other"
        s.health = {"service": "basalt", "status": "ok"}
        s.rows = [{"id": "Alpha"}, {"id": "Beta"}]
        s.status = {"service": "Basalt", "models": [row("Beta"), row("Alpha")]}
        state = s.state()
        self.assertEqual(state["loaded_models"], ["Alpha", "Beta"])
        self.assertEqual(state["model_state"], "choose")
        self.assertFalse(state["request_model"])
        self.assertEqual(s.chat("Beta")[0], 200)
        s.status["models"].append(row("Beta"))
        self.assertEqual(s.chat("Beta")[0], 409)
        self.assertEqual(len(s.posts), 1)

    def test_loaded_choice_while_other_model_starts_swaps_or_fails(self):
        s = self.s
        for bad in ("loading", "starting", "unloading", "failed"):
            s.rows[0] = row("Alpha", bad)
            s.health.update(status="loading" if bad != "failed" else "ok", loading=bad != "failed")
            s.status.update(loaded=False)
            e = s.state()
            self.assertFalse(e["loading"] or e["error"])
            self.assertEqual(e["request_model"], "Demo/Beta +")
            self.assertEqual(s.chat("Demo/Beta +", effort="max")[0], 200)
            self.assertEqual(s.posts[-1]["model"], "Demo/Beta +")
            self.assertEqual(s.chat("Alpha", allow_load=True)[0], 409)
        s.health["swap"] = {"from": "Gamma", "to": "Alpha"}
        self.assertEqual(s.state()["request_model"], "Demo/Beta +")
        s.health["swap"] = {"from": "Demo/Beta +", "to": "Alpha"}
        self.assertFalse(s.state()["request_model"])
        self.assertEqual(len(s.posts), 4)

    def test_concurrent_selection_and_disappearing_target(self):
        s = self.s
        s.settings["alias"] = "Demo/Beta +"
        self.assertEqual(s.state()["request_model"], "Demo/Beta +")
        self.assertEqual(s.chat("Alpha", effort="none")[0], 200)
        self.assertEqual(s.posts[-1]["model"], "Alpha")
        s.rows.pop()
        e = s.state("Demo/Beta +")
        self.assertEqual(e["model_state"], "missing")
        self.assertFalse(e["request_model"])
        self.assertEqual(s.chat("Demo/Beta +", allow_load=True)[0], 409)
        self.assertEqual(len(s.posts), 1)

    def test_single_resident_has_priority_over_unloaded_next_selection(self):
        s = self.s
        s.settings["alias"] = "Demo/Beta +"
        s.rows[1]["status"] = "unloaded"
        self.assertEqual(s.state()["request_model"], "Alpha")
        self.assertEqual(s.chat("Demo/Beta +", allow_load=True)[0], 409)
        self.assertFalse(s.posts)
        self.assertEqual(s.chat("Alpha")[0], 200)

    def test_idle_requires_fresh_explicit_load_consent(self):
        s = self.s
        s.rows = [row("Alpha", "unloaded")]
        s.health.update(loaded=False)
        s.status.update(loaded=False, auto_load=True, external_sleep=False)
        e = s.state()
        self.assertEqual(e["model_state"], "unloaded")
        self.assertEqual(e["request_model"], "Alpha")
        self.assertEqual(s.chat("Alpha")[0], 409)
        self.assertEqual(s.chat("Alpha", allow_load="true")[0], 409)
        self.assertFalse(s.posts)
        self.assertEqual(s.chat("Alpha", allow_load=True)[0], 200)
        s.status["auto_load"] = False
        self.assertEqual(s.chat("Alpha", allow_load=True)[0], 409)
        self.assertEqual(len(s.posts), 1)

    def test_external_sleep_blocks_all_models_and_test_requests(self):
        s = self.s
        s.status.update(loaded=False, asleep=True, external_sleep=True, auto_load=False)
        for name in ("Alpha", "Demo/Beta +"):
            state = s.state(name)
            self.assertTrue(state["online"])
            self.assertEqual(state["model_state"], "external_sleep")
            self.assertFalse(state["request_model"] or state["available"])
            self.assertEqual(s.chat(name, allow_load=True)[0], 409)
            body = dict(model=name, instance=s.listener.instance, allow_load=True)
            self.assertFalse(s.request("/api/detect/test", body)[1]["ok"])
        s.status = {}
        s.health["paused"] = True
        self.assertEqual(s.state()["model_state"], "paused")
        self.assertEqual(s.chat("Alpha", allow_load=True)[0], 409)
        self.assertFalse(s.posts)

    def test_external_hold_in_model_list_survives_missing_status_page(self):
        s = self.s
        s.rows[0].update(asleep=True, external_sleep=True)
        s.status = OSError()
        self.assertTrue(s.state()["external_sleep"])
        self.assertEqual(s.chat("Demo/Beta +", allow_load=True)[0], 409)
        self.assertFalse(s.posts)

    def test_duplicate_alias_does_not_hide_an_explicit_hold(self):
        s = self.s
        s.rows[0]["status"]["external_sleep"] = True
        s.rows.append(row("Alpha"))
        self.assertTrue(s.state()["external_sleep"])
        self.assertEqual(s.chat("Demo/Beta +", allow_load=True)[0], 409)
        self.assertFalse(s.posts)

    def test_idle_sleep_unknown_hold_and_legacy_fallback(self):
        s = self.s
        s.rows = [row("Alpha", "unloaded", asleep=True)]
        s.health.update(loaded=False)
        s.status = {}
        self.assertFalse(s.state()["request_model"])
        s.status.update(model="Alpha", asleep=True, auto_load=True, external_sleep=False)
        self.assertEqual(s.state()["model_state"], "asleep")
        self.assertEqual(s.chat("Alpha")[0], 409)
        self.assertEqual(s.chat("Alpha", allow_load=True)[0], 200)
        s.status = {}
        s.rows = [{"id": "Alpha", "meta": {"n_ctx": 2048}}]
        s.health = {"service": "basalt", "model": "Alpha", "loaded": True}
        e = s.state()
        self.assertEqual(e["reported_context"], 2048)
        self.assertIsNone(e["capabilities"]["efforts"])
        self.assertIsNone(e["capabilities"]["vision_enabled"])
        self.assertIsNone(e["reported_kv"])
        self.assertEqual(s.chat("Alpha", effort="off")[0], 200)

    def test_malformed_rows_and_ambiguous_alias_are_not_request_targets(self):
        s = self.s
        s.rows.extend([None, [], 5, {"id": []}, {"id": "x\n"}, {"id": "Alpha"}, row("Bad", {})])
        s.status = {"vision": "invalid", "models": ["invalid"], "engine": [], "machine": 1}
        self.assertFalse(s.state("Alpha")["request_model"])
        self.assertEqual(s.chat("Alpha")[0], 409)
        self.assertEqual(s.chat("Bad", allow_load=True)[0], 409)
        self.assertEqual(s.chat("alpha")[0], 409)
        self.assertEqual(s.chat("Demo/Beta +")[0], 200)
        self.assertEqual(len(s.posts), 1)

    def test_invalid_effort_missing_instance_and_stale_service_rejected(self):
        s = self.s
        self.assertEqual(s.chat("Alpha", effort="max")[0], 409)
        self.assertEqual(s.chat("Alpha", instance="")[0], 409)
        self.assertEqual(s.chat("Alpha", instance="previous")[0], 409)
        self.assertEqual(s.chat("")[0], 409)
        self.assertEqual(s.chat("not listed")[0], 409)
        s.lookup.side_effect = [s.listener, listeners.Listener(8111, listeners.LOCAL, 101, 11.0)]
        self.assertEqual(s.chat("Alpha")[0], 409)
        self.assertFalse(s.posts)

    def test_managed_instance_rechecked_after_reading_status(self):
        s = self.s
        m = s.manager
        m.proc = Mock(pid=s.listener.pid)
        m.proc.poll.return_value = None
        m.port, m.model_name, m.phase, m._instance = s.listener.port, "Alpha", "loaded", "managed"
        self.assertEqual(s.chat("Alpha", instance="managed")[0], 200)
        real_endpoint = m.endpoint

        def transition(*args, **kwargs):
            result = real_endpoint(*args, **kwargs)
            m.phase = "stopping"
            return result

        with patch.object(m, "endpoint", side_effect=transition):
            self.assertEqual(s.chat("Alpha", instance="managed")[0], 409)
        self.assertEqual(len(s.posts), 1)

    def test_per_model_status_evidence_and_no_raw_errors(self):
        s = self.s
        s.status["models"] = [row("Alpha", "failed"), row("Demo/Beta +", "loaded")]
        s.status["models"][0]["status"]["error"] = "private"
        self.assertFalse(s.state("Alpha")["request_model"])
        self.assertNotIn("private", json.dumps(s.state("Alpha")))
        self.assertEqual(s.state()["request_model"], "Demo/Beta +")
        s.status = {}
        s.rows = [row("Alpha", "failed")]
        s.rows[0]["status"]["error"] = "private: out of memory"
        self.assertEqual(s.state()["error"], engine.VRAM_HINT)
        self.assertFalse(s.posts)

    def test_no_listener_no_ui_send_or_management(self):
        s = self.s
        s.lookup.side_effect = lambda port: None
        e = s.state()
        self.assertFalse(e["instance_verified"])
        self.assertEqual(s.chat("Alpha", instance=e["instance"])[0], 409)
        self.assertFalse(s.manager.stop(s.settings)[0])
        self.assertFalse(s.manager.start(s.settings, "demo", restart=True)[0])
        self.assertFalse(s.posts)

    def test_health_residency_list_without_row_status(self):
        s = self.s
        s.rows = [{"id": "Alpha"}, {"id": "Beta"}]
        s.health.update(loaded_models=["Beta"], loading=True, loaded=False, status="loading")
        self.assertEqual(s.state()["request_model"], "Beta")
        self.assertEqual(service.model_id("org/model 2"), "org/model 2")
        self.assertFalse(service.model_id(" leading"))


if __name__ == "__main__":
    unittest.main()
