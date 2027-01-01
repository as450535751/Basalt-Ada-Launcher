"""One request at a time: chat response, status.last_timings or a metrics row."""
from __future__ import annotations


def number(value):
    """Finite, non-negative measurements representable by the web client."""
    if type(value) in (int, float) and 0 <= value <= 2**53 - 1:
        return value
    return None


def count(value):
    value = number(value)
    return int(value) if value is not None and value == int(value) else None


def percent(hits, total):
    if total and hits is not None and hits <= total:
        return round(100 * hits / total, 1)
    return None


def _rate(tokens, ms, reported, *, prefer_reported=False):
    # Full reuse has no prefill throughput, even if an older engine sent a rate.
    if tokens == 0:
        return None
    rate = number(reported)
    if tokens is not None and ms and (rate is None or not prefer_reported):
        rate = number(tokens * 1000 / ms)
    return round(rate, 1) if rate is not None else None


def _first_token(raw, origin, response):
    # Never look up a global last request: simultaneous calls can finish out of order.
    for record, source in ((raw, origin), (response, "response")):
        if not record:
            continue
        for key, scale in (("first_token_s", 1000), ("first_token_ms", 1),
                           ("ttft_s", 1000), ("ttft_ms", 1)):
            value = number(record.get(key))
            if value is not None and number(value * scale) is not None:
                return round(value * scale, 3), f"{source}.{key}"
    return None, None


def response_timings(response):
    """Keep the chat timing fields numeric, even for malformed engine replies."""
    raw = response.get("timings")
    if not isinstance(raw, dict):
        return {}
    if (response.get("request_id") is not None and raw.get("request_id") is not None
            and raw["request_id"] != response["request_id"]):
        return {}
    return {key: number(value) for key, value in raw.items()
            if type(value) in (int, float) or value is None}


def request_timings(raw, usage=None, *, origin="timings", response=None):
    """prompt_tokens is newly evaluated input; usage.prompt_tokens is total input."""
    raw = raw if isinstance(raw, dict) else {}
    usage = usage if isinstance(usage, dict) else {}
    details = usage.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    total = count(usage.get("prompt_tokens", raw.get("prompt_tokens")))
    reused = count(raw.get("reused", raw.get("cache_n", cached)))
    fresh = count(raw.get("prompt_n"))
    if total is not None:
        if fresh is not None and fresh > total:
            fresh = None
        if reused is not None and reused > total:
            reused = None
        if fresh is None and reused is not None:
            fresh = total - reused
        elif fresh is not None:
            # Prefer the engine's explicit prompt_n, including zero. Do not report
            # a contradictory cache percentage if the counters disagree.
            if reused is None:
                reused = total - fresh
            elif fresh + reused != total:
                reused = None

    decoded = count(raw.get("predicted_n", usage.get("completion_tokens")))
    prefill_ms = number(raw.get("prompt_ms"))
    decode_ms = number(raw.get("predicted_ms", raw.get("decode_ms")))
    ttft_ms, source = _first_token(raw, origin, response)
    expert = number(raw.get("hit_rate"))
    return {
        "prompt_tokens": fresh, "reused_tokens": reused, "input_tokens": total,
        "decode_tokens": decoded, "prefill_ms": prefill_ms, "decode_ms": decode_ms,
        "prompt_tps": _rate(fresh, prefill_ms, raw.get("prompt_per_second")),
        "decode_tps": _rate(decoded, decode_ms, raw.get("predicted_per_second", raw.get("decode_tok_s")),
                            prefer_reported=True),
        "prefix_hit": percent(reused, total),
        "expert_hit": percent(expert, 1),
        "ttft_ms": ttft_ms, "ttft_source": source,
        "drafts": count(raw.get("draft_n", raw.get("drafts_offered"))),
        "drafts_ok": count(raw.get("draft_n_accepted", raw.get("drafts_accepted"))),
        "at": number(raw.get("at")),
    }
