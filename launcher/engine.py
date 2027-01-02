"""Basalt 启动器：引擎进程管理、配置生成、日志、状态查询。"""
from __future__ import annotations

import json
import http.client
import os
import re
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path
from typing import NamedTuple

from . import settings as cfg
from .privacy import console_line
from . import engine_runtime, gpu_policy, launch_config, listeners, model_presets, profiles, pyenv, service
from .timings import count, request_timings

IS_WINDOWS = os.name == "nt"
CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0
STOP_CONFLICT = (False, "当前引擎实例已变化，未执行停止，请刷新后再确认")
VRAM_HINT = "显存余量不足，请先释放显存或降低最大上下文，再重新加载模型"
_SENSITIVE_LINE = re.compile(
    r"\b(?:authorization|(?:set-)?cookie|(?:x-)?api[-_ ]?key|(?:access[-_])?token|password|secret)"
    r"\b[\"']?\s*(?:[:=]|\s)|\bbearer\s+\S+|\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b", re.I)


def _display_line(text: str, key: str = "") -> str:
    """常见认证参数整行隐藏；原始外部日志不落盘。"""
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    if _SENSITIVE_LINE.search(text):
        return "（已隐藏敏感日志行）"
    return console_line(text, key)[:4096]


def _vram_shortage(message) -> bool:
    text = str(message).lower()
    return "out of memory" in text or ("vram" in text and "need" in text and "available" in text)


class _LocalOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_local_http = urllib.request.build_opener(urllib.request.ProxyHandler({}), _LocalOnly)
_CHAT, _MESSAGES, _RESPONSES = _DIALECTS = ("/v1/chat/completions", "/v1/messages", "/v1/responses")
_CHAT_LIMIT = 16 << 20
_BAD_REPLY = "引擎未返回有效的对话内容，请检查服务状态和接口版本"


class _ChatTargetChanged(ValueError):
    def __init__(self):
        super().__init__("服务实例已变化，请确认当前地址后重试")


def http_json(url: str, key: str = "", timeout: float = 2.0, payload=None, timeout_post: float = 120.0,
              *, chat=None):
    data = None
    headers = {"Accept": "application/json"}
    if chat is not None:
        # 最后在发送边界校验来源，包括未显式指定实例的本机自测。服务声明不能提供 URL。
        path = urllib.parse.urlsplit(url).path
        if (not chat["instance_verified"] or not (chat["owned"] or chat["external"] and chat["listener_pid"])
                or path not in _DIALECTS or url != listeners.url(chat["port"]) + path):
            raise _ChatTargetChanged
        if path == _MESSAGES:
            headers["anthropic-version"] = "2023-06-01"
        if payload.get("stream"):
            headers["Accept"] = "text/event-stream"
        deadline = time.monotonic() + timeout_post
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if key:
        headers["Authorization"] = f"Bearer {key}"
        headers["x-api-key"] = key
    req = urllib.request.Request(url, data=data, headers=headers)
    with _local_http.open(req, timeout=timeout if payload is None else timeout_post) as resp:
        if chat is not None:
            if resp.status != 200:
                raise ValueError(_BAD_REPLY)
            if resp.headers.get_content_type() == "text/event-stream":
                return _chat_stream(path, _events(resp, deadline))
            raw = resp.read(_CHAT_LIMIT + 1)
            if time.monotonic() > deadline:
                raise TimeoutError("对话请求超时")
            if len(raw) > _CHAT_LIMIT:
                raise ValueError(_BAD_REPLY)
            return json.loads(raw)
        raw = resp.read(4 * 1024 * 1024) if payload is None else resp.read()
        return json.loads(raw.decode("utf-8", "replace"))


def _chat_payload(path, model, payload):
    """对话页只提交文本历史；不要把工具结果或思考片段改写成用户正文。"""
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ValueError("没有对话内容")
    system, turns = [], []
    for msg in messages:
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), str) or not msg["content"].strip():
            raise ValueError("对话消息必须包含文本")
        role = msg.get("role")
        if role in ("system", "developer") and not turns:
            system.append(msg["content"])
        elif role in ("user", "assistant"):
            turns.append({"role": role, "content": msg["content"]})
        else:
            raise ValueError("不支持的对话角色或系统消息位置")
    if not turns or turns[0]["role"] != "user":
        raise ValueError("缺少用户消息")
    limit, temp, top_p = payload.get("max_tokens", 2048), payload.get("temperature", 1), payload.get("top_p", 1)
    effort = payload.get("reasoning_effort", "")
    if (type(limit) is not int or limit <= 0 or type(temp) not in (int, float) or not 0 <= temp <= 2
            or type(top_p) not in (int, float) or not 0 <= top_p <= 1
            or type(payload.get("stream", False)) is not bool or not isinstance(effort, str)
            or (effort and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,23}", effort))):
        raise ValueError("对话生成参数无效")
    if path == _CHAT:
        body = dict(payload, model=model)
        if body.get("stream"):
            body.setdefault("stream_options", {"include_usage": True})
        return body
    body = {k: payload[k] for k in ("temperature", "stream", "top_p") if k in payload}
    body["model"] = model
    if path == _MESSAGES:
        body.update(messages=turns, max_tokens=limit)
        if system:
            body["system"] = "\n\n".join(system)
        if effort in ("none", "off"):
            body["thinking"] = {"type": "disabled"}
        elif effort:
            body.update(thinking={"type": "adaptive"}, output_config={"effort": effort})
    else:
        body.update(input=turns, max_output_tokens=limit)
        if system:
            body["instructions"] = "\n\n".join(system)
        if effort:
            body["reasoning"] = {"effort": "none" if effort == "off" else effort}
    return body


def _chat_usage(path, raw):
    # Messages 的 input_tokens 不含缓存读写；Responses 的 input_tokens 已含复用部分。
    usage = {}
    for key in ("prompt_tokens", "completion_tokens", "total_tokens", "input_tokens", "output_tokens",
                "cache_creation_input_tokens", "cache_read_input_tokens"):
        if (value := count(raw.get(key))) is not None:
            usage[key] = value
    if "input_tokens" in usage:
        total = usage["input_tokens"]
        if path == _MESSAGES:
            total += usage.get("cache_creation_input_tokens", 0) + usage.get("cache_read_input_tokens", 0)
        usage.setdefault("prompt_tokens", total)
    if "output_tokens" in usage:
        usage.setdefault("completion_tokens", usage["output_tokens"])
    if "prompt_tokens" in usage and "completion_tokens" in usage:
        usage.setdefault("total_tokens", usage["prompt_tokens"] + usage["completion_tokens"])
    for key, alt in (("prompt_tokens_details", "input_tokens_details"),
                     ("completion_tokens_details", "output_tokens_details")):
        details = raw.get(key, raw.get(alt))
        if isinstance(details, dict):
            usage[key] = {k: n for k, v in details.items() if (n := count(v)) is not None}
    if "cache_read_input_tokens" in usage:
        usage.setdefault("prompt_tokens_details", {})["cached_tokens"] = usage["cache_read_input_tokens"]
    return usage


class _ChatReply:
    """聚合同一条响应的正文、思考和计时，供对话与自测共用。"""
    def __init__(self):
        self.text, self.thinking = [], []
        self.usage, self.meta = {}, {}
        self.finish = ""

    def update(self, data):
        if (not isinstance(data, dict) or data.get("error") is not None or data.get("type") == "error"
                or data.get("status") in ("failed", "cancelled", "error")
                or data.get("role") not in (None, "assistant")):
            raise ValueError(_BAD_REPLY)
        if isinstance(data.get("usage"), dict):
            self.usage.update(data["usage"])
        for key in ("model", "id", "request_id", "timings", "first_token_s", "first_token_ms", "ttft_s", "ttft_ms"):
            if key in data:
                self.meta[key] = data[key]

    def part(self, part):
        if not isinstance(part, dict):
            raise ValueError(_BAD_REPLY)
        kind = part.get("type")
        if kind in ("text", "text_delta", "output_text"):
            self.text.append(part["text"])
        elif kind in ("thinking", "thinking_delta"):
            self.thinking.append(part["thinking"])
        elif kind in ("summary_text", "reasoning_text"):
            self.thinking.append(part["text"])

    def choice(self, data, *, stream=False):
        choices = data.get("choices", [])
        if not isinstance(choices, list) or not (stream or choices):
            raise ValueError(_BAD_REPLY)
        for choice in choices:
            if choice.get("index", 0) != 0:
                continue
            msg = (choice.get("delta") or {}) if stream else choice["message"]
            if msg.get("role") not in (None, "assistant") or msg.get("type") not in (None, "message"):
                raise ValueError(_BAD_REPLY)
            content = msg.get("content")
            if isinstance(content, list):
                for part in content:
                    self.part(part)
            elif content is not None:
                self.text.append(content)
            reasoning = msg.get("reasoning_content") or msg.get("reasoning")
            if reasoning:
                self.thinking.append(reasoning)
            self.finish = choice.get("finish_reason") or self.finish
            break

    def message(self, data):
        if (data.get("type") not in (None, "message") or data.get("role") not in (None, "assistant")
                or not isinstance(data.get("content"), list)):
            raise ValueError(_BAD_REPLY)
        for part in data["content"]:
            self.part(part)
        self.finish = data.get("stop_reason")

    def response(self, data):
        # completed 可附完整快照；每个字段只取快照或流增量中的一份。
        if data.get("status") not in (None, "completed", "incomplete"):
            raise ValueError(_BAD_REPLY)
        snapshot = _ChatReply()
        for item in data.get("output", []):
            if item.get("type") == "message" and item.get("role") in (None, "assistant"):
                snapshot.message(item)
            elif item.get("type") == "reasoning":
                for part in item.get("summary") or item.get("content") or []:
                    if part.get("type") in ("summary_text", "reasoning_text"):
                        snapshot.part(part)
        if not snapshot.text and isinstance(data.get("output_text"), str):
            snapshot.text.append(data["output_text"])
        self.text = snapshot.text or self.text
        self.thinking = snapshot.thinking or self.thinking
        if data.get("status") == "incomplete":
            self.finish = (data.get("incomplete_details") or {}).get("reason", "length")
        else:
            self.finish = "stop"

    def result(self, path):
        if (not self.text and not self.thinking) or (self.finish is not None and not isinstance(self.finish, str)):
            raise ValueError(_BAD_REPLY)
        message = {"role": "assistant", "content": "".join(self.text)}
        if self.thinking:
            message["reasoning_content"] = "".join(self.thinking)
        finish = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length",
                  "max_output_tokens": "length", "tool_use": "tool_calls"}.get(self.finish, self.finish)
        choice = {"message": message, "finish_reason": finish or ""}
        return dict(self.meta, choices=[choice], usage=_chat_usage(path, self.usage))


def _events(resp, deadline):
    """UTF-8 SSE：忽略心跳和注释，按空行分隔事件，支持多行 data。"""
    remaining = _CHAT_LIMIT
    name, lines = "", []
    while True:
        raw = resp.readline(remaining + 1)
        if time.monotonic() > deadline:
            raise TimeoutError("对话请求超时")
        remaining -= len(raw)
        if remaining < 0:
            raise ValueError(_BAD_REPLY)
        line = raw.decode("utf-8").rstrip("\r\n")
        if not line:
            if lines:
                yield name, "\n".join(lines)
            if not raw:
                return
            name, lines = "", []
            continue
        field, _, value = line.partition(":")
        if field == "event":
            name = value.strip()
        elif field == "data":
            lines.append(value.removeprefix(" "))


def _chat_stream(path, events):
    reply = _ChatReply()
    for name, raw in events:
        if name == "error":
            raise ValueError(_BAD_REPLY)
        if raw.strip() == "[DONE]":
            break
        data = json.loads(raw)
        reply.update(data)
        kind = data.get("type") or name
        if kind in ("error", "response.failed", "response.cancelled"):
            raise ValueError(_BAD_REPLY)
        if path == _CHAT:
            reply.choice(data, stream=True)
        elif path == _MESSAGES:
            if kind == "message_start":
                message = data["message"]
                reply.update(message)
                if message.get("content"):
                    reply.message(message)
            elif kind == "content_block_start":
                reply.part(data["content_block"])
            elif kind == "content_block_delta":
                reply.part(data["delta"])
            elif kind == "message_delta":
                reply.finish = data["delta"].get("stop_reason")
            elif kind == "message_stop":
                break
        elif kind == "response.output_text.delta":
            reply.text.append(data["delta"])
        elif kind in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
            reply.thinking.append(data["delta"])
        elif kind in ("response.completed", "response.incomplete"):
            response = data["response"]
            reply.update(response)
            if kind == "response.incomplete" and not response.get("status"):
                response = dict(response, status="incomplete")
            reply.response(response)
            break
    else:
        raise ValueError(_BAD_REPLY)  # 连接中断不能把半条回答写入历史。
    return reply


def _chat_result(path, data):
    if isinstance(data, _ChatReply):
        return data.result(path)
    reply = _ChatReply()
    reply.update(data)
    if path == _CHAT:
        reply.choice(data)
    elif path == _MESSAGES:
        reply.message(data)
    else:
        reply.response(data)
    return reply.result(path)


def port_free(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if not IS_WINDOWS:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        else:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


class StopTarget(NamedTuple):
    proc: subprocess.Popen | None
    instance: str


class EngineManager:
    """一个 Basalt 引擎进程的一生。"""
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.lifecycle = threading.RLock()
        self.proc: subprocess.Popen | None = None
        self.phase = "idle"          # idle|starting|ready|loaded|error|stopping|external
        self.model_path = ""
        self.model_name = ""
        self.port = 0
        self.active_config = None
        self.launch_snapshot = None
        self.native_idle = False
        self._run_file = None
        self.host = "127.0.0.1"
        self.api_key = ""
        self.started_at = 0.0
        self.error = ""
        self.log: deque = deque(maxlen=6000)
        self._seq = 0
        self._log_file: Path | None = None
        self._reader: threading.Thread | None = None
        self._samples: deque = deque(maxlen=120)      # (t, decode_tok_s)
        self._instance = ""
        self._last_instance_ns = 0
        self._log_port = 0
        self._panel = None

    # ---------- 日志 ----------
    def _append(self, text: str, kind: str = "out") -> None:
        with self.lock:
            self._seq += 1
            self.log.append({"n": self._seq, "t": time.time(), "text": text, "kind": kind})
        if self._log_file:
            try:
                fresh = not self._log_file.exists()
                with self._log_file.open("a", encoding="utf-8") as fh:
                    if fresh:
                        fh.write("\ufeff")
                    fh.write(text + "\n")
            except OSError:
                pass

    def logs(self, after: int = 0, instance="") -> dict:
        with self.lock:
            reset = (instance and instance != self._instance) or after > self._seq
            if reset:
                after = 0
            lines = [line for line in self.log if line["n"] > after]
            return {"lines": lines[-600:], "next": self._seq, "instance": self._instance,
                    "reset": bool(reset)}

    def console(self, settings, after, instance, *, external=False):
        """外部日志只按本机界面的显式请求读取，不写盘，不混入受管进程缓冲区。"""
        with self.lock:
            if self.running() and instance == self._instance:
                return self.logs(after, instance)
        state = self.status(settings, fresh=True)
        result = dict(lines=[], next=0, instance=state["instance"], reset=True)
        if instance and state["instance"] != instance:
            return result
        if state["log_source"] in ("managed", "failed"):
            return self.logs(after, instance)
        if not external or state["log_source"] != "external":
            return dict(result, note=state["log_note"])
        url = state["panel"]["url"] + "api/logs"
        try:
            for _ in range(2):
                data = http_json(f"{url}?after={after}&limit=600", timeout=1.5)
                last = data["last"]
                if type(last) is not int or last < 0 or not isinstance(data["lines"], list):
                    raise ValueError
                if last < after:
                    after = 0
                    continue
                lines = []
                for row in data["lines"]:
                    if type(row["id"]) is not int or not after < row["id"] <= last or not isinstance(row["msg"], str):
                        raise ValueError
                    level = str(row.get("lvl", "")).lower()
                    kind = {"error": "err", "err": "err", "warning": "warn", "warn": "warn"}.get(level, "out")
                    lines.append(dict(n=row["id"], text=_display_line(row["msg"], settings.get("api_key")), kind=kind))
                current = listeners.lookup(state["port"])
                if not current or current.instance != state["instance"]:
                    return result
                return dict(result, lines=lines[-600:], next=last, reset=after == 0)
        except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
            pass
        return dict(result, note="外部日志接口不可用或需要授权。请在原服务中查看日志。")

    # ---------- 配置 ----------
    @staticmethod
    def config_payload(settings: dict, model_path: str, *, gpus=None) -> dict:
        return launch_config.payload(settings, model_path, gpus=gpus)

    def build_config(self, settings: dict, model_path: str, *, gpus=None) -> Path:
        payload = self.config_payload(settings, model_path, gpus=gpus)
        cfg.RUN_DIR.mkdir(parents=True, exist_ok=True)
        safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in Path(model_path).stem)[:40]
        path = cfg.RUN_DIR / f"{safe or 'model'}.config.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return path

    def command(self, settings: dict, config_path: Path) -> list[str]:
        exe = cfg.engine_bin(settings)
        python = pyenv.effective(settings)
        args = [str(exe), "serve", "--config", str(config_path), "--python", str(python)]
        extra = (settings.get("extra_args") or "").strip()
        args += profiles.extra_tokens(extra)
        if settings.get("lan") and settings.get("api_key"):
            args += ["--api-key", str(settings["api_key"])]
        return args

    @staticmethod
    def _check_config(args, cwd):
        # 只带 serve 的可执行文件、配置路径和 Python，不传附加选项或认证信息。
        command = [args[0], "config", "check", args[3], "--json", "--python", args[5]]
        try:
            result = subprocess.run(command, cwd=cwd, env=engine_runtime.child_env(Path(cwd)),
                                    stdin=subprocess.DEVNULL, capture_output=True,
                                    timeout=30, encoding="utf-8", errors="replace", creationflags=CREATE_NO_WINDOW)
        except subprocess.TimeoutExpired:
            return "config check 超时，取消启动"
        except (OSError, subprocess.SubprocessError):
            return "无法执行 config check，请检查所选引擎及服务端 Python"
        if result.returncode == 2:
            return "config check 不可用，请核对旧版引擎是否支持此命令以及 Python 环境"
        try:
            report = json.loads(result.stdout)
        except (TypeError, ValueError, RecursionError):
            return "config check 未返回有效 JSON，旧版引擎可能不支持此检查"
        if isinstance(report, dict) and "file" in report and report["file"] != args[3]:
            return "config check 返回的文件与待启动配置不一致"
        if (result.returncode != 0 or not isinstance(report, dict)
                or report.get("ok") is not True or report.get("errors") != []):
            # 只给出可确认的字段，避免输出引擎的原始错误、路径或参数值。
            errors = report.get("errors") if isinstance(report, dict) else None
            locations = []
            for error in errors[:8] if isinstance(errors, list) else ():
                field = error.get("path") if isinstance(error, dict) else None
                if isinstance(field, str):
                    key = field.split(".")[-1].removeprefix("--").replace("-", "_")
                    if key in profiles.FIELDS | {"port", "host", "model"}:
                        locations.append(key.replace("_", "-"))
            detail = "（" + "、".join(dict.fromkeys(locations)) + "）" if locations else ""
            return f"config check 未通过{detail}，请核对所选引擎版本和启动配置"
        return ""

    @staticmethod
    def _discard(path):
        if path:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    # ---------- 生命周期 ----------
    def start(self, settings: dict, model_path: str, *, restart=False, confirmed_revision=None,
              instance=None) -> tuple[bool, str]:
        with self.lifecycle:
            try:
                selected = profiles.select(settings, model_path)
                return self._start(selected, model_path, restart, confirmed_revision, instance)
            except (OSError, ValueError) as exc:
                return False, f"启动参数错误：{exc}"

    def _start(self, settings, model_path, restart, confirmed_revision, instance):
        if restart and not self.running():
            return False, "只能重启本启动器启动的引擎，外部服务保持不变"
        if not restart and self.running():
            return False, "引擎已经在运行"
        if restart and instance != self._instance:
            return False, "当前引擎实例已变化，请刷新后再确认重启"
        from . import probe
        devices = probe.gpu_list()
        report = launch_config.review(settings, model_path, gpus=devices)
        if report["errors"] or report["launch_blockers"]:
            return False, "启动参数错误：" + "；".join(report["errors"] + report["launch_blockers"])
        needs_confirmation = restart or report["needs_confirmation"] or confirmed_revision is not None
        if needs_confirmation and confirmed_revision != report["revision"]:
            return False, "请在运行页核对最新的配置差异并确认启动"
        ok, why = cfg.engine_ready(settings)
        if not ok:
            return False, why
        model = Path(model_path)
        if not model.is_file():
            return False, f"模型文件不存在：{model}"
        before = model.stat()

        port = profiles.number(settings.get("port", 8080), "API 端口", 1, 65535)
        panel = profiles.panel_options(settings)
        payload = report["preview"]
        def device_order(rows):
            policy = gpu_policy.resolve(settings, rows, model_path)
            return [(c["logical"], c["index"], c.get("name"), c.get("compute")) for c in policy.cards]
        initial_order = device_order(devices)
        bindings = [(port, payload["server"]["host"], "API")]
        if panel["mode"] == "split":
            bindings.append((panel["port"], panel["host"], "网页控制台"))
        for number, host, name in bindings:
            if not port_free(number, host):
                listener = listeners.lookup(number) if restart else None
                if not (listener and self.proc and listener.belongs_to(self.proc.pid)):
                    return False, f"{name} 端口 {number} 已被占用，请更换端口"
        cfg.RUN_DIR.mkdir(parents=True, exist_ok=True)
        cfg.LOG_DIR.mkdir(parents=True, exist_ok=True)
        content = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        # 同一模型重启也使用独立文件；检查器和 serve 打开同一路径，不重写旧配置。
        with tempfile.NamedTemporaryFile(dir=cfg.RUN_DIR, suffix=".config.json", delete=False) as fh:
            config_path = Path(fh.name)
        try:
            config_path.write_bytes(content)
            args = self.command(settings, config_path)
            cwd = str(cfg.resolve_engine_dir(settings))
            error = engine_runtime.doctor(Path(cwd), args[5])
            if error:
                return False, error
            error = self._check_config(args, cwd)
            if error:
                return False, error
            if config_path.read_bytes() != content:
                return False, "config check 后配置文件已变化，已取消启动"
            if "_local" in settings:
                errors = {}
                key = profiles.identity(model_path)
                now = profiles.discover([{"path": model_path}], errors)
                # Python 的 True 与 1 相等，但 kv-pool 的两种写法含义不同。
                if errors or json.dumps(now.get(key), sort_keys=True) != json.dumps(
                        settings["_local"].get(key), sort_keys=True):
                    return False, "本地部署已变化，请刷新后重新确认"
            if "_settings_stamp" in settings and cfg.settings_stamp() != settings["_settings_stamp"]:
                return False, "检查期间设置已变化，请刷新后重新确认"
            if not model.is_file():
                return False, "检查期间模型文件已移除，请重新选择"
            after = model.stat()
            if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
                return False, "检查期间模型文件已变化，请刷新后重新确认"
            if initial_order != device_order(probe.gpu_list()):
                return False, "检查期间显卡顺序或可见设备已变化，请刷新后重新确认"
            if restart:
                stopped, message = self.stop(settings)
                if not stopped:
                    return False, message
                for number, host, name in bindings:
                    if not port_free(number, host):
                        return False, f"{name} 端口 {number} 尚未释放，请稍后启动"
            return self._spawn(settings, model, payload, port, panel, config_path, args, cwd)
        finally:
            if self._run_file != config_path:
                self._discard(config_path)

    def _spawn(self, settings, model, payload, port, panel, config_path, args, cwd):
        with self.lock:
            # 时钟重复或回拨时，旧请求携带的实例号也不能重新生效。
            self._last_instance_ns = max(time.time_ns(), self._last_instance_ns + 1)
            self._instance = str(self._last_instance_ns)
            self._log_file = cfg.LOG_DIR / f"serve-{time.strftime('%Y%m%d-%H%M%S')}-{self._instance[-9:]}.log"
            self._log_port = port
            self._panel = panel
            self.phase = "starting"
            self.error = ""
            self.model_path = str(model)
            self.active_config = payload
            self.native_idle = any(arg.partition('=')[0].replace('_', '-') in ('--idle-sleep', '--idle-unload')
                                   for arg in args[6:])
            try:
                self.launch_snapshot = model_presets.capture(settings)
            except (ValueError, KeyError, TypeError):
                # Legacy launch data can still run when it cannot form a portable preset.
                self.launch_snapshot = None
            self._run_file = config_path
            self.model_name = payload["models"][0]["alias"]
            self.port = port
            self.host = "0.0.0.0" if settings.get("lan") else "127.0.0.1"
            self.api_key = str(settings.get("api_key") or "") if settings.get("lan") else ""
            self.started_at = time.time()
            self.log.clear()
            self._seq = 0
            self._samples.clear()

        self._append(f"[启动] {self.model_name} · API {port} · {config_path.name}", "cmd")
        try:
            creation = CREATE_NO_WINDOW
            self.proc = subprocess.Popen(
                args,
                cwd=cwd,
                env=engine_runtime.child_env(Path(cwd)),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creation,
            )
        except OSError as exc:
            with self.lock:
                self._clear_active()
                self.phase = "error"
                self.error = f"启动失败：{exc}"
            return False, self.error

        self._reader = threading.Thread(target=self._read_loop, args=(self.proc,), name="basalt-log", daemon=True)
        self._reader.start()
        return True, "已启动，正在加载"

    def _read_loop(self, proc) -> None:
        if not proc or not proc.stdout:
            return
        for raw in proc.stdout:
            for line in raw.replace("\r", "\n").split("\n"):
                line = line.rstrip()
                if not line:
                    continue
                with self.lock:
                    if self.proc is proc and self.phase != "stopping":
                        self._ingest(line)
        code = proc.wait()
        with self.lock:
            if self.proc is proc and self.phase != "stopping":
                self.proc = None
                self._clear_active()
                if self.phase not in ("error", "idle"):
                    self.phase = "error" if code else "idle"
                if code:
                    self.error = f"引擎退出，代码 {code}"
                self._append(f"[退出] 引擎进程结束，代码 {code}", "err" if code else "info")

    def _ingest(self, line: str) -> None:
        level = re.match(r"\[server\] (error|warning)\b", line, re.I)
        line = _display_line(line, self.api_key)
        if level and not line.lower().startswith("[server]"):
            line = f"[server] {level[1].lower()}: {line}"
        kind = "out"
        low = line.lower()
        if "[server] error" in low or "fatal" in low or "traceback" in low:
            kind = "err"
        elif "[server] warning" in low:
            kind = "warn"
        elif "loaded" in low or "ready" in low:
            kind = "ok"
        self._append(line, kind)

        with self.lock:
            if "[server] ready" in low:
                if self.phase in ("starting", "idle"):
                    self.phase = "ready"
            if "weights" in low and "loaded" in low:
                self.phase = "loaded"
            if "[server] error" in low:
                self.phase = "error"
                self.error = line.split("error:", 1)[-1].strip()
            if "[server] stopped" in low:
                if self.phase not in ("error",):
                    self.phase = "idle"
            # 只采样解码行，例如 "live | s1 tg=50/400 76.4t/s"。读入也会有 t/s。
            if "live" in low and "tg=" in low:
                sample = re.search(r"\btg=[1-9]\d*(?:/\d+)?\s+(\d+(?:\.\d+)?)t/s\s*$", low)
                if sample and 0 < (speed := float(sample[1])) < float("inf"):
                    self._samples.append((time.time(), speed))

    def _clear_active(self):
        self.port = 0
        self.model_name = self.model_path = self.api_key = ""
        self.active_config = None
        self.launch_snapshot = None
        self.native_idle = False
        self._discard(self._run_file)
        self._run_file = None
        self.started_at = 0.0
        self._panel = None
        self._samples.clear()

    def stop_target(self) -> StopTarget:
        # 在任何等待前保留进程对象。切换期间读到旧对象或空值，锁内复核时均不能指向新进程。
        return StopTarget(self.proc, self._instance)

    def stop(self, settings: dict | None = None, wait: float = 20.0, *,
             target: StopTarget | None = None) -> tuple[bool, str]:
        if target is None:
            target = self.stop_target()
        with self.lifecycle:
            return self._stop(wait, target)

    def _stop(self, wait: float, target: StopTarget) -> tuple[bool, str]:
        with self.lock:
            proc = self.proc
            if proc is not None and (proc is not target.proc or self._instance != target.instance):
                return STOP_CONFLICT
            if not proc or proc.poll() is not None:
                return False, "没有本启动器启动的引擎，外部服务保持不变"
            self.phase = "stopping"
            pid = proc.pid
        self._append(f"[停止] 结束进程树 pid={pid}", "info")
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, creationflags=CREATE_NO_WINDOW, timeout=15)
        except Exception as exc:      # noqa: BLE001
            self.phase = "error"
            return False, f"结束进程失败：{exc}"
        deadline = time.time() + wait
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            time.sleep(0.2)
        with self.lock:
            if proc.poll() is None:
                self.phase = "error"
                return False, "进程没有退出"
            self.proc = None
            self.phase = "idle"
            self.error = ""
            self._clear_active()
        return True, "已停止"

    # ---------- 状态 ----------
    def running(self) -> bool:
        proc = self.proc
        return bool(proc and proc.poll() is None)

    def status(self, settings: dict, *, fresh=False, target="", target_instance="") -> dict:
        """每次读取实际监听，不沿用上一个实例的成功探测。"""
        with self.lock:
            before = self.proc, self._instance, self.running(), self.phase == "stopping"
        result = self._snapshot(settings, target, target_instance)
        with self.lock:
            changed = before != (self.proc, self._instance, self.running(), self.phase == "stopping")
        return self._snapshot(settings, target, target_instance) if changed else result

    def _snapshot(self, settings, target="", target_instance=""):
        with self.lock:
            owned = self.running()
            proc = self.proc
            port = self.port if owned else int(settings.get("port") or cfg.DEFAULTS["port"])
            key = self.api_key if owned else str(settings.get("api_key") or "")
            failed = not owned and self.phase == "error" and self._log_port == port
            panel = self._panel if owned else None
            info = {
                "phase": "starting" if owned else ("error" if failed else "idle"),
                "running": owned, "external": False, "owned": owned,
                "pid": proc.pid if owned and proc else None,
                "model": self.model_name if owned else "",
                "model_path": self.model_path if owned else "",
                "port": port, "host": "", "lan": False, "online": False, "loaded": False,
                "loading": False, "api_url": "", "listener_pid": None,
                "instance": self._instance if owned or failed else f"idle:{port}",
                "panel": listeners.unavailable("等待确认 Basalt API"),
                "log_source": "managed" if owned else ("failed" if failed else "none"),
                "log_note": "本次进程输出" if owned else ("上次启动失败" if failed else "当前没有可读取的服务日志"),
                "started_at": self.started_at if owned else 0,
                "uptime": time.time() - self.started_at if owned and self.started_at else 0,
                "error": self.error if failed else "", "key_changed": owned and key != (settings.get("api_key") or ""),
                "active_config": self.active_config if owned else None,
                "samples": [{"t": t, "v": v} for t, v in self._samples] if owned else [],
            }
            if owned and self.phase == "stopping":
                return dict(info, phase="stopping")
            if owned and self.phase == "error":
                info.update(phase="error", error=self.error)
        if not owned and profiles.unresolved_port(settings):
            return dict(info, phase="conflict", error="部署端口未确认，未连接默认端口。请核对运行页或手动指定 API 端口。")
        listener = listeners.lookup(port)
        if listener:
            info.update(host=listener.host, listener_pid=listener.pid)
            if owned and proc and not listener.belongs_to(proc.pid):
                return dict(info, phase="error", error="API 端口由其他进程监听，未连接")
        elif port_free(port, listeners.ANY if not owned and settings.get("lan") else listeners.LOCAL):
            return info
        instance = info["instance"] if owned else listener.instance if listener else f"external:{port}"
        health = self._health(port)
        if not health:
            # 探测失败不等于进程退出。保留观察到的进程标识供页面识别换实例，
            # 但不授予在线状态、请求目标或服务管理权限。
            info.update(instance=instance, instance_verified=False)
            if owned:
                if info["uptime"] > 30:
                    info.update(phase="error", error="进程仍在运行，未确认 API 可用")
                return info
            return dict(info, phase="conflict", error="端口已占用或不可用，未确认是 Basalt",
                        log_source="none", log_note="未连接 Basalt，不读取日志")
        selected = info["model"] if owned else profiles.select(settings, deployed=True)["alias"]
        choice = service.model_id(target) if not target_instance or instance == target_instance else ""
        result = self._service(port, key, health, selected, choice)
        if result.get("wrong_port"):
            return dict(info, phase="conflict", error="此端口不提供推理 API，请检查是否填入了独立网页端口",
                        log_source="managed" if owned else "none")
        if not owned:
            info.update(external=True, running=True, phase="external",
                        instance=instance,
                        log_source="none", log_note="外部服务无已确认的日志接口，请在原程序查看")
        live = result.pop("_live")
        sample_model = info["model"]
        info.update(result)
        info["instance_verified"] = owned or listener is not None
        info["loaded"] = live.get("loaded") is True
        if not info["loaded"] or info["loading"] or info["model"] != sample_model:
            info["samples"] = []
        if info["online"]:
            info["api_url"] = listeners.url(port) + "/v1"
        if not owned:
            info["model_path"] = profiles.external_model(settings, info["model"]) if info["model"] else ""
        if owned and not info["model"]:
            info["model"] = selected
        if info["model_state"] == "failed" and not info["error"]:
            info["error"] = (VRAM_HINT if info["target_model"] in info["vram_failed"]
                             else "所选模型加载失败，请检查服务日志")
        if not info["online"] or info["error"]:
            info["request_model"] = ""
        if owned:
            info["phase"] = ("error" if info["error"] else "starting" if info["loading"] or not info["online"]
                             else "loaded" if info["loaded"] else "ready")
        elif not info["online"]:
            info["phase"] = "error" if info["error"] else "starting"
        if info["online"]:
            info["panel"] = listeners.panel(listener, panel, _local_http, self._health)
            if not owned and info["panel"]["available"]:
                info.update(log_source="external", log_note="外部 Basalt · 只读日志")
        if live:
            machine = live.get("machine") or {}
            timings = live.get("last_timings") or {}
            if (not info["loaded"] or info["loading"]
                    or timings.get("model", live.get("model")) != live.get("model")):
                timings = {}
            gpu = machine.get("gpu") or {}
            ram = machine.get("ram") or {}
            info["live"] = {
                "loaded": live.get("loaded"),
                "model": live.get("model"),
                "state": live.get("state") if isinstance(live.get("state"), str) else "",
                "uptime_s": live.get("uptime_s"),
                "gpu": gpu,
                "ram": ram,
                "context": live.get("context") or {},
                "concurrency": live.get("concurrency") or {},
                "vision": live.get("vision") or {},
                "last": request_timings(timings, origin="last_timings"),
                "dialects": live.get("dialects") or [],
            }
        info["lan"] = info["online"] and info["host"] == listeners.ANY
        if info["lan"]:
            info["lan_urls"] = [f"http://{ip}:{port}/v1" for ip in cfg.local_ipv4()]
        return info

    @staticmethod
    def _health(port):
        try:
            try:
                health = http_json(listeners.url(port) + "/health", timeout=.8)
            except urllib.error.HTTPError as exc:
                with exc:
                    if exc.code != 503:
                        return None
                    health = json.loads(exc.read(65536))
            return health if str(health.get("service")).lower() == "basalt" else None
        except (OSError, ValueError, AttributeError, http.client.HTTPException):
            return None

    @staticmethod
    def _service(port, key, health, selected="", target=""):
        base = listeners.url(port)
        rows = []
        online = False
        error = ""
        try:
            payload = http_json(base + "/v1/models", key, timeout=1.5)
            if not isinstance(payload.get("data"), list):
                raise ValueError
            rows = [r for r in payload["data"] if isinstance(r, dict) and service.model_id(r.get("id"))]
            online = health.get("status") != "starting" or bool(health.get("model"))
            if health.get("status") in ("failed", "error") and not health.get("model"):
                online, error = False, "Basalt 服务报告错误，请检查服务日志"
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code == 404:
                return {"wrong_port": True}
            error = ("API 需要有效的访问凭据" if exc.code in (401, 403) else
                     "" if exc.code == 503 else f"模型接口返回 {exc.code}")
        except (OSError, ValueError, TypeError, AttributeError, http.client.HTTPException):
            error = "未能读取 Basalt 模型接口"
        result = service.snapshot(health, rows if online else [], {}, selected, target)
        # 即使空载也要核对外部休眠。旧版无模型名的空健康页仅在显式请求时再探测。
        inspect = (health.get("model") or health.get("status") or result["loaded_models"] or target
                   or any(m["state"] == "asleep" for m in result["model_states"]))
        # 全局切换期间状态页可能仍是旧模型；不影响其他明确仍驻留的目标。
        if online and inspect and not (health.get("swap") and not result["loaded_models"]):
            name = result["target_model"]
            query = ""
            if len(rows) > 1 and name in result["loaded_models"] and name != health.get("model"):
                query = "?" + urllib.parse.urlencode({"model": name})
            try:
                data = http_json(base + "/v1/status" + query, key, timeout=1)
                result = service.snapshot(health, rows, data, selected, target)
            except urllib.error.HTTPError as exc:
                exc.close()
            except (OSError, ValueError, AttributeError, http.client.HTTPException):
                pass
        failed = set(result["failed"])
        return dict(result, online=online, error=error,
                    vram_failed=[r["id"] for r in rows if r["id"] in failed and _vram_shortage(r.get("status"))])

    def endpoint(self, settings: dict, *, fresh=False, target="", target_instance=""):
        state = self.status(settings, fresh=fresh, target=target, target_instance=target_instance)
        if not state["online"]:
            raise ValueError(state["error"] or "所选 API 端口没有就绪的 Basalt 服务")
        key = self.api_key if state["owned"] else str(settings.get("api_key") or "")
        return listeners.url(state["port"]), key, state

    def _check_chat_target(self, settings, state, key, instance):
        if instance and (state["instance"] != instance or not state["instance_verified"]):
            raise _ChatTargetChanged
        if state["listener_pid"]:
            listener = listeners.lookup(state["port"])
            if (not listener or listener.port != state["port"] or listener.pid != state["listener_pid"]
                    or state["external"] and listener.instance != state["instance"]):
                raise _ChatTargetChanged
        if state["owned"]:
            with self.lock:
                if (not self.running() or self._instance != state["instance"] or self.phase == "stopping"
                        or self.port != state["port"] or self.api_key != key):
                    raise _ChatTargetChanged
        elif (self.running() or state["port"] != int(settings.get("port") or cfg.DEFAULTS["port"])
              or key != str(settings.get("api_key") or "")):
            raise _ChatTargetChanged

    @staticmethod
    def _chat_model(state, expected, allow_load, payload):
        if state.get("external_sleep") or state.get("paused"):
            raise ValueError("服务已显式休眠或暂停，请在原服务中恢复")
        model = state.get("request_model")
        if not model:
            raise ValueError(state.get("error") or "暂无可用模型，请选择服务已声明的模型或等待加载完成")
        if expected and expected != model:
            raise ValueError("服务模型已变化，请确认当前模型后重试")
        if not state["loaded"] and allow_load is not True:
            raise ValueError("模型尚未加载，请刷新并确认本次加载")
        efforts = state["capabilities"]["efforts"]
        if efforts is not None and "reasoning_effort" in payload and payload["reasoning_effort"] not in efforts:
            raise ValueError("所选模型不支持此思考档位，请刷新后重试")
        return model

    def chat(self, settings: dict, payload: dict, timeout: float, expected="", instance="", *, allow_load=False):
        if (not isinstance(payload, dict) or type(timeout) not in (int, float)
                or not 0 < timeout <= threading.TIMEOUT_MAX):
            raise ValueError("对话请求参数无效")
        base, key, state = self.endpoint(settings, fresh=True, target=expected, target_instance=instance)
        self._check_chat_target(settings, state, key, instance)
        model = self._chat_model(state, expected, allow_load, payload)
        instance = state["instance"]
        declared = (state.get("live") or {}).get("dialects")
        # 只调整固定路径的优先级；旧服务未声明时保持 Chat Completions 优先。
        paths = sorted(_DIALECTS, key=lambda path: path not in declared) if isinstance(declared, list) else _DIALECTS
        deadline = time.monotonic() + timeout
        for index, path in enumerate(paths):
            if index:
                # 404/405 后可能已换进程、暂停或卸载。复查原目标，不随服务默认模型变化。
                if time.monotonic() >= deadline:
                    raise TimeoutError("对话请求超时")
                self._check_chat_target(settings, state, key, instance)
                origin, access, current = self.endpoint(settings, fresh=True, target=model, target_instance=instance)
                if (origin != base or access != key or current["owned"] != state["owned"]
                        or current["listener_pid"] != state["listener_pid"]):
                    raise _ChatTargetChanged
                self._check_chat_target(settings, current, key, instance)
                self._chat_model(current, model, allow_load, payload)
                state = current
            body = _chat_payload(path, model, payload)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("对话请求超时")
            try:
                data = http_json(base + path, key, timeout_post=remaining, payload=body, chat=state)
                return _chat_result(path, data)
            except urllib.error.HTTPError as exc:
                with exc:
                    if exc.code in (404, 405) and index + 1 < len(paths):
                        continue
                    if exc.code == 503 and _vram_shortage(exc.read(65536)):
                        raise ValueError(VRAM_HINT) from None
                    # 保留上层鉴权等分支所需的状态码，不透传服务端原因、头或响应体。
                    reason = http.client.responses.get(exc.code, "HTTP error")
                    raise urllib.error.HTTPError(base + path, exc.code, reason, {}, None) from None
            except _ChatTargetChanged:
                raise
            except (ValueError, KeyError, TypeError, AttributeError, RecursionError, http.client.HTTPException):
                raise ValueError(_BAD_REPLY) from None

    def test_request(self, settings: dict, prompt: str = "只回复两个字：正常", max_tokens: int = 96,
                     *, expected="", instance="", allow_load=False) -> dict:
        t0 = time.time()
        try:
            data = self.chat(settings, {
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": max_tokens, "temperature": 0.2,
            }, 300, expected, instance, allow_load=allow_load)
        except Exception as exc:      # noqa: BLE001
            return {"ok": False, "error": str(exc), "seconds": time.time() - t0}
        dt = time.time() - t0
        choice = (data.get("choices") or [{}])[0]
        text = (choice.get("message") or {}).get("content") or ""
        usage = data.get("usage") or {}
        return {
            "ok": True,
            "seconds": round(dt, 2),
            "text": text.strip()[:200],
            "prompt_tokens": usage.get("prompt_tokens", 0),
            "completion_tokens": usage.get("completion_tokens", 0),
            "tps": round((usage.get("completion_tokens") or 0) / dt, 1) if dt else 0,
            "finish": choice.get("finish_reason", ""),
        }


manager = EngineManager()
