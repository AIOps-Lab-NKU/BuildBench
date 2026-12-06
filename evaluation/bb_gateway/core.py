"""Native protocol policy, per-case capability and conservative usage ledger."""
from __future__ import annotations
import copy
from dataclasses import dataclass, field
import hashlib
import http.client
import json
import secrets
import ssl
import threading
import time
from urllib.parse import urlsplit

ROUTES = {"/v1/chat/completions": "/chat/completions", "/v1/responses": "/responses"}
CHAT_FIELDS = set("model messages max_tokens max_completion_tokens stream stream_options store temperature top_p reasoning_effort tools tool_choice parallel_tool_calls response_format seed frequency_penalty presence_penalty stop logprobs top_logprobs verbosity n".split())
RESP_FIELDS = set("model input instructions max_output_tokens stream store reasoning tools tool_choice parallel_tool_calls text truncation include".split())


class GatewayError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code = status, code

    def body(self):
        return {"error": {"type": "buildbench_gateway_error", "code": self.code, "message": str(self)}}


@dataclass(frozen=True)
class Policy:
    model_alias: str = "buildbench-official"
    upstream_model: str = "gpt-5.6-sol"
    max_requests: int | None = 6
    max_output_tokens: int = 512
    input_reservation: int = 8192
    token_budget: int | None = 60000
    max_body_bytes: int = 32768
    timeout_seconds: float = 45
    ttl_seconds: float = 900
    chat_only: bool = False
    strict_final_schema: bool = True

    def __post_init__(self):
        for name in ("max_output_tokens", "max_body_bytes", "timeout_seconds", "ttl_seconds"):
            if getattr(self, name) <= 0:
                raise ValueError("Positive policy values required")
        if self.max_requests is not None and (type(self.max_requests) is not int or self.max_requests <= 0):
            raise ValueError("Request limit must be a positive integer or None")
        if self.token_budget is not None and (type(self.token_budget) is not int or self.token_budget <= 0):
            raise ValueError("Token budget must be positive or None for no cumulative limit")
        if type(self.input_reservation) is not int or self.input_reservation < (0 if self.token_budget is None else 1):
            raise ValueError("Invalid input reservation")


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def reject_external_types(value):
    if isinstance(value, dict):
        if any(k in value for k in ("image_url", "file_id", "file_data", "input_audio")):
            raise GatewayError(400, "unsupported_resource", "MVP accepts text and function tools only")
        if isinstance(value.get("type"), str) and value["type"] in {"input_image", "input_file", "input_audio", "audio", "image_url"}:
            raise GatewayError(400, "unsupported_resource", "External resources are not enabled")
        for item in value.values():
            reject_external_types(item)
    elif isinstance(value, list):
        for item in value:
            reject_external_types(item)


def prepare(path, payload, policy):
    if path not in ROUTES:
        raise GatewayError(404, "route_not_found", "Only native generation routes are available")
    if policy.chat_only and path != '/v1/chat/completions':
        raise GatewayError(404, 'route_not_enabled', 'Use the documented Chat Completions interface')
    if not isinstance(payload, dict):
        raise GatewayError(400, "invalid_json", "JSON object required")
    response_format = payload.get('response_format')
    if not policy.strict_final_schema and isinstance(response_format, dict) and response_format.get('type') == 'json_schema':
        raise GatewayError(400, 'strict_schema_unavailable', 'Strict final-answer JSON Schema is not currently supported')
    if policy.chat_only and 'max_tokens' in payload:
        raise GatewayError(400, 'legacy_output_parameter', 'Use max_completion_tokens as documented')
    if len(encode(payload)) > policy.max_body_bytes:
        raise GatewayError(413, "request_too_large", "Request exceeds configured size limit")
    allowed = CHAT_FIELDS if path.endswith("completions") else RESP_FIELDS
    if set(payload) - allowed:
        raise GatewayError(400, "unsupported_parameter", "Request contains unsupported parameters; nothing was silently dropped")
    if payload.get("model") != policy.model_alias:
        raise GatewayError(400, "model_not_allowed", "Use the organizer model alias")
    if payload.get("store", False) is not False:
        raise GatewayError(400, "store_not_allowed", "Use store=false; shared provider state is not enabled")
    if type(payload.get("stream", False)) is not bool:
        raise GatewayError(400, "invalid_stream", "stream must be boolean")
    source = payload.get("messages") if path.endswith("completions") else payload.get("input")
    if not isinstance(source, (list, str)) or not source:
        raise GatewayError(400, "missing_input", "Nonempty input is required")
    if path.endswith("completions") and not isinstance(source, list):
        raise GatewayError(400, "invalid_messages", "messages must be an array")
    if payload.get("n", 1) != 1:
        raise GatewayError(400, "multiple_candidates_not_enabled", "MVP permits one generation per request")
    tools = payload.get("tools", [])
    if not isinstance(tools, list) or any(not isinstance(t, dict) or t.get("type") != "function" for t in tools):
        raise GatewayError(400, "hosted_tools_not_allowed", "Only Agent-owned function tools are enabled")
    reject_external_types(payload)
    result = copy.deepcopy(payload)
    limits = [k for k in ("max_tokens", "max_completion_tokens", "max_output_tokens") if k in result]
    if len(limits) > 1:
        raise GatewayError(400, "ambiguous_output_limit", "Provide one output token limit")
    expected = {"max_tokens", "max_completion_tokens"} if path.endswith("completions") else {"max_output_tokens"}
    if limits and limits[0] not in expected:
        raise GatewayError(400, "invalid_output_limit", "Output limit belongs to a different protocol")
    key = limits[0] if limits else ("max_completion_tokens" if path.endswith("completions") else "max_output_tokens")
    output = result.get(key, policy.max_output_tokens)
    if type(output) is not int or not 1 <= output <= policy.max_output_tokens:
        raise GatewayError(400, "output_limit_exceeded", "Requested output exceeds the configured limit")
    result[key] = output
    result["store"] = False
    result["model"] = policy.upstream_model
    if result.get("stream") and path.endswith("completions"):
        options = result.get("stream_options") or {}
        if not isinstance(options, dict) or set(options) - {"include_usage", "include_obfuscation"}:
            raise GatewayError(400, "invalid_stream_options", "Unsupported stream options")
        result["stream_options"] = {**options, "include_usage": True}
    return result, output


def usage_of(body):
    usage = body.get("usage") or {}
    inputs = usage.get("input_tokens", usage.get("prompt_tokens"))
    outputs = usage.get("output_tokens", usage.get("completion_tokens"))
    details = usage.get("input_tokens_details", usage.get("prompt_tokens_details")) or {}
    out_details = usage.get("output_tokens_details", usage.get("completion_tokens_details")) or {}
    def number(v):
        return v if type(v) is int and v >= 0 else None
    return {
        "input_tokens": number(inputs), "output_tokens": number(outputs),
        "cached_tokens": number(details.get("cached_tokens")),
        "cache_write_tokens": number(details.get("cache_write_tokens")),
        "reasoning_tokens": number(out_details.get("reasoning_tokens")),
    }


class Session:
    """One instance and capability per team/run/case; no shared conversations."""
    def __init__(self, policy, team_id, run_id, case_id):
        self.policy = policy
        self.labels = {"team_id": team_id, "run_id": run_id, "case_id": case_id}
        self.token = secrets.token_urlsafe(32)
        self.expires = time.monotonic() + policy.ttl_seconds
        self.lock = threading.RLock()
        self.requests = self.charged_tokens = 0
        self.active = self.revoked = self.frozen = False
        self.records = []

    def authenticate(self, header):
        expected = ("Bearer " + self.token).encode()
        actual = str(header or "").encode()
        with self.lock:
            if not secrets.compare_digest(actual, expected):
                raise GatewayError(401, "invalid_capability", "Invalid task credential")
            self.check_alive()

    def check_alive(self):
        if self.revoked or time.monotonic() >= self.expires:
            raise GatewayError(403, "capability_expired_or_revoked", "Task credential is no longer active")

    def revoke(self):
        with self.lock:
            self.revoked = True

    def reserve(self, output):
        with self.lock:
            self.check_alive()
            if self.frozen:
                raise GatewayError(429, "usage_uncertain", "Further calls blocked pending organizer review")
            if self.active:
                raise GatewayError(409, "request_in_progress", "Only one model call per Case at a time")
            bounded = self.policy.token_budget is not None
            reserve = output + (self.policy.input_reservation if bounded else 0)
            if self.policy.max_requests is not None and self.requests >= self.policy.max_requests:
                raise GatewayError(429, "budget_exhausted", "Configured task request limit exhausted")
            if bounded and self.charged_tokens + reserve > self.policy.token_budget:
                raise GatewayError(429, "budget_exhausted", "Configured task token budget exhausted")
            self.requests += 1
            self.active = True
            self.charged_tokens += reserve
            return reserve

    def finish(self, reserve, usage, outcome, path, elapsed):
        with self.lock:
            known = usage and usage.get("input_tokens") is not None and usage.get("output_tokens") is not None
            actual = usage["input_tokens"] + usage["output_tokens"] if known else reserve
            self.charged_tokens += actual - reserve
            bounded = self.policy.token_budget is not None
            reserved_output = reserve - (self.policy.input_reservation if bounded else 0)
            if (not known or usage["output_tokens"] > reserved_output or
                    bounded and usage["input_tokens"] > self.policy.input_reservation):
                self.frozen = True
            self.active = False
            record = {**self.labels, "route": path, "outcome": outcome, "elapsed_seconds": round(elapsed, 3),
                      "usage": usage, "charged_tokens": actual, "usage_complete": bool(known), "frozen": self.frozen}
            self.records.append(record)
            return record


class UpstreamResponse:
    def __init__(self, connection, response, deadline):
        self.connection, self.response, self.deadline = connection, response, deadline
        self.status = response.status
        self.content_type = response.getheader("Content-Type", "application/json")
    def _remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError()
        if self.connection.sock:
            self.connection.sock.settimeout(remaining)
        elif self.response.fp and getattr(self.response.fp, "raw", None):
            sock = getattr(self.response.fp.raw, "_sock", None)
            if sock:
                sock.settimeout(remaining)
    def read(self, size):
        self._remaining()
        return self.response.read(size)
    def readline(self, size):
        self._remaining()
        return self.response.readline(size)
    def close(self):
        self.response.close()
        self.connection.close()


class NativeTransport:
    def __init__(self, base_url, key):
        url = urlsplit(base_url)
        if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
            raise ValueError("Trusted upstream must be a credential-free HTTPS base URL")
        self.host, self.port, self.prefix = url.hostname, url.port or 443, url.path.rstrip("/")
        self._key = key
    def open(self, route, payload, deadline):
        connection = http.client.HTTPSConnection(self.host, self.port, timeout=max(.1, deadline-time.monotonic()), context=ssl.create_default_context())
        try:
            connection.request("POST", self.prefix + ROUTES[route], body=encode(payload), headers={
                "Authorization": "Bearer " + self._key, "Content-Type": "application/json",
                "Accept-Encoding": "identity", "Accept": "text/event-stream" if payload.get("stream") else "application/json",
            })
            return UpstreamResponse(connection, connection.getresponse(), deadline)
        except Exception:
            connection.close()
            raise


def mask_model(value, alias):
    if isinstance(value, dict):
        value = dict(value)
        if "model" in value:
            value["model"] = alias
        if value.get("error"):
            value["error"] = {"code": "upstream_error", "message": "Model service reported an error"}
        if isinstance(value.get("response"), dict):
            value["response"] = mask_model(value["response"], alias)
    return value


class Call:
    def __init__(self, gateway, route, payload, reserve):
        self.gateway, self.route, self.payload, self.reserve = gateway, route, payload, reserve
        self.started = time.monotonic()
        self.deadline = self.started + gateway.policy.timeout_seconds
        self.usage, self.outcome, self.closed = None, "interrupted", False
        self.diagnostic = {}
        self.upstream = None
        try:
            provider = getattr(gateway.session, 'agent_deadline_provider', None)
            if provider is not None:
                self.deadline = min(self.deadline, provider())
                if self.deadline <= self.started:
                    raise GatewayError(408, 'agent_time_limit', 'Agent runtime time limit exceeded')
            self.upstream = gateway.transport.open(route, payload, self.deadline)
            self.diagnostic['upstream_http_status'] = self.upstream.status
            if not 200 <= self.upstream.status < 300:
                # Read only a bounded error envelope. Never forward/log its raw text.
                try:
                    raw_error = self.upstream.read(65537)
                    error = json.loads(raw_error).get('error', {}) if len(raw_error) <= 65536 else {}
                    if isinstance(error, dict):
                        known_types = {'invalid_request_error', 'authentication_error', 'rate_limit_error',
                                       'server_error', 'not_found_error', 'permission_error'}
                        if error.get('type') in known_types:
                            self.diagnostic['upstream_error_type'] = error['type']
                        known_params = ('response_format', 'text.format', 'json_schema', 'tool_choice',
                                        'tools', 'stream', 'strict', 'max_completion_tokens', 'max_output_tokens')
                        message = error.get('message') if isinstance(error.get('message'), str) else ''
                        self.diagnostic['upstream_parameter_mentions'] = [parameter for parameter in known_params
                                                                         if parameter == error.get('param') or parameter in message]
                except Exception:
                    pass
                raise GatewayError(502, "upstream_rejected", "Upstream rejected the request; details are organizer-only")
            self.streaming = bool(payload.get("stream"))
            if self.streaming and "text/event-stream" not in self.upstream.content_type:
                raise GatewayError(502, "upstream_protocol_error", "Expected native SSE response")
        except GatewayError as exc:
            self.diagnostic['gateway_error_code'] = exc.code
            self.close()
            raise
        except Exception as exc:
            self.diagnostic['gateway_error_code'] = 'model_request_timeout' if isinstance(exc, TimeoutError) else 'upstream_unavailable'
            self.close()
            raise GatewayError(504 if isinstance(exc, TimeoutError) else 502,
                'model_request_timeout' if isinstance(exc, TimeoutError) else 'upstream_unavailable',
                'Model request time limit exceeded' if isinstance(exc, TimeoutError) else 'Model service unavailable') from None

    def chunks(self):
        try:
            if not self.streaming:
                raw = self.upstream.read(8_388_609)
                if len(raw) > 8_388_608:
                    raise ValueError("response_too_large")
                body = json.loads(raw)
                if body.get("error"):
                    raise GatewayError(502, "upstream_error", "Model service reported an error")
                self.usage = usage_of(body)
                self.outcome = "completed"
                self.gateway.session.check_alive()
                yield encode(mask_model(body, self.gateway.policy.model_alias))
                return
            total, block, terminal = 0, [], False
            while True:
                self.gateway.session.check_alive()
                if time.monotonic() >= self.deadline:
                    raise TimeoutError()
                line = self.upstream.readline(262145)
                if not line:
                    break
                total += len(line)
                if len(line) > 262144 or total > 8_388_608:
                    raise ValueError("response_too_large")
                if line.strip():
                    block.append(line)
                    if sum(map(len, block)) > 262144:
                        raise ValueError("event_too_large")
                    continue
                data = b"\n".join(x[5:].strip() for x in block if x.startswith(b"data:"))
                if data == b"[DONE]":
                    terminal = True
                    yield b"data: [DONE]\n\n"
                    break
                if data:
                    event = json.loads(data)
                    if event.get("usage"):
                        self.usage = usage_of(event)
                    if event.get("type") in {"response.completed", "response.incomplete", "response.failed"}:
                        terminal = True
                        self.usage = usage_of(event.get("response") or {})
                    if event.get("type") == "error" or event.get("error"):
                        raise GatewayError(502, "upstream_stream_error", "Upstream stream failed")
                    rendered = []
                    for part in block:
                        if not part.startswith(b"data:"):
                            rendered.append(part.rstrip(b"\r\n"))
                    rendered.append(b"data: " + encode(mask_model(event, self.gateway.policy.model_alias)))
                    yield b"\n".join(rendered) + b"\n\n"
                block = []
            if not terminal:
                raise ValueError("incomplete_stream")
            self.outcome = "completed"
        except Exception as exc:
            if isinstance(exc, TimeoutError):
                self.diagnostic['gateway_error_code'] = 'model_request_timeout'
            self.outcome = "interrupted"
            raise
        finally:
            self.close()

    def close(self):
        if not self.closed:
            self.closed = True
            try:
                if self.upstream:
                    self.upstream.close()
            finally:
                row = self.gateway.session.finish(self.reserve, self.usage, self.outcome, self.route, time.monotonic()-self.started)
                row.update(self.diagnostic)
                if self.gateway.audit:
                    self.gateway.audit(row)


class Gateway:
    def __init__(self, session, transport, audit=None):
        self.session, self.policy, self.transport, self.audit = session, session.policy, transport, audit
    def start(self, route, payload, authorization):
        self.session.authenticate(authorization)
        prepared, output = prepare(route, payload, self.policy)
        reserve = self.session.reserve(output)
        return Call(self, route, prepared, reserve)
