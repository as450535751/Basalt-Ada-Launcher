"""Offline monitor regression: fictional records, no model or system service."""
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from launcher import activity as a


def record(**fields):
    row = dict(id="000000000001", model="Demo", state="completed", http_status=200,
               path="/v1/chat/completions", started_at=100, wallclock_s=0.5, stream=False)
    row.update(fields)
    return row


RAW_FIELDS = {"input_raw", "response_raw", "reasoning_raw"}
SAMPLE = "# 设置\n读取 `src/a.py` 成功📝"
FORMATTED = ('设置 · 5 秒 📝\r\n```json\n{"ok":true,"n":[1,2]}\n```\n'
             '  x = a[0] < 2 && b > 0\t# 50%\nsrc\\demo\\test.py\n'
             '<b>普通文本</b> <script>window.sampleRan = true</script>')


def text_records():
    """One fictional history and answer in each monitor dialect, with and without a body."""
    def part(kind, text):
        return dict(type=kind, text=text)

    for path, request, response in (
        ("/v1/chat/completions", dict(messages=[dict(role="assistant", content=SAMPLE)]),
         dict(choices=[dict(message=dict(role="assistant", content=FORMATTED))])),
        ("/v1/messages", dict(messages=[dict(role="assistant", content=[part("text", SAMPLE)])]),
         dict(role="assistant", content=[part("text", FORMATTED)])),
        ("/v1/responses", dict(input=[dict(type="message", role="assistant", content=[part("output_text", SAMPLE)])]),
         dict(output=[dict(type="message", role="assistant", content=[part("output_text", FORMATTED)])])),
    ):
        row = record(path=path, input=json.dumps(request))
        yield dict(row, stream=True, output=FORMATTED)
        yield dict(row, response=json.dumps(response))


def projection(view):
    """Return the interpreted detail projection without intentional raw data."""
    return {key: value for key, value in view.items() if key not in RAW_FIELDS}


class Views(unittest.TestCase):
    def test_selected_text_across_protocols(self):
        self.assertEqual(len(SAMPLE), 22)
        for row in text_records():
            with self.subTest(path=row["path"], stream=row["stream"]):
                d = a.detail(row, "")
                self.assertEqual(d["turns"], [dict(role="assistant", chars=22, text=SAMPLE, status="text")])
                self.assertEqual((d["output"], d["output_status"]), (FORMATTED, "text"))
                self.assertEqual(bool(d["response_raw"]), not row["stream"])
                self.assertEqual(json.loads(d["input_raw"]), json.loads(row["input"]))
                blank = record(path=row["path"], stream=row["stream"])
                self.assertEqual(a.listing(dict(requests=[row]), "")["rows"], [a.summary(blank, "")])

    def test_message_and_answer_are_literal_text_only_in_detail(self):
        for text in (FORMATTED, "  a/b\n", "[示例](https://example.invalid/path)", '{"id": 12345678}',
                     "# Header\n## Header 2\n", '{"author": "demo"}', "monkey = [0]", "首 token 用时 3 秒。",
                     "<script>fictional", "a = [0] # 设置", r"src\demo\long_directory_name\example.py"):
            with self.subTest(text=text):
                d = a.detail(record(input=dict(messages=[dict(role="user", content=text)]), output=text,
                                    reasoning=text, error={"message": text}), "")
                self.assertEqual((d["turns"][0]["text"], d["output"]), (text, text))
                self.assertEqual(d["turns"][0]["chars"], len(text))
                self.assertEqual((d["reasoning"], d["error"]), (a._safe(text, ""), a._safe(text, "")))
        self.assertEqual(a._safe(FORMATTED, ""), a.HIDDEN)

    def test_preview_does_not_relax_credentials_or_console_filter(self):
        from launcher.privacy import console_line
        for name in ("token", "access_token", "token_value", "session", "app_key", "pwd", "pass", "private_key",
                     "x-client", "secret", "apiKey", "pin", "sid", "signature", "password", "authorization"):
            for text in (json.dumps({name: "fictional"}), name + "\nfictional", name + " = fictional"):
                with self.subTest(field=name):
                    self.assertEqual(a._preview(text, ""), (a.HIDDEN, "protected"))
        for text in ("# Header\n", '{"author": "demo"}'):
            self.assertEqual(console_line(text), a.HIDDEN)
            self.assertEqual(a._preview(text, ""), (text, "text"))
        self.assertEqual(a._preview("# Header\nauthor", "author"), (a.HIDDEN, "protected"))
        self.assertEqual(a._preview("# Header\n" + "ff0110" * 6, ""), (a.HIDDEN, "protected"))

    def test_complete_stream_without_response_and_bounded_history(self):
        text = SAMPLE * 80
        d = a.detail(record(stream=True, output=text, input=dict(messages=[dict(role="assistant", content=text)])), "")
        self.assertEqual(d["turns"][0], dict(role="assistant", chars=len(text), text=text[:1000], status="shortened"))
        self.assertEqual((d["output"], d["output_status"], d["response_raw"]), (text, "text", ""))
        d = a.detail(record(stream=True, response_truncated=True, output=text), "")
        self.assertEqual((d["output"], d["output_status"]), (text, "text"))
        d = a.detail(record(output=" \n", response=dict(choices=[dict(message=dict(content=text))])), "")
        self.assertEqual((d["output"], d["output_status"]), (text, "text"))

    def test_preview_states_are_not_inferred_from_display_text(self):
        for text in ("（已隐藏）", a.HIDDEN, "[REDACTED]"):
            d = a.detail(record(input=dict(messages=[dict(role="assistant", content=text)]), output=text), "")
            self.assertEqual((d["turns"][0]["status"], d["output_status"]), ("placeholder", "placeholder"))
            self.assertEqual((d["turns"][0]["text"], d["output"]), (text, text))
        for fields, status in (({}, "empty"), (dict(output=" \n"), "empty"), (dict(output={"text": SAMPLE}), "empty"),
                               (dict(state="queued"), "pending"), (dict(state="generating", output=SAMPLE), "pending"),
                               (dict(output=SAMPLE, output_truncated=True), "truncated"),
                               (dict(response_truncated=True), "truncated")):
            d = a.detail(record(**fields), "")
            self.assertEqual((d["output"], d["output_status"]), ("", status))

    def test_protect_whole_field_before_clipping_and_keep_other_turns(self):
        marker = "fictional"
        for text in (json.dumps({"key": marker}), "令牌：fictional", "Bearer\nfictional", "token\nfictional",
                     "\x00fictional", "x%3Dfictional", "user\u202efictional", "demo?x=fictional",
                     "key = fictional", "pass fictional", "first\nfictional\npassword:"):
            r = record(input=dict(messages=[dict(role="user", content=text), dict(role="assistant", content=SAMPLE)]),
                       response=dict(choices=[dict(message=dict(content=text))]))
            d = a.detail(r, "")
            self.assertNotIn(marker, json.dumps(projection(d)))
            self.assertEqual((d["turns"][0]["status"], d["output_status"]), ("protected", "protected"))
            self.assertEqual(d["turns"][1]["text"], SAMPLE)
            self.assertIn(marker, d["input_raw"])
            self.assertIn(marker, d["response_raw"])
        for val in (marker, "ｆｉｃｔｉｏｎａｌ"):
            text = "allowed " * 126 + val
            d = a.detail(record(input=dict(messages=[dict(role="user", content=text)]), stream=True, output=text), marker)
            self.assertEqual((d["turns"][0]["status"], d["output_status"]), ("protected", "protected"))
            self.assertEqual((d["turns"][0]["text"], d["output"]), (a.HIDDEN, a.HIDDEN))

    def test_multipart_text_excludes_misplaced_tool_results(self):
        parts = [dict(type="text", text="[one]"), dict(type="tool_result", text="fiction", content="fiction"),
                 dict(type="text", role="tool", text="fiction"), dict(type="text", text="\n# two")]
        d = a.detail(record(input=dict(messages=[dict(role="assistant", content=parts)]),
                            response=dict(choices=[dict(message=dict(role="assistant", content=parts))])), "")
        self.assertEqual([t["text"] for t in d["turns"]], ["[one]", "\n# two"])
        self.assertEqual(d["output"], "[one]\n# two")
        self.assertNotIn("fiction", json.dumps(projection(d)))

    def test_split_credential_stays_in_explicit_raw_fields(self):
        for key, chunks in (("fictional", ["fict", "ional"]), ("", ["password:", "fictional"])):
            parts = [dict(type="text", text=t) for t in chunks]
            d = a.detail(record(input=dict(messages=[dict(role="assistant", content=parts)]),
                                response=dict(content=parts)), key)
            self.assertEqual([t["text"] for t in d["turns"]], [a.HIDDEN, a.HIDDEN])
            self.assertEqual(d["output_status"], "protected")
            self.assertNotIn("fict", json.dumps(projection(d)))

    def test_summary_only(self):
        r = record(input="hidden", response="hidden", output="hidden", reasoning="hidden",
                   tools=["hidden"], tool_calls=["hidden"], error={"message": "hidden"},
                   usage={"hidden": "hidden"}, path="/v1/messages?x=hidden")
        view = a.listing(dict(requests=[r, r]), "")
        self.assertEqual(len(view["rows"]), 1)
        self.assertEqual(view["rows"][0]["state"], "error")
        self.assertNotIn("hidden", json.dumps(projection(view)))
        self.assertEqual(a.summary(record(http_status=503), "")["state"], "error")

    def test_bounded(self):
        rows = [record(id=f"{i:012x}") for i in range(550)]
        self.assertEqual(len(a.listing(dict(requests=rows), "")["rows"]), a.MAX_ROWS)
        view = a.detail(record(input=json.dumps(dict(messages=[dict(role="user", content="a " * 900)] * 70))), "")
        self.assertTrue(view["shortened"])
        self.assertLessEqual(len(view["turns"]), 64)
        self.assertLess(len(view["turns"][0]["text"]), 1010)

    def test_metrics_are_numeric_projections(self):
        r = record(usage=dict(prompt_tokens_details=dict(cached_tokens=5, extra="hidden"),
                              completion_tokens_details=dict(reasoning_tokens=3),
                              input_tokens="hidden", completion_tokens=True),
                   timings=dict(prompt_ms=1.5, generated=7, cache_n=5, decode_ms=float("inf"), note="hidden"))
        d = a.detail(r, "")
        self.assertEqual(d["usage"], dict(cached_tokens=5, reasoning_tokens=3))
        self.assertEqual(d["timings"], dict(prompt_ms=1.5, generated=7, cache_n=5))

    def test_selected_raw_payloads_are_preserved(self):
        request = {"messages": [{"role": "user", "content": "raw-request-marker"}],
                   "client_metadata": {"opaque": "raw-request-field"}}
        response = {"model": "served-alias", "raw_response_marker": "raw-response-field",
                    "choices": [{"message": {"content": "Done."}}]}
        d = a.detail(record(input=json.dumps(request), response=json.dumps(response),
                            reasoning="raw-reasoning-field"), "")
        self.assertEqual(json.loads(d["input_raw"]), request)
        self.assertEqual(json.loads(d["response_raw"]), response)
        self.assertEqual(d["reasoning_raw"], "raw-reasoning-field")
        self.assertIn("raw-request-field", d["input_raw"])
        self.assertIn("raw-response-field", d["response_raw"])
        truncated = a.detail(record(input=request, response=response, reasoning="raw-reasoning-field",
                                    input_truncated=True, response_truncated=True,
                                    reasoning_truncated=True), "")
        self.assertEqual((truncated["input_raw"], truncated["response_raw"],
                          truncated["reasoning_raw"]), ("", "", ""))

    def test_request_and_response_names(self):
        for path in a.PATHS:
            for name in ("served-alias", "client-alias", "ExampleOrg/Demo-2.5", "Demo 2.5"):
                with self.subTest(path=path, name=name):
                    r = record(path=path, model="client-alias", response=json.dumps({"model": name}))
                    s = a.summary(r, "")
                    self.assertEqual(s["model"], "client-alias")
                    self.assertNotIn("response_model", s)
                    d = a.detail(r, "")
                    self.assertEqual((d["model"], d["response_model"]), ("client-alias", name))
        self.assertEqual(a.summary(record(model="ExampleOrg/Demo-2.5"), "")["model"], "ExampleOrg/Demo-2.5")
        self.assertFalse(a.detail(record(model=None, response={"model": "Demo"}), "")["model"])

    def test_model_evidence_must_come_from_an_intact_response(self):
        for fields in ({}, {"response": None}, {"response": '{"model": "Demo"'},
                       {"response": {"model": "  "}},
                       {"response": {"model": ["Demo"]}}, {"response": {"usage": {"model": "Demo"}}},
                       {"response": {"model": "Demo"}, "response_truncated": True},
                       {"response": {"model": "Demo"}, "state": "generating"}):
            d = a.detail(record(stream=True, input={"model": "client-alias"}, output="Demo", **fields), "")
            self.assertIsNone(d["response_model"])
        d = a.detail(record(stream=True, response={"model": "served-alias"}), "")
        self.assertEqual(d["response_model"], "served-alias")

    def test_model_paths_private_names_and_tool_names(self):
        for name in (r"X:\folder\fiction", "X:/folder/fiction", "/home/fiction", "//share/demo",
                     "models/demo.basalt", "org/demo.gguf", "org/demo.txt", "org/../demo", "../demo",
                     "folder/subdir/demo", "./demo", ".hidden/model", "org/demo?q=x", "org/secret",
                     "org/%2Fdemo", "org／demo", "org/\u202edemo", "org/" + "a" * 30, "org/fiction"):
            d = a.detail(record(model=name, response={"model": name}), "fiction")
            self.assertEqual((d["model"], d["response_model"]), (a.HIDDEN, a.HIDDEN))
        d = a.detail(record(tools=[dict(name="org/demo")], tool_calls=[dict(name="org/demo")]), "")
        self.assertEqual(d["events"][0]["name"], a.HIDDEN)
        self.assertEqual(d["offered"][0]["name"], a.HIDDEN)

    def test_ada_timings_zero_missing_and_invalid(self):
        times = dict(prompt_n=0, predicted_n=13, predicted_ms=345.5, prompt_ms=210,
                     draft_n=9, draft_n_accepted=0, predicted_per_second=0)
        d = a.detail(record(timings=times, first_token_s=0.46), "")
        self.assertEqual(d["timings"], times)
        self.assertEqual(d["first_token"], 0.46)
        d = a.detail(record(timings=dict(prompt_ms=210, prompt_n=False, predicted_n=-1, draft_n="3",
                                         draft_n_accepted=float("nan"), predicted_ms=10**12)), "")
        self.assertEqual(d["timings"], {"prompt_ms": 210})
        self.assertIsNone(d["first_token"])
        d = a.detail(record(response={"timings": times}, first_token_s=0), "")
        self.assertEqual((d["timings"], d["first_token"]), (times, 0))
        d = a.detail(record(timings={"prompt_n": 0}, response={"timings": {"prompt_n": 50, "predicted_n": 2}}), "")
        self.assertEqual(d["timings"], {"prompt_n": 0, "predicted_n": 2})

    def test_history_unavailable_keeps_current_events_private(self):
        for fields, status in (({}, "missing"), ({"input": ""}, "missing"),
                               ({"input": '{"messages":['}, "unreadable"),
                               ({"input": {"messages": 42}}, "unreadable"),
                               ({"input": {"messages": "fiction"}}, "unreadable"),
                               ({"input": '{"messages":[' + " " * 131059, "input_truncated": True}, "truncated"),
                               ({"input": {"messages": [{"role": "user", "content": "fiction"}]},
                                 "input_truncated": True}, "truncated")):
            d = a.detail(record(**fields, tool_calls=[dict(name="read_file", arguments={"path": "fiction"})],
                                pending_tool_call=dict(name="read_doc", arguments="fiction")), "")
            self.assertEqual(d["history_status"], status)
            self.assertEqual([e["kind"] for e in d["events"]], ["call", "pending"])
            self.assertFalse(d["turns"])
            self.assertNotIn("fiction", json.dumps(projection(d)))

    def test_three_streaming_protocols_history_and_preview(self):
        args = dict(offset=2, limit=7, path="fiction", end_line="fiction")
        for path, body in (
            ("/v1/chat/completions", dict(messages=[
                dict(role="assistant", tool_calls=[dict(id="ref", function=dict(name="read_file", arguments=json.dumps(args)))]),
                dict(role="tool", tool_call_id="ref", content="fiction")])),
            ("/v1/messages", dict(messages=[
                dict(role="assistant", content=[dict(type="tool_use", id="ref", name="read_file", input=args)]),
                dict(role="user", content=[dict(type="tool_result", tool_use_id="ref", content="fiction")])])),
            ("/v1/responses", dict(input=[dict(type="function_call", name="read_file", call_id="ref", arguments=json.dumps(args)),
                                         dict(type="function_call_output", call_id="ref", output="fiction")]))):
            with self.subTest(path=path):
                call = dict(name="read_file", arguments=json.dumps(args))
                r = record(path=path, input=json.dumps(body), stream=True, state="generating", pending_tool_call=call)
                for kind in ("pending", "call"):
                    d = a.detail(r, "")
                    self.assertEqual(d["history_status"], "available")
                    self.assertEqual([e["kind"] for e in d["events"]], ["history", "result", kind])
                    self.assertEqual(d["events"][1]["related"], 1)
                    for e in (d["events"][0], d["events"][2]):
                        self.assertEqual((e["read"], e["bounds"]), (True, {"offset": 2, "limit": 7}))
                    self.assertNotIn("fiction", json.dumps(projection(d)))
                    r.update(state="completed", pending_tool_call=None, tool_calls=[call])

    def test_tool_limits_are_conservative_and_preserve_current_calls(self):
        for extra in (-1, 0, 1):
            r = record(tools=[dict(name="read_doc")] * (128 + extra),
                       tool_calls=[dict(name="read_doc")] * (64 + extra))
            d = a.detail(r, "")
            self.assertEqual((d["tools_limited"], d["calls_limited"]), (extra >= 0, extra >= 0))
            self.assertEqual(len(d["offered"]), min(128, 128 + extra))
            self.assertEqual(len(d["events"]), min(64, 64 + extra))
            self.assertEqual("tools" in d["truncated"], extra > 0)
            self.assertEqual("tool_calls" in d["truncated"], extra > 0)
        r.update(input=dict(messages=[dict(role="tool", content="fiction")] * 129),
                 pending_tool_call=dict(name="read_doc"))
        d = a.detail(r, "")
        self.assertLessEqual(len(d["events"]), 128)
        self.assertEqual(sum(e["kind"] == "call" for e in d["events"]), 64)
        self.assertEqual(d["events"][-1]["kind"], "pending")
        self.assertTrue(d["shortened"])
        self.assertEqual(d["history_status"], "partial")
        self.assertNotIn("fiction", json.dumps(projection(d)))
        d = a.detail(record(tools_truncated=True, tool_calls_truncated=True), "")
        self.assertTrue(d["tools_limited"] and d["calls_limited"])

    def test_unmatched_and_ambiguous_results_do_not_claim_a_relation(self):
        msgs = [dict(type="function_call", name=name, call_id="ref") for name in ("read_doc", "other")]
        msgs += [dict(type="function_call_output", call_id=ref, output="fiction") for ref in ("ref", "missing")]
        d = a.detail(record(path="/v1/responses", input=dict(input=msgs)), "")
        for e in d["events"][-2:]:
            self.assertEqual((e["kind"], e["related"], e["name"]), ("result", None, ""))
        self.assertNotIn("fiction", json.dumps(projection(d)))

    def test_malformed_tool_history_and_misplaced_results(self):
        history = [dict(role="assistant", tool_calls=[None, dict(id="r")]),
                   dict(type="tool_result", role="user", tool_use_id="r", content="fiction"),
                   dict(type="tool_use", role="assistant", content="fiction", name="read_doc")]
        text = dict(type="text", text="fiction")
        for reply in (dict(choices=[dict(message=dict(role="tool", content="fiction"))]),
                      dict(type="tool_result", content=[text]),
                      dict(output=[dict(type="message", role="tool", content=[text])])):
            d = a.detail(record(input=dict(messages=history), response=reply), "")
            self.assertNotIn("fiction", json.dumps(projection(d)))
            self.assertEqual(d["history_status"], "partial")
            self.assertEqual([e["kind"] for e in d["events"]], ["result", "history"])
            self.assertIsNone(d["events"][0]["related"])

    def test_malformed_tool_lists_do_not_invent_events(self):
        d = a.detail(record(tools=[None, {}, dict(name="read_doc")],
                            tool_calls=["fiction", None, dict(name="read_doc")]), "")
        self.assertTrue(d["tools_limited"] and d["calls_limited"])
        self.assertEqual((len(d["offered"]), len(d["events"])), (1, 1))
        self.assertNotIn("fiction", json.dumps(projection(d)))

    def test_truncated_output_never_exposes_fragments(self):
        d = a.detail(record(output="fiction", reasoning="fiction", output_truncated=True,
                            reasoning_truncated=True, response_truncated=True,
                            response={"model": "fiction", "timings": {"predicted_ms": 123}}), "")
        self.assertNotIn("fiction", json.dumps(d))
        self.assertFalse(d["timings"])

    def test_mixed_index_isolation(self):
        bad = [None, "fiction", {}, record(id="oops"), record(path="/other"), record(id=[])]
        view = a.listing(dict(requests=[record(), *bad, record(), record(id="000000000002")]), "")
        self.assertEqual([r["id"] for r in view["rows"]], ["000000000001", "000000000002"])
        self.assertEqual((view["skipped"], view["total"]), (len(bad), len(bad) + 3))
        self.assertNotIn("fiction", json.dumps(view))
        with self.assertRaises(ValueError):
            a.listing({"requests": {}}, "")

    def test_monitor_read_limits(self):
        for rid, limit in (("", 4 << 20), (record()["id"], 8 << 20)):
            page = Mock(status=200)
            page.headers.get_content_type.return_value = "application/json"
            page.read.return_value = b" " * (limit + 1)
            with patch.object(a.engine._local_http, "open") as fetch:
                fetch.return_value.__enter__.return_value = page
                with self.assertRaises(OverflowError):
                    a._get(1235, "", rid)
                page.read.assert_called_once_with(limit + 1)

    def test_openai_calls(self):
        req = dict(messages=[
            dict(role="user", content="Example."),
            dict(role="assistant", tool_calls=[dict(id="ref", function=dict(name="read_file", arguments='{"limit": 7}'))]),
            dict(role="tool", tool_call_id="ref", content="hidden"),
        ])
        reply = dict(choices=[dict(message=dict(content="Done."))])
        view = a.detail(record(input=json.dumps(req), response=json.dumps(reply),
                               tool_calls=[dict(name="search", arguments="hidden")],
                               tools=[dict(name="read_file", params=[dict(description="hidden")])]), "")
        self.assertEqual([e["kind"] for e in view["events"]], ["history", "result", "call"])
        self.assertTrue(view["events"][0]["read"])
        self.assertEqual(view["events"][0]["bounds"], {"limit": 7})
        self.assertEqual(view["events"][1]["related"], 1)
        self.assertEqual(view["offered"][0]["parameters"], 1)
        self.assertEqual(view["output"], "Done.")
        self.assertNotIn("hidden", json.dumps(projection(view)))

    def test_anthropic(self):
        msgs = [dict(role="assistant", content=[dict(type="tool_use", id="ref", name="Read", input={"offset": 4})]),
                dict(role="user", content=[dict(type="tool_result", tool_use_id="ref", content="hidden", is_error=True)])]
        view = a.detail(record(path="/v1/messages", input=json.dumps({"messages": msgs}),
                               response=json.dumps(dict(content=[dict(type="text", text="Demo")]))), "")
        self.assertEqual(view["output"], "Demo")
        self.assertTrue(view["events"][1]["error"] and view["events"][1]["read"])
        self.assertNotIn("hidden", json.dumps(projection(view)))

    def test_responses(self):
        items = [dict(type="function_call", name="read_doc", call_id="ref"),
                 dict(type="function_call_output", call_id="ref", output="hidden")]
        reply = dict(output=[dict(type="message", content=[dict(type="output_text", text="Done.")])])
        view = a.detail(record(path="/v1/responses", input=json.dumps(dict(input=items)),
                               response=json.dumps(reply)), "")
        self.assertEqual(view["output"], "Done.")
        self.assertEqual(view["events"][1]["name"], "read_doc")
        self.assertNotIn("hidden", json.dumps(projection(view)))

    def test_stream_preview(self):
        view = a.detail(record(state="generating", stream=True, http_status=None, wallclock_s=None,
                               pending_tool_call=dict(name="read_file", arguments="hidden"),
                               output="Part", reasoning="Wait", input="hidden", input_truncated=True), "")
        self.assertEqual((view["state"], view["seconds"], view["first_token"]), ("generating", None, None))
        self.assertEqual(view["truncated"], ["input"])
        self.assertFalse(view["input_parsed"])
        self.assertEqual(view["events"][0]["kind"], "pending")
        self.assertFalse(view["output"] or view["reasoning"])
        self.assertNotIn("hidden", json.dumps(view))

    def test_privacy(self):
        fake = "fictional"
        for text in ("Authorization: " + fake, "Cookie: " + fake, "api_key " + fake, "密码 " + fake,
                     "url?x=" + fake, "token\n" + fake, "x%3D" + fake, "Bearer " + fake,
                     "X-Client: " + fake, "私钥：" + fake, "Passcode: " + fake):
            r = record(input=json.dumps(dict(messages=[dict(role="user", content=text)], headers={"x": fake})),
                       model=text, output=text, error={"message": text}, reasoning=text, usage={"total_tokens": text},
                       response=json.dumps({"headers": text}), tool_calls=[{"name": text, "arguments": text}])
            d = a.detail(r, "")
            self.assertIn(fake, d["input_raw"])
            self.assertIn(fake, d["response_raw"])
            self.assertTrue(fake not in json.dumps(projection(d)))
        d = a.detail(record(model=fake, output=fake), fake)
        self.assertTrue(fake not in json.dumps(projection(d)))

    def test_local_only(self):
        h = Mock()
        h.server.server_address = ("0.0.0.0", 1234)
        h._remote.return_value = False
        h.headers = {"Host": "127.0.0.1:1234"}
        self.assertTrue(a.local_view(h))
        for k, v in (("Host", "other:1234"), ("Origin", "http://other"), ("Sec-Fetch-Site", "cross-site")):
            with patch.dict(h.headers, {k: v}):
                self.assertFalse(a.local_view(h))
        h._remote.return_value = True
        self.assertFalse(a.local_view(h))

    def test_debug_previews_never_reach_console_or_file(self):
        from launcher.privacy import console_line
        with tempfile.TemporaryDirectory() as d:
            manager = a.engine.EngineManager()
            manager._log_file = Path(d) / "fixture.log"
            for text in ("[server] req openai: last=fictional", "[server] error: ?q=fictional",
                         'tool_result: fictional', 'Cookie: fictional', '{"messages":"fictional"}'):
                manager._ingest(text)
                self.assertNotIn("fictional", console_line(text))
            manager._ingest("live | s1 tg=50/400 76.4t/s")
            self.assertNotIn("fictional", json.dumps(manager.logs()))
            self.assertNotIn("fictional", manager._log_file.read_text("utf8"))
            self.assertNotIn("fictional", manager.error)
            self.assertEqual(manager.logs()["lines"][1]["kind"], "err")
            self.assertIn("76.4", manager.logs()["lines"][-1]["text"])


class Routing(unittest.TestCase):
    def setUp(self):
        self.settings = {"port": 1234}
        self.listener = a.listeners.Listener(1234, "127.0.0.1", 42, 0.1, ((1235, "127.0.0.1"),))
        self.state = dict(port=1234, panel=dict(port=1235, available=True), owned=False, online=True,
                          instance=self.listener.instance, listener_pid=42, phase="external", error="")
        self.query = dict(instance=[self.state["instance"]], id=[record()["id"]])
        for obj, field, value in ((a.engine.manager, "status", self.state), (a.listeners, "lookup", self.listener),
                                  (a.cfg, "load", self.settings), (a, "_get", dict(requests=[record()]))):
            p = patch.object(obj, field, return_value=value)
            setattr(self, field, p.start())
            self.addCleanup(p.stop)

    def test_split_and_expiry(self):
        self.assertTrue(a.snapshot(self.settings, {})["ok"])
        self._get.assert_called_once_with(1235, "")
        self._get.side_effect = [dict(requests=[record()]), record(output="Done.")]
        self.assertEqual(a.snapshot(self.settings, self.query)["detail"]["output"], "Done.")
        self._get.side_effect = [dict(requests=[])]
        self.assertTrue(a.snapshot(self.settings, self.query)["expired"])

    def test_activity_get_requires_local_selected_record_and_disables_caching(self):
        from launcher.api import Handler
        from urllib.parse import urlencode
        row = next(text_records())
        index = dict(requests=[row])
        self._get.side_effect = [index, index, row]
        handler = object.__new__(Handler)
        handler.server = Mock(server_address=("127.0.0.1", 1234))
        handler.headers = {"Host": "127.0.0.1:1234"}
        handler.end_headers = Mock()
        handler.send_header = Mock()
        handler.send_response = Mock()

        def get(remote, selected, expected_status):
            handler.path = "/api/activity" + ("?" + urlencode(self.query, doseq=True) if selected else "")
            handler.client_address = ("192.0.2.1" if remote else "127.0.0.1", 5000)
            handler.wfile = io.BytesIO()
            handler.send_header.reset_mock()
            handler.do_GET()
            handler.send_response.assert_called_with(expected_status)
            handler.send_header.assert_any_call("Cache-Control", "no-store")
            return json.loads(handler.wfile.getvalue())

        self.assertEqual(get(True, True, 403), dict(ok=False, reason="local"))
        self._get.assert_not_called()
        self.assertNotIn("detail", get(False, False, 200))
        self._get.assert_called_once_with(1235, "")
        selected = get(False, True, 200)
        self.assertEqual(selected["detail"]["output"], FORMATTED)
        self.assertEqual(selected["detail"]["turns"][0]["text"], SAMPLE)
        self.assertTrue(selected["detail"]["input_raw"])
        self.assertEqual(selected["rows"], [a.summary(record(stream=True), "")])

    def test_summary_does_not_pull_detail_or_substitute_loaded_model(self):
        self.state.update(model="current", request_model="current")
        row = record(model="client-alias", stream=True)
        self._get.side_effect = [dict(requests=[row, None]), dict(requests=[row]), row]
        snapshot = a.snapshot(self.settings, {})
        self.assertTrue(snapshot["ok"])
        self.assertEqual(snapshot["skipped"], 1)
        self._get.assert_called_once_with(1235, "")
        self.assertNotIn("detail", snapshot)
        detail = a.snapshot(self.settings, self.query)["detail"]
        self.assertIsNone(detail["response_model"])
        self.assertNotIn("current", json.dumps(detail))

    def test_response_alias_never_enters_refreshed_index(self):
        row = record(model="client-alias", state="generating")
        finished = dict(row, state="completed", response=json.dumps({"model": "served-alias"}))
        self._get.side_effect = [dict(requests=[None, row]), finished]
        view = a.snapshot(self.settings, self.query)
        self.assertEqual(view["skipped"], 1)
        self.assertEqual(view["detail"]["response_model"], "served-alias")
        self.assertEqual(view["rows"], [a.summary(finished, "")])
        self.assertNotIn("served-alias", json.dumps(view["rows"]))
        self.assertEqual(self._get.call_count, 2)

    def test_detail_local_errors_keep_the_verified_index(self):
        index = dict(requests=[record(), record(id="000000000002")])
        for failure, reason in ((OverflowError(), "large"), (ValueError(), "unsupported"),
                                (RecursionError(), "unsupported"), ({}, "unsupported"),
                                (HTTPError("", 413, "", {}, io.BytesIO()), "large"),
                                (HTTPError("", 503, "", {}, io.BytesIO()), "failed")):
            with self.subTest(reason=reason, kind=type(failure).__name__):
                self._get.side_effect = [index, failure]
                view = a.snapshot(self.settings, self.query)
                self.assertTrue(view["ok"])
                self.assertEqual((view["detail_error"], len(view["rows"])), (reason, 2))
                self.assertNotIn("detail", view)

    def test_detail_still_fails_closed_on_disconnect_denial_or_instance_change(self):
        index = dict(requests=[record()])
        for failure, reason in ((OSError(), "failed"), (HTTPError("", 401, "", {}, io.BytesIO()), "denied"),
                                (HTTPError("", 403, "", {}, io.BytesIO()), "denied"),
                                (record(model="different"), "changed")):
            self._get.side_effect = [index, failure]
            self.assertEqual(a.snapshot(self.settings, self.query), dict(ok=False, reason=reason))
        self._get.side_effect = [index, OverflowError()]
        self.lookup.side_effect = [self.listener, self.listener, None]
        self.assertEqual(a.snapshot(self.settings, self.query), dict(ok=False, reason="changed"))

    def test_detail_expiry(self):
        self._get.side_effect = [dict(requests=[record()]), HTTPError("", 404, "", {}, io.BytesIO())]
        self.assertTrue(a.snapshot(self.settings, self.query)["expired"])

    def test_owned(self):
        self.state["owned"] = True
        with patch.object(a.engine.manager, "_instance", self.state["instance"]), \
                patch.object(a.engine.manager, "running", return_value=True):
            self.assertTrue(a.snapshot(self.settings, {})["owned"])

    def test_wrong_instance_or_destination(self):
        for query in (dict(id=["bad"]), dict(url=["arbitrary"]), dict(instance=["old"]), dict(id=[record()["id"]])):
            self.assertFalse(a.snapshot(self.settings, query)["ok"])
        self.state["panel"]["port"] = 1236
        self.assertFalse(a.snapshot(self.settings, {})["ok"])
        self._get.assert_not_called()

    def test_concurrent_limit_and_release(self):
        with a._SLOTS, a._SLOTS, a._SLOTS:
            self.assertEqual(a.snapshot(self.settings, {})["reason"], "failed")
            self.status.assert_not_called()
        for _ in range(5):
            self.assertTrue(a.snapshot(self.settings, {})["ok"])

    def test_switched_during_read(self):
        self.lookup.side_effect = [self.listener, None]
        self.assertEqual(a.snapshot(self.settings, {}), {"ok": False, "reason": "changed"})
        self.lookup.side_effect = None
        self.load.side_effect = [self.settings, {"port": 1237}]
        self.assertEqual(a.snapshot(self.settings, {}), {"ok": False, "reason": "changed"})
        self.load.side_effect = None
        self._get.side_effect = [dict(requests=[record()]), record(started_at=101)]
        self.assertEqual(a.snapshot(self.settings, self.query), {"ok": False, "reason": "changed"})

    def test_service_states(self):
        self.state.update(online=False)
        for phase, reason in (("starting", "starting"), ("idle", "offline"), ("conflict", "conflict")):
            self.state["phase"] = phase
            self.assertEqual(a.snapshot(self.settings, {})["reason"], reason)
        self.state.update(online=True, panel={"available": False})
        self.assertEqual(a.snapshot(self.settings, {})["reason"], "no_panel")
        self._get.assert_not_called()

    def test_fail_closed(self):
        for code, reason in ((401, "denied"), (403, "denied"), (404, "unsupported"), (503, "failed")):
            self._get.side_effect = HTTPError("", code, "", {}, io.BytesIO())
            self.assertEqual(a.snapshot(self.settings, {})["reason"], reason)
        for error, reason in ((OSError(), "failed"), (ValueError(), "unsupported"), (OverflowError(), "large")):
            self._get.side_effect = error
            self.assertEqual(a.snapshot(self.settings, {})["reason"], reason)


if __name__ == "__main__":
    unittest.main()
