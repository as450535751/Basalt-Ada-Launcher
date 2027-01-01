"""Filter sensitive lines before display, buffering, truncation or persistence."""
import re
import unicodedata

HIDDEN = "〔已隐藏〕"
_CREDENTIAL = re.compile(
    r"auth|bearer|basic\s|cookie|session.?id|credentials?|signature|secret|password|passphrase|passwd|"
    r"private.?key|access.?key|api.?key|headers?|x[-_]amz|oauth|jwt|"
    r"口令|密码|密钥|秘钥|私钥|令牌|凭据|签名|认证|鉴权|授权|登录|验证码|账号|"
    r"\b(?:x-[a-z0-9_-]+|passcode|pass|pwd|pin|sig|sid|key)\s*[:=]|"
    r"(?<![a-z])(?:sk|pk|ghp|glpat|gho|ghs|hf|xox[baprs])[_-]|"
    r"(?:access|auth|refresh|web|id|user)[-_ ]?token|\btoken\b\s*[:=]|"
    r"\?[^\s]+|%3[fFdD]|://[^/\s]+@|[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ud800-\udfff]",
    re.I,
)
_BODY = re.compile(
    r"\[server\]\s+req\s|(?:^|\s)req (?:openai|anthropic|responses):|"
    r"\b(?:prompt|completion|tool_result|tool_output|request_body|response_body|last)\s*[:=]|"
    r"""["'](?:messages|input|content|arguments|tool_calls|reasoning|output|choices|tool_result)["']\s*:""",
    re.I,
)


def sensitive(value, key):
    clean = unicodedata.normalize("NFKC", value)
    return (key and (key in value or key in clean)) or _CREDENTIAL.search(clean)


def console_line(value, key=""):
    if sensitive(value, key) or _BODY.search(value):
        return HIDDEN
    return value
