"""One-shot Test diagnostics. Never an evidence source or API response."""

from decimal import Decimal

from src.core.provider_evidence import parse_provider_usd, parse_stored_provider_usd


# Only shape, never raw values, field names chosen by the provider, or hashes of content.
_FIELDS = (
    "request_id", "external_user", "created_at", "finish_reason", "latency",
    "service_tier", "response_cache_source_id", "cache_discount", "preset_id",
    "web_search_engine", "native_tokens_cached", "native_tokens_prompt",
    "native_tokens_completion", "native_tokens_total", "native_tokens_reasoning",
    "native_tokens_completion_images", "num_fetches", "num_input_audio_prompt",
    "num_media_prompt", "num_media_completion", "num_search_results", "total_cost",
    "usage", "upstream_inference_cost", "upstream_inference_request_cost",
    "upstream_inference_prompt_cost", "upstream_inference_completions_cost", "billed_duration_ms",
)


def _shape(value):
    if value is None:
        return "null"
    if type(value) is bool:
        return "boolean"
    if type(value) in (int, Decimal):
        if type(value) is Decimal and not value.is_finite():
            return "invalid"
        return "zero" if value == 0 else "positive" if value > 0 else "negative"
    return "string" if type(value) is str else "other"


def record_field_states(diagnostics: dict, data: dict, observed_cost: str | None = None):
    diagnostics["fields"] = {k: _shape(data[k]) if k in data else "missing" for k in _FIELDS}
    try:
        # Comparison only. The ledger independently checks the original fenced Chat evidence.
        diagnostics["chat_cost_matches"] = (
            parse_provider_usd(data.get("total_cost")) == parse_stored_provider_usd(observed_cost)
        )
    except ValueError:
        diagnostics["chat_cost_matches"] = None


def record_failure(trace, phase, exc):
    """Report unexpected faults using only reviewed code locations, never exception contents."""
    if trace is None:
        return
    trace.setdefault("stage", phase)
    trace.setdefault("reason", "unexpected_exception")
    if "location" in trace:
        return
    tb = exc.__traceback__
    while tb is not None:
        module = tb.tb_frame.f_globals.get("__name__")
        if module in ("src.core.provider_recovery", "src.core.billing.routes",
                      "src.core.db.repositories.billing_repo", "src.core.provider_evidence",
                      "src.core.provider_accounting", "src.core.recovery_diagnostics"):
            trace["location"] = [module, tb.tb_lineno]
        tb = tb.tb_next
