"""Offline Ada timing fixtures: synthetic engine JSON, Prometheus and chat replies."""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from launcher import api, engine, telemetry


ROW = dict(prompt_tokens=1000, reused=900, prompt_ms=200, decode_tok_s=99.9,
           hit_rate=.25, drafts_offered=10, drafts_accepted=0)
TIMING = dict(prompt_n=100, cache_n=900, prompt_ms=200, predicted_n=8,
              predicted_ms=80, draft_n=10, draft_n_accepted=0)
USAGE = dict(prompt_tokens=1000, completion_tokens=8)


def snapshot(*rows, model="A", totals=None, **live):
    data = dict(engine=dict(model=model), requests=rows, live=live, totals=totals)
    return telemetry._model_metrics(json.dumps(data), "A", {"model": "A"}, {"model": "A"})


def chat_result(data, elapsed=1.8):
    handler = Mock()
    with patch.object(api.cfg, "load", return_value={}), \
            patch.object(engine.manager, "chat", return_value=data), \
            patch.object(engine.manager, "status", side_effect=AssertionError("unrelated status")), \
            patch.object(api.time, "perf_counter", side_effect=[10., 10. + elapsed]):
        api.Handler._post(handler, "/api/chat", {"model": "A", "instance": "fixture",
                                                "messages": [{"role": "user", "content": "demo"}]})
    return handler._json.call_args.args[0]


class EngineMetrics(unittest.TestCase):
    def test_reuse_is_not_expert_hit_rate(self):
        m = snapshot(ROW, state="idle", prefill_tok_s_mean=777)["metrics"]
        self.assertEqual((m["prefill_tps"], m["prefix_hit"], m["expert_hit"]), (500, 90, 25))
        self.assertEqual((m["prompt_tokens"], m["reused_tokens"], m["prefill_ms"]), (100, 900, 200))
        self.assertIsNone(m["ttft_ms"])
        self.assertEqual(m["last_decode_tps"], 99.9)
        self.assertIsNone(m["decode_tps"])

    def test_zero_full_and_missing_reuse(self):
        for reused, rate, hit in [(0, 5000, 0), (1000, None, 100), (None, None, None),
                                  (1001, None, None), (-1, None, None), (True, None, None)]:
            with self.subTest(reused=reused):
                m = snapshot(dict(ROW, reused=reused, hit_rate=0), prefill_tok_s_mean=999)["metrics"]
                self.assertEqual((m["prefill_tps"], m["prefix_hit"], m["expert_hit"]), (rate, hit, 0))
        m = snapshot(dict(ROW, prompt_tokens=0, reused=0, hit_rate=None))["metrics"]
        self.assertIsNone(m["prefix_hit"])
        self.assertIsNone(m["expert_hit"])

    def test_no_current_request_no_historical_fallback(self):
        m = snapshot(state="idle", prefill_tok_s_mean=777)["metrics"]
        for key in ("decode_tps", "last_decode_tps", "prefill_tps", "prefix_hit", "expert_hit",
                    "ttft_ms", "running", "waiting", "gen_tokens_total"):
            self.assertIsNone(m[key], key)
        self.assertNotIn("metrics", telemetry._model_metrics("", "A", {}, {}))

    def test_idle_prefill_and_queue_ignore_stale_gauge(self):
        for phase in ("idle", "reading", "prefill", "prefilling", "queued", "waiting"):
            with self.subTest(phase=phase):
                m = snapshot(ROW, state=phase, tok_s=99.9, slots=dict(active=1, queue_depth=3))["metrics"]
                self.assertIsNone(m["decode_tps"])
                self.assertEqual(m["last_decode_tps"], 99.9)
        m = snapshot(ROW, tok_s=80, slots=dict(active=0, queue_depth=2))["metrics"]
        self.assertIsNone(m["decode_tps"])
        self.assertEqual((m["running"], m["waiting"]), (0, 2))

    def test_queued_and_decoding_in_parallel(self):
        m = snapshot(dict(ROW, ttft_s=.75), dict(ROW, ttft_s=.01), state="generating", tok_s=42.2,
                     slots=dict(active=2, queue_depth=0), queued=7)["metrics"]
        self.assertEqual((m["decode_tps"], m["last_decode_tps"], m["waiting"]), (42.2, 99.9, 0))
        self.assertEqual((m["ttft_ms"], m["ttft_source"]), (750, "requests[0].ttft_s"))
        self.assertIsNone(snapshot(ROW, dict(ROW, first_token_s=.4), state="decoding")["metrics"]["ttft_ms"])

    def test_model_change_and_unavailable_metrics(self):
        self.assertNotIn("metrics", snapshot(ROW, model="B"))
        self.assertNotIn("metrics", snapshot(ROW, state="loading"))
        self.assertNotIn("metrics", snapshot(ROW, model="A", state="failed"))
        self.assertIsNone(snapshot(dict(ROW, model="B"))["metrics"]["prefill_tps"])
        state = dict(loaded=True, model="A", live=dict(model="B"))
        with patch.object(engine._local_http, "open") as get:
            self.assertFalse(telemetry.engine_metrics("http://demo.invalid", "", state))
            get.assert_not_called()
            state["live"]["model"] = "A"
            for raw in (b"{", b"invalid", b"[]", b'{"engine":{"model":"A"},"live":{"model":"B"}}'):
                get.return_value = BytesIO(raw)
                self.assertNotIn("metrics", telemetry.engine_metrics("http://demo.invalid", "", state))

    def test_bad_numbers_do_not_create_measurements(self):
        for bad in (-1, True, "oops", float("nan"), float("inf"), 10**500):
            with self.subTest(kind=type(bad).__name__):
                m = snapshot(dict(ROW, prompt_ms=bad, hit_rate=bad, first_token_s=bad), tok_s=bad)["metrics"]
                for key in ("prefill_tps", "decode_tps", "ttft_ms", "expert_hit"):
                    self.assertIsNone(m[key])
                json.dumps(m, allow_nan=False)

    def test_prometheus_live_and_cumulative_counters(self):
        lines = """basalt_requests_running 0
basalt_requests_waiting 3
basalt_decode_tokens_per_second 80
basalt_prefill_tokens_per_second 0
basalt_prefix_cache_query_tokens_total 90
basalt_prefix_cache_hit_tokens_total 0
basalt_request_duration_seconds_count 2
basalt_request_duration_seconds_sum 5"""
        status = dict(model="A", last=dict(prompt_tps=500, decode_tps=99.9, prefill_ms=200))
        m = telemetry._model_metrics(lines, "A", {}, status)["metrics"]
        self.assertEqual((m["prefix_hit"], m["avg_latency_s"], m["waiting"]), (0, 2.5, 3))
        self.assertTrue(m["cumulative"])
        self.assertIsNone(m["decode_tps"])
        self.assertEqual((m["last_decode_tps"], m["prefill_tps"]), (99.9, 500))
        self.assertNotIn("metrics", telemetry._model_metrics(lines, "A", {"available": ["A", "B"]}, status))
        live = telemetry._model_metrics(lines.replace("running 0", "running 1"), "A", {}, status)["metrics"]
        self.assertEqual(live["decode_tps"], 80)
        other = 'basalt_decode_tokens_per_second{model="B"} 12'
        self.assertNotIn("metrics", telemetry._model_metrics(other, "A", {}, status))

    def test_prometheus_reading_single_slot_and_concurrent_decoding(self):
        lines = """basalt_requests_running 1
basalt_decode_tokens_per_second{model="A"} 88 123456
basalt_decode_tokens_per_second{model="B"} 900
basalt_prefill_tokens_per_second 400
basalt_request_duration_seconds_bucket{le="1"} 10"""
        reading = telemetry._model_metrics(lines, "A", {}, {})["metrics"]
        self.assertEqual(reading["live_prefill_tps"], 400)
        self.assertIsNone(reading["decode_tps"])
        both = telemetry._model_metrics(lines.replace("running 1", "running 2"), "A", {}, {})["metrics"]
        self.assertEqual(both["decode_tps"], 88)
        self.assertIsNone(both["prefix_hit"])

    def test_overview_samples_require_decode_progress(self):
        manager = engine.EngineManager()
        for phase in ("pp=80/200", "tg=0/400", "idle", "tg=1/400"):
            manager._ingest(f"live | s1 {phase} 76.4t/s")
        self.assertEqual([v for _, v in manager._samples], [76.4])

    def test_same_row_priority_and_partial_measurements(self):
        row = dict(ROW, prompt_n=50, reused=950, prompt_per_second=5000)
        m = snapshot(row, state="decoding", tok_s=0)["metrics"]
        self.assertEqual((m["prefill_tps"], m["prefix_hit"], m["decode_tps"]), (250, 95, 0))
        m = snapshot(dict(row, reused=900))["metrics"]
        self.assertEqual(m["prefill_tps"], 250)
        self.assertIsNone(m["prefix_hit"])
        m = snapshot(dict(ROW, prompt_ms=0))["metrics"]
        self.assertIsNone(m["prefill_tps"])
        self.assertEqual(m["prefill_ms"], 0)


class ChatTiming(unittest.TestCase):
    def test_prefill_only_and_full_reuse(self):
        for raw, new in [({"prompt_ms": 200}, None),
                         ({"prompt_n": 0, "prompt_ms": 200, "prompt_per_second": 5000}, 0),
                         ({"cache_n": 1000, "prompt_ms": 200}, 0)]:
            result = chat_result(dict(timings=raw, usage=USAGE))
            t = result["timings"]
            self.assertEqual((t["prompt_tokens"], t["prefill_ms"]), (new, 200))
            self.assertIsNone(t["prompt_tps"])
            self.assertIsNone(t["ttft_ms"])
            self.assertIsNone(t["ttft_source"])
            self.assertEqual(result["usage"]["prompt_tokens"], 1000)

    def test_same_response_clocks_and_queue_time(self):
        result = chat_result(dict(timings=TIMING, usage=USAGE, first_token_s=.75), elapsed=2.3)
        t = result["timings"]
        self.assertEqual((t["prompt_tps"], t["decode_tps"], t["prefix_hit"]), (500, 100, 90))
        self.assertEqual((t["ttft_ms"], t["ttft_source"]), (750, "response.first_token_s"))
        self.assertEqual((t["prefill_ms"], t["total_ms"], result["seconds"]), (200, 2300, 2.3))
        self.assertEqual((t["drafts_ok"], t["drafts"]), (0, 10))

    def test_concurrent_responses_never_borrow_a_timing(self):
        from launcher.timings import request_timings
        rows = [dict(TIMING, first_token_s=i / 100) if i % 2 == 0 else TIMING for i in range(20)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            replies = list(pool.map(request_timings, rows))
        self.assertEqual([r["ttft_ms"] for r in replies], [i * 10 if not i % 2 else None for i in range(20)])
        self.assertEqual(replies[0]["ttft_source"], "timings.first_token_s")

    def test_legacy_rates_and_zero_output(self):
        t = chat_result(dict(timings=dict(prompt_per_second=42, predicted_per_second=7)))["timings"]
        self.assertEqual((t["prompt_tps"], t["decode_tps"]), (42, 7))
        t = chat_result(dict(usage=USAGE, timings=dict(TIMING, predicted_n=0, ttft_ms=0)))["timings"]
        self.assertEqual((t["decode_tokens"], t["decode_tps"], t["ttft_ms"]), (0, None, 0))
        t = chat_result(dict(timings=dict(TIMING, predicted_per_second=89.5)))["timings"]
        self.assertEqual(t["decode_tps"], 89.5)

    def test_mismatched_and_nonfinite_chat_timings(self):
        stale = dict(TIMING, request_id="other", first_token_s=.25)
        result = chat_result(dict(request_id="current", timings=stale, usage=USAGE))
        self.assertEqual(result["raw_timings"], {})
        for key in ("ttft_ms", "prompt_tps", "prefill_ms", "decode_tps"):
            self.assertIsNone(result["timings"][key])
        invalid = dict(TIMING, prompt_ms=float("inf"), first_token_s=float("nan"))
        result = chat_result(dict(timings=invalid, usage=USAGE))
        self.assertIsNone(result["timings"]["ttft_ms"])
        self.assertIsNone(result["timings"]["prompt_tps"])
        json.dumps(result, allow_nan=False)

    def test_clock_unit_and_source_are_explicit(self):
        for key, delay in (("first_token_ms", 3.5), ("ttft_s", .0035), ("first_token_s", .0035)):
            with self.subTest(key=key):
                t = chat_result(dict(timings={key: delay, "prompt_ms": 0}))["timings"]
                self.assertEqual((t["ttft_ms"], t["ttft_source"]), (3.5, f"timings.{key}"))
                self.assertEqual(t["prefill_ms"], 0)

    def test_cached_usage_details_and_invalid_fields(self):
        usage = dict(USAGE, prompt_tokens_details={"cached_tokens": 900})
        t = chat_result(dict(usage=usage, timings=dict(prompt_ms=200, first_token_s=-1)))["timings"]
        self.assertEqual((t["prompt_tps"], t["prefix_hit"], t["ttft_ms"]), (500, 90, None))
        t = chat_result(dict(usage=USAGE, timings={"prompt_n": True, "prompt_ms": 200}))["timings"]
        self.assertIsNone(t["prompt_tps"])

    def test_status_last_only_uses_matching_model(self):
        manager = engine.EngineManager()
        def last_for(model, timings):
            replies = [dict(service="basalt", loaded=True, model="A"), {"data": [dict(id="A", status="loaded")]},
                       dict(model=model, loaded=True, last_timings=timings)]
            with patch.object(engine.listeners, "lookup", return_value=None), \
                    patch.object(engine, "port_free", return_value=False), \
                    patch.object(engine, "http_json", side_effect=replies):
                return manager.status({"port": 8080, "alias": "A"})["live"]["last"]

        last = last_for("A", TIMING)
        self.assertEqual((last["prompt_tps"], last["prefill_ms"], last["decode_tps"]), (500, 200, 100))
        self.assertIsNone(last["ttft_ms"])
        self.assertEqual(last_for("A", dict(TIMING, ttft_s=.75))["ttft_source"], "last_timings.ttft_s")
        self.assertIsNone(last_for("B", TIMING)["decode_tps"])
        self.assertIsNone(last_for("A", dict(TIMING, model="B"))["decode_tps"])


if __name__ == "__main__":
    unittest.main()
