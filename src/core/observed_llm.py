"""Private CrewAI chat adapter with raw, durable provider accounting.

No application factory activates this implementation until its callers supply
an execution-owned accounting session. No SDK usage defaults are trusted.
"""

import json
import asyncio
import threading
import time
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import BaseModel, PrivateAttr

from src.core.ai_raw_transport import create_bounded_http_client
from src.core.ai_providers import PROVIDERS
from src.core.commercial_ai_profile import CommercialOpenRouterRoute
from src.core.cost_policy import assert_model_allowed
from src.core.crewai_runtime import BaseLLM
from src.core.llm_client_policy import LLMClientPolicy
from src.core.openrouter_paid_test import PaidOpenRouterRoute, paid_provider_options
from src.core.provider_accounting import (
    ProviderAccountingError,
    ProviderAccountingContext,
    RawProviderUsage,
    provider_model_matches,
)
from src.core.provider_evidence import (
    OPENROUTER_ERROR_TYPES,
    ProviderHttpDiagnostic,
    parse_provider_usd,
    reject_provider_json_constant,
    safe_provider_generation_id,
    safe_provider_request_id,
    unique_provider_json_object,
)

_NETWORK_SLOTS = threading.BoundedSemaphore(3)
_MAX_BODY = 1_048_576
_MAX_ERROR_BODY = 16_384
_ENDPOINTS = {"groq": "https://api.groq.com/openai/v1",
              "openrouter": "https://openrouter.ai/api/v1",
              "cerebras": "https://api.cerebras.ai/v1",
              "mistral": "https://api.mistral.ai/v1"}


def _error(message="Provider response could not be verified"):
    raise ProviderAccountingError(message) from None


class ProviderResponseVerificationError(ProviderAccountingError):
    """Safe parse error with only independently verified response metadata."""

    def __init__(self, actual_model=None, usage_present=None, provider_cost_usd=None):
        super().__init__("Provider response could not be verified")
        self.actual_model = actual_model
        self.usage_present = usage_present
        self.provider_cost_usd = provider_cost_usd


def _decode_provider_response(body: bytes) -> dict:
    """Decode bounded, unambiguous provider JSON without trusting its metrics."""
    if type(body) is not bytes or not body or len(body) > _MAX_BODY:
        raise ProviderResponseVerificationError() from None
    try:
        payload = json.loads(body, object_pairs_hook=unique_provider_json_object,
                             parse_constant=reject_provider_json_constant, parse_float=Decimal)
    except (ValueError, TypeError, InvalidOperation, RecursionError):
        raise ProviderResponseVerificationError() from None
    if type(payload) is not dict:
        raise ProviderResponseVerificationError() from None
    return payload


def _validate_provider_usage(payload: dict, requested_model: str, route=None):
    """Preserve missing versus explicit zero before any SDK normalization."""
    raw_model = payload.get("model")
    actual_model = (raw_model if type(raw_model) is str and raw_model
                    and len(raw_model) <= 256
                    and provider_model_matches(requested_model, raw_model) else None)
    usage_present = "usage" in payload
    if not usage_present:
        raise ProviderResponseVerificationError(actual_model, False) from None
    usage = payload["usage"]
    if type(usage) is not dict:
        raise ProviderResponseVerificationError(actual_model, True) from None
    observation = {}
    amount = None
    paid = type(route) is PaidOpenRouterRoute
    commercial = type(route) is CommercialOpenRouterRoute
    paid_or_commercial = paid or commercial
    try:
        if route is not None:
            if not paid_or_commercial:
                amount = parse_provider_usd(usage.get("cost"))
            routing = payload.get("openrouter_metadata")
            if routing is not None and type(routing) is not dict:
                raise ValueError("Invalid routing metadata")
            byok_flags = [record["is_byok"] for record in (usage, routing or {})
                          if "is_byok" in record]
            if not byok_flags or any(flag is not False for flag in byok_flags):
                raise ValueError("Shared OpenRouter billing cannot be verified")
            provider = payload.get("provider")
            if paid_or_commercial:
                allowed_models = {route.model}
                if commercial and route.config.canonical_slug is not None:
                    allowed_models.add(route.config.canonical_slug)
                if (raw_model not in allowed_models or provider != route.provider_name
                        or (routing or {}).get("endpoint_tag", route.upstream) != route.upstream
                        or (routing or {}).get("data_region", "europe") != "europe"):
                    raise ValueError("Paid/commercial response does not match the authorized route")
                actual_model = raw_model
                amount = parse_provider_usd(usage.get("cost"))
            details = usage.get("completion_tokens_details")
            if details is not None and type(details) is not dict:
                raise ValueError("Invalid completion metrics")
            reasoning = details.get("reasoning_tokens") if details is not None else None
            allowed_models_check = (
                {route.model, route.config.canonical_slug}
                if commercial and route.config.canonical_slug is not None
                else {route.model}
            )
            if (actual_model not in allowed_models_check or provider != route.provider_name
                    or (route.reasoning_required and reasoning is None)):
                raise ValueError("Unexpected provider usage")
            observation = {"provider_name": route.provider_name, "provider_cost_usd": amount,
                           "reasoning_tokens": reasoning}
        if actual_model is None:
            raise ValueError("Unexpected provider model")
        verified = RawProviderUsage(actual_model, usage["prompt_tokens"],
                                    usage["completion_tokens"], usage["total_tokens"], **observation)
        if paid_or_commercial and (
            verified.prompt_tokens > route.max_prompt_tokens
            or verified.completion_tokens > route.max_completion_tokens
        ):
            raise ValueError("Reported use exceeds the authorized token contract")
    except (KeyError, TypeError, ValueError, ProviderAccountingError):
        raise ProviderResponseVerificationError(actual_model, True, amount) from None
    return payload, verified


def parse_raw_provider_response(body: bytes, requested_model: str):
    return _validate_provider_usage(_decode_provider_response(body), requested_model)


def _provider_request_id(payload=None, headers=None):
    """Return a provider request ID; completion/generation IDs are separate."""
    candidates = []
    if type(payload) is dict:
        candidates.append(payload.get("request_id"))
    if headers is not None:
        candidates.extend((headers.get("x-request-id"), headers.get("request-id")))
    return next((value for value in candidates if safe_provider_request_id(value)), None)


def _provider_generation_id(payload=None, headers=None, provider=None):
    """Accept only OpenRouter's explicit generation namespace, never req/chatcmpl IDs."""
    if provider != "openrouter":
        return None
    candidates = []
    if headers is not None:
        candidates.append(headers.get("x-generation-id"))
    if type(payload) is dict:
        candidates.append(payload.get("id"))
    return next((value for value in candidates if safe_provider_generation_id(value)), None)


def _observed_body_ids(payload, *, provider, request_id, generation_id):
    """Observe identity only; conflicting observations never authorize a result."""
    body_request_id = _provider_request_id(payload)
    body_generation_id = _provider_generation_id(payload, provider=provider)
    if ((request_id is not None and body_request_id is not None
         and request_id != body_request_id)
            or (generation_id is not None and body_generation_id is not None
                and generation_id != body_generation_id)):
        _error("Provider response identifiers conflict")
    return body_request_id or request_id, body_generation_id or generation_id


def _safe_error_request_id(value):
    # Error envelopes may reflect request content. Allow only recognizable
    # request-ID namespaces here, in addition to the shared secret filter.
    if not safe_provider_request_id(value):
        return False
    if value.startswith(("req_", "req-", "request_", "request-")):
        return True
    try:
        return str(UUID(value)) == value.lower()
    except ValueError:
        return False


def _error_identifiers(headers, payload=None):
    if headers.get("x-openrouter-cache-status", "").strip().lower() == "hit":
        return None, None, False
    payload = payload or {}
    requests = {
        value for value in [
            *headers.get_list("x-request-id"), *headers.get_list("request-id"),
            payload.get("request_id"),
        ] if _safe_error_request_id(value)
    }
    generations = {
        value for value in [*headers.get_list("x-generation-id"), payload.get("id")]
        if safe_provider_generation_id(value)
    }
    conflict = len(requests) > 1 or len(generations) > 1
    if conflict:
        return None, None, True
    return next(iter(requests), None), next(iter(generations), None), False


def _error_body_state(response):
    media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if (response.headers.get("x-openrouter-cache-status", "").strip().lower() == "hit"
            or response.headers.get("content-encoding", "identity").strip().lower() != "identity"
            or not (media_type == "application/json"
                    or media_type.startswith("application/") and media_type.endswith("+json"))):
        return "unsupported"
    length = response.headers.get("content-length")
    if length is not None:
        if not length.isascii() or not length.isdecimal():
            return "unsupported"
        if len(length) > 5 or int(length) > _MAX_ERROR_BODY:
            return "oversized"
    return "unreadable"


def _observe_error_body(response, data, diagnostic):
    request_id, generation_id, conflict = _error_identifiers(response.headers)
    if diagnostic.body_state != "unreadable":
        return replace(diagnostic, identifier_conflict=conflict), request_id, generation_id
    if not data:
        return replace(diagnostic, body_state="empty", identifier_conflict=conflict), request_id, generation_id
    try:
        payload = _decode_provider_response(bytes(data))
    except ProviderResponseVerificationError:
        return replace(
            diagnostic, body_state="malformed", identifier_conflict=conflict,
        ), request_id, generation_id
    request_id, generation_id, conflict = _error_identifiers(response.headers, payload)
    error = payload.get("error")
    error = error if type(error) is dict else {}
    code = error.get("code")
    code = code if type(code) is int and 400 <= code <= 599 else None
    metadata = error.get("metadata")
    metadata = metadata if type(metadata) is dict else {}
    error_type = metadata.get("error_type")
    error_type = error_type if type(error_type) is str and error_type in OPENROUTER_ERROR_TYPES else None
    routing = payload.get("openrouter_metadata")
    routing_attempt = routing.get("attempt") if type(routing) is dict else None
    if type(routing_attempt) is not int or not 0 <= routing_attempt <= 32:
        routing_attempt = None
    raw = metadata.get("raw")
    # Keep only a fixed classification, never upstream prose or payloads.
    reason = None
    for value in (error.get("message"), raw):
        if type(value) is str:
            detail = value.lower()
            if "stopsequences" in detail and any(
                phrase in detail for phrase in ("not support", "doesn't support", "not allowed")
            ):
                reason = "stop_sequences_unsupported"
                break
    return ProviderHttpDiagnostic(
        status=diagnostic.status, body_state="json", error_status=code, reason=reason,
        identifier_conflict=conflict, error_type=error_type, routing_attempt=routing_attempt,
    ), request_id, generation_id


def _controlled_response(payload, route, generation_id, status):
    """Only mark the deliberate interruption after a successful, correlated chat."""
    choices = payload.get("choices")
    routing = payload.get("openrouter_metadata", {})
    usage = payload.get("usage")
    if (status != 200 or not generation_id or payload.get("id") != generation_id
            or payload.get("model") != route.model or payload.get("provider") != route.provider_name
            or payload.get("service_tier") not in (None, "default")
            or type(choices) is not list or len(choices) != 1 or type(choices[0]) is not dict
            or choices[0].get("finish_reason") not in ("stop", "length")
            or type(choices[0].get("message")) is not dict
            or type(usage) is not dict or type(routing) is not dict
            or routing.get("attempt", 1) != 1
            or routing.get("endpoint_tag", route.upstream) != route.upstream
            or routing.get("data_region", "europe") != "europe"
            or any(item.get("is_byok", False) is not False for item in (usage, routing))):
        _error("Experimental response cannot prove successful dispatch")
    attempts = routing.get("attempts")
    details = usage.get("prompt_tokens_details")
    if ((details is not None and (type(details) is not dict or details.get("cached_tokens", 0) != 0))
            or (attempts is not None and (
                type(attempts) is not list or len(attempts) != 1 or type(attempts[0]) is not dict
                or attempts[0].get("provider") != route.provider_name
                or attempts[0].get("model") != route.model or attempts[0].get("status") != 200))):
        _error("Experimental response conflicts with dispatch policy")
    return {"controlled_fault": True, "chat_service_tier": payload.get("service_tier"),
            "provider_cost_usd": parse_provider_usd(usage.get("cost"))}


def _reject_openrouter_chat_error(payload, provider):
    if provider != "openrouter":
        return
    choices = payload.get("choices")
    if "error" in payload or (type(choices) is list and any(
        type(choice) is dict and ("error" in choice or choice.get("finish_reason") == "error")
        for choice in choices
    )):
        _error("OpenRouter returned a chat error")


def _with_provider_correlation(body: bytes, attempt):
    """Send the Melpis attempt UUID as OpenAI-compatible `user` metadata where documented."""
    if attempt.provider not in {"groq", "openrouter"}:
        return body
    try:
        payload = json.loads(body)
        payload["user"] = str(attempt.attempt_id)
        encoded = json.dumps(payload, allow_nan=False, ensure_ascii=False).encode("utf-8")
    except (ValueError, TypeError, UnicodeDecodeError):
        _error()
    if len(encoded) > 262_144:
        _error()
    return encoded


def _content(payload, *, strict_model=None):
    try:
        choices = payload["choices"]
        if type(choices) is not list or len(choices) != 1:
            _error()
        message = choices[0]["message"]
        text = message["content"]
        if (not isinstance(text, str) or not text.strip()
                or message.get("tool_calls") or message.get("function_call")):
            _error()
        if strict_model is not None:
            parsed = _decode_provider_response(text.encode("utf-8"))
            strict_model.model_validate(parsed, strict=True, extra="forbid")
        return text
    except (AttributeError, KeyError, TypeError, ValueError):
        _error()


class ObservedChatLLM(BaseLLM):
    """An execution-local model; no tools, streaming or ambient HTTP clients."""

    _policy: LLMClientPolicy = PrivateAttr()
    _session: ProviderAccountingContext | None = PrivateAttr(default=None)
    _reason: str = PrivateAttr(default="generation")
    _timeout: float = PrivateAttr(default=20)
    _sync_transport: object = PrivateAttr(default=None)
    _async_transport: object = PrivateAttr(default=None)

    def __init__(self, *, policy, session=None, reason="generation", temperature=0.4,
                 max_tokens=250, timeout=20, sync_transport=None, async_transport=None):
        if type(policy) is not LLMClientPolicy:
            _error()
        if policy.provider is not PROVIDERS.get(policy.provider.name):
            _error()
        if policy.paid_test is None:
            assert_model_allowed(policy.model)
        elif getattr(session, "paid_test", None) is not policy.paid_test:
            _error("Paid OpenRouter scope requires authenticated simulator admission")
        params = policy.client_params()
        super().__init__(model=params["model"], temperature=temperature,
                         max_tokens=max(1, min(int(max_tokens), 1000)), stream=False)
        self._policy, self._session, self._reason = policy, session, reason
        self._timeout = min(30, max(0.1, float(timeout)))
        # Test seams are private instance state, never configuration or JSON.
        self._sync_transport, self._async_transport = sync_transport, async_transport

    def supports_function_calling(self):
        return False

    def supports_stop_words(self):
        # CrewAI's tool-loop marker is incompatible with GPT-OSS on Bedrock.
        # Scope the exception to the same pinned EU route as the #121 test.
        from src.core.openrouter_paid_test import GATEWAY, UPSTREAM

        cfg = self._policy.commercial_config
        if (cfg is not None and cfg.gateway == GATEWAY and cfg.upstream == UPSTREAM
                and cfg.model in {"openai/gpt-oss-20b", "openai/gpt-oss-120b"}):
            return False
        if (cfg is not None and cfg.gateway == GATEWAY and cfg.upstream == "azure/eu"
                and cfg.model == "openai/gpt-6-luna"):
            return False
        scope = self._policy.paid_test
        return scope is None or not scope.experimental

    def _parameters(self, messages, tools, available_functions, response_model):
        if type(self._session) is not ProviderAccountingContext or tools or available_functions:
            _error()
        paid_test = self._policy.paid_test
        if paid_test is None:
            assert_model_allowed(self._policy.model)
        elif getattr(self._session, "paid_test", None) is not paid_test:
            _error("Paid OpenRouter scope requires authenticated simulator admission")
        self._session.assert_http_admission()
        if isinstance(messages, str):
            messages = [{"role": "user", "content": messages}]
        if (type(messages) is not list or not messages
                or any(type(item) is not dict or item.get("role") not in {"system", "user", "assistant"}
                       or type(item.get("content")) is not str for item in messages)):
            _error()
        parameters = self._policy.client_params()
        body = {"model": parameters["model"].removeprefix(self._policy.provider.model_prefix),
                "messages": [{"role": item["role"], "content": item["content"]} for item in messages],
                "temperature": self.temperature, "max_tokens": self.max_tokens, "stream": False}
        if self.stop_sequences and self.supports_stop_words():
            body["stop"] = self.stop_sequences[:4]
        if response_model is not None:
            if not isinstance(response_model, type) or not issubclass(response_model, BaseModel):
                _error()
            if paid_test is None:
                body["response_format"] = {"type": "json_object"}
            body["messages"] = [{"role": "system", "content": "Return one JSON object matching: "
                                 + json.dumps(response_model.model_json_schema())}, *body["messages"]]
        elif paid_test is not None:
            _error("Paid OpenRouter scope requires locally validated structured output")
        extra = parameters.get("additional_params", {}).get("extra_body", {})
        is_commercial = self._policy.requires_commercial_route
        try:
            if paid_test is not None:
                route = self._policy.verify_paid_dispatch(body["messages"], body["max_tokens"])
            elif is_commercial:
                route = self._policy.verify_commercial_dispatch(body["messages"], body["max_tokens"])
            else:
                route = self._policy.verify_free_dispatch()
        except RuntimeError:
            _error("OpenRouter endpoint could not be verified")
        if (paid_test is not None or is_commercial or self._policy.requires_openrouter_free_route) and route is None:
            _error("OpenRouter endpoint could not be verified")
        if route is not None:
            # Like #121, retain the schema prompt and mandatory local validation
            # when the pinned endpoint has no JSON-mode request parameter.
            if is_commercial:
                if "response_format" not in route.supported_parameters:
                    body.pop("response_format", None)
                if "max_tokens" not in route.supported_parameters and "max_completion_tokens" in route.supported_parameters:
                    body["max_completion_tokens"] = body.pop("max_tokens")
                if "temperature" not in route.supported_parameters:
                    body.pop("temperature", None)
                if "stop" not in route.supported_parameters:
                    body.pop("stop", None)
                effort = self._policy.commercial_config.reasoning_effort
                if effort is not None:
                    body["reasoning"] = {"effort": effort, "exclude": True}
            try:
                route.require_parameters(
                    *(name for name in body if name in {"temperature", "max_tokens", "max_completion_tokens", "stop", "response_format", "reasoning"}),
                )
            except RuntimeError:
                _error("OpenRouter endpoint parameters could not be verified")
            if paid_test is not None:
                required_provider = paid_provider_options()
            elif is_commercial:
                required_provider = self._policy.commercial_config.provider_options()
            else:
                required_provider = {
                    "only": [route.upstream], "data_collection": "deny", "zdr": True,
                    "allow_fallbacks": False, "require_parameters": True,
                    "max_price": {"prompt": 0, "completion": 0, "request": 0, "image": 0},
                }
            if (set(extra) != {"provider"} or extra["provider"] != required_provider
                    or body["model"] != route.model or parameters.get("base_url") != route.gateway):
                _error("OpenRouter dispatch policy could not be verified")
        body.update(extra)
        if paid_test is not None or is_commercial:
            body["service_tier"] = "default"
        encoded = json.dumps(body, allow_nan=False, ensure_ascii=False).encode("utf-8")
        if len(encoded) > 262_144:
            _error()
        endpoint = parameters.get("base_url") or _ENDPOINTS.get(self._policy.provider.name)
        if not endpoint:
            _error()
        parsed = urlsplit(endpoint)
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            _error()
        headers = {"Authorization": "Bearer " + self._policy.api_key,
                   "Content-Type": "application/json", "Accept-Encoding": "identity"}
        if route is not None:
            headers["X-OpenRouter-Metadata"] = "enabled"
        if paid_test is not None and paid_test.experimental:
            headers["X-OpenRouter-Cache"] = "false"
        return endpoint.rstrip("/") + "/chat/completions", headers, encoded, route

    def _begin_binding(self, route):
        if route is None:
            return {}
        if type(route) is PaidOpenRouterRoute:
            return {"paid_route": route, "openrouter_api_key": self._policy.api_key}
        if type(route) is CommercialOpenRouterRoute:
            return {"commercial_route": route, "openrouter_api_key": self._policy.api_key}
        return {"free_route": route, "openrouter_api_key": self._policy.api_key}

    def _remaining(self, deadline_at=None):
        self._session.assert_http_admission()
        if deadline_at is None:
            return self._timeout
        remaining = deadline_at - time.monotonic()
        if remaining <= 0:
            raise httpx.ReadTimeout("Provider request deadline exceeded") from None
        return remaining

    def _headers(self, response):
        if not 200 <= response.status_code < 300:
            _error("Provider returned an unsuccessful HTTP status")
        if (self._policy.paid_test is not None and self._policy.paid_test.experimental
                and response.headers.get("X-OpenRouter-Cache-Status", "").strip().lower() == "hit"):
            _error("Cached provider response is ineligible for the Test rehearsal")
        if response.headers.get("content-encoding", "identity").strip().lower() not in {"", "identity"}:
            _error("Provider response encoding is unsupported")
        length = response.headers.get("content-length")
        if length is not None:
            try:
                if not 0 <= int(length) <= _MAX_BODY:
                    _error()
            except ValueError:
                _error()

    def call(self, messages, tools=None, callbacks=None, available_functions=None,
             from_task=None, from_agent=None, response_model=None):
        if not _NETWORK_SLOTS.acquire(blocking=False):
            _error()
        closed = True
        client = None
        deadline_timer = None
        deadline_expired = threading.Event()
        response_ref = {}
        attempt = None
        dispatch_authorized = False
        started = None
        recorded = False
        usage = None
        provider_request_id = None
        provider_generation_id = None
        controlled = {}
        http_diagnostic = None
        content = None
        output_valid = None
        finish_latency_ms = None
        try:
            url, headers, body, route = self._parameters(
                messages, tools, available_functions, response_model,
            )
            attempt = self._session.bridge(
                self._session.begin, self._policy.provider.name, self.model, self._reason,
                **self._begin_binding(route),
            )
            body = _with_provider_correlation(body, attempt)
            self._session.assert_http_admission()
            started = time.monotonic()
            deadline_at = started + self._timeout
            client = httpx.Client(transport=self._sync_transport or httpx.HTTPTransport(
                trust_env=False, verify=True, retries=0), trust_env=False, follow_redirects=False,
                timeout=self._remaining(deadline_at))

            def abort_at_deadline():
                deadline_expired.set()
                response = response_ref.get("response")
                if response is not None:
                    try:
                        response.close()
                    except Exception:
                        pass
                try:
                    client.close()
                except Exception:
                    pass

            deadline_timer = threading.Timer(self._timeout, abort_at_deadline)
            deadline_timer.daemon = True
            deadline_timer.start()
            closed = False
            self._session.bridge(self._session.mark_dispatching, attempt)
            dispatch_authorized = True
            with client.stream("POST", url, headers=headers, content=body) as response:
                response_ref["response"] = response
                self._remaining(deadline_at)
                if attempt.provider == "openrouter" and response.is_error:
                    http_diagnostic = ProviderHttpDiagnostic(response.status_code, _error_body_state(response))
                    provider_request_id, provider_generation_id, conflict = _error_identifiers(response.headers)
                    http_diagnostic = replace(http_diagnostic, identifier_conflict=conflict)
                else:
                    self._headers(response)
                    provider_request_id = _provider_request_id(headers=response.headers)
                    provider_generation_id = _provider_generation_id(headers=response.headers, provider=attempt.provider)
                    if provider_request_id is not None or provider_generation_id is not None:
                        self._session.bridge(
                            self._session.record_provider_ids, attempt,
                            generation_id=provider_generation_id,
                            provider_request_id=provider_request_id,
                        )
                data = bytearray()
                if http_diagnostic is None or http_diagnostic.body_state == "unreadable":
                    for chunk in response.iter_raw():
                        self._remaining(deadline_at)
                        self._session.assert_http_admission()
                        limit = _MAX_ERROR_BODY if http_diagnostic is not None else _MAX_BODY
                        if len(data) + len(chunk) > limit:
                            if http_diagnostic is None:
                                _error()
                            http_diagnostic = replace(http_diagnostic, body_state="oversized")
                            break
                        data.extend(chunk)
                self._remaining(deadline_at)
                self._session.assert_http_admission()
            deadline_timer.cancel()
            deadline_timer = None
            if http_diagnostic is not None:
                http_diagnostic, provider_request_id, provider_generation_id = _observe_error_body(
                    response, data, http_diagnostic,
                )
                _error("Provider returned an unsuccessful HTTP status")
            payload = _decode_provider_response(bytes(data))
            provider_request_id, provider_generation_id = _observed_body_ids(
                payload, provider=attempt.provider, request_id=provider_request_id,
                generation_id=provider_generation_id,
            )
            if provider_request_id is not None or provider_generation_id is not None:
                self._session.bridge(
                    self._session.record_provider_ids, attempt,
                    generation_id=provider_generation_id,
                    provider_request_id=provider_request_id,
                )
            _reject_openrouter_chat_error(payload, attempt.provider)
            if self._policy.paid_test is not None and self._policy.paid_test.experimental:
                controlled = _controlled_response(payload, route, provider_generation_id, response.status_code)
                _error("Experimental Test response held for recovery")
            payload, usage = _validate_provider_usage(payload, self.model, route)
            try:
                content = _content(payload, strict_model=response_model if self._policy.paid_test else None)
            except ProviderAccountingError:
                output_valid = False
                finish_latency_ms = int((time.monotonic() - started) * 1000)
                finalized = self._session.bridge(
                    self._session.finish, attempt, usage,
                    finish_latency_ms, output_valid=False,
                    provider_request_id=provider_request_id,
                    provider_generation_id=provider_generation_id,
                )
                if finalized is not True:
                    _error("Provider result is awaiting fenced recovery")
                recorded = True
                raise
            output_valid = True
            finish_latency_ms = int((time.monotonic() - started) * 1000)
            finalized = self._session.bridge(
                self._session.finish, attempt, usage, finish_latency_ms,
                provider_request_id=provider_request_id,
                provider_generation_id=provider_generation_id,
            )
            if finalized is not True:
                _error("Provider result is awaiting fenced recovery")
            recorded = True
            return content
        except Exception as exc:
            if attempt is not None and not recorded:
                elapsed = (finish_latency_ms if finish_latency_ms is not None else
                           (int((time.monotonic() - started) * 1000) if started is not None else 0))
                if usage is not None and output_valid is not None:
                    # Retrying the same finalizer is idempotent by attempt ID.
                    # If PostgreSQL remains unavailable the durable in_flight
                    # row stays unresolved; do not overwrite known metrics with
                    # an unmeasured generic failure.
                    try:
                        finalized = self._session.bridge(
                            self._session.finish, attempt, usage, elapsed,
                            output_valid=output_valid, provider_request_id=provider_request_id,
                            provider_generation_id=provider_generation_id,
                        )
                    except Exception:
                        pass
                    else:
                        if finalized is True:
                            recorded = True
                            if output_valid and content is not None:
                                return content
                else:
                    outcome = "invalid_response"
                    actual_model = None
                    usage_present = None
                    provider_cost = None
                    if deadline_expired.is_set() or isinstance(exc, httpx.TimeoutException):
                        outcome = "deadline_exceeded"
                    elif isinstance(exc, httpx.TransportError):
                        outcome = "transport_error"
                    elif http_diagnostic is not None or (isinstance(exc, ProviderAccountingError) and "HTTP" in str(exc)):
                        outcome = "http_error"
                    if isinstance(exc, ProviderResponseVerificationError):
                        actual_model = exc.actual_model
                        usage_present = exc.usage_present
                        provider_cost = exc.provider_cost_usd
                        if usage_present is True:
                            outcome = "invalid_usage"
                    try:
                        if dispatch_authorized:
                            self._session.bridge(
                                self._session.fail, attempt, outcome, elapsed,
                                actual_model, usage_present, provider_request_id=provider_request_id,
                                provider_generation_id=provider_generation_id,
                                **controlled,
                                **({"provider_cost_usd": provider_cost} if provider_cost is not None else {}),
                                **({"http_diagnostic": http_diagnostic} if http_diagnostic is not None else {}),
                            )
                        else:
                            failure_code = ("request_serialization_error"
                                            if isinstance(exc, ProviderAccountingError)
                                            else "local_setup_error")
                            self._session.bridge(
                                self._session.fail_before_dispatch, attempt,
                                failure_code, elapsed,
                            )
                    except Exception:
                        pass
            _error()
        finally:
            if deadline_timer is not None:
                deadline_timer.cancel()
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
                closed = True
            if closed:
                _NETWORK_SLOTS.release()

    async def acall(self, messages, tools=None, callbacks=None, available_functions=None,
                    from_task=None, from_agent=None, response_model=None):
        if not _NETWORK_SLOTS.acquire(blocking=False):
            _error()
        closed = True
        client = None
        attempt = None
        dispatch_authorized = False
        started = None
        recorded = False
        usage = None
        provider_request_id = None
        provider_generation_id = None
        controlled = {}
        http_diagnostic = None
        content = None
        output_valid = None
        finish_latency_ms = None
        try:
            arguments = (messages, tools, available_functions, response_model)
            if (self._policy.paid_test is not None or self._policy.requires_commercial_route
                    or self._policy.requires_openrouter_free_route):
                # The exact route lookup performs bounded blocking catalog reads.
                url, headers, body, route = await asyncio.to_thread(self._parameters, *arguments)
            else:
                url, headers, body, route = self._parameters(*arguments)
            attempt = await self._session.begin(
                self._policy.provider.name, self.model, self._reason, **self._begin_binding(route),
            )
            body = _with_provider_correlation(body, attempt)
            self._session.assert_http_admission()
            started = time.monotonic()
            client = create_bounded_http_client(max_response_bytes=_MAX_BODY, max_concurrency=1,
                        deadline_seconds=self._remaining(), transport=self._async_transport)
            closed = False
            await self._session.mark_dispatching(attempt)
            dispatch_authorized = True
            async with client.stream("POST", url, headers=headers, content=body) as response:
                if attempt.provider == "openrouter" and response.is_error:
                    http_diagnostic = ProviderHttpDiagnostic(response.status_code, _error_body_state(response))
                    provider_request_id, provider_generation_id, conflict = _error_identifiers(response.headers)
                    http_diagnostic = replace(http_diagnostic, identifier_conflict=conflict)
                else:
                    self._headers(response)
                    provider_request_id = _provider_request_id(headers=response.headers)
                    provider_generation_id = _provider_generation_id(headers=response.headers, provider=attempt.provider)
                    if provider_request_id is not None or provider_generation_id is not None:
                        await self._session.record_provider_ids(
                            attempt, generation_id=provider_generation_id, provider_request_id=provider_request_id,
                        )
                data = bytearray()
                if http_diagnostic is None or http_diagnostic.body_state == "unreadable":
                    async for chunk in response.aiter_raw():
                        self._session.assert_http_admission()
                        limit = _MAX_ERROR_BODY if http_diagnostic is not None else _MAX_BODY
                        if len(data) + len(chunk) > limit:
                            if http_diagnostic is None:
                                _error()
                            http_diagnostic = replace(http_diagnostic, body_state="oversized")
                            break
                        data.extend(chunk)
            if http_diagnostic is not None:
                http_diagnostic, provider_request_id, provider_generation_id = _observe_error_body(
                    response, data, http_diagnostic,
                )
                _error("Provider returned an unsuccessful HTTP status")
            payload = _decode_provider_response(bytes(data))
            provider_request_id, provider_generation_id = _observed_body_ids(
                payload, provider=attempt.provider, request_id=provider_request_id,
                generation_id=provider_generation_id,
            )
            if provider_request_id is not None or provider_generation_id is not None:
                await self._session.record_provider_ids(
                    attempt, generation_id=provider_generation_id,
                    provider_request_id=provider_request_id,
                )
            _reject_openrouter_chat_error(payload, attempt.provider)
            if self._policy.paid_test is not None and self._policy.paid_test.experimental:
                controlled = _controlled_response(payload, route, provider_generation_id, response.status_code)
                _error("Experimental Test response held for recovery")
            payload, usage = _validate_provider_usage(payload, self.model, route)
            try:
                content = _content(payload, strict_model=response_model if self._policy.paid_test else None)
            except ProviderAccountingError:
                output_valid = False
                finish_latency_ms = int((time.monotonic() - started) * 1000)
                finalized = await self._session.finish(
                    attempt, usage, finish_latency_ms, output_valid=False,
                    provider_request_id=provider_request_id,
                    provider_generation_id=provider_generation_id,
                )
                if finalized is not True:
                    _error("Provider result is awaiting fenced recovery")
                recorded = True
                raise
            output_valid = True
            finish_latency_ms = int((time.monotonic() - started) * 1000)
            finalized = await self._session.finish(
                attempt, usage, finish_latency_ms, provider_request_id=provider_request_id,
                provider_generation_id=provider_generation_id,
            )
            if finalized is not True:
                _error("Provider result is awaiting fenced recovery")
            recorded = True
            return content
        except Exception as exc:
            if attempt is not None and not recorded:
                elapsed = (finish_latency_ms if finish_latency_ms is not None else
                           (int((time.monotonic() - started) * 1000) if started is not None else 0))
                if usage is not None and output_valid is not None:
                    try:
                        finalized = await self._session.finish(
                            attempt, usage, elapsed, output_valid=output_valid,
                            provider_request_id=provider_request_id,
                            provider_generation_id=provider_generation_id,
                        )
                    except Exception:
                        pass
                    else:
                        if finalized is True:
                            recorded = True
                            if output_valid and content is not None:
                                return content
                else:
                    outcome = "invalid_response"
                    actual_model = None
                    usage_present = None
                    provider_cost = None
                    if isinstance(exc, httpx.TimeoutException):
                        outcome = "deadline_exceeded"
                    elif isinstance(exc, httpx.TransportError):
                        outcome = "transport_error"
                    elif http_diagnostic is not None or (isinstance(exc, ProviderAccountingError) and "HTTP" in str(exc)):
                        outcome = "http_error"
                    if isinstance(exc, ProviderResponseVerificationError):
                        actual_model = exc.actual_model
                        usage_present = exc.usage_present
                        provider_cost = exc.provider_cost_usd
                        if usage_present is True:
                            outcome = "invalid_usage"
                    try:
                        if dispatch_authorized:
                            await self._session.fail(
                                attempt, outcome, elapsed, actual_model, usage_present,
                                provider_request_id=provider_request_id,
                                provider_generation_id=provider_generation_id,
                                **controlled,
                                **({"provider_cost_usd": provider_cost} if provider_cost is not None else {}),
                                **({"http_diagnostic": http_diagnostic} if http_diagnostic is not None else {}),
                            )
                        else:
                            failure_code = ("request_serialization_error"
                                            if isinstance(exc, ProviderAccountingError)
                                            else "local_setup_error")
                            await self._session.fail_before_dispatch(
                                attempt, failure_code, elapsed,
                            )
                    except Exception:
                        pass
            _error()
        except asyncio.CancelledError:
            if attempt is not None and not recorded:
                try:
                    elapsed = int((time.monotonic() - started) * 1000) if started is not None else 0
                    if dispatch_authorized:
                        await asyncio.shield(self._session.fail(
                            attempt, "cancelled", elapsed,
                            provider_request_id=provider_request_id,
                            provider_generation_id=provider_generation_id,
                            **({"http_diagnostic": http_diagnostic} if http_diagnostic is not None else {}),
                        ))
                    else:
                        await asyncio.shield(self._session.fail_before_dispatch(
                            attempt, "local_setup_error", elapsed,
                        ))
                except Exception:
                    pass
            raise
        finally:
            if client is not None:
                try:
                    await client.aclose()
                except Exception:
                    pass
                closed = True
            if closed:
                _NETWORK_SLOTS.release()
