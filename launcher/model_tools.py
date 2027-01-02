"""Local-only HTTP boundary for model presets and idle controls."""
from . import activity, model_idle, model_presets, settings as cfg


def handle(handler, path, machine_info, body=None):
    if not activity.local_view(handler):
        return handler._err("请在本机启动器中操作", 403)
    try:
        if body is None:
            result = model_presets.snapshot(cfg.load(), machine_info()["gpus"])
        else:
            if (handler.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json" or
                    not handler.headers.get("Origin")):
                return handler._err("请使用本机同源页面提交 JSON", 403)
            if not isinstance(body, dict) or not body:
                return handler._err("请求内容无效")
            prefix, action = path.rsplit("/", 1)
            if prefix == "/api/model-idle":
                result = {"idle": model_idle.controller.command(action, body)}
            elif prefix == "/api/model-presets":
                result = model_presets.change(action, body, machine_info()["gpus"])
            else:
                return handler._err("未知操作", 404)
    except (model_idle.Refused, model_presets.Changed) as exc:
        return handler._err(str(exc), 409)
    except (UnicodeError, TypeError, RecursionError):
        return handler._err("请求内容无效")
    except ValueError as exc:
        return handler._err(str(exc))
    except OSError:
        return handler._err("无法读写本机配置，请检查文件与目录权限", 500)
    return handler._json({"ok": True, **result})
