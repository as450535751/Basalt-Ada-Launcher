"""Offline chat negotiation against a loopback-only, synthetic Basalt service."""
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from launcher import api, engine, listeners


CHAT, MESSAGES, RESPONSES = '/v1/chat/completions', '/v1/messages', '/v1/responses'
MODEL = 'Demo/Alpha +'
SYSTEM = {'role': 'system', 'content': '规则'}
TURNS = [{'role': 'user', 'content': '甲'}, {'role': 'assistant', 'content': '乙'},
         {'role': 'user', 'content': '下一句'}]
PAYLOAD = dict(messages=[SYSTEM, *TURNS], temperature=.4, max_tokens=512, reasoning_effort='high', stream=False)
PRIVATE = 'FICTIONAL_INTERNAL'
ANSWER = '  正常\n'
TIMINGS = dict(prompt_ms=10, predicted_ms=20)
USAGE = dict(prompt_tokens=9, completion_tokens=3, total_tokens=12)
CHAT_REPLY = dict(choices=[dict(message=dict(role='assistant', content=ANSWER, reasoning_content=PRIVATE),
                                finish_reason='stop')], usage=USAGE, timings=TIMINGS, first_token_s=.25)
MESSAGE_REPLY = dict(type='message', role='assistant', stop_reason='end_turn',
                     content=[dict(type='thinking', thinking=PRIVATE), dict(type='text', text='  正'),
                              dict(type='text', text='常\n')], usage=dict(input_tokens=9, output_tokens=3),
                     timings=TIMINGS, first_token_s=.25)
RESPONSE_REPLY = dict(status='completed', output=[
    dict(type='reasoning', summary=[dict(type='summary_text', text=PRIVATE)]),
    dict(type='message', role='assistant', content=[dict(type='output_text', text=ANSWER)])],
    usage=dict(input_tokens=9, output_tokens=3, total_tokens=12), timings=TIMINGS, first_token_s=.25)


def event(kind='', **data):
    header = f'event: {kind}\r\n' if kind else ''
    return header + 'data: ' + json.dumps(data, ensure_ascii=False) + '\r\n\r\n'


class Stub(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, code, body):
        mime = 'application/json'
        if isinstance(body, str):
            mime, body = 'text/event-stream; charset=utf-8', body.encode()
        elif not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        chunked = self.server.chunked and mime.startswith('text/event-stream')
        if chunked:
            self.protocol_version = 'HTTP/1.1'
        self.send_response(code, PRIVATE if code >= 400 else None)
        self.send_header('Content-Type', mime)
        if chunked:
            self.send_header('Transfer-Encoding', 'chunked')
            self.end_headers()
            # Deliberately split UTF-8 and SSE fields across HTTP chunks.
            for start in range(0, len(body), 2):
                part = body[start:start + 2]
                self.wfile.write(b'%x\r\n%s\r\n' % (len(part), part))
            self.wfile.write(b'0\r\n\r\n')
            return
        self.send_header('Content-Length', str(len(body)))
        if code == 302:
            self.send_header('Location', '/forbidden')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        s = self.server
        s.reads.append(self.path)
        if self.path == '/health':
            self.send(200, dict(service='basalt', status='ok', model=MODEL, loaded=True))
        elif self.path == '/v1/models':
            self.send(200, dict(data=s.models))
        elif self.path == '/v1/status':
            self.send(200, s.state)
        else:
            self.send(404, {})

    def do_POST(self):
        s = self.server
        s.paths.append(self.path)
        s.payloads.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
        s.accept = self.headers.get('Accept')
        s.version = self.headers.get('anthropic-version')
        if s.after_post:
            s.after_post()
        self.send(*s.routes.get(self.path, (404, {})))


class ChatDialects(unittest.TestCase):
    def setUp(self):
        self.s = s = self.enterContext(HTTPServer(('127.0.0.1', 0), Stub))
        s.state = dict(service='basalt', model=MODEL, loaded=True)
        s.models = [dict(id=MODEL, status='loaded', reasoning={'supported_efforts': ['none', 'high']})]
        s.paths, s.reads, s.payloads, s.routes, s.after_post = [], [], [], {}, None
        s.chunked = False
        thread = threading.Thread(target=s.serve_forever, args=(.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(s.shutdown)
        self.manager = engine.EngineManager()
        self.settings = dict(api.cfg.DEFAULTS, port=s.server_port, port_manual=True, alias=MODEL, last_model='')
        self.listener = listeners.Listener(s.server_port, '127.0.0.1', 101, 1.)
        self.lookup = self.enterContext(patch.object(listeners, 'lookup', return_value=self.listener))
        self.instance = self.listener.instance

    def chat(self, payload=PAYLOAD, **options):
        return self.manager.chat(self.settings, payload, 3, MODEL, self.instance, **options)

    def only(self, path, reply):
        self.s.state['dialects'] = [path]
        self.s.routes = {path: (200, reply)}

    def check(self, result, finish='stop'):
        choice = result['choices'][0]
        self.assertEqual(choice['message']['content'], ANSWER)
        self.assertEqual(choice['message']['reasoning_content'], PRIVATE)
        self.assertEqual(choice['finish_reason'], finish)
        self.assertEqual({k: result['usage'][k] for k in USAGE}, USAGE)
        self.assertEqual(result['timings'], TIMINGS)
        self.assertEqual(result['first_token_s'], .25)

    def test_chat_completions_and_exact_model(self):
        self.only(CHAT, CHAT_REPLY)
        self.check(self.chat(dict(PAYLOAD, model='other')))
        self.assertEqual(self.s.paths, [CHAT])
        self.assertEqual(self.s.payloads, [dict(PAYLOAD, model=MODEL)])
        self.assertIsNone(self.s.version)

    def test_messages_only(self):
        self.only(MESSAGES, MESSAGE_REPLY)
        self.check(self.chat())
        self.assertEqual(self.s.paths, [MESSAGES])
        self.assertEqual(self.s.version, '2023-06-01')
        self.assertEqual(self.s.payloads, [dict(model=MODEL, messages=TURNS, system='规则', max_tokens=512,
                                               temperature=.4, stream=False, thinking={'type': 'adaptive'},
                                               output_config={'effort': 'high'})])
        self.chat(dict(PAYLOAD, reasoning_effort='none'))
        self.assertEqual(self.s.payloads[-1]['thinking'], {'type': 'disabled'})
        self.assertNotIn('output_config', self.s.payloads[-1])

    def test_responses_only(self):
        self.only(RESPONSES, RESPONSE_REPLY)
        self.check(self.chat())
        self.assertEqual(self.s.paths, [RESPONSES])
        self.assertEqual(self.s.payloads, [dict(model=MODEL, input=TURNS, instructions='规则', max_output_tokens=512,
                                               temperature=.4, stream=False, reasoning={'effort': 'high'})])
        self.assertIsNone(self.s.version)

    def test_self_test_all_protocols(self):
        for path, reply in [(CHAT, CHAT_REPLY), (MESSAGES, MESSAGE_REPLY), (RESPONSES, RESPONSE_REPLY)]:
            with self.subTest(path=path):
                self.only(path, reply)
                data = self.manager.test_request(self.settings, expected=MODEL, instance=self.instance)
                self.assertTrue(data['ok'], data.get('error'))
                self.assertEqual((data['text'], data['prompt_tokens'], data['completion_tokens'], data['finish']),
                                 ('正常', 9, 3, 'stop'))
                self.assertNotIn(PRIVATE, json.dumps(data))
                field = 'max_output_tokens' if path == RESPONSES else 'max_tokens'
                self.assertEqual(self.s.payloads[-1][field], 96)
        self.assertEqual(self.s.paths, [CHAT, MESSAGES, RESPONSES])

    def test_api_reasoning_only_truncation_and_cached_usage(self):
        self.enterContext(patch.object(api.cfg, 'load', return_value=self.settings))
        self.enterContext(patch.object(engine, 'manager', self.manager))
        for path, reply in [
            (MESSAGES, dict(MESSAGE_REPLY, content=MESSAGE_REPLY['content'][:1], stop_reason='max_tokens',
                            usage=dict(input_tokens=6, cache_read_input_tokens=3, output_tokens=3))),
            (RESPONSES, dict(RESPONSE_REPLY, output=RESPONSE_REPLY['output'][:1], status='incomplete',
                             incomplete_details={'reason': 'max_output_tokens'},
                             usage=dict(input_tokens=9, input_tokens_details={'cached_tokens': 3}, output_tokens=3)))]:
            with self.subTest(path=path):
                self.only(path, reply)
                handler = Mock()
                api.Handler._post(handler, '/api/chat', dict(model=MODEL, instance=self.instance, messages=TURNS))
                result = handler._json.call_args.args[0]
                self.assertTrue(result['ok'] and result['reasoning_only'] and result['truncated'])
                self.assertEqual(result['text'], '')
                self.assertNotIn(PRIVATE, json.dumps(result))
                self.assertEqual(result['usage']['prompt_tokens'], 9)
                self.assertEqual(result['timings']['reused_tokens'], 3)
                self.assertEqual(result['timings']['ttft_ms'], 250)

    def test_chat_stream_uses_first_choice_and_final_usage(self):
        def chunk(**delta):
            return event(choices=[dict(index=0, delta=delta), dict(index=1, delta=dict(content='other'))])
        self.only(CHAT, ': keep-alive\n\n' + chunk(role='assistant') + chunk(reasoning_content=PRIVATE)
                  + chunk(content='  正') + chunk(content='常\n') + event(choices=[dict(delta={}, finish_reason='stop')])
                  + event(choices=[], usage=USAGE, timings=TIMINGS, first_token_s=.25) + 'data: [DONE]\n\n')
        self.check(self.chat(dict(PAYLOAD, stream=True)))
        self.assertIn('text/event-stream', self.s.accept)
        self.assertIs(self.s.payloads[0]['stream'], True)
        self.assertTrue(self.s.payloads[0]['stream_options']['include_usage'])

    def test_stream_multiline_event_and_json_fallback(self):
        self.s.chunked = True
        self.only(CHAT, 'data: {"choices": [\r\ndata: {"delta": {"content": "答"}}]}\r\n\r\n'
                  'data: [DONE]\r\n\r\n')
        self.assertEqual(self.chat()['choices'][0]['message']['content'], '答')
        self.only(MESSAGES, MESSAGE_REPLY)
        self.check(self.chat(dict(PAYLOAD, stream=True)))

    def test_messages_stream_merges_start_and_delta(self):
        self.only(MESSAGES, event('message_start', message=dict(role='assistant', usage=dict(input_tokens=9)))
                  + event('ping') + event('content_block_start', content_block=dict(type='thinking', thinking=''))
                  + event('content_block_delta', delta=dict(type='thinking_delta', thinking=PRIVATE))
                  + event('content_block_stop')
                  + event('content_block_start', content_block=dict(type='text', text='  '))
                  + event('content_block_delta', delta=dict(type='text_delta', text='正常\n'))
                  + event('message_delta', delta=dict(stop_reason='end_turn'), usage=dict(output_tokens=3),
                          first_token_s=.25, timings=TIMINGS) + event('message_stop'))
        self.check(self.chat(dict(PAYLOAD, stream=True)))
        self.assertIs(self.s.payloads[0]['stream'], True)

    def test_responses_stream_deltas_and_completed_do_not_duplicate(self):
        self.only(RESPONSES, event(type='response.reasoning_summary_text.delta', delta=PRIVATE)
                  + event(type='response.output_text.delta', delta=ANSWER)
                  + event(type='response.output_text.done', text=ANSWER)
                  + event(type='response.completed', response=RESPONSE_REPLY))
        self.check(self.chat(dict(PAYLOAD, stream=True)))
        self.assertIs(self.s.payloads[0]['stream'], True)
        self.only(RESPONSES, event(type='response.reasoning_text.delta', delta=PRIVATE)
                  + event(type='response.output_text.delta', delta=ANSWER)
                  + event(type='response.completed', response=dict(RESPONSE_REPLY, output=[])))
        self.check(self.chat())  # Some servers stream even when stream=false.

    def test_responses_stream_truncated_and_usage_details(self):
        data = dict(usage=dict(input_tokens=9, output_tokens=3, output_tokens_details={'reasoning_tokens': 1}),
                    timings=TIMINGS, first_token_s=.25, incomplete_details={'reason': 'max_output_tokens'})
        self.only(RESPONSES, event('response.reasoning_text.delta', delta=PRIVATE)
                  + event('response.output_text.delta', delta=ANSWER) + event('response.incomplete', response=data))
        result = self.chat(dict(PAYLOAD, stream=True))
        self.check(result, 'length')
        self.assertEqual(result['usage']['completion_tokens_details']['reasoning_tokens'], 1)

    def test_unrelated_blocks_and_invalid_counts_are_not_answer_text(self):
        self.only(RESPONSES, dict(RESPONSE_REPLY, output=[
            dict(type='message', role='user', content=[dict(type='output_text', text=PRIVATE)]),
            dict(type='function_call_output', output=PRIVATE),
            dict(type='message', role='assistant', content=[dict(type='tool_result', text=PRIVATE),
                                                           dict(type='output_text', text=ANSWER)])],
            usage=dict(input_tokens=True, output_tokens=PRIVATE, total_tokens=-1)))
        result = self.chat()
        self.assertEqual(result['choices'][0]['message']['content'], ANSWER)
        self.assertEqual(result['usage'], {})
        self.assertNotIn(PRIVATE, json.dumps(result))

    def test_other_model_cannot_set_dialect(self):
        self.s.state.update(model='other', dialects=[RESPONSES])
        self.s.routes = {MESSAGES: (200, MESSAGE_REPLY)}
        self.check(self.chat())
        self.assertEqual(self.s.paths, [CHAT, MESSAGES])

    def test_undeclared_fallback_and_no_payload_mutation(self):
        self.s.routes = {CHAT: (404, {}), MESSAGES: (405, {}), RESPONSES: (200, RESPONSE_REPLY)}
        before = json.dumps(PAYLOAD)
        self.check(self.chat())
        self.assertEqual(self.s.paths, [CHAT, MESSAGES, RESPONSES])
        self.assertEqual([item['model'] for item in self.s.payloads], [MODEL] * 3)
        self.assertEqual(json.dumps(PAYLOAD), before)
        self.assertEqual(self.s.reads.count('/v1/models'), 3)

    def test_prefer_declared_whitelisted_paths_once_then_stop(self):
        self.s.state['dialects'] = ['/forbidden', MESSAGES, MESSAGES, RESPONSES, None]
        with self.assertRaises(HTTPError) as error:
            self.chat()
        self.assertEqual(error.exception.code, 404)
        self.assertEqual(self.s.paths, [MESSAGES, RESPONSES, CHAT])
        self.assertNotIn(PRIVATE, str(error.exception))

    def test_no_retry_or_server_detail_on_other_errors(self):
        for code in (302, 400, 401, 403, 408, 409, 422, 429, 500, 503):
            with self.subTest(code=code):
                self.s.paths.clear()
                self.s.routes = {CHAT: (code, {'error': PRIVATE}), MESSAGES: (200, MESSAGE_REPLY)}
                with self.assertRaises(HTTPError) as error:
                    self.chat()
                self.assertEqual(error.exception.code, code)
                self.assertEqual(self.s.paths, [CHAT])
                self.assertNotIn('/forbidden', self.s.reads)
                self.assertNotIn(PRIVATE, str(error.exception))
        self.s.routes[CHAT] = 503, {'error': 'out of memory ' + PRIVATE}
        with self.assertRaisesRegex(ValueError, engine.VRAM_HINT):
            self.chat()
        self.assertFalse(self.manager.log)

    def test_shared_timeout_budget_and_no_post_after_expiry(self):
        clock = Mock()
        clock.monotonic.return_value = 0
        self.enterContext(patch.object(engine, 'time', clock))
        self.s.after_post = lambda: setattr(clock.monotonic, 'return_value', clock.monotonic() + 2)
        with patch.object(engine, 'http_json', wraps=engine.http_json) as request, self.assertRaises(TimeoutError):
            self.chat()
        self.assertEqual(self.s.paths, [CHAT, MESSAGES])
        self.assertEqual(self.s.reads.count('/health'), 2)
        self.assertEqual([c.kwargs['timeout_post'] for c in request.call_args_list if 'payload' in c.kwargs], [3, 1])

    def test_no_retry_on_timeout_or_broken_http_response(self):
        original = engine._local_http.open
        posts = []

        def request(req, **kwargs):
            if getattr(req, 'data', None) is not None:
                posts.append(req.selector)
                raise failure
            return original(req, **kwargs)

        for failure in (TimeoutError(), http.client.BadStatusLine(PRIVATE)):
            with self.subTest(failure=type(failure).__name__), patch.object(engine._local_http, 'open', request):
                data = self.manager.test_request(self.settings, expected=MODEL, instance=self.instance)
                self.assertFalse(data['ok'])
                self.assertNotIn(PRIVATE, str(data))
                self.assertEqual(posts, [CHAT])
                posts.clear()

    def test_size_limit_applies_to_json_and_sse(self):
        with patch.object(engine, '_CHAT_LIMIT', 80):
            for body in (CHAT_REPLY, event(choices=[dict(delta=dict(content='a' * 100))]) + 'data: [DONE]\n\n'):
                self.only(CHAT, body)
                with self.assertRaises(ValueError):
                    self.chat()
        self.assertEqual(self.s.paths, [CHAT, CHAT])

    def test_refuses_bad_input_before_post(self):
        for patch_data in (dict(messages=[]), dict(messages='bad'), dict(messages=[None]),
                           dict(messages=[SYSTEM]), dict(messages=[dict(role='tool', content='hidden')]),
                           dict(messages=[dict(role='user', content=42)]), dict(max_tokens=-1),
                           dict(max_tokens=True), dict(stream='false'), dict(temperature=float('nan')),
                           dict(temperature=3), dict(top_p=-1), dict(reasoning_effort='unsupported')):
            with self.subTest(field=next(iter(patch_data))), self.assertRaises(ValueError):
                self.chat(dict(PAYLOAD, **patch_data))
        self.assertFalse(self.s.paths)

    def test_invalid_responses_and_interrupted_streams_never_retry(self):
        for path, reply in [(CHAT, b'not json'), (CHAT, []), (CHAT, {'choices': []}),
                            (CHAT, dict(error=dict(message=PRIVATE))),
                            (CHAT, event(choices=[dict(delta=dict(content='partial'))])),
                            (CHAT, dict(choices=[dict(message=dict(role='tool', content=PRIVATE))])),
                            (MESSAGES, {'content': 'invalid'}), (MESSAGES, dict(type='error', error=PRIVATE)),
                            (MESSAGES, dict(type='tool_result', content=[dict(type='text', text=PRIVATE)])),
                            (MESSAGES, event('error', error={'message': PRIVATE})),
                            (MESSAGES, event('content_block_delta', delta=dict(type='text_delta', text='partial'))),
                            (RESPONSES, dict(status='failed', error={'message': PRIVATE})),
                            (RESPONSES, dict(status='in_progress', output_text='partial')),
                            (RESPONSES, event(type='response.output_text.delta', delta='partial')),
                            (RESPONSES, dict(output=[{'type': 'function_call', 'text': PRIVATE}])),
                            (RESPONSES, event(type='response.failed', response={'error': PRIVATE})),
                            (RESPONSES, 'event: response.completed\ndata: broken\n\n')]:
            with self.subTest(path=path):
                self.s.paths.clear()
                self.only(path, reply)
                data = self.manager.test_request(self.settings, expected=MODEL, instance=self.instance)
                self.assertFalse(data['ok'])
                self.assertNotIn(PRIVATE, str(data))
                self.assertEqual(self.s.paths, [path])

    def test_no_unverified_listener_even_without_explicit_instance(self):
        self.lookup.return_value = None
        self.enterContext(patch.object(engine, 'port_free', return_value=False))
        self.only(CHAT, CHAT_REPLY)
        with self.assertRaisesRegex(ValueError, '实例'):
            self.manager.chat(self.settings, PAYLOAD, 3)
        self.assertFalse(self.s.paths)

    def test_no_post_to_another_origin_or_an_untrusted_route(self):
        self.only(CHAT, CHAT_REPLY)
        state = self.manager.status(self.settings)
        with patch.object(engine._local_http, 'open') as send:
            for url in (listeners.url(1) + CHAT, listeners.url(self.s.server_port) + '/forbidden'):
                with self.assertRaises(ValueError):
                    engine.http_json(url, payload=PAYLOAD, chat=state)
            send.assert_not_called()

    def test_changed_port_stops_before_reprobing(self):
        # Guard the fixture itself against any attempt to probe the replacement port.
        initial = self.manager.endpoint(self.settings, target=MODEL, target_instance=self.instance)
        self.s.after_post = lambda: self.settings.update(port=1)
        with patch.object(self.manager, 'endpoint', side_effect=[initial, AssertionError('reprobe')]) as lookup:
            with self.assertRaisesRegex(ValueError, '实例'):
                self.chat()
            self.assertEqual(lookup.call_count, 1)
        self.assertEqual(self.s.paths, [CHAT])

    def test_fallback_rechecks_listener_and_load_permission(self):
        self.s.routes = {MESSAGES: (200, MESSAGE_REPLY)}
        for change in ('listener', 'model', 'paused', 'unloaded', 'effort'):
            def update():
                if change == 'listener':
                    self.lookup.return_value = listeners.Listener(self.s.server_port, '127.0.0.1', 101, 2.)
                elif change == 'model':
                    self.s.models[0]['id'] = 'other'
                elif change == 'effort':
                    self.s.models[0]['reasoning'] = {'supported_efforts': ['none']}
                else:
                    self.s.state.update(paused=change == 'paused', loaded=False)
            with self.subTest(change=change):
                self.s.paths.clear()
                self.lookup.return_value = self.listener
                self.s.models[0].update(id=MODEL, reasoning={'supported_efforts': ['high']})
                self.s.state.update(paused=False, loaded=True)
                self.s.after_post = update
                with self.assertRaises(ValueError):
                    self.chat()
                self.assertEqual(self.s.paths, [CHAT])

    def managed(self):
        m = self.manager
        m.proc = Mock(pid=self.listener.pid)
        m.proc.poll.return_value = None
        m.port, m.model_name, m.phase, m._instance = self.s.server_port, MODEL, 'loaded', 'managed'
        self.instance = m._instance

    def test_managed_stop_during_fallback(self):
        self.managed()
        self.s.after_post = lambda: setattr(self.manager, 'phase', 'stopping')
        with self.assertRaises(ValueError):
            self.chat()
        self.assertEqual(self.s.paths, [CHAT])

    def test_managed_self_test_falls_back_with_confirmed_load_only(self):
        self.managed()
        self.s.state.update(loaded=False, auto_load=True)
        self.s.routes = {MESSAGES: (200, MESSAGE_REPLY)}
        with self.assertRaisesRegex(ValueError, '确认本次加载'):
            self.chat()
        self.assertFalse(self.s.paths)
        result = self.manager.test_request(self.settings, expected=MODEL, instance=self.instance, allow_load=True)
        self.assertTrue(result['ok'])
        self.assertEqual(self.s.paths, [CHAT, MESSAGES])
        self.assertEqual(result['text'], '正常')

    def test_managed_listener_changed_before_first_send(self):
        self.managed()
        self.lookup.side_effect = [self.listener, listeners.Listener(self.s.server_port, '127.0.0.1', 102, 2.)]
        with self.assertRaisesRegex(ValueError, '实例'):
            self.chat()
        self.assertFalse(self.s.paths)


if __name__ == '__main__':
    unittest.main()
